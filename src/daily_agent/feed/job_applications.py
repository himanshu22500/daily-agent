"""Applications the Mac prepares and sends for approved jobs (#197).

One ``job_applications`` row per attempt at one job's application form. Its
``fields`` are the *packet*: every field the form asks for, with the proposed
answer, where it came from, and whether only the reader can answer it. The
reader reviews and edits the packet on ``/jobs/<id>/apply``, then taps Send;
the Mac fills the form in and (in ``submit`` mode) submits it. What was sent,
a screenshot, and how it ended are kept on the row.

States::

    queued ─▶ preparing ─▶ review ─send─▶ send ─▶ sending ─▶ applied
                  │          (or straight to send   │       ├▶ dry_run (not submitted)
                  │           with review off)      │       └▶ needs_you
                  └──────────── needs_you ◀─────────┘
    cancelled: the job was applied to by hand, or skipped, meanwhile.

Only Greenhouse, Lever and Ashby forms are handled (``application_target``):
the page opened is rebuilt from the posting's board token and job id, so a
posting can't send the browser anywhere else.

The screenshot is a JPEG stored as base64 text, like resumes (#186), so the
feed server can show it from the shared database.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

from sqlalchemy import Text, and_, or_, update
from sqlmodel import Column, Field, SQLModel, func, select

from ..db import create_tables, make_engine, session_scope
from .job_postings import ATS, Posting

# --- states ------------------------------------------------------------------------ #
QUEUED, PREPARING, REVIEW, SEND, SENDING = (
    "queued",
    "preparing",
    "review",
    "send",
    "sending",
)
APPLIED, DRY_RUN, NEEDS_YOU, CANCELLED = "applied", "dry_run", "needs_you", "cancelled"
STATES: dict[str, str] = {
    QUEUED: "Waiting for your Mac",
    PREPARING: "Preparing",
    REVIEW: "Ready to review",
    SEND: "Waiting to send",
    SENDING: "Sending",
    APPLIED: "Applied",
    DRY_RUN: "Dry run done",
    NEEDS_YOU: "Needs you",
    CANCELLED: "Stopped",
}
OPEN = (QUEUED, PREPARING, REVIEW, SEND, SENDING)
DONE = (APPLIED, DRY_RUN, NEEDS_YOU, CANCELLED)

# --- modes (DAILY_AGENT_AUTO_APPLY) ------------------------------------------------- #
OFF, DRY, SUBMIT = "off", "dry_run", "submit"
MODES = (OFF, DRY, SUBMIT)

# --- field kinds --------------------------------------------------------------------- #
TEXT, TEXTAREA, EMAIL, TEL, URL, NUMBER, DATE = (
    "text",
    "textarea",
    "email",
    "tel",
    "url",
    "number",
    "date",
)
SELECT, MULTISELECT, CHECKBOX, FILE = "select", "multiselect", "checkbox", "file"
KINDS = (TEXT, TEXTAREA, EMAIL, TEL, URL, NUMBER, DATE)
KINDS += (SELECT, MULTISELECT, CHECKBOX, FILE)
CHOICE_KINDS = (SELECT, MULTISELECT, CHECKBOX)
YES, NO = "Yes", "No"

# Where an answer came from (shown on the review page).
FROM_PROFILE, FROM_RESUME, FROM_CLAUDE = "profile", "resume", "claude"
FROM_YOU, FROM_EARLIER, FROM_DECLINE = "you", "earlier", "decline"
SOURCES = {
    FROM_PROFILE: "From your profile",
    FROM_RESUME: "Your resume",
    FROM_CLAUDE: "Claude",
    FROM_YOU: "You",
    FROM_EARLIER: "From your last try",
    FROM_DECLINE: "Declined (voluntary)",
}

GREENHOUSE, LEVER, ASHBY = "greenhouse", "lever", "ashby"
ATS_NAMES = {GREENHOUSE: "Greenhouse", LEVER: "Lever", ASHBY: "Ashby"}
APPLY_PAGES = {
    GREENHOUSE: "https://job-boards.greenhouse.io/{}/jobs/{}",
    LEVER: "https://jobs.lever.co/{}/{}/apply",
    ASHBY: "https://jobs.ashbyhq.com/{}/{}/application",
}
# The hosts each ATS's form may live on (the browser must stay on them).
ATS_HOSTS = {
    GREENHOUSE: ("job-boards.greenhouse.io", "boards.greenhouse.io"),
    LEVER: ("jobs.lever.co",),
    ASHBY: ("jobs.ashbyhq.com",),
}

CLAIM_TTL = timedelta(minutes=20)
MAX_PREPARE_ATTEMPTS = 3
MAX_VALUE = 5000
MAX_FIELDS = 120
MAX_TEXT = 300

_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,99}$")
_JOB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,99}$")


class ApplicationError(ValueError):
    """A packet edit or a move that can't be done; the message is shown."""


