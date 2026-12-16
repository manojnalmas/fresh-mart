from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Prefetch
from django.http import Http404

from products.models import Product

from .models import Cart, CartItem


_MEASUREMENT_FIELDS = (
    "measurement_type",
    "base_unit",
    "price_per_base_unit",
    "minimum_quantity",
    "quantity_step",
    "package_size_quantity",
    "package_size_unit",
    "currency",
)
_MEASUREMENT_UNITS = {
    "WEIGHT": "g",
    "VOLUME": "ml",
    "COUNT": "pc",
    "PACKAGE": "pack",
}
_PACKAGE_SIZE_UNITS = frozenset(("g", "ml", "pc"))


def _require_authenticated_user(user):
    if not getattr(user, "is_authenticated", False):
        raise PermissionDenied("Authentication is required to access a cart.")


def _validate_positive_integer(value, field):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValidationError({field: "Must be a positive integer."})


def get_product_measurement_configuration(product):
    configuration = {
        field: getattr(product, field)
        for field in _MEASUREMENT_FIELDS
    }
    if all(value is None for value in configuration.values()):
        return None

    measurement_type = configuration["measurement_type"]
    base_unit = configuration["base_unit"]
    price = configuration["price_per_base_unit"]
    minimum_quantity = configuration["minimum_quantity"]
    quantity_step = configuration["quantity_step"]
    package_size_quantity = configuration["package_size_quantity"]
    package_size_unit = configuration["package_size_unit"]
    currency = configuration["currency"]

    if (
        measurement_type not in _MEASUREMENT_UNITS
        or base_unit != _MEASUREMENT_UNITS[measurement_type]
        or not isinstance(price, Decimal)
        or not price.is_finite()
        or price <= 0
        or isinstance(minimum_quantity, bool)
        or not isinstance(minimum_quantity, int)
        or minimum_quantity < 1
        or isinstance(quantity_step, bool)
        or not isinstance(quantity_step, int)
        or quantity_step < 1
        or currency != "INR"
    ):
        raise ValidationError(
            {"product": "The product measurement configuration is invalid."}
        )

    if measurement_type == "PACKAGE":
        if (
            isinstance(package_size_quantity, bool)
            or not isinstance(package_size_quantity, int)
            or package_size_quantity < 1
            or package_size_unit not in _PACKAGE_SIZE_UNITS
        ):
            raise ValidationError(
                {"product": "The product package configuration is invalid."}
            )
    elif package_size_quantity is not None or package_size_unit is not None:
        raise ValidationError(
            {"product": "Non-package products cannot have package details."}
        )

    return configuration


def get_cart_item_unit_price(item):
    configuration = get_cart_item_measurement_configuration(item)
    if configuration is None:
        return item.product.price
    return configuration["price_per_base_unit"]


def calculate_cart_line_total(item):
    _validate_positive_integer(item.quantity, "quantity")
    unit_price = get_cart_item_unit_price(item)
    return (unit_price * Decimal(item.quantity)).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )


def _validate_configured_quantity(quantity, configuration):
    _validate_positive_integer(quantity, "quantity")
    minimum_quantity = configuration["minimum_quantity"]
    quantity_step = configuration["quantity_step"]
    if quantity < minimum_quantity:
        raise ValidationError(
            {
                "quantity": (
                    "Quantity must be at least {}.".format(minimum_quantity)
                )
            }
        )
    if (quantity - minimum_quantity) % quantity_step:
        raise ValidationError(
            {
                "quantity": (
                    "Quantity must increase from the minimum by steps of "
                    "{}.".format(quantity_step)
                )
            }
        )


def _validate_cart_item_measurement(item, configuration):
    expected_snapshot = (
        (None, None)
        if configuration is None
        else (
            configuration["measurement_type"],
            configuration["base_unit"],
        )
    )
    if (item.measurement_type, item.base_unit) != expected_snapshot:
        raise ValidationError(
            {
                "product": (
                    "The cart item's measurement snapshot conflicts with "
                    "the current product configuration."
                )
            }
        )


def get_cart_item_measurement_configuration(item):
    configuration = get_product_measurement_configuration(item.product)
    _validate_cart_item_measurement(item, configuration)
    return configuration


def _validate_available_stock(product, quantity, configuration):
    if configuration is not None and not product.stock_unit_verified:
        raise ValidationError(
            {
                "product": (
                    "Stock units must be verified before purchasing this "
                    "measured product."
                )
            }
        )
    if quantity > product.stock_quantity:
        raise ValidationError(
            {"quantity": "Requested quantity exceeds available stock."}
        )


