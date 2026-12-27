"""The reader's job profile: what they're looking for (#192).

One row (``job_profile``, id ``me``) holding what a job is matched against:
the roles wanted, experience and level, cities and whether remote or hybrid
work is fine, expected and current CTC, notice period, work authorization,
must-have and avoid keywords, companies to skip, and a bank of answers to
standard screening questions (``{question, answer}``) that the apply issues
use to fill application forms. The applicant's contact details (name, email,
phone, LinkedIn, GitHub or portfolio, current city) fill the forms' standard
fields (#197); the matcher never sees them.

The fields are stored as one JSON document, so adding a field later needs no
schema change (deploys must work for the old and the new code at once).
Edited on ``/jobs/profile``; read by the job matcher (``JobSync``).
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import Text
from sqlmodel import Column, Field, SQLModel

from ..db import conflict_insert, create_tables, make_engine, session_scope
from .job_postings import company_name

ROW_ID = "me"
MAX_SHORT, MAX_ITEMS, MAX_ANSWERS = 200, 30, 100
MAX_ANSWER = 2000
# Years above the reader's that a post may ask for and still fit (#260).
DEFAULT_STRETCH = 2.0
# The applicant's contact details (#197): what application forms always ask.
CONTACT_FIELDS = (
    "full_name",
    "email",
    "phone",
    "linkedin_url",
    "github_url",
    "current_city",
)
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE = re.compile(r"^\+?[0-9 ()./-]{6,25}$")
# Form field names for the answers bank: answer_q_0 / answer_a_0, ...
ANSWER_Q, ANSWER_A = "answer_q_", "answer_a_"


class ProfileError(ValueError):
    """A profile form that can't be saved as sent; the message is shown."""


class ProfileRow(SQLModel, table=True):
    __tablename__ = "job_profile"

    id: str = Field(primary_key=True)
    data: str = Field(default="{}", sa_column=Column(Text, nullable=False))
    updated_at: str


@dataclass(frozen=True)
class Answer:
    question: str
    answer: str


@dataclass(frozen=True)
class Profile:
    roles: list[str] = field(default_factory=list)  # "Backend engineer", "SDE-2"
    years: float | None = None  # years of experience
    level: str = ""  # "Mid-level (SDE-2)"
    # How many years above ``years`` a post may ask for and still be a fit
    # (#260): with 3 years and the default 2, posts asking up to 5 do.
    stretch_years: float | None = None
    locations: list[str] = field(default_factory=list)  # cities
    remote_ok: bool = False
    hybrid_ok: bool = False
    expected_ctc: str = ""  # free text: "30 LPA fixed"
    current_ctc: str = ""
    notice_period: str = ""  # "30 days", "Immediate"
    work_authorization: str = ""  # "Indian citizen, no sponsorship needed"
    must_have: list[str] = field(default_factory=list)  # keywords
    avoid: list[str] = field(default_factory=list)  # keywords
    skip_companies: list[str] = field(default_factory=list)
    answers: list[Answer] = field(default_factory=list)
    # Contact details for application forms (#197).
    full_name: str = ""
    email: str = ""
    phone: str = ""  # "+91 98765 43210"
    linkedin_url: str = ""
    github_url: str = ""  # GitHub or a portfolio
    current_city: str = ""
    updated_at: datetime | None = None

    @property
    def is_empty(self) -> bool:
        """Nothing set yet (the Jobs page then nudges to set it up)."""
        return not (
            self.roles
            or self.years is not None
            or self.level
            or self.locations
            or self.remote_ok
            or self.hybrid_ok
            or self.must_have
        )

    @property
    def years_label(self) -> str:
        if self.years is None:
            return ""
        return f"{self.years:g}"

    @property
    def stretch(self) -> float:
        return DEFAULT_STRETCH if self.stretch_years is None else self.stretch_years

    @property
    def max_post_years(self) -> float | None:
        """The most years a post may ask for and still be a fit (#260)."""
        return None if self.years is None else self.years + self.stretch

    def for_matcher(self) -> dict:
        """What Claude sees when it scores a job (no screening answers,
        contact details or timestamps; CTC stays, since pay fit is part of
        the match). ``max_post_years`` is the years ceiling the matcher
        holds posts to (#260)."""
        data = asdict(self)
        data.pop("answers")
        data.pop("updated_at")
        data.pop("stretch_years")
        for name in CONTACT_FIELDS:
            data.pop(name)
        top = self.max_post_years
        data["max_post_years"] = None if top is None else round(top, 1)
        return data

    def for_applying(self) -> dict:
        """What Claude sees when it fills an application form (#197): all of
        it, the answers bank included, without the timestamp."""
        data = asdict(self)
        data.pop("updated_at")
        return data

    @property
    def first_name(self) -> str:
        return self.full_name.split(" ")[0] if self.full_name else ""

    @property
    def last_name(self) -> str:
        parts = self.full_name.split(" ")
        return " ".join(parts[1:]) if len(parts) > 1 else ""

    def as_form(self) -> dict[str, str]:
        """The profile as the page's form fields (lists comma-separated)."""
        form = {
            "roles": ", ".join(self.roles),
            "years": self.years_label,
            "stretch_years": ""
            if self.stretch_years is None
            else f"{self.stretch_years:g}",
            "level": self.level,
            "locations": ", ".join(self.locations),
            "remote_ok": "1" if self.remote_ok else "",
            "hybrid_ok": "1" if self.hybrid_ok else "",
            "expected_ctc": self.expected_ctc,
            "current_ctc": self.current_ctc,
            "notice_period": self.notice_period,
            "work_authorization": self.work_authorization,
            "must_have": ", ".join(self.must_have),
            "avoid": ", ".join(self.avoid),
            "skip_companies": ", ".join(self.skip_companies),
            **{name: getattr(self, name) for name in CONTACT_FIELDS},
        }
        for n, answer in enumerate(self.answers):
            form[f"{ANSWER_Q}{n}"] = answer.question
            form[f"{ANSWER_A}{n}"] = answer.answer
        return form

    def skips(self, company: str) -> bool:
        """Whether ``company`` is on the skip list (names compared loosely)."""
        name = company_name(company)
        return bool(name) and any(company_name(c) == name for c in self.skip_companies)