# --- where to apply ------------------------------------------------------------------ #
@dataclass(frozen=True)
class ApplyTarget:
    ats: str  # greenhouse, lever, ashby
    token: str  # the board's token (company)
    job_id: str
    url: str  # the application page

    @property
    def ats_label(self) -> str:
        return ATS_NAMES[self.ats]


def _target(ats: str, token: str, job_id: str) -> ApplyTarget | None:
    token, job_id = token.strip(), job_id.strip()
    if not _TOKEN.match(token) or not _JOB_ID.match(job_id):
        return None
    url = APPLY_PAGES[ats].format(quote(token), quote(job_id, safe=""))
    return ApplyTarget(ats, token, job_id, url)


def target_from_link(link: str) -> ApplyTarget | None:
    """A Greenhouse, Lever or Ashby job link as a target (``None`` for any
    other link): ``job-boards.greenhouse.io/<token>/jobs/<id>``,
    ``jobs.lever.co/<site>/<id>[/apply]``, ``jobs.ashbyhq.com/<name>/<id>``."""
    parts = urlsplit(str(link or "").strip())
    if parts.scheme not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower()
    path = [p for p in parts.path.split("/") if p]
    if host in ATS_HOSTS[GREENHOUSE]:
        if len(path) >= 3 and path[1] == "jobs":
            return _target(GREENHOUSE, path[0], path[2])
        # boards.greenhouse.io/embed/job_app?for=<token>&token=<id>
        return None
    if host in ATS_HOSTS[LEVER] and len(path) >= 2:
        return _target(LEVER, path[0], path[1])
    if host in ATS_HOSTS[ASHBY] and len(path) >= 2:
        return _target(ASHBY, path[0], path[1])
    return None


def application_target(posting: Posting) -> ApplyTarget | None:
    """Where the Mac applies for ``posting``, or ``None`` when it can't (not
    a company-ATS job, or an ATS other than Greenhouse, Lever and Ashby).

    A job found on a careers board (#194) has ``external_id``
    ``"<token>:<job id>"``; the page is rebuilt from those. A job added by
    hand is read from its apply link or its link."""
    if posting.apply_kind != ATS:
        return None
    if posting.source in APPLY_PAGES:
        token, _, job_id = posting.external_id.partition(":")
        found = _target(posting.source, token, job_id)
        if found is not None:
            return found
    for link in (posting.apply_url, posting.url):
        found = target_from_link(link)
        if found is not None:
            return found
    return None


# --- the packet ---------------------------------------------------------------------- #
@dataclass(frozen=True)
class FormField:
    """One question on an application form, as the browser read it."""

    key: str  # the driver's id for it (stable while the form doesn't change)
    label: str
    kind: str = TEXT
    required: bool = False
    options: tuple[str, ...] = ()

    def for_writer(self) -> dict:
        data = {"key": self.key, "label": self.label, "kind": self.kind}
        data["required"] = self.required
        if self.options:
            data["options"] = list(self.options)
        return data


