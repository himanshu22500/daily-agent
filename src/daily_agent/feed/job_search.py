"""The job search: companies applied to, their interview rounds, and the
people to follow up with (#167).

- **Companies** (``job_companies``): one row per application: company, role,
  stage (Wishlist → Applied → Screening → Interviewing → Offer, or Rejected /
  Withdrawn), where it came from (a referral, a job board), a link, notes, the
  next step with its date, and a prep tag that links the company to its cards
  in the Interview tab (``blinkit`` → the Blinkit DSA pack and design cases).
- **Rounds** (``job_rounds``): each interview round of a company: what kind
  (recruiter screen, DSA, system design, ...), when, and how it went.
- **People** (``job_people``): recruiters, referrers, interviewers: who they
  are, at which company, how to reach them, notes, and a follow-up date with
  what to follow up about. Marking a follow-up done records the contact and
  clears the date; snoozing moves it.
- **Events** (``job_events``, #193): each application's activity log: added,
  moved from one stage to another, a note, ...: when, who did it (you, the
  assistant, Gmail or something automatic) and an optional link to what
  caused it (an email). ``save_company`` and ``set_stage`` write them. It
  feeds the board's "last activity", silent applications and the funnel
  (``job_board.py``). An undone move stays in the log, marked undone, so a
  later automatic pass can see it was taken back.

Times are the reader's local wall clock, as typed in the form: a round's
``at`` is ``YYYY-MM-DDTHH:MM`` (or just a date) and a follow-up is a date.
They compare as strings against "today" in the reader's zone. There is one
reader, so nothing here is per-user.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import delete, text
from sqlmodel import Field, SQLModel, select

from ..db import column_names, create_tables, make_engine, session_scope

# Stages, in pipeline order. The first five are the live pipeline.
WISHLIST, APPLIED, SCREENING, INTERVIEWING, OFFER = (
    "wishlist",
    "applied",
    "screening",
    "interviewing",
    "offer",
)
REJECTED, WITHDRAWN = "rejected", "withdrawn"
STAGES: dict[str, str] = {
    WISHLIST: "Wishlist",
    APPLIED: "Applied",
    SCREENING: "Screening",
    INTERVIEWING: "Interviewing",
    OFFER: "Offer",
    REJECTED: "Rejected",
    WITHDRAWN: "Withdrawn",
}
ACTIVE = (WISHLIST, APPLIED, SCREENING, INTERVIEWING, OFFER)
CLOSED = (REJECTED, WITHDRAWN)

ROUND_KINDS: dict[str, str] = {
    "recruiter": "Recruiter screen",
    "online": "Online assessment",
    "dsa": "DSA / coding",
    "design": "System design",
    "lld": "Low-level design",
    "hiring-manager": "Hiring manager",
    "behavioral": "Behavioral / culture",
    "other": "Other",
}
# How a round went. Upcoming until it has happened.
UPCOMING, PASSED, FAILED, CANCELLED, WAITING = (
    "upcoming",
    "passed",
    "failed",
    "cancelled",
    "waiting",
)
OUTCOMES: dict[str, str] = {
    UPCOMING: "Upcoming",
    WAITING: "Waiting to hear",
    PASSED: "Passed",
    FAILED: "Didn't pass",
    CANCELLED: "Cancelled",
}

# Why someone is inactive (#212).
CLOSE_REASONS: dict[str, str] = {
    "rejected": "Rejected",
    "no_reply": "No reply",
    "not_interested": "Not interested",
    "": "Inactive",
}

MAX_SHORT, MAX_NOTES = 200, 10_000

# The activity log (#193): what happened, and who did it.
CREATED, STAGE, ROUND, NOTE = "created", "stage", "round", "note"
YOU, ASSISTANT, GMAIL, AUTO = "you", "assistant", "gmail", "auto"
ACTORS: dict[str, str] = {
    YOU: "You",
    ASSISTANT: "Assistant",
    GMAIL: "From Gmail",
    AUTO: "Automatic",
}
MAX_DETAIL, MAX_REF = 500, 2000


class JobError(ValueError):
    """A form that can't be saved as sent."""


