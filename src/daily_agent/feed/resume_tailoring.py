"""Resume tailoring plans per job, made on the Mac (#216, #268).

``resume_tailoring`` holds one plan per job posting (``agents/
resume_tailor.py``): the lines of a new resume for the JD, picked and
written from the reader's **experience bank** alone (#268). A plan is asked
for in three ways:

- **By the resume prep** (``feed/resume_prep``) for each job in the Resume
  stage.
- **Automatically**, with ``auto`` on: ``TailorSync`` queues every match at
  or above the reader's minimum score that has no plan yet, best score
  first, so the jobs most worth applying to are ready first.
- **By hand.** "Tailor it" / "New plan" on a job.

The Mac's resume loop claims pending rows (a claim older than ``CLAIM_TTL``
was left by a crashed run and is taken again) and runs Claude. A failure is
retried up to ``MAX_ATTEMPTS`` times and then stays failed until asked
again. An earlier plan stays visible while a new one is made.

Each finished plan carries the fingerprint of the bank text it was made
from (``Plan.bank``), so a plan from an older bank, or from before #268
(edits against a base resume), is known to be out of date. While the bank
is empty nothing runs: asks wait, and no Claude call is made.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import Text, update
from sqlmodel import Column, Field, SQLModel, select

from ..agents.claude_code import PlanLimitError
from ..agents.resume_tailor import Plan, TailorRequest
from ..db import create_tables, make_engine, session_scope
from .job_postings import APPROVED, SCORED, JobPostings
from .job_profile import JobProfile
from .resume import Resumes, bank_fingerprint
from .resume_drafts import DraftStore
from .story_queue import SyncReport, aware, first_line, iso, now_utc

_LOG = logging.getLogger(__name__)

PENDING, RUNNING, DONE, FAILED = "pending", "running", "done", "failed"
CLAIM_TTL = timedelta(minutes=30)  # > one plan call's 15-minute timeout
MAX_ATTEMPTS = 3
PER_RUN = 2
# Matches seen this recently are tailored automatically; older ones on asking.
AUTO_WINDOW = timedelta(days=21)


class TailorRow(SQLModel, table=True):
    __tablename__ = "resume_tailoring"

    posting_id: str = Field(primary_key=True)
    # Before #268, the resume to tailor and the one the plan was for; a plan
    # is now made from the experience bank, so both stay "".
    resume_id: str = ""
    state: str = Field(default=PENDING, index=True)
    plan: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    plan_resume_id: str = ""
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

    def request(self, posting_id: str, *, now: datetime, auto: bool = False) -> None:
        """Ask for a (fresh) plan. One already pending or running is left
        alone."""
        with session_scope(self._engine) as session:
            row = session.get(TailorRow, posting_id)
            if row is None:
                row = TailorRow(posting_id=posting_id, requested_at=iso(now))
            elif row.state in (PENDING, RUNNING):
                return
            row.state, row.requested_at, row.claimed_at = PENDING, iso(now), None
            row.resume_id, row.auto, row.attempts, row.error = "", auto, 0, ""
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
        """Finished plans made before #268: edits against a base resume (and
        before #222, maybe "[N]" placeholders), not lines from the bank."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(TailorRow.posting_id, TailorRow.plan).where(
                    TailorRow.state == DONE
                )
            ).all()
        return [pid for pid, plan in rows if not json.loads(plan or "{}").get("bank")]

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

    def finish(self, posting_id: str, plan: Plan, *, now: datetime) -> None:
        with session_scope(self._engine) as session:
            session.execute(
                update(TailorRow)
                .where(TailorRow.posting_id == posting_id)
                .values(
                    state=DONE,
                    plan=json.dumps(plan.to_dict(), ensure_ascii=False),
                    plan_resume_id="",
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
        self.drafts = DraftStore(db_path)
        self.tailor = tailor
        self.today = today
        self.min_score = min_score
        self.per_run = max(1, per_run)
        self.auto = auto
        self.clock = clock

    def queue_matches(self) -> int:
        """Queue a plan for each recent match (scored or approved, at or
        above the minimum score) that has none yet, and remake a few plans
        from before #268 for matches with no draft yet."""
        now = self.clock()
        known = self.store.known()
        recent = now - AUTO_WINDOW
        matches = [
            p
            for p in self.postings.by_state(SCORED, APPROVED, best_first=True)
            if not p.applies_on_site  # the site sends its own resume (#238, #240)
            and p.score is not None
            and p.score >= self.min_score
        ]
        fresh = [p for p in matches if p.id not in known and p.found_at >= recent]
        fresh.sort(key=lambda p: -(p.score or 0))
        for posting in fresh[: self.per_run]:
            self.store.request(posting.id, now=now, auto=True)
        queued = min(len(fresh), self.per_run)
        # Plans of edits against a base resume are remade from the bank
        # (#268), a few a pass; a job the reader built a draft for is theirs.
        listed = {p.id for p in matches}
        old = [pid for pid in self.store.old_format() if pid in listed]
        has_draft = set(self.drafts.for_postings(old))
        for posting_id in [pid for pid in old if pid not in has_draft]:
            if queued >= self.per_run:
                break
            self.store.request(posting_id, now=now, auto=True)
            queued += 1
        return queued

    def request_for(self, posting, bank: str) -> TailorRequest:
        """What Claude is given: the job, the whole bank and the profile."""
        return TailorRequest(
            company=posting.company,
            title=posting.title,
            experience=bank,
            location=posting.location,
            description=posting.description,
            profile=self.profiles.get().for_matcher(),
            today=self.today().isoformat(),
        )

    async def run_once(self, *, limit: int | None = None) -> SyncReport:
        report = SyncReport()
        bank = self.resumes.bank()
        if not bank.strip():
            return report  # nothing to build from: asks wait for the bank (#268)
        made_from = bank_fingerprint(bank)
        if self.auto:
            report.queued += self.queue_matches()
        for posting_id in self.store.claim(
            now=self.clock(), limit=limit or self.per_run
        ):
            posting = self.postings.get(posting_id)
            if posting is None:
                why = "the job was deleted"
                self.store.fail(posting_id, why, now=self.clock(), final=True)
                continue
            try:
                plan = await self.tailor(self.request_for(posting, bank))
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
            plan = replace(plan, bank=made_from)
            self.store.finish(posting_id, plan, now=self.clock())
            report.written += 1
        return report
