from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
import time

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import (
    IntegrityError,
    close_old_connections,
    connection,
    connections,
    transaction,
)
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from rest_framework.test import APIClient

from products.models import Category, InventoryTransaction, Product
from products.services import create_product

from .models import Cart, CartItem
from .services import add_cart_item


class CartTestDataMixin:
    def setUp(self):
        super().setUp()
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            email="cart-customer@example.com",
            password="test-password",
        )
        self.other_user = user_model.objects.create_user(
            email="other-cart-customer@example.com",
            password="test-password",
        )
        self.stock_admin = user_model.objects.create_user(
            email="cart-stock-admin@example.com",
            password="test-password",
        )
        self.stock_admin.is_staff = True
        self.stock_admin.save(update_fields=("is_staff",))
        add_product_permission = Permission.objects.get(
            codename="add_product",
            content_type__app_label="products",
        )
        self.stock_admin.user_permissions.add(add_product_permission)
        self.category = Category.objects.create(
            name="Cart Test Category",
            slug="cart-test-category",
        )
        self.product = self.create_product(
            suffix="default",
            category=self.category,
            stock=5,
        )
        self.client = self.authenticated_client(self.user)

    def create_product(self, *, suffix, category, stock, price="4.25"):
        return create_product(
            validated_data={
                "name": f"Cart Product {suffix}",
                "slug": f"cart-product-{suffix}",
                "sku": f"CART-PRODUCT-{suffix.upper()}",
                "category": category,
                "price": Decimal(price),
                "initial_stock": stock,
            },
            actor=self.stock_admin,
        )

    def authenticated_client(self, user, *, enforce_csrf_checks=False):
        client = APIClient(enforce_csrf_checks=enforce_csrf_checks)
        self.assertTrue(
            client.login(email=user.email, password="test-password")
        )
        client.get("/api/v1/auth/csrf/")
        return client

    def cart_url(self):
        return reverse("cart:detail")

    def cart_items_url(self):
        return reverse("cart:item-list")

    def cart_item_url(self, item_id):
        return reverse("cart:item-detail", kwargs={"pk": item_id})

    def add_product(self, *, client=None, product=None, quantity=1, **extra):
        client = client or self.client
        product = product or self.product
        payload = {
            "product_id": product.pk,
            "quantity": quantity,
            **extra,
        }
        return client.post(self.cart_items_url(), payload, format="json")


