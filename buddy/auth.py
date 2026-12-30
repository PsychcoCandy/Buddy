"""Staff authentication and disabled webhook routes."""

from flask import flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from database import get_active_user_by_email
from buddy.shared import (
    STAFF_ROLES,
    csrf_failure_response,
    csrf_protect,
    csrf_token_is_valid,
    get_client_ip,
    login_required,
    rate_limiter,
    render_rate_limited,
    resolve_dep,
    safe_next_url,
)


LOGIN_RATE_LIMIT = 5
LOGIN_RATE_WINDOW_SECONDS = 60


def register_auth_routes(app):
    """Register staff login, logout, and reserved webhook routes."""

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            if not csrf_token_is_valid():
                return csrf_failure_response()

            email = request.form.get("email", "").strip().lower()
            client_ip = get_client_ip()
            buckets = [
                (f"login:ip:{client_ip}", LOGIN_RATE_LIMIT, LOGIN_RATE_WINDOW_SECONDS)
            ]
            if email:
                buckets.append(
                    (f"login:email:{email}", LOGIN_RATE_LIMIT, LOGIN_RATE_WINDOW_SECONDS)
                )
            allowed, retry_after = rate_limiter.check_and_record(buckets)
            if not allowed:
                return render_rate_limited(
                    retry_after,
                    url_for("login"),
                    "Back to Staff Login",
                )

            password = request.form.get("password", "")
            lookup_user = resolve_dep(
                "get_active_user_by_email", get_active_user_by_email
            )
            user = lookup_user(email)

            if (
                user is None
                or user.role not in STAFF_ROLES
                or not check_password_hash(user.password_hash, password)
            ):
                flash("Invalid email or password.")
                return render_template("login.html", email=email), 401

            session.clear()
            session["user_id"] = user.id
            session.permanent = True

            return redirect(
                safe_next_url(request.args.get("next"))
                or url_for("dashboard")
            )

        return render_template("login.html")

    @app.route("/logout", methods=["POST"])
    @login_required
    @csrf_protect
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/webhook", methods=["GET", "POST"])
    def webhook():
        """Reserved disabled endpoint for the postponed WhatsApp integration.

        The endpoint deliberately does not verify, parse, log, or process webhook
        requests. Keeping this route returns a stable, non-sensitive failure for
        any old callback configuration until WhatsApp is explicitly reintroduced.
        """
        return "Not found.", 404
