"""The job pipeline's background loops on the Mac (#259).

The Ask loop (``QuestionSync``) answers questions and runs mock interviews,
the assistant, company research and messages. The job pipeline runs beside
it in loops of its own, so a tailored resume build (several Claude calls,
minutes) never holds up an answer, and scoring never waits behind tailoring:

- ``jobs``: find jobs and score them (``JobSync``, a few scored at once);
- ``resumes``: approved jobs' resumes, in this order: decide (``ResumePrep``),
  plan (``TailorSync``), build what's planned (``ResumePrep.advance``), then
  write and save drafts (``DraftSync``, also "Save to my resumes folder");
- ``applying``: applications on Greenhouse / Lever / Ashby (``ApplySync``),
  on Naukri and Instahyre (``PortalApply``), and the mail that moves them on
  (``JobMailSync``);
- ``quick``: what the reader expects at once, never behind a resume build or
  an application pass: starting Apply in my Chrome runs (``ChromeApply``; the
  run goes on in the background) and "Save to my resumes folder"
  (``DraftSync.run_exports``; no Claude). The resume loop copies to the folder
  too; a copy is claimed once, so it's done by whichever loop gets it first.

The web app runs each one with ``sync_forever`` and wakes the right one when
the reader acts (``create_app``, ``job_loops``). Like the Ask loop they only
run where ``claude`` is installed (#114). They all share the Claude plan:
when its limit is hit, every Claude call fails fast until the reset
(``agents/claude_code.PLAN_GATE``) and claimed work goes back uncounted.
The Naukri / Instahyre sources and applies share one browser profile, so
they take turns opening it (``sources/browser_lock``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .story_queue import SyncReport, Syncer

JOBS, RESUMES, APPLYING, QUICK = "jobs", "resumes", "applying", "quick"
LOOPS = (JOBS, RESUMES, APPLYING, QUICK)


def _add(report: SyncReport, part: SyncReport, *, remaining: bool = False) -> None:
    report.written += part.written
    report.failed += part.failed
    report.queued += part.queued
    report.errors.extend(part.errors)
    if remaining:
        report.remaining += part.remaining


@dataclass
class ResumeWork:
    """Approved jobs' resumes: decide, plan, build, save (in that order)."""

    resume_prep: Any = None  # ResumePrep (#233)
    tailor: Any = None  # TailorSync (#216)
    drafts: Any = None  # DraftSync (#220)

    async def run_once(self) -> SyncReport:
        report = SyncReport()
        if self.resume_prep is not None:  # before tailoring: it asks for plans
            _add(report, await self.resume_prep.run_once())
        if self.tailor is not None:
            _add(report, await self.tailor.run_once())
        if self.resume_prep is not None:  # a plan just made is built this pass
            self.resume_prep.advance()
        if self.drafts is not None:
            _add(report, await self.drafts.run_once())
        return report


@dataclass
class ApplyWork:
    """Applications sent from the Mac, and the mail about them."""

    apply: Any = None  # ApplySync (#197)
    portal_apply: list = field(default_factory=list)  # Instahyre, Naukri
    job_mail: Any = None  # JobMailSync (#196)

    async def run_once(self) -> SyncReport:
        report = SyncReport()
        if self.apply is not None:
            _add(report, await self.apply.run_once())
        for site in self.portal_apply:
            _add(report, await site.run_once())
        if self.job_mail is not None:
            _add(report, await self.job_mail.run_once(), remaining=True)
        return report


@dataclass
class QuickWork:
    """What starts at once: Apply in my Chrome runs, folder copies."""

    chrome_apply: Any = None  # ChromeApply (#243)
    drafts: Any = None  # DraftSync (#220): only its folder copies (#228)

    async def run_once(self) -> SyncReport:
        report = SyncReport()
        if self.chrome_apply is not None:  # starts a run; it goes on alone
            started = await self.chrome_apply.run_once()
            report.failed += started.failed
            report.queued += started.queued
        if self.drafts is not None:
            _add(report, await self.drafts.run_exports())
        return report


@dataclass
class JobLoops:
    """The job pipeline's loops; a stage left ``None`` doesn't run."""

    jobs: Syncer | None = None  # JobSync (#192)
    resumes: ResumeWork | None = None
    applying: ApplyWork | None = None
    quick: QuickWork | None = None

    def loops(self) -> list[tuple[str, Syncer]]:
        """``(stage, sync)`` for each loop to run."""
        stages = (
            (JOBS, self.jobs),
            (RESUMES, self.resumes),
            (APPLYING, self.applying),
            (QUICK, self.quick),
        )
        return [(name, sync) for name, sync in stages if sync is not None]

    async def run_once(self) -> SyncReport:
        """One pass of every stage in turn (a one-off run, not the web app)."""
        report = SyncReport()
        for name, sync in self.loops():
            _add(report, await sync.run_once(), remaining=name == JOBS)
        return report
