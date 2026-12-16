from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from importlib import import_module
from threading import Barrier
from types import SimpleNamespace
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
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import ProjectState
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.urls import reverse
from rest_framework.test import APIClient

from products.models import Category, InventoryTransaction, Product
from products.services import create_product

from .models import Cart, CartItem
from .services import add_cart_item


class CartMeasurementSnapshotValidationTests(SimpleTestCase):
    def setUp(self):
        self.migration = import_module(
            "cart.migrations."
            "0003_cartitem_measurement_snapshot_backfill"
        )

    def product(self, **overrides):
        values = {
            "measurement_type": "WEIGHT",
            "base_unit": "g",
            "price_per_base_unit": Decimal("0.1800"),
            "minimum_quantity": 250,
            "quantity_step": 250,
            "package_size_quantity": None,
            "package_size_unit": None,
            "currency": "INR",
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def cart_item(self, measurement_type=None, base_unit=None):
        return SimpleNamespace(
            measurement_type=measurement_type,
            base_unit=base_unit,
        )

    def test_product_configuration_must_be_complete_and_valid(self):
        get_snapshot = self.migration._product_measurement_snapshot

        self.assertEqual(
            get_snapshot(self.product()),
            ("WEIGHT", "g"),
        )
        self.assertIsNone(
            get_snapshot(
                self.product(
                    measurement_type=None,
                    base_unit=None,
                    price_per_base_unit=None,
                    minimum_quantity=None,
                    quantity_step=None,
                    currency=None,
                )
            )
        )
        with self.assertRaisesRegex(ValueError, "incomplete or invalid"):
            get_snapshot(self.product(minimum_quantity=None))
        with self.assertRaisesRegex(ValueError, "package configuration"):
            get_snapshot(
                self.product(
                    measurement_type="PACKAGE",
                    base_unit="pack",
                    package_size_quantity=None,
                    package_size_unit="g",
                )
            )

    def test_snapshot_validation_rejects_ambiguous_legacy_units(self):
        get_snapshot = self.migration._product_measurement_snapshot
        backfill_value = self.migration._snapshot_backfill_value
        product_snapshot = get_snapshot(self.product())

        with self.assertRaisesRegex(ValueError, "legacy quantity.*trusted"):
            backfill_value(self.cart_item(), product_snapshot)
        self.assertIsNone(
            backfill_value(
                self.cart_item(),
                get_snapshot(
                    self.product(
                        measurement_type=None,
                        base_unit=None,
                        price_per_base_unit=None,
                        minimum_quantity=None,
                        quantity_step=None,
                        currency=None,
                    )
                ),
            )
        )
        self.assertIsNone(
            backfill_value(
                self.cart_item("WEIGHT", "g"),
                product_snapshot,
            )
        )
        with self.assertRaisesRegex(ValueError, "incomplete"):
            backfill_value(self.cart_item("WEIGHT", None), product_snapshot)
        with self.assertRaisesRegex(ValueError, "invalid"):
            backfill_value(self.cart_item("WEIGHT", "ml"), product_snapshot)
        with self.assertRaisesRegex(ValueError, "conflicts"):
            backfill_value(self.cart_item("VOLUME", "ml"), product_snapshot)
        with self.assertRaisesRegex(ValueError, "unconfigured product"):
            backfill_value(self.cart_item("WEIGHT", "g"), None)

    def test_migration_reverse_operation_succeeds(self):
        operation = self.migration.Migration.operations[0]
        self.assertIs(
            operation.reverse_code,
            self.migration.migrations.RunPython.noop,
        )
        state = ProjectState()
        schema_editor = SimpleNamespace(
            connection=SimpleNamespace(
                alias="default",
                in_atomic_block=False,
            )
        )

        operation.database_backwards(
            "cart",
            schema_editor,
            state,
            state,
        )


class CartMeasurementSnapshotMigrationTests(TransactionTestCase):
    reset_sequences = True

    def test_forward_migration_aborts_on_ambiguous_quantities_before_updating(
        self,
    ):
        executor = MigrationExecutor(connection)
        historical_targets = [
            ("products", "0005_stock_unit_verified"),
            (
                "cart",
                "0002_cartitem_base_unit_cartitem_measurement_type_and_more",
            ),
        ]
        historical_apps = executor.loader.project_state(
            historical_targets
        ).apps
        alias = connection.alias
        User = get_user_model()
        user_one = User.objects.create_user(
            email="snapshot-migration-one@example.com",
            password="test-password",
        )
        user_two = User.objects.create_user(
            email="snapshot-migration-two@example.com",
            password="test-password",
        )
        Category = historical_apps.get_model("products", "Category")
        Product = historical_apps.get_model("products", "Product")
        Cart = historical_apps.get_model("cart", "Cart")
        CartItem = historical_apps.get_model("cart", "CartItem")

        category = Category.objects.using(alias).create(
            name="Snapshot Migration Category",
            slug="snapshot-migration-category",
        )

        def create_product(suffix, *, configured):
            configuration = {
                "measurement_type": "WEIGHT",
                "base_unit": "g",
                "price_per_base_unit": Decimal("0.1800"),
                "minimum_quantity": 250,
                "quantity_step": 250,
                "package_size_quantity": None,
                "package_size_unit": None,
                "currency": "INR",
            }
            if not configured:
                configuration = {
                    field: None for field in configuration
                }
            return Product.objects.using(alias).create(
                name=f"Snapshot Migration Product {suffix}",
                slug=f"snapshot-migration-{suffix}",
                sku=f"SNAPSHOT-MIGRATION-{suffix.upper()}",
                category_id=category.pk,
                price=Decimal("1.00"),
                stock_quantity=1000,
                **configuration,
            )

        configured_product = create_product("configured", configured=True)
        matching_product = create_product("matching", configured=True)
        unconfigured_product = create_product("legacy", configured=False)
        first_cart = Cart.objects.using(alias).create(user_id=user_one.pk)
        second_cart = Cart.objects.using(alias).create(user_id=user_two.pk)
        null_snapshot_item = CartItem.objects.using(alias).create(
            cart_id=first_cart.pk,
            product_id=configured_product.pk,
            quantity=250,
        )
        unconfigured_item = CartItem.objects.using(alias).create(
            cart_id=first_cart.pk,
            product_id=unconfigured_product.pk,
            quantity=1,
        )
        matching_item = CartItem.objects.using(alias).create(
            cart_id=first_cart.pk,
            product_id=matching_product.pk,
            quantity=250,
            measurement_type="WEIGHT",
            base_unit="g",
        )
        conflicting_item = CartItem.objects.using(alias).create(
            cart_id=second_cart.pk,
            product_id=configured_product.pk,
            quantity=250,
            measurement_type="VOLUME",
            base_unit="ml",
        )

        migration = import_module(
            "cart.migrations."
            "0003_cartitem_measurement_snapshot_backfill"
        )
        operation = migration.Migration.operations[0]
        schema_editor = SimpleNamespace(connection=connection)
        with self.assertRaisesRegex(
            RuntimeError,
            f"CartItem {null_snapshot_item.pk}.*legacy quantity",
        ):
            operation.code(historical_apps, schema_editor)

        null_snapshot_item.refresh_from_db()
        self.assertIsNone(null_snapshot_item.measurement_type)
        self.assertIsNone(null_snapshot_item.base_unit)
        matching_item.refresh_from_db()
        self.assertEqual(matching_item.measurement_type, "WEIGHT")
        self.assertEqual(matching_item.base_unit, "g")
        self.assertEqual(conflicting_item.measurement_type, "VOLUME")
        self.assertEqual(conflicting_item.base_unit, "ml")

        conflicting_item.delete()
        null_snapshot_item.delete()

        operation.code(historical_apps, schema_editor)

        self.assertFalse(
            CartItem.objects.using(alias)
            .filter(pk=null_snapshot_item.pk)
            .exists()
        )
        unconfigured_item.refresh_from_db()
        matching_item.refresh_from_db()
        self.assertIsNone(unconfigured_item.measurement_type)
        self.assertIsNone(unconfigured_item.base_unit)
        self.assertEqual(matching_item.measurement_type, "WEIGHT")
        self.assertEqual(matching_item.base_unit, "g")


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

    def create_measured_product(
        self,
        *,
        suffix,
        measurement_type,
        base_unit,
        price_per_base_unit,
        stock,
        minimum_quantity=1,
        quantity_step=1,
        package_size_quantity=None,
        package_size_unit=None,
        stock_unit_verified=True,
    ):
        product = self.create_product(
            suffix=suffix,
            category=self.category,
            stock=stock,
        )
        product.measurement_type = measurement_type
        product.base_unit = base_unit
        product.price_per_base_unit = Decimal(price_per_base_unit)
        product.minimum_quantity = minimum_quantity
        product.quantity_step = quantity_step
        product.package_size_quantity = package_size_quantity
        product.package_size_unit = package_size_unit
        product.currency = "INR"
        product.stock_unit_verified = stock_unit_verified
        product.save(
            update_fields=(
                "measurement_type",
                "base_unit",
                "price_per_base_unit",
                "minimum_quantity",
                "quantity_step",
                "package_size_quantity",
                "package_size_unit",
                "currency",
                "stock_unit_verified",
            )
        )
        return product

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

    def test_measurement_unit_pair_is_enforced_by_database_constraint(self):
        cart = Cart.objects.create(user=self.user)
        invalid_pairs = (
            ("WEIGHT", "ml"),
            ("VOLUME", "g"),
            ("COUNT", "pack"),
            ("PACKAGE", "pc"),
            ("WEIGHT", None),
        )

        for index, (measurement_type, base_unit) in enumerate(invalid_pairs):
            with self.subTest(
                measurement_type=measurement_type,
                base_unit=base_unit,
            ):
                product = self.create_product(
                    suffix=f"invalid-measurement-unit-{index}",
                    category=self.category,
                    stock=1,
                )
                item = CartItem(
                    cart=cart,
                    product=product,
                    quantity=1,
                    measurement_type=measurement_type,
                    base_unit=base_unit,
                )
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        CartItem.objects.bulk_create([item])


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


class MeasurementAwareCartTests(CartTestDataMixin, TestCase):
    def test_weight_pricing_uses_gram_quantity(self):
        product = self.create_measured_product(
            suffix="weight-pricing",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            minimum_quantity=250,
            quantity_step=250,
            stock=1000,
        )

        response = self.add_product(product=product, quantity=250)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["measurement_type"], "WEIGHT")
        self.assertEqual(response.data["base_unit"], "g")
        self.assertEqual(response.data["unit_price"], "0.1800")
        self.assertEqual(response.data["line_total"], "45.00")
        self.assertEqual(response.data["currency"], "INR")

    def test_volume_pricing_uses_millilitre_quantity(self):
        product = self.create_measured_product(
            suffix="volume-pricing",
            measurement_type="VOLUME",
            base_unit="ml",
            price_per_base_unit="0.0600",
            minimum_quantity=250,
            quantity_step=250,
            stock=1000,
        )

        response = self.add_product(product=product, quantity=500)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["measurement_type"], "VOLUME")
        self.assertEqual(response.data["base_unit"], "ml")
        self.assertEqual(response.data["line_total"], "30.00")

    def test_count_pricing_uses_piece_quantity(self):
        product = self.create_measured_product(
            suffix="count-pricing",
            measurement_type="COUNT",
            base_unit="pc",
            price_per_base_unit="7.0000",
            stock=10,
        )

        response = self.add_product(product=product, quantity=2)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["measurement_type"], "COUNT")
        self.assertEqual(response.data["base_unit"], "pc")
        self.assertEqual(response.data["line_total"], "14.00")

    def test_package_pricing_reports_contents_separately(self):
        product = self.create_measured_product(
            suffix="package-pricing",
            measurement_type="PACKAGE",
            base_unit="pack",
            price_per_base_unit="180.0000",
            package_size_quantity=125,
            package_size_unit="g",
            stock=10,
        )

        response = self.add_product(product=product, quantity=2)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["measurement_type"], "PACKAGE")
        self.assertEqual(response.data["base_unit"], "pack")
        self.assertEqual(response.data["unit_price"], "180.0000")
        self.assertEqual(response.data["line_total"], "360.00")
        self.assertEqual(response.data["package_size_quantity"], 125)
        self.assertEqual(response.data["package_size_unit"], "g")

    def test_measured_quantity_below_minimum_is_rejected(self):
        product = self.create_measured_product(
            suffix="minimum-quantity",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            minimum_quantity=250,
            quantity_step=250,
            stock=1000,
        )

        response = self.add_product(product=product, quantity=200)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(CartItem.objects.filter(product=product).exists())

    def test_measured_quantity_must_follow_step(self):
        product = self.create_measured_product(
            suffix="quantity-step",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            minimum_quantity=250,
            quantity_step=250,
            stock=1000,
        )

        response = self.add_product(product=product, quantity=300)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(CartItem.objects.filter(product=product).exists())

    def test_unverified_measured_stock_cannot_be_purchased(self):
        product = self.create_measured_product(
            suffix="unverified-stock",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            minimum_quantity=250,
            quantity_step=250,
            stock=1000,
            stock_unit_verified=False,
        )

        response = self.add_product(product=product, quantity=250)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(CartItem.objects.filter(product=product).exists())
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 1000)

    def test_quantity_above_verified_stock_is_rejected(self):
        product = self.create_measured_product(
            suffix="insufficient-measured-stock",
            measurement_type="VOLUME",
            base_unit="ml",
            price_per_base_unit="0.0600",
            minimum_quantity=250,
            quantity_step=250,
            stock=499,
        )

        response = self.add_product(product=product, quantity=500)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(CartItem.objects.filter(product=product).exists())
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 499)

    def test_snapshot_mismatch_is_rejected_on_update_and_get(self):
        product = self.create_measured_product(
            suffix="snapshot-mismatch",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            minimum_quantity=250,
            quantity_step=250,
            stock=1000,
        )
        added = self.add_product(product=product, quantity=250)
        self.assertEqual(added.status_code, 201)

        product.measurement_type = "VOLUME"
        product.base_unit = "ml"
        product.price_per_base_unit = Decimal("0.0600")
        product.save(
            update_fields=(
                "measurement_type",
                "base_unit",
                "price_per_base_unit",
            )
        )

        update_response = self.client.patch(
            self.cart_item_url(added.data["id"]),
            {"quantity": 500},
            format="json",
        )
        self.assertEqual(update_response.status_code, 400)
        self.assertIn("product", update_response.data)
        self.assertIn("snapshot conflicts", str(update_response.data))

        get_response = self.client.get(self.cart_url())
        self.assertEqual(get_response.status_code, 400)
        self.assertIn("product", get_response.data)
        self.assertIn("snapshot conflicts", str(get_response.data))

        item = CartItem.objects.get(pk=added.data["id"])
        self.assertEqual(item.quantity, 250)
        self.assertEqual(item.measurement_type, "WEIGHT")
        self.assertEqual(item.base_unit, "g")

    def test_item_is_unavailable_when_minimum_quantity_changes(self):
        product = self.create_measured_product(
            suffix="changed-minimum-quantity",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            minimum_quantity=250,
            quantity_step=250,
            stock=1000,
        )
        added = self.add_product(product=product, quantity=500)
        self.assertEqual(added.status_code, 201)

        product.minimum_quantity = 750
        product.save(update_fields=("minimum_quantity",))

        response = self.client.get(self.cart_url())

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data["items"][0]["is_available"])

    def test_item_is_unavailable_when_quantity_step_changes(self):
        product = self.create_measured_product(
            suffix="changed-quantity-step",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            minimum_quantity=250,
            quantity_step=250,
            stock=1000,
        )
        added = self.add_product(product=product, quantity=500)
        self.assertEqual(added.status_code, 201)

        product.quantity_step = 300
        product.save(update_fields=("quantity_step",))

        response = self.client.get(self.cart_url())

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data["items"][0]["is_available"])

    def test_backfilled_snapshot_serializes_and_can_be_updated(self):
        product = self.create_measured_product(
            suffix="backfilled-snapshot-update",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            minimum_quantity=250,
            quantity_step=250,
            stock=1000,
        )
        cart = Cart.objects.create(user=self.user)
        item = CartItem.objects.create(
            cart=cart,
            product=product,
            quantity=250,
            measurement_type="WEIGHT",
            base_unit="g",
        )

        response = self.client.get(self.cart_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["items"][0]["measurement_type"], "WEIGHT")
        self.assertEqual(response.data["items"][0]["base_unit"], "g")

        update = self.client.patch(
            self.cart_item_url(item.pk),
            {"quantity": 500},
            format="json",
        )

        self.assertEqual(update.status_code, 200)
        self.assertEqual(update.data["measurement_type"], "WEIGHT")
        self.assertEqual(update.data["base_unit"], "g")
        item.refresh_from_db()
        self.assertEqual(item.quantity, 500)

    def test_add_to_existing_backfilled_item_preserves_snapshot(self):
        product = self.create_measured_product(
            suffix="backfilled-snapshot-add",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            minimum_quantity=250,
            quantity_step=250,
            stock=1000,
        )
        cart = Cart.objects.create(user=self.user)
        item = CartItem.objects.create(
            cart=cart,
            product=product,
            quantity=250,
            measurement_type="WEIGHT",
            base_unit="g",
        )

        response = self.add_product(product=product, quantity=250)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], item.pk)
        self.assertEqual(response.data["quantity"], 500)
        self.assertEqual(response.data["measurement_type"], "WEIGHT")
        self.assertEqual(response.data["base_unit"], "g")
        self.assertEqual(
            CartItem.objects.filter(cart=cart, product=product).count(),
            1,
        )

    def test_legacy_product_pricing_still_uses_product_price(self):
        response = self.add_product(product=self.product, quantity=2)

        self.assertEqual(response.status_code, 201)
        self.assertIsNone(response.data["measurement_type"])
        self.assertIsNone(response.data["base_unit"])
        self.assertEqual(response.data["unit_price"], "4.25")
        self.assertEqual(response.data["line_total"], "8.50")

    def test_cart_add_and_update_never_deduct_stock(self):
        product = self.create_measured_product(
            suffix="stock-not-deducted",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            minimum_quantity=250,
            quantity_step=250,
            stock=1000,
        )
        initial_transaction_count = InventoryTransaction.objects.count()

        added = self.add_product(product=product, quantity=250)
        self.assertEqual(added.status_code, 201)
        updated = self.client.patch(
            self.cart_item_url(added.data["id"]),
            {"quantity": 500},
            format="json",
        )

        self.assertEqual(updated.status_code, 200)
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 1000)
        self.assertEqual(
            InventoryTransaction.objects.count(),
            initial_transaction_count,
        )

    def test_line_total_rounds_half_up_to_paise(self):
        product = self.create_measured_product(
            suffix="half-up-rounding",
            measurement_type="COUNT",
            base_unit="pc",
            price_per_base_unit="0.0050",
            stock=5,
        )

        response = self.add_product(product=product, quantity=1)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["line_total"], "0.01")
