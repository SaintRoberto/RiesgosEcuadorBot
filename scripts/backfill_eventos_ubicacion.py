from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from sqlalchemy import or_, select

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.database import SessionLocal
from app.models import TelegramBarridoRespuesta, TelegramEvento
from app.ubicacion import esta_en_ecuador, resolver_ubicacion_administrativa


def _backfill_modelo(db, modelo, dry_run: bool) -> tuple[int, int, int]:
    """Devuelve (incompletos, actualizados, fuera_de_ecuador)."""
    registros = list(
        db.scalars(
            select(modelo)
            .where(or_(modelo.provincia.is_(None), modelo.canton.is_(None), modelo.parroquia.is_(None)))
            .order_by(modelo.id.desc())
        )
    )
    actualizados = 0
    fuera = 0
    for registro in registros:
        latitud = float(registro.latitud)
        longitud = float(registro.longitud)
        if not esta_en_ecuador(latitud, longitud):
            fuera += 1
            continue
        # resolver_ubicacion_administrativa ya respeta 1 req/s y cachea coordenadas repetidas.
        ubicacion = resolver_ubicacion_administrativa(latitud, longitud)
        if not (ubicacion["provincia"] or ubicacion["canton"] or ubicacion["parroquia"]):
            print(f"  {modelo.__tablename__} id={registro.id} ({latitud}, {longitud}): sin resultado")
            continue
        nuevo = (
            registro.provincia or ubicacion["provincia"],
            registro.canton or ubicacion["canton"],
            registro.parroquia or ubicacion["parroquia"],
        )
        print(f"  {modelo.__tablename__} id={registro.id} ({latitud}, {longitud}) -> {nuevo}")
        registro.provincia, registro.canton, registro.parroquia = nuevo
        actualizados += 1
        if not dry_run and actualizados % 10 == 0:
            db.commit()

    if dry_run:
        db.rollback()
    else:
        db.commit()
    return len(registros), actualizados, fuera


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Completa provincia, canton y parroquia faltantes en telegram_eventos y "
            "telegram_barrido_respuestas desde latitud/longitud."
        )
    )
    parser.add_argument("--dry-run", action="store_true", help="Muestra los cambios sin guardarlos.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)

    with SessionLocal() as db:
        for modelo in (TelegramEvento, TelegramBarridoRespuesta):
            print(f"{modelo.__tablename__}:")
            incompletos, actualizados, fuera = _backfill_modelo(db, modelo, args.dry_run)
            print(
                f"  incompletos={incompletos} actualizados={actualizados} "
                f"fuera_de_ecuador={fuera} pendientes={incompletos - actualizados - fuera}"
            )


if __name__ == "__main__":
    main()
