import json
import secrets
import time
from threading import Lock
import logging
import re
import unicodedata
from zoneinfo import ZoneInfo
from decimal import Decimal
from datetime import date, datetime, timezone
from html import escape
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy import text as sql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import cola

from app.database import get_db
from app.config import get_settings
from app.models import (
    MonitoreoOpcion,
    MonitoreoRecomendacion,
    TelegramBarrido,
    TelegramBarridoRespuesta,
    TelegramInteraccion,
    TelegramContacto,
    TelegramEvento,
    TipoMonitoreoAlerta,
    TipoMonitoreoFlujo,
)
from app.schemas import (
    MonitoreoOpcionRespuesta,
    MonitoreoRecomendacionRespuesta,
    BarridoGuardadoRespuesta,
    BarridoRespuestaDetalle,
    BarridoResumenRespuesta,
    CrearBoletinRequest,
    CrearSeguimientoEventoRequest,
    EnvioFlujoRespuesta,
    EventoRespuesta,
    FotoEventoRespuesta,
    RegistrarBarridoRequest,
    ReporteAlertaEventoRespuesta,
    ReporteAlertaOpcionRespuesta,
    ReporteAlertaRespuesta,
    RegistroFlujoRespuesta,
    SolicitarBarridoRequest,
    TelegramWebhookRespuesta,
    TipoMonitoreoAlertaRespuesta,
    TipoMonitoreoFlujoRespuesta,
)
from app.telegram import TelegramDeliveryError, TelegramSender, get_optional_telegram_sender, get_telegram_sender
from app.ubicacion import (
    esta_en_ecuador as _esta_en_ecuador,
    resolver_ubicacion_administrativa as _resolver_ubicacion_administrativa,
)

router = APIRouter(prefix="/api/telegram", tags=["telegram"])

# Maximo de consultas a Nominatim por cada GET de reportes (limite de 1 req/s del servicio).
MAX_GEOCODIFICACIONES_POR_SOLICITUD = 5


def _completar_ubicacion_registro(
    registro: Any,
    cache: dict[tuple[float, float], dict[str, str | None]],
    presupuesto: list[int],
) -> bool:
    """Completa provincia/canton/parroquia desde lat/lon. Devuelve True si cambio el registro."""
    if registro.provincia and registro.canton and registro.parroquia:
        return False
    latitud = float(registro.latitud)
    longitud = float(registro.longitud)
    if not _esta_en_ecuador(latitud, longitud):
        return False
    cache_key = (latitud, longitud)
    ubicacion_admin = cache.get(cache_key)
    if ubicacion_admin is None:
        if presupuesto[0] <= 0:
            return False
        presupuesto[0] -= 1
        ubicacion_admin = _resolver_ubicacion_administrativa(latitud, longitud)
        cache[cache_key] = ubicacion_admin
    if not (ubicacion_admin["provincia"] or ubicacion_admin["canton"] or ubicacion_admin["parroquia"]):
        return False
    registro.provincia = registro.provincia or ubicacion_admin["provincia"]
    registro.canton = registro.canton or ubicacion_admin["canton"]
    registro.parroquia = registro.parroquia or ubicacion_admin["parroquia"]
    return True

TIPO_BOLETIN = "BOLETIN_DIARIO"
TIPO_BARRIDO = "BARRIDO_GAD"
TIPO_SEGUIMIENTO = "SEGUIMIENTO_EVENTO"
TIPO_REGISTRO_TELEFONO = "REGISTRO_TELEFONO"
TIPO_REPORTE_EVENTO = "REPORTE_EVENTO"
FLUJO_REPORTE_BARRIDO = "REPORTE_BARRIDO"
FLUJO_REPORTE_EVENTO = "REPORTE_EVENTO"
FLUJO_REPORTE_ALERTA = "REPORTE_ALERTA"
PASO_EVENTO_FOTO = "ESPERANDO_FOTO"
PASO_EVENTO_DESCRIPCION = "ESPERANDO_DESCRIPCION"
PASO_EVENTO_UBICACION = "ESPERANDO_UBICACION"
PASO_ALERTA_ENCUESTA = "ESPERANDO_ENCUESTA_ALERTA"
PASO_ALERTA_UBICACION = "ESPERANDO_UBICACION_ALERTA"
PASO_ALERTA_DESCRIPCION = "ESPERANDO_DESCRIPCION_ALERTA"
PASO_ALERTA_RIESGO_PERSONAS = "ESPERANDO_RIESGO_PERSONAS"
PASO_ALERTA_CANTIDAD_PERSONAS = "ESPERANDO_CANTIDAD_PERSONAS"
PASO_ALERTA_FOTO = "ESPERANDO_FOTO_ALERTA"
PASO_BARRIDO_ENCUESTA = "ESPERANDO_ENCUESTA_BARRIDO"
PASO_BARRIDO_UBICACION = "ESPERANDO_UBICACION_BARRIDO"
PASO_BARRIDO_DESCRIPCION = "ESPERANDO_DESCRIPCION_BARRIDO"
PASO_BARRIDO_RIESGO_PERSONAS = "ESPERANDO_RIESGO_PERSONAS_BARRIDO"
PASO_BARRIDO_CANTIDAD_PERSONAS = "ESPERANDO_CANTIDAD_PERSONAS_BARRIDO"
PASO_BARRIDO_FOTO = "ESPERANDO_FOTO_BARRIDO"
PATRON_TELEFONO = re.compile(r"^\+?\d{8,15}$")
PATRON_TELEFONO_EN_TEXTO = re.compile(r"\+?\d[\d\s().-]{6,}\d")
PATRON_CANTIDAD_PERSONAS = re.compile(r"^\d{1,6}$")
PATRON_EMOJI = re.compile(
    "["
    "\U0001f300-\U0001f5ff"
    "\U0001f600-\U0001f64f"
    "\U0001f680-\U0001f6ff"
    "\U0001f700-\U0001f77f"
    "\U0001f780-\U0001f7ff"
    "\U0001f800-\U0001f8ff"
    "\U0001f900-\U0001f9ff"
    "\U0001fa00-\U0001fa6f"
    "\U0001fa70-\U0001faff"
    "\u2600-\u27bf"
    "]"
)
MENSAJE_SELECCION_NIVEL_LLUVIA = (
    "Ubicacion recibida. Ahora seleccione el nivel de lluvia:\n\n"
    "1) Debil\n2) Moderado\n3) Fuerte\n4) Muy fuerte"
)
MENSAJE_SOLICITAR_UBICACION = (
    "Para registrar el barrido, active el GPS del celular y permita el acceso a ubicacion 📍 en Telegram. "
    "Luego presione Compartir ubicacion."
)
MENSAJE_SOLICITAR_UBICACION_EVENTO = (
    "Para registrar el evento, active el GPS del celular y permita el acceso a ubicacion 📍 en Telegram. "
    "Luego presione Compartir ubicacion."
)
MENSAJE_UBICACION_BARRIDO_REQUERIDA = (
    "Aun falta compartir la ubicacion 📍 del barrido. Active el GPS y use el boton Compartir ubicacion."
)
MENSAJE_UBICACION_EVENTO_REQUERIDA = (
    "Aun falta compartir la ubicacion 📍 del evento. Active el GPS y use el boton Compartir ubicacion."
)
OPCION_REPORTE_BARRIDO = "Reporte de barrido"
OPCION_REPORTE_EVENTO = "Reporte de evento"
MENSAJE_MENU_PRINCIPAL = (
    "Por favor seleccione el tipo de alerta que desea enviar a los organismos de gesti\u00f3n de riesgos "
    "y de primera respuesta:"
)
MENSAJE_ACCESO_NO_AUTORIZADO = (
    "Lo sentimos, el n\u00famero indicado no tiene el acceso autorizado para emitir alertas.\n"
    "\u00a1\u00a1Saludos cordiales!!"
)
CALLBACK_TIPO_ALERTA_PREFIX = "TIPO_ALERTA:"
CALLBACK_REPORTE_ALERTA_PREFIX = "REPORTE_ALERTA:"
CALLBACK_MENU_REPORTE_ALERTAS = "MENU_REPORTE_ALERTAS"
CALLBACK_MENU_REPORTE_BARRIDOS = "MENU_REPORTE_BARRIDOS"
CALLBACK_REPORTE_ALERTAS_PREFIX = "REPORTE_ALERTAS:"
CALLBACK_REPORTE_BARRIDOS_PREFIX = "REPORTE_BARRIDOS:"
CALLBACK_ALERTA_RIESGO_SI = "ALERTA_RIESGO:SI"
CALLBACK_ALERTA_RIESGO_NO = "ALERTA_RIESGO:NO"
CALLBACK_REPORTE_BARRIDO = "REPORTE_BARRIDO"
CALLBACK_REPORTE_EVENTO = "REPORTE_EVENTO"
MENSAJE_MENU_SCRIPTS = "Seleccione el Barrido que desea lanzar:"
CALLBACK_SCRIPT_ALERTA_PREFIX = "SCRIPT_ALERTA:"
CALLBACK_PILOTO = "SCRIPT_PILOTO:"
TIPO_ALERTA_LLUVIAS_ID = 6
TIPO_FLUJO_ALERTA = "ALERTA"
TIPO_FLUJO_BARRIDO = "BARRIDO"
TIPO_FLUJO_AMBOS = "AMBOS"
SCRIPT_BARRIDO_LLUVIA_CODIGO = "BARRIDO-AUTO"
SCRIPT_BARRIDO_LLUVIA_MENSAJE = "Barrido de lluvias"
MENSAJE_MENU_TIPO_REPORTES = "Que reportes desea visualizar"
MENSAJE_MENU_REPORTES_ALERTAS = "Seleccione el tipo de alerta del reporte de alertas que desea visualizar:"
MENSAJE_MENU_REPORTES_BARRIDOS = "Seleccione el tipo de alerta del reporte de barridos que desea visualizar:"
QUICKCHART_URL = "https://quickchart.io/chart"
PREGUNTA_NIVEL_ALERTA = "Ingrese el NIVEL de alerta que usted visualiza:"
MEDIA_TYPE_POR_EXTENSION = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
EXTENSION_POR_MEDIA_TYPE = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}
REGISTROS_TELEFONO_PENDIENTES: dict[int, datetime] = {}
REGISTRO_TELEFONO_TTL_SEGUNDOS = 600


def _codigo(prefix: str, valor: str | None, fecha: date | None = None) -> str:
    if valor:
        return valor
    return f"{prefix}-{(fecha or date.today()).isoformat()}"


def _media_type_desde_file_path(file_path: str) -> str | None:
    path = file_path.lower()
    for extension, media_type in MEDIA_TYPE_POR_EXTENSION.items():
        if path.endswith(extension):
            return media_type
    return None


def _media_type_desde_contenido(content: bytes) -> str | None:
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


def _media_type_imagen(file_path: str, content: bytes) -> str:
    return (
        _media_type_desde_contenido(content)
        or _media_type_desde_file_path(file_path)
        or "application/octet-stream"
    )


def _nombre_archivo_foto_evento(evento_id: int, media_type: str) -> str:
    extension = EXTENSION_POR_MEDIA_TYPE.get(media_type)
    if extension is None:
        return f"evento-{evento_id}"
    return f"evento-{evento_id}.{extension}"


def _formatear_fecha_reporte(fecha_reporte: datetime) -> str:
    return fecha_reporte.strftime("%d/%m/%Y %H:%M")


def _contactos_activos_por_telefono(db: Session, telefonos: list[str]) -> list[TelegramContacto]:
    telefonos_unicos = list(dict.fromkeys(telefono.strip() for telefono in telefonos))
    contactos = list(
        db.scalars(
            select(TelegramContacto).where(
                TelegramContacto.telefono.in_(telefonos_unicos),
                TelegramContacto.activo.is_(True),
            )
        )
    )
    encontrados = {contacto.telefono for contacto in contactos}
    faltantes = [telefono for telefono in telefonos_unicos if telefono not in encontrados]
    if faltantes:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "mensaje": "Uno o mas contactos no existen o no estan activos.",
                "telefonos": faltantes,
            },
        )
    return contactos


def _respuesta_envio(
    codigo: str,
    registros: list[TelegramInteraccion],
    barrido_id: int | None = None,
) -> EnvioFlujoRespuesta:
    return EnvioFlujoRespuesta(
        codigo=codigo,
        barrido_id=barrido_id,
        total=len(registros),
        registros=[
            RegistroFlujoRespuesta(
                id=registro.id,
                telefono=registro.parametros.get("telefono") if registro.parametros else None,
                tipo_interaccion=registro.tipo_interaccion,
                codigo=registro.codigo,
                estado=registro.estado,
            )
            for registro in registros
        ],
    )


def _tipo_monitoreo_alerta_respuesta(tipo_monitoreo_alerta: TipoMonitoreoAlerta) -> TipoMonitoreoAlertaRespuesta:
    return TipoMonitoreoAlertaRespuesta(
        id=tipo_monitoreo_alerta.id,
        descripcion=tipo_monitoreo_alerta.descripcion,
        activo=tipo_monitoreo_alerta.activo,
    )


def _tipo_monitoreo_flujo_respuesta(tipo_monitoreo_flujo: TipoMonitoreoFlujo) -> TipoMonitoreoFlujoRespuesta:
    return TipoMonitoreoFlujoRespuesta(
        id=tipo_monitoreo_flujo.id,
        codigo=tipo_monitoreo_flujo.codigo,
        descripcion=tipo_monitoreo_flujo.descripcion,
        activo=tipo_monitoreo_flujo.activo,
    )


def _monitoreo_opcion_respuesta(monitoreo_opcion: MonitoreoOpcion) -> MonitoreoOpcionRespuesta:
    return MonitoreoOpcionRespuesta(
        id=monitoreo_opcion.id,
        tipo_monitoreo_alerta_id=monitoreo_opcion.tipo_monitoreo_alerta_id,
        tipo_monitoreo_flujo_id=monitoreo_opcion.tipo_monitoreo_flujo_id,
        nombre=monitoreo_opcion.nombre,
        descripcion=monitoreo_opcion.descripcion,
        color=monitoreo_opcion.color,
        orden=monitoreo_opcion.orden,
        activo=monitoreo_opcion.activo,
    )


def _monitoreo_recomendacion_respuesta(monitoreo_recomendacion: MonitoreoRecomendacion) -> MonitoreoRecomendacionRespuesta:
    return MonitoreoRecomendacionRespuesta(
        id=monitoreo_recomendacion.id,
        tipo_monitoreo_alerta_id=monitoreo_recomendacion.tipo_monitoreo_alerta_id,
        recomendacion=monitoreo_recomendacion.recomendacion,
        orden=monitoreo_recomendacion.orden,
        activo=monitoreo_recomendacion.activo,
    )


def _interaccion_barrido_activa_por_contacto(db: Session, contacto_id: int) -> TelegramInteraccion | None:
    return db.scalars(
        select(TelegramInteraccion)
        .where(
            TelegramInteraccion.contacto_id == contacto_id,
            TelegramInteraccion.tipo_interaccion == TIPO_BARRIDO,
            TelegramInteraccion.estado.in_(["PENDIENTE", "PROCESANDO"]),
        )
        .order_by(TelegramInteraccion.fecha_interaccion.desc())
    ).first()


def _obtener_tipo_monitoreo_alerta_activa(db: Session, tipo_monitoreo_alerta_id: int) -> TipoMonitoreoAlerta:
    tipo_monitoreo_alerta = db.get(TipoMonitoreoAlerta, tipo_monitoreo_alerta_id)
    if tipo_monitoreo_alerta is None or not tipo_monitoreo_alerta.activo:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Tipo de alerta no encontrado o inactivo.",
        )
    return tipo_monitoreo_alerta


def _obtener_monitoreo_opcion_activa(db: Session, monitoreo_opcion_id: int) -> MonitoreoOpcion:
    opcion = db.get(MonitoreoOpcion, monitoreo_opcion_id)
    if opcion is None or not opcion.activo:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Opcion de monitoreo no encontrada o inactiva.",
        )
    return opcion


def _opcion_monitoreo_permite_flujo(db: Session, opcion: MonitoreoOpcion, codigo_flujo: str) -> bool:
    tipo_monitoreo_flujo = db.get(TipoMonitoreoFlujo, opcion.tipo_monitoreo_flujo_id)
    if tipo_monitoreo_flujo is None or not tipo_monitoreo_flujo.activo:
        return False
    return tipo_monitoreo_flujo.codigo in {codigo_flujo, TIPO_FLUJO_AMBOS}


def _crear_cabecera_barrido(
    db: Session,
    tipo_monitoreo_alerta_id: int,
    codigo: str | None,
    mensaje: str | None,
) -> TelegramBarrido:
    _obtener_tipo_monitoreo_alerta_activa(db, tipo_monitoreo_alerta_id)
    barrido = TelegramBarrido(
        tipo_monitoreo_alerta_id=tipo_monitoreo_alerta_id,
        codigo=codigo,
        mensaje=mensaje,
    )
    db.add(barrido)
    db.commit()
    db.refresh(barrido)
    return barrido


def _guardar_barrido(
    db: Session,
    contacto: TelegramContacto,
    opcion: MonitoreoOpcion,
    latitud: float,
    longitud: float,
    registro: TelegramInteraccion | None,
    observacion: str | None = None,
    descripcion: str | None = None,
    personas_en_riesgo: bool = False,
    cantidad_personas_riesgo: int = 0,
    foto_file_id: str | None = None,
    foto_file_unique_id: str | None = None,
) -> tuple[TelegramInteraccion, TelegramBarridoRespuesta, TelegramBarrido, MonitoreoOpcion]:
    if registro is None:
        registro = TelegramInteraccion(
            contacto_id=contacto.id,
            usuario_id=contacto.usuario_id,
            tipo_interaccion=TIPO_BARRIDO,
            mensaje="Respuesta de barrido recibida por Telegram",
            parametros={
                "canal": "TELEGRAM",
                "flujo": FLUJO_REPORTE_BARRIDO,
                "telefono": contacto.telefono,
                "tipo_monitoreo_alerta": {"id": opcion.tipo_monitoreo_alerta_id},
            },
        )
        db.add(registro)

    parametros = dict(registro.parametros or {})
    barrido_id = _entero_o_none(parametros.get("barrido_id"))
    barrido = db.get(TelegramBarrido, barrido_id) if barrido_id is not None else None
    if barrido is None:
        barrido = _crear_cabecera_barrido(
            db=db,
            tipo_monitoreo_alerta_id=opcion.tipo_monitoreo_alerta_id,
            codigo=registro.codigo,
            mensaje=registro.mensaje,
        )
        parametros["barrido_id"] = barrido.id
    if barrido.tipo_monitoreo_alerta_id != opcion.tipo_monitoreo_alerta_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="La opcion seleccionada no pertenece al tipo de alerta del barrido.",
        )
    if not _opcion_monitoreo_permite_flujo(db, opcion, TIPO_FLUJO_BARRIDO):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="La opcion seleccionada no esta configurada para barridos.",
        )
    ubicacion_admin = (dict(provincia=None, canton=None, parroquia=None)
                       if cola.get_settings().barridos_async else _resolver_ubicacion_administrativa(latitud, longitud))

    respuesta_barrido = db.scalars(
        select(TelegramBarridoRespuesta).where(
            TelegramBarridoRespuesta.barrido_id == barrido.id,
            TelegramBarridoRespuesta.contacto_id == contacto.id,
        )
    ).first()
    if respuesta_barrido is None:
        respuesta_barrido = TelegramBarridoRespuesta(
            barrido_id=barrido.id,
            contacto_id=contacto.id,
            monitoreo_opcion_id=opcion.id,
            latitud=Decimal(str(latitud)),
            longitud=Decimal(str(longitud)),
            descripcion=descripcion,
            personas_en_riesgo=personas_en_riesgo,
            cantidad_personas_riesgo=cantidad_personas_riesgo,
            foto_file_id=foto_file_id,
            foto_file_unique_id=foto_file_unique_id,
            provincia=ubicacion_admin["provincia"],
            canton=ubicacion_admin["canton"],
            parroquia=ubicacion_admin["parroquia"],
        )
        db.add(respuesta_barrido)
    else:
        respuesta_barrido.monitoreo_opcion_id = opcion.id
        respuesta_barrido.latitud = Decimal(str(latitud))
        respuesta_barrido.longitud = Decimal(str(longitud))
        respuesta_barrido.descripcion = descripcion
        respuesta_barrido.personas_en_riesgo = personas_en_riesgo
        respuesta_barrido.cantidad_personas_riesgo = cantidad_personas_riesgo
        respuesta_barrido.foto_file_id = foto_file_id
        respuesta_barrido.foto_file_unique_id = foto_file_unique_id
        respuesta_barrido.provincia = ubicacion_admin["provincia"]
        respuesta_barrido.canton = ubicacion_admin["canton"]
        respuesta_barrido.parroquia = ubicacion_admin["parroquia"]

    cola.geografia(db, "barrido", respuesta_barrido, registro)
    parametros.pop("ubicacion_pendiente", None)
    registro.parametros = parametros
    registro.respuesta = {
        "canal": "TELEGRAM",
        "telefono": contacto.telefono,
        "barrido_id": barrido.id,
        "monitoreo_opcion_id": opcion.id,
        "nivel": opcion.nombre,
        "latitud": latitud,
        "longitud": longitud,
        "descripcion": descripcion,
        "personas_en_riesgo": personas_en_riesgo,
        "cantidad_personas_riesgo": cantidad_personas_riesgo,
        "foto_file_id": foto_file_id,
        "foto_file_unique_id": foto_file_unique_id,
        "provincia": ubicacion_admin["provincia"],
        "canton": ubicacion_admin["canton"],
        "parroquia": ubicacion_admin["parroquia"],
        "observacion": observacion,
    }
    registro.estado = "COMPLETADA"
    registro.fecha_respuesta = datetime.now(timezone.utc)
    db.commit()
    db.refresh(registro)
    db.refresh(respuesta_barrido)
    db.refresh(barrido)
    return registro, respuesta_barrido, barrido, opcion


def _marcar_envio(registro: TelegramInteraccion, sender: TelegramSender, chat_id: int, texto: str) -> None:
    try:
        registro.respuesta = sender.send_message(chat_id=chat_id, text=texto)
        registro.estado = "COMPLETADA"
        registro.fecha_respuesta = datetime.now(timezone.utc)
        registro.mensaje_error = None
    except TelegramDeliveryError as exc:
        registro.estado = "ERROR"
        registro.mensaje_error = str(exc)
        registro.fecha_respuesta = datetime.now(timezone.utc)


