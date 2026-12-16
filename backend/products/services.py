import re
from copy import copy

from django.core.exceptions import (
    ImproperlyConfigured,
    PermissionDenied,
    ValidationError,
)
from django.db import IntegrityError, connection, models, transaction
from django.http import Http404
from django.utils import timezone

from .idempotency import (
    IdempotencyInputError,
    fingerprint_for_retry,
    fingerprint_new_request,
    principal_key_for_admin,
    validate_idempotency_token,
)
from .models import (
    Category,
    InventoryActorType,
    InventorySource,
    InventoryTransaction,
    InventoryTransactionType,
    Product,
)


def _apply_stock_change_with_ledger(
    *,
    product,
    expected_previous_stock,
    new_stock,
    transaction_type,
    quantity,
    reason,
    actor,
    actor_type,
    source,
    order=None,
    principal_key=None,
    idempotency_key=None,
    fingerprint_version=None,
    request_fingerprint=None,
    fingerprint_payload=None,
):
    using = product._state.db
    if product._state.adding or product.pk is None or using is None:
        raise ValidationError(
            {"product": "A saved product in the active transaction is required."}
        )
    if not transaction.get_connection(using).in_atomic_block:
        raise RuntimeError(
            "Stock changes and inventory transactions must be atomic."
        )

    try:
        transaction_type = InventoryTransactionType(transaction_type)
        actor_type = InventoryActorType(actor_type)
        source = InventorySource(source)
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            {"transaction_type": "Unsupported stock transaction metadata."}
        ) from exc

    for field, value, minimum in (
        ("expected_previous_stock", expected_previous_stock, 0),
        ("new_stock", new_stock, 0),
        ("quantity", quantity, 1),
    ):
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < minimum
        ):
            raise ValidationError(
                {field: f"Must be an integer greater than or equal to {minimum}."}
            )
    if product.stock_quantity != expected_previous_stock:
        raise ValidationError(
            {
                "stock_quantity": (
                    "The product stock changed before this adjustment."
                )
            }
        )

    if transaction_type == InventoryTransactionType.STOCK_IN:
        valid_arithmetic = new_stock == expected_previous_stock + quantity
    elif transaction_type == InventoryTransactionType.STOCK_OUT:
        valid_arithmetic = (
            expected_previous_stock >= quantity
            and new_stock == expected_previous_stock - quantity
        )
    elif transaction_type == InventoryTransactionType.ORDER_DEDUCTED:
        valid_arithmetic = (
            expected_previous_stock >= quantity
            and new_stock == expected_previous_stock - quantity
        )
    elif transaction_type == InventoryTransactionType.ORDER_CANCELLED:
        valid_arithmetic = new_stock == expected_previous_stock + quantity
    elif transaction_type == InventoryTransactionType.ADMIN_ADJUSTMENT:
        valid_arithmetic = (
            new_stock != expected_previous_stock
            and quantity == abs(new_stock - expected_previous_stock)
        )
    else:
        valid_arithmetic = False
    if not valid_arithmetic:
        raise ValidationError(
            {
                "quantity": (
                    "The quantity and stock values do not form a valid "
                    "adjustment."
                )
            }
        )

    idempotency_values = (
        principal_key,
        idempotency_key,
        fingerprint_version,
        request_fingerprint,
    )
    if source == InventorySource.PRODUCT_CREATE:
        if (
            not getattr(actor, "is_authenticated", False)
            or not actor.has_perm("products.add_product")
        ):
            raise PermissionDenied("You do not have permission to add products.")
        if (
            transaction_type != InventoryTransactionType.STOCK_IN
            or actor_type != InventoryActorType.ADMIN
            or order is not None
            or any(value is not None for value in idempotency_values)
        ):
            raise ValidationError(
                {"source": "Invalid product-creation stock transaction metadata."}
            )
    elif source == InventorySource.ADMIN_STOCK_ADJUSTMENT:
        expected_principal_key = principal_key_for_admin(actor=actor)
        if actor_type != InventoryActorType.ADMIN or order is not None:
            raise ValidationError(
                {"source": "Invalid admin stock-adjustment transaction metadata."}
            )
        if principal_key != expected_principal_key:
            raise ValidationError(
                {"principal_key": "The principal key does not match the actor."}
            )
        if any(value is None for value in idempotency_values):
            raise ValidationError(
                {"idempotency_key": "All idempotency fields are required."}
            )
        if (
            isinstance(fingerprint_version, bool)
            or not isinstance(fingerprint_version, int)
        ):
            raise ValidationError(
                {"fingerprint_version": "The fingerprint version must be an integer."}
            )
        if not isinstance(idempotency_key, bytes):
            raise ValidationError(
                {"idempotency_key": "The idempotency key must be validated bytes."}
            )
        try:
            validated_key = validate_idempotency_token(
                idempotency_key.decode("ascii")
            )
        except (UnicodeDecodeError, IdempotencyInputError) as exc:
            raise ValidationError({"idempotency_key": str(exc)}) from exc
        if validated_key != idempotency_key:
            raise ValidationError(
                {"idempotency_key": "The idempotency key is not canonical."}
            )

        expected_payload = {
            "product_id": product.pk,
            "transaction_type": transaction_type.value,
            "reason": reason,
        }
        if transaction_type == InventoryTransactionType.ADMIN_ADJUSTMENT:
            expected_payload["actual_stock"] = new_stock
        else:
            expected_payload["quantity"] = quantity
        if fingerprint_payload != expected_payload:
            raise ValidationError(
                {
                    "request_fingerprint": (
                        "The fingerprint payload does not match the adjustment."
                    )
                }
            )
        expected_version, expected_fingerprint = fingerprint_new_request(
            payload=expected_payload
        )
        if (
            fingerprint_version != expected_version
            or request_fingerprint != expected_fingerprint
        ):
            raise ValidationError(
                {"request_fingerprint": "The request fingerprint is invalid."}
            )
    elif source in (
        InventorySource.ORDER_CHECKOUT,
        InventorySource.ORDER_CANCELLATION,
    ):
        if (
            not getattr(actor, "is_authenticated", False)
            or actor_type != InventoryActorType.CUSTOMER
        ):
            raise PermissionDenied(
                "Customer authentication is required for order stock movements."
            )
        if order is None or order.pk is None or order._state.adding:
            raise ValidationError(
                {"order": "A saved order is required for this stock movement."}
            )
        if order._state.db != using:
            raise ValidationError(
                {"order": "The order and product must use the same database."}
            )
        if order.customer_id != actor.pk:
            raise PermissionDenied(
                "Customers may only change stock for their own orders."
            )

        expected_transaction_type = (
            InventoryTransactionType.ORDER_DEDUCTED
            if source == InventorySource.ORDER_CHECKOUT
            else InventoryTransactionType.ORDER_CANCELLED
        )
        if transaction_type != expected_transaction_type:
            raise ValidationError(
                {"transaction_type": "The order source does not match the transaction."}
            )
        if any(value is not None for value in idempotency_values):
            raise ValidationError(
                {
                    "idempotency_key": (
                        "Order stock movements cannot use admin idempotency fields."
                    )
                }
            )
        if not order.items.filter(
            product_id=product.pk,
            quantity=quantity,
        ).exists():
            raise ValidationError(
                {
                    "quantity": (
                        "The product and quantity must match an item on the order."
                    )
                }
            )
    else:
        raise ValidationError(
            {"source": "This stock source is not supported by this operation."}
        )

    updated_at = timezone.now()
    product_candidate = copy(product)
    product_candidate.stock_quantity = new_stock
    product_candidate.updated_at = updated_at
    product_candidate.full_clean()

    inventory_transaction = InventoryTransaction(
        product=product,
        transaction_type=transaction_type,
        quantity=quantity,
        previous_stock=expected_previous_stock,
        new_stock=new_stock,
        reason=reason,
        actor=actor,
        actor_type=actor_type,
        source=source,
        order=order,
        principal_key=principal_key,
        idempotency_key=idempotency_key,
        fingerprint_version=fingerprint_version,
        request_fingerprint=request_fingerprint,
    )
    inventory_transaction._state.db = using
    inventory_transaction.full_clean()

    with transaction.atomic(using=using):
        updated_count = models.QuerySet.update(
            Product.objects.db_manager(using).filter(
                pk=product.pk,
                stock_quantity=expected_previous_stock,
            ),
            stock_quantity=new_stock,
            updated_at=updated_at,
        )
        if updated_count != 1:
            raise ValidationError(
                {
                    "stock_quantity": (
                        "Product stock changed before the adjustment could "
                        "be applied."
                    )
                }
            )
        inventory_transaction.save(using=using)

    product.stock_quantity = new_stock
    product.updated_at = updated_at
    return inventory_transaction


