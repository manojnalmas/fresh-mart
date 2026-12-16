from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from importlib import import_module
from io import StringIO
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import close_old_connections, connection, connections, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.db.models import QuerySet
from django.db.models.signals import post_save
from django.http import Http404
from django.middleware.csrf import get_token
from django.test import RequestFactory
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from rest_framework.test import APIClient

from orders.models import Order, OrderItem

from .idempotency import (
    CURRENT_FINGERPRINT_VERSION,
    VERSION_1_TEST_FIXTURE_PAYLOAD,
    VERSION_1_TEST_FIXTURE_SHA256,
    IdempotencyInputError,
    UnsupportedFingerprintVersionError,
    canonical_json_bytes,
    fingerprint_for_retry,
    fingerprint_new_request,
    principal_key_for_admin,
    validate_idempotency_token,
)
from .models import (
    Category,
    InventoryActorType,
    InventorySource,
    InventoryTransaction,
    InventoryTransactionType,
    Product,
    StockCountAudit,
)
from .services import (
    IdempotencyConflict,
    _adjust_stock_for_admin_atomically,
    _apply_stock_change_with_ledger,
    _validate_stock_adjustment_input,
    adjust_stock_for_admin,
    create_product,
    deduct_stock_for_order,
    restore_stock_for_cancelled_order,
)
from .serializers import AdminPhysicalStockCountSerializer
from .serializers import AdminStockAdjustmentSerializer
from .views import (
    AdminStockAdjustmentAPIView,
    ProductCreateView,
    ProductDetailView,
    ProductListView,
)


class ProductMeasurementConfigurationMigrationTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.alias = connection.alias
        executor = MigrationExecutor(connection)
        self.historical_apps = executor.loader.project_state(
            [("products", "0003_product_measurement_foundation")]
        ).apps
        self.Product = self.historical_apps.get_model("products", "Product")
        self.Category = self.historical_apps.get_model(
            "products",
            "Category",
        )
        self.migration = import_module(
            "products.migrations.0004_configure_product_measurements"
        )
        self.operation = self.migration.Migration.operations[0]
        self.schema_editor = SimpleNamespace(
            connection=connections[self.alias],
        )
        self.categories = {}

    def create_product(
        self,
        product_configuration,
        *,
        measurement_configuration=None,
        identity_overrides=None,
    ):
        category_name = product_configuration["category"]
        if category_name not in self.categories:
            category_slug = category_name.lower().replace(" ", "-")
            self.categories[category_name] = (
                self.Category.objects.using(self.alias).create(
                    name=category_name,
                    slug=category_slug,
                )
            )

        identity = {
            "sku": product_configuration["sku"],
            "slug": product_configuration["slug"],
            "name": product_configuration["name"],
        }
        identity.update(identity_overrides or {})
        measurement_configuration = measurement_configuration or {
            field: None
            for field in self.migration.CONFIGURATION_FIELDS
        }
        return Product.objects.using(self.alias).create(
            **identity,
            category_id=self.categories[category_name].pk,
            price=Decimal("1.00"),
            **measurement_configuration,
        )

    def create_expected_products(
        self,
        *,
        missing_sku=None,
        configured_skus=(),
        configuration_overrides=None,
        identity_overrides=None,
    ):
        products = []
        for product_configuration in self.migration.PRODUCT_CONFIGURATIONS:
            if product_configuration["sku"] == missing_sku:
                continue

            sku = product_configuration["sku"]
            measurement_configuration = None
            if sku in configured_skus:
                measurement_configuration = {
                    field: product_configuration[field]
                    for field in self.migration.CONFIGURATION_FIELDS
                }
            if configuration_overrides and sku in configuration_overrides:
                measurement_configuration = {
                    **(
                        measurement_configuration
                        or {
                            field: None
                            for field in self.migration.CONFIGURATION_FIELDS
                        }
                    ),
                    **configuration_overrides[sku],
                }

            products.append(
                self.create_product(
                    product_configuration,
                    measurement_configuration=measurement_configuration,
                    identity_overrides=(identity_overrides or {}).get(sku),
                )
            )
        return products

    def run_migration_operation(self):
        with transaction.atomic(using=self.alias):
            self.operation.code(
                self.historical_apps,
                self.schema_editor,
            )

    def configuration_snapshot(self):
        return list(
            self.Product.objects.using(self.alias)
            .order_by("pk")
            .values_list(
                *(
                    field.attname
                    for field in self.Product._meta.concrete_fields
                )
            )
        )

    def test_empty_product_table_is_noop(self):
        self.run_migration_operation()
        self.assertFalse(
            self.Product.objects.using(self.alias).exists()
        )

    def test_configures_all_24_expected_products(self):
        self.create_expected_products()

        self.run_migration_operation()

        products_by_sku = {
            product.sku: product
            for product in self.Product.objects.using(self.alias).all()
        }
        self.assertEqual(
            set(products_by_sku),
            {
                entry["sku"]
                for entry in self.migration.PRODUCT_CONFIGURATIONS
            },
        )
        for product_configuration in self.migration.PRODUCT_CONFIGURATIONS:
            product = products_by_sku[product_configuration["sku"]]
            self.assertEqual(
                tuple(
                    getattr(product, field)
                    for field in self.migration.CONFIGURATION_FIELDS
                ),
                tuple(
                    product_configuration[field]
                    for field in self.migration.CONFIGURATION_FIELDS
                ),
            )

    def test_already_matching_configurations_are_accepted(self):
        self.create_expected_products(
            configured_skus={
                entry["sku"]
                for entry in self.migration.PRODUCT_CONFIGURATIONS
            }
        )
        before = self.configuration_snapshot()

        with patch.object(QuerySet, "bulk_update", autospec=True) as update:
            self.run_migration_operation()

        update.assert_not_called()
        self.assertEqual(self.configuration_snapshot(), before)

    def test_missing_expected_product_is_rejected(self):
        missing_sku = self.migration.PRODUCT_CONFIGURATIONS[-1]["sku"]
        self.create_expected_products(missing_sku=missing_sku)
        before = self.configuration_snapshot()

        with self.assertRaisesRegex(
            RuntimeError,
            "Expected exactly 24 candidate products",
        ):
            self.run_migration_operation()

        self.assertEqual(self.configuration_snapshot(), before)

    def test_extra_matching_candidate_is_rejected(self):
        self.create_expected_products()
        expected = self.migration.PRODUCT_CONFIGURATIONS[0]
        self.create_product(
            {
                **expected,
                "sku": "EXTRA-MATCHING-CANDIDATE",
                "slug": "extra-matching-candidate",
            }
        )
        before = self.configuration_snapshot()

        with self.assertRaisesRegex(
            RuntimeError,
            "Expected exactly 24 candidate products",
        ):
            self.run_migration_operation()

        self.assertEqual(self.configuration_snapshot(), before)

    def test_partial_configuration_is_rejected(self):
        products = self.create_expected_products()
        candidates = list(
            self.Product.objects.using(self.alias)
            .all()
            .select_related("category")
        )
        partial_product = next(
            product
            for product in candidates
            if product.sku == products[0].sku
        )
        partial_product.measurement_type = "WEIGHT"
        before = self.configuration_snapshot()

        with patch.object(
            QuerySet,
            "select_related",
            autospec=True,
            return_value=candidates,
        ):
            with patch.object(
                QuerySet,
                "bulk_update",
                autospec=True,
            ) as update:
                with self.assertRaisesRegex(
                    RuntimeError,
                    "partially populated or conflicts",
                ):
                    self.run_migration_operation()

        update.assert_not_called()
        self.assertEqual(self.configuration_snapshot(), before)

    def test_conflicting_configuration_is_rejected(self):
        first = self.migration.PRODUCT_CONFIGURATIONS[0]
        self.create_expected_products(
            configuration_overrides={
                first["sku"]: {
                    "measurement_type": first["measurement_type"],
                    "base_unit": first["base_unit"],
                    "price_per_base_unit": Decimal("99.0000"),
                    "minimum_quantity": first["minimum_quantity"],
                    "quantity_step": first["quantity_step"],
                    "package_size_quantity": first["package_size_quantity"],
                    "package_size_unit": first["package_size_unit"],
                    "currency": first["currency"],
                }
            }
        )
        before = self.configuration_snapshot()

        with self.assertRaisesRegex(
            RuntimeError,
            "partially populated or conflicts",
        ):
            self.run_migration_operation()

        self.assertEqual(self.configuration_snapshot(), before)

    def test_identity_mismatch_is_rejected(self):
        first = self.migration.PRODUCT_CONFIGURATIONS[0]
        self.create_expected_products(
            identity_overrides={
                first["sku"]: {"slug": "unexpected-product-slug"}
            }
        )
        before = self.configuration_snapshot()

        with self.assertRaisesRegex(
            RuntimeError,
            "SKU, slug, name, or category does not match",
        ):
            self.run_migration_operation()

        self.assertEqual(self.configuration_snapshot(), before)

    def test_validation_failure_leaves_every_product_unchanged(self):
        last = self.migration.PRODUCT_CONFIGURATIONS[-1]
        self.create_expected_products(
            configuration_overrides={
                last["sku"]: {
                    "measurement_type": last["measurement_type"],
                    "base_unit": last["base_unit"],
                    "price_per_base_unit": Decimal("99.0000"),
                    "minimum_quantity": last["minimum_quantity"],
                    "quantity_step": last["quantity_step"],
                    "package_size_quantity": last["package_size_quantity"],
                    "package_size_unit": last["package_size_unit"],
                    "currency": last["currency"],
                }
            }
        )
        before = self.configuration_snapshot()

        with patch.object(QuerySet, "bulk_update", autospec=True) as update:
            with self.assertRaises(RuntimeError):
                self.run_migration_operation()

        update.assert_not_called()
        self.assertEqual(self.configuration_snapshot(), before)

    def test_migration_is_atomic_and_reverse_is_irreversible(self):
        self.assertTrue(self.migration.Migration.atomic)
        with self.assertRaises(IrreversibleError):
            self.operation.reverse_code(
                self.historical_apps,
                self.schema_editor,
            )

class CreateProductTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.admin = user_model.objects.create_user(
            email="product-admin@example.com",
            password="test-password",
        )
        self.admin.is_staff = True
        self.admin.save(update_fields=("is_staff",))
        add_product_permission = Permission.objects.get(
            codename="add_product",
            content_type__app_label="products",
        )
        self.admin.user_permissions.add(add_product_permission)
        self.category = Category.objects.create(
            name="Fresh Produce",
            slug="fresh-produce",
        )

    def product_data(self, **overrides):
        data = {
            "name": "Fresh Apples",
            "slug": "fresh-apples",
            "sku": "FRESH-APPLE-001",
            "category": self.category,
            "price": Decimal("12.50"),
            "initial_stock": 0,
        }
        data.update(overrides)
        return data

    def direct_product_data(self, *, slug, sku, stock_quantity=0):
        return {
            "name": slug.replace("-", " ").title(),
            "slug": slug,
            "sku": sku,
            "category": self.category,
            "price": Decimal("12.50"),
            "stock_quantity": stock_quantity,
        }

    def test_direct_creation_rejects_nonzero_stock(self):
        data = self.direct_product_data(
            slug="direct-stock-product",
            sku="DIRECT-STOCK-001",
            stock_quantity=5,
        )

        with self.assertRaises(ValidationError) as raised:
            Product.objects.create(**data)

        self.assertIn("stock_quantity", raised.exception.message_dict)
        self.assertFalse(Product.objects.filter(slug=data["slug"]).exists())

    def test_direct_instance_save_rejects_nonzero_stock(self):
        product = Product(
            **self.direct_product_data(
                slug="instance-stock-product",
                sku="INSTANCE-STOCK-001",
                stock_quantity=5,
            )
        )

        with self.assertRaises(ValidationError) as raised:
            product.save()

        self.assertIn("stock_quantity", raised.exception.message_dict)
        self.assertFalse(Product.objects.filter(slug=product.slug).exists())

    def test_bulk_create_rejects_nonzero_stock(self):
        product = Product(
            **self.direct_product_data(
                slug="bulk-stock-product",
                sku="BULK-STOCK-001",
                stock_quantity=5,
            )
        )

        with self.assertRaises(ValidationError) as raised:
            Product.objects.bulk_create([product])

        self.assertIn("stock_quantity", raised.exception.message_dict)
        self.assertFalse(Product.objects.filter(slug=product.slug).exists())

    def test_zero_stock_bulk_create_succeeds(self):
        product = Product(
            **self.direct_product_data(
                slug="bulk-zero-stock-product",
                sku="BULK-ZERO-STOCK-001",
            )
        )

        created_products = Product.objects.bulk_create([product])

        self.assertEqual(len(created_products), 1)
        persisted_product = Product.objects.get(slug=product.slug)
        self.assertEqual(persisted_product.stock_quantity, 0)
        self.assertFalse(
            InventoryTransaction.objects.filter(
                product=persisted_product,
            ).exists()
        )

    def test_bulk_create_conflict_update_cannot_change_existing_stock(self):
        existing_product = create_product(
            validated_data=self.product_data(initial_stock=10),
            actor=self.admin,
        )
        conflicting_product = Product(
            **self.direct_product_data(
                slug="stock-conflict-product",
                sku=existing_product.sku,
            )
        )

        with self.assertRaisesRegex(
            ValidationError,
            "cannot change stock_quantity",
        ):
            Product.objects.bulk_create(
                [conflicting_product],
                update_conflicts=True,
                update_fields=["stock_quantity"],
            )

        existing_product.refresh_from_db()
        self.assertEqual(existing_product.stock_quantity, 10)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                product=existing_product,
            ).count(),
            1,
        )

    def test_creates_product_with_active_category(self):
        category = Category.objects.create(
            name="Organic Vegetables",
            slug="organic-vegetables",
        )

        product = create_product(
            validated_data=self.product_data(
                name="Organic Carrots",
                slug="organic-carrots",
                sku="ORGANIC-CARROT-001",
                category=category,
            ),
            actor=self.admin,
        )

        self.assertTrue(Category.objects.get(pk=category.pk).is_active)
        self.assertEqual(product.category, category)
        self.assertTrue(
            Product.objects.filter(
                pk=product.pk,
                category=category,
            ).exists()
        )

    def test_creates_initial_stock_transaction(self):
        product = create_product(
            validated_data=self.product_data(initial_stock=10),
            actor=self.admin,
        )
        product.refresh_from_db()

        self.assertEqual(product.stock_quantity, 10)
        transactions = InventoryTransaction.objects.filter(product=product)
        self.assertEqual(transactions.count(), 1)

        inventory_transaction = transactions.get()
        self.assertEqual(
            inventory_transaction.transaction_type,
            InventoryTransactionType.STOCK_IN,
        )
        self.assertEqual(inventory_transaction.previous_stock, 0)
        self.assertEqual(inventory_transaction.quantity, 10)
        self.assertEqual(inventory_transaction.new_stock, 10)
        self.assertEqual(inventory_transaction.actor, self.admin)
        self.assertEqual(
            inventory_transaction.actor_type,
            InventoryActorType.ADMIN,
        )
        self.assertEqual(
            inventory_transaction.source,
            InventorySource.PRODUCT_CREATE,
        )
        self.assertEqual(inventory_transaction.reason, "Initial product stock")
        self.assertIsNone(inventory_transaction.order)
        self.assertIsNone(inventory_transaction.principal_key)
        self.assertIsNone(inventory_transaction.idempotency_key)
        self.assertIsNone(inventory_transaction.fingerprint_version)
        self.assertIsNone(inventory_transaction.request_fingerprint)

    def test_direct_inventory_transaction_rejects_inconsistent_stock_arithmetic(
        self,
    ):
        product = create_product(
            validated_data=self.product_data(),
            actor=self.admin,
        )

        inventory_transaction = InventoryTransaction(
            product=product,
            transaction_type=InventoryTransactionType.STOCK_IN,
            quantity=5,
            previous_stock=0,
            new_stock=999,
            reason="Inconsistent direct ledger entry",
            actor=self.admin,
            actor_type=InventoryActorType.ADMIN,
            source=InventorySource.PRODUCT_CREATE,
        )

        with self.assertRaises(ValidationError) as raised:
            inventory_transaction.full_clean()

        self.assertIn("new_stock", raised.exception.message_dict)
        self.assertFalse(
            InventoryTransaction.objects.filter(product=product).exists()
        )

    def test_valid_direct_ledger_creation_requires_matching_stock_and_history(
        self,
    ):
        product = create_product(
            validated_data=self.product_data(),
            actor=self.admin,
        )
        inventory_transaction = InventoryTransaction(
            product=product,
            transaction_type=InventoryTransactionType.STOCK_IN,
            quantity=5,
            previous_stock=0,
            new_stock=5,
            reason="Detached but arithmetically valid ledger entry",
            actor=self.admin,
            actor_type=InventoryActorType.ADMIN,
            source=InventorySource.PRODUCT_CREATE,
        )

        with transaction.atomic():
            with self.assertRaises(ValidationError) as raised:
                inventory_transaction.save()

        self.assertIn("new_stock", raised.exception.message_dict)
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 0)
        self.assertFalse(
            InventoryTransaction.objects.filter(product=product).exists()
        )

    def test_inventory_transaction_bulk_create_rejects_inconsistent_arithmetic(
        self,
    ):
        product = create_product(
            validated_data=self.product_data(),
            actor=self.admin,
        )
        inventory_transaction = InventoryTransaction(
            product=product,
            transaction_type=InventoryTransactionType.STOCK_IN,
            quantity=5,
            previous_stock=0,
            new_stock=999,
            reason="Inconsistent bulk ledger entry",
            actor=self.admin,
            actor_type=InventoryActorType.ADMIN,
            source=InventorySource.PRODUCT_CREATE,
        )

        with self.assertRaises(ValidationError) as raised:
            InventoryTransaction.objects.bulk_create([inventory_transaction])

        self.assertIn("new_stock", raised.exception.message_dict)
        self.assertFalse(
            InventoryTransaction.objects.filter(product=product).exists()
        )

    def test_bulk_create_rejects_valid_transactions_outside_stock_operation(
        self,
    ):
        product = create_product(
            validated_data=self.product_data(),
            actor=self.admin,
        )
        inventory_transaction = InventoryTransaction(
            product=product,
            transaction_type=InventoryTransactionType.STOCK_IN,
            quantity=5,
            previous_stock=0,
            new_stock=5,
            reason="Detached bulk ledger entry",
            actor=self.admin,
            actor_type=InventoryActorType.ADMIN,
            source=InventorySource.PRODUCT_CREATE,
        )

        with self.assertRaisesRegex(
            ValidationError,
            "controlled stock-and-ledger operation",
        ):
            InventoryTransaction.objects.bulk_create([inventory_transaction])

        self.assertFalse(
            InventoryTransaction.objects.filter(product=product).exists()
        )

    def test_product_creation_transaction_requires_add_permission(self):
        product = create_product(
            validated_data=self.product_data(),
            actor=self.admin,
        )
        unauthorized_user = get_user_model().objects.create_user(
            email="ledger-unauthorized@example.com",
            password="test-password",
        )

        inventory_transaction = InventoryTransaction(
            product=product,
            transaction_type=InventoryTransactionType.STOCK_IN,
            quantity=1,
            previous_stock=0,
            new_stock=1,
            reason="Unauthorized product creation ledger",
            actor=unauthorized_user,
            actor_type=InventoryActorType.ADMIN,
            source=InventorySource.PRODUCT_CREATE,
        )
        with self.assertRaises(ValidationError) as raised:
            inventory_transaction.full_clean()

        self.assertIn("actor", raised.exception.message_dict)
        self.assertFalse(
            InventoryTransaction.objects.filter(product=product).exists()
        )

    def test_zero_initial_stock_creates_no_inventory_transaction(self):
        product = create_product(
            validated_data=self.product_data(initial_stock=0),
            actor=self.admin,
        )
        product.refresh_from_db()

        self.assertEqual(product.stock_quantity, 0)
        self.assertFalse(
            InventoryTransaction.objects.filter(product=product).exists()
        )

    def test_rejects_inactive_category(self):
        inactive_category = Category.objects.create(
            name="Inactive Category",
            slug="inactive-category",
            is_active=False,
        )

        with self.assertRaises(ValidationError):
            create_product(
                validated_data=self.product_data(category=inactive_category),
                actor=self.admin,
            )

        self.assertFalse(Product.objects.exists())
        self.assertFalse(InventoryTransaction.objects.exists())

    def test_rejects_missing_category(self):
        for missing_category in (None, 999999):
            with self.subTest(category=missing_category):
                with self.assertRaises(ValidationError):
                    create_product(
                        validated_data=self.product_data(
                            category=missing_category,
                        ),
                        actor=self.admin,
                    )

        self.assertFalse(Product.objects.exists())
        self.assertFalse(InventoryTransaction.objects.exists())

    def test_rejects_unauthorized_actor(self):
        unauthorized_user = get_user_model().objects.create_user(
            email="unauthorized@example.com",
            password="test-password",
        )

        for actor in (unauthorized_user, AnonymousUser()):
            with self.subTest(actor=actor):
                with self.assertRaises(PermissionDenied):
                    create_product(
                        validated_data=self.product_data(),
                        actor=actor,
                    )

        self.assertFalse(Product.objects.exists())
        self.assertFalse(InventoryTransaction.objects.exists())

    def test_inventory_transaction_failure_rolls_back_product_and_stock(self):
        product_data = self.product_data(initial_stock=10)

        def fail_after_transaction_insert(sender, instance, created, **kwargs):
            if created and instance.reason == "Initial product stock":
                raise RuntimeError("Simulated post-insert transaction failure.")

        post_save.connect(
            fail_after_transaction_insert,
            sender=InventoryTransaction,
            weak=False,
            dispatch_uid="products.tests.fail_initial_inventory_transaction",
        )
        try:
            with self.assertRaisesRegex(
                RuntimeError,
                "Simulated post-insert transaction failure",
            ):
                create_product(
                    validated_data=product_data,
                    actor=self.admin,
                )
        finally:
            post_save.disconnect(
                sender=InventoryTransaction,
                dispatch_uid="products.tests.fail_initial_inventory_transaction",
            )

        self.assertFalse(
            Product.objects.filter(sku=product_data["sku"]).exists()
        )
        self.assertFalse(
            InventoryTransaction.objects.filter(
                reason="Initial product stock",
            ).exists()
        )


class OrderInventoryServiceTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.admin = user_model.objects.create_user(
            email="order-inventory-admin@example.com",
            password="test-password",
        )
        self.admin.is_staff = True
        self.admin.save(update_fields=("is_staff",))
        add_product_permission = Permission.objects.get(
            codename="add_product",
            content_type__app_label="products",
        )
        self.admin.user_permissions.add(add_product_permission)
        self.customer = user_model.objects.create_user(
            email="order-inventory-customer@example.com",
            password="test-password",
        )
        self.other_customer = user_model.objects.create_user(
            email="order-inventory-other-customer@example.com",
            password="test-password",
        )
        self.category = Category.objects.create(
            name="Order Inventory Category",
            slug="order-inventory-category",
        )
        self.product = self.create_product(
            slug="order-inventory-product",
            sku="ORDER-INVENTORY-001",
            stock=10,
        )
        self.order_sequence = 0

    def create_product(self, *, slug, sku, stock):
        return create_product(
            validated_data={
                "name": slug.replace("-", " ").title(),
                "slug": slug,
                "sku": sku,
                "category": self.category,
                "price": Decimal("12.50"),
                "initial_stock": stock,
            },
            actor=self.admin,
        )

    def create_order(
        self,
        items,
        *,
        customer=None,
        status=Order.Status.PENDING,
    ):
        self.order_sequence += 1
        sequence = self.order_sequence
        order = Order.objects.create(
            order_number=f"PRODUCT-TEST-ORDER-{sequence:04d}",
            customer=customer or self.customer,
            delivery_recipient_name="Test Recipient",
            delivery_phone_number="9876543210",
            delivery_address_line1="12 Market Road",
            delivery_address_line2="",
            delivery_city="Bengaluru",
            delivery_state="Karnataka",
            delivery_postal_code="560001",
            delivery_country="India",
            delivery_landmark="",
            subtotal=Decimal("100.00"),
            shipping_amount=Decimal("40.00"),
            tax_amount=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=Decimal("140.00"),
            order_status=status,
            idempotency_key=f"product-test-{sequence}".encode("ascii"),
            fingerprint_version=1,
            request_fingerprint=f"{sequence:064x}",
        )
        for product, quantity in items:
            OrderItem.objects.create(
                order=order,
                product=product,
                product_name=product.name,
                product_sku=product.sku,
                unit_price=product.price,
                quantity=quantity,
                line_total=product.price * quantity,
            )
        return order

    def order_movements(self, order, transaction_type=None):
        movements = InventoryTransaction.objects.filter(order=order)
        if transaction_type is not None:
            movements = movements.filter(transaction_type=transaction_type)
        return movements

    def product_ledger_count(self, product):
        return InventoryTransaction.objects.filter(product=product).count()

    def test_deduct_stock_for_order_creates_checkout_ledger(self):
        order = self.create_order([(self.product, 3)])

        movements = deduct_stock_for_order(
            order_id=order.pk,
            customer=self.customer,
        )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 7)
        self.assertEqual(len(movements), 1)
        movement = self.order_movements(
            order,
            InventoryTransactionType.ORDER_DEDUCTED,
        ).get()
        self.assertEqual(movement.product, self.product)
        self.assertEqual(movement.quantity, 3)
        self.assertEqual(movement.previous_stock, 10)
        self.assertEqual(movement.new_stock, 7)
        self.assertEqual(movement.actor, self.customer)
        self.assertEqual(movement.actor_type, InventoryActorType.CUSTOMER)
        self.assertEqual(movement.source, InventorySource.ORDER_CHECKOUT)
        self.assertEqual(self.order_movements(order).count(), 1)

    def test_unverified_measured_product_rejects_missing_snapshot(self):
        product = self.create_product(
            slug="order-inventory-unverified-measured",
            sku="ORDER-INVENTORY-UNVERIFIED",
            stock=1000,
        )
        product.measurement_type = "WEIGHT"
        product.base_unit = "g"
        product.price_per_base_unit = Decimal("0.1800")
        product.minimum_quantity = 250
        product.quantity_step = 250
        product.currency = "INR"
        product.stock_unit_verified = False
        product.save()

        order = self.create_order([(product, 250)])
        original_ledger_count = self.product_ledger_count(product)

        with self.assertRaises(ValidationError):
            deduct_stock_for_order(
                order_id=order.pk,
                customer=self.customer,
            )

        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 1000)
        self.assertEqual(
            self.product_ledger_count(product),
            original_ledger_count,
        )
        self.assertEqual(self.order_movements(order).count(), 0)

    def test_verified_measured_product_rejects_missing_snapshot(self):
        product = self.create_product(
            slug="order-inventory-verified-missing-snapshot",
            sku="ORDER-INVENTORY-VERIFIED-MISSING",
            stock=1000,
        )
        product.measurement_type = "WEIGHT"
        product.base_unit = "g"
        product.price_per_base_unit = Decimal("0.1800")
        product.minimum_quantity = 250
        product.quantity_step = 250
        product.currency = "INR"
        product.stock_unit_verified = True
        product.save()

        order = self.create_order([(product, 250)])
        original_ledger_count = self.product_ledger_count(product)

        with self.assertRaises(ValidationError):
            deduct_stock_for_order(
                order_id=order.pk,
                customer=self.customer,
            )

        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 1000)
        self.assertEqual(
            self.product_ledger_count(product),
            original_ledger_count,
        )
        self.assertEqual(self.order_movements(order).count(), 0)

    def test_measured_order_rejects_snapshot_mismatching_product(self):
        product = self.create_product(
            slug="order-inventory-mismatched-snapshot",
            sku="ORDER-INVENTORY-MISMATCHED",
            stock=1000,
        )
        product.measurement_type = "WEIGHT"
        product.base_unit = "g"
        product.price_per_base_unit = Decimal("0.1800")
        product.minimum_quantity = 250
        product.quantity_step = 250
        product.currency = "INR"
        product.stock_unit_verified = True
        product.save()

        order = self.create_order([(product, 250)])
        item = OrderItem.objects.get(order=order)
        item.measurement_type = "WEIGHT"
        item.base_unit = "g"
        item.save(update_fields=("measurement_type", "base_unit"))

        product.measurement_type = "VOLUME"
        product.base_unit = "ml"
        product.save(update_fields=("measurement_type", "base_unit"))
        original_ledger_count = self.product_ledger_count(product)

        with self.assertRaises(ValidationError):
            deduct_stock_for_order(
                order_id=order.pk,
                customer=self.customer,
            )

        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 1000)
        self.assertEqual(
            self.product_ledger_count(product),
            original_ledger_count,
        )
        self.assertEqual(self.order_movements(order).count(), 0)

    def test_measured_order_deducts_verified_base_units_with_ledger(self):
        product = self.create_product(
            slug="order-inventory-verified-measured",
            sku="ORDER-INVENTORY-VERIFIED",
            stock=1000,
        )
        product.measurement_type = "WEIGHT"
        product.base_unit = "g"
        product.price_per_base_unit = Decimal("0.1800")
        product.minimum_quantity = 250
        product.quantity_step = 250
        product.currency = "INR"
        product.stock_unit_verified = True
        product.save()

        order = self.create_order([(product, 250)])
        item = OrderItem.objects.get(order=order)
        item.measurement_type = "WEIGHT"
        item.base_unit = "g"
        item.save(update_fields=("measurement_type", "base_unit"))

        movements = deduct_stock_for_order(
            order_id=order.pk,
            customer=self.customer,
        )

        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 750)
        self.assertEqual(len(movements), 1)
        movement = self.order_movements(
            order,
            InventoryTransactionType.ORDER_DEDUCTED,
        ).get()
        self.assertEqual(movement.quantity, 250)
        self.assertEqual(movement.previous_stock, 1000)
        self.assertEqual(movement.new_stock, 750)
        self.assertEqual(movement.actor, self.customer)
        self.assertEqual(movement.actor_type, InventoryActorType.CUSTOMER)
        self.assertEqual(movement.source, InventorySource.ORDER_CHECKOUT)

    def test_legacy_order_deducts_when_stock_is_unverified(self):
        self.product.stock_unit_verified = False
        self.product.save(update_fields=("stock_unit_verified",))

        order = self.create_order([(self.product, 3)])
        item = OrderItem.objects.get(order=order)
        self.assertIsNone(item.measurement_type)
        self.assertIsNone(item.base_unit)

        movements = deduct_stock_for_order(
            order_id=order.pk,
            customer=self.customer,
        )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 7)
        self.assertEqual(len(movements), 1)
        movement = self.order_movements(
            order,
            InventoryTransactionType.ORDER_DEDUCTED,
        ).get()
        self.assertEqual(movement.quantity, 3)
        self.assertEqual(movement.previous_stock, 10)
        self.assertEqual(movement.new_stock, 7)

    def test_insufficient_stock_rejects_deduction_without_partial_changes(self):
        second_product = self.create_product(
            slug="order-inventory-second-product",
            sku="ORDER-INVENTORY-002",
            stock=2,
        )
        order = self.create_order(
            [(self.product, 2), (second_product, 3)]
        )
        original_ledger_counts = {
            self.product.pk: self.product_ledger_count(self.product),
            second_product.pk: self.product_ledger_count(second_product),
        }

        with self.assertRaises(ValidationError):
            deduct_stock_for_order(
                order_id=order.pk,
                customer=self.customer,
            )

        self.product.refresh_from_db()
        second_product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(second_product.stock_quantity, 2)
        self.assertEqual(
            self.product_ledger_count(self.product),
            original_ledger_counts[self.product.pk],
        )
        self.assertEqual(
            self.product_ledger_count(second_product),
            original_ledger_counts[second_product.pk],
        )
        self.assertEqual(self.order_movements(order).count(), 0)

    def test_deduction_rejects_unauthenticated_customer(self):
        order = self.create_order([(self.product, 2)])

        with self.assertRaises(PermissionDenied):
            deduct_stock_for_order(
                order_id=order.pk,
                customer=AnonymousUser(),
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(self.order_movements(order).count(), 0)

    def test_deduction_rejects_another_customers_order(self):
        order = self.create_order([(self.product, 2)])

        with self.assertRaises(Http404):
            deduct_stock_for_order(
                order_id=order.pk,
                customer=self.other_customer,
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(self.order_movements(order).count(), 0)

    def test_deduction_rejects_non_pending_order(self):
        order = self.create_order(
            [(self.product, 2)],
            status=Order.Status.CONFIRMED,
        )

        with self.assertRaises(ValidationError):
            deduct_stock_for_order(
                order_id=order.pk,
                customer=self.customer,
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(self.order_movements(order).count(), 0)

    def test_repeated_deduction_does_not_create_second_movement(self):
        order = self.create_order([(self.product, 2)])
        deduct_stock_for_order(order_id=order.pk, customer=self.customer)

        with self.assertRaises(ValidationError):
            deduct_stock_for_order(
                order_id=order.pk,
                customer=self.customer,
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 8)
        self.assertEqual(
            self.order_movements(
                order,
                InventoryTransactionType.ORDER_DEDUCTED,
            ).count(),
            1,
        )
        self.assertEqual(self.order_movements(order).count(), 1)

    def test_cancelled_order_restoration_creates_cancellation_ledger(self):
        order = self.create_order([(self.product, 3)])
        deduct_stock_for_order(order_id=order.pk, customer=self.customer)
        order.order_status = Order.Status.CANCELLED
        order.save(update_fields=("order_status",))

        movements = restore_stock_for_cancelled_order(
            order_id=order.pk,
            customer=self.customer,
        )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(len(movements), 1)
        deduction = self.order_movements(
            order,
            InventoryTransactionType.ORDER_DEDUCTED,
        ).get()
        restoration = self.order_movements(
            order,
            InventoryTransactionType.ORDER_CANCELLED,
        ).get()
        self.assertEqual(deduction.quantity, 3)
        self.assertEqual(restoration.product, self.product)
        self.assertEqual(restoration.quantity, 3)
        self.assertEqual(restoration.previous_stock, 7)
        self.assertEqual(restoration.new_stock, 10)
        self.assertEqual(restoration.actor, self.customer)
        self.assertEqual(restoration.actor_type, InventoryActorType.CUSTOMER)
        self.assertEqual(
            restoration.source,
            InventorySource.ORDER_CANCELLATION,
        )
        self.assertEqual(self.order_movements(order).count(), 2)

    def test_restoration_requires_matching_checkout_deductions(self):
        order = self.create_order(
            [(self.product, 2)],
            status=Order.Status.CANCELLED,
        )

        with self.assertRaises(ValidationError):
            restore_stock_for_cancelled_order(
                order_id=order.pk,
                customer=self.customer,
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(self.order_movements(order).count(), 0)

    def test_repeated_restoration_does_not_create_second_movement(self):
        order = self.create_order([(self.product, 2)])
        deduct_stock_for_order(order_id=order.pk, customer=self.customer)
        order.order_status = Order.Status.CANCELLED
        order.save(update_fields=("order_status",))
        restore_stock_for_cancelled_order(
            order_id=order.pk,
            customer=self.customer,
        )

        with self.assertRaises(ValidationError):
            restore_stock_for_cancelled_order(
                order_id=order.pk,
                customer=self.customer,
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(
            self.order_movements(
                order,
                InventoryTransactionType.ORDER_DEDUCTED,
            ).count(),
            1,
        )
        self.assertEqual(
            self.order_movements(
                order,
                InventoryTransactionType.ORDER_CANCELLED,
            ).count(),
            1,
        )
        self.assertEqual(self.order_movements(order).count(), 2)

    def test_restoration_rejects_order_not_in_cancelled_status(self):
        order = self.create_order([(self.product, 2)])
        deduct_stock_for_order(order_id=order.pk, customer=self.customer)

        with self.assertRaises(ValidationError):
            restore_stock_for_cancelled_order(
                order_id=order.pk,
                customer=self.customer,
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 8)
        self.assertEqual(
            self.order_movements(
                order,
                InventoryTransactionType.ORDER_DEDUCTED,
            ).count(),
            1,
        )
        self.assertEqual(
            self.order_movements(
                order,
                InventoryTransactionType.ORDER_CANCELLED,
            ).count(),
            0,
        )

    def test_restoration_rejects_another_customers_order(self):
        order = self.create_order([(self.product, 2)])
        deduct_stock_for_order(order_id=order.pk, customer=self.customer)
        order.order_status = Order.Status.CANCELLED
        order.save(update_fields=("order_status",))

        with self.assertRaises(Http404):
            restore_stock_for_cancelled_order(
                order_id=order.pk,
                customer=self.other_customer,
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 8)
        self.assertEqual(
            self.order_movements(
                order,
                InventoryTransactionType.ORDER_DEDUCTED,
            ).count(),
            1,
        )
        self.assertEqual(
            self.order_movements(
                order,
                InventoryTransactionType.ORDER_CANCELLED,
            ).count(),
            0,
        )

    def test_multi_product_ledger_failure_rolls_back_stock_and_movements(self):
        second_product = self.create_product(
            slug="order-inventory-rollback-product",
            sku="ORDER-INVENTORY-003",
            stock=6,
        )
        order = self.create_order(
            [(self.product, 2), (second_product, 3)]
        )
        original_ledger_counts = {
            self.product.pk: self.product_ledger_count(self.product),
            second_product.pk: self.product_ledger_count(second_product),
        }

        def fail_second_order_movement(sender, instance, created, **kwargs):
            if (
                created
                and instance.order_id == order.pk
                and instance.product_id == second_product.pk
                and instance.transaction_type
                == InventoryTransactionType.ORDER_DEDUCTED
            ):
                raise RuntimeError("Simulated order ledger failure.")

        post_save.connect(
            fail_second_order_movement,
            sender=InventoryTransaction,
            weak=False,
            dispatch_uid="products.tests.fail_second_order_movement",
        )
        try:
            with self.assertRaisesRegex(
                RuntimeError,
                "Simulated order ledger failure",
            ):
                deduct_stock_for_order(
                    order_id=order.pk,
                    customer=self.customer,
                )
        finally:
            post_save.disconnect(
                sender=InventoryTransaction,
                dispatch_uid="products.tests.fail_second_order_movement",
            )

        self.product.refresh_from_db()
        second_product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(second_product.stock_quantity, 6)
        self.assertEqual(
            self.product_ledger_count(self.product),
            original_ledger_counts[self.product.pk],
        )
        self.assertEqual(
            self.product_ledger_count(second_product),
            original_ledger_counts[second_product.pk],
        )
        self.assertEqual(self.order_movements(order).count(), 0)


class SeedSampleProductsCommandTests(TestCase):
    expected_products = (
        ("Fresh Apples", Decimal("3.99"), "fruits"),
        ("Fresh Oranges", Decimal("4.49"), "fruits"),
        ("Bananas", Decimal("2.49"), "fruits"),
        ("Strawberries", Decimal("5.99"), "fruits"),
        ("Blueberries", Decimal("6.99"), "fruits"),
        ("Watermelon", Decimal("7.99"), "fruits"),
        ("Organic Lettuce", Decimal("2.49"), "vegetables"),
        ("Carrots", Decimal("1.99"), "vegetables"),
        ("Broccoli", Decimal("2.99"), "vegetables"),
        ("Bell Peppers", Decimal("3.49"), "vegetables"),
        ("Tomatoes", Decimal("2.79"), "vegetables"),
        ("Potatoes", Decimal("1.79"), "vegetables"),
        ("Milk (1L)", Decimal("3.49"), "dairy"),
        ("Cheddar Cheese", Decimal("5.99"), "dairy"),
        ("Yogurt", Decimal("2.49"), "dairy"),
        ("Butter", Decimal("4.99"), "dairy"),
        ("Eggs (12pc)", Decimal("3.99"), "dairy"),
        ("Cream", Decimal("3.79"), "dairy"),
        ("Bread", Decimal("2.49"), "pantry"),
        ("Pasta", Decimal("1.99"), "pantry"),
        ("Rice", Decimal("2.99"), "pantry"),
        ("Olive Oil", Decimal("8.99"), "pantry"),
        ("Cereal", Decimal("3.49"), "pantry"),
        ("Coffee", Decimal("9.99"), "pantry"),
    )

    def setUp(self):
        user_model = get_user_model()
        self.admin = user_model.objects.create_user(
            email="sample-seed-admin@example.com",
            password="test-password",
        )
        self.admin.is_staff = True
        self.admin.save(update_fields=("is_staff",))
        permission = Permission.objects.get(
            codename="add_product",
            content_type__app_label="products",
        )
        self.admin.user_permissions.add(permission)

    def run_seed(self, *, actor_email=None):
        output = StringIO()
        call_command(
            "seed_sample_products",
            actor_email=actor_email or self.admin.email,
            stdout=output,
        )
        return output.getvalue()

    def test_seed_creates_exact_products_with_zero_stock(self):
        output = self.run_seed()

        self.assertEqual(
            set(Category.objects.values_list("name", "slug")),
            {
                ("Fruits", "fruits"),
                ("Vegetables", "vegetables"),
                ("Dairy", "dairy"),
                ("Pantry", "pantry"),
            },
        )
        self.assertEqual(
            set(
                Product.objects.values_list(
                    "name",
                    "price",
                    "category__slug",
                )
            ),
            set(self.expected_products),
        )
        self.assertEqual(Product.objects.count(), 24)
        self.assertEqual(
            Product.objects.filter(stock_quantity=0).count(),
            24,
        )
        self.assertFalse(InventoryTransaction.objects.exists())
        self.assertIn("24 created, 0 skipped", output)

    def test_rerun_skips_without_overwriting_existing_product_data(self):
        self.run_seed()
        product = Product.objects.get(slug="fruits-fresh-apples")
        product.price = Decimal("17.25")
        product.description = "Keep this existing value."
        product.save(update_fields=("price", "description"))

        output = self.run_seed()

        product.refresh_from_db()
        self.assertEqual(product.price, Decimal("17.25"))
        self.assertEqual(product.description, "Keep this existing value.")
        self.assertEqual(Product.objects.count(), 24)
        self.assertIn("0 created, 24 skipped", output)

    def test_identifier_conflict_rolls_back_all_new_seed_records(self):
        category = Category.objects.create(name="Fruits", slug="fruits")
        conflicting_product = Product.objects.create(
            name="Unrelated Product",
            slug="fruits-fresh-oranges",
            sku="UNRELATED-SKU",
            category=category,
            price=Decimal("2.00"),
        )

        with self.assertRaisesMessage(CommandError, "Product name/slug/SKU conflict"):
            self.run_seed()

        self.assertEqual(
            list(Category.objects.values_list("slug", flat=True)),
            ["fruits"],
        )
        self.assertEqual(
            list(Product.objects.values_list("pk", flat=True)),
            [conflicting_product.pk],
        )

    def test_inactive_category_is_not_activated_or_overwritten(self):
        category = Category.objects.create(
            name="Fruits",
            slug="fruits",
            is_active=False,
        )

        with self.assertRaisesMessage(CommandError, "exists but is inactive"):
            self.run_seed()

        category.refresh_from_db()
        self.assertFalse(category.is_active)
        self.assertEqual(Category.objects.count(), 1)
        self.assertFalse(Product.objects.exists())

    def test_actor_must_have_product_creation_permission(self):
        unauthorized_user = get_user_model().objects.create_user(
            email="sample-seed-unauthorized@example.com",
            password="test-password",
        )
        unauthorized_user.is_staff = True
        unauthorized_user.save(update_fields=("is_staff",))

        with self.assertRaisesMessage(CommandError, "active, staff"):
            self.run_seed(actor_email=unauthorized_user.email)

        self.assertFalse(Category.objects.exists())
        self.assertFalse(Product.objects.exists())


class AdjustStockForAdminTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.admin = user_model.objects.create_user(
            email="stock-admin@example.com",
            password="test-password",
        )
        self.admin.is_staff = True
        self.admin.save(update_fields=("is_staff",))
        permissions = Permission.objects.filter(
            content_type__app_label="products",
            codename__in=("add_product", "adjust_product_stock"),
        )
        self.admin.user_permissions.add(*permissions)
        self.category = Category.objects.create(
            name="Stock Test Category",
            slug="stock-test-category",
        )
        self.product = create_product(
            validated_data={
                "name": "Stock Test Product",
                "slug": "stock-test-product",
                "sku": "STOCK-TEST-001",
                "category": self.category,
                "price": Decimal("8.50"),
                "initial_stock": 10,
            },
            actor=self.admin,
        )

    def adjust_stock(
        self,
        *,
        transaction_type,
        reason,
        idempotency_token,
        quantity=None,
        actual_stock=None,
        verify_stock_units=False,
    ):
        return adjust_stock_for_admin(
            product_id=self.product.pk,
            transaction_type=transaction_type,
            reason=reason,
            actor=self.admin,
            idempotency_token=idempotency_token,
            quantity=quantity,
            actual_stock=actual_stock,
            verify_stock_units=verify_stock_units,
        )

    def assert_admin_transaction(
        self,
        inventory_transaction,
        *,
        transaction_type,
        reason,
        idempotency_token,
        previous_stock,
        quantity,
        new_stock,
    ):
        self.assertEqual(inventory_transaction.transaction_type, transaction_type)
        self.assertEqual(inventory_transaction.reason, reason)
        self.assertEqual(inventory_transaction.previous_stock, previous_stock)
        self.assertEqual(inventory_transaction.quantity, quantity)
        self.assertEqual(inventory_transaction.new_stock, new_stock)
        self.assertEqual(inventory_transaction.actor, self.admin)
        self.assertEqual(inventory_transaction.actor_type, InventoryActorType.ADMIN)
        self.assertEqual(
            inventory_transaction.source,
            InventorySource.ADMIN_STOCK_ADJUSTMENT,
        )
        self.assertIsNone(inventory_transaction.order)
        self.assertEqual(
            inventory_transaction.principal_key,
            f"ADMIN:{self.admin.pk}",
        )
        self.assertEqual(
            inventory_transaction.idempotency_key,
            idempotency_token.encode("ascii"),
        )
        self.assertEqual(
            inventory_transaction.fingerprint_version,
            CURRENT_FINGERPRINT_VERSION,
        )
        self.assertRegex(
            inventory_transaction.request_fingerprint,
            r"\A[0-9a-f]{64}\Z",
        )

    def test_direct_admin_transaction_rejects_forged_principal_or_fingerprint(
        self,
    ):
        payload = {
            "product_id": self.product.pk,
            "transaction_type": InventoryTransactionType.STOCK_IN.value,
            "reason": "Direct admin ledger entry",
            "quantity": 2,
        }
        fingerprint_version, fingerprint = fingerprint_new_request(
            payload=payload,
        )
        invalid_metadata = (
            {
                "principal_key": "ADMIN:999999",
                "request_fingerprint": fingerprint,
                "expected_error": "principal_key",
                "idempotency_key": b"forged-principal",
            },
            {
                "principal_key": f"ADMIN:{self.admin.pk}",
                "request_fingerprint": "0" * 64,
                "expected_error": "request_fingerprint",
                "idempotency_key": b"forged-fingerprint",
            },
        )

        for metadata in invalid_metadata:
            with self.subTest(field=metadata["expected_error"]):
                inventory_transaction = InventoryTransaction(
                    product=self.product,
                    transaction_type=InventoryTransactionType.STOCK_IN,
                    quantity=2,
                    previous_stock=10,
                    new_stock=12,
                    reason=payload["reason"],
                    actor=self.admin,
                    actor_type=InventoryActorType.ADMIN,
                    source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
                    principal_key=metadata["principal_key"],
                    idempotency_key=metadata["idempotency_key"],
                    fingerprint_version=fingerprint_version,
                    request_fingerprint=metadata["request_fingerprint"],
                )

                with self.assertRaises(ValidationError) as raised:
                    inventory_transaction.full_clean()

                self.assertIn(
                    metadata["expected_error"],
                    raised.exception.message_dict,
                )

        self.assertEqual(
            InventoryTransaction.objects.filter(
                product=self.product,
                source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
            ).count(),
            0,
        )

    def test_bulk_create_conflict_update_cannot_rewrite_inventory_history(self):
        existing_transaction = self.adjust_stock(
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Original immutable ledger entry",
            idempotency_token="immutable-ledger-entry",
            quantity=2,
        )
        conflicting_transaction = InventoryTransaction(
            product=self.product,
            transaction_type=existing_transaction.transaction_type,
            quantity=existing_transaction.quantity,
            previous_stock=existing_transaction.previous_stock,
            new_stock=existing_transaction.new_stock,
            reason="Attempted ledger rewrite",
            actor=self.admin,
            actor_type=existing_transaction.actor_type,
            source=existing_transaction.source,
            principal_key=existing_transaction.principal_key,
            idempotency_key=existing_transaction.idempotency_key,
            fingerprint_version=existing_transaction.fingerprint_version,
            request_fingerprint=existing_transaction.request_fingerprint,
        )

        with self.assertRaisesRegex(
            ValidationError,
            "cannot be conflict-updated",
        ):
            InventoryTransaction.objects.bulk_create(
                [conflicting_transaction],
                update_conflicts=True,
                update_fields=["reason"],
            )

        existing_transaction.refresh_from_db()
        self.assertEqual(
            existing_transaction.reason,
            "Original immutable ledger entry",
        )

    def test_admin_adjustment_rejects_verification_intent_without_mutation(self):
        initial_stock = self.product.stock_quantity
        initial_count = InventoryTransaction.objects.filter(product=self.product).count()
        for index, (transaction_type, values) in enumerate(((InventoryTransactionType.ADMIN_ADJUSTMENT, {"actual_stock": 14}), (InventoryTransactionType.STOCK_IN, {"quantity": 2}), (InventoryTransactionType.STOCK_OUT, {"quantity": 2}))):
            with self.subTest(transaction_type=transaction_type):
                with patch("products.services._adjust_stock_for_admin_atomically") as helper, CaptureQueriesContext(connection) as captured:
                    with self.assertRaises(ValidationError) as raised:
                        self.adjust_stock(transaction_type=transaction_type, reason="Verification attempt", idempotency_token=f"reject-{index}", verify_stock_units=True, **values)
                helper.assert_not_called()
                self.assertIn("verify_stock_units", raised.exception.message_dict)
                sql = [q["sql"].lstrip().upper() for q in captured.captured_queries]
                self.assertFalse(any(x.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE", "SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")) for x in sql), sql)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, initial_stock)
        self.assertFalse(self.product.stock_unit_verified)
        self.assertEqual(InventoryTransaction.objects.filter(product=self.product).count(), initial_count)

    def test_atomic_adjustment_helper_rejects_verification_intent_directly(self):
        initial_stock = self.product.stock_quantity
        initial_count = InventoryTransaction.objects.filter(product=self.product).count()
        principal_key = principal_key_for_admin(actor=self.admin)
        requests = ((InventoryTransactionType.ADMIN_ADJUSTMENT, {"quantity": None, "actual_stock": 14}), (InventoryTransactionType.STOCK_IN, {"quantity": 2, "actual_stock": None}), (InventoryTransactionType.STOCK_OUT, {"quantity": 2, "actual_stock": None}))
        for index, (transaction_type, values) in enumerate(requests):
            payload = {"product_id": self.product.pk, "transaction_type": transaction_type.value, "reason": "Direct helper rejection"}
            if values["actual_stock"] is not None:
                payload["actual_stock"] = values["actual_stock"]
            else:
                payload["quantity"] = values["quantity"]
            with self.subTest(transaction_type=transaction_type), CaptureQueriesContext(connection) as captured:
                with self.assertRaises(ValidationError) as raised:
                    _adjust_stock_for_admin_atomically(product_id=self.product.pk, transaction_type=transaction_type, reason="Direct helper rejection", actor=self.admin, principal_key=principal_key, idempotency_key=validate_idempotency_token(f"direct-{index}"), fingerprint_payload=payload, verify_stock_units=True, **values)
            self.assertIn("verify_stock_units", raised.exception.message_dict)
            self.assertIn("physical stock-count workflow", str(raised.exception))
            dml = [q["sql"] for q in captured.captured_queries if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))]
            self.assertEqual(dml, [])
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, initial_stock)
        self.assertFalse(self.product.stock_unit_verified)
        self.assertEqual(InventoryTransaction.objects.filter(product=self.product).count(), initial_count)

    def test_stock_in_updates_product_and_creates_one_transaction(self):
        inventory_transaction = self.adjust_stock(
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Restock apples",
            idempotency_token="stock-in-001",
            quantity=4,
        )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 14)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                product=self.product,
                source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
            ).count(),
            1,
        )
        self.assertEqual(
            InventoryTransaction.objects.filter(product=self.product).count(),
            2,
        )
        self.assert_admin_transaction(
            inventory_transaction,
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Restock apples",
            idempotency_token="stock-in-001",
            previous_stock=10,
            quantity=4,
            new_stock=14,
        )

    def test_stock_out_updates_product_and_creates_transaction(self):
        inventory_transaction = self.adjust_stock(
            transaction_type=InventoryTransactionType.STOCK_OUT,
            reason="Damaged items",
            idempotency_token="stock-out-001",
            quantity=3,
        )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 7)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                product=self.product,
                source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
            ).count(),
            1,
        )
        self.assert_admin_transaction(
            inventory_transaction,
            transaction_type=InventoryTransactionType.STOCK_OUT,
            reason="Damaged items",
            idempotency_token="stock-out-001",
            previous_stock=10,
            quantity=3,
            new_stock=7,
        )



    def test_admin_adjustment_uses_actual_stock_and_absolute_quantity(self):
        increase = self.adjust_stock(
            transaction_type=InventoryTransactionType.ADMIN_ADJUSTMENT,
            reason="Cycle count increase",
            idempotency_token="adjust-stock-up",
            actual_stock=14,
        )
        decrease = self.adjust_stock(
            transaction_type=InventoryTransactionType.ADMIN_ADJUSTMENT,
            reason="Cycle count decrease",
            idempotency_token="adjust-stock-down",
            actual_stock=6,
        )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 6)
        self.assert_admin_transaction(
            increase,
            transaction_type=InventoryTransactionType.ADMIN_ADJUSTMENT,
            reason="Cycle count increase",
            idempotency_token="adjust-stock-up",
            previous_stock=10,
            quantity=4,
            new_stock=14,
        )
        self.assert_admin_transaction(
            decrease,
            transaction_type=InventoryTransactionType.ADMIN_ADJUSTMENT,
            reason="Cycle count decrease",
            idempotency_token="adjust-stock-down",
            previous_stock=14,
            quantity=8,
            new_stock=6,
        )




    def test_rejects_invalid_idempotency_keys_without_changing_stock(self):
        invalid_tokens = ("", " ", "non-ascii-\N{LATIN SMALL LETTER E WITH ACUTE}", "x" * 129)

        for index, token in enumerate(invalid_tokens):
            with self.subTest(token=repr(token)):
                with self.assertRaises(ValidationError):
                    self.adjust_stock(
                        transaction_type=InventoryTransactionType.STOCK_IN,
                        reason="Invalid key",
                        idempotency_token=token,
                        quantity=1,
                    )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(
            InventoryTransaction.objects.filter(product=self.product).count(),
            1,
        )

    def test_rejects_invalid_payloads_without_changing_stock(self):
        invalid_payloads = (
            {
                "transaction_type": "NOT_A_STOCK_OPERATION",
                "reason": "Invalid type",
                "quantity": 1,
                "actual_stock": None,
            },
            {
                "transaction_type": InventoryTransactionType.STOCK_IN,
                "reason": " ",
                "quantity": 1,
                "actual_stock": None,
            },
            {
                "transaction_type": InventoryTransactionType.STOCK_IN,
                "reason": "Zero quantity",
                "quantity": 0,
                "actual_stock": None,
            },
            {
                "transaction_type": InventoryTransactionType.STOCK_IN,
                "reason": "Boolean quantity",
                "quantity": True,
                "actual_stock": None,
            },
            {
                "transaction_type": InventoryTransactionType.ADMIN_ADJUSTMENT,
                "reason": "Negative actual stock",
                "quantity": None,
                "actual_stock": -1,
            },
            {
                "transaction_type": InventoryTransactionType.ADMIN_ADJUSTMENT,
                "reason": "Conflicting quantity",
                "quantity": 1,
                "actual_stock": 12,
            },
        )

        for index, payload in enumerate(invalid_payloads):
            with self.subTest(payload=payload):
                with self.assertRaises(ValidationError):
                    self.adjust_stock(
                        **payload,
                        idempotency_token=f"invalid-payload-{index}",
                    )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(
            InventoryTransaction.objects.filter(product=self.product).count(),
            1,
        )


class AdjustStockConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.assertEqual(
            connection.vendor,
            "mysql",
            "Concurrency tests require the configured MySQL backend.",
        )
        user_model = get_user_model()
        self.admin = user_model.objects.create_user(
            email="concurrent-stock-admin@example.com",
            password="test-password",
        )
        self.admin.is_staff = True
        self.admin.save(update_fields=("is_staff",))
        permissions = Permission.objects.filter(
            content_type__app_label="products",
            codename__in=("add_product", "adjust_product_stock"),
        )
        self.admin.user_permissions.add(*permissions)
        category = Category.objects.create(
            name="Concurrency Test Category",
            slug="concurrency-test-category",
        )
        self.product = create_product(
            validated_data={
                "name": "Concurrency Test Product",
                "slug": "concurrency-test-product",
                "sku": "CONCURRENCY-TEST-001",
                "category": category,
                "price": Decimal("8.50"),
                "initial_stock": 10,
            },
            actor=self.admin,
        )

    @staticmethod
    def _run_adjustment_in_thread(barrier, admin_id, product_id, request):
        close_old_connections()
        try:
            actor = get_user_model().objects.get(pk=admin_id)
            with connection.cursor() as cursor:
                cursor.execute("SELECT CONNECTION_ID()")
                mysql_connection_id = cursor.fetchone()[0]

            barrier.wait(timeout=30)
            try:
                inventory_transaction = adjust_stock_for_admin(
                    product_id=product_id,
                    actor=actor,
                    **request,
                )
            except IdempotencyConflict:
                return {
                    "status": "conflict",
                    "mysql_connection_id": mysql_connection_id,
                }

            return {
                "status": "success",
                "transaction_id": inventory_transaction.pk,
                "mysql_connection_id": mysql_connection_id,
            }
        finally:
            connections.close_all()

    def _run_concurrent_adjustments(self, requests):
        barrier = Barrier(len(requests))
        with ThreadPoolExecutor(max_workers=len(requests)) as executor:
            futures = [
                executor.submit(
                    self._run_adjustment_in_thread,
                    barrier,
                    self.admin.pk,
                    self.product.pk,
                    request,
                )
                for request in requests
            ]
            return [future.result(timeout=60) for future in futures]

    def _assert_separate_mysql_connections(self, results):
        connection_ids = {
            result["mysql_connection_id"] for result in results
        }
        self.assertEqual(len(connection_ids), len(results))


    def test_inventory_transaction_state_validation_locks_product_row(self):
        with CaptureQueriesContext(connection) as captured_queries:
            adjust_stock_for_admin(
                product_id=self.product.pk,
                actor=self.admin,
                transaction_type=InventoryTransactionType.STOCK_IN,
                reason="Verify ledger save row lock",
                idempotency_token="verify-ledger-save-lock",
                quantity=1,
            )

        product_lock_queries = [
            query["sql"].upper()
            for query in captured_queries.captured_queries
            if "FOR UPDATE" in query["sql"].upper()
            and "PRODUCTS_PRODUCT" in query["sql"].upper()
        ]
        self.assertGreaterEqual(len(product_lock_queries), 2)


    def test_different_keys_serialize_stock_updates_consistently(self):
        requests = [
            {
                "transaction_type": InventoryTransactionType.STOCK_IN,
                "reason": "Concurrent independent request",
                "idempotency_token": token,
                "quantity": quantity,
            }
            for token, quantity in (
                ("concurrent-independent-1", 3),
                ("concurrent-independent-2", 5),
            )
        ]

        results = self._run_concurrent_adjustments(requests)

        self._assert_separate_mysql_connections(results)
        self.assertEqual([result["status"] for result in results], ["success"] * 2)
        self.assertEqual(
            len({result["transaction_id"] for result in results}),
            2,
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 18)
        adjustments = list(
            InventoryTransaction.objects.filter(
                product=self.product,
                source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
            ).order_by("pk")
        )
        self.assertEqual(len(adjustments), 2)
        self.assertEqual(adjustments[0].previous_stock, 10)
        self.assertEqual(
            adjustments[0].new_stock,
            adjustments[0].previous_stock + adjustments[0].quantity,
        )
        self.assertEqual(
            adjustments[1].previous_stock,
            adjustments[0].new_stock,
        )
        self.assertEqual(
            adjustments[1].new_stock,
            adjustments[1].previous_stock + adjustments[1].quantity,
        )
        self.assertEqual(adjustments[1].new_stock, self.product.stock_quantity)

    def test_stale_product_save_locks_row_and_cannot_overwrite_stock(self):
        stale_product = Product.objects.get(pk=self.product.pk)
        adjust_stock_for_admin(
            product_id=self.product.pk,
            actor=self.admin,
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Concurrent stock increase",
            idempotency_token="stale-product-save",
            quantity=1,
        )
        stale_product.name = "Stale Product Name"

        with CaptureQueriesContext(connection) as captured_queries:
            with self.assertRaises(ValidationError):
                stale_product.save()

        self.assertTrue(
            any(
                "FOR UPDATE" in query["sql"].upper()
                for query in captured_queries.captured_queries
            )
        )
        persisted_product = Product.objects.get(pk=self.product.pk)
        self.assertEqual(persisted_product.stock_quantity, 11)
        self.assertEqual(persisted_product.name, self.product.name)

    def test_stale_helper_stock_write_fails_compare_and_set(self):
        stale_product = Product.objects.get(pk=self.product.pk)
        adjust_stock_for_admin(
            product_id=self.product.pk,
            actor=self.admin,
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Advance stock before stale helper",
            idempotency_token="advance-before-stale-helper",
            quantity=1,
        )
        reason = "Stale helper adjustment"
        fingerprint_payload = {
            "product_id": self.product.pk,
            "transaction_type": InventoryTransactionType.STOCK_IN.value,
            "reason": reason,
            "quantity": 2,
        }
        fingerprint_version, request_fingerprint = fingerprint_new_request(
            payload=fingerprint_payload,
        )

        with transaction.atomic():
            with self.assertRaises(ValidationError):
                _apply_stock_change_with_ledger(
                    product=stale_product,
                    expected_previous_stock=10,
                    new_stock=12,
                    transaction_type=InventoryTransactionType.STOCK_IN,
                    quantity=2,
                    reason=reason,
                    actor=self.admin,
                    actor_type=InventoryActorType.ADMIN,
                    source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
                    principal_key=principal_key_for_admin(actor=self.admin),
                    idempotency_key=b"stale-helper-adjustment",
                    fingerprint_version=fingerprint_version,
                    request_fingerprint=request_fingerprint,
                    fingerprint_payload=fingerprint_payload,
                )

        persisted_product = Product.objects.get(pk=self.product.pk)
        self.assertEqual(persisted_product.stock_quantity, 11)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                product=self.product,
            ).count(),
            2,
        )


