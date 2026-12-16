"""Create a recoverable, shared registry for admin inventory idempotency.

Quiesce inventory writes while applying this migration. If it fails after the
registry table is created, keep writes quiesced and rerun
`python manage.py migrate products 0009_inventory_idempotency_record`. The
table-creation operation validates and reuses the existing schema, and the
backfill validates existing rows, inserts only missing records, and restores
source timestamps. If it reports a data mismatch, stop and investigate rather
than skipping it. Do not drop or edit inventory transactions or stock-count
audits during recovery. After success, verify with
`python manage.py showmigrations products` and confirm there are no incomplete
registry records before resuming inventory writes:
`SELECT COUNT(*) FROM products_inventoryidempotencyrecord WHERE status <> 'COMPLETE' OR completed_at IS NULL;`
"""

from collections import Counter
import re

from django.conf import settings
import django.core.validators
from django.db import migrations, models
from django.db.models.fields import NOT_PROVIDED
import django.db.models.lookups
import django.db.models.deletion
import products.models


def _migration_rows(apps, schema_editor):
    InventoryTransaction = apps.get_model("products", "InventoryTransaction")
    StockCountAudit = apps.get_model("products", "StockCountAudit")
    using = schema_editor.connection.alias

    transactions = InventoryTransaction.objects.using(using).filter(
        actor_type="ADMIN",
        source="ADMIN_STOCK_ADJUSTMENT",
        principal_key__isnull=False,
        idempotency_key__isnull=False,
    )
    duplicate_transaction = (
        transactions.values("principal_key", "idempotency_key")
        .annotate(duplicate_count=models.Count("pk"))
        .filter(duplicate_count__gt=1)
        .order_by("principal_key", "idempotency_key")
        .first()
    )
    if duplicate_transaction is not None:
        raise RuntimeError(
            "Cannot backfill inventory idempotency records: duplicate admin "
            "ledger keys remain."
        )

    transaction_by_key = {
        (transaction.principal_key, bytes(transaction.idempotency_key)): transaction
        for transaction in transactions.order_by("pk")
    }
    audit_rows = []
    matched_transaction_ids = set()
    seen_audit_keys = set()

    for audit in StockCountAudit.objects.using(using).order_by("pk").iterator():
        key = (audit.principal_key, bytes(audit.idempotency_key))
        if key in seen_audit_keys:
            raise RuntimeError(
                "Cannot backfill inventory idempotency records: duplicate "
                "stock-count audit keys exist."
            )
        seen_audit_keys.add(key)

        if audit.principal_key != "ADMIN:{}".format(audit.actor_id):
            raise RuntimeError(
                "Cannot backfill inventory idempotency records: a stock-count "
                "principal does not match its actor."
            )
        if audit.difference != audit.actual_stock - audit.previous_stock:
            raise RuntimeError(
                "Cannot backfill inventory idempotency records: a stock-count "
                "difference is inconsistent."
            )

        movement = transaction_by_key.get(key)
        if audit.difference == 0:
            if movement is not None:
                raise RuntimeError(
                    "Cannot backfill inventory idempotency records: a "
                    "zero-difference count conflicts with a ledger movement."
                )
        elif movement is None or not (
            movement.transaction_type == "ADMIN_ADJUSTMENT"
            and movement.actor_type == "ADMIN"
            and movement.source == "ADMIN_STOCK_ADJUSTMENT"
            and movement.order_id is None
            and movement.product_id == audit.product_id
            and movement.actor_id == audit.actor_id
            and movement.principal_key == audit.principal_key
            and bytes(movement.idempotency_key) == bytes(audit.idempotency_key)
            and movement.fingerprint_version == audit.fingerprint_version
            and movement.request_fingerprint == audit.request_fingerprint
            and movement.reason == audit.reason
            and movement.previous_stock == audit.previous_stock
            and movement.new_stock == audit.actual_stock
            and movement.quantity == abs(audit.difference)
        ):
            raise RuntimeError(
                "Cannot backfill inventory idempotency records: a physical "
                "count does not have one matching ledger movement."
            )
        else:
            matched_transaction_ids.add(movement.pk)

        audit_rows.append((audit, movement))

    transaction_rows = []
    for movement in transactions.order_by("pk").iterator():
        key = (movement.principal_key, bytes(movement.idempotency_key))
        if movement.principal_key != "ADMIN:{}".format(movement.actor_id):
            raise RuntimeError(
                "Cannot backfill inventory idempotency records: a ledger "
                "principal does not match its actor."
            )
        if movement.pk not in matched_transaction_ids:
            transaction_rows.append(movement)

    return using, transaction_rows, audit_rows


