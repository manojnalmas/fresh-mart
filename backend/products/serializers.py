from collections.abc import Mapping
from decimal import Decimal

from rest_framework import serializers

from .models import (
    Category,
    InventoryTransactionType,
    Product,
    ProductBaseUnit,
    ProductCurrency,
    ProductMeasurementType,
    ProductPackageSizeUnit,
)

_PRODUCT_MEASUREMENT_FIELDS = (
    "measurement_type",
    "base_unit",
    "price_per_base_unit",
    "minimum_quantity",
    "quantity_step",
    "package_size_quantity",
    "package_size_unit",
)
_REQUIRED_PRODUCT_MEASUREMENT_FIELDS = (
    "measurement_type",
    "base_unit",
    "price_per_base_unit",
    "minimum_quantity",
    "quantity_step",
)
_PRODUCT_MEASUREMENT_BASE_UNITS = {
    ProductMeasurementType.WEIGHT: ProductBaseUnit.GRAM,
    ProductMeasurementType.VOLUME: ProductBaseUnit.MILLILITRE,
    ProductMeasurementType.COUNT: ProductBaseUnit.PIECE,
    ProductMeasurementType.PACKAGE: ProductBaseUnit.PACK,
}


class StrictModelSerializer(serializers.ModelSerializer):
    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            unknown_fields = set(data) - set(self.fields)
            read_only_fields = {
                name for name, field in self.fields.items() if field.read_only
            }
            supplied_read_only_fields = set(data) & read_only_fields
            errors = {
                field: ["Unknown field."]
                for field in sorted(unknown_fields)
            }
            errors.update(
                {
                    field: ["This field is read-only."]
                    for field in sorted(supplied_read_only_fields)
                }
            )
            if errors:
                raise serializers.ValidationError(errors)
        return super().to_internal_value(data)


class CategorySerializer(StrictModelSerializer):
    class Meta:
        model = Category
        fields = (
            "id",
            "name",
            "slug",
            "description",
            "is_active",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "created_at", "updated_at")


class AdminStockAdjustmentSerializer(serializers.Serializer):
    transaction_type = serializers.ChoiceField(
        choices=(
            InventoryTransactionType.STOCK_IN,
            InventoryTransactionType.STOCK_OUT,
            InventoryTransactionType.ADMIN_ADJUSTMENT,
        )
    )
    reason = serializers.CharField(
        allow_blank=False,
        trim_whitespace=True,
    )
    quantity = serializers.IntegerField(
        required=False,
        allow_null=False,
        min_value=1,
    )
    actual_stock = serializers.IntegerField(
        required=False,
        allow_null=False,
        min_value=0,
    )
    verify_stock_units = serializers.BooleanField(
        required=False,
        default=False,
    )

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            unknown_fields = set(data) - set(self.fields)
            if unknown_fields:
                raise serializers.ValidationError(
                    {
                        field: ["Unknown field."]
                        for field in sorted(unknown_fields)
                    }
                )

        return super().to_internal_value(data)

    def validate(self, attrs):
        attrs = super().validate(attrs)

        transaction_type = attrs["transaction_type"]
        reason = attrs["reason"]
        quantity = attrs.get("quantity")
        actual_stock = attrs.get("actual_stock")
        verify_stock_units = attrs["verify_stock_units"]

        if not reason.strip():
            raise serializers.ValidationError(
                {"reason": "A reason is required."}
            )
        attrs["reason"] = reason.strip()

        if verify_stock_units:
            raise serializers.ValidationError(
                {
                    "verify_stock_units": (
                        "Stock units can only be verified through the "
                        "physical stock-count workflow."
                    )
                }
            )

        if isinstance(self.initial_data, Mapping):
            for field in ("quantity", "actual_stock"):
                if (
                    field in self.initial_data
                    and isinstance(self.initial_data[field], bool)
                ):
                    raise serializers.ValidationError(
                        {field: "Must be an integer."}
                    )

        if transaction_type in (
            InventoryTransactionType.STOCK_IN,
            InventoryTransactionType.STOCK_OUT,
        ):
            if quantity is None:
                raise serializers.ValidationError(
                    {"quantity": "A positive quantity is required."}
                )
            if actual_stock is not None:
                raise serializers.ValidationError(
                    {
                        "actual_stock": (
                            "Only ADMIN_ADJUSTMENT accepts actual_stock."
                        )
                    }
                )
        elif transaction_type == InventoryTransactionType.ADMIN_ADJUSTMENT:
            if quantity is not None:
                raise serializers.ValidationError(
                    {"quantity": "Use actual_stock for ADMIN_ADJUSTMENT."}
                )
            if actual_stock is None:
                raise serializers.ValidationError(
                    {"actual_stock": "Non-negative actual_stock is required."}
                )

        return attrs


