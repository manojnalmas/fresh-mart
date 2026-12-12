from collections.abc import Mapping
from decimal import Decimal

from rest_framework import serializers

from .models import Category, Product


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
        return attrs
