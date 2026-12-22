import logging
import time
from functools import lru_cache
from typing import Any, Protocol
from urllib import error, request

import httpx
from fastapi import HTTPException, status

from app.config import get_settings


class TelegramSender(Protocol):
    def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = None,
    ) -> dict[str, Any]:
        pass

    def send_poll(
        self, chat_id: int, question: str, options: list[str]
    ) -> dict[str, Any]:
        pass

    def answer_callback_query(self, callback_query_id: str) -> dict[str, Any]:
        pass

    def send_photo(
        self, chat_id: int, photo: str, caption: str | None = None
    ) -> dict[str, Any]:
        pass

    def get_file(self, file_id: str) -> dict[str, Any]:
        pass

    def download_file(self, file_path: str) -> bytes:
        pass


log = logging.getLogger("uvicorn.error")
# httpx registra la URL completa que contiene el token del bot.
logging.getLogger("httpx").setLevel(logging.WARNING)


@lru_cache(maxsize=1)
def cliente():
    return httpx.Client(
        limits=httpx.Limits(max_connections=48, max_keepalive_connections=32)
    )


class TelegramDeliveryError(RuntimeError):
    def __init__(self, message, code=0, retry_after=0, uncertain=False):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after
        self.uncertain = uncertain


class TelegramBotSender:
    def __init__(self, token: str, timeout: int = 10) -> None:
        self._token = token
        self._timeout = timeout

    def _post(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        inicio = time.monotonic()
        try:
            response = cliente().post(
                f"https://api.telegram.org/bot{self._token}/{method}",
                json=payload,
                timeout=self._timeout,
            )
            data = response.json()
            if not data.get("ok"):
                code = int(data.get("error_code") or response.status_code)
                retry = int((data.get("parameters") or {}).get("retry_after", 0))
                raise TelegramDeliveryError(
                    f"Telegram HTTP {code}", code, retry, code >= 500
                )
            return data
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise TelegramDeliveryError("Sin conexion", code=-1) from None
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            raise TelegramDeliveryError("Entrega incierta", uncertain=True) from None
        finally:
            log.info(
                "telegram metodo=%s ms=%.1f", method, (time.monotonic() - inicio) * 1000
            )

    def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        return self._post("sendMessage", payload)

    def send_poll(
        self, chat_id: int, question: str, options: list[str]
    ) -> dict[str, Any]:
        return self._post(
            "sendPoll",
            {
                "chat_id": chat_id,
                "question": question,
                "options": [{"text": option} for option in options],
                "is_anonymous": False,
                "type": "regular",
                "allows_multiple_answers": False,
                "allows_revoting": False,
            },
        )

    def answer_callback_query(self, callback_query_id: str) -> dict[str, Any]:
        return self._post(
            "answerCallbackQuery", {"callback_query_id": callback_query_id}
        )

    def send_photo(
        self, chat_id: int, photo: str, caption: str | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "photo": photo}
        if caption is not None:
            payload["caption"] = caption
        return self._post("sendPhoto", payload)

    def get_file(self, file_id: str) -> dict[str, Any]:
        return self._post("getFile", {"file_id": file_id})

    def download_file(self, file_path: str) -> bytes:
        http_request = request.Request(
            f"https://api.telegram.org/file/bot{self._token}/{file_path}",
            method="GET",
        )

        try:
            with request.urlopen(http_request, timeout=self._timeout) as response:
                return response.read()
        except error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise TelegramDeliveryError(
                f"Telegram rechazo la descarga del archivo: {detail}"
            ) from exc
        except OSError as exc:
            raise TelegramDeliveryError(
                f"No se pudo descargar el archivo de Telegram: {exc}"
            ) from exc


def get_telegram_sender() -> TelegramSender:
    token = get_settings().telegram_bot_token
    if token is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="TELEGRAM_BOT_TOKEN no esta configurado en .env.",
        )
    return TelegramBotSender(token.get_secret_value())


def get_optional_telegram_sender() -> TelegramSender | None:
    token = get_settings().telegram_bot_token
    if token is None:
        return None
    return TelegramBotSender(token.get_secret_value())
