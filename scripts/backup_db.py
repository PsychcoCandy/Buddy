"""Create compressed PostgreSQL and product photo backups of Buddy."""

import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile

from dotenv import load_dotenv
from sqlalchemy.engine import make_url


DEFAULT_BACKUP_DIR = "backups"
DEFAULT_UPLOAD_DIR = "uploads"
DEFAULT_KEEP_DAYS = 14
SCHEMA_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


class BackupError(RuntimeError):
    """Raised when configuration is invalid or pg_dump fails."""


def _sanitize_error_output(text, secret=None):
    cleaned = (text or "").strip()
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = re.sub(
        r"(?i)(postgres(?:ql)?(?:\+\w+)?://[^:\s/@]+:)([^@\s]+)(@)",
        r"\1[REDACTED]\3",
        cleaned,
    )
    cleaned = re.sub(
        r"(?i)\b(PGPASSWORD|password)\b(\s*[:=]\s*)(?:'[^']*'|\"[^\"]*\"|\S+)",
        r"\1\2[REDACTED]",
        cleaned,
    )
    return cleaned


def parse_postgres_url(database_url):
    """Parse DATABASE_URL into pg_dump connection fields without exposing secrets."""
    if not database_url or not str(database_url).strip():
        raise BackupError("DATABASE_URL is not configured.")

    try:
        url = make_url(str(database_url).strip())
    except Exception:
        raise BackupError("DATABASE_URL could not be parsed.") from None

    if url.get_backend_name() != "postgresql":
        raise BackupError(
            "Backups require a PostgreSQL DATABASE_URL (pg_dump does not support non-PostgreSQL URLs)."
        )
    if not url.database:
        raise BackupError("DATABASE_URL must specify a database name.")

    return {
        "host": url.host,
        "port": url.port,
        "username": url.username,
        "password": url.password,
        "database": url.database,
        "sslmode": url.query.get("sslmode"),
    }


def build_pg_dump_command(pg_info, output_path, pg_dump_bin="pg_dump", schema=None):
    """Construct pg_dump argv and environment (passing credentials via PGPASSWORD)."""
    cmd = [
        pg_dump_bin,
        "--format=custom",
        "--no-owner",
        "--no-privileges",
        f"--file={output_path}",
    ]
    if pg_info.get("host"):
        cmd.append(f"--host={pg_info['host']}")
    if pg_info.get("port"):
        cmd.append(f"--port={pg_info['port']}")
    if pg_info.get("username"):
        cmd.append(f"--username={pg_info['username']}")
    if schema:
        if not SCHEMA_NAME_RE.fullmatch(schema):
            raise BackupError("Schema must be a valid PostgreSQL identifier.")
        cmd.append(f"--schema={schema}")
    cmd.append(f"--dbname={pg_info['database']}")

    env = os.environ.copy()
    if pg_info.get("password") is not None:
        env["PGPASSWORD"] = pg_info["password"]
    if pg_info.get("sslmode") and "PGSSLMODE" not in env:
        env["PGSSLMODE"] = str(pg_info["sslmode"])

    return cmd, env


def products_upload_dir(upload_dir):
    """Return the resolved product photos directory inside ``upload_dir``."""
    return Path(upload_dir) / "products"


def validate_upload_dir(upload_dir):
    """Validate that ``upload_dir`` and its ``products`` subdir are directories if present."""
    upload_root = Path(upload_dir)
    if upload_root.exists() and not upload_root.is_dir():
        raise BackupError(f"Upload directory '{upload_root}' is not a directory.")
    products_dir = products_upload_dir(upload_root)
    if products_dir.exists() and not products_dir.is_dir():
        raise BackupError(f"Product photo directory '{products_dir}' is not a directory.")
    return products_dir


def archive_product_photos(upload_dir, archive_path, now=None):
    """Write a compressed .tar.gz archive of ``<upload_dir>/products``."""
    products_dir = validate_upload_dir(upload_dir)
    photo_count = 0
    mtime = int((now or datetime.now(timezone.utc)).timestamp())

    try:
        with tarfile.open(archive_path, "w:gz") as tar:
            root_info = tarfile.TarInfo("products")
            root_info.type = tarfile.DIRTYPE
            root_info.mode = 0o755
            root_info.mtime = mtime
            tar.addfile(root_info)

            if products_dir.is_dir():
                for entry in sorted(products_dir.rglob("*")):
                    if entry.is_symlink():
                        continue
                    if entry.name.startswith(".") and entry.name.endswith(".tmp"):
                        continue
                    arcname = (Path("products") / entry.relative_to(products_dir)).as_posix()
                    tar.add(entry, arcname=arcname, recursive=False)
                    if entry.is_file():
                        photo_count += 1
    except (OSError, tarfile.TarError) as error:
        raise BackupError(f"Could not archive product photos: {error}") from error

    return photo_count


def prune_old_backups(output_dir, keep_days, now=None):
    """Delete expired buddy_backup_*.dump and buddy_photos_*.tar.gz files."""
    if keep_days <= 0:
        return []

    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=keep_days)
    cutoff_ts = cutoff.timestamp()
    out = Path(output_dir)
    candidates = sorted(
        [*out.glob("buddy_backup_*.dump"), *out.glob("buddy_photos_*.tar.gz")]
    )
    removed = []
    for candidate in candidates:
        if not candidate.is_file():
            continue
        if candidate.stat().st_mtime < cutoff_ts:
            candidate.unlink()
            removed.append(candidate)
    return removed