def validate_existing_inventory_idempotency(apps, schema_editor):
    _migration_rows(apps, schema_editor)


def backfill_inventory_idempotency(apps, schema_editor):
    InventoryIdempotencyRecord = apps.get_model(
        "products",
        "InventoryIdempotencyRecord",
    )
    using, transaction_rows, audit_rows = _migration_rows(apps, schema_editor)
    records = []

    for movement in transaction_rows:
        records.append(
            InventoryIdempotencyRecord(
                admin_principal=movement.principal_key,
                idempotency_key=movement.idempotency_key,
                operation_type=movement.transaction_type,
                fingerprint_version=movement.fingerprint_version,
                request_fingerprint=movement.request_fingerprint,
                product_id=movement.product_id,
                actor_id=movement.actor_id,
                inventory_transaction_id=movement.pk,
                status="COMPLETE",
                created_at=movement.created_at,
                completed_at=movement.created_at,
            )
        )

    for audit, movement in audit_rows:
        timestamps = [audit.created_at]
        if movement is not None:
            timestamps.append(movement.created_at)
        completed_at = max(timestamps)
        records.append(
            InventoryIdempotencyRecord(
                admin_principal=audit.principal_key,
                idempotency_key=audit.idempotency_key,
                operation_type="PHYSICAL_COUNT",
                fingerprint_version=audit.fingerprint_version,
                request_fingerprint=audit.request_fingerprint,
                product_id=audit.product_id,
                actor_id=audit.actor_id,
                inventory_transaction_id=(
                    movement.pk if movement is not None else None
                ),
                stock_count_audit_id=audit.pk,
                status="COMPLETE",
                created_at=min(timestamps),
                completed_at=completed_at,
            )
        )

    records_by_key = {}
    for record in records:
        key = (record.admin_principal, bytes(record.idempotency_key))
        if key in records_by_key:
            raise RuntimeError(
                "Cannot backfill inventory idempotency records: duplicate "
                "source keys remain."
            )
        records_by_key[key] = record

    existing_by_key = {}
    for existing in InventoryIdempotencyRecord.objects.using(using).iterator():
        key = (existing.admin_principal, bytes(existing.idempotency_key))
        expected = records_by_key.get(key)
        if expected is None:
            raise RuntimeError(
                "Cannot resume inventory idempotency backfill: the registry "
                "contains a key with no matching source history."
            )
        immutable_fields = (
            "operation_type",
            "fingerprint_version",
            "request_fingerprint",
            "product_id",
            "actor_id",
            "inventory_transaction_id",
            "stock_count_audit_id",
            "status",
            "completed_at",
        )
        if any(
            getattr(existing, field) != getattr(expected, field)
            for field in immutable_fields
        ):
            raise RuntimeError(
                "Cannot resume inventory idempotency backfill: an existing "
                "registry row conflicts with source history."
            )
        existing_by_key[key] = existing

    missing_records = [
        record
        for key, record in records_by_key.items()
        if key not in existing_by_key
    ]
    historical_timestamps = {
        key: (record.created_at, record.completed_at)
        for key, record in records_by_key.items()
    }
    InventoryIdempotencyRecord.objects.using(using).bulk_create(
        missing_records,
        batch_size=500,
    )

    all_records = list(records_by_key.values())
    for offset in range(0, len(all_records), 200):
        batch = all_records[offset : offset + 200]
        batch_keys = models.Q()
        for record in batch:
            batch_keys |= models.Q(
                admin_principal=record.admin_principal,
                idempotency_key=record.idempotency_key,
            )
        persisted_records = list(
            InventoryIdempotencyRecord.objects.using(using).filter(batch_keys)
        )
        persisted_by_key = {
            (record.admin_principal, bytes(record.idempotency_key)): record
            for record in persisted_records
        }
        if len(persisted_by_key) != len(batch):
            raise RuntimeError(
                "Cannot complete inventory idempotency backfill: a registry "
                "row could not be reloaded after insertion."
            )
        for key, persisted in persisted_by_key.items():
            persisted.created_at, persisted.completed_at = (
                historical_timestamps[key]
            )
        InventoryIdempotencyRecord.objects.using(using).bulk_update(
            list(persisted_by_key.values()),
            ("created_at", "completed_at"),
            batch_size=200,
        )


