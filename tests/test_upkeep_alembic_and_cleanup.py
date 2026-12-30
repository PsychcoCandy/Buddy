"""Tests for README, requirements-dev, Alembic baseline/stamp, and cart cleanup."""

from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from alembic import command
from alembic.config import Config
from click.testing import CliRunner
import pytest
from sqlalchemy import create_engine, inspect, text

from buddy.maintenance import cleanup_stale_carts
from database import (
    CheckoutContext,
    Customer,
    Order,
    OrderItem,
    Product,
    Shop,
    ShoppingCart,
    ShoppingCartItem,
    db,
)
import scripts.cleanup_carts as cleanup_script


ROOT_DIR = Path(__file__).resolve().parent.parent


def _alembic_config(db_url):
    cfg = Config(str(ROOT_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    cfg.attributes["skip_logging_config"] = True
    return cfg


def _schema_signature(engine):
    inspector = inspect(engine)
    tables = {}
    for name in sorted(inspector.get_table_names()):
        if name == "alembic_version":
            continue
        cols = {
            c["name"]: (str(c["type"]), bool(c["nullable"]))
            for c in inspector.get_columns(name)
        }
        indexes = sorted(idx["name"] for idx in inspector.get_indexes(name))
        uniques = sorted(
            tuple(sorted(u["column_names"]))
            for u in inspector.get_unique_constraints(name)
        )
        tables[name] = {
            "columns": cols,
            "indexes": indexes,
            "uniques": uniques,
        }
    return tables


def test_readme_and_requirements_dev_exist_and_document_workflows():
    readme = (ROOT_DIR / "README.md").read_text(encoding="utf-8")
    req_dev = (ROOT_DIR / "requirements-dev.txt").read_text(encoding="utf-8")
    deploy = (ROOT_DIR / "DEPLOYMENT.md").read_text(encoding="utf-8")

    assert "pytest" in req_dev
    assert "-r requirements.txt" in req_dev
    for keyword in ("alembic upgrade head", "alembic stamp 0001_baseline", "cleanup", "--dry-run", "pytest"):
        assert keyword in readme
    assert "alembic stamp 0001_baseline" in deploy


def test_alembic_baseline_matches_models_and_stamp_preserves_existing_data(tmp_path):
    alembic_db_path = tmp_path / "alembic_baseline.sqlite"
    model_db_path = tmp_path / "model_reference.sqlite"

    alembic_engine = create_engine(f"sqlite:///{alembic_db_path}")
    model_engine = create_engine(f"sqlite:///{model_db_path}")
    try:
        cfg = _alembic_config(f"sqlite:///{alembic_db_path}")
        command.upgrade(cfg, "head")
        db.metadata.create_all(model_engine)

        assert _schema_signature(alembic_engine) == _schema_signature(model_engine)

        # Simulate an existing DB at 0001_baseline (before Alembic tracking_token) with live orders.
        existing_db_path = tmp_path / "existing.sqlite"
        existing_engine = create_engine(f"sqlite:///{existing_db_path}")
        try:
            stamp_cfg = _alembic_config(f"sqlite:///{existing_db_path}")
            command.upgrade(stamp_cfg, "0001_baseline")
            with existing_engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO shops (name, subdomain, active, created_at) "
                        "VALUES ('Legacy Shop', 'legacy', 1, '2026-01-01 00:00:00')"
                    )
                )
            command.stamp(stamp_cfg, "0001_baseline")
            command.upgrade(stamp_cfg, "head")

            with existing_engine.connect() as conn:
                version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                shop_name = conn.execute(text("SELECT name FROM shops")).scalar_one()
            assert version == "0002_order_tracking_token"
            assert shop_name == "Legacy Shop"
        finally:
            existing_engine.dispose()
    finally:
        alembic_engine.dispose()
        model_engine.dispose()