def _short(value: object, name: str) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > MAX_SHORT:
        raise ProfileError(f"{name} is too long.")
    return text


def _items(value: object, name: str) -> list[str]:
    """A list from a form: comma- or line-separated text, or a list."""
    if isinstance(value, (list, tuple)):
        parts = [str(v) for v in value]
    else:
        parts = re.split(r"[,\n;]", str(value or ""))
    seen: dict[str, str] = {}
    for part in parts:
        item = " ".join(part.split())
        if not item:
            continue
        if len(item) > MAX_SHORT:
            raise ProfileError(f"An entry in {name} is too long.")
        seen.setdefault(item.lower(), item)
    if len(seen) > MAX_ITEMS:
        raise ProfileError(f"{name} has more than {MAX_ITEMS} entries.")
    return list(seen.values())


def _years(value: object) -> float | None:
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    try:
        years = float(text)
    except ValueError as exc:
        raise ProfileError("Years of experience isn't a number.") from exc
    if not 0 <= years <= 60:
        raise ProfileError("Years of experience should be between 0 and 60.")
    return round(years, 1)


def _link(value: object, name: str) -> str:
    text = _short(value, name).replace(" ", "")
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    if not re.match(r"^https?://[^/\s]+\.[^/\s]+", text):
        raise ProfileError(f"{name} isn't a web link.")
    return text


def _email(value: object) -> str:
    text = _short(value, "Email")
    if text and not _EMAIL.match(text):
        raise ProfileError("That email doesn't look right.")
    return text


def _phone(value: object) -> str:
    text = _short(value, "Phone")
    if text and not _PHONE.match(text):
        raise ProfileError("A phone number has only digits, spaces and + ( ) - .")
    return text


def _flag(value: object) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "on", "yes")


def answer_pairs(form: dict) -> list[tuple[str, str]]:
    """The answers bank as typed: ``form["answers"]`` (a list of ``{question,
    answer}``) or the page's numbered ``answer_q_N`` / ``answer_a_N`` fields,
    in order, without rows left empty (that's how the page deletes one)."""
    raw = form.get("answers")
    if isinstance(raw, (list, tuple)):
        pairs = [
            (a.get("question"), a.get("answer"))
            if isinstance(a, dict)
            else (getattr(a, "question", ""), getattr(a, "answer", ""))
            for a in raw
        ]
    else:
        numbers = sorted(
            {
                int(key[len(prefix) :])
                for key in form
                for prefix in (ANSWER_Q, ANSWER_A)
                if key.startswith(prefix) and key[len(prefix) :].isdigit()
            }
        )
        pairs = [
            (form.get(f"{ANSWER_Q}{n}"), form.get(f"{ANSWER_A}{n}")) for n in numbers
        ]
    cleaned = [
        (
            " ".join(str(question or "").split()),
            str(answer or "").replace("\r\n", "\n").strip(),
        )
        for question, answer in pairs
    ]
    return [(q, a) for q, a in cleaned if q or a]


