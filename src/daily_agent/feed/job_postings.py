"""The jobs inbox: every job found, from any source, stored once (#192).

Part of the job-hunt autopilot: **find → match → approve → apply → track**.

- **Find.** A *job source* (``JobSource``: LinkedIn alert emails, a company's
  Greenhouse / Lever / Ashby board, or the reader pasting a link) hands in
  ``NewPosting``s; ``JobPostings.add`` stores each once. ``(source,
  external_id)`` is unique, and a dedup key (normalized company + title +
  city) keeps the same job seen on two sources from showing twice.
  ``job_sources`` records when each source was last checked and how it went.
- **Match.** On the Mac, ``JobSync`` (``feed/job_sync.py``) claims new
  postings (``claim_for_scoring``) and has Claude score them against the job
  profile and the resume (``score``). A score below the reader's minimum
  skips the job (it stays visible under Skipped).
- **Approve.** The reader approves or skips each match on ``/jobs``. Nothing
  is ever submitted without an approval. A match scored at least
  ``DAILY_AGENT_JOB_AUTO_APPROVE_SCORE`` is approved automatically
  (``auto_approve``, #258), and marked so on the page.
- **Resume** (#232). An approved job's resume is settled next: sent as is,
  or tailored and finalised (``feed/resume_drafts.py``). ``mark_ready``
  records the final resume and moves the job to ``ready`` ("Ready to
  apply"); ``reopen_resume`` moves it back to change the resume.
- **Apply / track.** ``mark_applied`` creates the ``job_companies`` row
  (stage Applied) and links it, so the application is tracked on Companies.
  Submitting applications for ready jobs (#197, ``feed/job_apply.py``)
  ends in ``mark_applied``, or in ``mark_failed`` when it hands the job back
  to the reader ("Needs you").

States::

    new ──score──▶ scored ──approve──▶ approved ──mark_ready──▶ ready ──mark_applied──▶ applied
     │               │                    │      ◀─reopen_resume─  │
     └───────────────┴──skip / low score──┴───────────────────────┴──▶ skipped ──unskip──▶ scored/new

``approved`` is the Resume stage: the resume isn't final yet.
``failed`` (an application attempt stopped and handed over, #197) keeps why
in ``skip_reason``; ``mark_ready`` again tries again.
``expired`` (the post is gone) is set by ``expire``, for sources that list
every open job (a company's job board, #194), on jobs still new, scored,
approved or ready; one listed again comes back.

Every method takes and returns plain values (``NewPosting`` in, ``Posting``
out); an unknown id raises ``KeyError``, a move the state doesn't allow or a
bad posting raises ``PostingError`` (a ``ValueError``, its message fit for
the reader).
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import Text, UniqueConstraint, and_, or_, text, update
from sqlmodel import Column, Field, SQLModel, func, select

from ..db import (
    column_names,
    conflict_insert,
    create_tables,
    make_engine,
    session_scope,
)
from .job_search import APPLIED as STAGE_APPLIED
from .job_search import JobSearch

# --- states -------------------------------------------------------------------- #
NEW, SCORED, APPROVED, APPLIED = "new", "scored", "approved", "applied"
SKIPPED, FAILED, EXPIRED = "skipped", "failed", "expired"
READY = "ready"  # the resume is final; only applying is left (#232)
STATES: dict[str, str] = {
    NEW: "Waiting for a score",
    SCORED: "Match",
    APPROVED: "Approved",
    READY: "Ready to apply",
    APPLIED: "Applied",
    SKIPPED: "Skipped",
    FAILED: "Couldn't apply",
    EXPIRED: "Expired",
}
_VERBS = {
    APPROVED: "approved",
    SKIPPED: "skipped",
    SCORED: "un-skipped",
    NEW: "un-skipped",
    FAILED: "handed back to you",
    READY: "marked ready to apply",
}
# Which states each move may start from.
_APPROVE_FROM = (NEW, SCORED, SKIPPED, FAILED)
_READY_FROM = (NEW, SCORED, APPROVED, FAILED)  # finalising a resume approves too
_REOPEN_FROM = (READY, FAILED)
_SKIP_FROM = (NEW, SCORED, APPROVED, READY, FAILED)
_EXPIRE_FROM = (NEW, SCORED, APPROVED, READY)
# Scored: a job the Mac couldn't apply to on its site (#238, #240).
_FAIL_FROM = (SCORED, APPROVED, READY, FAILED)

# --- how a job is applied to ------------------------------------------------------ #
ATS, EASY_APPLY, EXTERNAL, UNKNOWN = "ats", "easy_apply", "external", "unknown"
APPLY_KINDS: dict[str, str] = {
    ATS: "Company ATS",  # Greenhouse, Lever, Ashby, Workday, ...
    EASY_APPLY: "LinkedIn Easy Apply",
    EXTERNAL: "Company site",
    UNKNOWN: "",
}
_ATS_HOSTS = (
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "myworkdayjobs.com",
    "smartrecruiters.com",
    "workable.com",
    "recruitee.com",
    "keka.com",
    "darwinbox.in",
    "freshteam.com",
    "zohorecruit.com",
)

# --- sources -------------------------------------------------------------------- #
MANUAL = "manual"
# Sites whose own Apply sends the resume on the reader's profile there:
# Instahyre (#238) and Naukri (#240). Their jobs have no resume to pick or
# tailor, so they skip Matches, Resume and Ready to apply, and the Mac applies
# to the good fits itself (sources/portal_apply.py). Not a Naukri job that
# sends applicants to the company's own site (it has an apply link): that one
# goes through the catalogue, where a tailored resume can be sent
# (``Posting.applies_on_site``).
SITE_APPLIED = frozenset({"instahyre", "naukri"})
SOURCE_NAMES: dict[str, str] = {
    MANUAL: "Added by you",
    "linkedin": "LinkedIn",
    "linkedin_search": "LinkedIn search",  # checks only; its jobs are "linkedin"
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "ashby": "Ashby",
    "naukri": "Naukri",
    "instahyre": "Instahyre",
    "wellfound": "Wellfound",
}
_SOURCE_NAME = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,59}$")

# Scoring claims (same pattern as company research): a claim older than this
# was left by a crashed run and may be taken again; a posting is tried this
# many times before it's left unscored (it still shows, and can be approved).
CLAIM_TTL = timedelta(minutes=20)
MAX_SCORE_ATTEMPTS = 3

MAX_SHORT, MAX_URL, MAX_ID = 200, 2000, 300
MAX_DESCRIPTION = 50_000
MAX_POINTS, MAX_POINT = 6, 300


class PostingError(ValueError):
    """A posting or a state move that can't be done; the message is shown."""


