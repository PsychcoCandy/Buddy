"""Tests for Current Orders 15s polling endpoint, alerts, and shop isolation."""

from datetime import datetime
from decimal import Decimal
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import subprocess

from werkzeug.security import generate_password_hash

from database import Customer, Order, OrderItem, Product, Shop, User, db, utc_now


ROOT_DIR = Path(__file__).resolve().parent.parent
VOID_TAGS = {"input", "img", "br", "hr", "meta", "link", "path", "circle", "rect", "line", "polyline"}


class _SubtreeParser(HTMLParser):
    """Parse #staff-layout subtree and trailing page script into JSON."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = None
        self._stack = []
        self._capture_depth = 0
        self._in_script = False
        self._script_chunks = []
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        attr_dict = dict(attrs)
        if tag == "script":
            self._in_script = True
            self._script_chunks = []
            return
        if self._capture_depth == 0 and attr_dict.get("id") == "staff-layout":
            node = {"tag": tag, "attrs": attr_dict, "children": []}
            self.root = node
            self._stack.append(node)
            self._capture_depth = 1
            return
        if self._capture_depth > 0:
            node = {"tag": tag, "attrs": attr_dict, "children": []}
            self._stack[-1]["children"].append(node)
            if tag not in VOID_TAGS:
                self._stack.append(node)
                self._capture_depth += 1

    def handle_endtag(self, tag):
        if tag == "script" and self._in_script:
            self._in_script = False
            chunk = "".join(self._script_chunks).strip()
            if chunk:
                self.scripts.append(chunk)
            return
        if self._capture_depth > 0 and tag not in VOID_TAGS:
            self._stack.pop()
            self._capture_depth -= 1

    def handle_data(self, data):
        if self._in_script:
            self._script_chunks.append(data)
            return
        if self._capture_depth > 0 and self._stack:
            self._stack[-1]["children"].append({"text": data})


def _extract_current_orders_dom_and_script(html):
    parser = _SubtreeParser()
    parser.feed(html)
    parser.close()
    assert parser.root is not None
    return parser.root, (parser.scripts[-1] if parser.scripts else "")


def _run_current_orders_js(html, scenario_js, *, run_page_script=True, extra_env=None):
    root_ast, page_script = _extract_current_orders_dom_and_script(html)
    if not run_page_script:
        page_script = ""
    staff_alerts_script = (ROOT_DIR / "static" / "staff_alerts.js").read_text(encoding="utf-8")
    harness = r"""
const assert = require('assert');
const vm = require('vm');

const ROOT_AST = __ROOT_AST__;
const STAFF_ALERTS_SCRIPT = __STAFF_ALERTS_SCRIPT__;
const PAGE_SCRIPT = __PAGE_SCRIPT__;
const ENV = __ENV__;