def _validate_order_id(order_id):
    if (
        isinstance(order_id, bool)
        or not isinstance(order_id, int)
        or order_id < 1
    ):
        raise ValidationError({"order_id": "Must be a positive integer."})


def _lock_customer_order(*, order_id, customer):
    if not getattr(customer, "is_authenticated", False):
        raise PermissionDenied("Authentication is required for order stock movements.")
    _validate_order_id(order_id)

    from orders.models import Order

    order = (
        Order.objects.select_for_update()
        .filter(pk=order_id, customer_id=customer.pk)
        .first()
    )
    if order is None:
        raise Http404("Order not found.")
    return order


def _lock_order_items(order):
    from orders.models import OrderItem

    items = list(
        OrderItem.objects.select_for_update()
        .filter(order=order)
        .order_by("product_id", "pk")
    )
    if not items:
        raise ValidationError({"order": "The order has no items."})

    product_ids = [item.product_id for item in items]
    if len(set(product_ids)) != len(product_ids):
        raise ValidationError(
            {"order": "An order cannot contain duplicate product items."}
        )
    for item in items:
        if (
            isinstance(item.quantity, bool)
            or not isinstance(item.quantity, int)
            or item.quantity < 1
        ):
            raise ValidationError(
                {"quantity": "Order item quantities must be positive integers."}
            )
    return items