# --- tables -------------------------------------------------------------------- #
class PostingRow(SQLModel, table=True):
    __tablename__ = "job_postings"
    __table_args__ = (
        UniqueConstraint("source", "external_id", name="uq_job_postings_source_id"),
    )

    id: str = Field(primary_key=True)
    source: str
    external_id: str
    dedup_key: str = Field(index=True)
    url: str = Field(sa_column=Column(Text, nullable=False))
    apply_url: str = Field(default="", sa_column=Column(Text, nullable=False))
    apply_kind: str = UNKNOWN
    company: str
    title: str
    location: str = ""
    description: str = Field(default="", sa_column=Column(Text, nullable=False))
    posted_at: str | None = None
    found_at: str = Field(index=True)
    score: int | None = None
    verdict: str = ""
    reasons: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    concerns: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    state: str = Field(default=NEW, index=True)
    skip_reason: str = ""
    company_id: str = ""  # the job_companies row, once applied
    claimed_at: str | None = None
    score_attempts: int = 0
    score_error: str = ""
    updated_at: str
    # #215: the resume Claude picked for this job, and why. Added to older
    # tables by ``JobPostings._migrate``.
    resume_id: str = ""
    resume_why: str = ""
    # #258: when the job was approved automatically for its score ("" = it
    # wasn't). Added to older tables by ``JobPostings._migrate``.
    auto_approved: str = Field(
        default="", sa_column=Column(Text, nullable=False, server_default="")
    )


class SourceRow(SQLModel, table=True):
    __tablename__ = "job_sources"

    name: str = Field(primary_key=True)
    last_checked_at: str | None = None
    last_ok_at: str | None = None  # start of the last successful check
    last_found: int = 0  # new postings that check added
    last_error: str = ""


# --- values in and out ----------------------------------------------------------- #
@dataclass(frozen=True)
class NewPosting:
    """A job a source found. ``external_id`` is the source's own id for it
    (LinkedIn's job id, the board's job id); with ``source`` it identifies
    the posting, so finding it again adds nothing."""

    source: str  # "linkedin", "greenhouse", "manual", ...
    external_id: str
    url: str  # the job post
    title: str
    company: str
    location: str = ""  # "Bengaluru, Karnataka (Hybrid)", "Remote"
    description: str = ""
    apply_url: str = ""  # where to apply, when it isn't the post itself
    apply_kind: str = UNKNOWN
    posted_at: datetime | None = None


@dataclass(frozen=True)
class Posting:
    id: str
    source: str
    external_id: str
    url: str
    apply_url: str
    apply_kind: str
    company: str
    title: str
    location: str
    description: str
    posted_at: datetime | None
    found_at: datetime
    score: int | None
    verdict: str
    reasons: tuple[str, ...]
    concerns: tuple[str, ...]
    state: str
    skip_reason: str
    company_id: str
    updated_at: datetime
    score_attempts: int
    score_error: str
    resume_id: str = ""
    resume_why: str = ""
    auto_approved: datetime | None = None  # approved for its score (#258)

    @property
    def source_label(self) -> str:
        return source_label(self.source)

    @property
    def state_label(self) -> str:
        return STATES.get(self.state, self.state)

    @property
    def open_url(self) -> str:
        """Where "Open" goes: the post (the apply link if there's no post)."""
        return self.url or self.apply_url

    @property
    def scored(self) -> bool:
        return self.score is not None

    @property
    def applies_on_site(self) -> bool:
        """Applied to on the site it came from, with the resume on the
        reader's profile there (``SITE_APPLIED``): never a job with a link to
        the company's own site."""
        return self.source in SITE_APPLIED and not self.apply_url

    @property
    def unscorable(self) -> bool:
        """Scoring failed every time; it won't be tried again."""
        return (
            self.state == NEW
            and self.score is None
            and self.score_attempts >= MAX_SCORE_ATTEMPTS
        )