class StockAdjustmentInputValidationTests(SimpleTestCase):
    def test_rejects_non_string_transaction_types(self):
        invalid_transaction_types = (
            [],
            {},
            None,
            1,
            b"STOCK_IN",
            ("STOCK_IN",),
            {"STOCK_IN"},
            object(),
        )

        for transaction_type in invalid_transaction_types:
            with self.subTest(transaction_type=transaction_type):
                with self.assertRaises(ValidationError):
                    _validate_stock_adjustment_input(
                        transaction_type=transaction_type,
                        reason="stock count",
                        quantity=1,
                        actual_stock=None,
                    )

    def test_accepts_supported_stock_adjustment_types(self):
        valid_adjustments = (
            ("STOCK_IN", 1, None),
            ("STOCK_OUT", 1, None),
            ("ADMIN_ADJUSTMENT", None, 1),
        )

        for transaction_type, quantity, actual_stock in valid_adjustments:
            with self.subTest(transaction_type=transaction_type):
                _validate_stock_adjustment_input(
                    transaction_type=transaction_type,
                    reason="stock count",
                    quantity=quantity,
                    actual_stock=actual_stock,
                )


class IdempotencyTokenTests(SimpleTestCase):
    def test_accepts_case_sensitive_ascii_tokens(self):
        self.assertEqual(validate_idempotency_token("Key-1"), b"Key-1")
        self.assertNotEqual(
            validate_idempotency_token("Key-1"),
            validate_idempotency_token("key-1"),
        )

    def test_accepts_minimum_and_maximum_token_lengths(self):
        self.assertEqual(validate_idempotency_token("!"), b"!")
        self.assertEqual(
            validate_idempotency_token("x" * 128),
            b"x" * 128,
        )

    def test_rejects_non_string_tokens(self):
        for token in (None, 123, b"token", ["token"]):
            with self.subTest(token=token):
                with self.assertRaises(IdempotencyInputError):
                    validate_idempotency_token(token)

    def test_rejects_empty_whitespace_unicode_control_and_oversized_tokens(self):
        invalid_tokens = (
            "",
            " ",
            "\t",
            "line\nbreak",
            chr(0xE9),
            "\x00",
            "\x7f",
            "x" * 129,
        )
        for token in invalid_tokens:
            with self.subTest(token=repr(token)):
                with self.assertRaises(IdempotencyInputError):
                    validate_idempotency_token(token)


