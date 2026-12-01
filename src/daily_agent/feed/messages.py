"""Messages with the people in the job search, from every channel (#174).

The reader talks to recruiters and referrers on Gmail, WhatsApp and LinkedIn.
The app keeps a copy of those conversations next to each person and lets the
reader reply without leaving it:

- **Handles** (``msg_handles``): how each person is reached on each channel:
  an email address, a WhatsApp number (digits with the country code), a
  LinkedIn profile (its ``/in/<slug>``). A message is matched to a person by
  its handle.
- **Threads and messages** (``msg_threads``, ``msg_messages``): what the
  connectors found, stored once (each message's id is ``channel:external id``).
- **Outbox** (``msg_outbox``): replies written in the app. The feed server
  only stores them; the Mac, where the connectors run, sends them and records
  the sent copy as a message.

Connectors (``sources/gmail.py`` and the next ones) run on the Mac only, in
``MessageSync``: each pass sends what's queued, and every
``SYNC_EVERY`` it fetches new messages for every handle on its channel.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from sqlalchemy import delete, update
from sqlmodel import Field, SQLModel, func, select

from ..db import create_tables, make_engine, session_scope
from .story_queue import SyncReport, aware, first_line, iso, now_utc

_LOG = logging.getLogger(__name__)

GMAIL, WHATSAPP, LINKEDIN = "gmail", "whatsapp", "linkedin"
CHANNELS: dict[str, str] = {GMAIL: "Email", WHATSAPP: "WhatsApp", LINKEDIN: "LinkedIn"}
IN, OUT = "in", "out"
DRAFT, QUEUED, SENDING, SENT, FAILED = "draft", "queued", "sending", "sent", "failed"
MAX_TEXT = 20_000
MAX_SEND_ATTEMPTS = 3
SYNC_EVERY = timedelta(minutes=5)
CLAIM_TTL = timedelta(minutes=10)


class MessageError(ValueError):
    def __init__(self, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class HandleRow(SQLModel, table=True):
    __tablename__ = "msg_handles"

    id: str = Field(primary_key=True)  # "gmail:ankit@x.com"
    person_id: str = Field(index=True)
    channel: str
    handle: str


class ThreadRow(SQLModel, table=True):
    __tablename__ = "msg_threads"

    id: str = Field(primary_key=True)  # "gmail:<threadId>"
    channel: str
    external_id: str
    handle: str = ""  # the other person's handle on the channel
    person_id: str = Field(default="", index=True)
    subject: str = ""
    last_at: str = ""
    last_snippet: str = ""
    last_direction: str = ""
    unread: int = 0
    updated_at: str


class MessageRow(SQLModel, table=True):
    __tablename__ = "msg_messages"

    id: str = Field(primary_key=True)  # "gmail:<messageId>"
    thread_id: str = Field(index=True)
    direction: str
    author: str = ""
    text: str = ""
    at: str  # UTC ISO
    ref: str = ""  # channel-specific (an email's Message-ID header)


class OutboxRow(SQLModel, table=True):
    __tablename__ = "msg_outbox"

    id: str = Field(primary_key=True)
    person_id: str = Field(index=True)
    channel: str
    to: str
    thread_id: str = ""  # reply in this thread ("" = start one)
    subject: str = ""
    text: str
    state: str = QUEUED
    attempts: int = 0
    created_at: str
    claimed_at: str | None = None
    sent_at: str | None = None
    error: str = ""


class AttachmentRow(SQLModel, table=True):
    """A file going out with a message: the reader's resume (#186)."""

    __tablename__ = "msg_attachments"

    outbox_id: str = Field(primary_key=True)
    resume_id: str


class SyncStateRow(SQLModel, table=True):
    __tablename__ = "msg_sync_state"

    channel: str = Field(primary_key=True)
    account: str = ""  # the connected account, e.g. the Gmail address
    synced_at: str | None = None
    error: str = ""


class HandleFetchedRow(SQLModel, table=True):
    """Handles whose history has been fetched once (#188). A handle not here
    is new: its first fetch reaches back past the channel's last sync."""

    __tablename__ = "msg_handle_fetched"

    id: str = Field(primary_key=True)  # "whatsapp:919876543210"
    fetched_at: str


# --- handles ------------------------------------------------------------------- #


