"""Tests for staff New Phone Order workflow, shared checkout logic, double-tap safety, and source labeling."""

from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import re
import subprocess

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

from database import Order, OrderItem, Product, Shop, User, db, utc_now


ROOT_DIR = Path(__file__).resolve().parent.parent


def _login_user(app, email, password="correct-test-password"):
    client = app.test_client()
    assert client.get("/login").status_code == 200
    with client.session_transaction() as sess:
        token = sess["csrf_token"]
    res = client.post(
        "/login",
        data={"email": email, "password": password, "csrf_token": token},
    )
    assert res.status_code == 302
    assert client.get("/phone-order").status_code == 200
    with client.session_transaction() as sess:
        return client, sess["csrf_token"]


def _extract_checkout_key(html_bytes):
    match = re.search(rb'name="checkout_key"\s+value="([^"]+)"', html_bytes)
    assert match is not None
    return match.group(1).decode("utf-8")


def test_phone_order_requires_staff_or_owner_login_and_shows_nav_only_for_staff(
    app, client, shop_ids
):
    assert client.get("/phone-order").status_code == 302
    assert "/login?next=/phone-order" in client.get("/phone-order").headers["Location"]
    assert client.post("/phone-order", data={}).status_code == 401

    shop_id, _ = shop_ids
    with app.app_context():
        db.session.add(
            User(
                shop_id=shop_id,
                name="Alpha Counter Staff",
                email="staff@alpha.test",
                password_hash=generate_password_hash("staff-test-password"),
                role="staff",
                active=True,
                created_at=utc_now(),
            )
        )
        db.session.commit()

    # Staff (non-owner) can access /phone-order and place a phone order.
    staff_client, staff_csrf = _login_user(app, "staff@alpha.test", "staff-test-password")
    page = staff_client.get("/phone-order")
    assert page.status_code == 200
    assert page.headers["Cache-Control"] == "no-store, private"
    assert b'href="/phone-order"' in page.data
    assert b"New Phone Order" in page.data

    # Public storefront pages must never include the staff link.
    for path in ("/shop/alpha", "/shop/alpha/menu"):
        pub = client.get(path)
        assert pub.status_code == 200
        assert b"/phone-order" not in pub.data
        assert b"New Phone Order" not in pub.data


def test_phone_order_lists_only_own_shop_in_stock_products_and_rejects_foreign_or_inactive(
    app, shop_ids
):
    alpha_id, alpha_chicken_id = shop_ids
    with app.app_context():
        inactive_alpha = Product(
            shop_id=alpha_id,
            name="Alpha Out Of Stock",
            category="Chicken",
            price=Decimal("300.00"),
            active=False,
            created_at=utc_now(),
        )
        beta = Shop(name="Beta Meats", subdomain="beta", active=True, created_at=utc_now())
        db.session.add_all([inactive_alpha, beta])
        db.session.flush()
        beta_prod = Product(
            shop_id=beta.id,
            name="Beta Secret Mutton",
            category="Mutton",
            price=Decimal("700.00"),
            active=True,
            created_at=utc_now(),
        )
        db.session.add(beta_prod)
        db.session.commit()
        inactive_alpha_id = inactive_alpha.id
        beta_prod_id = beta_prod.id

    owner_client, owner_csrf = _login_user(app, "owner@alpha.test")
    page = owner_client.get("/phone-order")
    assert page.status_code == 200
    assert b"Test Chicken" in page.data
    assert b"Alpha Out Of Stock" not in page.data
    assert b"Beta Secret Mutton" not in page.data
    key = _extract_checkout_key(page.data)

    # Submitting another shop's product ID is rejected.
    foreign_res = owner_client.post(
        "/phone-order",
        data={
            "csrf_token": owner_csrf,
            "checkout_key": key,
            "name": "Caller",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            f"qty_{beta_prod_id}": "500",
        },
    )
    assert foreign_res.status_code == 400
    assert b"unavailable for this shop" in foreign_res.data

    # Submitting an out-of-stock product from own shop is also rejected.
    inactive_res = owner_client.post(
        "/phone-order",
        data={
            "csrf_token": owner_csrf,
            "checkout_key": key,
            "name": "Caller",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            f"qty_{inactive_alpha_id}": "500",
        },
    )
    assert inactive_res.status_code == 400
    assert b"unavailable for this shop" in inactive_res.data

    with app.app_context():
        assert Order.query.count() == 0
        # Sanity check own active product still works with the preserved key.
        assert owner_client.post(
            "/phone-order",
            data={
                "csrf_token": owner_csrf,
                "checkout_key": key,
                "name": "Caller",
                "phone": "9876543210",
                "fulfillment_type": "pickup",
                f"qty_{alpha_chicken_id}": "500",
            },
        ).status_code == 302
        assert Order.query.count() == 1