def _schema_mismatch(detail):
    raise RuntimeError(
        "Cannot resume inventory idempotency migration: the existing registry "
        "table does not match migration 0009 ({0}). Inspect and repair only "
        "the registry schema, then rerun the migration; do not alter inventory "
        "transactions or stock-count audits.".format(detail)
    )


def _type_parts(field, connection):
    db_type = field.db_type(connection)
    match = re.match(
        r"^\s*([a-zA-Z]+)(?:\((\d+)(?:\s*,\s*(\d+))?\))?(.*)$",
        db_type,
    )
    if match is None:
        _schema_mismatch(
            "unable to interpret expected database type for {0}".format(
                field.column
            )
        )
    base_type, first_arg, second_arg, suffix = match.groups()
    return (
        base_type.lower(),
        int(first_arg) if first_arg is not None else None,
        int(second_arg) if second_arg is not None else None,
        suffix.lower(),
    )


def _verify_column_definitions(model, connection, table_description):
    introspection = connection.introspection
    fields = {field.column: field for field in model._meta.local_fields}
    actual_columns = {column.name for column in table_description}
    expected_columns = set(fields)
    if actual_columns != expected_columns:
        _schema_mismatch(
            "column names differ (missing={0}, unexpected={1})".format(
                sorted(expected_columns - actual_columns),
                sorted(actual_columns - expected_columns),
            )
        )

    descriptions = {column.name: column for column in table_description}
    for column_name, field in fields.items():
        column = descriptions[column_name]
        expected_type, first_arg, second_arg, suffix = _type_parts(
            field,
            connection,
        )
        actual_type = getattr(column, "data_type", None)
        if actual_type is None:
            actual_type = introspection.get_field_type(
                column.type_code,
                column,
            )
        if actual_type.lower() != expected_type:
            _schema_mismatch(
                "column {0} has type {1}, expected {2}".format(
                    column_name,
                    actual_type,
                    expected_type,
                )
            )
        if bool(column.null_ok) != field.null:
            _schema_mismatch(
                "column {0} has incorrect nullability".format(column_name)
            )

        if expected_type in ("char", "varchar", "binary", "varbinary"):
            if first_arg != column.internal_size:
                _schema_mismatch(
                    "column {0} has incorrect length".format(column_name)
                )
        elif expected_type in ("datetime", "time", "timestamp"):
            if first_arg is not None and first_arg != column.scale:
                _schema_mismatch(
                    "column {0} has incorrect fractional precision".format(
                        column_name
                    )
                )
        elif second_arg is not None:
            if (
                first_arg != column.precision
                or second_arg != column.scale
            ):
                _schema_mismatch(
                    "column {0} has incorrect precision or scale".format(
                        column_name
                    )
                )

        expected_unsigned = "unsigned" in suffix
        if bool(getattr(column, "is_unsigned", False)) != expected_unsigned:
            _schema_mismatch(
                "column {0} has incorrect signedness".format(column_name)
            )
        expected_collation_match = re.search(
            r"\bcollate\s+([a-zA-Z0-9_]+)",
            suffix,
        )
        expected_collation = (
            expected_collation_match.group(1).lower()
            if expected_collation_match
            else None
        )
        actual_collation = getattr(column, "collation", None)
        if (
            actual_collation.lower() if actual_collation else None
        ) != expected_collation:
            _schema_mismatch(
                "column {0} has incorrect collation".format(column_name)
            )
        expected_auto_increment = "auto_increment" in suffix
        actual_extra = getattr(column, "extra", "").lower()
        if ("auto_increment" in actual_extra) != expected_auto_increment:
            _schema_mismatch(
                "column {0} has incorrect auto-increment definition".format(
                    column_name
                )
            )

        expected_default = (
            None if field.db_default is NOT_PROVIDED else field.db_default
        )
        actual_default = column.default
        if expected_default is None:
            defaults_match = actual_default is None
        else:
            defaults_match = (
                actual_default == expected_default
                or str(actual_default) == str(expected_default)
            )
        if not defaults_match:
            _schema_mismatch(
                "column {0} has incorrect database default".format(column_name)
            )


