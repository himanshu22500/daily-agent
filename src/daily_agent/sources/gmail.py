"""Gmail as a message channel (#174): read conversations with the people in
the job search, and send replies, through the Gmail API.

**Connecting** (once, on the Mac: ``daily-agent messages connect gmail``):
the reader makes a Google Cloud OAuth client of type *Desktop app* with the
Gmail API enabled. The command opens Google's consent page, catches the code
on a loopback address (``127.0.0.1``, PKCE), and saves the refresh token in
``.env``. Scopes: read (``gmail.readonly``), send (``gmail.send``) and move to
Trash (``gmail.modify``; only LinkedIn job alerts whose jobs are all dealt
with, #302, and application confirmations and rejections already on
the board, #304). It never deletes anything for good.

**Reading**: for the email addresses of the people in the app (and only
those), messages from or to them since the last sync (the first sync looks
back 120 days). Each message's plain text is kept, without the quoted reply
below it.

**Searching** (#192): ``Gmail.search`` runs a Gmail query (job alerts,
application updates) and returns each message's text and HTML. Only the
jobs inbox's sources call it, with queries for those senders.

**Sending**: a plain-text email, in the same Gmail thread when it's a reply
(``In-Reply-To``/``References`` from the last message), from the connected
account.
"""

from __future__ import annotations

import base64
import hashlib
import html
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import getaddresses, make_msgid
from urllib.parse import urlencode

import httpx

from ..feed.messages import (
    GMAIL,
    IN,
    OUT,
    ChatLine,
    ChatSummary,
    Incoming,
    Message,
    Outgoing,
    Sent,
)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
MODIFY_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
SCOPES = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    MODIFY_SCOPE,
)
FIRST_LOOKBACK = timedelta(days=120)
OVERLAP = timedelta(days=1)
PER_QUERY = 50
HANDLES_PER_QUERY = 10
TIMEOUT = 30.0


class GmailError(RuntimeError):
    status = 0  # Gmail's HTTP status, when it answered with an error


# --- connecting ------------------------------------------------------------------- #


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


def consent_url(client_id: str, redirect_uri: str, challenge: str, state: str) -> str:
    return (
        AUTH_URL
        + "?"
        + urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(SCOPES),
                "access_type": "offline",
                "prompt": "consent",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
            }
        )
    )


def exchange_code(
    client_id: str,
    client_secret: str,
    code: str,
    *,
    redirect_uri: str,
    verifier: str,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """The refresh token for an authorization code."""
    with httpx.Client(transport=transport, timeout=TIMEOUT) as client:
        reply = client.post(
            TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "code_verifier": verifier,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            },
        )
    body = reply.json() if reply.content else {}
    if reply.status_code != 200 or not body.get("refresh_token"):
        raise GmailError(
            f"Google didn't give a refresh token: {body.get('error_description') or body.get('error') or reply.status_code}"
        )
    return body["refresh_token"]


# --- reading ------------------------------------------------------------------------- #

_QUOTE_START = re.compile(
    r"^(On .{5,200} wrote:|-{2,} ?Original Message ?-{2,}|From: .+@.+)$",
    re.MULTILINE,
)
_TAG = re.compile(r"<[^>]+>")


