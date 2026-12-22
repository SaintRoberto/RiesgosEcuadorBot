"""Esquema sintético de pruebas sin datos operativos ni credenciales de Telegram."""

from sqlalchemy import text

from app.database import Base, engine
from app.models import TelegramContacto

if (
    engine.url.host not in ("localhost", "127.0.0.1")
    or engine.url.database != "sitbot_test"
):
    raise SystemExit("Se requiere la base local vacía sitbot_test")
with engine.begin() as db:
    if db.scalar(text("SELECT count(*) FROM pg_tables WHERE schemaname='public'")):
        raise SystemExit("Solo se admite una base de prueba vacía")
    TelegramContacto.__table__.create(db)
    db.execute(
        text("""ALTER TABLE telegram_contactos ALTER COLUMN chat_id DROP NOT NULL,
                   ALTER COLUMN telegram_user_id DROP NOT NULL""")
    )
    db.execute(
        text(
            "CREATE UNIQUE INDEX uq_telegram_contactos_user ON telegram_contactos(telegram_user_id)"
        )
    )
    db.execute(
        text(
            "CREATE UNIQUE INDEX uq_telegram_contactos_chat ON telegram_contactos(chat_id)"
        )
    )
    Base.metadata.create_all(db)
