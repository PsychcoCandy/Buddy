def test_testing_configuration_uses_an_isolated_sqlite_database(app):
    assert app.config["TESTING"] is True
    assert app.config["SQLALCHEMY_DATABASE_URI"] == "sqlite://"


def test_staff_routes_require_login(client):
    response = client.get("/dashboard")

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login?next=/dashboard")


def test_login_succeeds_for_active_owner_and_stores_only_user_id(client, login):
    response = login()

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/dashboard")
    with client.session_transaction() as current_session:
        assert isinstance(current_session["user_id"], int)
        assert "user_email" not in current_session
        assert "shop_id" not in current_session


def test_login_rejects_missing_or_invalid_csrf_before_authentication(
    client, monkeypatch
):
    def authentication_must_not_run(_email):
        raise AssertionError("Authentication was attempted before CSRF validation")

    monkeypatch.setattr("web_app.get_active_user_by_email", authentication_must_not_run)

    missing = client.post(
        "/login",
        data={"email": "owner@alpha.test", "password": "correct-test-password"}
    )

    assert missing.status_code == 400
    assert b"refresh and try again" in missing.data.lower()

    login_page = client.get("/login")
    assert login_page.status_code == 200
    assert b'name="csrf_token"' in login_page.data
    invalid = client.post(
        "/login",
        data={
            "email": "owner@alpha.test",
            "password": "correct-test-password",
            "csrf_token": "invalid"
        }
    )

    assert invalid.status_code == 400
    assert b"refresh and try again" in invalid.data.lower()


def test_login_failure_uses_generic_message_with_valid_csrf(client):
    response = client.get("/login")
    assert response.status_code == 200
    with client.session_transaction() as session:
        csrf_token = session["csrf_token"]

    response = client.post(
        "/login",
        data={
            "email": "owner@alpha.test",
            "password": "wrong-password",
            "csrf_token": csrf_token
        }
    )

    assert response.status_code == 401
    assert b"Invalid email or password." in response.data
    assert b"does not exist" not in response.data


def test_authenticated_post_rejects_missing_and_invalid_csrf_tokens(client, login):
    login()

    missing_token = client.post("/search-customer", data={"name": "Alpha"})
    invalid_token = client.post(
        "/search-customer",
        data={"name": "Alpha", "csrf_token": "invalid"}
    )

    assert missing_token.status_code == 400
    assert invalid_token.status_code == 400
    assert b"refresh and try again" in missing_token.data.lower()
    assert b"refresh and try again" in invalid_token.data.lower()


def test_authenticated_post_accepts_valid_csrf_token(client, csrf_token):
    response = client.post(
        "/search-customer",
        data={"name": "Nobody", "csrf_token": csrf_token}
    )

    assert response.status_code == 200
    assert b"Nobody" in response.data


def test_logout_requires_csrf_and_clears_authenticated_session(client, csrf_token):
    rejected = client.post("/logout")
    assert rejected.status_code == 400

    invalid = client.post("/logout", data={"csrf_token": "invalid"})
    assert invalid.status_code == 400

    response = client.post("/logout", data={"csrf_token": csrf_token})

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login")
    assert response.headers["Cache-Control"] == "no-store, private"
    with client.session_transaction() as current_session:
        assert "user_id" not in current_session
        assert "csrf_token" not in current_session

    protected_page = client.get("/dashboard")
    assert protected_page.status_code == 302
    assert protected_page.headers["Location"].endswith("/login?next=/dashboard")


def test_authenticated_staff_responses_are_not_stored(client, login):
    assert login().status_code == 302

    for path in ("/dashboard", "/orders", "/current-orders", "/search-order", "/order/999999"):
        response = client.get(path)

        assert response.headers["Cache-Control"] == "no-store, private"


def test_public_storefront_response_remains_cacheable(client):
    response = client.get("/shop/alpha")

    assert "Cache-Control" not in response.headers


def test_staff_templates_include_a_csrf_protected_logout_form(app, client, login):
    base_source, _, _ = app.jinja_env.loader.get_source(app.jinja_env, "staff_base.html")
    assert 'action="{{ url_for(\'logout\') }}"' in base_source
    assert 'name="csrf_token"' in base_source
    assert "return confirm('Are you sure you want to log out?');" in base_source

    for template_name in (
        "dashboard.html",
        "current_orders.html",
        "customer_orders.html",
        "order_details.html",
        "order_search.html",
        "orders.html",
        "phone_order.html",
        "products.html",
        "product_form.html",
    ):
        source, _, _ = app.jinja_env.loader.get_source(app.jinja_env, template_name)
        assert '{% extends "staff_base.html" %}' in source

    assert login().status_code == 302
    for path in ("/dashboard", "/orders", "/current-orders", "/phone-order", "/search-order", "/products", "/products/new"):
        response = client.get(path)
        assert response.status_code == 200
        assert b'action="/logout"' in response.data
        assert b'name="csrf_token"' in response.data
        assert b"return confirm('Are you sure you want to log out?');" in response.data
