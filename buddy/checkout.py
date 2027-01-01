"""Idempotent checkout page, price-change verification, and order creation."""

from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import secrets

from flask import current_app, make_response, render_template, request, url_for
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from database import (
    CheckoutContext,
    Order as DbOrder,
    OrderItem as DbOrderItem,
    Shop,
    acquire_shop_checkout_lock,
    db,
    get_next_order_number,
    get_or_create_customer,
    get_order_by_checkout_key,
    get_order_by_tracking_token,
    get_product_by_id_and_shop,
    get_shop_by_subdomain,
    utc_now,
)
from buddy.cart import (
    MAX_CART_QUANTITY_GRAMS,
    cart_fingerprint,
    get_authorized_cart_for_shop,
    get_cart_items,
    invalidate_active_checkout_contexts,
    render_shop_cart_changed,
    render_shop_cart_unavailable,
)
from buddy.shared import (
    csrf_protect,
    get_client_ip,
    get_customer_urls,
    get_host_shop,
    log_caught_exception,
    normalize_customer_phone,
    rate_limiter,
    redirect_to_session_shop,
    render_error_page,
    render_rate_limited,
    render_shop_not_found,
    resolve_dep,
    validate_customer_name,
)
from buddy.statuses import FULFILLMENT_TYPES, ORDER_SOURCES


ORDER_IP_RATE_LIMIT = 20
ORDER_PHONE_RATE_LIMIT = 5
ORDER_RATE_LIMIT = ORDER_PHONE_RATE_LIMIT
ORDER_RATE_WINDOW_SECONDS = 600
MAX_DELIVERY_ADDRESS_LENGTH = 500
CHECKOUT_KEY_MAX_LENGTH = 64
CHECKOUT_STATUS_ACTIVE = "active"
CHECKOUT_STATUS_INVALIDATED = "invalidated"
CHECKOUT_STATUS_COMPLETED = "completed"


def build_checkout_price_snapshot(cart_items):
    return {
        str(item["product"].id): f"{item['unit_price']:.2f}"
        for item in sorted(cart_items, key=lambda item: item["product"].id)
    }


def checkout_price_fingerprint(price_snapshot):
    canonical = "|".join(
        f"{product_id}:{price}"
        for product_id, price in sorted(
            price_snapshot.items(),
            key=lambda pair: int(pair[0]),
        )
    )
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def parse_quoted_prices(raw_json):
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def describe_price_changes(old_snapshot, cart_items):
    changes = []
    for item in cart_items:
        pid = str(item["product"].id)
        new_price = f"{item['unit_price']:.2f}"
        old_price = old_snapshot.get(pid)
        if old_price is not None and old_price != new_price:
            changes.append({
                "name": item["product"].name,
                "old_price": old_price,
                "new_price": new_price,
            })
    return changes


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


