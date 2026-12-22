"""Las entradas y las respuestas se confirman en PostgreSQL antes de salir."""

import json
import logging
import time

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import TelegramBarrido, TelegramInteraccion

log = logging.getLogger("uvicorn.error")


def recibir(db, update):
    inicio = time.monotonic()
    uid = update.get("update_id")
    if type(uid) is not int:
        raise HTTPException(422, "Falta update_id")
    msg = (
        update.get("message")
        or update.get("callback_query")
        or update.get("poll_answer")
        or {}
    )
    actor = (msg.get("from") or msg.get("user") or msg.get("chat") or {}).get("id", uid)
    nuevo = db.scalar(
        text("""INSERT INTO sitbot_entrada(update_id,actor,datos)
        VALUES (:id,:actor,CAST(:datos AS jsonb)) ON CONFLICT DO NOTHING RETURNING update_id"""),
        {"id": uid, "actor": actor, "datos": json.dumps(update)},
    )
    db.commit()
    log.info(
        "webhook db_ms=%.1f nuevo=%s",
        (time.monotonic() - inicio) * 1000,
        nuevo is not None,
    )
    return nuevo is not None


class Salida:
    """El manejador existente puede usar commit sobre savepoints sin publicar efectos parciales."""

    def __init__(self, db, uid):
        self.db, self.uid = db, uid

    def guardar(self, clase, chat_id, datos):
        self.db.execute(
            text("""INSERT INTO sitbot_salida(chat,clase,datos,update_id)
            VALUES (:chat,:clase,CAST(:datos AS jsonb),:uid)"""),
            dict(chat=chat_id, clase=clase, datos=json.dumps(datos), uid=self.uid),
        )
        return {"ok": True}

    def send_message(self, chat_id, **kwargs):
        return self.guardar("send_message", chat_id, kwargs)

    def send_poll(self, chat_id, **kwargs):
        return self.guardar("send_poll", chat_id, kwargs)

    def send_photo(self, chat_id, **kwargs):
        return self.guardar("send_photo", chat_id, kwargs)

    def answer_callback_query(self, callback_query_id):
        # Confirmado en el webhook, antes de la ejecución diferida.
        return {"ok": True}


def procesar(engine):
    from app.routes.flujos import procesar_update

    with engine.begin() as conn:
        row = conn.execute(
            text("""SELECT update_id,datos FROM sitbot_entrada t
            WHERE estado='pendiente' AND NOT EXISTS (
              SELECT FROM sitbot_salida s WHERE s.actor=t.actor AND s.estado='enviando' AND s.clase IN ('encuesta','alternativa'))
            AND NOT EXISTS (
              SELECT FROM sitbot_entrada a WHERE a.actor=t.actor AND a.estado='pendiente'
              AND a.update_id<t.update_id)
            ORDER BY update_id LIMIT 1 FOR UPDATE SKIP LOCKED""")
        ).first()
        if not row:
            return False
        error = None
        try:
            with (
                conn.begin_nested(),
                Session(
                    bind=conn,
                    expire_on_commit=False,
                    autoflush=False,
                    join_transaction_mode="create_savepoint",
                ) as db,
            ):
                procesar_update(row.datos, db, Salida(db, row.update_id))
                db.commit()
        except Exception as exc:
            error = type(exc).__name__
            log.error("entrada requiere revision tipo=%s", error)
        conn.execute(
            text("""UPDATE sitbot_entrada SET terminado=clock_timestamp(),error=:e,
            estado=CASE WHEN CAST(:e AS text) IS NULL THEN 'listo' ELSE 'revision' END,
            datos=CASE WHEN CAST(:e AS text) IS NULL THEN NULL ELSE datos END WHERE update_id=:id"""),
            dict(e=error, id=row.update_id),
        )
    return True


def lanzar(
    db, tipo, codigo, mensaje, fecha, contactos=None, usuario=None, *, piloto_id=None
):
    if get_settings().barridos_piloto and (
        not piloto_id
        or not contactos
        or len(contactos) != 1
        or codigo != "PILOTO"
        or contactos[0].chat_id != piloto_id
        or contactos[0].telegram_user_id != piloto_id
    ):
        raise HTTPException(409, "Solo se permite una prueba individual.")
    # Serializa dos pulsaciones simultáneas, incluso con varios procesos web.
    db.execute(text("SELECT pg_advisory_xact_lock(41006821)"))
    previo = db.scalar(
        text("""SELECT barrido FROM sitbot_salida WHERE barrido IS NOT NULL
        AND estado IN ('pendiente','enviando') LIMIT 1""")
    )
    if previo:
        raise HTTPException(409, f"Ya hay un barrido en curso. Barrido id: {previo}.")
    b = TelegramBarrido(
        tipo_monitoreo_alerta_id=tipo.id, codigo=codigo, mensaje=mensaje
    )
    db.add(b)
    db.flush()
    params = dict(b=b.id, fecha=fecha.isoformat(), usuario=usuario)
    filtro = ""
    if contactos is not None:
        filtro = "AND id=ANY(:ids)"
        params["ids"] = [c.id for c in contactos]
    if piloto_id is not None:
        filtro += " AND chat_id=:piloto AND telegram_user_id=:piloto"
        params["piloto"] = piloto_id
    total = db.execute(
        text(
            """INSERT INTO sitbot_salida
            (chat,actor,contacto,barrido,clase,datos)
        SELECT chat_id,telegram_user_id,id,:b,'saludo',
            jsonb_build_object('fecha',CAST(:fecha AS text),'usuario',CAST(:usuario AS bigint))
        FROM telegram_contactos WHERE activo AND telefono IS NOT NULL
        AND telegram_user_id<>0 AND chat_id<>0 """
            + filtro
        ),
        params,
    ).rowcount
    registros = []
    if contactos is not None:
        # Conserva IDs reales para el contrato del endpoint de solicitudes.
        if total != len(contactos):
            raise HTTPException(409, "Hay contactos sin Telegram vinculado.")
        for c in contactos:
            registro = TelegramInteraccion(
                contacto_id=c.id,
                tipo_interaccion="BARRIDO_COLA",
                usuario_id=usuario or c.usuario_id,
                codigo=codigo,
                mensaje=mensaje,
                parametros={"telefono": c.telefono, "barrido_id": b.id},
                estado="PENDIENTE",
            )
            registros.append(registro)
        db.add_all(registros)
        db.flush()
        db.execute(
            text("""UPDATE sitbot_salida s SET interaccion=i.id
            FROM telegram_interacciones i WHERE s.barrido=:b AND s.contacto=i.contacto_id
            AND i.tipo_interaccion='BARRIDO_COLA' AND i.parametros->>'barrido_id'=CAST(:b AS text)"""),
            {"b": b.id},
        )
    db.commit()
    return total, b, registros


def progreso(db):
    return db.execute(
        text("""SELECT barrido,estado,count(*) AS total,sum(intentos) AS intentos
        FROM sitbot_salida WHERE barrido=(SELECT max(barrido) FROM sitbot_salida)
        GROUP BY barrido,estado ORDER BY estado""")
    ).all()


def geografia(db, tipo, entidad, registro):
    if get_settings().barridos_async:
        db.flush()
        db.execute(
            text("""INSERT INTO sitbot_geo(tipo,registro,interaccion)
             VALUES (:t,:id,:i) ON CONFLICT(tipo,registro) DO UPDATE
             SET interaccion=excluded.interaccion,intentos=0,disponible=now()"""),
            dict(t=tipo, id=entidad.id, i=registro.id),
        )