class CompanyRow(SQLModel, table=True):
    __tablename__ = "job_companies"

    id: str = Field(primary_key=True)
    name: str
    role: str = ""
    stage: str = APPLIED
    source: str = ""  # "Referral (Ankit)", "LinkedIn", "Careers page"
    link: str = ""
    prep_tag: str = ""  # Interview-tab tag for this company's prep
    notes: str = ""
    next_step: str = ""
    next_on: str = ""  # YYYY-MM-DD, local
    applied_on: str = ""  # YYYY-MM-DD, local
    created_at: str
    updated_at: str


class RoundRow(SQLModel, table=True):
    __tablename__ = "job_rounds"

    id: str = Field(primary_key=True)
    company_id: str = Field(index=True)
    kind: str = "other"
    title: str = ""
    at: str = ""  # YYYY-MM-DDTHH:MM or YYYY-MM-DD, local
    outcome: str = UPCOMING
    notes: str = ""
    created_at: str


class PersonRow(SQLModel, table=True):
    __tablename__ = "job_people"

    id: str = Field(primary_key=True)
    name: str
    title: str = ""  # "Recruiter", "SDE-3, referred me"
    company_id: str = ""
    contact: str = ""  # an email, phone or profile link
    notes: str = ""
    follow_up_on: str = ""  # YYYY-MM-DD, local; "" = nothing to follow up
    follow_up_note: str = ""
    last_contacted_on: str = ""
    # Inactive (#212): a rejection, or no longer worth chasing. Kept, but out
    # of follow-ups, "waiting on a reply" and the main list.
    closed_on: str = ""  # YYYY-MM-DD; "" = active
    closed_reason: str = ""  # one of CLOSE_REASONS
    created_at: str
    updated_at: str


class EventRow(SQLModel, table=True):
    __tablename__ = "job_events"

    id: int | None = Field(default=None, primary_key=True)
    company_id: str = Field(index=True)
    kind: str  # created | stage | round | note | ...
    from_stage: str = ""
    to_stage: str = ""  # a new company's first stage, or where it moved
    detail: str = ""
    at: str  # UTC ISO, like created_at
    by: str = YOU  # you | assistant | gmail | auto
    ref: str = ""  # what caused it, e.g. a link to the email (#196)
    undone_at: str = ""  # set when the change was taken back


@dataclass(frozen=True)
class Company:
    id: str
    name: str
    role: str
    stage: str
    source: str
    link: str
    prep_tag: str
    notes: str
    next_step: str
    next_on: str
    applied_on: str
    updated_at: str
    created_at: str = ""

    @property
    def stage_label(self) -> str:
        return STAGES.get(self.stage, self.stage)

    @property
    def active(self) -> bool:
        return self.stage in ACTIVE

    @property
    def updated(self) -> datetime | None:
        return _aware(self.updated_at) if self.updated_at else None


@dataclass(frozen=True)
class Round:
    id: str
    company_id: str
    kind: str
    title: str
    at: str
    outcome: str
    notes: str

    @property
    def label(self) -> str:
        return self.title or ROUND_KINDS.get(self.kind, "Round")

    @property
    def day(self) -> str:
        return self.at[:10]

    @property
    def time(self) -> str:
        return self.at[11:16] if len(self.at) >= 16 else ""