@dataclass(frozen=True)
class PacketField:
    """A form field with its proposed answer."""

    key: str
    label: str
    kind: str = TEXT
    required: bool = False
    options: tuple[str, ...] = ()
    value: str = ""
    source: str = ""  # FROM_*
    needs_you: bool = False  # only the reader can answer it
    note: str = ""  # why (Claude's note, or what's missing)
    bankable: bool = False  # a screening question worth keeping in the bank

    @property
    def blocking(self) -> bool:
        """Can't be sent like this: a required field still empty, or one only
        the reader can answer and still unanswered."""
        return self.required and (self.needs_you or not self.value.strip())

    @property
    def source_label(self) -> str:
        return SOURCES.get(self.source, "")

    @property
    def is_file(self) -> bool:
        return self.kind == FILE

    @property
    def chosen(self) -> list[str]:
        """The value as a list (a multiselect's choices, one per line)."""
        return [v.strip() for v in self.value.split("\n") if v.strip()]

    @classmethod
    def of(cls, field: FormField, **values) -> PacketField:
        return cls(
            key=field.key,
            label=field.label,
            kind=field.kind,
            required=field.required,
            options=tuple(field.options),
            **values,
        )


def _clip(text: object, limit: int = MAX_TEXT) -> str:
    return " ".join(str(text or "").split())[:limit]


def _norm(text: str) -> str:
    return " ".join(str(text or "").split()).casefold()


def pick_option(value: str, options: Iterable[str]) -> str | None:
    """The option ``value`` names (exact, then ignoring case and spaces);
    ``None`` if none does."""
    options = list(options)
    if value in options:
        return value
    want = _norm(value)
    return next((o for o in options if _norm(o) == want), None)


def clean_value(field: PacketField, value: object) -> str:
    """A value for ``field`` as typed or proposed; raises ``ApplicationError``
    when a choice isn't one of the field's options."""
    if field.kind == FILE:
        return field.value  # the resume: not typed
    text = str(value if value is not None else "").replace("\r\n", "\n").strip()
    if len(text) > MAX_VALUE:
        raise ApplicationError(f"The answer to “{field.label}” is too long.")
    if not text:
        return ""
    if field.kind == CHECKBOX:
        return YES if _norm(text) in ("yes", "true", "1", "on", "checked") else NO
    if field.kind == SELECT and field.options:
        chosen = pick_option(text, field.options)
        if chosen is None:
            raise ApplicationError(f"Pick one of the choices for “{field.label}”.")
        return chosen
    if field.kind == MULTISELECT and field.options:
        picked = []
        for part in text.split("\n"):
            if not part.strip():
                continue
            chosen = pick_option(part.strip(), field.options)
            if chosen is None:
                raise ApplicationError(f"“{part.strip()}” isn't a choice here.")
            if chosen not in picked:
                picked.append(chosen)
        return "\n".join(picked)
    if field.kind != TEXTAREA:
        text = " ".join(text.split())
    return text


def _packet(raw: str) -> tuple[PacketField, ...]:
    fields = []
    for item in json.loads(raw or "[]"):
        if isinstance(item, dict):
            item = {**item, "options": tuple(item.get("options") or ())}
            fields.append(PacketField(**item))
    return tuple(fields)


def _packet_json(fields: Iterable[PacketField]) -> str:
    return json.dumps(
        [{**asdict(f), "options": list(f.options)} for f in fields],
        ensure_ascii=False,
    )


