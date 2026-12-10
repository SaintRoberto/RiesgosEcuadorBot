import json
import logging
import os
import re
import threading
import time
import unicodedata
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import urlencode

logger = logging.getLogger(__name__)

NOMINATIM_REVERSE_URL = os.getenv("NOMINATIM_REVERSE_URL", "https://nominatim.openstreetmap.org/reverse")
NOMINATIM_USER_AGENT = os.getenv("NOMINATIM_USER_AGENT", "RiesgosEcuadorBot/1.0")
NOMINATIM_EMAIL = os.getenv("NOMINATIM_EMAIL", "").strip()
NOMINATIM_TIMEOUT_SECONDS = 10
# Politica de uso de Nominatim: maximo 1 solicitud por segundo.
NOMINATIM_INTERVALO_MINIMO_SECONDS = 1.1
NOMINATIM_REINTENTOS = 2
PAIS_ECUADOR_CODIGO = "ec"

# Caja envolvente de Ecuador continental + Galapagos.
ECUADOR_LAT_MIN, ECUADOR_LAT_MAX = -5.1, 1.7
ECUADOR_LON_MIN, ECUADOR_LON_MAX = -92.1, -75.1

_lock_nominatim = threading.Lock()
_ultima_solicitud_monotonic = 0.0
_cache_ubicaciones: dict[tuple[float, float], dict[str, str | None]] = {}
_CACHE_MAX = 5000


def ubicacion_admin_vacia() -> dict[str, str | None]:
    return {"provincia": None, "canton": None, "parroquia": None}


def ubicacion_admin_completa(ubicacion: dict[str, str | None]) -> bool:
    return bool(ubicacion["provincia"] and ubicacion["canton"] and ubicacion["parroquia"])


def esta_en_ecuador(latitud: float, longitud: float) -> bool:
    return ECUADOR_LAT_MIN <= latitud <= ECUADOR_LAT_MAX and ECUADOR_LON_MIN <= longitud <= ECUADOR_LON_MAX


def _texto_address(address: dict[str, Any], campos: list[str]) -> str | None:
    for campo in campos:
        valor = address.get(campo)
        if isinstance(valor, str) and valor.strip():
            return valor.strip()
    return None


def _normalizar_texto_ubicacion(valor: str | None) -> str:
    if not valor:
        return ""
    texto = unicodedata.normalize("NFKD", valor)
    texto = "".join(caracter for caracter in texto if not unicodedata.combining(caracter))
    return re.sub(r"\s+", " ", texto).strip().casefold()


def _texto_address_distinto_de(
    address: dict[str, Any],
    campos: list[str],
    valores_excluidos: list[str | None],
) -> str | None:
    excluidos = {_normalizar_texto_ubicacion(valor) for valor in valores_excluidos if valor}
    for campo in campos:
        valor = address.get(campo)
        if not isinstance(valor, str) or not valor.strip():
            continue
        valor_limpio = valor.strip()
        if _normalizar_texto_ubicacion(valor_limpio) not in excluidos:
            return valor_limpio
    return None


def extraer_ubicacion_administrativa_desde_address(address: dict[str, Any]) -> dict[str, str | None]:
    if str(address.get("country_code") or "").lower() not in {"", PAIS_ECUADOR_CODIGO}:
        return ubicacion_admin_vacia()

    provincia = _texto_address(address, ["state", "region"])
    canton = _texto_address(address, ["county", "city", "municipality", "town"])
    parroquia = _texto_address_distinto_de(
        address,
        [
            "city_district",
            "village",
            "suburb",
            "residential",
            "neighbourhood",
            "quarter",
            "borough",
            "hamlet",
            "town",
            "municipality",
        ],
        [canton],
    )
    if parroquia is None:
        parroquia = _texto_address(address, ["city_district", "village", "suburb", "town", "municipality"])
    if parroquia is None and canton and _texto_address(address, ["city", "town"]):
        # Zona urbana de la cabecera cantonal sin parroquia en OpenStreetMap.
        parroquia = canton

    return {
        "provincia": provincia,
        "canton": canton,
        "parroquia": parroquia,
    }


def _esperar_turno_nominatim() -> None:
    global _ultima_solicitud_monotonic
    espera = NOMINATIM_INTERVALO_MINIMO_SECONDS - (time.monotonic() - _ultima_solicitud_monotonic)
    if espera > 0:
        time.sleep(espera)
    _ultima_solicitud_monotonic = time.monotonic()


def _consultar_nominatim(latitud: float, longitud: float) -> dict[str, Any] | None:
    parametros: dict[str, Any] = {
        "format": "jsonv2",
        "lat": latitud,
        "lon": longitud,
        "zoom": 18,
        "addressdetails": 1,
        "accept-language": "es",
    }
    if NOMINATIM_EMAIL:
        parametros["email"] = NOMINATIM_EMAIL
    http_request = urlrequest.Request(
        f"{NOMINATIM_REVERSE_URL}?{urlencode(parametros)}",
        headers={
            "Accept": "application/json",
            "User-Agent": NOMINATIM_USER_AGENT,
        },
        method="GET",
    )

    for intento in range(NOMINATIM_REINTENTOS + 1):
        with _lock_nominatim:
            _esperar_turno_nominatim()
            try:
                with urlrequest.urlopen(http_request, timeout=NOMINATIM_TIMEOUT_SECONDS) as response:
                    body = response.read().decode("utf-8")
            except urlerror.HTTPError as exc:
                logger.warning(
                    "Nominatim HTTP %s para (%s, %s), intento %s", exc.code, latitud, longitud, intento + 1
                )
                if exc.code in {429, 500, 502, 503, 504} and intento < NOMINATIM_REINTENTOS:
                    time.sleep(2 * (intento + 1))
                    continue
                return None
            except (OSError, TimeoutError, ValueError) as exc:
                logger.warning("Nominatim sin respuesta para (%s, %s): %s", latitud, longitud, exc)
                if intento < NOMINATIM_REINTENTOS:
                    continue
                return None
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            logger.warning("Nominatim devolvio JSON invalido para (%s, %s)", latitud, longitud)
            return None
        address = data.get("address") if isinstance(data, dict) else None
        return address if isinstance(address, dict) else None
    return None


def resolver_ubicacion_administrativa(latitud: float, longitud: float) -> dict[str, str | None]:
    if not esta_en_ecuador(latitud, longitud):
        return ubicacion_admin_vacia()

    cache_key = (round(latitud, 5), round(longitud, 5))
    en_cache = _cache_ubicaciones.get(cache_key)
    if en_cache is not None:
        return dict(en_cache)

    address = _consultar_nominatim(latitud, longitud)
    if address is None:
        return ubicacion_admin_vacia()

    ubicacion = extraer_ubicacion_administrativa_desde_address(address)
    if ubicacion["provincia"] or ubicacion["canton"] or ubicacion["parroquia"]:
        if len(_cache_ubicaciones) >= _CACHE_MAX:
            _cache_ubicaciones.clear()
        _cache_ubicaciones[cache_key] = dict(ubicacion)
    return ubicacion