@dataclass(frozen=True)
class Person:
    id: str
    name: str
    title: str
    company_id: str
    contact: str
    notes: str
    follow_up_on: str
    follow_up_note: str
    last_contacted_on: str
    closed_on: str = ""
    closed_reason: str = ""

    @property
    def active(self) -> bool:
        return not self.closed_on

    @property
    def closed_label(self) -> str:
        return CLOSE_REASONS.get(self.closed_reason, "Inactive")

    @property
    def contact_href(self) -> str:
        """A link for ``contact``: a URL as is, an email or phone as one."""
        c = self.contact.strip()
        if c.startswith(("http://", "https://")):
            return c
        if "@" in c and " " not in c:
            return "mailto:" + c
        digits = re.sub(r"[\s\-().]", "", c)
        plus = digits.startswith("+")
        digits = digits.lstrip("+")
        if not digits.isdigit() or len(digits) < 7:
            return ""
        # Dial with the country code: a bare 10-digit number is Indian, and
        # "91XXXXXXXXXX" (how numbers come out of imports) needs its "+",
        # or the phone dials 91… as a local number.
        if not plus:
            if len(digits) == 11 and digits.startswith("0"):
                digits = "91" + digits[1:]
            if len(digits) == 10:
                digits = "91" + digits
            elif not (len(digits) == 12 and digits.startswith("91")):
                return "tel:" + digits
        return "tel:+" + digits


@dataclass(frozen=True)
class Event:
    id: int
    company_id: str
    kind: str
    from_stage: str
    to_stage: str
    detail: str
    at: str
    by: str
    ref: str
    undone_at: str

    @property
    def undone(self) -> bool:
        return bool(self.undone_at)

    @property
    def moment(self) -> datetime:
        return _aware(self.at)

    @property
    def label(self) -> str:
        """``Added to Applied``, ``Applied → Screening``, or the note."""
        to = STAGES.get(self.to_stage, self.to_stage)
        if self.kind == CREATED:
            return f"Added to {to}" if to else "Added"
        if self.kind == STAGE:
            was = STAGES.get(self.from_stage, self.from_stage)
            return f"{was} → {to}" if was else f"Moved to {to}"
        return self.detail or self.kind.capitalize()

    @property
    def by_label(self) -> str:
        return ACTORS.get(self.by, self.by)

    @property
    def ref_href(self) -> str:
        return self.ref if self.ref.startswith(("http://", "https://")) else ""


@dataclass(frozen=True)
class RoundAhead:
    round: Round
    company: Company


def _now_iso(now: datetime | None = None) -> str:
    moment = now or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _aware(moment: str) -> datetime:
    when = datetime.fromisoformat(moment)
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _new_id() -> str:
    return secrets.token_urlsafe(6).replace("-", "x").replace("_", "y")


def _short(value: object, name: str, *, required: bool = False) -> str:
    text = " ".join(str(value or "").split())
    if required and not text:
        raise JobError(f"{name} is required.")
    if len(text) > MAX_SHORT:
        raise JobError(f"{name} is too long.")
    return text


def _notes(value: object) -> str:
    text = str(value or "").replace("\r\n", "\n").strip()
    if len(text) > MAX_NOTES:
        raise JobError("The notes are too long.")
    return text


def _day(value: object, name: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError as exc:
        raise JobError(f"{name} isn't a date.") from exc


def _moment(value: object) -> str:
    """A ``datetime-local`` value (``YYYY-MM-DDTHH:MM``) or a date."""
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) <= 10:
        return _day(text, "The round's date")
    try:
        return datetime.fromisoformat(text).strftime("%Y-%m-%dT%H:%M")
    except ValueError as exc:
        raise JobError("The round's time isn't a date and time.") from exc


def _tag(value: object) -> str:
    text = str(value or "").strip().lower()
    return "-".join("".join(c if c.isalnum() else " " for c in text).split())[:40]


def _company(row: CompanyRow) -> Company:
    return Company(
        row.id,
        row.name,
        row.role,
        row.stage,
        row.source,
        row.link,
        row.prep_tag,
        row.notes,
        row.next_step,
        row.next_on,
        row.applied_on,
        row.updated_at,
        row.created_at,
    )


def _event(row: EventRow) -> Event:
    return Event(
        row.id,
        row.company_id,
        row.kind,
        row.from_stage,
        row.to_stage,
        row.detail,
        row.at,
        row.by,
        row.ref,
        row.undone_at,
    )


def _actor(by: str) -> str:
    if by not in ACTORS:
        raise JobError("Unknown actor.")
    return by