def test_phone_order_creates_confirmed_order_with_server_decimal_pricing_lock_and_snapshots(
    app, shop_ids, monkeypatch
):
    alpha_id, chicken_id = shop_ids
    with app.app_context():
        mutton = Product(
            shop_id=alpha_id,
            name="Mutton Curry Cut",
            category="Mutton",
            price=Decimal("333.33"),
            active=True,
            created_at=utc_now(),
        )
        db.session.add(mutton)
        db.session.commit()
        mutton_id = mutton.id

    lock_calls = []
    import web_app
    orig_lock = web_app.acquire_shop_checkout_lock

    def track_lock(sid):
        lock_calls.append(sid)
        return orig_lock(sid)

    monkeypatch.setattr("web_app.acquire_shop_checkout_lock", track_lock)

    client, csrf = _login_user(app, "owner@alpha.test")
    page = client.get("/phone-order")
    key = _extract_checkout_key(page.data)

    res = client.post(
        "/phone-order",
        data={
            "csrf_token": csrf,
            "checkout_key": key,
            "name": "Ramesh Verma",
            "phone": "+91 98765 43210",
            "fulfillment_type": "delivery",
            "delivery_address": "14 Residency Road",
            f"qty_{chicken_id}": "500",
            f"qty_{mutton_id}": "750",
            "total": "1.00",
            "unit_price": "0.01",
        },
    )
    assert res.status_code == 302
    assert res.headers["Location"].endswith("/order/1")
    assert lock_calls == [alpha_id]

    with app.app_context():
        order = Order.query.one()
        assert order.order_number == 1
        assert order.status == "Confirmed"
        assert order.source == "phone"
        assert order.customer_name == "Ramesh Verma"
        assert order.customer.phone == "9876543210"
        assert order.fulfillment_type == "delivery"
        assert order.delivery_address == "14 Residency Road"
        # 500g * 240.00/kg = 120.00; 750g * 333.33/kg = 249.9975 -> 250.00; total = 370.00
        assert order.total == Decimal("370.00")

        by_pid = {item.product_id: item for item in order.items}
        assert by_pid[chicken_id].product_name == "Test Chicken"
        assert by_pid[chicken_id].unit_price == Decimal("240.00")
        assert by_pid[chicken_id].line_total == Decimal("120.00")
        assert by_pid[mutton_id].product_name == "Mutton Curry Cut"
        assert by_pid[mutton_id].unit_price == Decimal("333.33")
        assert by_pid[mutton_id].line_total == Decimal("250.00")

        # Price/name mutations afterwards do not affect the snapshot.
        prod = db.session.get(Product, chicken_id)
        prod.name = "Renamed Chicken"
        prod.price = Decimal("999.00")
        db.session.commit()

        refreshed = db.session.get(Order, order.id)
        assert refreshed.total == Decimal("370.00")
        assert {i.product_name for i in refreshed.items} == {"Test Chicken", "Mutton Curry Cut"}


