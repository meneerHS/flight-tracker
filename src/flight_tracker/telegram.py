from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class TelegramNotifier:
    BASE_URL = "https://api.telegram.org"

    def __init__(self, bot_token: str, chat_id: str, timeout: float = 15.0) -> None:
        self.bot_token = bot_token.strip()
        self.chat_id = str(chat_id).strip()
        self._client = httpx.Client(timeout=timeout)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> TelegramNotifier:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def send_html(self, text: str) -> bool:
        url = f"{self.BASE_URL}/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            resp = self._client.post(url, json=payload)
            data = resp.json()
            if not resp.is_success or not data.get("ok"):
                logger.error("Telegram API error (%s): %s", resp.status_code, data)
                return False
            return True
        except Exception as exc:
            logger.error("Failed to send Telegram message: %s", exc)
            return False

    def send_photo(self, photo_bytes: bytes, caption_html: str) -> bool:
        url = f"{self.BASE_URL}/bot{self.bot_token}/sendPhoto"
        data = {
            "chat_id": self.chat_id,
            "caption": caption_html[:1024],
            "parse_mode": "HTML",
        }
        files = {"photo": ("flight_map.png", photo_bytes, "image/png")}
        try:
            resp = self._client.post(url, data=data, files=files, timeout=25.0)
            res_data = resp.json()
            if not resp.is_success or not res_data.get("ok"):
                logger.error("Telegram sendPhoto error (%s): %s", resp.status_code, res_data)
                return False
            return True
        except Exception as exc:
            logger.error("Failed to send Telegram photo: %s", exc)
            return False

    def flush_updates(self) -> int | None:
        """Return the latest update_id + 1 so old messages are ignored on startup."""
        _, next_offset = self.poll_messages(offset=None, long_poll_seconds=0)
        return next_offset

    def poll_messages(
        self, offset: int | None = None, long_poll_seconds: int = 5
    ) -> tuple[list[str], int | None]:
        """Long-poll Telegram for new text messages from the configured chat_id."""
        url = f"{self.BASE_URL}/bot{self.bot_token}/getUpdates"
        params: dict[str, Any] = {
            "timeout": long_poll_seconds,
            "allowed_updates": '["message"]',
        }
        if offset is not None:
            params["offset"] = offset
        try:
            resp = self._client.get(
                url, params=params, timeout=long_poll_seconds + 5.0
            )
            data = resp.json()
            if not resp.is_success or not data.get("ok"):
                return [], offset
        except Exception as exc:
            logger.debug("Telegram poll error: %s", exc)
            return [], offset

        texts: list[str] = []
        next_offset = offset
        for update in data.get("result") or []:
            uid = update.get("update_id")
            if isinstance(uid, int):
                next_offset = uid + 1 if next_offset is None else max(next_offset, uid + 1)
            msg = update.get("message") or {}
            chat_id = (msg.get("chat") or {}).get("id")
            text = (msg.get("text") or "").strip()
            if text:
                if str(chat_id) == self.chat_id:
                    texts.append(text)
                else:
                    chat_info = msg.get("chat") or {}
                    logger.info(
                        "Ignoring message from non-configured chat_id=%s (type=%s, title=%r)",
                        chat_id,
                        chat_info.get("type"),
                        chat_info.get("title"),
                    )
        return texts, next_offset


def discover_chat_ids(bot_token: str) -> list[dict[str, Any]]:
    """Fetch recent chats that messaged the bot so the user can copy TELEGRAM_CHAT_ID."""
    url = f"{TelegramNotifier.BASE_URL}/bot{bot_token.strip()}/getUpdates"
    with httpx.Client(timeout=15.0) as client:
        resp = client.get(url)
        resp.raise_for_status()
        data = resp.json()

    if not data.get("ok"):
        raise RuntimeError(f"Telegram getUpdates failed: {data}")

    seen: dict[int, dict[str, Any]] = {}
    for update in data.get("result") or []:
        msg = update.get("message") or update.get("channel_post") or update.get("my_chat_member") or {}
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        if chat_id is not None:
            seen[chat_id] = {
                "chat_id": chat_id,
                "type": chat.get("type", ""),
                "name": " ".join(
                    p for p in [chat.get("first_name"), chat.get("last_name"), chat.get("title")] if p
                ).strip(),
                "username": chat.get("username") or "",
                "last_text": msg.get("text") or "",
            }
    return list(seen.values())
