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

For a genuinely fresh database, initialize the current application schema:

```sh
python init_db.py --init-schema
```

This uses SQLAlchemy `db.create_all()` to create missing tables. It is intended for initial setup, not for upgrading an existing database.

### Existing database

For an existing Buddy database, do not use `--init-schema` as a migration or upgrade mechanism.

Review and apply the required SQL migrations in order, using a controlled migration process and a verified backup:

1. `migrations/001_add_order_checkout_key.sql`
2. `migrations/002_add_server_side_carts.sql`

Validate the resulting schema before starting the updated application.

Do not rerun a migration that has already been applied. Inspect the existing schema and determine which migrations are still required before proceeding.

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
