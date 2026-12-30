"""Server-side cart management, cookie binding, and cart routes."""

from decimal import Decimal, ROUND_HALF_UP
import hashlib
import re
import secrets

from flask import (
    current_app,
    flash,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
)
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from database import (
    CheckoutContext,
    ShoppingCart,
    ShoppingCartItem,
    db,
    get_product_by_id_and_shop,
    get_shop_by_subdomain,
    utc_now,
)
from buddy.shared import (
    active_app,
    csrf_protect,
    get_customer_urls,
    get_host_shop,
    get_positive_form_integer,
    log_caught_exception,
    redirect_to_session_shop,
    render_refresh_error_page,
    render_shop_not_found,
    resolve_dep,
)


MAX_CART_QUANTITY_GRAMS = 100_000
CART_ID_SESSION_KEY = "cart_id"
CART_IDS_SESSION_KEY = "cart_ids"
BROWSER_ID_COOKIE_NAME = "buddy_browser"
BROWSER_ID_MAX_AGE_SECONDS = 60 * 60 * 24 * 30
_CHECKOUT_ACTIVE = "active"
_CHECKOUT_INVALIDATED = "invalidated"


def _clear_obsolete_client_cart():
    """Discard pre-server-cart cookies rather than trusting their item data."""
    if "cart" in session or "checkout_context" in session:
        session.pop("cart", None)
        session.pop("checkout_context", None)
        session.modified = True


def _has_any_session_cart():
    _clear_obsolete_client_cart()
    if isinstance(session.get(CART_ID_SESSION_KEY), str) and session.get(CART_ID_SESSION_KEY):
        return True
    cart_ids = session.get(CART_IDS_SESSION_KEY)
    return isinstance(cart_ids, dict) and any(
        isinstance(val, str) and bool(val) for val in cart_ids.values()
    )


def get_session_cart_id(shop_id=None):
    _clear_obsolete_client_cart()
    if shop_id is not None:
        cart_ids = session.get(CART_IDS_SESSION_KEY)
        if isinstance(cart_ids, dict):
            scoped_id = cart_ids.get(str(shop_id))
            if isinstance(scoped_id, str) and 0 < len(scoped_id) <= 64:
                return scoped_id
    cart_id = session.get(CART_ID_SESSION_KEY)
    if not isinstance(cart_id, str) or not 0 < len(cart_id) <= 64:
        return None
    return cart_id


def set_session_cart_id(shop_id, cart_id):
    cart_ids = session.get(CART_IDS_SESSION_KEY)
    updated_ids = dict(cart_ids) if isinstance(cart_ids, dict) else {}
    updated_ids[str(shop_id)] = cart_id
    session[CART_IDS_SESSION_KEY] = updated_ids
    session[CART_ID_SESSION_KEY] = cart_id
    session.modified = True


def browser_identity_serializer():
    return URLSafeTimedSerializer(active_app().config["SECRET_KEY"], salt="buddy-browser-id")


def signed_browser_identity(browser_id):
    return browser_identity_serializer().dumps({"browser_id": browser_id})


def _set_browser_identity_cookie(response, browser_id):
    max_age = resolve_dep("BROWSER_ID_MAX_AGE_SECONDS", BROWSER_ID_MAX_AGE_SECONDS)
    response.set_cookie(
        BROWSER_ID_COOKIE_NAME,
        signed_browser_identity(browser_id),
        max_age=max_age,
        httponly=True,
        secure=current_app.config["SESSION_COOKIE_SECURE"],
        samesite="Lax",
        path="/",
    )


