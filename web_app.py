"""Buddy Flask application entrypoint and configuration."""

from datetime import timedelta
import os
import re
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv
from flask import Flask

from buddy import register_buddy_app
from buddy.auth import LOGIN_RATE_LIMIT, LOGIN_RATE_WINDOW_SECONDS
from buddy.cart import (
    BROWSER_ID_COOKIE_NAME,
    BROWSER_ID_MAX_AGE_SECONDS,
    CART_IDS_SESSION_KEY,
    CART_ID_SESSION_KEY,
    MAX_CART_QUANTITY_GRAMS,
    browser_identity_serializer,
    build_cart_items,
    calculate_cart_total,
    cart_belongs_to_shop,
    cart_fingerprint,
    get_authorized_cart_for_shop,
    get_browser_identity,
    get_cart_items,
    get_session_cart_id,
    has_invalid_cart_state_for_shop,
    invalidate_active_checkout_contexts,
    set_session_cart_id,
    signed_browser_identity,
)
from buddy.checkout import (
    CHECKOUT_KEY_MAX_LENGTH,
    CHECKOUT_STATUS_ACTIVE,
    CHECKOUT_STATUS_COMPLETED,
    CHECKOUT_STATUS_INVALIDATED,
    MAX_DELIVERY_ADDRESS_LENGTH,
    ORDER_IP_RATE_LIMIT,
    ORDER_PHONE_RATE_LIMIT,
    ORDER_RATE_LIMIT,
    ORDER_RATE_WINDOW_SECONDS,
    build_checkout_price_snapshot,
    checkout_price_fingerprint,
    create_persisted_shop_order,
    describe_price_changes,
    execute_shop_order_transaction,
    get_shop_checkout_items,
    is_checkout_context_integrity_error,
    is_checkout_key_integrity_error,
    parse_quoted_prices,
    price_shop_product_items,
    validate_order_customer_and_fulfillment,
)
from buddy.shared import (
    CUSTOMER_PATHS,
    MAX_CUSTOMER_NAME_LENGTH,
    STAFF_ROLES,
    csrf_protect,
    csrf_token_is_valid,
    format_local_datetime,
    format_quantity,
    get_app_timezone,
    get_client_ip,
    get_csrf_token,
    get_customer_urls,
    get_host_shop,
    get_local_day_utc_bounds,
    get_positive_form_integer,
    get_session_shop,
    get_shop_subdomain_from_host,
    is_customer_request_path,
    log_caught_exception,
    login_required,
    normalize_customer_phone,
    owner_required,
    rate_limiter,
    render_error_page,
    render_rate_limited,
    render_refresh_error_page,
    sanitize_log_text,
    to_local_datetime,
    validate_customer_name,
)
from buddy.staff import MAX_CANCELLATION_REASON_LENGTH, _find_duplicate_product_name, serialize_current_order
from buddy.statuses import (
    ALLOWED_STATUS_TRANSITIONS,
    COUNTABLE_SALES_STATUSES,
    FULFILLMENT_TYPES,
    ORDER_SOURCES,
    ORDER_STATUSES,
    TERMINAL_ORDER_STATUSES,
    format_fulfillment_type,
    format_order_source,
    format_order_status,
    get_allowed_status_transitions,
    get_status_action_label,
)
from database import (
    acquire_shop_checkout_lock,
    db,
    get_active_user_by_email,
    get_active_user_by_id,
    get_next_order_number,
    utc_now,
)


load_dotenv()


def _parse_non_negative_int_env(name, default=0):
    raw_value = os.getenv(name, str(default)).strip()
    if not raw_value:
        return default
    if not re.fullmatch(r"[0-9]+", raw_value):
        raise RuntimeError(f"{name} must be a non-negative integer.")
    return int(raw_value)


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

app.config["TRUSTED_PROXY_COUNT"] = _parse_non_negative_int_env(
    "BUDDY_TRUSTED_PROXY_COUNT", 0
)
app.config["BUDDY_TIMEZONE"] = (
    os.getenv("BUDDY_TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata"
)
app.config["UPLOAD_FOLDER"] = (
    os.getenv("BUDDY_UPLOAD_DIR", "").strip()
    or os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads")
)
try:
    ZoneInfo(app.config["BUDDY_TIMEZONE"])
except ZoneInfoNotFoundError as error:
    raise RuntimeError(
        "BUDDY_TIMEZONE must be a valid IANA time zone name."
    ) from error

if not app.config["SECRET_KEY"]:
    raise RuntimeError("SECRET_KEY environment variable is required.")

db.init_app(app)
app.extensions["buddy_entrypoint"] = sys.modules[__name__]
register_buddy_app(app)


if __name__ == "__main__":
    app.run(
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "5000")),
        debug=False,
    )