def _normalizar_telefono(texto: str) -> str | None:
    telefono = re.sub(r"[\s().-]", "", texto.strip())
    if not PATRON_TELEFONO.fullmatch(telefono):
        return None
    return telefono


def _variantes_telefono_ecuador(telefono: str) -> list[str]:
    variantes = [telefono]
    solo_digitos = telefono[1:] if telefono.startswith("+") else telefono
    if solo_digitos.startswith("593") and len(solo_digitos) > 3:
        variantes.append(f"+{solo_digitos}")
        variantes.append(f"0{solo_digitos[3:]}")
    elif solo_digitos.startswith("0") and len(solo_digitos) > 1:
        variantes.append(f"+593{solo_digitos[1:]}")
        variantes.append(f"593{solo_digitos[1:]}")
    return list(dict.fromkeys(variantes))


def _extraer_telefono_de_mensaje(message: dict[str, Any], texto: str) -> str | None:
    for entity in message.get("entities") or []:
        if entity.get("type") != "phone_number":
            continue
        offset = int(entity.get("offset") or 0)
        length = int(entity.get("length") or 0)
        telefono = _normalizar_telefono(texto[offset : offset + length])
        if telefono:
            return telefono

    for match in PATRON_TELEFONO_EN_TEXTO.finditer(texto):
        telefono = _normalizar_telefono(match.group(0))
        if telefono:
            return telefono
    return None


def _nombre_desde_update(origen: dict[str, Any], chat: dict[str, Any]) -> str | None:
    partes = [
        origen.get("first_name") or chat.get("first_name"),
        origen.get("last_name") or chat.get("last_name"),
    ]
    nombre = " ".join(str(parte) for parte in partes if parte)
    return nombre or None


def _valor_identidad_vacio(valor: int | None) -> bool:
    return valor is None or int(valor) == 0


def _contacto_autorizado_por_identidad(
    db: Session,
    chat_id: int,
    telegram_user_id: int,
) -> TelegramContacto | None:
    return db.scalars(
        select(TelegramContacto).where(
            TelegramContacto.activo.is_(True),
            TelegramContacto.telefono.is_not(None),
            or_(
                TelegramContacto.chat_id == chat_id,
                TelegramContacto.telegram_user_id == telegram_user_id,
            ),
        )
    ).first()


def _responder_acceso_no_autorizado_si_es_posible(sender: TelegramSender | None, chat_id: int) -> None:
    _responder_si_es_posible(sender, chat_id, MENSAJE_ACCESO_NO_AUTORIZADO)


def _responder_si_es_posible(
    sender: TelegramSender | None,
    chat_id: int,
    texto: str,
    reply_markup: dict[str, Any] | None = None,
    parse_mode: str | None = None,
) -> None:
    if sender is None:
        return
    try:
        sender.send_message(chat_id=chat_id, text=texto, reply_markup=reply_markup, parse_mode=parse_mode)
    except TelegramDeliveryError as exc:
        logging.getLogger("uvicorn.error").warning("Telegram fallo codigo=%s", exc.code)
        return


def _contacto_por_chat_id(db: Session, chat_id: int) -> TelegramContacto | None:
    return db.scalars(
        select(TelegramContacto).where(
            TelegramContacto.chat_id == chat_id,
            TelegramContacto.activo.is_(True),
            TelegramContacto.telefono.is_not(None),
        )
    ).first()


def _contacto_por_telegram_user_id(db: Session, telegram_user_id: int) -> TelegramContacto | None:
    return db.scalars(
        select(TelegramContacto).where(
            TelegramContacto.telegram_user_id == telegram_user_id,
            TelegramContacto.activo.is_(True),
            TelegramContacto.telefono.is_not(None),
        )
    ).first()


def _tipos_monitoreo_alerta_activos(db: Session) -> list[TipoMonitoreoAlerta]:
    return list(
        db.scalars(
            select(TipoMonitoreoAlerta)
            .where(TipoMonitoreoAlerta.activo.is_(True))
            .order_by(TipoMonitoreoAlerta.id)
        )
    )


def _interaccion_activa_por_contacto_y_tipo(
    db: Session,
    contacto_id: int,
    tipo_interaccion: str,
) -> TelegramInteraccion | None:
    return db.scalars(
        select(TelegramInteraccion)
        .where(
            TelegramInteraccion.contacto_id == contacto_id,
            TelegramInteraccion.tipo_interaccion == tipo_interaccion,
            TelegramInteraccion.estado.in_(["PENDIENTE", "PROCESANDO"]),
        )
        .order_by(TelegramInteraccion.fecha_interaccion.desc())
    ).first()


def _interaccion_evento_activa_por_contacto(db: Session, contacto_id: int) -> TelegramInteraccion | None:
    return _interaccion_activa_por_contacto_y_tipo(db, contacto_id, TIPO_REPORTE_EVENTO)


def _teclado_menu_principal(db: Session) -> dict[str, Any]:
    tipos_monitoreo_alerta = _tipos_monitoreo_alerta_activos(db)
    return {
        "inline_keyboard": [
            [
                {
                    "text": tipo_monitoreo_alerta.descripcion,
                    "callback_data": f"{CALLBACK_TIPO_ALERTA_PREFIX}{tipo_monitoreo_alerta.id}",
                }
            ]
            for tipo_monitoreo_alerta in tipos_monitoreo_alerta
        ],
    }


def _teclado_menu_reportes(db: Session) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "REPORTES ALERTAS", "callback_data": CALLBACK_MENU_REPORTE_ALERTAS}],
            [{"text": "REPORTES BARRIDOS", "callback_data": CALLBACK_MENU_REPORTE_BARRIDOS}],
        ],
    }


def _teclado_menu_reportes_alertas(db: Session) -> dict[str, Any]:
    tipos_monitoreo_alerta = _tipos_monitoreo_alerta_activos(db)
    return {
        "inline_keyboard": [
            [
                {
                    "text": tipo_monitoreo_alerta.descripcion,
                    "callback_data": f"{CALLBACK_REPORTE_ALERTAS_PREFIX}{tipo_monitoreo_alerta.id}",
                }
            ]
            for tipo_monitoreo_alerta in tipos_monitoreo_alerta
        ],
    }


def _teclado_menu_reportes_barridos(db: Session) -> dict[str, Any]:
    tipos_monitoreo_alerta = _tipos_monitoreo_alerta_activos(db)
    return {
        "inline_keyboard": [
            [
                {
                    "text": tipo_monitoreo_alerta.descripcion,
                    "callback_data": f"{CALLBACK_REPORTE_BARRIDOS_PREFIX}{tipo_monitoreo_alerta.id}",
                }
            ]
            for tipo_monitoreo_alerta in tipos_monitoreo_alerta
        ],
    }


def _opciones_monitoreo_por_flujo_activas(db: Session, tipo_monitoreo_alerta_id: int, codigo_flujo: str) -> list[MonitoreoOpcion]:
    return list(
        db.scalars(
            select(MonitoreoOpcion)
            .join(TipoMonitoreoFlujo, TipoMonitoreoFlujo.id == MonitoreoOpcion.tipo_monitoreo_flujo_id)
            .where(
                MonitoreoOpcion.tipo_monitoreo_alerta_id == tipo_monitoreo_alerta_id,
                MonitoreoOpcion.activo.is_(True),
                TipoMonitoreoFlujo.activo.is_(True),
                TipoMonitoreoFlujo.codigo.in_([codigo_flujo, TIPO_FLUJO_AMBOS]),
            )
            .order_by(MonitoreoOpcion.orden, MonitoreoOpcion.id)
        )
    )


def _opciones_monitoreo_alerta_activas(db: Session, tipo_monitoreo_alerta_id: int) -> list[MonitoreoOpcion]:
    return _opciones_monitoreo_por_flujo_activas(db, tipo_monitoreo_alerta_id, TIPO_FLUJO_ALERTA)


def _opciones_monitoreo_barrido_activas(db: Session, tipo_monitoreo_alerta_id: int) -> list[MonitoreoOpcion]:
    return _opciones_monitoreo_por_flujo_activas(db, tipo_monitoreo_alerta_id, TIPO_FLUJO_BARRIDO)


def _recomendaciones_monitoreo_activas(db: Session, tipo_monitoreo_alerta_id: int | None) -> list[MonitoreoRecomendacion]:
    if tipo_monitoreo_alerta_id is None:
        return []
    return list(
        db.scalars(
            select(MonitoreoRecomendacion)
            .where(
                MonitoreoRecomendacion.tipo_monitoreo_alerta_id == tipo_monitoreo_alerta_id,
                MonitoreoRecomendacion.activo.is_(True),
            )
            .order_by(MonitoreoRecomendacion.orden)
        )
    )


def _mensaje_recomendaciones_monitoreo(db: Session, tipo_monitoreo_alerta_id: int | None) -> str | None:
    recomendaciones = _recomendaciones_monitoreo_activas(db, tipo_monitoreo_alerta_id)
    if not recomendaciones:
        return None
    lineas = ["Recomendaciones:"]
    lineas.extend(f"- {recomendacion.recomendacion}" for recomendacion in recomendaciones)
    return "\n".join(lineas)


def _enviar_recomendaciones_monitoreo_si_es_posible(
    db: Session,
    sender: TelegramSender | None,
    chat_id: int,
    tipo_monitoreo_alerta_id: int | None,
) -> None:
    mensaje = _mensaje_recomendaciones_monitoreo(db, tipo_monitoreo_alerta_id)
    if mensaje:
        _responder_si_es_posible(sender, chat_id, mensaje)


def _texto_opcion_monitoreo(opcion: MonitoreoOpcion) -> str:
    color = f"{opcion.color.strip()} " if opcion.color and opcion.color.strip() else ""
    descripcion = f": {opcion.descripcion}" if opcion.descripcion else ""
    return f"{color}{opcion.nombre}{descripcion}"


def _textos_opciones_monitoreo(opciones: list[MonitoreoOpcion]) -> list[str]:
    return [_texto_opcion_monitoreo(opcion) for opcion in opciones]


def _enviar_opciones_monitoreo_si_es_posible(
    db: Session,
    sender: TelegramSender | None,
    chat_id: int,
    tipo_monitoreo_alerta_id: int,
    codigo_flujo: str = TIPO_FLUJO_ALERTA,
) -> list[MonitoreoOpcion]:
    opciones = _opciones_monitoreo_por_flujo_activas(db, tipo_monitoreo_alerta_id, codigo_flujo)
    if not opciones:
        _responder_si_es_posible(sender, chat_id, "No existen niveles configurados para este tipo de alerta.")
        return []

    textos = _textos_opciones_monitoreo(opciones)
    if sender is None:
        return opciones
    try:
        sender.send_poll(
            chat_id=chat_id,
            question=PREGUNTA_NIVEL_ALERTA,
            options=textos,
        )
    except TelegramDeliveryError:
        lineas = [PREGUNTA_NIVEL_ALERTA]
        lineas.extend(f"{indice + 1}) {texto}" for indice, texto in enumerate(textos))
        _responder_si_es_posible(sender, chat_id, "\n".join(lineas))
    return opciones


# Un solo worker posee el candado de procesamiento. Reiniciar invalida los botones pendientes.
_confirmaciones = {}
_guardia = Lock()


def _boton_general():
    conf = cola.get_settings()
    if conf.barridos_async and conf.barridos_piloto and conf.barridos_general_permanente:
        return "SCRIPT_GENERAL:NUEVO:"
    codigo = cola.codigo_general()
    hoy = datetime.now(ZoneInfo("America/Guayaquil")).strftime("%Y%m%d")
    if conf.barridos_async and conf.barridos_piloto and codigo and codigo.startswith("GENERAL-TG-" + hoy + "-"):
        return "SCRIPT_GENERAL:" + codigo + ":"
    return None


def _ultimo_general(db):
    return db.scalar(select(func.max(TelegramBarrido.id)).where(
        TelegramBarrido.codigo.like("GENERAL-TG-%")
    ))


def _general(db, actor, data, sender):
    prefijo = _boton_general()
    if not prefijo:
        raise HTTPException(409, "Envío general deshabilitado.")
    if data.startswith(prefijo):
        valor = data.removeprefix(prefijo)
        tipo = db.get(TipoMonitoreoAlerta, int(valor)) if re.fullmatch(r"[0-9]{1,9}", valor) else None
        if not tipo or not tipo.activo or not _opciones_monitoreo_barrido_activas(db, tipo.id):
            raise HTTPException(409, "Emergencia no disponible.")
        ultimo = _ultimo_general(db)
        token = secrets.token_hex(12)
        with _guardia:
            _confirmaciones[actor] = (token, prefijo, tipo.id, tipo.descripcion, time.monotonic() + 300, ultimo)
        pregunta = f"¿Deseas lanzar el barrido de {tipo.descripcion} a TODOS los contactos elegibles?"
        _responder_si_es_posible(sender, actor, pregunta, reply_markup={"inline_keyboard": [
            [{"text": "Sí, enviar a todos", "callback_data": "SCRIPT_GENERAL:SI:" + token}],
            [{"text": "Cancelar", "callback_data": "SCRIPT_GENERAL:NO:" + token}],
        ]})
        return TelegramWebhookRespuesta(estado="CONFIRMACION_REQUERIDA", mensaje=pregunta)
    with _guardia:
        actual = _confirmaciones.get(actor)
        if not actual or actual[1] != prefijo or actual[4] < time.monotonic() or data not in (
            "SCRIPT_GENERAL:SI:" + actual[0], "SCRIPT_GENERAL:NO:" + actual[0]
        ):
            raise HTTPException(409, "Botón vencido o ya utilizado. Consulte /progreso o abra /barridos.")
        del _confirmaciones[actor]
    if data.startswith("SCRIPT_GENERAL:NO:"):
        mensaje = f"Barrido de {actual[3]} cancelado."
        _responder_si_es_posible(sender, actor, mensaje)
        return TelegramWebhookRespuesta(estado="BARRIDO_CANCELADO", mensaje=mensaje)
    permanente = cola.get_settings().barridos_general_permanente
    codigo = "GENERAL-TG-P-" + actual[0] if permanente else cola.codigo_general()
    db.execute(sql("SELECT pg_advisory_xact_lock(41006821)"))
    if permanente and _ultimo_general(db) != actual[5]:
        raise HTTPException(409, "Se inició otro barrido. Consulte /progreso y vuelva a elegir en /barridos.")
    previo = db.scalar(select(TelegramBarrido.id).where(TelegramBarrido.codigo == codigo))
    if previo:
        raise HTTPException(409, f"Esta autorización ya se usó en el barrido {previo}. Consulte /progreso.")
    tipo = db.get(TipoMonitoreoAlerta, actual[2], populate_existing=True)
    if not tipo or not tipo.activo or tipo.descripcion != actual[3] or not _opciones_monitoreo_barrido_activas(db, tipo.id):
        raise HTTPException(409, "La emergencia cambió. Abra /barridos.")
    if not permanente and not db.scalar(sql("""SELECT s.id FROM sitbot_salida s JOIN telegram_barridos b ON b.id=s.barrido
        WHERE b.codigo='PILOTO' AND b.tipo_monitoreo_alerta_id=:tipo AND s.actor=:actor AND s.chat=:actor
        AND s.estado='enviado' AND s.clase='encuesta' AND s.fin>now()-interval '24 hours' LIMIT 1"""),
        {"tipo": tipo.id, "actor": actor}):
        raise HTTPException(409, f"Primero use Solo para mí de {tipo.descripcion} en /barridos.")
    texto = SCRIPT_BARRIDO_LLUVIA_MENSAJE if tipo.id == TIPO_ALERTA_LLUVIAS_ID else f"Barrido de {tipo.descripcion}"
    total, b, _ = cola._crear_lote(db, tipo, codigo, texto, datetime.now(ZoneInfo("America/Guayaquil")).date())
    mensaje = f"Barrido de {tipo.descripcion} ID {b.id}. Contactos en cola: {total}. Consulte /progreso."
    _responder_si_es_posible(sender, actor, mensaje)
    return TelegramWebhookRespuesta(estado="BARRIDO_ENCOLADO", mensaje=mensaje)


def _teclado_menu_scripts(db: Session) -> dict[str, Any]:
    piloto = cola.get_settings().barridos_piloto
    prefijo = CALLBACK_PILOTO if piloto else CALLBACK_SCRIPT_ALERTA_PREFIX
    titulo = "Solo para mí" if piloto else "Barrido de"
    tipos_monitoreo_alerta = _tipos_monitoreo_alerta_activos(db)
    menu = {
        "inline_keyboard": [
            [
                {
                    "text": f"{titulo} {tipo_monitoreo_alerta.descripcion.lower()}",
                    "callback_data": f"{prefijo}{tipo_monitoreo_alerta.id}",
                }
            ]
            for tipo_monitoreo_alerta in tipos_monitoreo_alerta
        ],
    }
    general = _boton_general()
    if general:
        for tipo in tipos_monitoreo_alerta:
            menu["inline_keyboard"].append([{"text": f"General · {tipo.descripcion}", "callback_data": general + str(tipo.id)}])
    return menu


def _teclado_riesgo_personas() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "SI", "callback_data": CALLBACK_ALERTA_RIESGO_SI}],
            [{"text": "NO", "callback_data": CALLBACK_ALERTA_RIESGO_NO}],
        ],
    }


def _nombre_usuario(contacto: TelegramContacto) -> str:
    return (contacto.nombres or "").strip() or "usuario"


def _mensaje_saludo_registro(contacto: TelegramContacto, nombre_update: str | None = None) -> str:
    nombre = (contacto.nombres or nombre_update or "").strip() or "usuario"
    return f"Hola {nombre}"


def _mensaje_inicio_barrido(
    contacto: TelegramContacto,
    tipo_monitoreo_alerta: TipoMonitoreoAlerta,
    barrido: TelegramBarrido,
) -> str:
    alerta = tipo_monitoreo_alerta.descripcion
    fecha_hora_barrido = barrido.fecha_barrido
    evento_barrido_seleccionado = alerta.lower()
    evento_es_plural = evento_barrido_seleccionado.endswith("s")
    articulo_evento = "las" if evento_barrido_seleccionado.startswith(("lluvia", "inundacion")) else "los"
    verbo_evento = "están" if evento_es_plural else "está"
    evento_con_articulo = (
        f"{articulo_evento} {evento_barrido_seleccionado}"
        if evento_es_plural
        else evento_barrido_seleccionado
    )
    cabecera = escape(
        f"BARRIDO DE {alerta.upper()} NO  {barrido.id} - {fecha_hora_barrido.strftime('%d/%m/%Y %HH%M')}."
    )
    return (
        f"<b>{cabecera}</b>\n"
        f"Bienvenido {escape(_nombre_usuario(contacto))}, ayúdame reportando como {escape(verbo_evento)} "
        f"{escape(evento_con_articulo)} en la zona donde te encuentras."
    )
    
# Por fa al barrido al mensaje inicialque diga: BARRIDO DE LLUVIAS NO  34 - 12/09/2026 15H00
# Bienvenido Stalin, ayúdame reportando como están las lluvias en la zona donde te encuentras

#return (
#        f"Hola {_nombre_usuario(contacto)} la SNGR ha ejecutado el barrido por {alerta} "
#        f"No. {barrido.id} correspondiente al {fecha_hora_barrido.strftime('%d-%m-%Y a las %H:%M')}, "
#        f"con corte a las {hora_corte.strftime('%d-%m-%Y %H:%M')}. "
#        f"Registra como percibes {alerta} en tu ubicacion actual:"
#    )


def _mensaje_menu_principal(contacto: TelegramContacto, nombre_update: str | None = None) -> str:
    nombre = (contacto.nombres or nombre_update or "").strip() or "usuario"
    return f"Hola {nombre}. {MENSAJE_MENU_PRINCIPAL}"


def _mostrar_menu_principal_si_es_posible(
    db: Session,
    sender: TelegramSender | None,
    contacto: TelegramContacto,
    nombre_update: str | None = None,
) -> None:
    _responder_si_es_posible(
        sender,
        contacto.chat_id,
        _mensaje_menu_principal(contacto, nombre_update),
        reply_markup=_teclado_menu_principal(db),
    )


def _mostrar_menu_scripts_si_es_posible(db: Session, sender: TelegramSender | None, chat_id: int) -> None:
    _responder_si_es_posible(
        sender,
        chat_id,
        MENSAJE_MENU_SCRIPTS,
        reply_markup=_teclado_menu_scripts(db),
    )


def _mostrar_menu_reportes_si_es_posible(db: Session, sender: TelegramSender | None, chat_id: int) -> None:
    _responder_si_es_posible(
        sender,
        chat_id,
        MENSAJE_MENU_TIPO_REPORTES,
        reply_markup=_teclado_menu_reportes(db),
    )


def _mostrar_menu_reportes_alertas_si_es_posible(db: Session, sender: TelegramSender | None, chat_id: int) -> None:
    _responder_si_es_posible(
        sender,
        chat_id,
        MENSAJE_MENU_REPORTES_ALERTAS,
        reply_markup=_teclado_menu_reportes_alertas(db),
    )


def _mostrar_menu_reportes_barridos_si_es_posible(db: Session, sender: TelegramSender | None, chat_id: int) -> None:
    _responder_si_es_posible(
        sender,
        chat_id,
        MENSAJE_MENU_REPORTES_BARRIDOS,
        reply_markup=_teclado_menu_reportes_barridos(db),
    )


def _responder_callback_si_es_posible(sender: TelegramSender | None, callback_query_id: str | None) -> None:
    if sender is None or not callback_query_id:
        return
    try:
        sender.answer_callback_query(callback_query_id=callback_query_id)
    except TelegramDeliveryError as exc:
        logging.getLogger("uvicorn.error").warning("Telegram fallo codigo=%s", exc.code)
        return


def _teclado_solicitar_ubicacion() -> dict[str, Any]:
    return {
        "keyboard": [[{"text": "Compartir ubicacion", "request_location": True}]],
        "resize_keyboard": True,
        "one_time_keyboard": True,
    }


def _quitar_teclado_personalizado() -> dict[str, Any]:
    return {"remove_keyboard": True}


def _solicitar_ubicacion_si_es_posible(sender: TelegramSender | None, chat_id: int) -> None:
    _responder_si_es_posible(
        sender,
        chat_id,
        MENSAJE_SOLICITAR_UBICACION,
        reply_markup=_teclado_solicitar_ubicacion(),
    )


