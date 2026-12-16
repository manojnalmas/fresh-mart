from decimal import Decimal

from django.db import migrations
from django.db.models import Q
from django.db.migrations.exceptions import IrreversibleError


CONFIGURATION_FIELDS = (
    "measurement_type",
    "base_unit",
    "price_per_base_unit",
    "minimum_quantity",
    "quantity_step",
    "package_size_quantity",
    "package_size_unit",
    "currency",
)

PRODUCT_CONFIGURATIONS = (
    {
        "sku": "FM-FRUITS-FRESH-APPLES",
        "slug": "fruits-fresh-apples",
        "name": "Fresh Apples",
        "category": "Fruits",
        "measurement_type": "WEIGHT",
        "base_unit": "g",
        "price_per_base_unit": Decimal("0.1800"),
        "minimum_quantity": 250,
        "quantity_step": 250,
        "package_size_quantity": None,
        "package_size_unit": None,
        "currency": "INR",
    },
    {
        "sku": "FM-FRUITS-FRESH-ORANGES",
        "slug": "fruits-fresh-oranges",
        "name": "Fresh Oranges",
        "category": "Fruits",
        "measurement_type": "WEIGHT",
        "base_unit": "g",
        "price_per_base_unit": Decimal("0.0800"),
        "minimum_quantity": 250,
        "quantity_step": 250,
        "package_size_quantity": None,
        "package_size_unit": None,
        "currency": "INR",
    },
    {
        "sku": "FM-FRUITS-BANANAS",
        "slug": "fruits-bananas",
        "name": "Bananas",
        "category": "Fruits",
        "measurement_type": "WEIGHT",
        "base_unit": "g",
        "price_per_base_unit": Decimal("0.0400"),
        "minimum_quantity": 250,
        "quantity_step": 250,
        "package_size_quantity": None,
        "package_size_unit": None,
        "currency": "INR",
    },
    {
        "sku": "FM-FRUITS-STRAWBERRIES",
        "slug": "fruits-strawberries",
        "name": "Strawberries",
        "category": "Fruits",
        "measurement_type": "WEIGHT",
        "base_unit": "g",
        "price_per_base_unit": Decimal("0.4000"),
        "minimum_quantity": 250,
        "quantity_step": 250,
        "package_size_quantity": None,
        "package_size_unit": None,
        "currency": "INR",
    },
    {
        "sku": "FM-FRUITS-BLUEBERRIES",
        "slug": "fruits-blueberries",
        "name": "Blueberries",
        "category": "Fruits",
        "measurement_type": "PACKAGE",
        "base_unit": "pack",
        "price_per_base_unit": Decimal("180.0000"),
        "minimum_quantity": 1,
        "quantity_step": 1,
        "package_size_quantity": 125,
        "package_size_unit": "g",
        "currency": "INR",
    },
    {
        "sku": "FM-FRUITS-WATERMELON",
        "slug": "fruits-watermelon",
        "name": "Watermelon",
        "category": "Fruits",
        "measurement_type": "WEIGHT",
        "base_unit": "g",
        "price_per_base_unit": Decimal("0.0300"),
        "minimum_quantity": 500,
        "quantity_step": 500,
        "package_size_quantity": None,
        "package_size_unit": None,
        "currency": "INR",
    },
    {
        "sku": "FM-VEGETABLES-ORGANIC-LETTUCE",
        "slug": "vegetables-organic-lettuce",
        "name": "Organic Lettuce",
        "category": "Vegetables",
        "measurement_type": "COUNT",
        "base_unit": "pc",
        "price_per_base_unit": Decimal("40.0000"),
        "minimum_quantity": 1,
        "quantity_step": 1,
        "package_size_quantity": None,
        "package_size_unit": None,
        "currency": "INR",
    },
    {
        "sku": "FM-VEGETABLES-CARROTS",
        "slug": "vegetables-carrots",
        "name": "Carrots",
        "category": "Vegetables",
        "measurement_type": "WEIGHT",
        "base_unit": "g",
        "price_per_base_unit": Decimal("0.0600"),
        "minimum_quantity": 250,
        "quantity_step": 250,
        "package_size_quantity": None,
        "package_size_unit": None,
        "currency": "INR",
    },
    {
        "sku": "FM-VEGETABLES-BROCCOLI",
        "slug": "vegetables-broccoli",
        "name": "Broccoli",
        "category": "Vegetables",
        "measurement_type": "WEIGHT",
        "base_unit": "g",
        "price_per_base_unit": Decimal("0.1000"),
        "minimum_quantity": 250,
        "quantity_step": 250,
        "package_size_quantity": None,
        "package_size_unit": None,
        "currency": "INR",
    },
    {
        "sku": "FM-VEGETABLES-BELL-PEPPERS",
        "slug": "vegetables-bell-peppers",
        "name": "Bell Peppers",
        "category": "Vegetables",
        "measurement_type": "WEIGHT",
        "base_unit": "g",
        "price_per_base_unit": Decimal("0.1000"),
        "minimum_quantity": 250,
        "quantity_step": 250,
        "package_size_quantity": None,
        "package_size_unit": None,
        "currency": "INR",
    },
    {
        "sku": "FM-VEGETABLES-TOMATOES",
        "slug": "vegetables-tomatoes",
        "name": "Tomatoes",
        "category": "Vegetables",
        "measurement_type": "WEIGHT",
        "base_unit": "g",
        "price_per_base_unit": Decimal("0.0400"),
        "minimum_quantity": 250,
        "quantity_step": 250,
        "package_size_quantity": None,
        "package_size_unit": None,
        "currency": "INR",
    },
    {
        "sku": "FM-VEGETABLES-POTATOES",
        "slug": "vegetables-potatoes",
        "name": "Potatoes",
        "category": "Vegetables",
        "measurement_type": "WEIGHT",
        "base_unit": "g",
        "price_per_base_unit": Decimal("0.0350"),
        "minimum_quantity": 250,
        "quantity_step": 250,
        "package_size_quantity": None,
        "package_size_unit": None,
        "currency": "INR",
    },
    {
        "sku": "FM-DAIRY-MILK-1L",
        "slug": "dairy-milk-1l",
        "name": "Milk (1L)",
        "category": "Dairy",
        "measurement_type": "VOLUME",
        "base_unit": "ml",
        "price_per_base_unit": Decimal("0.0600"),
        "minimum_quantity": 250,
        "quantity_step": 250,
        "package_size_quantity": None,
        "package_size_unit": None,
        "currency": "INR",
    },
    {
        "sku": "FM-DAIRY-CHEDDAR-CHEESE",
        "slug": "dairy-cheddar-cheese",
        "name": "Cheddar Cheese",
        "category": "Dairy",
        "measurement_type": "PACKAGE",
        "base_unit": "pack",
        "price_per_base_unit": Decimal("120.0000"),
        "minimum_quantity": 1,
        "quantity_step": 1,
        "package_size_quantity": 200,
        "package_size_unit": "g",
        "currency": "INR",
    },
    {
        "sku": "FM-DAIRY-YOGURT",
        "slug": "dairy-yogurt",
        "name": "Yogurt",
        "category": "Dairy",
        "measurement_type": "PACKAGE",
        "base_unit": "pack",
        "price_per_base_unit": Decimal("40.0000"),
        "minimum_quantity": 1,
        "quantity_step": 1,
        "package_size_quantity": 400,
        "package_size_unit": "g",
        "currency": "INR",
    },
    {
        "sku": "FM-DAIRY-BUTTER",
        "slug": "dairy-butter",
        "name": "Butter",
        "category": "Dairy",
        "measurement_type": "PACKAGE",
        "base_unit": "pack",
        "price_per_base_unit": Decimal("60.0000"),
        "minimum_quantity": 1,
        "quantity_step": 1,
        "package_size_quantity": 100,
        "package_size_unit": "g",
        "currency": "INR",
    },
    {
        "sku": "FM-DAIRY-EGGS-12PC",
        "slug": "dairy-eggs-12pc",
        "name": "Eggs (12pc)",
        "category": "Dairy",
        "measurement_type": "COUNT",
        "base_unit": "pc",
        "price_per_base_unit": Decimal("7.0000"),
        "minimum_quantity": 1,
        "quantity_step": 1,
        "package_size_quantity": None,
        "package_size_unit": None,
        "currency": "INR",
    },
    {
        "sku": "FM-DAIRY-CREAM",
        "slug": "dairy-cream",
        "name": "Cream",
        "category": "Dairy",
        "measurement_type": "PACKAGE",
        "base_unit": "pack",
        "price_per_base_unit": Decimal("60.0000"),
        "minimum_quantity": 1,
        "quantity_step": 1,
        "package_size_quantity": 200,
        "package_size_unit": "ml",
        "currency": "INR",
    },
    {
        "sku": "FM-PANTRY-BREAD",
        "slug": "pantry-bread",
        "name": "Bread",
        "category": "Pantry",
        "measurement_type": "PACKAGE",
        "base_unit": "pack",
        "price_per_base_unit": Decimal("40.0000"),
        "minimum_quantity": 1,
        "quantity_step": 1,
        "package_size_quantity": 400,
        "package_size_unit": "g",
        "currency": "INR",
    },
    {
        "sku": "FM-PANTRY-PASTA",
        "slug": "pantry-pasta",
        "name": "Pasta",
        "category": "Pantry",
        "measurement_type": "PACKAGE",
        "base_unit": "pack",
        "price_per_base_unit": Decimal("60.0000"),
        "minimum_quantity": 1,
        "quantity_step": 1,
        "package_size_quantity": 500,
        "package_size_unit": "g",
        "currency": "INR",
    },
    {
        "sku": "FM-PANTRY-RICE",
        "slug": "pantry-rice",
        "name": "Rice",
        "category": "Pantry",
        "measurement_type": "WEIGHT",
        "base_unit": "g",
        "price_per_base_unit": Decimal("0.0650"),
        "minimum_quantity": 250,
        "quantity_step": 250,
        "package_size_quantity": None,
        "package_size_unit": None,
        "currency": "INR",
    },
    {
        "sku": "FM-PANTRY-OLIVE-OIL",
        "slug": "pantry-olive-oil",
        "name": "Olive Oil",
        "category": "Pantry",
        "measurement_type": "PACKAGE",
        "base_unit": "pack",
        "price_per_base_unit": Decimal("450.0000"),
        "minimum_quantity": 1,
        "quantity_step": 1,
        "package_size_quantity": 500,
        "package_size_unit": "ml",
        "currency": "INR",
    },
    {
        "sku": "FM-PANTRY-CEREAL",
        "slug": "pantry-cereal",
        "name": "Cereal",
        "category": "Pantry",
        "measurement_type": "PACKAGE",
        "base_unit": "pack",
        "price_per_base_unit": Decimal("180.0000"),
        "minimum_quantity": 1,
        "quantity_step": 1,
        "package_size_quantity": 500,
        "package_size_unit": "g",
        "currency": "INR",
    },
    {
        "sku": "FM-PANTRY-COFFEE",
        "slug": "pantry-coffee",
        "name": "Coffee",
        "category": "Pantry",
        "measurement_type": "PACKAGE",
        "base_unit": "pack",
        "price_per_base_unit": Decimal("150.0000"),
        "minimum_quantity": 1,
        "quantity_step": 1,
        "package_size_quantity": 100,
        "package_size_unit": "g",
        "currency": "INR",
    },
)


