"""Un coordinador por base. Solo los envíos inequívocamente rechazados se reintentan."""

import json
import logging
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import text

from app import cola
from app.config import get_settings
from app.database import SessionLocal, engine
from app.models import (
    TelegramBarrido,
    TelegramBarridoRespuesta,
    TelegramContacto,
    TelegramEvento,
    TelegramInteraccion,
    TipoMonitoreoAlerta,
)
from app.routes import flujos as f
from app.telegram import TelegramDeliveryError, get_telegram_sender

log = logging.getLogger("sitbot")
detener = threading.Event()
settings = get_settings()

# Un solo consumidor con candado. El orden por chat se aplica a ambos turnos.
BASE_CHAT = """SELECT * FROM sitbot_salida s WHERE estado='pendiente'
AND barrido IS NULL AND disponible<=now() AND NOT EXISTS (
 SELECT FROM sitbot_salida a WHERE a.chat=s.chat AND a.id<s.id
 AND a.barrido IS NULL AND a.estado IN ('pendiente','enviando'))
"""
TURNO = " ORDER BY disponible,id LIMIT 1 FOR UPDATE SKIP LOCKED"
FIFO = BASE_CHAT + TURNO
PREGUNTAS = BASE_CHAT + " AND s.actor IS NOT NULL" + TURNO
MASIVO = """SELECT * FROM sitbot_salida s WHERE estado='pendiente'
AND barrido IS NOT NULL AND clase=:clase AND disponible<=now()
AND (NOT :piloto OR (EXISTS (
    SELECT FROM telegram_barridos b WHERE b.id=s.barrido AND
        (b.codigo=:autorizado OR (:permanente AND b.codigo ~ '^GENERAL-TG-P-[0-9a-f]{24}$'))))
    OR (s.chat=s.actor AND s.actor=ANY(CAST(:admins AS bigint[]))
    AND EXISTS (SELECT FROM telegram_barridos b WHERE b.id=s.barrido AND b.codigo='PILOTO')))
ORDER BY disponible,id LIMIT 1 FOR UPDATE SKIP LOCKED"""


def terminar(db, tarea, estado, error=None):
    db.execute(
        text("""UPDATE sitbot_salida SET estado=:estado,error=:error,fin=clock_timestamp(),
        datos=CASE WHEN :estado IN ('enviado','omitido') THEN NULL ELSE datos END WHERE id=:id"""),
        dict(estado=estado, error=error, id=tarea.id),
    )
    if tarea.interaccion and estado != "enviado":
        db.execute(
            text("""UPDATE telegram_interacciones SET estado='ERROR', mensaje_error=:e
            WHERE id=:id AND tipo_interaccion='BARRIDO_COLA'"""),
            dict(id=tarea.interaccion, e=error),
        )


def preparar(db, t):
    if not t.barrido:
        return t.clase, t.datos, None
    c = db.get(TelegramContacto, t.contacto)
    b = db.get(TelegramBarrido, t.barrido)
    if (
        not c
        or not c.activo
        or not c.telefono
        or c.chat_id != t.chat
        or c.telegram_user_id != t.actor
        or not b.activo
    ):
        return None
    tipo = db.get(TipoMonitoreoAlerta, b.tipo_monitoreo_alerta_id)
    if not tipo or not tipo.activo:
        return None
    # Evitar que una nueva campaña interrumpa un formulario en curso.
    activo = f._interaccion_barrido_activa_por_contacto(db, t.contacto)
    if activo and (activo.parametros or {}).get("paso") != f.PASO_BARRIDO_ENCUESTA:
        return None
    if f._interaccion_evento_activa_por_contacto(db, t.contacto):
        return None
    if t.clase == "saludo":
        return (
            "send_message",
            dict(text=f._mensaje_inicio_barrido(c, tipo, b), parse_mode="HTML"),
            None,
        )
    opciones = f._opciones_monitoreo_barrido_activas(db, tipo.id)
    if not opciones:
        return None
    params = dict(
        canal="TELEGRAM",
        flujo=f.FLUJO_REPORTE_BARRIDO,
        telefono=c.telefono,
        fecha_barrido=t.datos["fecha"],
        barrido_id=b.id,
        paso=f.PASO_BARRIDO_ENCUESTA,
        tipo_monitoreo_alerta=dict(id=tipo.id, descripcion=tipo.descripcion),
        opciones_monitoreo_barrido=[o.id for o in opciones],
    )
    info = dict(
        usuario_id=t.datos.get("usuario") or c.usuario_id,
        codigo=b.codigo,
        mensaje=b.mensaje,
        parametros=params,
        tipo_interaccion=f.TIPO_BARRIDO,
        estado="PROCESANDO",
    )
    if t.clase == "alternativa":
        lineas = [f.PREGUNTA_NIVEL_ALERTA] + [
            f"{i}) {v}" for i, v in enumerate(f._textos_opciones_monitoreo(opciones), 1)
        ]
        return "send_message", {"text": "\n".join(lineas)}, info
    return (
        "send_poll",
        dict(
            question=f.PREGUNTA_NIVEL_ALERTA,
            options=f._textos_opciones_monitoreo(opciones),
        ),
        info,
    )