def _b64(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode(
        "utf-8", errors="replace"
    )


def _bodies(payload: dict) -> tuple[list[str], list[str]]:
    """A message's ``text/plain`` and ``text/html`` parts, decoded."""
    plain, rich = [], []

    def walk(part: dict) -> None:
        mime = part.get("mimeType", "")
        data = (part.get("body") or {}).get("data")
        if data and mime == "text/plain":
            plain.append(_b64(data))
        elif data and mime == "text/html":
            rich.append(_b64(data))
        for child in part.get("parts") or []:
            walk(child)

    walk(payload)
    return plain, rich


def body_text(payload: dict) -> str:
    """A message's plain text (from its HTML if it has no text part)."""
    plain, rich = _bodies(payload)
    if plain:
        return plain[0]
    if rich:
        text = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", rich[0])
        return html.unescape(_TAG.sub("", text))
    return ""


def without_quote(text: str) -> str:
    """The new part of a reply: up to "On … wrote:" and without "> " lines."""
    text = text.replace("\r\n", "\n")
    match = _QUOTE_START.search(text)
    if match:
        text = text[: match.start()]
    lines = [line for line in text.split("\n") if not line.startswith(">")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _headers(payload: dict) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in payload.get("headers") or []}


def parse_message(raw: dict, *, me: str, handles: set[str]) -> Incoming | None:
    """A Gmail message as an ``Incoming`` (``None`` if it isn't with anyone in
    ``handles``)."""
    payload = raw.get("payload") or {}
    head = _headers(payload)
    sender = [a.lower() for _, a in getaddresses([head.get("from", "")])]
    recipients = [
        a.lower()
        for _, a in getaddresses([head.get("to", ""), head.get("cc", "")])
        if a
    ]
    outgoing = me.lower() in sender
    if outgoing:
        other = next((a for a in recipients if a in handles), "")
    else:
        other = next((a for a in sender if a in handles), "")
    if not other:
        return None
    at = datetime.fromtimestamp(int(raw.get("internalDate", "0")) / 1000, timezone.utc)
    text = without_quote(body_text(payload)) or raw.get("snippet", "")
    return Incoming(
        channel=GMAIL,
        thread_external_id=raw["threadId"],
        external_id=raw["id"],
        handle=other,
        direction=OUT if outgoing else IN,
        text=html.unescape(text),
        at=at,
        author=head.get("from", ""),
        subject=head.get("subject", ""),
        ref=head.get("message-id", ""),
    )


@dataclass(frozen=True)
class MailItem:
    """One message from ``Gmail.search``: its plain text and, as sent, its
    HTML (job alert parsers need the links in it)."""

    id: str
    thread_id: str
    sender: str  # the From header, e.g. "LinkedIn <jobalerts-noreply@linkedin.com>"
    subject: str
    at: datetime
    text: str
    html: str


def mail_item(raw: dict) -> MailItem:
    """A Gmail API message (``format=full``) as a ``MailItem``."""
    payload = raw.get("payload") or {}
    head = _headers(payload)
    plain, rich = _bodies(payload)
    return MailItem(
        id=raw["id"],
        thread_id=raw.get("threadId", ""),
        sender=head.get("from", ""),
        subject=head.get("subject", ""),
        at=datetime.fromtimestamp(
            int(raw.get("internalDate", "0")) / 1000, timezone.utc
        ),
        text=body_text(payload) or html.unescape(raw.get("snippet", "")),
        html=rich[0] if rich else "",
    )


class Gmail:
    """The Gmail API for the connected account (``channel = "gmail"``)."""

    channel = GMAIL

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock=lambda: datetime.now(timezone.utc),
    ) -> None:
        if not (client_id and client_secret and refresh_token):
            raise ValueError(
                "Gmail isn't connected: run `daily-agent messages connect gmail`"
            )
        self._client_id = client_id
        self._secret = client_secret
        self._refresh = refresh_token
        self._transport = transport
        self._clock = clock
        self._token = ""
        self._expires = datetime.min.replace(tzinfo=timezone.utc)
        self._me = ""
        self._scopes: frozenset[str] = frozenset()  # what the sign-in allows

    async def _access(self, client: httpx.AsyncClient) -> str:
        if self._token and self._clock() < self._expires:
            return self._token
        reply = await client.post(
            TOKEN_URL,
            data={
                "client_id": self._client_id,
                "client_secret": self._secret,
                "refresh_token": self._refresh,
                "grant_type": "refresh_token",
            },
        )
        body = reply.json() if reply.content else {}
        if reply.status_code != 200 or "access_token" not in body:
            raise GmailError(
                "Gmail sign-in expired; run `daily-agent messages connect gmail` "
                f"again ({body.get('error') or reply.status_code})"
            )
        self._token = body["access_token"]
        self._scopes = frozenset(str(body.get("scope") or "").split())
        self._expires = self._clock() + timedelta(
            seconds=int(body.get("expires_in", 3600)) - 60
        )
        return self._token

    async def _call(self, method: str, path: str, **kwargs) -> dict:
        async with httpx.AsyncClient(
            transport=self._transport, timeout=TIMEOUT
        ) as client:
            token = await self._access(client)
            reply = await client.request(
                method,
                API + path,
                headers={"Authorization": f"Bearer {token}"},
                **kwargs,
            )
        if reply.status_code >= 400:
            detail = ""
            try:
                detail = reply.json().get("error", {}).get("message", "")
            except ValueError:
                pass
            error = GmailError(f"Gmail said {reply.status_code}: {detail}".rstrip(": "))
            error.status = reply.status_code
            raise error
        return reply.json() if reply.content else {}

    async def account(self) -> str:
        if not self._me:
            self._me = (await self._call("GET", "/profile"))["emailAddress"].lower()
        return self._me

    async def fetch(
        self, handles: Sequence[str], *, since: datetime | None
    ) -> list[Incoming]:
        me = await self.account()
        start = (since - OVERLAP) if since else self._clock() - FIRST_LOOKBACK
        wanted = {h.lower() for h in handles}
        found: list[Incoming] = []
        ordered = sorted(wanted)
        for i in range(0, len(ordered), HANDLES_PER_QUERY):
            chunk = ordered[i : i + HANDLES_PER_QUERY]
            people = " OR ".join(f"from:{h} OR to:{h}" for h in chunk)
            query = f"({people}) after:{int(start.timestamp())}"
            listing = await self._call(
                "GET", "/messages", params={"q": query, "maxResults": PER_QUERY}
            )
            for ref in listing.get("messages") or []:
                raw = await self._call(
                    "GET", f"/messages/{ref['id']}", params={"format": "full"}
                )
                item = parse_message(raw, me=me, handles=wanted)
                if item is not None:
                    found.append(item)
        return found

    async def search(
        self, query: str, *, since: datetime | None = None, limit: int = 50
    ) -> list[MailItem]:
        """Messages matching a Gmail search (``query`` as typed in Gmail, e.g.
        ``from:jobalerts-noreply@linkedin.com``), newest first: at most
        ``limit``, and with ``since`` only those received after it. For the
        job-alert and status-update readers (#192); read-only."""
        if limit <= 0:
            return []
        q = query.strip()
        if since is not None:
            q = f"{q} after:{int(since.timestamp())}".strip()
        ids: list[str] = []
        page = ""
        while len(ids) < limit:
            params = {"q": q, "maxResults": min(limit - len(ids), 100)}
            if page:
                params["pageToken"] = page
            listing = await self._call("GET", "/messages", params=params)
            ids += [ref["id"] for ref in listing.get("messages") or []]
            page = listing.get("nextPageToken") or ""
            if not page:
                break
        found = []
        for message_id in ids[:limit]:
            raw = await self._call(
                "GET", f"/messages/{message_id}", params={"format": "full"}
            )
            found.append(mail_item(raw))
        return found

    async def can_trash(self) -> bool:
        """Whether the sign-in allows moving mail to Trash (one from before
        #302 doesn't, until the reader connects Gmail again)."""
        async with httpx.AsyncClient(
            transport=self._transport, timeout=TIMEOUT
        ) as client:
            await self._access(client)
        return MODIFY_SCOPE in self._scopes

    async def trash(self, message_id: str) -> None:
        """Move one message to Trash (Gmail keeps it there for 30 days)."""
        await self._call("POST", f"/messages/{message_id}/trash")

    async def restore(self, message_id: str) -> None:
        """Take one message out of Trash, back to the inbox."""
        await self._call(
            "POST",
            f"/messages/{message_id}/modify",
            json={"addLabelIds": ["INBOX"], "removeLabelIds": ["TRASH"]},
        )

    async def labels(self, message_id: str) -> frozenset[str] | None:
        """One message's labels (``STARRED``, ``TRASH``, ...); None if it's
        gone."""
        try:
            raw = await self._call(
                "GET", f"/messages/{message_id}", params={"format": "minimal"}
            )
        except GmailError as exc:
            if exc.status == 404:
                return None
            raise
        return frozenset(raw.get("labelIds") or [])

    async def send(
        self,
        out: Outgoing,
        *,
        reply_to: Message | None,
        attachment: tuple[str, bytes] | None = None,
    ) -> Sent:
        me = await self.account()
        mail = EmailMessage()
        mail["From"] = me
        mail["To"] = out.to
        mail["Subject"] = out.subject
        message_id = make_msgid(domain=me.split("@")[-1])
        mail["Message-ID"] = message_id
        if reply_to is not None and reply_to.ref:
            mail["In-Reply-To"] = reply_to.ref
            mail["References"] = reply_to.ref
        mail.set_content(out.text)
        if attachment is not None:
            filename, data = attachment
            mail.add_attachment(
                data, maintype="application", subtype="pdf", filename=filename
            )
        raw = base64.urlsafe_b64encode(mail.as_bytes()).decode()
        body: dict[str, str] = {"raw": raw}
        if out.thread_id.startswith(f"{GMAIL}:"):
            body["threadId"] = out.thread_id.split(":", 1)[1]
        sent = await self._call("POST", "/messages/send", json=body)
        return Sent(
            thread_external_id=sent["threadId"],
            external_id=sent["id"],
            at=self._clock(),
            ref=message_id,
        )

    # --- whole threads, on request (#180, #181) ------------------------------- #
    async def recent_chats(
        self, *, since: datetime, limit: int = 100
    ) -> list[ChatSummary]:
        """Recent conversations with people: threads, without promotions,
        social, updates and forums."""
        me = await self.account()
        query = (
            f"after:{int(since.timestamp())} -category:promotions -category:social "
            "-category:updates -category:forums"
        )
        listing = await self._call(
            "GET", "/threads", params={"q": query, "maxResults": min(limit, 100)}
        )
        found = []
        for ref in listing.get("threads") or []:
            thread = await self._call(
                "GET",
                f"/threads/{ref['id']}",
                params=[
                    ("format", "metadata"),
                    ("metadataHeaders", "From"),
                    ("metadataHeaders", "To"),
                    ("metadataHeaders", "Subject"),
                ],
            )
            messages = thread.get("messages") or []
            if not messages:
                continue
            last = messages[-1]
            head = _headers(last.get("payload") or {})
            senders = getaddresses([head.get("from", "")])
            from_me = any(a.lower() == me for _, a in senders)
            others = getaddresses([head.get("to", "")]) if from_me else senders
            name, handle = next(
                ((n, a.lower()) for n, a in others if a and a.lower() != me), ("", "")
            )
            if not handle:
                continue
            first_head = _headers(messages[0].get("payload") or {})
            found.append(
                ChatSummary(
                    channel=GMAIL,
                    id=ref["id"],
                    name=name or handle,
                    handle=handle,
                    is_group=False,
                    last_at=datetime.fromtimestamp(
                        int(last.get("internalDate", "0")) / 1000, timezone.utc
                    ),
                    last_from_me=from_me,
                    preview=(
                        first_head.get("subject", "")
                        + " · "
                        + html.unescape(last.get("snippet", ""))
                    )[:160],
                )
            )
        return found

    async def read_chat(
        self, chat_id: str, *, limit: int = 60
    ) -> tuple[str, list[ChatLine]]:
        me = await self.account()
        thread = await self._call(
            "GET", f"/threads/{chat_id}", params={"format": "full"}
        )
        lines, subject = [], ""
        for raw in (thread.get("messages") or [])[-limit:]:
            payload = raw.get("payload") or {}
            head = _headers(payload)
            subject = subject or head.get("subject", "")
            from_me = any(
                a.lower() == me for _, a in getaddresses([head.get("from", "")])
            )
            lines.append(
                ChatLine(
                    direction=OUT if from_me else IN,
                    author="me" if from_me else head.get("from", ""),
                    text=without_quote(body_text(payload)) or raw.get("snippet", ""),
                    at=datetime.fromtimestamp(
                        int(raw.get("internalDate", "0")) / 1000, timezone.utc
                    ),
                )
            )
        return subject, lines