class AdminPrincipalTests(SimpleTestCase):
    def test_derives_principal_for_authenticated_authorized_admin(self):
        checked_permissions = []
        actor = SimpleNamespace(
            is_authenticated=True,
            pk=42,
            has_perm=lambda permission: (
                checked_permissions.append(permission) or True
            ),
        )

        self.assertEqual(principal_key_for_admin(actor=actor), "ADMIN:42")
        self.assertEqual(
            checked_permissions,
            ["products.adjust_product_stock"],
        )

    def test_rejects_anonymous_user(self):
        with self.assertRaises(PermissionDenied):
            principal_key_for_admin(actor=AnonymousUser())

    def test_rejects_authenticated_user_without_stock_permission(self):
        actor = SimpleNamespace(
            is_authenticated=True,
            pk=42,
            has_perm=lambda permission: False,
        )

        with self.assertRaises(PermissionDenied):
            principal_key_for_admin(actor=actor)

    def test_rejects_authenticated_admin_with_missing_primary_key(self):
        actor = SimpleNamespace(
            is_authenticated=True,
            pk=None,
            has_perm=lambda permission: True,
        )

        with self.assertRaises(IdempotencyInputError):
            principal_key_for_admin(actor=actor)

    def test_rejects_authenticated_admin_with_boolean_primary_key(self):
        actor = SimpleNamespace(
            is_authenticated=True,
            pk=True,
            has_perm=lambda permission: True,
        )

        with self.assertRaises(IdempotencyInputError):
            principal_key_for_admin(actor=actor)


class FingerprintCompatibilityTests(SimpleTestCase):
    def test_version_one_pinned_sha256_fixture(self):
        self.assertEqual(
            fingerprint_for_retry(
                payload=VERSION_1_TEST_FIXTURE_PAYLOAD,
                stored_fingerprint_version=1,
            ),
            VERSION_1_TEST_FIXTURE_SHA256,
        )

    def test_version_two_pinned_sha256_fixture(self):
        payload = {
            "product_id": 7,
            "transaction_type": "STOCK_IN",
            "reason": "restock now",
            "quantity": 3,
        }

        self.assertEqual(
            fingerprint_new_request(payload=payload),
            (
                2,
                "908c05a7b3309911ae655759602816b58c4484b1cd9001a7843e80b0a3cc7883",
            ),
        )

    def test_new_requests_use_current_version_two(self):
        payload = {
            "product_id": 7,
            "transaction_type": "STOCK_IN",
            "reason": "Initial stock",
            "quantity": 3,
        }

        version, fingerprint = fingerprint_new_request(payload=payload)

        self.assertEqual(CURRENT_FINGERPRINT_VERSION, 2)
        self.assertEqual(version, 2)
        self.assertEqual(len(fingerprint), 64)
        self.assertEqual(fingerprint, fingerprint.lower())
        self.assertEqual(
            fingerprint,
            fingerprint_for_retry(
                payload=payload,
                stored_fingerprint_version=2,
            ),
        )

    def test_equivalent_reason_whitespace_has_same_version_two_fingerprint(self):
        payload = {
            "product_id": 7,
            "transaction_type": "STOCK_IN",
            "quantity": 3,
        }
        reasons = (
            "  restock\r\n  now\t",
            "restock now",
            "restock\rnow",
            "restock\n\tnow",
        )

        fingerprints = {
            fingerprint_new_request(payload={**payload, "reason": reason})
            for reason in reasons
        }

        self.assertEqual(len(fingerprints), 1)

    def test_version_one_retry_does_not_apply_version_two_whitespace_rules(self):
        base_payload = {
            "product_id": 7,
            "transaction_type": "STOCK_IN",
            "quantity": 3,
        }
        line_break_reason = {
            **base_payload,
            "reason": "restock\r\nnow",
        }
        space_reason = {
            **base_payload,
            "reason": "restock now",
        }

        self.assertNotEqual(
            fingerprint_for_retry(
                payload=line_break_reason,
                stored_fingerprint_version=1,
            ),
            fingerprint_for_retry(
                payload=space_reason,
                stored_fingerprint_version=1,
            ),
        )