function createHarness(initialStorage = {}, audioBehavior = {}, customAst = ROOT_AST, customPageScript = PAGE_SCRIPT) {
    class ClassList {
        constructor(el) {
            this.el = el;
        }
        _tokens() {
            return (this.el.className || '').split(/\s+/).filter(Boolean);
        }
        _save(tokens) {
            this.el.className = tokens.join(' ');
        }
        contains(cls) {
            return this._tokens().includes(cls);
        }
        add(...classes) {
            const set = new Set(this._tokens());
            classes.forEach(c => set.add(c));
            this._save([...set]);
        }
        remove(...classes) {
            const removeSet = new Set(classes);
            this._save(this._tokens().filter(c => !removeSet.has(c)));
        }
        toggle(cls, force) {
            const exists = this.contains(cls);
            const want = force === undefined ? !exists : Boolean(force);
            if (want && !exists) this.add(cls);
            if (!want && exists) this.remove(cls);
            return want;
        }
    }

    class TextNode {
        constructor(text) {
            this.nodeType = 3;
            this.textContent = String(text);
            this.parentNode = null;
        }
    }

    class Element {
        constructor(tagName, ownerDoc) {
            this.nodeType = 1;
            this.tagName = tagName.toUpperCase();
            this.ownerDocument = ownerDoc;
            this.attrs = {};
            this.dataset = {};
            this.childNodes = [];
            this.parentNode = null;
            this.listeners = new Map();
            this.className = '';
            this.classList = new ClassList(this);
            this.hidden = false;
            this.open = false;
            this.value = '';
            this.type = '';
            this.name = '';
            this.method = '';
            this.action = '';
            this.maxLength = -1;
            this.required = false;
            this.placeholder = '';
            this.selectionStart = 0;
            this.selectionEnd = 0;
            this._id = '';
        }
        get id() { return this._id; }
        set id(val) { this._id = String(val); this.attrs.id = this._id; }
        get children() { return this.childNodes.filter(n => n.nodeType === 1); }
        get nextSibling() {
            if (!this.parentNode) return null;
            const siblings = this.parentNode.childNodes;
            const idx = siblings.indexOf(this);
            return idx >= 0 && idx + 1 < siblings.length ? siblings[idx + 1] : null;
        }
        get textContent() {
            return this.childNodes.map(n => n.textContent).join('');
        }
        set textContent(val) {
            this.childNodes.forEach(n => { n.parentNode = null; });
            this.childNodes = [];
            if (val !== '' && val !== null && val !== undefined) {
                this.appendChild(new TextNode(String(val)));
            }
        }
        setAttribute(k, v) {
            const val = String(v);
            this.attrs[k] = val;
            if (k === 'id') this._id = val;
            else if (k === 'class') this.className = val;
            else if (k === 'name') this.name = val;
            else if (k === 'type') this.type = val;
            else if (k === 'value') this.value = val;
            else if (k === 'hidden') this.hidden = true;
            else if (k === 'open') this.open = true;
            else if (k.startsWith('data-')) {
                const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
                this.dataset[camel] = val;
            }
        }
        getAttribute(k) {
            if (k === 'id') return this._id || null;
            if (k === 'class') return this.className || null;
            return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
        }
        removeAttribute(k) {
            delete this.attrs[k];
            if (k === 'hidden') this.hidden = false;
            if (k === 'open') this.open = false;
        }
        appendChild(node) {
            if (node.parentNode) node.parentNode.removeChild(node);
            node.parentNode = this;
            this.childNodes.push(node);
            return node;
        }
        removeChild(node) {
            const idx = this.childNodes.indexOf(node);
            if (idx === -1) throw new Error('Node not found');
            this.childNodes.splice(idx, 1);
            node.parentNode = null;
            if (
                node.nodeType === 1 &&
                this.ownerDocument.activeElement &&
                (node === this.ownerDocument.activeElement || node.contains(this.ownerDocument.activeElement))
            ) {
                this.ownerDocument.activeElement = this.ownerDocument.body;
            }
            return node;
        }
        insertBefore(node, refNode) {
            if (!refNode) return this.appendChild(node);
            if (node.parentNode) node.parentNode.removeChild(node);
            const idx = this.childNodes.indexOf(refNode);
            if (idx === -1) throw new Error('Reference node not found');
            node.parentNode = this;
            this.childNodes.splice(idx, 0, node);
            return node;
        }
        contains(other) {
            let cur = other;
            while (cur) {
                if (cur === this) return true;
                cur = cur.parentNode;
            }
            return false;
        }
        addEventListener(type, fn) {
            if (!this.listeners.has(type)) this.listeners.set(type, []);
            this.listeners.get(type).push(fn);
        }
        dispatchEvent(event) {
            const evt = Object.assign({
                type: '',
                target: this,
                defaultPrevented: false,
                preventDefault() { this.defaultPrevented = true; },
            }, event);
            let cur = this;
            while (cur) {
                const handlers = cur.listeners && cur.listeners.get(evt.type);
                if (handlers) {
                    handlers.slice().forEach(fn => fn.call(cur, evt));
                }
                cur = cur.parentNode;
            }
            return !evt.defaultPrevented;
        }
        click() {
            this.dispatchEvent({ type: 'click', target: this });
        }
        focus() {
            this.ownerDocument.activeElement = this;
        }
        _matches(selector) {
            if (selector === '[data-order-number]') return 'orderNumber' in this.dataset;
            if (selector === 'button[type="submit"]') return this.tagName === 'BUTTON' && this.type === 'submit';
            if (selector.startsWith('.')) return this.classList.contains(selector.slice(1));
            return this.tagName === selector.toUpperCase();
        }
        querySelectorAll(selector) {
            const results = [];
            const visit = (el) => {
                el.children.forEach(child => {
                    if (child._matches(selector)) results.push(child);
                    visit(child);
                });
            };
            visit(this);
            return results;
        }
        querySelector(selector) {
            return this.querySelectorAll(selector)[0] || null;
        }
    }

    class Document {
        constructor() {
            this.nodeType = 9;
            this.body = new Element('body', this);
            this.activeElement = this.body;
            this.listeners = new Map();
            this.body.parentNode = this;
        }
        createElement(tag) { return new Element(tag, this); }
        createTextNode(text) { return new TextNode(text); }
        getElementById(id) {
            const visit = (el) => {
                for (const child of el.children) {
                    if (child.id === id) return child;
                    const found = visit(child);
                    if (found) return found;
                }
                return null;
            };
            return visit(this.body);
        }
        querySelectorAll(selector) { return this.body.querySelectorAll(selector); }
        querySelector(selector) { return this.body.querySelector(selector); }
        addEventListener(type, fn) {
            if (!this.listeners.has(type)) this.listeners.set(type, []);
            this.listeners.get(type).push(fn);
        }
        dispatchEvent(event) {
            const handlers = this.listeners.get(event.type);
            if (handlers) handlers.slice().forEach(fn => fn.call(this, event));
        }
    }

    const doc = new Document();
    const buildNode = (ast) => {
        if ('text' in ast) return new TextNode(ast.text);
        const el = doc.createElement(ast.tag);
        Object.entries(ast.attrs || {}).forEach(([k, v]) => el.setAttribute(k, v));
        (ast.children || []).forEach(child => el.appendChild(buildNode(child)));
        return el;
    };
    doc.body.appendChild(buildNode(customAst));

    const storage = new Map(Object.entries(initialStorage));
    const localStorage = {
        getItem: (k) => (storage.has(k) ? storage.get(k) : null),
        setItem: (k, v) => { storage.set(k, String(v)); },
        removeItem: (k) => { storage.delete(k); },
    };

    const audioLog = {
        created: 0,
        resumeCalls: 0,
        oscStarts: 0,
        oscillators: [],
        gains: [],
    };
    let nextPollPayload = { orders: [] };
    let nextNewOrderIds = Array.isArray(audioBehavior.initialNewOrderIds)
        ? audioBehavior.initialNewOrderIds.slice()
        : [];
    const intervalCallbacks = [];
    const timers = [];

    class FakeAudioContext {
        constructor() {
            audioLog.created += 1;
            if (audioBehavior.throwOnCreate) {
                throw new Error('AudioContext blocked');
            }
            this.state = audioBehavior.initialState || 'running';
            this.currentTime = 0;
            this.destination = {};
            this._listeners = new Map();
        }
        addEventListener(type, fn) {
            if (!this._listeners.has(type)) this._listeners.set(type, []);
            this._listeners.get(type).push(fn);
        }
        resume() {
            audioLog.resumeCalls += 1;
            if (audioBehavior.hangResume) {
                return new Promise(() => {});
            }
            if (audioBehavior.rejectResume) {
                return Promise.reject(new Error('Autoplay not allowed'));
            }
            if (audioBehavior.resumeToState) {
                this.state = audioBehavior.resumeToState;
            }
            return Promise.resolve();
        }
        createOscillator() {
            const oscRecord = {
                type: 'sine',
                freqs: [],
                starts: [],
                stops: [],
            };
            audioLog.oscillators.push(oscRecord);
            const osc = {
                _type: 'sine',
                get type() { return this._type; },
                set type(val) { this._type = val; oscRecord.type = val; },
                frequency: {
                    setValueAtTime(val, at) { oscRecord.freqs.push({ val, at }); },
                },
                connect() {},
                start(at = 0) {
                    audioLog.oscStarts += 1;
                    oscRecord.starts.push(at);
                },
                stop(at = 0) {
                    oscRecord.stops.push(at);
                },
            };
            return osc;
        }
        createGain() {
            const gainRecord = { sets: [], ramps: [] };
            audioLog.gains.push(gainRecord);
            return {
                gain: {
                    setValueAtTime(val, at) { gainRecord.sets.push({ val, at }); },
                    exponentialRampToValueAtTime(val, at) { gainRecord.ramps.push({ val, at }); },
                },
                connect() {},
            };
        }
    }

    const windowObj = {
        localStorage,
        confirm: () => true,
        setTimeout: (fn, ms) => {
            const handle = { fn, ms, cleared: false };
            timers.push(handle);
            return handle;
        },
        clearTimeout: (handle) => {
            if (handle) handle.cleared = true;
        },
    };
    if (!audioBehavior.missingAudioContext) {
        windowObj.AudioContext = FakeAudioContext;
    }

    const context = {
        window: windowObj,
        document: doc,
        console,
        setInterval: (fn, ms) => {
            intervalCallbacks.push(fn);
            return intervalCallbacks.length;
        },
        setTimeout: windowObj.setTimeout,
        clearTimeout: windowObj.clearTimeout,
        fetch: async (url) => {
            if (String(url).startsWith('/current-orders/new-ids')) {
                if (audioBehavior.newIdsReject) {
                    throw new Error('New IDs network down');
                }
                const idsPayload = { order_ids: nextNewOrderIds.slice() };
                return {
                    ok: true,
                    headers: { get: (h) => (h.toLowerCase() === 'content-type' ? 'application/json' : null) },
                    json: async () => idsPayload,
                };
            }
            if (audioBehavior.pollReject) {
                throw new Error('Network down');
            }
            if (audioBehavior.pollStatus && audioBehavior.pollStatus >= 400) {
                return {
                    ok: false,
                    status: audioBehavior.pollStatus,
                    headers: { get: () => 'text/html' },
                    json: async () => ({}),
                };
            }
            const dataPayload = nextPollPayload;
            return {
                ok: true,
                headers: { get: (h) => (h.toLowerCase() === 'content-type' ? 'application/json' : null) },
                json: async () => dataPayload,
            };
        },
        encodeURIComponent,
        JSON,
        Promise,
        Set,
        Map,
        Array,
        Number,
        String,
        Boolean,
        Error,
    };
    windowObj.window = windowObj;

    vm.runInNewContext(STAFF_ALERTS_SCRIPT, context);
    if (customPageScript) {
        vm.runInNewContext(customPageScript, context);
    }

    const flushMicrotasks = async () => {
        for (let i = 0; i < 6; i += 1) {
            await Promise.resolve();
        }
    };

    return {
        doc,
        storage,
        audioLog,
        audioBehavior,
        timers,
        setPollOrders(orders) { nextPollPayload = { orders }; },
        setNewOrderIds(ids) { nextNewOrderIds = ids.slice(); },
        async runPoll() {
            await flushMicrotasks();
            for (const fn of intervalCallbacks) {
                await fn();
            }
            await flushMicrotasks();
        },
        flushMicrotasks,
        runPendingTimers() {
            timers.filter(t => !t.cleared).forEach(t => t.fn());
        },
    };
}

