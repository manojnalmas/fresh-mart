import re
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import MinValueValidator
from django.db import models, router, transaction
from django.db.models import F, Q
from django.db.models.lookups import Exact, GreaterThan, In


class Category(models.Model):
    name = models.CharField(max_length=255, unique=True)
    slug = models.SlugField(max_length=255, unique=True)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("name",)
        verbose_name_plural = "categories"

    def __str__(self):
        return self.name


class ProductQuerySet(models.QuerySet):
    def bulk_create(self, objs, **kwargs):
        objs = list(objs)
        if any(obj.stock_quantity != 0 for obj in objs):
            raise ValidationError(
                {
                    "stock_quantity": (
                        "New products must start with zero stock. Use "
                        "create_product() to set initial stock."
                    )
                }
            )
        if kwargs.get("update_conflicts"):
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                update_fields = tuple(update_fields)
                kwargs["update_fields"] = update_fields
            if update_fields is None or "stock_quantity" in update_fields:
                raise ValidationError(
                    "Product conflict-updates cannot change stock_quantity."
                )
        return super().bulk_create(objs, **kwargs)

    def update(self, **kwargs):
        if "stock_quantity" in kwargs:
            raise ValidationError(
                "Stock changes must use the dedicated inventory adjustment workflow."
            )
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        fields = tuple(fields)
        if "stock_quantity" in fields:
            raise ValidationError(
                "Stock changes must use the dedicated inventory adjustment workflow."
            )
        return super().bulk_update(objs, fields, batch_size=batch_size)

class ProductMeasurementType(models.TextChoices):
    WEIGHT = "WEIGHT", "Weight"
    VOLUME = "VOLUME", "Volume"
    COUNT = "COUNT", "Count"
    PACKAGE = "PACKAGE", "Package"


class ProductBaseUnit(models.TextChoices):
    GRAM = "g", "Gram"
    MILLILITRE = "ml", "Millilitre"
    PIECE = "pc", "Piece"
    PACK = "pack", "Pack"


class ProductPackageSizeUnit(models.TextChoices):
    GRAM = "g", "Gram"
    MILLILITRE = "ml", "Millilitre"
    PIECE = "pc", "Piece"


class ProductCurrency(models.TextChoices):
    INR = "INR", "Indian rupee"


class MySQLBinary(models.Func):
    output_field = models.CharField(max_length=64)

    def as_sql(self, compiler, connection, **extra_context):
        sql, params = compiler.compile(self.source_expressions[0])
        if connection.vendor == "mysql":
            return f"CAST({sql} AS BINARY)", params
        return sql, params


def mysql_binary_in(field_name, values):
    return In(MySQLBinary(F(field_name)), tuple(values))


