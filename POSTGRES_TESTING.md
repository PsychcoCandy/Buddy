# Dedicated PostgreSQL integration-test schema

The optional PostgreSQL integration tests are intentionally destructive within
one dedicated schema. They must **never** run against production, development,
or any database containing real or valuable data. Provision the disposable
database and schema manually; the test suite never creates databases or
schemas, and never drops a database, schema, or table.

The suite uses SQLAlchemy `db.create_all()` to create the current Buddy model
tables in the translated dedicated schema. It does **not** apply repository
migrations. This is appropriate only for the disposable integration database;
it is not a production migration procedure.

## One-time administrator provisioning

Choose names that cannot be confused with normal Buddy resources. The examples
below use:

- disposable database: `buddy_integration`
- dedicated schema: `buddy_integration_schema`
- schema owner: `buddy_integration_owner` (no login)
- integration-test login role: `buddy_integration_runner`

Run the following as a PostgreSQL administrator. These are example commands;
review the names and password/authentication policy before running them.

```sql
-- Run while connected to an administrative database such as postgres.
CREATE ROLE buddy_integration_owner NOLOGIN;
CREATE ROLE buddy_integration_runner LOGIN;
CREATE DATABASE buddy_integration OWNER buddy_integration_owner;

-- Reconnect to buddy_integration before running the remaining statements.
REVOKE ALL ON DATABASE buddy_integration FROM PUBLIC;
GRANT CONNECT ON DATABASE buddy_integration TO buddy_integration_runner;

CREATE SCHEMA buddy_integration_schema
    AUTHORIZATION buddy_integration_owner;

GRANT USAGE, CREATE ON SCHEMA buddy_integration_schema
    TO buddy_integration_runner;

COMMENT ON SCHEMA buddy_integration_schema
    IS 'BUDDY_INTEGRATION_TEST_SCHEMA_V1';
```

The runner needs `CONNECT` on the disposable database plus `USAGE` and `CREATE`
on the dedicated schema. `db.create_all()` creates the Buddy tables and
sequences as that runner, so it owns them and can insert, query, update, delete,
`TRUNCATE ... RESTART IDENTITY`, and reset the sequences it created. Do not
grant the runner privileges on normal development or production databases.

The recommended setup is for the integration runner itself to create and own
the test tables and sequences. If an organization separates object creation
from test execution, ordinary table `SELECT`, `INSERT`, `UPDATE`, `DELETE`,
`TRUNCATE`, `REFERENCES`, and `TRIGGER` privileges plus sequence `USAGE`,
`SELECT`, and `UPDATE` grants must not be treated as guaranteed sufficient for
`TRUNCATE ... RESTART IDENTITY CASCADE`. The runner must either own the
resulting tables and their owned sequences, or the organization must explicitly
validate that cleanup operation against its PostgreSQL version and privilege
model before using this alternative.

Keep the default `public` schema out of this setup. The harness requires its
target schema to be non-`public`, and refuses to proceed if expected Buddy
tables are found in `public`.

## Required environment variables

Set these only in the PowerShell session used for integration testing. Do not
put real URLs or passwords in tracked files.

| Variable | Required value |
| --- | --- |
| `DATABASE_URL` | A normal Buddy database URL, used only for live database-identity comparison. It must not identify the same database/server as the test URL. |
| `BUDDY_TEST_DATABASE_URL` | PostgreSQL URL for the dedicated disposable database. Its database component must exactly equal `BUDDY_TEST_DATABASE_NAME`. |
| `BUDDY_TEST_DATABASE_NAME` | The actual PostgreSQL database name, for example `buddy_integration`. |
| `BUDDY_TEST_SCHEMA` | The existing non-`public` schema, for example `buddy_integration_schema`. It must be a simple PostgreSQL identifier beginning with a letter or underscore. |
| `BUDDY_ALLOW_DESTRUCTIVE_POSTGRES_TESTS` | Exactly `I_UNDERSTAND_THIS_DELETES_THE_TEST_DATABASE`. |

Example PowerShell setup (replace placeholders; do not paste real credentials
into source files):

