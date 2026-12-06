"""Build a tailored resume from approved lines, preview it, save it (#220).

On a job's tailoring page (#216), the reader ticks the lines they want
(editing any line, e.g. to fill in a number), keeps or drops the headline,
and ticks gaps they've since closed. **Build** stores that as the job's
draft (``resume_drafts``, one per posting) in state ``build``.

The Mac's resume loop (``DraftSync``, ``feed/job_loops.py``) does the work:

- ``build`` → Claude writes a new resume from the experience bank and the
  approved lines alone (``agents/resume_writer.py``, #268) → ``ready``. The
  page previews it (``resume_doc.html``). With the reader's LaTeX folder set
  (#224), one of their ``.tex`` files (the one closest to their default
  resume) is the format template, and none of its content is used.
- **Change something** stores notes and queues ``build`` again; Claude
  revises the current version.
- **Finalise** (``save``) stores a name and queues ``save``. The Mac prints
  the same page to PDF in Chrome (a LaTeX version is already compiled), adds
  it to My resumes (``made_for`` = the posting), puts a copy in the resumes
  folder and moves the job to Ready to apply with it as the job's resume
  (#232) → ``saved``. Later jobs can be matched to it too (#215).
- **Save to my resumes folder** (#228) queues an export: the Mac writes the
  current version's PDF into ``DAILY_AGENT_RESUME_EXPORT_DIR`` the way the
  reader files theirs, ``<N> - <Role> (<Company>)/<First_Last>_Resume.pdf``,
  ready to attach on a job site. Saving again overwrites that folder, keeping
  its number. It runs beside the build/save steps, not in their states.

A failed step is retried up to ``MAX_ATTEMPTS`` times. After that it stops,
with the error shown, at ``ready`` if there's a version to fall back to and
at ``failed`` if not. While the experience bank is empty, builds wait (saves
and folder copies still run). A first build from changes approved before
#268 (edits against a base resume) fails at once: there's no base resume to
apply them to any more, so the plan is made again.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import Integer, Text, text, update
from sqlmodel import Column, Field, SQLModel, select

from ..agents.claude_code import PlanLimitError
from ..agents.resume_writer import TexRequest, WriteRequest
from ..db import column_names, create_tables, make_engine, session_scope
from .job_postings import JobPostings, PostingError
from . import resume_check
from .job_profile import JobProfile
from .resume import Resumes, clean_name
from .story_queue import SyncReport, aware, first_line, iso, now_utc

_LOG = logging.getLogger(__name__)

BUILD, BUILDING, READY = "build", "building", "ready"
SAVE, SAVING, SAVED, FAILED = "save", "saving", "saved", "failed"
_RUNNING = {BUILDING: BUILD, SAVING: SAVE}  # running state -> its queued state
_QUEUED = {BUILD: BUILDING, SAVE: SAVING}
CLAIM_TTL = timedelta(minutes=60)  # a build is up to 1 + MAX_FIXES calls of 15 minutes
EXPORT_CLAIM_TTL = timedelta(minutes=20)  # a folder copy is quick
MAX_ATTEMPTS = 3
MAX_NOTES = 2000
MAX_LINE = 400

TEMPLATES = Path(__file__).resolve().parent.parent / "web" / "templates"


class DraftError(ValueError):
    """A step the draft's state doesn't allow; the message is shown."""


class DraftRow(SQLModel, table=True):
    __tablename__ = "resume_drafts"

    posting_id: str = Field(primary_key=True)
    base_resume_id: str
    approved: str = Field(default="{}", sa_column=Column(Text, nullable=False))
    notes: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    doc: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    name: str = ""
    state: str = Field(default=BUILD, index=True)
    saved_resume_id: str = ""
    version: int = 0
    requested_at: str
    claimed_at: str | None = None
    updated_at: str
    attempts: int = 0
    error: str = ""
    # #224: a version in the reader's own LaTeX: its source, the compiled
    # PDF and a PNG of page 1 (base64). Added to older tables by _migrate.
    tex: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    tex_file: str = ""  # the variant it was made from ("main_edra.tex")
    pdf: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    preview: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    # #228: a copy in the reader's resumes folder on the Mac. ``export_at`` is
    # when one was asked for ("" = none waiting); ``exported_to`` is where the
    # last one went ("~/Downloads/resumes/4 - …/Name_Resume.pdf").
    export_label: str = Field(
        default="", sa_column=Column(Text, nullable=False, server_default="")
    )
    export_at: str = Field(
        default="", sa_column=Column(Text, nullable=False, server_default="")
    )
    export_claimed_at: str = Field(
        default="", sa_column=Column(Text, nullable=False, server_default="")
    )
    exported_to: str = Field(
        default="", sa_column=Column(Text, nullable=False, server_default="")
    )
    exported_version: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, server_default="0")
    )
    export_error: str = Field(
        default="", sa_column=Column(Text, nullable=False, server_default="")
    )


# Columns added after the table first shipped, with their SQL type (_migrate).
_ADDED = {
    "tex": "TEXT NOT NULL DEFAULT ''",  # #224
    "tex_file": "TEXT NOT NULL DEFAULT ''",
    "pdf": "TEXT NOT NULL DEFAULT ''",
    "preview": "TEXT NOT NULL DEFAULT ''",
    "export_label": "TEXT NOT NULL DEFAULT ''",  # #228
    "export_at": "TEXT NOT NULL DEFAULT ''",
    "export_claimed_at": "TEXT NOT NULL DEFAULT ''",
    "exported_to": "TEXT NOT NULL DEFAULT ''",
    "exported_version": "INTEGER NOT NULL DEFAULT 0",
    "export_error": "TEXT NOT NULL DEFAULT ''",
}


@dataclass(frozen=True)
class Draft:
    posting_id: str
    base_resume_id: str
    approved: dict
    notes: str
    doc: dict | None
    name: str
    state: str
    saved_resume_id: str
    version: int
    updated_at: datetime
    error: str
    tex: str = ""
    tex_file: str = ""
    has_pdf: bool = False
    has_preview: bool = False
    export_label: str = ""
    exporting: bool = False  # a folder copy is waiting for the Mac (#228)
    exported_to: str = ""
    exported_version: int = 0
    export_error: str = ""

    @property
    def exported_current(self) -> bool:
        """The folder copy is this version."""
        return bool(self.exported_to) and self.exported_version == self.version

    @property
    def has_version(self) -> bool:
        """A finished version to preview (HTML ``doc`` or LaTeX ``tex``)."""
        return self.doc is not None or bool(self.tex)

    @property
    def working(self) -> bool:
        return self.state in (BUILD, BUILDING, SAVE, SAVING)

    @property
    def saving(self) -> bool:
        return self.state in (SAVE, SAVING)


def _draft(row: DraftRow) -> Draft:
    return Draft(
        posting_id=row.posting_id,
        base_resume_id=row.base_resume_id,
        approved=json.loads(row.approved or "{}"),
        notes=row.notes,
        doc=json.loads(row.doc) if row.doc else None,
        name=row.name,
        state=row.state,
        saved_resume_id=row.saved_resume_id,
        version=row.version,
        updated_at=aware(row.updated_at),
        error=row.error,
        tex=row.tex or "",
        tex_file=row.tex_file or "",
        has_pdf=bool(row.pdf),
        has_preview=bool(row.preview),
        export_label=row.export_label or "",
        exporting=bool(row.export_at),
        exported_to=row.exported_to or "",
        exported_version=row.exported_version or 0,
        export_error=row.export_error or "",
    )


def _line(value: object) -> str:
    return " ".join(str(value or "").split())[:MAX_LINE]


def approved_from_form(plan, form: dict) -> dict:
    """The changes the reader approved on the tailoring page: ``edit-<i>``
    ticks a line and ``after-<i>`` is its (edited) text; ``headline_on``
    and ``headline``; ``gap-<i>`` ticks a closed gap and ``gap_line-<i>`` its
    line; ``order-<i>`` ticks an order note. ``from_bank`` marks lines of a
    plan made from the experience bank (#268)."""
    edits = []
    for i, e in enumerate(plan.edits):
        if form.get(f"edit-{i}") != "1":
            continue
        after = _line(form.get(f"after-{i}", e.after)) if e.kind != "remove" else ""
        if e.kind != "remove" and not after:
            continue
        edits.append(
            {"kind": e.kind, "section": e.section, "before": e.before, "after": after}
        )
    headline = (
        " ".join(str(form.get("headline", plan.headline) or "").split())[:600]
        if form.get("headline_on") == "1"
        else ""
    )
    gap_lines = [
        _line(form.get(f"gap_line-{i}", g.then_write))
        for i, g in enumerate(plan.gaps)
        if form.get(f"gap-{i}") == "1"
    ]
    order = [o for i, o in enumerate(plan.order) if form.get(f"order-{i}") == "1"]
    return {
        "edits": edits,
        "headline": headline,
        "gap_lines": [g for g in gap_lines if g],
        "order": order,
        "from_bank": plan.from_bank,
    }


def approved_from_plan(plan) -> dict:
    """Every change Claude's plan recommends, as if all were ticked (#233):
    its edits, headline and order notes. Gaps stay out: they aren't true
    yet."""
    edits = [
        {
            "kind": e.kind,
            "section": e.section,
            "before": e.before,
            "after": "" if e.kind == "remove" else _line(e.after),
        }
        for e in plan.edits
        if e.kind == "remove" or _line(e.after)
    ]
    return {
        "edits": edits,
        "headline": " ".join(str(plan.headline or "").split())[:600],
        "gap_lines": [],
        "order": list(plan.order),
        "from_bank": plan.from_bank,
    }


@lru_cache(maxsize=1)
def _env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(TEMPLATES)),
        autoescape=select_autoescape(["html"]),
    )


