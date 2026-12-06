"""The Mac settles each approved job's resume (#233, #268).

A job the reader approves is in the **Resume** stage (#232) until its resume
is final. ``ResumePrep`` does that work in the resume loop, so the reader
only reviews:

1. **Plan** (#268). A tailoring plan is asked for (``resume_tailoring``):
   the lines of a new resume, picked and written from the experience bank
   alone. There's no resume to pick any more: the job's original is the
   reader's default resume (``Resumes.original``, never one tailored to
   another job), the one sent as is if tailoring fails.
2. **Build** (#250). Once the plan is done, the resume is **built with every
   line Claude wrote** (``approved_from_plan``), so a finished draft waits
   next to the original. Without ``auto_finalise`` the reader decides: send
   the original as is, or Finalise the tailored one; the prep never moves a
   job to Ready to apply itself.
3. **Finalise by itself** (#258, ``auto_finalise``). Once the built draft
   reads correctly in resume parsers (``resume_check``), the prep finalises
   it the way the reader's Finalise does (``DraftStore.save``: My resumes,
   the resumes folder, the job's resume, Ready to apply). If the plan, the
   build or that check fails, or the save does, it sends the original as is
   instead (``mark_ready``), so no job waits here. Either way the row ends
   ``FINAL`` (``error`` says why the original went, if it did).

**A changed bank.** Each decision remembers the fingerprint of the bank text
it planned from (``resume_set``). When the reader edits the bank, a job
still waiting here is planned and built again, unless the reader has
started on it: ``per_run`` of them a pass, so a backlog doesn't fire dozens
of Claude calls at once. Until its turn, a job planned from an older bank is
neither built nor finalised. Plans from before #268 (edits against a base
resume) were made from no bank, so they're remade the same way; finalised
and saved resumes are left alone.

**An empty bank.** Nothing runs and no Claude call is made: jobs wait in the
Resume stage, not failed, until the bank has the reader's work.

**The reader comes first.** If the reader acts first, the job is left to
them (``READER``) and never touched again:
- sends it as is or builds a draft by hand;
- revises, finalises or discards the built draft;
- moves a ready job back with "Change the resume".

One row per job in ``resume_prep``. A plan that fails for good is shown
(with ``auto_finalise``, the original goes as is).
``DAILY_AGENT_AUTO_TAILOR=false`` turns this off.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import Text, update
from sqlmodel import Column, Field, SQLModel, select

from ..db import create_tables, make_engine, session_scope
from . import resume_check
from .job_postings import APPROVED, JobPostings, PostingError
from .resume import Resumes, bank_fingerprint
from .resume_drafts import BUILD as DRAFT_BUILD
from .resume_drafts import BUILDING as DRAFT_BUILDING
from .resume_drafts import FAILED as DRAFT_FAILED
from .resume_drafts import READY as DRAFT_READY
from .resume_drafts import (
    SAVE,
    SAVED,
    SAVING,
    Draft,
    DraftError,
    DraftStore,
    Printer,
    approved_from_plan,
    render_html,
)
from .resume_tailoring import FAILED as PLAN_FAILED
from .resume_tailoring import TailorStore
from .story_queue import SyncReport, aware, first_line, iso, now_utc

_LOG = logging.getLogger(__name__)

PENDING, RUNNING = "pending", "running"  # a plan is to be asked for / being asked
PLANNING = "planning"  # tailor: waiting for the plan
BUILT = "built"  # tailor: the build was queued with every recommended edit
AS_IS = "as_is"  # sent as is: the job is ready to apply (before #250)
FAILED = "failed"
READER = "reader"  # the reader took over; left alone from here
FINALISING = "finalising"  # auto: the built draft is being saved (#258)
FINAL = "final"  # auto: the job is ready to apply; error = why not tailored
_WORKING = (PLANNING, BUILT)  # decided "tailor"; may be decided again
CLAIM_TTL = timedelta(minutes=20)
MAX_ATTEMPTS = 3
PER_RUN = 2


class PrepRow(SQLModel, table=True):
    __tablename__ = "resume_prep"

    posting_id: str = Field(primary_key=True)
    state: str = Field(default=PENDING, index=True)
    resume_id: str = ""  # the original: sent as is if tailoring fails (#268)
    why: str = ""
    # The fingerprint of the bank text it planned from (#268; before, of the
    # resumes there were when it decided).
    resume_set: str = ""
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

    @property
    def finalised(self) -> bool:
        """Moved to Ready to apply by the prep itself (#258)."""
        return self.state == FINAL


def _prep(row: PrepRow) -> Prep:
    return Prep(
        posting_id=row.posting_id,
        state=row.state,
        resume_id=row.resume_id,
        why=row.why,
        error=row.error,
        updated_at=aware(row.updated_at),
    )


BANK_WHY = "Built from your experience bank"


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

    def release(self, posting_id: str) -> None:
        """Pending again without counting the try (Claude plan limit, #259)."""
        with session_scope(self._engine) as session:
            session.execute(
                update(PrepRow)
                .where(PrepRow.posting_id == posting_id)
                .where(PrepRow.state == RUNNING)
                .where(PrepRow.attempts > 0)
                .values(state=PENDING, claimed_at=None, attempts=PrepRow.attempts - 1)
            )

    def fail(self, posting_id: str, error: str, *, now: datetime) -> None:
        """Try again later, or stop with the error after ``MAX_ATTEMPTS``."""
        row = self._raw(posting_id)
        if row is None:
            return
        state = FAILED if row.attempts >= MAX_ATTEMPTS else PENDING
        self.set(posting_id, state, now=now, error=error[:300])


class ResumePrep:
    """Plans, builds and finalises the resumes of approved jobs (Mac)."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        per_run: int = PER_RUN,
        clock: Callable[[], datetime] = now_utc,
        auto_finalise: bool = False,
        to_pdf: Printer | None = None,
    ) -> None:
        # Finalise built drafts (or send the pick as is) by itself (#258);
        # ``to_pdf`` prints an HTML draft for the parse check.
        self.auto_finalise = auto_finalise
        self.to_pdf = to_pdf
        self.store = PrepStore(db_path)
        self.postings = JobPostings(db_path)
        self.resumes = Resumes(db_path)
        self.tailoring = TailorStore(db_path)
        self.drafts = DraftStore(db_path)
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
        """Ask for a plan for each approved job without one, and again for
        up to ``per_run`` of those waiting here that were planned from
        another bank text (#268). Hand over the rest."""
        now, queued, again = self.clock(), 0, 0
        approved = [
            p
            for p in self.postings.by_state(APPROVED, best_first=True)
            if not p.applies_on_site  # the site sends its own resume (#238, #240)
        ]
        rows = {p.id: self.store._raw(p.id) for p in approved}
        for posting in approved:
            row = rows[posting.id]
            if row is None:
                self.store.request(posting.id, now=now)
                queued += 1
            elif row.state in (AS_IS, FINAL):  # ready, then moved back by the reader
                self.store.set(posting.id, READER, now=now)
            elif row.state in _WORKING and not self._ours(posting.id, row):
                self.store.set(posting.id, READER, now=now)
            elif row.state in _WORKING and row.resume_set != fingerprint:
                if again < self.per_run:  # the rest wait their turn
                    self.store.request(posting.id, now=now)
                    queued += 1
                    again += 1
        return queued

    # --- deciding ---------------------------------------------------------------------- #
    def _current(self, plan, fingerprint: str) -> bool:
        """A finished plan made from this bank text."""
        return (
            plan is not None
            and plan.plan is not None
            and not plan.waiting
            and plan.plan.bank == fingerprint
        )

    def decide(self, posting_id: str, fingerprint: str, report) -> None:
        """Plan this job from the bank (no Claude call here: ``TailorSync``
        makes the plan). A plan from this bank that the draft was already
        built with is kept."""
        posting = self.postings.get(posting_id)
        now = self.clock()
        if posting is None or posting.state != APPROVED:
            self.store.set(posting_id, READER, now=now)  # moved on meanwhile
            return
        before = self.store._raw(posting_id)
        original = self.resumes.original()
        values = {
            "resume_id": original.id if original else posting.resume_id,
            "why": BANK_WHY,
            "resume_set": fingerprint,
        }
        if original is not None and posting.resume_id != original.id:
            # The original to send as is: theirs, never one tailored to a job.
            self.postings.set_resume(
                posting_id, original.id, "Your default resume", now=now
            )
        plan = self.tailoring.get(posting_id)
        same_build = (  # built from this very plan before
            before is not None
            and bool(before.built_with)
            and self._current(plan, fingerprint)
            and self._ours(posting_id, before)
            and json.loads(before.built_with) == approved_from_plan(plan.plan)
        )
        if same_build:  # planned again, same plan: the draft stands
            self.store.set(posting_id, BUILT, now=now, **values)
        else:
            if not self._current(plan, fingerprint):
                self.tailoring.request(posting_id, now=now)
            self.store.set(posting_id, PLANNING, now=now, **values)
            self.advance(report, fingerprint=fingerprint)
        report.written += 1

    # --- building ---------------------------------------------------------------------- #
    def advance(
        self, report: SyncReport | None = None, *, fingerprint: str | None = None
    ) -> int:
        """Build each job whose plan from the current bank is done, with
        every line Claude wrote. A job planned from an older bank waits to
        be planned again (``queue``)."""
        if fingerprint is None:
            bank = self.resumes.bank()
            if not bank.strip():
                return 0
            fingerprint = bank_fingerprint(bank)
        built = 0
        with session_scope(self.store._engine) as session:
            rows = session.exec(select(PrepRow).where(PrepRow.state == PLANNING)).all()
        for row in rows:
            now = self.clock()
            posting = self.postings.get(row.posting_id)
            if posting is None or posting.state != APPROVED:
                self.store.set(row.posting_id, READER, now=now)
                continue
            if row.resume_set != fingerprint:
                continue  # planned from an older bank: planned again in turn
            plan = self.tailoring.get(row.posting_id)
            if not self._current(plan, fingerprint):
                if plan is None or (plan.state != PLAN_FAILED and not plan.waiting):
                    # none yet, or one from another bank text finished: ask again
                    self.tailoring.request(row.posting_id, now=now)
                elif plan.state == PLAN_FAILED:
                    error = f"couldn't make the plan: {plan.error}"
                    self.store.set(row.posting_id, FAILED, now=now, error=error)
                continue
            draft = self.drafts.get(row.posting_id)
            if draft is not None and draft.state in (DRAFT_BUILDING, SAVING):
                continue  # the Mac is on it; built again once it's done
            if draft is not None and not self._ours(row.posting_id, row):
                self.store.set(row.posting_id, READER, now=now)
                continue
            approved = approved_from_plan(plan.plan)
            try:
                self.drafts.build(row.posting_id, "", approved, now=now)
            except DraftError as exc:  # no lines
                values = {}
                if "Tick at least one" in str(exc):  # the plan has nothing
                    values["why"] = "Claude's plan had no lines"
                    if self.auto_finalise:  # nothing to send but the original
                        self._send_pick(row, values["why"], now=now)
                        continue
                self.store.set(row.posting_id, READER, now=now, **values)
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

    # --- finalising by itself (#258) ------------------------------------------------ #
    async def finalise(
        self, report: SyncReport | None = None, *, fingerprint: str | None = None
    ) -> int:
        """With ``auto_finalise``: finalise each built draft that reads
        correctly, else send the original as is; follow the saves under
        way. A draft built from an older bank waits to be built again.
        Returns how many jobs moved on (or were queued to)."""
        if not self.auto_finalise:
            return 0
        if fingerprint is None:
            fingerprint = bank_fingerprint(self.resumes.bank())
        with session_scope(self.store._engine) as session:
            rows = session.exec(
                select(PrepRow).where(PrepRow.state.in_((BUILT, FINALISING, FAILED)))
            ).all()
        moved = 0
        for row in rows:
            if row.state == BUILT and row.resume_set != fingerprint:
                continue  # an older bank's draft: planned and built again first
            try:
                moved += await self._finalise(row)
            except Exception as exc:  # noqa: BLE001 - one job, never the loop
                if report is not None:
                    report.failed += 1
                    report.errors.append(
                        f"finalise {row.posting_id}: {first_line(exc)}"
                    )
                _LOG.warning("Finalising the resume of %s: %s", row.posting_id, exc)
        if report is not None:
            report.written += moved
        return moved

    async def _finalise(self, row: PrepRow) -> int:
        now = self.clock()
        posting = self.postings.get(row.posting_id)
        draft = self.drafts.get(row.posting_id)
        if row.state == FINALISING:
            return self._follow_save(row, posting, draft, now=now)
        if posting is None or posting.state != APPROVED:
            # Sent, skipped or applied meanwhile (by the reader): theirs.
            self.store.set(row.posting_id, READER, now=now)
            return 0
        if row.state == FAILED:  # no plan or build to wait for
            return self._send_pick(row, f"couldn't tailor it ({row.error})", now=now)
        if draft is None or not self._ours(row.posting_id, row):
            self.store.set(row.posting_id, READER, now=now)  # discarded or revised
            return 0
        if draft.state in (DRAFT_BUILD, DRAFT_BUILDING):
            return 0  # still being written
        if draft.state == DRAFT_FAILED or not draft.has_version:
            why = (
                f"the tailored resume couldn't be built ({draft.error or 'no version'})"
            )
            return self._send_pick(row, why, now=now)
        if draft.state != DRAFT_READY:
            return 0
        try:
            problem = await self._unreadable(draft)
        except Exception as exc:  # noqa: BLE001 - can't vouch for it: the pick goes
            why = f"couldn't check the tailored resume ({first_line(exc)})"
            return self._send_pick(row, why, now=self.clock())
        if problem:
            why = f"the tailored resume doesn't read correctly in resume parsers: {problem}"
            return self._send_pick(row, why, now=self.clock())
        try:
            self.drafts.save(row.posting_id, "", now=self.clock())  # the Finalise
        except (DraftError, KeyError):
            return 0  # changed meanwhile; looked at again next pass
        self.store.set(row.posting_id, FINALISING, now=self.clock())
        return 1

    def _follow_save(self, row: PrepRow, posting, draft: Draft | None, *, now) -> int:
        """A save the prep queued: done (``FINAL``), still going, or failed
        (then the pick goes as is)."""
        if posting is None:
            self.store.set(row.posting_id, READER, now=now)
            return 0
        saved = draft is not None and draft.state == SAVED and draft.saved_resume_id
        if posting.state != APPROVED:
            mine = saved and posting.resume_id == draft.saved_resume_id
            self.store.set(row.posting_id, FINAL if mine else READER, now=now)
            return 0
        if draft is None or draft.notes:  # discarded or revised by the reader
            self.store.set(row.posting_id, READER, now=now)
            return 0
        if draft.saving:
            return 0
        if saved:  # saved, but the job didn't move: move it with that resume
            try:
                self.postings.mark_ready(
                    row.posting_id,
                    draft.saved_resume_id,
                    "Tailored to this job",
                    now=now,
                )
            except PostingError:
                self.store.set(row.posting_id, READER, now=now)
                return 0
            self.store.set(row.posting_id, FINAL, now=now)
            return 1
        why = f"finalising the tailored resume failed ({draft.error or draft.state})"
        return self._send_pick(row, why, now=now)

    def _send_pick(self, row: PrepRow, why: str, *, now: datetime) -> int:
        """The original (the reader's default resume) is final as is (the
        reader's "Send it as is"); ``why`` the tailored one isn't is kept on
        the row."""
        posting = self.postings.get(row.posting_id)
        if posting is None:
            return 0
        # Never a resume tailored to another job, even on a row from before
        # #268 that holds Claude's old pick: no default of theirs, no change.
        original = self.resumes.original()
        resume_id = original.id if original else ""
        reason = "Your default resume, sent as is" if original else "Sent as is"
        try:
            self.postings.mark_ready(row.posting_id, resume_id, reason, now=now)
        except PostingError:  # moved meanwhile: the reader's call
            self.store.set(row.posting_id, READER, now=now)
            return 0
        self.store.set(row.posting_id, FINAL, now=now, error=why[:300])
        return 1

    async def _unreadable(self, draft: Draft) -> str:
        """What resume parsers would get wrong in the built draft ("" if it
        reads correctly; #226). An HTML draft is printed first, when there's
        a printer; without one it isn't checked here."""
        if draft.tex:
            from ..sources.latex_resume import Source, detex, hrefs

            pdf = self.drafts.blob(draft.posting_id, "pdf")
            if pdf is None:
                return "the compiled PDF is missing"
            body = Source(draft.tex_file, draft.tex).body
            problems = await asyncio.to_thread(
                resume_check.check, pdf, expected=detex(body), links=hrefs(body)
            )
        elif draft.doc is not None and self.to_pdf is not None:
            pdf = await self.to_pdf(render_html(draft.doc))
            problems = await asyncio.to_thread(resume_check.check, pdf)
        else:
            return ""
        bad = resume_check.blocking(problems)
        return resume_check.summary(bad) if bad else ""

    async def run_once(self, *, limit: int | None = None) -> SyncReport:
        report = SyncReport()
        bank = self.resumes.bank()
        if not bank.strip():
            return report  # nothing to build from: jobs wait for the bank (#268)
        fingerprint = bank_fingerprint(bank)
        report.queued += self.queue(fingerprint)
        self.advance(report, fingerprint=fingerprint)
        for posting_id in self.store.claim(
            now=self.clock(), limit=limit or self.per_run
        ):
            self.decide(posting_id, fingerprint, report)
        await self.finalise(report, fingerprint=fingerprint)
        return report
