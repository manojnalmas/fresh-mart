import hashlib
import json
import uuid
from collections.abc import Mapping
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404

from products.idempotency import IdempotencyInputError, validate_idempotency_token

from .models import DeliveryAddress


_ADDRESS_FIELDS = frozenset(
    {
        "recipient_name",
        "phone_number",
        "address_line1",
        "address_line2",
        "city",
        "state",
        "postal_code",
        "country",
        "landmark",
        "is_default",
    }
)


def _create_checkout_fingerprint(*, delivery_address_id, cart_items):
    def validate_positive_integer(value, field_name):
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < 1
        ):
            raise ValidationError(
                {field_name: "Must be a positive integer."}
            )

    validate_positive_integer(delivery_address_id, "delivery_address_id")

    try:
        cart_items = list(cart_items)
    except TypeError as exc:
        raise ValidationError(
            {"cart_items": "Must be a list of product IDs and quantities."}
        ) from exc

    fingerprint_items = []
    seen_product_ids = set()
    for item in cart_items:
        if not isinstance(item, Mapping):
            raise ValidationError(
                {"cart_items": "Each item must include product_id and quantity."}
            )

        product_id = item.get("product_id")
        quantity = item.get("quantity")
        validate_positive_integer(product_id, "product_id")
        validate_positive_integer(quantity, "quantity")
        if product_id in seen_product_ids:
            raise ValidationError(
                {"cart_items": "Product IDs must be unique."}
            )
        seen_product_ids.add(product_id)
        fingerprint_items.append(
            {"product_id": product_id, "quantity": quantity}
        )

    fingerprint_items.sort(key=lambda item: item["product_id"])
    payload = {
        "delivery_address_id": delivery_address_id,
        "items": fingerprint_items,
    }
    canonical_json = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


