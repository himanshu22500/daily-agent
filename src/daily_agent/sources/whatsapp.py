"""WhatsApp as a message channel (#174), through WhatsApp Web on the Mac.

There's no WhatsApp API for a personal number, so ``whatsapp/server.js`` (a
small Node daemon around ``whatsapp-web.js``, kept up by launchd) holds one
WhatsApp Web session, a linked device, and serves it on ``127.0.0.1`` behind
a bearer token. This connector asks it for the chats with the people's
numbers and sends replies through it.

Set up once with ``daily-agent messages connect whatsapp``: it installs the
daemon's packages, makes the token, shows the QR code to scan, and installs
the launchd job.
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
from datetime import datetime, timezone

import httpx

from ..feed.messages import (
    IN,
    OUT,
    WHATSAPP,
    ChatLine,
    ChatSummary,
    Incoming,
    Message,
    Outgoing,
    Sent,
)

DEFAULT_URL = "http://127.0.0.1:8790"
TIMEOUT = 120.0  # a first fetch waits for the phone's history (#200)
FIRST_LIMIT, LIMIT = 100, 40


class WhatsAppError(RuntimeError):
    pass


class WhatsApp:
    channel = WHATSAPP

    def __init__(
        self,
        token: str,
        *,
        url: str = DEFAULT_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not token:
            raise ValueError(
                "WhatsApp isn't connected: run `daily-agent messages connect whatsapp`"
            )
        self._token = token
        self._url = url.rstrip("/")
        self._transport = transport

    async def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        try:
            async with httpx.AsyncClient(
                transport=self._transport, timeout=TIMEOUT
            ) as client:
                reply = await client.request(
                    method,
                    self._url + path,
                    json=body,
                    headers={"Authorization": f"Bearer {self._token}"},
                )
        except httpx.TransportError as exc:
            raise WhatsAppError(
                "the WhatsApp daemon isn't running (launchctl kickstart -k "
                "gui/$UID/com.daily-agent.whatsapp)"
            ) from exc
        data = reply.json() if reply.content else {}
        if reply.status_code >= 400:
            raise WhatsAppError(
                data.get("error") or f"WhatsApp daemon said {reply.status_code}"
            )
        return data

    async def account(self) -> str:
        status = await self._call("GET", "/status")
        if not status.get("ready"):
            raise WhatsAppError("WhatsApp is starting or logged out")
        return "+" + status.get("me", "") if status.get("me") else "WhatsApp"

    async def fetch(
        self, handles: Sequence[str], *, since: datetime | None
    ) -> list[Incoming]:
        data = await self._call(
            "POST",
            "/fetch",
            {
                "numbers": list(handles),
                "since": int(since.timestamp() * 1000) if since else 0,
                "limit": LIMIT if since else FIRST_LIMIT,
            },
        )
        found = []
        for m in data.get("messages") or []:
            found.append(
                Incoming(
                    channel=WHATSAPP,
                    thread_external_id=m["chat"],
                    external_id=m["id"],
                    handle=m["chat"],
                    direction=OUT if m.get("fromMe") else IN,
                    text=m.get("body", ""),
                    at=datetime.fromtimestamp(int(m["timestamp"]), timezone.utc),
                )
            )
        return found

    async def send(
        self,
        out: Outgoing,
        *,
        reply_to: Message | None,
        attachment: tuple[str, bytes] | None = None,
    ) -> Sent:
        body: dict = {"to": out.to, "text": out.text}
        if attachment is not None:
            filename, data = attachment
            body["document"] = {
                "filename": filename,
                "mimetype": "application/pdf",
                "data": base64.b64encode(data).decode(),
            }
        done = await self._call("POST", "/send", body)
        return Sent(
            thread_external_id=done["chat"],
            external_id=done["id"],
            at=datetime.fromtimestamp(int(done["timestamp"]), timezone.utc),
        )

    # --- whole chats, on request (#180, #181) -------------------------------- #
    async def recent_chats(
        self, *, since: datetime, limit: int = 300
    ) -> list[ChatSummary]:
        data = await self._call(
            "POST", "/chats", {"since": int(since.timestamp() * 1000), "limit": limit}
        )
        return [
            ChatSummary(
                channel=WHATSAPP,
                id=c["id"],
                name=c.get("name") or (f"+{c['number']}" if c.get("number") else "?"),
                handle=c.get("number", "") if not c.get("isGroup") else "",
                is_group=bool(c.get("isGroup")),
                last_at=datetime.fromtimestamp(
                    int(c.get("timestamp") or 0), timezone.utc
                ),
                last_from_me=bool(c.get("lastFromMe")),
                preview=c.get("preview", ""),
            )
            for c in data.get("chats") or []
        ]

    async def read_chat(
        self, chat_id: str, *, limit: int = 120
    ) -> tuple[str, list[ChatLine]]:
        data = await self._call("POST", "/chat", {"chat": chat_id, "limit": limit})
        lines = [
            ChatLine(
                direction=OUT if m.get("fromMe") else IN,
                author="me"
                if m.get("fromMe")
                else (data.get("name") or m.get("author", "")),
                text=m.get("body", ""),
                at=datetime.fromtimestamp(int(m["timestamp"]), timezone.utc),
                vcards=tuple(m.get("vcards") or ()),
            )
            for m in data.get("messages") or []
        ]
        return data.get("name", ""), lines
