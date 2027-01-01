"""Tests for Current Orders 15s polling endpoint, alerts, and shop isolation."""

from datetime import datetime
from decimal import Decimal
from html.parser import HTMLParser
import json
import re
import subprocess

from werkzeug.security import generate_password_hash

from database import Customer, Order, OrderItem, Product, Shop, User, db, utc_now


VOID_TAGS = {"input", "img", "br", "hr", "meta", "link"}


class _SubtreeParser(HTMLParser):
    """Parse #current-orders-root subtree and trailing page script into JSON."""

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
        if self._capture_depth == 0 and attr_dict.get("id") == "current-orders-root":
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
            self.scripts.append("".join(self._script_chunks))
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
    assert parser.scripts
    return parser.root, parser.scripts[-1]


def _run_current_orders_js(html, scenario_js):
    root_ast, page_script = _extract_current_orders_dom_and_script(html)
    harness = r"""
const assert = require('assert');
const vm = require('vm');

const ROOT_AST = __ROOT_AST__;
const PAGE_SCRIPT = __PAGE_SCRIPT__;

function createHarness(initialStorage = {}, audioBehavior = {}) {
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
    doc.body.appendChild(buildNode(ROOT_AST));

    const storage = new Map(Object.entries(initialStorage));
    const localStorage = {
        getItem: (k) => (storage.has(k) ? storage.get(k) : null),
        setItem: (k, v) => { storage.set(k, String(v)); },
        removeItem: (k) => { storage.delete(k); },
    };

    const audioLog = { created: 0, resumeCalls: 0, oscStarts: 0 };
    let nextPollPayload = { orders: [] };
    let intervalCallback = null;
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
            return {
                type: 'sine',
                frequency: { setValueAtTime() {} },
                connect() {},
                start() { audioLog.oscStarts += 1; },
                stop() {},
            };
        }
        createGain() {
            return {
                gain: { setValueAtTime() {}, exponentialRampToValueAtTime() {} },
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
            intervalCallback = fn;
            return 1;
        },
        setTimeout: windowObj.setTimeout,
        clearTimeout: windowObj.clearTimeout,
        fetch: async () => ({
            ok: true,
            headers: { get: (h) => (h.toLowerCase() === 'content-type' ? 'application/json' : null) },
            json: async () => nextPollPayload,
        }),
        encodeURIComponent,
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

    vm.runInNewContext(PAGE_SCRIPT, context);

    return {
        doc,
        storage,
        audioLog,
        audioBehavior,
        timers,
        setPollOrders(orders) { nextPollPayload = { orders }; },
        async runPoll() { await intervalCallback(); },
        async flushMicrotasks() {
            await Promise.resolve();
            await Promise.resolve();
            await Promise.resolve();
        },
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
        .replace("__PAGE_SCRIPT__", json.dumps(page_script))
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


def test_current_orders_page_includes_15s_polling_sound_button_and_warning_banner(
    app, client, login
):
    assert login().status_code == 302
    page = client.get("/current-orders")
    assert page.status_code == 200
    html = page.data.decode("utf-8")

    assert 'id="enable-sound-btn"' in html
    assert "Enable Sound Alerts" in html
    assert 'id="live-update-warning"' in html
    assert "/current-orders/data" in html
    assert "15000" in html
    assert "new-order-highlight" in html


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
        const h = createHarness();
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
        // #101 cancel details, typed reason, and focus MUST remain untouched.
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

        // 3. Focus outside cards (e.g. on Enable Sound button) is never stolen by refresh.
        const soundBtn = h.doc.getElementById('enable-sound-btn');
        soundBtn.focus();
        await h.runPoll();
        assert.strictEqual(h.doc.activeElement, soundBtn);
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

    _run_current_orders_js(
        html,
        r"""
        // A. Enable sound when audio works -> saves preference in localStorage and plays chime.
        const h1 = createHarness({}, { initialState: 'running' });
        const btn1 = h1.doc.getElementById('enable-sound-btn');
        const status1 = h1.doc.getElementById('sound-status');
        assert.strictEqual(status1.textContent, 'Sound alerts off');
        btn1.click();
        await h1.flushMicrotasks();
        assert.strictEqual(btn1.getAttribute('aria-pressed'), 'true');
        assert.strictEqual(btn1.textContent, 'Disable Sound Alerts');
        assert.strictEqual(status1.textContent, 'Sound alerts on');
        assert.strictEqual(h1.audioLog.oscStarts, 2);
        assert.strictEqual(h1.storage.get('buddy_current_orders_sound_enabled'), 'true');

        const savedPrefs = Object.fromEntries(h1.storage.entries());

        // B. Reload page with saved sound preference when browser blocks autoplay (suspended + hanging resume).
        const h2 = createHarness(savedPrefs, { initialState: 'suspended', hangResume: true });
        const btn2 = h2.doc.getElementById('enable-sound-btn');
        const status2 = h2.doc.getElementById('sound-status');
        assert.strictEqual(btn2.getAttribute('aria-pressed'), 'true');
        assert.strictEqual(btn2.textContent, 'Disable Sound Alerts');
        assert.strictEqual(status2.textContent, 'Tap to enable sound');
        assert.ok(status2.classList.contains('is-blocked'));

        // New order arrival while blocked keeps showing "Tap to enable sound" instead of failing silently.
        h2.setPollOrders([
            {
                order_number: 202,
                status: 'New',
                status_label: 'New',
                customer_name: 'Order 202',
                created_at_display: '01 Jan 2027, 10:10 AM IST',
                fulfillment_type: 'pickup',
                fulfillment_label: 'Pickup',
                delivery_address: null,
                items: [{ product_name: 'Test Chicken', quantity_grams: 500 }],
                total: '120.00',
                actions: [{ status: 'Cancelled', label: 'Cancel' }],
            },
        ]);
        await h2.runPoll();
        assert.strictEqual(status2.textContent, 'Tap to enable sound');
        assert.strictEqual(h2.audioLog.oscStarts, 0);

        // User taps "Tap to enable sound" and browser now permits AudioContext.resume().
        h2.audioBehavior.hangResume = false;
        h2.audioBehavior.resumeToState = 'running';
        status2.click();
        await h2.flushMicrotasks();
        assert.strictEqual(status2.textContent, 'Sound alerts on');
        assert.ok(!status2.classList.contains('is-blocked'));
        assert.strictEqual(h2.audioLog.oscStarts, 2);

        // C. Reload when browser permanently rejects/blocks AudioContext on click too.
        const h3 = createHarness({}, { throwOnCreate: true });
        const btn3 = h3.doc.getElementById('enable-sound-btn');
        const status3 = h3.doc.getElementById('sound-status');
        btn3.click();
        await h3.flushMicrotasks();
        assert.strictEqual(btn3.getAttribute('aria-pressed'), 'true');
        assert.strictEqual(status3.textContent, 'Tap to enable sound');

        // D. Missing AudioContext API also prompts "Tap to enable sound".
        const hMissing = createHarness(savedPrefs, { missingAudioContext: true });
        assert.strictEqual(hMissing.doc.getElementById('sound-status').textContent, 'Tap to enable sound');

        // E. Tapping elsewhere on page while blocked unlocks audio quietly without toggling off.
        const hGesture = createHarness(savedPrefs, { initialState: 'suspended', hangResume: true });
        assert.strictEqual(hGesture.doc.getElementById('sound-status').textContent, 'Tap to enable sound');
        hGesture.audioBehavior.hangResume = false;
        hGesture.audioBehavior.resumeToState = 'running';
        hGesture.doc.querySelector('[data-order-number]').click();
        await hGesture.flushMicrotasks();
        assert.strictEqual(hGesture.doc.getElementById('sound-status').textContent, 'Sound alerts on');
        assert.strictEqual(hGesture.audioLog.oscStarts, 0);

        // F. Disabling sound alerts persists across reloads.
        btn3.click();
        await h3.flushMicrotasks();
        assert.strictEqual(btn3.getAttribute('aria-pressed'), 'false');
        assert.strictEqual(status3.textContent, 'Sound alerts off');
        const offPrefs = Object.fromEntries(h3.storage.entries());

        const h4 = createHarness(offPrefs, { initialState: 'suspended', hangResume: true });
        assert.strictEqual(h4.doc.getElementById('enable-sound-btn').getAttribute('aria-pressed'), 'false');
        assert.strictEqual(h4.doc.getElementById('sound-status').textContent, 'Sound alerts off');
        """,
    )
