"""Shared configuration, security, validation, logging, and view helpers."""

from collections import deque
from datetime import datetime, time as time_cls, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from functools import wraps
import ipaddress
import logging
import math
import re
import secrets
import sys
import threading
import time
import traceback
import unicodedata
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from flask import (
    current_app,
    g,
    has_app_context,
    has_request_context,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.exceptions import HTTPException

from database import db, get_active_user_by_id, get_shop_by_subdomain
from buddy.media import is_valid_server_photo_filename
from buddy.statuses import (
    ORDER_STATUSES,
    format_fulfillment_type,
    format_order_source,
    format_order_status,
    get_allowed_status_transitions,
    get_status_action_label,
)


STAFF_ROLES = {"owner", "staff"}
MAX_CUSTOMER_NAME_LENGTH = 100
ALLOWED_CUSTOMER_NAME_PUNCTUATION = {" ", ".", "'", "’", "-"}

CUSTOMER_PATHS = {
    "/",
    "/menu",
    "/cart",
    "/checkout",
    "/place-order",
    "/add-to-cart",
    "/update-cart",
    "/remove-from-cart",
    "/cart-bootstrap",
}


_fallback_app = None


def set_fallback_app(app):
    global _fallback_app
    _fallback_app = app


def active_app():
    return current_app._get_current_object() if has_app_context() else _fallback_app


def resolve_dep(name, default):
    """Resolve optional test monkeypatches registered on web_app."""
    entrypoint = current_app.extensions.get("buddy_entrypoint")
    if entrypoint is not None and hasattr(entrypoint, name):
        return getattr(entrypoint, name)
    return default


def _sensitive_request_literals():
    if not has_request_context():
        return []
    values = []
    try:
        for field in (
            "password",
            "new_password",
            "confirm_password",
            "phone",
            "delivery_address",
            "address",
        ):
            raw = request.form.get(field)
            if isinstance(raw, str):
                stripped = raw.strip()
                if len(stripped) >= 4:
                    values.append(stripped)
                if field == "phone":
                    digits = re.sub(r"\D+", "", stripped)
                    if len(digits) >= 7:
                        values.append(digits)
                        if len(digits) > 10:
                            values.append(digits[-10:])
    except Exception:
        pass
    return sorted(set(values), key=len, reverse=True)


def sanitize_log_text(text):
    """Scrub passwords, phone numbers, addresses, and SQL bound params."""
    if not text:
        return ""
    cleaned = str(text)
    cleaned = re.sub(
        r"request_id=([0-9a-f]{16})",
        r"request_id=__REQID_\1__",
        cleaned,
    )
    for literal in _sensitive_request_literals():
        cleaned = cleaned.replace(literal, "[REDACTED]")
    cleaned = re.sub(
        r"(?i)(postgres(?:ql)?(?:\+\w+)?://[^:\s/@]+:)([^@\s]+)(@)",
        r"\1[REDACTED]\3",
        cleaned,
    )
    cleaned = re.sub(
        r"\[parameters:[^\n]*(?:\n(?!\s*(?:\[|Background on))[^\n]*)*",
        "[parameters: [REDACTED]]",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"(?im)^(DETAIL|CONTEXT):\s*.*$",
        r"\1: [REDACTED]",
        cleaned,
    )
    cleaned = re.sub(
        r"(?i)\b(password|password_hash|passwd|secret|secret_key|csrf_token|phone|delivery_address|address)\b(\s*[:=]\s*)(?:'[^']*'|\"[^\"]*\"|[^\s,;)\]\}]+)",
        r"\1\2[REDACTED]",
        cleaned,
    )
    cleaned = re.sub(
        r"(?<![A-Za-z0-9_])(?:\+?91[\s\-.]?|0)?[6-9]\d{4}[\s\-.]?\d{5}(?![A-Za-z0-9_])",
        "[REDACTED_PHONE]",
        cleaned,
    )
    cleaned = re.sub(
        r"(?<![A-Za-z0-9_])\d{10,15}(?![A-Za-z0-9_])",
        "[REDACTED_NUMBER]",
        cleaned,
    )
    cleaned = re.sub(
        r"request_id=__REQID_([0-9a-f]{16})__",
        r"request_id=\1",
        cleaned,
    )
    return cleaned


class SensitiveDataFilter(logging.Filter):
    """Ensure no logger message or traceback on app.logger leaks PII."""

    def filter(self, record):
        record.msg = sanitize_log_text(record.getMessage())
        record.args = ()
        if record.exc_text:
            record.exc_text = sanitize_log_text(record.exc_text)
        if record.exc_info:
            tb_text = "".join(traceback.format_exception(*record.exc_info))
            record.exc_text = sanitize_log_text(tb_text).rstrip()
            record.exc_info = None
        return True


def configure_app_logging(app):
    set_fallback_app(app)
    app.logger.setLevel(logging.INFO)
    if not any(isinstance(f, SensitiveDataFilter) for f in app.logger.filters):
        app.logger.addFilter(SensitiveDataFilter())


def log_caught_exception(context, exc=None):
    """Log a caught DB error or unexpected exception with scrubbed traceback."""
    request_id = getattr(g, "request_id", None) if has_request_context() else None
    method = request.method if has_request_context() else "-"
    path = request.path if has_request_context() else "-"
    if exc is None:
        exc_type, exc_value, exc_tb = sys.exc_info()
    else:
        exc_type, exc_value, exc_tb = type(exc), exc, exc.__traceback__
    tb_text = ""
    if exc_type is not None:
        tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    safe_tb = sanitize_log_text(tb_text).rstrip()
    current_app.logger.error(
        "Exception during %s [request_id=%s] %s %s\n%s",
        context,
        request_id or "none",
        method,
        path,
        safe_tb or "(no traceback)",
    )


def get_app_timezone():
    tz_name = active_app().config.get("BUDDY_TIMEZONE") or "Asia/Kolkata"
    return ZoneInfo(tz_name)


def get_local_day_utc_bounds(local_date=None, reference_utc=None):
    """Return naive UTC [start, end) bounds for one local calendar day."""
    tz = get_app_timezone()
    if local_date is None:
        if reference_utc is None:
            reference_utc = datetime.now(timezone.utc)
        elif reference_utc.tzinfo is None:
            reference_utc = reference_utc.replace(tzinfo=timezone.utc)
        local_date = reference_utc.astimezone(tz).date()

    local_start = datetime.combine(local_date, time_cls.min, tzinfo=tz)
    local_end = datetime.combine(
        local_date + timedelta(days=1), time_cls.min, tzinfo=tz
    )
    start_utc = local_start.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = local_end.astimezone(timezone.utc).replace(tzinfo=None)
    return start_utc, end_utc


def to_local_datetime(dt):
    if dt is None:
        return None
    aware_utc = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    return aware_utc.astimezone(get_app_timezone())


def format_local_datetime(dt, fmt="%d %b %Y, %I:%M %p %Z"):
    local_dt = to_local_datetime(dt)
    if local_dt is None:
        return ""
    return local_dt.strftime(fmt)


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._hits = {}
        self._last_sweep = 0.0

    def clear(self):
        with self._lock:
            self._hits.clear()
            self._last_sweep = 0.0

    def _prune_stale_entries(self, now, max_window=600):
        if now - self._last_sweep < 60 and len(self._hits) < 10_000:
            return
        cutoff = now - max_window
        stale_keys = [
            key for key, timestamps in self._hits.items()
            if not timestamps or timestamps[-1] <= cutoff
        ]
        for key in stale_keys:
            del self._hits[key]
        self._last_sweep = now

    def check_and_record(self, buckets):
        """Verify all buckets are under limit, then record one hit in each."""
        with self._lock:
            now = self._clock()
            self._prune_stale_entries(now)

            retry_after = 0
            for key, limit, window_seconds in buckets:
                timestamps = self._hits.get(key)
                if timestamps is None:
                    continue
                cutoff = now - window_seconds
                while timestamps and timestamps[0] <= cutoff:
                    timestamps.popleft()
                if not timestamps:
                    del self._hits[key]
                    continue
                if len(timestamps) >= limit:
                    wait_seconds = math.ceil(window_seconds - (now - timestamps[0]))
                    retry_after = max(retry_after, max(1, wait_seconds))

            if retry_after > 0:
                return False, retry_after

            for key, _limit, _window_seconds in buckets:
                timestamps = self._hits.get(key)
                if timestamps is None:
                    timestamps = deque()
                    self._hits[key] = timestamps
                timestamps.append(now)

            return True, 0


rate_limiter = SlidingWindowRateLimiter()


def _normalize_ip(raw_ip):
    if not isinstance(raw_ip, str):
        return None
    stripped = raw_ip.strip()
    if not stripped:
        return None
    try:
        return str(ipaddress.ip_address(stripped))
    except ValueError:
        return None


def get_client_ip():
    """Return the client IP, honoring only the configured trusted proxy count."""
    trusted_proxy_count = current_app.config.get("TRUSTED_PROXY_COUNT", 0)
    if (
        not isinstance(trusted_proxy_count, int)
        or isinstance(trusted_proxy_count, bool)
        or trusted_proxy_count <= 0
    ):
        return _normalize_ip(request.remote_addr) or "unknown"

    forwarded_ips = []
    for header_value in request.headers.getlist("X-Forwarded-For"):
        for part in header_value.split(","):
            stripped = part.strip()
            if stripped:
                forwarded_ips.append(stripped)

    if len(forwarded_ips) >= trusted_proxy_count:
        candidate = _normalize_ip(forwarded_ips[-trusted_proxy_count])
        if candidate is not None:
            return candidate

    return _normalize_ip(request.remote_addr) or "unknown"


def render_rate_limited(retry_after, back_url, back_label):
    response = make_response(
        render_template(
            "rate_limited.html",
            retry_after=retry_after,
            back_url=back_url,
            back_label=back_label,
        ),
        429,
    )
    response.headers["Retry-After"] = str(retry_after)
    return response


def validate_customer_name(raw_name):
    """Accept multilingual letters/combining marks and basic punctuation."""
    if not isinstance(raw_name, str):
        return None
    name = unicodedata.normalize("NFC", raw_name.strip())
    if not name or len(name) > MAX_CUSTOMER_NAME_LENGTH:
        return None

    has_letter = False
    prev_accepts_mark = False
    for ch in name:
        category = unicodedata.category(ch)
        if category.startswith("L"):
            has_letter = True
            prev_accepts_mark = True
        elif category.startswith("M"):
            if not prev_accepts_mark:
                return None
            prev_accepts_mark = True
        elif ch in ALLOWED_CUSTOMER_NAME_PUNCTUATION:
            prev_accepts_mark = False
        else:
            return None

    return name if has_letter else None


def normalize_customer_phone(raw_phone):
    """Normalize a 10-digit Indian phone number with optional +91/91/0 prefix."""
    if not isinstance(raw_phone, str):
        return None
    stripped = raw_phone.strip()
    if not stripped or "+" in stripped[1:]:
        return None
    allowed_chars = set("0123456789 -()+")
    if any(ch not in allowed_chars for ch in stripped):
        return None

    compact = re.sub(r"[\s()-]+", "", stripped)
    if compact.startswith("+"):
        if re.fullmatch(r"\+91[0-9]{10}", compact):
            return compact[3:]
        return None
    if not compact.isdigit():
        return None
    if len(compact) == 10:
        return compact
    if len(compact) == 11 and compact.startswith("0"):
        return compact[1:]
    if len(compact) == 12 and compact.startswith("91"):
        return compact[2:]
    return None


def safe_next_url(next_url):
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


def is_customer_request_path(path=None):
    target_path = request.path if path is None else path
    return (
        target_path in CUSTOMER_PATHS
        or target_path.startswith("/shop/")
        or target_path.startswith("/track/")
    )


def render_error_page(
    status_code,
    title,
    message,
    action_url=None,
    action_label=None,
    shop=None,
    customer_urls=None,
    is_customer_page=None,
):
    if is_customer_page is None:
        is_customer_page = bool(customer_urls and shop) or is_customer_request_path()
    return (
        render_template(
            "error.html",
            title=title,
            message=message,
            action_url=action_url,
            action_label=action_label,
            shop=shop,
            customer_urls=customer_urls,
            is_customer_page=is_customer_page,
            request_id=getattr(g, "request_id", None),
        ),
        status_code,
    )


def render_refresh_error_page(
    status_code=400,
    title="Please Refresh and Try Again",
    message="Your session may have expired or this page is out of date. Please refresh and try again.",
    action_url=None,
    action_label=None,
    shop=None,
    customer_urls=None,
):
    return render_error_page(
        status_code,
        title=title,
        message=message,
        action_url=action_url,
        action_label=action_label,
        shop=shop,
        customer_urls=customer_urls,
    )


def safe_error_back_link():
    if request.path == "/login":
        return url_for("login"), "Return to Staff Login"
    if request.path.startswith("/shop/"):
        parts = request.path.split("/")
        if len(parts) >= 3 and re.fullmatch(r"[a-z0-9-]+", parts[2]):
            return f"/shop/{parts[2]}/menu", "Return to Menu"
    if is_customer_request_path():
        return url_for("menu"), "Return to Menu"
    if getattr(g, "current_user", None) is not None:
        return url_for("dashboard"), "Return to Dashboard"
    return None, None


def csrf_failure_response():
    action_url, action_label = safe_error_back_link()
    return render_refresh_error_page(
        400,
        title="Bad Request — Session Expired",
        message="Your session expired or the form token was invalid. Please refresh and try again.",
        action_url=action_url,
        action_label=action_label,
    )


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if g.current_user is None:
            if request.method not in {"GET", "HEAD"}:
                return render_refresh_error_page(
                    401,
                    title="Session Expired",
                    message="Your session has expired. Please refresh and try again after logging in.",
                    action_url=url_for("login"),
                    action_label="Staff Login",
                )
            next_url = request.full_path if request.query_string else request.path
            return redirect(url_for("login", next=next_url))

        response = make_response(view(*args, **kwargs))
        # Prevent protected staff pages from being restored from browser cache
        # after the authenticated session has ended.
        response.headers["Cache-Control"] = "no-store, private"
        return response

    return wrapped_view


def owner_required(view):
    @wraps(view)
    @login_required
    def wrapped_view(*args, **kwargs):
        if g.current_user.role != "owner":
            return render_error_page(
                403,
                "Access Denied",
                "Forbidden. Only shop owners can manage products.",
                action_url=url_for("dashboard"),
                action_label="Back to Dashboard",
            )
        return view(*args, **kwargs)

    return wrapped_view


def get_csrf_token():
    """Return the current session's CSRF token for staff or public forms."""
    token = session.get("csrf_token")
    if not isinstance(token, str) or not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token

    return token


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


def csrf_protect(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if not csrf_token_is_valid():
            return csrf_failure_response()

        return view(*args, **kwargs)

    return wrapped_view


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


def format_quantity(grams):
    if grams < 1000:
        return f"{grams} g"

    kg = Decimal(grams) / Decimal("1000")
    normalized = kg.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text} kg"


def format_money(amount):
    """Format monetary amounts consistently as Decimal with 2 decimal places."""
    if amount is None:
        return "0.00"
    value = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    quantized = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{quantized:.2f}"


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
        current_app.config["BUDDY_BASE_DOMAIN"]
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
            "place_order": url_for("place_order"),
        }

    return {
        "home": url_for("shop", subdomain=shop["subdomain"]),
        "menu": url_for("shop_menu", subdomain=shop["subdomain"]),
        "add_to_cart": url_for("add_shop_cart_item", subdomain=shop["subdomain"]),
        "cart": url_for("shop_cart", subdomain=shop["subdomain"]),
        "update_cart": url_for("update_shop_cart", subdomain=shop["subdomain"]),
        "remove_from_cart": url_for("remove_shop_cart_item", subdomain=shop["subdomain"]),
        "checkout": url_for("shop_checkout", subdomain=shop["subdomain"]),
        "place_order": url_for("place_shop_order", subdomain=shop["subdomain"]),
    }


