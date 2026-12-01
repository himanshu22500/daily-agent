"""WhatsApp through the local daemon (#174). Offline: the daemon is an
httpx.MockTransport; the Node daemon itself isn't run here."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from daily_agent.feed.messages import IN, OUT, QUEUED, WHATSAPP, Outgoing
from daily_agent.sources.whatsapp import WhatsApp, WhatsAppError

NOW = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)


def _daemon(calls, *, ready=True, down=False):
    def handler(request: httpx.Request) -> httpx.Response:
        if down:
            raise httpx.ConnectError("refused")
        calls.append(request)
        if request.headers.get("authorization") != "Bearer tok":
            return httpx.Response(401, json={"error": "unauthorized"})
        if request.url.path == "/status":
            return httpx.Response(200, json={"ready": ready, "me": "919999999999"})
        body = json.loads(request.content or b"{}")
        if request.url.path == "/fetch":
            return httpx.Response(
                200,
                json={
                    "messages": [
                        {
                            "id": "true_9198@c.us_A",
                            "chat": "919876543210",
                            "fromMe": True,
                            "body": "Hi Riya",
                            "timestamp": 1764567600,
                        },
                        {
                            "id": "false_9198@c.us_B",
                            "chat": "919876543210",
                            "fromMe": False,
                            "body": "Hello!",
                            "timestamp": 1764567700,
                        },
                    ]
                },
            )
        if request.url.path == "/send":
            assert body == {"to": "919876543210", "text": "Thanks!"}
            return httpx.Response(
                200,
                json={"id": "true_X", "chat": "919876543210", "timestamp": 1764567800},
            )
        return httpx.Response(404, json={"error": "not found"})

    return httpx.MockTransport(handler)


def test_whatsapp_reads_and_sends_through_the_daemon():
    calls = []
    wa = WhatsApp("tok", transport=_daemon(calls))
    assert asyncio.run(wa.account()) == "+919999999999"
    found = asyncio.run(wa.fetch(["919876543210"], since=NOW))
    assert [(m.direction, m.text, m.thread_external_id) for m in found] == [
        (OUT, "Hi Riya", "919876543210"),
        (IN, "Hello!", "919876543210"),
    ]
    assert json.loads(calls[-1].content)["since"] == int(NOW.timestamp() * 1000)
    out = Outgoing("o1", "p1", WHATSAPP, "919876543210", "", "", "Thanks!", QUEUED, NOW)
    sent = asyncio.run(wa.send(out, reply_to=None))
    assert (sent.external_id, sent.thread_external_id) == ("true_X", "919876543210")


def test_a_daemon_that_is_down_or_logged_out_says_so():
    with pytest.raises(WhatsAppError, match="isn't running"):
        asyncio.run(WhatsApp("tok", transport=_daemon([], down=True)).account())
    with pytest.raises(WhatsAppError, match="logged out"):
        asyncio.run(WhatsApp("tok", transport=_daemon([], ready=False)).account())
    with pytest.raises(WhatsAppError, match="unauthorized"):
        asyncio.run(WhatsApp("bad", transport=_daemon([])).account())
    with pytest.raises(ValueError):
        WhatsApp("")


def test_the_daemon_listens_only_locally_and_needs_its_token():
    server = (Path(__file__).parents[1] / "whatsapp" / "server.js").read_text()
    assert ".listen(PORT, '127.0.0.1'" in server
    assert "Bearer ${TOKEN}" in server and "process.exit(1)" in server


def test_a_first_fetch_asks_the_phone_for_older_messages():
    """#200: a linked device often has only a chat's last message; a first
    fetch (since = 0) and reading a chat ask the phone for the history."""
    server = (Path(__file__).parents[1] / "whatsapp" / "server.js").read_text()
    assert "client.syncHistory(" in server
    assert "if (!since) await askForHistory(" in server
    assert "await askForHistory([c]);" in server


def test_the_daemon_restarts_itself_when_the_whatsapp_page_is_gone():
    """A reloaded or dropped WhatsApp Web page left every call failing with
    "Attempted to use detached Frame" and no 'disconnected' event, so the
    daemon stayed broken. It now exits (launchd restarts it) on such errors,
    from a request or from a once-a-minute watchdog."""
    server = (Path(__file__).parents[1] / "whatsapp" / "server.js").read_text()
    assert "detached Frame" in server and "Execution context was destroyed" in server
    assert (
        "if (isDeadPage(e)) {" in server and "restartForDeadPage(e.message);" in server
    )
    assert "process.exit(3)" in server
    assert "client.getState()" in server and "WATCHDOG_MS" in server
    assert "if (!ready || restarting) return reply(res, 503" in server
