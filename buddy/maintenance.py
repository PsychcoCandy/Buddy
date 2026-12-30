"""Database maintenance operations and Flask CLI commands."""

from datetime import timedelta

import click
from flask.cli import with_appcontext
from sqlalchemy import delete, func, select

from database import CheckoutContext, ShoppingCart, ShoppingCartItem, db, utc_now


DEFAULT_CART_INACTIVE_DAYS = 30
BATCH_SIZE = 500


def _chunked(seq, size=BATCH_SIZE):
    for start in range(0, len(seq), size):
        yield seq[start : start + size]


def cleanup_stale_carts(inactive_days=DEFAULT_CART_INACTIVE_DAYS, dry_run=False, now=None):
    """Remove shopping carts inactive longer than ``inactive_days`` and their checkout records.

    Never deletes orders, order items, or customers.
    """
    if isinstance(inactive_days, bool) or not isinstance(inactive_days, int) or inactive_days < 1:
        raise ValueError("inactive_days must be an integer >= 1.")

    reference_now = now or utc_now()
    cutoff = reference_now - timedelta(days=inactive_days)

    db.session.rollback()
    if dry_run:
        stale_cart_ids = db.session.scalars(
            select(ShoppingCart.cart_id).where(ShoppingCart.updated_at < cutoff)
        ).all()
        total_contexts = 0
        total_items = 0
        for batch in _chunked(stale_cart_ids):
            total_contexts += db.session.execute(
                select(func.count(CheckoutContext.checkout_key)).where(
                    CheckoutContext.cart_id.in_(batch)
                )
            ).scalar_one()
            total_items += db.session.execute(
                select(func.count(ShoppingCartItem.id)).where(
                    ShoppingCartItem.cart_id.in_(batch)
                )
            ).scalar_one()
        db.session.rollback()
        return {
            "cutoff_utc": cutoff,
            "dry_run": True,
            "carts": len(stale_cart_ids),
            "cart_items": total_items,
            "checkout_contexts": total_contexts,
        }

    deleted_contexts = 0
    deleted_items = 0
    deleted_carts = 0
    with db.session.begin():
        stale_cart_ids = db.session.scalars(
            select(ShoppingCart.cart_id).where(ShoppingCart.updated_at < cutoff)
        ).all()
        for batch in _chunked(stale_cart_ids):
            deleted_contexts += db.session.execute(
                delete(CheckoutContext).where(CheckoutContext.cart_id.in_(batch))
            ).rowcount or 0
            deleted_items += db.session.execute(
                delete(ShoppingCartItem).where(ShoppingCartItem.cart_id.in_(batch))
            ).rowcount or 0
            deleted_carts += db.session.execute(
                delete(ShoppingCart).where(ShoppingCart.cart_id.in_(batch))
            ).rowcount or 0

    return {
        "cutoff_utc": cutoff,
        "dry_run": False,
        "carts": deleted_carts,
        "cart_items": deleted_items,
        "checkout_contexts": deleted_contexts,
    }


def register_cli_commands(app):
    """Attach operational Flask CLI commands."""

    @app.cli.command("cleanup-carts")
    @click.option(
        "--days",
        type=int,
        default=DEFAULT_CART_INACTIVE_DAYS,
        show_default=True,
        help="Delete carts inactive for more than this many days.",
    )
    @click.option(
        "--dry-run",
        is_flag=True,
        default=False,
        help="Report counts without deleting any rows.",
    )
    @with_appcontext
    def cleanup_carts_command(days, dry_run):
        """Remove stale shopping carts and their checkout contexts (never orders)."""
        try:
            summary = cleanup_stale_carts(inactive_days=days, dry_run=dry_run)
        except ValueError as error:
            raise click.ClickException(str(error)) from error

        mode = "Dry run" if summary["dry_run"] else "Deleted"
        click.echo(
            f"{mode} (cutoff UTC < {summary['cutoff_utc'].isoformat()}): "
            f"{summary['carts']} cart(s), {summary['cart_items']} cart item(s), "
            f"{summary['checkout_contexts']} checkout context(s). Orders untouched."
        )