def render_html(doc: dict) -> str:
    """The resume page: the preview and what's printed to PDF."""
    return _env().get_template("resume_doc.html").render(doc=doc)


def pdf_filename(doc: dict, company: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9 ._-]+", "", f"{doc.get('name', '')} - {company}")
    return (" ".join(stem.split())[:80] or "Resume") + ".pdf"


# --- the copy in the reader's resumes folder (#228) ------------------------------------ #
MAX_LABEL = 80
_NUMBERED = re.compile(r"^(\d+)\s*-\s*")


def clean_label(label: object) -> str:
    """A folder name that's safe on macOS and Windows: no slashes, colons or
    other reserved characters, no leading dots, one line. A typed ``4 - ``
    prefix is dropped: the number is the Mac's to pick."""
    text_ = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]+', " ", str(label or ""))
    text_ = _NUMBERED.sub("", " ".join(text_.split()))
    return text_[:MAX_LABEL].strip(" .")


def default_label(title: str, company: str) -> str:
    """``Role (Company)``, like the reader's ``SWE (Edra Labs)``: brackets
    in the title become commas so the company is the only bracketed part."""
    role = re.sub(r"\s*[(\[]\s*([^)\]]*?)\s*[)\]]", r", \1", title or "")
    role = " ".join(role.replace(",,", ",").split()).strip(" ,") or "Resume"
    return clean_label(f"{role} ({company})" if company else role)


