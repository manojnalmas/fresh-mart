from decimal import Decimal

import django.core.validators
import products.models
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("products", "0002_inventorytransaction_inv_tx_order_product_type_unique"),
    ]

    operations = [
        migrations.AddField(
            model_name="product",
            name="measurement_type",
            field=models.CharField(
                blank=True,
                choices=[
                    ("WEIGHT", "Weight"),
                    ("VOLUME", "Volume"),
                    ("COUNT", "Count"),
                    ("PACKAGE", "Package"),
                ],
                max_length=8,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="product",
            name="base_unit",
            field=models.CharField(
                blank=True,
                choices=[
                    ("g", "Gram"),
                    ("ml", "Millilitre"),
                    ("pc", "Piece"),
                    ("pack", "Pack"),
                ],
                max_length=4,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="product",
            name="price_per_base_unit",
            field=models.DecimalField(
                blank=True,
                decimal_places=4,
                max_digits=12,
                null=True,
                validators=[
                    django.core.validators.MinValueValidator(
                        Decimal("0.0001")
                    )
                ],
            ),
        ),
        migrations.AddField(
            model_name="product",
            name="minimum_quantity",
            field=models.PositiveIntegerField(
                blank=True,
                null=True,
                validators=[django.core.validators.MinValueValidator(1)],
            ),
        ),
        migrations.AddField(
            model_name="product",
            name="quantity_step",
            field=models.PositiveIntegerField(
                blank=True,
                null=True,
                validators=[django.core.validators.MinValueValidator(1)],
            ),
        ),
        migrations.AddField(
            model_name="product",
            name="package_size_quantity",
            field=models.PositiveIntegerField(
                blank=True,
                null=True,
                validators=[django.core.validators.MinValueValidator(1)],
            ),
        ),
        migrations.AddField(
            model_name="product",
            name="package_size_unit",
            field=models.CharField(
                blank=True,
                choices=[
                    ("g", "Gram"),
                    ("ml", "Millilitre"),
                    ("pc", "Piece"),
                ],
                max_length=2,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="product",
            name="currency",
            field=models.CharField(
                blank=True,
                choices=[("INR", "Indian rupee")],
                max_length=3,
                null=True,
            ),
        ),
        migrations.AddConstraint(
            model_name="product",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(
                        ("measurement_type__isnull", True),
                        ("base_unit__isnull", True),
                        ("price_per_base_unit__isnull", True),
                        ("minimum_quantity__isnull", True),
                        ("quantity_step__isnull", True),
                        ("package_size_quantity__isnull", True),
                        ("package_size_unit__isnull", True),
                        ("currency__isnull", True),
                    )
                    | (
                        models.Q(
                            ("measurement_type__isnull", False),
                            ("base_unit__isnull", False),
                            ("price_per_base_unit__isnull", False),
                            ("price_per_base_unit__gt", Decimal("0")),
                            ("minimum_quantity__isnull", False),
                            ("minimum_quantity__gt", 0),
                            ("quantity_step__isnull", False),
                            ("quantity_step__gt", 0),
                            ("package_size_quantity__isnull", True),
                            ("package_size_unit__isnull", True),
                            ("currency__isnull", False),
                        )
                        & products.models.mysql_binary_in(
                            "measurement_type",
                            ("WEIGHT",),
                        )
                        & products.models.mysql_binary_in("base_unit", ("g",))
                        & products.models.mysql_binary_in("currency", ("INR",))
                        | models.Q(
                            ("measurement_type__isnull", False),
                            ("base_unit__isnull", False),
                            ("price_per_base_unit__isnull", False),
                            ("price_per_base_unit__gt", Decimal("0")),
                            ("minimum_quantity__isnull", False),
                            ("minimum_quantity__gt", 0),
                            ("quantity_step__isnull", False),
                            ("quantity_step__gt", 0),
                            ("package_size_quantity__isnull", True),
                            ("package_size_unit__isnull", True),
                            ("currency__isnull", False),
                        )
                        & products.models.mysql_binary_in(
                            "measurement_type",
                            ("VOLUME",),
                        )
                        & products.models.mysql_binary_in("base_unit", ("ml",))
                        & products.models.mysql_binary_in("currency", ("INR",))
                        | models.Q(
                            ("measurement_type__isnull", False),
                            ("base_unit__isnull", False),
                            ("price_per_base_unit__isnull", False),
                            ("price_per_base_unit__gt", Decimal("0")),
                            ("minimum_quantity__isnull", False),
                            ("minimum_quantity__gt", 0),
                            ("quantity_step__isnull", False),
                            ("quantity_step__gt", 0),
                            ("package_size_quantity__isnull", True),
                            ("package_size_unit__isnull", True),
                            ("currency__isnull", False),
                        )
                        & products.models.mysql_binary_in(
                            "measurement_type",
                            ("COUNT",),
                        )
                        & products.models.mysql_binary_in("base_unit", ("pc",))
                        & products.models.mysql_binary_in("currency", ("INR",))
                        | models.Q(
                            ("measurement_type__isnull", False),
                            ("base_unit__isnull", False),
                            ("price_per_base_unit__isnull", False),
                            ("price_per_base_unit__gt", Decimal("0")),
                            ("minimum_quantity__isnull", False),
                            ("minimum_quantity__gt", 0),
                            ("quantity_step__isnull", False),
                            ("quantity_step__gt", 0),
                            ("package_size_quantity__isnull", False),
                            ("package_size_quantity__gt", 0),
                            ("package_size_unit__isnull", False),
                            (
                                "package_size_unit__in",
                                ("g", "ml", "pc"),
                            ),
                            ("currency__isnull", False),
                        )
                        & products.models.mysql_binary_in(
                            "measurement_type",
                            ("PACKAGE",),
                        )
                        & products.models.mysql_binary_in(
                            "base_unit",
                            ("pack",),
                        )
                        & products.models.mysql_binary_in(
                            "package_size_unit",
                            ("g", "ml", "pc"),
                        )
                        & products.models.mysql_binary_in("currency", ("INR",))
                    )
                ),
                name="products_measurement_config_valid",
            ),
        ),
    ]