def _solicitar_ubicacion_evento_si_es_posible(sender: TelegramSender | None, chat_id: int) -> None:
    _responder_si_es_posible(
        sender,
        chat_id,
        MENSAJE_SOLICITAR_UBICACION_EVENTO,
        reply_markup=_teclado_solicitar_ubicacion(),
    )


def _iniciar_registro_telefono(db: Session, chat_id: int, sender: TelegramSender | None) -> None:
    if cola.get_settings().barridos_async:
        db.execute(sql("""INSERT INTO sitbot_registro VALUES (:chat, now()+:ttl*interval '1 second')
            ON CONFLICT(chat) DO UPDATE SET vence=excluded.vence"""),
            {"chat": chat_id, "ttl": REGISTRO_TELEFONO_TTL_SEGUNDOS})
        db.commit()
    else:
        REGISTROS_TELEFONO_PENDIENTES[chat_id] = datetime.now(timezone.utc)
    _responder_si_es_posible(
        sender,
        chat_id,
        "Por favor envie su numero de telefono institucional. Ejemplo: +593991234567",
    )


def _registro_telefono_pendiente(db: Session, chat_id: int) -> bool:
    if cola.get_settings().barridos_async:
        return bool(db.scalar(sql("DELETE FROM sitbot_registro WHERE chat=:chat RETURNING vence>now()"), {"chat":chat_id}))
    fecha_inicio = REGISTROS_TELEFONO_PENDIENTES.get(chat_id)
    if fecha_inicio is None:
        return False
    edad = (datetime.now(timezone.utc) - fecha_inicio).total_seconds()
    if edad > REGISTRO_TELEFONO_TTL_SEGUNDOS:
        REGISTROS_TELEFONO_PENDIENTES.pop(chat_id, None)
        return False
    return True


def _registrar_telefono_autorizado(
    db: Session,
    telegram_user_id: int,
    chat_id: int,
    nombres: str | None,
    telefono: str,
) -> tuple[str, str, TelegramContacto | None]:
    REGISTROS_TELEFONO_PENDIENTES.pop(chat_id, None)
    variantes_telefono = _variantes_telefono_ecuador(telefono)
    contacto = db.scalars(
        select(TelegramContacto).where(
            TelegramContacto.telefono.in_(variantes_telefono),
            TelegramContacto.activo.is_(True),
        ).with_for_update()
    ).first()
    if contacto is None:
        return "ACCESO_NO_AUTORIZADO", MENSAJE_ACCESO_NO_AUTORIZADO, None

    conflicto = ("TELEFONO_YA_REGISTRADO", "Su cuenta de Telegram ya esta vinculada a otro contacto.", None)
    if db.scalar(select(TelegramContacto.id).where(
        TelegramContacto.id != contacto.id,
        or_(TelegramContacto.telegram_user_id == telegram_user_id, TelegramContacto.chat_id == chat_id),
    ).limit(1)) is not None:
        return conflicto

    telegram_ocupado = (
        not _valor_identidad_vacio(contacto.telegram_user_id)
        and int(contacto.telegram_user_id) != telegram_user_id
    )
    chat_ocupado = not _valor_identidad_vacio(contacto.chat_id) and int(contacto.chat_id) != chat_id
    if telegram_ocupado or chat_ocupado:
        return "TELEFONO_YA_REGISTRADO", "Este numero ya esta registrado con otra cuenta de Telegram.", contacto

    ya_registrado = int(contacto.telegram_user_id or 0) == telegram_user_id and int(contacto.chat_id or 0) == chat_id
    contacto.telegram_user_id = telegram_user_id
    contacto.chat_id = chat_id
    contacto.activo = True
    if ya_registrado:
        mensaje = "Este numero ya esta registrado para su cuenta."
        estado = "TELEFONO_YA_REGISTRADO"
    else:
        mensaje = "Registro guardado correctamente."
        estado = "REGISTRADO"

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise
        if not db.scalar(select(TelegramContacto.id).where(or_(
            TelegramContacto.telegram_user_id == telegram_user_id,
            TelegramContacto.chat_id == chat_id,
        )).limit(1)):
            raise
        return conflicto
    return estado, mensaje, contacto


def _texto_normalizado(texto: str) -> str:
    return texto.strip().lower()


def _contiene_emoji(texto: str) -> bool:
    return PATRON_EMOJI.search(texto) is not None


def _normalizar_texto_catalogo(texto: str) -> str:
    sin_acentos = unicodedata.normalize("NFKD", texto)
    return "".join(caracter for caracter in sin_acentos if not unicodedata.combining(caracter)).upper()


def _es_inicio_o_menu(texto: str) -> bool:
    normalizado = _texto_normalizado(texto)
    return normalizado.startswith("/start") or normalizado in {"hola", "menu", "inicio", "iniciar"}


def _es_inicio_registro(texto: str) -> bool:
    normalizado = _texto_normalizado(texto)
    return normalizado.startswith("/start") or normalizado == "iniciar"


def _es_comando_registro(texto: str) -> bool:
    normalizado = _texto_normalizado(texto)
    return normalizado.startswith("/registrar") or normalizado in {
        "registrar",
        "registrar numero",
        "registrar número",
    }


def _es_comando_scripts(texto: str) -> bool:
    normalizado = _texto_normalizado(texto)
    return normalizado.startswith("/barridos") or normalizado == "barridos"


def _es_comando_reportes(texto: str) -> bool:
    normalizado = _texto_normalizado(texto)
    return normalizado.startswith("/reportes") or normalizado == "reportes"


def _admin_telegram_user_ids() -> set[int]:
    valor = get_settings().telegram_admin_user_ids
    ids: set[int] = set()
    if isinstance(valor, str):
        texto_config = valor.strip()
        if not texto_config:
            return set()
        if not texto_config.startswith("[") or not texto_config.endswith("]"):
            return set()
        partes = texto_config[1:-1].split(",")
    else:
        partes = list(valor)
    for item in partes:
        texto = str(item).strip().strip("\"'")
        if not texto:
            continue
        try:
            ids.add(int(texto))
        except ValueError:
            continue
    return ids


def _es_administrador(telegram_user_id: int) -> bool:
    return telegram_user_id in _admin_telegram_user_ids()


def _es_opcion_reporte_barrido(texto: str) -> bool:
    normalizado = _texto_normalizado(texto)
    return normalizado in {"1", "1.", "1)", "barrido", "reporte de barrido"}


def _es_opcion_reporte_evento(texto: str) -> bool:
    normalizado = _texto_normalizado(texto)
    return normalizado in {"2", "2.", "2)", "evento", "reporte de evento"}


def _iniciar_reporte_barrido(
    db: Session,
    contacto: TelegramContacto,
    sender: TelegramSender | None,
    tipo_monitoreo_alerta_id: int = TIPO_ALERTA_LLUVIAS_ID,
    barrido_id: int | None = None,
    codigo: str | None = None,
    mensaje: str | None = None,
    fecha_barrido: date | None = None,
    usuario_id: int | None = None,
) -> None:
    tipo_monitoreo_alerta = _obtener_tipo_monitoreo_alerta_activa(db, tipo_monitoreo_alerta_id)
    barrido = db.get(TelegramBarrido, barrido_id) if barrido_id is not None else None
    if barrido is None:
        barrido = _crear_cabecera_barrido(
            db=db,
            tipo_monitoreo_alerta_id=tipo_monitoreo_alerta.id,
            codigo=codigo,
            mensaje=mensaje,
        )
    registro = _interaccion_barrido_activa_por_contacto(db, contacto.id)
    parametros_base = {
        "canal": "TELEGRAM",
        "flujo": FLUJO_REPORTE_BARRIDO,
        "telefono": contacto.telefono,
        "fecha_barrido": fecha_barrido.isoformat() if fecha_barrido else None,
        "barrido_id": barrido.id,
        "paso": PASO_BARRIDO_ENCUESTA,
        "tipo_monitoreo_alerta": {
            "id": tipo_monitoreo_alerta.id,
            "descripcion": tipo_monitoreo_alerta.descripcion,
        },
    }
    if registro is None:
        registro = TelegramInteraccion(
            contacto_id=contacto.id,
            usuario_id=usuario_id or contacto.usuario_id,
            tipo_interaccion=TIPO_BARRIDO,
            codigo=codigo,
            mensaje=mensaje or "Reporte de barrido iniciado desde Telegram",
            parametros=parametros_base,
            estado="PROCESANDO",
        )
        db.add(registro)
    else:
        registro.usuario_id = usuario_id or registro.usuario_id or contacto.usuario_id
        registro.codigo = codigo or registro.codigo
        registro.mensaje = mensaje or registro.mensaje or "Reporte de barrido iniciado desde Telegram"
        parametros = dict(registro.parametros or {})
        parametros.pop("poll_id", None)
        parametros.update(parametros_base)
        if fecha_barrido is None:
            parametros["fecha_barrido"] = parametros.get("fecha_barrido")
        registro.parametros = parametros
        registro.estado = "PROCESANDO"
    db.commit()
    db.refresh(registro)
    _responder_si_es_posible(
        sender,
        contacto.chat_id,
        _mensaje_inicio_barrido(contacto, tipo_monitoreo_alerta, barrido),
        parse_mode="HTML",
    )
    _enviar_opciones_monitoreo_barrido_si_es_posible(db, sender, contacto.chat_id, registro)


def _ejecutar_script_barrido_alerta(
    db: Session,
    sender: TelegramSender | None,
    tipo_monitoreo_alerta_id: int,
) -> tuple[int, TelegramBarrido]:
    tipo_monitoreo_alerta = _obtener_tipo_monitoreo_alerta_activa(db, tipo_monitoreo_alerta_id)
    if not _opciones_monitoreo_barrido_activas(db, tipo_monitoreo_alerta.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No existen niveles configurados para este tipo de alerta.",
        )
    if cola.get_settings().barridos_async:
        lluvia = tipo_monitoreo_alerta.id == TIPO_ALERTA_LLUVIAS_ID
        total, barrido, _ = cola.lanzar(
            db, tipo_monitoreo_alerta,
            SCRIPT_BARRIDO_LLUVIA_CODIGO if lluvia else f"BARRIDO-{tipo_monitoreo_alerta.id}",
            SCRIPT_BARRIDO_LLUVIA_MENSAJE if lluvia else f"Barrido de {tipo_monitoreo_alerta.descripcion.lower()}",
            date.today(),
        )
        return total, barrido
    contactos = list(
        db.scalars(
            select(TelegramContacto).where(
                TelegramContacto.activo.is_(True),
                TelegramContacto.telefono.is_not(None),
                TelegramContacto.telegram_user_id.is_not(None),
                TelegramContacto.telegram_user_id != 0,
                TelegramContacto.chat_id.is_not(None),
                TelegramContacto.chat_id != 0,
            )
        )
    )
    fecha_barrido = date.today()
    codigo = SCRIPT_BARRIDO_LLUVIA_CODIGO if tipo_monitoreo_alerta.id == TIPO_ALERTA_LLUVIAS_ID else f"BARRIDO-{tipo_monitoreo_alerta.id}"
    mensaje = SCRIPT_BARRIDO_LLUVIA_MENSAJE if tipo_monitoreo_alerta.id == TIPO_ALERTA_LLUVIAS_ID else f"Barrido de {tipo_monitoreo_alerta.descripcion.lower()}"
    barrido = _crear_cabecera_barrido(
        db=db,
        tipo_monitoreo_alerta_id=tipo_monitoreo_alerta.id,
        codigo=codigo,
        mensaje=mensaje,
    )
    for contacto in contactos:
        _iniciar_reporte_barrido(
            db=db,
            contacto=contacto,
            sender=sender,
            tipo_monitoreo_alerta_id=tipo_monitoreo_alerta.id,
            barrido_id=barrido.id,
            codigo=codigo,
            mensaje=mensaje,
            fecha_barrido=fecha_barrido,
        )
    return len(contactos), barrido


def _ultimo_barrido_por_tipo_monitoreo_alerta(db: Session, tipo_monitoreo_alerta_id: int) -> TelegramBarrido | None:
    return db.scalars(
        select(TelegramBarrido)
        .where(
            TelegramBarrido.tipo_monitoreo_alerta_id == tipo_monitoreo_alerta_id,
            TelegramBarrido.activo.is_(True),
        )
        .order_by(TelegramBarrido.fecha_barrido.desc(), TelegramBarrido.id.desc())
    ).first()


def _historial_barridos(db, sender, chat_id, tipo=0, pagina=0):
    limite = 8
    filas = db.execute(sql("""
        SELECT b.id, t.descripcion, b.fecha_barrido
        FROM telegram_barridos b
        JOIN tipo_monitoreo_alertas t ON t.id=b.tipo_monitoreo_alerta_id
        WHERE (:tipo=0 OR t.id=:tipo)
        ORDER BY b.fecha_barrido DESC, b.id DESC
        LIMIT :cantidad OFFSET :inicio
    """), dict(tipo=tipo, cantidad=limite + 1, inicio=pagina * limite)).all()
    teclado = []
    for numero, nombre, fecha in filas[:limite]:
        cuando = fecha.astimezone(ZoneInfo("America/Guayaquil"))
        teclado.append([{
            "text": f"#{numero} · {nombre[:30]} · {cuando:%d/%m/%y %H:%M}",
            "callback_data": f"RBID:{numero}",
        }])
    nav = []
    if pagina:
        nav.append({"text": "‹ Anterior", "callback_data": f"RBPG:{tipo}:{pagina-1}"})
    if len(filas) > limite:
        nav.append({"text": "Siguiente ›", "callback_data": f"RBPG:{tipo}:{pagina+1}"})
    if nav:
        teclado.append(nav)
    if tipo or pagina:
        teclado.append([{"text": "Todos los barridos", "callback_data": "RBPG:0:0"}])
    teclado.append([
        {"text": "Filtrar por tipo", "callback_data": CALLBACK_MENU_REPORTE_BARRIDOS},
        {"text": "Reportes de alertas", "callback_data": CALLBACK_MENU_REPORTE_ALERTAS},
    ])
    titulo = f"Barridos · Página {pagina+1} · Hora de Ecuador continental" if filas else "No hay barridos en esta página."
    mensaje = titulo + "\nElige un barrido o escribe /reportes 179 para consultar un ID."
    _responder_si_es_posible(sender, chat_id, mensaje, reply_markup={"inline_keyboard": teclado})
    return TelegramWebhookRespuesta(estado="MENU_REPORTES", mensaje=mensaje, chat_id=chat_id)


def _estadisticas_barrido(db, sender, chat_id, valor):
    valido = re.fullmatch(r"[1-9][0-9]{0,18}", valor) and int(valor) < 2**63
    barrido = db.get(TelegramBarrido, int(valor)) if valido else None
    if barrido is None:
        mensaje = (f"No se encontró el barrido #{valor}." if valido else "ID inválido. Ejemplo: /reportes 179")
        _responder_si_es_posible(sender, chat_id, mensaje)
        return TelegramWebhookRespuesta(estado="BARRIDO_NO_ENCONTRADO", mensaje=mensaje, chat_id=chat_id)

    reporte = _obtener_reporte_barrido(db, barrido, historico=True)
    fecha = barrido.fecha_barrido.astimezone(ZoneInfo("America/Guayaquil"))
    lineas = [
        f"Barrido #{barrido.id} · {reporte.nombre_tipo_monitoreo_alerta}",
        f"{fecha:%d/%m/%Y %H:%M} · Ecuador continental",
        f"Respuestas registradas: {reporte.total}",
    ]
    for opcion in reporte.opciones:
        porcentaje = 100 * opcion.cantidad / reporte.total if reporte.total else 0
        lineas.append(f"• {opcion.nombre}: {opcion.cantidad} ({porcentaje:.1f} %)")
    mensaje = "\n".join(lineas)
    _responder_si_es_posible(sender, chat_id, mensaje, reply_markup={"inline_keyboard": [[
        {"text": "Actualizar", "callback_data": f"RBID:{barrido.id}"},
        {"text": "Ver barridos", "callback_data": "RBPG:0:0"},
    ]]})
    if sender and reporte.total:
        try:
            sender.send_photo(chat_id=chat_id, photo=reporte.chart_url, caption=f"Barrido #{barrido.id}")
        except TelegramDeliveryError as exc:
            logging.getLogger("uvicorn.error").warning("Gráfico de barrido: %s", exc.code)
    return TelegramWebhookRespuesta(estado="REPORTE_BARRIDO_ENVIADO", mensaje=mensaje, chat_id=chat_id)


def _obtener_reporte_barrido(db: Session, barrido: TelegramBarrido, *, historico: bool = False) -> ReporteAlertaRespuesta:
    tipo_monitoreo_alerta = db.get(TipoMonitoreoAlerta, barrido.tipo_monitoreo_alerta_id)
    if tipo_monitoreo_alerta is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Tipo de alerta no encontrado.",
        )

    rows = db.execute(
        select(
            MonitoreoOpcion.id,
            MonitoreoOpcion.nombre,
            MonitoreoOpcion.descripcion,
            MonitoreoOpcion.color,
            func.count(TelegramBarridoRespuesta.id).label("cantidad"),
        )
        .join(TipoMonitoreoFlujo, TipoMonitoreoFlujo.id == MonitoreoOpcion.tipo_monitoreo_flujo_id)
        .outerjoin(
            TelegramBarridoRespuesta,
            and_(
                TelegramBarridoRespuesta.monitoreo_opcion_id == MonitoreoOpcion.id,
                TelegramBarridoRespuesta.barrido_id == barrido.id,
                TelegramBarridoRespuesta.activo.is_(True),
            ),
        )
        .where(
            MonitoreoOpcion.tipo_monitoreo_alerta_id == barrido.tipo_monitoreo_alerta_id,
            or_(
                and_(
                    MonitoreoOpcion.activo.is_(True),
                    TipoMonitoreoFlujo.activo.is_(True),
                    TipoMonitoreoFlujo.codigo.in_([TIPO_FLUJO_BARRIDO, TIPO_FLUJO_AMBOS]),
                ),
                and_(historico, TelegramBarridoRespuesta.id.is_not(None)),
            ),
        )
        .group_by(MonitoreoOpcion.id, MonitoreoOpcion.nombre, MonitoreoOpcion.descripcion, MonitoreoOpcion.color)
        .order_by(MonitoreoOpcion.orden)
    ).all()
    opciones = [
        ReporteAlertaOpcionRespuesta(
            monitoreo_opcion_id=int(monitoreo_opcion_id),
            nombre=str(nombre),
            descripcion=descripcion,
            color=color,
            cantidad=int(cantidad),
        )
        for monitoreo_opcion_id, nombre, descripcion, color, cantidad in rows
    ]
    reporte = ReporteAlertaRespuesta(
        barrido_id=barrido.id,
        tipo_monitoreo_alerta_id=tipo_monitoreo_alerta.id,
        nombre_tipo_monitoreo_alerta=tipo_monitoreo_alerta.descripcion,
        fecha_barrido=_formatear_fecha_reporte(barrido.fecha_barrido),
        total=sum(opcion.cantidad for opcion in opciones),
        opciones=opciones,
        chart_url="",
    )
    return reporte.model_copy(update={"chart_url": _crear_url_grafico_reporte_alerta(reporte)})


def _obtener_reporte_barrido_por_tipo(
    db: Session,
    tipo_monitoreo_alerta_id: int,
    barrido_id: int,
) -> ReporteAlertaRespuesta:
    _obtener_tipo_monitoreo_alerta_activa(db, tipo_monitoreo_alerta_id)
    barrido = db.get(TelegramBarrido, barrido_id)
    if barrido is None or not barrido.activo:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Barrido no encontrado.",
        )
    if barrido.tipo_monitoreo_alerta_id != tipo_monitoreo_alerta_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="El barrido no pertenece al tipo de alerta indicado.",
        )
    return _obtener_reporte_barrido(db, barrido)


def _obtener_reporte_barrido_ultimo_por_tipo(db: Session, tipo_monitoreo_alerta_id: int) -> ReporteAlertaRespuesta:
    _obtener_tipo_monitoreo_alerta_activa(db, tipo_monitoreo_alerta_id)
    barrido = _ultimo_barrido_por_tipo_monitoreo_alerta(db, tipo_monitoreo_alerta_id)
    if barrido is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No existe un barrido para este tipo de alerta.",
        )
    return _obtener_reporte_barrido(db, barrido)


def _obtener_reporte_alertas(db: Session, tipo_monitoreo_alerta_id: int) -> ReporteAlertaRespuesta:
    tipo_monitoreo_alerta = _obtener_tipo_monitoreo_alerta_activa(db, tipo_monitoreo_alerta_id)
    rows = db.execute(
        select(
            MonitoreoOpcion.id,
            MonitoreoOpcion.nombre,
            MonitoreoOpcion.descripcion,
            MonitoreoOpcion.color,
            func.count(TelegramEvento.id).label("cantidad"),
        )
        .join(TipoMonitoreoFlujo, TipoMonitoreoFlujo.id == MonitoreoOpcion.tipo_monitoreo_flujo_id)
        .outerjoin(
            TelegramEvento,
            and_(
                TelegramEvento.monitoreo_opcion_id == MonitoreoOpcion.id,
                TelegramEvento.tipo_monitoreo_alerta_id == tipo_monitoreo_alerta_id,
                TelegramEvento.activo.is_(True),
            ),
        )
        .where(
            MonitoreoOpcion.tipo_monitoreo_alerta_id == tipo_monitoreo_alerta_id,
            MonitoreoOpcion.activo.is_(True),
            TipoMonitoreoFlujo.activo.is_(True),
            TipoMonitoreoFlujo.codigo.in_([TIPO_FLUJO_ALERTA, TIPO_FLUJO_AMBOS]),
        )
        .group_by(MonitoreoOpcion.id, MonitoreoOpcion.nombre, MonitoreoOpcion.descripcion, MonitoreoOpcion.color)
        .order_by(MonitoreoOpcion.orden)
    ).all()
    opciones = [
        ReporteAlertaOpcionRespuesta(
            monitoreo_opcion_id=int(monitoreo_opcion_id),
            nombre=str(nombre),
            descripcion=descripcion,
            color=color,
            cantidad=int(cantidad),
        )
        for monitoreo_opcion_id, nombre, descripcion, color, cantidad in rows
    ]
    filas_eventos = db.execute(
        select(TelegramEvento, MonitoreoOpcion.nombre.label("nombre_opcion_monitoreo"))
        .outerjoin(MonitoreoOpcion, MonitoreoOpcion.id == TelegramEvento.monitoreo_opcion_id)
        .where(
            TelegramEvento.tipo_monitoreo_alerta_id == tipo_monitoreo_alerta_id,
            TelegramEvento.activo.is_(True),
        )
        .order_by(TelegramEvento.fecha_reporte.desc(), TelegramEvento.id.desc())
    ).all()
    eventos: list[ReporteAlertaEventoRespuesta] = []
    ubicaciones_cache: dict[tuple[float, float], dict[str, str | None]] = {}
    presupuesto_geocodificacion = [MAX_GEOCODIFICACIONES_POR_SOLICITUD]
    hubo_ubicaciones_actualizadas = False
    for evento, nombre_opcion_monitoreo in filas_eventos:
        latitud = float(evento.latitud)
        longitud = float(evento.longitud)
        if not cola.get_settings().barridos_async and _completar_ubicacion_registro(evento, ubicaciones_cache, presupuesto_geocodificacion):
            hubo_ubicaciones_actualizadas = True
        eventos.append(
            ReporteAlertaEventoRespuesta(
                id=evento.id,
                monitoreo_opcion_id=evento.monitoreo_opcion_id,
                nombre_opcion_monitoreo=nombre_opcion_monitoreo,
                descripcion=evento.descripcion,
                cantidad_personas_riesgo=int(evento.cantidad_personas_riesgo or 0),
                latitud=latitud,
                longitud=longitud,
                provincia=evento.provincia,
                canton=evento.canton,
                parroquia=evento.parroquia,
                fecha_reporte=_formatear_fecha_reporte(evento.fecha_reporte),
            )
        )
    if hubo_ubicaciones_actualizadas:
        db.commit()
    reporte = ReporteAlertaRespuesta(
        tipo_monitoreo_alerta_id=tipo_monitoreo_alerta.id,
        nombre_tipo_monitoreo_alerta=tipo_monitoreo_alerta.descripcion,
        total=sum(opcion.cantidad for opcion in opciones),
        opciones=opciones,
        eventos=eventos,
        chart_url="",
    )
    return reporte.model_copy(update={"chart_url": _crear_url_grafico_reporte_alerta(reporte)})


