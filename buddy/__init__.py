"""Application module registration for Buddy."""


def register_buddy_app(app):
    """Configure shared hooks and register all route modules onto ``app``."""
    from buddy.auth import register_auth_routes
    from buddy.cart import register_cart_routes
    from buddy.checkout import register_checkout_routes
    from buddy.maintenance import register_cli_commands
    from buddy.shared import configure_app_logging, register_shared_hooks
    from buddy.staff import register_staff_routes
    from buddy.storefront import register_storefront_routes

    configure_app_logging(app)
    register_shared_hooks(app)
    register_auth_routes(app)
    register_storefront_routes(app)
    register_cart_routes(app)
    register_checkout_routes(app)
    register_staff_routes(app)
    register_cli_commands(app)
