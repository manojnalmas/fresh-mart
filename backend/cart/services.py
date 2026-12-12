from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Prefetch
from django.http import Http404

from products.models import Product

from .models import Cart, CartItem


def _require_authenticated_user(user):
    if not getattr(user, "is_authenticated", False):
        raise PermissionDenied("Authentication is required to access a cart.")


def _validate_positive_integer(value, field):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValidationError({field: "Must be a positive integer."})


def _get_active_product_for_update(product_id):
    product = (
        Product.objects.select_for_update()
        .select_related("category")
        .filter(
            pk=product_id,
            is_active=True,
            category__is_active=True,
        )
        .first()
    )
    if product is None:
        raise Http404("The product is not available.")
    return product


def _lock_cart_items(cart):
    return list(
        CartItem.objects.select_for_update()
        .filter(cart=cart)
        .order_by("pk")
    )


def _touch_cart(cart):
    cart.save(update_fields=("updated_at",))


def get_cart_for_user(user):
    _require_authenticated_user(user)
    items = CartItem.objects.select_related(
        "product",
        "product__category",
    ).order_by("pk")
    return (
        Cart.objects.filter(user=user)
        .prefetch_related(Prefetch("items", queryset=items))
        .first()
    )


def add_cart_item(*, user, product_id, quantity=1):
    _require_authenticated_user(user)
    _validate_positive_integer(product_id, "product_id")
    _validate_positive_integer(quantity, "quantity")

    try:
        with transaction.atomic():
            cart, _ = Cart.objects.select_for_update().get_or_create(user=user)
            items = _lock_cart_items(cart)
            product = _get_active_product_for_update(product_id)
            item = next(
                (cart_item for cart_item in items
                 if cart_item.product_id == product.pk),
                None,
            )
            new_quantity = quantity + (item.quantity if item is not None else 0)
            if new_quantity > product.stock_quantity:
                raise ValidationError(
                    {
                        "quantity": (
                            "Requested quantity exceeds available stock."
                        )
                    }
                )

            if item is None:
                item = CartItem(
                    cart=cart,
                    product=product,
                    quantity=new_quantity,
                )
                item.save()
                created = True
            else:
                item.quantity = new_quantity
                item.save(update_fields=("quantity", "updated_at"))
                created = False

            _touch_cart(cart)
            return item, created
    except IntegrityError as exc:
        raise ValidationError(
            {"detail": "The cart changed concurrently. Please retry the request."}
        ) from exc


def update_cart_item(*, user, item_id, quantity):
    _require_authenticated_user(user)
    _validate_positive_integer(item_id, "item_id")
    _validate_positive_integer(quantity, "quantity")

    with transaction.atomic():
        cart = Cart.objects.select_for_update().filter(user=user).first()
        if cart is None:
            raise Http404("Cart item not found.")

        items = _lock_cart_items(cart)
        item = next((cart_item for cart_item in items if cart_item.pk == item_id), None)
        if item is None:
            raise Http404("Cart item not found.")

        product = _get_active_product_for_update(item.product_id)
        if quantity > product.stock_quantity:
            raise ValidationError(
                {"quantity": "Requested quantity exceeds available stock."}
            )

        if quantity == item.quantity:
            return item

        item.quantity = quantity
        item.save(update_fields=("quantity", "updated_at"))
        _touch_cart(cart)
        return item


def delete_cart_item(*, user, item_id):
    _require_authenticated_user(user)
    _validate_positive_integer(item_id, "item_id")

    with transaction.atomic():
        cart = Cart.objects.select_for_update().filter(user=user).first()
        if cart is None:
            raise Http404("Cart item not found.")

        items = _lock_cart_items(cart)
        item = next((cart_item for cart_item in items if cart_item.pk == item_id), None)
        if item is None:
            raise Http404("Cart item not found.")

        item.delete()
        _touch_cart(cart)


def clear_cart(*, user):
    _require_authenticated_user(user)

    with transaction.atomic():
        cart = Cart.objects.select_for_update().filter(user=user).first()
        if cart is None:
            return False

        items = _lock_cart_items(cart)
        if not items:
            return False

        for item in items:
            item.delete()
        _touch_cart(cart)
        return True