def clean_handle(channel: str, value: str) -> str:
    """A handle as stored: an email in lower case, a phone as digits (with
    the country code; a bare 10-digit number is taken as Indian), a LinkedIn
    profile as its slug."""
    text = str(value or "").strip()
    if not text:
        return ""
    if channel == GMAIL:
        text = text.lower().removeprefix("mailto:")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", text):
            raise MessageError(f"{value!r} isn't an email address.")
        return text
    if channel == WHATSAPP:
        digits = re.sub(r"\D", "", text)
        if len(digits) == 10:
            digits = "91" + digits
        if not 11 <= len(digits) <= 15:
            raise MessageError(f"{value!r} isn't a phone number with a country code.")
        return digits
    if channel == LINKEDIN:
        path = urlsplit(text if "://" in text else "https://" + text).path
        match = re.search(r"/in/([^/?#]+)", path)
        slug = match.group(1) if match else text.strip("/")
        if not re.fullmatch(r"[A-Za-z0-9\-_%]{2,100}", slug):
            raise MessageError(f"{value!r} isn't a LinkedIn profile link.")
        return slug.lower()
    raise MessageError("Unknown channel.")


def show_phone(value: str) -> str:
    """A stored phone (``919876543210``) as people write it:
    ``+91 98765 43210``; other countries as ``+<digits>``."""
    digits = re.sub(r"\D", "", str(value or ""))
    if not digits:
        return ""
    if len(digits) == 12 and digits.startswith("91"):
        return f"+91 {digits[2:7]} {digits[7:]}"
    return "+" + digits


def handle_link(channel: str, handle: str) -> str:
    """A link that reaches a stored handle: a WhatsApp chat, an email, a
    LinkedIn profile."""
    if not handle:
        return ""
    if channel == WHATSAPP:
        return "https://wa.me/" + re.sub(r"\D", "", handle)
    if channel == GMAIL:
        return "mailto:" + handle
    if channel == LINKEDIN:
        return f"https://www.linkedin.com/in/{handle}/"
    return ""


@dataclass(frozen=True)
class Thread:
    id: str
    channel: str
    person_id: str
    subject: str
    last_at: datetime | None
    last_snippet: str
    last_direction: str
    unread: bool

    @property
    def channel_label(self) -> str:
        return CHANNELS.get(self.channel, self.channel)


@dataclass(frozen=True)
class Message:
    id: str
    thread_id: str
    channel: str
    direction: str
    author: str
    text: str
    at: datetime
    ref: str = ""


@dataclass(frozen=True)
class Outgoing:
    id: str
    person_id: str
    channel: str
    to: str
    thread_id: str
    subject: str
    text: str
    state: str
    created_at: datetime
    error: str = ""

    @property
    def channel_label(self) -> str:
        return CHANNELS.get(self.channel, self.channel)


@dataclass
class Activity:
    """When a person last wrote to you, and you to them (#179)."""

    last_in: datetime | None = None
    last_out: datetime | None = None
    out_channel: str = ""

    @property
    def waiting(self) -> bool:
        """Your message is the last one: they haven't replied yet."""
        return self.last_out is not None and (
            self.last_in is None or self.last_out > self.last_in
        )


@dataclass(frozen=True)
class Incoming:
    """A message a connector found (the store decides if it's new)."""

    channel: str
    thread_external_id: str
    external_id: str
    handle: str  # the other person's handle on the channel
    direction: str
    text: str
    at: datetime
    author: str = ""
    subject: str = ""
    ref: str = ""


@dataclass(frozen=True)
class Sent:
    """What a connector reports after sending."""

    thread_external_id: str
    external_id: str
    at: datetime
    ref: str = ""


def _thread(row: ThreadRow) -> Thread:
    return Thread(
        row.id,
        row.channel,
        row.person_id,
        row.subject,
        aware(row.last_at) if row.last_at else None,
        row.last_snippet,
        row.last_direction,
        bool(row.unread),
    )


def _message(row: MessageRow) -> Message:
    return Message(
        row.id,
        row.thread_id,
        row.id.split(":", 1)[0],
        row.direction,
        row.author,
        row.text,
        aware(row.at),
        row.ref,
    )


