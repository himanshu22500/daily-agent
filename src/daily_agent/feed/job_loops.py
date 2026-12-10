"""The job pipeline's background loops on the Mac (#259).

The Ask loop (``QuestionSync``) answers questions and runs mock interviews,
the assistant, company research and messages. The job pipeline runs beside
it in loops of its own, so an application pass (minutes) never holds up an
answer, and scoring never waits behind applying:

- ``jobs``: find jobs and score them (``JobSync``, a few scored at once);
- ``applying``: applications on Greenhouse / Lever / Ashby (``ApplySync``)
  and the mail that moves them on (``JobMailSync``);
- ``quick``: what the reader expects at once, never behind an application
  pass: starting Apply in my Chrome runs (``ChromeApply``; the run goes on
  in the background).

Resumes aren't tailored any more (#283): each job is sent one of the
reader's resumes, picked by the language the post asks for
(``feed/resume.pick_resume``), so there is no resume loop.

The web app runs each one with ``sync_forever`` and wakes the right one when
the reader acts (``create_app``, ``job_loops``). Like the Ask loop they only
run where ``claude`` is installed (#114). They all share the Claude plan:
when its limit is hit, every Claude call fails fast until the reset
(``agents/claude_code.PLAN_GATE``) and claimed work goes back uncounted.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .story_queue import SyncReport, Syncer

JOBS, APPLYING, QUICK = "jobs", "applying", "quick"
LOOPS = (JOBS, APPLYING, QUICK)


def _add(report: SyncReport, part: SyncReport, *, remaining: bool = False) -> None:
    report.written += part.written
    report.failed += part.failed
    report.queued += part.queued
    report.errors.extend(part.errors)
    if remaining:
        report.remaining += part.remaining


@dataclass
class ApplyWork:
    """Applications sent from the Mac, and the mail about them."""

    apply: Any = None  # ApplySync (#197)
    job_mail: Any = None  # JobMailSync (#196)

    async def run_once(self) -> SyncReport:
        report = SyncReport()
        if self.apply is not None:
            _add(report, await self.apply.run_once())
        if self.job_mail is not None:
            _add(report, await self.job_mail.run_once(), remaining=True)
        return report


@dataclass
class QuickWork:
    """What starts at once: Apply in my Chrome runs."""

    chrome_apply: Any = None  # ChromeApply (#243)

    async def run_once(self) -> SyncReport:
        report = SyncReport()
        if self.chrome_apply is not None:  # starts a run; it goes on alone
            started = await self.chrome_apply.run_once()
            report.failed += started.failed
            report.queued += started.queued
        return report


@dataclass
class JobLoops:
    """The job pipeline's loops; a stage left ``None`` doesn't run."""

    jobs: Syncer | None = None  # JobSync (#192)
    applying: ApplyWork | None = None
    quick: QuickWork | None = None

    def loops(self) -> list[tuple[str, Syncer]]:
        """``(stage, sync)`` for each loop to run."""
        stages = (
            (JOBS, self.jobs),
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
