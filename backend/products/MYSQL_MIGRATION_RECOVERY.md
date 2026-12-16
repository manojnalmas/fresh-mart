# MySQL Recovery Runbook: Products Migrations 0006–0008

## Purpose and safety rules

This runbook is for an authorized Django/MySQL release operator or DBA
investigating a failed or uncertain application of products migrations 0006,
0007, or 0008. It was prepared without connecting to a deployment database or
executing migrations.

The migrations are ordered and dependent:

| Migration | Direct dependencies | Schema operation |
| --- | --- | --- |
| [`0006_global_inventory_idempotency`](./migrations/0006_global_inventory_idempotency.py) | `orders.0003_remove_orderitem_orders_item_total_matches_and_more`, `products.0005_stock_unit_verified`, and the configured user model | Check ledger keys, add global uniqueness, remove product-scoped uniqueness |
| [`0007_stock_count_audit`](./migrations/0007_stock_count_audit.py) | `products.0006_global_inventory_idempotency` and the configured user model | Create the stock-count audit table |
| [`0008_stock_count_signed_difference`](./migrations/0008_stock_count_signed_difference.py) | `products.0007_stock_count_audit` and the configured user model | Replace the stock-count difference check |

The configured user model is currently `accounts.User`; migrations use the
swappable user-model dependency. `0009_inventory_idempotency_record` depends on
0008, so it cannot be reached while an earlier migration is still unapplied.

**Do not**:

- Drop or recreate an existing inventory or audit table as a recovery shortcut.
- Delete or rewrite `InventoryTransaction` or `StockCountAudit` rows.
- Use `--fake` based only on `django_migrations`, a successful command exit, or
  an assumption that MySQL rolled back DDL.
- Resume inventory writes while schema state is incomplete or uncertain.

MySQL DDL is not transactionally rolled back as a whole by Django. An individual
DDL statement may be atomic on a particular MySQL version and storage engine,
but a migration contains multiple statements and earlier successful statements
can remain after a later failure.

## Expected schema states

### Migration 0006

**Before:** `products_inventorytransaction` exists with the
`inv_tx_product_idempotency_unique` unique constraint over
`(product_id, principal_key, idempotency_key)`. The global
`inv_tx_principal_idempotency_unique` constraint is absent. The migration's
read-only preflight requires no duplicate non-null
`(principal_key, idempotency_key)` pairs. Legacy rows with null idempotency
metadata are not rewritten.

**After:** `inv_tx_principal_idempotency_unique` uniquely covers
`(principal_key, idempotency_key)`; `inv_tx_product_idempotency_unique` is
absent. MySQL must retain an index supporting the product foreign key if
removing the old composite unique constraint would otherwise remove its only
supporting index. No ledger rows are changed by this migration.

**Operation order:** read-only duplicate preflight, add the new unique
constraint, then remove the old product-scoped unique constraint. The old
constraint was introduced in
[`0001_initial.py`](./migrations/0001_initial.py); the 0006 dependency on
`0005_stock_unit_verified` is a prerequisite, not the source of that old
constraint.

### Migration 0007

**Before:** Dependencies are applied and `products_stockcountaudit` does not
exist.

**After:** `products_stockcountaudit` exists with its primary key and these
columns: `id`, `actual_stock`, `previous_stock`, `difference`, `reason`,
`verify_stock_units`, `measurement_type`, `base_unit`, `price_per_base_unit`,
`minimum_quantity`, `quantity_step`, `package_size_quantity`,
`package_size_unit`, `currency`, `principal_key`, `idempotency_key`,
`fingerprint_version`, `request_fingerprint`, `created_at`, `actor_id`, and
`product_id`.

The migration's field definitions are authoritative for nullability, defaults,
and types. In particular, MySQL uses ASCII columns for the principal/fingerprint
fields and a `VARBINARY(128)` idempotency key. The foreign keys are from
`actor_id` to the configured user model's primary key and from `product_id` to
`products_product.id`; Django declares both with `on_delete=PROTECT`.

Expected named indexes:

- `stock_count_product_created` on `(product_id, created_at)`
- `stock_count_actor_created` on `(actor_id, created_at)`

Expected named constraints:

- Unique: `stock_count_principal_idem` on `(principal_key, idempotency_key)`
- Checks: `stock_count_actual_nonnegative`,
  `stock_count_previous_nonnegative`, `stock_count_difference_matches`,
  `stock_count_reason_nonempty`, and `stock_count_idem_complete`

`CreateModel` does not backfill audit records. If the table already exists after
a failed attempt, do not assume it is empty; preserve any rows found.

On MySQL, Django creates the table first and defers foreign-key and index DDL.
The foreign keys are encountered in `actor_id`, then `product_id` order; the
declared composite indexes follow in product, then actor order. InnoDB may
provide supporting indexes for foreign keys. A failure during any deferred
statement can therefore leave a table with only part of its expected
foreign-key/index set.

### Migration 0008

