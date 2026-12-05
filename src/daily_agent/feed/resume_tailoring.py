"""Resume tailoring plans per job, made on the Mac (#216).

``resume_tailoring`` holds one plan per job posting (``agents/
resume_tailor.py``): how to change the resume picked for the job (#215) so
it fits the JD. A plan is asked for in two ways:

- **Automatically.** ``TailorSync`` queues every match at or above the
  reader's minimum score that has no plan yet, best score first, so the jobs
  most worth applying to are ready first.
- **By hand.** "Tailor resume" / "Tailor again" on a job, optionally with
  another resume.

The Mac's resume loop claims pending rows (a claim older than ``CLAIM_TTL``
was left by a crashed run and is taken again) and runs Claude. A failure is
retried up to ``MAX_ATTEMPTS`` times and then stays failed until asked
again. An earlier plan stays visible while a new one is made.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import Text, update
from sqlmodel import Column, Field, SQLModel, select

from ..agents.claude_code import PlanLimitError
from ..agents.job_matcher import ResumeText
from ..agents.resume_tailor import Plan, TailorRequest
from ..db import create_tables, make_engine, session_scope
from .job_postings import APPROVED, SCORED, JobPostings
from .job_profile import JobProfile
from .resume import Resumes
from .story_queue import SyncReport, aware, first_line, iso, now_utc

_LOG = logging.getLogger(__name__)

PENDING, RUNNING, DONE, FAILED = "pending", "running", "done", "failed"
CLAIM_TTL = timedelta(minutes=20)
MAX_ATTEMPTS = 3
PER_RUN = 2
# Matches seen this recently are tailored automatically; older ones on asking.
AUTO_WINDOW = timedelta(days=21)


class TailorRow(SQLModel, table=True):
    __tablename__ = "resume_tailoring"

    posting_id: str = Field(primary_key=True)
    resume_id: str = ""  # the resume to tailor ("" = the job's pick)
    state: str = Field(default=PENDING, index=True)
    plan: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    plan_resume_id: str = ""  # the resume the stored plan is for
    auto: bool = False  # queued by the sync, not the reader
    requested_at: str
    claimed_at: str | None = None
    finished_at: str | None = None
    attempts: int = 0
    error: str = ""


@dataclass(frozen=True)
class Tailoring:
    posting_id: str
    state: str
    plan: Plan | None  # the latest finished plan (kept while a new one runs)
    plan_resume_id: str
    resume_id: str
    finished_at: datetime | None
    error: str

    @property
    def waiting(self) -> bool:
        return self.state in (PENDING, RUNNING)


def _tailoring(row: TailorRow) -> Tailoring:
    return Tailoring(
        posting_id=row.posting_id,
        state=row.state,
        plan=Plan.from_dict(json.loads(row.plan)) if row.plan else None,
        plan_resume_id=row.plan_resume_id,
        resume_id=row.resume_id,
        finished_at=aware(row.finished_at) if row.finished_at else None,
        error=row.error,
    )


class TailorStore:
    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, TailorRow)

    def request(
        self,
        posting_id: str,
        *,
        resume_id: str = "",
        now: datetime,
        auto: bool = False,
    ) -> None:
        """Ask for a (fresh) plan. One already pending or running is left
        alone, except that the reader's choice of resume is kept."""
        with session_scope(self._engine) as session:
            row = session.get(TailorRow, posting_id)
            if row is None:
                row = TailorRow(posting_id=posting_id, requested_at=iso(now))
            elif row.state in (PENDING, RUNNING):
                if not auto and resume_id and row.state == PENDING:
                    row.resume_id = resume_id
                    session.add(row)
                return
            row.state, row.requested_at, row.claimed_at = PENDING, iso(now), None
            row.resume_id, row.auto, row.attempts, row.error = resume_id, auto, 0, ""
            session.add(row)

    def get(self, posting_id: str) -> Tailoring | None:
        with session_scope(self._engine) as session:
            row = session.get(TailorRow, posting_id)
        return _tailoring(row) if row else None

    def for_postings(self, posting_ids) -> dict[str, Tailoring]:
        ids = list(posting_ids)
        if not ids:
            return {}
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(TailorRow).where(TailorRow.posting_id.in_(ids))
            ).all()
        return {row.posting_id: _tailoring(row) for row in rows}

    def known(self) -> set[str]:
        with session_scope(self._engine) as session:
            return set(session.exec(select(TailorRow.posting_id)).all())

    def old_format(self) -> list[str]:
        """Finished plans made before edits listed their estimated figures
        (#222): they may still hold "[N]" placeholders, so they're remade."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(TailorRow.posting_id, TailorRow.plan).where(
                    TailorRow.state == DONE
                )
            ).all()
        old = []
        for posting_id, plan in rows:
            edits = json.loads(plan or "{}").get("edits") or []
            if any("estimated" not in e for e in edits):
                old.append(posting_id)
        return old

    def _claimable(self, now: datetime):
        stale = iso(now - CLAIM_TTL)
        return (TailorRow.state == PENDING) | (
            (TailorRow.state == RUNNING) & (TailorRow.claimed_at < stale)
        )

    def claim(self, *, now: datetime, limit: int = PER_RUN) -> list[str]:
        """Claim up to ``limit`` plans to make: the reader's asks first."""
        won = []
        with session_scope(self._engine) as session:
            ids = session.exec(
                select(TailorRow.posting_id)
                .where(self._claimable(now))
                .order_by(TailorRow.auto, TailorRow.requested_at)
                .limit(limit)
            ).all()
        for posting_id in ids:
            with session_scope(self._engine) as session:
                got = session.execute(
                    update(TailorRow)
                    .where(TailorRow.posting_id == posting_id)
                    .where(self._claimable(now))
                    .values(
                        state=RUNNING,
                        claimed_at=iso(now),
                        attempts=TailorRow.attempts + 1,
                    )
                    .returning(TailorRow.posting_id)
                ).first()
            if got is not None:
                won.append(posting_id)
        return won

    def finish(
        self, posting_id: str, plan: Plan, resume_id: str, *, now: datetime
    ) -> None:
        with session_scope(self._engine) as session:
            session.execute(
                update(TailorRow)
                .where(TailorRow.posting_id == posting_id)
                .values(
                    state=DONE,
                    plan=json.dumps(plan.to_dict(), ensure_ascii=False),
                    plan_resume_id=resume_id,
                    finished_at=iso(now),
                    claimed_at=None,
                    error="",
                )
            )

    def release(self, posting_id: str) -> None:
        """Pending again without counting the try (the Claude plan's limit was
        hit, #259)."""
        with session_scope(self._engine) as session:
            session.execute(
                update(TailorRow)
                .where(TailorRow.posting_id == posting_id)
                .where(TailorRow.state == RUNNING)
                .where(TailorRow.attempts > 0)
                .values(state=PENDING, claimed_at=None, attempts=TailorRow.attempts - 1)
            )

    def fail(
        self, posting_id: str, error: str, *, now: datetime, final: bool = False
    ) -> None:
        """This try failed: pending again (retried on a later pass), or
        failed for good after ``MAX_ATTEMPTS`` tries (or when ``final``)."""
        with session_scope(self._engine) as session:
            row = session.get(TailorRow, posting_id)
            if row is None:
                return
            done_trying = final or row.attempts >= MAX_ATTEMPTS
            row.state = FAILED if done_trying else PENDING
            row.error, row.claimed_at = error[:300], None
            row.finished_at = iso(now) if row.state == FAILED else row.finished_at
            session.add(row)


