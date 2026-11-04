from datetime import datetime

from werkzeug.security import check_password_hash

import init_db
from database import Product, Shop, User, db
from provisioning import (
    ProvisioningError,
    provision_shop,
    validate_owner_details,
    validate_product_details,
    validate_shop_details
)


def valid_shop(subdomain="new-shop"):
    return validate_shop_details(
        "New Meats",
        subdomain,
        "98765 43210",
        "New address"
    )


def valid_products():
    return [validate_product_details("Chicken Curry Cut", "Chicken", "240.00")]


def valid_owner(email="owner@new-shop.test", password="test-owner-password"):
    return validate_owner_details(
        "New Owner",
        email,
        password,
        password
    )


def test_owner_email_is_normalized_before_hashing_or_persisting():
    owner = validate_owner_details(
        "New Owner",
        " Owner@New-Shop.Test ",
        "test-owner-password",
        "test-owner-password"
    )

    assert owner.email == "owner@new-shop.test"
    assert check_password_hash(owner.password_hash, "test-owner-password")


def test_invalid_owner_emails_are_rejected():
    for email in ("", "owner", "owner@", "@example.test", "owner@example", "owner @example.test"):
        try:
            validate_owner_details(
                "New Owner", email, "test-owner-password", "test-owner-password"
            )
        except ProvisioningError:
            pass
        else:
            raise AssertionError(f"Invalid email was accepted: {email!r}")


def test_invalid_owner_passwords_are_rejected():
    for password in ("", "   ", "too-short"):
        try:
            validate_owner_details("New Owner", "owner@new-shop.test", password, password)
        except ProvisioningError:
            pass
        else:
            raise AssertionError("Invalid owner password was accepted")


def provision(app, shop, products, owner):
    with app.app_context():
        return provision_shop(shop, products, owner)


def test_successful_provisioning_creates_active_shop_catalog_and_owner(app):
    shop = provision(app, valid_shop(), valid_products(), valid_owner())

    with app.app_context():
        saved_shop = Shop.query.filter_by(id=shop.id).one()
        products = Product.query.filter_by(shop_id=saved_shop.id).all()
        owner = User.query.filter_by(shop_id=saved_shop.id).one()
        assert saved_shop.active is True
        assert saved_shop.subdomain == "new-shop"
        assert saved_shop.phone == "9876543210"
        assert [(product.name, product.category, product.active) for product in products] == [
            ("Chicken Curry Cut", "Chicken", True)
        ]
        assert owner.role == "owner"
        assert owner.active is True
        assert check_password_hash(owner.password_hash, "test-owner-password")


def test_invalid_subdomain_creates_nothing(app):
    try:
        provision(app, valid_shop("invalid.shop"), valid_products(), valid_owner())
    except ProvisioningError:
        pass
    else:
        raise AssertionError("Invalid subdomain was accepted")

    with app.app_context():
        assert Shop.query.count() == 1
        assert Product.query.count() == 1
        assert User.query.count() == 1


def test_duplicate_active_or_inactive_subdomain_creates_nothing(app):
    with app.app_context():
        inactive_shop = Shop(
            name="Inactive",
            subdomain="inactive-shop",
            active=False,
            created_at=datetime.now()
        )
        db.session.add(inactive_shop)
        db.session.commit()

    for subdomain in ("alpha", "inactive-shop"):
        try:
            provision(
                app,
                valid_shop(subdomain),
                valid_products(),
                valid_owner(f"{subdomain}@new-shop.test")
            )
        except ProvisioningError:
            pass
        else:
            raise AssertionError("Duplicate subdomain was accepted")

    with app.app_context():
        assert Shop.query.count() == 2
        assert Product.query.count() == 1
        assert User.query.count() == 1


def test_duplicate_owner_email_rolls_back_the_entire_shop(app):
    try:
        provision(
            app,
            valid_shop(),
            valid_products(),
            valid_owner(" OWNER@ALPHA.TEST ")
        )
    except ProvisioningError:
        pass
    else:
        raise AssertionError("Duplicate owner email was accepted")

    with app.app_context():
        assert Shop.query.filter_by(subdomain="new-shop").count() == 0
        assert Product.query.count() == 1
        assert User.query.count() == 1


def test_invalid_product_category_or_price_creates_nothing(app):
    invalid_products = [
        ("Cut", "Fish", "240.00"),
        ("Cut", "Chicken", "0"),
        ("Cut", "Chicken", "-1"),
        ("Cut", "Chicken", "240.001")
    ]

    for name, category, price in invalid_products:
        try:
            product = validate_product_details(name, category, price)
            provision(app, valid_shop(), [product], valid_owner())
        except ProvisioningError:
            pass
        else:
            raise AssertionError("Invalid product was accepted")

    with app.app_context():
        assert Shop.query.count() == 1
        assert Product.query.count() == 1
        assert User.query.count() == 1


def test_duplicate_product_names_are_rejected_before_writing(app):
    products = [
        validate_product_details("Chicken Cut", "Chicken", "240"),
        validate_product_details("chicken cut", "Mutton", "500")
    ]

    try:
        provision(app, valid_shop(), products, valid_owner())
    except ProvisioningError:
        pass
    else:
        raise AssertionError("Duplicate initial products were accepted")

    with app.app_context():
        assert Shop.query.count() == 1
        assert Product.query.count() == 1
        assert User.query.count() == 1


def test_existing_testshop_data_is_unchanged_after_rejected_provisioning(app):
    with app.app_context():
        testshop = Shop(
            name="Existing Test Shop",
            subdomain="testshop",
            active=True,
            created_at=datetime.now()
        )
        db.session.add(testshop)
        db.session.flush()
        db.session.add(Product(
            shop_id=testshop.id,
            name="Existing Product",
            category="Chicken",
            price="250.00",
            active=True,
            created_at=datetime.now()
        ))
        db.session.commit()
        original_id = testshop.id

    try:
        provision(app, valid_shop("testshop"), valid_products(), valid_owner())
    except ProvisioningError:
        pass
    else:
        raise AssertionError("Existing testshop was overwritten")

    with app.app_context():
        unchanged_shop = Shop.query.filter_by(subdomain="testshop").one()
        unchanged_products = Product.query.filter_by(shop_id=original_id).all()
        assert unchanged_shop.id == original_id
        assert unchanged_shop.name == "Existing Test Shop"
        assert [product.name for product in unchanged_products] == ["Existing Product"]


def test_create_owner_command_hashes_password_without_printing_it(
    app, monkeypatch, capsys
):
    responses = iter(["Second Owner", "second-owner@alpha.test"])
    passwords = iter(["secret-owner-password", "secret-owner-password"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(responses))
    monkeypatch.setattr(init_db.getpass, "getpass", lambda _prompt: next(passwords))

    with app.app_context():
        assert init_db.create_owner("alpha") == 0
    output = capsys.readouterr().out

    assert "secret-owner-password" not in output
    with app.app_context():
        owner = User.query.filter_by(email="second-owner@alpha.test").one()
        assert owner.shop_id == Shop.query.filter_by(subdomain="alpha").one().id
        assert check_password_hash(owner.password_hash, "secret-owner-password")
