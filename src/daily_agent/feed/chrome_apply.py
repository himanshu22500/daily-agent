"""Apply in my Chrome (#243): Claude fills the application in the reader's own
visible, logged-in Chrome, and hands over when it's stuck.

A job that's Ready to apply (its resume is final) gets **Apply in my Chrome**
on ``/jobs``. That asks for a *run* (one row in ``chrome_apply``). On the Mac,
in the Ask loop, ``ChromeApply`` takes it and starts ``drive`` (``claude -p``
with a browser attached to the reader's Chrome over CDP,
``sources/chrome_driver.py``) as a background task, so the rest of the loop
isn't held up while it works. Up to ``parallel`` runs share that one Chrome
(#300), each in a tab of its own; they start ``START_GAP`` apart, and never two
at the same company at once (they'd share one account on its site).

Claude opens the job in a new tab and fills it in with the job's final resume,
the job profile and its answers bank. The reader watches. A run ends in one of:

- **applied** — it submitted and saw a confirmation: the job is marked
  Applied (and tracked on Companies).
- **needs_you** — stuck (a CAPTCHA, a sign-in or account it can't make, an
  OTP, a question only the reader can answer). The ask is shown on the job
  and pinged on Telegram. The reader does it in that Chrome window and taps
  **Continue** (with an optional note); the next run picks up from the tab.
- **confirm** — everything is filled in, and it stopped before the final
  Submit. **Submit it** lets the next run press it; **Stop** ends it.
- **failed** — it couldn't (the job closed, the page broke): shown with why.

The page itself carries the state between runs, so every run is a fresh
``claude -p``: it's told the tab's address and what happened so far.

A run left ``running`` by a Mac that stopped is handed to the reader
(``needs_you``), never started again blindly: it may have submitted.

**Hands-off** (#258). With ``auto``, the Mac queues a run itself for the
best-scored ready job that never had one, while fewer than ``parallel`` go on
and none waits to start, up to ``per_day`` a local day (``auto_day``). A run that
stopped (needs_you, confirm, failed, stopped) stays for the reader; the job
is never queued again. With the ``auto_if_sure`` submit policy, Claude may
press the final Submit itself, but only if every required answer came from
the profile, the answers bank, the resume or this job's earlier answers. If
it had to guess any, it stops at ``confirm`` and lists them (``guesses``,
shown on the job); a job with a guess on record never submits by itself
again. Each submission it makes alone (``auto_submitted``) sends one
Telegram line.

**LinkedIn warnings.** When LinkedIn shows a security check, an "unusual
activity" page, a limit or a restriction, the run stops for the reader and is
marked (``linkedin_warning``). While it waits, and for a day if the
application still went through, the Mac queues nothing by itself: going on
would put the reader's account at risk. Continue or Stop lifts it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import Integer, Text, and_, func, or_, text, update
from sqlmodel import Column, Field, SQLModel, select

from ..db import column_names, create_tables, make_engine, session_scope
from .application_notes import ApplicationNotes
from .job_postings import APPLIED as JOB_APPLIED
from .job_postings import FAILED as JOB_FAILED
from .job_postings import READY, JobPostings, Posting
from .job_profile import JobProfile
from .job_search import JobSearch
from .resume import Resumes
from .story_queue import SyncReport, aware, first_line, iso, now_utc

_LOG = logging.getLogger(__name__)

# --- states ---------------------------------------------------------------------- #
QUEUED = "queued"  # the reader asked; the Mac starts it
RUNNING = "running"  # Claude is working in the Chrome window
NEEDS_YOU = "needs_you"  # stuck: the reader acts, then Continue
RESUME = "resume"  # the reader tapped Continue; the Mac picks it up
CONFIRM = "confirm"  # filled in; waiting for the go-ahead to submit
SUBMIT = "submit"  # the reader said submit; the Mac presses it
APPLIED = "applied"
FAILED = "failed"
STOPPED = "stopped"  # the reader stopped it
STATES: dict[str, str] = {
    QUEUED: "Starting on your Mac",
    RUNNING: "Applying in your Chrome",
    NEEDS_YOU: "Needs you",
    RESUME: "Continuing",
    CONFIRM: "Ready to submit",
    SUBMIT: "Submitting",
    APPLIED: "Applied",
    FAILED: "Couldn't apply",
    STOPPED: "Stopped",
}
_STARTABLE = (QUEUED, RESUME, SUBMIT)  # the Mac takes these
_OPEN = (QUEUED, RUNNING, NEEDS_YOU, RESUME, CONFIRM, SUBMIT)
_WAITING = (NEEDS_YOU, CONFIRM)  # the reader's turn
# A run stuck "running" this long was left by a Mac that stopped.
STALE_AFTER = timedelta(minutes=45)
MAX_NOTE = 2000
# No automatic runs for this long after LinkedIn warned on one that applied.
LINKEDIN_REST = timedelta(days=1)
# Runs at the same time in the one Chrome (#300): never more than this, and
# started this far apart, so LinkedIn isn't sent several job pages at once.
MAX_PARALLEL = 3
START_GAP = timedelta(seconds=20)

# What a run reports (``Outcome.status``).
OUT_APPLIED, OUT_NEEDS_YOU, OUT_CONFIRM, OUT_FAILED = (
    "applied",
    "needs_you",
    "ready_to_submit",
    "failed",
)
OUTCOMES = (OUT_APPLIED, OUT_NEEDS_YOU, OUT_CONFIRM, OUT_FAILED)

# When Claude may press the final Submit (#258): by itself when nothing it
# answered was a guess, or only after the reader's "Submit it".
AUTO_IF_SURE, ASK_FIRST = "auto_if_sure", "confirm"
SUBMIT_POLICIES = (AUTO_IF_SURE, ASK_FIRST)
PER_DAY = 30  # runs queued by the Mac itself per local day
MAX_GUESSES = 40


def submit_policy(value: object) -> str:
    """``DAILY_AGENT_CHROME_APPLY_SUBMIT`` as a policy; anything unknown is
    ``confirm`` (the careful one)."""
    text_ = str(value or "").strip().lower().replace("-", "_")
    return text_ if text_ in SUBMIT_POLICIES else ASK_FIRST


class ChromeApplyError(ValueError):
    """A move the run's state doesn't allow; the message is fit for the reader."""


class ChromeApplyRow(SQLModel, table=True):
    __tablename__ = "chrome_apply"

    id: str = Field(primary_key=True)
    posting_id: str = Field(index=True)
    state: str = Field(default=QUEUED, index=True)
    # What Claude needs from the reader, or what it reports.
    message: str = Field(
        default="", sa_column=Column(Text, nullable=False, server_default="")
    )
    # What happened so far, for the next run.
    progress: str = Field(
        default="", sa_column=Column(Text, nullable=False, server_default="")
    )
    note: str = Field(
        default="", sa_column=Column(Text, nullable=False, server_default="")
    )
    tab_url: str = ""
    runs: int = 0
    requested_at: str
    claimed_at: str | None = None
    updated_at: str
    finished_at: str | None = None
    # #258: the local day the Mac queued it by itself ("" = the reader did),
    # the answers Claude had to guess (JSON [[question, answer], ...]), and
    # whether Claude pressed the final Submit without the reader's go-ahead.
    auto_day: str = Field(
        default="", sa_column=Column(Text, nullable=False, server_default="")
    )
    guesses: str = Field(
        default="", sa_column=Column(Text, nullable=False, server_default="")
    )
    auto_submitted: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, server_default="0")
    )
    # LinkedIn itself showed a check, a limit or a restriction in this run.
    linkedin_warning: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, server_default="0")
    )


# Columns added after the table first shipped, with their SQL type (_migrate).
_ADDED = {
    "auto_day": "TEXT NOT NULL DEFAULT ''",  # #258
    "guesses": "TEXT NOT NULL DEFAULT ''",
    "auto_submitted": "INTEGER NOT NULL DEFAULT 0",
    "linkedin_warning": "INTEGER NOT NULL DEFAULT 0",
}


def _pairs(stored: str) -> tuple[tuple[str, str], ...]:
    try:
        return tuple((str(q), str(a)) for q, a in json.loads(stored or "[]"))
    except (ValueError, TypeError):
        return ()


def _merge(old: str, new) -> str:
    """Guesses so far plus ``new`` ((question, answer) pairs; the same
    question again takes the new answer)."""
    merged = {" ".join(q.lower().split()): (q, a) for q, a in _pairs(old)}
    for question, answer in new:
        question = " ".join(str(question or "").split())[:500]
        if question:
            key = question.lower()
            merged[key] = (question, str(answer or "").strip()[:1000])
    return json.dumps(list(merged.values())[:MAX_GUESSES], ensure_ascii=False)


@dataclass(frozen=True)
class Run:
    id: str
    posting_id: str
    state: str
    message: str
    progress: str
    note: str
    tab_url: str
    runs: int
    requested_at: datetime
    updated_at: datetime
    finished_at: datetime | None
    auto_day: str = ""
    guesses: tuple[tuple[str, str], ...] = ()
    auto_submitted: bool = False
    linkedin_warning: bool = False

    @property
    def auto_queued(self) -> bool:
        """The Mac queued it by itself (#258)."""
        return bool(self.auto_day)

    @property
    def label(self) -> str:
        return STATES.get(self.state, self.state)

    @property
    def open(self) -> bool:
        return self.state in _OPEN

    @property
    def working(self) -> bool:
        """The Mac has it (or is about to): nothing for the reader to do."""
        return self.state in (QUEUED, RUNNING, RESUME, SUBMIT)


def _run(row: ChromeApplyRow) -> Run:
    return Run(
        id=row.id,
        posting_id=row.posting_id,
        state=row.state,
        message=row.message,
        progress=row.progress,
        note=row.note,
        tab_url=row.tab_url,
        runs=row.runs,
        requested_at=aware(row.requested_at),
        updated_at=aware(row.updated_at),
        finished_at=aware(row.finished_at) if row.finished_at else None,
        auto_day=row.auto_day or "",
        guesses=_pairs(row.guesses),
        auto_submitted=bool(row.auto_submitted),
        linkedin_warning=bool(row.linkedin_warning),
    )


class ChromeRuns:
    """The ``chrome_apply`` table: one row per "Apply in my Chrome"."""

    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, ChromeApplyRow)
        self._migrate()

    def _migrate(self) -> None:
        """Add the hands-off columns (#258) to a table made before them."""
        with session_scope(self._engine) as session:
            cols = column_names(session, "chrome_apply")
            for col, kind in _ADDED.items():
                if col not in cols:
                    session.execute(
                        text(f"ALTER TABLE chrome_apply ADD COLUMN {col} {kind}")
                    )

    # --- reading ------------------------------------------------------------------- #
    def get(self, run_id: str) -> Run | None:
        with session_scope(self._engine) as session:
            row = session.get(ChromeApplyRow, run_id)
        return _run(row) if row else None

    def latest(self, posting_id: str) -> Run | None:
        return self.latest_for([posting_id]).get(posting_id)

    def latest_for(self, posting_ids) -> dict[str, Run]:
        ids = list(posting_ids)
        if not ids:
            return {}
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(ChromeApplyRow)
                .where(ChromeApplyRow.posting_id.in_(ids))
                .order_by(ChromeApplyRow.requested_at)
            ).all()
            found: dict[str, Run] = {}
            for row in rows:  # oldest first: the newest wins
                found[row.posting_id] = _run(row)
        return found

    def guessed(self, posting_id: str) -> bool:
        """Some run for this job had to guess an answer (#258)."""
        with session_scope(self._engine) as session:
            found = session.exec(
                select(ChromeApplyRow.id)
                .where(ChromeApplyRow.posting_id == posting_id)
                .where(ChromeApplyRow.guesses != "")
                .where(ChromeApplyRow.guesses != "[]")
                .limit(1)
            ).first()
        return found is not None

    def posting_ids(self) -> set[str]:
        """Every job with a run, finished or not."""
        with session_scope(self._engine) as session:
            return set(session.exec(select(ChromeApplyRow.posting_id)).all())

    def auto_count(self, day: str) -> int:
        """Runs the Mac queued by itself on local day ``day`` (#258)."""
        with session_scope(self._engine) as session:
            return (
                session.scalar(
                    select(func.count())
                    .select_from(ChromeApplyRow)
                    .where(ChromeApplyRow.auto_day == day)
                )
                or 0
            )

    def waiting(self) -> bool:
        """A run waits for the Mac to start it."""
        with session_scope(self._engine) as session:
            found = session.exec(
                select(ChromeApplyRow.id)
                .where(ChromeApplyRow.state.in_(_STARTABLE))
                .limit(1)
            ).first()
        return found is not None

    def going(self) -> list[Run]:
        """The runs Claude is working on."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(ChromeApplyRow).where(ChromeApplyRow.state == RUNNING)
            ).all()
        return [_run(row) for row in rows]

    def linkedin_hold(self, *, now: datetime) -> bool:
        """LinkedIn warned during a run that still waits for the reader, or
        that applied in the last day: nothing is queued automatically."""
        with session_scope(self._engine) as session:
            found = session.exec(
                select(ChromeApplyRow.id)
                .where(ChromeApplyRow.linkedin_warning == 1)
                .where(
                    or_(
                        ChromeApplyRow.state == NEEDS_YOU,
                        and_(
                            ChromeApplyRow.state == APPLIED,
                            ChromeApplyRow.updated_at > iso(now - LINKEDIN_REST),
                        ),
                    )
                )
                .limit(1)
            ).first()
        return found is not None

    # --- the Mac by itself (#258) ------------------------------------------------------- #
    def queue_auto(self, posting_id: str, *, day: str, now: datetime) -> Run | None:
        """A run the Mac queues by itself on local day ``day``; ``None`` if the
        job ever had one (never queued again)."""
        if self.latest(posting_id) is not None:
            return None
        row = ChromeApplyRow(
            id=secrets.token_hex(8),
            posting_id=posting_id,
            state=QUEUED,
            requested_at=iso(now),
            updated_at=iso(now),
            auto_day=day,
        )
        with session_scope(self._engine) as session:
            session.add(row)
        return self.get(row.id)

    # --- the reader -------------------------------------------------------------------- #
    def request(self, posting_id: str, *, now: datetime | None = None) -> Run:
        """Start applying in Chrome; an open run is returned as is."""
        now = now or now_utc()
        current = self.latest(posting_id)
        if current is not None and current.open:
            return current
        row = ChromeApplyRow(
            id=secrets.token_hex(8),
            posting_id=posting_id,
            state=QUEUED,
            requested_at=iso(now),
            updated_at=iso(now),
        )
        with session_scope(self._engine) as session:
            session.add(row)
        found = self.get(row.id)
        assert found is not None
        return found

    def proceed(
        self, posting_id: str, note: str = "", *, now: datetime | None = None
    ) -> Run:
        """Continue (after the reader did what it asked)."""
        return self._reader_move(posting_id, (NEEDS_YOU,), RESUME, note, now)

    def submit(
        self, posting_id: str, note: str = "", *, now: datetime | None = None
    ) -> Run:
        """The go-ahead to press the final Submit."""
        return self._reader_move(posting_id, (CONFIRM, NEEDS_YOU), SUBMIT, note, now)

    def stop(self, posting_id: str, *, now: datetime | None = None) -> Run:
        """Stop: nothing more is done in the Chrome window. A run the Mac is
        in the middle of finishes its step first."""
        return self._reader_move(
            posting_id, (QUEUED, NEEDS_YOU, RESUME, CONFIRM, SUBMIT), STOPPED, "", now
        )

    def _reader_move(self, posting_id, sources, target, note, now) -> Run:
        now = now or now_utc()
        current = self.latest(posting_id)
        if current is None or current.state not in sources:
            state = current.label.lower() if current else "not started"
            raise ChromeApplyError(f"Can't do that now: applying in Chrome is {state}.")
        values = {"state": target, "updated_at": iso(now), "claimed_at": None}
        if note.strip():
            values["note"] = note.strip()[:MAX_NOTE]
        if target == STOPPED:
            values["finished_at"] = iso(now)
            values["message"] = "You stopped it."
        with session_scope(self._engine) as session:
            got = session.execute(
                update(ChromeApplyRow)
                .where(ChromeApplyRow.id == current.id)
                .where(ChromeApplyRow.state == current.state)
                .values(**values)
                .returning(ChromeApplyRow.id)
            ).first()
        if got is None:
            raise ChromeApplyError("It changed meanwhile; look again.")
        found = self.get(current.id)
        assert found is not None
        return found

    def cancel_open(
        self, posting_id: str, why: str, *, now: datetime | None = None
    ) -> None:
        """The job moved on (applied by hand, skipped, resume reopened)."""
        now = now or now_utc()
        with session_scope(self._engine) as session:
            session.execute(
                update(ChromeApplyRow)
                .where(ChromeApplyRow.posting_id == posting_id)
                .where(
                    ChromeApplyRow.state.in_(
                        (QUEUED, NEEDS_YOU, RESUME, CONFIRM, SUBMIT)
                    )
                )
                .values(
                    state=STOPPED,
                    message=why,
                    updated_at=iso(now),
                    finished_at=iso(now),
                    claimed_at=None,
                )
            )

    # --- the Mac ------------------------------------------------------------------------ #
    def claim(
        self, *, now: datetime, hold: Callable[[str], bool] | None = None
    ) -> Run | None:
        """The oldest run the Mac should start, now ``running``. ``hold``:
        jobs (by id) that must wait for now."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(ChromeApplyRow)
                .where(ChromeApplyRow.state.in_(_STARTABLE))
                .order_by(ChromeApplyRow.updated_at)
                .limit(5 if hold is None else 50)
            ).all()
        for row in rows:
            if hold is not None and hold(row.posting_id):
                continue
            with session_scope(self._engine) as session:
                got = session.execute(
                    update(ChromeApplyRow)
                    .where(ChromeApplyRow.id == row.id)
                    .where(ChromeApplyRow.state == row.state)
                    .where(ChromeApplyRow.updated_at == row.updated_at)
                    .values(
                        state=RUNNING,
                        claimed_at=iso(now),
                        updated_at=iso(now),
                        runs=ChromeApplyRow.runs + 1,
                    )
                    .returning(ChromeApplyRow.id)
                ).first()
            if got is not None:
                run = self.get(row.id)
                # keep what the reader asked for (Submit), so the run knows
                return replace(run, state=row.state) if run else None
        return None

    def finish(
        self,
        run_id: str,
        state: str,
        *,
        message: str = "",
        progress: str | None = None,
        tab_url: str | None = None,
        guesses=(),
        auto_submitted: bool = False,
        linkedin_warning: bool = False,
        now: datetime,
    ) -> Run | None:
        """The run's result; ignored if the reader stopped it meanwhile.
        ``guesses`` are added to the run's; ``auto_submitted``: Claude
        pressed the final Submit without the reader's go-ahead."""
        values: dict = {
            "state": state,
            "message": message[:MAX_NOTE],
            "updated_at": iso(now),
            "claimed_at": None,
            "note": "",
            "linkedin_warning": int(linkedin_warning),
        }
        if progress is not None:
            values["progress"] = progress[: MAX_NOTE * 2]
        if tab_url:
            values["tab_url"] = tab_url[:2000]
        if state in (APPLIED, FAILED):
            values["finished_at"] = iso(now)
        if auto_submitted:
            values["auto_submitted"] = 1
        guesses = list(guesses)
        if guesses:
            current = self.get(run_id)
            old = json.dumps(list(current.guesses)) if current else ""
            values["guesses"] = _merge(old, guesses)
        with session_scope(self._engine) as session:
            session.execute(
                update(ChromeApplyRow)
                .where(ChromeApplyRow.id == run_id)
                .where(ChromeApplyRow.state == RUNNING)
                .values(**values)
            )
        return self.get(run_id)

    def stale(self, *, now: datetime) -> list[Run]:
        """Runs left ``running`` by a Mac that stopped."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(ChromeApplyRow)
                .where(ChromeApplyRow.state == RUNNING)
                .where(ChromeApplyRow.claimed_at < iso(now - STALE_AFTER))
            ).all()
        return [_run(row) for row in rows]


# --- the run ------------------------------------------------------------------------- #
@dataclass(frozen=True)
class DriveRequest:
    """What Claude is given for one run in the Chrome window."""

    title: str
    company: str
    location: str
    job_url: str  # where to apply (the apply link, else the job's)
    description: str
    profile: dict  # the job profile, answers bank included
    resume_path: Path  # the final resume, as a file Claude can upload
    resume_label: str
    resume_text: str = ""  # the resume as text (Claude can't open the PDF)
    bank: str = ""  # the experience bank: more true detail to draw on
    tab_url: str = ""  # the tab an earlier run left off on
    progress: str = ""  # what earlier runs did
    note: str = ""  # what the reader said when they tapped Continue / Submit
    may_submit: bool = False  # the reader gave the go-ahead
    first: bool = True
    # #258: may press the final Submit itself if no required answer was a
    # guess; and what this job's application said so far (question, answer).
    submit_if_sure: bool = False
    earlier_answers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Outcome:
    status: str  # one of OUTCOMES
    message: str  # for the reader: what it needs, or what happened
    progress: str = ""  # what's done so far (for the next run)
    tab_url: str = ""
    # The screening questions it answered on the form: (question, answer).
    answers: tuple[tuple[str, str], ...] = ()
    # Required answers it had to guess or invent (#258): (question, answer).
    guesses: tuple[tuple[str, str], ...] = ()
    # LinkedIn showed a security check, a limit or a restriction.
    linkedin_warning: bool = False


Driver = Callable[[DriveRequest], Awaitable[Outcome]]
Notifier = Callable[[str], None]

_STATE_OF = {
    OUT_APPLIED: APPLIED,
    OUT_NEEDS_YOU: NEEDS_YOU,
    OUT_CONFIRM: CONFIRM,
    OUT_FAILED: FAILED,
}


def _company(posting: Posting) -> str:
    return " ".join(posting.company.lower().split())


@dataclass
class ChromeApply:
    """Takes "Apply in my Chrome" runs on the Mac, up to ``parallel`` at once,
    in the background of the Ask loop."""

    db_path: str | Path
    drive: Driver
    today: Callable[[], date]
    workdir: Path  # resumes are written under here, one folder per job
    notify: Notifier | None = None
    feed_url: str = ""
    clock: Callable[[], datetime] = now_utc
    # Hands-off (#258): queue ready jobs by itself, at most per_day a local
    # day; when Claude may submit (submit_policy); jobs never queued by
    # itself (``skip``: another lane applies to them).
    auto: bool = False
    per_day: int = PER_DAY
    submit: str = ASK_FIRST
    skip: Callable[[Posting], bool] | None = None
    parallel: int = 1  # runs at the same time (#300), at most MAX_PARALLEL
    _tasks: dict[str, asyncio.Task] = field(  # by run id
        default_factory=dict, init=False, repr=False
    )
    _started: datetime | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.parallel = max(1, min(self.parallel, MAX_PARALLEL))
        self.runs = ChromeRuns(self.db_path)
        self.postings = JobPostings(self.db_path)
        self.profile = JobProfile(self.db_path)
        self.resumes = Resumes(self.db_path)
        self.jobs = JobSearch(self.db_path)
        self.notes = ApplicationNotes(self.db_path)

    def _ours(self) -> set[str]:
        """The runs this process is working on."""
        self._tasks = {k: t for k, t in self._tasks.items() if not t.done()}
        return set(self._tasks)

    @property
    def busy(self) -> bool:
        """No room for another run now: enough go on, or the last one only
        just started."""
        ours = self._ours()
        if len(ours) >= self.parallel:
            return True
        return (
            bool(ours)
            and self._started is not None
            and self.clock() - self._started < START_GAP
        )

    def _companies(self) -> set[str]:
        """The companies being applied to now."""
        found = (self.postings.get(run.posting_id) for run in self.runs.going())
        return {_company(posting) for posting in found if posting is not None}

    async def run_once(self) -> SyncReport:
        """Hand back stale runs; start the next one if there's room."""
        report = SyncReport()
        for run in self.runs.stale(now=self.clock()):
            if run.id in self._ours():  # still working
                continue
            self._finish(
                run,
                Outcome(
                    OUT_NEEDS_YOU,
                    "Your Mac stopped in the middle of it. Look at the Chrome "
                    "window: if it was submitted, mark it applied; else Continue.",
                ),
            )
            report.failed += 1
        if self.busy:
            report.remaining += 1
            return report
        self.queue_next()
        taken = self._companies()

        def hold(posting_id: str) -> bool:
            posting = self.postings.get(posting_id)
            return posting is not None and _company(posting) in taken

        run = self.runs.claim(now=self.clock(), hold=hold if taken else None)
        if run is None:
            return report
        self._started = self.clock()
        self._tasks[run.id] = asyncio.create_task(self._work(run))
        report.queued += 1
        return report

    def queue_next(self) -> Run | None:
        """With ``auto``: queue a run for the best-scored ready job that never
        had one, if none waits to start, fewer than ``parallel`` go on and
        today's ``per_day`` isn't used up (#258). Nothing while LinkedIn's
        warning on an earlier run holds the lane."""
        if not self.auto or self.per_day <= 0 or self.runs.waiting():
            return None
        if len(self.runs.going()) >= self.parallel:
            return None
        if self.runs.linkedin_hold(now=self.clock()):
            return None
        day = self.today().isoformat()
        if self.runs.auto_count(day) >= self.per_day:
            return None
        tried = self.runs.posting_ids()
        taken = self._companies()
        for posting in self.postings.by_state(READY, best_first=True):
            if posting.id in tried or _company(posting) in taken:
                continue
            if self.skip is not None and self.skip(posting):
                continue
            run = self.runs.queue_auto(posting.id, day=day, now=self.clock())
            if run is not None:
                _LOG.info("Queued applying to %s in Chrome", posting.id)
                return run
        return None

    async def wait(self) -> None:
        """Wait for the runs in progress (the CLI and tests)."""
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    async def _work(self, run: Run) -> None:
        posting = self.postings.get(run.posting_id)
        if posting is None or posting.state not in (READY, JOB_FAILED):
            state = posting.state if posting else "gone"
            self.runs.finish(
                run.id,
                STOPPED,
                message=f"The job isn't ready to apply ({state}).",
                now=self.clock(),
            )
            return
        try:
            request = self._request(run, posting)
            outcome = await self.drive(request)
        except Exception as exc:  # noqa: BLE001 - the reader takes over
            _LOG.warning("Apply in Chrome %s: %s", run.id, exc)
            outcome = Outcome(
                OUT_NEEDS_YOU,
                f"Something went wrong on the Mac ({first_line(exc)}). Look at "
                "the Chrome window, then Continue.",
            )
        if outcome.status not in OUTCOMES:
            outcome = Outcome(
                OUT_NEEDS_YOU,
                outcome.message or "It stopped without saying why.",
                outcome.progress,
                outcome.tab_url,
                guesses=outcome.guesses,
            )
        # Submitted without the reader's go-ahead, as allowed when sure.
        alone = run.state != SUBMIT and outcome.status == OUT_APPLIED
        self._finish(run, outcome, posting, alone=alone)

    def _request(self, run: Run, posting) -> DriveRequest:
        resume = self.resumes.for_job(posting.resume_id)
        found = self.resumes.file(resume.id) if resume else None
        if found is None:
            raise RuntimeError("no resume to upload: add one under My resume")
        filename, data = found
        folder = self.workdir / posting.id
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / Path(filename).name
        path.write_bytes(data)
        may_submit = run.state == SUBMIT
        try:
            earlier = tuple((q, a) for q, a, _ in self.notes.answers(posting.id))
        except Exception as exc:  # noqa: BLE001 - a nice-to-have
            _LOG.warning("Earlier answers for %s: %s", posting.id, exc)
            earlier = ()
        return DriveRequest(
            title=posting.title,
            company=posting.company,
            location=posting.location,
            job_url=posting.apply_url or posting.url,
            description=posting.description,
            profile=self.profile.get().for_applying(),
            resume_path=path,
            resume_label=resume.label,
            resume_text=resume.text or "",
            bank=self.resumes.bank(),
            tab_url=run.tab_url,
            progress=run.progress,
            note=run.note,
            may_submit=may_submit,
            first=run.runs <= 1 and not run.progress,
            # Never by itself once a guess is on record for this job: it would
            # come back as one of the earlier answers.
            submit_if_sure=(
                self.submit == AUTO_IF_SURE
                and not may_submit
                and not self.runs.guessed(posting.id)
            ),
            earlier_answers=earlier,
        )

    def _finish(
        self, run: Run, outcome: Outcome, posting=None, *, alone: bool = False
    ) -> None:
        posting = posting or self.postings.get(run.posting_id)
        state = _STATE_OF[outcome.status]
        if outcome.linkedin_warning and state != APPLIED:
            state = NEEDS_YOU  # the reader looks at it before anything goes on
        progress = outcome.progress or None
        done = self.runs.finish(
            run.id,
            state,
            message=outcome.message,
            progress=progress,
            tab_url=outcome.tab_url,
            guesses=outcome.guesses,
            auto_submitted=alone,
            linkedin_warning=outcome.linkedin_warning,
            now=self.clock(),
        )
        if outcome.answers and posting is not None:
            try:
                self.notes.record(posting.id, outcome.answers, "Chrome")
            except Exception as exc:  # noqa: BLE001 - the notes are a nice-to-have
                _LOG.warning("Application answers for %s: %s", posting.id, exc)
        if done is None or done.state != state or posting is None:
            return  # stopped meanwhile
        name = f"{posting.title} at {posting.company}"
        link = self._link(posting.id)
        if outcome.linkedin_warning:
            until = (
                "for a day"
                if state == APPLIED
                else "until you've looked at it in the Chrome window on your "
                "Mac and tapped Continue or Stop"
            )
            self._ping(
                f"LinkedIn showed a warning while applying to {name}: "
                f"{outcome.message}\nNo more jobs are started automatically "
                f"{until}.\n{link}"
            )
            if state == NEEDS_YOU:
                return
        if state == APPLIED:
            if posting.state != JOB_APPLIED:
                self.postings.mark_applied(posting.id, self.jobs, today=self.today())
            self.notes.applied(posting.id, (), "Chrome", today=self.today())
            if alone:  # one line per application it sent by itself (#258)
                resume = self.resumes.for_job(posting.resume_id)
                label = resume.label if resume else "your resume"
                guessed = (
                    f" (it says it guessed {len(outcome.guesses)} answer(s))"
                    if outcome.guesses
                    else ""
                )
                self._ping(
                    f"Submitted by itself in your Chrome: {posting.company}, "
                    f"{posting.title}, with “{label}”{guessed}. "
                    f"{self._link(posting.id, 'applied')}"
                )
            else:
                self._ping(
                    f"Applied in your Chrome: {name}. It's on your Companies "
                    f"board.\n{link}"
                )
        elif state == NEEDS_YOU:
            self._ping(
                f"Applying to {name} needs you: {outcome.message}\n"
                f"Do it in the Chrome window on your Mac, then tap Continue.\n{link}"
            )
        elif state == CONFIRM:
            guessed = done.guesses
            if guessed:
                listed = "; ".join(f"{q} → {a}" for q, a in guessed[:5])
                more = f" (+{len(guessed) - 5} more)" if len(guessed) > 5 else ""
                self._ping(
                    f"{name}: filled in, but Claude guessed {len(guessed)} "
                    f"answer(s): {listed}{more}. Check them in the Chrome window, "
                    f"then tap Submit it.\n{link}"
                )
            else:
                self._ping(
                    f"{name}: the application is filled in. Check the Chrome "
                    f"window, then tap Submit it.\n{link}"
                )
        elif state == FAILED:
            self._ping(f"Couldn't apply to {name} in Chrome: {outcome.message}\n{link}")

    def _link(self, posting_id: str, tab: str = "ready") -> str:
        if not self.feed_url:
            return "It's on the Jobs page."
        return f"{self.feed_url.rstrip('/')}/jobs?tab={tab}#job-{posting_id}"

    def _ping(self, text: str) -> None:
        if self.notify is None:
            return
        try:
            self.notify(text)
        except Exception as exc:  # noqa: BLE001 - the page shows it anyway
            _LOG.warning("Telegram message about applying in Chrome: %s", exc)