def _lock_order_products(items, *, require_active):
    product_ids = [item.product_id for item in items]
    products = list(
        Product.objects.select_for_update()
        .select_related("category")
        .filter(pk__in=product_ids)
        .order_by("pk")
    )
    products_by_id = {product.pk: product for product in products}
    if len(products_by_id) != len(product_ids):
        raise ValidationError(
            {"product": "An order item references a missing product."}
        )
    if require_active and any(
        not product.is_active or not product.category.is_active
        for product in products
    ):
        raise ValidationError(
            {"product": "The order contains an inactive product."}
        )
    return products_by_id


def _lock_order_inventory_movements(order, transaction_types):
    return list(
        InventoryTransaction.objects.select_for_update()
        .filter(
            order=order,
            transaction_type__in=transaction_types,
        )
        .order_by("product_id", "transaction_type", "pk")
    )


@transaction.atomic
def deduct_stock_for_order(*, order_id, customer):
    from orders.models import Order

    order = _lock_customer_order(order_id=order_id, customer=customer)
    if order.order_status != Order.Status.PENDING:
        raise ValidationError(
            {"order_status": "Only pending orders can have stock deducted."}
        )

    existing_movements = _lock_order_inventory_movements(
        order,
        (
            InventoryTransactionType.ORDER_DEDUCTED,
            InventoryTransactionType.ORDER_CANCELLED,
        ),
    )
    if existing_movements:
        raise ValidationError(
            {"order": "Stock has already been moved for this order."}
        )

    items = _lock_order_items(order)
    products_by_id = _lock_order_products(items, require_active=True)
    for item in items:
        product = products_by_id[item.product_id]
        product_measurement_snapshot = (
            product.measurement_type,
            product.base_unit,
            product.package_size_quantity,
            product.package_size_unit,
        )
        item_measurement_snapshot = (
            item.measurement_type,
            item.base_unit,
            item.package_size_quantity,
            item.package_size_unit,
        )
        if product.measurement_type is not None and not product.stock_unit_verified:
            raise ValidationError(
                {
                    "product": (
                        "Stock units must be verified before deducting stock "
                        "for this measured order."
                    )
                }
            )
        if item_measurement_snapshot != product_measurement_snapshot:
            raise ValidationError(
                {
                    "product": (
                        "The order item's measurement snapshot does not match "
                        "the current product configuration."
                    )
                }
            )
        if product.stock_quantity < item.quantity:
            raise ValidationError(
                {
                    "quantity": (
                        f"Insufficient stock for product {product.pk}."
                    )
                }
            )

    movements = []
    for item in items:
        product = products_by_id[item.product_id]
        movements.append(
            _apply_stock_change_with_ledger(
                product=product,
                expected_previous_stock=product.stock_quantity,
                new_stock=product.stock_quantity - item.quantity,
                transaction_type=InventoryTransactionType.ORDER_DEDUCTED,
                quantity=item.quantity,
                reason="Customer order checkout",
                actor=customer,
                actor_type=InventoryActorType.CUSTOMER,
                source=InventorySource.ORDER_CHECKOUT,
                order=order,
            )
        )
    return movements