def _log(session, company_id: str, kind: str, *, at: str, **values) -> EventRow:
    """Add one event to the log (in the caller's transaction)."""
    row = EventRow(
        company_id=company_id,
        kind=kind,
        at=at,
        **{
            **values,
            "detail": " ".join(str(values.get("detail") or "").split())[:MAX_DETAIL],
            "ref": str(values.get("ref") or "").strip()[:MAX_REF],
        },
    )
    session.add(row)
    session.flush()  # the id
    return row


def _latest_move(session, company_id: str) -> EventRow | None:
    """The company's latest stage move that still stands."""
    return session.exec(
        select(EventRow)
        .where(EventRow.company_id == company_id)
        .where(EventRow.kind == STAGE)
        .where(EventRow.undone_at == "")
        .order_by(EventRow.at.desc(), EventRow.id.desc())
        .limit(1)
    ).first()


def _round(row: RoundRow) -> Round:
    return Round(
        row.id, row.company_id, row.kind, row.title, row.at, row.outcome, row.notes
    )


def _person(row: PersonRow) -> Person:
    return Person(
        row.id,
        row.name,
        row.title,
        row.company_id,
        row.contact,
        row.notes,
        row.follow_up_on,
        row.follow_up_note,
        row.last_contacted_on,
        row.closed_on or "",
        row.closed_reason or "",
    )


def _stage_order(company: Company) -> tuple:
    # Live pipeline furthest along first, then closed; soonest next step first.
    order = ACTIVE.index(company.stage) if company.stage in ACTIVE else -1 - len(ACTIVE)
    return (-order, company.next_on or "9999", company.name.lower())


