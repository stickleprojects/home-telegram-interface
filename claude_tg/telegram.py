"""A small Telegram Bot API client (standard library only).

The request URL holds the bot token, so no error raised here ever includes the URL or the
original exception (which could carry it): errors are re-raised `from None` with only the
method name and Telegram's own description.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

log = logging.getLogger("claude_tg.telegram")

API = "https://api.telegram.org"
TEXT_LIMIT = 4096
CAPTION_LIMIT = 1024


class TelegramError(Exception):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def split_text(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    """Split text into chunks Telegram accepts, preferring line breaks."""
    if len(text) <= limit:
        return [text]
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= limit // 2:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


class Bot:
    def __init__(self, token: str):
        if not token:
            raise ValueError("no bot token")
        self._token = token

    # -- transport ---------------------------------------------------------
    # A connection that fails before the request is sent (DNS, refused, network down) is retried
    # after these pauses. A timeout is not: the message may have arrived, and a retry would send it twice.
    RETRY_PAUSES = (1.0, 3.0, 8.0)

    def _post(self, method: str, body: bytes, content_type: str, timeout: float) -> object:
        req = urllib.request.Request(
            f"{API}/bot{self._token}/{method}", data=body, headers={"Content-Type": content_type}
        )
        # The poll loop retries itself, and a missed "typing" doesn't matter.
        pauses = [] if method in ("getUpdates", "sendChatAction") else list(self.RETRY_PAUSES)
        while True:
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    data = json.load(r)
                break
            except urllib.error.HTTPError as e:
                desc = ""
                try:
                    desc = json.load(e).get("description", "")
                except Exception:  # noqa: BLE001
                    pass
                raise TelegramError(f"{method}: HTTP {e.code} {desc}".strip(), e.code) from None
            except urllib.error.URLError as e:
                if pauses and not isinstance(e.reason, TimeoutError):
                    log.info("%s: connection failed (%s); retrying", method, type(e.reason).__name__)
                    time.sleep(pauses.pop(0))
                    continue
                raise TelegramError(f"{method}: URLError ({type(e.reason).__name__})") from None
            except Exception as e:  # noqa: BLE001
                raise TelegramError(f"{method}: {type(e).__name__}") from None
        if not data.get("ok"):
            raise TelegramError(f"{method}: {data.get('description', 'not ok')}", data.get("error_code"))
        return data.get("result")

    def call(self, method: str, _timeout: float = 30, **params: object) -> object:
        params = {k: v for k, v in params.items() if v is not None}
        return self._post(method, json.dumps(params).encode(), "application/json", _timeout)

    # -- methods -----------------------------------------------------------
    def get_me(self) -> dict:
        return self.call("getMe")

    def get_updates(self, offset: int, timeout: int = 50) -> list[dict]:
        return self.call(
            "getUpdates",
            _timeout=timeout + 15,
            offset=offset,
            timeout=timeout,
            allowed_updates=["message", "callback_query"],
        )

    def send_message(self, chat_id: int, text: str, reply_markup: dict | None = None,
                     reply_to: int | None = None, monospace: bool = False) -> dict:
        """monospace=True shows the whole text as code, which Telegram copies with one tap."""
        return self.call(
            "sendMessage",
            chat_id=chat_id,
            text=text,
            entities=[{"type": "code", "offset": 0, "length": len(text.encode("utf-16-le")) // 2}]
            if monospace else None,
            reply_markup=reply_markup,
            reply_parameters={"message_id": reply_to, "allow_sending_without_reply": True} if reply_to else None,
            link_preview_options={"is_disabled": True},
        )

    def send_photo(self, chat_id: int, path: Path, caption: str = "") -> dict:
        b = uuid.uuid4().hex
        parts = []
        for k, v in (("chat_id", str(chat_id)), ("caption", caption[:CAPTION_LIMIT])):
            parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        name = path.name.replace('"', "")
        parts.append(
            f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="{name}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode() + path.read_bytes() + b"\r\n"
        )
        parts.append(f"--{b}--\r\n".encode())
        return self._post("sendPhoto", b"".join(parts), f"multipart/form-data; boundary={b}", 120)

    def send_typing(self, chat_id: int) -> None:
        self.call("sendChatAction", _timeout=10, chat_id=chat_id, action="typing")

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        self.call("setMyCommands", commands=[{"command": c, "description": d[:256]} for c, d in commands])

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self.call("answerCallbackQuery", callback_query_id=callback_id, text=text or None)

    def edit_text(self, chat_id: int, message_id: int, text: str) -> None:
        self.call("editMessageText", chat_id=chat_id, message_id=message_id, text=text)

    def set_reaction(self, chat_id: int, message_id: int, emoji: str) -> None:
        self.call("setMessageReaction", chat_id=chat_id, message_id=message_id,
                  reaction=[{"type": "emoji", "emoji": emoji}])

    def download_file(self, file_id: str, dest: Path, max_bytes: int = 20_000_000) -> Path:
        info = self.call("getFile", file_id=file_id)
        if info.get("file_size", 0) > max_bytes:
            raise TelegramError("getFile: file too large")
        req = urllib.request.Request(f"{API}/file/bot{self._token}/{info['file_path']}")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read(max_bytes + 1)
        except Exception as e:  # noqa: BLE001
            raise TelegramError(f"download: {type(e).__name__}") from None
        if len(data) > max_bytes:
            raise TelegramError("download: file too large")
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return dest