def _get_active_product_for_update(product_id):
    product = (
        Product.objects.select_for_update()
        .select_related("category")
        .filter(
            pk=product_id,
            is_active=True,
            category__is_active=True,
        )
        .first()
    )
    if product is None:
        raise Http404("The product is not available.")
    return product


def _lock_cart_items(cart):
    return list(
        CartItem.objects.select_for_update()
        .filter(cart=cart)
        .order_by("pk")
    )


def _touch_cart(cart):
    cart.save(update_fields=("updated_at",))


def get_cart_for_user(user):
    _require_authenticated_user(user)
    items = CartItem.objects.select_related(
        "product",
        "product__category",
    ).order_by("pk")
    return (
        Cart.objects.filter(user=user)
        .prefetch_related(Prefetch("items", queryset=items))
        .first()
    )


def add_cart_item(*, user, product_id, quantity=1):
    _require_authenticated_user(user)
    _validate_positive_integer(product_id, "product_id")
    _validate_positive_integer(quantity, "quantity")

    try:
        with transaction.atomic():
            cart, _ = Cart.objects.select_for_update().get_or_create(user=user)
            items = _lock_cart_items(cart)
            product = _get_active_product_for_update(product_id)
            item = next(
                (cart_item for cart_item in items
                 if cart_item.product_id == product.pk),
                None,
            )
            configuration = get_product_measurement_configuration(product)
            if item is not None:
                _validate_cart_item_measurement(item, configuration)
                if configuration is not None:
                    _validate_configured_quantity(item.quantity, configuration)
                    if quantity % configuration["quantity_step"]:
                        raise ValidationError(
                            {
                                "quantity": (
                                    "Added quantity must follow steps of "
                                    "{}.".format(
                                        configuration["quantity_step"]
                                    )
                                )
                            }
                        )

            new_quantity = quantity + (item.quantity if item is not None else 0)
            if configuration is not None:
                _validate_configured_quantity(new_quantity, configuration)
            _validate_available_stock(product, new_quantity, configuration)

            if item is None:
                item = CartItem(
                    cart=cart,
                    product=product,
                    quantity=new_quantity,
                    measurement_type=(
                        configuration["measurement_type"]
                        if configuration is not None
                        else None
                    ),
                    base_unit=(
                        configuration["base_unit"]
                        if configuration is not None
                        else None
                    ),
                )
                item.save()
                created = True
            else:
                item.quantity = new_quantity
                item.save(update_fields=("quantity", "updated_at"))
                created = False

            _touch_cart(cart)
            return item, created
    except IntegrityError as exc:
        raise ValidationError(
            {"detail": "The cart changed concurrently. Please retry the request."}
        ) from exc


def update_cart_item(*, user, item_id, quantity):
    _require_authenticated_user(user)
    _validate_positive_integer(item_id, "item_id")
    _validate_positive_integer(quantity, "quantity")

    with transaction.atomic():
        cart = Cart.objects.select_for_update().filter(user=user).first()
        if cart is None:
            raise Http404("Cart item not found.")

        items = _lock_cart_items(cart)
        item = next((cart_item for cart_item in items if cart_item.pk == item_id), None)
        if item is None:
            raise Http404("Cart item not found.")

        product = _get_active_product_for_update(item.product_id)
        configuration = get_product_measurement_configuration(product)
        _validate_cart_item_measurement(item, configuration)
        if configuration is not None:
            _validate_configured_quantity(quantity, configuration)
        _validate_available_stock(product, quantity, configuration)

        if quantity == item.quantity:
            return item

        item.quantity = quantity
        item.save(update_fields=("quantity", "updated_at"))
        _touch_cart(cart)
        return item


def delete_cart_item(*, user, item_id):
    _require_authenticated_user(user)
    _validate_positive_integer(item_id, "item_id")

    with transaction.atomic():
        cart = Cart.objects.select_for_update().filter(user=user).first()
        if cart is None:
            raise Http404("Cart item not found.")

        items = _lock_cart_items(cart)
        item = next((cart_item for cart_item in items if cart_item.pk == item_id), None)
        if item is None:
            raise Http404("Cart item not found.")

        item.delete()
        _touch_cart(cart)


def clear_cart(*, user):
    _require_authenticated_user(user)

    with transaction.atomic():
        cart = Cart.objects.select_for_update().filter(user=user).first()
        if cart is None:
            return False

        items = _lock_cart_items(cart)
        if not items:
            return False

        for item in items:
            item.delete()
        _touch_cart(cart)
        return True
