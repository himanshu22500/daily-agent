"""Jobs applied to on the job site itself, by the Mac: Instahyre (#238) and
Naukri (#240).

Both sites send the resume on the reader's profile there, so such a job's
resume can't be picked or tailored. Those jobs skip Matches, Resume and Ready
to apply (``Posting.applies_on_site``). A Naukri job that sends applicants to
the company's own site isn't one of them: it goes through the catalogue.

In the applying loop on the Mac (``JobLoops.applying``), ``InstahyreApply``
and ``NaukriApply`` each take their site's jobs that:

- Claude scored at least ``min_score``, or
- the reader approved (or that are ready) anyway.

Each one opens the job's page in the logged-in jobs browser (``job_portals``)
and applies with the reader's own button: Instahyre's **Apply now**
(``job_portals.instahyre_apply``), or Naukri's **Apply**, answering the
recruiter's questions it may ask (``naukri_apply``). Then it checks the site
has the job as applied.

- Applied, or already applied there → ``mark_applied``: Applied tab and
  Companies.
- The reader said Not interested there, or the job closed → skipped, with
  why.
- A Naukri job that turns out to go to the company's site → its link is kept
  and it shows in the catalogue like any other job.
- No button, the site didn't take it, or it asks something only the reader
  can answer → ``failed``: "Couldn't apply" with why, under Ready to apply.
  **Try again** there (after answering in the job profile's answers bank, say)
  puts it back in the queue.
- Signed out or refused → the source's error says so (/jobs shows it). Nothing
  is tried again on that site until the reader logs in again.

Limits:
- At most ``per_run`` jobs per pass and ``per_day`` per site per local day, a
  few seconds apart.
- A job that keeps erroring is handed back after ``MAX_TRIES``. When the
  Claude plan's limit is hit (``PlanLimitError``, #259) the site waits until
  it resets, and no try is counted.
- ``DAILY_AGENT_INSTAHYRE_APPLY=false`` / ``DAILY_AGENT_NAUKRI_APPLY=false``
  turns a site off. Its jobs then wait, counted on /jobs.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path

from ..agents.application_writer import Proposal, WriteRequest
from ..agents.claude_code import PlanLimitError
from ..feed.application_notes import ApplicationNotes
from ..feed.job_applications import FormField
from ..feed.job_postings import (
    APPLIED as STATE_APPLIED,
)
from ..feed.job_postings import (
    APPROVED,
    READY,
    SCORED,
    JobPostings,
    Posting,
    source_label,
)
from ..feed.job_profile import JobProfile
from ..feed.job_search import JobSearch
from ..feed.resume import Resumes
from ..feed.story_queue import SyncReport, first_line, now_utc
from .job_portals import (
    ALREADY,
    APPLIED,
    CLOSED,
    COMPANY_SITE,
    DECLINED,
    FAILED,
    INSTAHYRE,
    NAUKRI,
    NEEDS_YOU,
    WOULD_APPLY,
    Attempt,
    Browser,
    BrowserFactory,
    PortalStopped,
    chrome,
    instahyre_apply,
    stopped,
)
from .naukri_apply import naukri_apply

_LOG = logging.getLogger(__name__)

PER_RUN = 3
PER_DAY = 10
PAUSE = (5.0, 10.0)  # seconds between applications
MAX_TRIES = 3  # errors (not outcomes) before a job is handed back
TROUBLE_WAIT = timedelta(minutes=30)  # after the browser itself failed

Writer = Callable[[WriteRequest], Awaitable[dict[str, Proposal]]]


@dataclass(frozen=True)
class Tried:
    posting: Posting
    attempt: Attempt


class PortalApply:
    """Applies to one site's waiting jobs on that site (see the module docs).
    ``InstahyreApply`` and ``NaukriApply`` say how one job is applied to."""

    site = ""

    def __init__(
        self,
        db_path: str | Path,
        *,
        browser: BrowserFactory | None = None,
        min_score: int = 60,
        per_run: int = PER_RUN,
        per_day: int = PER_DAY,
        zone: tzinfo = timezone.utc,
        pause: tuple[float, float] = PAUSE,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], datetime] = now_utc,
    ) -> None:
        self.postings = JobPostings(db_path)
        self.jobs = JobSearch(db_path)
        self.notes = ApplicationNotes(db_path)  # what was answered, for interviews
        self.browser = browser or chrome()
        self.min_score = min_score
        self.per_run = max(1, per_run)
        self.per_day = max(0, per_day)
        self.zone = zone
        self.pause = pause
        self.sleep = sleep
        self.clock = clock
        self.tried: list[Tried] = []  # the last run's, for the CLI
        self._errors: dict[str, int] = {}
        self._quiet_until: datetime | None = None

    @property
    def label(self) -> str:
        return source_label(self.site)

    async def attempt(
        self, browser: Browser, posting: Posting, *, dry_run: bool
    ) -> Attempt:
        """Apply to one job; raises ``PortalStopped`` when signed out or
        refused."""
        raise NotImplementedError

    # --- what's waiting -------------------------------------------------------- #
    def waiting(self) -> list[Posting]:
        """This site's jobs to apply to, best score first."""
        return [
            p
            for p in self.postings.by_state(SCORED, APPROVED, READY, best_first=True)
            if p.source == self.site
            and p.applies_on_site
            and (p.state != SCORED or (p.score or 0) >= self.min_score)
        ]

    def applied_today(self) -> int:
        """This site's jobs that became applied since local midnight."""
        local = self.clock().astimezone(self.zone)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        return sum(
            1
            for p in self.postings.by_state(STATE_APPLIED)
            if p.source == self.site and p.updated_at >= midnight
        )

    def _signed_out(self) -> bool:
        state = self.postings.source_state(self.site)
        return state is not None and stopped(self.site, state.last_error)

    def _today(self) -> date:
        return self.clock().astimezone(self.zone).date()

    # --- a pass --------------------------------------------------------------- #
    async def run_once(
        self, *, limit: int | None = None, dry_run: bool = False
    ) -> SyncReport:
        """Apply to up to ``limit`` (default ``per_run``) waiting jobs, within
        today's limit. ``written`` counts jobs applied (or found applied),
        ``remaining`` jobs still waiting. With ``dry_run`` nothing is clicked
        or changed: each job's page is only checked for its Apply button."""
        report = SyncReport()
        self.tried = []
        now = self.clock()
        if self._quiet_until is not None and now < self._quiet_until and not dry_run:
            return report
        if self._signed_out():
            return report  # /jobs already says to log in again
        waiting = self.waiting()
        report.remaining = len(waiting)
        room = limit or self.per_run
        if not dry_run:
            room = min(room, self.per_day - self.applied_today())
        if not waiting or room <= 0:
            return report
        try:
            async with self.browser() as browser:
                for number, posting in enumerate(waiting[:room]):
                    if number:
                        await self.sleep(random.uniform(*self.pause))
                    report.checked += 1
                    try:
                        attempt = await self.attempt(browser, posting, dry_run=dry_run)
                    except PortalStopped as exc:
                        report.errors.append(f"{self.site}: {exc}")
                        # The same fact the source would find: /jobs shows it,
                        # and nothing is tried until the reader logs in again.
                        self.postings.record_check(
                            self.site, now=self.clock(), error=str(exc)
                        )
                        break
                    except PlanLimitError as exc:  # wait for the reset; no try
                        report.errors.append(f"{self.site}: {first_line(exc)}")
                        self._quiet_until = exc.resets_at
                        break
                    except Exception as exc:  # noqa: BLE001 - this job; others wait
                        self._errored(posting, exc, report)
                        break
                    self.tried.append(Tried(posting, attempt))
                    if not dry_run:
                        self._settle(posting, attempt, report)
        except Exception as exc:  # noqa: BLE001 - the browser didn't open
            report.errors.append(f"{self.site} apply: {first_line(exc)}")
            self._quiet_until = self.clock() + TROUBLE_WAIT
            _LOG.warning("%s apply: %s", self.label, exc)
        report.remaining = len(self.waiting())
        return report

    def _errored(self, posting: Posting, exc: Exception, report: SyncReport) -> None:
        """An error (not an outcome) on one job: tried again later, handed
        back after ``MAX_TRIES``."""
        why = first_line(exc)
        report.failed += 1
        report.errors.append(f"{self.site}: {posting.company}: {why}")
        self._quiet_until = self.clock() + TROUBLE_WAIT
        tries = self._errors[posting.id] = self._errors.get(posting.id, 0) + 1
        if tries >= MAX_TRIES:
            self.postings.mark_failed(
                posting.id, f"Couldn't apply on {self.label}: {why}"
            )
            self._errors.pop(posting.id, None)

    def _settle(self, posting: Posting, attempt: Attempt, report: SyncReport) -> None:
        """Move the job on according to how applying went."""
        now = self.clock()
        if attempt.outcome in (APPLIED, ALREADY):
            self.postings.mark_applied(
                posting.id, self.jobs, today=self._today(), now=now
            )
            self.notes.applied(
                posting.id, attempt.answers, self.label, today=self._today()
            )
            report.written += 1
            _LOG.info(
                "%s: applied to %s (%s)%s",
                self.label,
                posting.company,
                posting.title,
                f"; {attempt.why}" if attempt.why else "",
            )
        elif attempt.outcome in (DECLINED, CLOSED):
            self.postings.skip(posting.id, attempt.why, now=now)
        elif attempt.outcome == COMPANY_SITE:
            # Back to the catalogue, where a tailored resume can be sent.
            self.postings.set_apply_link(posting.id, attempt.link, now=now)
        elif attempt.outcome in (FAILED, NEEDS_YOU):
            self.postings.mark_failed(posting.id, attempt.why, now=now)
            report.failed += 1
        elif attempt.outcome != WOULD_APPLY:  # pragma: no cover - a new outcome
            raise ValueError(f"Unknown outcome {attempt.outcome!r}")