def elegir_masivo(db):
    for clase in ("alternativa", "encuesta", "saludo"):
        t = db.execute(
            text(MASIVO),
            {
                "clase": clase,
                "piloto": settings.barridos_piloto,
                "autorizado": cola.codigo_general(),
                "permanente": settings.barridos_general_permanente,
                "admins": list(f._admin_telegram_user_ids())
                if settings.barridos_piloto
                else [],
            },
        ).first()
        if t:
            return t
    return None


def reservar(masivo=True, preferir_preguntas=True, turno_barrido=False):
    with SessionLocal.begin() as db:
        if db.scalar(
            text("SELECT hasta>clock_timestamp() FROM sitbot_limite WHERE id=1")
        ):
            return None
        t = elegir_masivo(db) if masivo and turno_barrido else None
        if t is None and preferir_preguntas:
            t = db.execute(text(PREGUNTAS)).first()
        if t is None:
            t = db.execute(text(FIFO)).first()
        if not t and masivo and not turno_barrido:
            t = elegir_masivo(db)
        if not t:
            return None
        preparado = preparar(db, t)
        if not preparado:
            terminar(db, t, "omitido", "inactivo_o_sin_opciones")
            # Una campaña con contactos no elegibles no debe monopolizar el turno.
            t = db.execute(text(PREGUNTAS)).first() or db.execute(text(FIFO)).first()
            if not t:
                return None
            preparado = preparar(db, t)
        db.execute(
            text(
                "UPDATE sitbot_salida SET estado='enviando',intentos=intentos+1 WHERE id=:id"
            ),
            {"id": t.id},
        )
        return t, preparado


def registrar_encuesta(db, t, info, result):
    if t.clase == "encuesta":
        info["parametros"]["poll_id"] = result["result"]["poll"]["id"]
    anterior = f._interaccion_barrido_activa_por_contacto(db, t.contacto)
    if anterior and (anterior.parametros or {}).get("paso") != f.PASO_BARRIDO_ENCUESTA:
        terminar(db, t, "incierto", "formulario_en_curso")
        return False
    if anterior and t.interaccion:
        anterior.estado = "ERROR"
        anterior.mensaje_error = "Encuesta anterior sustituida"
    elif anterior:
        registro = anterior
        for k, v in info.items():
            setattr(registro, k, v)
        registro.fecha_interaccion = db.scalar(text("select now()"))
    if t.interaccion:
        registro = db.get(TelegramInteraccion, t.interaccion)
        for k, v in info.items():
            setattr(registro, k, v)
    elif not anterior:
        registro = TelegramInteraccion(contacto_id=t.contacto, **info)
        db.add(registro)
    db.flush()
    db.execute(
        text("UPDATE sitbot_salida SET interaccion=:i WHERE id=:id"),
        dict(i=registro.id, id=t.id),
    )

    return True


def enviar(sender, item):
    t, (metodo, kwargs, info) = item
    try:
        respuesta = getattr(sender, metodo)(chat_id=t.chat, **kwargs)
    except TelegramDeliveryError as exc:
        with SessionLocal.begin() as db:
            # Si Telegram rechaza el formato de encuesta, conservar la alternativa numerada.
            if metodo == "send_poll" and exc.code == 400 and not exc.uncertain:
                lineas = [kwargs["question"]] + [
                    f"{i}) {v}" for i, v in enumerate(kwargs["options"], 1)
                ]
                if t.barrido:
                    db.execute(
                        text("""UPDATE sitbot_salida SET clase='alternativa',
                        estado='pendiente',intentos=0 WHERE id=:i"""),
                        {"i": t.id},
                    )
                else:
                    db.execute(
                        text("""UPDATE sitbot_salida SET clase='send_message',
                        datos=CAST(:d AS jsonb),estado='pendiente',intentos=0 WHERE id=:i"""),
                        {"d": json.dumps({"text": "\n".join(lineas)}), "i": t.id},
                    )
                return
            espera = max(exc.retry_after, 2 ** min(8, t.intentos), 1)
            if exc.code == 429:
                db.execute(
                    text("""UPDATE sitbot_limite SET hasta=greatest(hasta,
                    clock_timestamp()+:s*interval '1 second') WHERE id=1"""),
                    dict(s=espera),
                )
            if (
                not exc.uncertain
                and exc.code in (-1, 429)
                and t.intentos < settings.barridos_max_reintentos
            ):
                db.execute(
                    text("""UPDATE sitbot_salida SET estado='pendiente',error=:e,
                    disponible=clock_timestamp()+:s*interval '1 second' WHERE id=:id"""),
                    dict(id=t.id, e=str(exc.code), s=espera),
                )
            else:
                terminar(
                    db, t, "incierto" if exc.uncertain else "fallido", str(exc.code)
                )
        log.warning("salida clase=%s codigo=%s", t.clase, exc.code)
        return
    with SessionLocal.begin() as db:
        if t.clase == "saludo":
            db.execute(
                text("""UPDATE sitbot_salida SET clase='encuesta',estado='pendiente',
                disponible=clock_timestamp()+interval '1 second',intentos=0,error=NULL WHERE id=:id"""),
                {"id": t.id},
            )
        else:
            if info and not registrar_encuesta(db, t, info, respuesta):
                return
            terminar(db, t, "enviado")


