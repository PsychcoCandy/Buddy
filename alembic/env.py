"""Alembic environment configuration for Buddy."""

from logging.config import fileConfig
import os
import re

from alembic import context
from dotenv import load_dotenv
from sqlalchemy import engine_from_config, pool

load_dotenv()

from database import db  # noqa: E402

config = context.config

if config.config_file_name is not None and not config.attributes.get("skip_logging_config"):
    fileConfig(config.config_file_name)

target_metadata = db.metadata


def _get_url():
    x_args = context.get_x_argument(as_dictionary=True)
    if x_args.get("url"):
        return x_args["url"]
    configured = config.get_main_option("sqlalchemy.url")
    if configured:
        return configured
    env_url = os.getenv("DATABASE_URL", "").strip()
    if not env_url:
        raise RuntimeError(
            "Set DATABASE_URL in the environment or pass -x url=... to run Alembic."
        )
    return env_url


def _get_schema():
    schema = os.getenv("BUDDY_DB_SCHEMA", "").strip()
    if not schema:
        return None
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", schema):
        raise RuntimeError("BUDDY_DB_SCHEMA must be a valid PostgreSQL identifier.")
    return schema


def run_migrations_offline():
    url = _get_url()
    schema = _get_schema()
    kwargs = {
        "url": url,
        "target_metadata": target_metadata,
        "literal_binds": True,
        "compare_type": True,
        "dialect_opts": {"paramstyle": "named"},
    }
    if schema:
        kwargs["version_table_schema"] = schema
        kwargs["include_schemas"] = True
    context.configure(**kwargs)

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    schema = _get_schema()
    connectable = config.attributes.get("connection")

    if connectable is not None:
        cfg_kwargs = {
            "connection": connectable,
            "target_metadata": target_metadata,
            "compare_type": True,
        }
        if schema:
            cfg_kwargs["version_table_schema"] = schema
            cfg_kwargs["include_schemas"] = True
        context.configure(**cfg_kwargs)
        with context.begin_transaction():
            context.run_migrations()
        return

    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _get_url()
    engine = engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    try:
        with engine.connect() as connection:
            if schema and connection.dialect.name == "postgresql":
                connection = connection.execution_options(
                    schema_translate_map={None: schema}
                )
            cfg_kwargs = {
                "connection": connection,
                "target_metadata": target_metadata,
                "compare_type": True,
            }
            if schema and connection.dialect.name == "postgresql":
                cfg_kwargs["version_table_schema"] = schema
                cfg_kwargs["include_schemas"] = True
            context.configure(**cfg_kwargs)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
