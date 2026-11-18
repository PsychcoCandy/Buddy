from dotenv import load_dotenv
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from functools import wraps
from urllib.parse import urlsplit
import secrets
import re
import hashlib
from database import (
    db,
    Shop,
    get_shop_by_subdomain,
    get_products_by_shop,
    get_product_by_id_and_shop,
    get_active_user_by_email,
    get_active_user_by_id,
    get_or_create_customer,
    get_next_order_number,
    acquire_shop_checkout_lock,
    get_all_orders_for_shop,
    get_current_orders_for_shop,
    get_order_by_number,
    get_order_by_checkout_key,
    update_order_status_for_shop,
    get_orders_by_customer_name,
    get_today_order_count_for_shop,
    get_today_sales_for_shop,
    get_today_items_sold_for_shop,
    get_today_average_order_value_for_shop,
    get_today_product_sales_for_shop,
    get_today_orders_for_shop,
    Order as DbOrder,
    OrderItem as DbOrderItem,
    ShoppingCart,
    ShoppingCartItem,
    CheckoutContext
)
import os
from flask import (
    Flask, render_template, request, session, redirect, url_for, flash, g,
    jsonify, make_response
)
from werkzeug.security import check_password_hash
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

load_dotenv()

app = Flask(__name__)

app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv("DATABASE_URL")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY")
app.config["BUDDY_BASE_DOMAIN"] = (
    os.getenv("BUDDY_BASE_DOMAIN", "").strip().lower().rstrip(".")
)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = (
    os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true"
)
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=8)

database_schema = os.getenv("BUDDY_DB_SCHEMA", "").strip()
if database_schema:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", database_schema):
        raise RuntimeError("BUDDY_DB_SCHEMA must be a PostgreSQL identifier.")
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "execution_options": {"schema_translate_map": {None: database_schema}}
    }

if not app.config["SECRET_KEY"]:
    raise RuntimeError("SECRET_KEY environment variable is required.")

db.init_app(app)

STAFF_ROLES = {"owner", "staff"}
MAX_CART_QUANTITY_GRAMS = 100_000
MAX_CUSTOMER_NAME_LENGTH = 100
CHECKOUT_KEY_MAX_LENGTH = 64
CART_ID_SESSION_KEY = "cart_id"
BROWSER_ID_COOKIE_NAME = "buddy_browser"
BROWSER_ID_MAX_AGE_SECONDS = 60 * 60 * 24 * 30
CHECKOUT_STATUS_ACTIVE = "active"
CHECKOUT_STATUS_INVALIDATED = "invalidated"
CHECKOUT_STATUS_COMPLETED = "completed"
ALLOWED_STATUS_TRANSITIONS = {
    "New": ["Confirmed", "Cancelled"],
    "Confirmed": ["Preparing"],
    "Preparing": ["Ready"],
    "Ready": ["Out for Delivery"],
    "Out for Delivery": ["Delivered"],
    "Delivered": [],
    "Cancelled": []
}


def _safe_next_url(next_url):
    """Return a local redirect target, or None for unsafe/missing targets."""
    if (
        not next_url
        or not next_url.startswith("/")
        or next_url.startswith("//")
        or "\\" in next_url
    ):
        return None

    parsed = urlsplit(next_url)
    if parsed.scheme or parsed.netloc:
        return None

    return next_url


def _safe_status_update_redirect_target():
    """Return a same-origin staff page after a status-update POST."""
    fallback = url_for("current_orders_page")
    referrer = request.referrer

    if not referrer:
        return fallback

    if referrer.startswith("/"):
        return _safe_next_url(referrer) or fallback

    parsed_referrer = urlsplit(referrer)
    if (
        parsed_referrer.scheme not in {"http", "https"}
        or parsed_referrer.netloc.lower() != request.host.lower()
    ):
        return fallback

    local_path = parsed_referrer.path or "/"
    if parsed_referrer.query:
        local_path = f"{local_path}?{parsed_referrer.query}"

    return _safe_next_url(local_path) or fallback


@app.before_request
def load_authenticated_context():
    """Load the active staff user and shop for the current request."""
    g.current_user = None
    g.current_shop = None

    user_id = session.get("user_id")
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        if user_id is not None:
            session.clear()
        return

    user = get_active_user_by_id(user_id)
    if user is None or user.role not in STAFF_ROLES:
        session.clear()
        return

    g.current_user = user
    g.current_shop = user.shop


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if g.current_user is None:
            next_url = request.full_path if request.query_string else request.path
            return redirect(url_for("login", next=next_url))

        response = make_response(view(*args, **kwargs))
        # Prevent protected staff pages from being restored from browser cache
        # after the authenticated session has ended.
        response.headers["Cache-Control"] = "no-store, private"
        return response

    return wrapped_view


def get_csrf_token():
    """Return the current session's CSRF token for staff or public forms."""
    token = session.get("csrf_token")
    if not isinstance(token, str) or not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token

    return token


@app.context_processor
def inject_csrf_token():
    return {"csrf_token": get_csrf_token()}


@app.context_processor
def inject_current_shop():
    return {"current_shop": g.current_shop}