def test_cleanup_command_dry_run_and_removes_only_old_carts_never_orders(
    app, shop_ids
):
    shop_id, product_id = shop_ids
    now = datetime(2026, 12, 30, 12, 0, 0)
    stale_time = now - timedelta(days=31)
    border_time = now - timedelta(days=29)

    with app.app_context():
        product = db.session.get(Product, product_id)
        customer = Customer(
            shop_id=shop_id,
            name="Order Owner",
            phone="9876543210",
            created_at=stale_time,
        )
        db.session.add(customer)
        db.session.flush()

        order = Order(
            order_number=4201,
            checkout_key="ck-old-completed",
            shop_id=shop_id,
            customer_id=customer.id,
            customer_name="Order Owner",
            fulfillment_type="pickup",
            status="Delivered",
            total=Decimal("120.00"),
            created_at=stale_time,
            updated_at=stale_time,
        )
        db.session.add(order)
        db.session.flush()
        db.session.add(
            OrderItem(
                order_id=order.id,
                product_id=product.id,
                product_name=product.name,
                quantity_grams=500,
                unit_price=Decimal("240.00"),
                line_total=Decimal("120.00"),
            )
        )

        # Old stale abandoned cart (>30 days)
        db.session.add(
            ShoppingCart(
                cart_id="cart-stale-abandoned",
                shop_id=shop_id,
                browser_id="browser-stale-1",
                revision=1,
                created_at=stale_time,
                updated_at=stale_time,
            )
        )
        db.session.add(
            ShoppingCartItem(
                cart_id="cart-stale-abandoned",
                product_id=product.id,
                quantity_grams=500,
            )
        )
        db.session.add(
            CheckoutContext(
                checkout_key="ctx-stale-abandoned",
                shop_id=shop_id,
                cart_id="cart-stale-abandoned",
                cart_revision=1,
                cart_fingerprint="a" * 64,
                status="active",
                created_at=stale_time,
            )
        )

        # Old completed cart linked to an Order (>30 days): cart & context deleted, Order MUST remain!
        db.session.add(
            ShoppingCart(
                cart_id="cart-stale-completed",
                shop_id=shop_id,
                browser_id="browser-stale-2",
                revision=2,
                created_at=stale_time,
                updated_at=stale_time,
            )
        )
        db.session.add(
            CheckoutContext(
                checkout_key="ck-old-completed",
                shop_id=shop_id,
                cart_id="cart-stale-completed",
                cart_revision=1,
                cart_fingerprint="b" * 64,
                status="completed",
                order_id=order.id,
                created_at=stale_time,
                completed_at=stale_time,
            )
        )

        # Recent cart (29 days old): MUST stay
        db.session.add(
            ShoppingCart(
                cart_id="cart-recent",
                shop_id=shop_id,
                browser_id="browser-recent",
                revision=1,
                created_at=border_time,
                updated_at=border_time,
            )
        )
        db.session.add(
            ShoppingCartItem(
                cart_id="cart-recent",
                product_id=product.id,
                quantity_grams=250,
            )
        )
        db.session.add(
            CheckoutContext(
                checkout_key="ctx-recent",
                shop_id=shop_id,
                cart_id="cart-recent",
                cart_revision=1,
                cart_fingerprint="c" * 64,
                status="active",
                created_at=border_time,
            )
        )
        db.session.commit()

        # Dry run reports counts without deleting anything
        dry = cleanup_stale_carts(inactive_days=30, dry_run=True, now=now)
        assert dry["dry_run"] is True
        assert dry["carts"] == 2
        assert dry["cart_items"] == 1
        assert dry["checkout_contexts"] == 2
        assert ShoppingCart.query.count() == 3
        assert CheckoutContext.query.count() == 3

        # Live cleanup deletes stale carts & contexts, preserves recent cart & all orders
        live = cleanup_stale_carts(inactive_days=30, dry_run=False, now=now)
        assert live["dry_run"] is False
        assert live["carts"] == 2
        assert live["cart_items"] == 1
        assert live["checkout_contexts"] == 2

        remaining_carts = [c.cart_id for c in ShoppingCart.query.all()]
        assert remaining_carts == ["cart-recent"]
        assert [c.checkout_key for c in CheckoutContext.query.all()] == ["ctx-recent"]
        assert Order.query.filter_by(order_number=4201).count() == 1
        assert OrderItem.query.count() == 1
        assert Customer.query.count() == 1

        with pytest.raises(ValueError):
            cleanup_stale_carts(inactive_days=0)

    # Verify both Flask CLI and standalone script --dry-run exit cleanly
    runner = CliRunner()
    cli_result = runner.invoke(app.cli, ["cleanup-carts", "--days", "30", "--dry-run"])
    assert cli_result.exit_code == 0
    assert "Dry run" in cli_result.output

    assert cleanup_script.main(["--days", "30", "--dry-run"]) == 0