@transaction.atomic
def create_order_from_cart(*, customer, delivery_address_id, idempotency_key):
    from cart.models import Cart, CartItem
    from cart.services import clear_cart
    from orders.models import Order, OrderItem
    from products.models import Product
    from products.services import deduct_stock_for_order

    if not getattr(customer, "is_authenticated", False):
        raise PermissionDenied("Authentication is required to place an order.")

    try:
        encoded_idempotency_key = validate_idempotency_token(idempotency_key)
    except IdempotencyInputError as exc:
        raise ValidationError({"idempotency_key": str(exc)}) from exc

    locked_customer = _lock_customer(customer)

    existing_order = (
        Order.objects.select_for_update()
        .filter(
            customer=locked_customer,
            idempotency_key=encoded_idempotency_key,
        )
        .first()
    )
    if existing_order is not None:
        delivery_address_id = _validate_address_id(delivery_address_id)
        if existing_order.fingerprint_version != 1:
            raise ValidationError(
                {"idempotency_key": "This fingerprint version is not supported."}
            )
        if existing_order.delivery_address_id is None:
            raise ValidationError(
                {
                    "delivery_address_id": (
                        "The original address was deleted, so this retry "
                        "cannot be verified."
                    )
                }
            )
        if existing_order.delivery_address_id != delivery_address_id:
            raise ValidationError(
                {"idempotency_key": "This key was used for a different request."}
            )

        cart = (
            Cart.objects.select_for_update()
            .filter(user=locked_customer)
            .first()
        )
        current_cart_items = (
            list(
                CartItem.objects.select_for_update()
                .filter(cart=cart)
                .order_by("pk")
            )
            if cart is not None
            else []
        )
        if current_cart_items:
            current_fingerprint_items = [
                {
                    "product_id": item.product_id,
                    "quantity": item.quantity,
                }
                for item in current_cart_items
            ]
            current_fingerprint = _create_checkout_fingerprint(
                delivery_address_id=delivery_address_id,
                cart_items=current_fingerprint_items,
            )
            if current_fingerprint != existing_order.request_fingerprint:
                raise ValidationError(
                    {
                        "idempotency_key": (
                            "This key was used for a different request."
                        )
                    }
                )
        return existing_order

    delivery_address_id = _validate_address_id(delivery_address_id)
    address = (
        DeliveryAddress.objects.select_for_update()
        .filter(pk=delivery_address_id, user=locked_customer)
        .first()
    )
    if address is None:
        raise Http404("Delivery address not found.")

    cart = (
        Cart.objects.select_for_update()
        .filter(user=locked_customer)
        .first()
    )
    if cart is None:
        raise ValidationError({"cart": "The cart is empty."})

    cart_items = list(
        CartItem.objects.select_for_update()
        .filter(cart=cart)
        .order_by("pk")
    )
    if not cart_items:
        raise ValidationError({"cart": "The cart is empty."})

    for item in cart_items:
        if (
            isinstance(item.quantity, bool)
            or not isinstance(item.quantity, int)
            or item.quantity < 1
        ):
            raise ValidationError(
                {"quantity": "Cart item quantities must be positive integers."}
            )

    product_ids = sorted({item.product_id for item in cart_items})
    if len(product_ids) != len(cart_items):
        raise ValidationError(
            {"cart": "The cart cannot contain duplicate product items."}
        )

    products = list(
        Product.objects.select_for_update()
        .select_related("category")
        .filter(pk__in=product_ids)
        .order_by("pk")
    )
    products_by_id = {product.pk: product for product in products}
    if len(products_by_id) != len(product_ids):
        raise ValidationError(
            {"product": "A cart item references a missing product."}
        )

    for item in cart_items:
        product = products_by_id[item.product_id]
        if not product.is_active or not product.category.is_active:
            raise ValidationError(
                {"product": f"Product {product.pk} is not available."}
            )
        if product.stock_quantity < item.quantity:
            raise ValidationError(
                {"quantity": f"Insufficient stock for product {product.pk}."}
            )

    fingerprint_items = [
        {
            "product_id": item.product_id,
            "quantity": item.quantity,
        }
        for item in cart_items
    ]
    request_fingerprint = _create_checkout_fingerprint(
        delivery_address_id=address.pk,
        cart_items=fingerprint_items,
    )

    subtotal = sum(
        (
            products_by_id[item.product_id].price * item.quantity
            for item in cart_items
        ),
        Decimal("0.00"),
    )
    shipping_amount = (
        Decimal("40.00")
        if subtotal < Decimal("499.00")
        else Decimal("0.00")
    )
    tax_amount = Decimal("0.00")
    discount_amount = Decimal("0.00")
    total_amount = subtotal + shipping_amount + tax_amount - discount_amount

    order = Order.objects.create(
        order_number=uuid.uuid4().hex.upper(),
        customer=locked_customer,
        delivery_address=address,
        delivery_recipient_name=address.recipient_name,
        delivery_phone_number=address.phone_number,
        delivery_address_line1=address.address_line1,
        delivery_address_line2=address.address_line2,
        delivery_city=address.city,
        delivery_state=address.state,
        delivery_postal_code=address.postal_code,
        delivery_country=address.country,
        delivery_landmark=address.landmark,
        subtotal=subtotal,
        shipping_amount=shipping_amount,
        tax_amount=tax_amount,
        discount_amount=discount_amount,
        total_amount=total_amount,
        payment_method=Order.PaymentMethod.COD,
        payment_status=Order.PaymentStatus.PENDING,
        order_status=Order.Status.PENDING,
        idempotency_key=encoded_idempotency_key,
        fingerprint_version=1,
        request_fingerprint=request_fingerprint,
    )

    for item in cart_items:
        product = products_by_id[item.product_id]
        line_total = product.price * item.quantity
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            product_sku=product.sku,
            unit_price=product.price,
            quantity=item.quantity,
            line_total=line_total,
        )

    deduct_stock_for_order(order_id=order.pk, customer=locked_customer)
    clear_cart(user=locked_customer)
    return order


@transaction.atomic
def cancel_order(*, order_id, customer):
    from .models import Order, OrderAuditLog
    from products.services import restore_stock_for_cancelled_order

    if not getattr(customer, "is_authenticated", False):
        raise PermissionDenied("Authentication is required to cancel an order.")

    order = (
        Order.objects.select_for_update()
        .filter(pk=order_id, customer=customer)
        .first()
    )
    if order is None:
        raise Http404("Order not found.")

    if order.order_status not in (
        Order.Status.PENDING,
        Order.Status.CONFIRMED,
    ):
        raise ValidationError(
            {
                "order_status": (
                    "Only pending or confirmed orders can be cancelled."
                )
            }
        )

    previous_status = order.order_status
    order.order_status = Order.Status.CANCELLED
    order.save(update_fields=("order_status", "updated_at"))

    OrderAuditLog.objects.create(
        order=order,
        change_type=OrderAuditLog.ChangeType.ORDER_STATUS,
        previous_value=previous_status,
        new_value=Order.Status.CANCELLED,
        actor=customer,
        actor_type=OrderAuditLog.ActorType.CUSTOMER,
        reason="CUSTOMER_CANCELLATION",
    )

    restore_stock_for_cancelled_order(
        order_id=order.pk,
        customer=customer,
    )
    return order


