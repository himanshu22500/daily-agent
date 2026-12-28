"""The applications board (#193): the companies you're interviewing with, each
with its stage and next step.

- **On the board** (#306): only companies that went past the application: in
  Screening, Interviewing or Offer, or with a round (an online test or AI
  screening counts; it shows under Screening while the stage is still
  Applied). Most applications never get that far, so Applied and Wishlist are
  only counted there (``Board.applied``, ``Board.wishlist``); the list view
  has every company. A closed company shows if it had got that far.
- **Cards**: one per company, in its stage's column, with the role, where it
  came from, how long ago you applied, the next step and its date, and the
  latest thing in its log (``job_events``).
- **Silent applications**: still in Applied with nothing logged for
  ``stale_days`` (``DAILY_AGENT_STALE_APPLICATION_DAYS``, off by default) since you
  applied. The clock starts on the applied date (else the day it moved into
  Applied, else the day it was added) and restarts with any later event
  except adding it or moving it into Applied: a note, a round, a move out
  and back. Asking the assistant for a follow-up logs a note, so it comes
  back after another ``stale_days`` of silence.
- **Funnel**: per source ("Referral (Ankit)" counts as Referral; blank is
  Other), how many applications went out, got a reply (moved past Applied, so
  a rejection straight from Applied isn't one), reached interviews, and got
  an offer. Each application counts at the furthest stage its log shows, so
  one rejected after the onsite still counts as interviewing.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone, tzinfo

from .job_search import (
    ACTIVE,
    APPLIED,
    CANCELLED,
    CLOSED,
    CREATED,
    FAILED,
    INTERVIEWING,
    OFFER,
    REJECTED,
    SCREENING,
    STAGES,
    WISHLIST,
    Company,
    Event,
    JobSearch,
    Person,
    Round,
)

STALE_DAYS = 14
OTHER = "Other"
COLUMNS = (SCREENING, INTERVIEWING, OFFER)  # the board's, in order (#306)
_RANK = {stage: n for n, stage in enumerate(ACTIVE)}


@dataclass(frozen=True)
class Card:
    company: Company
    applied_on: str = ""  # YYYY-MM-DD, when the application went out
    applied_days: int | None = None
    last: Event | None = None  # the latest event that still stands
    silent_days: int | None = None  # set while it's a silent application
    people: tuple[Person, ...] = ()  # who you know there
    # The test or screening that put it on the board while still Applied.
    round: Round | None = None

    @property
    def silent(self) -> bool:
        return self.silent_days is not None

    @property
    def applied_ago(self) -> str:
        n = self.applied_days
        if n is None or n < 0:
            return ""
        return "today" if n == 0 else "yesterday" if n == 1 else f"{n} days ago"


@dataclass(frozen=True)
class FunnelRow:
    source: str
    applied: int = 0
    replied: int = 0
    interviewing: int = 0
    offers: int = 0

    @property
    def reply_rate(self) -> int:
        return round(100 * self.replied / self.applied) if self.applied else 0


@dataclass(frozen=True)
class Board:
    columns: list[tuple[str, str, list[Card]]]  # the live stages, in order
    closed: list[tuple[str, str, list[Card]]]  # Rejected, Withdrawn
    funnel: list[FunnelRow]
    total: FunnelRow | None  # across sources, when there's more than one
    applied: int = 0  # applied, nothing scheduled: not on the board
    wishlist: int = 0

    @property
    def silent(self) -> list[Card]:
        cards = [card for _, _, cards in self.columns for card in cards]
        return _longest_first([card for card in cards if card.silent])

    @property
    def live_count(self) -> int:
        return sum(len(cards) for _, _, cards in self.columns)

    @property
    def closed_count(self) -> int:
        return sum(len(cards) for _, _, cards in self.closed)


def _local_day(moment: str, zone: tzinfo) -> date | None:
    try:
        when = datetime.fromisoformat(moment)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(zone).date()


def applied_day(company: Company, events: list[Event], zone: tzinfo) -> date | None:
    """When the application went out: the applied date, else the day it last
    moved into Applied, else (still in Applied) the day it was added."""
    if company.applied_on:
        return date.fromisoformat(company.applied_on)
    for event in events:  # newest first
        if not event.undone and event.to_stage == APPLIED:
            return _local_day(event.at, zone)
    if company.stage == APPLIED and company.created_at:
        return _local_day(company.created_at, zone)
    return None


def silent_days(
    company: Company,
    events: list[Event],
    today: date,
    *,
    zone: tzinfo,
    stale_days: int = STALE_DAYS,
) -> int | None:
    """Days without a sign of life, for an application in Applied that has
    been silent for ``stale_days`` or more; None otherwise (0 turns it off)."""
    if company.stage != APPLIED or stale_days <= 0:
        return None
    start = applied_day(company, events, zone)
    if start is None:
        return None
    since = max(
        [start]
        + [
            day
            for e in events
            if not e.undone and e.kind != CREATED and e.to_stage != APPLIED
            if (day := _local_day(e.at, zone))
        ]
    )
    days = (today - since).days
    return days if days >= stale_days else None


def card(
    company: Company,
    events: list[Event],
    today: date,
    *,
    zone: tzinfo,
    stale_days: int = STALE_DAYS,
    people: tuple[Person, ...] = (),
) -> Card:
    """One application, from its log (``events``, newest first)."""
    applied = applied_day(company, events, zone) if company.stage != WISHLIST else None
    return Card(
        company,
        applied_on=applied.isoformat() if applied else "",
        applied_days=(today - applied).days if applied else None,
        last=next((e for e in events if not e.undone), None),
        silent_days=silent_days(
            company, events, today, zone=zone, stale_days=stale_days
        ),
        people=people,
    )


def source_label(source: str) -> str:
    """``Referral (Ankit)`` -> ``Referral``; a blank source is Other."""
    return " ".join(source.split("(", 1)[0].split()) or OTHER


def furthest(company: Company, events: list[Event]) -> int:
    """How far an application got, as an index into ACTIVE; -1 if it never
    went out. A rejection means it was at least applied to."""
    stages = [company.stage] + [
        stage for e in events if not e.undone for stage in (e.from_stage, e.to_stage)
    ]
    rank = max((_RANK[s] for s in stages if s in _RANK), default=-1)
    if company.applied_on or company.stage == REJECTED:
        rank = max(rank, _RANK[APPLIED])
    return rank


def funnel(
    companies: list[Company], history: dict[str, list[Event]]
) -> tuple[list[FunnelRow], FunnelRow | None]:
    """Applied, replied, interviewing and offers per source (most
    applications first, Other last), and the total across sources."""
    counts: dict[str, list[int]] = {}
    spellings: dict[str, Counter] = {}  # "LinkedIn", "linkedin": one source
    for company in companies:
        rank = furthest(company, history.get(company.id, []))
        if rank < _RANK[APPLIED]:
            continue
        name = source_label(company.source)
        spellings.setdefault(name.lower(), Counter())[name] += 1
        row = counts.setdefault(name.lower(), [0, 0, 0, 0])
        for n, stage in enumerate((APPLIED, SCREENING, INTERVIEWING, OFFER)):
            row[n] += rank >= _RANK[stage]

    def shown(key: str) -> str:  # the most used spelling, capitalised first
        return max(spellings[key].items(), key=lambda s: (s[1], s[0][:1].isupper()))[0]

    rows = sorted(
        (FunnelRow(shown(key), *row) for key, row in counts.items()),
        key=lambda r: (r.source == OTHER, -r.applied, r.source.lower()),
    )
    total = (
        FunnelRow("All", *(sum(column) for column in zip(*counts.values())))
        if len(rows) > 1
        else None
    )
    return rows, total


def board_column(
    company: Company, events: list[Event], rounds: list[Round]
) -> str | None:
    """The board column a company is in; None when it isn't on the board: it
    never got past the application (#306)."""
    stage = company.stage
    if stage in COLUMNS:
        return stage
    if stage in CLOSED:
        got_there = furthest(company, events) >= _RANK[SCREENING] or any(
            r.outcome != CANCELLED for r in rounds
        )
        return stage if got_there else None
    # Wishlist or Applied, with a round still in play.
    return SCREENING if round_in_play(rounds) else None


def round_in_play(rounds: list[Round]) -> Round | None:
    """The first round that wasn't failed or called off."""
    return next((r for r in rounds if r.outcome not in (CANCELLED, FAILED)), None)


def build_board(
    jobs: JobSearch,
    today: date,
    *,
    zone: tzinfo = timezone.utc,
    stale_days: int = STALE_DAYS,
) -> Board:
    companies = jobs.companies()
    history = jobs.history()
    rounds = jobs.rounds_by_company()
    placed: dict[str | None, list[Card]] = {}
    for c in companies:
        events = history.get(c.id, [])
        mine = rounds.get(c.id, [])
        where = board_column(c, events, mine)
        made = card(c, events, today, zone=zone, stale_days=stale_days)
        if where == SCREENING and c.stage != SCREENING:
            made = replace(made, round=round_in_play(mine))
        placed.setdefault(where, []).append(made)

    def column(stage: str) -> tuple[str, str, list[Card]]:
        return stage, STAGES[stage], placed.get(stage, [])

    def left_out(stage: str) -> int:
        return sum(k.company.stage == stage for k in placed.get(None, []))

    rows, total = funnel(companies, history)
    return Board(
        columns=[column(stage) for stage in COLUMNS],
        closed=[column(stage) for stage in CLOSED],
        funnel=rows,
        total=total,
        applied=left_out(APPLIED),
        wishlist=left_out(WISHLIST),
    )


def silent_applications(
    jobs: JobSearch,
    today: date,
    *,
    zone: tzinfo = timezone.utc,
    stale_days: int = STALE_DAYS,
) -> list[Card]:
    """Silent applications, longest silence first, with the people you know
    at each."""
    applied = [c for c in jobs.companies() if c.stage == APPLIED]
    if not applied or stale_days <= 0:
        return []
    history = jobs.history([c.id for c in applied])
    people: dict[str, list[Person]] = {}
    for person in jobs.people():
        people.setdefault(person.company_id, []).append(person)
    found = []
    for company in applied:
        events = history.get(company.id, [])
        if silent_days(company, events, today, zone=zone, stale_days=stale_days):
            found.append(
                card(
                    company,
                    events,
                    today,
                    zone=zone,
                    stale_days=stale_days,
                    people=tuple(people.get(company.id, [])),
                )
            )
    return _longest_first(found)


def _longest_first(cards: list[Card]) -> list[Card]:
    return sorted(cards, key=lambda k: (-(k.silent_days or 0), k.company.name.lower()))


def follow_up_request(application: Card) -> str:
    """What "Draft a follow-up" asks the assistant (like "Draft a nudge",
    #179: the assistant drafts it, you send it from the person's page)."""
    c = application.company
    text = f"Draft a short, polite follow-up on my application to {c.name}" + (
        f" ({c.role})" if c.role else ""
    )
    days = application.silent_days or application.applied_days
    if application.applied_on:
        text += f": I applied on {application.applied_on}"
        text += f" and haven't heard back in {days} days." if days else "."
    else:
        text += ": I haven't heard back."
    if application.people:
        names = ", ".join(
            p.name + (f" ({p.title})" if p.title else "") for p in application.people
        )
        text += f" Send it to the best person I know there: {names}."
    else:
        text += (
            " I don't know anyone there yet, so write it for their recruiting team"
            " and tell me where to send it."
        )
    return text