Tailor = Callable[[TailorRequest], Awaitable[Plan]]


class TailorSync:
    """Queues plans for new matches and makes the ones asked for (Mac)."""

    def __init__(
        self,
        db_path: str | Path,
        tailor: Tailor,
        *,
        today: Callable[[], date],
        min_score: int = 60,
        per_run: int = PER_RUN,
        auto: bool = True,
        clock: Callable[[], datetime] = now_utc,
    ) -> None:
        self.store = TailorStore(db_path)
        self.postings = JobPostings(db_path)
        self.resumes = Resumes(db_path)
        self.profiles = JobProfile(db_path)
        self.tailor = tailor
        self.today = today
        self.min_score = min_score
        self.per_run = max(1, per_run)
        self.auto = auto
        self.clock = clock

    def queue_matches(self) -> int:
        """Queue a plan for each recent match (scored or approved, at or
        above the minimum score) that has none yet."""
        if not self.resumes.all():
            return 0
        now = self.clock()
        known = self.store.known()
        recent = now - AUTO_WINDOW
        fresh = [
            p
            for p in self.postings.by_state(SCORED, APPROVED, best_first=True)
            if p.id not in known
            and not p.applies_on_site  # the site sends its own resume (#238, #240)
            and p.score is not None
            and p.score >= self.min_score
            and p.found_at >= recent
        ]
        fresh.sort(key=lambda p: -(p.score or 0))
        for posting in fresh[: self.per_run]:
            self.store.request(posting.id, now=now, auto=True)
        queued = min(len(fresh), self.per_run)
        # Remake plans from before real figures replaced "[N]"s (#222).
        for posting_id in self.store.old_format()[: self.per_run - queued]:
            row = self.store.get(posting_id)
            self.store.request(
                posting_id, resume_id=row.plan_resume_id, now=now, auto=True
            )
            queued += 1
        return queued

    def request_for(self, posting, resume_id: str) -> tuple[TailorRequest, str] | None:
        """What Claude is given, and the id of the resume being tailored;
        ``None`` if there's no resume."""
        everyone = self.resumes.all()
        chosen = self.resumes.get(resume_id) if resume_id else None
        chosen = chosen or self.resumes.for_job(posting.resume_id)
        if chosen is None:
            return None
        return (
            TailorRequest(
                company=posting.company,
                title=posting.title,
                location=posting.location,
                description=posting.description,
                resume=ResumeText(chosen.id, chosen.label, chosen.text),
                others=tuple(
                    ResumeText(r.id, r.label, r.text)
                    for r in everyone
                    if r.id != chosen.id and r.text
                ),
                experience=self.resumes.bank(),
                profile=self.profiles.get().for_matcher(),
                today=self.today().isoformat(),
            ),
            chosen.id,
        )

    async def run_once(self, *, limit: int | None = None) -> SyncReport:
        report = SyncReport()
        if self.auto:
            report.queued += self.queue_matches()
        for posting_id in self.store.claim(
            now=self.clock(), limit=limit or self.per_run
        ):
            posting = self.postings.get(posting_id)
            row = self.store.get(posting_id)
            made = self.request_for(posting, row.resume_id) if posting and row else None
            if made is None:
                why = "the job was deleted" if posting is None else "no resume yet"
                self.store.fail(posting_id, why, now=self.clock(), final=True)
                continue
            request, resume_id = made
            try:
                plan = await self.tailor(request)
            except PlanLimitError as exc:  # not this job's fault: no try counted
                self.store.release(posting_id)
                report.errors.append(f"tailor {posting.company}: {first_line(exc)}")
                continue
            except Exception as exc:  # noqa: BLE001 - retried, then shown
                error = first_line(exc)
                self.store.fail(posting_id, error, now=self.clock())
                report.failed += 1
                report.errors.append(f"tailor {posting.company}: {error}")
                _LOG.warning("Tailoring %s: %s", posting_id, exc)
                continue
            self.store.finish(posting_id, plan, resume_id, now=self.clock())
            report.written += 1
        return report
