"""Find jobs and score them, on the Mac (#192).

``JobSync.run_once`` is one pass of the jobs inbox's background work, run in
its own loop (``JobLoops.jobs``, #259) where ``claude -p`` is available:

1. **Find.** Each ``JobSource`` whose ``interval`` has passed is asked for
   jobs since its last good check; what it returns is stored with
   ``JobPostings.add`` (duplicates are dropped there). How each check went is
   recorded in ``job_sources``. A source that fails is recorded and skipped;
   it never stops the others or the scoring. One that stops partway
   (``SourceStopped``) has what it found stored, and the stop recorded.
2. **Score.** Up to ``per_run`` new postings are claimed and Claude scores
   each against the job profile, every resume and the experience bank
   (``agents/job_matcher.py``); Claude also picks the resume to send (#215). Below ``min_score`` a job is skipped (it
   stays under Skipped). A company on the profile's skip list is skipped
   without asking Claude. Nothing is scored while there's neither a profile
   nor a resume to score against. Up to ``parallel`` are scored at once
   (#259). When the Claude plan's limit is hit (``PlanLimitError``) the
   posting is put back without counting the attempt.
3. **Approve** (#258). A match scored at least ``auto_approve`` (0 = off) is
   approved automatically (``JobPostings.auto_approve``), so the resume prep
   picks it up; never a company on the skip list.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime
from pathlib import Path

from ..agents.claude_code import PlanLimitError
from ..agents.job_matcher import Match, MatchRequest, ResumeText
from .job_postings import (
    JobPostings,
    JobSource,
    Posting,
    PostingError,
    SourceStopped,
)
from .job_profile import JobProfile, Profile
from .resume import Resumes
from .story_queue import SyncReport, first_line, now_utc

_LOG = logging.getLogger(__name__)

PER_RUN = 3
PARALLEL = 2  # Claude calls scoring at once

Scorer = Callable[[MatchRequest], Awaitable[Match]]


class JobSync:
    """Finds jobs from the sources that are due, then scores new ones."""

    def __init__(
        self,
        db_path: str | Path,
        sources: Sequence[JobSource],
        score: Scorer,
        *,
        today: Callable[[], date],
        min_score: int = 60,
        per_run: int = PER_RUN,
        parallel: int = PARALLEL,
        clock: Callable[[], datetime] = now_utc,
        auto_approve: int = 0,
    ) -> None:
        self.auto_approve = auto_approve  # approve matches from this score (#258)
        self.postings = JobPostings(db_path)
        self.profiles = JobProfile(db_path)
        self.resumes = Resumes(db_path)
        self.sources = list(sources)
        self.score = score
        self.today = today
        self.min_score = min_score
        self.per_run = max(1, per_run)
        self.parallel = max(1, parallel)
        self.clock = clock

    async def run_once(self, *, limit: int | None = None) -> SyncReport:
        """Check the sources that are due, then score up to ``limit`` (default
        ``per_run``) new postings. ``checked`` counts sources checked,
        ``queued`` new postings, ``written`` jobs scored, ``remaining`` jobs
        still waiting for a score."""
        report = await self.find()
        scored = await self.score_new(limit=limit or self.per_run)
        report.written += scored.written
        report.failed += scored.failed
        report.remaining = scored.remaining
        report.errors.extend(scored.errors)
        self.approve_matches()
        return report

    def approve_matches(self) -> int:
        """Approve the matches scored at least ``auto_approve`` (#258)."""
        if self.auto_approve <= 0:
            return 0
        profile = self.profiles.get()
        done = self.postings.auto_approve(
            min_score=self.auto_approve, skips=profile.skips, now=self.clock()
        )
        for posting in done:
            _LOG.info("Approved %s automatically (score %s)", posting.id, posting.score)
        return len(done)

    async def find(self, *, force: bool = False) -> SyncReport:
        """Ask each source that's due (every source, with ``force``)."""
        report = SyncReport()
        for source in self.sources:
            started = self.clock()
            state = self.postings.source_state(source.name)
            if (
                not force
                and state is not None
                and not state.due(source.interval, started)
            ):
                continue
            report.checked += 1
            stop = ""
            try:
                found = await source.find(since=state.last_ok_at if state else None)
            except SourceStopped as exc:  # what it read is kept; the stop recorded
                found, stop = exc.found, first_line(exc)
                report.errors.append(f"{source.name}: {stop}")
                _LOG.warning("Job source %s stopped: %s", source.name, exc)
            except Exception as exc:  # noqa: BLE001 - recorded; others go on
                error = first_line(exc)
                self.postings.record_check(source.name, now=started, error=error)
                report.errors.append(f"{source.name}: {error}")
                _LOG.warning("Job source %s: %s", source.name, exc)
                continue
            added = 0
            for new in found:
                try:
                    if self.postings.add(new, now=self.clock()) is not None:
                        added += 1
                except Exception as exc:  # noqa: BLE001 - one bad posting, not the source
                    title = getattr(new, "title", "?")
                    report.errors.append(f"{source.name}: {title!r}: {first_line(exc)}")
            self.postings.record_check(
                source.name, now=started, found=added, error=stop
            )
            report.queued += added
        return report

    def request_for(
        self,
        posting: Posting,
        profile: Profile,
        resume: str = "",
        *,
        resumes: tuple[ResumeText, ...] = (),
        experience: str = "",
    ) -> MatchRequest:
        """What Claude is given to score ``posting``."""
        return MatchRequest(
            company=posting.company,
            title=posting.title,
            location=posting.location,
            description=posting.description,
            source=posting.source_label,
            url=posting.url,
            profile=profile.for_matcher(),
            resume=resume,
            resumes=resumes,
            experience=experience,
            today=self.today().isoformat(),
        )

    async def score_new(self, *, limit: int) -> SyncReport:
        """Claim and score up to ``limit`` new postings, ``parallel`` at once."""
        report = SyncReport()
        profile = self.profiles.get()
        # The default first, then the reader's base resumes, then ones
        # tailored to a job (#220), newest first within each.
        everyone = sorted(
            self.resumes.all(), key=lambda r: (not r.is_default, bool(r.made_for))
        )
        resumes = tuple(ResumeText(r.id, r.label, r.text) for r in everyone)
        experience = self.resumes.bank()
        default_id = everyone[0].id if everyone else ""
        if profile.is_empty and not everyone and not experience:
            return report  # nothing to score against; /jobs asks for a profile
        slots = asyncio.Semaphore(self.parallel)

        async def score_one(posting: Posting) -> None:
            if profile.skips(posting.company):
                try:
                    self.postings.skip(
                        posting.id,
                        f"{posting.company} is on your skip list",
                        now=self.clock(),
                    )
                except PostingError:
                    pass  # the reader moved it meanwhile; their call stands
                return
            try:
                async with slots:
                    match = await self.score(
                        self.request_for(
                            posting, profile, resumes=resumes, experience=experience
                        )
                    )
            except PlanLimitError as exc:  # not the job's fault: no attempt
                self.postings.release_score_claim(posting.id)
                report.errors.append(f"score {posting.company}: {first_line(exc)}")
                return
            except Exception as exc:  # noqa: BLE001 - retried after CLAIM_TTL
                error = first_line(exc)
                self.postings.score_failed(posting.id, error, now=self.clock())
                report.failed += 1
                report.errors.append(
                    f"score {posting.company} ({posting.title}): {error}"
                )
                _LOG.warning("Scoring job %s: %s", posting.id, exc)
                return
            self.postings.score(
                posting.id,
                match.score,
                match.reasons,
                match.concerns,
                verdict=match.verdict,
                resume_id=match.resume_id or default_id,
                resume_why=match.resume_why if match.resume_id else "",
                min_score=self.min_score,
                now=self.clock(),
            )
            report.written += 1

        claimed = self.postings.claim_for_scoring(now=self.clock(), limit=limit)
        done = await asyncio.gather(
            *(score_one(posting) for posting in claimed), return_exceptions=True
        )
        for outcome in done:  # every one finished; then a bug surfaces
            if isinstance(outcome, BaseException):
                raise outcome
        report.remaining = self.postings.waiting_for_score(now=self.clock())
        return report