class AdminPhysicalStockCountSerializer(serializers.Serializer):
    actual_stock = serializers.IntegerField(min_value=0)
    reason = serializers.CharField(
        allow_blank=False,
        trim_whitespace=True,
    )
    verify_stock_units = serializers.BooleanField(
        required=False,
        default=False,
    )

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            unknown_fields = set(data) - set(self.fields)
            if unknown_fields:
                raise serializers.ValidationError(
                    {
                        field: ["Unknown field."]
                        for field in sorted(unknown_fields)
                    }
                )
            if isinstance(data.get("actual_stock"), bool):
                raise serializers.ValidationError(
                    {"actual_stock": "Must be an integer."}
                )
            if (
                "verify_stock_units" in data
                and not isinstance(data["verify_stock_units"], bool)
            ):
                raise serializers.ValidationError(
                    {"verify_stock_units": "Must be a boolean."}
                )

        return super().to_internal_value(data)

    def validate_reason(self, value):
        reason = value.strip()
        if not reason:
            raise serializers.ValidationError("A reason is required.")
        return reason


class AdminInventoryProductSerializer(serializers.ModelSerializer):
    category_is_active = serializers.BooleanField(
        source="category.is_active",
        read_only=True,
    )
    measurement_type = serializers.CharField(
        allow_null=True,
        read_only=True,
    )
    stock_base_unit = serializers.CharField(
        source="base_unit",
        allow_null=True,
        read_only=True,
    )
    recorded_stock_quantity = serializers.IntegerField(
        source="stock_quantity",
        read_only=True,
    )
    price_per_base_unit = serializers.DecimalField(
        max_digits=12,
        decimal_places=4,
        allow_null=True,
        read_only=True,
    )
    price_display_unit = serializers.CharField(
        source="base_unit",
        allow_null=True,
        read_only=True,
    )
    minimum_quantity = serializers.IntegerField(
        allow_null=True,
        read_only=True,
    )
    package_size_quantity = serializers.IntegerField(
        allow_null=True,
        read_only=True,
    )
    package_size_unit = serializers.CharField(
        allow_null=True,
        read_only=True,
    )
    currency = serializers.CharField(
        allow_null=True,
        read_only=True,
    )
    inventory_status = serializers.CharField(read_only=True)

    class Meta:
        model = Product
        fields = (
            "id",
            "name",
            "is_active",
            "category_is_active",
            "measurement_type",
            "stock_base_unit",
            "recorded_stock_quantity",
            "stock_unit_verified",
            "low_stock_threshold",
            "inventory_status",
            "price",
            "currency",
            "price_per_base_unit",
            "price_display_unit",
            "minimum_quantity",
            "package_size_quantity",
            "package_size_unit",
        )
        read_only_fields = fields