def _outgoing(row: OutboxRow) -> Outgoing:
    return Outgoing(
        row.id,
        row.person_id,
        row.channel,
        row.to,
        row.thread_id,
        row.subject,
        row.text,
        row.state,
        aware(row.created_at),
        row.error,
    )


def snippet(text: str, limit: int = 160) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


class MessageStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._engine = make_engine(str(db_path))
        create_tables(
            self._engine,
            HandleRow,
            ThreadRow,
            MessageRow,
            OutboxRow,
            SyncStateRow,
            HandleFetchedRow,
            AttachmentRow,
        )

    # handles
    def handles(self, person_id: str) -> dict[str, str]:
        """``{channel: handle}`` for a person."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(HandleRow).where(HandleRow.person_id == person_id)
            ).all()
        return {row.channel: row.handle for row in rows}

    def all_handles(self) -> dict[str, dict[str, str]]:
        """``{person_id: {channel: handle}}`` for everyone, in one query."""
        with session_scope(self._engine) as session:
            rows = session.exec(select(HandleRow)).all()
        found: dict[str, dict[str, str]] = {}
        for row in rows:
            found.setdefault(row.person_id, {})[row.channel] = row.handle
        return found

    def set_handles(self, person_id: str, values: dict[str, str]) -> dict[str, str]:
        """Replace a person's handles (blank removes one). A handle belongs to
        one person."""
        cleaned = {
            channel: clean_handle(channel, values.get(channel, ""))
            for channel in CHANNELS
        }
        with session_scope(self._engine) as session:
            for channel, handle in cleaned.items():
                if not handle:
                    continue
                owner = session.get(HandleRow, f"{channel}:{handle}")
                if owner is not None and owner.person_id != person_id:
                    raise MessageError(
                        f"That {CHANNELS[channel]} handle already belongs to someone else."
                    )
            session.execute(delete(HandleRow).where(HandleRow.person_id == person_id))
            for channel, handle in cleaned.items():
                if handle:
                    session.add(
                        HandleRow(
                            id=f"{channel}:{handle}",
                            person_id=person_id,
                            channel=channel,
                            handle=handle,
                        )
                    )
        # Threads already found for these handles now belong to them (and a
        # removed handle's threads to nobody).
        self._link_threads()
        return {c: h for c, h in cleaned.items() if h}

    def channel_handles(self, channel: str) -> list[str]:
        with session_scope(self._engine) as session:
            return list(
                session.exec(
                    select(HandleRow.handle).where(HandleRow.channel == channel)
                ).all()
            )

    def unfetched_handles(self, channel: str) -> list[str]:
        """The channel's handles whose history hasn't been fetched yet."""
        with session_scope(self._engine) as session:
            done = set(
                session.exec(
                    select(HandleFetchedRow.id).where(
                        HandleFetchedRow.id.startswith(f"{channel}:")
                    )
                ).all()
            )
        return [
            h for h in self.channel_handles(channel) if f"{channel}:{h}" not in done
        ]

    def mark_fetched(
        self, channel: str, handles: Sequence[str], *, now: datetime
    ) -> None:
        with session_scope(self._engine) as session:
            for handle in handles:
                key = f"{channel}:{handle}"
                if session.get(HandleFetchedRow, key) is None:
                    session.add(HandleFetchedRow(id=key, fetched_at=iso(now)))

    def person_for(self, channel: str, handle: str) -> str:
        with session_scope(self._engine) as session:
            row = session.get(HandleRow, f"{channel}:{handle}")
        return row.person_id if row else ""

    def forget_person(self, person_id: str) -> None:
        with session_scope(self._engine) as session:
            session.execute(delete(HandleRow).where(HandleRow.person_id == person_id))
        self._link_threads()

    def _link_threads(self) -> None:
        """Threads whose handle now has a person get that person. A removed
        handle is forgotten as fetched, so adding it back fetches its history."""
        with session_scope(self._engine) as session:
            handles = {
                f"{h.channel}:{h.handle}": h.person_id
                for h in session.exec(select(HandleRow)).all()
            }
            for thread in session.exec(select(ThreadRow)).all():
                person = handles.get(f"{thread.channel}:{thread.handle}", "")
                if thread.person_id != person:
                    thread.person_id = person
                    session.add(thread)
            for fetched in session.exec(select(HandleFetchedRow)).all():
                if fetched.id not in handles:
                    session.delete(fetched)

    # threads and messages
    def add(self, found: Sequence[Incoming], *, now: datetime) -> int:
        """Store what a connector found; returns how many were new."""
        new = 0
        with session_scope(self._engine) as session:
            for item in sorted(found, key=lambda m: m.at):
                message_id = f"{item.channel}:{item.external_id}"
                if session.get(MessageRow, message_id) is not None:
                    continue
                thread_id = f"{item.channel}:{item.thread_external_id}"
                thread = session.get(ThreadRow, thread_id)
                person = session.get(HandleRow, f"{item.channel}:{item.handle}")
                if thread is None:
                    thread = ThreadRow(
                        id=thread_id,
                        channel=item.channel,
                        external_id=item.thread_external_id,
                        handle=item.handle,
                        person_id=person.person_id if person else "",
                        subject=item.subject,
                        updated_at=iso(now),
                    )
                elif person and not thread.person_id:
                    thread.person_id = person.person_id
                stamp = iso(item.at)
                if stamp >= (thread.last_at or ""):
                    thread.last_at = stamp
                    thread.last_snippet = snippet(item.text)
                    thread.last_direction = item.direction
                    thread.unread = 1 if item.direction == IN else 0
                    if item.subject and not thread.subject:
                        thread.subject = item.subject
                thread.updated_at = iso(now)
                session.add(thread)
                session.add(
                    MessageRow(
                        id=message_id,
                        thread_id=thread_id,
                        direction=item.direction,
                        author=item.author,
                        text=item.text[:MAX_TEXT],
                        at=stamp,
                        ref=item.ref,
                    )
                )
                session.flush()
                new += 1
        return new

    def threads(
        self, person_id: str | None = None, *, limit: int = 100
    ) -> list[Thread]:
        """Threads, latest first (a person's, or every thread with a person)."""
        with session_scope(self._engine) as session:
            query = select(ThreadRow)
            if person_id is not None:
                query = query.where(ThreadRow.person_id == person_id)
            else:
                query = query.where(ThreadRow.person_id != "")
            rows = session.exec(
                query.order_by(ThreadRow.last_at.desc(), ThreadRow.id).limit(limit)
            ).all()
        return [_thread(row) for row in rows]

    def thread(self, thread_id: str) -> Thread | None:
        with session_scope(self._engine) as session:
            row = session.get(ThreadRow, thread_id)
        return _thread(row) if row else None

    def messages(self, person_id: str, *, limit: int = 200) -> list[Message]:
        """Every message with a person across channels, oldest first."""
        with session_scope(self._engine) as session:
            ids = select(ThreadRow.id).where(ThreadRow.person_id == person_id)
            rows = session.exec(
                select(MessageRow)
                .where(MessageRow.thread_id.in_(ids))
                .order_by(MessageRow.at.desc(), MessageRow.id)
                .limit(limit)
            ).all()
        return [_message(row) for row in reversed(rows)]

    def last_message(self, thread_id: str) -> Message | None:
        with session_scope(self._engine) as session:
            row = session.exec(
                select(MessageRow)
                .where(MessageRow.thread_id == thread_id)
                .order_by(MessageRow.at.desc(), MessageRow.id)
                .limit(1)
            ).first()
        return _message(row) if row else None

    def mark_read(self, person_id: str) -> None:
        with session_scope(self._engine) as session:
            session.execute(
                update(ThreadRow)
                .where(ThreadRow.person_id == person_id)
                .values(unread=0)
            )

    def unread(self) -> list[Thread]:
        """Threads whose last message is from the other person, unread."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(ThreadRow)
                .where(ThreadRow.unread == 1, ThreadRow.person_id != "")
                .order_by(ThreadRow.last_at.desc(), ThreadRow.id)
            ).all()
        return [_thread(row) for row in rows]

    # outbox
    def queue(
        self,
        person_id: str,
        channel: str,
        text: str,
        *,
        now: datetime,
        subject: str = "",
        state: str = QUEUED,
        resume_id: str = "",
    ) -> Outgoing:
        """A reply to send from the Mac (or, with ``state=DRAFT``, to review)."""
        body = str(text or "").replace("\r\n", "\n").strip()
        if not body:
            raise MessageError("Write a message first.")
        if len(body) > MAX_TEXT:
            raise MessageError("That message is too long.")
        if channel not in CHANNELS:
            raise MessageError("Unknown channel.")
        to = self.handles(person_id).get(channel)
        if not to:
            raise MessageError(
                f"Add their {CHANNELS[channel]} first (Edit → {CHANNELS[channel]})."
            )
        latest = next(
            (t for t in self.threads(person_id) if t.channel == channel), None
        )
        subject = " ".join(subject.split())[:200]
        if channel == GMAIL and not subject:
            subject = (
                latest.subject
                if latest and latest.subject.lower().startswith("re:")
                else f"Re: {latest.subject}"
                if latest and latest.subject
                else ""
            )
            if not subject:
                raise MessageError("A new email needs a subject.")
        row = OutboxRow(
            id="o" + secrets.token_hex(5),
            person_id=person_id,
            channel=channel,
            to=to,
            thread_id=latest.id if latest else "",
            subject=subject,
            text=body,
            state=state,
            created_at=iso(now),
        )
        if resume_id and channel == LINKEDIN:
            raise MessageError("LinkedIn messages can't carry the resume.")
        with session_scope(self._engine) as session:
            session.add(row)
            if resume_id:
                session.add(AttachmentRow(outbox_id=row.id, resume_id=resume_id))
        return _outgoing(row)

    def attachment(self, outbox_id: str) -> str:
        """The resume going out with a message ("" if none)."""
        with session_scope(self._engine) as session:
            row = session.get(AttachmentRow, outbox_id)
        return row.resume_id if row else ""

    def outbox(self, person_id: str | None = None) -> list[Outgoing]:
        """Drafts and messages not sent yet (or that failed)."""
        with session_scope(self._engine) as session:
            query = select(OutboxRow).where(OutboxRow.state != SENT)
            if person_id is not None:
                query = query.where(OutboxRow.person_id == person_id)
            rows = session.exec(query.order_by(OutboxRow.created_at)).all()
        return [_outgoing(row) for row in rows]

    def outgoing(self, outbox_id: str) -> Outgoing | None:
        with session_scope(self._engine) as session:
            row = session.get(OutboxRow, outbox_id)
        return _outgoing(row) if row else None

    def edit_draft(
        self, outbox_id: str, *, send: bool, text: str | None = None
    ) -> None:
        with session_scope(self._engine) as session:
            row = session.get(OutboxRow, outbox_id)
            if row is None or row.state not in (DRAFT, FAILED):
                raise MessageError("That message can't be changed now.", status=409)
            if text is not None:
                body = text.replace("\r\n", "\n").strip()
                if not body:
                    raise MessageError("Write a message first.")
                row.text = body
            if send:
                row.state, row.attempts, row.error = QUEUED, 0, ""
            session.add(row)

    def discard(self, outbox_id: str) -> None:
        with session_scope(self._engine) as session:
            session.execute(
                delete(OutboxRow).where(
                    OutboxRow.id == outbox_id,
                    OutboxRow.state.in_((DRAFT, FAILED, QUEUED)),
                )
            )

    def claim_sends(
        self, channel: str, *, now: datetime, limit: int = 5
    ) -> list[Outgoing]:
        stale = iso(now - CLAIM_TTL)
        claimed = []
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(OutboxRow)
                .where(OutboxRow.channel == channel)
                .where(
                    (OutboxRow.state == QUEUED)
                    | ((OutboxRow.state == SENDING) & (OutboxRow.claimed_at < stale))
                )
                .order_by(OutboxRow.created_at)
                .limit(limit)
            ).all()
            ids = [row.id for row in rows]
        for outbox_id in ids:
            with session_scope(self._engine) as session:
                result = session.execute(
                    update(OutboxRow)
                    .where(OutboxRow.id == outbox_id)
                    .where(
                        (OutboxRow.state == QUEUED)
                        | (
                            (OutboxRow.state == SENDING)
                            & (OutboxRow.claimed_at < stale)
                        )
                    )
                    .values(
                        state=SENDING,
                        claimed_at=iso(now),
                        attempts=OutboxRow.attempts + 1,
                    )
                    .returning(OutboxRow.id)
                )
                if result.first() is not None:
                    claimed.append(self.outgoing(outbox_id))
        return [c for c in claimed if c is not None]

    def sent(self, out: Outgoing, done: Sent, *, author: str, now: datetime) -> None:
        """Record a sent message: the outbox row, and the message in its thread."""
        self.add(
            [
                Incoming(
                    channel=out.channel,
                    thread_external_id=done.thread_external_id,
                    external_id=done.external_id,
                    handle=out.to,
                    direction=OUT,
                    text=out.text,
                    at=done.at,
                    author=author,
                    subject=out.subject,
                    ref=done.ref,
                )
            ],
            now=now,
        )
        with session_scope(self._engine) as session:
            session.execute(
                update(OutboxRow)
                .where(OutboxRow.id == out.id)
                .values(state=SENT, sent_at=iso(now), error="", claimed_at=None)
            )

    def send_failed(self, outbox_id: str, error: str) -> None:
        with session_scope(self._engine) as session:
            row = session.get(OutboxRow, outbox_id)
            if row is None:
                return
            row.error = error[:300]
            row.claimed_at = None
            row.state = FAILED if row.attempts >= MAX_SEND_ATTEMPTS else QUEUED
            session.add(row)

    # sync state
    def sync_state(self, channel: str) -> SyncStateRow | None:
        with session_scope(self._engine) as session:
            return session.get(SyncStateRow, channel)

    def set_sync_state(self, channel: str, **values) -> None:
        with session_scope(self._engine) as session:
            row = session.get(SyncStateRow, channel) or SyncStateRow(channel=channel)
            for name, value in values.items():
                setattr(row, name, value)
            session.add(row)

    def activity(self) -> dict[str, "Activity"]:
        """Per person: their last message, and your last one (#179)."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(
                    ThreadRow.person_id,
                    MessageRow.direction,
                    func.max(MessageRow.at),
                )
                .join(ThreadRow, ThreadRow.id == MessageRow.thread_id)
                .where(ThreadRow.person_id != "")
                .group_by(ThreadRow.person_id, MessageRow.direction)
            ).all()
            # The channel of each person's latest message of yours.
            outs = {person: at for person, direction, at in rows if direction == OUT}
            channels = {}
            for person, at in outs.items():
                row = session.exec(
                    select(ThreadRow.channel)
                    .join(MessageRow, MessageRow.thread_id == ThreadRow.id)
                    .where(ThreadRow.person_id == person, MessageRow.at == at)
                    .limit(1)
                ).first()
                channels[person] = row or ""
        found: dict[str, Activity] = {}
        for person, direction, at in rows:
            item = found.setdefault(person, Activity())
            if direction == OUT:
                item.last_out = aware(at)
                item.out_channel = channels.get(person, "")
            else:
                item.last_in = aware(at)
        return found

    def counts(self) -> dict[str, int]:
        with session_scope(self._engine) as session:
            return {
                "threads": session.scalar(select(func.count()).select_from(ThreadRow))
                or 0,
                "unread": session.scalar(
                    select(func.count())
                    .select_from(ThreadRow)
                    .where(ThreadRow.unread == 1)
                )
                or 0,
            }