def csrf_protect(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if not csrf_token_is_valid():
            return "Bad request.", 400

        return view(*args, **kwargs)

    return wrapped_view


def csrf_token_is_valid():
    """Return whether the submitted form token matches this session's token."""
    submitted_token = request.form.get("csrf_token", "")
    session_token = session.get("csrf_token", "")

    return (
        isinstance(submitted_token, str)
        and isinstance(session_token, str)
        and bool(session_token)
        and secrets.compare_digest(session_token, submitted_token)
    )


def _clear_obsolete_client_cart():
    """Discard pre-server-cart cookies rather than trusting their item data."""
    if "cart" in session or "checkout_context" in session:
        session.pop("cart", None)
        session.pop("checkout_context", None)
        session.modified = True


def get_session_cart_id():
    _clear_obsolete_client_cart()
    cart_id = session.get(CART_ID_SESSION_KEY)
    if not isinstance(cart_id, str) or not 0 < len(cart_id) <= 64:
        return None
    return cart_id


def browser_identity_serializer():
    return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="buddy-browser-id")


def signed_browser_identity(browser_id):
    return browser_identity_serializer().dumps({"browser_id": browser_id})


def get_browser_identity():
    """Read only a signed, HttpOnly anonymous-browser cookie."""
    value = request.cookies.get(BROWSER_ID_COOKIE_NAME)
    if not isinstance(value, str) or not value:
        return None
    try:
        payload = browser_identity_serializer().loads(
            value, max_age=BROWSER_ID_MAX_AGE_SECONDS
        )
    except BadSignature:
        return None
    browser_id = payload.get("browser_id") if isinstance(payload, dict) else None
    if not isinstance(browser_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", browser_id):
        return None
    return browser_id


@app.route("/cart-bootstrap", methods=["POST"])
@csrf_protect
def cart_bootstrap():
    if get_browser_identity() is not None:
        return jsonify({"ready": True})
    response = jsonify({"ready": True})
    response.set_cookie(
        BROWSER_ID_COOKIE_NAME,
        signed_browser_identity(secrets.token_urlsafe(32)),
        max_age=BROWSER_ID_MAX_AGE_SECONDS,
        httponly=True,
        secure=app.config["SESSION_COOKIE_SECURE"],
        samesite="Lax",
        path="/"
    )
    return response


def cart_fingerprint(cart_items):
    canonical = "|".join(
        f"{item.product_id}:{item.quantity_grams}"
        for item in sorted(cart_items, key=lambda item: item.product_id)
    )
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def invalidate_active_checkout_contexts(cart_id, revision, now):
    CheckoutContext.query.filter(
        CheckoutContext.cart_id == cart_id,
        CheckoutContext.status == CHECKOUT_STATUS_ACTIVE,
        CheckoutContext.cart_revision < revision
    ).update({
        "status": CHECKOUT_STATUS_INVALIDATED,
        "invalidated_at": now
    }, synchronize_session=False)


def is_checkout_key_integrity_error(error):
    """Identify only the checkout-key uniqueness conflict for safe retry."""
    original_error = getattr(error, "orig", None)
    diagnostics = getattr(original_error, "diag", None)
    if getattr(diagnostics, "constraint_name", None) == "uq_orders_shop_checkout_key":
        return True

    error_text = str(original_error).lower()
    return (
        "uq_orders_shop_checkout_key" in error_text
        or "unique constraint failed: orders.shop_id, orders.checkout_key" in error_text
    )


def is_checkout_context_integrity_error(error):
    """Identify only the expected one-context-per-cart-revision race."""
    original_error = getattr(error, "orig", None)
    diagnostics = getattr(original_error, "diag", None)
    if getattr(diagnostics, "constraint_name", None) == "uq_checkout_contexts_cart_revision":
        return True
    return "uq_checkout_contexts_cart_revision" in str(original_error).lower()


def is_cart_browser_integrity_error(error):
    original_error = getattr(error, "orig", None)
    diagnostics = getattr(original_error, "diag", None)
    if getattr(diagnostics, "constraint_name", None) == "uq_carts_shop_browser":
        return True
    return "uq_carts_shop_browser" in str(original_error).lower()


@app.route("/login", methods=["GET", "POST"])
def login():

    if request.method == "POST":
        if not csrf_token_is_valid():
            return "Bad request.", 400

        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = get_active_user_by_email(email)

        if (
            user is None
            or user.role not in STAFF_ROLES
            or not check_password_hash(user.password_hash, password)
        ):
            flash("Invalid email or password.")
            return render_template("login.html"), 401

        session.clear()
        session["user_id"] = user.id
        session.permanent = True

        return redirect(
            _safe_next_url(request.args.get("next"))
            or url_for("dashboard")
        )

    return render_template("login.html")


@app.route("/logout", methods=["POST"])
@login_required
@csrf_protect
def logout():

    session.clear()

    return redirect(url_for("login"))

def get_authorized_cart_for_shop(shop_id, lock=False):
    """Resolve a cart only for its signed session and browser owner.

    ``cart_id`` identifies the durable cart, while the signed HttpOnly browser
    cookie authorizes this browser to use it. Neither value alone is enough.
    """
    cart_id = get_session_cart_id()
    browser_id = get_browser_identity()
    if cart_id is None or browser_id is None:
        return None

    query = ShoppingCart.query.filter_by(cart_id=cart_id, shop_id=shop_id)
    if lock:
        query = query.with_for_update()
    cart = query.first()
    if cart is None or cart.browser_id != browser_id:
        return None
    return cart


def get_cart_items(cart):
    if cart is None:
        return []
    return ShoppingCartItem.query.filter_by(cart_id=cart.cart_id).order_by(
        ShoppingCartItem.product_id
    ).all()


def build_cart_items(shop, cart=None):
    cart = cart or get_authorized_cart_for_shop(shop["shop_id"])
    if cart is None:
        return [], None

    cart_items = []
    for item in get_cart_items(cart):
        product = get_product_by_id_and_shop(item.product_id, shop["shop_id"])
        if product is None:
            cart_items.append({
                "product": "Unavailable product",
                "product_id": item.product_id,
                "shop_id": shop["shop_id"],
                "quantity": item.quantity_grams,
                "price": None,
                "is_available": False
            })
            continue
        cart_items.append({
            "product": product.name,
            "product_id": product.id,
            "shop_id": product.shop_id,
            "quantity": item.quantity_grams,
            "price": product.price_per_kg * (item.quantity_grams / 1000),
            "is_available": True
        })
    return cart_items, cart


def calculate_cart_total(cart_items):

    total = 0

    for item in cart_items:
        if item["price"] is not None:
            total += item["price"]

    return total


def get_shop_checkout_items(shop, cart=None):
    cart = cart or get_authorized_cart_for_shop(shop["shop_id"])
    if cart is None:
        return None, "Your cart is empty."
    cart_items = []
    stored_items = get_cart_items(cart)
    if not stored_items:
        return None, "Your cart is empty."
    for item in stored_items:
        product_id = item.product_id
        quantity = item.quantity_grams
        if (
            not isinstance(product_id, int)
            or not isinstance(quantity, int)
            or isinstance(quantity, bool)
            or quantity <= 0
            or quantity > MAX_CART_QUANTITY_GRAMS
        ):
            return None, "Invalid shop cart."
        product = get_product_by_id_and_shop(product_id, shop["shop_id"])

        if product is None:
            return None, "A product in your cart is unavailable."

        unit_price = Decimal(product.price)
        line_total = (
            unit_price * Decimal(quantity) / Decimal("1000")
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        cart_items.append({
            "product": product,
            "quantity": quantity,
            "unit_price": unit_price,
            "line_total": line_total
        })

    return cart_items, None


def format_quantity(grams):

    if grams < 1000:
        return f"{grams} g"

    kg = grams / 1000

    if kg.is_integer():
        return f"{int(kg)} kg"

    return f"{kg:g} kg"


def get_session_shop():
    """Resolve the current public shop context from the signed session."""
    subdomain = session.get("shop_subdomain")

    if not isinstance(subdomain, str):
        return None

    return get_shop_by_subdomain(subdomain)


def get_shop_subdomain_from_host(host, base_domain):
    """Return one validated shop label for a host under ``base_domain``."""
    base_domain = (base_domain or "").strip().lower().rstrip(".")

    if not base_domain:
        return None

    try:
        parsed_host = urlsplit(f"//{host}")
        hostname = parsed_host.hostname
        parsed_host.port
    except ValueError:
        return None

    if hostname is None or parsed_host.username or parsed_host.password:
        return None

    hostname = hostname.lower().rstrip(".")
    suffix = f".{base_domain}"

    if not hostname.endswith(suffix):
        return None

    subdomain = hostname[:-len(suffix)]

    if not re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
        subdomain
    ):
        return None

    return subdomain


def get_host_shop():
    subdomain = get_shop_subdomain_from_host(
        request.host,
        app.config["BUDDY_BASE_DOMAIN"]
    )

    if subdomain is None:
        return None

    return get_shop_by_subdomain(subdomain)


def get_customer_urls(shop, use_host_routing):
    if use_host_routing:
        return {
            "home": url_for("home"),
            "menu": url_for("menu"),
            "add_to_cart": url_for("add_to_cart"),
            "cart": url_for("cart"),
            "update_cart": url_for("update_cart"),
            "remove_from_cart": url_for("remove_from_cart"),
            "checkout": url_for("checkout"),
            "place_order": url_for("place_order")
        }

    return {
        "home": url_for("shop", subdomain=shop["subdomain"]),
        "menu": url_for("shop_menu", subdomain=shop["subdomain"]),
        "add_to_cart": url_for("add_shop_cart_item", subdomain=shop["subdomain"]),
        "cart": url_for("shop_cart", subdomain=shop["subdomain"]),
        "update_cart": url_for("update_shop_cart", subdomain=shop["subdomain"]),
        "remove_from_cart": url_for("remove_shop_cart_item", subdomain=shop["subdomain"]),
        "checkout": url_for("shop_checkout", subdomain=shop["subdomain"]),
        "place_order": url_for("place_shop_order", subdomain=shop["subdomain"])
    }


def redirect_to_session_shop(endpoint, code=302):
    """Redirect legacy URLs only when a valid shop context already exists."""
    shop = get_session_shop()

    if shop is None:
        return "Shop selection required. Visit /shop/<subdomain>.", 404

    return redirect(
        url_for(endpoint, subdomain=shop["subdomain"]),
        code=code
    )


def render_shop_home(shop, use_host_routing):
    return render_template(
        "home.html",
        products=get_products_by_shop(shop["shop_id"]),
        shop=shop,
        customer_urls=get_customer_urls(shop, use_host_routing)
    )


def render_shop_menu(shop, use_host_routing):
    session["shop_subdomain"] = shop["subdomain"]
    products = get_products_by_shop(shop["shop_id"])
    category = request.args.get("category")

    if category:
        products = [
            product for product in products
            if product.category.lower() == category.lower()
        ]

    cart = get_authorized_cart_for_shop(shop["shop_id"])
    return render_template(
        "menu.html",
        products=products,
        category=category,
        shop=shop,
        customer_urls=get_customer_urls(shop, use_host_routing),
        cart_revision=cart.revision if cart is not None else 0
    )


def get_positive_form_integer(field_name, maximum, error_message):
    """Return a bounded positive decimal integer submitted by a form."""
    raw_value = request.form.get(field_name, "")
    if not isinstance(raw_value, str) or not re.fullmatch(r"[1-9][0-9]*", raw_value):
        return None, error_message
    if len(raw_value) > len(str(maximum)):
        return None, error_message

    value = int(raw_value)
    if value > maximum:
        return None, error_message
    return value, None


def cart_belongs_to_shop(shop_id):
    """A server cart is permanently bound to exactly one shop."""
    cart_id = get_session_cart_id()
    return cart_id is None or get_authorized_cart_for_shop(shop_id) is not None


@app.route("/")
def home():
    shop = get_host_shop()
    if shop is not None:
        return render_shop_home(shop, use_host_routing=True)

    if app.config["BUDDY_BASE_DOMAIN"]:
        return "Shop not found.", 404

    return redirect_to_session_shop("shop")


@app.route("/menu")
def menu():
    shop = get_host_shop()
    if shop is not None:
        return render_shop_menu(shop, use_host_routing=True)

    if app.config["BUDDY_BASE_DOMAIN"]:
        return "Shop not found.", 404

    return redirect_to_session_shop("shop_menu")


@app.route("/shop/<subdomain>/menu")
def shop_menu(subdomain):

    shop = get_shop_by_subdomain(subdomain)

    if shop is None:
        return "Shop not found", 404

    return render_shop_menu(shop, use_host_routing=False)


def add_cart_item_for_shop(shop, use_host_routing):
    quantity, quantity_error = get_positive_form_integer(
        "quantity",
        MAX_CART_QUANTITY_GRAMS,
        "Invalid quantity."
    )
    product_id, product_error = get_positive_form_integer(
        "product_id",
        2_147_483_647,
        "Invalid product."
    )
    if quantity_error:
        return quantity_error, 400
    if product_error:
        return product_error, 400

    browser_id = get_browser_identity()
    if browser_id is None:
        return "Browser setup is incomplete. Please refresh and try again.", 400

    raw_revision = request.form.get("cart_revision")
    if raw_revision == "0":
        expected_revision = 0
    else:
        expected_revision, revision_error = get_positive_form_integer(
            "cart_revision", 2_147_483_647, "Cart changed. Please refresh."
        )
        if revision_error:
            return revision_error, 409

    initial_cart_request = get_session_cart_id() is None and expected_revision == 0
    for attempt in range(2):
        db.session.rollback()
        try:
            with db.session.begin():
                product = get_product_by_id_and_shop(product_id, shop["shop_id"])
                if product is None:
                    return "Product is unavailable.", 404

                cart = get_authorized_cart_for_shop(shop["shop_id"], lock=True)
                if cart is None and get_session_cart_id() is not None:
                    return "Cart unavailable.", 400
                if cart is None:
                    cart = ShoppingCart.query.filter_by(
                        shop_id=shop["shop_id"], browser_id=browser_id
                    ).with_for_update().first()
                if cart is None:
                    now = datetime.now()
                    cart = ShoppingCart(
                        cart_id=secrets.token_urlsafe(32), shop_id=shop["shop_id"],
                        browser_id=browser_id, revision=0,
                        created_at=now, updated_at=now
                    )
                    db.session.add(cart)
                    db.session.flush()

                if cart.browser_id != browser_id:
                    return "Cart changed. Please refresh.", 409
                if cart.revision != expected_revision:
                    if initial_cart_request:
                        expected_revision = cart.revision
                    else:
                        return "Cart changed. Please refresh.", 409

                item = ShoppingCartItem.query.filter_by(
                    cart_id=cart.cart_id, product_id=product_id
                ).first()
                if item is None:
                    db.session.add(ShoppingCartItem(
                        cart_id=cart.cart_id, product_id=product_id,
                        quantity_grams=quantity
                    ))
                else:
                    if item.quantity_grams + quantity > MAX_CART_QUANTITY_GRAMS:
                        return "Invalid quantity.", 400
                    item.quantity_grams += quantity

                now = datetime.now()
                cart.revision += 1
                cart.updated_at = now
                invalidate_active_checkout_contexts(cart.cart_id, cart.revision, now)
                created_cart_id = cart.cart_id
            session[CART_ID_SESSION_KEY] = created_cart_id
            break
        except IntegrityError as error:
            db.session.rollback()
            if not (initial_cart_request and attempt == 0 and is_cart_browser_integrity_error(error)):
                return "Could not update cart.", 500
            # The parallel first add created the shared browser cart. Retry once
            # against that authoritative row, merging this initial add safely.
            continue
        except SQLAlchemyError:
            db.session.rollback()
            return "Could not update cart.", 500
    else:
        return "Could not update cart.", 500

    flash(f"{product.name} ({quantity} g) added to cart.")

    return redirect(get_customer_urls(shop, use_host_routing)["menu"])


@app.route("/shop/<subdomain>/add-to-cart", methods=["POST"])
@csrf_protect
def add_shop_cart_item(subdomain):
    shop = get_shop_by_subdomain(subdomain)

    if shop is None:
        return "Shop not found.", 404

    return add_cart_item_for_shop(shop, use_host_routing=False)


@app.route("/add-to-cart", methods=["POST"])
@csrf_protect
def add_to_cart():
    shop = get_host_shop()
    if shop is not None:
        return add_cart_item_for_shop(shop, use_host_routing=True)

    if app.config["BUDDY_BASE_DOMAIN"]:
        return "Shop not found.", 404

    return redirect_to_session_shop("add_shop_cart_item", code=307)


@app.route("/update-cart", methods=["POST"])
@csrf_protect
def update_cart():
    shop = get_host_shop()
    if shop is not None:
        return update_cart_for_shop(shop, use_host_routing=True)

    if app.config["BUDDY_BASE_DOMAIN"]:
        return "Shop not found.", 404

    return redirect_to_session_shop("update_shop_cart", code=307)


@app.route("/remove-from-cart", methods=["POST"])
@csrf_protect
def remove_from_cart():
    shop = get_host_shop()
    if shop is not None:
        return remove_cart_item_for_shop(shop, use_host_routing=True)

    if app.config["BUDDY_BASE_DOMAIN"]:
        return "Shop not found.", 404

    return redirect_to_session_shop("remove_shop_cart_item", code=307)


@app.route("/cart")
def cart():
    shop = get_host_shop()
    if shop is not None:
        return render_shop_cart(shop, use_host_routing=True)

    if app.config["BUDDY_BASE_DOMAIN"]:
        return "Shop not found.", 404

    return redirect_to_session_shop("shop_cart")


def render_shop_cart(shop, use_host_routing):
    if not cart_belongs_to_shop(shop["shop_id"]):
        return "Cart unavailable.", 400

    cart = get_authorized_cart_for_shop(shop["shop_id"])
    cart_items, cart = build_cart_items(shop, cart)
    total = calculate_cart_total(cart_items)
    has_unavailable_items = any(
        not item["is_available"]
        for item in cart_items
    )

    return render_template(
        "cart.html",
        cart_items=cart_items,
        total=total,
        has_unavailable_items=has_unavailable_items,
        shop=shop,
        is_shop_cart=True,
        customer_urls=get_customer_urls(shop, use_host_routing),
        cart_revision=cart.revision if cart is not None else 0
    )


@app.route("/shop/<subdomain>/cart")
def shop_cart(subdomain):
    shop = get_shop_by_subdomain(subdomain)

    if shop is None:
        return "Shop not found", 404

    return render_shop_cart(shop, use_host_routing=False)


def update_cart_for_shop(shop, use_host_routing):
    product_id, product_error = get_positive_form_integer(
        "product_id",
        2_147_483_647,
        "Invalid product."
    )
    quantity, quantity_error = get_positive_form_integer(
        "quantity",
        MAX_CART_QUANTITY_GRAMS,
        "Invalid quantity."
    )
    if product_error:
        return product_error, 400
    if quantity_error:
        return quantity_error, 400
    raw_revision = request.form.get("cart_revision")
    if raw_revision is None or not raw_revision.isdigit():
        return "Cart changed. Please refresh.", 409
    expected_revision = int(raw_revision)
    db.session.rollback()
    try:
        with db.session.begin():
            cart = get_authorized_cart_for_shop(shop["shop_id"], lock=True)
            if cart is None:
                return "Cart unavailable.", 400
            if cart.revision != expected_revision:
                return "Cart changed. Please refresh.", 409
            if get_product_by_id_and_shop(product_id, shop["shop_id"]) is None:
                return "Product is unavailable.", 404
            item = ShoppingCartItem.query.filter_by(
                cart_id=cart.cart_id, product_id=product_id
            ).first()
            if item is None:
                return "Cart item not found.", 404
            item.quantity_grams = quantity
            now = datetime.now()
            cart.revision += 1
            cart.updated_at = now
            invalidate_active_checkout_contexts(cart.cart_id, cart.revision, now)
    except SQLAlchemyError:
        db.session.rollback()
        return "Could not update cart.", 500
    return redirect(get_customer_urls(shop, use_host_routing)["cart"])


@app.route("/shop/<subdomain>/update-cart", methods=["POST"])
@csrf_protect
def update_shop_cart(subdomain):
    shop = get_shop_by_subdomain(subdomain)

    if shop is None:
        return "Shop not found", 404

    return update_cart_for_shop(shop, use_host_routing=False)


def remove_cart_item_for_shop(shop, use_host_routing):
    product_id, product_error = get_positive_form_integer(
        "product_id",
        2_147_483_647,
        "Invalid product."
    )
    if product_error:
        return product_error, 400
    raw_revision = request.form.get("cart_revision")
    if raw_revision is None or not raw_revision.isdigit():
        return "Cart changed. Please refresh.", 409
    expected_revision = int(raw_revision)
    db.session.rollback()
    try:
        with db.session.begin():
            cart = get_authorized_cart_for_shop(shop["shop_id"], lock=True)
            if cart is None:
                return "Cart unavailable.", 400
            if cart.revision != expected_revision:
                return "Cart changed. Please refresh.", 409
            item = ShoppingCartItem.query.filter_by(
                cart_id=cart.cart_id, product_id=product_id
            ).first()
            if item is None:
                return "Cart item not found.", 404
            db.session.delete(item)
            now = datetime.now()
            cart.revision += 1
            cart.updated_at = now
            invalidate_active_checkout_contexts(cart.cart_id, cart.revision, now)
    except SQLAlchemyError:
        db.session.rollback()
        return "Could not update cart.", 500
    return redirect(get_customer_urls(shop, use_host_routing)["cart"])


@app.route("/shop/<subdomain>/remove-from-cart", methods=["POST"])
@csrf_protect
def remove_shop_cart_item(subdomain):
    shop = get_shop_by_subdomain(subdomain)

    if shop is None:
        return "Shop not found", 404

    return remove_cart_item_for_shop(shop, use_host_routing=False)


@app.route("/shop/<subdomain>/checkout")
def shop_checkout(subdomain):
    shop = get_shop_by_subdomain(subdomain)

    if shop is None:
        return "Shop not found", 404

    return render_shop_checkout(shop, use_host_routing=False)


def render_shop_checkout(shop, use_host_routing):
    db.session.rollback()
    try:
        with db.session.begin():
            cart = get_authorized_cart_for_shop(shop["shop_id"], lock=True)
            if cart is None:
                return "Cart unavailable.", 400
            cart_items, error = get_shop_checkout_items(shop, cart)
            if error:
                return error, 400
            fingerprint = cart_fingerprint(get_cart_items(cart))
            context = CheckoutContext.query.filter_by(
                shop_id=shop["shop_id"], cart_id=cart.cart_id,
                cart_revision=cart.revision
            ).first()
            if context is None:
                context = CheckoutContext(
                    checkout_key=secrets.token_urlsafe(32), shop_id=shop["shop_id"],
                    cart_id=cart.cart_id, cart_revision=cart.revision,
                    cart_fingerprint=fingerprint, status=CHECKOUT_STATUS_ACTIVE,
                    created_at=datetime.now()
                )
                db.session.add(context)
                db.session.flush()
            if context.status != CHECKOUT_STATUS_ACTIVE:
                return "Cart changed. Please refresh.", 409
            checkout_key = context.checkout_key
    except IntegrityError as error:
        # A concurrent first checkout GET inserted the unique context first.
        db.session.rollback()
        if not is_checkout_context_integrity_error(error):
            return "Could not start checkout.", 500
        cart = get_authorized_cart_for_shop(shop["shop_id"])
        if cart is None:
            return "Cart unavailable.", 400
        context = CheckoutContext.query.filter_by(
            shop_id=shop["shop_id"], cart_id=cart.cart_id,
            cart_revision=cart.revision
        ).first()
        if context is None or context.status != CHECKOUT_STATUS_ACTIVE:
            return "Cart changed. Please refresh.", 409
        cart_items, error = get_shop_checkout_items(shop, cart)
        if error:
            return error, 400
        checkout_key = context.checkout_key
    except SQLAlchemyError:
        db.session.rollback()
        return "Could not start checkout.", 500

    total = sum((item["line_total"] for item in cart_items), Decimal("0.00"))

    return render_template(
        "checkout.html",
        cart_items=cart_items,
        total=total,
        shop=shop,
        is_shop_checkout=True,
        checkout_key=checkout_key,
        customer_urls=get_customer_urls(shop, use_host_routing)
    )


@app.route("/shop/<subdomain>/place-order", methods=["POST"])
@csrf_protect
def place_shop_order(subdomain):
    shop = get_shop_by_subdomain(subdomain)

    if shop is None:
        return "Shop not found", 404

    return create_shop_order(shop, use_host_routing=False)


def create_shop_order(shop, use_host_routing):
    checkout_key = request.form.get("checkout_key", "")
    cart_id = get_session_cart_id()
    if (
        not isinstance(checkout_key, str)
        or not 0 < len(checkout_key) <= CHECKOUT_KEY_MAX_LENGTH
        or cart_id is None
    ):
        return "Invalid checkout.", 400

    order = None
    try:
        # Shop lookup occurs before this helper. End its read-only transaction
        # so the complete checkout write path below has one explicit boundary.
        db.session.rollback()

        with db.session.begin():
            acquire_shop_checkout_lock(shop["shop_id"])

            active_shop = Shop.query.filter_by(
                id=shop["shop_id"],
                active=True
            ).first()
            if active_shop is None:
                return "Shop not found.", 404

            cart = get_authorized_cart_for_shop(shop["shop_id"], lock=True)
            if cart is None:
                return "Cart unavailable.", 400
            context = CheckoutContext.query.filter_by(
                checkout_key=checkout_key, shop_id=shop["shop_id"],
                cart_id=cart_id
            ).with_for_update().first()
            if context is None:
                return "Invalid checkout.", 400
            if context.status == CHECKOUT_STATUS_COMPLETED:
                order = context.order or get_order_by_checkout_key(
                    shop["shop_id"], checkout_key
                )
                if order is None:
                    return "Could not place order.", 500
            elif context.status != CHECKOUT_STATUS_ACTIVE:
                return "Cart changed. Please refresh.", 409
            elif cart.revision != context.cart_revision or (
                cart_fingerprint(get_cart_items(cart)) != context.cart_fingerprint
            ):
                return "Cart changed. Please refresh.", 409
            else:
                try:
                    name = request.form["name"].strip()
                    submitted_phone = request.form["phone"].strip()
                except KeyError:
                    return "Invalid customer details.", 400
                phone = "".join(character for character in submitted_phone if character.isdigit())
                if (
                    not name or len(name) > MAX_CUSTOMER_NAME_LENGTH
                    or not name.replace(" ", "").isalpha()
                ):
                    return "Invalid name.", 400
                if not re.fullmatch(r"[0-9\s()-]+", submitted_phone) or len(phone) != 10:
                    return "Invalid phone number.", 400

                cart_items, error = get_shop_checkout_items(shop, cart)
                if error:
                    return error, 400

                now = datetime.now()
                customer = get_or_create_customer(
                    shop["shop_id"],
                    name,
                    phone,
                    now
                )

                order = DbOrder(
                    order_number=get_next_order_number(shop["shop_id"]),
                    checkout_key=checkout_key,
                    shop_id=shop["shop_id"],
                    customer_id=customer.id,
                    status="New",
                    total=Decimal("0.00"),
                    created_at=now,
                    updated_at=now
                )
                db.session.add(order)
                db.session.flush()

                total = Decimal("0.00")

                for item in cart_items:
                    db.session.add(DbOrderItem(
                        order=order,
                        product=item["product"],
                        quantity_grams=item["quantity"],
                        unit_price=item["unit_price"],
                        line_total=item["line_total"]
                    ))
                    total += item["line_total"]

                order.total = total
                context.status = CHECKOUT_STATUS_COMPLETED
                context.order = order
                context.completed_at = now
                for item in get_cart_items(cart):
                    db.session.delete(item)
                cart.revision += 1
                cart.updated_at = now
                invalidate_active_checkout_contexts(cart.cart_id, cart.revision, now)

    except IntegrityError as error:
        db.session.rollback()
        if is_checkout_key_integrity_error(error):
            order = get_order_by_checkout_key(shop["shop_id"], checkout_key)
            if order is not None:
                return render_template(
                    "order_success.html",
                    order=order,
                    shop=shop,
                    is_shop_order_success=True,
                    customer_urls=get_customer_urls(shop, use_host_routing)
                )
        return "Could not place order.", 500
    except SQLAlchemyError:
        db.session.rollback()
        return "Could not place order.", 500

    return render_template(
        "order_success.html",
        order=order,
        shop=shop,
        is_shop_order_success=True,
        customer_urls=get_customer_urls(shop, use_host_routing)
    )


@app.route("/checkout")
def checkout():
    shop = get_host_shop()
    if shop is not None:
        return render_shop_checkout(shop, use_host_routing=True)

    if app.config["BUDDY_BASE_DOMAIN"]:
        return "Shop not found.", 404

    return redirect_to_session_shop("shop_checkout")


@app.route("/place-order", methods=["POST"])
@csrf_protect
def place_order():
    shop = get_host_shop()
    if shop is not None:
        return create_shop_order(shop, use_host_routing=True)

    if app.config["BUDDY_BASE_DOMAIN"]:
        return "Shop not found.", 404

    return redirect_to_session_shop("place_shop_order", code=307)


@app.route("/dashboard")
@login_required
def dashboard():

    status_filter = request.args.get("status")

    shop_id = g.current_user.shop_id

    now = datetime.now()
    start = now.replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0
    )
    end = start.replace(
        hour=23,
        minute=59,
        second=59,
        microsecond=999999
    )

    order_count = get_today_order_count_for_shop(
        shop_id,
        start,
        end
    )

    total_sales = get_today_sales_for_shop(
        shop_id,
        start,
        end
    )

    chicken_grams, mutton_grams = get_today_items_sold_for_shop(
        shop_id,
        start,
        end
    )

    average_order_value = get_today_average_order_value_for_shop(
        shop_id,
        start,
        end
    )

    product_sales = get_today_product_sales_for_shop(
        shop_id,
        start,
        end
    )

    sorted_product_sales = sorted(
        product_sales.items(),
        key=lambda item: item[1],
        reverse=True
    )

    today_orders = get_today_orders_for_shop(
        shop_id,
        start,
        end
    )

    if status_filter:
        today_orders = [
            order
            for order in today_orders
            if order.status == status_filter
        ]

    return render_template(
        "dashboard.html",
        order_count=order_count,
        total_sales=total_sales,
        chicken_quantity=format_quantity(chicken_grams),
        mutton_quantity=format_quantity(mutton_grams),
        average_order_value=average_order_value,
        product_sales=sorted_product_sales,
        today_orders=today_orders,
        status_filter=status_filter,
        allowed_transitions=ALLOWED_STATUS_TRANSITIONS
    )


