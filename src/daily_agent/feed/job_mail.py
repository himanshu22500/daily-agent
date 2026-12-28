"""Applications update themselves from email (#196).

On the Mac, in the applying loop (``JobLoops.applying``), and only where
Gmail is connected:

1. **Scan.** Every ``INTERVAL``, ``Gmail.search`` for mail since the last
   scan (the first looks back ``FIRST_LOOKBACK``): from hiring systems
   (``HIRING_DOMAINS``), LinkedIn's "your application" mail, and mail whose
   sender or subject names a company in the live pipeline and that talks
   about hiring. The reader's own mail and Promotions are left out, and so
   are LinkedIn's job alerts (#195's). Each new email goes into ``job_mail``
   with its text, waiting to be read; Gmail's id is the key, so an email is
   handled once. Bulk mail (job recommendations, newsletters, receipts) is
   recorded as skipped without asking Claude.
2. **Read.** Up to ``PER_RUN`` waiting emails a pass, oldest first, go to
   Claude (``agents/application_mail.py``) with the pipeline's companies.
   A failed read is tried ``MAX_ATTEMPTS`` times.
3. **Act** (``plan_for``, then ``JobMailSync.apply``). Only a sure verdict
   (high confidence, and not ``other``) changes anything; every change is
   logged in ``job_events`` with ``by="gmail"`` and ``ref`` = the email in
   Gmail:
   - confirmation: a company not in the pipeline is added at Applied (with
     the hiring system as its source, or the matching job from the jobs
     inbox, which is then marked applied); Wishlist moves to Applied.
   - rejection → Rejected (only once applied: on the Wishlist it is noted,
     since the company is one the reader means to go after); offer → Offer.
   - interview_invite → Screening (a recruiter screen) or Interviewing,
     the round with its time, and the next step.
   - assessment: an ``online`` round and the next step "Finish the
     <platform> test" by its deadline.
   - recruiter_reply: a note, and the next step "Reply to <name>".
   A company never moves backwards (Interviewing doesn't go back to Applied
   on a late confirmation) or out of Rejected / Withdrawn. An email whose
   change was undone, or any later email in its thread, only gets noted.
4. **Show and undo.** The company timeline shows each change "from email"
   with a link to it; Today lists the last ``RECENT`` of changes, each with
   an Undo (``undo``): a stage move is taken back with ``undo_event``, an
   added round deleted, the next step put back, notes marked undone, and a
   company the email added removed (while nothing else has happened to it).
   Interview invites and offers also ping Telegram.

5. **Tidy up** (``tidy``, #304). A sure confirmation or rejection that is on
   the board goes to Gmail's Trash. Every other kind stays, and so does one
   that is starred, was undone, or isn't on the board (``_on_board``). An
   email undone after it was moved comes back to the inbox.

``daily-agent jobs mail --dry-run`` shows what it would do with the real
inbox without changing anything.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone, tzinfo
from email.utils import parseaddr
from pathlib import Path

from sqlalchemy import Text, text, update
from sqlmodel import Column, Field, SQLModel, func, select

from ..agents.application_mail import (
    ASSESSMENT,
    CONFIRMATION,
    HIGH,
    INTERVIEW_INVITE,
    KINDS,
    OFFER,
    OTHER,
    RECRUITER_REPLY,
    REJECTION,
    TEXT_CHARS,
    MailRequest,
    MailVerdict,
)
from ..db import (
    column_names,
    conflict_insert,
    create_tables,
    make_engine,
    session_scope,
)
from ..sources.gmail import MailItem, without_quote
from ..sources.linkedin_alerts import is_job_mail, parse_html, text_of
from .job_postings import (
    APPROVED,
    READY,
    FAILED as POSTING_FAILED,
    NEW,
    SCORED,
    SKIPPED as POSTING_SKIPPED,
    JobPostings,
    Posting,
    PostingError,
    company_name,
    title_key,
)
from .job_search import (
    ACTIVE,
    APPLIED,
    CLOSED,
    GMAIL,
    INTERVIEWING,
    NOTE,
    OFFER as OFFER_STAGE,
    REJECTED,
    ROUND,
    ROUND_KINDS,
    SCREENING,
    STAGES,
    WISHLIST,
    Company,
    JobError,
    JobSearch,
    Round,
)
from .preferences import Preferences
from .story_queue import SyncReport, aware, first_line, iso, now_utc

_LOG = logging.getLogger(__name__)

SCAN_KEY = "job_mail_scanned_at"  # in feed_preferences: the last good scan
INTERVAL = timedelta(minutes=10)
FIRST_LOOKBACK = timedelta(days=30)
# Mail can show up in a search a little after it arrived; handled mail is
# skipped, so looking back a bit further costs nothing.
OVERLAP = timedelta(hours=1)
PER_QUERY = 100
PER_RUN = 5
MAX_ATTEMPTS = 3
RETRY = timedelta(minutes=10)  # times the attempts so far
CLAIM_TTL = timedelta(minutes=20)
RECENT = timedelta(hours=48)  # what Today lists
# Older mail (the first scan's month) still updates the pipeline, but isn't
# pinged, and doesn't set a "reply" or "book a slot" next step.
FRESH = timedelta(days=3)
COMPANIES_PER_QUERY = 10
MAX_LINKS = 15

# Hiring systems, job boards, test platforms and schedulers.
HIRING_DOMAINS = (
    "greenhouse.io",
    "greenhouse-mail.io",
    "lever.co",
    "hire.lever.co",
    "ashbyhq.com",
    "myworkday.com",
    "myworkdayjobs.com",
    "smartrecruiters.com",
    "workable.com",
    "naukri.com",
    "instahyre.com",
    "wellfound.com",
    "hackerrank.com",
    "hackerearth.com",
    "codesignal.com",
    "calendly.com",
)
# LinkedIn's mail about applications (its job alerts are #195's).
LINKEDIN_APPLICATIONS = (
    'from:linkedin.com subject:("your application" OR "you applied" OR '
    '"application was sent" OR "application was viewed" OR "application submitted")'
)
# A pipeline company's mail must also talk about hiring (not its receipts).
HIRING_WORDS = (
    "(interview OR application OR applied OR candidate OR candidature OR "
    'recruiter OR recruiting OR hiring OR "talent acquisition" OR assessment OR '
    '"job offer" OR "offer letter" OR position OR resume OR careers)'
)
LEAVE_OUT = "-from:me -in:chats -category:promotions"

# The hiring system an email came from, by its sender's domain.
_SENDER_NAMES = (
    ("greenhouse", "Greenhouse"),
    ("lever.co", "Lever"),
    ("ashbyhq", "Ashby"),
    ("myworkday", "Workday"),
    ("smartrecruiters", "SmartRecruiters"),
    ("workable", "Workable"),
    ("naukri", "Naukri"),
    ("instahyre", "Instahyre"),
    ("wellfound", "Wellfound"),
    ("linkedin", "LinkedIn"),
    ("hackerrank", "HackerRank"),
    ("hackerearth", "HackerEarth"),
    ("codesignal", "CodeSignal"),
    ("calendly", "Calendly"),
)
_TEST_PLATFORMS = {"HackerRank", "HackerEarth", "CodeSignal"}
# Bulk mail, skipped without asking Claude.
_BULK = re.compile(
    r"\b(jobs? (for|matching|similar|based on)|recommended jobs?|job alerts?|"
    r"new jobs|jobs you may|top jobs|newsletter|digest|webinar|your order|"
    r"order (confirmed|delivered|placed)|receipt|invoice|refund|otp|"
    r"verification code|password)\b",
    re.IGNORECASE,
)
# Plain text that is really HTML (an email without a text part).
_MARKUP = re.compile(r"<[a-z!/]|[{};]\s*$|&nbsp;", re.IGNORECASE | re.MULTILINE)
_URL = re.compile(r"https?://[^\s<>\"')\]]+")
_BORING_LINK = re.compile(
    r"unsubscribe|privacy|preferences|terms|help center|manage|settings",
    re.IGNORECASE,
)

# job_mail states, and what a read email came to.
PENDING, WORKING, DONE, FAILED, SKIPPED = (
    "pending",
    "working",
    "done",
    "failed",
    "skipped",
)
ACTED, NOTED, UNDONE = "acted", "noted", "undone"
# Why an email changed nothing though the board already has it.
NOTHING_NEW, ALREADY_DONE = "nothing new", "already done"
# What tidying up did with an email (#304); "" is not looked at yet.
TRASHED, KEPT, RESTORED = "trashed", "kept", "restored"
TIDY_KINDS = (CONFIRMATION, REJECTION)  # what may go to Trash
TIDY_LOOKBACK = timedelta(days=30)
TIDY_PER_RUN = 50


def gmail_link(message_id: str) -> str:
    """The email in Gmail (the account signed in first)."""
    return f"https://mail.google.com/mail/u/0/#all/{message_id}"


def sender_name(sender: str) -> str:
    """The hiring system an email came from ("Greenhouse"), or ""."""
    address = (parseaddr(sender)[1] or sender).lower()
    domain = address.rsplit("@", 1)[-1]
    return next((name for key, name in _SENDER_NAMES if key in domain), "")


def is_alert(mail: MailItem) -> bool:
    """LinkedIn mail that isn't about an application (job alerts, #195)."""
    domain = (parseaddr(mail.sender)[1] or mail.sender).lower().rsplit("@", 1)[-1]
    return domain.endswith("linkedin.com") and is_job_mail(mail.subject)