def get_browser_identity():
    """Read only a signed, HttpOnly anonymous-browser cookie."""
    value = request.cookies.get(BROWSER_ID_COOKIE_NAME)
    if not isinstance(value, str) or not value:
        return None
    max_age = resolve_dep("BROWSER_ID_MAX_AGE_SECONDS", BROWSER_ID_MAX_AGE_SECONDS)
    try:
        payload = browser_identity_serializer().loads(
            value, max_age=max_age
        )
    except BadSignature:
        return None
    browser_id = payload.get("browser_id") if isinstance(payload, dict) else None
    if not isinstance(browser_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", browser_id):
        return None
    return browser_id


def _resolve_session_cart_binding(shop_id):
    """Return ('scoped', cart_id), ('none', None), or ('invalid', cart_id) for shop_id."""
    _clear_obsolete_client_cart()
    cart_ids = session.get(CART_IDS_SESSION_KEY)
    if isinstance(cart_ids, dict) and str(shop_id) in cart_ids:
        scoped_id = cart_ids.get(str(shop_id))
        if not isinstance(scoped_id, str) or not 0 < len(scoped_id) <= 64:
            return "invalid", None
        return "scoped", scoped_id

    legacy_id = session.get(CART_ID_SESSION_KEY)
    if isinstance(legacy_id, str) and 0 < len(legacy_id) <= 64:
        existing = ShoppingCart.query.filter_by(cart_id=legacy_id).first()
        if existing is None:
            return "invalid", legacy_id
        if existing.shop_id == shop_id:
            return "scoped", legacy_id
    elif legacy_id is not None:
        return "invalid", None

    return "none", None


def get_authorized_cart_for_shop(shop_id, lock=False, bind_session=True):
    """Resolve a cart for this shop and browser, recovering returning browser carts."""
    browser_id = get_browser_identity()
    status, session_cart_id = _resolve_session_cart_binding(shop_id)
    if status == "invalid" or browser_id is None:
        return None

    if status == "scoped":
        query = ShoppingCart.query.filter_by(cart_id=session_cart_id, shop_id=shop_id)
        if lock:
            query = query.with_for_update()
        cart = query.first()
        if cart is None or cart.browser_id != browser_id:
            return None
        return cart

    query = ShoppingCart.query.filter_by(shop_id=shop_id, browser_id=browser_id)
    if lock:
        query = query.with_for_update()
    cart = query.first()
    if cart is not None and bind_session:
        set_session_cart_id(shop_id, cart.cart_id)
    return cart


def has_invalid_cart_state_for_shop(shop_id):
    """Return True when session references a cart for this shop without valid ownership."""
    status, _session_cart_id = _resolve_session_cart_binding(shop_id)
    if status == "invalid":
        return True
    if status == "scoped":
        return get_authorized_cart_for_shop(shop_id) is None
    return False


def cart_belongs_to_shop(shop_id):
    """Return whether the browser/session does not hold a tampered cart for shop_id."""
    return not has_invalid_cart_state_for_shop(shop_id)


def get_cart_items(cart):
    if cart is None:
        return []
    return (
        ShoppingCartItem.query
        .filter_by(cart_id=cart.cart_id)
        .order_by(ShoppingCartItem.product_id)
        .all()
    )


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
                "is_available": False,
            })
            continue
        unit_price = Decimal(product.price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        line_price = (
            unit_price * Decimal(item.quantity_grams) / Decimal("1000")
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        cart_items.append({
            "product": product.name,
            "product_id": product.id,
            "shop_id": product.shop_id,
            "quantity": item.quantity_grams,
            "price": line_price,
            "is_available": True,
        })
    return cart_items, cart


def calculate_cart_total(cart_items):
    total = Decimal("0.00")
    for item in cart_items:
        if item["price"] is not None:
            total += Decimal(item["price"])
    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def cart_fingerprint(cart_items):
    canonical = "|".join(
        f"{item.product_id}:{item.quantity_grams}"
        for item in sorted(cart_items, key=lambda item: item.product_id)
    )
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def is_cart_browser_integrity_error(error):
    original_error = getattr(error, "orig", None)
    diagnostics = getattr(original_error, "diag", None)
    if getattr(diagnostics, "constraint_name", None) == "uq_carts_shop_browser":
        return True
    return "uq_carts_shop_browser" in str(original_error).lower()


def invalidate_active_checkout_contexts(cart_id, revision, now):
    CheckoutContext.query.filter(
        CheckoutContext.cart_id == cart_id,
        CheckoutContext.status == _CHECKOUT_ACTIVE,
        CheckoutContext.cart_revision < revision,
    ).update(
        {
            "status": _CHECKOUT_INVALIDATED,
            "invalidated_at": now,
        },
        synchronize_session=False,
    )


def render_shop_cart_unavailable(shop, use_host_routing):
    urls = get_customer_urls(shop, use_host_routing)
    return render_refresh_error_page(
        400,
        title="Cart Unavailable",
        message="Cart unavailable. Your browser session may have expired — please refresh and try again.",
        action_url=urls["menu"],
        action_label="Return to Menu",
        shop=shop,
        customer_urls=urls,
    )


def render_shop_cart_changed(shop, use_host_routing):
    urls = get_customer_urls(shop, use_host_routing)
    return render_refresh_error_page(
        409,
        title="Cart Changed",
        message="Cart changed. Please refresh and try again.",
        action_url=urls["cart"],
        action_label="Return to Cart",
        shop=shop,
        customer_urls=urls,
    )


def render_shop_cart(
    shop,
    use_host_routing,
    form_error=None,
    entered_quantity="",
    error_product_id="",
    status_code=200,
):
    if not cart_belongs_to_shop(shop["shop_id"]):
        return render_shop_cart_unavailable(shop, use_host_routing)

    cart = get_authorized_cart_for_shop(shop["shop_id"])
    cart_items, cart = build_cart_items(shop, cart)
    total = calculate_cart_total(cart_items)
    has_unavailable_items = any(not item["is_available"] for item in cart_items)

    response = make_response(
        render_template(
            "cart.html",
            cart_items=cart_items,
            total=total,
            has_unavailable_items=has_unavailable_items,
            shop=shop,
            is_shop_cart=True,
            customer_urls=get_customer_urls(shop, use_host_routing),
            cart_revision=cart.revision if cart is not None else 0,
            cart_item_count=len(cart_items),
            form_error=form_error,
            entered_quantity=entered_quantity,
            error_product_id=error_product_id,
        ),
        status_code,
    )
    if get_browser_identity() is None and not _has_any_session_cart():
        _set_browser_identity_cookie(response, secrets.token_urlsafe(32))
    return response


def add_cart_item_for_shop(shop, use_host_routing):
    from buddy.shared import render_error_page
    from buddy.storefront import render_shop_menu

    urls = get_customer_urls(shop, use_host_routing)
    raw_quantity = request.form.get("quantity", "")
    raw_product_id = request.form.get("product_id", "")
    quantity, quantity_error = get_positive_form_integer(
        "quantity", MAX_CART_QUANTITY_GRAMS, "Invalid quantity."
    )
    product_id, product_error = get_positive_form_integer(
        "product_id", 2_147_483_647, "Invalid product."
    )
    if quantity_error:
        return render_shop_menu(
            shop,
            use_host_routing,
            form_error=quantity_error,
            entered_quantity=raw_quantity,
            error_product_id=raw_product_id,
            status_code=400,
        )
    if product_error:
        return render_shop_menu(
            shop,
            use_host_routing,
            form_error=product_error,
            entered_quantity=raw_quantity,
            error_product_id=raw_product_id,
            status_code=400,
        )

    browser_id = get_browser_identity()
    if browser_id is None:
        return render_refresh_error_page(
            400,
            title="Browser Setup Incomplete",
            message="Browser setup is incomplete or expired. Please refresh and try again.",
            action_url=urls["menu"],
            action_label="Return to Menu",
            shop=shop,
            customer_urls=urls,
        )

    raw_revision = request.form.get("cart_revision")
    if raw_revision == "0":
        expected_revision = 0
    else:
        expected_revision, revision_error = get_positive_form_integer(
            "cart_revision", 2_147_483_647, "Cart changed. Please refresh."
        )
        if revision_error:
            return render_shop_menu(
                shop,
                use_host_routing,
                form_error=revision_error,
                entered_quantity=raw_quantity,
                error_product_id=raw_product_id,
                status_code=409,
            )

    session_status, _ = _resolve_session_cart_binding(shop["shop_id"])
    initial_cart_request = session_status == "none" and expected_revision == 0
    for attempt in range(2):
        db.session.rollback()
        try:
            with db.session.begin():
                product = get_product_by_id_and_shop(product_id, shop["shop_id"])
                if product is None:
                    return render_shop_menu(
                        shop,
                        use_host_routing,
                        form_error="Product is unavailable.",
                        status_code=404,
                    )

                cart = get_authorized_cart_for_shop(
                    shop["shop_id"], lock=True, bind_session=False
                )
                if cart is None and session_status != "none":
                    return render_shop_cart_unavailable(shop, use_host_routing)
                if cart is None:
                    cart = (
                        ShoppingCart.query
                        .filter_by(shop_id=shop["shop_id"], browser_id=browser_id)
                        .with_for_update()
                        .first()
                    )
                if cart is None:
                    now_fn = resolve_dep("utc_now", utc_now)
                    now = now_fn()
                    cart = ShoppingCart(
                        cart_id=secrets.token_urlsafe(32),
                        shop_id=shop["shop_id"],
                        browser_id=browser_id,
                        revision=0,
                        created_at=now,
                        updated_at=now,
                    )
                    db.session.add(cart)
                    db.session.flush()

                if cart.browser_id != browser_id:
                    return render_shop_cart_changed(shop, use_host_routing)
                if cart.revision != expected_revision:
                    now_fn = resolve_dep("utc_now", utc_now)
                    can_converge_parallel_first_add = (
                        initial_cart_request
                        and cart.revision == 1
                        and (now_fn() - cart.created_at).total_seconds() <= 5
                        and CheckoutContext.query.filter_by(cart_id=cart.cart_id).count() == 0
                    )
                    if can_converge_parallel_first_add:
                        expected_revision = cart.revision
                    else:
                        if session_status == "none":
                            set_session_cart_id(shop["shop_id"], cart.cart_id)
                        return render_shop_menu(
                            shop,
                            use_host_routing,
                            form_error="Your cart already has existing items or changed. Please review your cart and try again.",
                            entered_quantity=raw_quantity,
                            error_product_id=raw_product_id,
                            status_code=409,
                        )

                item = ShoppingCartItem.query.filter_by(
                    cart_id=cart.cart_id, product_id=product_id
                ).first()
                if item is None:
                    db.session.add(
                        ShoppingCartItem(
                            cart_id=cart.cart_id,
                            product_id=product_id,
                            quantity_grams=quantity,
                        )
                    )
                else:
                    if item.quantity_grams + quantity > MAX_CART_QUANTITY_GRAMS:
                        return render_shop_menu(
                            shop,
                            use_host_routing,
                            form_error="Invalid quantity.",
                            entered_quantity=raw_quantity,
                            error_product_id=raw_product_id,
                            status_code=400,
                        )
                    item.quantity_grams += quantity

                now = resolve_dep("utc_now", utc_now)()
                cart.revision += 1
                cart.updated_at = now
                invalidate_active_checkout_contexts(cart.cart_id, cart.revision, now)
                created_cart_id = cart.cart_id
            set_session_cart_id(shop["shop_id"], created_cart_id)
            break
        except IntegrityError as error:
            db.session.rollback()
            if not (initial_cart_request and attempt == 0 and is_cart_browser_integrity_error(error)):
                log_caught_exception("add_cart_item_integrity_error", error)
                return render_error_page(
                    500,
                    "Cart Error",
                    "Could not update cart.",
                    action_url=urls["menu"],
                    action_label="Return to Menu",
                    shop=shop,
                    customer_urls=urls,
                )
            continue
        except SQLAlchemyError as error:
            db.session.rollback()
            log_caught_exception("add_cart_item_db_error", error)
            return render_error_page(
                500,
                "Cart Error",
                "Could not update cart.",
                action_url=urls["menu"],
                action_label="Return to Menu",
                shop=shop,
                customer_urls=urls,
            )
    else:
        return render_error_page(
            500,
            "Cart Error",
            "Could not update cart.",
            action_url=urls["menu"],
            action_label="Return to Menu",
            shop=shop,
            customer_urls=urls,
        )

    flash(f"{product.name} ({quantity} g) added to cart.")
    return redirect(urls["menu"])


def update_cart_for_shop(shop, use_host_routing):
    from buddy.shared import render_error_page

    urls = get_customer_urls(shop, use_host_routing)
    raw_product_id = request.form.get("product_id", "")
    raw_quantity = request.form.get("quantity", "")
    product_id, product_error = get_positive_form_integer(
        "product_id", 2_147_483_647, "Invalid product."
    )
    quantity, quantity_error = get_positive_form_integer(
        "quantity", MAX_CART_QUANTITY_GRAMS, "Invalid quantity."
    )
    if product_error:
        return render_shop_cart(
            shop,
            use_host_routing,
            form_error=product_error,
            entered_quantity=raw_quantity,
            error_product_id=raw_product_id,
            status_code=400,
        )
    if quantity_error:
        return render_shop_cart(
            shop,
            use_host_routing,
            form_error=quantity_error,
            entered_quantity=raw_quantity,
            error_product_id=raw_product_id,
            status_code=400,
        )
    raw_revision = request.form.get("cart_revision")
    if raw_revision is None or not raw_revision.isdigit():
        return render_shop_cart_changed(shop, use_host_routing)
    expected_revision = int(raw_revision)
    db.session.rollback()
    try:
        with db.session.begin():
            cart = get_authorized_cart_for_shop(shop["shop_id"], lock=True)
            if cart is None:
                return render_shop_cart_unavailable(shop, use_host_routing)
            if cart.revision != expected_revision:
                return render_shop_cart_changed(shop, use_host_routing)
            if get_product_by_id_and_shop(product_id, shop["shop_id"]) is None:
                return render_shop_cart(
                    shop,
                    use_host_routing,
                    form_error="Product is unavailable.",
                    status_code=404,
                )
            item = ShoppingCartItem.query.filter_by(
                cart_id=cart.cart_id, product_id=product_id
            ).first()
            if item is None:
                return render_shop_cart(
                    shop,
                    use_host_routing,
                    form_error="Cart item not found.",
                    status_code=404,
                )
            item.quantity_grams = quantity
            now = resolve_dep("utc_now", utc_now)()
            cart.revision += 1
            cart.updated_at = now
            invalidate_active_checkout_contexts(cart.cart_id, cart.revision, now)
    except SQLAlchemyError as error:
        db.session.rollback()
        log_caught_exception("update_cart_db_error", error)
        return render_error_page(
            500,
            "Cart Error",
            "Could not update cart.",
            action_url=urls["cart"],
            action_label="Return to Cart",
            shop=shop,
            customer_urls=urls,
        )
    return redirect(urls["cart"])


def remove_cart_item_for_shop(shop, use_host_routing):
    from buddy.shared import render_error_page

    urls = get_customer_urls(shop, use_host_routing)
    product_id, product_error = get_positive_form_integer(
        "product_id", 2_147_483_647, "Invalid product."
    )
    if product_error:
        return render_shop_cart(
            shop, use_host_routing, form_error=product_error, status_code=400
        )
    raw_revision = request.form.get("cart_revision")
    if raw_revision is None or not raw_revision.isdigit():
        return render_shop_cart_changed(shop, use_host_routing)
    expected_revision = int(raw_revision)
    db.session.rollback()
    try:
        with db.session.begin():
            cart = get_authorized_cart_for_shop(shop["shop_id"], lock=True)
            if cart is None:
                return render_shop_cart_unavailable(shop, use_host_routing)
            if cart.revision != expected_revision:
                return render_shop_cart_changed(shop, use_host_routing)
            item = ShoppingCartItem.query.filter_by(
                cart_id=cart.cart_id, product_id=product_id
            ).first()
            if item is None:
                return render_shop_cart(
                    shop,
                    use_host_routing,
                    form_error="Cart item not found.",
                    status_code=404,
                )
            db.session.delete(item)
            now = resolve_dep("utc_now", utc_now)()
            cart.revision += 1
            cart.updated_at = now
            invalidate_active_checkout_contexts(cart.cart_id, cart.revision, now)
    except SQLAlchemyError as error:
        db.session.rollback()
        log_caught_exception("remove_cart_item_db_error", error)
        return render_error_page(
            500,
            "Cart Error",
            "Could not update cart.",
            action_url=urls["cart"],
            action_label="Return to Cart",
            shop=shop,
            customer_urls=urls,
        )
    return redirect(urls["cart"])


def register_cart_routes(app):
    """Register host-based and path-based public cart routes."""

    @app.route("/cart-bootstrap", methods=["POST"])
    @csrf_protect
    def cart_bootstrap():
        if get_browser_identity() is not None:
            return jsonify({"ready": True})
        response = jsonify({"ready": True})
        _set_browser_identity_cookie(response, secrets.token_urlsafe(32))
        return response

    @app.route("/shop/<subdomain>/add-to-cart", methods=["POST"])
    @csrf_protect
    def add_shop_cart_item(subdomain):
        shop = get_shop_by_subdomain(subdomain)
        if shop is None:
            return render_shop_not_found()
        return add_cart_item_for_shop(shop, use_host_routing=False)

    @app.route("/add-to-cart", methods=["POST"])
    @csrf_protect
    def add_to_cart():
        shop = get_host_shop()
        if shop is not None:
            return add_cart_item_for_shop(shop, use_host_routing=True)
        if current_app.config["BUDDY_BASE_DOMAIN"]:
            return render_shop_not_found()
        return redirect_to_session_shop("add_shop_cart_item", code=307)

    @app.route("/update-cart", methods=["POST"])
    @csrf_protect
    def update_cart():
        shop = get_host_shop()
        if shop is not None:
            return update_cart_for_shop(shop, use_host_routing=True)
        if current_app.config["BUDDY_BASE_DOMAIN"]:
            return render_shop_not_found()
        return redirect_to_session_shop("update_shop_cart", code=307)

    @app.route("/remove-from-cart", methods=["POST"])
    @csrf_protect
    def remove_from_cart():
        shop = get_host_shop()
        if shop is not None:
            return remove_cart_item_for_shop(shop, use_host_routing=True)
        if current_app.config["BUDDY_BASE_DOMAIN"]:
            return render_shop_not_found()
        return redirect_to_session_shop("remove_shop_cart_item", code=307)

    @app.route("/cart")
    def cart():
        shop = get_host_shop()
        if shop is not None:
            return render_shop_cart(shop, use_host_routing=True)
        if current_app.config["BUDDY_BASE_DOMAIN"]:
            return render_shop_not_found()
        return redirect_to_session_shop("shop_cart")

    @app.route("/shop/<subdomain>/cart")
    def shop_cart(subdomain):
        shop = get_shop_by_subdomain(subdomain)
        if shop is None:
            return render_shop_not_found()
        return render_shop_cart(shop, use_host_routing=False)

    @app.route("/shop/<subdomain>/update-cart", methods=["POST"])
    @csrf_protect
    def update_shop_cart(subdomain):
        shop = get_shop_by_subdomain(subdomain)
        if shop is None:
            return render_shop_not_found()
        return update_cart_for_shop(shop, use_host_routing=False)

    @app.route("/shop/<subdomain>/remove-from-cart", methods=["POST"])
    @csrf_protect
    def remove_shop_cart_item(subdomain):
        shop = get_shop_by_subdomain(subdomain)
        if shop is None:
            return render_shop_not_found()
        return remove_cart_item_for_shop(shop, use_host_routing=False)
