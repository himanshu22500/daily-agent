"""The reader's resumes, kept in the app (#186, #215).

Upload PDFs on the Resume page, each with a name ("Backend", "Full-stack"):
one resume can't hold everything from every job and still fit different
roles, so the reader keeps several. One is the default (the one they last
chose with "Make default", else the newest upload); outreach and the
assistant use it. For a job, Claude's matcher picks the best of them
(``job_postings.resume_id``) and applying attaches that one.

The **experience bank** (``experience_bank``) is one free-text note of
everything the reader has worked on and approved: employers, titles, dates,
education, projects, numbers. It's the one record of their work (#268): the
resume tailor (#216) and writer (#220) build every tailored resume from it
alone, never from the uploaded resumes or ones tailored for other jobs, so a
stretch written for one job can't come back as a fact for the next. The
matcher reads it too.

Each file lives in the shared database (base64 text, so SQLite and Postgres
store it the same way), so the feed server shows and serves it and the Mac
can attach it. Its text, pulled out at upload (``pypdf``, or ``pdfminer``
when pypdf runs the words together), is what Claude reads.

Each upload is also checked the way resume parsers read it (#226,
``resume_check``): junk characters, words run together or split across
lines, contact details only as links. The problems are kept with the
resume (``parse_check``) and shown on the Resume page.
"""

from __future__ import annotations

import base64
import hashlib
import io
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import Text, delete, text, update
from sqlmodel import Column, Field, SQLModel, select

from ..db import column_names, create_tables, make_engine, session_scope
from . import resume_check
from .resume_check import Problem

MAX_BYTES = 5 * 1024 * 1024
MAX_TEXT = 20_000
MAX_NAME = 60
MAX_BANK = 60_000  # the whole bank goes to the tailor and writer (#268)


class ResumeError(ValueError):
    pass


class ResumeRow(SQLModel, table=True):
    __tablename__ = "resumes"

    id: str = Field(primary_key=True)
    filename: str
    size: int
    text: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    data: str = Field(sa_column=Column(Text, nullable=False))  # base64 PDF
    uploaded_at: str
    # #215: a name for the variant, and when the reader made it the default
    # ("" if never). Added to older tables by ``Resumes._migrate``.
    name: str = ""
    default_at: str = ""
    # #220: the job posting a tailored resume was built for ("" = a base
    # resume the reader uploaded).
    made_for: str = ""
    # #226: what resume parsers would trip on (resume_check.dumps); "" = not
    # checked yet. Added to older tables by ``Resumes._migrate``.
    parse_check: str = Field(
        default="", sa_column=Column(Text, nullable=False, default="")
    )


class BankRow(SQLModel, table=True):
    """The experience bank: one row (``id`` "me")."""

    __tablename__ = "experience_bank"

    id: str = Field(primary_key=True)
    text: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    updated_at: str


@dataclass(frozen=True)
class Resume:
    id: str
    filename: str
    size: int
    text: str
    uploaded_at: datetime
    name: str = ""
    is_default: bool = False
    made_for: str = ""  # the posting a tailored resume was built for (#220)
    problems: tuple[Problem, ...] | None = None  # #226; None = not checked yet

    @property
    def reads_cleanly(self) -> bool:
        return self.problems is not None and not self.problems

    @property
    def label(self) -> str:
        """Its name, else the file's name without ``.pdf``."""
        return self.name or re.sub(r"(?i)\.pdf$", "", self.filename)

    @property
    def size_label(self) -> str:
        return (
            f"{self.size / 1024:.0f} KB"
            if self.size < 1024 * 1024
            else f"{self.size / 1024 / 1024:.1f} MB"
        )


def _resume(row: ResumeRow, *, is_default: bool = False) -> Resume:
    moment = datetime.fromisoformat(row.uploaded_at)
    return Resume(
        row.id,
        row.filename,
        row.size,
        row.text,
        moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc),
        name=row.name or "",
        is_default=is_default,
        made_for=row.made_for or "",
        problems=resume_check.loads(row.parse_check or ""),
    )


