"""Standalone CLI script to clean up carts inactive for over 30 days."""

import argparse
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from buddy.maintenance import DEFAULT_CART_INACTIVE_DAYS, cleanup_stale_carts  # noqa: E402
from web_app import app  # noqa: E402


def build_parser():
    parser = argparse.ArgumentParser(
        description=(
            "Remove shopping carts inactive for over N days and their checkout contexts. "
            "Never deletes orders."
        )
    )
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_CART_INACTIVE_DAYS,
        help=f"Inactivity threshold in days (default: {DEFAULT_CART_INACTIVE_DAYS}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview how many records would be deleted without modifying the database.",
    )
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with app.app_context():
            summary = cleanup_stale_carts(inactive_days=args.days, dry_run=args.dry_run)
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    mode = "Dry run" if summary["dry_run"] else "Cleaned up"
    print(
        f"{mode} (cutoff UTC < {summary['cutoff_utc'].isoformat()}): "
        f"{summary['carts']} cart(s), {summary['cart_items']} cart item(s), "
        f"{summary['checkout_contexts']} checkout context(s). Orders untouched."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