```powershell
$env:DATABASE_URL = '<normal-buddy-database-url-for-identity-comparison>'
$env:BUDDY_TEST_DATABASE_URL = '<dedicated-disposable-postgresql-url>'
$env:BUDDY_TEST_DATABASE_NAME = 'buddy_integration'
$env:BUDDY_TEST_SCHEMA = 'buddy_integration_schema'
$env:BUDDY_ALLOW_DESTRUCTIVE_POSTGRES_TESTS = 'I_UNDERSTAND_THIS_DELETES_THE_TEST_DATABASE'
```

These assignments affect only the current PowerShell process and children it
starts. Run only the optional integration tests with:

```powershell
.\venv\Scripts\python.exe -m pytest -m postgres_integration -v
```

Do not run an unfiltered full test suite with the destructive variables set
unless that is deliberate: the marked tests are included in a normal full run.

### Why `DATABASE_URL` is also required

The harness uses `DATABASE_URL` only to connect briefly and compare its live
identity (`current_database`, server address, and port) with the dedicated test
database. This prevents an accidental test URL that resolves to the normal
database. It does not use `DATABASE_URL` for test tables or cleanup.

Where feasible, make that URL use a separate identity-comparison login with
only `CONNECT` permission on the normal Buddy database and no application-table
privileges. The test process must still be able to establish that read-only
connection, so ensure the role has the minimum authentication and connection
rights needed for the comparison query.

## Harness safety checks

Before metadata creation or cleanup, the suite requires all of the following:

1. `BUDDY_TEST_DATABASE_URL` is PostgreSQL and differs from `DATABASE_URL`.
2. Its configured and live database name equals `BUDDY_TEST_DATABASE_NAME`.
3. Its live database identity differs from the normal database identity.
4. `BUDDY_TEST_SCHEMA` is valid, exists, is not `public`, and has this exact
   marker comment:

   ```text
   BUDDY_INTEGRATION_TEST_SCHEMA_V1
   ```

5. The explicit destructive opt-in value is present.
6. The active SQLAlchemy ORM engine translates the logical schema to exactly
   `BUDDY_TEST_SCHEMA` and its active connection reports the expected database.
7. Before `db.create_all()`, none of the expected Buddy tables exist in
   `public`. After creation, all are required in the dedicated schema and none
   may exist in `public`.

Before every cleanup, those checks are repeated. Cleanup only runs:

```sql
TRUNCATE TABLE "<test schema>"."<Buddy table>" ... RESTART IDENTITY CASCADE;
```

It never calls `drop_all()` or drops schemas/tables. The opt-in authorizes only
this verified dedicated-schema cleanup; it does not bypass any other check.

## Post-run verification

The following proposed commands use the configured test URL and therefore must
only be used after confirming it is the disposable database. They are useful
for an administrator to confirm schema confinement after a run.

Verify the connected database and schema marker:

```powershell
& psql $env:BUDDY_TEST_DATABASE_URL -v ON_ERROR_STOP=1 -v schema=$env:BUDDY_TEST_SCHEMA -c @'
SELECT current_database() AS connected_database;

SELECT nspname AS schema_name,
       obj_description(oid, 'pg_namespace') AS schema_marker
FROM pg_namespace
WHERE nspname = :'schema';
'@
```

Verify that all nine expected Buddy tables are in the dedicated schema:

```powershell
& psql $env:BUDDY_TEST_DATABASE_URL -v ON_ERROR_STOP=1 -v schema=$env:BUDDY_TEST_SCHEMA -c @'
SELECT table_schema, table_name
FROM information_schema.tables
WHERE table_type = 'BASE TABLE'
  AND table_schema = :'schema'
  AND table_name IN (
    'shops', 'users', 'products', 'customers', 'orders', 'order_items',
    'shopping_carts', 'shopping_cart_items', 'checkout_contexts'
  )
ORDER BY table_name;
'@
```

Verify that `public` has zero expected Buddy tables:

```powershell
& psql $env:BUDDY_TEST_DATABASE_URL -v ON_ERROR_STOP=1 -c @'
SELECT table_schema, table_name
FROM information_schema.tables
WHERE table_type = 'BASE TABLE'
  AND table_schema = 'public'
  AND table_name IN (
    'shops', 'users', 'products', 'customers', 'orders', 'order_items',
    'shopping_carts', 'shopping_cart_items', 'checkout_contexts'
  )
ORDER BY table_name;
'@
```

The dedicated-schema query should list all nine table names after successful
initialization. The `public` query must return zero rows. If either condition
is not met, stop and investigate; do not rely on the test cleanup mechanism.
