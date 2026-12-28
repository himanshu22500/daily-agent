"""Today: what to do now across the job search and practice (#168).

One summary feeds the Today page (the app's home) and the Today panel beside
every page on a wide screen:

- interview rounds coming up (the next 14 days), soonest first;
- people to follow up with (due today or overdue) and companies whose next
  step is due;
- silent applications: no reply for ``stale_days`` since applying (#193),
  with the people you know there;
- practice: today's DSA problem (and whether its code passes), today's system
  design card, and how many cards per track are waiting;
- interviews at a glance (companies on the board, per column, #306) and the days left to
  the interview date, when one is set;
- what email changed in the last 48 hours (#196), each with an Undo.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from .code_practice import Attempt, CodePractice
from .design_daily import SOURCE_ID as DESIGN_SOURCE
from .dsa_daily import DAILY_SOURCE as DSA_SOURCE
from .follow_ups import Waiting, waiting_on_reply
from .job_board import STALE_DAYS, Card, build_board, silent_applications
from .job_mail import JobMailStore, MailUpdate, recent_updates
from .messages import MessageStore
from .job_search import Company, JobSearch, Person, RoundAhead
from .web_feed import WebFeed


ROUNDS_AHEAD_DAYS = 14


@dataclass(frozen=True)
class PracticeCard:
    key: str
    title: str
    attempt: Attempt | None = None


@dataclass
class TodaySummary:
    today: date
    rounds: list[RoundAhead] = field(default_factory=list)
    follow_ups: list[Person] = field(default_factory=list)
    next_steps: list[Company] = field(default_factory=list)
    dsa: PracticeCard | None = None
    design: PracticeCard | None = None
    due: dict[str, int] = field(default_factory=dict)  # track -> cards waiting
    pipeline: list[tuple[str, str, int]] = field(default_factory=list)
    days_left: int | None = None  # to the interview date
    waiting: list[Waiting] = field(default_factory=list)  # no reply yet (#179)
    silent: list[Card] = field(default_factory=list)  # applications (#193)
    from_email: list[MailUpdate] = field(default_factory=list)  # (#196)

    @property
    def to_do(self) -> int:
        """Things needing the reader today: follow-ups and next steps due,
        plus rounds today."""
        rounds_today = sum(
            1 for r in self.rounds if r.round.day == self.today.isoformat()
        )
        return len(self.follow_ups) + len(self.next_steps) + rounds_today

    @property
    def cards_due(self) -> int:
        return sum(self.due.values())

    @property
    def email_applications(self) -> int:
        """How many applications email changed (``from_email``)."""
        return len({u.company.id for u in self.from_email})


def build_today(
    today: date,
    *,
    jobs: JobSearch,
    feed: WebFeed,
    practice: CodePractice,
    interview_on: date | None = None,
    mail: MessageStore | None = None,
    zone=None,
    wait_days: int = 4,
    stale_days: int = STALE_DAYS,
    job_mail: JobMailStore | None = None,
    now: datetime | None = None,
) -> TodaySummary:
    companies = jobs.companies()
    summary = TodaySummary(
        today=today,
        rounds=jobs.rounds_ahead(today, days=ROUNDS_AHEAD_DAYS),
        follow_ups=jobs.follow_ups_due(today),
        next_steps=[
            c
            for c in companies
            if c.active and c.next_on and c.next_on <= today.isoformat()
        ],
        due=feed.prep_due(),
        pipeline=[
            (stage, name, len(cards))
            for stage, name, cards in build_board(jobs, today).columns
            if cards
        ],
        days_left=(interview_on - today).days
        if interview_on and interview_on >= today
        else None,
        silent=silent_applications(
            jobs, today, zone=zone or timezone.utc, stale_days=stale_days
        ),
    )
    if job_mail is not None:
        summary.from_email = recent_updates(
            job_mail, jobs, now=now or datetime.now(timezone.utc)
        )
    if mail is not None and zone is not None:
        summary.waiting = waiting_on_reply(
            jobs, mail, zone=zone, today=today, after_days=wait_days
        )
    latest = feed.latest_prep(DSA_SOURCE)
    if latest:
        summary.dsa = PracticeCard(*latest, attempt=practice.attempt(latest[0]))
    latest = feed.latest_prep(DESIGN_SOURCE)
    if latest:
        summary.design = PracticeCard(*latest)
    return summary