# --- the Mac's side ----------------------------------------------------------- #


class Connector(Protocol):
    channel: str

    async def account(self) -> str:
        """Who is connected (e.g. the Gmail address)."""

    async def fetch(
        self, handles: Sequence[str], *, since: datetime | None
    ) -> list[Incoming]:
        """New-ish messages with these handles."""

    async def send(self, out: Outgoing, *, reply_to: Message | None) -> Sent:
        """Send one message; raise if it can't."""


@dataclass
class MessageSync:
    """Sends queued messages and fetches new ones, for each connector."""

    db_path: str | Path
    connectors: list = field(default_factory=list)
    clock: object = now_utc
    every: timedelta = SYNC_EVERY
    # Runs after every pass (#179: follow-ups from what was sent and received).
    after: object = None
    # Answers the app's requests to list and read chats (#180, #181).
    requests: object = None

    def __post_init__(self) -> None:
        self.store = MessageStore(self.db_path)

    async def run_once(self, *, limit: int | None = None) -> SyncReport:
        report = SyncReport()
        for connector in self.connectors:
            channel = connector.channel
            try:
                account = await connector.account()
            except Exception as exc:  # noqa: BLE001 - shown on the Messages page
                self.store.set_sync_state(channel, error=first_line(exc))
                report.errors.append(f"{channel}: {first_line(exc)}")
                continue
            for out in self.store.claim_sends(channel, now=self.clock()):
                reply_to = (
                    self.store.last_message(out.thread_id) if out.thread_id else None
                )
                extra = {}
                resume_id = self.store.attachment(out.id)
                if resume_id:
                    from .resume import Resumes

                    found = Resumes(self.db_path).file(resume_id)
                    if found is None:
                        self.store.send_failed(
                            out.id, "the attached resume was deleted"
                        )
                        continue
                    extra["attachment"] = found
                try:
                    done = await connector.send(out, reply_to=reply_to, **extra)
                except Exception as exc:  # noqa: BLE001 - retried
                    self.store.send_failed(out.id, first_line(exc))
                    report.errors.append(f"{channel} send: {first_line(exc)}")
                    report.failed += 1
                    continue
                self.store.sent(out, done, author=account, now=self.clock())
                report.written += 1
            # A handle added since the last pass gets its history now (#188):
            # with the channel's `since` it would only ever see newer messages.
            new = self.store.unfetched_handles(channel)
            if new:
                try:
                    found = await connector.fetch(new, since=None)
                except Exception as exc:  # noqa: BLE001 - tried again next pass
                    report.errors.append(f"{channel}: {first_line(exc)}")
                    new = []
                else:
                    report.written += self.store.add(found, now=self.clock())
                    self.store.mark_fetched(channel, new, now=self.clock())
            state = self.store.sync_state(channel)
            last = aware(state.synced_at) if state and state.synced_at else None
            if last is not None and self.clock() - last < self.every:
                continue
            handles = [h for h in self.store.channel_handles(channel) if h not in new]
            try:
                found = await connector.fetch(handles, since=last) if handles else []
            except Exception as exc:  # noqa: BLE001 - tried again next pass
                self.store.set_sync_state(
                    channel, account=account, error=first_line(exc)
                )
                report.errors.append(f"{channel}: {first_line(exc)}")
                continue
            report.written += self.store.add(found, now=self.clock())
            self.store.set_sync_state(
                channel, account=account, synced_at=iso(self.clock()), error=""
            )
        if self.requests is not None:
            report.errors.extend(await self.requests.run(self.connectors))
        if self.after is not None:
            try:
                self.after()
            except Exception as exc:  # noqa: BLE001 - never stops syncing
                report.errors.append(f"follow-ups: {first_line(exc)}")
        return report