def clean_name(name: object) -> str:
    return " ".join(str(name or "").split())[:MAX_NAME]


def pdf_text(data: bytes) -> str:
    """The PDF's text, tidied (``ResumeError`` if it isn't a readable PDF)."""
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [page.extract_text() or "" for page in reader.pages]
    except (PdfReadError, ValueError, KeyError, TypeError) as exc:
        raise ResumeError("That PDF couldn't be read.") from exc
    text = "\n".join(pages)
    if resume_check.run_together(text):
        # No space characters in the PDF (XeTeX, some exporters): pypdf runs
        # the words together; pdfminer places them by position (#226).
        text = resume_check.layout_text(data) or text
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:MAX_TEXT]


def _checked(data: bytes) -> str:
    """``resume_check`` problems, stored as JSON ("" if the check broke, so
    it's tried again later)."""
    try:
        return resume_check.dumps(resume_check.check(data))
    except Exception:  # noqa: BLE001 - a check must never block an upload
        return ""


def bank_fingerprint(text_: str) -> str:
    """A short fingerprint of the bank's text: a plan made from another
    text is out of date (#268)."""
    return hashlib.sha1(str(text_ or "").encode()).hexdigest()[:12]


def clean_filename(name: str) -> str:
    stem = Path(str(name or "resume.pdf")).name
    stem = re.sub(r"[^A-Za-z0-9._ -]+", "", stem).strip() or "resume.pdf"
    return stem if stem.lower().endswith(".pdf") else stem + ".pdf"