**Before:** Migration 0007 is applied and `stock_count_difference_matches`
checks `difference` against the original `actual_stock - previous_stock`
expression.

**After:** The same named check compares `difference` against the subtraction
of `actual_stock` and `previous_stock` after both operands are cast to signed
big integers. No audit rows are changed.

**Operation order:** drop `stock_count_difference_matches`, then add the
replacement using that same name.

Check-constraint enforcement depends on the MySQL version and Django backend
support. Verify that the deployed server actually enforces the constraint;
having a migration recorded is not proof that an unsupported backend created
the check.

## Read-only inspection

Run these checks only from an approved environment after independently
confirming the target database. `showmigrations` is read-only but connects to
the configured database. SQL below is read-only. Do not copy credentials,
connection URLs, or secret values into incident notes.

From the backend directory:

```powershell
python manage.py showmigrations products orders accounts --database default
```

In a MySQL client connected to the approved database:

```sql
SELECT DATABASE() AS selected_database, VERSION() AS mysql_version;

SELECT app, name, applied
FROM django_migrations
WHERE (app = 'products' AND name IN (
         '0005_stock_unit_verified',
         '0006_global_inventory_idempotency',
         '0007_stock_count_audit',
         '0008_stock_count_signed_difference'
       ))
   OR (app = 'orders'
       AND name = '0003_remove_orderitem_orders_item_total_matches_and_more')
   OR (app = 'accounts' AND name = '0001_initial')
ORDER BY name;

SELECT TABLE_NAME, ENGINE
FROM INFORMATION_SCHEMA.TABLES
WHERE TABLE_SCHEMA = DATABASE()
  AND TABLE_NAME IN (
    'products_inventorytransaction',
    'products_stockcountaudit'
  )
ORDER BY TABLE_NAME;

SHOW CREATE TABLE products_inventorytransaction;
SHOW INDEX FROM products_inventorytransaction;
```

Only run the two audit-table commands if the table-existence query shows that
the table exists:

```sql
SHOW CREATE TABLE products_stockcountaudit;
SHOW INDEX FROM products_stockcountaudit;
```

Use these read-only queries to inspect named constraints and foreign-key
targets:

```sql
SELECT TABLE_NAME, CONSTRAINT_NAME, CONSTRAINT_TYPE
FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS
WHERE TABLE_SCHEMA = DATABASE()
  AND TABLE_NAME IN (
    'products_inventorytransaction',
    'products_stockcountaudit'
  )
ORDER BY TABLE_NAME, CONSTRAINT_NAME;

SELECT TABLE_NAME, CONSTRAINT_NAME, COLUMN_NAME,
       REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME
FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE
WHERE TABLE_SCHEMA = DATABASE()
  AND TABLE_NAME IN (
    'products_inventorytransaction',
    'products_stockcountaudit'
  )
ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION;

SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, SEQ_IN_INDEX, COLUMN_NAME
FROM INFORMATION_SCHEMA.STATISTICS
WHERE TABLE_SCHEMA = DATABASE()
  AND TABLE_NAME IN (
    'products_inventorytransaction',
    'products_stockcountaudit'
  )
ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX;
```

Where supported, inspect the actual check expressions:

```sql
SELECT tc.TABLE_NAME, tc.CONSTRAINT_NAME, cc.CHECK_CLAUSE
FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS AS tc
JOIN INFORMATION_SCHEMA.CHECK_CONSTRAINTS AS cc
  ON cc.CONSTRAINT_SCHEMA = tc.CONSTRAINT_SCHEMA
 AND cc.CONSTRAINT_NAME = tc.CONSTRAINT_NAME
WHERE tc.CONSTRAINT_SCHEMA = DATABASE()
  AND tc.TABLE_NAME = 'products_stockcountaudit'
  AND tc.CONSTRAINT_TYPE = 'CHECK'
ORDER BY tc.CONSTRAINT_NAME;
```

Before any recovery, record the migration rows, `SHOW CREATE TABLE` output,
index/constraint/FK results, and relevant row counts in the approved incident
record. Queries against inventory or audit tables must remain read-only.

For 0006's duplicate preflight, this query is also read-only:

```sql
SELECT principal_key, idempotency_key, COUNT(*) AS duplicate_count
FROM products_inventorytransaction
WHERE principal_key IS NOT NULL
  AND idempotency_key IS NOT NULL
GROUP BY principal_key, idempotency_key
HAVING COUNT(*) > 1;
```

Any returned duplicate group requires investigation. Do not delete, merge, or
rewrite ledger rows to make the migration pass.

## Recovery procedure

### Before any schema or migration-state change

1. Stop all inventory writers: web instances, background workers, scheduled
   tasks, management commands, and administrative tools. Verify they cannot
   resume during the recovery window.
2. Take a database backup using the organization's approved procedure and
   verify that it is restorable. Capture the read-only inspection results above.
