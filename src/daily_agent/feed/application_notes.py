"""What was said in each application, kept for the interviews (2026-12-05).

Every way the Mac applies — Apply in my Chrome (#243), Naukri's questionnaire
(#240), Greenhouse / Lever / Ashby forms (#197) — answers screening questions
on the reader's behalf. The reader wants to know what was said before an
interviewer brings it up, so:

- ``record`` keeps each question and answer per job (``application_answers``;
  the same question again updates its answer). Chrome runs record as they go,
  so a run that stops and continues keeps what the first part answered.
- ``flush``, once the job is applied (it has its Companies row), writes an
  **application notes** block into that company's notes: the fit Claude saw,
  the strengths to lead with, the gaps to expect questions on, the resume
  sent, and every question and answer. The block is replaced, never
  duplicated; the reader's own notes around it are kept.
- The answers also go into the job profile's answers bank, so the next form
  asking the same question gets the same answer (consistent stories).
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Iterable
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import Text
from sqlmodel import Column, Field, SQLModel, select

from ..db import create_tables, make_engine, session_scope
from .job_postings import JobPostings
from .job_profile import JobProfile, ProfileError
from .job_search import MAX_NOTES, JobSearch
from .resume import Resumes
from .story_queue import iso, now_utc

_LOG = logging.getLogger(__name__)

START = "=== Application notes (daily-agent) ==="
END = "=== end of application notes ==="
_BLOCK = re.compile(re.escape(START) + r".*?" + re.escape(END), re.S)
MAX_ANSWER = 4000
# Contact details aren't worth a note or a bank entry.
_CONTACT = re.compile(
    r"^\s*(first|last|full|middle|preferred)?\s*name\b|e-?mail|phone|mobile|linkedin"
    r"|github|portfolio|website|address|city\b|country|resume|cv\b|cover letter file",
    re.I,
)


class AnswerRow(SQLModel, table=True):
    __tablename__ = "application_answers"

    id: str = Field(primary_key=True)
    posting_id: str = Field(index=True)
    question: str = Field(sa_column=Column(Text, nullable=False))
    answer: str = Field(sa_column=Column(Text, nullable=False))
    via: str = ""  # "Chrome", "Naukri", "Greenhouse", ...
    at: str


def worth_keeping(question: str, answer: str) -> bool:
    question, answer = question.strip(), answer.strip()
    return bool(question and answer) and not _CONTACT.search(question)


class ApplicationNotes:
    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, AnswerRow)
        self.postings = JobPostings(db_path)
        self.jobs = JobSearch(db_path)
        self.profile = JobProfile(db_path)
        self.resumes = Resumes(db_path)

    def answers(self, posting_id: str) -> list[tuple[str, str, str]]:
        """(question, answer, via), in the order they were first given."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(AnswerRow)
                .where(AnswerRow.posting_id == posting_id)
                .order_by(AnswerRow.at, AnswerRow.id)
            ).all()
        return [(r.question, r.answer, r.via) for r in rows]

    def record(
        self,
        posting_id: str,
        pairs: Iterable[tuple[str, str]],
        via: str,
        *,
        now: datetime | None = None,
    ) -> int:
        """Keep what was answered; returns how many pairs were kept."""
        now = now or now_utc()
        kept = 0
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(AnswerRow).where(AnswerRow.posting_id == posting_id)
            ).all()
            by_q = {" ".join(r.question.lower().split()): r for r in rows}
            for question, answer in pairs:
                question = " ".join(str(question or "").split())[:1000]
                answer = str(answer or "").replace("\r\n", "\n").strip()[:MAX_ANSWER]
                if not worth_keeping(question, answer):
                    continue
                key = question.lower()
                row = by_q.get(key)
                if row is None:
                    row = AnswerRow(
                        id=secrets.token_hex(8),
                        posting_id=posting_id,
                        question=question,
                        answer=answer,
                        via=via,
                        at=iso(now),
                    )
                    by_q[key] = row
                else:
                    row.answer, row.via = answer, via
                session.add(row)
                kept += 1
        return kept

    def note_text(self, posting, *, today: date | None = None) -> str:
        """The application notes block for ``posting``."""
        lines = [START]
        when = (today or now_utc().date()).isoformat()
        lines.append(f"Applied {when}: {posting.title} at {posting.company}")
        if posting.url:
            lines.append(f"Job post: {posting.url}")
        resume = self.resumes.for_job(posting.resume_id) if posting.resume_id else None
        if resume is not None:
            lines.append(f"Resume sent: {resume.label}")
        if posting.verdict:
            lines += ["", f"Fit (Claude's read): {posting.verdict}"]
        if posting.reasons:
            lines += ["", "Lead with:"] + [f"- {r}" for r in posting.reasons]
        if posting.concerns:
            lines += ["", "Expect questions on / prepare for:"]
            lines += [f"- {c}" for c in posting.concerns]
        answered = self.answers(posting.id)
        if answered:
            vias = sorted({v for _, _, v in answered if v})
            lines += ["", f"What the application said ({', '.join(vias)}):"]
            for question, answer, _ in answered:
                lines += ["", f"Q: {question}", f"A: {answer}"]
        lines.append(END)
        return "\n".join(lines)

    def flush(self, posting_id: str, *, today: date | None = None) -> bool:
        """Write the notes into the job's company and its answers into the
        answers bank. False when the job has no company yet (not applied)."""
        posting = self.postings.get(posting_id)
        if posting is None or not posting.company_id:
            return False
        company = self.jobs.company(posting.company_id)
        if company is None:
            return False
        block = self.note_text(posting, today=today)
        own = _BLOCK.sub("", company.notes or "").strip()
        room = MAX_NOTES - len(own) - 4
        if room < len(START) + len(END) + 40:
            _LOG.warning(
                "No room in %s's notes for the application notes", company.name
            )
            return False
        if len(block) > room:  # cut the answers, keep the end marker
            block = block[: room - len(END) - 6].rstrip() + "\n…\n" + END
        data = asdict(company)
        data["notes"] = f"{own}\n\n{block}" if own else block
        form = {
            k: "" if data.get(k) is None else str(data.get(k))
            for k in (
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
        }
        self.jobs.save_company(form, company.id)
        pairs = [(q, a) for q, a, _ in self.answers(posting_id)]
        if pairs:
            try:
                self.profile.add_answers(pairs)
            except ProfileError as exc:  # the bank is full: the notes still have it
                _LOG.warning("Answers bank: %s", exc)
        return True

    def applied(
        self,
        posting_id: str,
        pairs: Iterable[tuple[str, str]],
        via: str,
        *,
        today: date | None = None,
    ) -> None:
        """``record`` then ``flush``; never raises (applying already worked)."""
        try:
            self.record(posting_id, pairs, via)
            self.flush(posting_id, today=today)
        except Exception as exc:  # noqa: BLE001 - the notes are a nice-to-have
            _LOG.warning("Application notes for %s: %s", posting_id, exc)