@dataclass(frozen=True)
class SourceState:
    """How a job source's checks went (``job_sources``)."""

    name: str
    last_checked_at: datetime | None
    last_ok_at: datetime | None
    last_found: int
    last_error: str

    def due(self, interval: timedelta, now: datetime) -> bool:
        return self.last_checked_at is None or now - self.last_checked_at >= interval


class JobSource(Protocol):
    """A place jobs are found: the plug-in point for job sources.

    ``JobSync`` calls ``find`` once ``interval`` has passed since the last
    check, with ``since`` = when the last *successful* check started (``None``
    the first time), and stores what it returns with ``JobPostings.add``. An
    exception is recorded as the source's ``last_error`` and the next check
    asks from the same ``since`` again; it never stops the other sources. A
    source that has to stop partway raises ``SourceStopped`` with what it
    found until then: that is stored, and the stop recorded as the error.
    ``name`` keys the source's checks in ``job_sources`` (lower case, e.g.
    ``"linkedin"``; add a readable label to ``SOURCE_NAMES``). It is usually
    each posting's ``source`` too, but two sources may find the same site's
    jobs under their own names (``linkedin`` and ``linkedin_search``).
    """

    name: str
    interval: timedelta

    async def find(self, *, since: datetime | None) -> list[NewPosting]: ...


class SourceStopped(Exception):
    """A source had to stop partway (the site slowed it down, showed a
    challenge, ...). ``found`` is what it read until then: it is stored, and
    the message is recorded as the check's ``last_error``."""

    def __init__(self, message: str, found: Iterable[NewPosting] = ()) -> None:
        super().__init__(message)
        self.found = list(found)


# --- normalizing ---------------------------------------------------------------- #
_WORD = re.compile(r"[a-z0-9]+")
_LEGAL = {
    "pvt",
    "private",
    "ltd",
    "limited",
    "inc",
    "llc",
    "llp",
    "corp",
    "corporation",
    "co",
    "company",
    "gmbh",
    "plc",
}
_TITLE_WORDS = {
    "sr": "senior",
    "jr": "junior",
    "engg": "engineer",
    "i": "1",
    "ii": "2",
    "iii": "3",
    "iv": "4",
}
_CITY_ALIASES = {
    "bangalore": "bengaluru",
    "bangalore urban": "bengaluru",
    "bengaluru urban": "bengaluru",
    "gurgaon": "gurugram",
    "bombay": "mumbai",
    "navi mumbai": "mumbai",
    "new delhi": "delhi",
    "calcutta": "kolkata",
    "madras": "chennai",
    "poona": "pune",
    "trivandrum": "thiruvananthapuram",
    "mysore": "mysuru",
}
_WORK_MODE = re.compile(r"\b(hybrid|on-?site|in[- ]office|work from office|wfo)\b")


def company_name(name: str) -> str:
    """A company name for comparing: lower case, no punctuation, no legal
    suffix ("Razorpay Software Pvt. Ltd." -> "razorpay software")."""
    words = _WORD.findall(str(name or "").lower())
    while len(words) > 1 and words[-1] in _LEGAL:
        words.pop()
    return " ".join(words)


def title_key(title: str) -> str:
    """A job title for comparing ("Sr. Software Engineer II" ->
    "senior software engineer 2")."""
    return " ".join(_TITLE_WORDS.get(w, w) for w in _WORD.findall(title.lower()))


def city_of(location: str) -> str:
    """The first place in a location, for comparing ("Bangalore, Karnataka,
    India (Hybrid)" -> "bengaluru"; "Remote - India" -> "remote")."""
    text = _WORK_MODE.sub(" ", str(location or "").lower())
    for part in re.split(r"[,(|·/;–]| - ", text):
        words = _WORD.findall(part)
        if words:
            city = " ".join(words)
            return _CITY_ALIASES.get(city, city)
    return ""


def dedup_key(company: str, title: str, location: str) -> str:
    """The same job on two sources has the same key: normalized company,
    title and city."""
    return f"{company_name(company)}|{title_key(title)}|{city_of(location)}"


def source_label(source: str) -> str:
    """A source's readable name ("linkedin" -> "LinkedIn")."""
    return SOURCE_NAMES.get(source, source.replace("_", " ").title())


def apply_kind_for(url: str) -> str:
    """A guess at how a job is applied to, from its link: a known ATS host is
    ``ats``; anything else ``unknown`` (sources that know better say so)."""
    host = (urlsplit(url).hostname or "").lower()
    if any(host == h or host.endswith("." + h) for h in _ATS_HOSTS):
        return ATS
    return UNKNOWN


