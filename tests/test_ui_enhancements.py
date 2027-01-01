"""Tests for the 10 storefront and staff UI/navigation enhancements."""

from html.parser import HTMLParser
import json
from pathlib import Path
import re
import subprocess

from database import Product, Shop, db, get_products_by_shop, utc_now


ROOT_DIR = Path(__file__).resolve().parent.parent
VOID_TAGS = {"input", "img", "br", "hr", "meta", "link", "path", "circle", "rect", "line", "polyline"}


class _DomParser(HTMLParser):
    """Parse an HTML document into a lightweight element AST for Node tests."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = {"tag": "body", "attrs": {}, "children": []}
        self._stack = [self.root]
        self._in_script = False
        self._script_chunks = []
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        attr_dict = dict(attrs)
        if tag == "script":
            self._in_script = True
            self._script_chunks = []
            return
        node = {"tag": tag, "attrs": attr_dict, "children": []}
        self._stack[-1]["children"].append(node)
        if tag not in VOID_TAGS:
            self._stack.append(node)

    def handle_endtag(self, tag):
        if tag == "script" and self._in_script:
            self._in_script = False
            self.scripts.append("".join(self._script_chunks))
            return
        if tag not in VOID_TAGS and len(self._stack) > 1:
            for idx in range(len(self._stack) - 1, 0, -1):
                if self._stack[idx]["tag"] == tag:
                    del self._stack[idx:]
                    break

    def handle_data(self, data):
        if self._in_script:
            self._script_chunks.append(data)
            return
        self._stack[-1]["children"].append({"text": data})


def _run_dom_script(html, script_source, scenario_js, extra_env=None):
    parser = _DomParser()
    parser.feed(html)
    parser.close()

    env_json = json.dumps(extra_env or {})
    harness = r"""
const assert = require('assert');
const vm = require('vm');

const BODY_AST = __BODY_AST__;
const SCRIPT_SOURCE = __SCRIPT_SOURCE__;
const ENV = __ENV__;