def bulk_reason(mail: MailItem) -> str:
    """Why an email is skipped without reading it ("" if it isn't)."""
    if _BULK.search(mail.subject or ""):
        return "bulk mail (recommendations, newsletters, receipts)"
    return ""


def _phrase(name: str) -> str:
    """A company's name as a Gmail search phrase."""
    return company_name(name)


def search_queries(names: Iterable[str]) -> list[str]:
    """The Gmail searches for application mail: hiring systems, LinkedIn's
    application mail, and the pipeline's companies (``names``)."""
    queries = [
        f"from:({' OR '.join(HIRING_DOMAINS)}) {LEAVE_OUT}",
        f"{LINKEDIN_APPLICATIONS} {LEAVE_OUT}",
    ]
    terms = [
        f'from:"{phrase}" OR subject:"{phrase}"'
        for phrase in dict.fromkeys(_phrase(n) for n in names)
        if len(phrase) >= 3
    ]
    for i in range(0, len(terms), COMPANIES_PER_QUERY):
        chunk = " OR ".join(terms[i : i + COMPANIES_PER_QUERY])
        queries.append(f"({chunk}) {HIRING_WORDS} {LEAVE_OUT}")
    return queries


def mail_text(mail: MailItem) -> str:
    """An email's text for Claude: plain text (from the HTML when there's
    no text part), without a quoted reply, capped."""
    text = mail.text or ""
    if mail.html and (not text.strip() or len(_MARKUP.findall(text)) > 5):
        text = text_of(parse_html(mail.html), rich=True)
    text = re.sub(r"\n{3,}", "\n\n", without_quote(text)).strip()
    return text[:TEXT_CHARS]


def mail_links(mail: MailItem) -> list[dict]:
    """An email's links (a test's link may only be behind a button)."""
    found: list[dict] = []
    seen: set[str] = set()

    def add(url: str, label: str) -> None:
        url = url.strip()
        if (
            not url.startswith(("https://", "http://"))
            or url in seen
            or _BORING_LINK.search(label)
            or len(found) >= MAX_LINKS
        ):
            return
        seen.add(url)
        found.append({"text": label[:80], "url": url[:500]})

    if mail.html:
        for node in parse_html(mail.html).walk():
            if node.tag == "a":
                add(node.attrs.get("href", ""), text_of(node))
    for url in _URL.findall(mail.text or ""):
        add(url, "")
    return found


# --- the table ---------------------------------------------------------------- #
class JobMailRow(SQLModel, table=True):
    __tablename__ = "job_mail"

    id: str = Field(primary_key=True)  # Gmail's message id
    thread_id: str = Field(default="", index=True)
    received_at: str  # UTC ISO
    sender: str = ""
    subject: str = ""
    # The email's text and links while it waits to be read (cleared after).
    text: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    links: str = Field(
        default="[]", sa_column=Column(Text, nullable=False, default="[]")
    )
    state: str = Field(default=PENDING, index=True)
    result: str = ""  # acted | noted | undone, once done
    kind: str = ""
    confidence: str = ""
    company_id: str = Field(default="", index=True)
    summary: str = ""
    # What it changed, in words (JSON list), and the job_events it logged.
    actions: str = Field(
        default="[]", sa_column=Column(Text, nullable=False, default="[]")
    )
    event_ids: str = ""  # "12,13"
    # What Undo needs (JSON): created, stage_event, round_id, fields, ...
    changes: str = Field(
        default="{}", sa_column=Column(Text, nullable=False, default="{}")
    )
    attempts: int = 0
    not_before: str | None = None  # a failed read waits before the next try
    error: str = ""  # why it failed, or why it was skipped
    claimed_at: str | None = None
    found_at: str
    done_at: str | None = Field(default=None, index=True)
    undone_at: str = ""
    notified_at: str | None = None
    trash: str | None = Field(default="", sa_column=Column(Text, default=""))  # #304


