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

```sh
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python init_db.py
```

`init_db.py` calls `db.create_all()` to create missing tables in an empty
database. It is not a migration tool: apply intentional schema changes with a
reviewed migration process before using it against an existing production
database.

Before accepting traffic, provision the first shop interactively:

```sh
python init_db.py --provision-shop
```

The command asks for shop details, one or more catalog products, and owner
credentials. Passwords are entered without echoing and are stored only as
Werkzeug password hashes. After final confirmation, the shop, products, and
owner are created in one transaction; the shop becomes active only when that
transaction commits successfully.

Provisioning does not configure DNS, TLS, or reverse-proxy routing; complete
those external deployment steps before directing customer traffic to the shop.

To add an owner to an already-active shop later:

```sh
python init_db.py --create-owner --shop-subdomain shop
```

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
