# Buddy deployment baseline

Buddy is a Flask WSGI application backed by PostgreSQL. This baseline was
validated with Python 3.14.6. Use the same Python version, or validate a
chosen production Python version before deployment.

## Environment

Copy `.env.example` to `.env` for local development, or configure these
variables in the deployment environment:

- `DATABASE_URL`: PostgreSQL SQLAlchemy URL using the `psycopg` driver.
- `SECRET_KEY`: a long, unique, randomly generated Flask signing secret.
- `BUDDY_BASE_DOMAIN`: the production parent domain used for shop hosts, such
  as `example.com`. Leave it empty for path-based local development.
- `SESSION_COOKIE_SECURE`: set to `true` behind HTTPS; local HTTP can use
  `false`.
- `BUDDY_TRUSTED_PROXY_COUNT`: number of trusted reverse proxies immediately
  in front of Buddy when reading `X-Forwarded-For` (`0` by default, which
  ignores `X-Forwarded-For` and uses `REMOTE_ADDR`).
- `BUDDY_TIMEZONE`: IANA time zone name used for local display and the
  dashboard "today" boundary (default `Asia/Kolkata`). New timestamps are
  stored in UTC.
- `BUDDY_UPLOAD_DIR`: persistent directory outside git where uploaded product
  photos are stored (default `uploads`).
- `HOST` and `PORT`: only used when running `python web_app.py`; production
  should use the WSGI command below.

No credentials or real values belong in tracked files.

## Install and initialize

Create and activate a virtual environment, then install dependencies:

```sh
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### Fresh database

For a genuinely fresh database, run Alembic migrations to create the current application schema:

```sh
alembic upgrade head
```

### Existing database (adopting Alembic without recreating tables)

For an existing Buddy database, do not use `--init-schema` as a migration or upgrade mechanism.

1. Back up the database first using `scripts/backup_db.py`.
2. Ensure the legacy SQL migrations `001` through `005` have already been applied in order (inspect the schema first so already-applied scripts are not rerun):

   1. `migrations/001_add_order_checkout_key.sql`
   2. `migrations/002_add_server_side_carts.sql`
   3. `migrations/003_add_order_fulfillment_snapshots_and_prices.sql`
   4. `migrations/004_add_order_cancellation_details.sql`
   5. `migrations/005_add_performance_indexes.sql`

3. Stamp the Alembic baseline without recreating or dropping tables:

   ```sh
   alembic stamp 0001_baseline
   ```

4. Apply any subsequent Alembic revisions:

   ```sh
   alembic upgrade head
   ```

Validate the resulting schema before starting the updated application.

## Maintenance: Stale Cart Cleanup

Remove shopping carts inactive for over 30 days along with their `shopping_cart_items` and `checkout_contexts` rows (orders and order items are never touched):

```sh
python scripts/cleanup_carts.py --days 30 --dry-run
python scripts/cleanup_carts.py --days 30
```

### Provision the first shop

After the current application schema exists, provision the first shop interactively:

```sh
python init_db.py --provision-shop
```

The command asks for shop details, one or more catalog products, and owner credentials. Passwords are entered without echoing and are stored only as Werkzeug password hashes. After final confirmation, the shop, products, and owner are created in one transaction; the shop becomes active only when that transaction commits successfully.

### Add an owner to an existing shop

```sh
python init_db.py --create-owner --shop-subdomain shop
```

Both provisioning commands require the current schema to exist. They do not create or upgrade database tables.

Provisioning does not configure DNS, TLS, or reverse-proxy routing; complete those external deployment steps before directing customer traffic to the shop.

## Production process

Run the WSGI application with Waitress, behind the hosting provider's HTTPS
reverse proxy:

```sh
waitress-serve --host=0.0.0.0 --port=8000 wsgi:app
```

`wsgi:app` imports the Flask application without running Flask's development
server. `python web_app.py` is a local convenience command and runs with
`debug=False`.

## Shop URLs

With `BUDDY_BASE_DOMAIN=example.com`, a request for
`shop.example.com` selects the `shop` record. Only a single valid DNS label
immediately before the configured base domain is accepted. The existing
`/shop/<subdomain>/...` routes remain available for local development and
compatibility.

DNS, TLS, and the reverse proxy must route each shop hostname (typically via a
wildcard record and certificate) to this WSGI application.

## Backups and Restore

Buddy provides `scripts/backup_db.py` to create matching backups of both:

- The PostgreSQL database as a compressed custom-format archive
  (`buddy_backup_YYYYMMDDTHHMMSSZ.dump`, using `--format=custom --no-owner --no-privileges`
  without putting database credentials on the command line — it reads
  `DATABASE_URL` from the environment or `.env` and passes `PGPASSWORD` via
  subprocess environment).
- The uploaded product photo folder (`<BUDDY_UPLOAD_DIR>/products`) as a
  compressed tar archive (`buddy_photos_YYYYMMDDTHHMMSSZ.tar.gz`, reading
  `--upload-dir` or `BUDDY_UPLOAD_DIR`, defaulting to `uploads`).

### Run a manual backup

Ensure PostgreSQL client tools (`pg_dump` and `pg_restore`) are installed and on
`PATH`, then run:

```sh
python scripts/backup_db.py --output-dir /var/backups/buddy --upload-dir /var/lib/buddy/uploads --keep-days 14
```

Backups are written atomically to `.tmp` files first and renamed to
`buddy_backup_YYYYMMDDTHHMMSSZ.dump` and `buddy_photos_YYYYMMDDTHHMMSSZ.tar.gz`
only after both `pg_dump` and photo archiving succeed. Expired `.dump` and
`.tar.gz` backup files older than `--keep-days` are pruned only after the new
backup succeeds (use `--keep-days 0` to retain all backups).

### Schedule automated backups

On Linux (`cron`), run a daily backup during low traffic (example: 02:30 every
day, storing archives outside the web root and retaining 14 days):

```cron
30 2 * * * cd /srv/buddy && /srv/buddy/venv/bin/python scripts/backup_db.py --output-dir /var/backups/buddy --upload-dir /var/lib/buddy/uploads --keep-days 14 >> /var/log/buddy-backup.log 2>&1
```

On Windows (`Task Scheduler`), configure a daily task running:

- **Program/script**: `C:\path\to\Buddy_app\venv\Scripts\python.exe`
- **Arguments**: `scripts\backup_db.py --output-dir C:\backups\buddy --upload-dir C:\path\to\Buddy_app\uploads --keep-days 14`
- **Start in**: `C:\path\to\Buddy_app`

Copy both database and product photo backups to off-site encrypted storage
after each run, and test restores periodically on a separate database and upload
directory.

### Verify and restore a backup

Always restore a matching timestamped pair (`buddy_backup_<timestamp>.dump` and
`buddy_photos_<timestamp>.tar.gz`) so the `products.image` filenames in
PostgreSQL stay synchronized with the product photo files on disk.

1. Inspect both archives before restoring:

   ```sh
   pg_restore --list /var/backups/buddy/buddy_backup_20261230T210000Z.dump
   tar -tzf /var/backups/buddy/buddy_photos_20261230T210000Z.tar.gz
   ```

2. Stop the running Buddy application processes so no database writes or product
   photo uploads/deletions race with the restore.

3. Restore the PostgreSQL database into a clean target database (recommended) or
   overwrite existing Buddy tables with `--clean --if-exists`:

   ```sh
   PGPASSWORD="your-db-password" pg_restore \
     --host=127.0.0.1 \
     --port=5432 \
     --username=buddy_user \
     --dbname=buddy \
     --clean \
     --if-exists \
     --no-owner \
     --no-privileges \
     /var/backups/buddy/buddy_backup_20261230T210000Z.dump
   ```

4. Restore the product photo folder (`products/` inside `BUDDY_UPLOAD_DIR`):

   Back up or remove any stale `products/` folder first so deleted/replaced photos
   do not remain orphaned, then extract the matching `.tar.gz` archive into
   `BUDDY_UPLOAD_DIR` (ensure the Buddy service user owns the restored files):

   On Linux/macOS:

   ```sh
   mkdir -p /var/lib/buddy/uploads
   rm -rf /var/lib/buddy/uploads/products
   tar -xzf /var/backups/buddy/buddy_photos_20261230T210000Z.tar.gz -C /var/lib/buddy/uploads
   ```

   On Windows (PowerShell):

   ```powershell
   New-Item -ItemType Directory -Force -Path C:\path\to\Buddy_app\uploads | Out-Null
   Remove-Item -Recurse -Force -ErrorAction SilentlyContinue C:\path\to\Buddy_app\uploads\products
   tar -xzf C:\backups\buddy\buddy_photos_20261230T210000Z.tar.gz -C C:\path\to\Buddy_app\uploads
   ```

5. Check schema/row counts (`shops`, `orders`, `products`), verify migrations are
   at the expected revision, confirm product photos under
   `<BUDDY_UPLOAD_DIR>/products` match `products.image` and render on `/menu`,
   and start Waitress again.