def _index_signature(columns, *, unique, primary_key, orders=None):
    columns = tuple(columns)
    orders = tuple(orders or ("ASC",) * len(columns))
    return columns, bool(unique), bool(primary_key), orders


def _expected_index_signatures(model):
    expected = Counter()
    primary_key = model._meta.pk
    expected[
        _index_signature(
            (primary_key.column,),
            unique=True,
            primary_key=True,
        )
    ] += 1

    for field in model._meta.local_fields:
        if field.primary_key:
            continue
        if field.unique:
            expected[
                _index_signature(
                    (field.column,),
                    unique=True,
                    primary_key=False,
                )
            ] += 1
        elif field.db_index:
            expected[
                _index_signature(
                    (field.column,),
                    unique=False,
                    primary_key=False,
                )
            ] += 1

    for constraint in model._meta.constraints:
        if isinstance(constraint, models.UniqueConstraint):
            if not constraint.fields:
                _schema_mismatch(
                    "expression-based unique constraints are unsupported"
                )
            columns = tuple(
                model._meta.get_field(name).column
                for name in constraint.fields
            )
            expected[
                _index_signature(
                    columns,
                    unique=True,
                    primary_key=False,
                )
            ] += 1

    for index in model._meta.indexes:
        if not index.fields:
            _schema_mismatch("expression-based indexes are unsupported")
        columns = tuple(
            model._meta.get_field(name.lstrip("-")).column
            for name in index.fields
        )
        orders = tuple(
            "DESC" if name.startswith("-") else "ASC"
            for name in index.fields
        )
        expected[
            _index_signature(
                columns,
                unique=index.unique,
                primary_key=False,
                orders=orders,
            )
        ] += 1
    return expected


def _verify_indexes_and_constraints(model, connection, constraints):
    expected_indexes = _expected_index_signatures(model)
    actual_indexes = Counter()
    primary_constraints = []
    for name, details in constraints.items():
        if details.get("primary_key"):
            primary_constraints.append((name, details))
        if details.get("index"):
            actual_indexes[
                _index_signature(
                    details.get("columns", ()),
                    unique=details.get("unique", False),
                    primary_key=details.get("primary_key", False),
                    orders=details.get("orders"),
                )
            ] += 1

    primary_column = model._meta.pk.column
    if (
        len(primary_constraints) != 1
        or tuple(primary_constraints[0][1].get("columns", ()))
        != (primary_column,)
    ):
        _schema_mismatch(
            "primary key is not exactly the expected column {0}".format(
                primary_column
            )
        )
    if actual_indexes != expected_indexes:
        _schema_mismatch(
            "indexes or unique constraints differ "
            "(missing={0}, unexpected={1})".format(
                list((expected_indexes - actual_indexes).elements()),
                list((actual_indexes - expected_indexes).elements()),
            )
        )

    for constraint in model._meta.constraints:
        if not isinstance(constraint, models.UniqueConstraint):
            continue
        actual = constraints.get(constraint.name)
        expected_columns = tuple(
            model._meta.get_field(name).column
            for name in constraint.fields
        )
        if (
            actual is None
            or not actual.get("unique")
            or tuple(actual.get("columns", ())) != expected_columns
        ):
            _schema_mismatch(
                "unique constraint {0} is missing or incorrect".format(
                    constraint.name
                )
            )


