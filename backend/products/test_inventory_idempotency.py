from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from importlib import import_module
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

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
from django.db.models.signals import post_save
from django.test import TestCase, TransactionTestCase

from .idempotency import (
    CURRENT_FINGERPRINT_VERSION,
    UnsupportedFingerprintVersionError,
    fingerprint_new_request,
)
from .models import (
    Category,
    InventoryActorType,
    InventoryIdempotencyOperation,
    InventoryIdempotencyRecord,
    InventoryIdempotencyRecordStatus,
    InventorySource,
    InventoryTransaction,
    InventoryTransactionType,
    StockCountAudit,
)
from .services import (
    IdempotencyConflict,
    _return_existing_admin_transaction,
    adjust_stock_for_admin,
    count_stock_for_admin,
    create_product,
)


class InventoryIdempotencyRegistryMigrationTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.alias = connection.alias
        executor = MigrationExecutor(connection)
        self.state_0008 = executor.loader.project_state(
            [("products", "0008_stock_count_signed_difference")]
        )
        self.state_0009 = executor.loader.project_state(
            [("products", "0009_inventory_idempotency_record")]
        )
        self.apps_0008 = self.state_0008.apps
        self.apps_0009 = self.state_0009.apps
        self.migration = import_module(
            "products.migrations.0009_inventory_idempotency_record"
        )
        self.schema_editor = SimpleNamespace(
            connection=connections[self.alias],
        )
        user_model = get_user_model()
        self.admin = user_model.objects.create_user(
            email="registry-migration-admin@example.com",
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
            name="Registry Migration Category",
            slug="registry-migration-category",
        )
        self.product = create_product(
            validated_data={
                "name": "Registry Migration Product",
                "slug": "registry-migration-product",
                "sku": "REGISTRY-MIGRATION-001",
                "category": category,
                "price": Decimal("8.50"),
                "initial_stock": 10,
            },
            actor=self.admin,
        )

    def clear_registry(self):
        registry_model = InventoryIdempotencyRecord
        table_name = connection.ops.quote_name(registry_model._meta.db_table)
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM {}".format(table_name))

    def delete_registry_key(self, key):
        table_name = connection.ops.quote_name(
            InventoryIdempotencyRecord._meta.db_table
        )
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM {} WHERE admin_principal = %s "
                "AND idempotency_key = %s".format(table_name),
                ("ADMIN:{}".format(self.admin.pk), key.encode("ascii")),
            )

    def verify_registry_schema(self):
        registry_model = self.apps_0009.get_model(
            "products",
            "InventoryIdempotencyRecord",
        )
        with connection.schema_editor() as schema_editor:
            self.migration.verify_existing_registry_table(
                registry_model,
                schema_editor,
            )

    def test_create_model_operation_reuses_a_valid_table_after_partial_failure(self):
        create_model_operation = next(
            operation
            for operation in self.migration.Migration.operations
            if isinstance(
                operation,
                self.migration.CreateModelIfNotExists,
            )
        )

        with connection.schema_editor() as schema_editor:
            create_model_operation.database_forwards(
                "products",
                schema_editor,
                self.state_0008,
                self.state_0009,
            )

        self.assertIn(
            "products_inventoryidempotencyrecord",
            connection.introspection.table_names(),
        )

    def test_existing_table_reuse_rejects_missing_result_unique_index(self):
        introspection = connection.introspection
        with connection.cursor() as cursor:
            constraints = introspection.get_constraints(
                cursor,
                InventoryIdempotencyRecord._meta.db_table,
            )
        missing_index = next(
            name
            for name, details in constraints.items()
            if details.get("unique")
            and details.get("columns") == ["inventory_transaction_id"]
        )
        constraints.pop(missing_index)

        with patch.object(
            introspection,
            "get_constraints",
            return_value=constraints,
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "indexes or unique constraints differ",
            ):
                self.verify_registry_schema()

    def test_existing_table_reuse_rejects_missing_foreign_key(self):
        introspection = connection.introspection
        with connection.cursor() as cursor:
            constraints = introspection.get_constraints(
                cursor,
                InventoryIdempotencyRecord._meta.db_table,
            )
        missing_foreign_key = next(
            name
            for name, details in constraints.items()
            if details.get("foreign_key")
            and details.get("columns") == ["product_id"]
        )
        constraints[missing_foreign_key]["foreign_key"] = None

        with patch.object(
            introspection,
            "get_constraints",
            return_value=constraints,
        ):
            with self.assertRaisesRegex(RuntimeError, "foreign keys"):
                self.verify_registry_schema()

    def test_existing_table_reuse_rejects_incorrect_column_definition(self):
        introspection = connection.introspection
        with connection.cursor() as cursor:
            description = list(
                introspection.get_table_description(
                    cursor,
                    InventoryIdempotencyRecord._meta.db_table,
                )
            )
        description = [
            column._replace(internal_size=column.internal_size - 1)
            if column.name == "admin_principal"
            else column
            for column in description
        ]

        with patch.object(
            introspection,
            "get_table_description",
            return_value=description,
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "admin_principal has incorrect length",
            ):
                self.verify_registry_schema()

    def test_existing_table_reuse_rejects_missing_check_constraint(self):
        if not connection.features.supports_table_check_constraints:
            self.skipTest(
                "The configured database does not support check constraints."
            )
        introspection = connection.introspection
        with connection.cursor() as cursor:
            constraints = introspection.get_constraints(
                cursor,
                InventoryIdempotencyRecord._meta.db_table,
            )
        constraints.pop("inv_idem_registry_fields_complete")

        with patch.object(
            introspection,
            "get_constraints",
            return_value=constraints,
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "check constraint inv_idem_registry_fields_complete is missing",
            ):
                self.verify_registry_schema()

    def test_backfills_adjustments_count_pairs_zero_counts_and_legacy_rows(self):
        adjustment = adjust_stock_for_admin(
            product_id=self.product.pk,
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Backfill stock in",
            actor=self.admin,
            idempotency_token="backfill-stock-in",
            quantity=2,
        )
        counted = count_stock_for_admin(
            product_id=self.product.pk,
            actual_stock=15,
            reason="Backfill physical count",
            actor=self.admin,
            idempotency_token="backfill-count",
        )
        zero_count = count_stock_for_admin(
            product_id=self.product.pk,
            actual_stock=15,
            reason="Backfill zero count",
            actor=self.admin,
            idempotency_token="backfill-zero-count",
        )
        original_transaction_count = InventoryTransaction.objects.count()
        original_audit_count = StockCountAudit.objects.count()
        self.clear_registry()

        self.migration.validate_existing_inventory_idempotency(
            self.apps_0008,
            self.schema_editor,
        )
        self.migration.backfill_inventory_idempotency(
            self.apps_0009,
            self.schema_editor,
        )

        records = {
            bytes(record.idempotency_key): record
            for record in InventoryIdempotencyRecord.objects.all()
        }
        adjustment_record = records[b"backfill-stock-in"]
        count_record = records[b"backfill-count"]
        zero_count_record = records[b"backfill-zero-count"]
        count_created_at = min(
            counted.audit.created_at,
            counted.inventory_transaction.created_at,
        )
        count_completed_at = max(
            counted.audit.created_at,
            counted.inventory_transaction.created_at,
        )
        self.assertEqual(len(records), 3)
        self.assertEqual(
            adjustment_record.operation_type,
            InventoryIdempotencyOperation.STOCK_IN,
        )
        self.assertEqual(
            adjustment_record.inventory_transaction_id,
            adjustment.pk,
        )
        self.assertEqual(adjustment_record.created_at, adjustment.created_at)
        self.assertEqual(adjustment_record.completed_at, adjustment.created_at)
        self.assertIsNone(adjustment_record.stock_count_audit_id)
        self.assertEqual(
            count_record.operation_type,
            InventoryIdempotencyOperation.PHYSICAL_COUNT,
        )
        self.assertEqual(
            count_record.inventory_transaction_id,
            counted.inventory_transaction.pk,
        )
        self.assertEqual(
            count_record.stock_count_audit_id,
            counted.audit.pk,
        )
        self.assertEqual(count_record.created_at, count_created_at)
        self.assertEqual(count_record.completed_at, count_completed_at)
        self.assertIsNone(zero_count_record.inventory_transaction_id)
        self.assertEqual(
            zero_count_record.stock_count_audit_id,
            zero_count.audit.pk,
        )
        self.assertEqual(zero_count_record.created_at, zero_count.audit.created_at)
        self.assertEqual(
            zero_count_record.completed_at,
            zero_count.audit.created_at,
        )

        self.delete_registry_key("backfill-stock-in")
        self.migration.backfill_inventory_idempotency(
            self.apps_0009,
            self.schema_editor,
        )
        self.assertEqual(InventoryIdempotencyRecord.objects.count(), 3)
        repaired_adjustment = InventoryIdempotencyRecord.objects.get(
            admin_principal="ADMIN:{}".format(self.admin.pk),
            idempotency_key=b"backfill-stock-in",
        )
        self.assertEqual(repaired_adjustment.created_at, adjustment.created_at)
        self.assertEqual(repaired_adjustment.completed_at, adjustment.created_at)
        self.assertEqual(
            InventoryTransaction.objects.count(),
            original_transaction_count,
        )
        self.assertEqual(
            StockCountAudit.objects.count(),
            original_audit_count,
        )
        self.assertTrue(
            InventoryTransaction.objects.filter(
                source=InventorySource.PRODUCT_CREATE,
                principal_key__isnull=True,
                idempotency_key__isnull=True,
            ).exists()
        )
        self.assertEqual(
            InventoryTransaction.objects.filter(
                source=InventorySource.PRODUCT_CREATE,
            ).count(),
            1,
        )

    def test_ambiguous_zero_count_collision_aborts_without_history_changes(self):
        adjustment = adjust_stock_for_admin(
            product_id=self.product.pk,
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Existing adjustment",
            actor=self.admin,
            idempotency_token="migration-cross-workflow-key",
            quantity=2,
        )
        self.product.refresh_from_db()
        self.clear_registry()

        historical_audit_model = self.apps_0008.get_model(
            "products",
            "StockCountAudit",
        )
        reason = "Conflicting zero count"
        payload = {
            "product_id": self.product.pk,
            "transaction_type": InventoryTransactionType.ADMIN_ADJUSTMENT.value,
            "reason": reason,
            "actual_stock": self.product.stock_quantity,
        }
        version, fingerprint = fingerprint_new_request(payload=payload)
        with transaction.atomic(using=self.alias):
            historical_audit_model.objects.using(self.alias).create(
                product_id=self.product.pk,
                actual_stock=self.product.stock_quantity,
                previous_stock=self.product.stock_quantity,
                difference=0,
                actor_id=self.admin.pk,
                reason=reason,
                verify_stock_units=False,
                measurement_type=None,
                base_unit=None,
                price_per_base_unit=None,
                minimum_quantity=None,
                quantity_step=None,
                package_size_quantity=None,
                package_size_unit=None,
                currency=None,
                principal_key="ADMIN:{}".format(self.admin.pk),
                idempotency_key=b"migration-cross-workflow-key",
                fingerprint_version=version,
                request_fingerprint=fingerprint,
            )

        transaction_snapshot = list(
            InventoryTransaction.objects.order_by("pk").values_list(
                "pk",
                "product_id",
                "new_stock",
                "reason",
            )
        )
        audit_snapshot = list(
            StockCountAudit.objects.order_by("pk").values_list(
                "pk",
                "product_id",
                "actual_stock",
                "difference",
            )
        )

        with self.assertRaisesRegex(
            RuntimeError,
            "zero-difference count conflicts",
        ):
            self.migration.validate_existing_inventory_idempotency(
                self.apps_0008,
                self.schema_editor,
            )

        self.assertFalse(InventoryIdempotencyRecord.objects.exists())
        self.assertEqual(
            list(
                InventoryTransaction.objects.order_by("pk").values_list(
                    "pk",
                    "product_id",
                    "new_stock",
                    "reason",
                )
            ),
            transaction_snapshot,
        )
        self.assertEqual(
            list(
                StockCountAudit.objects.order_by("pk").values_list(
                    "pk",
                    "product_id",
                    "actual_stock",
                    "difference",
                )
            ),
            audit_snapshot,
        )
        self.assertEqual(adjustment.new_stock, self.product.stock_quantity)

    def test_backfill_aborts_on_conflicting_registry_row(self):
        adjustment = adjust_stock_for_admin(
            product_id=self.product.pk,
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Recovery validation",
            actor=self.admin,
            idempotency_token="recovery-validation-key",
            quantity=2,
        )
        self.clear_registry()
        self.migration.backfill_inventory_idempotency(
            self.apps_0009,
            self.schema_editor,
        )

        table_name = connection.ops.quote_name(
            InventoryIdempotencyRecord._meta.db_table
        )
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE {} SET request_fingerprint = %s "
                "WHERE admin_principal = %s AND idempotency_key = %s".format(
                    table_name
                ),
                (
                    "f" * 64,
                    "ADMIN:{}".format(self.admin.pk),
                    b"recovery-validation-key",
                ),
            )

        with self.assertRaisesRegex(
            RuntimeError,
            "existing registry row conflicts with source history",
        ):
            self.migration.backfill_inventory_idempotency(
                self.apps_0009,
                self.schema_editor,
            )

        self.assertEqual(
            InventoryTransaction.objects.get(pk=adjustment.pk).new_stock,
            adjustment.new_stock,
        )
        self.assertEqual(
            StockCountAudit.objects.filter(product=self.product).count(),
            0,
        )

    def test_mismatched_nonzero_count_pair_aborts_without_history_changes(self):
        adjustment = adjust_stock_for_admin(
            product_id=self.product.pk,
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Existing adjustment",
            actor=self.admin,
            idempotency_token="migration-mismatched-count-key",
            quantity=2,
        )
        self.product.refresh_from_db()
        self.clear_registry()

        historical_audit_model = self.apps_0008.get_model(
            "products",
            "StockCountAudit",
        )
        reason = "Mismatched physical count"
        actual_stock = self.product.stock_quantity + 1
        payload = {
            "product_id": self.product.pk,
            "transaction_type": InventoryTransactionType.ADMIN_ADJUSTMENT.value,
            "reason": reason,
            "actual_stock": actual_stock,
        }
        version, fingerprint = fingerprint_new_request(payload=payload)
        with transaction.atomic(using=self.alias):
            historical_audit_model.objects.using(self.alias).create(
                product_id=self.product.pk,
                actual_stock=actual_stock,
                previous_stock=self.product.stock_quantity,
                difference=1,
                actor_id=self.admin.pk,
                reason=reason,
                verify_stock_units=False,
                measurement_type=None,
                base_unit=None,
                price_per_base_unit=None,
                minimum_quantity=None,
                quantity_step=None,
                package_size_quantity=None,
                package_size_unit=None,
                currency=None,
                principal_key="ADMIN:{}".format(self.admin.pk),
                idempotency_key=b"migration-mismatched-count-key",
                fingerprint_version=version,
                request_fingerprint=fingerprint,
            )

        transaction_snapshot = list(
            InventoryTransaction.objects.order_by("pk").values_list(
                "pk",
                "product_id",
                "new_stock",
                "reason",
            )
        )
        audit_snapshot = list(
            StockCountAudit.objects.order_by("pk").values_list(
                "pk",
                "product_id",
                "actual_stock",
                "difference",
            )
        )

        with self.assertRaisesRegex(
            RuntimeError,
            "physical count does not have one matching ledger movement",
        ):
            self.migration.validate_existing_inventory_idempotency(
                self.apps_0008,
                self.schema_editor,
            )

        self.assertFalse(InventoryIdempotencyRecord.objects.exists())
        self.assertEqual(
            list(
                InventoryTransaction.objects.order_by("pk").values_list(
                    "pk",
                    "product_id",
                    "new_stock",
                    "reason",
                )
            ),
            transaction_snapshot,
        )
        self.assertEqual(
            list(
                StockCountAudit.objects.order_by("pk").values_list(
                    "pk",
                    "product_id",
                    "actual_stock",
                    "difference",
                )
            ),
            audit_snapshot,
        )
        self.assertEqual(adjustment.new_stock, self.product.stock_quantity)


class InventoryIdempotencyRecordModelTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.admin = user_model.objects.create_user(
            email="registry-model-admin@example.com",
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
            name="Registry Model Category",
            slug="registry-model-category",
        )
        self.product = create_product(
            validated_data={
                "name": "Registry Model Product",
                "slug": "registry-model-product",
                "sku": "REGISTRY-MODEL-001",
                "category": category,
                "price": Decimal("8.50"),
                "initial_stock": 10,
            },
            actor=self.admin,
        )

    def test_database_constraint_rejects_duplicate_admin_keys(self):
        adjust_stock_for_admin(
            product_id=self.product.pk,
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Unique registry key",
            actor=self.admin,
            idempotency_token="registry-unique-key",
            quantity=1,
        )
        record = InventoryIdempotencyRecord.objects.get(
            admin_principal="ADMIN:{}".format(self.admin.pk),
            idempotency_key=b"registry-unique-key",
        )
        model = InventoryIdempotencyRecord
        fields = (
            "admin_principal",
            "idempotency_key",
            "operation_type",
            "fingerprint_version",
            "request_fingerprint",
            "product",
            "actor",
            "inventory_transaction",
            "stock_count_audit",
            "status",
            "created_at",
            "completed_at",
        )
        columns = ", ".join(
            connection.ops.quote_name(model._meta.get_field(field).column)
            for field in fields
        )
        placeholders = ", ".join(["%s"] * len(fields))
        values = (
            record.admin_principal,
            record.idempotency_key,
            record.operation_type,
            record.fingerprint_version,
            record.request_fingerprint,
            record.product_id,
            record.actor_id,
            None,
            None,
            InventoryIdempotencyRecordStatus.RESERVED,
            record.created_at,
            None,
        )
        table = connection.ops.quote_name(model._meta.db_table)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "INSERT INTO {} ({}) VALUES ({})".format(
                            table,
                            columns,
                            placeholders,
                        ),
                        values,
                    )


