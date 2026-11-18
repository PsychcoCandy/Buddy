from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import CheckConstraint, UniqueConstraint, func, select, text
from decimal import Decimal

db = SQLAlchemy()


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
        return float(self.price)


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
    )

    id = db.Column(db.Integer, primary_key=True)
    order_number = db.Column(db.Integer, nullable=False)
    checkout_key = db.Column(db.String(64), nullable=True)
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
    status = db.Column(db.String(50), nullable=False)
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
    status = db.Column(db.String(20), nullable=False)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"), unique=True)
    created_at = db.Column(db.DateTime, nullable=False)
    invalidated_at = db.Column(db.DateTime)
    completed_at = db.Column(db.DateTime)

    order = db.relationship("Order")


class OrderItem(db.Model):
    __tablename__ = "order_items"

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
    quantity_grams = db.Column(db.Integer, nullable=False)
    unit_price = db.Column(db.Numeric(10, 2), nullable=False)
    line_total = db.Column(db.Numeric(10, 2), nullable=False)

    order = db.relationship("Order", back_populates="items")
    product = db.relationship("Product")


def get_products_by_shop(shop_id):

    return Product.query.filter_by(
        shop_id=shop_id,
        active=True
    ).all()


def get_product_by_id_and_shop(product_id, shop_id):

    return Product.query.filter_by(
        id=product_id,
        shop_id=shop_id,
        active=True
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


def get_order_by_number(order_number, shop_id):

    return Order.query.filter_by(
        order_number=order_number,
        shop_id=shop_id
    ).first()


def get_order_by_checkout_key(shop_id, checkout_key):
    return Order.query.filter_by(
        shop_id=shop_id,
        checkout_key=checkout_key
    ).first()


def get_all_orders_for_shop(shop_id):

    return Order.query.filter_by(
        shop_id=shop_id
    ).order_by(
        Order.created_at.desc()
    ).all()


def get_today_orders_for_shop(shop_id, start, end):

    return Order.query.filter(
        Order.shop_id == shop_id,
        Order.created_at >= start,
        Order.created_at < end
    ).order_by(
        Order.created_at.desc()
    ).all()


def get_current_orders_for_shop(shop_id):
    return Order.query.filter(
        Order.shop_id == shop_id,
        Order.status.notin_(["Delivered", "Cancelled"])
    ).order_by(
        Order.created_at.desc()
    ).all()


def get_today_order_count_for_shop(shop_id, start, end):
    return Order.query.filter(
        Order.shop_id == shop_id,
        Order.created_at >= start,
        Order.created_at < end
    ).count()


def get_today_sales_for_shop(shop_id, start, end):
    orders = Order.query.filter(
        Order.shop_id == shop_id,
        Order.created_at >= start,
        Order.created_at < end,
        Order.status.in_([
            "Confirmed",
            "Preparing",
            "Ready",
            "Out for Delivery",
            "Delivered"
        ])
    ).all()

    return sum(
        (order.total for order in orders),
        Decimal("0.00")
    )


def get_today_items_sold_for_shop(shop_id, start, end):
    orders = Order.query.filter(
        Order.shop_id == shop_id,
        Order.created_at >= start,
        Order.created_at < end
    ).all()

    chicken_grams = 0
    mutton_grams = 0

    for order in orders:
        for item in order.items:
            category = item.product.category.lower()

            if category == "chicken":
                chicken_grams += item.quantity_grams
            elif category == "mutton":
                mutton_grams += item.quantity_grams

    return chicken_grams, mutton_grams


def get_today_average_order_value_for_shop(shop_id, start, end):
    orders = Order.query.filter(
        Order.shop_id == shop_id,
        Order.created_at >= start,
        Order.created_at < end
    ).all()

    if not orders:
        return Decimal("0.00")

    total = sum(
        (order.total for order in orders),
        Decimal("0.00")
    )

    return total / len(orders)


def get_today_product_sales_for_shop(shop_id, start, end):
    orders = Order.query.filter(
        Order.shop_id == shop_id,
        Order.created_at >= start,
        Order.created_at < end
    ).all()

    product_sales = {}

    for order in orders:
        for item in order.items:
            product_name = item.product.name
            product_sales[product_name] = (
                product_sales.get(product_name, 0)
                + item.quantity_grams
            )

    return product_sales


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

    return (
        Order.query
        .join(Customer)
        .filter(
            Order.shop_id == shop_id,
            Customer.name.ilike(name)
        )
        .order_by(Order.created_at.desc())
        .all()
    )
