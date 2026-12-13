from collections.abc import Mapping

from rest_framework import serializers

from .models import DeliveryAddress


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