class AdminInventoryHistoryFilterSerializer(serializers.Serializer):
    product_id = serializers.IntegerField(required=False, min_value=1)
    record_type = serializers.ChoiceField(
        choices=("MOVEMENT", "PHYSICAL_COUNT"),
        required=False,
    )
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)
    transaction_type = serializers.ChoiceField(
        choices=InventoryTransactionType.choices,
        required=False,
    )

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            pagination_fields = {"page", "page_size"}
            unknown_fields = set(data) - set(self.fields) - pagination_fields
            if unknown_fields:
                raise serializers.ValidationError(
                    {
                        field: ["Unknown filter."]
                        for field in sorted(unknown_fields)
                    }
                )
        return super().to_internal_value(data)

    def validate(self, attrs):
        date_from = attrs.get("date_from")
        date_to = attrs.get("date_to")
        if date_from is not None and date_to is not None and date_from > date_to:
            raise serializers.ValidationError(
                {"date_to": "Must be on or after date_from."}
            )
        if (
            attrs.get("record_type") == "PHYSICAL_COUNT"
            and "transaction_type" in attrs
        ):
            raise serializers.ValidationError(
                {
                    "transaction_type": (
                        "This filter applies only to MOVEMENT records."
                    )
                }
            )
        return attrs


class AdminInventoryHistoryRecordSerializer(serializers.Serializer):
    record_type = serializers.CharField(source="history_record_type")
    transaction_id = serializers.IntegerField(
        source="history_transaction_id",
        allow_null=True,
    )
    audit_id = serializers.IntegerField(
        source="history_audit_id",
        allow_null=True,
    )
    product_id = serializers.IntegerField(source="history_product_id")
    product_name = serializers.CharField(source="history_product_name")
    transaction_type = serializers.CharField(
        source="history_transaction_type",
        allow_null=True,
    )
    quantity = serializers.IntegerField(
        source="history_quantity",
        allow_null=True,
    )
    previous_stock = serializers.IntegerField(
        source="history_previous_stock",
    )
    new_stock = serializers.IntegerField(
        source="history_new_stock",
        allow_null=True,
    )
    actual_stock = serializers.IntegerField(
        source="history_actual_stock",
        allow_null=True,
    )
    difference = serializers.IntegerField(
        source="history_difference",
        allow_null=True,
    )
    stock_unit = serializers.CharField(
        source="history_stock_unit",
        allow_null=True,
    )
    actor_type = serializers.CharField(source="history_actor_type")
    actor_id = serializers.IntegerField(
        source="history_actor_id",
        allow_null=True,
    )
    reason = serializers.CharField(source="history_reason")
    timestamp = serializers.DateTimeField(source="history_timestamp")
    verification_result = serializers.CharField(
        source="history_verification_result",
        allow_null=True,
    )
    source = serializers.CharField(
        source="history_source",
        allow_null=True,
    )
    reference_type = serializers.CharField(
        source="history_reference_type",
        allow_null=True,
    )
    reference_id = serializers.IntegerField(
        source="history_reference_id",
        allow_null=True,
    )


