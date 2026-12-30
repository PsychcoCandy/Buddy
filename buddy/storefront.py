"""Public shop home and menu storefront views."""

import secrets

from flask import (
    abort,
    current_app,
    make_response,
    render_template,
    request,
    send_from_directory,
    session,
)

from database import get_products_by_shop, get_shop_by_subdomain
from buddy.media import (
    EXTENSION_TO_MIME,
    is_valid_server_photo_filename,
    products_upload_dir,
)
from buddy.cart import (
    _has_any_session_cart,
    _set_browser_identity_cookie,
    get_authorized_cart_for_shop,
    get_browser_identity,
    get_cart_items,
)
from buddy.shared import (
    get_customer_urls,
    get_host_shop,
    redirect_to_session_shop,
    render_shop_not_found,
)


def render_shop_home(shop, use_host_routing):
    cart = get_authorized_cart_for_shop(shop["shop_id"])
    cart_item_count = len(get_cart_items(cart)) if cart is not None else 0
    return render_template(
        "home.html",
        products=get_products_by_shop(shop["shop_id"]),
        shop=shop,
        cart_item_count=cart_item_count,
        customer_urls=get_customer_urls(shop, use_host_routing),
    )


def render_shop_menu(
    shop,
    use_host_routing,
    form_error=None,
    entered_quantity="",
    error_product_id="",
    status_code=200,
):
    session["shop_subdomain"] = shop["subdomain"]
    products = get_products_by_shop(shop["shop_id"])
    category = request.args.get("category")

    if category:
        products = [
            product for product in products
            if product.category.lower() == category.lower()
        ]

    cart = get_authorized_cart_for_shop(shop["shop_id"])
    cart_items_list = get_cart_items(cart) if cart is not None else []
    response = make_response(
        render_template(
            "menu.html",
            products=products,
            category=category,
            shop=shop,
            customer_urls=get_customer_urls(shop, use_host_routing),
            cart_revision=cart.revision if cart is not None else 0,
            cart_item_count=len(cart_items_list),
            form_error=form_error,
            entered_quantity=entered_quantity,
            error_product_id=error_product_id,
        ),
        status_code,
    )
    if get_browser_identity() is None and not _has_any_session_cart():
        _set_browser_identity_cookie(response, secrets.token_urlsafe(32))
    return response


def register_storefront_routes(app):
    """Register host-based and path-based storefront routes."""

    @app.route("/")
    def home():
        shop = get_host_shop()
        if shop is not None:
            return render_shop_home(shop, use_host_routing=True)
        if current_app.config["BUDDY_BASE_DOMAIN"]:
            return render_shop_not_found()
        return redirect_to_session_shop("shop")

    @app.route("/menu")
    def menu():
        shop = get_host_shop()
        if shop is not None:
            return render_shop_menu(shop, use_host_routing=True)
        if current_app.config["BUDDY_BASE_DOMAIN"]:
            return render_shop_not_found()
        return redirect_to_session_shop("shop_menu")

    @app.route("/shop/<subdomain>")
    def shop(subdomain):
        shop = get_shop_by_subdomain(subdomain)
        if shop is None:
            return render_shop_not_found()
        session["shop_subdomain"] = shop["subdomain"]
        return render_shop_home(shop, use_host_routing=False)

    @app.route("/shop/<subdomain>/menu")
    def shop_menu(subdomain):
        shop = get_shop_by_subdomain(subdomain)
        if shop is None:
            return render_shop_not_found()
        return render_shop_menu(shop, use_host_routing=False)

    @app.route("/media/product-photos/<filename>")
    def product_photo(filename):
        if not is_valid_server_photo_filename(filename):
            abort(404)
        upload_dir = products_upload_dir(current_app.config["UPLOAD_FOLDER"])
        target = upload_dir / filename
        if not target.is_file():
            abort(404)
        ext = target.suffix.lower()
        response = make_response(
            send_from_directory(
                str(upload_dir.resolve()),
                filename,
                mimetype=EXTENSION_TO_MIME[ext],
                max_age=86400,
            )
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