def resume_filename(full_name: str) -> str:
    """``Himanshu_Mishra_Resume.pdf``: the name recruiters see on the file."""
    words = re.sub(r"[^A-Za-z0-9 .-]+", "", full_name or "").split()
    return "_".join([*words, "Resume"]) + ".pdf"


def _number(folder: Path) -> int | None:
    found = _NUMBERED.match(folder.name)
    return int(found.group(1)) if found else None


def next_number(root: Path) -> int:
    """One more than the highest ``<N> - …`` folder in ``root``."""
    numbers = [
        n for n in (_number(f) for f in root.iterdir() if f.is_dir()) if n is not None
    ]
    return max(numbers, default=0) + 1


def shown_path(path: Path) -> str:
    """The path with the home folder as ``~``, as the page shows it."""
    home = Path.home()
    try:
        return "~/" + str(path.relative_to(home))
    except ValueError:
        return str(path)


def export_pdf(
    root: Path, label: str, filename: str, pdf: bytes, *, previous: str = ""
) -> Path:
    """Write ``pdf`` to ``root/<N> - <label>/<filename>``. Saving again reuses
    the folder of the last copy (``previous``) and its number, renaming it if
    the label changed; otherwise it's the next number."""
    root.mkdir(parents=True, exist_ok=True)
    folder = None
    if previous:
        before = Path(previous).expanduser().parent
        number = _number(before)
        same_root = before.parent.resolve() == root.resolve()
        if before.is_dir() and same_root and number is not None:
            folder = root / f"{number} - {label}"
            if folder != before and not folder.exists():
                before.rename(folder)
            elif folder != before:
                folder = before  # the new name is taken; keep the old one
    if folder is None:
        folder = root / f"{next_number(root)} - {label}"
    folder.mkdir(exist_ok=True)
    target = folder / filename
    partial = folder / f".{filename}.partial"
    partial.write_bytes(pdf)
    os.replace(partial, target)
    return target


