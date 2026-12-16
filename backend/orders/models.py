from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinLengthValidator, MinValueValidator, RegexValidator
from django.db import models
from django.db.models import Case, F, Q, Value, When
from django.db.models.functions import Round
from django.utils.translation import gettext_lazy as _

from products.models import (
    IndexedIdempotencyKeyField,
    MySQLASCIICharField,
    MySQLASCIICharFieldFixed,
    Product,
    ProductBaseUnit,
    ProductCurrency,
    ProductMeasurementType,
    ProductPackageSizeUnit,
    mysql_binary_equal,
    mysql_binary_in,
    octet_length_gt_zero,
)


class DeliveryAddress(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="delivery_addresses",
    )
    recipient_name = models.CharField(max_length=255)
    phone_number = models.CharField(max_length=20)
    address_line1 = models.CharField(max_length=255)
    address_line2 = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=100)
    state = models.CharField(max_length=100)
    postal_code = models.CharField(max_length=20)
    country = models.CharField(max_length=100)
    landmark = models.CharField(max_length=255, blank=True)
    is_default = models.BooleanField(default=False)
    default_address_user_id = models.GeneratedField(
        expression=Case(
            When(is_default=True, then=F("user")),
            default=Value(None),
            output_field=models.BigIntegerField(),
        ),
        output_field=models.BigIntegerField(null=True),
        db_persist=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("user_id", "-is_default", "-created_at")
        constraints = [
            models.UniqueConstraint(
                fields=("default_address_user_id",),
                name="orders_one_default_address_per_user",
            ),
        ]

    def __str__(self):
        return f"{self.recipient_name} - {self.city}"


class Order(models.Model):
    class PaymentMethod(models.TextChoices):
        COD = "COD", _("Cash on delivery")

    class PaymentStatus(models.TextChoices):
        PENDING = "PENDING", _("Pending")
        PAID = "PAID", _("Paid")

    class Status(models.TextChoices):
        PENDING = "PENDING", _("Pending")
        CONFIRMED = "CONFIRMED", _("Confirmed")
        SHIPPED = "SHIPPED", _("Shipped")
        DELIVERED = "DELIVERED", _("Delivered")
        CANCELLED = "CANCELLED", _("Cancelled")

    order_number = models.CharField(max_length=32, unique=True)
    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="orders",
    )
    delivery_address = models.ForeignKey(
        DeliveryAddress,
        on_delete=models.SET_NULL,
        related_name="orders",
        null=True,
        blank=True,
    )
    delivery_recipient_name = models.CharField(max_length=255)
    delivery_phone_number = models.CharField(max_length=20)
    delivery_address_line1 = models.CharField(max_length=255)
    delivery_address_line2 = models.CharField(max_length=255, blank=True)
    delivery_city = models.CharField(max_length=100)
    delivery_state = models.CharField(max_length=100)
    delivery_postal_code = models.CharField(max_length=20)
    delivery_country = models.CharField(max_length=100)
    delivery_landmark = models.CharField(max_length=255, blank=True)
    currency = models.CharField(
        max_length=3,
        choices=ProductCurrency.choices,
        blank=True,
        null=True,
    )
    subtotal = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    shipping_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    tax_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    discount_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    total_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    payment_method = MySQLASCIICharField(
        max_length=8,
        choices=PaymentMethod.choices,
        default=PaymentMethod.COD,
    )
    payment_status = MySQLASCIICharField(
        max_length=16,
        choices=PaymentStatus.choices,
        default=PaymentStatus.PENDING,
    )
    order_status = MySQLASCIICharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
    )
    idempotency_key = IndexedIdempotencyKeyField(
        max_length=128,
        validators=[MinLengthValidator(1)],
        editable=False,
    )
    fingerprint_version = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1)],
        editable=False,
    )
    request_fingerprint = MySQLASCIICharFieldFixed(
        max_length=64,
        validators=[
            RegexValidator(
                regex=r"\A[0-9a-f]{64}\Z",
                message=_("Fingerprint must be 64 lowercase hexadecimal characters."),
            )
        ],
        editable=False,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [
            models.UniqueConstraint(
                fields=("customer", "idempotency_key"),
                name="orders_customer_idempotency_uq",
            ),
            models.CheckConstraint(
                condition=(
                    Q(subtotal__gte=Decimal("0.00"))
                    & Q(shipping_amount__gte=Decimal("0.00"))
                    & Q(tax_amount__gte=Decimal("0.00"))
                    & Q(discount_amount__gte=Decimal("0.00"))
                    & Q(total_amount__gte=Decimal("0.00"))
                ),
                name="orders_amounts_nonnegative",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        subtotal__lt=Decimal("499.00"),
                        shipping_amount=Decimal("40.00"),
                    )
                    | Q(
                        subtotal__gte=Decimal("499.00"),
                        shipping_amount=Decimal("0.00"),
                    )
                ),
                name="orders_shipping_rule",
            ),
            models.CheckConstraint(
                condition=Q(tax_amount=Decimal("0.00"))
                & Q(discount_amount=Decimal("0.00")),
                name="orders_zero_tax_discount",
            ),
            models.CheckConstraint(
                condition=Q(
                    total_amount=F("subtotal")
                    + F("shipping_amount")
                    + F("tax_amount")
                    - F("discount_amount")
                ),
                name="orders_total_matches",
            ),
            models.CheckConstraint(
                condition=Q(currency__isnull=True)
                | mysql_binary_in("currency", (ProductCurrency.INR,)),
                name="orders_currency_valid",
            ),
            models.CheckConstraint(
                condition=(
                    mysql_binary_in("payment_method", ("COD",))
                    & mysql_binary_in(
                        "payment_status",
                        ("PENDING", "PAID"),
                    )
                    & mysql_binary_in(
                        "order_status",
                        (
                            "PENDING",
                            "CONFIRMED",
                            "SHIPPED",
                            "DELIVERED",
                            "CANCELLED",
                        ),
                    )
                ),
                name="orders_status_values",
            ),
            models.CheckConstraint(
                condition=octet_length_gt_zero("idempotency_key")
                & Q(fingerprint_version__gte=1)
                & Q(request_fingerprint__gt=""),
                name="orders_idempotency_complete",
            ),
        ]

    def __str__(self):
        return self.order_number