def test_phone_order_csrf_validation_and_double_tap_idempotency(
    app, shop_ids, monkeypatch
):
    alpha_id, chicken_id = shop_ids
    client, csrf = _login_user(app, "owner@alpha.test")
    page = client.get("/phone-order")
    key = _extract_checkout_key(page.data)

    # Missing or invalid CSRF token is rejected.
    assert client.post(
        "/phone-order",
        data={
            "checkout_key": key,
            "name": "Caller",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            f"qty_{chicken_id}": "500",
        },
    ).status_code == 400
    assert client.post(
        "/phone-order",
        data={
            "csrf_token": "wrong",
            "checkout_key": key,
            "name": "Caller",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            f"qty_{chicken_id}": "500",
        },
    ).status_code == 400

    # Invalid / unissued checkout_key is rejected.
    assert client.post(
        "/phone-order",
        data={
            "csrf_token": csrf,
            "checkout_key": "forged-key-not-issued",
            "name": "Caller",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            f"qty_{chicken_id}": "500",
        },
    ).status_code == 400

    # Validation errors preserve fields, quantities, and checkout_key.
    bad_delivery = client.post(
        "/phone-order",
        data={
            "csrf_token": csrf,
            "checkout_key": key,
            "name": "Caller Name",
            "phone": "9876543210",
            "fulfillment_type": "delivery",
            "delivery_address": "   ",
            f"qty_{chicken_id}": "750",
        },
    )
    assert bad_delivery.status_code == 400
    assert b"Delivery address is required." in bad_delivery.data
    assert b"Caller Name" in bad_delivery.data
    assert b'value="750"' in bad_delivery.data
    assert _extract_checkout_key(bad_delivery.data) == key

    bad_qty = client.post(
        "/phone-order",
        data={
            "csrf_token": csrf,
            "checkout_key": key,
            "name": "Caller Name",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            f"qty_{chicken_id}": "0",
        },
    )
    assert bad_qty.status_code == 400
    assert b"at least one in-stock product" in bad_qty.data

    # Double-tapping submit with the same checkout_key creates only ONE order.
    payload = {
        "csrf_token": csrf,
        "checkout_key": key,
        "name": "Caller Name",
        "phone": "9876543210",
        "fulfillment_type": "pickup",
        f"qty_{chicken_id}": "500",
    }
    first = client.post("/phone-order", data=payload)
    second = client.post("/phone-order", data=payload)
    assert first.status_code == 302
    assert second.status_code == 302
    assert first.headers["Location"] == second.headers["Location"]
    assert first.headers["Location"].endswith("/order/1")

    with app.app_context():
        assert Order.query.count() == 1
        assert OrderItem.query.count() == 1

    # Simulated concurrent uq_orders_shop_checkout_key conflict also recovers cleanly.
    page2 = client.get("/phone-order")
    key2 = _extract_checkout_key(page2.data)

    def simulate_race(*_args, **_kwargs):
        raise IntegrityError(
            "INSERT INTO orders ...",
            {},
            Exception("UNIQUE constraint failed: orders.shop_id, orders.checkout_key"),
        )

    monkeypatch.setattr("buddy.staff.create_persisted_shop_order", simulate_race)
    # Pre-seed the winning concurrent order row with key2 first.
    with app.app_context():
        from database import Customer
        cust = Customer.query.filter_by(shop_id=alpha_id, phone="9876543210").one()
        winner = Order(
            order_number=2,
            checkout_key=key2,
            shop_id=alpha_id,
            customer_id=cust.id,
            customer_name="Caller Name",
            fulfillment_type="pickup",
            status="Confirmed",
            source="phone",
            total=Decimal("120.00"),
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        db.session.add(winner)
        db.session.commit()

    race_res = client.post(
        "/phone-order",
        data={
            "csrf_token": csrf,
            "checkout_key": key2,
            "name": "Caller Name",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            f"qty_{chicken_id}": "500",
        },
    )
    assert race_res.status_code == 302
    assert race_res.headers["Location"].endswith("/order/2")


def test_phone_label_shown_only_for_phone_orders_across_order_views_and_online_unchanged(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids

    # 1. Place an online order first (must keep status='New', source='online', no Phone badge).
    set_cart(shop_id, product_id, quantity=500)
    checkout = client.get("/shop/alpha/checkout")
    online_key = _extract_checkout_key(checkout.data)
    online_res = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Online Buyer",
            "phone": "9876543211",
            "fulfillment_type": "pickup",
            "checkout_key": online_key,
            "csrf_token": public_csrf_token,
        },
    )
    assert online_res.status_code == 200
    assert b"order-source-badge" not in online_res.data

    # 2. Place a phone order second (must get order_number=2, status='Confirmed', source='phone').
    staff_client, staff_csrf = _login_user(app, "owner@alpha.test")
    phone_page = staff_client.get("/phone-order")
    phone_key = _extract_checkout_key(phone_page.data)
    phone_res = staff_client.post(
        "/phone-order",
        data={
            "csrf_token": staff_csrf,
            "checkout_key": phone_key,
            "name": "Phone Buyer",
            "phone": "9876543212",
            "fulfillment_type": "pickup",
            f"qty_{product_id}": "1000",
        },
    )
    assert phone_res.status_code == 302
    assert phone_res.headers["Location"].endswith("/order/2")

    with app.app_context():
        online_order = Order.query.filter_by(order_number=1).one()
        phone_order = Order.query.filter_by(order_number=2).one()
        assert online_order.source == "online"
        assert online_order.status == "New"
        assert phone_order.source == "phone"
        assert phone_order.status == "Confirmed"

    # 3. Check /current-orders/data JSON and all staff order HTML views.
    live_data = staff_client.get("/current-orders/data").get_json()["orders"]
    by_num = {item["order_number"]: item for item in live_data}
    assert by_num[1]["source"] == "online"
    assert by_num[2]["source"] == "phone"
    assert by_num[2]["status"] == "Confirmed"

    for path in ("/dashboard", "/orders", "/current-orders", "/order/2"):
        res = staff_client.get(path)
        assert res.status_code == 200
        assert b'<span class="order-source-badge">Phone</span>' in res.data

    # Online-only order details must NOT display the Phone source badge.
    online_details = staff_client.get("/order/1")
    assert online_details.status_code == 200
    assert b"order-source-badge" not in online_details.data

    # Customer search results show the Phone label for the phone order.
    search_res = staff_client.post(
        "/search-customer",
        data={"name": "Phone Buyer", "csrf_token": staff_csrf},
    )
    assert search_res.status_code == 200
    assert b'<span class="order-source-badge">Phone</span>' in search_res.data

    # Dashboard counts phone order's Confirmed sale in today's summary (₹240.00, 1 kg).
    dash_html = staff_client.get("/dashboard").data.decode("utf-8")
    assert "240.00" in dash_html
    assert "Chicken: 1 kg" in dash_html

    # Live 15s polling JS on /current-orders also renders Phone badge only for source=='phone'.
    from tests.test_current_orders_live_alerts import _run_current_orders_js
    curr_html = staff_client.get("/current-orders").data.decode("utf-8")
    _run_current_orders_js(
        curr_html,
        r"""
        const h = createHarness();
        h.setPollOrders([
            {
                order_number: 2,
                status: 'Confirmed',
                status_label: 'Confirmed',
                source: 'phone',
                customer_name: 'Phone Buyer',
                created_at_display: '01 Jan 2027, 12:00 PM IST',
                fulfillment_type: 'pickup',
                fulfillment_label: 'Pickup',
                delivery_address: null,
                items: [{ product_name: 'Test Chicken', quantity_grams: 1000 }],
                total: '240.00',
                actions: [{ status: 'Preparing', label: 'Preparing' }, { status: 'Cancelled', label: 'Cancel' }],
            },
            {
                order_number: 1,
                status: 'New',
                status_label: 'New',
                source: 'online',
                customer_name: 'Online Buyer',
                created_at_display: '01 Jan 2027, 11:55 AM IST',
                fulfillment_type: 'pickup',
                fulfillment_label: 'Pickup',
                delivery_address: null,
                items: [{ product_name: 'Test Chicken', quantity_grams: 500 }],
                total: '120.00',
                actions: [{ status: 'Confirmed', label: 'Confirm' }, { status: 'Cancelled', label: 'Cancel' }],
            },
        ]);
        await h.runPoll();
        const cards = h.doc.querySelectorAll('[data-order-number]');
        assert.strictEqual(cards[0].querySelector('.order-source-badge').textContent, 'Phone');
        assert.strictEqual(cards[1].querySelector('.order-source-badge'), null);
        """,
    )