class InstahyreApply(PortalApply):
    """Instahyre's Apply now (#238)."""

    site = INSTAHYRE

    async def attempt(
        self, browser: Browser, posting: Posting, *, dry_run: bool
    ) -> Attempt:
        return await instahyre_apply(
            browser, posting.external_id, posting.url, dry_run=dry_run
        )


class NaukriApply(PortalApply):
    """Naukri's Apply, and the recruiter's questions it may ask (#240):
    ``write`` (Claude) answers them from the job profile and the resume."""

    site = NAUKRI

    def __init__(
        self, db_path: str | Path, *, write: Writer | None = None, **kw
    ) -> None:
        super().__init__(db_path, **kw)
        self.write = write
        self.profiles = JobProfile(db_path)
        self.resumes = Resumes(db_path)

    async def attempt(
        self, browser: Browser, posting: Posting, *, dry_run: bool
    ) -> Attempt:
        async def answer(fields: list[FormField]) -> dict[str, Proposal]:
            return await self._answer(posting, fields)

        return await naukri_apply(
            browser,
            posting.external_id,
            posting.url,
            answer=answer if self.write is not None else None,
            dry_run=dry_run,
        )

    async def _answer(
        self, posting: Posting, fields: list[FormField]
    ) -> dict[str, Proposal]:
        resume = self.resumes.for_job(posting.resume_id)
        return await self.write(
            WriteRequest(
                company=posting.company,
                title=posting.title,
                fields=fields,
                location=posting.location,
                description=posting.description,
                url=posting.url,
                profile=self.profiles.get().for_applying(),
                resume=resume.text if resume else "",
                today=self._today().isoformat(),
            )
        )