class DraftStore:
    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, DraftRow)
        self._migrate()

    def _migrate(self) -> None:
        """Add the LaTeX (#224) and folder-copy (#228) columns to a table
        made before them."""
        with session_scope(self._engine) as session:
            cols = column_names(session, "resume_drafts")
            for col, kind in _ADDED.items():
                if col not in cols:
                    session.execute(
                        text(f"ALTER TABLE resume_drafts ADD COLUMN {col} {kind}")
                    )

    def get(self, posting_id: str) -> Draft | None:
        with session_scope(self._engine) as session:
            row = session.get(DraftRow, posting_id)
        return _draft(row) if row else None

    def for_postings(self, posting_ids) -> dict[str, Draft]:
        """The drafts of these postings, by posting id (for the jobs list)."""
        ids = list(posting_ids)
        if not ids:
            return {}
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(DraftRow).where(DraftRow.posting_id.in_(ids))
            ).all()
        return {row.posting_id: _draft(row) for row in rows}

    def blob(self, posting_id: str, kind: str) -> bytes | None:
        """The draft's compiled ``pdf`` or ``preview`` PNG (#224)."""
        if kind not in ("pdf", "preview"):
            raise ValueError(kind)
        with session_scope(self._engine) as session:
            row = session.get(DraftRow, posting_id)
        value = getattr(row, kind) if row else ""
        return base64.b64decode(value) if value else None

    def build(
        self, posting_id: str, base_resume_id: str, approved: dict, *, now: datetime
    ) -> None:
        """Start a fresh draft from these approved changes. A resume from the
        bank (#268) is written from scratch, so it needs a line; there's no
        base resume (``base_resume_id`` is "" for those)."""
        if approved.get("from_bank") and not approved.get("edits"):
            raise DraftError("Tick at least one line first.")
        if not approved.get("edits") and not approved.get("headline"):
            raise DraftError("Tick at least one edit (or the headline) first.")
        with session_scope(self._engine) as session:
            row = session.get(DraftRow, posting_id)
            if row is not None and row.state in (BUILDING, SAVING):
                raise DraftError("Your Mac is still on the last one; try again soon.")
            row = row or DraftRow(
                posting_id=posting_id,
                base_resume_id=base_resume_id,
                requested_at=iso(now),
                updated_at=iso(now),
            )
            row.base_resume_id = base_resume_id
            row.approved = json.dumps(approved, ensure_ascii=False)
            row.notes, row.doc, row.saved_resume_id = "", "", ""
            row.tex, row.tex_file, row.pdf, row.preview = "", "", "", ""
            self._queue(row, BUILD, now)
            session.add(row)

    def revise(self, posting_id: str, notes: str, *, now: datetime) -> None:
        notes = str(notes or "").strip()[:MAX_NOTES]
        if not notes:
            raise DraftError("Say what to change.")
        with session_scope(self._engine) as session:
            row = self._row(session, posting_id)
            if row.state not in (READY, SAVED) or not (row.doc or row.tex):
                raise DraftError("Wait for this version first.")
            row.notes, row.saved_resume_id = notes, ""
            self._queue(row, BUILD, now)
            session.add(row)

    def save(self, posting_id: str, name: str, *, now: datetime) -> None:
        with session_scope(self._engine) as session:
            row = self._row(session, posting_id)
            if row.state != READY or not (row.doc or row.tex):
                raise DraftError("There's no finished version to save.")
            row.name = clean_name(name) or row.name
            self._queue(row, SAVE, now)
            session.add(row)

    def export(self, posting_id: str, label: str, *, now: datetime) -> None:
        """Ask the Mac to put this version in the resumes folder (#228), in a
        folder called ``label`` (after its number)."""
        with session_scope(self._engine) as session:
            row = self._row(session, posting_id)
            if row.state not in (READY, SAVED) or not (row.doc or row.tex):
                raise DraftError("Wait for this version first.")
            # Blank keeps the last name; the Mac falls back to "Role (Company)".
            row.export_label = clean_label(label) or row.export_label
            row.export_at, row.export_claimed_at, row.export_error = iso(now), "", ""
            session.add(row)

    def claim_exports(self, *, now: datetime, limit: int = 4) -> list[tuple[str, str]]:
        """Claim waiting folder copies: ``(posting_id, export_at)``."""
        stale = iso(now - EXPORT_CLAIM_TTL)
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(DraftRow)
                .where(DraftRow.export_at != "")
                .where(
                    (DraftRow.export_claimed_at == "")
                    | (DraftRow.export_claimed_at < stale)
                )
                .order_by(DraftRow.export_at)
                .limit(limit)
            ).all()
        won = []
        for row in rows:
            with session_scope(self._engine) as session:
                got = session.execute(
                    update(DraftRow)
                    .where(DraftRow.posting_id == row.posting_id)
                    .where(DraftRow.export_at == row.export_at)
                    .where(DraftRow.export_claimed_at == row.export_claimed_at)
                    .values(export_claimed_at=iso(now))
                    .returning(DraftRow.posting_id)
                ).first()
            if got is not None:
                won.append((row.posting_id, row.export_at))
        return won

    def exported(self, posting_id: str, asked_at: str, path: str, version: int) -> None:
        """The copy is in ``path``. A newer request made meanwhile still waits."""
        self._export_done(
            posting_id, asked_at, exported_to=path, exported_version=version
        )

    def export_failed(self, posting_id: str, asked_at: str, error: str) -> None:
        """Not retried: the error is shown and the reader can ask again."""
        self._export_done(posting_id, asked_at, export_error=error[:300])

    def _export_done(self, posting_id: str, asked_at: str, **values) -> None:
        with session_scope(self._engine) as session:
            session.execute(
                update(DraftRow)
                .where(DraftRow.posting_id == posting_id)
                .values(export_claimed_at="", **{"export_error": "", **values})
            )
            session.execute(
                update(DraftRow)
                .where(DraftRow.posting_id == posting_id)
                .where(DraftRow.export_at == asked_at)
                .values(export_at="")
            )

    def discard(self, posting_id: str) -> None:
        with session_scope(self._engine) as session:
            row = session.get(DraftRow, posting_id)
            if row is not None and row.state not in (BUILDING, SAVING):
                session.delete(row)

    @staticmethod
    def _row(session, posting_id: str) -> DraftRow:
        row = session.get(DraftRow, posting_id)
        if row is None:
            raise KeyError(posting_id)
        return row

    @staticmethod
    def _queue(row: DraftRow, state: str, now: datetime) -> None:
        row.state, row.claimed_at, row.attempts, row.error = state, None, 0, ""
        row.requested_at = row.updated_at = iso(now)

    def claim(
        self, *, now: datetime, limit: int = 2, phases=(BUILD, SAVE)
    ) -> list[tuple[str, str]]:
        """Claim up to ``limit`` queued steps of these ``phases``:
        ``(posting_id, build|save)``."""
        stale = iso(now - CLAIM_TTL)
        queued = tuple(p for p in _QUEUED if p in phases)
        running = tuple(r for r, p in _RUNNING.items() if p in phases)
        claimable = DraftRow.state.in_(queued) | (
            DraftRow.state.in_(running) & (DraftRow.claimed_at < stale)
        )
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(DraftRow)
                .where(claimable)
                .order_by(DraftRow.requested_at)
                .limit(limit)
            ).all()
        won = []
        for row in rows:
            phase = row.state if row.state in _QUEUED else _RUNNING[row.state]
            with session_scope(self._engine) as session:
                got = session.execute(
                    update(DraftRow)
                    .where(DraftRow.posting_id == row.posting_id)
                    .where(DraftRow.state == row.state)
                    .where(DraftRow.requested_at == row.requested_at)
                    .values(
                        state=_QUEUED[phase],
                        claimed_at=iso(now),
                        attempts=DraftRow.attempts + 1,
                    )
                    .returning(DraftRow.posting_id)
                ).first()
            if got is not None:
                won.append((row.posting_id, phase))
        return won

    def built(self, posting_id: str, doc: dict, *, now: datetime) -> None:
        self._finish(
            posting_id,
            BUILDING,
            state=READY,
            doc=json.dumps(doc, ensure_ascii=False),
            version=DraftRow.version + 1,
            now=now,
        )

    def built_tex(
        self,
        posting_id: str,
        *,
        tex: str,
        tex_file: str,
        pdf: bytes,
        preview: bytes,
        now: datetime,
    ) -> None:
        self._finish(
            posting_id,
            BUILDING,
            state=READY,
            tex=tex,
            tex_file=tex_file,
            pdf=base64.b64encode(pdf).decode(),
            preview=base64.b64encode(preview).decode(),
            doc="",
            version=DraftRow.version + 1,
            now=now,
        )

    def saved(self, posting_id: str, resume_id: str, *, now: datetime) -> None:
        self._finish(
            posting_id, SAVING, state=SAVED, saved_resume_id=resume_id, now=now
        )

    def _finish(self, posting_id: str, running: str, *, now: datetime, **values):
        with session_scope(self._engine) as session:
            session.execute(
                update(DraftRow)
                .where(DraftRow.posting_id == posting_id)
                .where(DraftRow.state == running)
                .values(claimed_at=None, error="", updated_at=iso(now), **values)
            )

    def release(self, posting_id: str) -> None:
        """Queued again without counting the try (the Claude plan's limit was
        hit, #259)."""
        with session_scope(self._engine) as session:
            row = session.get(DraftRow, posting_id)
            if row is None or row.state not in _RUNNING:
                return
            row.state, row.claimed_at = _RUNNING[row.state], None
            row.attempts = max(0, row.attempts - 1)
            session.add(row)

    def fail(
        self, posting_id: str, error: str, *, now: datetime, final: bool = False
    ) -> None:
        with session_scope(self._engine) as session:
            row = session.get(DraftRow, posting_id)
            if row is None or row.state not in _RUNNING:
                return
            if final or row.attempts >= MAX_ATTEMPTS:
                row.state = READY if (row.doc or row.tex) else FAILED
            else:
                row.state = _RUNNING[row.state]
            row.error, row.claimed_at, row.updated_at = error[:300], None, iso(now)
            session.add(row)


