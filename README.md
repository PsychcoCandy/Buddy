# Buddy

Buddy is a multi-shop meat ordering application built with Flask, Flask-SQLAlchemy, Alembic, and PostgreSQL. Each shop operates isolated catalogs, server-side carts, orders, and staff dashboards behind either subdomain host routing (`BUDDY_BASE_DOMAIN`) or `/shop/<subdomain>` path routing.

## Local Setup

1. Create and activate a virtual environment:

   ```sh
   python -m venv venv
   # Linux/macOS:
   source venv/bin/activate
   # Windows PowerShell:
   .\venv\Scripts\Activate.ps1
   ```

2. Install application dependencies (and dev/test dependencies locally):

   ```sh
   pip install -r requirements.txt
   pip install -r requirements-dev.txt
   ```

3. Configure environment variables by copying `.env.example` to `.env`:

   - `DATABASE_URL`: PostgreSQL SQLAlchemy URL (`postgresql+psycopg://user:password@host:5432/buddy`)
   - `SECRET_KEY`: long random Flask signing key
   - `BUDDY_BASE_DOMAIN`: optional parent domain for subdomain routing (empty for `/shop/<subdomain>` local development)
   - `SESSION_COOKIE_SECURE`: `false` for local HTTP, `true` behind HTTPS
   - `BUDDY_TRUSTED_PROXY_COUNT`: reverse-proxy hops in front of Buddy (`0` by default)
   - `BUDDY_TIMEZONE`: IANA timezone for local display and dashboard "today" boundaries (default `Asia/Kolkata`)
- `BUDDY_UPLOAD_DIR`: persistent directory for uploaded product photos (default `uploads`, ignored by git)

## Database Setup and Alembic Migrations

### Fresh database

Apply the full Alembic migration chain to create all Buddy tables and indexes:

```sh
alembic upgrade head
```

### Existing database (without recreating tables)

If an existing database was created manually or upgraded through the legacy SQL scripts (`migrations/001_*.sql` through `migrations/005_*.sql`) and matches the baseline schema:

1. Take a verified backup first using `scripts/backup_db.py`.
2. Stamp the baseline revision without modifying or recreating any existing tables:

   ```sh
   alembic stamp 0001_baseline
   ```

3. Apply any newer Alembic migrations created after the baseline:

   ```sh
   alembic upgrade head
   ```

See [DEPLOYMENT.md](DEPLOYMENT.md) if any pre-Alembic SQL scripts (`001`–`005`) still need to be applied before stamping `0001_baseline`.

### Provision a shop and owner

```sh
python init_db.py --provision-shop
python init_db.py --create-owner --shop-subdomain myshop
```

### Run the development server

```sh
python web_app.py
```

## Testing

The standard unit and functional test suite runs automatically against an isolated in-memory SQLite database:

```sh
pytest -v
```

`requirements-dev.txt` installs `pytest`. Optional PostgreSQL concurrency and preflight safety tests (`-m postgres_integration`) require a dedicated disposable PostgreSQL schema configured as described in [POSTGRES_TESTING.md](POSTGRES_TESTING.md).

## Deployment & Operations

- **WSGI server**: Run Buddy in production behind HTTPS using Waitress:

  ```sh
  waitress-serve --host=0.0.0.0 --port=8000 wsgi:app
  ```

- **Database and product photo backups**: Use `scripts/backup_db.py` (`pg_dump --format=custom` plus compressed `products/` photo archive from `BUDDY_UPLOAD_DIR`) and follow the scheduling and restore instructions in [DEPLOYMENT.md](DEPLOYMENT.md).
- **Stale cart cleanup**: Remove carts inactive for more than 30 days and their checkout records (never deletes orders):

  ```sh
  # Preview without deleting:
  python scripts/cleanup_carts.py --days 30 --dry-run
  # Execute cleanup:
  python scripts/cleanup_carts.py --days 30
  # Or via Flask CLI:
  flask --app web_app cleanup-carts --days 30 --dry-run
  ```
