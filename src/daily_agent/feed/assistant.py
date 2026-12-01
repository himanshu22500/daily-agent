"""The in-app assistant (#173): tell it what happened, it updates the job
search, and every change can be undone.

The reader types on any device; the message is stored in ``agent_turns``.
The Mac (the only machine with ``claude``) works through the queue in the
Ask loop (``QuestionSync``, like mock interviews): it hands Claude the whole
job search and the recent conversation (``agents/assistant_agent.py``),
applies the actions Claude returns through ``JobSearch``, and stores the reply
with the changes that actually happened. Each change keeps a snapshot of the
record from before it, so **Undo** puts it back (a created record is
removed, a deleted one comes back, with a company's rounds and log). Its
stage moves are logged as the assistant's (``job_events``, #193).

Labels for the changes are written here, from what changed, not by Claude.
"""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path

from sqlmodel import Field, SQLModel, func, select

from ..agents.assistant_agent import Action, AgentReply, AgentRequest
from ..db import create_tables, make_engine, session_scope
from .messages import CHANNELS, DRAFT, MessageError, MessageStore
from .company_research import ResearchStore
from .resume import Resumes
from .job_search import (
    ASSISTANT,
    OUTCOMES,
    ROUND_KINDS,
    STAGES,
    JobError,
    JobSearch,
)
from .story_queue import (
    DONE,
    FAILED,
    PENDING,
    WRITING,
    StoryQueue,
    SyncReport,
    aware,
    first_line,
    iso,
    now_utc,
)

_LOG = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 2000
MAX_OPEN = 10
HISTORY = 8  # earlier turns Claude sees
PER_RUN = 3

COMPANY_FIELDS = (
    "name",
    "role",
    "stage",
    "source",
    "link",
    "prep_tag",
    "notes",
    "next_step",
    "next_on",
    "applied_on",
)
ROUND_FIELDS = ("kind", "title", "at", "outcome", "notes")
PERSON_FIELDS = (
    "name",
    "title",
    "company_id",
    "contact",
    "notes",
    "follow_up_on",
    "follow_up_note",
)


