from logging.config import fileConfig
from sqlalchemy import engine_from_config, pool
from alembic import context
import sys
import os

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.config import settings
from app.core.database import Base
from app import models  # noqa: F401 - registra los modelos en Base.metadata

config = context.config

# Permitir override de la URL via variable de entorno NEON_DATABASE_URL.
# Si existe, se usa esa (por ej. para migrar la base de Neon).
# Si no, se usa la del .env (base local).
_db_url = os.environ.get("NEON_DATABASE_URL") or settings.DATABASE_URL
config.set_main_option("sqlalchemy.url", _db_url)

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

POSTGIS_TABLES = {"spatial_ref_sys", "geography_columns", "geometry_columns", "raster_columns", "raster_overviews"}


def include_object(object, name, type_, reflected, compare_to):
    if type_ == "table" and name in POSTGIS_TABLES:
        return False
    return True



def _walk_review_history_include_object(existing=None):
    """Protect the explicitly managed review history table."""

    def include_object(obj, name, type_, reflected, compare_to):
        if (
            type_ == "table"
            and name == "walk_early_review_events"
            and getattr(obj, "schema", None) in (None, "public")
            and reflected
            and compare_to is None
        ):
            return False

        if existing is not None:
            return existing(
                obj, name, type_, reflected, compare_to
            )

        return True

    return include_object


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        include_object=_walk_review_history_include_object(include_object),
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            include_object=_walk_review_history_include_object(include_object),
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()