3. Compare both `django_migrations` and the actual schema with the expected
   before/after states. A migration row alone is insufficient.
4. Apply or repair only one migration at a time. Re-inspect the schema and
   migration record before proceeding to its dependent migration.

### Migration not started

If there is no applied row and the database matches the complete pre-migration
state, use the normal migration command. This modifies schema:

```powershell
python manage.py migrate products 0006_global_inventory_idempotency --database default
python manage.py migrate products 0007_stock_count_audit --database default
python manage.py migrate products 0008_stock_count_signed_difference --database default
```

Run each command separately and verify its post-state before running the next.
If the 0006 duplicate check fails, stop and resolve the conflict through an
approved data-preserving design decision; do not bypass the check.

### Fully applied but not recorded

If a migration has no applied row but its **entire** post-migration schema is
present and verified—including every required constraint, index, and foreign
key—an authorized operator may record that migration with `--fake`. This
changes Django migration state but does not apply schema DDL:

```powershell
python manage.py migrate products 0006_global_inventory_idempotency --database default --fake
python manage.py migrate products 0007_stock_count_audit --database default --fake
python manage.py migrate products 0008_stock_count_signed_difference --database default --fake
```

These are alternatives, not a batch to run automatically. Fake one migration at
a time, in dependency order, only after verifying that migration's exact
post-state; then re-check `showmigrations` and the schema. If a later migration
is recorded while an earlier dependency is not, stop and treat the state as
inconsistent. Never fake an incomplete or ambiguous state.

### Partial DDL application

**0006**

- If the global unique constraint is absent and the old product-scoped unique
  constraint remains, and all other schema matches the pre-state, correct the
  cause of failure and retry normally.
- If the global unique constraint exists but the old constraint remains, do
  not retry blindly; the retry will try to add the existing global constraint.
  A DBA must either remove only the migration-added global constraint and
  restore a verified pre-0006 constraint state before rerunning, or complete
  the intended transition, verify the product-FK supporting index and all
  unique definitions, then fake 0006. If an extra supporting index was created,
  inspect it and preserve it unless a DBA verifies it is safe to remove.
- If the new constraint exists and the old one is absent, verify the complete
  post-state, including the product-FK supporting index, before faking 0006.
- If either constraint has a different definition, duplicates exist, or the
  state cannot be classified, stop and escalate.

Any manual constraint/index DDL is schema-modifying and requires DBA review.
Do not alter inventory rows.

**0007**

- If `products_stockcountaudit` is absent and the database matches the
  pre-state, correct the failure cause and retry normally.
- If the table exists, do not rerun the plain `CreateModel` operation or drop
  the table. Compare every column/type/nullability/default, primary key, named
  unique/check constraint, FK target, and index against the migration.
- If the table is complete, preserve its rows and fake 0007 only after exact
  verification.
- If only some deferred foreign keys or indexes exist, a DBA may add only the
  missing objects using reviewed MySQL DDL. Check for existing audit rows and
  preserve them. Verify the complete post-state before faking 0007.
- If the table or any object is incompatible, or the actual state is
  ambiguous, stop. Do not drop/recreate the table.

**0008**

- If the old difference check exists and the replacement does not, correct the
  failure cause and retry normally.
- If the old check is absent and the exact signed-cast replacement is present,
  verify the expression and fake 0008 rather than needlessly dropping and
  recreating it.
- If neither check is present, first verify server support and that existing
  rows satisfy the intended signed-difference expression. A DBA may add the
  intended check with reviewed DDL; then verify and fake 0008.
- If adding the check fails because any audit row violates it, stop and
  preserve the rows. Do not rewrite audit history to make the constraint pass.
- If checks are unsupported or their enforcement cannot be established, do not
  claim the post-state is satisfied; escalate for a supported-server or
  approved schema strategy.

### Ambiguous or inconsistent state

Keep inventory writes quiesced. Do not run `migrate`, `--fake`, reverse
migrations, or ad hoc DDL until a DBA has reconciled the migration record with
the exact table definitions and existing data. Preserve inspection output and
backup evidence, and escalate through the organization's database change
process. Do not infer completion from an error message or partial log.

## Verification and rollback limitations

After each migration or approved repair, repeat the read-only migration and
schema inspections. Confirm each operation's full post-state before resuming
inventory writes. Keep the backup until application and data-integrity checks
are complete.

Do not treat reversing these migrations as a routine rollback:

- Reversing 0007 drops the audit table and can destroy stock-count history.
- Reversing 0006 attempts to restore the older product-scoped uniqueness rule
  and may fail if current data no longer satisfies it.
- Reversing 0008 restores the old difference expression, which may not support
  the intended signed stock differences.

Prefer a verified forward repair. A later recovery migration cannot run while
one of these required migrations remains unapplied; it may be useful for
post-recovery validation, but it does not replace this state-by-state procedure.
Do not edit an already-applied historical migration as an incident workaround;
any code-level migration changes require a separate reviewed change and
deployment plan.