class AssistantError(ValueError):
    def __init__(self, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class AgentTurnRow(SQLModel, table=True):
    __tablename__ = "agent_turns"

    id: str = Field(primary_key=True)
    text: str
    reply: str = ""
    changes: str = "[]"  # JSON list of Change dicts
    published_at: str  # when it was sent; orders the queue
    answered_at: str | None = None
    state: str = PENDING
    attempts: int = 0
    not_before: str | None = None
    claimed_at: str | None = None
    error: str = ""


@dataclass
class Change:
    kind: str  # company | round | person
    id: str
    label: str
    before: dict | None = None  # None: it was created
    deleted: bool = False
    undone: bool = False


@dataclass(frozen=True)
class Turn:
    id: str
    text: str
    reply: str
    changes: list[Change]
    asked_at: datetime
    state: str
    error: str
    retrying: bool

    @property
    def done(self) -> bool:
        return self.state == DONE

    @property
    def failed(self) -> bool:
        return self.state == FAILED

    @property
    def writing(self) -> bool:
        return self.state == WRITING

    @property
    def waiting(self) -> bool:
        return self.state in (PENDING, WRITING)


def _turn(row: AgentTurnRow) -> Turn:
    return Turn(
        id=row.id,
        text=row.text,
        reply=row.reply,
        changes=[Change(**c) for c in json.loads(row.changes or "[]")],
        asked_at=aware(row.published_at),
        state=row.state,
        error=row.error,
        retrying=row.state == PENDING and bool(row.error),
    )


class AssistantStore(StoryQueue):
    """The ``agent_turns`` table: the conversation and the Mac's queue."""

    item_row = AgentTurnRow
    item_id = "id"
    newest_first = False

    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, AgentTurnRow)

    def say(self, text: str, *, now: datetime) -> Turn:
        message = str(text or "").replace("\r\n", "\n").strip()
        if not message:
            raise AssistantError("Type something first.")
        if len(message) > MAX_MESSAGE_CHARS:
            raise AssistantError("That's too long; split it up.")
        row = AgentTurnRow(
            id="a" + secrets.token_hex(5), text=message, published_at=iso(now)
        )
        with session_scope(self._engine) as session:
            waiting = session.scalar(
                select(func.count())
                .select_from(AgentTurnRow)
                .where(AgentTurnRow.state.in_((PENDING, WRITING)))
            )
            if (waiting or 0) >= MAX_OPEN:
                raise AssistantError(
                    "The assistant still has messages to get through.", status=429
                )
            session.add(row)
        return _turn(row)

    def get(self, turn_id: str) -> Turn | None:
        with session_scope(self._engine) as session:
            row = session.get(AgentTurnRow, turn_id)
        return _turn(row) if row else None

    def recent(self, limit: int = 30) -> list[Turn]:
        """The last ``limit`` turns, oldest first."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(AgentTurnRow)
                .order_by(AgentTurnRow.published_at.desc(), AgentTurnRow.id)
                .limit(limit)
            ).all()
        return [_turn(row) for row in reversed(rows)]

    def any_waiting(self) -> bool:
        with session_scope(self._engine) as session:
            return bool(
                session.scalar(
                    select(func.count())
                    .select_from(AgentTurnRow)
                    .where(AgentTurnRow.state.in_((PENDING, WRITING)))
                )
            )

    def record(self, turn_id: str, reply: str, changes: list[Change], *, now) -> None:
        self._set(
            turn_id,
            state=DONE,
            reply=reply,
            changes=json.dumps([asdict(c) for c in changes]),
            answered_at=iso(now),
            error="",
            not_before=None,
            claimed_at=None,
        )

    def give_up(self, turn_id: str, error: str) -> None:
        self._set(
            turn_id, state=FAILED, error=error[:300], not_before=None, claimed_at=None
        )

    def set_changes(self, turn_id: str, changes: list[Change]) -> None:
        self._set(turn_id, changes=json.dumps([asdict(c) for c in changes]))


# --- applying actions ---------------------------------------------------------- #


def _pick(fields: dict[str, str], allowed: tuple[str, ...]) -> dict[str, str]:
    return {k: v for k, v in fields.items() if k in allowed}


def _changed(before: dict, after: dict, names: tuple[str, ...]) -> list[str]:
    """``stage: Applied → Interviewing`` lines for what changed."""
    words = []
    for name in names:
        old, new = str(before.get(name) or ""), str(after.get(name) or "")
        if old == new:
            continue
        if name == "stage":
            old, new = STAGES.get(old, old), STAGES.get(new, new)
        if name == "outcome":
            old, new = OUTCOMES.get(old, old), OUTCOMES.get(new, new)
        if name == "notes":
            words.append("notes updated")
        elif old:
            words.append(f"{name.replace('_', ' ')} {old} → {new or '—'}")
        else:
            words.append(f"{name.replace('_', ' ')} {new}")
    return words


class Applier:
    """Applies one reply's actions to the job search, recording each change."""

    def __init__(
        self, jobs: JobSearch, today: date, mail: MessageStore | None = None
    ) -> None:
        self.jobs = jobs
        self.mail = mail
        self.today = today
        self.created: dict[int, str] = {}  # action index -> new company id
        self.changes: list[Change] = []
        self.problems: list[str] = []

    def apply(self, actions: list[Action]) -> None:
        for index, action in enumerate(actions):
            try:
                self._one(index, action)
            except (JobError, MessageError, KeyError, ValueError) as exc:
                reason = (
                    str(exc)
                    if isinstance(exc, (JobError, MessageError))
                    else "not found"
                )
                self.problems.append(f"{action.op.replace('_', ' ')}: {reason}")

    def _company_ref(self, value: str) -> str:
        if value.startswith("$") and value[1:].isdigit():
            return self.created.get(int(value[1:]), "")
        return value

    def _one(self, index: int, a: Action) -> None:
        jobs = self.jobs
        kind = a.op.split("_", 1)[1] if "_" in a.op else ""
        if a.op == "add_company":
            company = jobs.save_company(_pick(a.fields, COMPANY_FIELDS), by=ASSISTANT)
            self.created[index] = company.id
            self.changes.append(
                Change(
                    "company",
                    company.id,
                    f"Added company {company.name} ({company.stage_label})",
                )
            )
        elif a.op == "update_company":
            before = jobs.company(a.target_id)
            if before is None:
                raise KeyError(a.target_id)
            snap = jobs.snapshot("company", before.id)
            merged = {**asdict(before), **_pick(a.fields, COMPANY_FIELDS)}
            after = jobs.save_company(merged, before.id, by=ASSISTANT)
            words = _changed(asdict(before), asdict(after), COMPANY_FIELDS)
            if words:
                self.changes.append(
                    Change(
                        "company",
                        before.id,
                        f"{before.name}: " + ", ".join(words),
                        snap,
                    )
                )
        elif a.op in ("add_round", "update_round"):
            fields = _pick(a.fields, ROUND_FIELDS)
            if a.op == "add_round":
                company_id = self._company_ref(a.company_id)
                rnd = jobs.save_round(company_id, fields)
                company = jobs.company(company_id)
                when = (
                    f" on {rnd.day}{' ' + rnd.time if rnd.time else ''}"
                    if rnd.at
                    else ""
                )
                self.changes.append(
                    Change("round", rnd.id, f"{company.name}: added {rnd.label}{when}")
                )
            else:
                before = jobs.round(a.target_id)
                if before is None:
                    raise KeyError(a.target_id)
                snap = jobs.snapshot("round", before.id)
                merged = {**asdict(before), **fields}
                after = jobs.save_round(before.company_id, merged, before.id)
                words = _changed(asdict(before), asdict(after), ROUND_FIELDS)
                company = jobs.company(before.company_id)
                if words:
                    self.changes.append(
                        Change(
                            "round",
                            before.id,
                            f"{company.name} {before.label}: " + ", ".join(words),
                            snap,
                        )
                    )
        elif a.op in ("add_person", "update_person"):
            fields = _pick(a.fields, PERSON_FIELDS)
            if a.company_id:
                fields["company_id"] = self._company_ref(a.company_id)
            if "company_id" in fields:
                fields["company_id"] = self._company_ref(fields["company_id"])
            if a.op == "add_person":
                person = jobs.save_person(fields)
                self.changes.append(
                    Change(
                        "person",
                        person.id,
                        f"Added {person.name}"
                        + self._at(person.company_id)
                        + self._fu(person),
                    )
                )
            else:
                before = jobs.person(a.target_id)
                if before is None:
                    raise KeyError(a.target_id)
                snap = jobs.snapshot("person", before.id)
                after = jobs.save_person({**asdict(before), **fields}, before.id)
                words = _changed(asdict(before), asdict(after), PERSON_FIELDS)
                if words:
                    self.changes.append(
                        Change(
                            "person",
                            before.id,
                            f"{before.name}: " + ", ".join(words),
                            snap,
                        )
                    )
        elif a.op.startswith("delete_"):
            label = {
                "company": jobs.company,
                "round": jobs.round,
                "person": jobs.person,
            }[kind](a.target_id)
            if label is None:
                raise KeyError(a.target_id)
            snap = jobs.snapshot(kind, a.target_id)
            jobs.remove(kind, a.target_id)
            name = getattr(label, "name", None) or getattr(label, "label", kind)
            self.changes.append(
                Change(kind, a.target_id, f"Deleted {kind} {name}", snap, deleted=True)
            )
        elif a.op == "draft_message":
            person = jobs.person(a.target_id)
            if person is None or self.mail is None:
                raise KeyError(a.target_id)
            channel = a.fields.get("channel", "")
            attach = a.fields.get("attach_resume", "").lower() in ("yes", "true")
            current = Resumes(self.mail.db_path).current() if attach else None
            draft = self.mail.queue(
                person.id,
                channel,
                a.fields.get("text", ""),
                subject=a.fields.get("subject", ""),
                now=datetime.now().astimezone(),
                state=DRAFT,
                resume_id=current.id if current else "",
            )
            self.changes.append(
                Change(
                    "draft",
                    draft.id,
                    f"Drafted {CHANNELS.get(channel, channel)} to {person.name} (review and send on their page)",
                )
            )
        elif a.op == "research_company":
            company = jobs.company(a.target_id)
            if company is None:
                raise KeyError(a.target_id)
            ResearchStore(self.mail.db_path if self.mail else jobs.db_path).request(
                company.id, now=datetime.now().astimezone()
            )
            self.changes.append(
                Change(
                    "research",
                    company.id,
                    f"Researching {company.name} on the web (a minute or two; see its page)",
                )
            )
        elif a.op in ("close_person", "reopen_person"):
            before = jobs.person(a.target_id)
            if before is None:
                raise KeyError(a.target_id)
            snap = jobs.snapshot("person", before.id)
            if a.op == "close_person":
                jobs.close_person(before.id, self.today, a.fields.get("reason", ""))
                after = jobs.person(before.id)
                label = f"{before.name}: inactive ({after.closed_label})"
            else:
                jobs.reopen_person(before.id)
                label = f"{before.name}: active again"
            self.changes.append(Change("person", before.id, label, snap))
        elif a.op in ("follow_up_done", "snooze_follow_up"):
            before = jobs.person(a.target_id)
            if before is None:
                raise KeyError(a.target_id)
            snap = jobs.snapshot("person", before.id)
            if a.op == "follow_up_done":
                jobs.follow_up_done(before.id, self.today)
                label = f"{before.name}: follow-up done"
            else:
                days = int(a.fields.get("days") or 3)
                jobs.snooze(before.id, self.today, days)
                label = f"{before.name}: follow-up moved {days} day{'s' if days != 1 else ''}"
            self.changes.append(Change("person", before.id, label, snap))

    def _at(self, company_id: str) -> str:
        company = self.jobs.company(company_id) if company_id else None
        return f" at {company.name}" if company else ""

    @staticmethod
    def _fu(person) -> str:
        return f", follow up {person.follow_up_on}" if person.follow_up_on else ""


