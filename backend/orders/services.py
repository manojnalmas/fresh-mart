from collections.abc import Mapping

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404

from .models import DeliveryAddress


_ADDRESS_FIELDS = frozenset(
    {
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
    }
)


def _require_authenticated_user(user):
    if not getattr(user, "is_authenticated", False):
        raise PermissionDenied(
            "Authentication is required to manage delivery addresses."
        )


def _validate_address_id(address_id):
    if isinstance(address_id, str):
        address_id = address_id.strip()
        if not address_id.isdecimal():
            raise ValidationError(
                {"address_id": "Must be a positive integer."}
            )
        address_id = int(address_id)
    elif isinstance(address_id, bool) or not isinstance(address_id, int):
        raise ValidationError({"address_id": "Must be a positive integer."})

    if address_id < 1:
        raise ValidationError({"address_id": "Must be a positive integer."})
    return address_id


def _validate_address_data(validated_data):
    if not isinstance(validated_data, Mapping):
        raise ValidationError({"detail": "Address data must be an object."})

    invalid_fields = set(validated_data) - _ADDRESS_FIELDS
    if invalid_fields:
        raise ValidationError(
            {
                field: "This field cannot be set through the address service."
                for field in sorted(invalid_fields)
            }
        )
    return dict(validated_data)


def _lock_customer(user):
    return get_user_model().objects.select_for_update().get(pk=user.pk)


def _lock_customer_addresses(user):
    return list(
        DeliveryAddress.objects.select_for_update()
        .filter(user=user)
        .order_by("created_at", "pk")
    )


def _get_locked_address(addresses, address_id):
    address = next(
        (item for item in addresses if item.pk == address_id),
        None,
    )
    if address is None:
        raise Http404("Delivery address not found.")
    return address


def _clear_default_flags(addresses, *, keep_address=None):
    for existing in addresses:
        if (
            existing.is_default
            and (
                keep_address is None
                or existing.pk != keep_address.pk
            )
        ):
            existing.is_default = False
            existing.save(update_fields=("is_default", "updated_at"))


def _make_default(address, addresses):
    _clear_default_flags(addresses, keep_address=address)
    if not address.is_default:
        address.is_default = True
        address.save(update_fields=("is_default", "updated_at"))
    return address


def create_delivery_address(*, user, validated_data):
    _require_authenticated_user(user)
    address_data = _validate_address_data(validated_data)

    with transaction.atomic():
        customer = _lock_customer(user)
        addresses = _lock_customer_addresses(customer)
        if address_data.get("is_default", False):
            _clear_default_flags(addresses)
        return DeliveryAddress.objects.create(user=customer, **address_data)


def update_delivery_address(*, user, address_id, validated_data):
    _require_authenticated_user(user)
    address_id = _validate_address_id(address_id)
    address_data = _validate_address_data(validated_data)

    with transaction.atomic():
        customer = _lock_customer(user)
        addresses = _lock_customer_addresses(customer)
        address = _get_locked_address(addresses, address_id)

        for field, value in address_data.items():
            setattr(address, field, value)

        if address.is_default:
            _clear_default_flags(addresses, keep_address=address)
        address.save()
        return address


def delete_delivery_address(*, user, address_id):
    _require_authenticated_user(user)
    address_id = _validate_address_id(address_id)

    with transaction.atomic():
        customer = _lock_customer(user)
        addresses = _lock_customer_addresses(customer)
        address = _get_locked_address(addresses, address_id)
        was_default = address.is_default
        remaining_addresses = [
            item for item in addresses if item.pk != address.pk
        ]

        address.delete()
        if was_default and remaining_addresses:
            _make_default(remaining_addresses[0], remaining_addresses)


def set_default_delivery_address(*, user, address_id):
    _require_authenticated_user(user)
    address_id = _validate_address_id(address_id)

    with transaction.atomic():
        customer = _lock_customer(user)
        addresses = _lock_customer_addresses(customer)
        address = _get_locked_address(addresses, address_id)
        return _make_default(address, addresses)
