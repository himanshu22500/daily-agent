"""The Mac settles each approved job's resume (#233).

A job the reader approves is in the **Resume** stage (#232) until its resume
is final. ``ResumePrep`` does that work in the Ask loop, so the reader only
reviews:

1. **Decide.** Claude looks at every resume (including ones tailored for other
   jobs) and the experience bank, picks the best for the JD, and decides
   whether to send it **as is** (``agents/resume_choice.py``).
2. **As is** → the job moves to Ready to apply with that resume and Claude's
   reason. Nothing else happens.
3. **Tailor** → the pick becomes the job's resume and a tailoring plan for it
   is asked for (``resume_tailoring``), unless one is already there. Once the
   plan is done, the resume is **built with every edit Claude recommends**
   (gaps stay out: they aren't true yet; ``approved_from_plan``), so a
   finished draft waits for the reader's review and Finalise.

**New resumes.** Each decision remembers which resumes existed then. When the
set changes (a tailored resume was finalised for another job), a job still
waiting here is decided again, unless the reader has started on it. A new
pick means a new plan and build. The same pick keeps the draft. "As is" moves
the job on.

**The reader comes first.** If the reader acts first, the job is left to
them (``READER``) and never touched again:
- sends it as is or builds a draft by hand;
- revises or finalises the built draft;
- moves a ready job back with "Change the resume".

One row per job in ``resume_prep``. A decision that fails is retried up to
``MAX_ATTEMPTS`` times, then shown. ``DAILY_AGENT_AUTO_TAILOR=false`` turns
this off.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import Text, update
from sqlmodel import Column, Field, SQLModel, select

from ..agents.job_matcher import ResumeText
from ..agents.resume_choice import Choice, ChoiceRequest
from ..db import create_tables, make_engine, session_scope
from .job_postings import APPROVED, SITE_APPLIED, JobPostings, PostingError
from .resume import Resumes
from .resume_drafts import (
    SAVE,
    SAVED,
    SAVING,
    DraftError,
    DraftStore,
    approved_from_plan,
)
from .resume_tailoring import FAILED as PLAN_FAILED
from .resume_tailoring import TailorStore
from .story_queue import SyncReport, aware, first_line, iso, now_utc

_LOG = logging.getLogger(__name__)

PENDING, RUNNING = "pending", "running"  # a decision is wanted / being made
PLANNING = "planning"  # tailor: waiting for the plan
BUILT = "built"  # tailor: the build was queued with every recommended edit
AS_IS = "as_is"  # sent as is: the job is ready to apply
FAILED = "failed"
READER = "reader"  # the reader took over; left alone from here
_WORKING = (PLANNING, BUILT)  # decided "tailor"; may be decided again
CLAIM_TTL = timedelta(minutes=20)
MAX_ATTEMPTS = 3
PER_RUN = 2


class PrepRow(SQLModel, table=True):
    __tablename__ = "resume_prep"

    posting_id: str = Field(primary_key=True)
    state: str = Field(default=PENDING, index=True)
    resume_id: str = ""  # Claude's pick
    why: str = ""
    resume_set: str = ""  # the resumes there were when it decided
    # The edits the build was queued with (JSON): a draft with others, notes
    # or a save is the reader's.
    built_with: str = Field(
        default="", sa_column=Column(Text, nullable=False, server_default="")
    )
    requested_at: str
    claimed_at: str | None = None
    updated_at: str
    attempts: int = 0
    error: str = ""


@dataclass(frozen=True)
class Prep:
    posting_id: str
    state: str
    resume_id: str
    why: str
    error: str
    updated_at: datetime

    @property
    def deciding(self) -> bool:
        return self.state in (PENDING, RUNNING)


def _prep(row: PrepRow) -> Prep:
    return Prep(
        posting_id=row.posting_id,
        state=row.state,
        resume_id=row.resume_id,
        why=row.why,
        error=row.error,
        updated_at=aware(row.updated_at),
    )


def resume_set(resume_ids) -> str:
    """A short fingerprint of which resumes exist."""
    joined = ",".join(sorted(resume_ids))
    return hashlib.sha1(joined.encode()).hexdigest()[:12]


class PrepStore:
    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, PrepRow)

    def get(self, posting_id: str) -> Prep | None:
        with session_scope(self._engine) as session:
            row = session.get(PrepRow, posting_id)
        return _prep(row) if row else None

    def for_postings(self, posting_ids) -> dict[str, Prep]:
        ids = list(posting_ids)
        if not ids:
            return {}
        with session_scope(self._engine) as session:
            rows = session.exec(select(PrepRow).where(PrepRow.posting_id.in_(ids)))
            return {row.posting_id: _prep(row) for row in rows.all()}

    def _raw(self, posting_id: str) -> PrepRow | None:
        with session_scope(self._engine) as session:
            return session.get(PrepRow, posting_id)

    def request(self, posting_id: str, *, now: datetime) -> None:
        """Decide (again) for this job."""
        with session_scope(self._engine) as session:
            row = session.get(PrepRow, posting_id) or PrepRow(
                posting_id=posting_id, requested_at=iso(now), updated_at=iso(now)
            )
            row.state, row.claimed_at, row.attempts, row.error = PENDING, None, 0, ""
            row.requested_at = row.updated_at = iso(now)
            session.add(row)

    def claim(self, *, now: datetime, limit: int = PER_RUN) -> list[str]:
        stale = iso(now - CLAIM_TTL)
        claimable = (PrepRow.state == PENDING) | (
            (PrepRow.state == RUNNING) & (PrepRow.claimed_at < stale)
        )
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(PrepRow)
                .where(claimable)
                .order_by(PrepRow.requested_at)
                .limit(limit)
            ).all()
        won = []
        for row in rows:
            with session_scope(self._engine) as session:
                got = session.execute(
                    update(PrepRow)
                    .where(PrepRow.posting_id == row.posting_id)
                    .where(PrepRow.state == row.state)
                    .where(PrepRow.requested_at == row.requested_at)
                    .values(
                        state=RUNNING,
                        claimed_at=iso(now),
                        attempts=PrepRow.attempts + 1,
                    )
                    .returning(PrepRow.posting_id)
                ).first()
            if got is not None:
                won.append(row.posting_id)
        return won

    def set(self, posting_id: str, state: str, *, now: datetime, **values) -> None:
        with session_scope(self._engine) as session:
            session.execute(
                update(PrepRow)
                .where(PrepRow.posting_id == posting_id)
                .values(
                    state=state,
                    claimed_at=None,
                    updated_at=iso(now),
                    **{"error": "", **values},
                )
            )

    def fail(self, posting_id: str, error: str, *, now: datetime) -> None:
        """Try again later, or stop with the error after ``MAX_ATTEMPTS``."""
        row = self._raw(posting_id)
        if row is None:
            return
        state = FAILED if row.attempts >= MAX_ATTEMPTS else PENDING
        self.set(posting_id, state, now=now, error=error[:300])


Chooser = Callable[[ChoiceRequest], Awaitable[Choice]]


class ResumePrep:
    """Decides, plans and builds the resumes of approved jobs (Mac)."""

    def __init__(
        self,
        db_path: str | Path,
        choose: Chooser,
        *,
        today: Callable[[], date],
        per_run: int = PER_RUN,
        clock: Callable[[], datetime] = now_utc,
    ) -> None:
        self.store = PrepStore(db_path)
        self.postings = JobPostings(db_path)
        self.resumes = Resumes(db_path)
        self.tailoring = TailorStore(db_path)
        self.drafts = DraftStore(db_path)
        self.choose = choose
        self.today = today
        self.per_run = max(1, per_run)
        self.clock = clock

    # --- who's working on it ------------------------------------------------------- #
    def _ours(self, posting_id: str, row: PrepRow) -> bool:
        """Nothing the reader did is in the way: no draft, or the draft the
        prep queued, unrevised and not finalised."""
        draft = self.drafts.get(posting_id)
        if draft is None:
            return True
        if not row.built_with or draft.notes or draft.state in (SAVE, SAVING, SAVED):
            return False
        return json.loads(row.built_with) == draft.approved

    def queue(self, fingerprint: str) -> int:
        """Ask for a decision on each approved job without one, and again on
        those waiting here when the resumes changed. Hand over the rest."""
        now, queued = self.clock(), 0
        approved = [
            p
            for p in self.postings.by_state(APPROVED, best_first=True)
            if p.source not in SITE_APPLIED  # the site sends its own resume (#238)
        ]
        rows = {p.id: self.store._raw(p.id) for p in approved}
        for posting in approved:
            row = rows[posting.id]
            if row is None:
                self.store.request(posting.id, now=now)
                queued += 1
            elif row.state == AS_IS:  # sent as is, then moved back by the reader
                self.store.set(posting.id, READER, now=now)
            elif row.state in _WORKING and not self._ours(posting.id, row):
                self.store.set(posting.id, READER, now=now)
            elif row.state in _WORKING and row.resume_set != fingerprint:
                self.store.request(posting.id, now=now)
                queued += 1
        return queued

    # --- deciding ---------------------------------------------------------------------- #
    def request_for(self, posting) -> ChoiceRequest:
        # The default first, then base resumes, then tailored ones (#220).
        everyone = sorted(
            self.resumes.all(), key=lambda r: (not r.is_default, bool(r.made_for))
        )
        return ChoiceRequest(
            company=posting.company,
            title=posting.title,
            location=posting.location,
            description=posting.description,
            resumes=tuple(ResumeText(r.id, r.label, r.text) for r in everyone),
            current_pick=posting.resume_id,
            experience=self.resumes.bank(),
            today=self.today().isoformat(),
        )

    async def decide(self, posting_id: str, fingerprint: str, report) -> None:
        posting = self.postings.get(posting_id)
        now = self.clock()
        if posting is None or posting.state != APPROVED:
            self.store.set(posting_id, READER, now=now)  # moved on meanwhile
            return
        before = self.store._raw(posting_id)
        try:
            choice = await self.choose(self.request_for(posting))
        except Exception as exc:  # noqa: BLE001 - retried, then shown
            error = first_line(exc)
            self.store.fail(posting_id, error, now=self.clock())
            report.failed += 1
            report.errors.append(f"resume choice {posting.company}: {error}")
            _LOG.warning("Choosing a resume for %s: %s", posting_id, exc)
            return
        now = self.clock()
        current = self.postings.get(posting_id)
        if current is None or current.state != APPROVED:  # the reader acted
            self.store.set(posting_id, READER, now=now)
            return
        values = {"resume_id": choice.resume_id, "why": choice.why}
        values["resume_set"] = fingerprint
        if choice.as_is:
            try:
                self.postings.mark_ready(
                    posting_id, choice.resume_id, choice.why, now=now
                )
            except PostingError:
                self.store.set(posting_id, READER, now=now)
                return
            if before is not None and before.built_with:
                if self._ours(posting_id, before):
                    self.drafts.discard(posting_id)  # an earlier build, unused
            self.store.set(posting_id, AS_IS, now=now, **values)
            report.written += 1
            return
        self.postings.set_resume(posting_id, choice.resume_id, choice.why, now=now)
        same_build = (  # built before (the row keeps what it built with)
            before is not None
            and bool(before.built_with)
            and before.resume_id == choice.resume_id
            and self._ours(posting_id, before)
        )
        if same_build:  # decided again, same pick: the draft stands
            self.store.set(posting_id, BUILT, now=now, **values)
        else:
            plan = self.tailoring.get(posting_id)
            ready = (
                plan is not None
                and plan.plan is not None
                and not plan.waiting
                and plan.plan_resume_id == choice.resume_id
            )
            if not ready:
                self.tailoring.request(posting_id, resume_id=choice.resume_id, now=now)
            self.store.set(posting_id, PLANNING, now=now, **values)
            self.advance(report)
        report.written += 1

    # --- building ---------------------------------------------------------------------- #
    def advance(self, report: SyncReport | None = None) -> int:
        """Build each job whose plan is done, with every recommended edit."""
        built = 0
        with session_scope(self.store._engine) as session:
            rows = session.exec(select(PrepRow).where(PrepRow.state == PLANNING)).all()
        for row in rows:
            now = self.clock()
            posting = self.postings.get(row.posting_id)
            if posting is None or posting.state != APPROVED:
                self.store.set(row.posting_id, READER, now=now)
                continue
            plan = self.tailoring.get(row.posting_id)
            usable = (
                plan is not None
                and plan.plan is not None
                and not plan.waiting
                and plan.plan_resume_id == row.resume_id
            )
            if not usable:
                if plan is None or (plan.state != PLAN_FAILED and not plan.waiting):
                    # none yet, or one for another resume finished: ask for ours
                    self.tailoring.request(
                        row.posting_id, resume_id=row.resume_id, now=now
                    )
                elif plan.state == PLAN_FAILED:
                    error = f"couldn't make the plan: {plan.error}"
                    self.store.set(row.posting_id, FAILED, now=now, error=error)
                continue
            if self.drafts.get(row.posting_id) is not None and not self._ours(
                row.posting_id, row
            ):
                self.store.set(row.posting_id, READER, now=now)
                continue
            approved = approved_from_plan(plan.plan)
            try:
                self.drafts.build(row.posting_id, row.resume_id, approved, now=now)
            except DraftError as exc:  # no edits, or a build is running
                state = READER
                if "Tick at least one" in str(exc):  # the plan changes nothing
                    why = row.why or "Claude's plan had nothing to change"
                    try:
                        self.postings.mark_ready(
                            row.posting_id, row.resume_id, why, now=now
                        )
                        state = AS_IS
                    except PostingError:
                        pass
                self.store.set(row.posting_id, state, now=now)
                continue
            self.store.set(
                row.posting_id,
                BUILT,
                now=now,
                built_with=json.dumps(approved, ensure_ascii=False),
            )
            built += 1
        if report is not None:
            report.queued += built
        return built

    async def run_once(self, *, limit: int | None = None) -> SyncReport:
        report = SyncReport()
        everyone = self.resumes.all()
        if not everyone:
            return report
        fingerprint = resume_set(r.id for r in everyone)
        report.queued += self.queue(fingerprint)
        self.advance(report)
        for posting_id in self.store.claim(
            now=self.clock(), limit=limit or self.per_run
        ):
            await self.decide(posting_id, fingerprint, report)
        return report