class OldPlanError(RuntimeError):
    """Changes approved before #268, against a base resume: not built."""


OLD_PLAN = (
    "These changes were planned against one of your resumes; make a new plan "
    "(it's built from your experience bank)."
)

Writer = Callable[[WriteRequest], Awaitable[dict]]
Printer = Callable[[str], Awaitable[bytes]]
TexWriter = Callable[[TexRequest], Awaitable[str]]
# Extra Claude calls for a LaTeX error, a second page or a parser problem. At
# BUILD_EFFORT a call takes ~30 s; on the real bank a build needed 3 tries to
# reach one page (2026-12-07), so there's room for more.
MAX_FIXES = 4


class DraftSync:
    """Writes and saves tailored resumes (on the Mac)."""

    def __init__(
        self,
        db_path: str | Path,
        write: Writer,
        to_pdf: Printer,
        *,
        today: Callable[[], date],
        clock: Callable[[], datetime] = now_utc,
        latex=None,  # sources.latex_resume.LatexKit, when configured (#224)
        write_tex: TexWriter | None = None,
        export_dir: str | Path = "",  # the reader's resumes folder (#228)
    ) -> None:
        self.store = DraftStore(db_path)
        self.postings = JobPostings(db_path)
        self.resumes = Resumes(db_path)
        self.profiles = JobProfile(db_path)
        self.write = write
        self.to_pdf = to_pdf
        self.latex = latex
        self.write_tex = write_tex
        self.export_dir = Path(export_dir).expanduser() if export_dir else None
        self.today = today
        self.clock = clock

    def _contact(self) -> dict:
        """The job profile's contact details: they win over the bank's."""
        profile = self.profiles.get()
        contact = {
            "name": profile.full_name,
            "email": profile.email,
            "phone": profile.phone,
            "city": profile.current_city,
            "linkedin": profile.linkedin_url,
            "github": profile.github_url,
        }
        return {k: v for k, v in contact.items() if v}

    def request_for(self, draft: Draft, posting) -> WriteRequest:
        """What the writer is given: the bank, the contact details, the job
        and the approved lines; never an uploaded resume (#268)."""
        revising = draft.doc is not None and bool(draft.notes)
        return WriteRequest(
            company=posting.company,
            title=posting.title,
            approved=draft.approved,
            description=posting.description,
            experience=self.resumes.bank(),
            contact=self._contact(),
            current=draft.doc if revising else None,
            notes=draft.notes if revising else "",
            today=self.today().isoformat(),
        )

    async def run_exports(self) -> SyncReport:
        """Copy the resumes asked for to the resumes folder (#228). Quick and
        without Claude, so the job pipeline's quick loop runs it too (#259)."""
        report = SyncReport()
        if self.export_dir is not None:
            for posting_id, asked_at in self.store.claim_exports(now=self.clock()):
                await self._export(posting_id, asked_at, report)
        return report

    async def run_once(self, *, limit: int | None = None) -> SyncReport:
        report = await self.run_exports()  # quick, so before any Claude work
        # No bank, nothing to write from (#268): builds wait; saves go on.
        phases = (BUILD, SAVE) if self.resumes.bank().strip() else (SAVE,)
        claimed = self.store.claim(now=self.clock(), limit=limit or 2, phases=phases)
        for posting_id, phase in claimed:
            draft = self.store.get(posting_id)
            posting = self.postings.get(posting_id)
            if draft is None:
                continue
            if posting is None:
                self.store.fail(
                    posting_id, "the job was deleted", now=self.clock(), final=True
                )
                continue
            try:
                if phase == BUILD:
                    await self._build(draft, posting)
                else:
                    await self._save(draft, posting)
            except PlanLimitError as exc:  # not this job's fault: no try counted
                self.store.release(posting_id)
                report.errors.append(f"resume {phase} {posting.company}: {exc}")
                continue
            except OldPlanError as exc:  # trying again won't help
                self.store.fail(posting_id, str(exc), now=self.clock(), final=True)
                report.failed += 1
                report.errors.append(f"resume {phase} {posting.company}: {exc}")
                continue
            except Exception as exc:  # noqa: BLE001 - retried, then shown
                error = first_line(exc)
                self.store.fail(posting_id, error, now=self.clock())
                report.failed += 1
                report.errors.append(f"resume {phase} {posting.company}: {error}")
                _LOG.warning("Resume draft %s (%s): %s", posting_id, phase, exc)
                continue
            report.written += 1
        return report

    async def _copy_to_folder(self, draft: Draft, posting, pdf: bytes) -> str:
        """Write ``pdf`` to the resumes folder; the path as the page shows it."""
        path = await asyncio.to_thread(
            export_pdf,
            self.export_dir,
            draft.export_label or default_label(posting.title, posting.company),
            resume_filename(self.profiles.get().full_name),
            pdf,
            previous=draft.exported_to,
        )
        return shown_path(path)

    async def _export(self, posting_id: str, asked_at: str, report) -> None:
        draft = self.store.get(posting_id)
        posting = self.postings.get(posting_id)
        if draft is None:
            return
        try:
            if posting is None:
                raise RuntimeError("the job was deleted")
            pdf = await self._pdf_of(draft, posting)
            path = await self._copy_to_folder(draft, posting, pdf)
        except Exception as exc:  # noqa: BLE001 - shown on the page
            error = first_line(exc)
            self.store.export_failed(posting_id, asked_at, error)
            report.failed += 1
            report.errors.append(f"resume to folder {posting_id}: {error}")
            _LOG.warning("Resume folder copy %s: %s", posting_id, exc)
            return
        self.store.exported(posting_id, asked_at, path, draft.version)
        report.written += 1

    async def _pdf_of(self, draft: Draft, posting) -> bytes:
        """The PDF of the draft's current version, as saved or built."""
        if draft.tex:
            pdf = self.store.blob(posting.id, "pdf")
            if pdf is None:
                raise RuntimeError("the compiled PDF is missing; build it again")
            return pdf
        if draft.state == SAVED and draft.saved_resume_id:
            found = self.resumes.file(draft.saved_resume_id)
            if found is not None:
                return found[1]
        if draft.doc is None:
            raise RuntimeError("there's no finished version yet")
        return await self.to_pdf(render_html(draft.doc))

    def _latex_source(self, draft: Draft):
        """The LaTeX variant to write in (its format only, #268), or None to
        use the HTML template: the one closest to the reader's default
        resume (never one tailored to a job)."""
        if self.latex is None or self.write_tex is None:
            return None
        if draft.tex_file:  # a revision stays in the variant it started from
            found = next(
                (s for s in self.latex.sources() if s.filename == draft.tex_file), None
            )
            if found is not None:
                return found
        original = self.resumes.original()
        return self.latex.pick(original.text if original else "")

    async def _build_tex(self, draft: Draft, posting, source) -> None:
        from ..sources.latex_resume import (
            LatexError,
            Source,
            detex,
            format_skeleton,
            hrefs,
            overflow_lines,
            page_count,
        )

        revising = bool(draft.tex) and bool(draft.notes)
        current = Source(draft.tex_file, draft.tex).body if revising else ""
        problem = ""
        for attempt in range(1 + MAX_FIXES):
            body = await self.write_tex(
                TexRequest(
                    company=posting.company,
                    title=posting.title,
                    template_body=format_skeleton(source.body),
                    approved=draft.approved,
                    description=posting.description,
                    experience=self.resumes.bank(),
                    contact=self._contact(),
                    current_body=current,
                    notes=draft.notes if revising else "",
                    compile_problem=problem,
                    today=self.today().isoformat(),
                )
            )
            try:
                self.latex.check_body(body, source)
                tex = source.with_body(body)
                pdf = await self.latex.compile(tex)
            except LatexError as exc:
                problem, current = str(exc), body
                continue
            pages = page_count(pdf)
            if pages > 1 and attempt < MAX_FIXES:
                spilled = overflow_lines(pdf)
                problem = (
                    f"It came out {pages} pages: about {spilled} lines ran onto "
                    "page 2. It must fit on one page: cut at least that much by "
                    "shortening or dropping the bullets least relevant to this "
                    "job and trimming long Skills lines."
                )
                current = body
                continue
            if pages > 1:  # never save a two-page resume; the step is retried
                raise RuntimeError(f"it still came out {pages} pages after the fixes")
            # #226: it must read correctly in resume parsers, not just look right.
            unreadable = resume_check.blocking(
                await asyncio.to_thread(
                    resume_check.check, pdf, expected=detex(body), links=hrefs(body)
                )
            )
            if unreadable:
                problem = (
                    "The PDF doesn't read correctly in resume parsers: "
                    + resume_check.summary(unreadable)
                )
                current = body
                if attempt < MAX_FIXES:
                    continue
                raise RuntimeError(problem)
            self.store.built_tex(
                posting.id,
                tex=tex,
                tex_file=source.filename,
                pdf=pdf,
                preview=await self.latex.preview(pdf),
                now=self.clock(),
            )
            return
        raise RuntimeError(f"the LaTeX wouldn't compile: {problem}")

    async def _build(self, draft: Draft, posting) -> None:
        revising = draft.has_version and bool(draft.notes)
        if not revising and not draft.approved.get("from_bank"):
            raise OldPlanError(OLD_PLAN)
        source = self._latex_source(draft)
        if source is not None:
            await self._build_tex(draft, posting, source)
            return
        doc = await self.write(self.request_for(draft, posting))
        self.store.built(posting.id, doc, now=self.clock())

    async def _save(self, draft: Draft, posting) -> None:
        if draft.tex:  # already compiled from the reader's LaTeX (#224)
            from ..sources.latex_resume import Source, detex

            pdf = self.store.blob(posting.id, "pdf")
            if pdf is None:
                raise RuntimeError("the compiled PDF is missing; build it again")
            owner = self.profiles.get().full_name or "Resume"
            filename = pdf_filename({"name": owner}, posting.company)
            text_ = detex(Source(draft.tex_file, draft.tex).body)
        else:
            pdf = await self.to_pdf(render_html(draft.doc))
            filename = pdf_filename(draft.doc, posting.company)
            text_ = None
        made = self.resumes.upload(
            filename,
            pdf,
            text=text_,
            name=draft.name or f"{posting.company} – {posting.title}",
            made_for=posting.id,
            now=self.clock(),
        )
        why = "Tailored to this job"
        try:  # final now: the job is ready to apply to (#232)
            self.postings.mark_ready(posting.id, made.id, why, now=self.clock())
        except PostingError:  # applied, skipped or ready already: just send it
            self.postings.set_resume(posting.id, made.id, why, now=self.clock())
        self.store.saved(posting.id, made.id, now=self.clock())
        if self.export_dir is not None:  # and a copy to attach from (#228)
            try:
                path = await self._copy_to_folder(draft, posting, pdf)
            except Exception as exc:  # noqa: BLE001 - the save stands; shown
                self.store.export_failed(posting.id, "", first_line(exc))
            else:
                self.store.exported(posting.id, "", path, draft.version)