def manual_posting(form: dict) -> NewPosting:
    """A job the reader pasted on ``/jobs`` (link, title, company, and
    optionally location and description): source ``manual``, keyed by its
    link."""
    url = _url(form.get("url") or form.get("link"), "The link", required=True)
    return NewPosting(
        source=MANUAL,
        external_id=hashlib.sha1(_url_key(url).encode()).hexdigest()[:16],
        url=url,
        title=str(form.get("title") or ""),
        company=str(form.get("company") or ""),
        location=str(form.get("location") or ""),
        description=str(form.get("description") or ""),
        apply_kind=apply_kind_for(url),
    )


# --- helpers ----------------------------------------------------------------------- #
def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _aware(value: str | None) -> datetime | None:
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(timezone.utc)


def _new_id() -> str:
    return "j" + secrets.token_hex(5)


def _short(value: object, name: str, *, required: bool = False) -> str:
    text = " ".join(str(value or "").split())
    if required and not text:
        raise PostingError(f"{name} is required.")
    if len(text) > MAX_SHORT:
        raise PostingError(f"{name} is too long.")
    return text


def _url(value: object, name: str, *, required: bool = False) -> str:
    text = str(value or "").strip()
    if not text:
        if required:
            raise PostingError(f"{name} is required.")
        return ""
    if "://" not in text:
        text = "https://" + text
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname or " " in text:
        raise PostingError(f"{name} isn't a web link.")
    if len(text) > MAX_URL:
        raise PostingError(f"{name} is too long.")
    return text


def _url_key(url: str) -> str:
    """A link without its fragment and trailing slash (for manual ids)."""
    parts = urlsplit(url)
    return urlunsplit(
        (parts.scheme, parts.netloc.lower(), parts.path.rstrip("/"), parts.query, "")
    )


def _points(values) -> list[str]:
    points = []
    for value in values or []:
        text = " ".join(str(value or "").split())
        if text:
            points.append(text[:MAX_POINT])
    return points[:MAX_POINTS]


def _clean(new: NewPosting) -> dict:
    source = str(new.source or "").strip().lower()
    if not _SOURCE_NAME.match(source):
        raise PostingError(f"Bad source name {new.source!r}.")
    external_id = str(new.external_id or "").strip()
    if not external_id or len(external_id) > MAX_ID:
        raise PostingError("The posting has no usable id.")
    if new.apply_kind not in APPLY_KINDS:
        raise PostingError(f"Unknown apply kind {new.apply_kind!r}.")
    description = str(new.description or "").replace("\r\n", "\n").strip()
    posted = new.posted_at
    if posted is not None and posted.tzinfo is None:
        posted = posted.replace(tzinfo=timezone.utc)
    return dict(
        source=source,
        external_id=external_id,
        url=_url(new.url, "The link", required=True),
        apply_url=_url(new.apply_url, "The apply link"),
        apply_kind=new.apply_kind,
        company=_short(new.company, "The company", required=True),
        title=_short(new.title, "The job title", required=True),
        location=_short(new.location, "The location"),
        description=description[:MAX_DESCRIPTION],
        posted_at=_iso(posted) if posted else None,
    )


def _posting(row: PostingRow) -> Posting:
    return Posting(
        id=row.id,
        source=row.source,
        external_id=row.external_id,
        url=row.url,
        apply_url=row.apply_url,
        apply_kind=row.apply_kind,
        company=row.company,
        title=row.title,
        location=row.location,
        description=row.description,
        posted_at=_aware(row.posted_at),
        found_at=_aware(row.found_at),
        score=row.score,
        verdict=row.verdict,
        reasons=tuple(json.loads(row.reasons or "[]")),
        concerns=tuple(json.loads(row.concerns or "[]")),
        state=row.state,
        skip_reason=row.skip_reason,
        company_id=row.company_id,
        updated_at=_aware(row.updated_at),
        score_attempts=row.score_attempts,
        score_error=row.score_error,
        resume_id=row.resume_id or "",
        resume_why=row.resume_why or "",
        auto_approved=_aware(row.auto_approved or None),
    )


def _source_state(row: SourceRow) -> SourceState:
    return SourceState(
        row.name,
        _aware(row.last_checked_at),
        _aware(row.last_ok_at),
        row.last_found,
        row.last_error,
    )


def _company_link(url: str) -> tuple[str, str]:
    """A link that fits a company row (200 characters), and a note with the
    whole link when it had to be dropped."""
    if len(url) <= MAX_SHORT:
        return url, ""
    parts = urlsplit(url)
    bare = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    if len(bare) <= MAX_SHORT:
        return bare, ""
    return "", f"Job post: {url}"