# --- reading whole chats, on request (#180, #181) ------------------------------ #

LIST_CHATS, IMPORT_CHAT, FIND_OUTREACH = "chats", "import", "outreach"
JOB_KINDS = (LIST_CHATS, IMPORT_CHAT, FIND_OUTREACH)
JOB_DONE, JOB_FAILED, JOB_PENDING, JOB_RUNNING = "done", "failed", "pending", "running"
JOB_KEEP = timedelta(days=2)  # chat lists and drafts of contacts aren't kept long


@dataclass(frozen=True)
class ChatSummary:
    channel: str
    id: str  # the channel's chat or thread id
    name: str
    handle: str  # the other person's handle ("" for a group)
    is_group: bool
    last_at: datetime
    last_from_me: bool
    preview: str = ""


@dataclass(frozen=True)
class ChatLine:
    """One message of a chat being read for contacts."""

    direction: str
    author: str
    text: str
    at: datetime
    vcards: tuple[str, ...] = ()


@dataclass(frozen=True)
class Card:
    """A shared contact card (vCard)."""

    name: str
    phones: tuple[str, ...] = ()
    emails: tuple[str, ...] = ()
    org: str = ""
    title: str = ""


def parse_vcard(text: str) -> Card | None:
    """The useful fields of a vCard (``None`` if it has no name)."""
    name, phones, emails, org, title = "", [], [], "", ""
    for raw in str(text or "").replace("\r\n", "\n").split("\n"):
        if ":" not in raw:
            continue
        key, value = raw.split(":", 1)
        field_name, _, params = key.partition(";")
        # Apple and WhatsApp group fields: "item1.TEL;waid=…".
        field_name, value = field_name.upper().rsplit(".", 1)[-1], value.strip()
        if field_name == "FN":
            name = value
        elif field_name == "N" and not name:
            parts = [p for p in value.split(";") if p]
            name = " ".join(reversed(parts[:2]))
        elif field_name == "TEL":
            waid = re.search(r"waid=(\d+)", params, re.I)
            phones.append(waid.group(1) if waid else re.sub(r"[^\d+]", "", value))
        elif field_name == "EMAIL":
            emails.append(value.lower())
        elif field_name == "ORG":
            org = value.replace(";", " ").strip()
        elif field_name == "TITLE":
            title = value
    if not name:
        return None
    return Card(name, tuple(p for p in phones if p), tuple(emails), org, title)