def geo():
    with SessionLocal() as db:
        t = db.execute(
            text("""SELECT * FROM sitbot_geo WHERE disponible<=now()
            AND intentos<5 ORDER BY disponible LIMIT 1""")
        ).first()
        if not t:
            return False
        modelo = TelegramEvento if t.tipo == "evento" else TelegramBarridoRespuesta
        obj = db.get(modelo, t.registro)
        coords = (float(obj.latitud), float(obj.longitud)) if obj else None
    datos = f._resolver_ubicacion_administrativa(*coords) if coords else {}
    with SessionLocal.begin() as db:
        par = dict(t=t.tipo, r=t.registro)
        obj = db.get(modelo, t.registro, with_for_update=True)
        if obj and (
            not any(datos.values())
            or coords != (float(obj.latitud), float(obj.longitud))
        ):
            db.execute(
                text("""UPDATE sitbot_geo SET intentos=intentos+1,disponible=now()+interval '5 minutes'
                WHERE tipo=:t AND registro=:r"""),
                par,
            )
            return True
        if obj:
            for k, v in datos.items():
                if v and not getattr(obj, k):
                    setattr(obj, k, v)
            reg = db.get(TelegramInteraccion, t.interaccion)
            if reg and isinstance(reg.respuesta, dict):
                reg.respuesta = {**reg.respuesta, **datos}
        db.execute(text("DELETE FROM sitbot_geo WHERE tipo=:t AND registro=:r"), par)
    return True


def repetir(fn, pausa):
    while not detener.is_set():
        try:
            if not fn():
                detener.wait(pausa)
        except Exception as exc:
            log.error("worker tarea=%s error=%s", fn.__name__, type(exc).__name__)
            detener.wait(1)


def recuperar(db):
    # El proceso anterior pudo morir entre el POST y la confirmación local.
    db.execute(
        text("""UPDATE sitbot_salida SET estado='incierto',error='reinicio',
        fin=clock_timestamp() WHERE estado='enviando'""")
    )


def main():
    if not settings.barridos_async:
        raise SystemExit("BARRIDOS_ASYNC desactivado")
    logging.basicConfig(level=logging.INFO)
    sender = get_telegram_sender()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: detener.set())
    with engine.connect() as lock:
        if not lock.scalar(text("SELECT pg_try_advisory_lock(41006822)")):
            raise SystemExit("Ya hay un worker")
        recuperar(lock)
        lock.commit()
        with (
            ThreadPoolExecutor(5) as control,
            ThreadPoolExecutor(settings.barridos_concurrencia + 3) as pool,
        ):
            for _ in range(4):
                control.submit(repetir, lambda: cola.procesar(engine), 0.1)
            control.submit(repetir, geo, 1)
            vuelos = {}
            siguiente = 0
            proxima_salida = 0.0
            turno = 0
            try:
                while not detener.is_set():
                    for future in list(vuelos):
                        if future.done():
                            future.result()
                            del vuelos[future]
                    if len(vuelos) >= settings.barridos_concurrencia + 3:
                        detener.wait(0.01)
                        continue
                    # La sesión que posee el candado debe seguir viva.
                    if not lock.scalar(
                        text(
                            "SELECT EXISTS(SELECT FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory' AND objid=41006822)"
                        )
                    ):
                        raise RuntimeError("Worker perdió exclusividad")
                    lock.commit()
                    libre = (
                        max(time.monotonic(), proxima_salida) >= siguiente
                        and sum(vuelos.values()) < settings.barridos_concurrencia
                    )
                    # Un turno de cada cinco para la cabecera general, incluso con
                    # preguntas en espera. No saltarse una salida del mismo chat.
                    tarea = reservar(
                        libre,
                        preferir_preguntas=turno % 5 != 4,
                        turno_barrido=turno % 10 == 8,
                    )
                    if not tarea:
                        detener.wait(
                            max(0.001, min(0.05, siguiente - time.monotonic()))
                            if not libre
                            else 0.05
                        )
                        continue
                    masiva = bool(tarea[0].barrido)
                    # El trabajo SQL cuenta para el intervalo. No acumular crédito
                    # tras pausas ni emitir ráfagas para compensar retrasos.
                    restante = (
                        max(proxima_salida, siguiente if masiva else 0)
                        - time.monotonic()
                    )
                    if restante > 0:
                        detener.wait(restante)
                    vuelos[pool.submit(enviar, sender, tarea)] = masiva
                    proxima_salida = time.monotonic() + 1 / 29
                    turno += 1
                    if masiva:
                        siguiente = time.monotonic() + 1 / settings.barridos_por_segundo
            finally:
                detener.set()
                pool.shutdown(wait=True)
                control.shutdown(wait=True)
                lock.invalidate()


if __name__ == "__main__":
    main()