# --- the table ----------------------------------------------------------------------- #
class ApplicationRow(SQLModel, table=True):
    __tablename__ = "job_applications"

    id: str = Field(primary_key=True)
    posting_id: str = Field(index=True)
    ats: str
    url: str = Field(sa_column=Column(Text, nullable=False))
    mode: str = ""  # dry_run or submit, decided when prepared
    state: str = Field(default=QUEUED, index=True)
    fields: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    # What was put in the form ({label: value}), once filled.
    answers_sent: str = Field(default="", sa_column=Column(Text, nullable=False))
    screenshot: str = Field(default="", sa_column=Column(Text, nullable=False))
    result: str = ""  # how it ended, for the reader
    error: str = ""  # why it stopped, or the last failed try
    created_at: str = Field(index=True)
    prepared_at: str | None = None
    send_at: str | None = None  # the reader tapped Send (or review is off)
    sent_at: str | None = None  # the Mac started filling the form to send it
    finished_at: str | None = None
    claimed_at: str | None = None
    attempts: int = 0  # tries at preparing
    updated_at: str


@dataclass(frozen=True)
class Application:
    id: str
    posting_id: str
    ats: str
    url: str
    mode: str
    state: str
    fields: tuple[PacketField, ...]
    answers_sent: dict[str, str]
    has_screenshot: bool
    result: str
    error: str
    created_at: datetime
    prepared_at: datetime | None
    send_at: datetime | None
    sent_at: datetime | None
    finished_at: datetime | None
    attempts: int
    updated_at: datetime

    @property
    def state_label(self) -> str:
        if self.state == SEND and self.mode == DRY:
            return "Waiting for the dry run"
        return STATES.get(self.state, self.state)

    @property
    def ats_label(self) -> str:
        return ATS_NAMES.get(self.ats, self.ats)

    @property
    def is_open(self) -> bool:
        return self.state in OPEN

    @property
    def dry(self) -> bool:
        return self.mode == DRY

    @property
    def needs_you(self) -> list[PacketField]:
        """Fields only the reader can answer, or required ones still empty."""
        return [f for f in self.fields if f.blocking]

    @property
    def ready_to_send(self) -> bool:
        return not self.needs_you

    def field(self, key: str) -> PacketField | None:
        return next((f for f in self.fields if f.key == key), None)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _aware(value: str | None) -> datetime | None:
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(timezone.utc)


def _application(row: ApplicationRow) -> Application:
    return Application(
        id=row.id,
        posting_id=row.posting_id,
        ats=row.ats,
        url=row.url,
        mode=row.mode,
        state=row.state,
        fields=_packet(row.fields),
        answers_sent=json.loads(row.answers_sent) if row.answers_sent else {},
        has_screenshot=bool(row.screenshot),
        result=row.result,
        error=row.error,
        created_at=_aware(row.created_at),
        prepared_at=_aware(row.prepared_at),
        send_at=_aware(row.send_at),
        sent_at=_aware(row.sent_at),
        finished_at=_aware(row.finished_at),
        attempts=row.attempts,
        updated_at=_aware(row.updated_at),
    )


# Columns read for lists (everything but the screenshot).
_LIGHT = [c for c in ApplicationRow.__table__.columns if c.name != "screenshot"]


def _light(row) -> Application:
    values = dict(row._mapping)
    values["screenshot"] = "x" if values.pop("has_shot") else ""
    return _application(ApplicationRow(**values))


