"""Tests for unguessable private order tracking links."""

from pathlib import Path
import re

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from database import Order, Product, Shop, db, utc_now


ROOT_DIR = Path(__file__).resolve().parent.parent


def _checkout_key(client, path="/shop/alpha/checkout"):
    res = client.get(path)
    assert res.status_code == 200
    return re.search(br'name="checkout_key"\s+value="([^"]+)"', res.data).group(1).decode()


def _login_staff(app):
    staff = app.test_client()
    assert staff.get("/login").status_code == 200
    with staff.session_transaction() as sess:
        csrf = sess["csrf_token"]
    assert staff.post(
        "/login",
        data={
            "email": "owner@alpha.test",
            "password": "correct-test-password",
            "csrf_token": csrf,
        },
    ).status_code == 302
    assert staff.get("/current-orders").status_code == 200
    with staff.session_transaction() as sess:
        return staff, sess["csrf_token"]


def test_confirmation_shows_unguessable_tracking_link_hides_pii_and_updates_live(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id, quantity=500)
    key = _checkout_key(client)

    confirm = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Tracking Buyer",
            "phone": "9876543210",
            "fulfillment_type": "delivery",
            "delivery_address": "88 Secret Garden Lane, Bengaluru",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert confirm.status_code == 200

    match = re.search(rb'href="(/shop/alpha/track/([A-Za-z0-9_-]{20,64}))"', confirm.data)
    assert match is not None
    tracking_path = match.group(1).decode("utf-8")
    token = match.group(2).decode("utf-8")
    assert len(token) >= 32

    # Idempotent retry still exposes the exact same tracking link.
    retry = client.post(
        "/shop/alpha/place-order",
        data={"checkout_key": key, "csrf_token": public_csrf_token},
    )
    assert retry.status_code == 200
    assert tracking_path.encode("utf-8") in retry.data

    # Anonymous browser opens private tracking link without login.
    anon = app.test_client()
    track_res = anon.get(tracking_path)
    assert track_res.status_code == 200
    assert track_res.headers.get("Referrer-Policy") == "no-referrer"
    assert "no-store" in track_res.headers.get("Cache-Control", "")
    assert b"#1" in track_res.data
    assert b"New" in track_res.data
    assert b"Test Chicken" in track_res.data
    assert b"500 g" in track_res.data
    assert "₹120.00".encode("utf-8") in track_res.data
    assert b"9876543210" not in track_res.data
    assert b"88 Secret Garden Lane" not in track_res.data
    assert b"Tracking Buyer" not in track_res.data
    assert b"/dashboard" not in track_res.data

    # Host-routed tracking link works equivalently on alpha.example.test.
    host_track = anon.get(f"/track/{token}", base_url="https://alpha.example.test")
    assert host_track.status_code == 200
    assert "₹120.00".encode("utf-8") in host_track.data
    assert b"9876543210" not in host_track.data
    assert b"88 Secret Garden Lane" not in host_track.data

    # Logged-in staff status update is reflected on tracking page, still with no staff nav!
    staff, staff_csrf = _login_staff(app)
    assert staff.post(
        "/update-status",
        data={"order_number": "1", "status": "Confirmed", "csrf_token": staff_csrf},
    ).status_code == 302
    staff_viewing_track = staff.get(tracking_path)
    assert staff_viewing_track.status_code == 200
    assert b"Confirmed" in staff_viewing_track.data
    assert b"/dashboard" not in staff_viewing_track.data
    assert b"/orders" not in staff_viewing_track.data


def test_tracking_link_rejects_wrong_shop_and_invalid_tokens(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    key = _checkout_key(client)
    confirm = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Alpha Only",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert confirm.status_code == 200

    with app.app_context():
        order = Order.query.filter_by(order_number=1).one()
        token = order.tracking_token
        beta = Shop(name="Beta Meats", subdomain="beta", active=True, created_at=utc_now())
        db.session.add(beta)
        db.session.commit()

    assert client.get(f"/shop/beta/track/{token}").status_code == 404
    assert client.get(f"/track/{token}", base_url="https://beta.example.test").status_code == 404
    assert client.get("/shop/alpha/track/too-short").status_code == 404
    assert client.get(f"/shop/alpha/track/{'x' * 43}").status_code == 404


def test_alembic_0002_backfills_unique_tokens_on_existing_orders(tmp_path):
    db_file = tmp_path / "upgrade_tracking.sqlite"
    cfg = Config(str(ROOT_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")
    cfg.attributes["skip_logging_config"] = True

    command.upgrade(cfg, "0001_baseline")
    engine = create_engine(f"sqlite:///{db_file}")
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO shops (id, name, subdomain, active, created_at) "
                    "VALUES (1, 'Shop', 'shop', 1, '2026-01-01 00:00:00')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO customers (id, shop_id, name, phone, created_at) "
                    "VALUES (1, 1, 'Cust', '9876543210', '2026-01-01 00:00:00')"
                )
            )
            for num in (1, 2):
                conn.execute(
                    text(
                        "INSERT INTO orders (id, order_number, shop_id, customer_id, customer_name, "
                        "status, total, created_at, updated_at) "
                        "VALUES (:id, :num, 1, 1, 'Cust', 'New', 100.00, '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
                    ),
                    {"id": num, "num": num},
                )

        command.upgrade(cfg, "0002_order_tracking_token")
        with engine.connect() as conn:
            tokens = conn.execute(
                text("SELECT tracking_token FROM orders ORDER BY id")
            ).scalars().all()
        assert len(tokens) == 2
        assert all(isinstance(tok, str) and len(tok) >= 32 for tok in tokens)
        assert tokens[0] != tokens[1]
    finally:
        engine.dispose()