class Resumes:
    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, ResumeRow, BankRow)
        self._migrate()

    def _migrate(self) -> None:
        """Add ``name``, ``default_at`` (#215), ``made_for`` (#220) and
        ``parse_check`` (#226) to a ``resumes`` table made before them; the
        defaults keep older code's inserts working."""
        with session_scope(self._engine) as session:
            cols = column_names(session, "resumes")
            for col in ("name", "default_at", "made_for", "parse_check"):
                if col not in cols:
                    session.execute(
                        text(f"ALTER TABLE resumes ADD COLUMN {col} TEXT DEFAULT ''")
                    )

    def upload(
        self,
        filename: str,
        data: bytes,
        *,
        name: str = "",
        made_for: str = "",
        text: str | None = None,  # the resume's text, when known better than the PDF's
        now: datetime | None = None,
    ) -> Resume:
        if not data:
            raise ResumeError("Pick a PDF first.")
        if len(data) > MAX_BYTES:
            raise ResumeError("That file is over 5 MB.")
        if not data.startswith(b"%PDF"):
            raise ResumeError("Upload your resume as a PDF.")
        text_ = pdf_text(data) if text is None else text[:MAX_TEXT]
        parse_check = _checked(data)
        row = ResumeRow(
            id="r" + secrets.token_hex(5),
            filename=clean_filename(filename),
            size=len(data),
            text=text_,
            data=base64.b64encode(data).decode(),
            uploaded_at=(now or datetime.now(timezone.utc)).isoformat(),
            name=clean_name(name),
            default_at="",
            made_for=str(made_for or "")[:300],
            parse_check=parse_check,
        )
        with session_scope(self._engine) as session:
            session.add(row)
        return self.get(row.id) or _resume(row)

    def all(self) -> list[Resume]:
        """Every resume (without the files): the default first, then the
        newest first."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(
                    ResumeRow.id,
                    ResumeRow.filename,
                    ResumeRow.size,
                    ResumeRow.text,
                    ResumeRow.uploaded_at,
                    ResumeRow.name,
                    ResumeRow.default_at,
                    ResumeRow.made_for,
                    ResumeRow.parse_check,
                ).order_by(ResumeRow.uploaded_at.desc(), ResumeRow.id)
            ).all()
        if not rows:
            return []
        chosen = max(rows, key=lambda r: r[6] or "")
        default_id = chosen[0] if chosen[6] else rows[0][0]
        found = [
            _resume(
                ResumeRow(
                    id=r[0],
                    filename=r[1],
                    size=r[2],
                    text=r[3],
                    data="",
                    uploaded_at=r[4],
                    name=r[5] or "",
                    default_at=r[6] or "",
                    made_for=r[7] or "",
                    parse_check=r[8] or "",
                ),
                is_default=r[0] == default_id,
            )
            for r in rows
        ]
        return sorted(found, key=lambda r: not r.is_default)  # stable

    def current(self) -> Resume | None:
        """The default resume."""
        versions = self.all()
        return versions[0] if versions else None

    def original(self) -> Resume | None:
        """The reader's default among the resumes they uploaded, never one
        tailored to a job (#268): the one they last made default, else their
        newest upload. It's what goes as is when tailoring fails, and its
        LaTeX twin is the format a tailored resume is written in."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(ResumeRow.id, ResumeRow.default_at, ResumeRow.uploaded_at).where(
                    (ResumeRow.made_for == "") | (ResumeRow.made_for.is_(None))
                )
            ).all()
        if not rows:
            return None
        best = max(rows, key=lambda r: (r[1] or "", r[2] or "", r[0]))
        return self.get(best[0])

    def get(self, resume_id: str) -> Resume | None:
        return next((r for r in self.all() if r.id == resume_id), None)

    def for_job(self, resume_id: str) -> Resume | None:
        """The resume picked for a job, or the default if there's no pick
        (or it was deleted since)."""
        return (self.get(resume_id) if resume_id else None) or self.current()

    def file(self, resume_id: str) -> tuple[str, bytes] | None:
        with session_scope(self._engine) as session:
            row = session.get(ResumeRow, resume_id)
        return (row.filename, base64.b64decode(row.data)) if row else None

    def check(self, resume_id: str) -> tuple[Problem, ...]:
        """Check the resume's PDF again and keep the result (#226)."""
        found = self.file(resume_id)
        if found is None:
            raise KeyError(resume_id)
        stored = _checked(found[1])
        self._set(resume_id, parse_check=stored)
        return resume_check.loads(stored) or ()

    def check_unchecked(self) -> int:
        """Check the resumes uploaded before checks existed; how many."""
        todo = [r.id for r in self.all() if r.problems is None]
        for resume_id in todo:
            try:
                self.check(resume_id)
            except KeyError:
                pass  # deleted meanwhile
        return len(todo)

    def rename(self, resume_id: str, name: str) -> None:
        self._set(resume_id, name=clean_name(name))

    def make_default(self, resume_id: str, *, now: datetime | None = None) -> None:
        stamp = (now or datetime.now(timezone.utc)).isoformat()
        self._set(resume_id, default_at=stamp)

    def _set(self, resume_id: str, **values: str) -> None:
        with session_scope(self._engine) as session:
            got = session.execute(
                update(ResumeRow)
                .where(ResumeRow.id == resume_id)
                .values(**values)
                .returning(ResumeRow.id)
            ).first()
        if got is None:
            raise KeyError(resume_id)

    def delete(self, resume_id: str) -> None:
        with session_scope(self._engine) as session:
            session.execute(delete(ResumeRow).where(ResumeRow.id == resume_id))

    # --- the experience bank ------------------------------------------------ #
    def bank(self) -> str:
        with session_scope(self._engine) as session:
            row = session.get(BankRow, "me")
        return row.text if row else ""

    def save_bank(self, text_: str, *, now: datetime | None = None) -> str:
        cleaned = re.sub(r"\r\n?", "\n", str(text_ or "")).strip()
        if len(cleaned) > MAX_BANK:
            raise ResumeError(
                f"The experience bank is over {MAX_BANK:,} characters; trim it."
            )
        stamp = (now or datetime.now(timezone.utc)).isoformat()
        with session_scope(self._engine) as session:
            row = session.get(BankRow, "me")
            if row is None:
                session.add(BankRow(id="me", text=cleaned, updated_at=stamp))
            else:
                row.text, row.updated_at = cleaned, stamp
                session.add(row)
        return cleaned
