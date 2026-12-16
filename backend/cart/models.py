from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q

from products.models import (
    Product,
    ProductBaseUnit,
    ProductMeasurementType,
    mysql_binary_in,
)


class Cart(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="cart",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Cart for user {self.user_id}"


class CartItem(models.Model):
    cart = models.ForeignKey(
        Cart,
        on_delete=models.CASCADE,
        related_name="items",
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        related_name="cart_items",
    )
    quantity = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
    )
    measurement_type = models.CharField(
        max_length=8,
        choices=ProductMeasurementType.choices,
        blank=True,
        null=True,
    )
    base_unit = models.CharField(
        max_length=4,
        choices=ProductBaseUnit.choices,
        blank=True,
        null=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("pk",)
        constraints = [
            models.UniqueConstraint(
                fields=("cart", "product"),
                name="cartitem_cart_product_uniq",
            ),
            models.CheckConstraint(
                condition=Q(quantity__gte=1),
                name="cartitem_quantity_gte_one",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        measurement_type__isnull=True,
                        base_unit__isnull=True,
                    )
                    | (
                        Q(
                            measurement_type__isnull=False,
                            base_unit__isnull=False,
                        )
                        & (
                            (
                                mysql_binary_in(
                                    "measurement_type",
                                    ("WEIGHT",),
                                )
                                & mysql_binary_in("base_unit", ("g",))
                            )
                            | (
                                mysql_binary_in(
                                    "measurement_type",
                                    ("VOLUME",),
                                )
                                & mysql_binary_in("base_unit", ("ml",))
                            )
                            | (
                                mysql_binary_in(
                                    "measurement_type",
                                    ("COUNT",),
                                )
                                & mysql_binary_in("base_unit", ("pc",))
                            )
                            | (
                                mysql_binary_in(
                                    "measurement_type",
                                    ("PACKAGE",),
                                )
                                & mysql_binary_in("base_unit", ("pack",))
                            )
                        )
                    )
                ),
                name="cartitem_measurement_unit_valid",
            ),
        ]

    def __str__(self):
        return f"{self.product.name} (x{self.quantity})"

    def clean(self):
        super().clean()
        if (
            isinstance(self.quantity, bool)
            or not isinstance(self.quantity, int)
            or self.quantity < 1
        ):
            raise ValidationError(
                {"quantity": "Quantity must be a positive integer."}
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)