def _configuration(product):
    return tuple(getattr(product, field) for field in CONFIGURATION_FIELDS)


def _approved_configuration(product_configuration):
    return tuple(
        product_configuration[field] for field in CONFIGURATION_FIELDS
    )


def _identity_matches(product, product_configuration):
    return (
        product.sku == product_configuration["sku"]
        and product.slug == product_configuration["slug"]
        and product.name == product_configuration["name"]
        and product.category.name == product_configuration["category"]
    )


def configure_products(apps, schema_editor):
    Product = apps.get_model("products", "Product")
    database_alias = schema_editor.connection.alias
    products = Product.objects.using(database_alias)
    if not products.exists():
        return

    expected_skus = [entry["sku"] for entry in PRODUCT_CONFIGURATIONS]
    expected_slugs = [entry["slug"] for entry in PRODUCT_CONFIGURATIONS]
    expected_names = [entry["name"] for entry in PRODUCT_CONFIGURATIONS]
    candidates = list(
        products.filter(
            Q(sku__in=expected_skus)
            | Q(slug__in=expected_slugs)
            | Q(name__in=expected_names)
        ).select_related("category")
    )

    errors = []
    if len(candidates) != len(PRODUCT_CONFIGURATIONS):
        errors.append(
            "Expected exactly 24 candidate products, found {}.".format(
                len(candidates)
            )
        )

    products_to_configure = []
    for product_configuration in PRODUCT_CONFIGURATIONS:
        sku = product_configuration["sku"]
        matches = [product for product in candidates if product.sku == sku]
        if len(matches) != 1:
            errors.append(
                "{}: expected exactly one exact SKU match, found {}.".format(
                    sku, len(matches)
                )
            )
            continue

        product = matches[0]
        if not _identity_matches(product, product_configuration):
            errors.append(
                "{}: SKU, slug, name, or category does not match the "
                "approved mapping.".format(sku)
            )
            continue

        current_configuration = _configuration(product)
        approved_configuration = _approved_configuration(
            product_configuration
        )
        if all(value is None for value in current_configuration):
            products_to_configure.append((product, product_configuration))
        elif current_configuration != approved_configuration:
            errors.append(
                "{}: measurement configuration is partially populated or "
                "conflicts with the approved values.".format(sku)
            )

    if errors:
        raise RuntimeError(
            "Product measurement configuration validation failed:\n- "
            + "\n- ".join(errors)
        )

    for product, product_configuration in products_to_configure:
        for field in CONFIGURATION_FIELDS:
            setattr(product, field, product_configuration[field])

    if products_to_configure:
        products.bulk_update(
            [product for product, _ in products_to_configure],
            CONFIGURATION_FIELDS,
        )


def reverse_configuration(apps, schema_editor):
    raise IrreversibleError(
        "Product measurement configuration cannot be reversed safely: "
        "the migration cannot distinguish values it populated from matching "
        "values that existed before it ran."
    )


class Migration(migrations.Migration):

    atomic = True

    dependencies = [
        ("products", "0003_product_measurement_foundation"),
    ]

    operations = [
        migrations.RunPython(
            configure_products,
            reverse_configuration,
        ),
    ]
