"""Single migration owner using shared settings, engine setup, and metadata."""

from alembic import context
from sqlalchemy.exc import SQLAlchemyError

from shared.config import get_settings
from shared.database import create_database_engine, get_test_database_settings
from shared.models import Base

config = context.config
target_metadata = Base.metadata


def run_migrations(connection):
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    # Offline SQL needs a dialect, not credentials or a live database.
    context.configure(
        dialect_name="postgresql",
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    supplied_connection = config.attributes.get("connection")
    if supplied_connection is not None:
        run_migrations(supplied_connection)
    else:
        target = context.get_x_argument(as_dictionary=True).get("target", "development")
        if target not in {"development", "test"}:
            raise ValueError("Migration target must be development or test")
        settings = get_test_database_settings() if target == "test" else get_settings()
        engine = create_database_engine(settings, direct=True)
        try:
            with engine.connect() as connection:
                run_migrations(connection)
        except SQLAlchemyError:
            raise RuntimeError("Migration failed; check database availability and schema state") from None
        finally:
            engine.dispose()
