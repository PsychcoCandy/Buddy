from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import math
import re
import secrets

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import CheckConstraint, Index, UniqueConstraint, event, func, select, text
from sqlalchemy.orm import Session, selectinload

from buddy.statuses import COUNTABLE_SALES_STATUSES, ORDER_SOURCES, TERMINAL_ORDER_STATUSES

db = SQLAlchemy()
ORDERS_PER_PAGE = 25


def utc_now():
    """Return current UTC timestamp as a naive UTC datetime for DB storage."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# PostgreSQL advisory locks are namespaced by two signed 32-bit integers. This
# value is the ASCII-derived "BUDD" namespace reserved for Buddy checkout
# serialization; the second value is the shop ID.
BUDDY_CHECKOUT_LOCK_NAMESPACE = 1112884292


class Shop(db.Model):
    __tablename__ = "shops"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    subdomain = db.Column(db.String(50), nullable=False, unique=True)
    phone = db.Column(db.String(15))
    address = db.Column(db.Text)
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(
        db.DateTime,
        nullable=False
    )

    users = db.relationship("User", back_populates="shop")


class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    shop_id = db.Column(
        db.Integer,
        db.ForeignKey("shops.id"),
        nullable=False
    )
    name = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(150), nullable=False, unique=True)
    password_hash = db.Column(db.Text, nullable=False)
    role = db.Column(db.String(30), nullable=False)
    active = db.Column(db.Boolean, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False)

    shop = db.relationship("Shop", back_populates="users")


class Product(db.Model):
    __tablename__ = "products"
    __table_args__ = (
        Index("ix_products_shop_active", "shop_id", "active", "category", "name"),
    )

    id = db.Column(db.Integer, primary_key=True)
    shop_id = db.Column(
        db.Integer,
        db.ForeignKey("shops.id"),
        nullable=False
    )
    name = db.Column(db.String(100), nullable=False)
    category = db.Column(db.String(50), nullable=False)
    price = db.Column(db.Numeric(10, 2), nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=True)
    image = db.Column(db.String(255))
    created_at = db.Column(
        db.DateTime,
        nullable=False
    )

    @property
    def price_per_kg(self):
        return Decimal(self.price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class Customer(db.Model):
    __tablename__ = "customers"
    __table_args__ = (
        UniqueConstraint("shop_id", "phone", name="uq_customers_shop_phone"),
    )

    id = db.Column(db.Integer, primary_key=True)
    shop_id = db.Column(
        db.Integer,
        db.ForeignKey("shops.id"),
        nullable=False
    )
    name = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(15), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False)

    orders = db.relationship("Order", back_populates="customer")


class Order(db.Model):
    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint(
            "shop_id",
            "order_number",
            name="uq_orders_shop_order_number"
        ),
        UniqueConstraint(
            "shop_id",
            "checkout_key",
            name="uq_orders_shop_checkout_key"
        ),
        UniqueConstraint(
            "tracking_token",
            name="uq_orders_tracking_token"
        ),
        CheckConstraint(
            "fulfillment_type IS NULL OR fulfillment_type IN ('delivery', 'pickup')",
            name="ck_orders_fulfillment_type"
        ),
        CheckConstraint(
            "source IN ('online', 'phone')",
            name="ck_orders_source"
        ),
        Index("ix_orders_shop_created_at", "shop_id", "created_at"),
        Index("ix_orders_shop_status_created_at", "shop_id", "status", "created_at"),
        Index("ix_orders_customer_id", "customer_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    order_number = db.Column(db.Integer, nullable=False)
    checkout_key = db.Column(db.String(64), nullable=True)
    tracking_token = db.Column(db.String(64), nullable=False)
    shop_id = db.Column(
        db.Integer,
        db.ForeignKey("shops.id"),
        nullable=False
    )
    customer_id = db.Column(
        db.Integer,
        db.ForeignKey("customers.id"),
        nullable=False
    )
    customer_name = db.Column(db.String(100), nullable=False)
    fulfillment_type = db.Column(db.String(20), nullable=True)
    delivery_address = db.Column(db.String(500), nullable=True)
    status = db.Column(db.String(50), nullable=False)
    source = db.Column(
        db.String(20),
        nullable=False,
        default="online",
        server_default="online",
    )
    cancellation_reason = db.Column(db.String(500), nullable=True)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    total = db.Column(db.Numeric(10, 2), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False)

    customer = db.relationship("Customer", back_populates="orders")
    items = db.relationship("OrderItem", back_populates="order")


class ShoppingCart(db.Model):
    """The authoritative, server-side cart for an anonymous browser session."""
    __tablename__ = "shopping_carts"
    __table_args__ = (
        UniqueConstraint("shop_id", "browser_id", name="uq_carts_shop_browser"),
        CheckConstraint("revision >= 0", name="ck_shopping_carts_revision_nonnegative"),
        Index("ix_shopping_carts_updated_at", "updated_at"),
    )

    cart_id = db.Column(db.String(64), primary_key=True)
    shop_id = db.Column(db.Integer, db.ForeignKey("shops.id"), nullable=False)
    browser_id = db.Column(db.String(64), nullable=False)
    revision = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False)

    items = db.relationship(
        "ShoppingCartItem", back_populates="cart", cascade="all, delete-orphan"
    )


class ShoppingCartItem(db.Model):
    __tablename__ = "shopping_cart_items"
    __table_args__ = (
        UniqueConstraint("cart_id", "product_id", name="uq_cart_items_cart_product"),
        CheckConstraint("quantity_grams > 0", name="ck_cart_items_quantity_positive"),
    )

    id = db.Column(db.Integer, primary_key=True)
    cart_id = db.Column(
        db.String(64), db.ForeignKey("shopping_carts.cart_id"), nullable=False
    )
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=False)
    quantity_grams = db.Column(db.Integer, nullable=False)

    cart = db.relationship("ShoppingCart", back_populates="items")
    product = db.relationship("Product")


class CheckoutContext(db.Model):
    """One durable checkout attempt for one immutable cart revision."""
    __tablename__ = "checkout_contexts"
    __table_args__ = (
        UniqueConstraint(
            "shop_id", "cart_id", "cart_revision",
            name="uq_checkout_contexts_cart_revision"
        ),
        CheckConstraint(
            "status IN ('active', 'invalidated', 'completed')",
            name="ck_checkout_contexts_status"
        ),
        CheckConstraint(
            "cart_revision >= 0", name="ck_checkout_contexts_revision_nonnegative"
        ),
    )

    checkout_key = db.Column(db.String(64), primary_key=True)
    shop_id = db.Column(db.Integer, db.ForeignKey("shops.id"), nullable=False)
    cart_id = db.Column(
        db.String(64), db.ForeignKey("shopping_carts.cart_id"), nullable=False
    )
    cart_revision = db.Column(db.Integer, nullable=False)
    cart_fingerprint = db.Column(db.String(64), nullable=False)
    price_fingerprint = db.Column(db.String(64), nullable=True)
    quoted_prices = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), nullable=False)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"), unique=True)
    created_at = db.Column(db.DateTime, nullable=False)
    invalidated_at = db.Column(db.DateTime)
    completed_at = db.Column(db.DateTime)

    order = db.relationship("Order")


class OrderItem(db.Model):
    __tablename__ = "order_items"
    __table_args__ = (
        Index("ix_order_items_order_id", "order_id"),
        Index("ix_order_items_product_id", "product_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(
        db.Integer,
        db.ForeignKey("orders.id"),
        nullable=False
    )
    product_id = db.Column(
        db.Integer,
        db.ForeignKey("products.id"),
        nullable=False
    )
    product_name = db.Column(db.String(100), nullable=False)
    quantity_grams = db.Column(db.Integer, nullable=False)
    unit_price = db.Column(db.Numeric(10, 2), nullable=False)
    line_total = db.Column(db.Numeric(10, 2), nullable=False)

    order = db.relationship("Order", back_populates="items")
    product = db.relationship("Product")


def get_products_by_shop(shop_id):

    return Product.query.filter_by(
        shop_id=shop_id,
        active=True
    ).order_by(
        Product.category,
        Product.name,
        Product.id
    ).all()


def get_all_products_for_shop(shop_id):

    return Product.query.filter_by(
        shop_id=shop_id
    ).order_by(
        Product.category,
        Product.name,
        Product.id
    ).all()


def get_product_by_id_and_shop(product_id, shop_id):

    return Product.query.filter_by(
        id=product_id,
        shop_id=shop_id,
        active=True
    ).first()


def get_product_by_id_for_shop_any_status(product_id, shop_id):

    return Product.query.filter_by(
        id=product_id,
        shop_id=shop_id
    ).first()


def get_active_user_by_email(email):

    return (
        User.query
        .join(Shop)
        .filter(
            User.email == email.strip().lower(),
            User.active.is_(True),
            Shop.active.is_(True)
        )
        .first()
    )


def get_active_user_by_id(user_id):

    return (
        User.query
        .join(Shop)
        .filter(
            User.id == user_id,
            User.active.is_(True),
            Shop.active.is_(True)
        )
        .first()
    )


def get_or_create_customer(shop_id, name, phone, created_at):

    customer = Customer.query.filter_by(
        shop_id=shop_id,
        phone=phone
    ).first()

    if customer is not None:
        customer.name = name
        return customer

    customer = Customer(
        shop_id=shop_id,
        name=name,
        phone=phone,
        created_at=created_at
    )
    db.session.add(customer)
    db.session.flush()

    return customer


def get_next_order_number(shop_id):
    result = db.session.execute(
        select(
            func.coalesce(func.max(Order.order_number), 0) + 1
        ).where(Order.shop_id == shop_id)
    )

    return result.scalar_one()


def acquire_shop_checkout_lock(shop_id):
    """Serialize checkout writes for one shop within the current transaction.

    PostgreSQL releases ``pg_advisory_xact_lock`` automatically at transaction
    commit or rollback. SQLite is intentionally a no-op so isolated unit tests
    can exercise the checkout flow without PostgreSQL-specific SQL.
    """
    if db.session.get_bind().dialect.name != "postgresql":
        return

    db.session.execute(
        text(
            "SELECT pg_advisory_xact_lock("
            ":lock_namespace, :shop_id"
            ")"
        ),
        {
            "lock_namespace": BUDDY_CHECKOUT_LOCK_NAMESPACE,
            "shop_id": shop_id
        }
    )


def get_shop_by_subdomain(subdomain):

    shop = Shop.query.filter_by(
        subdomain=subdomain,
        active=True
    ).first()

    if shop is None:
        return None

    return {
        "shop_id": shop.id,
        "shop_name": shop.name,
        "subdomain": shop.subdomain,
        "phone": shop.phone,
        "address": shop.address,
        "active": shop.active,
        "created_at": shop.created_at
    }


def _order_eager_options():
    return (
        selectinload(Order.customer),
        selectinload(Order.items),
    )


def _paginate_orders_where(conditions, page=1, per_page=ORDERS_PER_PAGE):
    safe_page = page if isinstance(page, int) and page >= 1 else 1
    safe_per_page = per_page if isinstance(per_page, int) and per_page >= 1 else ORDERS_PER_PAGE

    total_count = db.session.execute(
        select(func.count(Order.id)).where(*conditions)
    ).scalar_one()
    total_pages = max(1, math.ceil(total_count / safe_per_page))
    items = db.session.scalars(
        select(Order)
        .where(*conditions)
        .options(*_order_eager_options())
        .order_by(Order.created_at.desc(), Order.id.desc())
        .limit(safe_per_page)
        .offset((safe_page - 1) * safe_per_page)
    ).all()
    return items, total_count, total_pages


def get_order_by_number(order_number, shop_id):

    return (
        Order.query
        .options(*_order_eager_options())
        .filter_by(order_number=order_number, shop_id=shop_id)
        .first()
    )


def get_order_by_checkout_key(shop_id, checkout_key):
    return (
        Order.query
        .options(*_order_eager_options())
        .filter_by(shop_id=shop_id, checkout_key=checkout_key)
        .first()
    )


def get_order_by_tracking_token(shop_id, tracking_token):
    if (
        not isinstance(tracking_token, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", tracking_token)
    ):
        return None
    return (
        Order.query
        .options(selectinload(Order.items))
        .filter_by(shop_id=shop_id, tracking_token=tracking_token)
        .first()
    )


def get_orders_page_for_shop(
    shop_id,
    status_filter=None,
    start=None,
    end=None,
    page=1,
    per_page=ORDERS_PER_PAGE,
):
    conditions = [Order.shop_id == shop_id]
    if status_filter:
        conditions.append(Order.status == status_filter)
    if start is not None and end is not None:
        conditions.extend((Order.created_at >= start, Order.created_at < end))
    return _paginate_orders_where(conditions, page=page, per_page=per_page)


def get_current_orders_page_for_shop(shop_id, page=1, per_page=ORDERS_PER_PAGE):
    conditions = [
        Order.shop_id == shop_id,
        Order.status.notin_(TERMINAL_ORDER_STATUSES),
    ]
    return _paginate_orders_where(conditions, page=page, per_page=per_page)


def get_new_order_numbers_for_shop(shop_id):
    return db.session.scalars(
        select(Order.order_number)
        .where(Order.shop_id == shop_id, Order.status == "New")
        .order_by(Order.created_at.desc(), Order.id.desc())
    ).all()


def escape_like_pattern(term):
    """Escape backslash, % and _ so substring search treats them as literals."""
    return (
        term
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def get_customer_orders_page(shop_id, name, page=1, per_page=ORDERS_PER_PAGE):
    pattern = f"%{escape_like_pattern(name)}%"
    conditions = [
        Order.shop_id == shop_id,
        Order.customer_name.ilike(pattern, escape="\\"),
    ]
    return _paginate_orders_where(conditions, page=page, per_page=per_page)


def get_all_orders_for_shop(shop_id):

    return (
        Order.query
        .options(*_order_eager_options())
        .filter_by(shop_id=shop_id)
        .order_by(Order.created_at.desc(), Order.id.desc())
        .all()
    )


def get_today_orders_for_shop(shop_id, start, end):

    return (
        Order.query
        .options(*_order_eager_options())
        .filter(
            Order.shop_id == shop_id,
            Order.created_at >= start,
            Order.created_at < end,
        )
        .order_by(Order.created_at.desc(), Order.id.desc())
        .all()
    )


def get_current_orders_for_shop(shop_id):
    return (
        Order.query
        .options(*_order_eager_options())
        .filter(
            Order.shop_id == shop_id,
            Order.status.notin_(TERMINAL_ORDER_STATUSES),
        )
        .order_by(Order.created_at.desc(), Order.id.desc())
        .all()
    )


def get_today_order_count_for_shop(shop_id, start, end):
    return db.session.execute(
        select(func.count(Order.id)).where(
            Order.shop_id == shop_id,
            Order.created_at >= start,
            Order.created_at < end,
            Order.status != "Cancelled",
        )
    ).scalar_one()


def get_today_sales_for_shop(shop_id, start, end):
    result = db.session.execute(
        select(func.coalesce(func.sum(Order.total), Decimal("0.00"))).where(
            Order.shop_id == shop_id,
            Order.created_at >= start,
            Order.created_at < end,
            Order.status.in_(COUNTABLE_SALES_STATUSES),
        )
    ).scalar_one()
    return Decimal(str(result)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def get_today_items_sold_for_shop(shop_id, start, end):
    rows = db.session.execute(
        select(
            func.lower(Product.category),
            func.coalesce(func.sum(OrderItem.quantity_grams), 0),
        )
        .join(Order, OrderItem.order_id == Order.id)
        .join(Product, OrderItem.product_id == Product.id)
        .where(
            Order.shop_id == shop_id,
            Order.created_at >= start,
            Order.created_at < end,
            Order.status.in_(COUNTABLE_SALES_STATUSES),
        )
        .group_by(func.lower(Product.category))
    ).all()

    totals = {category: int(grams) for category, grams in rows}
    return totals.get("chicken", 0), totals.get("mutton", 0)


def get_today_average_order_value_for_shop(shop_id, start, end):
    count, total = db.session.execute(
        select(
            func.count(Order.id),
            func.coalesce(func.sum(Order.total), Decimal("0.00")),
        ).where(
            Order.shop_id == shop_id,
            Order.created_at >= start,
            Order.created_at < end,
            Order.status.in_(COUNTABLE_SALES_STATUSES),
        )
    ).one()
    if not count:
        return Decimal("0.00")
    return (Decimal(str(total)) / Decimal(count)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def get_today_product_sales_for_shop(shop_id, start, end):
    rows = db.session.execute(
        select(
            OrderItem.product_name,
            func.coalesce(func.sum(OrderItem.quantity_grams), 0),
        )
        .join(Order, OrderItem.order_id == Order.id)
        .where(
            Order.shop_id == shop_id,
            Order.created_at >= start,
            Order.created_at < end,
            Order.status.in_(COUNTABLE_SALES_STATUSES),
        )
        .group_by(OrderItem.product_name)
        .order_by(
            func.sum(OrderItem.quantity_grams).desc(),
            OrderItem.product_name.asc(),
        )
    ).all()
    return {product_name: int(grams) for product_name, grams in rows}


def update_order_status_for_shop(order_number, shop_id, new_status):

    order = Order.query.filter_by(
        order_number=order_number,
        shop_id=shop_id
    ).first()

    if order is None:
        return False

    order.status = new_status

    return True


def get_orders_by_customer_name(shop_id, name):
    pattern = f"%{escape_like_pattern(name)}%"
    return (
        Order.query
        .options(*_order_eager_options())
        .filter(
            Order.shop_id == shop_id,
            Order.customer_name.ilike(pattern, escape="\\")
        )
        .order_by(Order.created_at.desc(), Order.id.desc())
        .all()
    )


@event.listens_for(Session, "before_flush")
def _populate_order_snapshot_defaults(session, _flush_context, _instances):
    """Fill order snapshot columns and tracking token when ORM rows omit them."""
    for obj in session.new:
        if isinstance(obj, Order):
            if not obj.tracking_token:
                obj.tracking_token = secrets.token_urlsafe(32)
            if not obj.source:
                obj.source = "online"
            if not obj.customer_name:
                customer = obj.customer
                if customer is None and obj.customer_id is not None:
                    customer = session.get(Customer, obj.customer_id)
                if customer is not None:
                    obj.customer_name = customer.name
        elif isinstance(obj, OrderItem) and not obj.product_name:
            product = obj.product
            if product is None and obj.product_id is not None:
                product = session.get(Product, obj.product_id)
            if product is not None:
                obj.product_name = product.name