def undo(
    store: AssistantStore,
    jobs: JobSearch,
    turn_id: str,
    index: int,
    mail: MessageStore | None = None,
) -> Change:
    """Undo one change of a turn."""
    turn = store.get(turn_id)
    if turn is None or not 0 <= index < len(turn.changes):
        raise AssistantError("No such change.", status=404)
    change = turn.changes[index]
    if change.undone:
        return change
    if change.kind == "research":
        pass  # nothing to take back; the brief just stays
    elif change.kind == "draft":
        if mail is not None:
            mail.discard(change.id)
    elif change.before is None:
        jobs.remove(change.kind, change.id)
    else:
        jobs.restore(change.kind, change.before)
    change.undone = True
    store.set_changes(turn_id, turn.changes)
    return change


# --- the Mac's side ----------------------------------------------------------------- #


RESUME_CHARS = 8000


def job_state(
    jobs: JobSearch,
    mail: MessageStore | None = None,
    resume_text: str = "",
    briefs: dict | None = None,
) -> dict:
    """The whole job search as Claude sees it (with each person's channels
    and the reader's resume)."""
    people = jobs.people()
    return {
        "companies": [
            {
                **{
                    k: v
                    for k, v in asdict(c).items()
                    if v and k not in ("updated_at", "created_at")
                },
                "rounds": [
                    {k: v for k, v in asdict(r).items() if v and k != "company_id"}
                    for r in jobs.rounds(c.id)
                ],
                **(
                    {
                        "research": {
                            k: (briefs[c.id].get(k) or "")[:700]
                            for k in ("overview", "tech_stack", "why_you_fit")
                        }
                    }
                    if briefs and c.id in briefs
                    else {}
                ),
            }
            for c in jobs.companies()
        ],
        "people": [
            {
                **{k: v for k, v in asdict(p).items() if v},
                **({"reach": sorted(mail.handles(p.id))} if mail is not None else {}),
            }
            for p in people
        ],
        **({"resume": resume_text[:RESUME_CHARS]} if resume_text else {}),
        "vocabulary": {
            "stages": list(STAGES),
            "round_kinds": list(ROUND_KINDS),
            "outcomes": list(OUTCOMES),
        },
    }