class CartAPITests(CartTestDataMixin, TestCase):
    def test_cart_requires_authentication(self):
        client = APIClient()

        self.assertEqual(client.get(self.cart_url()).status_code, 403)
        self.assertEqual(
            client.post(
                self.cart_items_url(),
                {"product_id": self.product.pk},
                format="json",
            ).status_code,
            403,
        )

    def test_get_empty_cart_does_not_create_a_cart_record(self):
        response = self.client.get(self.cart_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {
                "id": None,
                "updated_at": None,
                "items": [],
                "subtotal": "0.00",
            },
        )
        self.assertFalse(Cart.objects.filter(user=self.user).exists())
        self.assertEqual(self.client.delete(self.cart_url()).status_code, 204)
        self.assertFalse(Cart.objects.filter(user=self.user).exists())

    def test_csrf_is_required_for_cart_mutations(self):
        client = self.authenticated_client(
            self.user,
            enforce_csrf_checks=True,
        )
        csrf_token = client.cookies["csrftoken"].value
        post_url = self.cart_items_url()
        payload = {"product_id": self.product.pk}

        self.assertEqual(
            client.post(post_url, payload, format="json").status_code,
            403,
        )
        created = client.post(
            post_url,
            payload,
            format="json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(created.status_code, 201)

        item_url = self.cart_item_url(created.data["id"])
        self.assertEqual(
            client.patch(
                item_url,
                {"quantity": 2},
                format="json",
            ).status_code,
            403,
        )
        self.assertEqual(client.delete(item_url).status_code, 403)
        self.assertEqual(client.delete(self.cart_url()).status_code, 403)

    def test_add_uses_database_product_data_and_does_not_reserve_stock(self):
        transaction_count = InventoryTransaction.objects.count()

        response = self.add_product(quantity=2)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["product_id"], self.product.pk)
        self.assertEqual(response.data["product_name"], self.product.name)
        self.assertEqual(response.data["unit_price"], "4.25")
        self.assertEqual(response.data["line_total"], "8.50")
        self.assertEqual(response.data["available_stock"], 5)
        self.assertTrue(response.data["is_available"])

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 5)
        self.assertEqual(InventoryTransaction.objects.count(), transaction_count)

    def test_duplicate_add_increments_existing_product_quantity(self):
        first = self.add_product(quantity=2)
        second = self.add_product(quantity=2)

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.data["id"], second.data["id"])
        self.assertEqual(second.data["quantity"], 4)
        self.assertEqual(CartItem.objects.filter(cart__user=self.user).count(), 1)

    def test_unknown_and_client_controlled_fields_are_rejected(self):
        for field, value in (
            ("name", "Forged product"),
            ("price", "0.01"),
            ("user_id", self.other_user.pk),
            ("stock_quantity", 999),
        ):
            with self.subTest(field=field):
                response = self.add_product(quantity=1, **{field: value})
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.data)

        self.assertFalse(Cart.objects.filter(user=self.user).exists())
        self.assertFalse(CartItem.objects.filter(cart__user=self.user).exists())

    def test_patch_rejects_client_controlled_fields(self):
        added = self.add_product()
        item_url = self.cart_item_url(added.data["id"])

        for field, value in (
            ("product_id", self.other_user.pk),
            ("price", "0.01"),
            ("name", "Forged product"),
            ("user_id", self.other_user.pk),
            ("stock_quantity", 999),
        ):
            with self.subTest(field=field):
                response = self.client.patch(
                    item_url,
                    {"quantity": 2, field: value},
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.data)

        self.assertEqual(
            CartItem.objects.get(pk=added.data["id"]).quantity,
            1,
        )

    def test_nonpositive_or_invalid_quantities_are_rejected(self):
        for quantity in (0, -1, "not-an-integer"):
            with self.subTest(quantity=quantity):
                response = self.add_product(quantity=quantity)
                self.assertEqual(response.status_code, 400)

        self.assertFalse(Cart.objects.filter(user=self.user).exists())

    def test_add_and_update_enforce_available_stock(self):
        too_many = self.add_product(quantity=6)
        self.assertEqual(too_many.status_code, 400)
        self.assertFalse(Cart.objects.filter(user=self.user).exists())

        added = self.add_product(quantity=3)
        self.assertEqual(added.status_code, 201)
        item_url = self.cart_item_url(added.data["id"])

        too_many_after_add = self.client.patch(
            item_url,
            {"quantity": 6},
            format="json",
        )
        self.assertEqual(too_many_after_add.status_code, 400)
        item = CartItem.objects.get(pk=added.data["id"])
        self.assertEqual(item.quantity, 3)

    def test_inactive_products_and_categories_cannot_be_added(self):
        inactive_product = self.create_product(
            suffix="inactive-product",
            category=self.category,
            stock=2,
        )
        inactive_product.is_active = False
        inactive_product.save(update_fields=("is_active",))

        inactive_category = Category.objects.create(
            name="Cart Inactive Category",
            slug="cart-inactive-category",
        )
        inactive_category_product = self.create_product(
            suffix="inactive-category-product",
            category=inactive_category,
            stock=2,
        )
        inactive_category.is_active = False
        inactive_category.save(update_fields=("is_active",))

        for product in (inactive_product, inactive_category_product):
            with self.subTest(product=product.slug):
                response = self.add_product(product=product)
                self.assertEqual(response.status_code, 404)

        self.assertFalse(Cart.objects.filter(user=self.user).exists())

    def test_cart_is_isolated_between_users(self):
        added = self.add_product()
        other_client = self.authenticated_client(self.other_user)

        other_cart = other_client.get(self.cart_url())
        self.assertEqual(other_cart.status_code, 200)
        self.assertIsNone(other_cart.data["id"])
        self.assertEqual(other_cart.data["items"], [])
        self.assertEqual(
            other_client.patch(
                self.cart_item_url(added.data["id"]),
                {"quantity": 2},
                format="json",
            ).status_code,
            404,
        )
        self.assertEqual(
            other_client.delete(
                self.cart_item_url(added.data["id"])
            ).status_code,
            404,
        )
        self.assertEqual(CartItem.objects.get(pk=added.data["id"]).quantity, 1)

    def test_patch_uses_current_database_price_and_noop_keeps_timestamp(self):
        added = self.add_product()
        cart = Cart.objects.get(user=self.user)
        original_updated_at = cart.updated_at

        unchanged = self.client.patch(
            self.cart_item_url(added.data["id"]),
            {"quantity": 1},
            format="json",
        )
        self.assertEqual(unchanged.status_code, 200)
        cart.refresh_from_db()
        self.assertEqual(cart.updated_at, original_updated_at)

        self.product.price = Decimal("5.75")
        self.product.save(update_fields=("price",))
        response = self.client.get(self.cart_url())
        self.assertEqual(response.data["items"][0]["unit_price"], "5.75")
        self.assertEqual(response.data["subtotal"], "5.75")

    def test_cart_timestamp_changes_only_for_successful_mutations(self):
        added = self.add_product()
        cart = Cart.objects.get(user=self.user)
        initial_updated_at = cart.updated_at

        rejected = self.client.patch(
            self.cart_item_url(added.data["id"]),
            {"quantity": 6},
            format="json",
        )
        self.assertEqual(rejected.status_code, 400)
        cart.refresh_from_db()
        self.assertEqual(cart.updated_at, initial_updated_at)

        time.sleep(0.02)
        updated = self.client.patch(
            self.cart_item_url(added.data["id"]),
            {"quantity": 2},
            format="json",
        )
        self.assertEqual(updated.status_code, 200)
        cart.refresh_from_db()
        self.assertGreater(cart.updated_at, initial_updated_at)
        updated_at_after_patch = cart.updated_at

        time.sleep(0.02)
        deleted = self.client.delete(self.cart_item_url(added.data["id"]))
        self.assertEqual(deleted.status_code, 204)
        cart.refresh_from_db()
        self.assertGreater(cart.updated_at, updated_at_after_patch)
        self.assertFalse(CartItem.objects.filter(cart=cart).exists())

    def test_delete_cart_clears_items_and_noop_clear_keeps_timestamp(self):
        self.add_product(quantity=2)
        cart = Cart.objects.get(user=self.user)
        initial_updated_at = cart.updated_at

        time.sleep(0.02)
        response = self.client.delete(self.cart_url())

        self.assertEqual(response.status_code, 204)
        self.assertFalse(CartItem.objects.filter(cart=cart).exists())
        cart.refresh_from_db()
        self.assertGreater(cart.updated_at, initial_updated_at)
        updated_at_after_clear = cart.updated_at

        self.assertEqual(self.client.delete(self.cart_url()).status_code, 204)
        cart.refresh_from_db()
        self.assertEqual(cart.updated_at, updated_at_after_clear)

    def test_quantity_is_enforced_by_model_and_database_constraints(self):
        cart = Cart.objects.create(user=self.user)

        with self.assertRaises(ValidationError):
            CartItem.objects.create(
                cart=cart,
                product=self.product,
                quantity=0,
            )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                CartItem.objects.bulk_create(
                    [
                        CartItem(
                            cart=cart,
                            product=self.product,
                            quantity=0,
                        )
                    ]
                )

    def test_cart_product_pair_is_database_unique(self):
        cart = Cart.objects.create(user=self.user)
        CartItem.objects.create(
            cart=cart,
            product=self.product,
            quantity=1,
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                CartItem.objects.bulk_create(
                    [
                        CartItem(
                            cart=cart,
                            product=self.product,
                            quantity=2,
                        )
                    ]
                )


class CartMutationConcurrencyTests(CartTestDataMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.assertEqual(
            connection.vendor,
            "mysql",
            "Cart concurrency tests require the configured MySQL backend.",
        )
        self.product = self.create_product(
            suffix="concurrent",
            category=self.category,
            stock=1,
        )

    @staticmethod
    def _add_in_thread(barrier, user_id, product_id):
        close_old_connections()
        try:
            user = get_user_model().objects.get(pk=user_id)
            with connection.cursor() as cursor:
                cursor.execute("SELECT CONNECTION_ID()")
                connection_id = cursor.fetchone()[0]

            barrier.wait(timeout=30)
            try:
                item, created = add_cart_item(
                    user=user,
                    product_id=product_id,
                    quantity=1,
                )
                return {
                    "result": "added" if created else "incremented",
                    "item_id": item.pk,
                    "connection_id": connection_id,
                }
            except ValidationError:
                return {
                    "result": "stock_rejected",
                    "connection_id": connection_id,
                }
        finally:
            connections.close_all()

    def test_concurrent_adds_do_not_duplicate_or_exceed_stock(self):
        barrier = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(
                    self._add_in_thread,
                    barrier,
                    self.user.pk,
                    self.product.pk,
                )
                for _ in range(2)
            ]
            results = [future.result(timeout=60) for future in futures]

        self.assertEqual(
            sorted(result["result"] for result in results),
            ["added", "stock_rejected"],
        )
        self.assertEqual(
            len({result["connection_id"] for result in results}),
            2,
        )
        self.assertEqual(
            CartItem.objects.filter(cart__user=self.user).count(),
            1,
        )
        item = CartItem.objects.get(cart__user=self.user)
        self.assertEqual(item.quantity, 1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 1)