def _barrido_resumen_respuesta(
    barrido: TelegramBarrido,
    nombre_tipo_monitoreo_alerta: str | None,
    total_respuestas: int,
) -> BarridoResumenRespuesta:
    return BarridoResumenRespuesta(
        id=barrido.id,
        tipo_monitoreo_alerta_id=barrido.tipo_monitoreo_alerta_id,
        nombre_tipo_monitoreo_alerta=nombre_tipo_monitoreo_alerta,
        codigo=barrido.codigo,
        mensaje=barrido.mensaje,
        fecha_barrido=_formatear_fecha_reporte(barrido.fecha_barrido),
        total_respuestas=total_respuestas,
        activo=barrido.activo,
    )


def _formatear_reporte_alerta(reporte: ReporteAlertaRespuesta) -> str:
    lineas = [
        f"Reporte de alertas: {reporte.nombre_tipo_monitoreo_alerta}",
    ]
    if reporte.barrido_id is not None:
        lineas.append(f"Barrido id: {reporte.barrido_id}")
    if reporte.fecha_barrido is not None:
        lineas.append(f"Fecha barrido: {reporte.fecha_barrido}")
    lineas.extend(
        [
            f"Total de reportes: {reporte.total}",
            "",
            "Nivel por tipo:",
        ]
    )
    for opcion in reporte.opciones:
        lineas.append(f"- {opcion.nombre}: {opcion.cantidad}")
    return "\n".join(lineas)


def _color_grafico_alerta(color: str | None) -> str:
    if not color:
        return "#38bdf8"
    colores = {
        "rojo": "#ef4444",
        "🔴": "#ef4444",
        "naranja": "#fb923c",
        "🟠": "#fb923c",
        "amarillo": "#facc15",
        "🟡": "#facc15",
        "verde": "#22c55e",
        "🟢": "#22c55e",
    }
    return colores.get(color.strip().lower(), "#38bdf8")


def _crear_url_grafico_reporte_alerta(
    reporte: ReporteAlertaRespuesta,
) -> str:
    chart_config = {
        "type": "bar",
        "data": {
            "labels": [opcion.nombre for opcion in reporte.opciones],
            "datasets": [
                {
                    "label": "Cantidad",
                    "data": [opcion.cantidad for opcion in reporte.opciones],
                    "backgroundColor": [_color_grafico_alerta(opcion.color) for opcion in reporte.opciones],
                    "borderColor": "#111827",
                    "borderWidth": 1,
                }
            ],
        },
        "options": {
            "title": {
                "display": True,
                "text": f"Reporte de alertas: {reporte.nombre_tipo_monitoreo_alerta}",
                "fontSize": 18,
            },
            "legend": {"display": False},
            "plugins": {
                "datalabels": {
                    "anchor": "end",
                    "align": "top",
                    "color": "#111827",
                    "font": {"weight": "bold"},
                }
            },
            "scales": {
                "yAxes": [
                    {
                        "ticks": {
                            "beginAtZero": True,
                            "precision": 0,
                        }
                    }
                ]
            },
        },
    }
    query = urlencode(
        {
            "width": 900,
            "height": 520,
            "format": "png",
            "c": json.dumps(chart_config, separators=(",", ":")),
        }
    )
    return f"{QUICKCHART_URL}?{query}"


def _enviar_reporte_alerta_telegram(
    db: Session,
    sender: TelegramSender,
    chat_id: int,
    tipo_monitoreo_alerta_id: int,
) -> ReporteAlertaRespuesta:
    reporte = _obtener_reporte_alertas(db, tipo_monitoreo_alerta_id)
    _responder_si_es_posible(sender, chat_id, _formatear_reporte_alerta(reporte))
    try:
        sender.send_photo(
            chat_id=chat_id,
            photo=reporte.chart_url,
            caption=f"Grafico de alertas: {reporte.nombre_tipo_monitoreo_alerta}",
        )
    except TelegramDeliveryError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="No se pudo enviar el grafico por Telegram.",
        ) from exc

    return reporte


def _enviar_reporte_barrido_telegram(
    db: Session,
    sender: TelegramSender,
    chat_id: int,
    tipo_monitoreo_alerta_id: int,
) -> ReporteAlertaRespuesta:
    reporte = _obtener_reporte_barrido_ultimo_por_tipo(db, tipo_monitoreo_alerta_id)
    _responder_si_es_posible(sender, chat_id, _formatear_reporte_alerta(reporte))
    try:
        sender.send_photo(
            chat_id=chat_id,
            photo=reporte.chart_url,
            caption=f"Grafico de barridos: {reporte.nombre_tipo_monitoreo_alerta}",
        )
    except TelegramDeliveryError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="No se pudo enviar el grafico por Telegram.",
        ) from exc

    return reporte


def _extraer_foto_de_mensaje(message: dict[str, Any]) -> dict[str, Any] | None:
    fotos = message.get("photo")
    if not isinstance(fotos, list) or not fotos:
        return None
    fotos_validas = [foto for foto in fotos if isinstance(foto, dict) and foto.get("file_id")]
    if not fotos_validas:
        return None
    return max(
        fotos_validas,
        key=lambda foto: (
            int(foto.get("file_size") or 0),
            int(foto.get("width") or 0) * int(foto.get("height") or 0),
        ),
    )


def _iniciar_reporte_evento(
    db: Session,
    contacto: TelegramContacto,
    sender: TelegramSender | None,
) -> None:
    registro = _interaccion_evento_activa_por_contacto(db, contacto.id)
    if registro is None:
        registro = TelegramInteraccion(
            contacto_id=contacto.id,
            usuario_id=contacto.usuario_id,
            tipo_interaccion=TIPO_REPORTE_EVENTO,
            mensaje="Reporte de evento iniciado desde Telegram",
            parametros={
                "canal": "TELEGRAM",
                "flujo": FLUJO_REPORTE_EVENTO,
                "paso": PASO_EVENTO_FOTO,
                "telefono": contacto.telefono,
            },
            estado="PROCESANDO",
        )
        db.add(registro)
    else:
        parametros = dict(registro.parametros or {})
        parametros.update(
            {
                "canal": "TELEGRAM",
                "flujo": FLUJO_REPORTE_EVENTO,
                "paso": PASO_EVENTO_FOTO,
                "telefono": contacto.telefono,
            }
        )
        parametros.pop("foto", None)
        parametros.pop("descripcion", None)
        parametros.pop("ubicacion", None)
        registro.parametros = parametros
        registro.estado = "PROCESANDO"
    db.commit()
    _responder_si_es_posible(sender, contacto.chat_id, "Envie una foto 📷 del evento.")


def _guardar_foto_evento(
    db: Session,
    registro: TelegramInteraccion,
    foto: dict[str, Any],
    media_group_id: str | None = None,
) -> None:
    parametros = dict(registro.parametros or {})
    parametros["foto"] = {
        "file_id": str(foto["file_id"]),
        "file_unique_id": foto.get("file_unique_id"),
    }
    if media_group_id:
        parametros["media_group_id"] = media_group_id
    parametros["paso"] = PASO_EVENTO_DESCRIPCION
    registro.parametros = parametros
    registro.estado = "PROCESANDO"
    db.commit()


def _guardar_descripcion_evento(db: Session, registro: TelegramInteraccion, descripcion: str) -> None:
    parametros = dict(registro.parametros or {})
    parametros["descripcion"] = descripcion
    parametros["paso"] = PASO_EVENTO_UBICACION
    registro.parametros = parametros
    registro.estado = "PROCESANDO"
    db.commit()


def _guardar_reporte_evento(
    db: Session,
    contacto: TelegramContacto,
    registro: TelegramInteraccion,
    latitud: float,
    longitud: float,
) -> tuple[TelegramInteraccion, TelegramEvento]:
    parametros = dict(registro.parametros or {})
    foto = parametros.get("foto") or {}
    descripcion = str(parametros.get("descripcion") or "").strip()
    if not foto.get("file_id") or not descripcion:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="El reporte de evento no tiene foto y descripcion completas.",
        )
    ubicacion_admin = (dict(provincia=None, canton=None, parroquia=None)
                       if cola.get_settings().barridos_async else _resolver_ubicacion_administrativa(latitud, longitud))

    evento = TelegramEvento(
        contacto_id=contacto.id,
        descripcion=descripcion,
        foto_file_id=str(foto["file_id"]),
        foto_file_unique_id=foto.get("file_unique_id"),
        latitud=Decimal(str(latitud)),
        longitud=Decimal(str(longitud)),
        provincia=ubicacion_admin["provincia"],
        canton=ubicacion_admin["canton"],
        parroquia=ubicacion_admin["parroquia"],
    )
    db.add(evento)
    cola.geografia(db, "evento", evento, registro)
    parametros["ubicacion"] = {"latitud": latitud, "longitud": longitud}
    parametros["paso"] = "COMPLETADO"
    registro.parametros = parametros
    registro.respuesta = {
        "canal": "TELEGRAM",
        "telefono": contacto.telefono,
        "evento_id": None,
        "descripcion": descripcion,
        "foto_file_id": str(foto["file_id"]),
        "foto_file_unique_id": foto.get("file_unique_id"),
        "latitud": latitud,
        "longitud": longitud,
        "provincia": ubicacion_admin["provincia"],
        "canton": ubicacion_admin["canton"],
        "parroquia": ubicacion_admin["parroquia"],
    }
    registro.estado = "COMPLETADA"
    registro.fecha_respuesta = datetime.now(timezone.utc)
    db.commit()
    db.refresh(registro)
    db.refresh(evento)
    registro.respuesta = dict(registro.respuesta or {}) | {"evento_id": evento.id}
    db.commit()
    db.refresh(registro)
    return registro, evento


def _enviar_opciones_monitoreo_alerta_si_es_posible(
    db: Session,
    sender: TelegramSender | None,
    chat_id: int,
    tipo_monitoreo_alerta_id: int,
) -> None:
    _enviar_opciones_monitoreo_si_es_posible(db, sender, chat_id, tipo_monitoreo_alerta_id)


def _iniciar_reporte_alerta(
    db: Session,
    contacto: TelegramContacto,
    tipo_monitoreo_alerta: TipoMonitoreoAlerta,
    sender: TelegramSender | None,
) -> None:
    registro = _interaccion_evento_activa_por_contacto(db, contacto.id)
    parametros_base = {
        "canal": "TELEGRAM",
        "flujo": FLUJO_REPORTE_ALERTA,
        "paso": PASO_ALERTA_ENCUESTA,
        "telefono": contacto.telefono,
        "tipo_monitoreo_alerta": {
            "id": tipo_monitoreo_alerta.id,
            "descripcion": tipo_monitoreo_alerta.descripcion,
        },
    }
    if registro is None:
        registro = TelegramInteraccion(
            contacto_id=contacto.id,
            usuario_id=contacto.usuario_id,
            tipo_interaccion=TIPO_REPORTE_EVENTO,
            mensaje="Reporte de alerta iniciado desde Telegram",
            parametros=parametros_base,
            estado="PROCESANDO",
        )
        db.add(registro)
    else:
        registro.parametros = parametros_base
        registro.respuesta = None
        registro.mensaje_error = None
        registro.estado = "PROCESANDO"
    db.commit()
    _enviar_opciones_monitoreo_alerta_si_es_posible(db, sender, contacto.chat_id, tipo_monitoreo_alerta.id)


def _guardar_opcion_monitoreo_alerta(db: Session, registro: TelegramInteraccion, opcion: MonitoreoOpcion) -> None:
    parametros = dict(registro.parametros or {})
    parametros["opcion_monitoreo"] = {
        "id": opcion.id,
        "nombre": opcion.nombre,
        "descripcion": opcion.descripcion,
        "orden": opcion.orden,
    }
    parametros["paso"] = PASO_ALERTA_UBICACION
    registro.parametros = parametros
    registro.estado = "PROCESANDO"
    db.commit()


def _guardar_ubicacion_alerta(db: Session, registro: TelegramInteraccion, latitud: float, longitud: float) -> None:
    parametros = dict(registro.parametros or {})
    parametros["ubicacion"] = {"latitud": latitud, "longitud": longitud}
    parametros["paso"] = PASO_ALERTA_DESCRIPCION
    registro.parametros = parametros
    registro.estado = "PROCESANDO"
    db.commit()


def _guardar_descripcion_alerta(db: Session, registro: TelegramInteraccion, descripcion: str) -> None:
    parametros = dict(registro.parametros or {})
    parametros["descripcion"] = descripcion
    parametros["paso"] = PASO_ALERTA_RIESGO_PERSONAS
    registro.parametros = parametros
    registro.estado = "PROCESANDO"
    db.commit()


def _guardar_riesgo_personas_alerta(
    db: Session,
    registro: TelegramInteraccion,
    hay_personas_en_riesgo: bool,
) -> None:
    parametros = dict(registro.parametros or {})
    parametros["personas_en_riesgo"] = hay_personas_en_riesgo
    if hay_personas_en_riesgo:
        parametros["paso"] = PASO_ALERTA_CANTIDAD_PERSONAS
    else:
        parametros["cantidad_personas_riesgo"] = 0
        parametros["paso"] = PASO_ALERTA_FOTO
    registro.parametros = parametros
    registro.estado = "PROCESANDO"
    db.commit()


def _guardar_cantidad_personas_alerta(db: Session, registro: TelegramInteraccion, cantidad: int) -> None:
    parametros = dict(registro.parametros or {})
    parametros["cantidad_personas_riesgo"] = cantidad
    parametros["paso"] = PASO_ALERTA_FOTO
    registro.parametros = parametros
    registro.estado = "PROCESANDO"
    db.commit()


def _descripcion_evento_desde_alerta(parametros: dict[str, Any]) -> str:
    tipo_monitoreo_alerta = parametros.get("tipo_monitoreo_alerta") or {}
    opcion_monitoreo = parametros.get("opcion_monitoreo") or {}
    ubicacion = parametros.get("ubicacion") or {}
    lineas = [
        f"Tipo de alerta: {tipo_monitoreo_alerta.get('descripcion')}",
        f"Nivel: {opcion_monitoreo.get('nombre')}",
    ]
    if opcion_monitoreo.get("descripcion"):
        lineas.append(f"Detalle del nivel: {opcion_monitoreo['descripcion']}")
    lineas.extend(
        [
            f"Ubicacion: {ubicacion.get('latitud')}, {ubicacion.get('longitud')}",
            f"Descripcion: {parametros.get('descripcion')}",
            f"Personas en riesgo: {'Si' if parametros.get('personas_en_riesgo') else 'No'}",
            f"Cantidad aproximada de personas en riesgo: {parametros.get('cantidad_personas_riesgo', 0)}",
        ]
    )
    return "\n".join(lineas)


def _entero_o_none(valor: Any) -> int | None:
    if valor is None:
        return None
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None


def _guardar_foto_y_finalizar_alerta(
    db: Session,
    contacto: TelegramContacto,
    registro: TelegramInteraccion,
    foto: dict[str, Any],
    media_group_id: str | None = None,
) -> tuple[TelegramInteraccion, TelegramEvento]:
    parametros = dict(registro.parametros or {})
    ubicacion = parametros.get("ubicacion") or {}
    if "latitud" not in ubicacion or "longitud" not in ubicacion:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="El reporte de alerta no tiene ubicacion completa.",
        )
    parametros["foto"] = {
        "file_id": str(foto["file_id"]),
        "file_unique_id": foto.get("file_unique_id"),
    }
    if media_group_id:
        parametros["media_group_id"] = media_group_id
    parametros["paso"] = "COMPLETADO"
    tipo_monitoreo_alerta = parametros.get("tipo_monitoreo_alerta") or {}
    opcion_monitoreo = parametros.get("opcion_monitoreo") or {}
    personas_en_riesgo = bool(parametros.get("personas_en_riesgo"))
    cantidad_personas_riesgo = int(parametros.get("cantidad_personas_riesgo") or 0)
    latitud = float(ubicacion["latitud"])
    longitud = float(ubicacion["longitud"])
    ubicacion_admin = (dict(provincia=None, canton=None, parroquia=None)
                       if cola.get_settings().barridos_async else _resolver_ubicacion_administrativa(latitud, longitud))

    evento = TelegramEvento(
        contacto_id=contacto.id,
        tipo_monitoreo_alerta_id=_entero_o_none(tipo_monitoreo_alerta.get("id")),
        monitoreo_opcion_id=_entero_o_none(opcion_monitoreo.get("id")),
        descripcion=str(parametros.get("descripcion") or "").strip(),
        personas_en_riesgo=personas_en_riesgo,
        cantidad_personas_riesgo=cantidad_personas_riesgo,
        foto_file_id=str(foto["file_id"]),
        foto_file_unique_id=foto.get("file_unique_id"),
        latitud=Decimal(str(latitud)),
        longitud=Decimal(str(longitud)),
        provincia=ubicacion_admin["provincia"],
        canton=ubicacion_admin["canton"],
        parroquia=ubicacion_admin["parroquia"],
    )
    db.add(evento)
    cola.geografia(db, "evento", evento, registro)
    parametros["provincia"] = ubicacion_admin["provincia"]
    parametros["canton"] = ubicacion_admin["canton"]
    parametros["parroquia"] = ubicacion_admin["parroquia"]
    registro.parametros = parametros
    registro.respuesta = parametros | {"evento_id": None}
    registro.estado = "COMPLETADA"
    registro.fecha_respuesta = datetime.now(timezone.utc)
    db.commit()
    db.refresh(registro)
    db.refresh(evento)
    registro.respuesta = dict(registro.respuesta or {}) | {"evento_id": evento.id}
    db.commit()
    db.refresh(registro)
    return registro, evento