@app.route("/order/<int:order_number>")
@login_required
def order_details(order_number):

    order = get_order_by_number(
        order_number,
        g.current_user.shop_id
    )

    if order is None:
        return "Order not found.", 404

    return render_template(
        "order_details.html",
        order=order
    )


@app.route("/search-order")
@login_required
def search_order():

    return render_template("order_search.html")


@app.route("/search-order", methods=["POST"])
@login_required
@csrf_protect
def search_order_submit():

    try:
        order_number = int(request.form["order_number"])
    except (KeyError, ValueError):
        return "Invalid order number.", 400

    order = get_order_by_number(
        order_number,
        g.current_user.shop_id
    )

    if order is None:
        return "Order not found.", 404

    return render_template(
        "order_details.html",
        order=order
    )


@app.route("/search-customer", methods=["POST"])
@login_required
@csrf_protect
def search_customer():

    name = request.form["name"].strip()

    if not name:
        return "Customer name is required.", 400

    matching_orders = get_orders_by_customer_name(
        g.current_user.shop_id,
        name
    )

    return render_template(
        "customer_orders.html",
        name=name,
        orders=matching_orders
    )


@app.route("/update-status", methods=["POST"])
@login_required
@csrf_protect
def update_status():
    redirect_target = _safe_status_update_redirect_target()
    order_number, order_number_error = get_positive_form_integer(
        "order_number",
        2_147_483_647,
        "Invalid order number."
    )
    new_status = request.form.get("status")

    if order_number_error:
        flash(order_number_error)
        return redirect(redirect_target)

    if new_status not in ALLOWED_STATUS_TRANSITIONS:
        flash("Invalid status change.")
        return redirect(redirect_target)

    shop_id = g.current_user.shop_id

    order = get_order_by_number(
        order_number,
        shop_id
    )

    if order is None:
        flash("Order not found.")
        return redirect(redirect_target)

    if new_status not in ALLOWED_STATUS_TRANSITIONS.get(order.status, []):
        flash("Invalid status change.")
        return redirect(redirect_target)

    order.status = new_status

    try:
        db.session.commit()
        flash("Order status updated successfully.")
    except Exception:
        db.session.rollback()
        flash("Could not update order status.")

    return redirect(redirect_target)


