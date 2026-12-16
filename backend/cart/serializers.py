from collections.abc import Mapping
from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from .models import Cart, CartItem
from .services import (
    _validate_configured_quantity,
    calculate_cart_line_total as calculate_cart_item_line_total,
    get_cart_item_measurement_configuration,
    get_cart_item_unit_price as calculate_cart_item_unit_price,
)


def _raise_cart_api_validation_error(error):
    detail = (
        error.message_dict
        if hasattr(error, "message_dict")
        else error.messages
    )
    raise serializers.ValidationError(detail) from error


def _get_cart_api_measurement_configuration(item):
    try:
        return get_cart_item_measurement_configuration(item)
    except DjangoValidationError as error:
        _raise_cart_api_validation_error(error)


def _get_cart_api_unit_price(item):
    try:
        return calculate_cart_item_unit_price(item)
    except DjangoValidationError as error:
        _raise_cart_api_validation_error(error)


def _get_cart_api_line_total(item):
    try:
        return calculate_cart_item_line_total(item)
    except DjangoValidationError as error:
        _raise_cart_api_validation_error(error)


class StrictSerializer(serializers.Serializer):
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


class AddCartItemSerializer(StrictSerializer):
    product_id = serializers.IntegerField(min_value=1)
    quantity = serializers.IntegerField(
        min_value=1,
        required=False,
        default=1,
    )


class UpdateCartItemSerializer(StrictSerializer):
    quantity = serializers.IntegerField(min_value=1)


class CartItemSerializer(serializers.ModelSerializer):
    product_id = serializers.IntegerField(read_only=True)
    product_name = serializers.CharField(
        source="product.name",
        read_only=True,
    )
    measurement_type = serializers.CharField(
        read_only=True,
        allow_null=True,
    )
    base_unit = serializers.CharField(
        read_only=True,
        allow_null=True,
    )
    currency = serializers.CharField(
        source="product.currency",
        read_only=True,
        allow_null=True,
    )
    package_size_quantity = serializers.SerializerMethodField()
    package_size_unit = serializers.SerializerMethodField()
    unit_price = serializers.SerializerMethodField()
    line_total = serializers.SerializerMethodField()
    available_stock = serializers.SerializerMethodField()
    is_available = serializers.SerializerMethodField()

    class Meta:
        model = CartItem
        fields = (
            "id",
            "product_id",
            "product_name",
            "measurement_type",
            "base_unit",
            "currency",
            "package_size_quantity",
            "package_size_unit",
            "unit_price",
            "quantity",
            "line_total",
            "available_stock",
            "is_available",
        )
        read_only_fields = fields

    def get_unit_price(self, item):
        return format(_get_cart_api_unit_price(item), "f")

    def get_line_total(self, item):
        return format(
            _get_cart_api_line_total(item),
            ".2f",
        )

    def get_package_size_quantity(self, item):
        configuration = _get_cart_api_measurement_configuration(item)
        if (
            configuration is None
            or configuration["measurement_type"] != "PACKAGE"
        ):
            return None
        return configuration["package_size_quantity"]

    def get_package_size_unit(self, item):
        configuration = _get_cart_api_measurement_configuration(item)
        if (
            configuration is None
            or configuration["measurement_type"] != "PACKAGE"
        ):
            return None
        return configuration["package_size_unit"]

    def get_available_stock(self, item):
        configuration = _get_cart_api_measurement_configuration(item)
        if configuration is not None and not item.product.stock_unit_verified:
            return None
        return item.product.stock_quantity

    def get_is_available(self, item):
        product = item.product
        if not product.is_active or not product.category.is_active:
            return False

        configuration = _get_cart_api_measurement_configuration(item)
        if configuration is not None and not product.stock_unit_verified:
            return False
        if configuration is not None:
            try:
                _validate_configured_quantity(item.quantity, configuration)
            except DjangoValidationError:
                return False
        return product.stock_quantity >= item.quantity


class CartSerializer(serializers.ModelSerializer):
    items = CartItemSerializer(many=True, read_only=True)
    subtotal = serializers.SerializerMethodField()

    class Meta:
        model = Cart
        fields = ("id", "updated_at", "items", "subtotal")
        read_only_fields = fields

    def get_subtotal(self, cart):
        subtotal = sum(
            (
                _get_cart_api_line_total(item)
                for item in cart.items.all()
            ),
            Decimal("0.00"),
        )
        return format(subtotal, ".2f")


def empty_cart_data():
    return {
        "id": None,
        "updated_at": None,
        "items": [],
        "subtotal": "0.00",
    }