(async () => {
__SCENARIO_JS__
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
"""
    script = (
        harness
        .replace("__ROOT_AST__", json.dumps(root_ast))
        .replace("__STAFF_ALERTS_SCRIPT__", json.dumps(staff_alerts_script))
        .replace("__PAGE_SCRIPT__", json.dumps(page_script))
        .replace("__ENV__", json.dumps(extra_env or {}))
        .replace("__SCENARIO_JS__", scenario_js)
    )
    proc = subprocess.run(
        ["node", "-"],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"Node harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def _seed_order_for_alpha(app, order_number=9101, status="New"):
    with app.app_context():
        shop = Shop.query.filter_by(subdomain="alpha").one()
        product = Product.query.filter_by(shop_id=shop.id).one()
        customer = Customer(
            shop_id=shop.id,
            name="Alpha Seed Buyer",
            phone=f"98765{order_number:05d}",
            created_at=utc_now(),
        )
        db.session.add(customer)
        db.session.flush()
        order = Order(
            order_number=order_number,
            shop_id=shop.id,
            customer_id=customer.id,
            customer_name="Alpha Seed Buyer",
            fulfillment_type="pickup",
            status=status,
            total=Decimal("120.00"),
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        db.session.add(order)
        db.session.flush()
        db.session.add(OrderItem(
            order_id=order.id,
            product_id=product.id,
            product_name=product.name,
            quantity_grams=500,
            unit_price=product.price,
            line_total=Decimal("120.00"),
        ))
        db.session.commit()
        return order.id


def login_staff(app, email, password):
    client = app.test_client()
    assert client.get("/login").status_code == 200
    with client.session_transaction() as session:
        token = session["csrf_token"]
    res = client.post(
        "/login",
        data={"email": email, "password": password, "csrf_token": token},
    )
    assert res.status_code == 302
    return client


def test_current_orders_data_requires_auth_and_returns_401_json(client):
    res = client.get("/current-orders/data")
    assert res.status_code == 401
    assert res.is_json
    assert res.headers["Cache-Control"] == "no-store, private"


def test_current_orders_data_is_shop_scoped_and_excludes_completed_orders(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    checkout = client.get("/shop/alpha/checkout")
    key = re.search(br'name="checkout_key"\s+value="([^"]+)"', checkout.data).group(1).decode()
    assert client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Alpha Live Buyer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    ).status_code == 200

    with app.app_context():
        beta = Shop(name="Beta Meats", subdomain="beta", active=True, created_at=utc_now())
        db.session.add(beta)
        db.session.flush()
        beta_prod = Product(
            shop_id=beta.id,
            name="Beta Chicken",
            category="Chicken",
            price=Decimal("300.00"),
            active=True,
            created_at=utc_now(),
        )
        beta_cust = Customer(
            shop_id=beta.id,
            name="Beta Secret Buyer",
            phone="9876543211",
            created_at=utc_now(),
        )
        db.session.add_all([beta_prod, beta_cust])
        db.session.flush()
        beta_order = Order(
            order_number=1,
            shop_id=beta.id,
            customer_id=beta_cust.id,
            customer_name="Beta Secret Buyer",
            fulfillment_type="pickup",
            status="New",
            total=Decimal("150.00"),
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        db.session.add(beta_order)
        db.session.flush()
        db.session.add(OrderItem(
            order_id=beta_order.id,
            product_id=beta_prod.id,
            product_name="Beta Chicken",
            quantity_grams=500,
            unit_price=Decimal("300.00"),
            line_total=Decimal("150.00"),
        ))
        db.session.commit()

    alpha_client = login_staff(app, "owner@alpha.test", "correct-test-password")
    data_res = alpha_client.get("/current-orders/data")
    assert data_res.status_code == 200
    assert data_res.headers["Cache-Control"] == "no-store, private"
    payload = data_res.get_json()
    assert len(payload["orders"]) == 1
    assert payload["orders"][0]["customer_name"] == "Alpha Live Buyer"
    assert payload["orders"][0]["status"] == "New"
    assert payload["orders"][0]["total"] == "120.00"


def test_current_orders_new_ids_requires_auth_and_returns_401_json(client):
    res = client.get("/current-orders/new-ids")
    assert res.status_code == 401
    assert res.is_json
    assert res.headers["Cache-Control"] == "no-store, private"


def test_current_orders_new_ids_returns_all_pages_for_own_shop_only(app):
    # Seed 30 New orders (> 25/page) and 2 Confirmed orders for Alpha, plus 1 New order for Beta.
    with app.app_context():
        alpha = Shop.query.filter_by(subdomain="alpha").one()
        alpha_prod = Product.query.filter_by(shop_id=alpha.id).one()
        alpha_cust = Customer(
            shop_id=alpha.id,
            name="Alpha Bulk",
            phone="9876543210",
            created_at=utc_now(),
        )
        beta = Shop(name="Beta Meats", subdomain="beta", active=True, created_at=utc_now())
        db.session.add_all([alpha_cust, beta])
        db.session.flush()

        for num in range(1, 33):
            status = "New" if num <= 30 else "Confirmed"
            o = Order(
                order_number=num,
                shop_id=alpha.id,
                customer_id=alpha_cust.id,
                customer_name="Alpha Bulk",
                fulfillment_type="pickup",
                status=status,
                total=Decimal("120.00"),
                created_at=utc_now(),
                updated_at=utc_now(),
            )
            db.session.add(o)
            db.session.flush()
            db.session.add(OrderItem(
                order_id=o.id,
                product_id=alpha_prod.id,
                product_name=alpha_prod.name,
                quantity_grams=500,
                unit_price=alpha_prod.price,
                line_total=Decimal("120.00"),
            ))

        beta_prod = Product(
            shop_id=beta.id,
            name="Beta Chicken",
            category="Chicken",
            price=Decimal("300.00"),
            active=True,
            created_at=utc_now(),
        )
        beta_cust = Customer(
            shop_id=beta.id,
            name="Beta Buyer",
            phone="9876543211",
            created_at=utc_now(),
        )
        db.session.add_all([beta_prod, beta_cust])
        db.session.flush()
        beta_order = Order(
            order_number=999,
            shop_id=beta.id,
            customer_id=beta_cust.id,
            customer_name="Beta Buyer",
            fulfillment_type="pickup",
            status="New",
            total=Decimal("150.00"),
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        db.session.add(beta_order)
        db.session.flush()
        db.session.add(OrderItem(
            order_id=beta_order.id,
            product_id=beta_prod.id,
            product_name="Beta Chicken",
            quantity_grams=500,
            unit_price=Decimal("300.00"),
            line_total=Decimal("150.00"),
        ))
        db.session.commit()

    alpha_client = login_staff(app, "owner@alpha.test", "correct-test-password")
    res = alpha_client.get("/current-orders/new-ids")
    assert res.status_code == 200
    assert res.headers["Cache-Control"] == "no-store, private"
    payload = res.get_json()
    assert set(payload["order_ids"]) == set(range(1, 31))
    assert len(payload["order_ids"]) == 30
    assert 31 not in payload["order_ids"]
    assert 32 not in payload["order_ids"]
    assert 999 not in payload["order_ids"]


def test_staff_alerts_script_loaded_on_all_staff_pages_only(app, client, login):
    # Never present on login or customer pages.
    for public_path in ("/login", "/shop/alpha", "/shop/alpha/menu"):
        pub_html = client.get(public_path).data.decode("utf-8")
        assert "staff_alerts.js" not in pub_html
        assert "staff-new-order-banner" not in pub_html

    assert login().status_code == 302
    for staff_path in (
        "/dashboard",
        "/current-orders",
        "/orders",
        "/phone-order",
        "/search-order",
        "/products",
        "/products/new",
    ):
        staff_html = client.get(staff_path).data.decode("utf-8")
        assert "/static/staff_alerts.js" in staff_html
        assert 'id="staff-new-order-banner"' in staff_html
        assert 'id="staff-sound-prompt"' in staff_html


def test_current_orders_page_includes_15s_polling_sound_button_and_warning_banner(
    app, client, login
):
    assert login().status_code == 302
    page = client.get("/current-orders")
    assert page.status_code == 200
    html = page.data.decode("utf-8")

    assert 'id="sound-toggle"' in html
    assert 'role="switch"' in html
    assert 'aria-checked="true"' in html
    assert "Sound alerts" in html
    assert "Enable Sound Alerts" not in html
    assert 'id="live-update-warning"' in html
    assert "Tap anywhere to turn on sound" in html
    assert "/static/staff_alerts.js" in html
    assert "/current-orders/data" in html
    assert "15000" in html
    assert "new-order-highlight" in html
    # current_orders.html must not contain its own duplicate sound player.
    assert "playChime" not in html
    assert "AudioContext" not in html


def test_current_orders_refresh_preserves_open_cancel_form_reason_and_focus(
    app, client, login
):
    _seed_order_for_alpha(app, order_number=101, status="New")
    assert login().status_code == 302
    page = client.get("/current-orders")
    assert page.status_code == 200
    html = page.data.decode("utf-8")

    _run_current_orders_js(
        html,
        r"""
        const h = createHarness({}, { initialNewOrderIds: [101] });
        await h.flushMicrotasks();
        const card101 = h.doc.querySelector('[data-order-number]');
        const details101 = card101.querySelector('.cancel-details');
        const reasonInput = h.doc.getElementById('cancel-reason-101');
        assert.ok(details101 && reasonInput, 'SSR cancel form should exist');

        // Staff opens Cancel form, types a reason, and keeps focus + selection inside it.
        details101.open = true;
        reasonInput.value = 'Customer called to cancel';
        reasonInput.focus();
        reasonInput.selectionStart = 9;
        reasonInput.selectionEnd = 15;

        // 1. Same order payload returned by 15s refresh: nothing closed, erased, or blurred.
        h.setNewOrderIds([101]);
        h.setPollOrders([{
            order_number: 101,
            status: 'New',
            status_label: 'New',
            customer_name: 'Alpha Seed Buyer',
            created_at_display: '01 Jan 2027, 10:00 AM IST',
            fulfillment_type: 'pickup',
            fulfillment_label: 'Pickup',
            delivery_address: null,
            items: [{ product_name: 'Test Chicken', quantity_grams: 500 }],
            total: '120.00',
            actions: [
                { status: 'Confirmed', label: 'Confirm' },
                { status: 'Cancelled', label: 'Cancel' },
            ],
        }]);
        await h.runPoll();

        assert.strictEqual(h.doc.getElementById('cancel-reason-101'), reasonInput);
        assert.strictEqual(details101.open, true);
        assert.strictEqual(reasonInput.value, 'Customer called to cancel');
        assert.strictEqual(h.doc.activeElement, reasonInput);
        assert.strictEqual(reasonInput.selectionStart, 9);
        assert.strictEqual(reasonInput.selectionEnd, 15);

        // 2. New order #102 arrives at top while #101 transitions to Confirmed:
        // #101 cancel details, typed reason, and focus MUST remain untouched,
        // and sound plays ONCE (not twice!).
        h.setNewOrderIds([102]);
        h.setPollOrders([
            {
                order_number: 102,
                status: 'New',
                status_label: 'New',
                customer_name: 'Fresh Arrival',
                created_at_display: '01 Jan 2027, 10:05 AM IST',
                fulfillment_type: 'pickup',
                fulfillment_label: 'Pickup',
                delivery_address: null,
                items: [{ product_name: 'Test Chicken', quantity_grams: 1000 }],
                total: '240.00',
                actions: [
                    { status: 'Confirmed', label: 'Confirm' },
                    { status: 'Cancelled', label: 'Cancel' },
                ],
            },
            {
                order_number: 101,
                status: 'Confirmed',
                status_label: 'Confirmed',
                customer_name: 'Alpha Seed Buyer',
                created_at_display: '01 Jan 2027, 10:00 AM IST',
                fulfillment_type: 'pickup',
                fulfillment_label: 'Pickup',
                delivery_address: null,
                items: [{ product_name: 'Test Chicken', quantity_grams: 500 }],
                total: '120.00',
                actions: [
                    { status: 'Preparing', label: 'Preparing' },
                    { status: 'Cancelled', label: 'Cancel' },
                ],
            },
        ]);
        await h.runPoll();

        assert.strictEqual(h.audioLog.oscStarts, 2);
        const cards = h.doc.querySelectorAll('[data-order-number]');
        assert.strictEqual(cards.length, 2);
        assert.strictEqual(cards[0].dataset.orderNumber, '102');
        assert.ok(cards[0].classList.contains('new-order-highlight'));
        assert.strictEqual(cards[1], card101);
        assert.strictEqual(cards[1].querySelector('.cancel-details'), details101);
        assert.strictEqual(details101.open, true);
        assert.strictEqual(reasonInput.value, 'Customer called to cancel');
        assert.strictEqual(h.doc.activeElement, reasonInput);
        assert.strictEqual(reasonInput.selectionStart, 9);
        assert.strictEqual(reasonInput.selectionEnd, 15);
        assert.ok(cards[1].querySelector('.order-actions').textContent.includes('Preparing'));

        // 3. Focus outside cards (e.g. on Sound alerts toggle) is never stolen by refresh.
        const soundToggle = h.doc.getElementById('sound-toggle');
        soundToggle.focus();
        await h.runPoll();
        assert.strictEqual(h.doc.activeElement, soundToggle);
        assert.strictEqual(h.audioLog.oscStarts, 2);
        """,
    )


def test_current_orders_persists_sound_setting_and_prompts_when_audio_blocked(
    app, client, login
):
    _seed_order_for_alpha(app, order_number=201, status="New")
    assert login().status_code == 302
    page = client.get("/current-orders")
    assert page.status_code == 200
    html = page.data.decode("utf-8")

    phone_html = client.get("/phone-order").data.decode("utf-8")
    phone_ast, _ = _extract_current_orders_dom_and_script(phone_html)

    _run_current_orders_js(
        html,
        r"""
        // A. Sound alerts start ON by default (ignoring old buddy_current_orders_sound_enabled).
        const h1 = createHarness(
            { buddy_current_orders_sound_enabled: 'false' },
            { initialState: 'running', initialNewOrderIds: [201] }
        );
        await h1.flushMicrotasks();
        const toggle1 = h1.doc.getElementById('sound-toggle');
        const state1 = h1.doc.getElementById('sound-switch-state');
        const status1 = h1.doc.getElementById('sound-status');
        assert.strictEqual(toggle1.getAttribute('aria-checked'), 'true');
        assert.strictEqual(state1.textContent, 'On');
        assert.strictEqual(status1.hidden, true);
        assert.strictEqual(status1.textContent, '');

        // Toggling OFF saves preference and applies on other staff pages (e.g. phone-order).
        toggle1.click();
        await h1.flushMicrotasks();
        assert.strictEqual(toggle1.getAttribute('aria-checked'), 'false');
        assert.strictEqual(state1.textContent, 'Off');
        assert.strictEqual(h1.storage.get('buddy_staff_sound_enabled'), 'false');

        const hPhoneOff = createHarness(
            Object.fromEntries(h1.storage.entries()),
            { initialState: 'running', initialNewOrderIds: [201] },
            ENV.phoneAst,
            ''
        );
        await hPhoneOff.flushMicrotasks();
        hPhoneOff.setNewOrderIds([202, 201]);
        await hPhoneOff.runPoll();
        assert.strictEqual(hPhoneOff.audioLog.oscStarts, 0);
        assert.strictEqual(hPhoneOff.doc.getElementById('staff-new-order-banner').hidden, false);

        // Toggling ON resumes and plays confirmation bell ring.
        toggle1.click();
        await h1.flushMicrotasks();
        assert.strictEqual(toggle1.getAttribute('aria-checked'), 'true');
        assert.strictEqual(state1.textContent, 'On');
        assert.strictEqual(h1.storage.get('buddy_staff_sound_enabled'), 'true');
        assert.strictEqual(h1.audioLog.oscStarts, 2);

        // B. Browser blocks autoplay (suspended + hanging resume) on Current Orders:
        // Switch stays ON and shows "Tap anywhere to turn on sound".
        const h2 = createHarness(
            {},
            { initialState: 'suspended', hangResume: true, initialNewOrderIds: [201] }
        );
        await h2.flushMicrotasks();
        const toggle2 = h2.doc.getElementById('sound-toggle');
        const status2 = h2.doc.getElementById('sound-status');
        assert.strictEqual(toggle2.getAttribute('aria-checked'), 'true');
        assert.strictEqual(status2.hidden, false);
        assert.strictEqual(status2.textContent, 'Tap anywhere to turn on sound');
        assert.ok(status2.classList.contains('is-blocked'));

        // New order arrival while blocked keeps showing "Tap anywhere to turn on sound".
        h2.setNewOrderIds([202, 201]);
        await h2.runPoll();
        assert.strictEqual(status2.hidden, false);
        assert.strictEqual(status2.textContent, 'Tap anywhere to turn on sound');
        assert.strictEqual(h2.audioLog.oscStarts, 0);

        // User taps the prompt -> audio unlocks and prompt disappears.
        h2.audioBehavior.hangResume = false;
        h2.audioBehavior.resumeToState = 'running';
        status2.click();
        await h2.flushMicrotasks();
        assert.strictEqual(status2.hidden, true);
        assert.ok(!status2.classList.contains('is-blocked'));
        assert.strictEqual(h2.audioLog.oscStarts, 2);

        // C. Audio blocked on another staff page (/phone-order) shows "Tap anywhere to turn on sound"
        // and unlocks on first tap anywhere on the page.
        const hPhoneBlocked = createHarness(
            {},
            { initialState: 'suspended', hangResume: true, initialNewOrderIds: [201] },
            ENV.phoneAst,
            ''
        );
        await hPhoneBlocked.flushMicrotasks();
        const phonePrompt = hPhoneBlocked.doc.getElementById('staff-sound-prompt');
        assert.strictEqual(phonePrompt.hidden, false);
        assert.strictEqual(phonePrompt.textContent, 'Tap anywhere to turn on sound');
        hPhoneBlocked.audioBehavior.hangResume = false;
        hPhoneBlocked.audioBehavior.resumeToState = 'running';
        hPhoneBlocked.doc.getElementById('phone-order-form').click();
        await hPhoneBlocked.flushMicrotasks();
        assert.strictEqual(phonePrompt.hidden, true);

        // D. Browser permanently blocks AudioContext -> still prompts "Tap anywhere to turn on sound".
        const h3 = createHarness({}, { throwOnCreate: true, initialNewOrderIds: [201] });
        await h3.flushMicrotasks();
        const status3 = h3.doc.getElementById('sound-status');
        assert.strictEqual(h3.doc.getElementById('sound-toggle').getAttribute('aria-checked'), 'true');
        assert.strictEqual(status3.hidden, false);
        assert.strictEqual(status3.textContent, 'Tap anywhere to turn on sound');

        // E. Missing AudioContext API also prompts "Tap anywhere to turn on sound".
        const hMissing = createHarness({}, { missingAudioContext: true, initialNewOrderIds: [201] });
        await hMissing.flushMicrotasks();
        assert.strictEqual(hMissing.doc.getElementById('sound-status').hidden, false);
        assert.strictEqual(hMissing.doc.getElementById('sound-status').textContent, 'Tap anywhere to turn on sound');

        // F. Warning banner starts hidden, shows on /current-orders/data poll failure, and hides on recovery.
        const banner = h1.doc.getElementById('live-update-warning');
        assert.strictEqual(banner.hidden, true);
        h1.audioBehavior.pollReject = true;
        await h1.runPoll();
        assert.strictEqual(banner.hidden, false);
        h1.audioBehavior.pollReject = false;
        h1.audioBehavior.pollStatus = 500;
        await h1.runPoll();
        assert.strictEqual(banner.hidden, false);
        h1.audioBehavior.pollStatus = 200;
        await h1.runPoll();
        assert.strictEqual(banner.hidden, true);

        // G. Telephone bell ring uses two rapid-strike bell tones (~1s, loud with smooth fade) once per alert.
        const hBell = createHarness({}, { initialState: 'running', initialNewOrderIds: [] });
        await hBell.flushMicrotasks();
        hBell.setNewOrderIds([302, 301]);
        hBell.setPollOrders([
            {
                order_number: 301,
                status: 'New',
                status_label: 'New',
                customer_name: 'Bell Buyer 1',
                created_at_display: '01 Jan 2027, 10:15 AM IST',
                fulfillment_type: 'pickup',
                fulfillment_label: 'Pickup',
                delivery_address: null,
                items: [{ product_name: 'Test Chicken', quantity_grams: 500 }],
                total: '120.00',
                actions: [{ status: 'Confirmed', label: 'Confirm' }],
            },
            {
                order_number: 302,
                status: 'New',
                status_label: 'New',
                customer_name: 'Bell Buyer 2',
                created_at_display: '01 Jan 2027, 10:16 AM IST',
                fulfillment_type: 'pickup',
                fulfillment_label: 'Pickup',
                delivery_address: null,
                items: [{ product_name: 'Test Chicken', quantity_grams: 500 }],
                total: '120.00',
                actions: [{ status: 'Confirmed', label: 'Confirm' }],
            },
        ]);
        await hBell.runPoll();
        assert.strictEqual(hBell.audioLog.oscStarts, 2);
        assert.strictEqual(hBell.audioLog.oscillators.length, 2);
        assert.notStrictEqual(
            hBell.audioLog.oscillators[0].freqs[0].val,
            hBell.audioLog.oscillators[1].freqs[0].val
        );
        assert.ok(hBell.audioLog.oscillators.every(o => o.stops[0] >= 0.9 && o.stops[0] <= 1.2));
        const masterGain = hBell.audioLog.gains[0];
        assert.ok(masterGain.sets[0].val >= 0.5);
        assert.ok(masterGain.ramps[0].val <= 0.01 && masterGain.ramps[0].at >= 0.9);
        assert.ok(hBell.audioLog.gains[1].sets.length > 10);
        assert.ok(hBell.audioLog.gains[2].sets.length > 10);
        """,
        extra_env={"phoneAst": phone_ast},
    )


def test_staff_alerts_work_on_other_staff_pages_without_reload_and_deduplicate_across_pages(
    app, client, login
):
    assert login().status_code == 302
    phone_html = client.get("/phone-order").data.decode("utf-8")
    products_html = client.get("/products").data.decode("utf-8")
    current_html = client.get("/current-orders").data.decode("utf-8")

    products_ast, _ = _extract_current_orders_dom_and_script(products_html)
    current_ast, current_script = _extract_current_orders_dom_and_script(current_html)

    _run_current_orders_js(
        phone_html,
        r"""
        // 1. Staff starts filling a phone order; new order #55 arrives without reloading or losing form values.
        const hPhone = createHarness({}, { initialState: 'running', initialNewOrderIds: [] });
        await hPhone.flushMicrotasks();
        const nameInput = hPhone.doc.getElementById('name');
        nameInput.value = 'Half Filled Caller';
        const banner = hPhone.doc.getElementById('staff-new-order-banner');
        const bannerText = hPhone.doc.getElementById('staff-new-order-text');
        const viewLink = banner.querySelector('.staff-alert-view-btn');
        assert.strictEqual(banner.hidden, true);
        assert.strictEqual(viewLink.getAttribute('href'), '/current-orders');

        hPhone.setNewOrderIds([55]);
        await hPhone.runPoll();
        assert.strictEqual(banner.hidden, false);
        assert.strictEqual(bannerText.textContent, 'New order #55');
        assert.strictEqual(hPhone.audioLog.oscStarts, 2);
        assert.strictEqual(nameInput.value, 'Half Filled Caller');

        // Dismiss hides banner and does not repeat on subsequent polls for #55.
        hPhone.doc.getElementById('staff-new-order-dismiss').click();
        assert.strictEqual(banner.hidden, true);
        await hPhone.runPoll();
        assert.strictEqual(banner.hidden, true);
        assert.strictEqual(hPhone.audioLog.oscStarts, 2);

        // 2. Navigating to Current Orders does NOT repeat sound for #55.
        const savedAfterPhone = Object.fromEntries(hPhone.storage.entries());
        const hCurrent = createHarness(
            savedAfterPhone,
            { initialState: 'running', initialNewOrderIds: [55] },
            ENV.currentAst,
            ENV.currentScript
        );
        await hCurrent.flushMicrotasks();
        assert.strictEqual(hCurrent.audioLog.oscStarts, 0);
        assert.strictEqual(hCurrent.doc.getElementById('staff-new-order-banner').hidden, true);

        // 3. Order #56 arrives DURING page change to Products -> still rings and shows banner immediately.
        const hProducts = createHarness(
            savedAfterPhone,
            { initialState: 'running', initialNewOrderIds: [56, 55] },
            ENV.productsAst,
            ''
        );
        await hProducts.flushMicrotasks();
        assert.strictEqual(hProducts.audioLog.oscStarts, 2);
        assert.strictEqual(hProducts.doc.getElementById('staff-new-order-banner').hidden, false);
        assert.strictEqual(hProducts.doc.getElementById('staff-new-order-text').textContent, 'New order #56');

        // 4. Different shop IDs keep separate announced lists in localStorage.
        const shop2Ast = JSON.parse(JSON.stringify(ENV.productsAst));
        shop2Ast.attrs['data-shop-id'] = '2';
        const hShop2 = createHarness(
            Object.fromEntries(hProducts.storage.entries()),
            { initialState: 'running', initialNewOrderIds: [55] },
            shop2Ast,
            ''
        );
        await hShop2.flushMicrotasks();
        assert.ok(hShop2.storage.has('buddy_staff_announced_orders:1'));
        assert.ok(hShop2.storage.has('buddy_staff_announced_orders:2'));
        assert.strictEqual(hShop2.audioLog.oscStarts, 0);
        """,
        run_page_script=False,
        extra_env={
            "productsAst": products_ast,
            "currentAst": current_ast,
            "currentScript": current_script,
        },
    )
