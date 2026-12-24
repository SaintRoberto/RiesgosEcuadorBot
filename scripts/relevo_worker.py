"""Reinicio controlado de la V2 en modo piloto desde su propio directorio."""

import argparse
import os
import select
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from sqlalchemy import text

from app.worker import engine, get_telegram_sender, settings


def procesos():
    result = []
    for p in Path("/proc").glob("[0-9]*"):
        try:
            if (p / "cwd").resolve() != Path.cwd():
                continue
            args = (p / "cmdline").read_bytes().strip(b"\0").split(b"\0")
            if args[1:] == [b"-m", b"app.worker"] and os.path.samefile(
                p / "exe", sys.executable
            ):
                result.append(int(p.name))
        except (OSError, RuntimeError):
            continue
    return result


def candado():
    with engine.connect() as db:
        return db.scalar(
            text("""SELECT EXISTS (SELECT FROM pg_locks WHERE locktype='advisory'
            AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
            AND classid=0 AND objid=41006822 AND objsubid=1 AND granted)""")
        )


def arrancar():
    subprocess.run(
        ["screen", "-dmS", "SitBot-Worker", sys.executable, "-m", "app.worker"],
        check=True,
    )
    for _ in range(60):
        time.sleep(0.25)
        if len(procesos()) == 1 and candado():
            time.sleep(1)
            if len(procesos()) == 1 and candado():
                print("Worker activo. PID", procesos()[0])
                return True
    return False


def habilitar_general():
    from dotenv import dotenv_values, set_key
    from app.config import Settings

    archivo = Path(".env")
    clave = "BARRIDOS_GENERAL_PERMANENTE"
    if not archivo.is_file() or archivo.is_symlink():
        raise SystemExit("Se requiere el .env local de SitBot-v2.")
    with engine.connect() as db:
        if db.scalar(text("""SELECT EXISTS (
            SELECT FROM sitbot_salida s JOIN telegram_barridos b ON b.id=s.barrido
            WHERE s.estado IN ('pendiente','enviando') AND b.codigo ~ '^GENERAL-TG-[0-9]{8}-[0-9]{2}$'
        )""")):
            raise SystemExit("Hay un barrido con clave diaria pendiente. Termine ese envío antes del cambio.")
    if dotenv_values(archivo).get(clave) != "true":
        set_key(str(archivo), clave, "true", quote_mode="never")
    if not Settings().barridos_general_permanente:
        raise SystemExit("Revise BARRIDOS_GENERAL_PERMANENTE en el entorno. Sin reinicio.")


def main(permanente=False):
    if (
        not settings.barridos_async
        or not settings.barridos_piloto
        or not shutil.which("screen")
    ):
        raise SystemExit(
            "Revisar screen, BARRIDOS_ASYNC y BARRIDOS_PILOTO. Sin reinicio."
        )
    get_telegram_sender()
    with engine.connect() as db:
        if (
            db.scalar(text("SELECT version_num FROM alembic_version"))
            != "20261222_0014"
        ):
            raise SystemExit("Versión de base inesperada. Sin reinicio.")
    actuales = procesos()
    if len(actuales) != 1 or not candado():
        raise SystemExit(
            "No se encontró un único worker local con candado. Sin reinicio."
        )
    if permanente:
        habilitar_general()
    pid = actuales[0]
    print("Esperando el cierre normal del worker", pid, flush=True)
    fd = os.pidfd_open(pid)
    try:
        if procesos() != [pid]:
            raise SystemExit("Cambió el proceso. Sin reinicio.")
        espera = select.poll()
        espera.register(fd, select.POLLIN)
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        if not espera.poll(90000):
            raise SystemExit("El worker sigue cerrando. No se ha forzado su salida.")
    finally:
        os.close(fd)
    if procesos() or candado():
        raise SystemExit("Otro proceso tomó el control. Sin arranque duplicado.")
    if not arrancar():
        raise SystemExit(
            "Verificar screen -ls y la conexión a PostgreSQL. No se confirmó el arranque."
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--general-permanente", action="store_true")
    permanente = parser.parse_args().general_permanente
    main(permanente)
    if permanente:
        print("Menú general permanente habilitado. Abra /barridos en privado.")