@transaction.atomic
def restore_stock_for_cancelled_order(*, order_id, customer):
    from orders.models import Order

    order = _lock_customer_order(order_id=order_id, customer=customer)
    if order.order_status != Order.Status.CANCELLED:
        raise ValidationError(
            {"order_status": "Only cancelled orders can have stock restored."}
        )

    items = _lock_order_items(order)
    products_by_id = _lock_order_products(items, require_active=False)
    deductions = _lock_order_inventory_movements(
        order,
        (InventoryTransactionType.ORDER_DEDUCTED,),
    )
    restorations = _lock_order_inventory_movements(
        order,
        (InventoryTransactionType.ORDER_CANCELLED,),
    )
    if restorations:
        raise ValidationError(
            {"order": "Stock has already been restored for this order."}
        )

    deductions_by_product = {
        movement.product_id: movement
        for movement in deductions
    }
    if (
        len(deductions_by_product) != len(deductions)
        or set(deductions_by_product) != set(products_by_id)
    ):
        raise ValidationError(
            {"order": "Matching checkout stock deductions were not found."}
        )

    for item in items:
        deduction = deductions_by_product[item.product_id]
        if (
            deduction.quantity != item.quantity
            or deduction.source != InventorySource.ORDER_CHECKOUT
            or deduction.actor_type != InventoryActorType.CUSTOMER
            or deduction.actor_id != customer.pk
        ):
            raise ValidationError(
                {"order": "The checkout stock ledger does not match the order."}
            )

    movements = []
    for item in items:
        product = products_by_id[item.product_id]
        deduction = deductions_by_product[item.product_id]
        movements.append(
            _apply_stock_change_with_ledger(
                product=product,
                expected_previous_stock=product.stock_quantity,
                new_stock=product.stock_quantity + deduction.quantity,
                transaction_type=InventoryTransactionType.ORDER_CANCELLED,
                quantity=deduction.quantity,
                reason="Customer order cancellation",
                actor=customer,
                actor_type=InventoryActorType.CUSTOMER,
                source=InventorySource.ORDER_CANCELLATION,
                order=order,
            )
        )
    return movements


@transaction.atomic
def create_product(*, validated_data, actor):
    if (
        not getattr(actor, "is_authenticated", False)
        or not actor.has_perm("products.add_product")
    ):
        raise PermissionDenied("You do not have permission to add products.")

    product_data = dict(validated_data)
    initial_stock = product_data.pop("initial_stock", 0)

    if "stock_quantity" in product_data:
        raise ValidationError(
            {"stock_quantity": "Stock must be set through the inventory workflow."}
        )

    untrusted_fields = {
        "actor",
        "actor_type",
        "source",
        "transaction_type",
        "order",
        "quantity",
        "previous_stock",
        "new_stock",
        "reason",
        "principal_key",
        "idempotency_key",
        "fingerprint_version",
        "request_fingerprint",
    }
    supplied_untrusted_fields = untrusted_fields.intersection(product_data)
    if supplied_untrusted_fields:
        raise ValidationError(
            {
                field: ["This field is controlled by the product service."]
                for field in sorted(supplied_untrusted_fields)
            }
        )

    if (
        isinstance(initial_stock, bool)
        or not isinstance(initial_stock, int)
        or initial_stock < 0
    ):
        raise ValidationError(
            {"initial_stock": "Initial stock must be a non-negative integer."}
        )

    category_value = product_data.get("category")
    category_id = getattr(category_value, "pk", category_value)
    if category_id is None:
        raise ValidationError({"category": "A category is required."})
    try:
        product_data["category"] = Category.objects.select_for_update().get(
            pk=category_id,
            is_active=True,
        )
    except Category.DoesNotExist as exc:
        raise ValidationError(
            {"category": "The selected category does not exist or is inactive."}
        ) from exc

    product = Product(**product_data, stock_quantity=0)
    product.save()

    if initial_stock > 0:
        _apply_stock_change_with_ledger(
            product=product,
            expected_previous_stock=0,
            new_stock=initial_stock,
            transaction_type=InventoryTransactionType.STOCK_IN,
            quantity=initial_stock,
            reason="Initial product stock",
            actor=actor,
            actor_type=InventoryActorType.ADMIN,
            source=InventorySource.PRODUCT_CREATE,
        )

    return product


