"""Company research, asked for in the app and done on the Mac (#187).

**Research** on a company page (or the assistant's ``research_company``)
stores a request in ``company_research``. The Mac's Ask loop picks it up,
has Claude search the web (``agents/company_researcher.py``) with the
company, the role and the reader's resume, and stores the brief. The company
page shows it with its sources; the assistant reads its overview and "why
you fit" when drafting outreach. Asking again refreshes it.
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

from ..agents.company_researcher import ResearchRequest
from ..db import create_tables, make_engine, session_scope
from .job_search import JobSearch
from .resume import Resumes
from .story_queue import SyncReport, aware, first_line, iso, now_utc

_LOG = logging.getLogger(__name__)

PENDING, RUNNING, DONE, FAILED = "pending", "running", "done", "failed"
CLAIM_TTL = timedelta(minutes=20)


class ResearchRow(SQLModel, table=True):
    __tablename__ = "company_research"

    company_id: str = Field(primary_key=True)
    data: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    state: str = PENDING
    requested_at: str
    claimed_at: str | None = None
    finished_at: str | None = None
    error: str = ""


@dataclass(frozen=True)
class Research:
    company_id: str
    brief: dict  # sections and sources ({} until the first one is done)
    state: str
    finished_at: datetime | None
    error: str

    @property
    def waiting(self) -> bool:
        return self.state in (PENDING, RUNNING)


def _research(row: ResearchRow) -> Research:
    return Research(
        row.company_id,
        json.loads(row.data) if row.data else {},
        row.state,
        aware(row.finished_at) if row.finished_at else None,
        row.error,
    )


class ResearchStore:
    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, ResearchRow)

    def request(self, company_id: str, *, now: datetime) -> None:
        """Ask for (fresh) research; an earlier brief stays until it's done."""
        with session_scope(self._engine) as session:
            row = session.get(ResearchRow, company_id)
            if row is None:
                row = ResearchRow(company_id=company_id, requested_at=iso(now))
            elif row.state in (PENDING, RUNNING):
                return
            row.state, row.requested_at, row.error, row.claimed_at = (
                PENDING,
                iso(now),
                "",
                None,
            )
            session.add(row)

    def get(self, company_id: str) -> Research | None:
        with session_scope(self._engine) as session:
            row = session.get(ResearchRow, company_id)
        return _research(row) if row else None

    def briefs(self) -> dict[str, dict]:
        """``{company_id: brief}`` for every company researched."""
        with session_scope(self._engine) as session:
            rows = session.exec(select(ResearchRow).where(ResearchRow.data != "")).all()
        return {row.company_id: json.loads(row.data) for row in rows}

    def claim(self, *, now: datetime, limit: int = 2) -> list[str]:
        stale = iso(now - CLAIM_TTL)
        won = []
        with session_scope(self._engine) as session:
            ids = session.exec(
                select(ResearchRow.company_id)
                .where(
                    (ResearchRow.state == PENDING)
                    | (
                        (ResearchRow.state == RUNNING)
                        & (ResearchRow.claimed_at < stale)
                    )
                )
                .order_by(ResearchRow.requested_at)
                .limit(limit)
            ).all()
        for company_id in ids:
            with session_scope(self._engine) as session:
                got = session.execute(
                    update(ResearchRow)
                    .where(ResearchRow.company_id == company_id)
                    .where(
                        (ResearchRow.state == PENDING)
                        | (
                            (ResearchRow.state == RUNNING)
                            & (ResearchRow.claimed_at < stale)
                        )
                    )
                    .values(state=RUNNING, claimed_at=iso(now))
                    .returning(ResearchRow.company_id)
                ).first()
            if got is not None:
                won.append(company_id)
        return won

    def finish(self, company_id: str, brief: dict, *, now: datetime) -> None:
        with session_scope(self._engine) as session:
            session.execute(
                update(ResearchRow)
                .where(ResearchRow.company_id == company_id)
                .values(
                    state=DONE, data=json.dumps(brief), finished_at=iso(now), error=""
                )
            )

    def fail(self, company_id: str, error: str, *, now: datetime) -> None:
        with session_scope(self._engine) as session:
            session.execute(
                update(ResearchRow)
                .where(ResearchRow.company_id == company_id)
                .values(state=FAILED, error=error[:300], finished_at=iso(now))
            )


Researcher = Callable[[ResearchRequest], Awaitable[dict]]


class ResearchSync:
    """Does the research that's been asked for (on the Mac)."""

    def __init__(
        self,
        db_path,
        research: Researcher,
        *,
        today: Callable[[], date],
        clock: Callable[[], datetime] = now_utc,
    ) -> None:
        self.store = ResearchStore(db_path)
        self.jobs = JobSearch(db_path)
        self.resumes = Resumes(db_path)
        self.research = research
        self.today = today
        self.clock = clock

    async def run_once(self, *, limit: int | None = None) -> SyncReport:
        report = SyncReport()
        for company_id in self.store.claim(now=self.clock(), limit=limit or 2):
            company = self.jobs.company(company_id)
            if company is None:
                self.store.fail(company_id, "the company was deleted", now=self.clock())
                continue
            current = self.resumes.current()
            try:
                brief = await self.research(
                    ResearchRequest(
                        company=company.name,
                        role=company.role,
                        link=company.link,
                        notes=company.notes,
                        resume=current.text if current else "",
                        today=self.today().isoformat(),
                    )
                )
            except Exception as exc:  # noqa: BLE001 - shown on the page; ask again
                self.store.fail(company_id, first_line(exc), now=self.clock())
                report.failed += 1
                report.errors.append(f"research {company.name}: {first_line(exc)}")
                _LOG.warning("Research %s: %s", company.name, exc)
                continue
            self.store.finish(company_id, brief, now=self.clock())
            report.written += 1
        return report