# --- the store ---------------------------------------------------------------------- #
class JobPostings:
    """The ``job_postings`` and ``job_sources`` tables."""

    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, PostingRow, SourceRow)
        self._migrate()

    def _migrate(self) -> None:
        """Add the resume pick (#215) and the auto-approval stamp (#258) to a
        ``job_postings`` table made before them; the defaults keep older
        code's inserts working."""
        with session_scope(self._engine) as session:
            cols = column_names(session, "job_postings")
            for col in ("resume_id", "resume_why", "auto_approved"):
                if col not in cols:
                    session.execute(
                        text(
                            f"ALTER TABLE job_postings ADD COLUMN {col} TEXT DEFAULT ''"
                        )
                    )

    # --- finding ------------------------------------------------------------------- #
    def add(self, new: NewPosting, *, now: datetime | None = None) -> Posting | None:
        """Store a job a source found, as ``new``. Returns the stored posting,
        or ``None`` if it's already here: the same ``(source, external_id)``,
        or the same job (company, title and city) from any source. Raises
        ``PostingError`` if ``new`` is unusable (no title, a bad link, ...)."""
        values = _clean(new)
        key = dedup_key(values["company"], values["title"], values["location"])
        stamp = _iso(_now(now))
        with session_scope(self._engine) as session:
            if self._duplicate(session, values["source"], values["external_id"], key):
                return None
            got = session.execute(
                conflict_insert(session, PostingRow)
                .values(
                    id=_new_id(),
                    dedup_key=key,
                    found_at=stamp,
                    updated_at=stamp,
                    state=NEW,
                    reasons="[]",
                    concerns="[]",
                    verdict="",
                    skip_reason="",
                    company_id="",
                    score_attempts=0,
                    score_error="",
                    **values,
                )
                .on_conflict_do_nothing(index_elements=["source", "external_id"])
                .returning(PostingRow.id)
            ).first()
        return self.get(got[0]) if got else None

    def duplicate_of(self, new: NewPosting) -> Posting | None:
        """The stored posting ``new`` would duplicate (``None`` if it's new)."""
        values = _clean(new)
        key = dedup_key(values["company"], values["title"], values["location"])
        with session_scope(self._engine) as session:
            found = self._duplicate(
                session, values["source"], values["external_id"], key
            )
            row = session.get(PostingRow, found) if found else None
            return _posting(row) if row else None

    @staticmethod
    def _duplicate(session, source: str, external_id: str, key: str) -> str | None:
        return session.exec(
            select(PostingRow.id)
            .where(
                or_(
                    and_(
                        PostingRow.source == source,
                        PostingRow.external_id == external_id,
                    ),
                    PostingRow.dedup_key == key,
                )
            )
            .order_by(PostingRow.found_at, PostingRow.id)
            .limit(1)
        ).first()

    # --- reading ------------------------------------------------------------------- #
    def get(self, posting_id: str) -> Posting | None:
        """One posting by id (``None`` if there's no such posting)."""
        with session_scope(self._engine) as session:
            row = session.get(PostingRow, posting_id)
            return _posting(row) if row else None

    def by_state(
        self, *states: str, best_first: bool = False, limit: int | None = None
    ) -> list[Posting]:
        """Postings in any of ``states``. Most recently changed first, or with
        ``best_first`` the highest score first (unscored last), then the
        newest found."""
        query = select(PostingRow).where(PostingRow.state.in_(states))
        if best_first:
            query = query.order_by(
                PostingRow.score.is_(None),
                PostingRow.score.desc(),
                PostingRow.found_at.desc(),
                PostingRow.id,
            )
        else:
            query = query.order_by(PostingRow.updated_at.desc(), PostingRow.id)
        if limit is not None:
            query = query.limit(limit)
        with session_scope(self._engine) as session:
            return [_posting(row) for row in session.exec(query).all()]

    def counts(self) -> dict[str, int]:
        """How many postings are in each state (states with none left out)."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(PostingRow.state, func.count()).group_by(PostingRow.state)
            ).all()
        return {state: n for state, n in rows}

    def counts_by_source(self) -> dict[str, int]:
        """How many postings each source has found, in any state (#195)."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(PostingRow.source, func.count()).group_by(PostingRow.source)
            ).all()
        return {source: n for source, n in rows}

    # --- scoring (the Mac) ------------------------------------------------------------ #
    def _claimable(self, now: datetime):
        stale = _iso(now - CLAIM_TTL)
        return and_(
            PostingRow.state == NEW,
            PostingRow.score_attempts < MAX_SCORE_ATTEMPTS,
            or_(PostingRow.claimed_at.is_(None), PostingRow.claimed_at < stale),
        )

    def claim_for_scoring(self, *, now: datetime, limit: int = 3) -> list[Posting]:
        """Take up to ``limit`` new postings to score, oldest found first.

        Each is claimed with a conditional update, so two runners never score
        the same posting; a claim older than ``CLAIM_TTL`` (a crashed run) may
        be taken again. A posting is claimed at most ``MAX_SCORE_ATTEMPTS``
        times. Call ``score`` or ``score_failed`` for each one returned."""
        with session_scope(self._engine) as session:
            ids = session.exec(
                select(PostingRow.id)
                .where(self._claimable(now))
                .order_by(PostingRow.found_at, PostingRow.id)
                .limit(limit)
            ).all()
        won = []
        for posting_id in ids:
            with session_scope(self._engine) as session:
                got = session.execute(
                    update(PostingRow)
                    .where(PostingRow.id == posting_id)
                    .where(self._claimable(now))
                    .values(
                        claimed_at=_iso(now),
                        score_attempts=PostingRow.score_attempts + 1,
                    )
                    .returning(PostingRow.id)
                ).first()
            if got is not None:
                posting = self.get(posting_id)
                if posting is not None:
                    won.append(posting)
        return won

    def waiting_for_score(self, *, now: datetime) -> int:
        """How many postings ``claim_for_scoring`` could take now."""
        with session_scope(self._engine) as session:
            return (
                session.scalar(
                    select(func.count())
                    .select_from(PostingRow)
                    .where(self._claimable(now))
                )
                or 0
            )

    def score(
        self,
        posting_id: str,
        score: int,
        reasons: list[str],
        concerns: list[str],
        *,
        min_score: int,
        verdict: str = "",
        resume_id: str = "",
        resume_why: str = "",
        now: datetime | None = None,
    ) -> Posting:
        """Record Claude's fit score (0-100), its one-line ``verdict``, its
        reasons and concerns, and the resume it picked (#215). A new (or already scored) posting becomes
        ``scored``, or ``skipped`` when the score is below ``min_score``; a
        posting the reader already moved keeps its state."""
        value = max(0, min(100, int(score)))
        stamp = _iso(_now(now))
        with session_scope(self._engine) as session:
            got = session.execute(
                update(PostingRow)
                .where(PostingRow.id == posting_id)
                .values(
                    score=value,
                    verdict=" ".join(str(verdict or "").split())[:MAX_POINT],
                    reasons=json.dumps(_points(reasons), ensure_ascii=False),
                    concerns=json.dumps(_points(concerns), ensure_ascii=False),
                    resume_id=str(resume_id or "")[:MAX_ID],
                    resume_why=" ".join(str(resume_why or "").split())[:MAX_POINT],
                    claimed_at=None,
                    score_error="",
                    updated_at=stamp,
                )
                .returning(PostingRow.id)
            ).first()
            if got is None:
                raise KeyError(posting_id)
            low = value < min_score
            session.execute(
                update(PostingRow)
                .where(PostingRow.id == posting_id)
                .where(PostingRow.state.in_((NEW, SCORED)))
                .values(
                    state=SKIPPED if low else SCORED,
                    skip_reason=(
                        f"Scored {value}, below your minimum of {min_score}"
                        if low
                        else ""
                    ),
                )
            )
        return self.get(posting_id)

    def set_resume(
        self,
        posting_id: str,
        resume_id: str,
        why: str = "",
        *,
        now: datetime | None = None,
    ) -> None:
        """Send ``resume_id`` for this job (a resume tailored to it, #220)."""
        with session_scope(self._engine) as session:
            got = session.execute(
                update(PostingRow)
                .where(PostingRow.id == posting_id)
                .values(
                    resume_id=str(resume_id)[:MAX_ID],
                    resume_why=" ".join(str(why or "").split())[:MAX_POINT],
                    updated_at=_iso(_now(now)),
                )
                .returning(PostingRow.id)
            ).first()
        if got is None:
            raise KeyError(posting_id)

    def score_failed(
        self, posting_id: str, error: str, *, now: datetime | None = None
    ) -> None:
        """Scoring didn't work this time. The claim stays, so it's tried again
        once ``CLAIM_TTL`` has passed (up to ``MAX_SCORE_ATTEMPTS`` tries)."""
        with session_scope(self._engine) as session:
            session.execute(
                update(PostingRow)
                .where(PostingRow.id == posting_id)
                .values(score_error=str(error)[:300], updated_at=_iso(_now(now)))
            )

    def release_score_claim(self, posting_id: str) -> None:
        """Put a claimed posting back without counting the attempt: the
        Claude plan's limit was hit (#259), which says nothing about the job."""
        with session_scope(self._engine) as session:
            session.execute(
                update(PostingRow)
                .where(PostingRow.id == posting_id)
                .where(PostingRow.score_attempts > 0)
                .values(claimed_at=None, score_attempts=PostingRow.score_attempts - 1)
            )

    # --- the reader's moves ---------------------------------------------------------- #
    def _move(
        self,
        posting_id: str,
        to: str,
        allowed: tuple[str, ...],
        now: datetime | None,
        **values,
    ) -> Posting:
        with session_scope(self._engine) as session:
            got = session.execute(
                update(PostingRow)
                .where(PostingRow.id == posting_id)
                .where(PostingRow.state.in_(allowed))
                .values(state=to, claimed_at=None, updated_at=_iso(_now(now)), **values)
                .returning(PostingRow.id)
            ).first()
        posting = self.get(posting_id)
        if posting is None:
            raise KeyError(posting_id)
        if got is None:
            raise PostingError(
                f"This job is {posting.state_label.lower()} now, so it can't be "
                f"{_VERBS[to]}."
            )
        return posting

    def approve(self, posting_id: str, *, now: datetime | None = None) -> Posting:
        """The reader wants this job: ``approved`` (from new, scored, skipped
        or failed). Nothing is submitted until a later step applies."""
        return self._move(posting_id, APPROVED, _APPROVE_FROM, now, skip_reason="")

    def auto_approve(
        self,
        *,
        min_score: int,
        skips: Callable[[str], bool] | None = None,
        now: datetime | None = None,
    ) -> list[Posting]:
        """Approve each match scored at least ``min_score`` as if the reader
        had (#258): ``approved``, stamped ``auto_approved``. Never a job
        applied to on its own site (``applies_on_site``: it has its own
        lane), a company ``skips`` names, or one approved automatically
        before (the reader skipped it and un-skipped it: theirs now).
        ``min_score`` 0 is off. Returns the jobs approved."""
        if min_score <= 0:
            return []
        stamp = _iso(_now(now))
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(PostingRow)
                .where(PostingRow.state == SCORED)
                .where(PostingRow.score >= min_score)
                .where(
                    or_(
                        PostingRow.auto_approved.is_(None),
                        PostingRow.auto_approved == "",
                    )
                )
                .order_by(PostingRow.score.desc(), PostingRow.found_at, PostingRow.id)
            ).all()
            candidates = [_posting(row) for row in rows]
        approved = []
        for posting in candidates:
            if posting.applies_on_site or (skips and skips(posting.company)):
                continue
            with session_scope(self._engine) as session:
                got = session.execute(
                    update(PostingRow)
                    .where(PostingRow.id == posting.id)
                    .where(PostingRow.state == SCORED)  # the reader didn't move it
                    .values(
                        state=APPROVED,
                        skip_reason="",
                        claimed_at=None,
                        auto_approved=stamp,
                        updated_at=stamp,
                    )
                    .returning(PostingRow.id)
                ).first()
            if got is not None:
                approved.append(self.get(posting.id))
        return approved

    def mark_ready(
        self,
        posting_id: str,
        resume_id: str = "",
        why: str = "",
        *,
        now: datetime | None = None,
    ) -> Posting:
        """The job's resume is final: ``ready`` ("Ready to apply"), sending
        ``resume_id`` (the current pick when empty). From new, scored,
        approved or failed: finalising a resume for a match approves it."""
        values = {"skip_reason": ""}
        if resume_id:
            values["resume_id"] = str(resume_id)[:MAX_ID]
            values["resume_why"] = " ".join(str(why or "").split())[:MAX_POINT]
        return self._move(posting_id, READY, _READY_FROM, now, **values)

    def reopen_resume(self, posting_id: str, *, now: datetime | None = None) -> Posting:
        """Change the resume: back from ready (or failed) to ``approved``."""
        return self._move(posting_id, APPROVED, _REOPEN_FROM, now, skip_reason="")

    def skip(
        self, posting_id: str, reason: str = "", *, now: datetime | None = None
    ) -> Posting:
        """Not for the reader: ``skipped`` (from new, scored, approved, ready
        or failed), with an optional reason."""
        return self._move(
            posting_id,
            SKIPPED,
            _SKIP_FROM,
            now,
            skip_reason=_short(reason, "The reason") or "Skipped by you",
        )

    def unskip(self, posting_id: str, *, now: datetime | None = None) -> Posting:
        """Undo a skip (the reader's or a low score's): back to ``scored``, or
        to ``new`` if it was never scored."""
        posting = self.get(posting_id)
        if posting is None:
            raise KeyError(posting_id)
        back = SCORED if posting.scored else NEW
        return self._move(posting_id, back, (SKIPPED,), now, skip_reason="")

    def set_apply_link(
        self,
        posting_id: str,
        apply_url: str,
        *,
        now: datetime | None = None,
    ) -> Posting:
        """Where the job is applied to, found out later (#240: a Naukri job
        that sends applicants to the company's site), and its apply kind
        from the link. The state is kept."""
        url = _url(apply_url, "The apply link", required=True)
        kind = apply_kind_for(url)
        with session_scope(self._engine) as session:
            row = session.get(PostingRow, posting_id)
            if row is None:
                raise KeyError(posting_id)
            row.apply_url = url
            row.apply_kind = EXTERNAL if kind == UNKNOWN else kind
            row.updated_at = _iso(_now(now))
            session.add(row)
        return self.get(posting_id)

    def mark_failed(
        self, posting_id: str, reason: str, *, now: datetime | None = None
    ) -> Posting:
        """An application attempt stopped and handed the job back (#197):
        ``failed`` (from ready), with ``reason`` kept as the why.
        ``mark_ready`` again tries again."""
        why = " ".join(str(reason or "").split())[:MAX_SHORT] or "Needs you"
        return self._move(posting_id, FAILED, _FAIL_FROM, now, skip_reason=why)

    def mark_applied(
        self,
        posting_id: str,
        jobs: JobSearch,
        *,
        today: date,
        now: datetime | None = None,
    ) -> Posting:
        """The reader applied: ``applied``, and a Companies row (stage Applied,
        role = the title, source, link, applied today) is created and linked
        as ``company_id``. Applying twice changes nothing."""
        posting = self.get(posting_id)
        if posting is None:
            raise KeyError(posting_id)
        if posting.state == APPLIED:
            return posting
        link, note = _company_link(posting.url)
        company = jobs.save_company(
            {
                "name": posting.company,
                "role": posting.title,
                "stage": STAGE_APPLIED,
                "source": posting.source_label,
                "link": link,
                "notes": note,
                "applied_on": today.isoformat(),
            },
            now=now,
        )
        with session_scope(self._engine) as session:
            got = session.execute(
                update(PostingRow)
                .where(PostingRow.id == posting_id)
                .where(PostingRow.state != APPLIED)
                .values(
                    state=APPLIED,
                    company_id=company.id,
                    skip_reason="",
                    claimed_at=None,
                    updated_at=_iso(_now(now)),
                )
                .returning(PostingRow.id)
            ).first()
        if got is None:  # applied meanwhile (another tab): keep one company
            jobs.delete_company(company.id)
        return self.get(posting_id)

    def link_applied(
        self, posting_id: str, company_id: str, *, now: datetime | None = None
    ) -> str | None:
        """An application found elsewhere (an email confirming it, #196):
        ``applied`` and linked to the existing ``company_id``. Returns the
        state it was in, or ``None`` if it was already applied."""
        posting = self.get(posting_id)
        if posting is None or posting.state == APPLIED:
            return None
        with session_scope(self._engine) as session:
            got = session.execute(
                update(PostingRow)
                .where(PostingRow.id == posting_id)
                .where(PostingRow.state == posting.state)
                .values(
                    state=APPLIED,
                    company_id=company_id,
                    claimed_at=None,
                    updated_at=_iso(_now(now)),
                )
                .returning(PostingRow.id)
            ).first()
        return posting.state if got else None

    def unlink_applied(
        self,
        posting_id: str,
        company_id: str,
        state: str,
        *,
        now: datetime | None = None,
    ) -> None:
        """Undo ``link_applied``: back to ``state``, while it's still applied
        to ``company_id``."""
        if state not in STATES:
            raise PostingError("Unknown state.")
        with session_scope(self._engine) as session:
            session.execute(
                update(PostingRow)
                .where(PostingRow.id == posting_id)
                .where(PostingRow.state == APPLIED)
                .where(PostingRow.company_id == company_id)
                .values(state=state, company_id="", updated_at=_iso(_now(now)))
            )

    # --- sources ------------------------------------------------------------------- #
    def source_state(self, name: str) -> SourceState | None:
        """How the source's checks went (``None`` if it was never checked)."""
        with session_scope(self._engine) as session:
            row = session.get(SourceRow, name)
            return _source_state(row) if row else None

    def source_states(self) -> list[SourceState]:
        with session_scope(self._engine) as session:
            rows = session.exec(select(SourceRow).order_by(SourceRow.name)).all()
        return [_source_state(row) for row in rows]

    def record_check(
        self, name: str, *, now: datetime, found: int = 0, error: str = ""
    ) -> None:
        """A check of source ``name`` that started at ``now``: it added
        ``found`` postings, or failed with ``error`` (then its ``since`` stays
        where it was)."""
        values: dict = {"last_checked_at": _iso(now), "last_found": found}
        if error:
            values["last_error"] = str(error)[:300]
        else:
            values.update(last_ok_at=_iso(now), last_error="")
        with session_scope(self._engine) as session:
            session.execute(
                conflict_insert(session, SourceRow)
                .values(name=name, **{"last_error": "", **values})
                .on_conflict_do_update(index_elements=["name"], set_=values)
            )

    def expire(
        self,
        source: str,
        still_open: Iterable[str],
        *,
        prefix: str = "",
        reason: str = "",
        now: datetime | None = None,
    ) -> int:
        """For a source that lists *every* open job (a company's job board):
        which of its jobs are still listed. ``source``'s postings whose
        ``external_id`` starts with ``prefix`` (one board's: ``"<token>:"``)
        and isn't in ``still_open`` become ``expired``, with ``reason`` shown
        as the why; only those still new, scored, approved or ready (applied, skipped
        and failed jobs keep their state). An expired one that's listed again
        comes back: scored if it has a score, else new. Returns how many
        expired."""
        listed = set(still_open)
        why = " ".join(str(reason or "").split())[:MAX_SHORT] or "No longer listed"
        stamp = _iso(_now(now))
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(
                    PostingRow.id,
                    PostingRow.external_id,
                    PostingRow.state,
                    PostingRow.score,
                )
                .where(PostingRow.source == source)
                .where(PostingRow.state.in_((*_EXPIRE_FROM, EXPIRED)))
                .where(PostingRow.external_id.startswith(prefix, autoescape=True))
            ).all()
            # LIKE ignores case on SQLite: the prefix is checked again here.
            ours = [row for row in rows if row[1].startswith(prefix)]
            gone = [
                pid
                for pid, eid, state, _ in ours
                if eid not in listed and state != EXPIRED
            ]
            back = {
                pid: SCORED if score is not None else NEW
                for pid, eid, state, score in ours
                if eid in listed and state == EXPIRED
            }
            expired = 0
            if gone:
                expired = len(
                    session.execute(
                        update(PostingRow)
                        .where(PostingRow.id.in_(gone))
                        .where(PostingRow.state.in_(_EXPIRE_FROM))
                        .values(
                            state=EXPIRED,
                            skip_reason=why,
                            claimed_at=None,
                            updated_at=stamp,
                        )
                        .returning(PostingRow.id)
                    ).all()
                )
            for state in (SCORED, NEW):
                ids = [pid for pid, to in back.items() if to == state]
                if ids:
                    session.execute(
                        update(PostingRow)
                        .where(PostingRow.id.in_(ids))
                        .where(PostingRow.state == EXPIRED)
                        .values(state=state, skip_reason="", updated_at=stamp)
                    )
        return expired