class OrderItem(models.Model):
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name="items",
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        related_name="order_items",
    )
    product_name = models.CharField(max_length=255, editable=False)
    product_sku = models.CharField(max_length=64, editable=False)
    unit_price = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0.0001"))],
        editable=False,
    )
    quantity = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
    )
    line_total = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
        editable=False,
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
    package_size_quantity = models.PositiveIntegerField(
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
    )
    package_size_unit = models.CharField(
        max_length=4,
        choices=ProductPackageSizeUnit.choices,
        blank=True,
        null=True,
    )

    class Meta:
        ordering = ("order_id", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=("order", "product"),
                name="orders_item_order_product_uq",
            ),
            models.CheckConstraint(
                condition=Q(quantity__gt=0),
                name="orders_item_positive_qty",
            ),
            models.CheckConstraint(
                condition=Q(unit_price__gte=Decimal("0.00"))
                & Q(line_total__gte=Decimal("0.00")),
                name="orders_item_money_nonneg",
            ),
            models.CheckConstraint(
                condition=Q(unit_price__gt=Decimal("0.00")),
                name="orders_item_price_gt_zero",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        measurement_type__isnull=False,
                        line_total=Round(
                            F("unit_price") * F("quantity"),
                            precision=2,
                        ),
                    )
                    | Q(
                        measurement_type__isnull=True,
                        line_total=F("unit_price") * F("quantity"),
                    )
                ),
                name="orders_item_total_matches",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        measurement_type__isnull=True,
                        base_unit__isnull=True,
                        package_size_quantity__isnull=True,
                        package_size_unit__isnull=True,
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
                                    (ProductMeasurementType.WEIGHT,),
                                )
                                & mysql_binary_in(
                                    "base_unit",
                                    (ProductBaseUnit.GRAM,),
                                )
                                & Q(
                                    package_size_quantity__isnull=True,
                                    package_size_unit__isnull=True,
                                )
                            )
                            | (
                                mysql_binary_in(
                                    "measurement_type",
                                    (ProductMeasurementType.VOLUME,),
                                )
                                & mysql_binary_in(
                                    "base_unit",
                                    (ProductBaseUnit.MILLILITRE,),
                                )
                                & Q(
                                    package_size_quantity__isnull=True,
                                    package_size_unit__isnull=True,
                                )
                            )
                            | (
                                mysql_binary_in(
                                    "measurement_type",
                                    (ProductMeasurementType.COUNT,),
                                )
                                & mysql_binary_in(
                                    "base_unit",
                                    (ProductBaseUnit.PIECE,),
                                )
                                & Q(
                                    package_size_quantity__isnull=True,
                                    package_size_unit__isnull=True,
                                )
                            )
                            | (
                                mysql_binary_in(
                                    "measurement_type",
                                    (ProductMeasurementType.PACKAGE,),
                                )
                                & mysql_binary_in(
                                    "base_unit",
                                    (ProductBaseUnit.PACK,),
                                )
                                & Q(package_size_quantity__gt=0)
                                & mysql_binary_in(
                                    "package_size_unit",
                                    ProductPackageSizeUnit.values,
                                )
                            )
                        )
                    )
                ),
                name="orders_item_measurement_valid",
            ),
        ]

    def __str__(self):
        return f"{self.product_name} x {self.quantity}"


class OrderAuditLogQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("Order audit logs are append-only.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Order audit logs are append-only.")

    def delete(self):
        raise ValidationError("Order audit logs are append-only.")


class OrderAuditLog(models.Model):
    class ChangeType(models.TextChoices):
        ORDER_STATUS = "ORDER_STATUS", _("Order status")
        PAYMENT_STATUS = "PAYMENT_STATUS", _("Payment status")

    class ActorType(models.TextChoices):
        ADMIN = "ADMIN", _("Admin")
        CUSTOMER = "CUSTOMER", _("Customer")
        SYSTEM = "SYSTEM", _("System")

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name="audit_logs",
    )
    change_type = MySQLASCIICharField(
        max_length=16,
        choices=ChangeType.choices,
    )
    previous_value = MySQLASCIICharField(max_length=16)
    new_value = MySQLASCIICharField(max_length=16)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="order_audit_logs",
        null=True,
        blank=True,
    )
    actor_type = MySQLASCIICharField(
        max_length=8,
        choices=ActorType.choices,
    )
    reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = OrderAuditLogQuerySet.as_manager()

    class Meta:
        ordering = ("created_at", "pk")
        constraints = [
            models.CheckConstraint(
                condition=mysql_binary_in(
                    "change_type",
                    ("ORDER_STATUS", "PAYMENT_STATUS"),
                ),
                name="orders_audit_change_type",
            ),
            models.CheckConstraint(
                condition=mysql_binary_in(
                    "actor_type",
                    ("ADMIN", "CUSTOMER", "SYSTEM"),
                ),
                name="orders_audit_actor_type",
            ),
            models.CheckConstraint(
                condition=Q(actor_type="SYSTEM")
                | (
                    Q(actor_type__in=("ADMIN", "CUSTOMER"))
                    & Q(actor__isnull=False)
                ),
                name="orders_audit_actor_required",
            ),
            models.CheckConstraint(
                condition=(
                    Q(previous_value__gt="")
                    & Q(new_value__gt="")
                    & ~mysql_binary_equal("previous_value", "new_value")
                    & (
                        (
                            mysql_binary_in(
                                "change_type",
                                ("ORDER_STATUS",),
                            )
                            & mysql_binary_in(
                                "previous_value",
                                Order.Status.values,
                            )
                            & mysql_binary_in("new_value", Order.Status.values)
                        )
                        | (
                            mysql_binary_in(
                                "change_type",
                                ("PAYMENT_STATUS",),
                            )
                            & mysql_binary_in(
                                "previous_value",
                                Order.PaymentStatus.values,
                            )
                            & mysql_binary_in(
                                "new_value",
                                Order.PaymentStatus.values,
                            )
                        )
                    )
                ),
                name="orders_audit_values_valid",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Order audit logs are append-only.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Order audit logs are append-only.")

    def __str__(self):
        return f"{self.order.order_number}: {self.get_change_type_display()}"