class CanonicalizationValidationTests(SimpleTestCase):
    def setUp(self):
        self.payload = {
            "product_id": 7,
            "transaction_type": "STOCK_IN",
            "reason": "restock",
            "quantity": 3,
        }

    def test_nfc_normalizes_reason_and_emits_utf8(self):
        composed_reason = "Caf" + chr(0xE9)
        decomposed_reason = "Cafe" + chr(0x301)

        composed = canonical_json_bytes(
            payload={**self.payload, "reason": composed_reason},
            fingerprint_version=2,
        )
        decomposed = canonical_json_bytes(
            payload={**self.payload, "reason": decomposed_reason},
            fingerprint_version=2,
        )

        self.assertEqual(composed, decomposed)
        self.assertIn(composed_reason.encode("utf-8"), composed)

    def test_sorts_keys_and_uses_compact_json_separators(self):
        payload = {
            "reason": "restock",
            "quantity": 3,
            "transaction_type": "STOCK_IN",
            "product_id": 7,
        }
        expected = (
            b'{"fingerprint_version":2,"request":{"product_id":7,'
            b'"quantity":3,"reason":"restock","transaction_type":"STOCK_IN"}}'
        )

        self.assertEqual(
            canonical_json_bytes(payload=payload, fingerprint_version=2),
            expected,
        )

    def test_rejects_malformed_unicode(self):
        with self.assertRaises(IdempotencyInputError):
            canonical_json_bytes(
                payload={**self.payload, "reason": chr(0xD800)},
                fingerprint_version=2,
            )

    def test_rejects_keys_colliding_after_nfc_normalization(self):
        payload = {
            **self.payload,
            chr(0xE9): "composed",
            "e" + chr(0x301): "decomposed",
        }

        with self.assertRaises(IdempotencyInputError):
            canonical_json_bytes(payload=payload, fingerprint_version=2)

    def test_rejects_non_finite_floats(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                with self.assertRaises(IdempotencyInputError):
                    canonical_json_bytes(
                        payload={**self.payload, "quantity": value},
                        fingerprint_version=2,
                    )

    def test_rejects_unsupported_json_values(self):
        with self.assertRaises(IdempotencyInputError):
            canonical_json_bytes(
                payload={**self.payload, "extra": object()},
                fingerprint_version=2,
            )

    def test_rejects_booleans_where_integer_fields_are_required(self):
        invalid_payloads = (
            {**self.payload, "product_id": True},
            {**self.payload, "quantity": True},
            {
                "product_id": 7,
                "transaction_type": "ADMIN_ADJUSTMENT",
                "reason": "count",
                "actual_stock": False,
            },
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(IdempotencyInputError):
                    canonical_json_bytes(
                        payload=payload,
                        fingerprint_version=2,
                    )

    def test_rejects_invalid_fingerprint_payload_fields(self):
        invalid_payloads = (
            {"product_id": 7, "transaction_type": "STOCK_IN", "quantity": 3},
            {**self.payload, "actor": 42},
            {**self.payload, "actual_stock": 3},
            {
                "product_id": 7,
                "transaction_type": "STOCK_IN",
                "reason": "restock",
            },
            {**self.payload, "transaction_type": "ORDER_DEDUCTED"},
            {
                "product_id": 7,
                "transaction_type": "STOCK_IN",
                "reason": "restock",
                "actual_stock": 3,
            },
            {
                "product_id": 7,
                "transaction_type": "ADMIN_ADJUSTMENT",
                "reason": "count",
                "quantity": 3,
            },
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(IdempotencyInputError):
                    canonical_json_bytes(
                        payload=payload,
                        fingerprint_version=2,
                    )

    def test_rejects_unsupported_fingerprint_versions(self):
        for version in (0, 3, True):
            with self.subTest(version=version):
                with self.assertRaises(UnsupportedFingerprintVersionError):
                    canonical_json_bytes(
                        payload=self.payload,
                        fingerprint_version=version,
                    )


class AdminStockAdjustmentSerializerTests(TestCase):
    def test_verification_intent_is_rejected_for_all_adjustment_types(self):
        payloads = ({"transaction_type": InventoryTransactionType.STOCK_IN, "reason": "Restock", "quantity": 2, "verify_stock_units": True}, {"transaction_type": InventoryTransactionType.STOCK_OUT, "reason": "Damage", "quantity": 2, "verify_stock_units": True}, {"transaction_type": InventoryTransactionType.ADMIN_ADJUSTMENT, "reason": "Count", "actual_stock": 12, "verify_stock_units": True})
        for payload in payloads:
            with self.subTest(transaction_type=payload["transaction_type"]):
                serializer = AdminStockAdjustmentSerializer(data=payload)
                with CaptureQueriesContext(connection) as captured:
                    is_valid = serializer.is_valid()

                self.assertFalse(is_valid)
                dml_or_savepoint_sql = [
                    query["sql"]
                    for query in captured.captured_queries
                    if query["sql"].lstrip().upper().startswith(
                        (
                            "INSERT",
                            "UPDATE",
                            "DELETE",
                            "REPLACE",
                            "SAVEPOINT",
                            "RELEASE SAVEPOINT",
                            "ROLLBACK TO SAVEPOINT",
                        )
                    )
                ]
                self.assertEqual(dml_or_savepoint_sql, [])
                self.assertIn("verify_stock_units", serializer.errors)
                self.assertIn("physical stock-count workflow", str(serializer.errors["verify_stock_units"]))

    def test_omitted_and_false_verification_flags_are_accepted(self):
        payloads = ({"transaction_type": InventoryTransactionType.STOCK_IN, "reason": "Restock", "quantity": 2}, {"transaction_type": InventoryTransactionType.STOCK_OUT, "reason": "Damage", "quantity": 2, "verify_stock_units": False}, {"transaction_type": InventoryTransactionType.ADMIN_ADJUSTMENT, "reason": "Count", "actual_stock": 12})
        for payload in payloads:
            with self.subTest(transaction_type=payload["transaction_type"]):
                serializer = AdminStockAdjustmentSerializer(data=payload)
                self.assertTrue(serializer.is_valid(), serializer.errors)
                self.assertFalse(serializer.validated_data["verify_stock_units"])


class AdminPhysicalStockCountSerializerTests(SimpleTestCase):
    def test_valid_count_defaults_verification_to_false(self):
        serializer = AdminPhysicalStockCountSerializer(
            data={"actual_stock": 0, "reason": "  Physical count  "}
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.validated_data,
            {
                "actual_stock": 0,
                "reason": "Physical count",
                "verify_stock_units": False,
            },
        )

    def test_invalid_count_reason_and_verification_types_are_rejected(self):
        payloads = (
            {"actual_stock": -1, "reason": "Count"},
            {"actual_stock": True, "reason": "Count"},
            {"actual_stock": 3.5, "reason": "Count"},
            {"actual_stock": 3, "reason": "   "},
            {
                "actual_stock": 3,
                "reason": "Count",
                "verify_stock_units": "true",
            },
        )

        for payload in payloads:
            with self.subTest(payload=payload):
                serializer = AdminPhysicalStockCountSerializer(data=payload)
                self.assertFalse(serializer.is_valid())

    def test_unknown_fields_are_rejected(self):
        serializer = AdminPhysicalStockCountSerializer(
            data={
                "actual_stock": 3,
                "reason": "Count",
                "stock_quantity": 3,
            }
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn("stock_quantity", serializer.errors)


class ProductAPIViewTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.add_product_permission = Permission.objects.get(
            codename="add_product",
            content_type__app_label="products",
        )
        self.adjust_product_stock_permission = Permission.objects.get(
            codename="adjust_product_stock",
            content_type__app_label="products",
        )

        self.authorized_staff = self.create_user(
            email="api-authorized-staff@example.com",
            is_staff=True,
            has_add_product=True,
        )
        self.authorized_staff.user_permissions.add(self.adjust_product_stock_permission)
        self.customer = self.create_user(
            email="api-customer@example.com",
        )
        self.staff_without_permission = self.create_user(
            email="api-staff-without-permission@example.com",
            is_staff=True,
        )
        self.nonstaff_with_permission = self.create_user(
            email="api-nonstaff-with-permission@example.com",
            has_add_product=True,
        )
        self.nonstaff_with_adjust_permission = self.create_user(
            email="api-nonstaff-with-adjust-permission@example.com",
        )
        self.nonstaff_with_adjust_permission.user_permissions.add(
            self.adjust_product_stock_permission
        )

        self.active_category = Category.objects.create(
            name="API Active Category",
            slug="api-active-category",
        )
        self.inactive_category = Category.objects.create(
            name="API Inactive Category",
            slug="api-inactive-category",
            is_active=False,
        )

    def create_user(self, *, email, is_staff=False, has_add_product=False):
        user = get_user_model().objects.create_user(
            email=email,
            password="test-password",
        )
        if is_staff:
            user.is_staff = True
            user.save(update_fields=("is_staff",))
        if has_add_product:
            user.user_permissions.add(self.add_product_permission)
        return user

    def create_product_record(
        self,
        *,
        slug,
        category=None,
        is_active=True,
    ):
        return Product.objects.create(
            name=slug.replace("-", " ").title(),
            slug=slug,
            sku=f"API-{slug.upper()}",
            category=(
                category if category is not None else self.active_category
            ),
            price=Decimal("3.50"),
            is_active=is_active,
        )

    def product_payload(self, **overrides):
        payload = {
            "name": "API Fresh Apples",
            "slug": "api-fresh-apples",
            "sku": "API-FRESH-APPLES",
            "category": self.active_category.pk,
            "price": "12.50",
            "measurement_type": "WEIGHT",
            "base_unit": "g",
            "price_per_base_unit": "0.1800",
            "minimum_quantity": 250,
            "quantity_step": 250,
            "package_size_quantity": None,
            "package_size_unit": None,
            "initial_stock": 10,
        }
        payload.update(overrides)
        return payload

    def count_stock_url(self, product):
        return reverse(
            "products:admin-stock-count",
            kwargs={"product_id": product.pk},
        )

    def create_inventory_product(
        self,
        *,
        slug,
        initial_stock=10,
    ):
        return create_product(
            validated_data={
                "name": slug.replace("-", " ").title(),
                "slug": slug,
                "sku": f"API-STOCK-{slug.upper()}",
                "category": self.active_category,
                "price": Decimal("12.50"),
                "initial_stock": initial_stock,
            },
            actor=self.authorized_staff,
        )

    def post_stock_count(
        self,
        product,
        payload,
        *,
        idempotency_key="stock-count-api-key",
        send_idempotency_key=True,
        client=None,
        **headers,
    ):
        request_headers = dict(headers)
        if send_idempotency_key:
            request_headers["HTTP_IDEMPOTENCY_KEY"] = idempotency_key
        return (client or self.client).post(
            self.count_stock_url(product),
            payload,
            format="json",
            **request_headers,
        )

    def test_stock_adjustment_rejects_verification_intent_without_mutation(self):
        product = self.create_product_record(slug="commit1-verification-api")
        self.client.force_authenticate(user=self.authorized_staff)
        before = InventoryTransaction.objects.filter(product=product).count()
        requests = ((InventoryTransactionType.ADMIN_ADJUSTMENT, {"actual_stock": 12}), (InventoryTransactionType.STOCK_IN, {"quantity": 2}), (InventoryTransactionType.STOCK_OUT, {"quantity": 2}))
        for index, (transaction_type, values) in enumerate(requests):
            with self.subTest(transaction_type=transaction_type):
                with patch("products.views.adjust_stock_for_admin") as adjust, CaptureQueriesContext(connection) as captured:
                    response = self.client.patch(reverse("products:admin-stock-adjustment", kwargs={"product_id": product.pk}), {"transaction_type": transaction_type, "reason": "Verification attempt", "verify_stock_units": True, **values}, format="json", HTTP_IDEMPOTENCY_KEY=f"commit1-reject-{index}")
                adjust.assert_not_called()
                sql = [q["sql"].lstrip().upper() for q in captured.captured_queries]
                self.assertFalse(any(x.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE", "SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")) for x in sql), sql)
                self.assertEqual(response.status_code, 400)
                self.assertIn("verify_stock_units", response.data)
                self.assertIn("physical stock-count workflow", str(response.data["verify_stock_units"]))
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 0)
        self.assertFalse(product.stock_unit_verified)
        self.assertEqual(InventoryTransaction.objects.filter(product=product).count(), before)

    def test_stock_adjustment_success_preserves_normal_stock_in_behavior(self):
        product = self.create_product_record(slug="commit1-stock-in-api")
        self.client.force_authenticate(user=self.authorized_staff)
        response = self.client.patch(reverse("products:admin-stock-adjustment", kwargs={"product_id": product.pk}), {"transaction_type": InventoryTransactionType.STOCK_IN, "reason": "Restock", "quantity": 3}, format="json", HTTP_IDEMPOTENCY_KEY="commit1-normal-stock-in")
        self.assertEqual(response.status_code, 200)
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 3)
        self.assertFalse(product.stock_unit_verified)
        self.assertEqual(response.data["product"]["stock_unit_verified"], False)
        self.assertEqual(InventoryTransaction.objects.filter(product=product).count(), 1)

    def test_public_product_list_only_returns_active_products_in_active_categories(
        self,
    ):
        active_product = self.create_product_record(slug="api-active-product")
        self.create_product_record(
            slug="api-inactive-product",
            is_active=False,
        )
        self.create_product_record(
            slug="api-product-in-inactive-category",
            category=self.inactive_category,
        )

        response = self.client.get(reverse("products:product-list"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["slug"] for item in response.data],
            [active_product.slug],
        )

    def test_public_product_detail_returns_active_product(self):
        product = self.create_product_record(slug="api-detail-product")

        response = self.client.get(
            reverse(
                "products:product-detail",
                kwargs={"slug": product.slug},
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["slug"], product.slug)

    def test_product_responses_include_category_name_and_slug(self):
        product = self.create_product_record(slug="api-category-fields-product")

        list_response = self.client.get(reverse("products:product-list"))
        detail_response = self.client.get(
            reverse(
                "products:product-detail",
                kwargs={"slug": product.slug},
            )
        )

        for response in (list_response, detail_response):
            with self.subTest(status=response.status_code):
                self.assertEqual(response.status_code, 200)
                product_data = (
                    response.data[0]
                    if isinstance(response.data, list)
                    else response.data
                )
                self.assertEqual(
                    product_data["category"],
                    self.active_category.pk,
                )
                self.assertEqual(
                    product_data["category_name"],
                    self.active_category.name,
                )
                self.assertEqual(
                    product_data["category_slug"],
                    self.active_category.slug,
                )

    def test_product_detail_hides_inactive_product(self):
        product = self.create_product_record(
            slug="api-inactive-detail-product",
            is_active=False,
        )

        response = self.client.get(
            reverse(
                "products:product-detail",
                kwargs={"slug": product.slug},
            )
        )

        self.assertEqual(response.status_code, 404)

    def test_product_detail_hides_product_with_inactive_category(self):
        product = self.create_product_record(
            slug="api-inactive-category-detail-product",
            category=self.inactive_category,
        )

        response = self.client.get(
            reverse(
                "products:product-detail",
                kwargs={"slug": product.slug},
            )
        )

        self.assertEqual(response.status_code, 404)

    def test_product_detail_returns_404_for_missing_slug(self):
        response = self.client.get(
            reverse(
                "products:product-detail",
                kwargs={"slug": "missing-api-product"},
            )
        )

        self.assertEqual(response.status_code, 404)

    def test_configured_product_responses_include_measurement_fields(self):
        product = self.create_product_record(slug="api-measured-product")
        product.measurement_type = "WEIGHT"
        product.base_unit = "g"
        product.price_per_base_unit = Decimal("0.1800")
        product.minimum_quantity = 250
        product.quantity_step = 250
        product.currency = "INR"
        product.save(
            update_fields=(
                "measurement_type",
                "base_unit",
                "price_per_base_unit",
                "minimum_quantity",
                "quantity_step",
                "currency",
            )
        )

        response = self.client.get(
            reverse(
                "products:product-detail",
                kwargs={"slug": product.slug},
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {
                field: response.data[field]
                for field in (
                    "measurement_type",
                    "base_unit",
                    "price_per_base_unit",
                    "minimum_quantity",
                    "quantity_step",
                    "package_size_quantity",
                    "package_size_unit",
                    "currency",
                )
            },
            {
                "measurement_type": "WEIGHT",
                "base_unit": "g",
                "price_per_base_unit": "0.1800",
                "minimum_quantity": 250,
                "quantity_step": 250,
                "package_size_quantity": None,
                "package_size_unit": None,
                "currency": "INR",
            },
        )

    def test_legacy_product_serializes_null_measurement_fields(self):
        product = self.create_product_record(slug="api-legacy-product")

        response = self.client.get(
            reverse(
                "products:product-detail",
                kwargs={"slug": product.slug},
            )
        )

        self.assertEqual(response.status_code, 200)
        for field in (
            "measurement_type",
            "base_unit",
            "price_per_base_unit",
            "minimum_quantity",
            "quantity_step",
            "package_size_quantity",
            "package_size_unit",
            "currency",
        ):
            with self.subTest(field=field):
                self.assertIn(field, response.data)
                self.assertIsNone(response.data[field])

    def test_create_rejects_client_supplied_currency(self):
        self.client.force_authenticate(user=self.authorized_staff)

        response = self.client.post(
            reverse("products:product-create"),
            self.product_payload(currency="INR"),
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["currency"],
            ["This field is read-only."],
        )
        self.assertFalse(
            Product.objects.filter(slug="api-fresh-apples").exists()
        )

    def test_active_product_creation_requires_complete_measurement_configuration(
        self,
    ):
        self.client.force_authenticate(user=self.authorized_staff)
        payload = self.product_payload()
        payload.pop("base_unit")

        response = self.client.post(
            reverse("products:product-create"),
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("base_unit", response.data)
        self.assertFalse(
            Product.objects.filter(slug="api-fresh-apples").exists()
        )

    def test_create_rejects_measurement_type_and_base_unit_mismatch(self):
        self.client.force_authenticate(user=self.authorized_staff)

        response = self.client.post(
            reverse("products:product-create"),
            self.product_payload(base_unit="ml"),
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("base_unit", response.data)
        self.assertFalse(
            Product.objects.filter(slug="api-fresh-apples").exists()
        )

    def test_create_rejects_invalid_quantity_and_price_configuration(self):
        self.client.force_authenticate(user=self.authorized_staff)
        invalid_values = (
            ("price_per_base_unit", "0.0000"),
            ("minimum_quantity", 0),
            ("quantity_step", 0),
        )

        for field, value in invalid_values:
            with self.subTest(field=field):
                response = self.client.post(
                    reverse("products:product-create"),
                    self.product_payload(**{field: value}),
                    format="json",
                )

                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.data)
                self.assertFalse(
                    Product.objects.filter(
                        slug="api-fresh-apples",
                    ).exists()
                )

    def test_package_product_requires_complete_package_details(self):
        self.client.force_authenticate(user=self.authorized_staff)

        response = self.client.post(
            reverse("products:product-create"),
            self.product_payload(
                measurement_type="PACKAGE",
                base_unit="pack",
            ),
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("package_size_quantity", response.data)
        self.assertIn("package_size_unit", response.data)
        self.assertFalse(
            Product.objects.filter(slug="api-fresh-apples").exists()
        )

    def test_non_package_product_rejects_package_details(self):
        self.client.force_authenticate(user=self.authorized_staff)

        response = self.client.post(
            reverse("products:product-create"),
            self.product_payload(
                package_size_quantity=125,
                package_size_unit="g",
            ),
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("package_size_quantity", response.data)
        self.assertFalse(
            Product.objects.filter(slug="api-fresh-apples").exists()
        )

    def test_create_accepts_valid_package_measurement_configuration(self):
        self.client.force_authenticate(user=self.authorized_staff)

        response = self.client.post(
            reverse("products:product-create"),
            self.product_payload(
                measurement_type="PACKAGE",
                base_unit="pack",
                price_per_base_unit="180.0000",
                minimum_quantity=1,
                quantity_step=1,
                package_size_quantity=125,
                package_size_unit="g",
            ),
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["measurement_type"], "PACKAGE")
        self.assertEqual(response.data["base_unit"], "pack")
        self.assertEqual(response.data["package_size_quantity"], 125)
        self.assertEqual(response.data["package_size_unit"], "g")
        self.assertEqual(response.data["currency"], "INR")

    def test_inactive_legacy_product_can_be_created_without_measurement_data(
        self,
    ):
        self.client.force_authenticate(user=self.authorized_staff)
        payload = self.product_payload(is_active=False)
        for field in (
            "measurement_type",
            "base_unit",
            "price_per_base_unit",
            "minimum_quantity",
            "quantity_step",
            "package_size_quantity",
            "package_size_unit",
        ):
            payload.pop(field)

        response = self.client.post(
            reverse("products:product-create"),
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        product = Product.objects.get(slug="api-fresh-apples")
        self.assertFalse(product.is_active)
        self.assertIsNone(product.measurement_type)
        self.assertIsNone(product.currency)

    def test_measurement_fields_remain_read_only_for_existing_products(self):
        product = self.create_product_record(slug="api-update-readonly-product")
        serializer = ProductSerializer(
            instance=product,
            data={"measurement_type": "WEIGHT"},
            partial=True,
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn("measurement_type", serializer.errors)

    def test_legacy_price_original_price_and_stock_response_is_unchanged(self):
        product = self.create_product_record(slug="api-price-stock-product")
        product.original_price = Decimal("4.00")
        product.save(update_fields=("original_price",))

        response = self.client.get(
            reverse(
                "products:product-detail",
                kwargs={"slug": product.slug},
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["price"], "3.50")
        self.assertEqual(response.data["original_price"], "4.00")
        self.assertEqual(response.data["stock_quantity"], 0)
        self.assertIsInstance(response.data["stock_quantity"], int)

        self.client.force_authenticate(user=self.authorized_staff)
        stock_input_response = self.client.post(
            reverse("products:product-create"),
            self.product_payload(stock_quantity=9),
            format="json",
        )
        self.assertEqual(stock_input_response.status_code, 400)
        self.assertEqual(
            stock_input_response.data["stock_quantity"],
            ["This field is read-only."],
        )

    def test_staff_with_add_permission_creates_product_and_initial_stock(self):
        self.client.force_authenticate(user=self.authorized_staff)

        response = self.client.post(
            reverse("products:product-create"),
            self.product_payload(),
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertNotIn("initial_stock", response.data)
        self.assertEqual(response.data["stock_quantity"], 10)
        self.assertEqual(response.data["measurement_type"], "WEIGHT")
        self.assertEqual(response.data["base_unit"], "g")
        self.assertEqual(response.data["price_per_base_unit"], "0.1800")
        self.assertEqual(response.data["currency"], "INR")

        product = Product.objects.get(slug="api-fresh-apples")
        self.assertEqual(product.stock_quantity, 10)
        transactions = InventoryTransaction.objects.filter(product=product)
        self.assertEqual(transactions.count(), 1)

        inventory_transaction = transactions.get()
        self.assertEqual(
            inventory_transaction.transaction_type,
            InventoryTransactionType.STOCK_IN,
        )
        self.assertEqual(inventory_transaction.previous_stock, 0)
        self.assertEqual(inventory_transaction.quantity, 10)
        self.assertEqual(inventory_transaction.new_stock, 10)
        self.assertEqual(inventory_transaction.actor, self.authorized_staff)
        self.assertEqual(
            inventory_transaction.actor_type,
            InventoryActorType.ADMIN,
        )
        self.assertEqual(
            inventory_transaction.source,
            InventorySource.PRODUCT_CREATE,
        )
        self.assertEqual(inventory_transaction.reason, "Initial product stock")
        self.assertIsNone(inventory_transaction.order)
        self.assertIsNone(inventory_transaction.principal_key)
        self.assertIsNone(inventory_transaction.idempotency_key)
        self.assertIsNone(inventory_transaction.fingerprint_version)
        self.assertIsNone(inventory_transaction.request_fingerprint)

    def assert_product_creation_denied(self, user=None):
        if user is not None:
            self.client.force_authenticate(user=user)
        response = self.client.post(
            reverse("products:product-create"),
            self.product_payload(),
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Product.objects.filter(slug="api-fresh-apples").exists())

    def test_anonymous_user_cannot_create_products(self):
        self.assert_product_creation_denied()

    def test_authenticated_customer_cannot_create_products(self):
        self.assert_product_creation_denied(user=self.customer)

    def test_staff_without_add_product_permission_cannot_create_products(self):
        self.assert_product_creation_denied(
            user=self.staff_without_permission,
        )

    def test_nonstaff_with_add_product_permission_cannot_create_products(self):
        self.assert_product_creation_denied(
            user=self.nonstaff_with_permission,
        )

    def test_invalid_product_input_returns_http_400(self):
        self.client.force_authenticate(user=self.authorized_staff)

        response = self.client.post(
            reverse("products:product-create"),
            self.product_payload(price="0.00"),
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("price", response.data)
        self.assertFalse(Product.objects.filter(slug="api-fresh-apples").exists())

    def test_product_url_names_reverse_and_resolve_to_expected_views(self):
        routes = (
            (
                "products:product-list",
                {},
                "/api/v1/products/",
                "product-list",
                ProductListView,
            ),
            (
                "products:product-detail",
                {"slug": "example-product"},
                "/api/v1/products/example-product/",
                "product-detail",
                ProductDetailView,
            ),
            (
                "products:product-create",
                {},
                "/api/v1/products/admin/create/",
                "product-create",
                ProductCreateView,
            ),
            (
                "products:admin-stock-adjustment",
                {"product_id": 1},
                "/api/v1/products/admin/1/stock/",
                "admin-stock-adjustment",
                AdminStockAdjustmentAPIView,
            ),
        )

        for route_name, kwargs, expected_path, url_name, expected_view in routes:
            with self.subTest(route_name=route_name):
                url = reverse(route_name, kwargs=kwargs)
                self.assertEqual(url, expected_path)
                match = resolve(url)
                self.assertEqual(match.view_name, f"products:{url_name}")
                self.assertIs(match.func.view_class, expected_view)


    def test_admin_physical_count_requires_authentication(self):
        product = self.create_inventory_product(slug="api-count-auth")

        response = self.post_stock_count(
            product,
            {"actual_stock": 10, "reason": "Physical count"},
        )

        self.assertEqual(response.status_code, 403)

    def test_admin_physical_count_requires_staff_permission(self):
        product = self.create_inventory_product(slug="api-count-permission")
        unauthorized_users = (
            self.staff_without_permission,
            self.nonstaff_with_adjust_permission,
            self.customer,
        )

        for user in unauthorized_users:
            with self.subTest(user=user.email):
                self.client.force_authenticate(user=user)
                response = self.post_stock_count(
                    product,
                    {"actual_stock": 10, "reason": "Physical count"},
                    idempotency_key=f"unauthorized-count-{user.pk}",
                )
                self.assertEqual(response.status_code, 403)

        self.client.force_authenticate(user=None)

    def test_admin_physical_count_requires_session_and_csrf(self):
        product = self.create_inventory_product(slug="api-count-csrf")
        session_client = APIClient(enforce_csrf_checks=True)
        self.assertTrue(
            session_client.login(
                email=self.authorized_staff.email,
                password="test-password",
            )
        )

        csrf_request = RequestFactory().get("/")
        csrf_token = get_token(csrf_request)
        session_client.cookies[settings.CSRF_COOKIE_NAME] = (
            csrf_request.META["CSRF_COOKIE"]
        )

        rejected = self.post_stock_count(
            product,
            {"actual_stock": 10, "reason": "Physical count"},
            client=session_client,
        )
        self.assertEqual(rejected.status_code, 403)

        accepted = self.post_stock_count(
            product,
            {"actual_stock": 10, "reason": "Physical count"},
            idempotency_key="csrf-verified-count",
            client=session_client,
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(accepted.status_code, 200)

    def test_equal_physical_count_creates_audit_without_inventory_transaction(
        self,
    ):
        product = self.create_inventory_product(slug="api-count-equal")
        self.client.force_authenticate(user=self.authorized_staff)

        response = self.post_stock_count(
            product,
            {"actual_stock": 10, "reason": "Shelf count"},
            idempotency_key="api-count-equal-key",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["product_id"], product.pk)
        self.assertEqual(response.data["previous_stock"], 10)
        self.assertEqual(response.data["actual_stock"], 10)
        self.assertEqual(response.data["difference"], 0)
        self.assertFalse(response.data["stock_unit_verified"])
        self.assertIsNotNone(response.data["audit_id"])
        self.assertIsNone(response.data["inventory_transaction_id"])
        self.assertTrue(
            StockCountAudit.objects.filter(
                pk=response.data["audit_id"],
                product=product,
                actual_stock=10,
                previous_stock=10,
                difference=0,
            ).exists()
        )
        self.assertFalse(
            InventoryTransaction.objects.filter(
                product=product,
                source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
            ).exists()
        )

    def test_equal_count_can_verify_configured_stock_units(self):
        product = self.create_inventory_product(
            slug="api-count-verify-equal",
            initial_stock=250,
        )
        product.measurement_type = "WEIGHT"
        product.base_unit = "g"
        product.price_per_base_unit = Decimal("0.1800")
        product.minimum_quantity = 250
        product.quantity_step = 250
        product.currency = "INR"
        product.save(
            update_fields=(
                "measurement_type",
                "base_unit",
                "price_per_base_unit",
                "minimum_quantity",
                "quantity_step",
                "currency",
            )
        )
        self.client.force_authenticate(user=self.authorized_staff)

        response = self.post_stock_count(
            product,
            {
                "actual_stock": 250,
                "reason": "Verify physical count",
                "verify_stock_units": True,
            },
            idempotency_key="api-count-verify-equal",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["difference"], 0)
        self.assertTrue(response.data["stock_unit_verified"])
        self.assertIsNone(response.data["inventory_transaction_id"])
        product.refresh_from_db()
        self.assertTrue(product.stock_unit_verified)

    def test_increased_and_decreased_physical_counts_return_differences(self):
        product = self.create_inventory_product(slug="api-count-differences")
        self.client.force_authenticate(user=self.authorized_staff)

        increased = self.post_stock_count(
            product,
            {"actual_stock": 14, "reason": "Count after delivery"},
            idempotency_key="api-count-increase",
        )
        decreased = self.post_stock_count(
            product,
            {"actual_stock": 7, "reason": "Count damaged stock"},
            idempotency_key="api-count-decrease",
        )

        self.assertEqual(increased.status_code, 200)
        self.assertEqual(increased.data["previous_stock"], 10)
        self.assertEqual(increased.data["actual_stock"], 14)
        self.assertEqual(increased.data["difference"], 4)
        self.assertIsNotNone(increased.data["inventory_transaction_id"])
        self.assertEqual(decreased.status_code, 200)
        self.assertEqual(decreased.data["previous_stock"], 14)
        self.assertEqual(decreased.data["actual_stock"], 7)
        self.assertEqual(decreased.data["difference"], -7)
        self.assertIsNotNone(decreased.data["inventory_transaction_id"])

        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 7)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                product=product,
                source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
            ).count(),
            2,
        )

    def test_physical_count_idempotency_replay_and_conflict(self):
        product = self.create_inventory_product(slug="api-count-idempotency")
        self.client.force_authenticate(user=self.authorized_staff)
        payload = {"actual_stock": 12, "reason": "Physical count"}

        first = self.post_stock_count(
            product,
            payload,
            idempotency_key="api-count-idempotency-key",
        )
        replay = self.post_stock_count(
            product,
            payload,
            idempotency_key="api-count-idempotency-key",
        )
        conflict = self.post_stock_count(
            product,
            {"actual_stock": 13, "reason": "Physical count"},
            idempotency_key="api-count-idempotency-key",
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(replay.data["audit_id"], first.data["audit_id"])
        self.assertEqual(
            replay.data["inventory_transaction_id"],
            first.data["inventory_transaction_id"],
        )
        self.assertEqual(
            StockCountAudit.objects.filter(product=product).count(),
            1,
        )
        self.assertEqual(
            InventoryTransaction.objects.filter(
                product=product,
                source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
            ).count(),
            1,
        )
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 12)

    def test_equal_count_idempotency_replay_returns_original_audit(self):
        product = self.create_inventory_product(
            slug="api-count-equal-idempotency"
        )
        self.client.force_authenticate(user=self.authorized_staff)
        payload = {"actual_stock": 10, "reason": "Physical count"}

        first = self.post_stock_count(
            product,
            payload,
            idempotency_key="api-count-equal-idempotency-key",
        )
        replay = self.post_stock_count(
            product,
            payload,
            idempotency_key="api-count-equal-idempotency-key",
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.data["audit_id"], first.data["audit_id"])
        self.assertIsNone(first.data["inventory_transaction_id"])
        self.assertIsNone(replay.data["inventory_transaction_id"])
        self.assertEqual(
            StockCountAudit.objects.filter(product=product).count(),
            1,
        )

    def test_physical_count_rejects_invalid_inputs_and_missing_key(self):
        product = self.create_inventory_product(slug="api-count-invalid")
        self.client.force_authenticate(user=self.authorized_staff)
        invalid_payloads = (
            {"actual_stock": -1, "reason": "Count"},
            {"actual_stock": True, "reason": "Count"},
            {"actual_stock": 2.5, "reason": "Count"},
            {"actual_stock": None, "reason": "Count"},
            {"actual_stock": 3},
            {"actual_stock": 3, "reason": "   "},
            {
                "actual_stock": 3,
                "reason": "Count",
                "verify_stock_units": "yes",
            },
            {
                "actual_stock": 3,
                "reason": "Count",
                "unexpected": True,
            },
        )

        for index, payload in enumerate(invalid_payloads):
            with self.subTest(payload=payload):
                response = self.post_stock_count(
                    product,
                    payload,
                    idempotency_key=f"api-count-invalid-{index}",
                )
                self.assertEqual(response.status_code, 400)

        missing_key = self.post_stock_count(
            product,
            {"actual_stock": 10, "reason": "Count"},
            send_idempotency_key=False,
        )
        self.assertEqual(missing_key.status_code, 400)
        self.assertIn("Idempotency-Key", missing_key.data)
        self.assertFalse(
            StockCountAudit.objects.filter(product=product).exists()
        )
        self.assertFalse(
            InventoryTransaction.objects.filter(
                product=product,
                source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
            ).exists()
        )

    def test_physical_count_returns_not_found_for_missing_product(self):
        self.client.force_authenticate(user=self.authorized_staff)

        response = self.client.post(
            reverse(
                "products:admin-stock-count",
                kwargs={"product_id": 999999},
            ),
            {"actual_stock": 10, "reason": "Physical count"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="missing-count-product",
        )

        self.assertEqual(response.status_code, 404)

    def test_physical_count_rolls_back_audit_and_ledger_on_failure(self):
        product = self.create_inventory_product(slug="api-count-rollback")
        self.client.force_authenticate(user=self.authorized_staff)

        def fail_ledger(sender, instance, created, **kwargs):
            if (
                created
                and instance.product_id == product.pk
                and instance.source == InventorySource.ADMIN_STOCK_ADJUSTMENT
            ):
                raise RuntimeError("Simulated physical count ledger failure.")

        post_save.connect(
            fail_ledger,
            sender=InventoryTransaction,
            weak=False,
            dispatch_uid="products.tests.api_physical_count_ledger_failure",
        )
        original_raise_request_exception = self.client.raise_request_exception
        self.client.raise_request_exception = False
        try:
            response = self.post_stock_count(
                product,
                {"actual_stock": 12, "reason": "Rollback count"},
                idempotency_key="api-count-rollback",
            )
        finally:
            self.client.raise_request_exception = original_raise_request_exception
            post_save.disconnect(
                sender=InventoryTransaction,
                dispatch_uid="products.tests.api_physical_count_ledger_failure",
            )

        self.assertEqual(response.status_code, 500)
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 10)
        self.assertFalse(
            StockCountAudit.objects.filter(product=product).exists()
        )
        self.assertFalse(
            InventoryTransaction.objects.filter(
                product=product,
                source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
            ).exists()
        )