class ClassList {
    constructor(el) { this.el = el; }
    _tokens() { return (this.el.className || '').split(/\s+/).filter(Boolean); }
    _save(tokens) { this.el.className = tokens.join(' '); }
    contains(cls) { return this._tokens().includes(cls); }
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
        this.checked = false;
        this.required = false;
        this.value = '';
        this.type = '';
        this.name = '';
        this.href = '';
        this._id = '';
    }
    get id() { return this._id; }
    set id(val) { this._id = String(val); this.attrs.id = this._id; }
    get children() { return this.childNodes.filter(n => n.nodeType === 1); }
    get textContent() { return this.childNodes.map(n => n.textContent).join(''); }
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
        else if (k === 'href') this.href = val;
        else if (k === 'hidden') this.hidden = true;
        else if (k === 'checked') this.checked = true;
        else if (k === 'required') this.required = true;
        else if (k.startsWith('data-')) {
            const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
            this.dataset[camel] = val;
        }
    }
    getAttribute(k) {
        if (k === 'id') return this._id || null;
        if (k === 'class') return this.className || null;
        if (k === 'href') return this.href || null;
        return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
    }
    removeAttribute(k) {
        delete this.attrs[k];
        if (k === 'hidden') this.hidden = false;
        if (k === 'checked') this.checked = false;
        if (k === 'required') this.required = false;
    }
    appendChild(node) {
        if (node.parentNode) node.parentNode.removeChild(node);
        node.parentNode = this;
        this.childNodes.push(node);
        return node;
    }
    removeChild(node) {
        const idx = this.childNodes.indexOf(node);
        if (idx >= 0) {
            this.childNodes.splice(idx, 1);
            node.parentNode = null;
        }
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
            propagationStopped: false,
            preventDefault() { this.defaultPrevented = true; },
            stopPropagation() { this.propagationStopped = true; },
        }, event);
        let cur = this;
        while (cur && !evt.propagationStopped) {
            const handlers = cur.listeners && cur.listeners.get(evt.type);
            if (handlers) handlers.slice().forEach(fn => fn.call(cur, evt));
            cur = cur.parentNode;
        }
        return !evt.defaultPrevented;
    }
    click() { this.dispatchEvent({ type: 'click', target: this }); }
    focus() { this.ownerDocument.activeElement = this; }
    _matches(selector) {
        if (selector === '.product-card form') {
            return this.tagName === 'FORM' && this.parentNode && this.parentNode.classList.contains('product-card');
        }
        if (selector === 'input[name="quantity"]') {
            return this.tagName === 'INPUT' && this.name === 'quantity';
        }
        if (selector === 'nav.navbar[data-shop-subdomain]') {
            return this.tagName === 'NAV' && this.classList.contains('navbar') && ('shopSubdomain' in this.dataset);
        }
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
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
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
    createElementNS(_ns, tag) { return new Element(tag, this); }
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

function runScript(ast, initialStorage = {}, throwStorage = false, pathname = '/') {
    const doc = new Document();
    const build = (nodeAst) => {
        if ('text' in nodeAst) return new TextNode(nodeAst.text);
        const el = doc.createElement(nodeAst.tag);
        Object.entries(nodeAst.attrs || {}).forEach(([k, v]) => el.setAttribute(k, v));
        (nodeAst.children || []).forEach(child => el.appendChild(build(child)));
        return el;
    };
    (ast.children || []).forEach(child => doc.body.appendChild(build(child)));

    const storage = new Map(Object.entries(initialStorage));
    const localStorage = {
        getItem: (k) => {
            if (throwStorage) throw new Error('Storage denied');
            return storage.has(k) ? storage.get(k) : null;
        },
        setItem: (k, v) => {
            if (throwStorage) throw new Error('Storage denied');
            storage.set(k, String(v));
        },
    };
    const windowObj = {
        localStorage,
        location: { pathname },
    };
    const context = {
        window: windowObj,
        document: doc,
        navigator: {},
        URLSearchParams,
        fetch: async () => ({ ok: true }),
        JSON,
        Set,
        Map,
        Array,
        String,
        Boolean,
        Error,
        console,
    };
    windowObj.window = windowObj;
    vm.runInNewContext(SCRIPT_SOURCE, context);
    return { doc, storage };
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
        .replace("__BODY_AST__", json.dumps(parser.root))
        .replace("__SCRIPT_SOURCE__", json.dumps(script_source))
        .replace("__ENV__", env_json)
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
    assert proc.returncode == 0, f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def _login_owner(app):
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
    return staff


def test_home_removes_product_cards_and_keeps_category_filters_on_both_routings(
    app, client
):
    with app.app_context():
        shop = Shop.query.filter_by(subdomain="alpha").one()
        db.session.add(
            Product(
                shop_id=shop.id,
                name="Test Mutton",
                category="Mutton",
                price="650.00",
                active=True,
                created_at=utc_now(),
            )
        )
        db.session.commit()

    for path, base_url, expected_prefix in (
        ("/shop/alpha", None, "/shop/alpha"),
        ("/", "https://alpha.example.test", ""),
    ):
        res = client.get(path, base_url=base_url)
        assert res.status_code == 200
        assert b"Welcome to Alpha Meats!" in res.data
        assert b"product-card" not in res.data
        assert b"Test Chicken" not in res.data
        assert b"Test Mutton" not in res.data
        assert f'href="{expected_prefix}/menu?category=Chicken"'.encode() in res.data
        assert f'href="{expected_prefix}/menu?category=Mutton"'.encode() in res.data

        chicken_menu = client.get(f"{expected_prefix}/menu?category=Chicken", base_url=base_url)
        assert chicken_menu.status_code == 200
        assert b"Test Chicken" in chicken_menu.data
        assert b"Test Mutton" not in chicken_menu.data

        mutton_menu = client.get(f"{expected_prefix}/menu?category=Mutton", base_url=base_url)
        assert mutton_menu.status_code == 200
        assert b"Test Mutton" in mutton_menu.data
        assert b"Test Chicken" not in mutton_menu.data


def test_menu_quantity_preset_buttons_fill_and_clear_input(app, client, shop_ids):
    shop_id, _ = shop_ids
    with app.app_context():
        db.session.add(
            Product(
                shop_id=shop_id,
                name="Second Chicken",
                category="Chicken",
                price="280.00",
                active=True,
                created_at=utc_now(),
            )
        )
        db.session.commit()

    res = client.get("/shop/alpha/menu")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    for label in ("250g", "500g", "1kg", "Clear"):
        assert label in html

    cart_js = (ROOT_DIR / "static" / "cart.js").read_text(encoding="utf-8")
    _run_dom_script(
        html,
        cart_js,
        r"""
        const { doc } = runScript(BODY_AST);
        const forms = doc.querySelectorAll('.product-card form');
        assert.strictEqual(forms.length, 2);

        const input0 = forms[0].querySelector('input[name="quantity"]');
        const input1 = forms[1].querySelector('input[name="quantity"]');
        const btns0 = forms[0].querySelectorAll('.qty-preset-btn');
        assert.deepStrictEqual(btns0.map(b => b.textContent.trim()), ['250g', '500g', '1kg', 'Clear']);

        btns0[0].click();
        assert.strictEqual(input0.value, '250');
        assert.strictEqual(input1.value, '');

        btns0[1].click();
        assert.strictEqual(input0.value, '500');

        btns0[2].click();
        assert.strictEqual(input0.value, '1000');

        btns0[3].click();
        assert.strictEqual(input0.value, '');
        """,
    )


def test_checkout_and_phone_order_render_bold_order_type_square_cards_and_icons(
    app, client, set_cart, shop_ids
):
    set_cart(*shop_ids)
    checkout_html = client.get("/shop/alpha/checkout").data.decode("utf-8")

    staff = _login_owner(app)
    phone_html = staff.get("/phone-order").data.decode("utf-8")

    for html in (checkout_html, phone_html):
        assert "<legend>Order Type</legend>" in html
        assert 'class="fulfillment-cards"' in html
        assert html.count('class="fulfillment-card"') == 2
        assert 'name="fulfillment_type"' in html
        assert 'value="delivery"' in html
        assert 'value="pickup"' in html
        assert html.count("<svg") >= 2

    # Verify checkout address toggle JS continues working with real radio inputs.
    parser = _DomParser()
    parser.feed(checkout_html)
    parser.close()
    assert parser.scripts
    _run_dom_script(
        checkout_html,
        parser.scripts[-1],
        r"""
        const { doc } = runScript(BODY_AST);
        const delivery = doc.getElementById('fulfillment_delivery');
        const pickup = doc.getElementById('fulfillment_pickup');
        const group = doc.getElementById('delivery-address-group');
        const addr = doc.getElementById('delivery_address');

        assert.strictEqual(group.hidden, true);
        assert.strictEqual(addr.required, false);

        delivery.checked = true;
        pickup.checked = false;
        delivery.dispatchEvent({ type: 'change', target: delivery });
        assert.strictEqual(group.hidden, false);
        assert.strictEqual(addr.required, true);

        pickup.checked = true;
        delivery.checked = false;
        pickup.dispatchEvent({ type: 'change', target: pickup });
        assert.strictEqual(group.hidden, true);
        assert.strictEqual(addr.required, false);
        """,
    )


def test_cart_page_buttons_and_spacing_classes(client, set_cart, shop_ids):
    set_cart(*shop_ids)
    res = client.get("/shop/alpha/cart")
    assert res.status_code == 200
    html = res.data.decode("utf-8")

    assert 'class="cart-update-controls"' in html
    assert 'class="cart-actions"' in html
    assert re.search(
        r'<a[^>]*href="/shop/alpha/checkout"[^>]*class="btn btn-primary"[^>]*>\s*Proceed to Checkout',
        html,
    )
    assert re.search(
        r'<a[^>]*href="/shop/alpha/menu"[^>]*class="btn btn-secondary"[^>]*>\s*Continue Shopping',
        html,
    )


def test_order_success_button_and_per_shop_local_storage_my_orders_navigation(
    app, client, set_cart, shop_ids, public_csrf_token
):
    alpha_id, alpha_prod_id = shop_ids
    with app.app_context():
        beta = Shop(name="Beta Meats", subdomain="beta", active=True, created_at=utc_now())
        db.session.add(beta)
        db.session.flush()
        beta_prod = Product(
            shop_id=beta.id,
            name="Beta Chicken",
            category="Chicken",
            price="300.00",
            active=True,
            created_at=utc_now(),
        )
        db.session.add(beta_prod)
        db.session.commit()

    # Place an online order for Alpha via path routing and verify button + save attributes.
    set_cart(alpha_id, alpha_prod_id)
    checkout = client.get("/shop/alpha/checkout")
    key = re.search(br'name="checkout_key"\s+value="([^"]+)"', checkout.data).group(1).decode()
    success_res = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Nav Customer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert success_res.status_code == 200
    success_html = success_res.data.decode("utf-8")
    assert re.search(
        r'<a[^>]*href="/shop/alpha/track/[^"]+"[^>]*class="btn btn-primary"[^>]*>View Live Order Status</a>',
        success_html,
    )
    track_match = re.search(r'href="(/shop/alpha/track/[^"]+)"', success_html)
    assert track_match is not None
    track_path = track_match.group(1)

    menu_alpha_html = client.get("/shop/alpha/menu").data.decode("utf-8")
    menu_beta_html = client.get("/shop/beta/menu").data.decode("utf-8")
    track_alpha_html = client.get(track_path).data.decode("utf-8")

    # Subdomain-routed checkout & order success work identically.
    sub_client = app.test_client()
    sub_menu = sub_client.get("/menu", base_url="https://alpha.example.test")
    assert sub_menu.status_code == 200
    sub_csrf = re.search(
        br'name="csrf_token"\s+value="([^"]+)"',
        sub_menu.data,
    ).group(1).decode()
    assert sub_client.post(
        "/cart-bootstrap",
        base_url="https://alpha.example.test",
        data={"csrf_token": sub_csrf},
    ).status_code == 200
    assert sub_client.post(
        "/add-to-cart",
        base_url="https://alpha.example.test",
        data={
            "product_id": str(alpha_prod_id),
            "quantity": "500",
            "cart_revision": "0",
            "csrf_token": sub_csrf,
        },
    ).status_code == 302
    sub_checkout = sub_client.get("/checkout", base_url="https://alpha.example.test")
    sub_key = re.search(br'name="checkout_key"\s+value="([^"]+)"', sub_checkout.data).group(1).decode()
    sub_success_html = sub_client.post(
        "/place-order",
        base_url="https://alpha.example.test",
        data={
            "name": "Subdomain Buyer",
            "phone": "9876543211",
            "fulfillment_type": "pickup",
            "checkout_key": sub_key,
            "csrf_token": sub_csrf,
        },
    ).data.decode("utf-8")
    assert re.search(
        r'<a[^>]*href="/track/[^"]+"[^>]*class="btn btn-primary"[^>]*>View Live Order Status</a>',
        sub_success_html,
    )

    nav_js = (ROOT_DIR / "static" / "customer_nav.js").read_text(encoding="utf-8")
    success_parser = _DomParser()
    success_parser.feed(success_html)
    success_parser.close()
    menu_alpha_parser = _DomParser()
    menu_alpha_parser.feed(menu_alpha_html)
    menu_alpha_parser.close()
    menu_beta_parser = _DomParser()
    menu_beta_parser.feed(menu_beta_html)
    menu_beta_parser.close()
    track_parser = _DomParser()
    track_parser.feed(track_alpha_html)
    track_parser.close()
    sub_success_parser = _DomParser()
    sub_success_parser.feed(sub_success_html)
    sub_success_parser.close()

    _run_dom_script(
        success_html,
        nav_js,
        r"""
        // 1. No saved orders -> My Orders stays hidden on Alpha Menu.
        const emptyRes = runScript(ENV.menuAlphaAst, {});
        assert.strictEqual(emptyRes.doc.getElementById('my-orders-nav').hidden, true);

        // 2. Order success saves order under shop-scoped key & shows My Orders immediately.
        const s1 = runScript(ENV.successAst, {});
        const savedAlpha = JSON.parse(s1.storage.get('buddy_saved_orders:alpha'));
        assert.strictEqual(savedAlpha.length, 1);
        assert.strictEqual(savedAlpha[0].orderNumber, '1');
        assert.strictEqual(savedAlpha[0].trackingUrl, ENV.trackPath);
        assert.strictEqual(s1.doc.getElementById('my-orders-nav').hidden, false);

        // 3. Re-saving the same order (retry) deduplicates and keeps count at 1.
        const sRetry = runScript(ENV.successAst, Object.fromEntries(s1.storage.entries()));
        assert.strictEqual(JSON.parse(sRetry.storage.get('buddy_saved_orders:alpha')).length, 1);

        // 4. Beta shop does NOT see Alpha's saved orders.
        const betaRes = runScript(ENV.menuBetaAst, Object.fromEntries(s1.storage.entries()));
        assert.strictEqual(betaRes.doc.getElementById('my-orders-nav').hidden, true);

        // 5. Alpha Menu shows My Orders, opens links on click, closes on Escape.
        const menuRes = runScript(ENV.menuAlphaAst, Object.fromEntries(s1.storage.entries()));
        const navWrap = menuRes.doc.getElementById('my-orders-nav');
        const toggle = menuRes.doc.getElementById('my-orders-toggle');
        const dropdown = menuRes.doc.getElementById('my-orders-menu');
        assert.strictEqual(navWrap.hidden, false);
        assert.strictEqual(dropdown.hidden, true);
        toggle.click();
        assert.strictEqual(dropdown.hidden, false);
        assert.strictEqual(toggle.getAttribute('aria-expanded'), 'true');
        const links = dropdown.querySelectorAll('a');
        assert.strictEqual(links.length, 1);
        assert.strictEqual(links[0].textContent, 'Order #1');
        assert.strictEqual(links[0].href, ENV.trackPath);
        menuRes.doc.dispatchEvent({ type: 'keydown', key: 'Escape' });
        assert.strictEqual(dropdown.hidden, true);
        assert.strictEqual(toggle.getAttribute('aria-expanded'), 'false');

        // 6. Tracking page marks My Orders & matching link with aria-current="page".
        const trackRes = runScript(
            ENV.trackAst,
            Object.fromEntries(s1.storage.entries()),
            false,
            ENV.trackPath
        );
        const trackToggle = trackRes.doc.getElementById('my-orders-toggle');
        assert.strictEqual(trackToggle.getAttribute('aria-current'), 'page');
        assert.ok(trackToggle.classList.contains('is-active'));
        const activeOrderLink = trackRes.doc.getElementById('my-orders-menu').querySelectorAll('a')[0];
        assert.strictEqual(activeOrderLink.getAttribute('aria-current'), 'page');

        // 7. Caps saved orders at last 5 per shop (newest first).
        const preloaded = {
            'buddy_saved_orders:alpha': JSON.stringify([
                { orderNumber: '15', trackingUrl: '/shop/alpha/track/tok15' },
                { orderNumber: '14', trackingUrl: '/shop/alpha/track/tok14' },
                { orderNumber: '13', trackingUrl: '/shop/alpha/track/tok13' },
                { orderNumber: '12', trackingUrl: '/shop/alpha/track/tok12' },
                { orderNumber: '11', trackingUrl: '/shop/alpha/track/tok11' },
            ]),
        };
        const capped = runScript(ENV.successAst, preloaded);
        const cappedList = JSON.parse(capped.storage.get('buddy_saved_orders:alpha'));
        assert.strictEqual(cappedList.length, 5);
        assert.strictEqual(cappedList[0].orderNumber, '1');
        assert.strictEqual(cappedList[4].orderNumber, '12');

        // 8. Storage errors are caught gracefully without throwing.
        const errRes = runScript(ENV.successAst, {}, true);
        assert.strictEqual(errRes.doc.getElementById('my-orders-nav').hidden, true);

        // 9. Subdomain routing stores /track/<token> URL properly.
        const subRes = runScript(ENV.subSuccessAst, {});
        const savedSub = JSON.parse(subRes.storage.get('buddy_saved_orders:alpha'));
        assert.strictEqual(savedSub[0].orderNumber, '2');
        assert.ok(savedSub[0].trackingUrl.startsWith('/track/'));
        """,
        extra_env={
            "successAst": success_parser.root,
            "menuAlphaAst": menu_alpha_parser.root,
            "menuBetaAst": menu_beta_parser.root,
            "trackAst": track_parser.root,
            "subSuccessAst": sub_success_parser.root,
            "trackPath": track_path,
        },
    )


def test_customer_navigation_highlights_current_page_and_checkout_counts_as_cart(
    app, client, set_cart, shop_ids
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)

    sub_client = app.test_client()
    sub_menu = sub_client.get("/menu", base_url="https://alpha.example.test")
    assert sub_menu.status_code == 200
    sub_csrf = re.search(
        br'name="csrf_token"\s+value="([^"]+)"',
        sub_menu.data,
    ).group(1).decode()
    assert sub_client.post(
        "/cart-bootstrap",
        base_url="https://alpha.example.test",
        data={"csrf_token": sub_csrf},
    ).status_code == 200
    assert sub_client.post(
        "/add-to-cart",
        base_url="https://alpha.example.test",
        data={
            "product_id": str(product_id),
            "quantity": "500",
            "cart_revision": "0",
            "csrf_token": sub_csrf,
        },
    ).status_code == 302

    for test_client, base_url, prefix in (
        (client, None, "/shop/alpha"),
        (sub_client, "https://alpha.example.test", ""),
    ):
        home_html = test_client.get(prefix or "/", base_url=base_url).data.decode("utf-8")
        menu_html = test_client.get(f"{prefix}/menu", base_url=base_url).data.decode("utf-8")
        cart_html = test_client.get(f"{prefix}/cart", base_url=base_url).data.decode("utf-8")
        checkout_html = test_client.get(f"{prefix}/checkout", base_url=base_url).data.decode("utf-8")

        assert re.search(rf'href="{re.escape(prefix or "/")}"[^>]*class="is-active"[^>]*aria-current="page"', home_html)
        assert home_html.count('aria-current="page"') == 1

        assert re.search(rf'href="{re.escape(prefix)}/menu"[^>]*class="is-active"[^>]*aria-current="page"', menu_html)
        assert menu_html.count('aria-current="page"') == 1

        assert re.search(rf'href="{re.escape(prefix)}/cart"[^>]*class="is-active"[^>]*aria-current="page"', cart_html)
        assert cart_html.count('aria-current="page"') == 1

        # Checkout counts as Cart.
        assert re.search(rf'href="{re.escape(prefix)}/cart"[^>]*class="is-active"[^>]*aria-current="page"', checkout_html)
        assert checkout_html.count('aria-current="page"') == 1

        # Inline POST validation errors on checkout still count as Cart.
        csrf_val = re.search(r'name="csrf_token"\s+value="([^"]+)"', checkout_html).group(1)
        ck_val = re.search(r'name="checkout_key"\s+value="([^"]+)"', checkout_html).group(1)
        err_checkout = test_client.post(
            f"{prefix}/place-order",
            base_url=base_url,
            data={
                "name": "Bad Phone",
                "phone": "123",
                "fulfillment_type": "pickup",
                "checkout_key": ck_val,
                "csrf_token": csrf_val,
            },
        )
        assert err_checkout.status_code == 400
        err_html = err_checkout.data.decode("utf-8")
        assert re.search(rf'href="{re.escape(prefix)}/cart"[^>]*class="is-active"[^>]*aria-current="page"', err_html)


def test_products_page_add_new_product_is_primary_button_with_plus_icon(app):
    staff = _login_owner(app)
    res = staff.get("/products")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert re.search(
        r'<a[^>]*href="/products/new"[^>]*class="btn btn-primary"[^>]*>.*?<svg[^>]*>.*?</svg>.*?<span>Add New Product</span>',
        html,
        re.DOTALL,
    )


def test_stylesheet_includes_hidden_fix_reduced_motion_and_touch_rules():
    css = (ROOT_DIR / "static" / "style.css").read_text(encoding="utf-8")
    assert re.search(r"\[hidden\]\s*\{\s*display:\s*none\s*!important;\s*\}", css)
    assert "@media (prefers-reduced-motion: reduce)" in css
    assert "fulfillment-cards" in css
    assert "aspect-ratio: 1 / 1" in css
    assert "sound-switch" in css
    assert "cart-actions" in css
    assert "form .qty-preset-btn" in css
    assert re.search(r"html,\s*body\s*\{[^}]*overflow-x:\s*clip;", css)
    assert "overflow-x: hidden;" not in re.search(r"html,\s*body\s*\{[^}]*\}", css).group(0)
    assert "position: sticky;" in css


def test_customer_menu_orders_chicken_before_mutton_and_matches_home_and_phone_order(
    app, client, shop_ids
):
    shop_id, chicken_id = shop_ids
    with app.app_context():
        # Remove default fixture product? Keep it ("Test Chicken") and add Mutton first,
        # then Chicken items out of alphabetical order, plus an inactive Chicken item.
        db.session.add_all([
            Product(
                shop_id=shop_id,
                name="Mutton Keema",
                category="Mutton",
                price="700.00",
                active=True,
                created_at=utc_now(),
            ),
            Product(
                shop_id=shop_id,
                name="Mutton Boneless",
                category="Mutton",
                price="760.00",
                active=True,
                created_at=utc_now(),
            ),
            Product(
                shop_id=shop_id,
                name="Chicken Wings",
                category="Chicken",
                price="220.00",
                active=True,
                created_at=utc_now(),
            ),
            Product(
                shop_id=shop_id,
                name="Chicken Breast",
                category="Chicken",
                price="280.00",
                active=True,
                created_at=utc_now(),
            ),
            Product(
                shop_id=shop_id,
                name="Chicken Inactive",
                category="Chicken",
                price="250.00",
                active=False,
                created_at=utc_now(),
            ),
        ])
        db.session.commit()

        ordered = get_products_by_shop(shop_id)
        assert [(p.category, p.name) for p in ordered] == [
            ("Chicken", "Chicken Breast"),
            ("Chicken", "Chicken Wings"),
            ("Chicken", "Test Chicken"),
            ("Mutton", "Mutton Boneless"),
            ("Mutton", "Mutton Keema"),
        ]
        assert chicken_id in [p.id for p in ordered]

    expected_order = [
        "Chicken Breast",
        "Chicken Wings",
        "Test Chicken",
        "Mutton Boneless",
        "Mutton Keema",
    ]

    for url, base_url in (
        ("/shop/alpha/menu", None),
        ("/menu", "https://alpha.example.test"),
    ):
        menu_html = client.get(url, base_url=base_url).data.decode("utf-8")
        assert "Chicken Inactive" not in menu_html
        positions = [menu_html.index(name) for name in expected_order]
        assert positions == sorted(positions)

    # Home page lists Chicken category before Mutton category.
    home_html = client.get("/shop/alpha").data.decode("utf-8")
    assert home_html.index("?category=Chicken") < home_html.index("?category=Mutton")

    # Phone order page matches the exact same product order.
    staff = _login_owner(app)
    phone_html = staff.get("/phone-order").data.decode("utf-8")
    assert "Chicken Inactive" not in phone_html
    phone_positions = [phone_html.index(name) for name in expected_order]
    assert phone_positions == sorted(phone_positions)


def test_staff_orders_renamed_to_order_history_with_terminal_filters_and_active_redirect(
    app
):
    staff = _login_owner(app)

    dash_html = staff.get("/dashboard").data.decode("utf-8")
    assert 'href="/orders"' in dash_html
    assert "Order History" in dash_html
    assert 'href="/orders?status=' not in dash_html

    history_res = staff.get("/orders")
    assert history_res.status_code == 200
    history_html = history_res.data.decode("utf-8")
    assert "<title>Buddy - Order History</title>" in history_html
    assert "<h2>Order History</h2>" in history_html
    assert "<h2>All Orders</h2>" not in history_html

    filter_block = re.search(
        r'<div class="status-filters">(.*?)</div>',
        history_html,
        re.DOTALL,
    ).group(1)
    assert 'href="/orders"' in filter_block
    assert 'href="/orders?status=Delivered"' in filter_block
    assert 'href="/orders?status=Cancelled"' in filter_block
    for active_status in ("New", "Confirmed", "Preparing", "Ready", "Out for Delivery"):
        assert f"status={active_status}" not in filter_block
        redir = staff.get(f"/orders?status={active_status}")
        assert redir.status_code == 302
        assert redir.headers["Location"].endswith("/current-orders")

    assert staff.get("/orders?status=Delivered").status_code == 200
    assert staff.get("/orders?status=Cancelled").status_code == 200
    assert staff.get("/current-orders").status_code == 200