@dataclass(frozen=True)
class Waiting:
    """An email waiting to be read."""

    id: str
    thread_id: str
    received_at: datetime
    sender: str
    subject: str
    text: str
    links: list[dict] = field(default_factory=list)
    attempts: int = 0

    @classmethod
    def of(cls, mail: MailItem) -> Waiting:
        return cls(
            mail.id,
            mail.thread_id,
            mail.at,
            mail.sender,
            mail.subject,
            mail_text(mail),
            mail_links(mail),
        )


@dataclass(frozen=True)
class HandledMail:
    """An email in ``job_mail``: what it was and what it changed."""

    id: str
    thread_id: str
    received_at: datetime
    sender: str
    subject: str
    state: str
    result: str
    kind: str
    confidence: str
    company_id: str
    summary: str
    actions: tuple[str, ...]
    event_ids: tuple[int, ...]
    changes: dict
    error: str
    done_at: datetime | None
    undone_at: str

    @property
    def link(self) -> str:
        return gmail_link(self.id)

    @property
    def kind_label(self) -> str:
        return KINDS.get(self.kind, self.kind)

    @property
    def acted(self) -> bool:
        return self.result == ACTED

    @property
    def undone(self) -> bool:
        return self.result == UNDONE


def _handled(row: JobMailRow) -> HandledMail:
    return HandledMail(
        id=row.id,
        thread_id=row.thread_id,
        received_at=aware(row.received_at),
        sender=row.sender,
        subject=row.subject,
        state=row.state,
        result=row.result,
        kind=row.kind,
        confidence=row.confidence,
        company_id=row.company_id,
        summary=row.summary,
        actions=tuple(json.loads(row.actions or "[]")),
        event_ids=tuple(int(n) for n in row.event_ids.split(",") if n),
        changes=json.loads(row.changes or "{}"),
        error=row.error,
        done_at=aware(row.done_at) if row.done_at else None,
        undone_at=row.undone_at,
    )