class Applications:
    """The ``job_applications`` table."""

    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, ApplicationRow)

    def _select(self):
        has_shot = (func.length(ApplicationRow.screenshot) > 0).label("has_shot")
        return select(*_LIGHT, has_shot)

    # --- reading ----------------------------------------------------------------- #
    def get(self, application_id: str) -> Application | None:
        with session_scope(self._engine) as session:
            row = session.execute(
                self._select().where(ApplicationRow.id == application_id)
            ).first()
        return _light(row) if row else None

    def history(self, posting_id: str) -> list[Application]:
        """Every attempt for one job, newest first."""
        with session_scope(self._engine) as session:
            rows = session.execute(
                self._select()
                .where(ApplicationRow.posting_id == posting_id)
                .order_by(ApplicationRow.created_at.desc(), ApplicationRow.id)
            ).all()
        return [_light(row) for row in rows]

    def latest(self, posting_id: str) -> Application | None:
        attempts = self.history(posting_id)
        return attempts[0] if attempts else None

    def latest_for(self, posting_ids: Iterable[str]) -> dict[str, Application]:
        """The newest attempt of each job that has one (for the jobs page)."""
        ids = list(dict.fromkeys(posting_ids))
        if not ids:
            return {}
        with session_scope(self._engine) as session:
            rows = session.execute(
                self._select()
                .where(ApplicationRow.posting_id.in_(ids))
                .order_by(ApplicationRow.created_at.desc(), ApplicationRow.id)
            ).all()
        latest: dict[str, Application] = {}
        for row in rows:
            app = _light(row)
            latest.setdefault(app.posting_id, app)
        return latest

    def posting_ids(self) -> set[str]:
        """Jobs with any attempt."""
        with session_scope(self._engine) as session:
            return set(session.exec(select(ApplicationRow.posting_id).distinct()).all())

    def screenshot(self, application_id: str) -> bytes | None:
        with session_scope(self._engine) as session:
            row = session.get(ApplicationRow, application_id)
        if row is None or not row.screenshot:
            return None
        return base64.b64decode(row.screenshot)

    # --- the Mac's queue ----------------------------------------------------------- #
    def create(
        self,
        posting_id: str,
        target: ApplyTarget,
        *,
        state: str = QUEUED,
        now: datetime | None = None,
    ) -> Application:
        """A new attempt for ``posting_id``: ``queued`` for the Mac to prepare,
        or ``preparing`` (already claimed, by the Mac itself)."""
        if state not in (QUEUED, PREPARING):
            raise ValueError(f"an attempt starts queued or preparing, not {state!r}")
        stamp = _iso(_now(now))
        row = ApplicationRow(
            id="a" + secrets.token_hex(5),
            posting_id=posting_id,
            ats=target.ats,
            url=target.url,
            state=state,
            created_at=stamp,
            updated_at=stamp,
            claimed_at=stamp if state == PREPARING else None,
            attempts=1 if state == PREPARING else 0,
        )
        with session_scope(self._engine) as session:
            session.add(row)
        return self.get(row.id)

    def _claimable(self, states: tuple[str, ...], now: datetime):
        stale = _iso(now - CLAIM_TTL)
        return or_(
            ApplicationRow.state.in_(states),
            and_(
                ApplicationRow.state == PREPARING,
                ApplicationRow.claimed_at < stale,
                ApplicationRow.attempts < MAX_PREPARE_ATTEMPTS,
            ),
        )

    def claim_to_prepare(self, *, now: datetime) -> Application | None:
        """Take the oldest queued attempt (or one whose preparing run crashed)
        to prepare: ``preparing``. ``None`` if there's none."""
        with session_scope(self._engine) as session:
            ids = session.exec(
                select(ApplicationRow.id)
                .where(self._claimable((QUEUED,), now))
                .order_by(ApplicationRow.created_at, ApplicationRow.id)
                .limit(3)
            ).all()
        for application_id in ids:
            with session_scope(self._engine) as session:
                got = session.execute(
                    update(ApplicationRow)
                    .where(ApplicationRow.id == application_id)
                    .where(self._claimable((QUEUED,), now))
                    .values(
                        state=PREPARING,
                        claimed_at=_iso(now),
                        attempts=ApplicationRow.attempts + 1,
                        updated_at=_iso(now),
                    )
                    .returning(ApplicationRow.id)
                ).first()
            if got is not None:
                return self.get(application_id)
        return None

    def ready_to_send(self) -> list[Application]:
        """Attempts waiting to be sent, in the order Send was tapped."""
        with session_scope(self._engine) as session:
            rows = session.execute(
                self._select()
                .where(ApplicationRow.state == SEND)
                .order_by(ApplicationRow.send_at, ApplicationRow.id)
            ).all()
        return [_light(row) for row in rows]

    def claim_to_send(self, application_id: str, *, now: datetime) -> bool:
        """``send`` -> ``sending`` (only one runner wins)."""
        return self._set_if(
            application_id,
            (SEND,),
            state=SENDING,
            claimed_at=_iso(now),
            sent_at=_iso(now),
            updated_at=_iso(now),
        )

    def stale_sending(self, *, now: datetime) -> list[Application]:
        """Attempts left ``sending`` by a run that crashed."""
        with session_scope(self._engine) as session:
            rows = session.execute(
                self._select()
                .where(ApplicationRow.state == SENDING)
                .where(ApplicationRow.claimed_at < _iso(now - CLAIM_TTL))
            ).all()
        return [_light(row) for row in rows]

    def submits_since(self, moment: datetime) -> int:
        """Attempts sent in ``submit`` mode since ``moment`` (the daily cap)."""
        with session_scope(self._engine) as session:
            return (
                session.scalar(
                    select(func.count())
                    .select_from(ApplicationRow)
                    .where(ApplicationRow.mode == SUBMIT)
                    .where(ApplicationRow.sent_at >= _iso(moment))
                )
                or 0
            )

    def last_sent_at(self) -> datetime | None:
        """When the Mac last started sending a form in ``submit`` mode."""
        with session_scope(self._engine) as session:
            value = session.scalar(
                select(func.max(ApplicationRow.sent_at)).where(
                    ApplicationRow.mode == SUBMIT
                )
            )
        return _aware(value)

    # --- moves ------------------------------------------------------------------------ #
    def _set_if(self, application_id: str, states: tuple[str, ...], **values) -> bool:
        with session_scope(self._engine) as session:
            got = session.execute(
                update(ApplicationRow)
                .where(ApplicationRow.id == application_id)
                .where(ApplicationRow.state.in_(states))
                .values(**values)
                .returning(ApplicationRow.id)
            ).first()
        return got is not None

    def prepared(
        self,
        application_id: str,
        fields: Iterable[PacketField],
        *,
        mode: str,
        send: bool,
        now: datetime | None = None,
    ) -> Application:
        """The packet is ready: ``review``, or ``send`` straight away (review
        off and nothing needs the reader)."""
        packet = list(fields)[:MAX_FIELDS]
        stamp = _iso(_now(now))
        values = dict(
            fields=_packet_json(packet),
            mode=mode,
            state=SEND if send else REVIEW,
            prepared_at=stamp,
            claimed_at=None,
            error="",
            updated_at=stamp,
        )
        if send:
            values["send_at"] = stamp
        self._set_if(application_id, (PREPARING,), **values)
        return self.get(application_id)

    def prepare_failed(
        self, application_id: str, error: str, *, now: datetime | None = None
    ) -> Application:
        """Preparing didn't work this time (Claude or the page failed). It's
        tried again once ``CLAIM_TTL`` has passed, up to
        ``MAX_PREPARE_ATTEMPTS`` tries; then it needs the reader."""
        app = self.get(application_id)
        if app is None:
            raise KeyError(application_id)
        stamp = _iso(_now(now))
        if app.attempts >= MAX_PREPARE_ATTEMPTS:
            return self.finish(
                application_id,
                NEEDS_YOU,
                error=f"Couldn't prepare it ({_clip(error, 200)})",
                now=now,
            )
        self._set_if(
            application_id,
            (PREPARING,),
            error=_clip(error),
            updated_at=stamp,
        )
        return self.get(application_id)

    def edit(
        self,
        application_id: str,
        values: dict[str, object],
        *,
        send: bool = False,
        now: datetime | None = None,
    ) -> Application:
        """The reader's answers from the review page (``values`` by field
        key; fields left out keep their answer). An answer the reader changed
        becomes theirs and no longer needs them. With ``send``, the packet
        goes to ``send``, if no required field is still unanswered.

        Raises ``ApplicationError`` (with the reason) for a choice that isn't
        an option, an attempt no longer in review, or a send with a required
        field empty; nothing is saved then."""
        app = self.get(application_id)
        if app is None:
            raise KeyError(application_id)
        if app.state != REVIEW:
            raise ApplicationError(
                f"This application is {app.state_label.lower()} now; it can't be "
                "changed."
            )
        packet = []
        for f in app.fields:
            if f.key not in values or f.kind == FILE:
                packet.append(f)
                continue
            value = clean_value(f, values[f.key])
            if value != f.value:
                f = replace(f, value=value, source=FROM_YOU if value else "")
            if value.strip():
                f = replace(f, needs_you=False)
            packet.append(f)
        stamp = _iso(_now(now))
        update_values = dict(fields=_packet_json(packet), updated_at=stamp)
        if send:
            missing = [f.label for f in packet if f.blocking]
            if missing:
                raise ApplicationError(
                    "Answer these first: " + "; ".join(missing[:5]) + "."
                )
            update_values.update(state=SEND, send_at=stamp)
        if not self._set_if(application_id, (REVIEW,), **update_values):
            raise ApplicationError("This application was changed meanwhile.")
        return self.get(application_id)

    def finish(
        self,
        application_id: str,
        state: str,
        *,
        result: str = "",
        error: str = "",
        answers_sent: dict[str, str] | None = None,
        screenshot: bytes | None = None,
        now: datetime | None = None,
    ) -> Application:
        """How the attempt ended: ``applied``, ``dry_run``, ``needs_you`` or
        ``cancelled``, with what was sent and a screenshot."""
        if state not in DONE:
            raise ValueError(f"not a finished state: {state!r}")
        stamp = _iso(_now(now))
        values = dict(
            state=state,
            result=_clip(result),
            error=_clip(error),
            finished_at=stamp,
            claimed_at=None,
            updated_at=stamp,
        )
        if answers_sent is not None:
            values["answers_sent"] = json.dumps(answers_sent, ensure_ascii=False)
        if screenshot:
            values["screenshot"] = base64.b64encode(screenshot).decode()
        self._set_if(application_id, OPEN, **values)
        return self.get(application_id)

    def note(self, application_id: str, text: str) -> None:
        """A note on an attempt waiting to be sent (why it waits)."""
        self._set_if(application_id, (SEND,), error=_clip(text))

    def requeue(self, application_id: str, *, now: datetime | None = None) -> None:
        """Put a ``sending`` attempt back to ``send`` without having touched
        the form (the daily cap was reached, or the mode is off)."""
        self._set_if(
            application_id,
            (SENDING,),
            state=SEND,
            sent_at=None,
            claimed_at=None,
            updated_at=_iso(_now(now)),
        )

    def cancel_open(self, posting_id: str, reason: str, *, now=None) -> int:
        """Stop every open attempt of a job that isn't to be sent any more
        (applied to by hand, or skipped). Sending ones are left to finish."""
        stamp = _iso(_now(now))
        with session_scope(self._engine) as session:
            got = session.execute(
                update(ApplicationRow)
                .where(ApplicationRow.posting_id == posting_id)
                .where(ApplicationRow.state.in_((QUEUED, PREPARING, REVIEW, SEND)))
                .values(
                    state=CANCELLED,
                    result=_clip(reason),
                    finished_at=stamp,
                    claimed_at=None,
                    updated_at=stamp,
                )
                .returning(ApplicationRow.id)
            ).all()
        return len(got)


def earlier_answers(attempts: Iterable[Application]) -> dict[str, PacketField]:
    """Answers from a job's earlier attempts, by field key (newest wins), so
    trying again keeps what the reader typed."""
    found: dict[str, PacketField] = {}
    for app in attempts:  # newest first
        for f in app.fields:
            if f.key not in found and f.value.strip() and f.kind != FILE:
                found[f.key] = f
    return found


def summary(fields: Iterable[PacketField]) -> dict[str, str]:
    """What was put in the form, by label (for the record)."""
    out: dict[str, str] = {}
    for f in fields:
        if f.value.strip():
            label = f.label
            n = 2
            while label in out:
                label = f"{f.label} ({n})"
                n += 1
            out[label] = f.value
    return out