def _next_backup_paths(output_dir, stamp, include_photos=False):
    suffix = ""
    index = 0
    while True:
        db_candidate = output_dir / f"buddy_backup_{stamp}{suffix}.dump"
        photos_candidate = (
            output_dir / f"buddy_photos_{stamp}{suffix}.tar.gz"
            if include_photos
            else None
        )
        db_free = not db_candidate.exists()
        photos_free = photos_candidate is None or not photos_candidate.exists()
        if db_free and photos_free:
            return db_candidate, photos_candidate
        index += 1
        suffix = f"_{index}"


def run_backup(
    database_url,
    output_dir,
    keep_days=DEFAULT_KEEP_DAYS,
    pg_dump_bin="pg_dump",
    schema=None,
    upload_dir=None,
    now=None,
):
    """Run pg_dump (and optional product photo archive) atomically and prune old files."""
    if keep_days < 0:
        raise BackupError("--keep-days must be 0 or greater.")

    pg_info = parse_postgres_url(database_url)
    has_upload_dir = upload_dir is not None and bool(str(upload_dir).strip())
    if has_upload_dir:
        validate_upload_dir(upload_dir)

    target_dir = Path(output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    timestamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    final_path, photos_final_path = _next_backup_paths(
        target_dir,
        timestamp.strftime("%Y%m%dT%H%M%SZ"),
        include_photos=has_upload_dir,
    )
    tmp_path = final_path.with_name(f"{final_path.name}.tmp")
    photos_tmp_path = (
        photos_final_path.with_name(f"{photos_final_path.name}.tmp")
        if photos_final_path is not None
        else None
    )

    cmd, env = build_pg_dump_command(
        pg_info,
        tmp_path,
        pg_dump_bin=pg_dump_bin,
        schema=schema or None,
    )

    try:
        result = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as error:
        tmp_path.unlink(missing_ok=True)
        raise BackupError(
            f"pg_dump executable '{pg_dump_bin}' was not found on PATH."
        ) from error
    except OSError as error:
        tmp_path.unlink(missing_ok=True)
        raise BackupError(f"Could not start pg_dump: {error}") from error

    if result.returncode != 0:
        tmp_path.unlink(missing_ok=True)
        stderr = _sanitize_error_output(result.stderr, secret=pg_info.get("password"))
        detail = f": {stderr}" if stderr else ""
        raise BackupError(f"pg_dump exited with status {result.returncode}{detail}")

    if not tmp_path.exists() or tmp_path.stat().st_size == 0:
        tmp_path.unlink(missing_ok=True)
        raise BackupError("pg_dump finished without writing backup data.")

    photo_count = 0
    if photos_tmp_path is not None:
        try:
            photo_count = archive_product_photos(upload_dir, photos_tmp_path, now=now)
            if not photos_tmp_path.exists() or photos_tmp_path.stat().st_size == 0:
                raise BackupError("Product photo archive was empty.")
        except Exception:
            tmp_path.unlink(missing_ok=True)
            photos_tmp_path.unlink(missing_ok=True)
            raise

    tmp_path.replace(final_path)
    if photos_tmp_path is not None and photos_final_path is not None:
        photos_tmp_path.replace(photos_final_path)

    pruned = prune_old_backups(target_dir, keep_days, now=now)
    return {
        "backup_path": final_path,
        "size_bytes": final_path.stat().st_size,
        "photos_backup_path": photos_final_path,
        "photos_size_bytes": photos_final_path.stat().st_size if photos_final_path else 0,
        "photo_count": photo_count,
        "pruned_paths": pruned,
    }


def build_parser():
    parser = argparse.ArgumentParser(
        description="Create compressed backups of Buddy's PostgreSQL database and product photos."
    )
    parser.add_argument(
        "--output-dir",
        default=os.getenv("BUDDY_BACKUP_DIR", "").strip() or DEFAULT_BACKUP_DIR,
        help="Directory where backup archives will be stored (default: backups).",
    )
    parser.add_argument(
        "--upload-dir",
        default=os.getenv("BUDDY_UPLOAD_DIR", "").strip() or DEFAULT_UPLOAD_DIR,
        help="Directory containing Buddy's uploaded product photos (default: BUDDY_UPLOAD_DIR or uploads).",
    )
    parser.add_argument(
        "--keep-days",
        type=int,
        default=DEFAULT_KEEP_DAYS,
        help="Delete backup files older than N days after a successful backup (0 keeps all).",
    )
    parser.add_argument(
        "--pg-dump-bin",
        default="pg_dump",
        help="Path to the pg_dump binary (default: pg_dump).",
    )
    parser.add_argument(
        "--schema",
        default=os.getenv("BUDDY_DB_SCHEMA", "").strip() or None,
        help="Optional single schema to dump (defaults to BUDDY_DB_SCHEMA if set, else full database).",
    )
    return parser


def main(argv=None):
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    database_url = os.getenv("DATABASE_URL", "")
    try:
        summary = run_backup(
            database_url=database_url,
            output_dir=Path(args.output_dir),
            keep_days=args.keep_days,
            pg_dump_bin=args.pg_dump_bin,
            schema=args.schema,
            upload_dir=Path(args.upload_dir),
        )
    except BackupError as error:
        print(f"Backup failed: {error}", file=sys.stderr)
        return 1

    photo_note = ""
    if summary["photos_backup_path"] is not None:
        photo_note = (
            f"; product photos written: {summary['photos_backup_path']} "
            f"({summary['photo_count']} file(s), {summary['photos_size_bytes']} bytes)"
        )
    print(
        f"Backup written: {summary['backup_path']} "
        f"({summary['size_bytes']} bytes{photo_note}, pruned {len(summary['pruned_paths'])} old file(s))."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