def _seleccionar_reporte_barrido(
    db: Session,
    contacto: TelegramContacto,
    sender: TelegramSender | None,
) -> TelegramWebhookRespuesta:
    if not contacto.telefono:
        _responder_si_es_posible(
            sender,
            contacto.chat_id,
            "Primero registre su numero institucional con /registrar.",
        )
        return TelegramWebhookRespuesta(
            estado="TELEFONO_REQUERIDO",
            mensaje="El contacto debe registrar su telefono antes del reporte de barrido.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    _iniciar_reporte_barrido(db, contacto, sender)
    return TelegramWebhookRespuesta(
        estado="REPORTE_BARRIDO_INICIADO",
        mensaje="Se envio la encuesta para el reporte de barrido.",
        contacto_id=contacto.id,
        telefono=contacto.telefono,
        chat_id=contacto.chat_id,
    )


def _seleccionar_reporte_evento(
    db: Session,
    contacto: TelegramContacto,
    sender: TelegramSender | None,
) -> TelegramWebhookRespuesta:
    if not contacto.telefono:
        _responder_si_es_posible(
            sender,
            contacto.chat_id,
            "Primero registre su numero institucional con /registrar.",
        )
        return TelegramWebhookRespuesta(
            estado="TELEFONO_REQUERIDO",
            mensaje="El contacto debe registrar su telefono antes del reporte de evento.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    _iniciar_reporte_evento(db, contacto, sender)
    return TelegramWebhookRespuesta(
        estado="REPORTE_EVENTO_INICIADO",
        mensaje="Se solicito la foto del evento.",
        contacto_id=contacto.id,
        telefono=contacto.telefono,
        chat_id=contacto.chat_id,
    )


def _enviar_opciones_monitoreo_barrido_si_es_posible(
    db: Session,
    sender: TelegramSender | None,
    chat_id: int,
    registro: TelegramInteraccion,
) -> None:
    if sender is None:
        return
    tipo_monitoreo_alerta = (registro.parametros or {}).get("tipo_monitoreo_alerta") or {}
    tipo_monitoreo_alerta_id = _entero_o_none(tipo_monitoreo_alerta.get("id")) or TIPO_ALERTA_LLUVIAS_ID
    opciones = _enviar_opciones_monitoreo_si_es_posible(
        db,
        sender,
        chat_id,
        tipo_monitoreo_alerta_id,
        codigo_flujo=TIPO_FLUJO_BARRIDO,
    )
    if not opciones:
        return
    parametros = dict(registro.parametros or {})
    parametros["opciones_monitoreo_barrido"] = [opcion.id for opcion in opciones]
    registro.parametros = parametros
    db.commit()


def _opcion_barrido_desde_indice(
    db: Session,
    registro: TelegramInteraccion,
    option_id: int,
) -> MonitoreoOpcion | None:
    opcion_ids = (registro.parametros or {}).get("opciones_monitoreo_barrido") or []
    if option_id < 0 or option_id >= len(opcion_ids):
        return None
    opcion = db.get(MonitoreoOpcion, int(opcion_ids[option_id]))
    tipo_monitoreo_alerta = (registro.parametros or {}).get("tipo_monitoreo_alerta") or {}
    tipo_monitoreo_alerta_id = _entero_o_none(tipo_monitoreo_alerta.get("id")) or TIPO_ALERTA_LLUVIAS_ID
    if (
        opcion is None
        or not opcion.activo
        or opcion.tipo_monitoreo_alerta_id != tipo_monitoreo_alerta_id
        or not _opcion_monitoreo_permite_flujo(db, opcion, TIPO_FLUJO_BARRIDO)
    ):
        return None
    return opcion


def _opcion_barrido_desde_respuesta(
    db: Session,
    registro: TelegramInteraccion,
    poll_answer: dict[str, Any],
) -> MonitoreoOpcion | None:
    option_ids = poll_answer.get("option_ids")
    if not isinstance(option_ids, list) or not option_ids:
        return None
    try:
        option_id = int(option_ids[0])
    except (TypeError, ValueError):
        return None
    return _opcion_barrido_desde_indice(db, registro, option_id)


def _opcion_barrido_desde_texto(db: Session, registro: TelegramInteraccion, texto: str) -> MonitoreoOpcion | None:
    try:
        option_id = int(texto.strip()) - 1
    except ValueError:
        return None
    return _opcion_barrido_desde_indice(db, registro, option_id)


def _guardar_opcion_monitoreo_barrido(db: Session, registro: TelegramInteraccion, opcion: MonitoreoOpcion) -> None:
    parametros = dict(registro.parametros or {})
    parametros["opcion_monitoreo"] = {
        "id": opcion.id,
        "nombre": opcion.nombre,
        "descripcion": opcion.descripcion,
        "orden": opcion.orden,
    }
    parametros["paso"] = PASO_BARRIDO_UBICACION
    registro.parametros = parametros
    registro.estado = "PROCESANDO"
    db.commit()


def _guardar_ubicacion_barrido(db: Session, registro: TelegramInteraccion, latitud: float, longitud: float) -> None:
    parametros = dict(registro.parametros or {})
    parametros["ubicacion"] = {"latitud": latitud, "longitud": longitud}
    parametros.pop("ubicacion_pendiente", None)
    parametros["paso"] = PASO_BARRIDO_DESCRIPCION
    registro.parametros = parametros
    registro.estado = "PROCESANDO"
    db.commit()


def _guardar_descripcion_barrido(db: Session, registro: TelegramInteraccion, descripcion: str) -> None:
    parametros = dict(registro.parametros or {})
    parametros["descripcion"] = descripcion
    parametros["paso"] = PASO_BARRIDO_RIESGO_PERSONAS
    registro.parametros = parametros
    registro.estado = "PROCESANDO"
    db.commit()


def _guardar_riesgo_personas_barrido(
    db: Session,
    registro: TelegramInteraccion,
    hay_personas_en_riesgo: bool,
) -> None:
    parametros = dict(registro.parametros or {})
    parametros["personas_en_riesgo"] = hay_personas_en_riesgo
    if hay_personas_en_riesgo:
        parametros["paso"] = PASO_BARRIDO_CANTIDAD_PERSONAS
    else:
        parametros["cantidad_personas_riesgo"] = 0
        parametros["paso"] = PASO_BARRIDO_FOTO
    registro.parametros = parametros
    registro.estado = "PROCESANDO"
    db.commit()


def _guardar_cantidad_personas_barrido(db: Session, registro: TelegramInteraccion, cantidad: int) -> None:
    parametros = dict(registro.parametros or {})
    parametros["cantidad_personas_riesgo"] = cantidad
    parametros["paso"] = PASO_BARRIDO_FOTO
    registro.parametros = parametros
    registro.estado = "PROCESANDO"
    db.commit()


def _guardar_foto_y_finalizar_barrido(
    db: Session,
    contacto: TelegramContacto,
    registro: TelegramInteraccion,
    foto: dict[str, Any],
    media_group_id: str | None = None,
) -> tuple[TelegramInteraccion, TelegramBarridoRespuesta, TelegramBarrido, MonitoreoOpcion]:
    parametros = dict(registro.parametros or {})
    ubicacion = parametros.get("ubicacion") or {}
    opcion_monitoreo = parametros.get("opcion_monitoreo") or {}
    if "latitud" not in ubicacion or "longitud" not in ubicacion:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="El reporte de barrido no tiene ubicacion completa.",
        )
    opcion_id = _entero_o_none(opcion_monitoreo.get("id"))
    if opcion_id is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="El reporte de barrido no tiene nivel seleccionado.",
        )
    opcion = _obtener_monitoreo_opcion_activa(db, opcion_id)
    parametros["foto"] = {
        "file_id": str(foto["file_id"]),
        "file_unique_id": foto.get("file_unique_id"),
    }
    if media_group_id:
        parametros["media_group_id"] = media_group_id
    parametros["paso"] = "COMPLETADO"
    registro.parametros = parametros

    return _guardar_barrido(
        db=db,
        contacto=contacto,
        opcion=opcion,
        latitud=float(ubicacion["latitud"]),
        longitud=float(ubicacion["longitud"]),
        registro=registro,
        observacion=f"Barrido completado por Telegram: {opcion.nombre}",
        descripcion=str(parametros.get("descripcion") or "").strip(),
        personas_en_riesgo=bool(parametros.get("personas_en_riesgo")),
        cantidad_personas_riesgo=int(parametros.get("cantidad_personas_riesgo") or 0),
        foto_file_id=str(foto["file_id"]),
        foto_file_unique_id=foto.get("file_unique_id"),
    )