class GlobalInventoryIdempotencyServiceTests(TestCase):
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

    def count_stock(
        self,
        *,
        actual_stock,
        reason,
        idempotency_token,
        verify_stock_units=False,
    ):
        return count_stock_for_admin(
            product_id=self.product.pk,
            actual_stock=actual_stock,
            reason=reason,
            actor=self.admin,
            idempotency_token=idempotency_token,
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

    def test_insufficient_stock_leaves_product_and_history_unchanged(self):
        with self.assertRaises(ValidationError):
            self.adjust_stock(
                transaction_type=InventoryTransactionType.STOCK_OUT,
                reason="Oversized stock out",
                idempotency_token="stock-out-too-many",
                quantity=11,
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(
            InventoryTransaction.objects.filter(product=self.product).count(),
            1,
        )
        self.assertFalse(
            InventoryTransaction.objects.filter(
                product=self.product,
                source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
            ).exists()
        )
        self.assertFalse(
            InventoryIdempotencyRecord.objects.filter(
                admin_principal="ADMIN:{}".format(self.admin.pk),
                idempotency_key=b"stock-out-too-many",
            ).exists()
        )

    def test_inventory_transaction_failure_rolls_back_admin_stock_change(self):
        def fail_admin_inventory_transaction(sender, instance, created, **kwargs):
            if (
                created
                and instance.source == InventorySource.ADMIN_STOCK_ADJUSTMENT
            ):
                raise RuntimeError("Simulated admin ledger failure.")

        post_save.connect(
            fail_admin_inventory_transaction,
            sender=InventoryTransaction,
            weak=False,
            dispatch_uid="products.tests.fail_admin_inventory_transaction",
        )
        try:
            with self.assertRaisesRegex(
                RuntimeError,
                "Simulated admin ledger failure",
            ):
                self.adjust_stock(
                    transaction_type=InventoryTransactionType.STOCK_IN,
                    reason="Ledger failure rollback",
                    idempotency_token="admin-ledger-failure",
                    quantity=4,
                )
        finally:
            post_save.disconnect(
                sender=InventoryTransaction,
                dispatch_uid="products.tests.fail_admin_inventory_transaction",
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(
            InventoryTransaction.objects.filter(product=self.product).count(),
            1,
        )
        self.assertFalse(
            InventoryTransaction.objects.filter(
                product=self.product,
                source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
            ).exists()
        )
        self.assertFalse(
            InventoryIdempotencyRecord.objects.filter(
                admin_principal="ADMIN:{}".format(self.admin.pk),
                idempotency_key=b"admin-ledger-failure",
            ).exists()
        )
        retry = self.adjust_stock(
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Ledger failure rollback",
            idempotency_token="admin-ledger-failure",
            quantity=4,
        )
        self.assertEqual(retry.new_stock, 14)
        self.assertTrue(
            InventoryIdempotencyRecord.objects.filter(
                admin_principal="ADMIN:{}".format(self.admin.pk),
                idempotency_key=b"admin-ledger-failure",
                status=InventoryIdempotencyRecordStatus.COMPLETE,
            ).exists()
        )

    def test_admin_adjustment_rejects_unchanged_actual_stock(self):
        with self.assertRaises(ValidationError):
            self.adjust_stock(
                transaction_type=InventoryTransactionType.ADMIN_ADJUSTMENT,
                reason="Unchanged count",
                idempotency_token="adjust-stock-same",
                actual_stock=10,
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(
            InventoryTransaction.objects.filter(product=self.product).count(),
            1,
        )
        self.assertFalse(
            InventoryIdempotencyRecord.objects.filter(
                admin_principal="ADMIN:{}".format(self.admin.pk),
                idempotency_key=b"adjust-stock-same",
            ).exists()
        )

    def test_invalid_configuration_prevents_count_and_verification(self):
        with self.assertRaises(ValidationError):
            self.count_stock(
                actual_stock=14,
                reason="Count with missing units",
                idempotency_token="stock-count-invalid-config",
                verify_stock_units=True,
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertFalse(self.product.stock_unit_verified)
        self.assertFalse(
            StockCountAudit.objects.filter(product=self.product).exists()
        )
        self.assertEqual(
            InventoryTransaction.objects.filter(product=self.product).count(),
            1,
        )
        self.assertFalse(
            InventoryIdempotencyRecord.objects.filter(
                admin_principal="ADMIN:{}".format(self.admin.pk),
                idempotency_key=b"stock-count-invalid-config",
            ).exists()
        )

    def test_idempotent_retry_returns_original_audit_and_transaction(self):
        first_result = self.count_stock(
            actual_stock=14,
            reason="Idempotent physical count",
            idempotency_token="stock-count-retry",
        )

        retry_result = self.count_stock(
            actual_stock=14,
            reason="Idempotent physical count",
            idempotency_token="stock-count-retry",
        )

        self.assertEqual(retry_result.audit.pk, first_result.audit.pk)
        self.assertEqual(
            retry_result.inventory_transaction.pk,
            first_result.inventory_transaction.pk,
        )
        self.assertEqual(
            StockCountAudit.objects.filter(product=self.product).count(),
            1,
        )
        self.assertEqual(
            InventoryTransaction.objects.filter(product=self.product).count(),
            2,
        )

    def test_changed_payload_with_same_key_conflicts(self):
        original_result = self.count_stock(
            actual_stock=14,
            reason="Original physical count",
            idempotency_token="stock-count-conflict",
        )

        with self.assertRaises(IdempotencyConflict):
            self.count_stock(
                actual_stock=15,
                reason="Changed physical count",
                idempotency_token="stock-count-conflict",
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 14)
        self.assertEqual(
            StockCountAudit.objects.filter(product=self.product).count(),
            1,
        )
        self.assertEqual(
            InventoryTransaction.objects.filter(product=self.product).count(),
            2,
        )
        self.assertEqual(original_result.audit.difference, 4)

    def test_ledger_failure_rolls_back_stock_and_count_audit(self):
        def fail_admin_inventory_transaction(sender, instance, created, **kwargs):
            if (
                created
                and instance.source == InventorySource.ADMIN_STOCK_ADJUSTMENT
            ):
                raise RuntimeError("Simulated stock-count ledger failure.")

        post_save.connect(
            fail_admin_inventory_transaction,
            sender=InventoryTransaction,
            weak=False,
            dispatch_uid="products.tests.fail_stock_count_ledger",
        )
        try:
            with self.assertRaisesRegex(
                RuntimeError,
                "Simulated stock-count ledger failure",
            ):
                self.count_stock(
                    actual_stock=14,
                    reason="Count rollback",
                    idempotency_token="stock-count-rollback",
                )
        finally:
            post_save.disconnect(
                sender=InventoryTransaction,
                dispatch_uid="products.tests.fail_stock_count_ledger",
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertFalse(
            StockCountAudit.objects.filter(product=self.product).exists()
        )
        self.assertEqual(
            InventoryTransaction.objects.filter(product=self.product).count(),
            1,
        )
        self.assertFalse(
            InventoryIdempotencyRecord.objects.filter(
                admin_principal="ADMIN:{}".format(self.admin.pk),
                idempotency_key=b"stock-count-rollback",
            ).exists()
        )
        retry = self.count_stock(
            actual_stock=14,
            reason="Count rollback",
            idempotency_token="stock-count-rollback",
        )
        self.assertEqual(retry.audit.actual_stock, 14)
        self.assertEqual(retry.audit.difference, 4)

    def test_same_idempotency_key_and_payload_returns_original_transaction(self):
        request = {
            "transaction_type": InventoryTransactionType.STOCK_IN,
            "reason": "Idempotent restock",
            "idempotency_token": "same-request-001",
            "quantity": 3,
        }

        original = self.adjust_stock(**request)
        retry = self.adjust_stock(**request)

        self.product.refresh_from_db()
        self.assertEqual(retry.pk, original.pk)
        self.assertEqual(self.product.stock_quantity, 13)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                product=self.product,
                source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
            ).count(),
            1,
        )
        self.assert_admin_transaction(
            retry,
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Idempotent restock",
            idempotency_token="same-request-001",
            previous_stock=10,
            quantity=3,
            new_stock=13,
        )

    def test_adjustment_key_conflicts_with_physical_count(self):
        self.adjust_stock(
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Shared namespace",
            idempotency_token="adjustment-then-count",
            quantity=2,
        )

        with self.assertRaises(IdempotencyConflict):
            self.count_stock(
                actual_stock=12,
                reason="Shared namespace",
                idempotency_token="adjustment-then-count",
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 12)
        self.assertFalse(
            StockCountAudit.objects.filter(product=self.product).exists()
        )
        self.assertEqual(
            InventoryIdempotencyRecord.objects.filter(
                admin_principal="ADMIN:{}".format(self.admin.pk),
                idempotency_key=b"adjustment-then-count",
            ).count(),
            1,
        )

    def test_physical_count_key_conflicts_with_adjustment(self):
        counted = self.count_stock(
            actual_stock=14,
            reason="Shared namespace",
            idempotency_token="count-then-adjustment",
        )

        with self.assertRaises(IdempotencyConflict):
            self.adjust_stock(
                transaction_type=InventoryTransactionType.STOCK_IN,
                reason="Shared namespace",
                idempotency_token="count-then-adjustment",
                quantity=1,
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 14)
        self.assertEqual(
            StockCountAudit.objects.filter(product=self.product).count(),
            1,
        )
        self.assertEqual(
            InventoryIdempotencyRecord.objects.filter(
                admin_principal="ADMIN:{}".format(self.admin.pk),
                idempotency_key=b"count-then-adjustment",
            ).count(),
            1,
        )
        self.assertEqual(
            InventoryIdempotencyRecord.objects.get(
                admin_principal="ADMIN:{}".format(self.admin.pk),
                idempotency_key=b"count-then-adjustment",
            ).inventory_transaction_id,
            counted.inventory_transaction.pk,
        )

    def test_zero_difference_count_replays_and_reserves_key(self):
        first_result = self.count_stock(
            actual_stock=10,
            reason="Zero-difference count",
            idempotency_token="zero-count-reservation",
        )
        retry_result = self.count_stock(
            actual_stock=10,
            reason="Zero-difference count",
            idempotency_token="zero-count-reservation",
        )

        self.assertEqual(retry_result.audit.pk, first_result.audit.pk)
        self.assertIsNone(retry_result.inventory_transaction)
        with self.assertRaises(IdempotencyConflict):
            self.adjust_stock(
                transaction_type=InventoryTransactionType.STOCK_IN,
                reason="Zero-difference count",
                idempotency_token="zero-count-reservation",
                quantity=1,
            )
        record = InventoryIdempotencyRecord.objects.get(
            admin_principal="ADMIN:{}".format(self.admin.pk),
            idempotency_key=b"zero-count-reservation",
        )
        self.assertEqual(
            record.operation_type,
            InventoryIdempotencyOperation.PHYSICAL_COUNT,
        )
        self.assertEqual(record.stock_count_audit_id, first_result.audit.pk)
        self.assertIsNone(record.inventory_transaction_id)
        self.assertEqual(
            StockCountAudit.objects.filter(product=self.product).count(),
            1,
        )

    def test_different_admins_can_reuse_the_same_key(self):
        other_admin = get_user_model().objects.create_user(
            email="second-registry-admin@example.com",
            password="test-password",
        )
        other_admin.is_staff = True
        other_admin.save(update_fields=("is_staff",))
        permission = Permission.objects.get(
            content_type__app_label="products",
            codename="adjust_product_stock",
        )
        other_admin.user_permissions.add(permission)

        first = self.adjust_stock(
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Different principals",
            idempotency_token="shared-token",
            quantity=1,
        )
        second = adjust_stock_for_admin(
            product_id=self.product.pk,
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Different principals",
            actor=other_admin,
            idempotency_token="shared-token",
            quantity=2,
        )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 13)
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(
            InventoryIdempotencyRecord.objects.filter(
                idempotency_key=b"shared-token",
            ).count(),
            2,
        )

    def test_unsupported_stored_fingerprint_version_conflicts(self):
        existing_transaction = SimpleNamespace(
            fingerprint_version=3,
            request_fingerprint="unsupported-version-fingerprint",
        )
        fingerprint_payload = {
            "product_id": self.product.pk,
            "transaction_type": InventoryTransactionType.STOCK_IN.value,
            "reason": "Unsupported stored version",
            "quantity": 3,
        }

        with self.assertRaises(IdempotencyConflict) as raised:
            _return_existing_admin_transaction(
                existing_transaction=existing_transaction,
                fingerprint_payload=fingerprint_payload,
            )

        self.assertIsInstance(
            raised.exception.__cause__,
            UnsupportedFingerprintVersionError,
        )

    def test_same_idempotency_key_with_different_payload_conflicts(self):
        original = self.adjust_stock(
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="First payload",
            idempotency_token="conflicting-request",
            quantity=3,
        )

        with self.assertRaises(IdempotencyConflict):
            self.adjust_stock(
                transaction_type=InventoryTransactionType.STOCK_IN,
                reason="First payload",
                idempotency_token="conflicting-request",
                quantity=4,
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 13)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                product=self.product,
                source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
            ).count(),
            1,
        )
        original.refresh_from_db()
        self.assertEqual(original.quantity, 3)

    def test_same_idempotency_key_for_different_product_conflicts(self):
        other_product = create_product(
            validated_data={
                "name": "Other Stock Test Product",
                "slug": "other-stock-test-product",
                "sku": "OTHER-STOCK-TEST-001",
                "category": self.category,
                "price": Decimal("8.50"),
                "initial_stock": 10,
            },
            actor=self.admin,
        )
        original = self.adjust_stock(
            transaction_type=InventoryTransactionType.STOCK_IN,
            reason="Restock same key",
            idempotency_token="cross-product-key",
            quantity=3,
        )

        with self.assertRaises(IdempotencyConflict):
            adjust_stock_for_admin(
                product_id=other_product.pk,
                actor=self.admin,
                transaction_type=InventoryTransactionType.STOCK_IN,
                reason="Restock same key",
                idempotency_token="cross-product-key",
                quantity=3,
            )

        self.product.refresh_from_db()
        other_product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 13)
        self.assertEqual(other_product.stock_quantity, 10)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                principal_key=f"ADMIN:{self.admin.pk}",
                idempotency_key=b"cross-product-key",
            ).count(),
            1,
        )
        original.refresh_from_db()
        self.assertEqual(original.product_id, self.product.pk)


