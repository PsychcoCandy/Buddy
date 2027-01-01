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
from buddy.statuses import FULFILLMENT_TYPES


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

        unit_price = Decimal(product.price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        line_total = (
            unit_price * Decimal(quantity) / Decimal("1000")
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        cart_items.append({
            "product": product,
            "quantity": quantity,
            "unit_price": unit_price,
            "line_total": line_total,
        })

    return cart_items, None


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
    next_order_number_fn = resolve_dep("get_next_order_number", get_next_order_number)
    try:
        db.session.rollback()

        with db.session.begin():
            acquire_shop_checkout_lock(shop["shop_id"])

            active_shop = Shop.query.filter_by(
                id=shop["shop_id"], active=True
            ).first()
            if active_shop is None:
                return render_shop_not_found()

            cart = get_authorized_cart_for_shop(shop["shop_id"], lock=True)
            if cart is None:
                return render_shop_cart_unavailable(shop, use_host_routing)
            context = CheckoutContext.query.filter_by(
                checkout_key=checkout_key,
                shop_id=shop["shop_id"],
                cart_id=cart.cart_id,
            ).with_for_update().first()
            if context is None:
                return render_error_page(
                    400,
                    "Invalid Checkout",
                    "Invalid checkout. Please return to your cart and try again.",
                    action_url=urls["cart"],
                    action_label="Return to Cart",
                    shop=shop,
                    customer_urls=urls,
                )
            if context.status == CHECKOUT_STATUS_COMPLETED:
                order = context.order or get_order_by_checkout_key(
                    shop["shop_id"], checkout_key
                )
                if order is None:
                    return render_error_page(
                        500,
                        "Order Error",
                        "Could not place order.",
                        action_url=urls["cart"],
                        action_label="Return to Cart",
                        shop=shop,
                        customer_urls=urls,
                    )
            elif context.status != CHECKOUT_STATUS_ACTIVE:
                return render_shop_cart_changed(shop, use_host_routing)
            elif cart.revision != context.cart_revision or (
                cart_fingerprint(get_cart_items(cart)) != context.cart_fingerprint
            ):
                return render_shop_cart_changed(shop, use_host_routing)
            else:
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
                else:
                    validation_error = None
                    name = None
                    phone = None
                    fulfillment_type = None
                    delivery_address = None

                    if "name" not in request.form or "phone" not in request.form:
                        validation_error = "Invalid customer details."
                    else:
                        name = validate_customer_name(request.form["name"])
                        if name is None:
                            validation_error = "Invalid name."
                        else:
                            phone = normalize_customer_phone(request.form["phone"])
                            if phone is None:
                                validation_error = "Invalid phone number."

                    if validation_error is None:
                        fulfillment_type = request.form.get("fulfillment_type", "").strip().lower()
                        if fulfillment_type not in FULFILLMENT_TYPES:
                            validation_error = "Please choose delivery or pickup."
                        elif fulfillment_type == "delivery":
                            delivery_address = request.form.get("delivery_address", "").strip()
                            if not delivery_address:
                                validation_error = "Delivery address is required."
                            elif len(delivery_address) > MAX_DELIVERY_ADDRESS_LENGTH:
                                validation_error = "Delivery address must be at most 500 characters."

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
                    else:
                        now = resolve_dep("utc_now", utc_now)()
                        customer = get_or_create_customer(
                            shop["shop_id"], name, phone, now
                        )

                        order = DbOrder(
                            order_number=next_order_number_fn(shop["shop_id"]),
                            checkout_key=checkout_key,
                            tracking_token=secrets.token_urlsafe(32),
                            shop_id=shop["shop_id"],
                            customer_id=customer.id,
                            customer_name=name,
                            fulfillment_type=fulfillment_type,
                            delivery_address=delivery_address,
                            status="New",
                            total=Decimal("0.00"),
                            created_at=now,
                            updated_at=now,
                        )
                        db.session.add(order)
                        db.session.flush()

                        total = Decimal("0.00")

                        for item in cart_items:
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
