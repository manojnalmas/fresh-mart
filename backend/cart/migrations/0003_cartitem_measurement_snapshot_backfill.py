from decimal import Decimal

from django.db import migrations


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
_PACKAGE_SIZE_UNITS = {"g", "ml", "pc"}
_INVALID_CONFIGURATION = object()


def _is_positive_integer(value):
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value > 0
    )


def _product_measurement_snapshot(product):
    values = {
        field: getattr(product, field)
        for field in _MEASUREMENT_FIELDS
    }
    if all(value is None for value in values.values()):
        return None

    measurement_type = values["measurement_type"]
    base_unit = values["base_unit"]
    price = values["price_per_base_unit"]
    if (
        measurement_type not in _MEASUREMENT_UNITS
        or base_unit != _MEASUREMENT_UNITS[measurement_type]
        or not isinstance(price, Decimal)
        or not price.is_finite()
        or price <= 0
        or not _is_positive_integer(values["minimum_quantity"])
        or not _is_positive_integer(values["quantity_step"])
        or values["currency"] != "INR"
    ):
        raise ValueError("measurement configuration is incomplete or invalid")

    if measurement_type == "PACKAGE":
        if (
            not _is_positive_integer(values["package_size_quantity"])
            or values["package_size_unit"] not in _PACKAGE_SIZE_UNITS
        ):
            raise ValueError("package configuration is incomplete or invalid")
    elif (
        values["package_size_quantity"] is not None
        or values["package_size_unit"] is not None
    ):
        raise ValueError("non-package products cannot have package details")

    return measurement_type, base_unit


def _snapshot_backfill_value(cart_item, product_snapshot):
    measurement_type = cart_item.measurement_type
    base_unit = cart_item.base_unit
    if measurement_type is None and base_unit is None:
        if product_snapshot is not None:
            raise ValueError(
                "legacy quantity has no trusted measurement unit for the "
                "configured product"
            )
        return product_snapshot
    if measurement_type is None or base_unit is None:
        raise ValueError("measurement snapshot is incomplete")

    if (
        measurement_type not in _MEASUREMENT_UNITS
        or base_unit != _MEASUREMENT_UNITS[measurement_type]
    ):
        raise ValueError("measurement snapshot is invalid")
    if product_snapshot is None:
        raise ValueError(
            "measurement snapshot conflicts with an unconfigured product"
        )
    if (measurement_type, base_unit) != product_snapshot:
        raise ValueError(
            "measurement snapshot conflicts with the product configuration"
        )
    return None


def backfill_cartitem_measurement_snapshots(apps, schema_editor):
    database_alias = schema_editor.connection.alias
    Product = apps.get_model("products", "Product")
    CartItem = apps.get_model("cart", "CartItem")

    product_snapshots = {}
    errors = []
    for product in Product.objects.using(database_alias).all().order_by("pk"):
        try:
            product_snapshots[product.pk] = _product_measurement_snapshot(
                product
            )
        except ValueError as error:
            product_snapshots[product.pk] = _INVALID_CONFIGURATION
            errors.append(f"Product {product.pk}: {error}.")

    cart_items = list(
        CartItem.objects.using(database_alias).all().order_by("pk")
    )
    for cart_item in cart_items:
        product_snapshot = product_snapshots.get(
            cart_item.product_id,
            _INVALID_CONFIGURATION,
        )
        if product_snapshot is _INVALID_CONFIGURATION:
            if cart_item.product_id not in product_snapshots:
                errors.append(
                    f"CartItem {cart_item.pk}: associated Product "
                    f"{cart_item.product_id} does not exist."
                )
            try:
                _snapshot_backfill_value(cart_item, None)
            except ValueError as error:
                errors.append(
                    f"CartItem {cart_item.pk} for Product "
                    f"{cart_item.product_id}: {error}."
                )
            continue

        try:
                _snapshot_backfill_value(
                cart_item,
                product_snapshot,
            )
        except ValueError as error:
            errors.append(
                f"CartItem {cart_item.pk} for Product "
                f"{cart_item.product_id}: {error}."
            )

    if errors:
        raise RuntimeError(
            "CartItem measurement snapshot backfill aborted:\n- "
            + "\n- ".join(errors)
        )


class Migration(migrations.Migration):
    atomic = True

    dependencies = [
        ("cart", "0002_cartitem_base_unit_cartitem_measurement_type_and_more"),
    ]

    operations = [
        migrations.RunPython(
            backfill_cartitem_measurement_snapshots,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