class JobMailStore:
    """The ``job_mail`` table: each application email seen, and what it
    changed."""

    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, JobMailRow)
        with session_scope(self._engine) as session:  # a table from before #304
            if "trash" not in column_names(session, "job_mail"):
                session.execute(
                    text("ALTER TABLE job_mail ADD COLUMN trash TEXT DEFAULT ''")
                )

    def known(self, ids: Iterable[str]) -> set[str]:
        """Which of these Gmail ids are already here."""
        wanted = list(dict.fromkeys(ids))
        if not wanted:
            return set()
        with session_scope(self._engine) as session:
            return set(
                session.exec(select(JobMailRow.id).where(JobMailRow.id.in_(wanted)))
            )

    def add(self, mail: MailItem, *, now: datetime, skip: str = "") -> bool:
        """Store a new email, waiting to be read (or skipped, with ``skip``
        saying why); False if it was here already."""
        waiting = Waiting.of(mail) if not skip else None
        values = dict(
            id=mail.id,
            thread_id=mail.thread_id or "",
            received_at=iso(mail.at),
            sender=(mail.sender or "")[:300],
            subject=(mail.subject or "")[:300],
            text=waiting.text if waiting else "",
            links=json.dumps(waiting.links if waiting else []),
            state=SKIPPED if skip else PENDING,
            result="",
            kind="",
            confidence="",
            company_id="",
            summary="",
            actions="[]",
            event_ids="",
            changes="{}",
            attempts=0,
            error=skip[:300],
            not_before=None,
            found_at=iso(now),
            done_at=iso(now) if skip else None,
            undone_at="",
        )
        with session_scope(self._engine) as session:
            got = session.execute(
                conflict_insert(session, JobMailRow)
                .values(**values)
                .on_conflict_do_nothing(index_elements=["id"])
                .returning(JobMailRow.id)
            ).first()
        return got is not None

    def get(self, mail_id: str) -> HandledMail | None:
        with session_scope(self._engine) as session:
            row = session.get(JobMailRow, mail_id)
            return _handled(row) if row else None

    def _claimable(self, now: datetime):
        stale = iso(now - CLAIM_TTL)
        ready = JobMailRow.not_before.is_(None) | (JobMailRow.not_before <= iso(now))
        return ((JobMailRow.state == PENDING) & ready) | (
            (JobMailRow.state == WORKING) & (JobMailRow.claimed_at < stale)
        )

    def claim(self, *, now: datetime, limit: int) -> list[Waiting]:
        """Take up to ``limit`` waiting emails, oldest first, so a later
        email (a rejection) acts after an earlier one (the confirmation)."""
        with session_scope(self._engine) as session:
            ids = session.exec(
                select(JobMailRow.id)
                .where(self._claimable(now))
                .order_by(JobMailRow.received_at, JobMailRow.id)
                .limit(limit)
            ).all()
        won: list[Waiting] = []
        for mail_id in ids:
            with session_scope(self._engine) as session:
                got = session.execute(
                    update(JobMailRow)
                    .where(JobMailRow.id == mail_id)
                    .where(self._claimable(now))
                    .values(state=WORKING, claimed_at=iso(now))
                    .returning(JobMailRow.id)
                ).first()
                row = session.get(JobMailRow, mail_id) if got else None
                if row is not None:
                    won.append(
                        Waiting(
                            row.id,
                            row.thread_id,
                            aware(row.received_at),
                            row.sender,
                            row.subject,
                            row.text,
                            json.loads(row.links or "[]"),
                            row.attempts,
                        )
                    )
        return won

    def release(self, mail_id: str) -> None:
        """Put a claimed email back, untried."""
        with session_scope(self._engine) as session:
            session.execute(
                update(JobMailRow)
                .where(JobMailRow.id == mail_id)
                .where(JobMailRow.state == WORKING)
                .values(state=PENDING, claimed_at=None)
            )

    def waiting_count(self, *, now: datetime) -> int:
        with session_scope(self._engine) as session:
            return int(
                session.scalar(
                    select(func.count())
                    .select_from(JobMailRow)
                    .where(self._claimable(now))
                )
                or 0
            )

    def finish(
        self,
        mail_id: str,
        verdict: MailVerdict,
        *,
        result: str,
        company_id: str = "",
        actions: Iterable[str] = (),
        event_ids: Iterable[int] = (),
        changes: dict | None = None,
        error: str = "",
        now: datetime,
    ) -> None:
        """Record what an email was and what it changed (its text goes)."""
        with session_scope(self._engine) as session:
            session.execute(
                update(JobMailRow)
                .where(JobMailRow.id == mail_id)
                .values(
                    state=DONE,
                    result=result,
                    kind=verdict.kind,
                    confidence=verdict.confidence,
                    company_id=company_id,
                    summary=verdict.summary[:300],
                    actions=json.dumps(list(actions)),
                    event_ids=",".join(str(n) for n in event_ids),
                    changes=json.dumps(changes or {}),
                    error=error[:300],
                    text="",
                    links="[]",
                    claimed_at=None,
                    done_at=iso(now),
                )
            )

    def fail(self, mail_id: str, error: str, *, now: datetime) -> bool:
        """A read that failed: tried again later, until ``MAX_ATTEMPTS``.
        Returns True once it has given up."""
        with session_scope(self._engine) as session:
            row = session.get(JobMailRow, mail_id)
            if row is None:
                return False
            row.attempts += 1
            row.error = error[:300]
            row.claimed_at = None
            gave_up = row.attempts >= MAX_ATTEMPTS
            if gave_up:
                row.state, row.text, row.links, row.done_at = FAILED, "", "[]", iso(now)
            else:
                row.state = PENDING
                row.not_before = iso(now + RETRY * row.attempts)
            session.add(row)
            return gave_up

    def updates(self, *, since: datetime, limit: int = 20) -> list[HandledMail]:
        """Emails that changed something since ``since`` (and still stand),
        newest first."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(JobMailRow)
                .where(JobMailRow.result == ACTED)
                .where(JobMailRow.done_at >= iso(since))
                .order_by(JobMailRow.done_at.desc(), JobMailRow.id)
                .limit(limit)
            ).all()
        return [_handled(row) for row in rows]

    def thread_undone(self, thread_id: str) -> bool:
        """Whether the reader undid a change from an email in this thread."""
        if not thread_id:
            return False
        with session_scope(self._engine) as session:
            return (
                session.exec(
                    select(JobMailRow.id)
                    .where(JobMailRow.thread_id == thread_id)
                    .where(JobMailRow.result == UNDONE)
                    .limit(1)
                ).first()
                is not None
            )

    def set_undone(self, mail_id: str, *, now: datetime) -> None:
        with session_scope(self._engine) as session:
            session.execute(
                update(JobMailRow)
                .where(JobMailRow.id == mail_id)
                .values(result=UNDONE, undone_at=iso(now))
            )

    def to_trash(self, *, since: datetime, limit: int) -> list[HandledMail]:
        """Sure confirmations and rejections about a company on the board
        that ``tidy`` hasn't looked at yet."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(JobMailRow)
                .where(JobMailRow.state == DONE)
                .where(JobMailRow.kind.in_(TIDY_KINDS))
                .where(JobMailRow.confidence == HIGH)
                .where(JobMailRow.result.in_((ACTED, NOTED)))
                .where(JobMailRow.error.in_(("", NOTHING_NEW, ALREADY_DONE)))
                .where(JobMailRow.company_id != "")
                .where(func.coalesce(JobMailRow.trash, "") == "")
                .where(JobMailRow.received_at >= iso(since))
                .order_by(JobMailRow.received_at, JobMailRow.id)
                .limit(limit)
            ).all()
        return [_handled(row) for row in rows]

    def to_restore(self) -> list[str]:
        """Emails moved to Trash whose change the reader then undid."""
        with session_scope(self._engine) as session:
            return list(
                session.exec(
                    select(JobMailRow.id)
                    .where(JobMailRow.result == UNDONE)
                    .where(JobMailRow.trash == TRASHED)
                    .order_by(JobMailRow.id)
                )
            )

    def set_trash(self, mail_id: str, what: str) -> None:
        with session_scope(self._engine) as session:
            session.execute(
                update(JobMailRow).where(JobMailRow.id == mail_id).values(trash=what)
            )

    def set_notified(self, mail_id: str, *, now: datetime) -> None:
        with session_scope(self._engine) as session:
            session.execute(
                update(JobMailRow)
                .where(JobMailRow.id == mail_id)
                .values(notified_at=iso(now))
            )

    def counts(self) -> dict[str, int]:
        """How many emails came to each result (or state, before that)."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(JobMailRow.state, JobMailRow.result, func.count()).group_by(
                    JobMailRow.state, JobMailRow.result
                )
            ).all()
        found: dict[str, int] = {}
        for state, result, n in rows:
            found[result or state] = found.get(result or state, 0) + n
        return found


# --- what an email would change -------------------------------------------------- #
_RANK = {stage: n for n, stage in enumerate(ACTIVE)}


def forward(current: str, target: str) -> bool:
    """Whether ``current`` → ``target`` moves an application on: never back
    (Interviewing → Applied), never out of Rejected or Withdrawn."""
    if current == target or current in CLOSED:
        return False
    if target in CLOSED:
        return True
    return _RANK[target] > _RANK.get(current, -1)


def _when(at: str) -> str:
    """``2026-12-03T15:00`` -> ``Thu 3 Dec, 15:00``; a day without the time."""
    if not at:
        return ""
    moment = datetime.fromisoformat(at)
    text = f"{moment:%a} {moment.day} {moment:%b}"
    return f"{text}, {moment:%H:%M}" if len(at) > 10 else text


@dataclass
class Plan:
    """What one email would change (``JobMailSync.apply`` does it)."""

    verdict: MailVerdict
    company: Company | None = None  # the pipeline company it's about
    create: dict | None = None  # a new company's form
    stage: str = ""  # move the company to this stage
    round: dict | None = None  # a round to add (``save_round``'s form)
    fields: dict = field(default_factory=dict)  # company fields to set
    note: str = ""  # a note to log
    posting: Posting | None = None  # the jobs-inbox job to mark applied
    reason: str = ""  # why it changes nothing

    @property
    def acts(self) -> bool:
        return bool(
            self.create
            or self.stage
            or self.round
            or self.fields
            or self.note
            or self.posting
        )

    @property
    def name(self) -> str:
        if self.company is not None:
            return self.company.name
        return (self.create or {}).get("name") or self.verdict.new_name

    def describe(self) -> list[str]:
        """Each change, in words."""
        words = []
        if self.create:
            role = f" ({self.create['role']})" if self.create.get("role") else ""
            words.append(f"Added{role} at {STAGES[self.create['stage']]}")
            words += _field_words(_next_of(self.create))
        if self.stage and self.company is not None:
            words.append(f"{STAGES[self.company.stage]} → {STAGES[self.stage]}")
        if self.round:
            words.append(_round_words(self.round))
        words += _field_words(self.fields)
        if self.note:
            words.append(f"Noted: {self.verdict.summary or 'a reply'}")
        if self.posting is not None:
            words.append("Marked the job in your inbox applied")
        return words


def _next_of(form: dict) -> dict:
    return {k: form[k] for k in ("next_step", "next_on") if form.get(k)}


def _round_words(form: dict) -> str:
    label = form.get("title") or ROUND_KINDS.get(form["kind"], "Round")
    when = _when(form.get("at", ""))
    if form["kind"] == "online" and when:
        return f"Added {label}, due {when}"
    return f"Added {label}" + (f", {when}" if when else "")


def _field_words(fields: dict) -> list[str]:
    words = []
    if fields.get("next_step"):
        on = fields.get("next_on")
        words.append(f"Next: {fields['next_step']}" + (f" ({_when(on)})" if on else ""))
    if fields.get("applied_on"):
        words.append(f"Applied on {_when(fields['applied_on'])}")
    return words


def match_company(
    verdict: MailVerdict, companies: list[Company]
) -> tuple[Company | None, bool]:
    """The pipeline company an email is about, and whether the name it gave
    fits more than one (then nothing is added: it may be a duplicate)."""
    if verdict.company_id:
        found = next((c for c in companies if c.id == verdict.company_id), None)
        return found, False
    if not verdict.new_name:
        return None, False
    key = company_name(verdict.new_name)
    same = [c for c in companies if company_name(c.name) == key]
    if len(same) > 1 and verdict.new_role:
        role = title_key(verdict.new_role)
        same = [c for c in same if title_key(c.role) == role] or same
    if len(same) > 1:
        live = [c for c in same if c.active]
        same = live if len(live) == 1 else same
    if len(same) == 1:
        return same[0], False
    return None, len(same) > 1


def match_posting(name: str, role: str, postings: list[Posting]) -> Posting | None:
    """The jobs-inbox job an application is for: the company's only one, or
    its only one with this title."""
    key = company_name(name)
    same = [p for p in postings if company_name(p.company) == key]
    if role and len(same) > 1:
        want = title_key(role)
        exact = [p for p in same if title_key(p.title) == want]
        same = exact or [
            p for p in same if want in title_key(p.title) or title_key(p.title) in want
        ]
    return same[0] if len(same) == 1 else None


def plan_for(
    mail: Waiting,
    verdict: MailVerdict,
    *,
    companies: list[Company],
    rounds: Callable[[str], list[Round]],
    postings: list[Posting],
    today: date,
    zone: tzinfo,
    thread_undone: bool = False,
    now: datetime | None = None,
) -> Plan:
    """What ``verdict`` (Claude's reading of ``mail``) changes in the
    pipeline as it is now."""
    plan = Plan(verdict)
    if verdict.kind == OTHER:
        plan.reason = "not about an application"
        return plan
    if not verdict.sure:
        plan.reason = "not sure enough to act"
        return plan
    company, ambiguous = match_company(verdict, companies)
    plan.company = company
    if company is None and ambiguous:
        plan.reason = f"more than one {verdict.new_name} in your pipeline"
        return plan
    if company is None and not verdict.new_name:
        plan.reason = "no company named"
        return plan
    if thread_undone:
        plan.reason = "you undid a change from this conversation"
        return plan
    kind, day = verdict.kind, mail.received_at.astimezone(zone).date()
    fresh = mail.received_at >= (now or datetime.now(timezone.utc)) - FRESH
    round_kind = verdict.round_kind or "other"
    interview_stage = SCREENING if round_kind == "recruiter" else INTERVIEWING

    if company is None:
        if kind not in (CONFIRMATION, INTERVIEW_INVITE, ASSESSMENT):
            plan.reason = f"{verdict.new_name} isn't in your pipeline"
            return plan
        posting = match_posting(verdict.new_name, verdict.new_role, postings)
        plan.posting = posting
        plan.create = {
            "name": verdict.new_name,
            "role": verdict.new_role or (posting.title if posting else ""),
            "stage": interview_stage if kind == INTERVIEW_INVITE else APPLIED,
            "source": posting.source_label
            if posting
            else sender_name(mail.sender) or "Email",
            "link": posting.url if posting else "",
            "applied_on": day.isoformat(),
        }
    stage = company.stage if company is not None else plan.create["stage"]
    closed = stage in CLOSED
    fields: dict = {}

    if kind == CONFIRMATION and company is not None:
        if company.stage == WISHLIST:
            plan.stage = APPLIED
        if company.stage in (WISHLIST, APPLIED) and not company.applied_on:
            fields["applied_on"] = day.isoformat()
        if not closed:
            plan.posting = match_posting(company.name, company.role, postings)
    elif kind == REJECTION and company is not None:
        if company.stage == WISHLIST:
            # A Wishlist company is one the reader means to go after; a
            # rejection there is from an earlier attempt, so note it, don't
            # close the company.
            plan.note = (
                f"Earlier rejection ({day:%d %b %Y}): {verdict.summary}"
                if verdict.summary
                else f"Earlier rejection ({day:%d %b %Y})"
            )
        elif forward(company.stage, REJECTED):
            plan.stage = REJECTED
    elif kind == OFFER:
        if company is not None and forward(company.stage, OFFER_STAGE):
            plan.stage = OFFER_STAGE
    elif kind == INTERVIEW_INVITE and not closed:
        if company is not None and forward(company.stage, interview_stage):
            plan.stage = interview_stage
        at = verdict.interview_at
        form = {"kind": round_kind, "at": at, "notes": verdict.summary}
        if not _has_round(company, form, rounds):
            plan.round = form
        label = ROUND_KINDS[round_kind]
        if at and at[:10] >= today.isoformat():
            fields.update(next_step=f"Interview: {label}", next_on=at[:10])
        elif not at and fresh:
            fields.update(next_step=f"Pick a slot: {label}", next_on=today.isoformat())
    elif kind == ASSESSMENT and not closed:
        if company is not None and company.stage == WISHLIST:
            plan.stage = APPLIED  # a test means it went out
        platform = verdict.platform or (
            sender_name(mail.sender)
            if sender_name(mail.sender) in _TEST_PLATFORMS
            else ""
        )
        test = f"{platform} test" if platform else "online test"
        due = verdict.deadline
        form = {
            "kind": "online",
            "title": test[:1].upper() + test[1:],
            "at": due,
            "notes": "\n".join(x for x in (verdict.summary, verdict.link) if x),
        }
        if not _has_round(company, form, rounds):
            plan.round = form
        if (due and due[:10] >= today.isoformat()) or (not due and fresh):
            fields.update(
                next_step=f"Finish the {test}", next_on=(due or today.isoformat())[:10]
            )
    elif kind == RECRUITER_REPLY and company is not None:
        plan.note = (
            f"Recruiter reply: {verdict.summary}"
            if verdict.summary
            else ("Recruiter reply")
        )
        who = verdict.person or parseaddr(mail.sender)[0] or "the recruiter"
        if fresh and not closed:
            fields.update(next_step=f"Reply to {who}", next_on=today.isoformat())

    if company is not None:  # only what changes
        fields = {k: v for k, v in fields.items() if getattr(company, k) != v}
    if plan.create is not None:
        plan.create.update(fields)
    else:
        plan.fields = fields
    if not plan.acts:
        plan.reason = NOTHING_NEW
    return plan


def _has_round(
    company: Company | None, form: dict, rounds: Callable[[str], list[Round]]
) -> bool:
    """A reminder of a round already there: same kind, same time."""
    if company is None:
        return False
    return any(
        r.kind == form["kind"]
        and r.at == form.get("at", "")
        and (not form.get("title") or r.title == form["title"])
        for r in rounds(company.id)
    )


def preview_company(plan: Plan, companies: list[Company], n: int) -> list[Company]:
    """``companies`` as they'd be after ``plan`` (for the dry run, where each
    email is planned against the ones before it)."""
    if plan.create:
        form = plan.create
        made = Company(
            id=f"new-{n}",
            name=form["name"],
            role=form.get("role", ""),
            stage=form["stage"],
            source=form.get("source", ""),
            link=form.get("link", ""),
            prep_tag="",
            notes="",
            next_step=form.get("next_step", ""),
            next_on=form.get("next_on", ""),
            applied_on=form.get("applied_on", ""),
            updated_at="",
        )
        return [*companies, made]
    if plan.company is None:
        return companies
    changed = replace(plan.company, **plan.fields)
    if plan.stage:
        changed = replace(changed, stage=plan.stage)
    return [changed if c.id == changed.id else c for c in companies]


# --- the Mac's side ------------------------------------------------------------------- #
Classifier = Callable[[MailRequest], Awaitable[MailVerdict]]
Notifier = Callable[[str], None]  # sends one message; raises if it can't


@dataclass(frozen=True)
class Preview:
    """One email in the dry run: what it is and what it would change."""

    mail: MailItem
    handled: HandledMail | None = None  # already handled
    skipped: str = ""  # skipped without reading, and why
    later: bool = False  # past --limit: not read this time
    verdict: MailVerdict | None = None
    plan: Plan | None = None
    error: str = ""


@dataclass
class _Done:
    company_id: str = ""
    actions: list[str] = field(default_factory=list)
    event_ids: list[int] = field(default_factory=list)
    changes: dict = field(default_factory=dict)
    error: str = ""


class JobMailSync:
    """Scans the connected Gmail for application mail and acts on it."""

    def __init__(
        self,
        db_path: str | Path,
        gmail,
        classify: Classifier,
        *,
        zone: tzinfo = timezone.utc,
        notify: Notifier | None = None,
        feed_url: str = "",
        per_run: int = PER_RUN,
        interval: timedelta = INTERVAL,
        clock: Callable[[], datetime] = now_utc,
        trash: bool = False,
    ) -> None:
        self.trash = trash  # mail the board has goes to Trash (#304)
        self.store = JobMailStore(db_path)
        self.jobs = JobSearch(db_path)
        self.postings = JobPostings(db_path)
        self.prefs = Preferences(db_path)
        self.gmail = gmail
        self.classify = classify
        self.zone = zone
        self.notify = notify
        self.feed_url = feed_url
        self.per_run = max(1, per_run)
        self.interval = interval
        self.clock = clock

    def today(self) -> date:
        return self.clock().astimezone(self.zone).date()

    def last_scan(self) -> datetime | None:
        value = self.prefs.get(SCAN_KEY)
        return aware(value) if value else None

    async def run_once(self, *, limit: int | None = None, force: bool = False):
        """Scan Gmail when it's due (always, with ``force``), then read up to
        ``limit`` waiting emails. ``checked`` counts scans, ``queued`` new
        emails, ``written`` emails that changed something, ``remaining``
        emails still waiting."""
        report = SyncReport()
        last = self.last_scan()
        if force or last is None or self.clock() - last >= self.interval:
            await self.scan(report)
        claimed = self.store.claim(now=self.clock(), limit=limit or self.per_run)
        for n, mail in enumerate(claimed):
            if not await self.handle(mail, report):
                # Claude is failing: the rest wait for the next pass.
                for later in claimed[n + 1 :]:
                    self.store.release(later.id)
                break
        report.remaining = self.store.waiting_count(now=self.clock())
        if report.checked or claimed:
            try:
                await self.tidy()
            except Exception as exc:  # noqa: BLE001 - tried again next scan
                report.errors.append(f"mail tidy: {first_line(exc)}")
                _LOG.warning("Tidying up application mail: %s", exc)
        return report

    # --- tidying up (#304) --------------------------------------------------------- #
    async def tidy(self) -> int:
        """Move confirmations and rejections the board has to Trash, and
        bring back the ones undone since; how many were moved to Trash."""
        if not self.trash:
            return 0
        back = self.store.to_restore()
        found = self.store.to_trash(
            since=self.clock() - TIDY_LOOKBACK, limit=TIDY_PER_RUN
        )
        if not (back or found) or not await self.gmail.can_trash():
            return 0
        for mail_id in back:
            if await self.gmail.labels(mail_id) is not None:
                await self.gmail.restore(mail_id)
            self.store.set_trash(mail_id, RESTORED)
        moved = 0
        for mail in found:
            labels = await self.gmail.labels(mail.id)
            if (
                labels is None
                or labels & {"STARRED", "TRASH"}
                or not self._on_board(mail)
            ):
                self.store.set_trash(mail.id, KEPT)
                continue
            await self.gmail.trash(mail.id)
            self.store.set_trash(mail.id, TRASHED)
            moved += 1
        if moved:
            _LOG.info("Moved %d application email(s) to Trash", moved)
        return moved

    def _on_board(self, mail: HandledMail) -> bool:
        """The board has what this email says: the email put it there; or,
        for a rejection, the company is closed; or, for a confirmation, it is
        in progress (one that was closed may be a new try)."""
        company = self.jobs.company(mail.company_id)
        if company is None:
            return False
        if mail.acted:
            return True
        if mail.kind == REJECTION:
            return company.stage in CLOSED
        return company.active and company.stage != WISHLIST

    # --- scanning ---------------------------------------------------------------- #
    def queries(self) -> list[str]:
        return search_queries(c.name for c in self.jobs.companies() if c.active)

    async def candidates(self, *, since: datetime) -> list[MailItem]:
        """Application mail since ``since``, oldest first (LinkedIn's job
        alerts left out)."""
        found: dict[str, MailItem] = {}
        for query in self.queries():
            for mail in await self.gmail.search(query, since=since, limit=PER_QUERY):
                found.setdefault(mail.id, mail)
        return sorted(
            (m for m in found.values() if not is_alert(m)), key=lambda m: (m.at, m.id)
        )

    async def scan(self, report: SyncReport) -> None:
        """Store new application mail since the last good scan."""
        started = self.clock()
        last = self.last_scan()
        since = (last - OVERLAP) if last else started - FIRST_LOOKBACK
        report.checked += 1
        try:
            mails = await self.candidates(since=since)
        except Exception as exc:  # noqa: BLE001 - tried again next pass
            report.errors.append(f"mail scan: {first_line(exc)}")
            _LOG.warning("Application mail scan: %s", exc)
            return
        known = self.store.known(m.id for m in mails)
        for mail in mails:
            if mail.id in known:
                continue
            skip = bulk_reason(mail)
            if self.store.add(mail, now=started, skip=skip) and not skip:
                report.queued += 1
        self.prefs.set(SCAN_KEY, iso(started), now=started)

    # --- reading and acting ------------------------------------------------------ #
    def request_for(self, mail: Waiting, companies: list[Company]) -> MailRequest:
        return MailRequest(
            sender=mail.sender,
            subject=mail.subject,
            text=mail.text,
            received=mail.received_at.astimezone(self.zone).strftime("%Y-%m-%dT%H:%M"),
            companies=[
                {"id": c.id, "name": c.name, "role": c.role, "stage": c.stage}
                for c in companies
            ],
            links=list(mail.links),
            today=self.today().isoformat(),
            timezone=str(self.zone),
        )

    def plan(
        self,
        mail: Waiting,
        verdict: MailVerdict,
        companies: list[Company] | None = None,
    ) -> Plan:
        return plan_for(
            mail,
            verdict,
            companies=self.jobs.companies() if companies is None else companies,
            rounds=self.jobs.rounds,
            postings=self.postings.by_state(
                NEW, SCORED, APPROVED, READY, POSTING_FAILED, POSTING_SKIPPED
            ),
            today=self.today(),
            zone=self.zone,
            thread_undone=self.store.thread_undone(mail.thread_id),
            now=self.clock(),
        )

    async def handle(self, mail: Waiting, report: SyncReport) -> bool:
        """Read one email and act on it; False if Claude couldn't read it
        (it's tried again after ``RETRY``)."""
        companies = self.jobs.companies()
        try:
            verdict = await self.classify(self.request_for(mail, companies))
        except Exception as exc:  # noqa: BLE001 - retried later, never stops the loop
            error = first_line(exc)
            if self.store.fail(mail.id, error, now=self.clock()):
                report.failed += 1
            report.errors.append(f"mail {mail.subject[:60]!r}: {error}")
            _LOG.warning("Application mail %s: %s", mail.id, exc)
            return False
        handled, plan = self.act(mail, verdict)
        if handled is not None and handled.acted:
            report.written += 1
            await self._ping(mail, handled, plan)
        return True

    def act(self, mail: Waiting, verdict: MailVerdict):
        """Plan and apply one read email, and record it."""
        plan = self.plan(mail, verdict)
        now = self.clock()
        if plan.acts and self._logged(gmail_link(mail.id)):
            plan = Plan(verdict, plan.company, reason=ALREADY_DONE)
        if not plan.acts:
            self.store.finish(
                mail.id,
                verdict,
                result=NOTED,
                company_id=plan.company.id if plan.company else "",
                error=plan.reason,
                now=now,
            )
            return self.store.get(mail.id), plan
        done = self.apply(mail, plan)
        self.store.finish(
            mail.id,
            verdict,
            result=ACTED if done.actions else NOTED,
            company_id=done.company_id,
            actions=done.actions,
            event_ids=done.event_ids,
            changes=done.changes,
            error=done.error,
            now=now,
        )
        return self.store.get(mail.id), plan

    def _logged(self, ref: str) -> bool:
        """Whether the log already has a change from this email (it was
        acted on, then its record was lost): never twice."""
        return any(
            e.ref == ref for events in self.jobs.history().values() for e in events
        )

    def apply(self, mail: Waiting, plan: Plan) -> _Done:
        """Make the changes, logging each as Gmail's with a link to the
        email; what Undo needs is kept in ``changes``."""
        jobs, now, verdict = self.jobs, self.clock(), plan.verdict
        ref, detail = gmail_link(mail.id), verdict.summary
        done = _Done()
        try:
            if plan.create:
                company = jobs.save_company(
                    plan.create, by=GMAIL, detail=detail, ref=ref, now=now
                )
                done.changes["created"] = True
                done.event_ids += [e.id for e in jobs.events(company.id)]
                role = f" ({company.role})" if company.role else ""
                done.actions.append(f"Added{role} at {company.stage_label}")
                done.actions += _field_words(_next_of(plan.create))
            else:
                company = plan.company
            done.company_id = company.id
            if plan.stage:
                moved = jobs.set_stage(
                    company.id, plan.stage, by=GMAIL, detail=detail, ref=ref, now=now
                )
                if moved is not None:
                    done.changes["stage_event"] = moved.id
                    done.event_ids.append(moved.id)
                    done.actions.append(moved.label)
            if plan.round:
                added = jobs.save_round(company.id, plan.round, now=now)
                done.changes["round_id"] = added.id
                words = _round_words(plan.round)
                logged = jobs.add_event(
                    company.id,
                    ROUND,
                    detail=f"{verdict.kind_label}: " + words.removeprefix("Added "),
                    by=GMAIL,
                    ref=ref,
                    now=now,
                )
                done.changes.setdefault("events", []).append(logged.id)
                done.event_ids.append(logged.id)
                done.actions.append(words)
            if plan.fields:
                current = jobs.company(company.id)
                before = {name: getattr(current, name) for name in plan.fields}
                jobs.save_company(
                    {**asdict(current), **plan.fields}, company.id, by=GMAIL, now=now
                )
                done.changes["fields"] = {"before": before, "after": plan.fields}
                done.actions += _field_words(plan.fields)
            if plan.note:
                logged = jobs.add_event(
                    company.id, NOTE, detail=plan.note, by=GMAIL, ref=ref, now=now
                )
                done.changes.setdefault("events", []).append(logged.id)
                done.event_ids.append(logged.id)
                done.actions.append(f"Noted: {verdict.summary or 'a reply'}")
            if plan.posting is not None:
                was = self.postings.link_applied(plan.posting.id, company.id, now=now)
                if was:
                    done.changes["posting"] = {"id": plan.posting.id, "was": was}
                    done.actions.append("Marked the job in your inbox applied")
        except (JobError, PostingError, KeyError) as exc:
            done.error = str(exc) or type(exc).__name__
            _LOG.warning("Application mail %s: %s", mail.id, done.error)
        return done

    # --- Telegram ------------------------------------------------------------------- #
    async def _ping(self, mail: Waiting, handled: HandledMail, plan: Plan) -> None:
        """Interview invites and offers, when the email is fresh."""
        if self.notify is None or handled.kind not in (INTERVIEW_INVITE, OFFER):
            return
        if mail.received_at < self.clock() - FRESH:
            return
        company = self.jobs.company(handled.company_id)
        text = ping_text(plan.verdict, company.name if company else plan.name)
        if self.feed_url:
            text += f"\n\n{self.feed_url.rstrip('/')}/companies/{handled.company_id}"
        try:
            await asyncio.to_thread(self.notify, text)
        except Exception as exc:  # noqa: BLE001 - the change is in the app anyway
            _LOG.warning("Telegram ping for mail %s: %s", mail.id, exc)
            return
        self.store.set_notified(mail.id, now=self.clock())

    # --- the dry run ------------------------------------------------------------- #
    async def preview(self, *, days: int, limit: int) -> list[Preview]:
        """What the last ``days`` of application mail would do, reading at
        most ``limit`` emails with Claude; nothing is stored or changed. Each
        email is planned against the pipeline as the ones before it would
        leave it."""
        since = self.clock() - timedelta(days=max(1, days))
        mails = await self.candidates(since=since)
        known = self.store.known(m.id for m in mails)
        companies = self.jobs.companies()
        found: list[Preview] = []
        read = 0
        for mail in mails:
            if mail.id in known:
                found.append(Preview(mail, handled=self.store.get(mail.id)))
                continue
            skip = bulk_reason(mail)
            if skip:
                found.append(Preview(mail, skipped=skip))
                continue
            if read >= limit:
                found.append(Preview(mail, later=True))
                continue
            read += 1
            waiting = Waiting.of(mail)
            try:
                verdict = await self.classify(self.request_for(waiting, companies))
            except Exception as exc:  # noqa: BLE001 - shown, nothing stored
                found.append(Preview(mail, error=first_line(exc)))
                continue
            plan = self.plan(waiting, verdict, companies)
            found.append(Preview(mail, verdict=verdict, plan=plan))
            companies = preview_company(plan, companies, read)
        return found


def ping_text(verdict: MailVerdict, name: str) -> str:
    """The Telegram message for an interview invite or an offer."""
    if verdict.kind == OFFER:
        head = f"Offer from {name} (from your email)."
    else:
        label = ROUND_KINDS.get(verdict.round_kind or "other", "Interview")
        when = _when(verdict.interview_at)
        head = f"Interview invite from {name}: {label}" + (
            f", {when}." if when else "."
        )
    return "\n\n".join(x for x in (head, verdict.summary) if x)


# --- Undo, and what Today shows ----------------------------------------------------- #
@dataclass(frozen=True)
class MailUpdate:
    mail: HandledMail
    company: Company


def recent_updates(
    store: JobMailStore, jobs: JobSearch, *, now: datetime, within: timedelta = RECENT
) -> list[MailUpdate]:
    """The changes email made in the last ``within`` that still stand, newest
    first (a company deleted since is left out)."""
    found = []
    for mail in store.updates(since=now - within):
        company = jobs.company(mail.company_id)
        if company is not None:
            found.append(MailUpdate(mail, company))
    return found


def undo(
    store: JobMailStore,
    jobs: JobSearch,
    postings: JobPostings,
    mail_id: str,
    *,
    now: datetime | None = None,
) -> HandledMail:
    """Take back everything one email changed. Raises ``KeyError`` for an
    unknown email and ``JobError`` when it can't be taken back (the company
    has moved on since)."""
    now = now or datetime.now(timezone.utc)
    mail = store.get(mail_id)
    if mail is None:
        raise KeyError(mail_id)
    if mail.undone:
        return mail
    if not mail.acted:
        raise JobError("That email didn't change anything.")
    changes, company_id = mail.changes, mail.company_id
    company = jobs.company(company_id)
    linked = changes.get("posting")
    if company is not None and changes.get("created"):
        mine = set(mail.event_ids)
        if any(e.id not in mine for e in jobs.events(company_id)) or any(
            r.id != changes.get("round_id") for r in jobs.rounds(company_id)
        ):
            raise JobError(
                f"{company.name} has changed since; delete it on its page instead."
            )
        if linked:
            postings.unlink_applied(linked["id"], company_id, linked["was"], now=now)
        jobs.delete_company(company_id)
    elif company is not None:
        if changes.get("stage_event"):
            jobs.undo_event(int(changes["stage_event"]), now=now)
        if changes.get("round_id"):
            jobs.delete_round(company_id, changes["round_id"])
        fields = changes.get("fields")
        if fields:
            current = jobs.company(company_id)
            if all(getattr(current, k) == v for k, v in fields["after"].items()):
                jobs.save_company(
                    {**asdict(current), **fields["before"]},
                    company_id,
                    by=GMAIL,
                    now=now,
                )
        jobs.mark_undone([int(n) for n in changes.get("events", [])], now=now)
        if linked:
            postings.unlink_applied(linked["id"], company_id, linked["was"], now=now)
    store.set_undone(mail_id, now=now)
    return store.get(mail_id)
