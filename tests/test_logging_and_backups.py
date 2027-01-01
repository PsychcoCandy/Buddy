"""Tests for exception logging, PII redaction, request IDs, and pg_dump backups."""

from datetime import datetime, timedelta, timezone
import logging
import os
import re
from pathlib import Path
import sys
import tarfile

import pytest
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from database import Customer, Order, OrderItem, Product, Shop, db
import web_app
from web_app import log_caught_exception

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import backup_db  # noqa: E402


def _seed_order_for_alpha(app, order_number=9101):
    with app.app_context():
        shop = Shop.query.filter_by(subdomain="alpha").one()
        product = Product.query.filter_by(shop_id=shop.id).one()
        customer = Customer(
            shop_id=shop.id,
            name="Log Test Customer",
            phone="9876509101",
            created_at=datetime.now(timezone.utc),
        )
        db.session.add(customer)
        db.session.flush()
        order = Order(
            order_number=order_number,
            shop_id=shop.id,
            customer_id=customer.id,
            customer_name="Log Test Customer",
            fulfillment_type="pickup",
            status="Confirmed",
            total=product.price,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db.session.add(order)
        db.session.flush()
        db.session.add(
            OrderItem(
                order_id=order.id,
                product_id=product.id,
                product_name=product.name,
                quantity_grams=1000,
                unit_price=product.price,
                line_total=product.price,
            )
        )
        db.session.commit()
        return order.id


def test_caught_db_error_at_checkout_logs_traceback_request_id_and_scrubs_pii(
    app, client, monkeypatch, caplog, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    checkout_page = client.get("/shop/alpha/checkout")
    assert checkout_page.status_code == 200
    checkout_key = re.search(
        rb'name="checkout_key"\s+value="([^"]+)"', checkout_page.data
    ).group(1).decode("utf-8")
    quoted_fp = re.search(
        rb'name="quoted_price_fingerprint"\s+value="([^"]+)"', checkout_page.data
    ).group(1).decode("utf-8")

    def fail_order_number(_shop_id):
        raise IntegrityError(
            "INSERT INTO customers (shop_id, name, phone) VALUES (?, ?, ?)",
            ("alpha", "Ravi", "9876543210"),
            Exception(
                "DETAIL: Key (phone, address)=(+919876543210, '42 Secret Lane, Indiranagar') blocked"
            ),
        )

    monkeypatch.setattr("web_app.get_next_order_number", fail_order_number)

    with caplog.at_level(logging.ERROR, logger=app.logger.name):
        response = client.post(
            "/shop/alpha/place-order",
            data={
                "csrf_token": public_csrf_token,
                "checkout_key": checkout_key,
                "quoted_price_fingerprint": quoted_fp,
                "name": "Ravi Kumar",
                "phone": "+91 98765 43210",
                "fulfillment_type": "delivery",
                "delivery_address": "42 Secret Lane, Indiranagar",
            },
        )

    assert response.status_code == 500
    request_id = response.headers.get("X-Request-ID")
    assert request_id and re.fullmatch(r"[0-9a-f]{16}", request_id)
    assert f"Request ID: <code>{request_id}</code>".encode("utf-8") in response.data

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert f"[request_id={request_id}]" in logged
    assert "Traceback (most recent call last):" in logged
    assert "IntegrityError" in logged
    assert "9876543210" not in logged
    assert "98765 43210" not in logged
    assert "42 Secret Lane" not in logged
    assert "Indiranagar" not in logged


def test_caught_db_error_at_add_to_cart_logs_and_shows_request_id(
    app, client, monkeypatch, caplog, shop_ids, public_csrf_token
):
    _, product_id = shop_ids
    client.get("/shop/alpha/menu")

    def fail_flush():
        raise SQLAlchemyError("simulated flush failure for cart item")

    monkeypatch.setattr(db.session, "flush", fail_flush)

    with caplog.at_level(logging.ERROR, logger=app.logger.name):
        response = client.post(
            "/shop/alpha/add-to-cart",
            data={
                "csrf_token": public_csrf_token,
                "product_id": str(product_id),
                "quantity": "500",
                "cart_revision": "0",
            },
        )

    assert response.status_code == 500
    request_id = response.headers.get("X-Request-ID")
    assert request_id
    assert f"Request ID: <code>{request_id}</code>".encode("utf-8") in response.data
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert f"[request_id={request_id}]" in logged
    assert "Traceback (most recent call last):" in logged
    assert "SQLAlchemyError" in logged


def test_caught_db_error_at_status_update_logs_and_returns_500(
    app, client, login, monkeypatch, caplog
):
    order_id = _seed_order_for_alpha(app, order_number=9102)
    login()
    assert client.get("/current-orders").status_code == 200
    with client.session_transaction() as sess:
        csrf_token = sess["csrf_token"]

    def fail_commit():
        raise SQLAlchemyError("simulated status commit error")

    monkeypatch.setattr(db.session, "commit", fail_commit)

    with caplog.at_level(logging.ERROR, logger=app.logger.name):
        response = client.post(
            "/update-status",
            data={
                "csrf_token": csrf_token,
                "order_number": "9102",
                "status": "Preparing",
            },
        )

    assert response.status_code == 500
    request_id = response.headers.get("X-Request-ID")
    assert request_id
    assert f"Request ID: <code>{request_id}</code>".encode("utf-8") in response.data
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert f"[request_id={request_id}]" in logged
    assert "Traceback (most recent call last):" in logged
    assert "SQLAlchemyError" in logged
    with app.app_context():
        assert db.session.get(Order, order_id).status == "Confirmed"


def test_caught_db_error_at_product_create_keeps_form_and_logs_request_id(
    app, client, csrf_token, monkeypatch, caplog
):
    from database import User

    with app.app_context():
        owner = User.query.filter_by(role="owner").first()
    with client.session_transaction() as sess:
        sess["user_id"] = owner.id
        sess["csrf_token"] = csrf_token

    def fail_duplicate_check(*_args, **_kwargs):
        raise SQLAlchemyError("simulated product save failure")

    monkeypatch.setattr("web_app._find_duplicate_product_name", fail_duplicate_check)

    with caplog.at_level(logging.ERROR, logger=app.logger.name):
        response = client.post(
            "/products/new",
            data={
                "csrf_token": csrf_token,
                "name": "Country Cut",
                "category": "Chicken",
                "price": "260.00",
                "active": "1",
            },
        )

    assert response.status_code == 500
    request_id = response.headers.get("X-Request-ID")
    assert request_id
    assert f"Request ID: <code>{request_id}</code>".encode("utf-8") in response.data
    assert b"Country Cut" in response.data
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert f"[request_id={request_id}]" in logged
    assert "Traceback (most recent call last):" in logged


def test_unexpected_exception_returns_500_with_request_id_and_scrubs_password(
    app, client, csrf_token, monkeypatch, caplog
):
    secret_password = "MySuperSecretPassword99!"
    previous_propagate = app.config.get("PROPAGATE_EXCEPTIONS")
    app.config["PROPAGATE_EXCEPTIONS"] = False
    try:
        def boom(_email):
            raise RuntimeError(
                f"unexpected login boom with password={secret_password} phone=+919988776655"
            )

        monkeypatch.setattr("web_app.get_active_user_by_email", boom)

        with caplog.at_level(logging.ERROR, logger=app.logger.name):
            response = client.post(
                "/login",
                data={
                    "csrf_token": csrf_token,
                    "email": "staff@alpha.test",
                    "password": secret_password,
                },
            )
    finally:
        app.config["PROPAGATE_EXCEPTIONS"] = previous_propagate

    assert response.status_code == 500
    request_id = response.headers.get("X-Request-ID")
    assert request_id
    assert f"Request ID: <code>{request_id}</code>".encode("utf-8") in response.data
    assert secret_password.encode("utf-8") not in response.data

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert f"[request_id={request_id}]" in logged
    assert "Traceback (most recent call last):" in logged
    assert "RuntimeError" in logged
    assert secret_password not in logged
    assert "9988776655" not in logged


def test_sensitive_data_filter_preserves_all_digit_request_id_and_scrubs_secrets(
    app, caplog
):
    from flask import g

    with app.test_request_context("/shop/alpha/place-order", method="POST"):
        g.request_id = "0123456789012345"
        try:
            raise ValueError(
                "Error connecting postgresql+psycopg://buddy:SecretDbPass!@db/buddy "
                "for phone=9876543210 delivery_address='15 Palace Road'\n"
                "DETAIL: Key (phone)=(+91 98765-43210) duplicated"
            )
        except ValueError as err:
            with caplog.at_level(logging.ERROR, logger=app.logger.name):
                log_caught_exception("unit_test_scrub", err)

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "[request_id=0123456789012345]" in logged
    assert "SecretDbPass!" not in logged
    assert "9876543210" not in logged
    assert "98765-43210" not in logged
    assert "15 Palace Road" not in logged


def test_404_error_page_shows_request_id_and_hides_staff_nav_on_customer_path(
    client, login
):
    login()
    response = client.get("/shop/alpha/missing-route")
    assert response.status_code == 404
    request_id = response.headers.get("X-Request-ID")
    assert request_id
    assert f"Request ID: <code>{request_id}</code>".encode("utf-8") in response.data
    assert b"/dashboard" not in response.data
    assert b"/orders" not in response.data


def test_backup_script_runs_pg_dump_with_env_password_and_atomic_output(
    tmp_path, monkeypatch
):
    captured = {}

    def fake_run(cmd, env=None, capture_output=True, text=True, check=False):
        captured["cmd"] = cmd
        captured["env"] = env
        file_arg = next(arg for arg in cmd if arg.startswith("--file="))
        tmp_file = Path(file_arg.split("=", 1)[1])
        tmp_file.write_bytes(b"PGDMP-test-archive")
        return type("Result", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr(backup_db.subprocess, "run", fake_run)

    fixed_now = datetime(2026, 12, 30, 18, 0, 0, tzinfo=timezone.utc)
    result = backup_db.run_backup(
        "postgresql+psycopg://buddy_user:SuperSecret!@pg.internal:5433/buddy_db?sslmode=require",
        output_dir=tmp_path,
        keep_days=14,
        schema="public",
        now=fixed_now,
    )

    cmd = captured["cmd"]
    assert cmd[0] == "pg_dump"
    assert "--format=custom" in cmd
    assert "--no-owner" in cmd
    assert "--no-privileges" in cmd
    assert "--host=pg.internal" in cmd
    assert "--port=5433" in cmd
    assert "--username=buddy_user" in cmd
    assert "--schema=public" in cmd
    assert "--dbname=buddy_db" in cmd
    assert all("SuperSecret!" not in arg for arg in cmd)
    assert captured["env"]["PGPASSWORD"] == "SuperSecret!"
    assert captured["env"]["PGSSLMODE"] == "require"

    dump_path = result["backup_path"]
    assert dump_path.name == "buddy_backup_20261230T180000Z.dump"
    assert dump_path.read_bytes() == b"PGDMP-test-archive"
    assert not list(tmp_path.glob("*.tmp"))


def test_backup_script_prunes_old_dumps_only_after_success(tmp_path, monkeypatch):
    old_dump = tmp_path / "buddy_backup_20261201T000000Z.dump"
    recent_dump = tmp_path / "buddy_backup_20261225T000000Z.dump"
    unrelated_file = tmp_path / "notes.txt"
    old_dump.write_bytes(b"old")
    recent_dump.write_bytes(b"recent")
    unrelated_file.write_text("keep me", encoding="utf-8")

    fixed_now = datetime(2026, 12, 30, 18, 0, 0, tzinfo=timezone.utc)
    old_ts = (fixed_now - timedelta(days=29)).timestamp()
    recent_ts = (fixed_now - timedelta(days=5)).timestamp()
    os.utime(old_dump, (old_ts, old_ts))
    os.utime(recent_dump, (recent_ts, recent_ts))
    os.utime(unrelated_file, (old_ts, old_ts))

    def fake_run(cmd, **_kwargs):
        file_arg = next(arg for arg in cmd if arg.startswith("--file="))
        Path(file_arg.split("=", 1)[1]).write_bytes(b"fresh-dump")
        return type("Result", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr(backup_db.subprocess, "run", fake_run)

    result = backup_db.run_backup(
        "postgresql://buddy@localhost/buddy",
        output_dir=tmp_path,
        keep_days=14,
        now=fixed_now,
    )

    assert not old_dump.exists()
    assert recent_dump.exists()
    assert unrelated_file.exists()
    assert result["pruned_paths"] == [old_dump]


def test_backup_script_rejects_sqlite_and_cleans_tmp_on_pg_dump_failure(
    tmp_path, monkeypatch
):
    with pytest.raises(backup_db.BackupError, match="PostgreSQL"):
        backup_db.run_backup("sqlite:///local.db", output_dir=tmp_path)

    def fail_run(cmd, **_kwargs):
        file_arg = next(arg for arg in cmd if arg.startswith("--file="))
        Path(file_arg.split("=", 1)[1]).write_bytes(b"partial")
        return type(
            "Result",
            (),
            {"returncode": 2, "stderr": "auth failed for password SecretPwd", "stdout": ""},
        )()

    monkeypatch.setattr(backup_db.subprocess, "run", fail_run)

    with pytest.raises(backup_db.BackupError) as exc_info:
        backup_db.run_backup(
            "postgresql://buddy:SecretPwd@localhost/buddy",
            output_dir=tmp_path,
        )

    assert "SecretPwd" not in str(exc_info.value)
    assert not list(tmp_path.glob("*.tmp"))
    assert not list(tmp_path.glob("*.dump"))


def test_backup_script_archives_product_photos_and_prunes_old_photo_archives(
    tmp_path, monkeypatch
):
    out_dir = tmp_path / "backups"
    upload_dir = tmp_path / "uploads"
    products_dir = upload_dir / "products"
    products_dir.mkdir(parents=True)
    photo_a = products_dir / ("a" * 32 + ".jpg")
    photo_b = products_dir / ("b" * 32 + ".png")
    temp_upload = products_dir / ("." + "c" * 32 + ".png.123456.tmp")
    photo_a.write_bytes(b"fake-jpeg-bytes")
    photo_b.write_bytes(b"fake-png-bytes")
    temp_upload.write_bytes(b"in-flight-temp")

    out_dir.mkdir(parents=True)
    old_dump = out_dir / "buddy_backup_20261201T000000Z.dump"
    old_photos = out_dir / "buddy_photos_20261201T000000Z.tar.gz"
    recent_photos = out_dir / "buddy_photos_20261225T000000Z.tar.gz"
    unrelated_file = out_dir / "notes.txt"
    old_dump.write_bytes(b"old-dump")
    old_photos.write_bytes(b"old-photos")
    recent_photos.write_bytes(b"recent-photos")
    unrelated_file.write_text("keep me", encoding="utf-8")

    fixed_now = datetime(2026, 12, 30, 18, 0, 0, tzinfo=timezone.utc)
    old_ts = (fixed_now - timedelta(days=29)).timestamp()
    recent_ts = (fixed_now - timedelta(days=5)).timestamp()
    for p in (old_dump, old_photos, unrelated_file):
        os.utime(p, (old_ts, old_ts))
    os.utime(recent_photos, (recent_ts, recent_ts))

    def fake_run(cmd, **_kwargs):
        file_arg = next(arg for arg in cmd if arg.startswith("--file="))
        Path(file_arg.split("=", 1)[1]).write_bytes(b"PGDMP-with-photos")
        return type("Result", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr(backup_db.subprocess, "run", fake_run)

    result = backup_db.run_backup(
        "postgresql://buddy@localhost/buddy",
        output_dir=out_dir,
        keep_days=14,
        upload_dir=upload_dir,
        now=fixed_now,
    )

    assert result["backup_path"].name == "buddy_backup_20261230T180000Z.dump"
    photos_archive = result["photos_backup_path"]
    assert photos_archive is not None
    assert photos_archive.name == "buddy_photos_20261230T180000Z.tar.gz"
    assert result["photo_count"] == 2
    assert result["photos_size_bytes"] > 0

    with tarfile.open(photos_archive, "r:gz") as tar:
        names = tar.getnames()
        assert "products" in names
        assert f"products/{photo_a.name}" in names
        assert f"products/{photo_b.name}" in names
        assert all(".tmp" not in name for name in names)
        restore_dir = tmp_path / "restored_uploads"
        restore_dir.mkdir()
        tar.extractall(restore_dir, filter="data")

    assert (restore_dir / "products" / photo_a.name).read_bytes() == b"fake-jpeg-bytes"
    assert (restore_dir / "products" / photo_b.name).read_bytes() == b"fake-png-bytes"
    assert not old_dump.exists()
    assert not old_photos.exists()
    assert recent_photos.exists()
    assert unrelated_file.exists()
    assert set(result["pruned_paths"]) == {old_dump, old_photos}
    assert not list(out_dir.glob("*.tmp"))


def test_backup_script_cli_covers_upload_dir_env_empty_dir_and_cleans_on_failure(
    tmp_path, monkeypatch, capsys
):
    out_dir = tmp_path / "backups"
    upload_dir = tmp_path / "missing_uploads_yet"

    def fake_run(cmd, **_kwargs):
        file_arg = next(arg for arg in cmd if arg.startswith("--file="))
        Path(file_arg.split("=", 1)[1]).write_bytes(b"PGDMP-cli")
        return type("Result", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr(backup_db, "load_dotenv", lambda: None)
    monkeypatch.setenv("DATABASE_URL", "postgresql://buddy@localhost/buddy")
    monkeypatch.setenv("BUDDY_UPLOAD_DIR", str(upload_dir))
    monkeypatch.setattr(backup_db.subprocess, "run", fake_run)

    # Fresh deployment without an uploads directory still produces a valid empty products archive.
    assert backup_db.main(["--output-dir", str(out_dir), "--keep-days", "14"]) == 0
    stdout = capsys.readouterr().out
    assert "product photos written:" in stdout
    assert "0 file(s)" in stdout
    dumps = list(out_dir.glob("buddy_backup_*.dump"))
    photo_archives = list(out_dir.glob("buddy_photos_*.tar.gz"))
    assert len(dumps) == 1
    assert len(photo_archives) == 1
    with tarfile.open(photo_archives[0], "r:gz") as tar:
        assert tar.getnames() == ["products"]

    # If photo archiving fails after pg_dump succeeds, both .tmp files are removed and existing backups stay intact.
    def fail_archive(*_args, **_kwargs):
        raise backup_db.BackupError("disk full during tar")

    monkeypatch.setattr(backup_db, "archive_product_photos", fail_archive)
    assert backup_db.main(["--output-dir", str(out_dir), "--keep-days", "14"]) == 1
    assert len(list(out_dir.glob("buddy_backup_*.dump"))) == 1
    assert len(list(out_dir.glob("buddy_photos_*.tar.gz"))) == 1
    assert not list(out_dir.glob("*.tmp"))

    # A file path instead of a directory for upload_dir is rejected cleanly.
    bad_upload_path = tmp_path / "not_a_dir"
    bad_upload_path.write_text("oops", encoding="utf-8")
    with pytest.raises(backup_db.BackupError, match="not a directory"):
        backup_db.run_backup(
            "postgresql://buddy@localhost/buddy",
            output_dir=out_dir,
            upload_dir=bad_upload_path,
        )


def test_deployment_docs_cover_backup_scheduling_and_restore():
    docs = (Path(__file__).resolve().parent.parent / "DEPLOYMENT.md").read_text(
        encoding="utf-8"
    )
    assert "scripts/backup_db.py" in docs
    assert "cron" in docs
    assert "Task Scheduler" in docs
    assert "pg_restore" in docs
    assert "BUDDY_UPLOAD_DIR" in docs
    assert "--upload-dir" in docs
    assert "buddy_photos_" in docs
    assert "tar -tzf" in docs
    assert "tar -xzf" in docs