class JobSearch:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, CompanyRow, RoundRow, PersonRow, EventRow)
        self._migrate()

    def _migrate(self) -> None:
        """Add the inactive columns (#212) to a ``job_people`` table made
        before them. Defaults keep inserts from older code working."""
        with session_scope(self._engine) as session:
            cols = column_names(session, "job_people")
            for col in ("closed_on", "closed_reason"):
                if col not in cols:
                    session.execute(
                        text(f"ALTER TABLE job_people ADD COLUMN {col} TEXT DEFAULT ''")
                    )

    # --- companies ----------------------------------------------------------- #
    def companies(self) -> list[Company]:
        """Every company: the live pipeline (furthest along first), then the
        closed ones."""
        with session_scope(self._engine) as session:
            rows = session.exec(select(CompanyRow)).all()
        return sorted(map(_company, rows), key=_stage_order)

    def company(self, company_id: str) -> Company | None:
        with session_scope(self._engine) as session:
            row = session.get(CompanyRow, company_id)
        return _company(row) if row else None

    def save_company(
        self,
        form: dict,
        company_id: str = "",
        *,
        by: str = YOU,
        detail: str = "",
        ref: str = "",
        now: datetime | None = None,
    ) -> Company:
        """Create a company (no ``company_id``) or update one from a form.
        Adding it, or a change of stage, goes in its log as done ``by`` (with
        ``detail`` and ``ref``, e.g. the email behind it)."""
        stage = form.get("stage") or APPLIED
        if stage not in STAGES:
            raise JobError("Unknown stage.")
        _actor(by)
        link = _short(form.get("link"), "The link")
        if link and not link.startswith(("http://", "https://")):
            link = "https://" + link
        values = dict(
            name=_short(form.get("name"), "The company", required=True),
            role=_short(form.get("role"), "The role"),
            stage=stage,
            source=_short(form.get("source"), "The source"),
            link=link,
            prep_tag=_tag(form.get("prep_tag") or form.get("name")),
            notes=_notes(form.get("notes")),
            next_step=_short(form.get("next_step"), "The next step"),
            next_on=_day(form.get("next_on"), "The next step's date"),
            applied_on=_day(form.get("applied_on"), "The applied date"),
            updated_at=_now_iso(now),
        )
        with session_scope(self._engine) as session:
            row = session.get(CompanyRow, company_id) if company_id else None
            if company_id and row is None:
                raise KeyError(company_id)
            at = values["updated_at"]
            if row is None:
                row = CompanyRow(id=_new_id(), created_at=at, **values)
                session.add(row)
                _log(
                    session,
                    row.id,
                    CREATED,
                    to_stage=stage,
                    detail=detail,
                    ref=ref,
                    by=by,
                    at=at,
                )
            else:
                was = row.stage
                for name, value in values.items():
                    setattr(row, name, value)
                session.add(row)
                if was != stage:
                    _log(
                        session,
                        row.id,
                        STAGE,
                        from_stage=was,
                        to_stage=stage,
                        detail=detail,
                        ref=ref,
                        by=by,
                        at=at,
                    )
            session.flush()
            return _company(row)

    def set_stage(
        self,
        company_id: str,
        stage: str,
        *,
        by: str = YOU,
        detail: str = "",
        ref: str = "",
        now: datetime | None = None,
    ) -> Event | None:
        """Move a company to ``stage`` and log the move (who, why, and a link
        to what caused it); returns the event, or None if it was already
        there."""
        if stage not in STAGES:
            raise JobError("Unknown stage.")
        _actor(by)
        with session_scope(self._engine) as session:
            row = session.get(CompanyRow, company_id)
            if row is None:
                raise KeyError(company_id)
            was = row.stage
            row.stage, row.updated_at = stage, _now_iso(now)
            session.add(row)
            if was == stage:
                return None
            return _event(
                _log(
                    session,
                    company_id,
                    STAGE,
                    from_stage=was,
                    to_stage=stage,
                    detail=detail,
                    ref=ref,
                    by=by,
                    at=row.updated_at,
                )
            )

    def delete_company(self, company_id: str) -> None:
        """Remove a company, its rounds and its log; its people stay,
        unlinked."""
        with session_scope(self._engine) as session:
            session.execute(delete(RoundRow).where(RoundRow.company_id == company_id))
            session.execute(delete(EventRow).where(EventRow.company_id == company_id))
            for person in session.exec(
                select(PersonRow).where(PersonRow.company_id == company_id)
            ).all():
                person.company_id = ""
                session.add(person)
            session.execute(delete(CompanyRow).where(CompanyRow.id == company_id))

    # --- the activity log (#193) ----------------------------------------------- #
    def add_event(
        self,
        company_id: str,
        kind: str,
        *,
        detail: str = "",
        by: str = YOU,
        ref: str = "",
        now: datetime | None = None,
    ) -> Event:
        """Log something that happened to an application (a note, a round,
        ...). Stage moves go through ``set_stage``."""
        if kind in (CREATED, STAGE) or not kind.isidentifier():
            raise JobError("Unknown kind of event.")
        _actor(by)
        with session_scope(self._engine) as session:
            if session.get(CompanyRow, company_id) is None:
                raise KeyError(company_id)
            return _event(
                _log(
                    session,
                    company_id,
                    kind,
                    detail=detail,
                    ref=ref,
                    by=by,
                    at=_now_iso(now),
                )
            )

    def events(self, company_id: str) -> list[Event]:
        """A company's log, newest first (undone moves included)."""
        return self.history([company_id]).get(company_id, [])

    def history(self, company_ids: list[str] | None = None) -> dict[str, list[Event]]:
        """Each company's log, newest first: these companies, or all."""
        with session_scope(self._engine) as session:
            query = select(EventRow)
            if company_ids is not None:
                query = query.where(EventRow.company_id.in_(list(company_ids)))
            rows = session.exec(
                query.order_by(EventRow.at.desc(), EventRow.id.desc())
            ).all()
        found: dict[str, list[Event]] = {}
        for row in rows:
            found.setdefault(row.company_id, []).append(_event(row))
        return found

    def last_activity(self, company_ids: list[str]) -> dict[str, Event]:
        """The latest event that still stands, per company (a company with
        nothing logged is left out)."""
        return {
            company_id: latest
            for company_id, events in self.history(company_ids).items()
            if (latest := next((e for e in events if not e.undone), None))
        }

    def undo_event(self, event_id: int, *, now: datetime | None = None) -> Event:
        """Take back a stage move (the Undo for automatic moves, #196): the
        company goes back where it was and the move stays in the log, marked
        undone. Only the latest move, and only while the company is still
        where it put it."""
        at = _now_iso(now)
        with session_scope(self._engine) as session:
            row = session.get(EventRow, event_id)
            if row is None:
                raise KeyError(event_id)
            if row.undone_at:
                return _event(row)
            company = session.get(CompanyRow, row.company_id)
            if row.kind != STAGE or company is None:
                raise JobError("Only a stage move can be undone.")
            latest = _latest_move(session, row.company_id)
            if latest is None or latest.id != row.id or company.stage != row.to_stage:
                raise JobError("It has moved since; set the stage instead.")
            company.stage, company.updated_at = row.from_stage, at
            row.undone_at = at
            session.add(company)
            session.add(row)
            return _event(row)

    def mark_undone(self, event_ids: list[int], *, now: datetime | None = None) -> None:
        """Mark logged notes and rounds as taken back (the Undo of a change
        made from an email, #196), so they no longer count as activity.
        Stage moves go through ``undo_event``."""
        if not event_ids:
            return
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(EventRow)
                .where(EventRow.id.in_(list(event_ids)))
                .where(EventRow.kind.not_in((CREATED, STAGE)))
                .where(EventRow.undone_at == "")
            ).all()
            for row in rows:
                row.undone_at = _now_iso(now)
                session.add(row)

    # --- rounds ---------------------------------------------------------------- #
    def rounds(self, company_id: str) -> list[Round]:
        """A company's rounds in time order (undated ones last)."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(RoundRow).where(RoundRow.company_id == company_id)
            ).all()
        return sorted(map(_round, rows), key=lambda r: (r.at or "9999", r.id))

    def rounds_by_company(self) -> dict[str, list[Round]]:
        """Every company's rounds, in time order (for the board, #306)."""
        with session_scope(self._engine) as session:
            rounds = [_round(row) for row in session.exec(select(RoundRow)).all()]
        found: dict[str, list[Round]] = {}
        for r in sorted(rounds, key=lambda r: (r.at or "9999", r.id)):
            found.setdefault(r.company_id, []).append(r)
        return found

    def save_round(
        self,
        company_id: str,
        form: dict,
        round_id: str = "",
        *,
        now: datetime | None = None,
    ) -> Round:
        kind = form.get("kind") or "other"
        outcome = form.get("outcome") or UPCOMING
        if kind not in ROUND_KINDS or outcome not in OUTCOMES:
            raise JobError("Unknown round type or outcome.")
        values = dict(
            kind=kind,
            title=_short(form.get("title"), "The round's name"),
            at=_moment(form.get("at")),
            outcome=outcome,
            notes=_notes(form.get("notes")),
        )
        with session_scope(self._engine) as session:
            if session.get(CompanyRow, company_id) is None:
                raise KeyError(company_id)
            row = session.get(RoundRow, round_id) if round_id else None
            if round_id and (row is None or row.company_id != company_id):
                raise KeyError(round_id)
            if row is None:
                row = RoundRow(
                    id=_new_id(),
                    company_id=company_id,
                    created_at=_now_iso(now),
                    **values,
                )
            else:
                for name, value in values.items():
                    setattr(row, name, value)
            session.add(row)
            session.flush()
            return _round(row)

    def delete_round(self, company_id: str, round_id: str) -> None:
        with session_scope(self._engine) as session:
            session.execute(
                delete(RoundRow).where(
                    RoundRow.id == round_id, RoundRow.company_id == company_id
                )
            )

    def rounds_ahead(self, today: date, *, days: int = 14) -> list[RoundAhead]:
        """Upcoming rounds from ``today`` to ``days`` ahead, soonest first."""
        until = (today + timedelta(days=days)).isoformat() + "~"
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(RoundRow, CompanyRow)
                .join(CompanyRow, CompanyRow.id == RoundRow.company_id)
                .where(RoundRow.outcome == UPCOMING)
                .where(RoundRow.at >= today.isoformat())
                .where(RoundRow.at <= until)
                .order_by(RoundRow.at, RoundRow.id)
            ).all()
        return [RoundAhead(_round(r), _company(c)) for r, c in rows]

    # --- people ----------------------------------------------------------------- #
    def people(self, company_id: str | None = None) -> list[Person]:
        """Active people with a follow-up first (soonest first), then by
        name; inactive people last."""
        with session_scope(self._engine) as session:
            query = select(PersonRow)
            if company_id is not None:
                query = query.where(PersonRow.company_id == company_id)
            rows = session.exec(query).all()
        return sorted(
            map(_person, rows),
            key=lambda p: (
                not p.active,
                not p.follow_up_on,
                p.follow_up_on,
                p.name.lower(),
            ),
        )

    def person(self, person_id: str) -> Person | None:
        with session_scope(self._engine) as session:
            row = session.get(PersonRow, person_id)
        return _person(row) if row else None

    def save_person(
        self, form: dict, person_id: str = "", *, now: datetime | None = None
    ) -> Person:
        company_id = str(form.get("company_id") or "")
        values = dict(
            name=_short(form.get("name"), "The name", required=True),
            title=_short(form.get("title"), "Their role"),
            company_id=company_id,
            contact=_short(form.get("contact"), "The contact"),
            notes=_notes(form.get("notes")),
            follow_up_on=_day(form.get("follow_up_on"), "The follow-up date"),
            follow_up_note=_short(form.get("follow_up_note"), "The follow-up note"),
            updated_at=_now_iso(now),
        )
        with session_scope(self._engine) as session:
            if company_id and session.get(CompanyRow, company_id) is None:
                raise JobError("Unknown company.")
            row = session.get(PersonRow, person_id) if person_id else None
            if person_id and row is None:
                raise KeyError(person_id)
            if row is None:
                row = PersonRow(id=_new_id(), created_at=values["updated_at"], **values)
            else:
                for name, value in values.items():
                    setattr(row, name, value)
            session.add(row)
            session.flush()
            return _person(row)

    def close_person(
        self, person_id: str, today: date, reason: str = "", *, now=None
    ) -> None:
        """Mark someone inactive (a rejection, say): their follow-up goes."""
        if reason and reason not in CLOSE_REASONS:
            raise JobError("Unknown reason.")
        self._update_person(
            person_id,
            closed_on=today.isoformat(),
            closed_reason=reason,
            follow_up_on="",
            follow_up_note="",
            now=now,
        )

    def reopen_person(self, person_id: str, *, now=None) -> None:
        self._update_person(person_id, closed_on="", closed_reason="", now=now)

    def follow_up_done(self, person_id: str, today: date, *, now=None) -> None:
        """Followed up: record the contact, clear the follow-up."""
        self._update_person(
            person_id,
            follow_up_on="",
            follow_up_note="",
            last_contacted_on=today.isoformat(),
            now=now,
        )

    def snooze(self, person_id: str, today: date, days: int, *, now=None) -> None:
        """Move the follow-up to ``days`` from ``today``."""
        if not 1 <= days <= 90:
            raise JobError("Snooze for 1-90 days.")
        self._update_person(
            person_id, follow_up_on=(today + timedelta(days=days)).isoformat(), now=now
        )

    def _update_person(self, person_id: str, *, now=None, **values) -> None:
        with session_scope(self._engine) as session:
            row = session.get(PersonRow, person_id)
            if row is None:
                raise KeyError(person_id)
            for name, value in values.items():
                setattr(row, name, value)
            row.updated_at = _now_iso(now)
            session.add(row)

    def mark_contacted(self, person_id: str, day: date) -> None:
        """Record the last contact day without counting it as an edit."""
        with session_scope(self._engine) as session:
            row = session.get(PersonRow, person_id)
            if row is not None and day.isoformat() > (row.last_contacted_on or ""):
                row.last_contacted_on = day.isoformat()
                session.add(row)

    def updated_at(self, person_id: str) -> datetime | None:
        """When the person was last edited (a follow-up set or changed)."""
        with session_scope(self._engine) as session:
            row = session.get(PersonRow, person_id)
        if row is None or not row.updated_at:
            return None
        moment = datetime.fromisoformat(row.updated_at)
        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)

    def delete_person(self, person_id: str) -> None:
        with session_scope(self._engine) as session:
            session.execute(delete(PersonRow).where(PersonRow.id == person_id))

    def follow_ups_due(self, today: date) -> list[Person]:
        """People to follow up with today or earlier (overdue first)."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(PersonRow)
                .where(PersonRow.follow_up_on != "")
                .where(PersonRow.follow_up_on <= today.isoformat())
                .where((PersonRow.closed_on == "") | (PersonRow.closed_on.is_(None)))
                .order_by(PersonRow.follow_up_on, PersonRow.name)
            ).all()
        return list(map(_person, rows))

    def companies_due(self, today: date) -> list[Company]:
        """Live companies whose next step is due today or earlier."""
        return [
            c
            for c in self.companies()
            if c.active and c.next_on and c.next_on <= today.isoformat()
        ]

    # --- snapshots, for the assistant's Undo (#173) ---------------------------- #
    _KINDS = {"company": CompanyRow, "round": RoundRow, "person": PersonRow}

    def round(self, round_id: str) -> Round | None:
        with session_scope(self._engine) as session:
            row = session.get(RoundRow, round_id)
        return _round(row) if row else None

    def snapshot(self, kind: str, record_id: str) -> dict | None:
        """A record as stored (for Undo); a company brings its rounds, its
        log and the ids of its people along."""
        model = self._KINDS[kind]
        with session_scope(self._engine) as session:
            row = session.get(model, record_id)
            if row is None:
                return None
            snap = {"row": row.model_dump()}
            if kind == "company":
                snap["rounds"] = [
                    r.model_dump()
                    for r in session.exec(
                        select(RoundRow).where(RoundRow.company_id == record_id)
                    ).all()
                ]
                snap["people"] = list(
                    session.exec(
                        select(PersonRow.id).where(PersonRow.company_id == record_id)
                    ).all()
                )
                snap["events"] = [
                    e.model_dump()
                    for e in session.exec(
                        select(EventRow).where(EventRow.company_id == record_id)
                    ).all()
                ]
            return snap

    def restore(
        self, kind: str, snap: dict, *, by: str = YOU, now: datetime | None = None
    ) -> None:
        """Put a snapshot back as it was (re-creating it if it was deleted).
        A company put back to an earlier stage gets the move that took it
        away marked undone in its log (or, if it has moved on since, a move
        back logged ``by``)."""
        model = self._KINDS[kind]
        company_id = snap["row"]["id"]
        with session_scope(self._engine) as session:
            current = session.get(CompanyRow, company_id) if kind == "company" else None
            was = current.stage if current is not None else None
            session.merge(model(**snap["row"]))
            for round_row in snap.get("rounds", []):
                session.merge(RoundRow(**round_row))
            for person_id in snap.get("people", []):
                person = session.get(PersonRow, person_id)
                if person is not None and not person.company_id:
                    person.company_id = company_id
                    session.add(person)
            for event_row in snap.get("events", []):
                session.merge(EventRow(**event_row))
            back_to = snap["row"].get("stage")
            if was is None or was == back_to:
                return
            at = _now_iso(now)
            session.flush()
            latest = _latest_move(session, company_id)
            if latest and (latest.from_stage, latest.to_stage) == (back_to, was):
                latest.undone_at = at
                session.add(latest)
            else:
                _log(
                    session,
                    company_id,
                    STAGE,
                    from_stage=was,
                    to_stage=back_to,
                    detail="Undo",
                    by=_actor(by),
                    at=at,
                )

    def remove(self, kind: str, record_id: str) -> None:
        if kind == "company":
            self.delete_company(record_id)
        elif kind == "person":
            self.delete_person(record_id)
        else:
            with session_scope(self._engine) as session:
                session.execute(delete(RoundRow).where(RoundRow.id == record_id))
