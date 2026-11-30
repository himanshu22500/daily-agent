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

Times are the reader's local wall clock, as typed in the form: a round's
``at`` is ``YYYY-MM-DDTHH:MM`` (or just a date) and a follow-up is a date.
They compare as strings against "today" in the reader's zone. There is one
reader, so nothing here is per-user.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import delete
from sqlmodel import Field, SQLModel, select

from ..db import create_tables, make_engine, session_scope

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

MAX_SHORT, MAX_NOTES = 200, 10_000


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
    created_at: str
    updated_at: str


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

    @property
    def stage_label(self) -> str:
        return STAGES.get(self.stage, self.stage)

    @property
    def active(self) -> bool:
        return self.stage in ACTIVE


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

    @property
    def contact_href(self) -> str:
        """A link for ``contact``: a URL as is, an email or phone as one."""
        c = self.contact.strip()
        if c.startswith(("http://", "https://")):
            return c
        if "@" in c and " " not in c:
            return "mailto:" + c
        digits = c.replace(" ", "").replace("-", "")
        if digits.lstrip("+").isdigit() and len(digits) >= 7:
            return "tel:" + digits
        return ""


@dataclass(frozen=True)
class RoundAhead:
    round: Round
    company: Company


def _now_iso(now: datetime | None = None) -> str:
    moment = now or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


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
    )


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
    )


def _stage_order(company: Company) -> tuple:
    # Live pipeline furthest along first, then closed; soonest next step first.
    order = ACTIVE.index(company.stage) if company.stage in ACTIVE else -1 - len(ACTIVE)
    return (-order, company.next_on or "9999", company.name.lower())


class JobSearch:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, CompanyRow, RoundRow, PersonRow)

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
        self, form: dict, company_id: str = "", *, now: datetime | None = None
    ) -> Company:
        """Create a company (no ``company_id``) or update one from a form."""
        stage = form.get("stage") or APPLIED
        if stage not in STAGES:
            raise JobError("Unknown stage.")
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
            if row is None:
                row = CompanyRow(
                    id=_new_id(), created_at=values["updated_at"], **values
                )
            else:
                for name, value in values.items():
                    setattr(row, name, value)
            session.add(row)
            session.flush()
            return _company(row)

    def set_stage(self, company_id: str, stage: str, *, now=None) -> None:
        if stage not in STAGES:
            raise JobError("Unknown stage.")
        with session_scope(self._engine) as session:
            row = session.get(CompanyRow, company_id)
            if row is None:
                raise KeyError(company_id)
            row.stage, row.updated_at = stage, _now_iso(now)
            session.add(row)

    def delete_company(self, company_id: str) -> None:
        """Remove a company and its rounds; its people stay, unlinked."""
        with session_scope(self._engine) as session:
            session.execute(delete(RoundRow).where(RoundRow.company_id == company_id))
            for person in session.exec(
                select(PersonRow).where(PersonRow.company_id == company_id)
            ).all():
                person.company_id = ""
                session.add(person)
            session.execute(delete(CompanyRow).where(CompanyRow.id == company_id))

    # --- rounds ---------------------------------------------------------------- #
    def rounds(self, company_id: str) -> list[Round]:
        """A company's rounds in time order (undated ones last)."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(RoundRow).where(RoundRow.company_id == company_id)
            ).all()
        return sorted(map(_round, rows), key=lambda r: (r.at or "9999", r.id))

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
        """People with a follow-up first (soonest first), then by name."""
        with session_scope(self._engine) as session:
            query = select(PersonRow)
            if company_id is not None:
                query = query.where(PersonRow.company_id == company_id)
            rows = session.exec(query).all()
        return sorted(
            map(_person, rows),
            key=lambda p: (not p.follow_up_on, p.follow_up_on, p.name.lower()),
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
        """A record as stored (for Undo); a company brings its rounds and the
        ids of its people along."""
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
            return snap

    def restore(self, kind: str, snap: dict) -> None:
        """Put a snapshot back as it was (re-creating it if it was deleted)."""
        model = self._KINDS[kind]
        with session_scope(self._engine) as session:
            session.merge(model(**snap["row"]))
            for round_row in snap.get("rounds", []):
                session.merge(RoundRow(**round_row))
            for person_id in snap.get("people", []):
                person = session.get(PersonRow, person_id)
                if person is not None and not person.company_id:
                    person.company_id = snap["row"]["id"]
                    session.add(person)

    def remove(self, kind: str, record_id: str) -> None:
        if kind == "company":
            self.delete_company(record_id)
        elif kind == "person":
            self.delete_person(record_id)
        else:
            with session_scope(self._engine) as session:
                session.execute(delete(RoundRow).where(RoundRow.id == record_id))