@app.route("/orders")
@login_required
def orders_page():

    status_filter = request.args.get("status")
    date_filter = request.args.get("date")

    all_orders = get_all_orders_for_shop(g.current_user.shop_id)

    if status_filter:
        all_orders = [
            order
            for order in all_orders
            if order.status == status_filter
        ]

    if date_filter:
        all_orders = [
            order
            for order in all_orders
            if order.created_at.date().isoformat() == date_filter
        ]

    return render_template(
        "orders.html",
        orders=all_orders,
        status_filter=status_filter,
        date_filter=date_filter
    )


@app.route("/current-orders")
@login_required
def current_orders_page():

    shop_id = g.current_user.shop_id

    current_orders = get_current_orders_for_shop(shop_id)

    return render_template(
        "current_orders.html",
        orders=current_orders,
        allowed_transitions=ALLOWED_STATUS_TRANSITIONS
    )


@app.route("/webhook", methods=["GET", "POST"])
def webhook():
    """Reserved disabled endpoint for the postponed WhatsApp integration.

    The endpoint deliberately does not verify, parse, log, or process webhook
    requests. Keeping this route returns a stable, non-sensitive failure for
    any old callback configuration until WhatsApp is explicitly reintroduced.
    """
    return "Not found.", 404


@app.route("/shop/<subdomain>")
def shop(subdomain):

    shop = get_shop_by_subdomain(subdomain)

    if shop is None:
        return "Shop not found", 404

    session["shop_subdomain"] = shop["subdomain"]

    return render_shop_home(shop, use_host_routing=False)


if __name__ == "__main__":
    app.run(
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "5000")),
        debug=False
    )