def _recibir_opcion_monitoreo_barrido(
    poll_answer: dict[str, Any],
    db: Session,
    sender: TelegramSender | None,
) -> TelegramWebhookRespuesta:
    user = poll_answer.get("user") or {}
    telegram_user_id = user.get("id")
    if telegram_user_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="La respuesta de encuesta no contiene poll_answer.user.id.",
        )

    contacto = _contacto_por_telegram_user_id(db, int(telegram_user_id))
    if contacto is None:
        return TelegramWebhookRespuesta(
            estado="CONTACTO_NO_REGISTRADO",
            mensaje="No existe contacto activo para este usuario de Telegram.",
        )

    registro = _interaccion_barrido_activa_por_contacto(db, contacto.id)
    if registro is None:
        return TelegramWebhookRespuesta(
            estado="ENCUESTA_IGNORADA",
            mensaje="No existe un reporte de barrido activo para esta encuesta.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )
    poll_id = (registro.parametros or {}).get("poll_id")
    if poll_id and (poll_id != poll_answer.get("poll_id") or registro.parametros.get("paso") != PASO_BARRIDO_ENCUESTA):
        return TelegramWebhookRespuesta(estado="ENCUESTA_IGNORADA", mensaje="Encuesta anterior o ya respondida.")
    opcion_monitoreo = _opcion_barrido_desde_respuesta(db, registro, poll_answer)
    if opcion_monitoreo is None:
        return TelegramWebhookRespuesta(
            estado="ENCUESTA_IGNORADA",
            mensaje="La respuesta de encuesta no contiene una opcion valida.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )
    _guardar_opcion_monitoreo_barrido(db, registro, opcion_monitoreo)
    _responder_si_es_posible(
        sender,
        contacto.chat_id,
        f"Por favor {_nombre_usuario(contacto)}, ayudame enviando tu ubicacion 📍 actual que es donde se esta desarrollando esta alerta:",
        reply_markup=_teclado_solicitar_ubicacion(),
    )
    return TelegramWebhookRespuesta(
        estado="BARRIDO_NIVEL_RECIBIDO",
        mensaje="Nivel de barrido guardado temporalmente.",
        contacto_id=contacto.id,
        telefono=contacto.telefono,
        chat_id=contacto.chat_id,
    )


def _recibir_opcion_monitoreo_alerta(
    poll_answer: dict[str, Any],
    db: Session,
    sender: TelegramSender | None,
) -> TelegramWebhookRespuesta | None:
    user = poll_answer.get("user") or {}
    telegram_user_id = user.get("id")
    if telegram_user_id is None:
        return None

    contacto = _contacto_por_telegram_user_id(db, int(telegram_user_id))
    if contacto is None:
        return TelegramWebhookRespuesta(
            estado="ACCESO_NO_AUTORIZADO",
            mensaje=MENSAJE_ACCESO_NO_AUTORIZADO,
        )

    registro = _interaccion_evento_activa_por_contacto(db, contacto.id)
    parametros = dict(registro.parametros or {}) if registro else {}
    if parametros.get("flujo") != FLUJO_REPORTE_ALERTA:
        return None
    if parametros.get("paso") != PASO_ALERTA_ENCUESTA:
        return TelegramWebhookRespuesta(
            estado="ENCUESTA_ALERTA_IGNORADA",
            mensaje="El nivel de alerta ya fue seleccionado.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    option_ids = poll_answer.get("option_ids")
    if not isinstance(option_ids, list) or not option_ids:
        return TelegramWebhookRespuesta(
            estado="ENCUESTA_ALERTA_IGNORADA",
            mensaje="La respuesta de encuesta no contiene una opcion valida.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )
    try:
        option_id = int(option_ids[0])
    except (TypeError, ValueError):
        option_id = -1

    tipo_monitoreo_alerta = parametros.get("tipo_monitoreo_alerta") or {}
    opciones = _opciones_monitoreo_alerta_activas(db, int(tipo_monitoreo_alerta.get("id") or 0))
    if option_id < 0 or option_id >= len(opciones):
        return TelegramWebhookRespuesta(
            estado="ENCUESTA_ALERTA_IGNORADA",
            mensaje="La opcion seleccionada no existe para este tipo de alerta.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    _guardar_opcion_monitoreo_alerta(db, registro, opciones[option_id])
    _responder_si_es_posible(
        sender,
        contacto.chat_id,
        f"Por favor {_nombre_usuario(contacto)}, ayudame enviando tu ubicacion 📍 actual que es donde se esta desarrollando esta alerta:",
        reply_markup=_teclado_solicitar_ubicacion(),
    )
    return TelegramWebhookRespuesta(
        estado="ALERTA_NIVEL_RECIBIDO",
        mensaje="Nivel de alerta guardado temporalmente.",
        contacto_id=contacto.id,
        telefono=contacto.telefono,
        chat_id=contacto.chat_id,
    )


def _recibir_riesgo_personas_alerta(
    db: Session,
    contacto: TelegramContacto,
    sender: TelegramSender | None,
    hay_personas_en_riesgo: bool,
) -> TelegramWebhookRespuesta:
    registro = _interaccion_evento_activa_por_contacto(db, contacto.id)
    parametros = dict(registro.parametros or {}) if registro else {}
    if registro is None or parametros.get("flujo") != FLUJO_REPORTE_ALERTA:
        _responder_si_es_posible(sender, contacto.chat_id, "No existe un reporte de alerta en proceso.")
        return TelegramWebhookRespuesta(
            estado="REPORTE_ALERTA_NO_ACTIVO",
            mensaje="No existe un reporte de alerta en proceso.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )
    if parametros.get("paso") != PASO_ALERTA_RIESGO_PERSONAS:
        return TelegramWebhookRespuesta(
            estado="RIESGO_PERSONAS_IGNORADO",
            mensaje="La respuesta de personas en riesgo no corresponde al paso actual.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    _guardar_riesgo_personas_alerta(db, registro, hay_personas_en_riesgo)
    if hay_personas_en_riesgo:
        mensaje = "Aproximadamente, ¿cuantas personas estan en riesgo?"
        estado = "ALERTA_RIESGO_PERSONAS_CONFIRMADO"
    else:
        mensaje = "¡Perfecto!, para finalizar ayudame con una fotografia 📷 de la alerta para mayor detalle:"
        estado = "ALERTA_RIESGO_PERSONAS_DESCARTADO"
    _responder_si_es_posible(sender, contacto.chat_id, mensaje)
    return TelegramWebhookRespuesta(
        estado=estado,
        mensaje=mensaje,
        contacto_id=contacto.id,
        telefono=contacto.telefono,
        chat_id=contacto.chat_id,
    )


def _recibir_callback_menu_principal(
    callback_query: dict[str, Any],
    db: Session,
    sender: TelegramSender | None,
) -> TelegramWebhookRespuesta:
    _responder_callback_si_es_posible(sender, callback_query.get("id"))

    origen = callback_query.get("from") or {}
    message = callback_query.get("message") or {}
    chat = message.get("chat") or {}
    nombre_update = _nombre_desde_update(origen, chat)
    data = callback_query.get("data")
    chat_id = chat.get("id")
    telegram_user_id = origen.get("id") or chat_id
    if chat_id is None or telegram_user_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El callback no contiene message.chat.id.",
        )

    contacto = _contacto_autorizado_por_identidad(db, int(chat_id), int(telegram_user_id))
    if contacto is None:
        _responder_acceso_no_autorizado_si_es_posible(sender, int(chat_id))
        return TelegramWebhookRespuesta(
            estado="ACCESO_NO_AUTORIZADO",
            mensaje=MENSAJE_ACCESO_NO_AUTORIZADO,
            chat_id=int(chat_id),
        )

    if data in {CALLBACK_ALERTA_RIESGO_SI, CALLBACK_ALERTA_RIESGO_NO}:
        registro_barrido = _interaccion_barrido_activa_por_contacto(db, contacto.id)
        parametros_barrido = dict(registro_barrido.parametros or {}) if registro_barrido else {}
        if (
            registro_barrido is not None
            and parametros_barrido.get("flujo") == FLUJO_REPORTE_BARRIDO
            and parametros_barrido.get("paso") == PASO_BARRIDO_RIESGO_PERSONAS
        ):
            hay_personas_en_riesgo = data == CALLBACK_ALERTA_RIESGO_SI
            _guardar_riesgo_personas_barrido(
                db=db,
                registro=registro_barrido,
                hay_personas_en_riesgo=hay_personas_en_riesgo,
            )
            if hay_personas_en_riesgo:
                mensaje = "Ingrese solo numeros, maximo 6 digitos."
            else:
                mensaje = "¡Perfecto!, para finalizar ayudame con una fotografia 📷 de la alerta para mayor detalle:"
            _responder_si_es_posible(sender, int(chat_id), mensaje)
            return TelegramWebhookRespuesta(
                estado="BARRIDO_RIESGO_PERSONAS_CONFIRMADO",
                mensaje="Riesgo de personas guardado temporalmente para el barrido.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        return _recibir_riesgo_personas_alerta(
            db=db,
            contacto=contacto,
            sender=sender,
            hay_personas_en_riesgo=data == CALLBACK_ALERTA_RIESGO_SI,
        )

    if data in {CALLBACK_MENU_REPORTE_ALERTAS, CALLBACK_MENU_REPORTE_BARRIDOS}:
        if not _es_administrador(int(telegram_user_id)):
            _responder_si_es_posible(sender, int(chat_id), "No tiene permisos para generar reportes.")
            return TelegramWebhookRespuesta(
                estado="REPORTE_NO_AUTORIZADO",
                mensaje="El usuario no tiene permisos para generar reportes.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        if data == CALLBACK_MENU_REPORTE_ALERTAS:
            _mostrar_menu_reportes_alertas_si_es_posible(db, sender, int(chat_id))
            return TelegramWebhookRespuesta(
                estado="MENU_REPORTES_ALERTAS",
                mensaje="Se mostro el menu de reportes de alertas.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        _mostrar_menu_reportes_barridos_si_es_posible(db, sender, int(chat_id))
        return TelegramWebhookRespuesta(
            estado="MENU_REPORTES_BARRIDOS",
            mensaje="Se mostro el menu de reportes de barridos.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    if isinstance(data, str) and data.startswith(CALLBACK_REPORTE_ALERTAS_PREFIX):
        if not _es_administrador(int(telegram_user_id)):
            _responder_si_es_posible(sender, int(chat_id), "No tiene permisos para generar reportes.")
            return TelegramWebhookRespuesta(
                estado="REPORTE_NO_AUTORIZADO",
                mensaje="El usuario no tiene permisos para generar reportes.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        if sender is None:
            return TelegramWebhookRespuesta(
                estado="TELEGRAM_NO_CONFIGURADO",
                mensaje="TELEGRAM_BOT_TOKEN no esta configurado.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        try:
            tipo_monitoreo_alerta_id = int(data.removeprefix(CALLBACK_REPORTE_ALERTAS_PREFIX))
        except ValueError:
            tipo_monitoreo_alerta_id = 0
        reporte = _enviar_reporte_alerta_telegram(
            db=db,
            sender=sender,
            chat_id=int(chat_id),
            tipo_monitoreo_alerta_id=tipo_monitoreo_alerta_id,
        )
        return TelegramWebhookRespuesta(
            estado="REPORTE_ALERTA_ENVIADO",
            mensaje=f"Reporte generado para {reporte.nombre_tipo_monitoreo_alerta}.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    if isinstance(data, str) and (
        data.startswith(CALLBACK_REPORTE_BARRIDOS_PREFIX) or data.startswith(CALLBACK_REPORTE_ALERTA_PREFIX)
        or data.startswith(("RBID:", "RBPG:"))
    ):
        if not _es_administrador(int(telegram_user_id)):
            _responder_si_es_posible(sender, int(chat_id), "No tiene permisos para generar reportes.")
            return TelegramWebhookRespuesta(
                estado="REPORTE_NO_AUTORIZADO",
                mensaje="El usuario no tiene permisos para generar reportes.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        if sender is None:
            return TelegramWebhookRespuesta(
                estado="TELEGRAM_NO_CONFIGURADO",
                mensaje="TELEGRAM_BOT_TOKEN no esta configurado.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        if data.startswith("RBID:"):
            return _estadisticas_barrido(db, sender, int(chat_id), data[5:])
        if data.startswith("RBPG:"):
            pagina = re.fullmatch(r"RBPG:([0-9]{1,19}):([0-9]{1,10})", data)
            if pagina and int(pagina[1]) < 2**63:
                return _historial_barridos(db, sender, int(chat_id), int(pagina[1]), int(pagina[2]))
            return _historial_barridos(db, sender, int(chat_id))
        prefix = (
            CALLBACK_REPORTE_BARRIDOS_PREFIX
            if data.startswith(CALLBACK_REPORTE_BARRIDOS_PREFIX)
            else CALLBACK_REPORTE_ALERTA_PREFIX
        )
        try:
            tipo_monitoreo_alerta_id = int(data.removeprefix(prefix))
        except ValueError:
            tipo_monitoreo_alerta_id = 0
        if not 0 < tipo_monitoreo_alerta_id < 2**63:
            return _historial_barridos(db, sender, int(chat_id))
        return _historial_barridos(db, sender, int(chat_id), tipo_monitoreo_alerta_id)

    if isinstance(data, str) and data.startswith(CALLBACK_TIPO_ALERTA_PREFIX):
        try:
            tipo_monitoreo_alerta_id = int(data.removeprefix(CALLBACK_TIPO_ALERTA_PREFIX))
        except ValueError:
            tipo_monitoreo_alerta_id = 0
        tipo_monitoreo_alerta = db.get(TipoMonitoreoAlerta, tipo_monitoreo_alerta_id)
        if tipo_monitoreo_alerta is None or not tipo_monitoreo_alerta.activo:
            _responder_si_es_posible(sender, int(chat_id), "El tipo de alerta seleccionado no esta disponible.")
            return TelegramWebhookRespuesta(
                estado="TIPO_ALERTA_NO_DISPONIBLE",
                mensaje="El tipo de alerta seleccionado no existe o no esta activo.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        if not _opciones_monitoreo_alerta_activas(db, tipo_monitoreo_alerta.id):
            mensaje = "No existen niveles configurados para este tipo de alerta."
            _responder_si_es_posible(sender, int(chat_id), mensaje)
            return TelegramWebhookRespuesta(
                estado="ALERTA_ENCUESTA_NO_CONFIGURADA",
                mensaje=mensaje,
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        _iniciar_reporte_alerta(db, contacto, tipo_monitoreo_alerta, sender)
        return TelegramWebhookRespuesta(
            estado="REPORTE_ALERTA_ENCUESTA_ENVIADA",
            mensaje=f"Se envio la encuesta para {tipo_monitoreo_alerta.descripcion}.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    if str(data).startswith("SCRIPT_") and not _es_administrador(int(telegram_user_id)):
        _responder_si_es_posible(sender, int(chat_id), "No tiene permisos para ejecutar scripts.")
        return TelegramWebhookRespuesta(
            estado="SCRIPT_NO_AUTORIZADO",
            mensaje="El usuario no tiene permisos para ejecutar scripts.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    if data == CALLBACK_REPORTE_BARRIDO:
        return _seleccionar_reporte_barrido(db, contacto, sender)
    if data == CALLBACK_REPORTE_EVENTO:
        return _seleccionar_reporte_evento(db, contacto, sender)
    if isinstance(data, str) and data.startswith("SCRIPT_GENERAL:"):
        if (not _boton_general() or chat.get("type") != "private"
                or not (int(chat_id) == int(telegram_user_id) == contacto.chat_id == contacto.telegram_user_id)):
            return TelegramWebhookRespuesta(estado="BARRIDO_BLOQUEADO", mensaje="Abra /barridos en privado.")
        try:
            return _general(db, int(telegram_user_id), data, sender)
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            _responder_si_es_posible(sender, int(chat_id), str(exc.detail))
            return TelegramWebhookRespuesta(estado="BARRIDO_NO_INICIADO", mensaje=str(exc.detail))

    if isinstance(data, str) and data.startswith((CALLBACK_SCRIPT_ALERTA_PREFIX, CALLBACK_PILOTO)):
        piloto = cola.get_settings().barridos_piloto
        prefijo = CALLBACK_PILOTO if piloto else CALLBACK_SCRIPT_ALERTA_PREFIX
        if not data.startswith(prefijo) or (piloto and (
            not cola.get_settings().barridos_async
            or chat.get("type") != "private"
            or not (int(chat_id) == int(telegram_user_id) == contacto.chat_id == contacto.telegram_user_id)
        )):
            return TelegramWebhookRespuesta(estado="BARRIDO_BLOQUEADO", mensaje="Abra /barridos en privado.")

        try:
            tipo_monitoreo_alerta_id = int(data.removeprefix(prefijo))
        except ValueError:
            tipo_monitoreo_alerta_id = 0
        tipo_monitoreo_alerta = db.get(TipoMonitoreoAlerta, tipo_monitoreo_alerta_id)
        if tipo_monitoreo_alerta is None or not tipo_monitoreo_alerta.activo:
            mensaje = "El tipo de alerta seleccionado no esta disponible."
            _responder_si_es_posible(sender, int(chat_id), mensaje)
            return TelegramWebhookRespuesta(
                estado="SCRIPT_ALERTA_NO_DISPONIBLE",
                mensaje=mensaje,
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        try:
            if piloto:
                if not _opciones_monitoreo_barrido_activas(db, tipo_monitoreo_alerta.id):
                    raise HTTPException(409, "No hay niveles de barrido configurados.")
                total, barrido, _ = cola.lanzar(
                    db, tipo_monitoreo_alerta, "PILOTO", "Prueba individual", date.today(), [contacto],
                    piloto_id=int(telegram_user_id),
                )
            else:
                total, barrido = _ejecutar_script_barrido_alerta(db, sender, tipo_monitoreo_alerta.id)
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            _responder_si_es_posible(sender, int(chat_id), str(exc.detail))
            return TelegramWebhookRespuesta(estado="BARRIDO_NO_INICIADO", mensaje=str(exc.detail))
        if cola.get_settings().barridos_async:
            mensaje = f"Barrido id: {barrido.id}. Contactos en cola: {total}. Consulte /progreso."
            _responder_si_es_posible(sender, int(chat_id), mensaje)
            return TelegramWebhookRespuesta(estado="BARRIDO_ENCOLADO", mensaje=mensaje)
        mensaje = (
            f"Script de barridos {tipo_monitoreo_alerta.descripcion.lower()} ejecutado. "
            f"Barrido id: {barrido.id}. Solicitudes enviadas: {total}."
        )
        _responder_si_es_posible(sender, int(chat_id), mensaje)
        return TelegramWebhookRespuesta(
            estado="SCRIPT_BARRIDO_EJECUTADO",
            mensaje=mensaje,
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    _mostrar_menu_principal_si_es_posible(db, sender, contacto, nombre_update)
    return TelegramWebhookRespuesta(
        estado="CALLBACK_IGNORADO",
        mensaje="Callback recibido, pero no coincide con una opcion del menu.",
        contacto_id=contacto.id,
        telefono=contacto.telefono,
        chat_id=contacto.chat_id,
    )


@router.get(
    "/monitoreo/tipos-alerta",
    response_model=list[TipoMonitoreoAlertaRespuesta],
    tags=["monitoreo"],
    summary="Listar tipos de monitoreo de alerta",
)
def listar_tipo_monitoreo_alertas(
    activo: bool | None = True,
    db: Session = Depends(get_db),
) -> list[TipoMonitoreoAlertaRespuesta]:
    filtros = []
    if activo is not None:
        filtros.append(TipoMonitoreoAlerta.activo.is_(activo))
    tipos_monitoreo_alerta = list(
        db.scalars(
            select(TipoMonitoreoAlerta)
            .where(*filtros)
            .order_by(TipoMonitoreoAlerta.id)
        )
    )
    return [_tipo_monitoreo_alerta_respuesta(tipo_monitoreo_alerta) for tipo_monitoreo_alerta in tipos_monitoreo_alerta]


@router.get(
    "/monitoreo/tipos-alerta/{tipo_monitoreo_alerta_id}",
    response_model=TipoMonitoreoAlertaRespuesta,
    tags=["monitoreo"],
    summary="Obtener tipo de monitoreo de alerta por id",
)
def obtener_tipo_monitoreo_alerta(
    tipo_monitoreo_alerta_id: int,
    db: Session = Depends(get_db),
) -> TipoMonitoreoAlertaRespuesta:
    tipo_monitoreo_alerta = db.get(TipoMonitoreoAlerta, tipo_monitoreo_alerta_id)
    if tipo_monitoreo_alerta is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Tipo de alerta no encontrado.",
        )
    return _tipo_monitoreo_alerta_respuesta(tipo_monitoreo_alerta)


@router.get(
    "/monitoreo/tipos-flujo",
    response_model=list[TipoMonitoreoFlujoRespuesta],
    tags=["monitoreo"],
    summary="Listar tipos de flujo de monitoreo",
)
def listar_tipo_monitoreo_flujos(
    activo: bool | None = True,
    db: Session = Depends(get_db),
) -> list[TipoMonitoreoFlujoRespuesta]:
    filtros = []
    if activo is not None:
        filtros.append(TipoMonitoreoFlujo.activo.is_(activo))
    tipos_flujo = list(db.scalars(select(TipoMonitoreoFlujo).where(*filtros).order_by(TipoMonitoreoFlujo.id)))
    return [_tipo_monitoreo_flujo_respuesta(tipo_monitoreo_flujo) for tipo_monitoreo_flujo in tipos_flujo]


@router.get(
    "/monitoreo/opciones",
    response_model=list[MonitoreoOpcionRespuesta],
    tags=["monitoreo"],
    summary="Listar opciones de monitoreo",
)
def listar_monitoreo_opciones(
    tipo_monitoreo_alerta_id: int | None = None,
    tipo_monitoreo_flujo_codigo: str | None = None,
    activo: bool | None = True,
    db: Session = Depends(get_db),
) -> list[MonitoreoOpcionRespuesta]:
    filtros = []
    if tipo_monitoreo_alerta_id is not None:
        filtros.append(MonitoreoOpcion.tipo_monitoreo_alerta_id == tipo_monitoreo_alerta_id)
    if activo is not None:
        filtros.append(MonitoreoOpcion.activo.is_(activo))
    sentencia = select(MonitoreoOpcion)
    if tipo_monitoreo_flujo_codigo:
        sentencia = sentencia.join(
            TipoMonitoreoFlujo,
            TipoMonitoreoFlujo.id == MonitoreoOpcion.tipo_monitoreo_flujo_id,
        )
        filtros.extend(
            [
                TipoMonitoreoFlujo.activo.is_(True),
                TipoMonitoreoFlujo.codigo.in_([tipo_monitoreo_flujo_codigo.upper(), TIPO_FLUJO_AMBOS]),
            ]
        )
    opciones = list(
        db.scalars(
            sentencia
            .where(*filtros)
            .order_by(MonitoreoOpcion.tipo_monitoreo_alerta_id, MonitoreoOpcion.orden)
        )
    )
    return [_monitoreo_opcion_respuesta(opcion) for opcion in opciones]


@router.get(
    "/monitoreo/tipos-alerta/{tipo_monitoreo_alerta_id}/opciones",
    response_model=list[MonitoreoOpcionRespuesta],
    tags=["monitoreo"],
    summary="Listar opciones por tipo de monitoreo de alerta",
)
def listar_opciones_por_tipo_monitoreo_alerta(
    tipo_monitoreo_alerta_id: int,
    tipo_monitoreo_flujo_codigo: str | None = TIPO_FLUJO_ALERTA,
    activo: bool | None = True,
    db: Session = Depends(get_db),
) -> list[MonitoreoOpcionRespuesta]:
    if db.get(TipoMonitoreoAlerta, tipo_monitoreo_alerta_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Tipo de alerta no encontrado.",
        )
    return listar_monitoreo_opciones(
        tipo_monitoreo_alerta_id=tipo_monitoreo_alerta_id,
        tipo_monitoreo_flujo_codigo=tipo_monitoreo_flujo_codigo,
        activo=activo,
        db=db,
    )


@router.get(
    "/monitoreo/recomendaciones",
    response_model=list[MonitoreoRecomendacionRespuesta],
    tags=["monitoreo"],
    summary="Listar recomendaciones de monitoreo",
)
def listar_monitoreo_recomendaciones(
    tipo_monitoreo_alerta_id: int | None = None,
    activo: bool | None = True,
    db: Session = Depends(get_db),
) -> list[MonitoreoRecomendacionRespuesta]:
    filtros = []
    if tipo_monitoreo_alerta_id is not None:
        filtros.append(MonitoreoRecomendacion.tipo_monitoreo_alerta_id == tipo_monitoreo_alerta_id)
    if activo is not None:
        filtros.append(MonitoreoRecomendacion.activo.is_(activo))
    recomendaciones = list(
        db.scalars(
            select(MonitoreoRecomendacion)
            .where(*filtros)
            .order_by(MonitoreoRecomendacion.tipo_monitoreo_alerta_id, MonitoreoRecomendacion.orden)
        )
    )
    return [_monitoreo_recomendacion_respuesta(recomendacion) for recomendacion in recomendaciones]


@router.get(
    "/monitoreo/tipos-alerta/{tipo_monitoreo_alerta_id}/recomendaciones",
    response_model=list[MonitoreoRecomendacionRespuesta],
    tags=["monitoreo"],
    summary="Listar recomendaciones por tipo de monitoreo de alerta",
)
def listar_recomendaciones_por_tipo_monitoreo_alerta(
    tipo_monitoreo_alerta_id: int,
    activo: bool | None = True,
    db: Session = Depends(get_db),
) -> list[MonitoreoRecomendacionRespuesta]:
    if db.get(TipoMonitoreoAlerta, tipo_monitoreo_alerta_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Tipo de alerta no encontrado.",
        )
    return listar_monitoreo_recomendaciones(tipo_monitoreo_alerta_id=tipo_monitoreo_alerta_id, activo=activo, db=db)


@router.post(
    "/webhook",
    response_model=TelegramWebhookRespuesta,
    tags=["webhook"],
    summary="Recibir mensajes entrantes de Telegram y registrar contactos",
)
def recibir_webhook_telegram(
    update: dict[str, Any],
    db: Session = Depends(get_db),
    sender: TelegramSender | None = Depends(get_optional_telegram_sender),
) -> TelegramWebhookRespuesta:
    if cola.get_settings().barridos_async:
        nuevo = cola.recibir(db, update)
        if nuevo and update.get("callback_query"):
            _responder_callback_si_es_posible(sender, update["callback_query"].get("id"))
        return TelegramWebhookRespuesta(estado="ENCOLADO" if nuevo else "DUPLICADO", mensaje="Recibido")
    return procesar_update(update, db, sender)


def procesar_update(update: dict[str, Any], db: Session, sender: TelegramSender | None) -> TelegramWebhookRespuesta:
    poll_answer = update.get("poll_answer")
    if isinstance(poll_answer, dict):
        if cola.get_settings().barridos_async and poll_answer.get("poll_id"):
            usuario = (poll_answer.get("user") or {}).get("id")
            contacto = _contacto_por_telegram_user_id(db, int(usuario)) if usuario else None
            reg = _interaccion_barrido_activa_por_contacto(db, contacto.id) if contacto else None
            if reg and (reg.parametros or {}).get("poll_id") == poll_answer["poll_id"]:
                return _recibir_opcion_monitoreo_barrido(poll_answer, db, sender)
        respuesta_alerta = _recibir_opcion_monitoreo_alerta(poll_answer, db, sender)
        if respuesta_alerta is not None:
            return respuesta_alerta
        return _recibir_opcion_monitoreo_barrido(poll_answer, db, sender)

    callback_query = update.get("callback_query")
    if isinstance(callback_query, dict):
        return _recibir_callback_menu_principal(callback_query, db, sender)

    message = update.get("message") or update.get("edited_message")
    if not isinstance(message, dict):
        return TelegramWebhookRespuesta(estado="IGNORADO", mensaje="Update sin mensaje.")

    chat = message.get("chat") or {}
    origen = message.get("from") or {}
    texto = str(message.get("text") or "").strip()
    chat_id = chat.get("id")
    telegram_user_id = origen.get("id") or chat_id
    if chat_id is None or telegram_user_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El update no contiene message.chat.id.",
        )

    nombres = _nombre_desde_update(origen, chat)

    if (cola.get_settings().barridos_async and texto.lower() == "/progreso"
            and _es_administrador(int(telegram_user_id))
            and _contacto_autorizado_por_identidad(db, int(chat_id), int(telegram_user_id))):
        filas = cola.progreso(db)
        mensaje = ("Barrido " + str(filas[0].barrido) + "\n" + "\n".join(
            f"{f.estado}: {f.total}" for f in filas)) if filas else "Sin barridos en cola."
        _responder_si_es_posible(sender, int(chat_id), mensaje)
        return TelegramWebhookRespuesta(estado="PROGRESO", mensaje=mensaje)

    if _es_comando_scripts(texto):
        contacto = _contacto_autorizado_por_identidad(db, int(chat_id), int(telegram_user_id))
        if contacto is None:
            _responder_acceso_no_autorizado_si_es_posible(sender, int(chat_id))
            return TelegramWebhookRespuesta(
                estado="ACCESO_NO_AUTORIZADO",
                mensaje=MENSAJE_ACCESO_NO_AUTORIZADO,
                chat_id=int(chat_id),
            )
        if not _es_administrador(int(telegram_user_id)):
            _responder_si_es_posible(sender, int(chat_id), "No tiene permisos para ejecutar scripts.")
            return TelegramWebhookRespuesta(
                estado="SCRIPT_NO_AUTORIZADO",
                mensaje="El usuario no tiene permisos para ejecutar scripts.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        _mostrar_menu_scripts_si_es_posible(db, sender, contacto.chat_id)
        return TelegramWebhookRespuesta(
            estado="MENU_SCRIPTS",
            mensaje="Se mostro el menu de scripts.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    if _es_comando_reportes(texto):
        contacto = _contacto_autorizado_por_identidad(db, int(chat_id), int(telegram_user_id))
        if contacto is None:
            _responder_acceso_no_autorizado_si_es_posible(sender, int(chat_id))
            return TelegramWebhookRespuesta(
                estado="ACCESO_NO_AUTORIZADO",
                mensaje=MENSAJE_ACCESO_NO_AUTORIZADO,
                chat_id=int(chat_id),
            )
        if not _es_administrador(int(telegram_user_id)):
            _responder_si_es_posible(sender, int(chat_id), "No tiene permisos para generar reportes.")
            return TelegramWebhookRespuesta(
                estado="REPORTE_NO_AUTORIZADO",
                mensaje="El usuario no tiene permisos para generar reportes.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        partes = texto.strip().split(maxsplit=1)
        if len(partes) == 2:
            return _estadisticas_barrido(db, sender, int(chat_id), partes[1])
        return _historial_barridos(db, sender, int(chat_id))

    if _es_inicio_o_menu(texto):
        contacto = _contacto_autorizado_por_identidad(db, int(chat_id), int(telegram_user_id))
        if contacto is None:
            if _es_inicio_registro(texto):
                _iniciar_registro_telefono(db, int(chat_id), sender)
                return TelegramWebhookRespuesta(
                    estado="ESPERANDO_TELEFONO",
                    mensaje="Se solicito el telefono institucional.",
                    chat_id=int(chat_id),
                )
            _responder_acceso_no_autorizado_si_es_posible(sender, int(chat_id))
            return TelegramWebhookRespuesta(
                estado="ACCESO_NO_AUTORIZADO",
                mensaje=MENSAJE_ACCESO_NO_AUTORIZADO,
                chat_id=int(chat_id),
            )
        _mostrar_menu_principal_si_es_posible(db, sender, contacto, nombres)
        return TelegramWebhookRespuesta(
            estado="MENU_PRINCIPAL",
            mensaje="Contacto inicial registrado. Se mostro el menu principal.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    if _es_comando_registro(texto):
        _iniciar_registro_telefono(db, int(chat_id), sender)
        return TelegramWebhookRespuesta(
            estado="ESPERANDO_TELEFONO",
            mensaje="Se solicito el telefono institucional.",
            chat_id=int(chat_id),
        )

    if _es_opcion_reporte_barrido(texto):
        contacto = _contacto_autorizado_por_identidad(db, int(chat_id), int(telegram_user_id))
        if contacto is None:
            _responder_acceso_no_autorizado_si_es_posible(sender, int(chat_id))
            return TelegramWebhookRespuesta(
                estado="ACCESO_NO_AUTORIZADO",
                mensaje=MENSAJE_ACCESO_NO_AUTORIZADO,
                chat_id=int(chat_id),
            )
        return _seleccionar_reporte_barrido(db, contacto, sender)

    if _es_opcion_reporte_evento(texto):
        contacto = _contacto_autorizado_por_identidad(db, int(chat_id), int(telegram_user_id))
        if contacto is None:
            _responder_acceso_no_autorizado_si_es_posible(sender, int(chat_id))
            return TelegramWebhookRespuesta(
                estado="ACCESO_NO_AUTORIZADO",
                mensaje=MENSAJE_ACCESO_NO_AUTORIZADO,
                chat_id=int(chat_id),
            )
        return _seleccionar_reporte_evento(db, contacto, sender)

    foto = _extraer_foto_de_mensaje(message)
    if foto:
        media_group_id = message.get("media_group_id")
        media_group_id_texto = str(media_group_id) if media_group_id else None
        contacto = _contacto_autorizado_por_identidad(db, int(chat_id), int(telegram_user_id))
        if contacto is None:
            _responder_acceso_no_autorizado_si_es_posible(sender, int(chat_id))
            return TelegramWebhookRespuesta(
                estado="ACCESO_NO_AUTORIZADO",
                mensaje=MENSAJE_ACCESO_NO_AUTORIZADO,
                chat_id=int(chat_id),
            )

        registro_evento = _interaccion_evento_activa_por_contacto(db, contacto.id)
        paso_evento = (registro_evento.parametros or {}).get("paso") if registro_evento else None
        parametros_evento = dict(registro_evento.parametros or {}) if registro_evento else {}
        if (
            registro_evento is not None
            and parametros_evento.get("flujo") == FLUJO_REPORTE_ALERTA
            and paso_evento == PASO_ALERTA_FOTO
        ):
            registro_evento, evento = _guardar_foto_y_finalizar_alerta(
                db=db,
                contacto=contacto,
                registro=registro_evento,
                foto=foto,
                media_group_id=media_group_id_texto,
            )
            _enviar_recomendaciones_monitoreo_si_es_posible(
                db=db,
                sender=sender,
                chat_id=int(chat_id),
                tipo_monitoreo_alerta_id=evento.tipo_monitoreo_alerta_id,
            )
            _responder_si_es_posible(
                sender,
                int(chat_id),
                (
                    f"¡Muchas gracias por tu reporte, {_nombre_usuario(contacto)}!, la SNGR agradece tu aporte "
                    "para actuar oportunamente. Si conoces de otra alerta, no dudes en enviarme tu reporte."
                ),
                reply_markup=_quitar_teclado_personalizado(),
            )
            return TelegramWebhookRespuesta(
                estado="REPORTE_ALERTA_GUARDADO",
                mensaje=f"Reporte de alerta guardado con id {evento.id}.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        registro_barrido = _interaccion_barrido_activa_por_contacto(db, contacto.id)
        parametros_barrido = dict(registro_barrido.parametros or {}) if registro_barrido else {}
        if (
            registro_barrido is not None
            and parametros_barrido.get("flujo") == FLUJO_REPORTE_BARRIDO
            and parametros_barrido.get("paso") == PASO_BARRIDO_FOTO
        ):
            registro_barrido, respuesta_barrido, barrido, opcion_barrido = _guardar_foto_y_finalizar_barrido(
                db=db,
                contacto=contacto,
                registro=registro_barrido,
                foto=foto,
                media_group_id=media_group_id_texto,
            )
            _enviar_recomendaciones_monitoreo_si_es_posible(
                db=db,
                sender=sender,
                chat_id=int(chat_id),
                tipo_monitoreo_alerta_id=barrido.tipo_monitoreo_alerta_id,
            )
            _responder_si_es_posible(
                sender,
                int(chat_id),
                (
                    f"¡Muchas gracias por tu reporte, {_nombre_usuario(contacto)}!, la SNGR agradece tu aporte "
                    "para actuar oportunamente. Si conoces de otra alerta, no dudes en enviarme tu reporte."
                ),
                reply_markup=_quitar_teclado_personalizado(),
            )
            return TelegramWebhookRespuesta(
                estado="BARRIDO_REGISTRADO",
                mensaje=f"Barrido {barrido.id} guardado con nivel {opcion_barrido.nombre}.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        if (
            registro_evento is not None
            and media_group_id_texto
            and parametros_evento.get("media_group_id") == media_group_id_texto
            and paso_evento != PASO_EVENTO_FOTO
        ):
            return TelegramWebhookRespuesta(
                estado="FOTO_EVENTO_IGNORADA",
                mensaje="Foto adicional ignorada porque ya se guardo la primera imagen del album.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        if registro_evento is None or paso_evento != PASO_EVENTO_FOTO:
            _responder_si_es_posible(
                sender,
                int(chat_id),
                "Primero seleccione Reporte de evento en el menu.",
            )
            _mostrar_menu_principal_si_es_posible(db, sender, contacto, nombres)
            return TelegramWebhookRespuesta(
                estado="FLUJO_REQUERIDO",
                mensaje="Se recibio foto, pero no hay reporte de evento esperando foto.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )

        _guardar_foto_evento(db, registro_evento, foto, media_group_id_texto)
        mensaje_foto = "Foto recibida. Describa brevemente el evento."
        if media_group_id_texto:
            mensaje_foto = (
                "Foto recibida. Si envio varias imagenes, solo se usara la primera. "
                "Describa brevemente el evento."
            )
        _responder_si_es_posible(sender, int(chat_id), mensaje_foto)
        return TelegramWebhookRespuesta(
            estado="FOTO_EVENTO_RECIBIDA",
            mensaje="Foto guardada temporalmente para el reporte de evento.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    location = message.get("location")
    if isinstance(location, dict):
        contacto = _contacto_autorizado_por_identidad(db, int(chat_id), int(telegram_user_id))
        if contacto is None:
            _responder_acceso_no_autorizado_si_es_posible(sender, int(chat_id))
            return TelegramWebhookRespuesta(
                estado="ACCESO_NO_AUTORIZADO",
                mensaje=MENSAJE_ACCESO_NO_AUTORIZADO,
                chat_id=int(chat_id),
            )

        registro_evento = _interaccion_evento_activa_por_contacto(db, contacto.id)
        paso_evento = (registro_evento.parametros or {}).get("paso") if registro_evento else None
        if registro_evento is not None:
            parametros_evento = dict(registro_evento.parametros or {})
            if parametros_evento.get("flujo") == FLUJO_REPORTE_ALERTA and paso_evento == PASO_ALERTA_UBICACION:
                _guardar_ubicacion_alerta(
                    db=db,
                    registro=registro_evento,
                    latitud=float(location["latitude"]),
                    longitud=float(location["longitude"]),
                )
                _responder_si_es_posible(
                    sender,
                    int(chat_id),
                    (
                        f"Gracias {_nombre_usuario(contacto)}, ahora por favor puedes redactar el nombre de la "
                        "comunidad y una descripcion breve de lo que esta sucediendo:"
                    ),
                )
                return TelegramWebhookRespuesta(
                    estado="ALERTA_UBICACION_RECIBIDA",
                    mensaje="Ubicacion guardada temporalmente para el reporte de alerta.",
                    contacto_id=contacto.id,
                    telefono=contacto.telefono,
                    chat_id=contacto.chat_id,
                )

            if parametros_evento.get("flujo") == FLUJO_REPORTE_ALERTA:
                if paso_evento == PASO_ALERTA_DESCRIPCION:
                    mensaje_alerta = (
                        f"Gracias {_nombre_usuario(contacto)}, ahora por favor puedes redactar el nombre de la "
                        "comunidad y una descripcion breve de lo que esta sucediendo:"
                    )
                elif paso_evento == PASO_ALERTA_RIESGO_PERSONAS:
                    mensaje_alerta = "¿Puedes visualizar si existen personas en riesgo?"
                elif paso_evento == PASO_ALERTA_CANTIDAD_PERSONAS:
                    mensaje_alerta = "Aproximadamente, ¿cuantas personas estan en riesgo?"
                elif paso_evento == PASO_ALERTA_FOTO:
                    mensaje_alerta = "¡Perfecto!, para finalizar ayudame con una fotografia 📷 de la alerta para mayor detalle:"
                else:
                    mensaje_alerta = "El reporte de alerta ya tiene una ubicacion registrada."
                _responder_si_es_posible(sender, int(chat_id), mensaje_alerta)
                return TelegramWebhookRespuesta(
                    estado="ALERTA_UBICACION_IGNORADA",
                    mensaje="Se recibio ubicacion, pero no corresponde al paso actual del reporte de alerta.",
                    contacto_id=contacto.id,
                    telefono=contacto.telefono,
                    chat_id=contacto.chat_id,
                )

            if paso_evento == PASO_EVENTO_UBICACION:
                registro_evento, evento = _guardar_reporte_evento(
                    db=db,
                    contacto=contacto,
                    registro=registro_evento,
                    latitud=float(location["latitude"]),
                    longitud=float(location["longitude"]),
                )
                _responder_si_es_posible(
                    sender,
                    int(chat_id),
                    "Reporte de evento guardado correctamente.",
                    reply_markup=_quitar_teclado_personalizado(),
                )
                return TelegramWebhookRespuesta(
                    estado="REPORTE_EVENTO_GUARDADO",
                    mensaje=f"Reporte de evento guardado con id {evento.id}.",
                    contacto_id=contacto.id,
                    telefono=contacto.telefono,
                    chat_id=contacto.chat_id,
                )

            if paso_evento == PASO_EVENTO_FOTO:
                _responder_si_es_posible(sender, int(chat_id), "Primero envie una foto 📷 del evento.")
                return TelegramWebhookRespuesta(
                    estado="FOTO_EVENTO_REQUERIDA",
                    mensaje="Se recibio ubicacion, pero el reporte de evento espera una foto.",
                    contacto_id=contacto.id,
                    telefono=contacto.telefono,
                    chat_id=contacto.chat_id,
                )

            if paso_evento == PASO_EVENTO_DESCRIPCION:
                _responder_si_es_posible(sender, int(chat_id), "Primero describa brevemente el evento.")
                return TelegramWebhookRespuesta(
                    estado="DESCRIPCION_EVENTO_REQUERIDA",
                    mensaje="Se recibio ubicacion, pero el reporte de evento espera descripcion.",
                    contacto_id=contacto.id,
                    telefono=contacto.telefono,
                    chat_id=contacto.chat_id,
                )

        registro = _interaccion_barrido_activa_por_contacto(db, contacto.id)
        if registro is None:
            _responder_si_es_posible(
                sender,
                int(chat_id),
                "Primero seleccione Reporte de barrido en el menu.",
            )
            _mostrar_menu_principal_si_es_posible(db, sender, contacto, nombres)
            return TelegramWebhookRespuesta(
                estado="FLUJO_REQUERIDO",
                mensaje="Se recibio ubicacion, pero no hay reporte de barrido activo.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )

        parametros = dict(registro.parametros or {})
        if parametros.get("flujo") == FLUJO_REPORTE_BARRIDO and parametros.get("paso") == PASO_BARRIDO_UBICACION:
            _guardar_ubicacion_barrido(
                db=db,
                registro=registro,
                latitud=float(location["latitude"]),
                longitud=float(location["longitude"]),
            )
            _responder_si_es_posible(
                sender,
                int(chat_id),
                (
                    f"Gracias {_nombre_usuario(contacto)}, ahora por favor puedes redactar el nombre de la "
                    "comunidad y una descripcion breve de lo que esta sucediendo:"
                ),
            )
            return TelegramWebhookRespuesta(
                estado="BARRIDO_UBICACION_RECIBIDA",
                mensaje="Ubicacion guardada temporalmente para el barrido.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )
        if parametros.get("flujo") == FLUJO_REPORTE_BARRIDO:
            paso_barrido = parametros.get("paso")
            if paso_barrido == PASO_BARRIDO_ENCUESTA:
                mensaje_barrido = "Primero seleccione el nivel de alerta en la encuesta."
            elif paso_barrido == PASO_BARRIDO_DESCRIPCION:
                mensaje_barrido = (
                    f"Gracias {_nombre_usuario(contacto)}, ahora por favor puedes redactar el nombre de la "
                    "comunidad y una descripcion breve de lo que esta sucediendo:"
                )
            elif paso_barrido == PASO_BARRIDO_RIESGO_PERSONAS:
                mensaje_barrido = "¿Puedes visualizar si existen personas en riesgo?"
            elif paso_barrido == PASO_BARRIDO_CANTIDAD_PERSONAS:
                mensaje_barrido = "Aproximadamente, ¿cuantas personas estan en riesgo?"
            elif paso_barrido == PASO_BARRIDO_FOTO:
                mensaje_barrido = "¡Perfecto!, para finalizar ayudame con una fotografia 📷 de la alerta para mayor detalle:"
            else:
                mensaje_barrido = "El reporte de barrido ya tiene una ubicacion registrada."
            _responder_si_es_posible(sender, int(chat_id), mensaje_barrido)
            return TelegramWebhookRespuesta(
                estado="BARRIDO_UBICACION_IGNORADA",
                mensaje="Se recibio ubicacion, pero no corresponde al paso actual del barrido.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )

        parametros["telefono"] = contacto.telefono
        parametros["flujo"] = FLUJO_REPORTE_BARRIDO
        parametros["ubicacion_pendiente"] = {
            "latitud": float(location["latitude"]),
            "longitud": float(location["longitude"]),
        }
        registro.parametros = parametros
        registro.estado = "PROCESANDO"
        db.commit()
        db.refresh(registro)
        _enviar_opciones_monitoreo_barrido_si_es_posible(db, sender, int(chat_id), registro)
        return TelegramWebhookRespuesta(
            estado="UBICACION_RECIBIDA",
            mensaje="Ubicacion guardada temporalmente para el barrido.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    if texto:
        contacto_evento = _contacto_autorizado_por_identidad(db, int(chat_id), int(telegram_user_id))
        registro_evento = (
            _interaccion_evento_activa_por_contacto(db, contacto_evento.id) if contacto_evento is not None else None
        )
        paso_evento = (registro_evento.parametros or {}).get("paso") if registro_evento else None
        parametros_evento = dict(registro_evento.parametros or {}) if registro_evento else {}
        if contacto_evento and registro_evento and parametros_evento.get("flujo") == FLUJO_REPORTE_ALERTA:
            if paso_evento == PASO_ALERTA_UBICACION:
                _responder_si_es_posible(
                    sender,
                    int(chat_id),
                    (
                        f"Por favor {_nombre_usuario(contacto_evento)}, ayudame enviando tu ubicacion 📍 actual que "
                        "es donde se esta desarrollando esta alerta:"
                    ),
                    reply_markup=_teclado_solicitar_ubicacion(),
                )
                return TelegramWebhookRespuesta(
                    estado="ALERTA_UBICACION_REQUERIDA",
                    mensaje="El reporte de alerta espera ubicacion.",
                    contacto_id=contacto_evento.id,
                    telefono=contacto_evento.telefono,
                    chat_id=contacto_evento.chat_id,
                )
            if paso_evento == PASO_ALERTA_DESCRIPCION:
                if len(texto) > 200:
                    _responder_si_es_posible(
                        sender,
                        int(chat_id),
                        "La descripcion debe tener maximo 200 caracteres. Por favor envie una descripcion mas corta.",
                    )
                    return TelegramWebhookRespuesta(
                        estado="ALERTA_DESCRIPCION_MUY_LARGA",
                        mensaje="La descripcion supera los 200 caracteres.",
                        contacto_id=contacto_evento.id,
                        telefono=contacto_evento.telefono,
                        chat_id=contacto_evento.chat_id,
                    )
                if _contiene_emoji(texto):
                    _responder_si_es_posible(
                        sender,
                        int(chat_id),
                        "La descripcion no debe contener emojis. Por favor envie el texto sin emojis.",
                    )
                    return TelegramWebhookRespuesta(
                        estado="ALERTA_DESCRIPCION_CON_EMOJI",
                        mensaje="La descripcion contiene emojis.",
                        contacto_id=contacto_evento.id,
                        telefono=contacto_evento.telefono,
                        chat_id=contacto_evento.chat_id,
                    )
                _guardar_descripcion_alerta(db, registro_evento, texto)
                _responder_si_es_posible(
                    sender,
                    int(chat_id),
                    "¿Puedes visualizar si existen personas en riesgo?",
                    reply_markup=_teclado_riesgo_personas(),
                )
                return TelegramWebhookRespuesta(
                    estado="ALERTA_DESCRIPCION_RECIBIDA",
                    mensaje="Descripcion guardada temporalmente para el reporte de alerta.",
                    contacto_id=contacto_evento.id,
                    telefono=contacto_evento.telefono,
                    chat_id=contacto_evento.chat_id,
                )
            if paso_evento == PASO_ALERTA_RIESGO_PERSONAS:
                _responder_si_es_posible(
                    sender,
                    int(chat_id),
                    "¿Puedes visualizar si existen personas en riesgo?",
                    reply_markup=_teclado_riesgo_personas(),
                )
                return TelegramWebhookRespuesta(
                    estado="ALERTA_RIESGO_PERSONAS_REQUERIDO",
                    mensaje="El reporte de alerta espera seleccionar si existen personas en riesgo.",
                    contacto_id=contacto_evento.id,
                    telefono=contacto_evento.telefono,
                    chat_id=contacto_evento.chat_id,
                )
            if paso_evento == PASO_ALERTA_CANTIDAD_PERSONAS:
                if not PATRON_CANTIDAD_PERSONAS.fullmatch(texto):
                    _responder_si_es_posible(
                        sender,
                        int(chat_id),
                        "Ingrese solo numeros, maximo 6 digitos.",
                    )
                    return TelegramWebhookRespuesta(
                        estado="ALERTA_CANTIDAD_PERSONAS_INVALIDA",
                        mensaje="La cantidad de personas en riesgo debe tener maximo 6 digitos numericos.",
                        contacto_id=contacto_evento.id,
                        telefono=contacto_evento.telefono,
                        chat_id=contacto_evento.chat_id,
                    )
                _guardar_cantidad_personas_alerta(db, registro_evento, int(texto))
                _responder_si_es_posible(
                    sender,
                    int(chat_id),
                    "¡Perfecto!, para finalizar ayudame con una fotografia 📷 de la alerta para mayor detalle:",
                )
                return TelegramWebhookRespuesta(
                    estado="ALERTA_CANTIDAD_PERSONAS_RECIBIDA",
                    mensaje="Cantidad de personas en riesgo guardada temporalmente.",
                    contacto_id=contacto_evento.id,
                    telefono=contacto_evento.telefono,
                    chat_id=contacto_evento.chat_id,
                )
            if paso_evento == PASO_ALERTA_FOTO:
                _responder_si_es_posible(
                    sender,
                    int(chat_id),
                    "¡Perfecto!, para finalizar ayudame con una fotografia 📷 de la alerta para mayor detalle:",
                )
                return TelegramWebhookRespuesta(
                    estado="ALERTA_FOTO_REQUERIDA",
                    mensaje="El reporte de alerta espera una fotografia.",
                    contacto_id=contacto_evento.id,
                    telefono=contacto_evento.telefono,
                    chat_id=contacto_evento.chat_id,
                )
        contacto_barrido_texto = contacto_evento
        registro_barrido_texto = (
            _interaccion_barrido_activa_por_contacto(db, contacto_barrido_texto.id)
            if contacto_barrido_texto is not None
            else None
        )
        parametros_barrido_texto = dict(registro_barrido_texto.parametros or {}) if registro_barrido_texto else {}
        paso_barrido_texto = parametros_barrido_texto.get("paso")
        if (
            contacto_barrido_texto
            and registro_barrido_texto
            and parametros_barrido_texto.get("flujo") == FLUJO_REPORTE_BARRIDO
        ):
            if paso_barrido_texto == PASO_BARRIDO_UBICACION:
                _responder_si_es_posible(
                    sender,
                    int(chat_id),
                    (
                        f"Por favor {_nombre_usuario(contacto_barrido_texto)}, ayudame enviando tu ubicacion 📍 actual "
                        "que es donde se esta desarrollando esta alerta:"
                    ),
                    reply_markup=_teclado_solicitar_ubicacion(),
                )
                return TelegramWebhookRespuesta(
                    estado="BARRIDO_UBICACION_REQUERIDA",
                    mensaje="El barrido espera ubicacion.",
                    contacto_id=contacto_barrido_texto.id,
                    telefono=contacto_barrido_texto.telefono,
                    chat_id=contacto_barrido_texto.chat_id,
                )
            if paso_barrido_texto == PASO_BARRIDO_DESCRIPCION:
                if len(texto) > 200:
                    _responder_si_es_posible(
                        sender,
                        int(chat_id),
                        "La descripcion debe tener maximo 200 caracteres. Por favor envie una descripcion mas corta.",
                    )
                    return TelegramWebhookRespuesta(
                        estado="BARRIDO_DESCRIPCION_MUY_LARGA",
                        mensaje="La descripcion supera los 200 caracteres.",
                        contacto_id=contacto_barrido_texto.id,
                        telefono=contacto_barrido_texto.telefono,
                        chat_id=contacto_barrido_texto.chat_id,
                    )
                if _contiene_emoji(texto):
                    _responder_si_es_posible(
                        sender,
                        int(chat_id),
                        "La descripcion no debe contener emojis. Por favor envie el texto sin emojis.",
                    )
                    return TelegramWebhookRespuesta(
                        estado="BARRIDO_DESCRIPCION_CON_EMOJI",
                        mensaje="La descripcion contiene emojis.",
                        contacto_id=contacto_barrido_texto.id,
                        telefono=contacto_barrido_texto.telefono,
                        chat_id=contacto_barrido_texto.chat_id,
                    )
                _guardar_descripcion_barrido(db, registro_barrido_texto, texto)
                _responder_si_es_posible(
                    sender,
                    int(chat_id),
                    "¿Puedes visualizar si existen personas en riesgo?",
                    reply_markup=_teclado_riesgo_personas(),
                )
                return TelegramWebhookRespuesta(
                    estado="BARRIDO_DESCRIPCION_RECIBIDA",
                    mensaje="Descripcion guardada temporalmente para el barrido.",
                    contacto_id=contacto_barrido_texto.id,
                    telefono=contacto_barrido_texto.telefono,
                    chat_id=contacto_barrido_texto.chat_id,
                )
            if paso_barrido_texto == PASO_BARRIDO_RIESGO_PERSONAS:
                _responder_si_es_posible(
                    sender,
                    int(chat_id),
                    "¿Puedes visualizar si existen personas en riesgo?",
                    reply_markup=_teclado_riesgo_personas(),
                )
                return TelegramWebhookRespuesta(
                    estado="BARRIDO_RIESGO_PERSONAS_REQUERIDO",
                    mensaje="El barrido espera seleccionar si existen personas en riesgo.",
                    contacto_id=contacto_barrido_texto.id,
                    telefono=contacto_barrido_texto.telefono,
                    chat_id=contacto_barrido_texto.chat_id,
                )
            if paso_barrido_texto == PASO_BARRIDO_CANTIDAD_PERSONAS:
                if not PATRON_CANTIDAD_PERSONAS.fullmatch(texto):
                    _responder_si_es_posible(sender, int(chat_id), "Ingrese solo numeros, maximo 6 digitos.")
                    return TelegramWebhookRespuesta(
                        estado="BARRIDO_CANTIDAD_PERSONAS_INVALIDA",
                        mensaje="La cantidad de personas en riesgo debe tener maximo 6 digitos numericos.",
                        contacto_id=contacto_barrido_texto.id,
                        telefono=contacto_barrido_texto.telefono,
                        chat_id=contacto_barrido_texto.chat_id,
                    )
                _guardar_cantidad_personas_barrido(db, registro_barrido_texto, int(texto))
                _responder_si_es_posible(
                    sender,
                    int(chat_id),
                    "¡Perfecto!, para finalizar ayudame con una fotografia 📷 de la alerta para mayor detalle:",
                )
                return TelegramWebhookRespuesta(
                    estado="BARRIDO_CANTIDAD_PERSONAS_RECIBIDA",
                    mensaje="Cantidad de personas en riesgo guardada temporalmente.",
                    contacto_id=contacto_barrido_texto.id,
                    telefono=contacto_barrido_texto.telefono,
                    chat_id=contacto_barrido_texto.chat_id,
                )
            if paso_barrido_texto == PASO_BARRIDO_FOTO:
                _responder_si_es_posible(
                    sender,
                    int(chat_id),
                    "¡Perfecto!, para finalizar ayudame con una fotografia 📷 de la alerta para mayor detalle:",
                )
                return TelegramWebhookRespuesta(
                    estado="BARRIDO_FOTO_REQUERIDA",
                    mensaje="El barrido espera una fotografia.",
                    contacto_id=contacto_barrido_texto.id,
                    telefono=contacto_barrido_texto.telefono,
                    chat_id=contacto_barrido_texto.chat_id,
                )
        if contacto_evento and registro_evento and paso_evento == PASO_EVENTO_FOTO:
            _responder_si_es_posible(sender, int(chat_id), "Primero envie una foto 📷 del evento.")
            return TelegramWebhookRespuesta(
                estado="FOTO_EVENTO_REQUERIDA",
                mensaje="El reporte de evento espera una foto.",
                contacto_id=contacto_evento.id,
                telefono=contacto_evento.telefono,
                chat_id=contacto_evento.chat_id,
            )
        if contacto_evento and registro_evento and paso_evento == PASO_EVENTO_DESCRIPCION:
            _guardar_descripcion_evento(db, registro_evento, texto)
            _solicitar_ubicacion_evento_si_es_posible(sender, int(chat_id))
            return TelegramWebhookRespuesta(
                estado="DESCRIPCION_EVENTO_RECIBIDA",
                mensaje="Descripcion guardada temporalmente para el reporte de evento.",
                contacto_id=contacto_evento.id,
                telefono=contacto_evento.telefono,
                chat_id=contacto_evento.chat_id,
            )
        if contacto_evento and registro_evento and paso_evento == PASO_EVENTO_UBICACION:
            _responder_si_es_posible(
                sender,
                int(chat_id),
                MENSAJE_UBICACION_EVENTO_REQUERIDA,
                reply_markup=_teclado_solicitar_ubicacion(),
            )
            return TelegramWebhookRespuesta(
                estado="UBICACION_EVENTO_REQUERIDA",
                mensaje="El reporte de evento espera ubicacion.",
                contacto_id=contacto_evento.id,
                telefono=contacto_evento.telefono,
                chat_id=contacto_evento.chat_id,
            )

        contacto_barrido = contacto_evento or _contacto_autorizado_por_identidad(
            db,
            int(chat_id),
            int(telegram_user_id),
        )
        registro_barrido = (
            _interaccion_barrido_activa_por_contacto(db, contacto_barrido.id) if contacto_barrido is not None else None
        )
        if (
            contacto_barrido
            and registro_barrido
            and (registro_barrido.parametros or {}).get("flujo") == FLUJO_REPORTE_BARRIDO
            and not (registro_barrido.parametros or {}).get("ubicacion_pendiente")
        ):
            _responder_si_es_posible(
                sender,
                int(chat_id),
                MENSAJE_UBICACION_BARRIDO_REQUERIDA,
                reply_markup=_teclado_solicitar_ubicacion(),
            )
            return TelegramWebhookRespuesta(
                estado="UBICACION_REQUERIDA",
                mensaje="El reporte de barrido espera ubicacion.",
                contacto_id=contacto_barrido.id,
                telefono=contacto_barrido.telefono,
                chat_id=contacto_barrido.chat_id,
            )

    contacto = _contacto_autorizado_por_identidad(db, int(chat_id), int(telegram_user_id))
    registro = _interaccion_barrido_activa_por_contacto(db, contacto.id) if contacto is not None else None
    opcion_barrido = _opcion_barrido_desde_texto(db, registro, texto) if registro is not None else None
    if opcion_barrido is not None:
        if contacto is None:
            _responder_acceso_no_autorizado_si_es_posible(sender, int(chat_id))
            return TelegramWebhookRespuesta(
                estado="ACCESO_NO_AUTORIZADO",
                mensaje=MENSAJE_ACCESO_NO_AUTORIZADO,
                chat_id=int(chat_id),
            )

        ubicacion = (registro.parametros or {}).get("ubicacion_pendiente") if registro else None
        if not ubicacion:
            _responder_si_es_posible(
                sender,
                int(chat_id),
                MENSAJE_UBICACION_BARRIDO_REQUERIDA,
            )
            return TelegramWebhookRespuesta(
                estado="UBICACION_REQUERIDA",
                mensaje="Se recibio el nivel, pero no hay ubicacion pendiente.",
                contacto_id=contacto.id,
                telefono=contacto.telefono,
                chat_id=contacto.chat_id,
            )

        registro, respuesta_barrido, barrido, opcion_barrido = _guardar_barrido(
            db=db,
            contacto=contacto,
            opcion=opcion_barrido,
            latitud=float(ubicacion["latitud"]),
            longitud=float(ubicacion["longitud"]),
            registro=registro,
            observacion=f"Nivel recibido por Telegram: {texto}",
        )
        _responder_si_es_posible(
            sender,
            int(chat_id),
            "Barrido guardado correctamente.",
            reply_markup=_quitar_teclado_personalizado(),
        )
        return TelegramWebhookRespuesta(
            estado="BARRIDO_REGISTRADO",
            mensaje=f"Barrido {barrido.id} guardado con nivel {opcion_barrido.nombre}.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    telefono = _extraer_telefono_de_mensaje(message, texto)
    if telefono:
        if not _registro_telefono_pendiente(db, int(chat_id)):
            _responder_si_es_posible(
                sender,
                int(chat_id),
                "Para registrar su numero, primero escriba /registrar.",
            )
            return TelegramWebhookRespuesta(
                estado="REGISTRO_REQUERIDO",
                mensaje="Se recibio telefono, pero no hay registro de telefono pendiente.",
                chat_id=int(chat_id),
            )

        estado, mensaje, contacto = _registrar_telefono_autorizado(
            db=db,
            telegram_user_id=int(telegram_user_id),
            chat_id=int(chat_id),
            nombres=nombres,
            telefono=telefono,
        )
        if contacto is not None and estado != "TELEFONO_YA_REGISTRADO":
            _responder_si_es_posible(sender, int(chat_id), _mensaje_saludo_registro(contacto, nombres))
        else:
            _responder_si_es_posible(sender, int(chat_id), mensaje)
        return TelegramWebhookRespuesta(
            estado=estado,
            mensaje=mensaje,
            contacto_id=contacto.id if contacto else None,
            telefono=contacto.telefono if contacto else telefono,
            chat_id=contacto.chat_id if contacto else int(chat_id),
        )

    if contacto and contacto.telefono:
        _mostrar_menu_principal_si_es_posible(db, sender, contacto, nombres)
        return TelegramWebhookRespuesta(
            estado="MENU_PRINCIPAL",
            mensaje="Contacto registrado. Se mostro el menu principal.",
            contacto_id=contacto.id,
            telefono=contacto.telefono,
            chat_id=contacto.chat_id,
        )

    _responder_acceso_no_autorizado_si_es_posible(sender, int(chat_id))
    return TelegramWebhookRespuesta(
        estado="ACCESO_NO_AUTORIZADO",
        mensaje=MENSAJE_ACCESO_NO_AUTORIZADO,
        chat_id=int(chat_id),
    )


@router.post(
    "/boletines",
    response_model=EnvioFlujoRespuesta,
    status_code=status.HTTP_201_CREATED,
    tags=["boletines"],
    summary="Crear envio de boletin diario",
)
def crear_boletin(
    payload: CrearBoletinRequest,
    db: Session = Depends(get_db),
    sender: TelegramSender = Depends(get_telegram_sender),
) -> EnvioFlujoRespuesta:
    contactos = _contactos_activos_por_telefono(db, payload.telefonos)
    codigo = _codigo("BOLETIN", payload.codigo, payload.fecha_boletin)
    registros = []
    for contacto in contactos:
        titulo = payload.titulo or "Boletin diario"
        texto = f"{titulo}\n{payload.url_boletin}"
        registro = TelegramInteraccion(
            contacto_id=contacto.id,
            usuario_id=payload.usuario_id or contacto.usuario_id,
            tipo_interaccion=TIPO_BOLETIN,
            codigo=codigo,
            mensaje=texto,
            parametros={
                "canal": "TELEGRAM",
                "url_boletin": str(payload.url_boletin),
                "telefono": contacto.telefono,
                "titulo": payload.titulo,
                "fecha_boletin": (payload.fecha_boletin or date.today()).isoformat(),
            },
        )
        _marcar_envio(registro, sender, contacto.chat_id, texto)
        registros.append(registro)
    db.add_all(registros)
    db.commit()
    for registro in registros:
        db.refresh(registro)
    return _respuesta_envio(codigo, registros)


@router.get(
    "/barridos/tipo-alerta/{tipo_monitoreo_alerta_id}",
    response_model=list[BarridoResumenRespuesta],
    tags=["barridos"],
    summary="Listar barridos por tipo de alerta",
)
def listar_barridos(
    tipo_monitoreo_alerta_id: int,
    activo: bool | None = True,
    db: Session = Depends(get_db),
) -> list[BarridoResumenRespuesta]:
    tipo_monitoreo_alerta = _obtener_tipo_monitoreo_alerta_activa(db, tipo_monitoreo_alerta_id)
    filtros = [TelegramBarrido.tipo_monitoreo_alerta_id == tipo_monitoreo_alerta_id]
    if activo is not None:
        filtros.append(TelegramBarrido.activo.is_(activo))

    filas = db.execute(
        select(
            TelegramBarrido,
            func.count(TelegramBarridoRespuesta.id).label("total_respuestas"),
        )
        .outerjoin(
            TelegramBarridoRespuesta,
            and_(
                TelegramBarridoRespuesta.barrido_id == TelegramBarrido.id,
                TelegramBarridoRespuesta.activo.is_(True),
            ),
        )
        .where(*filtros)
        .group_by(TelegramBarrido.id)
        .order_by(TelegramBarrido.fecha_barrido.desc(), TelegramBarrido.id.desc())
    ).all()
    return [
        _barrido_resumen_respuesta(
            barrido=barrido,
            nombre_tipo_monitoreo_alerta=tipo_monitoreo_alerta.descripcion,
            total_respuestas=int(total_respuestas),
        )
        for barrido, total_respuestas in filas
    ]


@router.post(
    "/barridos/solicitudes",
    response_model=EnvioFlujoRespuesta,
    status_code=status.HTTP_201_CREATED,
    tags=["barridos"],
    summary="Crear solicitud diaria de barrido a GAD",
)
def solicitar_barrido(
    payload: SolicitarBarridoRequest,
    db: Session = Depends(get_db),
    sender: TelegramSender = Depends(get_telegram_sender),
) -> EnvioFlujoRespuesta:
    if cola.get_settings().barridos_piloto:
        raise HTTPException(409, "Envíos por lote suspendidos durante el piloto.")
    tipo_monitoreo_alerta = _obtener_tipo_monitoreo_alerta_activa(db, payload.tipo_monitoreo_alerta_id)
    if not _opciones_monitoreo_barrido_activas(db, tipo_monitoreo_alerta.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No existen niveles configurados para este tipo de alerta.",
        )
    contactos = _contactos_activos_por_telefono(db, payload.telefonos)
    fecha_barrido = payload.fecha_barrido or date.today()
    codigo = _codigo("BARRIDO", payload.codigo, fecha_barrido)
    mensaje = payload.mensaje or MENSAJE_SOLICITAR_UBICACION
    if cola.get_settings().barridos_async:
        _, barrido, registros = cola.lanzar(db, tipo_monitoreo_alerta, codigo, mensaje, fecha_barrido,
                                            contactos, payload.usuario_id)
        return _respuesta_envio(codigo, registros, barrido_id=barrido.id)
    barrido = _crear_cabecera_barrido(
        db=db,
        tipo_monitoreo_alerta_id=tipo_monitoreo_alerta.id,
        codigo=codigo,
        mensaje=mensaje,
    )
    registros = []
    for contacto in contactos:
        _iniciar_reporte_barrido(
            db=db,
            contacto=contacto,
            sender=sender,
            tipo_monitoreo_alerta_id=tipo_monitoreo_alerta.id,
            barrido_id=barrido.id,
            codigo=codigo,
            mensaje=mensaje,
            fecha_barrido=fecha_barrido,
            usuario_id=payload.usuario_id,
        )
        registro = _interaccion_barrido_activa_por_contacto(db, contacto.id)
        if registro is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="No se pudo crear la solicitud de barrido.",
            )
        registros.append(registro)
    for registro in registros:
        db.refresh(registro)
    return _respuesta_envio(codigo, registros, barrido_id=barrido.id)


@router.post(
    "/barridos/respuestas",
    response_model=BarridoGuardadoRespuesta,
    status_code=status.HTTP_201_CREATED,
    tags=["barridos"],
    summary="Registrar respuesta de barrido enviada por Telegram",
)
def registrar_respuesta_barrido(
    payload: RegistrarBarridoRequest,
    db: Session = Depends(get_db),
) -> BarridoGuardadoRespuesta:
    contacto = _contactos_activos_por_telefono(db, [payload.telefono])[0]
    opcion = _obtener_monitoreo_opcion_activa(db, payload.monitoreo_opcion_id)
    filtros = [
        TelegramInteraccion.contacto_id == contacto.id,
        TelegramInteraccion.tipo_interaccion == TIPO_BARRIDO,
        TelegramInteraccion.estado.in_(["PENDIENTE", "PROCESANDO"]),
    ]
    if payload.codigo:
        filtros.append(TelegramInteraccion.codigo == payload.codigo)

    registro = db.scalars(
        select(TelegramInteraccion).where(*filtros).order_by(TelegramInteraccion.fecha_interaccion.desc())
    ).first()
    registro, respuesta_barrido, barrido, opcion = _guardar_barrido(
        db=db,
        contacto=contacto,
        opcion=opcion,
        latitud=payload.latitud,
        longitud=payload.longitud,
        registro=registro,
        observacion=payload.observacion,
    )
    if payload.codigo and not registro.codigo:
        registro.codigo = payload.codigo
        db.commit()
        db.refresh(registro)

    return BarridoGuardadoRespuesta(
        id=registro.id,
        barrido_id=barrido.id,
        barrido_respuesta_id=respuesta_barrido.id,
        telefono=contacto.telefono,
        codigo=registro.codigo,
        estado=registro.estado,
        tipo_monitoreo_alerta_id=barrido.tipo_monitoreo_alerta_id,
        monitoreo_opcion_id=opcion.id,
        latitud=float(respuesta_barrido.latitud),
        longitud=float(respuesta_barrido.longitud),
    )


@router.get(
    "/barridos/respuestas",
    response_model=list[BarridoRespuestaDetalle],
    tags=["barridos"],
    summary="Listar todas las respuestas de barridos",
)
@router.get(
    "/reportes/barridos",
    response_model=list[BarridoRespuestaDetalle],
    tags=["reportes"],
    summary="Reporte de todos los barridos",
    description="Devuelve el reporte de todos los barridos registrados.",
)
def listar_respuestas_barridos(
    db: Session = Depends(get_db),
) -> list[BarridoRespuestaDetalle]:
    filas = db.execute(
        select(
            TelegramBarridoRespuesta,
            TelegramBarrido,
            TipoMonitoreoAlerta.descripcion.label("nombre_tipo_monitoreo_alerta"),
            MonitoreoOpcion.nombre.label("nombre_opcion_monitoreo"),
            TelegramContacto.telefono,
            TelegramContacto.nombres,
        )
        .join(TelegramBarrido, TelegramBarrido.id == TelegramBarridoRespuesta.barrido_id)
        .outerjoin(TipoMonitoreoAlerta, TipoMonitoreoAlerta.id == TelegramBarrido.tipo_monitoreo_alerta_id)
        .outerjoin(MonitoreoOpcion, MonitoreoOpcion.id == TelegramBarridoRespuesta.monitoreo_opcion_id)
        .outerjoin(TelegramContacto, TelegramContacto.id == TelegramBarridoRespuesta.contacto_id)
        .where(
            TelegramBarrido.activo.is_(True),
            TelegramBarridoRespuesta.activo.is_(True),
        )
        .order_by(
            TelegramBarrido.fecha_barrido.desc(),
            TelegramBarrido.id.desc(),
            TelegramBarridoRespuesta.fecha_respuesta.desc(),
        )
    ).all()

    respuesta: list[BarridoRespuestaDetalle] = []
    ubicaciones_cache: dict[tuple[float, float], dict[str, str | None]] = {}
    presupuesto_geocodificacion = [MAX_GEOCODIFICACIONES_POR_SOLICITUD]
    hubo_ubicaciones_actualizadas = False
    for respuesta_barrido, barrido, nombre_tipo_monitoreo_alerta, nombre_opcion_monitoreo, telefono, nombres in filas:
        latitud = float(respuesta_barrido.latitud)
        longitud = float(respuesta_barrido.longitud)
        if _completar_ubicacion_registro(respuesta_barrido, ubicaciones_cache, presupuesto_geocodificacion):
            hubo_ubicaciones_actualizadas = True

        respuesta.append(
            BarridoRespuestaDetalle(
                id=respuesta_barrido.id,
                barrido_id=barrido.id,
                fecha_barrido=_formatear_fecha_reporte(barrido.fecha_barrido),
                tipo_monitoreo_alerta_id=barrido.tipo_monitoreo_alerta_id,
                nombre_tipo_monitoreo_alerta=nombre_tipo_monitoreo_alerta,
                monitoreo_opcion_id=respuesta_barrido.monitoreo_opcion_id,
                nombre_opcion_monitoreo=nombre_opcion_monitoreo,
                contacto_id=respuesta_barrido.contacto_id,
                telefono=telefono,
                nombres=nombres,
                descripcion=respuesta_barrido.descripcion,
                personas_en_riesgo=bool(respuesta_barrido.personas_en_riesgo),
                cantidad_personas_riesgo=int(respuesta_barrido.cantidad_personas_riesgo or 0),
                latitud=latitud,
                longitud=longitud,
                ubicacion=f"{latitud},{longitud}",
                provincia=respuesta_barrido.provincia,
                canton=respuesta_barrido.canton,
                parroquia=respuesta_barrido.parroquia,
                fecha_respuesta=_formatear_fecha_reporte(respuesta_barrido.fecha_respuesta),
            )
        )
    if hubo_ubicaciones_actualizadas:
        db.commit()
    return respuesta


@router.get(
    "/reportes/alertas/{tipo_monitoreo_alerta_id}",
    response_model=ReporteAlertaRespuesta,
    tags=["reportes"],
    summary="Obtener reporte de alertas por tipo de alerta",
)
def obtener_reporte_alerta(
    tipo_monitoreo_alerta_id: int,
    db: Session = Depends(get_db),
) -> ReporteAlertaRespuesta:
    return _obtener_reporte_alertas(db, tipo_monitoreo_alerta_id)


@router.get(
    "/reportes/barridos/tipo-alerta/{tipo_monitoreo_alerta_id}",
    response_model=ReporteAlertaRespuesta,
    tags=["reportes"],
    summary="Obtener reporte del ultimo barrido por tipo de alerta",
)
def obtener_reporte_ultimo_barrido(
    tipo_monitoreo_alerta_id: int,
    db: Session = Depends(get_db),
) -> ReporteAlertaRespuesta:
    return _obtener_reporte_barrido_ultimo_por_tipo(db, tipo_monitoreo_alerta_id)


@router.get(
    "/reportes/tipo-alerta/{tipo_monitoreo_alerta_id}/barridos/{barrido_id}",
    response_model=ReporteAlertaRespuesta,
    tags=["reportes"],
    summary="Obtener reporte por tipo de alerta e id de barrido",
)
def obtener_reporte_barrido(
    tipo_monitoreo_alerta_id: int,
    barrido_id: int,
    db: Session = Depends(get_db),
) -> ReporteAlertaRespuesta:
    return _obtener_reporte_barrido_por_tipo(db, tipo_monitoreo_alerta_id=tipo_monitoreo_alerta_id, barrido_id=barrido_id)


@router.get(
    "/eventos",
    response_model=list[EventoRespuesta],
    tags=["reportes"],
    summary="Reporte de todas las alertas",
    description="Devuelve el reporte de todas las alertas registradas.",
)
def listar_eventos(
    request: Request,
    db: Session = Depends(get_db),
) -> list[EventoRespuesta]:
    filas = db.execute(
        select(
            TelegramEvento,
            TipoMonitoreoAlerta.descripcion.label("nombre_tipo_monitoreo_alerta"),
            MonitoreoOpcion.nombre.label("nombre_opcion_monitoreo"),
            TelegramContacto.nombres,
        )
        .outerjoin(TipoMonitoreoAlerta, TipoMonitoreoAlerta.id == TelegramEvento.tipo_monitoreo_alerta_id)
        .outerjoin(MonitoreoOpcion, MonitoreoOpcion.id == TelegramEvento.monitoreo_opcion_id)
        .outerjoin(TelegramContacto, TelegramContacto.id == TelegramEvento.contacto_id)
        .order_by(TelegramEvento.fecha_reporte.desc())
    ).all()

    respuesta: list[EventoRespuesta] = []
    ubicaciones_cache: dict[tuple[float, float], dict[str, str | None]] = {}
    presupuesto_geocodificacion = [MAX_GEOCODIFICACIONES_POR_SOLICITUD]
    hubo_ubicaciones_actualizadas = False
    for evento, nombre_tipo_monitoreo_alerta, nombre_opcion_monitoreo, nombres in filas:
        latitud = float(evento.latitud)
        longitud = float(evento.longitud)
        if _completar_ubicacion_registro(evento, ubicaciones_cache, presupuesto_geocodificacion):
            hubo_ubicaciones_actualizadas = True

        respuesta.append(
            EventoRespuesta(
                id=evento.id,
                contacto_id=evento.contacto_id,
                nombres=nombres,
                tipo_monitoreo_alerta_id=evento.tipo_monitoreo_alerta_id,
                nombre_tipo_monitoreo_alerta=nombre_tipo_monitoreo_alerta,
                monitoreo_opcion_id=evento.monitoreo_opcion_id,
                nombre_opcion_monitoreo=nombre_opcion_monitoreo,
                descripcion=evento.descripcion,
                cantidad_personas_riesgo=int(evento.cantidad_personas_riesgo or 0),
                latitud=latitud,
                longitud=longitud,
                ubicacion=f"{latitud},{longitud}",
                provincia=evento.provincia,
                canton=evento.canton,
                parroquia=evento.parroquia,
                fecha_reporte=evento.fecha_reporte.strftime("%Y%m%d"),
                hora_reporte=evento.fecha_reporte.strftime("%H:%M"),
                foto_url=str(request.url_for("obtener_foto_evento", evento_id=evento.id)),
            )
        )
    if hubo_ubicaciones_actualizadas:
        db.commit()
    return respuesta


@router.get(
    "/eventos/fotos",
    response_model=list[FotoEventoRespuesta],
    tags=["eventos"],
    summary="Listar fotos de reportes de eventos",
)
def listar_fotos_eventos(
    request: Request,
    db: Session = Depends(get_db),
) -> list[FotoEventoRespuesta]:
    eventos = list(
        db.scalars(
            select(TelegramEvento)
            .where(
                TelegramEvento.activo.is_(True),
                TelegramEvento.foto_file_id.is_not(None),
            )
            .order_by(TelegramEvento.fecha_reporte.desc())
        )
    )
    return [
        FotoEventoRespuesta(
            evento_id=evento.id,
            contacto_id=evento.contacto_id,
            tipo_monitoreo_alerta_id=evento.tipo_monitoreo_alerta_id,
            monitoreo_opcion_id=evento.monitoreo_opcion_id,
            descripcion=evento.descripcion,
            personas_en_riesgo=bool(evento.personas_en_riesgo),
            cantidad_personas_riesgo=int(evento.cantidad_personas_riesgo or 0),
            latitud=float(evento.latitud),
            longitud=float(evento.longitud),
            fecha_reporte=evento.fecha_reporte.isoformat(),
            foto_url=str(request.url_for("obtener_foto_evento", evento_id=evento.id)),
            foto_file_unique_id=evento.foto_file_unique_id,
        )
        for evento in eventos
    ]


@router.get(
    "/eventos/{evento_id}/foto",
    response_class=Response,
    tags=["eventos"],
    summary="Ver foto de un reporte de evento",
    responses={
        200: {"content": {"image/jpeg": {}, "image/png": {}, "image/webp": {}}},
        404: {"description": "Evento no encontrado o sin foto."},
        502: {"description": "No se pudo obtener la foto desde Telegram."},
    },
)
def obtener_foto_evento(
    evento_id: int,
    db: Session = Depends(get_db),
    sender: TelegramSender = Depends(get_telegram_sender),
) -> Response:
    evento = db.get(TelegramEvento, evento_id)
    if evento is None or not evento.activo:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Evento no encontrado.",
        )
    if not evento.foto_file_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="El evento no tiene foto registrada.",
        )

    try:
        file_response = sender.get_file(evento.foto_file_id)
        file_path = file_response.get("result", {}).get("file_path")
        if not file_path:
            raise TelegramDeliveryError("Telegram no devolvio file_path para la foto.")
        content = sender.download_file(str(file_path))
    except TelegramDeliveryError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="No se pudo obtener la foto desde Telegram.",
        ) from exc

    media_type = _media_type_imagen(str(file_path), content)
    filename = _nombre_archivo_foto_evento(evento_id, media_type)
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Cache-Control": "private, max-age=300",
            "Content-Disposition": f'inline; filename="{filename}"',
        },
    )


@router.post(
    "/eventos/seguimientos",
    response_model=EnvioFlujoRespuesta,
    status_code=status.HTTP_201_CREATED,
    tags=["seguimiento eventos"],
    summary="Crear seguimiento de evento adverso",
)
def crear_seguimiento_evento(
    payload: CrearSeguimientoEventoRequest,
    db: Session = Depends(get_db),
    sender: TelegramSender = Depends(get_telegram_sender),
) -> EnvioFlujoRespuesta:
    contactos = _contactos_activos_por_telefono(db, payload.telefonos)
    registros = []
    texto = payload.mensaje or payload.descripcion
    for contacto in contactos:
        registro = TelegramInteraccion(
            contacto_id=contacto.id,
            usuario_id=payload.usuario_id or contacto.usuario_id,
            tipo_interaccion=TIPO_SEGUIMIENTO,
            codigo=payload.evento_codigo,
            mensaje=texto,
            parametros={
                "canal": "TELEGRAM",
                "telefono": contacto.telefono,
                "evento_codigo": payload.evento_codigo,
                "descripcion": payload.descripcion,
                "fecha_inicio": payload.fecha_inicio.isoformat() if payload.fecha_inicio else None,
                "fecha_fin": payload.fecha_fin.isoformat() if payload.fecha_fin else None,
                "enviar_correo": payload.enviar_correo,
            },
        )
        _marcar_envio(registro, sender, contacto.chat_id, texto)
        registros.append(registro)
    db.add_all(registros)
    db.commit()
    for registro in registros:
        db.refresh(registro)
    return _respuesta_envio(payload.evento_codigo, registros)