def _verify_foreign_keys(model, connection, constraints):
    expected_foreign_keys = Counter()
    for field in model._meta.local_fields:
        if not field.is_relation or not field.many_to_one and not field.one_to_one:
            continue
        if field.remote_field.on_delete is not django.db.models.deletion.PROTECT:
            _schema_mismatch(
                "foreign key {0} no longer uses PROTECT".format(field.column)
            )
        target = field.target_field
        expected_foreign_keys[
            (field.column, target.model._meta.db_table, target.column)
        ] += 1

    actual_foreign_keys = Counter()
    for details in constraints.values():
        foreign_key = details.get("foreign_key")
        if foreign_key:
            columns = tuple(details.get("columns", ()))
            if len(columns) != 1:
                _schema_mismatch("a foreign key has an unexpected column shape")
            actual_foreign_keys[
                (columns[0], foreign_key[0], foreign_key[1])
            ] += 1
    if actual_foreign_keys != expected_foreign_keys:
        _schema_mismatch(
            "foreign keys or referenced columns differ "
            "(missing={0}, unexpected={1})".format(
                list(
                    (expected_foreign_keys - actual_foreign_keys).elements()
                ),
                list(
                    (actual_foreign_keys - expected_foreign_keys).elements()
                ),
            )
        )

    if connection.vendor != "mysql":
        _schema_mismatch(
            "ON DELETE behavior can only be verified for MySQL by this "
            "migration"
        )

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT kcu.COLUMN_NAME, kcu.REFERENCED_TABLE_NAME, "
            "kcu.REFERENCED_COLUMN_NAME, rc.DELETE_RULE, rc.UPDATE_RULE "
            "FROM information_schema.KEY_COLUMN_USAGE AS kcu "
            "JOIN information_schema.REFERENTIAL_CONSTRAINTS AS rc "
            "ON rc.CONSTRAINT_SCHEMA = kcu.CONSTRAINT_SCHEMA "
            "AND rc.CONSTRAINT_NAME = kcu.CONSTRAINT_NAME "
            "AND rc.TABLE_NAME = kcu.TABLE_NAME "
            "WHERE kcu.CONSTRAINT_SCHEMA = DATABASE() "
            "AND kcu.TABLE_NAME = %s "
            "AND kcu.REFERENCED_TABLE_NAME IS NOT NULL",
            [model._meta.db_table],
        )
        actual_rules = Counter(
            (
                column,
                table,
                referenced_column,
                _normalize_mysql_restrict_rule(delete_rule),
                _normalize_mysql_restrict_rule(update_rule),
            )
            for (
                column,
                table,
                referenced_column,
                delete_rule,
                update_rule,
            ) in cursor.fetchall()
        )
    expected_rules = Counter(
        (column, table, referenced_column, "RESTRICT", "RESTRICT")
        for column, table, referenced_column in expected_foreign_keys
    )
    if actual_rules != expected_rules:
        _schema_mismatch(
            "MySQL foreign-key delete/update rules differ from Django's "
            "PROTECT schema"
        )


def _normalize_mysql_restrict_rule(rule):
    rule = rule.upper()
    return "RESTRICT" if rule in ("RESTRICT", "NO ACTION") else rule


def _strip_outer_parentheses(expression):
    expression = expression.strip()
    while expression.startswith("(") and expression.endswith(")"):
        depth = 0
        quote = None
        wraps_entire_expression = True
        index = 0
        while index < len(expression):
            char = expression[index]
            if quote is not None:
                if char == "\\":
                    index += 2
                    continue
                if char == quote:
                    if index + 1 < len(expression) and expression[index + 1] == quote:
                        index += 2
                        continue
                    quote = None
            elif char in ("'", '"'):
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0 and index != len(expression) - 1:
                    wraps_entire_expression = False
                    break
            index += 1
        if not wraps_entire_expression or depth != 0:
            break
        expression = expression[1:-1].strip()
    return expression


def _split_boolean_expression(expression, operator):
    parts = []
    depth = 0
    quote = None
    start = 0
    index = 0
    while index < len(expression):
        char = expression[index]
        if quote is not None:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                if index + 1 < len(expression) and expression[index + 1] == quote:
                    index += 2
                    continue
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and expression[index : index + len(operator)].lower() == operator:
            before = expression[index - 1] if index else " "
            after_index = index + len(operator)
            after = expression[after_index] if after_index < len(expression) else " "
            if not (before.isalnum() or before == "_") and not (
                after.isalnum() or after == "_"
            ):
                parts.append(expression[start:index].strip())
                start = after_index
                index = after_index
                continue
        index += 1
    if parts:
        parts.append(expression[start:].strip())
        return parts
    return None


