"""Send a Telegram message through the bot API."""

import http.client
import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.request

import certifi

API = "https://api.telegram.org/bot{token}/{method}"
DEFAULT_RETRIES = 3
DEFAULT_BACKOFF = (1.0, 2.0)


def _token() -> str:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    return token


def _chat_id(chat_id: str | None) -> str:
    chosen = chat_id or os.environ.get("TELEGRAM_CHAT_ID", "")
    if not chosen:
        raise RuntimeError("TELEGRAM_CHAT_ID is not set")
    return chosen


def _is_transient_error(exc: BaseException) -> bool:
    """True for connection-layer failures where Telegram did not accept the request."""
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return False
    if isinstance(exc, (ConnectionError, http.client.RemoteDisconnected)):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return False
        return True
    return False


def _call(
    method: str,
    payload: dict,
    timeout: int = 30,
    *,
    retries: int = DEFAULT_RETRIES,
    backoff: tuple[float, ...] = DEFAULT_BACKOFF,
    _sleep=time.sleep,
) -> dict:
    request = urllib.request.Request(
        API.format(token=_token(), method=method),
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    context = ssl.create_default_context(cafile=certifi.where())
    attempts = max(1, int(retries))
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
                body = json.load(response)
            break
        except Exception as exc:
            if attempt >= attempts or not _is_transient_error(exc):
                raise
            delay = backoff[min(attempt - 1, len(backoff) - 1)] if backoff else 0.0
            print(f"telegram {method} transient error (attempt {attempt}/{attempts}): {type(exc).__name__}; retrying in {delay:.1f}s", flush=True)
            if delay > 0:
                _sleep(delay)
    if not body.get("ok"):
        raise RuntimeError(body.get("description") or "Telegram request failed")
    return body["result"]


def send_message(text: str, chat_id: str | None = None, buttons: list | None = None) -> dict:
    payload = {"chat_id": _chat_id(chat_id), "text": text}
    if buttons is not None:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    result = _call("sendMessage", payload)
    return {"message_id": result["message_id"], "chat_id": result["chat"]["id"]}


def edit_message(chat_id: str, message_id: int, text: str, buttons: list | None = None) -> dict:
    payload = {"chat_id": _chat_id(chat_id), "message_id": message_id, "text": text}
    if buttons is not None:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    result = _call("editMessageText", payload)
    return {"message_id": result["message_id"], "chat_id": result["chat"]["id"]}


def delete_message(chat_id: str, message_id: int) -> None:
    _call("deleteMessage", {"chat_id": _chat_id(chat_id), "message_id": message_id})


def answer_callback(callback_id: str, text: str = "") -> None:
    payload = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text
    _call("answerCallbackQuery", payload)


def get_updates(offset: int | None = None, timeout: int = 30) -> list:
    payload = {"timeout": timeout}
    if offset is not None:
        payload["offset"] = offset
    return _call("getUpdates", payload, timeout=timeout + 10)
