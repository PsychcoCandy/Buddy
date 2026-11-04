"""Validation and transactional setup for Buddy shops and initial owners."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
import re

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

from database import db, Product, Shop, User


SUBDOMAIN_PATTERN = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,48}[a-z0-9])?"
)
VALID_CATEGORIES = {"chicken": "Chicken", "mutton": "Mutton"}
MAX_PRODUCT_PRICE = Decimal("99999999.99")
MIN_OWNER_PASSWORD_LENGTH = 12
EMAIL_PATTERN = re.compile(
    r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)


class ProvisioningError(ValueError):
    """Raised when provisioning input or an expected conflict is invalid."""


class ShopNotFoundError(ProvisioningError):
    """Raised when an owner is requested for an inactive or missing shop."""


@dataclass(frozen=True)
class ShopDetails:
    name: str
    subdomain: str
    phone: str | None
    address: str | None


@dataclass(frozen=True)
class ProductDetails:
    name: str
    category: str
    price: Decimal


@dataclass(frozen=True)
class OwnerDetails:
    name: str
    email: str
    password_hash: str


@dataclass(frozen=True)
class ProvisionedShop:
    id: int
    subdomain: str


def required_text(value, field_name, maximum_length):
    normalized = (value or "").strip()
    if not normalized:
        raise ProvisioningError(f"{field_name} is required.")
    if len(normalized) > maximum_length:
        raise ProvisioningError(
            f"{field_name} must be at most {maximum_length} characters."
        )
    return normalized


def validate_shop_details(name, subdomain, phone="", address=""):
    normalized_subdomain = (subdomain or "").strip().lower()
    if not SUBDOMAIN_PATTERN.fullmatch(normalized_subdomain):
        raise ProvisioningError(
            "Subdomain must use lowercase letters, digits, and internal hyphens "
            "only, and be 1 to 50 characters."
        )

    normalized_phone = "".join(
        character for character in (phone or "").strip()
        if character.isdigit()
    )
    if normalized_phone and len(normalized_phone) != 10:
        raise ProvisioningError("Shop phone must be a 10-digit number.")

    normalized_address = (address or "").strip() or None
    return ShopDetails(
        name=required_text(name, "Shop name", 100),
        subdomain=normalized_subdomain,
        phone=normalized_phone or None,
        address=normalized_address
    )


def validate_product_details(name, category, price):
    normalized_category = VALID_CATEGORIES.get((category or "").strip().lower())
    if normalized_category is None:
        raise ProvisioningError("Product category must be Chicken or Mutton.")

    try:
        normalized_price = Decimal((price or "").strip())
    except (InvalidOperation, AttributeError):
        raise ProvisioningError("Product price must be a valid amount.") from None

    if not normalized_price.is_finite() or normalized_price <= 0:
        raise ProvisioningError("Product price must be greater than zero.")
    if normalized_price.as_tuple().exponent < -2:
        raise ProvisioningError("Product price must have at most two decimal places.")
    if normalized_price > MAX_PRODUCT_PRICE:
        raise ProvisioningError("Product price is too large.")

    return ProductDetails(
        name=required_text(name, "Product name", 100),
        category=normalized_category,
        price=normalized_price
    )


def validate_owner_details(name, email, password, password_confirmation):
    normalized_email = required_text(email, "Owner email", 150).lower()
    if not EMAIL_PATTERN.fullmatch(normalized_email):
        raise ProvisioningError("Owner email must be a valid email address.")

    normalized_password = password if isinstance(password, str) else ""
    normalized_confirmation = (
        password_confirmation if isinstance(password_confirmation, str) else ""
    )
    if not normalized_password or normalized_password.isspace():
        raise ProvisioningError("Owner password is required.")
    if len(normalized_password) < MIN_OWNER_PASSWORD_LENGTH:
        raise ProvisioningError(
            f"Owner password must be at least {MIN_OWNER_PASSWORD_LENGTH} characters."
        )
    if normalized_password != normalized_confirmation:
        raise ProvisioningError("Passwords do not match.")

    return OwnerDetails(
        name=required_text(name, "Owner name", 100),
        email=normalized_email,
        password_hash=generate_password_hash(normalized_password)
    )


def validate_initial_products(products):
    if not products:
        raise ProvisioningError("At least one initial product is required.")

    seen_product_names = set()
    validated_products = []
    for product in products:
        if not isinstance(product, ProductDetails):
            product = validate_product_details(
                product["name"],
                product["category"],
                product["price"]
            )

        product_key = product.name.casefold()
        if product_key in seen_product_names:
            raise ProvisioningError("Initial product names must be unique.")
        seen_product_names.add(product_key)
        validated_products.append(product)

    return validated_products


def _raise_if_shop_or_email_exists(shop_details, owner_details):
    if Shop.query.filter_by(subdomain=shop_details.subdomain).first() is not None:
        raise ProvisioningError("A shop with that subdomain already exists.")
    if User.query.filter(func.lower(User.email) == owner_details.email).first():
        raise ProvisioningError("A user with that email already exists.")


def _new_owner(shop_id, owner_details):
    return User(
        shop_id=shop_id,
        name=owner_details.name,
        email=owner_details.email,
        password_hash=owner_details.password_hash,
        role="owner",
        active=True,
        created_at=datetime.now()
    )


def provision_shop(shop_details, products, owner_details):
    """Atomically create a fully provisioned, publicly active shop."""
    if not isinstance(shop_details, ShopDetails):
        shop_details = validate_shop_details(**shop_details)
    products = validate_initial_products(products)
    if not isinstance(owner_details, OwnerDetails):
        owner_details = validate_owner_details(**owner_details)

    try:
        with db.session.begin():
            _raise_if_shop_or_email_exists(shop_details, owner_details)

            shop = Shop(
                name=shop_details.name,
                subdomain=shop_details.subdomain,
                phone=shop_details.phone,
                address=shop_details.address,
                active=False,
                created_at=datetime.now()
            )
            db.session.add(shop)
            db.session.flush()

            for product in products:
                db.session.add(Product(
                    shop_id=shop.id,
                    name=product.name,
                    category=product.category,
                    price=product.price,
                    active=True,
                    created_at=datetime.now()
                ))

            db.session.add(_new_owner(shop.id, owner_details))
            shop.active = True
            provisioned_shop_id = shop.id

    except IntegrityError:
        db.session.rollback()
        raise ProvisioningError(
            "A shop or user with those unique details already exists. "
            "No shop was created."
        ) from None

    return ProvisionedShop(
        id=provisioned_shop_id,
        subdomain=shop_details.subdomain
    )


def create_owner_for_active_shop(shop_id, owner_details):
    """Create an owner for an existing active shop in its own transaction."""
    if not isinstance(owner_details, OwnerDetails):
        owner_details = validate_owner_details(**owner_details)

    try:
        with db.session.begin():
            shop = Shop.query.filter_by(id=shop_id, active=True).first()
            if shop is None:
                raise ShopNotFoundError("Active shop not found.")
            if User.query.filter(func.lower(User.email) == owner_details.email).first():
                raise ProvisioningError("A user with that email already exists.")

            owner = _new_owner(shop.id, owner_details)
            db.session.add(owner)

    except IntegrityError:
        db.session.rollback()
        raise ProvisioningError(
            "A user with that email already exists. No owner was created."
        ) from None

    return owner
