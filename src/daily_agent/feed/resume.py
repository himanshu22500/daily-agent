"""The reader's resume, kept in the app (#186).

Upload a PDF on the Resume page; the newest is the current one and older
versions stay (they can be deleted). The file lives in the shared database
(base64 text, so SQLite and Postgres store it the same way), so the feed
server shows and serves it and the Mac can attach it to outreach. Its text,
pulled out with ``pypdf`` at upload, is what the assistant and the outreach
drafts read.
"""

from __future__ import annotations

import base64
import io
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import Text, delete
from sqlmodel import Column, Field, SQLModel, select

from ..db import create_tables, make_engine, session_scope

MAX_BYTES = 5 * 1024 * 1024
MAX_TEXT = 20_000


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


@dataclass(frozen=True)
class Resume:
    id: str
    filename: str
    size: int
    text: str
    uploaded_at: datetime

    @property
    def size_label(self) -> str:
        return (
            f"{self.size / 1024:.0f} KB"
            if self.size < 1024 * 1024
            else f"{self.size / 1024 / 1024:.1f} MB"
        )


def _resume(row: ResumeRow) -> Resume:
    moment = datetime.fromisoformat(row.uploaded_at)
    return Resume(
        row.id,
        row.filename,
        row.size,
        row.text,
        moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc),
    )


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
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:MAX_TEXT]


def clean_filename(name: str) -> str:
    stem = Path(str(name or "resume.pdf")).name
    stem = re.sub(r"[^A-Za-z0-9._ -]+", "", stem).strip() or "resume.pdf"
    return stem if stem.lower().endswith(".pdf") else stem + ".pdf"


class Resumes:
    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, ResumeRow)

    def upload(
        self, filename: str, data: bytes, *, now: datetime | None = None
    ) -> Resume:
        if not data:
            raise ResumeError("Pick a PDF first.")
        if len(data) > MAX_BYTES:
            raise ResumeError("That file is over 5 MB.")
        if not data.startswith(b"%PDF"):
            raise ResumeError("Upload your resume as a PDF.")
        text = pdf_text(data)
        row = ResumeRow(
            id="r" + secrets.token_hex(5),
            filename=clean_filename(filename),
            size=len(data),
            text=text,
            data=base64.b64encode(data).decode(),
            uploaded_at=(now or datetime.now(timezone.utc)).isoformat(),
        )
        with session_scope(self._engine) as session:
            session.add(row)
        return _resume(row)

    def all(self) -> list[Resume]:
        """Every version, newest first (without the files)."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(
                    ResumeRow.id,
                    ResumeRow.filename,
                    ResumeRow.size,
                    ResumeRow.text,
                    ResumeRow.uploaded_at,
                ).order_by(ResumeRow.uploaded_at.desc(), ResumeRow.id)
            ).all()
        return [
            _resume(
                ResumeRow(
                    id=r[0],
                    filename=r[1],
                    size=r[2],
                    text=r[3],
                    data="",
                    uploaded_at=r[4],
                )
            )
            for r in rows
        ]

    def current(self) -> Resume | None:
        versions = self.all()
        return versions[0] if versions else None

    def file(self, resume_id: str) -> tuple[str, bytes] | None:
        with session_scope(self._engine) as session:
            row = session.get(ResumeRow, resume_id)
        return (row.filename, base64.b64decode(row.data)) if row else None

    def delete(self, resume_id: str) -> None:
        with session_scope(self._engine) as session:
            session.execute(delete(ResumeRow).where(ResumeRow.id == resume_id))
