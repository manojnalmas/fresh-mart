from collections.abc import Mapping
from decimal import Decimal

from rest_framework import serializers

from .models import Cart, CartItem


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
    unit_price = serializers.DecimalField(
        source="product.price",
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    line_total = serializers.SerializerMethodField()
    available_stock = serializers.IntegerField(
        source="product.stock_quantity",
        read_only=True,
    )
    is_available = serializers.SerializerMethodField()

    class Meta:
        model = CartItem
        fields = (
            "id",
            "product_id",
            "product_name",
            "unit_price",
            "quantity",
            "line_total",
            "available_stock",
            "is_available",
        )
        read_only_fields = fields

    def get_line_total(self, item):
        return format(item.product.price * item.quantity, ".2f")

    def get_is_available(self, item):
        return (
            item.product.is_active
            and item.product.category.is_active
            and item.product.stock_quantity >= item.quantity
        )


class CartSerializer(serializers.ModelSerializer):
    items = CartItemSerializer(many=True, read_only=True)
    subtotal = serializers.SerializerMethodField()

    class Meta:
        model = Cart
        fields = ("id", "updated_at", "items", "subtotal")
        read_only_fields = fields

    def get_subtotal(self, cart):
        subtotal = sum(
            (item.product.price * item.quantity for item in cart.items.all()),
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