Agent = Callable[[AgentRequest], Awaitable[AgentReply]]


class AssistantSync:
    def __init__(
        self,
        db_path: str | Path,
        agent: Agent,
        *,
        today: Callable[[], date],
        per_run: int = PER_RUN,
        clock: Callable[[], datetime] = now_utc,
    ) -> None:
        self.store = AssistantStore(db_path)
        self.db_path = db_path
        self.jobs = JobSearch(db_path)
        self.mail = MessageStore(db_path)
        self.agent = agent
        self.today = today
        self.per_run = max(1, per_run)
        self.clock = clock

    async def run_once(self, *, limit: int | None = None) -> SyncReport:
        report = SyncReport()
        for row in self.store.ready(now=self.clock(), limit=limit or self.per_run):
            await self._answer(row, report)
        report.remaining = self.store.ready_count(now=self.clock())
        return report

    async def _answer(self, row: AgentTurnRow, report: SyncReport) -> None:
        if not self.store.claim(row.id, now=self.clock()):
            return
        earlier = [
            t for t in self.store.recent(HISTORY + 1) if t.id != row.id and t.done
        ]
        request = AgentRequest(
            message=row.text,
            today=self.today().isoformat(),
            state=job_state(
                self.jobs,
                self.mail,
                (current.text if (current := Resumes(self.db_path).current()) else ""),
                ResearchStore(self.db_path).briefs(),
            ),
            conversation=[(t.text, t.reply) for t in earlier[-HISTORY:]],
        )
        try:
            answer = await self.agent(request)
        except Exception as exc:  # noqa: BLE001 - retried later
            error = first_line(exc)
            if self.store.fail_attempt(row.id, error, now=self.clock()):
                report.failed += 1
            report.errors.append(f"assistant: {error}")
            _LOG.warning("Assistant turn %s: %s", row.id, error)
            return
        applier = Applier(self.jobs, self.today(), self.mail)
        applier.apply(answer.actions)
        reply = answer.reply
        if applier.problems:
            reply += "\n\nCouldn't do: " + "; ".join(applier.problems)
        self.store.record(row.id, reply, applier.changes, now=self.clock())
        report.written += 1