class Product(models.Model):
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    description = models.TextField(blank=True)
    sku = models.CharField(max_length=64, unique=True)
    category = models.ForeignKey(
        Category,
        on_delete=models.PROTECT,
        related_name="products",
    )
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0.01)],
    )
    original_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        blank=True,
        null=True,
        validators=[MinValueValidator(0.01)],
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
    price_per_base_unit = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        blank=True,
        null=True,
        validators=[MinValueValidator(Decimal("0.0001"))],
    )
    minimum_quantity = models.PositiveIntegerField(
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
    )
    quantity_step = models.PositiveIntegerField(
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
    )
    package_size_quantity = models.PositiveIntegerField(
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
    )
    package_size_unit = models.CharField(
        max_length=2,
        choices=ProductPackageSizeUnit.choices,
        blank=True,
        null=True,
    )
    currency = models.CharField(
        max_length=3,
        choices=ProductCurrency.choices,
        blank=True,
        null=True,
    )
    stock_quantity = models.PositiveIntegerField(
        default=0,
        validators=[MinValueValidator(0)],
    )
    stock_unit_verified = models.BooleanField(default=False)
    low_stock_threshold = models.PositiveIntegerField(
        default=5,
        validators=[MinValueValidator(0)],
    )
    image_url = models.URLField(blank=True, null=True)
    image_public_id = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ProductQuerySet.as_manager()

    class Meta:
        base_manager_name = "objects"
        ordering = ("name",)
        permissions = [
            ("adjust_product_stock", "Can adjust product stock"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(price__gt=0),
                name="products_price_positive",
            ),
            models.CheckConstraint(
                condition=Q(original_price__isnull=True)
                | Q(original_price__gte=F("price")),
                name="products_original_price_gte_price",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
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
                        Q(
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
                        & mysql_binary_in("measurement_type", ("WEIGHT",))
                        & mysql_binary_in("base_unit", ("g",))
                        & mysql_binary_in("currency", ("INR",))
                        | Q(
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
                        & mysql_binary_in("measurement_type", ("VOLUME",))
                        & mysql_binary_in("base_unit", ("ml",))
                        & mysql_binary_in("currency", ("INR",))
                        | Q(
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
                        & mysql_binary_in("measurement_type", ("COUNT",))
                        & mysql_binary_in("base_unit", ("pc",))
                        & mysql_binary_in("currency", ("INR",))
                        | Q(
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
                            ("package_size_unit__in", ("g", "ml", "pc")),
                            ("currency__isnull", False),
                        )
                        & mysql_binary_in("measurement_type", ("PACKAGE",))
                        & mysql_binary_in("base_unit", ("pack",))
                        & mysql_binary_in(
                            "package_size_unit",
                            ("g", "ml", "pc"),
                        )
                        & mysql_binary_in("currency", ("INR",))
                    )
                ),
                name="products_measurement_config_valid",
            ),
            models.CheckConstraint(
                condition=Q(stock_quantity__gte=0),
                name="products_stock_nonnegative",
            ),
            models.CheckConstraint(
                condition=Q(low_stock_threshold__gte=0),
                name="products_threshold_nonnegative",
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.sku})"

    def clean(self):
        super().clean()
        if (
            self.price is not None
            and self.original_price is not None
            and self.original_price < self.price
        ):
            raise ValidationError(
                {
                    "original_price": (
                        "Original price must be greater than or equal to price."
                    )
                }
            )

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = frozenset(update_fields)
            kwargs["update_fields"] = update_fields
        stock_will_be_saved = (
            update_fields is None or "stock_quantity" in update_fields
        )
        if self._state.adding and self.stock_quantity != 0:
            raise ValidationError(
                {
                    "stock_quantity": (
                        "New products must start with zero stock. Use "
                        "create_product() to set initial stock."
                    )
                }
            )
        using = (
            kwargs.get("using")
            or self._state.db
            or router.db_for_write(type(self), instance=self)
        )
        kwargs["using"] = using

        if self.pk and stock_will_be_saved:
            with transaction.atomic(using=using):
                current_stock = (
                    type(self).objects.using(using)
                    .select_for_update()
                    .filter(pk=self.pk)
                    .values_list("stock_quantity", flat=True)
                    .first()
                )
                if current_stock is None and not self._state.adding:
                    raise type(self).DoesNotExist(
                        f"{type(self).__name__} with pk={self.pk!r} does not exist."
                    )
                if (
                    current_stock is not None
                    and current_stock != self.stock_quantity
                ):
                    raise ValidationError(
                        {
                            "stock_quantity": (
                                "Stock changes must use the dedicated inventory "
                                "adjustment workflow."
                            )
                        }
                    )

                self.full_clean()
                return super().save(*args, **kwargs)

        self.full_clean()
        return super().save(*args, **kwargs)


class InventoryTransactionType(models.TextChoices):
    STOCK_IN = "STOCK_IN", "Stock in"
    STOCK_OUT = "STOCK_OUT", "Stock out"
    ORDER_RESERVED = "ORDER_RESERVED", "Order reserved"
    ADMIN_ADJUSTMENT = "ADMIN_ADJUSTMENT", "Admin adjustment"
    ORDER_CANCELLED = "ORDER_CANCELLED", "Order cancelled"
    ORDER_DEDUCTED = "ORDER_DEDUCTED", "Order deducted"


class InventoryActorType(models.TextChoices):
    ADMIN = "ADMIN", "Admin"
    CUSTOMER = "CUSTOMER", "Customer"
    SYSTEM = "SYSTEM", "System"


class InventorySource(models.TextChoices):
    PRODUCT_CREATE = "PRODUCT_CREATE", "Product creation"
    ADMIN_STOCK_ADJUSTMENT = "ADMIN_STOCK_ADJUSTMENT", "Admin stock adjustment"
    SYSTEM_OPERATION = "SYSTEM_OPERATION", "System operation"
    ORDER_CHECKOUT = "ORDER_CHECKOUT", "Order checkout"
    ORDER_CANCELLATION = "ORDER_CANCELLATION", "Order cancellation"


class IndexedIdempotencyKeyField(models.BinaryField):
    def db_type(self, connection):
        if connection.vendor == "mysql":
            # MySQL cannot index its default LONGBLOB type in the idempotency key.
            return f"varbinary({self.max_length})"
        return super().db_type(connection)


class MySQLASCIICharField(models.CharField):
    def db_type(self, connection):
        if connection.vendor == "mysql":
            return (
                f"varchar({self.max_length}) "
                "CHARACTER SET ascii COLLATE ascii_bin"
            )
        return super().db_type(connection)


class MySQLASCIICharFieldFixed(models.CharField):
    def db_type(self, connection):
        if connection.vendor == "mysql":
            return (
                f"char({self.max_length}) "
                "CHARACTER SET ascii COLLATE ascii_bin"
            )
        return super().db_type(connection)





def mysql_binary_equal(field_name, other_field_name):
    return Exact(
        MySQLBinary(F(field_name)),
        MySQLBinary(F(other_field_name)),
    )


def octet_length_gt_zero(field_name):
    return GreaterThan(
        models.Func(
            F(field_name),
            function="OCTET_LENGTH",
            output_field=models.IntegerField(),
        ),
        0,
    )


_IDEMPOTENCY_FIELDS_NULL = Q(
    principal_key__isnull=True,
    idempotency_key__isnull=True,
    fingerprint_version__isnull=True,
    request_fingerprint__isnull=True,
)
_IDEMPOTENCY_FIELDS_POPULATED = (
    Q(
        principal_key__isnull=False,
        idempotency_key__isnull=False,
        fingerprint_version__isnull=False,
        request_fingerprint__isnull=False,
        principal_key__gt="",
        fingerprint_version__gte=1,
        request_fingerprint__gt="",
    )
    & octet_length_gt_zero("idempotency_key")
)
_INDEPENDENT_TRANSACTION_TYPES = (
    InventoryTransactionType.STOCK_IN,
    InventoryTransactionType.STOCK_OUT,
    InventoryTransactionType.ADMIN_ADJUSTMENT,
)


class InventoryTransactionQuerySet(models.QuerySet):
    def bulk_create(self, objs, **kwargs):
        if kwargs.get("update_conflicts"):
            raise ValidationError(
                "Inventory transaction history cannot be conflict-updated."
            )
        objs = list(objs)
        for obj in objs:
            if not obj._state.adding or obj.pk is not None:
                raise ValidationError(
                    "Inventory transaction history is append-only."
                )
            obj.full_clean()
        if objs:
            raise ValidationError(
                "Inventory transactions must be created through the "
                "controlled stock-and-ledger operation."
            )
        return super().bulk_create(objs, **kwargs)

    def update(self, **kwargs):
        raise ValidationError("Inventory transaction history is append-only.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Inventory transaction history is append-only.")

    def delete(self):
        raise ValidationError("Inventory transaction history is append-only.")


class InventoryTransaction(models.Model):
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        related_name="inventory_transactions",
    )
    order = models.ForeignKey(
        "orders.Order",
        on_delete=models.PROTECT,
        related_name="inventory_transactions",
        null=True,
        blank=True,
    )
    transaction_type = MySQLASCIICharField(
        max_length=20,
        choices=InventoryTransactionType.choices,
        editable=False,
    )
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    previous_stock = models.PositiveIntegerField(
        validators=[MinValueValidator(0)],
        editable=False,
    )
    new_stock = models.PositiveIntegerField(
        validators=[MinValueValidator(0)],
        editable=False,
    )
    reason = models.TextField()
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="inventory_transactions",
        null=True,
        blank=True,
        editable=False,
    )
    actor_type = MySQLASCIICharField(
        max_length=10,
        choices=InventoryActorType.choices,
        editable=False,
    )
    source = MySQLASCIICharField(
        max_length=32,
        choices=InventorySource.choices,
        editable=False,
    )
    principal_key = MySQLASCIICharField(
        max_length=160,
        null=True,
        blank=True,
        editable=False,
    )
    idempotency_key = IndexedIdempotencyKeyField(
        max_length=128,
        null=True,
        blank=True,
        editable=False,
    )
    fingerprint_version = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1)],
        null=True,
        blank=True,
        editable=False,
    )
    request_fingerprint = MySQLASCIICharFieldFixed(
        max_length=64,
        null=True,
        blank=True,
        editable=False,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = InventoryTransactionQuerySet.as_manager()

    class Meta:
        base_manager_name = "objects"
        ordering = ("-created_at", "-pk")
        constraints = [
            models.CheckConstraint(
                condition=(
                    _IDEMPOTENCY_FIELDS_NULL | _IDEMPOTENCY_FIELDS_POPULATED
                ),
                name="inv_tx_idempotency_all_or_none",
            ),
            models.UniqueConstraint(
                fields=("product", "principal_key", "idempotency_key"),
                name="inv_tx_product_idempotency_unique",
            ),
            models.UniqueConstraint(
                fields=("order", "product", "transaction_type"),
                name="inv_tx_order_product_type_unique",
            ),
            models.CheckConstraint(
                condition=Q(quantity__gt=0),
                name="inv_tx_quantity_positive",
            ),
            models.CheckConstraint(
                condition=Q(previous_stock__gte=0),
                name="inv_tx_previous_stock_nonnegative",
            ),
            models.CheckConstraint(
                condition=Q(new_stock__gte=0),
                name="inv_tx_new_stock_nonnegative",
            ),
            models.CheckConstraint(
                condition=Q(reason__gt=""),
                name="inv_tx_reason_required",
            ),
            models.CheckConstraint(
                condition=Q(actor_type="SYSTEM")
                | Q(
                    actor_type__in=("ADMIN", "CUSTOMER"),
                    actor__isnull=False,
                ),
                name="inv_tx_actor_required",
            ),
            models.CheckConstraint(
                condition=(
                    mysql_binary_in(
                        "transaction_type",
                        InventoryTransactionType.values,
                    )
                    & mysql_binary_in(
                        "actor_type",
                        InventoryActorType.values,
                    )
                    & mysql_binary_in(
                        "source",
                        InventorySource.values,
                    )
                ),
                name="inv_tx_enum_values_exact",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        transaction_type="STOCK_IN",
                        actor_type="ADMIN",
                        source="PRODUCT_CREATE",
                        order__isnull=True,
                    )
                    & _IDEMPOTENCY_FIELDS_NULL
                )
                | (
                    Q(
                        transaction_type__in=(
                            "STOCK_IN",
                            "STOCK_OUT",
                            "ADMIN_ADJUSTMENT",
                        ),
                        actor_type="ADMIN",
                        source="ADMIN_STOCK_ADJUSTMENT",
                        order__isnull=True,
                    )
                    & _IDEMPOTENCY_FIELDS_POPULATED
                )
                | Q(
                    transaction_type__in=(
                        "STOCK_IN",
                        "STOCK_OUT",
                        "ADMIN_ADJUSTMENT",
                    ),
                    actor_type="SYSTEM",
                    source="SYSTEM_OPERATION",
                    order__isnull=True,
                )
                | (
                    Q(
                        transaction_type__in=(
                            "ORDER_DEDUCTED",
                            "ORDER_RESERVED",
                        ),
                        actor_type="CUSTOMER",
                        source="ORDER_CHECKOUT",
                        order__isnull=False,
                    )
                    & _IDEMPOTENCY_FIELDS_NULL
                )
                | (
                    Q(
                        transaction_type="ORDER_CANCELLED",
                        actor_type="CUSTOMER",
                        source="ORDER_CANCELLATION",
                        order__isnull=False,
                    )
                    & _IDEMPOTENCY_FIELDS_NULL
                )
                | (
                    Q(
                        transaction_type="ORDER_CANCELLED",
                        actor_type="ADMIN",
                        source="ORDER_CANCELLATION",
                        order__isnull=False,
                    )
                    & _IDEMPOTENCY_FIELDS_NULL
                ),
                name="inv_tx_actor_source_mapping",
            ),
        ]
        indexes = [
            models.Index(
                fields=("product", "created_at"),
                name="inv_tx_product_created_idx",
            ),
            models.Index(
                fields=("order", "created_at"),
                name="inv_tx_order_created_idx",
            ),
        ]

    def __str__(self):
        return f"{self.get_transaction_type_display()} - {self.product}"

    def clean(self):
        super().clean()

        from .idempotency import (
            IdempotencyInputError,
            fingerprint_for_retry,
            principal_key_for_admin,
            validate_idempotency_token,
        )

        idempotency_values = (
            self.principal_key,
            self.idempotency_key,
            self.fingerprint_version,
            self.request_fingerprint,
        )
        all_idempotency_fields_null = all(
            value is None for value in idempotency_values
        )
        all_idempotency_fields_populated = all(
            value not in (None, "", b"") for value in idempotency_values
        )
        errors = {}
        if (
            self.request_fingerprint is not None
            and (
                not isinstance(self.request_fingerprint, str)
                or re.fullmatch(r"[0-9a-f]{64}", self.request_fingerprint)
                is None
            )
        ):
            errors["request_fingerprint"] = (
                "Request fingerprint must contain exactly 64 lowercase "
                "hexadecimal characters."
            )

        if (
            self.actor_type
            in (InventoryActorType.ADMIN, InventoryActorType.CUSTOMER)
            and self.actor_id is None
        ):
            errors["actor"] = (
                "ADMIN and CUSTOMER transactions require an actor."
            )

        stock_values = (self.quantity, self.previous_stock, self.new_stock)
        stock_values_are_integers = all(
            isinstance(value, int) and not isinstance(value, bool)
            for value in stock_values
        )
        if stock_values_are_integers:
            expected_new_stock = None
            if self.transaction_type in (
                InventoryTransactionType.STOCK_IN,
                InventoryTransactionType.ORDER_CANCELLED,
            ):
                expected_new_stock = self.previous_stock + self.quantity
            elif self.transaction_type in (
                InventoryTransactionType.STOCK_OUT,
                InventoryTransactionType.ORDER_DEDUCTED,
                InventoryTransactionType.ORDER_RESERVED,
            ):
                expected_new_stock = self.previous_stock - self.quantity
            elif self.transaction_type == InventoryTransactionType.ADMIN_ADJUSTMENT:
                expected_new_stock = self.new_stock
                if self.quantity != abs(self.new_stock - self.previous_stock):
                    errors["quantity"] = (
                        "Quantity must equal the absolute stock difference."
                    )

            if (
                expected_new_stock is not None
                and self.new_stock != expected_new_stock
            ):
                errors["new_stock"] = (
                    "New stock does not match the transaction quantity "
                    "and previous stock."
                )

        if not (
            all_idempotency_fields_null or all_idempotency_fields_populated
        ):
            errors["idempotency_key"] = (
                "All idempotency fields must be supplied together."
            )

        is_order_driven = self.transaction_type in (
            InventoryTransactionType.ORDER_DEDUCTED,
            InventoryTransactionType.ORDER_RESERVED,
            InventoryTransactionType.ORDER_CANCELLED,
        )
        has_order = self.order_id is not None
        valid_mapping = False

        if (
            self.transaction_type == InventoryTransactionType.STOCK_IN
            and self.actor_type == InventoryActorType.ADMIN
            and self.source == InventorySource.PRODUCT_CREATE
        ):
            valid_mapping = has_order is False and all_idempotency_fields_null
        elif (
            self.transaction_type in _INDEPENDENT_TRANSACTION_TYPES
            and self.actor_type == InventoryActorType.ADMIN
            and self.source == InventorySource.ADMIN_STOCK_ADJUSTMENT
        ):
            valid_mapping = (
                has_order is False and all_idempotency_fields_populated
            )
        elif (
            self.transaction_type in _INDEPENDENT_TRANSACTION_TYPES
            and self.actor_type == InventoryActorType.SYSTEM
            and self.source == InventorySource.SYSTEM_OPERATION
        ):
            valid_mapping = has_order is False and (
                all_idempotency_fields_null
                or all_idempotency_fields_populated
            )
        elif (
            self.transaction_type
            in (
                InventoryTransactionType.ORDER_DEDUCTED,
                InventoryTransactionType.ORDER_RESERVED,
            )
            and self.actor_type == InventoryActorType.CUSTOMER
            and self.source == InventorySource.ORDER_CHECKOUT
        ):
            valid_mapping = has_order and all_idempotency_fields_null
        elif (
            self.transaction_type == InventoryTransactionType.ORDER_CANCELLED
            and self.actor_type
            in (InventoryActorType.CUSTOMER, InventoryActorType.ADMIN)
            and self.source == InventorySource.ORDER_CANCELLATION
        ):
            valid_mapping = has_order and all_idempotency_fields_null

        if is_order_driven and (not has_order or not all_idempotency_fields_null):
            errors["order"] = (
                "Order-driven transactions require an order and no "
                "idempotency fields."
            )
        if not valid_mapping:
            errors["source"] = (
                "The transaction type, actor type, source, order, and "
                "idempotency fields do not match the approved mapping."
            )

        if valid_mapping and self.source == InventorySource.PRODUCT_CREATE:
            actor = self.actor
            if (
                not getattr(actor, "is_authenticated", False)
                or not actor.has_perm("products.add_product")
            ):
                errors["actor"] = (
                    "Product creation transactions require an authorized "
                    "product-adding user."
                )
        elif (
            valid_mapping
            and self.source == InventorySource.ADMIN_STOCK_ADJUSTMENT
        ):
            try:
                expected_principal_key = principal_key_for_admin(
                    actor=self.actor,
                )
            except (PermissionDenied, IdempotencyInputError) as exc:
                errors["actor"] = str(exc)
            else:
                if self.principal_key != expected_principal_key:
                    errors["principal_key"] = (
                        "Principal key must identify the authorized actor."
                    )

            try:
                if not isinstance(self.idempotency_key, bytes):
                    raise IdempotencyInputError(
                        "The idempotency key must be ASCII bytes."
                    )
                token = self.idempotency_key.decode("ascii")
                if validate_idempotency_token(token) != self.idempotency_key:
                    raise IdempotencyInputError(
                        "The idempotency key is invalid."
                    )
            except (UnicodeDecodeError, IdempotencyInputError) as exc:
                errors["idempotency_key"] = str(exc)

            fingerprint_payload = {
                "product_id": self.product_id,
                "transaction_type": self.transaction_type,
                "reason": self.reason,
            }
            if self.transaction_type == InventoryTransactionType.ADMIN_ADJUSTMENT:
                fingerprint_payload["actual_stock"] = self.new_stock
            else:
                fingerprint_payload["quantity"] = self.quantity
            try:
                expected_fingerprint = fingerprint_for_retry(
                    payload=fingerprint_payload,
                    stored_fingerprint_version=self.fingerprint_version,
                )
            except IdempotencyInputError as exc:
                errors["request_fingerprint"] = str(exc)
            else:
                if self.request_fingerprint != expected_fingerprint:
                    errors["request_fingerprint"] = (
                        "Request fingerprint does not match the transaction."
                    )
        elif (
            valid_mapping
            and self.source
            in (
                InventorySource.ORDER_CHECKOUT,
                InventorySource.ORDER_CANCELLATION,
            )
            and self.actor_type == InventoryActorType.CUSTOMER
            and has_order
            and self.order.customer_id != self.actor_id
        ):
            errors["actor"] = (
                "Customer order transactions must identify the order's customer."
            )
        elif (
            valid_mapping
            and self.source == InventorySource.SYSTEM_OPERATION
        ):
            errors["source"] = (
                "System inventory operations are disabled until a trusted "
                "operation is approved."
            )

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if not self._state.adding or self.pk is not None:
            raise ValidationError("Inventory transaction history is append-only.")
        if kwargs.get("force_update") or kwargs.get("update_fields") is not None:
            raise ValidationError("Inventory transaction history is append-only.")
        using = (
            kwargs.get("using")
            or self._state.db
            or router.db_for_write(type(self), instance=self)
        )
        kwargs["using"] = using
        if not transaction.get_connection(using).in_atomic_block:
            raise ValidationError(
                "Inventory transactions must be created in the "
                "stock-and-ledger transaction."
            )
        product_stock = (
            Product.objects.using(using)
            .select_for_update()
            .filter(pk=self.product_id)
            .values_list("stock_quantity", flat=True)
            .first()
        )
        if product_stock != self.new_stock:
            raise ValidationError(
                {
                    "new_stock": (
                        "Product stock must match the transaction's new stock."
                    )
                }
            )

        previous_transaction_stock = (
            type(self).objects.using(using)
            .filter(product_id=self.product_id)
            .select_for_update()
            .order_by("-pk")
            .values_list("new_stock", flat=True)
            .first()
        )
        expected_previous_stock = (
            0
            if previous_transaction_stock is None
            else previous_transaction_stock
        )
        if self.previous_stock != expected_previous_stock:
            raise ValidationError(
                {
                    "previous_stock": (
                        "Previous stock must match the latest ledger balance."
                    )
                }
            )

        self.full_clean()
        kwargs["force_insert"] = True
        result = super().save(*args, **kwargs)
        return result

    def delete(self, *args, **kwargs):
        raise ValidationError("Inventory transaction history is append-only.")