def price_shop_product_items(
    shop_id,
    item_quantities,
    *,
    invalid_error="Invalid shop cart.",
    unavailable_error="A product in your cart is unavailable.",
):
    """Validate shop-owned active products/quantities and calculate Decimal totals."""
    priced_items = []
    for product_id, quantity in item_quantities:
        if (
            not isinstance(product_id, int)
            or isinstance(product_id, bool)
            or not isinstance(quantity, int)
            or isinstance(quantity, bool)
            or quantity <= 0
            or quantity > MAX_CART_QUANTITY_GRAMS
        ):
            return None, invalid_error

        product = get_product_by_id_and_shop(product_id, shop_id)
        if product is None:
            return None, unavailable_error

        unit_price = Decimal(product.price).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        line_total = (
            unit_price * Decimal(quantity) / Decimal("1000")
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        priced_items.append({
            "product": product,
            "quantity": quantity,
            "unit_price": unit_price,
            "line_total": line_total,
        })

    return priced_items, None


def validate_order_customer_and_fulfillment(form):
    """Validate customer name, phone, fulfillment type, and delivery address."""
    if "name" not in form or "phone" not in form:
        return None, "Invalid customer details."

    name = validate_customer_name(form["name"])
    if name is None:
        return None, "Invalid name."

    phone = normalize_customer_phone(form["phone"])
    if phone is None:
        return None, "Invalid phone number."

    fulfillment_type = form.get("fulfillment_type", "").strip().lower()
    if fulfillment_type not in FULFILLMENT_TYPES:
        return None, "Please choose delivery or pickup."

    delivery_address = None
    if fulfillment_type == "delivery":
        delivery_address = form.get("delivery_address", "").strip()
        if not delivery_address:
            return None, "Delivery address is required."
        if len(delivery_address) > MAX_DELIVERY_ADDRESS_LENGTH:
            return None, "Delivery address must be at most 500 characters."

    return {
        "name": name,
        "phone": phone,
        "fulfillment_type": fulfillment_type,
        "delivery_address": delivery_address,
    }, None


def execute_shop_order_transaction(shop_id, work_fn):
    """Run an order-creating transaction serialized by the shop's advisory lock."""
    lock_fn = resolve_dep("acquire_shop_checkout_lock", acquire_shop_checkout_lock)
    db.session.rollback()
    with db.session.begin():
        lock_fn(shop_id)
        return work_fn()


def create_persisted_shop_order(
    shop_id,
    *,
    checkout_key,
    customer_details,
    priced_items,
    status="New",
    source="online",
    now=None,
):
    """Create customer snapshot, per-shop order number, Order, and OrderItems."""
    if source not in ORDER_SOURCES:
        raise ValueError(f"Unsupported order source: {source!r}")

    timestamp = now or resolve_dep("utc_now", utc_now)()
    next_order_number_fn = resolve_dep("get_next_order_number", get_next_order_number)
    customer = get_or_create_customer(
        shop_id,
        customer_details["name"],
        customer_details["phone"],
        timestamp,
    )

    order = DbOrder(
        order_number=next_order_number_fn(shop_id),
        checkout_key=checkout_key,
        tracking_token=secrets.token_urlsafe(32),
        shop_id=shop_id,
        customer_id=customer.id,
        customer_name=customer_details["name"],
        fulfillment_type=customer_details["fulfillment_type"],
        delivery_address=customer_details["delivery_address"],
        status=status,
        source=source,
        total=Decimal("0.00"),
        created_at=timestamp,
        updated_at=timestamp,
    )
    db.session.add(order)
    db.session.flush()

    total = Decimal("0.00")
    for item in priced_items:
        db.session.add(
            DbOrderItem(
                order=order,
                product=item["product"],
                product_name=item["product"].name,
                quantity_grams=item["quantity"],
                unit_price=item["unit_price"],
                line_total=item["line_total"],
            )
        )
        total += item["line_total"]

    order.total = total
    return order


def get_shop_checkout_items(shop, cart=None):
    cart = cart or get_authorized_cart_for_shop(shop["shop_id"])
    if cart is None:
        return None, "Your cart is empty."
    stored_items = get_cart_items(cart)
    if not stored_items:
        return None, "Your cart is empty."
    return price_shop_product_items(
        shop["shop_id"],
        [(item.product_id, item.quantity_grams) for item in stored_items],
    )


def render_shop_checkout(shop, use_host_routing):
    urls = get_customer_urls(shop, use_host_routing)
    db.session.rollback()
    try:
        with db.session.begin():
            cart = get_authorized_cart_for_shop(shop["shop_id"], lock=True)
            if cart is None:
                return render_shop_cart_unavailable(shop, use_host_routing)
            cart_items, error = get_shop_checkout_items(shop, cart)
            if error:
                return render_error_page(
                    400,
                    "Checkout Unavailable",
                    error,
                    action_url=urls["cart"],
                    action_label="Return to Cart",
                    shop=shop,
                    customer_urls=urls,
                )
            fingerprint = cart_fingerprint(get_cart_items(cart))
            price_snapshot = build_checkout_price_snapshot(cart_items)
            price_fp = checkout_price_fingerprint(price_snapshot)
            quoted_json = json.dumps(price_snapshot, sort_keys=True)
            context = CheckoutContext.query.filter_by(
                shop_id=shop["shop_id"],
                cart_id=cart.cart_id,
                cart_revision=cart.revision,
            ).first()
            if context is None:
                context = CheckoutContext(
                    checkout_key=secrets.token_urlsafe(32),
                    shop_id=shop["shop_id"],
                    cart_id=cart.cart_id,
                    cart_revision=cart.revision,
                    cart_fingerprint=fingerprint,
                    price_fingerprint=price_fp,
                    quoted_prices=quoted_json,
                    status=CHECKOUT_STATUS_ACTIVE,
                    created_at=resolve_dep("utc_now", utc_now)(),
                )
                db.session.add(context)
                db.session.flush()
            if context.status != CHECKOUT_STATUS_ACTIVE:
                return render_shop_cart_changed(shop, use_host_routing)
            if context.price_fingerprint != price_fp:
                context.price_fingerprint = price_fp
                context.quoted_prices = quoted_json
            checkout_key = context.checkout_key
    except IntegrityError as error:
        db.session.rollback()
        if not is_checkout_context_integrity_error(error):
            log_caught_exception("checkout_page_integrity_error", error)
            return render_error_page(
                500,
                "Checkout Error",
                "Could not start checkout.",
                action_url=urls["cart"],
                action_label="Return to Cart",
                shop=shop,
                customer_urls=urls,
            )
        cart = get_authorized_cart_for_shop(shop["shop_id"])
        if cart is None:
            return render_shop_cart_unavailable(shop, use_host_routing)
        context = CheckoutContext.query.filter_by(
            shop_id=shop["shop_id"],
            cart_id=cart.cart_id,
            cart_revision=cart.revision,
        ).first()
        if context is None or context.status != CHECKOUT_STATUS_ACTIVE:
            return render_shop_cart_changed(shop, use_host_routing)
        cart_items, error = get_shop_checkout_items(shop, cart)
        if error:
            return render_error_page(
                400,
                "Checkout Unavailable",
                error,
                action_url=urls["cart"],
                action_label="Return to Cart",
                shop=shop,
                customer_urls=urls,
            )
        price_fp = checkout_price_fingerprint(build_checkout_price_snapshot(cart_items))
        checkout_key = context.checkout_key
    except SQLAlchemyError as error:
        db.session.rollback()
        log_caught_exception("checkout_page_db_error", error)
        return render_error_page(
            500,
            "Checkout Error",
            "Could not start checkout.",
            action_url=urls["cart"],
            action_label="Return to Cart",
            shop=shop,
            customer_urls=urls,
        )

    total = sum((item["line_total"] for item in cart_items), Decimal("0.00"))

    return render_template(
        "checkout.html",
        cart_items=cart_items,
        total=total,
        shop=shop,
        is_shop_checkout=True,
        checkout_key=checkout_key,
        price_fingerprint=price_fp,
        form_values={},
        form_error=None,
        price_changed=False,
        price_changes=[],
        customer_urls=urls,
    )


def create_shop_order(shop, use_host_routing):
    client_ip = get_client_ip()
    submitted_phone = request.form.get("phone", "")
    normalized_rate_phone = normalize_customer_phone(submitted_phone)
    phone_digits = normalized_rate_phone or (
        "".join(character for character in submitted_phone if character.isdigit())
        if isinstance(submitted_phone, str) else ""
    )
    buckets = [(f"order:ip:{client_ip}", ORDER_IP_RATE_LIMIT, ORDER_RATE_WINDOW_SECONDS)]
    if phone_digits:
        buckets.append(
            (f"order:phone:{phone_digits}", ORDER_PHONE_RATE_LIMIT, ORDER_RATE_WINDOW_SECONDS)
        )
    allowed, retry_after = rate_limiter.check_and_record(buckets)
    if not allowed:
        return render_rate_limited(
            retry_after,
            get_customer_urls(shop, use_host_routing)["menu"],
            "Back to Menu",
        )

    urls = get_customer_urls(shop, use_host_routing)
    checkout_key = request.form.get("checkout_key", "")
    if (
        not isinstance(checkout_key, str)
        or not 0 < len(checkout_key) <= CHECKOUT_KEY_MAX_LENGTH
    ):
        return render_error_page(
            400,
            "Invalid Checkout",
            "Invalid checkout. Please return to your cart and try again.",
            action_url=urls["cart"],
            action_label="Return to Cart",
            shop=shop,
            customer_urls=urls,
        )

    order = None
    price_changed_payload = None
    form_error_payload = None
    early_response = None

    def _run_online_checkout():
        nonlocal order, price_changed_payload, form_error_payload, early_response

        active_shop = Shop.query.filter_by(
            id=shop["shop_id"], active=True
        ).first()
        if active_shop is None:
            early_response = render_shop_not_found()
            return

        cart = get_authorized_cart_for_shop(shop["shop_id"], lock=True)
        if cart is None:
            early_response = render_shop_cart_unavailable(shop, use_host_routing)
            return
        context = CheckoutContext.query.filter_by(
            checkout_key=checkout_key,
            shop_id=shop["shop_id"],
            cart_id=cart.cart_id,
        ).with_for_update().first()
        if context is None:
            early_response = render_error_page(
                400,
                "Invalid Checkout",
                "Invalid checkout. Please return to your cart and try again.",
                action_url=urls["cart"],
                action_label="Return to Cart",
                shop=shop,
                customer_urls=urls,
            )
            return
        if context.status == CHECKOUT_STATUS_COMPLETED:
            order = context.order or get_order_by_checkout_key(
                shop["shop_id"], checkout_key
            )
            if order is None:
                early_response = render_error_page(
                    500,
                    "Order Error",
                    "Could not place order.",
                    action_url=urls["cart"],
                    action_label="Return to Cart",
                    shop=shop,
                    customer_urls=urls,
                )
            return
        if context.status != CHECKOUT_STATUS_ACTIVE:
            early_response = render_shop_cart_changed(shop, use_host_routing)
            return
        if cart.revision != context.cart_revision or (
            cart_fingerprint(get_cart_items(cart)) != context.cart_fingerprint
        ):
            early_response = render_shop_cart_changed(shop, use_host_routing)
            return

        cart_items, error = get_shop_checkout_items(shop, cart)
        if error:
            early_response = render_error_page(
                400,
                "Checkout Unavailable",
                error,
                action_url=urls["cart"],
                action_label="Return to Cart",
                shop=shop,
                customer_urls=urls,
            )
            return

        current_snapshot = build_checkout_price_snapshot(cart_items)
        current_price_fp = checkout_price_fingerprint(current_snapshot)
        submitted_price_fp = request.form.get("quoted_price_fingerprint", "")
        context_price_changed = (
            context.price_fingerprint is not None
            and context.price_fingerprint != current_price_fp
        )
        submitted_price_changed = (
            bool(submitted_price_fp)
            and submitted_price_fp != current_price_fp
        )
        if context_price_changed or submitted_price_changed:
            old_snapshot = parse_quoted_prices(context.quoted_prices)
            context.price_fingerprint = current_price_fp
            context.quoted_prices = json.dumps(
                current_snapshot, sort_keys=True
            )
            price_changed_payload = {
                "cart_items": cart_items,
                "total": sum(
                    (item["line_total"] for item in cart_items),
                    Decimal("0.00"),
                ),
                "checkout_key": context.checkout_key,
                "price_fingerprint": current_price_fp,
                "price_changes": describe_price_changes(
                    old_snapshot, cart_items
                ),
            }
            return

        customer_details, validation_error = validate_order_customer_and_fulfillment(
            request.form
        )
        if validation_error is not None:
            form_error_payload = {
                "cart_items": cart_items,
                "total": sum(
                    (item["line_total"] for item in cart_items),
                    Decimal("0.00"),
                ),
                "checkout_key": context.checkout_key,
                "price_fingerprint": current_price_fp,
                "form_error": validation_error,
            }
            return

        order = create_persisted_shop_order(
            shop["shop_id"],
            checkout_key=checkout_key,
            customer_details=customer_details,
            priced_items=cart_items,
            status="New",
            source="online",
        )
        context.status = CHECKOUT_STATUS_COMPLETED
        context.order = order
        context.completed_at = order.created_at
        for item in get_cart_items(cart):
            db.session.delete(item)
        cart.revision += 1
        cart.updated_at = order.created_at
        invalidate_active_checkout_contexts(
            cart.cart_id, cart.revision, order.created_at
        )

    try:
        execute_shop_order_transaction(shop["shop_id"], _run_online_checkout)
        if early_response is not None:
            return early_response

    except IntegrityError as error:
        db.session.rollback()
        if is_checkout_key_integrity_error(error):
            order = get_order_by_checkout_key(shop["shop_id"], checkout_key)
            if order is not None:
                return _render_order_confirmation(order, shop, use_host_routing, urls)
        log_caught_exception("create_order_integrity_error", error)
        return render_error_page(
            500,
            "Order Error",
            "Could not place order.",
            action_url=urls["cart"],
            action_label="Return to Cart",
            shop=shop,
            customer_urls=urls,
        )
    except SQLAlchemyError as error:
        db.session.rollback()
        log_caught_exception("create_order_db_error", error)
        return render_error_page(
            500,
            "Order Error",
            "Could not place order.",
            action_url=urls["cart"],
            action_label="Return to Cart",
            shop=shop,
            customer_urls=urls,
        )

    if form_error_payload is not None:
        return (
            render_template(
                "checkout.html",
                cart_items=form_error_payload["cart_items"],
                total=form_error_payload["total"],
                shop=shop,
                is_shop_checkout=True,
                checkout_key=form_error_payload["checkout_key"],
                price_fingerprint=form_error_payload["price_fingerprint"],
                price_changed=False,
                price_changes=[],
                form_error=form_error_payload["form_error"],
                form_values={
                    "name": request.form.get("name", ""),
                    "phone": request.form.get("phone", ""),
                    "fulfillment_type": request.form.get("fulfillment_type", ""),
                    "delivery_address": request.form.get("delivery_address", ""),
                },
                customer_urls=urls,
            ),
            400,
        )

    if price_changed_payload is not None:
        return render_template(
            "checkout.html",
            cart_items=price_changed_payload["cart_items"],
            total=price_changed_payload["total"],
            shop=shop,
            is_shop_checkout=True,
            checkout_key=price_changed_payload["checkout_key"],
            price_fingerprint=price_changed_payload["price_fingerprint"],
            price_changed=True,
            price_changes=price_changed_payload["price_changes"],
            form_error=None,
            form_values={
                "name": request.form.get("name", ""),
                "phone": request.form.get("phone", ""),
                "fulfillment_type": request.form.get("fulfillment_type", ""),
                "delivery_address": request.form.get("delivery_address", ""),
            },
            customer_urls=urls,
        )

    return _render_order_confirmation(order, shop, use_host_routing, urls)


def get_order_tracking_url(order, shop, use_host_routing):
    if use_host_routing:
        return url_for("track_order", tracking_token=order.tracking_token)
    return url_for(
        "shop_track_order",
        subdomain=shop["subdomain"],
        tracking_token=order.tracking_token,
    )


def _render_order_confirmation(order, shop, use_host_routing, urls):
    response = make_response(
        render_template(
            "order_success.html",
            order=order,
            shop=shop,
            is_shop_order_success=True,
            customer_urls=urls,
            tracking_url=get_order_tracking_url(order, shop, use_host_routing),
        )
    )
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def render_order_tracking(shop, tracking_token, use_host_routing):
    urls = get_customer_urls(shop, use_host_routing)
    order = get_order_by_tracking_token(shop["shop_id"], tracking_token)
    if order is None:
        return render_error_page(
            404,
            "Order Not Found",
            "Order not found.",
            action_url=urls["menu"],
            action_label="Return to Menu",
            shop=shop,
            customer_urls=urls,
        )

    response = make_response(
        render_template(
            "order_tracking.html",
            order=order,
            shop=shop,
            customer_urls=urls,
        )
    )
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


def register_checkout_routes(app):
    """Register host-based, path-based checkout, and private tracking routes."""

    @app.route("/shop/<subdomain>/checkout")
    def shop_checkout(subdomain):
        shop = get_shop_by_subdomain(subdomain)
        if shop is None:
            return render_shop_not_found()
        return render_shop_checkout(shop, use_host_routing=False)

    @app.route("/shop/<subdomain>/place-order", methods=["POST"])
    @csrf_protect
    def place_shop_order(subdomain):
        shop = get_shop_by_subdomain(subdomain)
        if shop is None:
            return render_shop_not_found()
        return create_shop_order(shop, use_host_routing=False)

    @app.route("/shop/<subdomain>/track/<tracking_token>")
    def shop_track_order(subdomain, tracking_token):
        shop = get_shop_by_subdomain(subdomain)
        if shop is None:
            return render_shop_not_found()
        return render_order_tracking(shop, tracking_token, use_host_routing=False)

    @app.route("/track/<tracking_token>")
    def track_order(tracking_token):
        shop = get_host_shop()
        if shop is not None:
            return render_order_tracking(shop, tracking_token, use_host_routing=True)
        if current_app.config["BUDDY_BASE_DOMAIN"]:
            return render_shop_not_found()
        return render_shop_not_found()

    @app.route("/checkout")
    def checkout():
        shop = get_host_shop()
        if shop is not None:
            return render_shop_checkout(shop, use_host_routing=True)
        if current_app.config["BUDDY_BASE_DOMAIN"]:
            return render_shop_not_found()
        return redirect_to_session_shop("shop_checkout")

    @app.route("/place-order", methods=["POST"])
    @csrf_protect
    def place_order():
        shop = get_host_shop()
        if shop is not None:
            return create_shop_order(shop, use_host_routing=True)
        if current_app.config["BUDDY_BASE_DOMAIN"]:
            return render_shop_not_found()
        return redirect_to_session_shop("place_shop_order", code=307)