_STOCK_ADJUSTMENT_TYPES = {
    InventoryTransactionType.STOCK_IN,
    InventoryTransactionType.STOCK_OUT,
    InventoryTransactionType.ADMIN_ADJUSTMENT,
}


class IdempotencyConflict(Exception):
    """Raised when an idempotency key is reused for a different request."""


def _is_idempotency_unique_violation(error):
    if connection.vendor != "mysql":
        return False

    cause = error.__cause__
    error_args = getattr(cause, "args", ())
    if not error_args or error_args[0] != 1062:
        return False

    key_match = re.search(
        r"\bfor key\s+(['`\"])(.*?)\1",
        str(cause),
        re.IGNORECASE,
    )
    if key_match is None:
        return False
    key_reference = key_match.group(2).strip()
    key_name = key_reference.rsplit(".", 1)[-1].strip("'`\"")
    return key_name == "inv_tx_product_idempotency_unique"


def _validate_stock_adjustment_input(
    *,
    transaction_type,
    reason,
    quantity,
    actual_stock,
):
    if not isinstance(transaction_type, str):
        raise ValidationError(
            {"transaction_type": "Unsupported stock adjustment type."}
        )
    if transaction_type not in _STOCK_ADJUSTMENT_TYPES:
        raise ValidationError(
            {"transaction_type": "Unsupported stock adjustment type."}
        )
    if not isinstance(reason, str) or not reason.strip():
        raise ValidationError({"reason": "A reason is required."})

    if transaction_type == InventoryTransactionType.ADMIN_ADJUSTMENT:
        if quantity is not None:
            raise ValidationError(
                {"quantity": "Use actual_stock for ADMIN_ADJUSTMENT."}
            )
        if (
            isinstance(actual_stock, bool)
            or not isinstance(actual_stock, int)
            or actual_stock < 0
        ):
            raise ValidationError(
                {"actual_stock": "Must be a non-negative integer."}
            )
        return

    if actual_stock is not None:
        raise ValidationError(
            {"actual_stock": "Only ADMIN_ADJUSTMENT accepts actual_stock."}
        )
    if (
        isinstance(quantity, bool)
        or not isinstance(quantity, int)
        or quantity <= 0
    ):
        raise ValidationError(
            {"quantity": "Must be a positive integer."}
        )


def _return_existing_admin_transaction(
    *,
    existing_transaction,
    fingerprint_payload,
):
    incoming_fingerprint = fingerprint_for_retry(
        payload=fingerprint_payload,
        stored_fingerprint_version=existing_transaction.fingerprint_version,
    )
    if incoming_fingerprint != existing_transaction.request_fingerprint:
        raise IdempotencyConflict(
            "The idempotency key was already used for a different request."
        )
    return existing_transaction


@transaction.atomic(durable=True)
def _adjust_stock_for_admin_atomically(
    *,
    product_id,
    transaction_type,
    reason,
    actor,
    principal_key,
    idempotency_key,
    fingerprint_payload,
    quantity,
    actual_stock,
    verify_stock_units=False,
):
    if not isinstance(verify_stock_units, bool):
        raise ValidationError({"verify_stock_units": "Must be a boolean."})
    if verify_stock_units:
        raise ValidationError({"verify_stock_units": "Stock units can only be verified through the physical stock-count workflow."})

    product = Product.objects.select_for_update().get(pk=product_id)
    existing_transaction = (
        InventoryTransaction.objects.select_for_update()
        .filter(
            product_id=product_id,
            principal_key=principal_key,
            idempotency_key=idempotency_key,
        )
        .first()
    )
    if existing_transaction is not None:
        return _return_existing_admin_transaction(
            existing_transaction=existing_transaction,
            fingerprint_payload=fingerprint_payload,
        )

    fingerprint_version, request_fingerprint = fingerprint_new_request(
        payload=fingerprint_payload
    )
    previous_stock = product.stock_quantity
    if transaction_type == InventoryTransactionType.STOCK_IN:
        transaction_quantity = quantity
        new_stock = previous_stock + quantity
    elif transaction_type == InventoryTransactionType.STOCK_OUT:
        transaction_quantity = quantity
        new_stock = previous_stock - quantity
        if new_stock < 0:
            raise ValidationError(
                {"quantity": "Stock cannot be reduced below zero."}
            )
    else:
        difference = actual_stock - previous_stock
        if difference == 0:
            raise ValidationError(
                {"actual_stock": "Stock is already at the supplied value."}
            )
        transaction_quantity = abs(difference)
        new_stock = actual_stock

    return _apply_stock_change_with_ledger(
        product=product,
        expected_previous_stock=previous_stock,
        new_stock=new_stock,
        transaction_type=transaction_type,
        quantity=transaction_quantity,
        reason=reason,
        actor=actor,
        actor_type=InventoryActorType.ADMIN,
        source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
        principal_key=principal_key,
        idempotency_key=idempotency_key,
        fingerprint_version=fingerprint_version,
        request_fingerprint=request_fingerprint,
        fingerprint_payload=fingerprint_payload,
    )