def _canonical_check_expression(expression):
    expression = expression.replace("\\'", "'")
    expression = re.sub(r"\b_ascii(?=')", "", expression, flags=re.IGNORECASE)
    expression = re.sub(
        r"\boctet_length\b",
        "length",
        expression,
        flags=re.IGNORECASE,
    )
    expression = _strip_outer_parentheses(expression)
    for operator in ("or", "and"):
        parts = _split_boolean_expression(expression, operator)
        if parts:
            return (
                operator.upper(),
                tuple(
                    sorted(
                        _canonical_check_expression(part)
                        for part in parts
                    )
                ),
            )
    return ("ATOM", re.sub(r"\s+", "", expression.replace("`", "").lower()))


def _verify_check_constraints(
    model,
    connection,
    schema_editor,
    constraints,
):
    if not connection.features.supports_table_check_constraints:
        return

    expected_named = {
        constraint.name: constraint
        for constraint in model._meta.constraints
        if isinstance(constraint, models.CheckConstraint)
    }
    for name in expected_named:
        details = constraints.get(name)
        if details is None or not details.get("check"):
            _schema_mismatch(
                "check constraint {0} is missing".format(name)
            )

    if connection.vendor != "mysql":
        return

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT tc.CONSTRAINT_NAME, cc.CHECK_CLAUSE "
            "FROM information_schema.TABLE_CONSTRAINTS AS tc "
            "JOIN information_schema.CHECK_CONSTRAINTS AS cc "
            "ON cc.CONSTRAINT_SCHEMA = tc.CONSTRAINT_SCHEMA "
            "AND cc.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
            "WHERE tc.CONSTRAINT_SCHEMA = DATABASE() "
            "AND tc.TABLE_NAME = %s AND tc.CONSTRAINT_TYPE = 'CHECK'",
            [model._meta.db_table],
        )
        actual_clauses = dict(cursor.fetchall())

    for name, constraint in expected_named.items():
        actual_clause = actual_clauses.get(name)
        if actual_clause is None:
            _schema_mismatch(
                "check constraint {0} has no introspectable definition".format(
                    name
                )
            )
        statement = str(constraint.create_sql(model, schema_editor))
        check_match = re.search(
            r"\bCHECK\s*\((.*)\)\s*$",
            statement,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if check_match is None or (
            _canonical_check_expression(actual_clause)
            != _canonical_check_expression(check_match.group(1))
        ):
            _schema_mismatch(
                "check constraint {0} has an incorrect definition".format(
                    name
                )
            )

    expected_implicit_checks = Counter()
    for field in model._meta.local_fields:
        check = field.db_check(connection)
        if check is not None:
            expected_implicit_checks[
                _canonical_check_expression(check)
            ] += 1
    actual_implicit_checks = Counter(
        _canonical_check_expression(clause)
        for name, clause in actual_clauses.items()
        if name not in expected_named
    )
    if actual_implicit_checks != expected_implicit_checks:
        _schema_mismatch(
            "implicit field check constraints differ from the model"
        )


def verify_existing_registry_table(model, schema_editor):
    connection = schema_editor.connection
    if connection.vendor != "mysql":
        _schema_mismatch(
            "existing-table reuse requires MySQL introspection for complete "
            "column and foreign-key verification"
        )
    table_name = model._meta.db_table
    introspection = connection.introspection
    with connection.cursor() as cursor:
        table_description = introspection.get_table_description(
            cursor,
            table_name,
        )
        constraints = introspection.get_constraints(cursor, table_name)

    _verify_column_definitions(model, connection, table_description)
    _verify_indexes_and_constraints(model, connection, constraints)
    _verify_foreign_keys(model, connection, constraints)
    _verify_check_constraints(
        model,
        connection,
        schema_editor,
        constraints,
    )


class CreateModelIfNotExists(migrations.CreateModel):
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.name)
        using = schema_editor.connection.alias
        if not self.allow_migrate_model(using, model):
            return

        table_name = model._meta.db_table
        introspection = schema_editor.connection.introspection
        if table_name not in introspection.table_names():
            return super().database_forwards(
                app_label,
                schema_editor,
                from_state,
                to_state,
            )

        verify_existing_registry_table(model, schema_editor)


