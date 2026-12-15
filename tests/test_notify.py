"""Offline tests for the Telegram notify tool (no network: httpx.MockTransport)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import httpx

from zdroje import db
from zdroje.notify import MAX_CHARS, Notifier, clean_text

TOKEN = "123456:SECRET-token_value"
CHAT = "42"


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 15, 7, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t


def _ok_transport(calls: list):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(calls)}})
    return httpx.MockTransport(handler)


def _notifier(tmp_path, transport, clock=None, token=TOKEN, chat=CHAT, **kw):
    conn = db.connect(tmp_path / "t.sqlite")
    return Notifier(conn, token, chat, transport=transport, now=clock or Clock(), **kw)


def run(coro):
    return asyncio.run(coro)


def test_sends_plain_text_to_fixed_chat(tmp_path):
    calls: list[httpx.Request] = []
    n = _notifier(tmp_path, _ok_transport(calls))
    res = run(n.send("Bez podstatných noviniek.\nCelý prehľad v Gmaili.", "digest"))
    assert res == {"ok": True, "message_id": 1}
    req = calls[0]
    assert req.url.path == f"/bot{TOKEN}/sendMessage"
    payload = json.loads(req.content)
    assert payload["chat_id"] == CHAT
    assert payload["text"].startswith("🔐 [cloud digest] Bez podstatných")
    assert payload["disable_web_page_preview"] is True
    assert "parse_mode" not in payload
    res = run(n.send("RSA-2048 prelomené", "alert"))
    assert json.loads(calls[1].content)["text"].startswith("🚨 [cloud alert] ")


def test_validation(tmp_path):
    calls: list = []
    n = _notifier(tmp_path, _ok_transport(calls))
    assert run(n.send("x", "urgent"))["error"] == "bad_level"
    assert run(n.send("   \n\t ", "digest"))["error"] == "empty_text"
    assert run(n.send("a" * (MAX_CHARS + 1), "digest"))["error"] == "too_long"
    assert run(n.send("a" * MAX_CHARS, "digest"))["ok"] is True
    assert len(calls) == 1  # rejected calls never reach Telegram


def test_clean_text_strips_control_and_bidi_chars():
    assert clean_text(" a\x00b\x1bc\r\nd\te‮f \n") == "abc\nd ef"


def test_not_configured(tmp_path):
    calls: list = []
    assert run(_notifier(tmp_path, _ok_transport(calls), token="").send("x"))["error"] == "not_configured"
    assert run(_notifier(tmp_path, _ok_transport(calls), chat="").send("x"))["error"] == "not_configured"
    assert calls == []


def test_rate_limit_hour_and_day(tmp_path):
    calls: list = []
    clock = Clock()
    n = _notifier(tmp_path, _ok_transport(calls), clock=clock, max_per_hour=3, max_per_day=5)
    for _ in range(3):
        assert run(n.send("x"))["ok"] is True
    assert run(n.send("x"))["error"] == "rate_limited"
    clock.t += timedelta(minutes=61)  # hourly window rolls over
    assert run(n.send("x"))["ok"] is True
    assert run(n.send("x"))["ok"] is True
    assert run(n.send("x"))["error"] == "rate_limited"  # 5 in the last day
    clock.t += timedelta(hours=25)
    assert run(n.send("x"))["ok"] is True
    assert len(calls) == 6


def test_rate_limit_survives_restart(tmp_path):
    calls: list = []
    clock = Clock()
    for _ in range(3):
        assert run(_notifier(tmp_path, _ok_transport(calls), clock=clock).send("x"))["ok"] is True
    assert run(_notifier(tmp_path, _ok_transport(calls), clock=clock).send("x"))["error"] == "rate_limited"


def test_parallel_calls_cannot_overshoot_limit(tmp_path):
    calls: list = []
    n = _notifier(tmp_path, _ok_transport(calls), max_per_hour=3)

    async def burst():
        return await asyncio.gather(*(n.send("x") for _ in range(6)))

    results = run(burst())
    assert sum(r["ok"] for r in results) == 3
    assert len(calls) == 3


def test_telegram_errors_never_leak_token(tmp_path):
    def bad(request):
        return httpx.Response(400, json={"ok": False, "description": f"Bad Request: chat not found {TOKEN}"})

    res = run(_notifier(tmp_path, httpx.MockTransport(bad)).send("x"))
    assert res["ok"] is False and res["error"] == "telegram_error"
    assert TOKEN not in json.dumps(res) and "chat not found" in res["message"]

    def boom(request):
        raise httpx.ConnectError(f"cannot connect to {request.url}", request=request)

    res = run(_notifier(tmp_path, httpx.MockTransport(boom)).send("x"))
    assert res == {"ok": False, "error": "telegram_unreachable", "message": "ConnectError"}

    def slow(request):
        raise httpx.ReadTimeout("timeout", request=request)

    assert run(_notifier(tmp_path, httpx.MockTransport(slow)).send("x"))["error"] == "timeout"


def test_failed_sends_still_count_against_limit(tmp_path):
    def bad(request):
        return httpx.Response(500, text="oops")

    n = _notifier(tmp_path, httpx.MockTransport(bad), max_per_hour=2)
    assert run(n.send("x"))["error"] == "telegram_error"
    assert run(n.send("x"))["error"] == "telegram_error"
    assert run(n.send("x"))["error"] == "rate_limited"


def test_logs_contain_neither_text_nor_token(tmp_path, caplog):
    calls: list = []
    n = _notifier(tmp_path, _ok_transport(calls))
    with caplog.at_level(logging.DEBUG):
        run(n.send("tajný obsah správy"))
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "notify level=digest" in logged
    assert "tajný obsah" not in logged
    assert TOKEN not in logged
