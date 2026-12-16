from collections.abc import Mapping

from rest_framework import serializers

from .models import DeliveryAddress, Order, OrderItem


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


class DeliveryAddressSerializer(StrictModelSerializer):
    user = serializers.PrimaryKeyRelatedField(read_only=True)
    default_address_user_id = serializers.IntegerField(
        read_only=True,
        allow_null=True,
    )

    class Meta:
        model = DeliveryAddress
        fields = (
            "id",
            "user",
            "recipient_name",
            "phone_number",
            "address_line1",
            "address_line2",
            "city",
            "state",
            "postal_code",
            "country",
            "landmark",
            "is_default",
            "default_address_user_id",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "user",
            "default_address_user_id",
            "created_at",
            "updated_at",
        )


class CheckoutRequestSerializer(serializers.Serializer):
    delivery_address_id = serializers.IntegerField(min_value=1)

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


class OrderStatusUpdateSerializer(serializers.Serializer):
    order_status = serializers.ChoiceField(choices=Order.Status.choices)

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


class CheckoutOrderItemSerializer(serializers.ModelSerializer):
    product_id = serializers.IntegerField(read_only=True)
    unit_price = serializers.SerializerMethodField()
    line_total = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )

    class Meta:
        model = OrderItem
        fields = (
            "product_id",
            "product_name",
            "product_sku",
            "unit_price",
            "quantity",
            "line_total",
            "measurement_type",
            "base_unit",
            "package_size_quantity",
            "package_size_unit",
        )
        read_only_fields = fields

    def get_unit_price(self, item):
        decimal_places = 4 if item.measurement_type is not None else 2
        return format(item.unit_price, f".{decimal_places}f")


class CheckoutOrderResponseSerializer(serializers.ModelSerializer):
    items = CheckoutOrderItemSerializer(many=True, read_only=True)
    currency = serializers.CharField(read_only=True, allow_null=True)
    subtotal = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    shipping_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    tax_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    discount_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    total_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )

    class Meta:
        model = Order
        fields = (
            "id",
            "order_number",
            "order_status",
            "payment_method",
            "payment_status",
            "currency",
            "items",
            "subtotal",
            "shipping_amount",
            "tax_amount",
            "discount_amount",
            "total_amount",
        )
        read_only_fields = fields


class OrderHistorySerializer(serializers.ModelSerializer):
    currency = serializers.CharField(read_only=True, allow_null=True)
    subtotal = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    shipping_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    tax_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    discount_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    total_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )

    class Meta:
        model = Order
        fields = (
            "id",
            "order_number",
            "order_status",
            "payment_method",
            "payment_status",
            "currency",
            "subtotal",
            "shipping_amount",
            "tax_amount",
            "discount_amount",
            "total_amount",
            "created_at",
        )
        read_only_fields = fields


class OrderDetailSerializer(OrderHistorySerializer):
    items = CheckoutOrderItemSerializer(many=True, read_only=True)

    class Meta(OrderHistorySerializer.Meta):
        fields = OrderHistorySerializer.Meta.fields + (
            "items",
            "delivery_recipient_name",
            "delivery_phone_number",
            "delivery_address_line1",
            "delivery_address_line2",
            "delivery_city",
            "delivery_state",
            "delivery_postal_code",
            "delivery_country",
            "delivery_landmark",
        )
        read_only_fields = fields


class AdminOrderListSerializer(serializers.ModelSerializer):
    customer_email = serializers.EmailField(
        source="customer.email",
        read_only=True,
    )
    currency = serializers.CharField(read_only=True, allow_null=True)
    subtotal = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    shipping_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    tax_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    discount_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    total_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )

    class Meta:
        model = Order
        fields = (
            "id",
            "order_number",
            "customer_email",
            "order_status",
            "payment_method",
            "payment_status",
            "currency",
            "subtotal",
            "shipping_amount",
            "tax_amount",
            "discount_amount",
            "total_amount",
            "created_at",
        )
        read_only_fields = fields


class AdminOrderDetailSerializer(OrderDetailSerializer):
    customer_email = serializers.EmailField(
        source="customer.email",
        read_only=True,
    )

    class Meta(OrderDetailSerializer.Meta):
        fields = OrderDetailSerializer.Meta.fields + ("customer_email",)
        read_only_fields = fields