@transaction.atomic(durable=True)
def _get_admin_idempotency_race_winner(
    *,
    product_id,
    principal_key,
    idempotency_key,
):
    return (
        InventoryTransaction.objects.select_for_update()
        .filter(
            product_id=product_id,
            principal_key=principal_key,
            idempotency_key=idempotency_key,
        )
        .first()
    )


def adjust_stock_for_admin(
    *,
    product_id,
    transaction_type,
    reason,
    actor,
    idempotency_token,
    quantity=None,
    actual_stock=None,
    verify_stock_units=False,
):
    principal_key = principal_key_for_admin(actor=actor)
    if not isinstance(verify_stock_units, bool):
        raise ValidationError({"verify_stock_units": "Must be a boolean."})
    if verify_stock_units:
        raise ValidationError({"verify_stock_units": "Stock units can only be verified through the physical stock-count workflow."})

    _validate_stock_adjustment_input(
        transaction_type=transaction_type,
        reason=reason,
        quantity=quantity,
        actual_stock=actual_stock,
    )
    if (
        isinstance(product_id, bool)
        or not isinstance(product_id, int)
        or product_id <= 0
    ):
        raise ValidationError(
            {"product_id": "Must be a positive integer."}
        )

    try:
        transaction_type = InventoryTransactionType(transaction_type)
    except ValueError as exc:
        raise ValidationError(
            {"transaction_type": "Unsupported stock adjustment type."}
        ) from exc

    try:
        idempotency_key = validate_idempotency_token(idempotency_token)
    except IdempotencyInputError as exc:
        raise ValidationError({"idempotency_key": str(exc)}) from exc
    fingerprint_payload = {
        "product_id": product_id,
        "transaction_type": transaction_type.value,
        "reason": reason,
    }
    if transaction_type == InventoryTransactionType.ADMIN_ADJUSTMENT:
        fingerprint_payload["actual_stock"] = actual_stock
    else:
        fingerprint_payload["quantity"] = quantity

    try:
        return _adjust_stock_for_admin_atomically(
            product_id=product_id,
            transaction_type=transaction_type,
            reason=reason,
            actor=actor,
            principal_key=principal_key,
            idempotency_key=idempotency_key,
            fingerprint_payload=fingerprint_payload,
            quantity=quantity,
            actual_stock=actual_stock,
            verify_stock_units=verify_stock_units,
        )
    except IntegrityError as integrity_error:
        if not _is_idempotency_unique_violation(integrity_error):
            raise
        winning_transaction = _get_admin_idempotency_race_winner(
            product_id=product_id,
            principal_key=principal_key,
            idempotency_key=idempotency_key,
        )
        if winning_transaction is None:
            raise
        return _return_existing_admin_transaction(
            existing_transaction=winning_transaction,
            fingerprint_payload=fingerprint_payload,
        )


def adjust_stock_for_system(
    *,
    product_id,
    transaction_type,
    reason,
    quantity=None,
    actual_stock=None,
    idempotency_token=None,
):
    _validate_stock_adjustment_input(
        transaction_type=transaction_type,
        reason=reason,
        quantity=quantity,
        actual_stock=actual_stock,
    )
    if idempotency_token is not None and (
        not isinstance(idempotency_token, str) or not idempotency_token.strip()
    ):
        raise ValidationError(
            {"idempotency_key": "The idempotency token must not be empty."}
        )

    raise ImproperlyConfigured(
        "SYSTEM stock adjustment is disabled until a trusted backend caller "
        "and server-side idempotency infrastructure are implemented."
    )
