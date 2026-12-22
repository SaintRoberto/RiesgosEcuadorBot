"""Respaldo y migración explícita para el piloto. No reinicia procesos ni cambia el proxy."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from app.config import get_settings
from app.database import engine
from app.routes.flujos import _admin_telegram_user_ids


def preparar(destino):
    cfg = get_settings()
    if not (
        cfg.barridos_async
        and cfg.barridos_piloto
        and cfg.telegram_bot_token
        and _admin_telegram_user_ids()
    ):
        raise SystemExit(
            "Revisar BARRIDOS_ASYNC, BARRIDOS_PILOTO, token y administradores."
        )
    if not all(shutil.which(p) for p in ("pg_dump", "pg_restore")):
        raise SystemExit("Se necesitan pg_dump y pg_restore en PATH.")
    with engine.connect() as db:
        if db.scalars(text("SELECT version_num FROM alembic_version")).all() != [
            "20260903_0013"
        ]:
            raise SystemExit("Esquema diferente a 0013. No se aplicaron cambios.")
        if db.scalar(
            text(
                "SELECT count(*) FROM pg_tables WHERE schemaname=current_schema() AND left(tablename,7)='sitbot_'"
            )
        ):
            raise SystemExit("Ya existen tablas sitbot_. Revisar la base.")
        # Obtener la configuración efectiva de la conexión, sin incluir la clave en argv.
        conn = db.connection.driver_connection
        params = conn.info.get_parameters()
        params.update(
            dbname=conn.info.dbname,
            user=conn.info.user,
            host=conn.info.host,
            port=str(conn.info.port),
        )
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("PG")
            and k not in ("DATABASE_URL", "TELEGRAM_BOT_TOKEN")
        }
        for k in (
            "user",
            "host",
            "port",
            "dbname",
            "sslmode",
            "sslrootcert",
            "sslcert",
            "sslkey",
            "options",
            "passfile",
            "service",
            "hostaddr",
        ):
            if params.get(k):
                env["PGDATABASE" if k == "dbname" else "PG" + k.upper()] = params[k]
        if conn.info.password:
            env["PGPASSWORD"] = conn.info.password
        tam = db.scalar(text("SELECT pg_database_size(current_database())"))
    destino.mkdir(mode=0o700, parents=True, exist_ok=True)
    if shutil.disk_usage(destino).free < tam + (512 << 20):
        raise SystemExit("Espacio insuficiente para respaldar la base completa.")
    with tempfile.NamedTemporaryFile(
        dir=destino, delete=False, prefix="sitbot-", suffix=".partial"
    ) as fp:
        path = Path(fp.name)
        subprocess.run(
            ["pg_dump", "-w", "-Fc", "--lock-wait-timeout=5s"],
            env=env,
            stdout=fp,
            check=True,
        )
    subprocess.run(["pg_restore", "-f", os.devnull, str(path)], env=env, check=True)
    path = path.rename(path.with_suffix(".dump"))
    print("Archivo de respaldo leído correctamente", path, flush=True)
    os.environ["PGOPTIONS"] = "-c lock_timeout=5s"
    command.upgrade(Config("alembic.ini"), "20261222_0014")
    with engine.connect() as db:
        if (
            db.scalar(text("SELECT version_num FROM alembic_version"))
            != "20261222_0014"
        ):
            raise SystemExit("Revisar alembic current.")
    print("PILOTO PREPARADO. API y worker aún sin iniciar.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--respaldar-y-migrar", type=Path, required=True)
    preparar(parser.parse_args().respaldar_y_migrar)