class ProductSerializer(StrictModelSerializer):
    category = serializers.PrimaryKeyRelatedField(
        queryset=Category.objects.filter(is_active=True)
    )
    category_name = serializers.CharField(
        source="category.name",
        read_only=True,
    )
    category_slug = serializers.SlugField(
        source="category.slug",
        read_only=True,
    )
    price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal("0.01"),
    )
    original_price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal("0.01"),
        required=False,
        allow_null=True,
    )
    stock_quantity = serializers.IntegerField(read_only=True)
    initial_stock = serializers.IntegerField(
        write_only=True,
        default=0,
        min_value=0,
    )
    low_stock_threshold = serializers.IntegerField(
        min_value=0,
        required=False,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance is None:
            for field_name in _PRODUCT_MEASUREMENT_FIELDS:
                self.fields[field_name].read_only = False

    class Meta:
        model = Product
        fields = (
            "id",
            "name",
            "slug",
            "description",
            "sku",
            "category",
            "category_name",
            "category_slug",
            "price",
            "original_price",
            "measurement_type",
            "base_unit",
            "price_per_base_unit",
            "minimum_quantity",
            "quantity_step",
            "package_size_quantity",
            "package_size_unit",
            "currency",
            "stock_quantity",
            "initial_stock",
            "low_stock_threshold",
            "image_url",
            "is_active",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "category_name",
            "category_slug",
            "measurement_type",
            "base_unit",
            "price_per_base_unit",
            "minimum_quantity",
            "quantity_step",
            "package_size_quantity",
            "package_size_unit",
            "currency",
            "stock_quantity",
            "created_at",
            "updated_at",
        )

    def validate(self, attrs):
        if self.instance is not None:
            if "initial_stock" in self.initial_data:
                raise serializers.ValidationError(
                    {
                        "initial_stock": (
                            "Initial stock may only be supplied when creating "
                            "a product."
                        )
                    }
                )
            attrs.pop("initial_stock", None)

        attrs = super().validate(attrs)
        price = attrs.get("price", getattr(self.instance, "price", None))
        original_price = attrs.get(
            "original_price",
            getattr(self.instance, "original_price", None),
        )
        if (
            original_price is not None
            and price is not None
            and original_price < price
        ):
            raise serializers.ValidationError(
                {
                    "original_price": (
                        "Original price must be greater than or equal to price."
                    )
                }
            )

        if self.instance is None:
            has_measurement_data = any(
                attrs.get(field_name) is not None
                for field_name in _PRODUCT_MEASUREMENT_FIELDS
            )
            if attrs.get("is_active", True) or has_measurement_data:
                errors = {}
                for field_name in _REQUIRED_PRODUCT_MEASUREMENT_FIELDS:
                    value = attrs.get(field_name)
                    if value is None or value == "":
                        errors[field_name] = [
                            "This field is required for a sellable product."
                        ]

                measurement_type = attrs.get("measurement_type")
                base_unit = attrs.get("base_unit")
                if (
                    measurement_type not in (None, "")
                    and measurement_type not in _PRODUCT_MEASUREMENT_BASE_UNITS
                ):
                    errors["measurement_type"] = [
                        "Select a valid measurement type."
                    ]
                expected_base_unit = _PRODUCT_MEASUREMENT_BASE_UNITS.get(
                    measurement_type
                )
                if (
                    expected_base_unit is not None
                    and base_unit not in (None, "")
                    and base_unit != expected_base_unit
                ):
                    errors["base_unit"] = [
                        "The base unit does not match the measurement type."
                    ]

                price_per_base_unit = attrs.get("price_per_base_unit")
                if (
                    price_per_base_unit is not None
                    and (
                        not price_per_base_unit.is_finite()
                        or price_per_base_unit <= 0
                    )
                ):
                    errors["price_per_base_unit"] = [
                        "Must be a finite positive amount."
                    ]

                for field_name in (
                    "minimum_quantity",
                    "quantity_step",
                    "package_size_quantity",
                ):
                    value = attrs.get(field_name)
                    if value is not None and (
                        isinstance(value, bool)
                        or not isinstance(value, int)
                        or value < 1
                    ):
                        errors[field_name] = [
                            "Must be a positive integer."
                        ]

                package_size_quantity = attrs.get("package_size_quantity")
                package_size_unit = attrs.get("package_size_unit")
                if measurement_type == ProductMeasurementType.PACKAGE:
                    if package_size_quantity is None:
                        errors["package_size_quantity"] = [
                            "This field is required for package products."
                        ]
                    if package_size_unit in (None, ""):
                        errors["package_size_unit"] = [
                            "This field is required for package products."
                        ]
                    elif package_size_unit not in ProductPackageSizeUnit.values:
                        errors["package_size_unit"] = [
                            "Select a valid package-size unit."
                        ]
                elif (
                    package_size_quantity is not None
                    or package_size_unit is not None
                ):
                    errors["package_size_quantity"] = [
                        "Package details are only valid for package products."
                    ]

                if errors:
                    raise serializers.ValidationError(errors)
                attrs["currency"] = ProductCurrency.INR
        return attrs
