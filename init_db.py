"""Initialize Buddy's database and provision the first shop owner."""

import argparse
import getpass

from web_app import app
from database import db, Shop
from provisioning import (
    ProvisioningError,
    create_owner_for_active_shop,
    provision_shop,
    validate_owner_details,
    validate_product_details,
    validate_shop_details
)


def prompt_required(prompt):
    """Return a non-empty terminal response without retaining sensitive data."""
    value = input(prompt).strip()
    if not value:
        raise ValueError("This field is required.")
    return value


def prompt_owner_details():
    name = prompt_required("Owner name: ")
    email = prompt_required("Owner email: ")
    password = getpass.getpass("Owner password: ")
    password_confirmation = getpass.getpass("Confirm owner password: ")
    return validate_owner_details(name, email, password, password_confirmation)


def create_owner(shop_subdomain):
    """Interactively create one active owner for an existing active shop."""
    normalized_subdomain = shop_subdomain.strip().lower()
    shop = Shop.query.filter_by(
        subdomain=normalized_subdomain,
        active=True
    ).first()
    if shop is None:
        print("Active shop not found.")
        return 1

    try:
        shop_id = shop.id
        shop_name = shop.subdomain
        owner_details = prompt_owner_details()
        # The shop lookup above is read-only; end it before the service opens
        # the owner-creation transaction.
        db.session.rollback()
        owner = create_owner_for_active_shop(shop_id, owner_details)
    except (ValueError, ProvisioningError) as error:
        db.session.rollback()
        print(error)
        return 1

    print(f"Owner account created for {shop_name}: {owner.email}")
    return 0


def prompt_initial_products():
    products = []
    while True:
        name = prompt_required("Product name: ")
        category = prompt_required("Product category (Chicken/Mutton): ")
        price = prompt_required("Product price per kg: ")
        products.append(validate_product_details(name, category, price))

        another = input("Add another product? [y/N]: ").strip().lower()
        if another not in {"y", "yes"}:
            return products


def provision_new_shop():
    """Collect a complete first-shop setup before opening a transaction."""
    try:
        shop_details = validate_shop_details(
            prompt_required("Shop name: "),
            prompt_required("Shop subdomain: "),
            input("Shop phone (optional): "),
            input("Shop address (optional): ")
        )
        products = prompt_initial_products()
        owner_details = prompt_owner_details()
    except (ValueError, ProvisioningError) as error:
        print(error)
        return 1

    confirmation = input(
        f"Create shop '{shop_details.subdomain}' with {len(products)} product(s)? "
        "Type CREATE to confirm: "
    ).strip()
    if confirmation != "CREATE":
        print("Provisioning cancelled. No shop was created.")
        return 0

    try:
        shop = provision_shop(shop_details, products, owner_details)
    except ProvisioningError as error:
        db.session.rollback()
        print(error)
        return 1

    print(
        f"Shop '{shop.subdomain}' provisioned with {len(products)} product(s) "
        "and an active owner."
    )
    return 0


def parse_args():
    parser = argparse.ArgumentParser(
        description="Initialize Buddy's database or create a shop owner."
    )
    parser.add_argument(
        "--create-owner",
        action="store_true",
        help="Interactively create an active owner for an existing shop."
    )
    parser.add_argument(
        "--provision-shop",
        action="store_true",
        help="Interactively create a shop, initial catalog, and owner."
    )
    parser.add_argument(
        "--init-schema",
        action="store_true",
        help="Create missing database tables for a fresh installation."
    )
    parser.add_argument(
        "--shop-subdomain",
        help="The existing shop subdomain for --create-owner."
    )
    args = parser.parse_args()
    if sum((args.init_schema, args.create_owner, args.provision_shop)) > 1:
        parser.error(
            "--init-schema, --create-owner, and --provision-shop "
            "are mutually exclusive."
        )
    if args.create_owner and not args.shop_subdomain:
        parser.error("--shop-subdomain is required with --create-owner")
    if args.shop_subdomain and not args.create_owner:
        parser.error("--shop-subdomain requires --create-owner")
    if not (args.init_schema or args.create_owner or args.provision_shop):
        parser.error(
            "Choose one operation: --init-schema, --provision-shop, "
            "or --create-owner."
        )
    return args


def main():
    args = parse_args()
    with app.app_context():
        if args.init_schema:
            db.create_all()
            print("Database schema initialized.")
            return 0

        if args.create_owner:
            return create_owner(args.shop_subdomain)

        if args.provision_shop:
            return provision_new_shop()

    return 0
if __name__ == "__main__":
    raise SystemExit(main())