class JobRow(SQLModel, table=True):
    __tablename__ = "msg_jobs"

    id: str = Field(primary_key=True)
    kind: str
    params: str = "{}"
    state: str = JOB_PENDING
    result: str = ""
    error: str = ""
    created_at: str
    claimed_at: str | None = None
    finished_at: str | None = None


@dataclass(frozen=True)
class Job:
    id: str
    kind: str
    params: dict
    state: str
    result: object
    error: str
    created_at: datetime
    finished_at: datetime | None

    @property
    def waiting(self) -> bool:
        return self.state in (JOB_PENDING, JOB_RUNNING)


def _job(row: JobRow) -> Job:
    import json

    return Job(
        row.id,
        row.kind,
        json.loads(row.params or "{}"),
        row.state,
        json.loads(row.result) if row.result else None,
        row.error,
        aware(row.created_at),
        aware(row.finished_at) if row.finished_at else None,
    )


class JobQueue:
    """Requests from the app that only the Mac can do: list chats, read one
    for contacts, find outreach (``msg_jobs``)."""

    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, JobRow)

    def ask(self, kind: str, params: dict, *, now: datetime) -> Job:
        import json

        if kind not in JOB_KINDS:
            raise MessageError("Unknown request.")
        row = JobRow(
            id="j" + secrets.token_hex(5),
            kind=kind,
            params=json.dumps(params),
            created_at=iso(now),
        )
        with session_scope(self._engine) as session:
            session.execute(
                delete(JobRow).where(JobRow.created_at < iso(now - JOB_KEEP))
            )
            session.add(row)
        return _job(row)

    def get(self, job_id: str) -> Job | None:
        with session_scope(self._engine) as session:
            row = session.get(JobRow, job_id)
        return _job(row) if row else None

    def latest(self, kind: str) -> Job | None:
        with session_scope(self._engine) as session:
            row = session.exec(
                select(JobRow)
                .where(JobRow.kind == kind)
                .order_by(JobRow.created_at.desc(), JobRow.id)
                .limit(1)
            ).first()
        return _job(row) if row else None

    def claim(self, *, now: datetime, limit: int = 3) -> list[Job]:
        stale = iso(now - CLAIM_TTL)
        claimed = []
        with session_scope(self._engine) as session:
            ids = session.exec(
                select(JobRow.id)
                .where(
                    (JobRow.state == JOB_PENDING)
                    | ((JobRow.state == JOB_RUNNING) & (JobRow.claimed_at < stale))
                )
                .order_by(JobRow.created_at)
                .limit(limit)
            ).all()
        for job_id in ids:
            with session_scope(self._engine) as session:
                won = session.execute(
                    update(JobRow)
                    .where(JobRow.id == job_id)
                    .where(
                        (JobRow.state == JOB_PENDING)
                        | ((JobRow.state == JOB_RUNNING) & (JobRow.claimed_at < stale))
                    )
                    .values(state=JOB_RUNNING, claimed_at=iso(now))
                    .returning(JobRow.id)
                ).first()
            if won is not None:
                claimed.append(self.get(job_id))
        return [j for j in claimed if j is not None]

    def finish(self, job_id: str, result: object, *, now: datetime) -> None:
        import json

        with session_scope(self._engine) as session:
            session.execute(
                update(JobRow)
                .where(JobRow.id == job_id)
                .values(
                    state=JOB_DONE,
                    result=json.dumps(result),
                    finished_at=iso(now),
                    error="",
                )
            )

    def fail(self, job_id: str, error: str, *, now: datetime) -> None:
        with session_scope(self._engine) as session:
            session.execute(
                update(JobRow)
                .where(JobRow.id == job_id)
                .values(state=JOB_FAILED, error=error[:300], finished_at=iso(now))
            )
