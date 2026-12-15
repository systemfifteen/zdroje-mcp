"""Outbound Telegram notifications for the owner (bot "system15 alerts").

Lets scheduled Claude tasks in the cloud reach the owner's Telegram without the bot token ever
leaving the server. Hardened against misuse via prompt injection: fixed chat id (not a parameter),
plain text only (no parse_mode), no link previews, length cap, persistent rate limit, and neither the
message text nor the token is ever logged or returned.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx

log = logging.getLogger(__name__)

LEVELS = ("digest", "alert")
PREFIX = {"digest": "🔐 [cloud digest] ", "alert": "🚨 [cloud alert] "}
MAX_CHARS = 1500
TELEGRAM_API = "https://api.telegram.org"
TIMEOUT = 10.0

# Control characters except \n; \t and \r are normalised before this runs.
_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩]")

SCHEMA = """
CREATE TABLE IF NOT EXISTS notify_log (
    id         INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    level      TEXT NOT NULL,
    status     TEXT NOT NULL      -- pending | sent | failed
);
CREATE INDEX IF NOT EXISTS notify_log_created ON notify_log(created_at);
"""


class _DropTelegramRecords(logging.Filter):
    """httpx logs every request URL at INFO; the Bot API URL contains the token, so drop those lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            return "api.telegram.org" not in record.getMessage()
        except Exception:
            return True


for _name in ("httpx", "httpcore"):
    _logger = logging.getLogger(_name)
    if not any(isinstance(f, _DropTelegramRecords) for f in _logger.filters):
        _logger.addFilter(_DropTelegramRecords())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def clean_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    return _CONTROL.sub("", text).strip()


class Notifier:
    def __init__(
        self,
        conn: sqlite3.Connection,
        bot_token: str | None,
        chat_id: str | None,
        max_per_hour: int = 3,
        max_per_day: int = 20,
        transport: httpx.AsyncBaseTransport | None = None,
        now: Callable[[], datetime] = _utcnow,
    ):
        self.conn = conn
        self.bot_token = (bot_token or "").strip()
        self.chat_id = (chat_id or "").strip()
        self.max_per_hour = max_per_hour
        self.max_per_day = max_per_day
        self.transport = transport
        self.now = now
        self._lock = asyncio.Lock()
        conn.executescript(SCHEMA)
        conn.commit()

    @property
    def configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    async def send(self, text: str, level: str = "digest") -> dict[str, Any]:
        if level not in LEVELS:
            return self._done(level, 0, {"ok": False, "error": "bad_level", "message": f"level must be one of {', '.join(LEVELS)}"})
        if not isinstance(text, str):
            return self._done(level, 0, {"ok": False, "error": "empty_text", "message": "text must be a non-empty string"})
        body = clean_text(text)
        if not body:
            return self._done(level, 0, {"ok": False, "error": "empty_text", "message": "text must be a non-empty string"})
        if len(body) > MAX_CHARS:
            return self._done(level, len(body), {"ok": False, "error": "too_long",
                                                 "message": f"text has {len(body)} characters, max {MAX_CHARS}; shorten it"})
        if not self.configured:
            return self._done(level, len(body), {"ok": False, "error": "not_configured",
                                                 "message": "Telegram notifications are not configured on the server"})

        async with self._lock:  # check + reserve atomically, so parallel calls cannot overshoot the limit
            limited = self._rate_limited()
            if limited:
                return self._done(level, len(body), {"ok": False, "error": "rate_limited", "message": limited})
            row_id = self._reserve(level)

        result = await self._post(PREFIX[level] + body)
        self._finish(row_id, "sent" if result.get("ok") else "failed")
        return self._done(level, len(body), result)

    # --- internals -------------------------------------------------------------

    def _rate_limited(self) -> str | None:
        now = self.now()
        # keep a week of history, enough for the daily window and for debugging
        self.conn.execute("DELETE FROM notify_log WHERE created_at < ?", (_iso(now - timedelta(days=7)),))
        self.conn.commit()
        hour = self._count_since(now - timedelta(hours=1))
        day = self._count_since(now - timedelta(days=1))
        if hour >= self.max_per_hour:
            return f"limit {self.max_per_hour} messages per hour reached"
        if day >= self.max_per_day:
            return f"limit {self.max_per_day} messages per day reached"
        return None

    def _count_since(self, since: datetime) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM notify_log WHERE created_at >= ? AND status IN ('pending', 'sent', 'failed')",
            (_iso(since),),
        ).fetchone()
        return int(row[0])

    def _reserve(self, level: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO notify_log(created_at, level, status) VALUES (?, ?, 'pending')", (_iso(self.now()), level)
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def _finish(self, row_id: int, status: str) -> None:
        self.conn.execute("UPDATE notify_log SET status=? WHERE id=?", (status, row_id))
        self.conn.commit()

    async def _post(self, message: str) -> dict[str, Any]:
        url = f"{TELEGRAM_API}/bot{self.bot_token}/sendMessage"
        payload = {"chat_id": self.chat_id, "text": message, "disable_web_page_preview": True}
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport, follow_redirects=False) as client:
                resp = await client.post(url, json=payload)
        except httpx.TimeoutException:
            return {"ok": False, "error": "timeout", "message": f"Telegram did not answer within {TIMEOUT:.0f}s"}
        except Exception as exc:  # never echo str(exc): transport errors may carry the request URL (token)
            return {"ok": False, "error": "telegram_unreachable", "message": type(exc).__name__}
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code == 200 and data.get("ok"):
            return {"ok": True, "message_id": (data.get("result") or {}).get("message_id")}
        description = str(data.get("description") or "")[:200].replace(self.bot_token, "<redacted>")
        return {"ok": False, "error": "telegram_error", "message": f"HTTP {resp.status_code}: {description}".rstrip(": ")}

    @staticmethod
    def _done(level: str, length: int, result: dict[str, Any]) -> dict[str, Any]:
        # Only metadata goes to the log: never the text, never the token.
        log.info("notify level=%s chars=%d result=%s", level if level in LEVELS else "invalid", length,
                 "ok" if result.get("ok") else result.get("error"))
        return result