def _answers(form: dict) -> list[Answer]:
    answers = []
    for q, a in answer_pairs(form):
        if not q:
            raise ProfileError("A screening answer is missing its question.")
        if len(q) > MAX_SHORT * 2:
            raise ProfileError("A screening question is too long.")
        if len(a) > MAX_ANSWER:
            raise ProfileError("A screening answer is too long.")
        answers.append(Answer(q, a))
    if len(answers) > MAX_ANSWERS:
        raise ProfileError(f"Keep the answers bank under {MAX_ANSWERS} answers.")
    return answers


def clean_profile(form: dict) -> Profile:
    """A ``Profile`` from a form (or a dict of the same fields); raises
    ``ProfileError`` with a message for the reader."""
    return Profile(
        roles=_items(form.get("roles"), "Roles"),
        years=_years(form.get("years")),
        stretch_years=_years(form.get("stretch_years")),
        level=_short(form.get("level"), "Level"),
        locations=_items(form.get("locations"), "Cities"),
        remote_ok=_flag(form.get("remote_ok")),
        hybrid_ok=_flag(form.get("hybrid_ok")),
        expected_ctc=_short(form.get("expected_ctc"), "Expected CTC"),
        current_ctc=_short(form.get("current_ctc"), "Current CTC"),
        notice_period=_short(form.get("notice_period"), "Notice period"),
        work_authorization=_short(form.get("work_authorization"), "Work authorization"),
        must_have=_items(form.get("must_have"), "Must-have keywords"),
        avoid=_items(form.get("avoid"), "Avoid keywords"),
        skip_companies=_items(form.get("skip_companies"), "Companies to skip"),
        answers=_answers(form),
        full_name=_short(form.get("full_name"), "Full name"),
        email=_email(form.get("email")),
        phone=_phone(form.get("phone")),
        linkedin_url=_link(form.get("linkedin_url"), "The LinkedIn link"),
        github_url=_link(form.get("github_url"), "The GitHub or portfolio link"),
        current_city=_short(form.get("current_city"), "Current city"),
    )


def _load(data: str, updated_at: str) -> Profile:
    raw = json.loads(data or "{}")
    known = {f.name for f in fields(Profile)} - {"answers", "updated_at"}
    values = {k: v for k, v in raw.items() if k in known}
    answers = [
        Answer(str(a.get("question", "")), str(a.get("answer", "")))
        for a in raw.get("answers") or []
        if isinstance(a, dict)
    ]
    moment = datetime.fromisoformat(updated_at) if updated_at else None
    if moment is not None and moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return Profile(**values, answers=answers, updated_at=moment)


class JobProfile:
    """The one job profile. ``get()`` is an empty ``Profile`` until saved."""

    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, ProfileRow)

    def get(self) -> Profile:
        """The saved profile (an empty one if it was never saved)."""
        with session_scope(self._engine) as session:
            row = session.get(ProfileRow, ROW_ID)
        return _load(row.data, row.updated_at) if row else Profile()

    def save(self, form: dict, *, now: datetime | None = None) -> Profile:
        """Replace the profile with ``form`` (the page's fields, or a dict of
        ``Profile`` fields with lists); raises ``ProfileError`` if invalid."""
        profile = clean_profile(form)
        data = asdict(profile)
        data.pop("updated_at")
        stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        updated = stamp.isoformat(timespec="microseconds")
        values = {"data": json.dumps(data, ensure_ascii=False), "updated_at": updated}
        with session_scope(self._engine) as session:
            session.execute(
                conflict_insert(session, ProfileRow)
                .values(id=ROW_ID, **values)
                .on_conflict_do_update(index_elements=["id"], set_=values)
            )
        return _load(values["data"], updated)

    def add_answers(
        self, pairs: list[tuple[str, str]], *, now: datetime | None = None
    ) -> Profile:
        """Add screening answers to the bank (#197: ticked on an application's
        review page). A question already in the bank (compared loosely) gets
        the new answer; empty answers are ignored. Raises ``ProfileError``
        when the bank would be over its limit."""
        profile = self.get()
        bank = [(a.question, a.answer) for a in profile.answers]
        for question, answer in pairs:
            question = " ".join(str(question or "").split())
            answer = str(answer or "").replace("\r\n", "\n").strip()
            if not question or not answer:
                continue
            key = question.lower()
            for n, (q, _) in enumerate(bank):
                if q.lower() == key:
                    bank[n] = (q, answer)
                    break
            else:
                bank.append((question, answer))
        form = asdict(profile)
        form.pop("updated_at")
        form["answers"] = [{"question": q, "answer": a} for q, a in bank]
        return self.save(form, now=now)