@transaction.atomic
def update_order_status(*, order_id, admin, new_status):
    from .models import Order, OrderAuditLog

    has_perm = getattr(admin, "has_perm", None)
    if (
        not getattr(admin, "is_authenticated", False)
        or not getattr(admin, "is_staff", False)
        or not callable(has_perm)
        or not has_perm("orders.change_order")
    ):
        raise PermissionDenied(
            "Only authorized staff can update order status."
        )

    order = (
        Order.objects.select_for_update()
        .filter(pk=order_id)
        .first()
    )
    if order is None:
        raise Http404("Order not found.")

    allowed_transitions = {
        Order.Status.PENDING: (Order.Status.CONFIRMED,),
        Order.Status.CONFIRMED: (Order.Status.SHIPPED,),
        Order.Status.SHIPPED: (Order.Status.DELIVERED,),
    }
    if new_status not in allowed_transitions.get(order.order_status, ()):
        raise ValidationError(
            {"order_status": "This order status transition is not allowed."}
        )

    previous_status = order.order_status
    order.order_status = new_status
    order.save(update_fields=("order_status", "updated_at"))

    OrderAuditLog.objects.create(
        order=order,
        change_type=OrderAuditLog.ChangeType.ORDER_STATUS,
        previous_value=previous_status,
        new_value=new_status,
        actor=admin,
        actor_type=OrderAuditLog.ActorType.ADMIN,
        reason="ADMIN_STATUS_UPDATE",
    )
    return order


def _require_authenticated_user(user):
    if not getattr(user, "is_authenticated", False):
        raise PermissionDenied(
            "Authentication is required to manage delivery addresses."
        )


def _validate_address_id(address_id):
    if isinstance(address_id, str):
        address_id = address_id.strip()
        if not address_id.isdecimal():
            raise ValidationError(
                {"address_id": "Must be a positive integer."}
            )
        address_id = int(address_id)
    elif isinstance(address_id, bool) or not isinstance(address_id, int):
        raise ValidationError({"address_id": "Must be a positive integer."})

    if address_id < 1:
        raise ValidationError({"address_id": "Must be a positive integer."})
    return address_id


def _validate_address_data(validated_data):
    if not isinstance(validated_data, Mapping):
        raise ValidationError({"detail": "Address data must be an object."})

    invalid_fields = set(validated_data) - _ADDRESS_FIELDS
    if invalid_fields:
        raise ValidationError(
            {
                field: "This field cannot be set through the address service."
                for field in sorted(invalid_fields)
            }
        )
    return dict(validated_data)


def _lock_customer(user):
    return get_user_model().objects.select_for_update().get(pk=user.pk)


def _lock_customer_addresses(user):
    return list(
        DeliveryAddress.objects.select_for_update()
        .filter(user=user)
        .order_by("created_at", "pk")
    )


def _get_locked_address(addresses, address_id):
    address = next(
        (item for item in addresses if item.pk == address_id),
        None,
    )
    if address is None:
        raise Http404("Delivery address not found.")
    return address


def _clear_default_flags(addresses, *, keep_address=None):
    for existing in addresses:
        if (
            existing.is_default
            and (
                keep_address is None
                or existing.pk != keep_address.pk
            )
        ):
            existing.is_default = False
            existing.save(update_fields=("is_default", "updated_at"))


def _make_default(address, addresses):
    _clear_default_flags(addresses, keep_address=address)
    if not address.is_default:
        address.is_default = True
        address.save(update_fields=("is_default", "updated_at"))
    return address


def create_delivery_address(*, user, validated_data):
    _require_authenticated_user(user)
    address_data = _validate_address_data(validated_data)

    with transaction.atomic():
        customer = _lock_customer(user)
        addresses = _lock_customer_addresses(customer)
        if address_data.get("is_default", False):
            _clear_default_flags(addresses)
        return DeliveryAddress.objects.create(user=customer, **address_data)


def update_delivery_address(*, user, address_id, validated_data):
    _require_authenticated_user(user)
    address_id = _validate_address_id(address_id)
    address_data = _validate_address_data(validated_data)

    with transaction.atomic():
        customer = _lock_customer(user)
        addresses = _lock_customer_addresses(customer)
        address = _get_locked_address(addresses, address_id)

        for field, value in address_data.items():
            setattr(address, field, value)

        if address.is_default:
            _clear_default_flags(addresses, keep_address=address)
        address.save()
        return address


def delete_delivery_address(*, user, address_id):
    _require_authenticated_user(user)
    address_id = _validate_address_id(address_id)

    with transaction.atomic():
        customer = _lock_customer(user)
        addresses = _lock_customer_addresses(customer)
        address = _get_locked_address(addresses, address_id)
        was_default = address.is_default
        remaining_addresses = [
            item for item in addresses if item.pk != address.pk
        ]

        address.delete()
        if was_default and remaining_addresses:
            _make_default(remaining_addresses[0], remaining_addresses)


def set_default_delivery_address(*, user, address_id):
    _require_authenticated_user(user)
    address_id = _validate_address_id(address_id)

    with transaction.atomic():
        customer = _lock_customer(user)
        addresses = _lock_customer_addresses(customer)
        address = _get_locked_address(addresses, address_id)
        return _make_default(address, addresses)