class GlobalInventoryIdempotencyConcurrencyTests(TransactionTestCase):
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
        self.other_product = create_product(
            validated_data={
                "name": "Other Concurrency Test Product",
                "slug": "other-concurrency-test-product",
                "sku": "OTHER-CONCURRENCY-TEST-001",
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

    @staticmethod
    def _run_cross_workflow_in_thread(
        barrier,
        admin_id,
        product_id,
        workflow,
        request,
    ):
        close_old_connections()
        try:
            actor = get_user_model().objects.get(pk=admin_id)
            with connection.cursor() as cursor:
                cursor.execute("SELECT CONNECTION_ID()")
                mysql_connection_id = cursor.fetchone()[0]

            barrier.wait(timeout=30)
            try:
                if workflow == "physical_count":
                    result = count_stock_for_admin(
                        product_id=product_id,
                        actor=actor,
                        **request,
                    )
                    return {
                        "status": "success",
                        "audit_id": result.audit.pk,
                        "transaction_id": (
                            result.inventory_transaction.pk
                            if result.inventory_transaction is not None
                            else None
                        ),
                        "mysql_connection_id": mysql_connection_id,
                    }

                result = adjust_stock_for_admin(
                    product_id=product_id,
                    actor=actor,
                    **request,
                )
                return {
                    "status": "success",
                    "transaction_id": result.pk,
                    "mysql_connection_id": mysql_connection_id,
                }
            except IdempotencyConflict:
                return {
                    "status": "conflict",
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
                    request.get("_product_id", self.product.pk),
                    {
                        key: value
                        for key, value in request.items()
                        if key != "_product_id"
                    },
                )
                for request in requests
            ]
            return [future.result(timeout=60) for future in futures]

    def _run_concurrent_cross_workflows(self, requests):
        barrier = Barrier(len(requests))
        with ThreadPoolExecutor(max_workers=len(requests)) as executor:
            futures = [
                executor.submit(
                    self._run_cross_workflow_in_thread,
                    barrier,
                    self.admin.pk,
                    request["product_id"],
                    request["workflow"],
                    request["request"],
                )
                for request in requests
            ]
            return [future.result(timeout=60) for future in futures]

    def _assert_separate_mysql_connections(self, results):
        connection_ids = {
            result["mysql_connection_id"] for result in results
        }
        self.assertEqual(len(connection_ids), len(results))

    def test_same_key_same_payload_creates_one_adjustment(self):
        request = {
            "transaction_type": InventoryTransactionType.STOCK_IN,
            "reason": "Concurrent same request",
            "idempotency_token": "concurrent-same-key",
            "quantity": 4,
        }

        results = self._run_concurrent_adjustments([request, request.copy()])

        self._assert_separate_mysql_connections(results)
        self.assertEqual([result["status"] for result in results], ["success"] * 2)
        self.assertEqual(
            results[0]["transaction_id"],
            results[1]["transaction_id"],
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 14)
        adjustments = InventoryTransaction.objects.filter(
            product=self.product,
            source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
        )
        self.assertEqual(adjustments.count(), 1)
        self.assertEqual(adjustments.get().quantity, 4)

    def test_same_key_different_payload_has_one_success_and_one_conflict(self):
        requests = [
            {
                "transaction_type": InventoryTransactionType.STOCK_IN,
                "reason": "Concurrent conflicting request",
                "idempotency_token": "concurrent-conflict-key",
                "quantity": quantity,
            }
            for quantity in (3, 5)
        ]

        results = self._run_concurrent_adjustments(requests)

        self._assert_separate_mysql_connections(results)
        self.assertCountEqual(
            [result["status"] for result in results],
            ["success", "conflict"],
        )
        self.product.refresh_from_db()
        adjustment = InventoryTransaction.objects.get(
            product=self.product,
            source=InventorySource.ADMIN_STOCK_ADJUSTMENT,
        )
        self.assertEqual(
            self.product.stock_quantity,
            10 + adjustment.quantity,
        )
        self.assertIn(adjustment.quantity, (3, 5))
        self.assertEqual(
            InventoryTransaction.objects.filter(product=self.product).count(),
            2,
        )

    def test_same_key_across_products_has_one_success_and_one_conflict(self):
        requests = [
            {
                "_product_id": product_id,
                "transaction_type": InventoryTransactionType.STOCK_IN,
                "reason": "Concurrent cross-product request",
                "idempotency_token": "concurrent-cross-product-key",
                "quantity": 4,
            }
            for product_id in (self.product.pk, self.other_product.pk)
        ]

        results = self._run_concurrent_adjustments(requests)

        self._assert_separate_mysql_connections(results)
        self.assertCountEqual(
            [result["status"] for result in results],
            ["success", "conflict"],
        )
        self.product.refresh_from_db()
        self.other_product.refresh_from_db()
        self.assertEqual(
            sorted(
                (self.product.stock_quantity, self.other_product.stock_quantity)
            ),
            [10, 14],
        )
        self.assertEqual(
            InventoryTransaction.objects.filter(
                principal_key=f"ADMIN:{self.admin.pk}",
                idempotency_key=b"concurrent-cross-product-key",
            ).count(),
            1,
        )

    def test_concurrent_adjustment_and_zero_count_share_one_key(self):
        results = self._run_concurrent_cross_workflows(
            [
                {
                    "workflow": "adjustment",
                    "product_id": self.product.pk,
                    "request": {
                        "transaction_type": InventoryTransactionType.STOCK_IN,
                        "reason": "Cross-workflow race",
                        "idempotency_token": "cross-workflow-race",
                        "quantity": 4,
                    },
                },
                {
                    "workflow": "physical_count",
                    "product_id": self.other_product.pk,
                    "request": {
                        "actual_stock": 10,
                        "reason": "Cross-workflow race",
                        "idempotency_token": "cross-workflow-race",
                    },
                },
            ]
        )

        self._assert_separate_mysql_connections(results)
        self.assertCountEqual(
            [result["status"] for result in results],
            ["success", "conflict"],
        )
        record = InventoryIdempotencyRecord.objects.get(
            admin_principal="ADMIN:{}".format(self.admin.pk),
            idempotency_key=b"cross-workflow-race",
        )
        self.product.refresh_from_db()
        self.other_product.refresh_from_db()
        if record.operation_type == InventoryIdempotencyOperation.PHYSICAL_COUNT:
            self.assertEqual(self.product.stock_quantity, 10)
            self.assertEqual(self.other_product.stock_quantity, 10)
            self.assertEqual(
                StockCountAudit.objects.filter(
                    product=self.other_product,
                ).count(),
                1,
            )
            self.assertIsNone(record.inventory_transaction_id)
            self.assertIsNotNone(record.stock_count_audit_id)
        else:
            self.assertEqual(self.product.stock_quantity, 14)
            self.assertEqual(self.other_product.stock_quantity, 10)
            self.assertFalse(
                StockCountAudit.objects.filter(
                    product=self.other_product,
                ).exists()
            )
            self.assertIsNotNone(record.inventory_transaction_id)
            self.assertIsNone(record.stock_count_audit_id)

        self.assertEqual(
            InventoryIdempotencyRecord.objects.filter(
                admin_principal="ADMIN:{}".format(self.admin.pk),
                idempotency_key=b"cross-workflow-race",
            ).count(),
            1,
        )