def test_phone_order_page_running_total_js_calculates_accurately(app, shop_ids):
    alpha_id, chicken_id = shop_ids
    with app.app_context():
        mutton = Product(
            shop_id=alpha_id,
            name="Mutton Cut",
            category="Mutton",
            price=Decimal("333.33"),
            active=True,
            created_at=utc_now(),
        )
        db.session.add(mutton)
        db.session.commit()
        mutton_id = mutton.id

    staff_client, _ = _login_user(app, "owner@alpha.test")
    html = staff_client.get("/phone-order").data.decode("utf-8")
    script_match = re.search(r"<script>(.*?)</script>", html, re.DOTALL)
    assert script_match is not None
    page_script = script_match.group(1)

    node_test = f"""
const assert = require('assert');
const vm = require('vm');

const rows = [
    {{
        dataset: {{ productId: '{chicken_id}', price: '240.00' }},
        input: {{ value: '', listeners: {{}}, addEventListener(t, fn) {{ this.listeners[t] = fn; }} }},
        lineEl: {{ textContent: '₹0.00' }},
        presets: [{{ dataset: {{ qty: '500' }}, addEventListener(t, fn) {{ this.fn = fn; }} }}],
        querySelector(sel) {{ return sel === '.phone-order-qty-input' ? this.input : null; }},
        querySelectorAll(sel) {{ return sel === '.qty-preset-btn' ? this.presets : []; }},
    }},
    {{
        dataset: {{ productId: '{mutton_id}', price: '333.33' }},
        input: {{ value: '', listeners: {{}}, addEventListener(t, fn) {{ this.listeners[t] = fn; }} }},
        lineEl: {{ textContent: '₹0.00' }},
        presets: [],
        querySelector(sel) {{ return sel === '.phone-order-qty-input' ? this.input : null; }},
        querySelectorAll() {{ return []; }},
    }},
];
const totalEl = {{ textContent: '₹0.00' }};
const deliveryRadio = {{ checked: false, listeners: {{}}, addEventListener(t, fn) {{ this.listeners[t] = fn; }} }};
const pickupRadio = {{ checked: true, listeners: {{}}, addEventListener(t, fn) {{ this.listeners[t] = fn; }} }};
const addressGroup = {{ hidden: false }};
const addressInput = {{ required: true }};
const submitBtn = {{ disabled: false, textContent: 'Place Confirmed Phone Order' }};
const form = {{ listeners: {{}}, addEventListener(t, fn) {{ this.listeners[t] = fn; }} }};

const byId = {{
    'phone-order-form': form,
    'fulfillment_delivery': deliveryRadio,
    'fulfillment_pickup': pickupRadio,
    'delivery-address-group': addressGroup,
    'delivery_address': addressInput,
    'phone-order-total': totalEl,
    'phone-order-submit': submitBtn,
    'line-total-{chicken_id}': rows[0].lineEl,
    'line-total-{mutton_id}': rows[1].lineEl,
}};

const context = {{
    document: {{
        getElementById: (id) => byId[id] || null,
        querySelectorAll: (sel) => (sel === '.phone-order-product-row' ? rows : []),
    }},
    window: {{ addEventListener() {{}} }},
    Math,
    parseInt,
    String,
    Array,
}};
vm.runInNewContext({json.dumps(page_script)}, context);

// Pickup hides and unrequires delivery address.
assert.strictEqual(addressGroup.hidden, true);
assert.strictEqual(addressInput.required, false);

// Preset button sets 500g chicken -> ₹120.00.
rows[0].presets[0].fn();
assert.strictEqual(rows[0].input.value, '500');
assert.strictEqual(rows[0].lineEl.textContent, '₹120.00');
assert.strictEqual(totalEl.textContent, '₹120.00');

// Typing 750g mutton -> ₹250.00, running total ₹370.00.
rows[1].input.value = '750';
rows[1].input.listeners.input();
assert.strictEqual(rows[1].lineEl.textContent, '₹250.00');
assert.strictEqual(totalEl.textContent, '₹370.00');

// Switching to delivery reveals & requires address.
deliveryRadio.checked = true;
pickupRadio.checked = false;
deliveryRadio.listeners.change();
assert.strictEqual(addressGroup.hidden, false);
assert.strictEqual(addressInput.required, true);

// Submitting disables button to guard against double tap.
form.listeners.submit();
assert.strictEqual(submitBtn.disabled, true);
"""
    proc = subprocess.run(
        ["node", "-"],
        input=node_test,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"Node failed:\n{proc.stdout}\n{proc.stderr}"


def test_alembic_0003_adds_source_defaults_existing_orders_to_online_and_enforces_constraint(
    tmp_path
):
    db_file = tmp_path / "upgrade_source.sqlite"
    cfg = Config(str(ROOT_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")
    cfg.attributes["skip_logging_config"] = True

    command.upgrade(cfg, "0002_order_tracking_token")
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
            conn.execute(
                text(
                    "INSERT INTO orders (id, order_number, tracking_token, shop_id, customer_id, "
                    "customer_name, status, total, created_at, updated_at) "
                    "VALUES (1, 1, 'tok123456789012345678901234567890', 1, 1, 'Cust', 'New', 100.00, "
                    "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"
                )
            )

        command.upgrade(cfg, "0003_order_source")
        with engine.connect() as conn:
            sources = conn.execute(text("SELECT source FROM orders ORDER BY id")).scalars().all()
            assert sources == ["online"]

        # Check constraint rejects unsupported source values.
        import pytest
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO orders (id, order_number, tracking_token, shop_id, customer_id, "
                        "customer_name, status, source, total, created_at, updated_at) "
                        "VALUES (2, 2, 'tok223456789012345678901234567890', 1, 1, 'Cust', 'New', "
                        "'invalid_source', 100.00, '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
                    )
                )

        # Downgrade cleanly removes the column and constraint.
        command.downgrade(cfg, "0002_order_tracking_token")
        command.upgrade(cfg, "0003_order_source")
        with engine.connect() as conn:
            assert conn.execute(text("SELECT source FROM orders WHERE id = 1")).scalar_one() == "online"
    finally:
        engine.dispose()
