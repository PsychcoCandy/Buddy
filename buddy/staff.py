"""Authenticated staff dashboard, order management, and owner product views."""

from datetime import date
from decimal import Decimal
import re
import secrets
from urllib.parse import urlsplit

from flask import (
    current_app,
    flash,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from database import (
    ORDERS_PER_PAGE,
    Product,
    db,
    get_all_products_for_shop,
    get_current_orders_page_for_shop,
    get_customer_orders_page,
    get_new_order_numbers_for_shop,
    get_order_by_checkout_key,
    get_order_by_number,
    get_orders_page_for_shop,
    get_product_by_id_for_shop_any_status,
    get_products_by_shop,
    get_today_average_order_value_for_shop,
    get_today_items_sold_for_shop,
    get_today_order_count_for_shop,
    get_today_product_sales_for_shop,
    get_today_sales_for_shop,
    utc_now,
)
from provisioning import ProvisioningError, validate_product_details
from buddy.cart import MAX_CART_QUANTITY_GRAMS
from buddy.checkout import (
    CHECKOUT_KEY_MAX_LENGTH,
    create_persisted_shop_order,
    execute_shop_order_transaction,
    is_checkout_key_integrity_error,
    price_shop_product_items,
    validate_order_customer_and_fulfillment,
)
from buddy.media import (
    PhotoValidationError,
    delete_product_photo,
    save_product_photo_bytes,
    validate_and_prepare_product_photo,
)
from buddy.shared import (
    csrf_protect,
    format_local_datetime,
    format_quantity,
    get_local_day_utc_bounds,
    get_positive_form_integer,
    log_caught_exception,
    login_required,
    owner_required,
    render_error_page,
    resolve_dep,
    safe_next_url,
)
from buddy.statuses import (
    ALLOWED_STATUS_TRANSITIONS,
    TERMINAL_ORDER_STATUSES,
    format_fulfillment_type,
    format_order_status,
    get_allowed_status_transitions,
    get_status_action_label,
)


MAX_CANCELLATION_REASON_LENGTH = 500
PHONE_ORDER_KEYS_SESSION_KEY = "phone_order_keys"
MAX_SESSION_PHONE_KEYS = 20


def _issue_phone_checkout_key():
    key = secrets.token_urlsafe(32)
    keys = session.get(PHONE_ORDER_KEYS_SESSION_KEY)
    if not isinstance(keys, list):
        keys = []
    keys = [k for k in keys if isinstance(k, str)][-(MAX_SESSION_PHONE_KEYS - 1):] + [key]
    session[PHONE_ORDER_KEYS_SESSION_KEY] = keys
    return key


def _is_issued_phone_checkout_key(checkout_key):
    if (
        not isinstance(checkout_key, str)
        or not 0 < len(checkout_key) <= CHECKOUT_KEY_MAX_LENGTH
    ):
        return False
    keys = session.get(PHONE_ORDER_KEYS_SESSION_KEY)
    return isinstance(keys, list) and any(
        isinstance(k, str) and secrets.compare_digest(k, checkout_key)
        for k in keys
    )


def _phone_order_products(shop_id):
    return get_products_by_shop(shop_id)


def _parse_phone_order_quantities(form):
    item_quantities = []
    raw_quantities = {}
    error_message = None

    for key in form:
        if not key.startswith("qty_"):
            continue
        raw_pid = key[4:]
        if not re.fullmatch(r"[1-9][0-9]*", raw_pid) or len(raw_pid) > 10:
            return None, {}, "Invalid product selection."
        values = form.getlist(key)
        if len(values) != 1:
            return None, {}, "Invalid product quantity submission."
        pid = int(raw_pid)
        raw_qty = values[0].strip()
        raw_quantities[pid] = raw_qty
        if raw_qty in {"", "0"}:
            continue
        if (
            not re.fullmatch(r"[1-9][0-9]*", raw_qty)
            or len(raw_qty) > len(str(MAX_CART_QUANTITY_GRAMS))
            or int(raw_qty) > MAX_CART_QUANTITY_GRAMS
        ):
            error_message = error_message or (
                f"Quantities must be whole grams between 1 and {MAX_CART_QUANTITY_GRAMS}."
            )
            continue
        item_quantities.append((pid, int(raw_qty)))

    if error_message is not None:
        return None, raw_quantities, error_message
    if not item_quantities:
        return (
            None,
            raw_quantities,
            "Please enter a quantity in grams for at least one in-stock product.",
        )
    return item_quantities, raw_quantities, None


def _parse_page_arg(raw_page):
    if isinstance(raw_page, str) and raw_page.isdigit():
        parsed = int(raw_page)
        if 1 <= parsed <= 1_000_000:
            return parsed
    return 1


def _safe_status_update_redirect_target():
    """Return a same-origin staff page after a status-update POST."""
    fallback = url_for("current_orders_page")
    referrer = request.referrer

    if not referrer:
        return fallback

    if referrer.startswith("/"):
        return safe_next_url(referrer) or fallback

    parsed_referrer = urlsplit(referrer)
    if (
        parsed_referrer.scheme not in {"http", "https"}
        or parsed_referrer.netloc.lower() != request.host.lower()
    ):
        return fallback

    local_path = parsed_referrer.path or "/"
    if parsed_referrer.query:
        local_path = f"{local_path}?{parsed_referrer.query}"

    return safe_next_url(local_path) or fallback


def serialize_current_order(order):
    return {
        "order_number": order.order_number,
        "status": order.status,
        "status_label": format_order_status(order),
        "source": order.source,
        "customer_name": order.customer_name,
        "created_at_display": format_local_datetime(order.created_at),
        "fulfillment_type": order.fulfillment_type,
        "fulfillment_label": format_fulfillment_type(order),
        "delivery_address": order.delivery_address,
        "items": [
            {
                "product_name": item.product_name,
                "quantity_grams": item.quantity_grams,
            }
            for item in order.items
        ],
        "total": f"{Decimal(order.total):.2f}",
        "actions": [
            {
                "status": next_status,
                "label": get_status_action_label(order, next_status, compact=True),
            }
            for next_status in get_allowed_status_transitions(order)
        ],
    }


def _find_duplicate_product_name(shop_id, name, exclude_product_id=None):
    query = Product.query.filter(
        Product.shop_id == shop_id,
        func.lower(Product.name) == name.lower(),
    )
    if exclude_product_id is not None:
        query = query.filter(Product.id != exclude_product_id)
    return query.first() is not None


def register_staff_routes(app):
    """Register authenticated staff and owner management routes."""

    @app.route("/dashboard")
    @login_required
    def dashboard():
        status_filter = request.args.get("status")
        page = _parse_page_arg(request.args.get("page"))
        shop_id = g.current_user.shop_id

        bounds_fn = resolve_dep("get_local_day_utc_bounds", get_local_day_utc_bounds)
        start, end = bounds_fn()

        order_count = get_today_order_count_for_shop(shop_id, start, end)
        total_sales = get_today_sales_for_shop(shop_id, start, end)
        chicken_grams, mutton_grams = get_today_items_sold_for_shop(shop_id, start, end)
        average_order_value = get_today_average_order_value_for_shop(shop_id, start, end)
        product_sales = get_today_product_sales_for_shop(shop_id, start, end)

        sorted_product_sales = sorted(
            product_sales.items(), key=lambda item: item[1], reverse=True
        )

        today_orders, total_orders, total_pages = get_orders_page_for_shop(
            shop_id,
            status_filter=status_filter,
            start=start,
            end=end,
            page=page,
            per_page=ORDERS_PER_PAGE,
        )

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
            page=page,
            total_pages=total_pages,
            total_orders=total_orders,
            per_page=ORDERS_PER_PAGE,
            allowed_transitions=ALLOWED_STATUS_TRANSITIONS,
        )

    @app.route("/order/<int:order_number>")
    @login_required
    def order_details(order_number):
        order = get_order_by_number(order_number, g.current_user.shop_id)

        if order is None:
            return render_error_page(
                404,
                "Order Not Found",
                "Order not found.",
                action_url=url_for("orders_page"),
                action_label="Back to Order History",
            )

        return render_template("order_details.html", order=order)

    @app.route("/search-order")
    @login_required
    def search_order():
        return render_template("order_search.html")

    @app.route("/search-order", methods=["POST"])
    @login_required
    @csrf_protect
    def search_order_submit():
        raw_order_number = request.form.get("order_number", "")
        try:
            order_number = int(raw_order_number)
        except (TypeError, ValueError):
            return (
                render_template(
                    "order_search.html",
                    order_number_error="Invalid order number.",
                    order_number_value=raw_order_number,
                ),
                400,
            )

        order = get_order_by_number(order_number, g.current_user.shop_id)

        if order is None:
            return (
                render_template(
                    "order_search.html",
                    order_number_error="Order not found.",
                    order_number_value=raw_order_number,
                ),
                404,
            )

        return render_template("order_details.html", order=order)

    @app.route("/search-customer", methods=["GET"])
    @login_required
    def search_customer_page():
        raw_name = request.args.get("name", "")
        name = raw_name.strip()
        if not name:
            return render_template("order_search.html")
        page = _parse_page_arg(request.args.get("page"))
        matching_orders, total_orders, total_pages = get_customer_orders_page(
            g.current_user.shop_id, name, page=page, per_page=ORDERS_PER_PAGE
        )
        return render_template(
            "customer_orders.html",
            name=name,
            orders=matching_orders,
            page=page,
            total_pages=total_pages,
            total_orders=total_orders,
            per_page=ORDERS_PER_PAGE,
        )

    @app.route("/search-customer", methods=["POST"])
    @login_required
    @csrf_protect
    def search_customer():
        raw_name = request.form.get("name", "")
        name = raw_name.strip()

        if not name:
            return (
                render_template(
                    "order_search.html",
                    customer_name_error="Customer name is required.",
                    customer_name_value=raw_name,
                ),
                400,
            )

        matching_orders, total_orders, total_pages = get_customer_orders_page(
            g.current_user.shop_id, name, page=1, per_page=ORDERS_PER_PAGE
        )

        return render_template(
            "customer_orders.html",
            name=name,
            orders=matching_orders,
            page=1,
            total_pages=total_pages,
            total_orders=total_orders,
            per_page=ORDERS_PER_PAGE,
        )

    @app.route("/update-status", methods=["POST"])
    @login_required
    @csrf_protect
    def update_status():
        redirect_target = _safe_status_update_redirect_target()
        order_number, order_number_error = get_positive_form_integer(
            "order_number", 2_147_483_647, "Invalid order number."
        )
        new_status = request.form.get("status")

        if order_number_error:
            flash(order_number_error)
            return redirect(redirect_target)

        if new_status not in ALLOWED_STATUS_TRANSITIONS:
            flash("Invalid status change.")
            return redirect(redirect_target)

        shop_id = g.current_user.shop_id
        order = get_order_by_number(order_number, shop_id)

        if order is None:
            flash("Order not found.")
            return redirect(redirect_target)

        if new_status not in get_allowed_status_transitions(order):
            flash("Invalid status change.")
            return redirect(redirect_target)

        now = resolve_dep("utc_now", utc_now)()
        if new_status == "Cancelled":
            reason = (request.form.get("cancellation_reason") or "").strip()
            if not reason or len(reason) > MAX_CANCELLATION_REASON_LENGTH:
                return render_error_page(
                    400,
                    "Cancellation Reason Required",
                    "Please provide a cancellation reason (1 to 500 characters) before cancelling an order.",
                    action_url=redirect_target,
                    action_label="Back",
                )
            order.cancellation_reason = reason
            order.cancelled_at = now

        order.status = new_status
        order.updated_at = now

        try:
            db.session.commit()
            flash("Order status updated successfully.")
        except Exception as error:
            db.session.rollback()
            log_caught_exception("update_status_db_error", error)
            return render_error_page(
                500,
                "Order Update Error",
                "Could not update order status. Please try again.",
                action_url=redirect_target,
                action_label="Back",
            )

        return redirect(redirect_target)

    @app.route("/orders")
    @login_required
    def orders_page():
        status_filter = request.args.get("status")
        if (
            status_filter in ALLOWED_STATUS_TRANSITIONS
            and status_filter not in TERMINAL_ORDER_STATUSES
        ):
            return redirect(url_for("current_orders_page"))
        date_filter = request.args.get("date")
        page = _parse_page_arg(request.args.get("page"))

        day_start = None
        day_end = None
        invalid_date = False
        if date_filter:
            try:
                target_date = date.fromisoformat(date_filter)
            except ValueError:
                invalid_date = True
            else:
                bounds_fn = resolve_dep("get_local_day_utc_bounds", get_local_day_utc_bounds)
                day_start, day_end = bounds_fn(local_date=target_date)

        if invalid_date:
            orders, total_orders, total_pages = [], 0, 1
        else:
            orders, total_orders, total_pages = get_orders_page_for_shop(
                g.current_user.shop_id,
                status_filter=status_filter,
                start=day_start,
                end=day_end,
                page=page,
                per_page=ORDERS_PER_PAGE,
            )

        return render_template(
            "orders.html",
            orders=orders,
            status_filter=status_filter,
            date_filter=date_filter,
            page=page,
            total_pages=total_pages,
            total_orders=total_orders,
            per_page=ORDERS_PER_PAGE,
        )

    @app.route("/current-orders")
    @login_required
    def current_orders_page():
        shop_id = g.current_user.shop_id
        page = _parse_page_arg(request.args.get("page"))
        current_orders, total_orders, total_pages = get_current_orders_page_for_shop(
            shop_id, page=page, per_page=ORDERS_PER_PAGE
        )

        return render_template(
            "current_orders.html",
            orders=current_orders,
            page=page,
            total_pages=total_pages,
            total_orders=total_orders,
            per_page=ORDERS_PER_PAGE,
            allowed_transitions=ALLOWED_STATUS_TRANSITIONS,
        )

    @app.route("/current-orders/data")
    def current_orders_data():
        if g.current_user is None:
            response = make_response(jsonify({"error": "Authentication required."}), 401)
            response.headers["Cache-Control"] = "no-store, private"
            return response

        page = _parse_page_arg(request.args.get("page"))
        current_orders, total_orders, total_pages = get_current_orders_page_for_shop(
            g.current_user.shop_id, page=page, per_page=ORDERS_PER_PAGE
        )
        response = make_response(
            jsonify(
                {
                    "orders": [serialize_current_order(order) for order in current_orders],
                    "page": page,
                    "total_pages": total_pages,
                    "total_orders": total_orders,
                }
            )
        )
        response.headers["Cache-Control"] = "no-store, private"
        return response

    @app.route("/current-orders/new-ids")
    def current_orders_new_ids():
        if g.current_user is None:
            response = make_response(jsonify({"error": "Authentication required."}), 401)
            response.headers["Cache-Control"] = "no-store, private"
            return response

        order_numbers = get_new_order_numbers_for_shop(g.current_user.shop_id)
        response = make_response(jsonify({"order_ids": order_numbers}))
        response.headers["Cache-Control"] = "no-store, private"
        return response

    @app.route("/phone-order", methods=["GET"])
    @login_required
    def new_phone_order_page():
        products = _phone_order_products(g.current_user.shop_id)
        return render_template(
            "phone_order.html",
            products=products,
            checkout_key=_issue_phone_checkout_key(),
            form_values={},
            quantities={},
            form_error=None,
            request_id=None,
        )

    @app.route("/phone-order", methods=["POST"])
    @login_required
    @csrf_protect
    def create_phone_order_submit():
        shop_id = g.current_user.shop_id
        checkout_key = request.form.get("checkout_key", "")
        if not _is_issued_phone_checkout_key(checkout_key):
            return render_error_page(
                400,
                "Invalid Phone Order",
                "This phone order form is invalid or expired. Please start a new phone order.",
                action_url=url_for("new_phone_order_page"),
                action_label="New Phone Order",
            )

        products = _phone_order_products(shop_id)
        form_values = {
            "name": request.form.get("name", ""),
            "phone": request.form.get("phone", ""),
            "fulfillment_type": request.form.get("fulfillment_type", ""),
            "delivery_address": request.form.get("delivery_address", ""),
        }

        item_quantities, raw_quantities, qty_error = _parse_phone_order_quantities(
            request.form
        )
        customer_details, customer_error = validate_order_customer_and_fulfillment(
            request.form
        )

        # If this checkout_key already succeeded, return the created order rather
        # than failing or creating a duplicate on a double tap.
        existing_order = get_order_by_checkout_key(shop_id, checkout_key)
        if existing_order is not None:
            if existing_order.source != "phone":
                return render_error_page(
                    400,
                    "Invalid Phone Order",
                    "This phone order key is invalid.",
                    action_url=url_for("new_phone_order_page"),
                    action_label="New Phone Order",
                )
            flash(f"Phone order #{existing_order.order_number} created.")
            return redirect(url_for("order_details", order_number=existing_order.order_number))

        validation_error = customer_error or qty_error
        if validation_error is not None:
            return (
                render_template(
                    "phone_order.html",
                    products=products,
                    checkout_key=checkout_key,
                    form_values=form_values,
                    quantities=raw_quantities,
                    form_error=validation_error,
                    request_id=None,
                ),
                400,
            )

        order = None
        created_new = False
        invalid_existing_source = False
        item_validation_error = None

        def _run_phone_order():
            nonlocal order, created_new, invalid_existing_source, item_validation_error

            existing = get_order_by_checkout_key(shop_id, checkout_key)
            if existing is not None:
                if existing.source != "phone":
                    invalid_existing_source = True
                    return
                order = existing
                created_new = False
                return

            priced_items, item_error = price_shop_product_items(
                shop_id,
                item_quantities,
                invalid_error=f"Quantities must be whole grams between 1 and {MAX_CART_QUANTITY_GRAMS}.",
                unavailable_error="One or more selected products are unavailable for this shop.",
            )
            if item_error is not None:
                item_validation_error = item_error
                return

            order = create_persisted_shop_order(
                shop_id,
                checkout_key=checkout_key,
                customer_details=customer_details,
                priced_items=priced_items,
                status="Confirmed",
                source="phone",
            )
            created_new = True

        try:
            execute_shop_order_transaction(shop_id, _run_phone_order)
        except IntegrityError as error:
            db.session.rollback()
            if is_checkout_key_integrity_error(error):
                recovered = get_order_by_checkout_key(shop_id, checkout_key)
                if recovered is not None and recovered.source == "phone":
                    flash(f"Phone order #{recovered.order_number} created.")
                    return redirect(url_for("order_details", order_number=recovered.order_number))
            log_caught_exception("create_phone_order_integrity_error", error)
            return (
                render_template(
                    "phone_order.html",
                    products=products,
                    checkout_key=checkout_key,
                    form_values=form_values,
                    quantities=raw_quantities,
                    form_error="Could not place phone order. Please try again.",
                    request_id=getattr(g, "request_id", None),
                ),
                500,
            )
        except SQLAlchemyError as error:
            db.session.rollback()
            log_caught_exception("create_phone_order_db_error", error)
            return (
                render_template(
                    "phone_order.html",
                    products=products,
                    checkout_key=checkout_key,
                    form_values=form_values,
                    quantities=raw_quantities,
                    form_error="Could not place phone order. Please try again.",
                    request_id=getattr(g, "request_id", None),
                ),
                500,
            )

        if invalid_existing_source:
            return render_error_page(
                400,
                "Invalid Phone Order",
                "This phone order key is invalid.",
                action_url=url_for("new_phone_order_page"),
                action_label="New Phone Order",
            )

        if item_validation_error is not None:
            return (
                render_template(
                    "phone_order.html",
                    products=products,
                    checkout_key=checkout_key,
                    form_values=form_values,
                    quantities=raw_quantities,
                    form_error=item_validation_error,
                    request_id=None,
                ),
                400,
            )

        flash(f"Phone order #{order.order_number} created.")
        return redirect(url_for("order_details", order_number=order.order_number))

    @app.route("/products")
    @owner_required
    def products_page():
        products = get_all_products_for_shop(g.current_user.shop_id)
        return render_template("products.html", products=products)

    @app.route("/products/new", methods=["GET"])
    @owner_required
    def new_product_page():
        return render_template(
            "product_form.html",
            mode="create",
            product=None,
            form_values={"name": "", "category": "Chicken", "price": "", "active": True},
            error=None,
        )

    @app.route("/products/new", methods=["POST"])
    @owner_required
    @csrf_protect
    def create_product():
        shop_id = g.current_user.shop_id
        raw_name = request.form.get("name", "")
        raw_category = request.form.get("category", "")
        raw_price = request.form.get("price", "")
        is_active = request.form.get("active", "1") in {"1", "true", "on", "yes"}
        form_values = {
            "name": raw_name,
            "category": raw_category,
            "price": raw_price,
            "active": is_active,
        }

        try:
            details = validate_product_details(raw_name, raw_category, raw_price)
            photo_bytes, server_photo_name = validate_and_prepare_product_photo(
                request.files.get("photo")
            )
        except (ProvisioningError, PhotoValidationError) as error:
            return render_template(
                "product_form.html",
                mode="create",
                product=None,
                form_values=form_values,
                error=str(error),
            ), 400

        upload_root = current_app.config["UPLOAD_FOLDER"]
        dup_check = resolve_dep("_find_duplicate_product_name", _find_duplicate_product_name)
        db.session.rollback()
        saved_new_file = False
        try:
            with db.session.begin():
                if dup_check(shop_id, details.name):
                    return render_template(
                        "product_form.html",
                        mode="create",
                        product=None,
                        form_values=form_values,
                        error="A product with that name already exists.",
                    ), 400
                if photo_bytes is not None:
                    save_product_photo_bytes(upload_root, server_photo_name, photo_bytes)
                    saved_new_file = True
                db.session.add(
                    Product(
                        shop_id=shop_id,
                        name=details.name,
                        category=details.category,
                        price=details.price,
                        active=is_active,
                        image=server_photo_name,
                        created_at=resolve_dep("utc_now", utc_now)(),
                    )
                )
        except SQLAlchemyError as error:
            db.session.rollback()
            if saved_new_file:
                delete_product_photo(upload_root, server_photo_name)
            log_caught_exception("create_product_db_error", error)
            return render_template(
                "product_form.html",
                mode="create",
                product=None,
                form_values=form_values,
                error="Could not save product.",
                request_id=getattr(g, "request_id", None),
            ), 500

        flash("Product added successfully.")
        return redirect(url_for("products_page"))

    @app.route("/products/<int:product_id>/edit", methods=["GET"])
    @owner_required
    def edit_product_page(product_id):
        product = get_product_by_id_for_shop_any_status(
            product_id, g.current_user.shop_id
        )
        if product is None:
            return render_error_page(
                404,
                "Product Not Found",
                "Product not found.",
                action_url=url_for("products_page"),
                action_label="Back to Products",
            )

        return render_template(
            "product_form.html",
            mode="edit",
            product=product,
            form_values={
                "name": product.name,
                "category": product.category,
                "price": f"{Decimal(product.price):.2f}",
                "active": product.active,
            },
            error=None,
        )

    @app.route("/products/<int:product_id>/edit", methods=["POST"])
    @owner_required
    @csrf_protect
    def update_product(product_id):
        shop_id = g.current_user.shop_id
        product = get_product_by_id_for_shop_any_status(product_id, shop_id)
        if product is None:
            return render_error_page(
                404,
                "Product Not Found",
                "Product not found.",
                action_url=url_for("products_page"),
                action_label="Back to Products",
            )

        raw_name = request.form.get("name", "")
        raw_price = request.form.get("price", "")
        is_active = request.form.get("active") in {"1", "true", "on", "yes"}
        remove_photo = request.form.get("remove_photo") in {"1", "true", "on", "yes"}
        form_values = {
            "name": raw_name,
            "category": product.category,
            "price": raw_price,
            "active": is_active,
        }

        try:
            details = validate_product_details(raw_name, product.category, raw_price)
            photo_bytes, server_photo_name = validate_and_prepare_product_photo(
                request.files.get("photo")
            )
        except (ProvisioningError, PhotoValidationError) as error:
            return render_template(
                "product_form.html",
                mode="edit",
                product=product,
                form_values=form_values,
                error=str(error),
            ), 400

        upload_root = current_app.config["UPLOAD_FOLDER"]
        dup_check = resolve_dep("_find_duplicate_product_name", _find_duplicate_product_name)
        db.session.rollback()
        saved_new_file = False
        old_image_to_delete = None
        try:
            with db.session.begin():
                locked_product = get_product_by_id_for_shop_any_status(
                    product_id, shop_id
                )
                if locked_product is None:
                    return render_error_page(
                        404,
                        "Product Not Found",
                        "Product not found.",
                        action_url=url_for("products_page"),
                        action_label="Back to Products",
                    )
                if dup_check(shop_id, details.name, exclude_product_id=product_id):
                    return render_template(
                        "product_form.html",
                        mode="edit",
                        product=locked_product,
                        form_values=form_values,
                        error="A product with that name already exists.",
                    ), 400
                if photo_bytes is not None:
                    save_product_photo_bytes(upload_root, server_photo_name, photo_bytes)
                    saved_new_file = True
                    old_image_to_delete = locked_product.image
                    locked_product.image = server_photo_name
                elif remove_photo and locked_product.image:
                    old_image_to_delete = locked_product.image
                    locked_product.image = None
                locked_product.name = details.name
                locked_product.price = details.price
                locked_product.active = is_active
        except SQLAlchemyError as error:
            db.session.rollback()
            if saved_new_file:
                delete_product_photo(upload_root, server_photo_name)
            log_caught_exception("update_product_db_error", error)
            return render_template(
                "product_form.html",
                mode="edit",
                product=product,
                form_values=form_values,
                error="Could not update product.",
                request_id=getattr(g, "request_id", None),
            ), 500

        if old_image_to_delete:
            delete_product_photo(upload_root, old_image_to_delete)

        flash("Product updated successfully.")
        return redirect(url_for("products_page"))

    @app.route("/products/<int:product_id>/stock", methods=["POST"])
    @owner_required
    @csrf_protect
    def toggle_product_stock(product_id):
        stock_action = request.form.get("stock_action", "").strip().lower()
        if stock_action not in {"in_stock", "out_of_stock"}:
            return render_error_page(
                400,
                "Invalid Request",
                "Invalid stock status.",
                action_url=url_for("products_page"),
                action_label="Back to Products",
            )

        shop_id = g.current_user.shop_id
        db.session.rollback()
        try:
            with db.session.begin():
                product = get_product_by_id_for_shop_any_status(product_id, shop_id)
                if product is None:
                    return render_error_page(
                        404,
                        "Product Not Found",
                        "Product not found.",
                        action_url=url_for("products_page"),
                        action_label="Back to Products",
                    )
                product.active = stock_action == "in_stock"
        except SQLAlchemyError as error:
            db.session.rollback()
            log_caught_exception("toggle_product_stock_db_error", error)
            return render_error_page(
                500,
                "Product Error",
                "Could not update stock status.",
                action_url=url_for("products_page"),
                action_label="Back to Products",
            )

        flash("Product stock status updated.")
        return redirect(url_for("products_page"))