class Migration(migrations.Migration):

    dependencies = [
        ("products", "0008_stock_count_signed_difference"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(
            validate_existing_inventory_idempotency,
            reverse_code=migrations.RunPython.noop,
        ),
        CreateModelIfNotExists(
            name="InventoryIdempotencyRecord",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "admin_principal",
                    products.models.MySQLASCIICharField(
                        editable=False,
                        max_length=160,
                    ),
                ),
                (
                    "idempotency_key",
                    products.models.IndexedIdempotencyKeyField(
                        max_length=128,
                        editable=False,
                    ),
                ),
                (
                    "operation_type",
                    products.models.MySQLASCIICharField(
                        choices=[
                            ("STOCK_IN", "Stock in"),
                            ("STOCK_OUT", "Stock out"),
                            ("ADMIN_ADJUSTMENT", "Admin adjustment"),
                            ("PHYSICAL_COUNT", "Physical count"),
                        ],
                        editable=False,
                        max_length=20,
                    ),
                ),
                (
                    "fingerprint_version",
                    models.PositiveSmallIntegerField(
                        editable=False,
                        validators=[
                            django.core.validators.MinValueValidator(1)
                        ],
                    ),
                ),
                (
                    "request_fingerprint",
                    products.models.MySQLASCIICharFieldFixed(
                        editable=False,
                        max_length=64,
                    ),
                ),
                (
                    "status",
                    products.models.MySQLASCIICharField(
                        choices=[
                            ("RESERVED", "Reserved"),
                            ("COMPLETE", "Complete"),
                        ],
                        default="RESERVED",
                        editable=False,
                        max_length=10,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "completed_at",
                    models.DateTimeField(blank=True, editable=False, null=True),
                ),
                (
                    "actor",
                    models.ForeignKey(
                        editable=False,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="inventory_idempotency_records",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "inventory_transaction",
                    models.OneToOneField(
                        blank=True,
                        editable=False,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="idempotency_record",
                        to="products.inventorytransaction",
                    ),
                ),
                (
                    "product",
                    models.ForeignKey(
                        editable=False,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="inventory_idempotency_records",
                        to="products.product",
                    ),
                ),
                (
                    "stock_count_audit",
                    models.OneToOneField(
                        blank=True,
                        editable=False,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="idempotency_record",
                        to="products.stockcountaudit",
                    ),
                ),
            ],
            options={
                "ordering": ("-created_at", "-pk"),
                "base_manager_name": "objects",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("admin_principal", "idempotency_key"),
                        name="inv_idem_admin_principal_key_unique",
                    ),
                    models.CheckConstraint(
                        condition=(
                            models.Q(
                                ("admin_principal__gt", ""),
                                ("admin_principal__isnull", False),
                                ("fingerprint_version__gte", 1),
                                ("fingerprint_version__isnull", False),
                                ("idempotency_key__isnull", False),
                                ("request_fingerprint__gt", ""),
                                ("request_fingerprint__isnull", False),
                            )
                            & django.db.models.lookups.GreaterThan(
                                models.Func(
                                    models.F("idempotency_key"),
                                    function="OCTET_LENGTH",
                                    output_field=models.IntegerField(),
                                ),
                                0,
                            )
                        ),
                        name="inv_idem_registry_fields_complete",
                    ),
                    models.CheckConstraint(
                        condition=(
                            models.Q(
                                ("completed_at__isnull", True),
                                ("inventory_transaction__isnull", True),
                                ("status", "RESERVED"),
                                ("stock_count_audit__isnull", True),
                            )
                            | (
                                models.Q(
                                    ("completed_at__isnull", False),
                                    ("status", "COMPLETE"),
                                )
                                & (
                                    models.Q(
                                        ("operation_type", "PHYSICAL_COUNT"),
                                        ("stock_count_audit__isnull", False),
                                    )
                                    | models.Q(
                                        ("inventory_transaction__isnull", False),
                                        ("operation_type__in", (
                                            "STOCK_IN",
                                            "STOCK_OUT",
                                            "ADMIN_ADJUSTMENT",
                                        )),
                                        ("stock_count_audit__isnull", True),
                                    )
                                )
                            )
                        ),
                        name="inv_idem_registry_state_result",
                    ),
                ],
            },
        ),
        migrations.RunPython(
            backfill_inventory_idempotency,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