def redirect_to_session_shop(endpoint, code=302):
    """Redirect legacy URLs only when a valid shop context already exists."""
    shop = get_session_shop()

    if shop is None:
        return render_error_page(
            404,
            "Shop Selection Required",
            "Shop selection required. Visit /shop/<subdomain>.",
        )

    return redirect(
        url_for(endpoint, subdomain=shop["subdomain"]),
        code=code
    )


def render_shop_not_found():
    return render_error_page(404, "Shop Not Found", "Shop not found.")


def product_photo_url(product):
    """Return the product photo URL or static placeholder URL."""
    image_name = getattr(product, "image", None)
    if is_valid_server_photo_filename(image_name):
        return url_for("product_photo", filename=image_name)
    return url_for("static", filename="product-placeholder.svg")


def register_shared_hooks(app):
    """Register request hooks, template globals/filters, and error handlers."""

    @app.template_filter("local_datetime")
    def _local_datetime_filter(dt, fmt="%d %b %Y, %I:%M %p %Z"):
        return format_local_datetime(dt, fmt=fmt)

    @app.template_filter("money")
    def _money_filter(amount):
        return format_money(amount)

    @app.before_request
    def assign_request_id():
        g.request_id = secrets.token_hex(8)

    @app.after_request
    def attach_request_id(response):
        request_id = getattr(g, "request_id", None)
        if request_id:
            response.headers["X-Request-ID"] = request_id
        return response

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

        lookup_user = resolve_dep("get_active_user_by_id", get_active_user_by_id)
        user = lookup_user(user_id)
        if user is None or user.role not in STAFF_ROLES:
            session.clear()
            return

        g.current_user = user
        g.current_shop = user.shop

    @app.context_processor
    def inject_csrf_token():
        return {"csrf_token": get_csrf_token()}

    @app.context_processor
    def inject_current_shop():
        return {
            "current_shop": getattr(g, "current_shop", None),
            "current_user": getattr(g, "current_user", None),
            "order_statuses": ORDER_STATUSES,
            "allowed_next_statuses": get_allowed_status_transitions,
            "status_action_label": get_status_action_label,
            "format_order_status": format_order_status,
            "format_order_source": format_order_source,
            "format_fulfillment_type": format_fulfillment_type,
            "product_photo_url": product_photo_url,
        }

    @app.errorhandler(HTTPException)
    def handle_http_exception(error):
        status_code = error.code or 500
        if status_code >= 500:
            log_caught_exception("http_5xx_exception", error)
        action_url, action_label = safe_error_back_link()
        return render_error_page(
            status_code,
            error.name,
            error.description or "An error occurred.",
            action_url=action_url,
            action_label=action_label,
        )

    @app.errorhandler(Exception)
    def handle_unexpected_exception(error):
        if isinstance(error, HTTPException):
            return handle_http_exception(error)
        try:
            db.session.rollback()
        except Exception:
            pass
        log_caught_exception("unhandled_exception", error)
        if request.path in {"/current-orders/data", "/current-orders/new-ids"}:
            return jsonify(
                {
                    "error": "Internal server error.",
                    "request_id": getattr(g, "request_id", None),
                }
            ), 500
        action_url, action_label = safe_error_back_link()
        return render_error_page(
            500,
            "Something Went Wrong",
            "An unexpected error occurred while processing your request.",
            action_url=action_url,
            action_label=action_label,
        )
