"""Companies' own job boards, watched for new jobs (#194).

A *board* is a company's Greenhouse, Lever or Ashby jobs page, added by
pasting its link (``parse_board_link`` recognises it from the URL). The
board sources (``sources/ats_boards.py``) read every watched board's public
JSON every few hours and hand the jobs that fit the job profile to the jobs
inbox (``job_postings``), with the board's ATS as each posting's source.

``job_boards`` keeps, per board, how its last check went: when, how many
jobs were open, how many fit the profile, how many were new to the inbox,
or the error. Only the token is kept from a pasted link; the board's page
and API links are rebuilt from it, so a link can't make the Mac fetch an
arbitrary URL.

Removing a board keeps the jobs it brought in.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from sqlalchemy import Text, UniqueConstraint, delete, update
from sqlmodel import Column, Field, SQLModel, select

from ..db import conflict_insert, create_tables, make_engine, session_scope

GREENHOUSE, LEVER, ASHBY = "greenhouse", "lever", "ashby"
ATS_NAMES: dict[str, str] = {GREENHOUSE: "Greenhouse", LEVER: "Lever", ASHBY: "Ashby"}

# Where each board's page is (rebuilt from its token).
_PAGES = {
    GREENHOUSE: "https://job-boards.greenhouse.io/{}",
    LEVER: "https://jobs.lever.co/{}",
    ASHBY: "https://jobs.ashbyhq.com/{}",
}
_HOSTS = {
    "boards.greenhouse.io": GREENHOUSE,
    "job-boards.greenhouse.io": GREENHOUSE,
    "boards-api.greenhouse.io": GREENHOUSE,
    "jobs.lever.co": LEVER,
    "api.lever.co": LEVER,
    "jobs.ashbyhq.com": ASHBY,
    "api.ashbyhq.com": ASHBY,
}
# A board's token / site / name: what follows the host in its link.
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\- ]{0,99}$")
# Path segments that aren't a board token.
_NOT_TOKENS = {"embed", "v0", "v1", "postings", "posting-api", "job-board", "jobs"}
BAD_LINK = (
    "Paste the company's Greenhouse, Lever or Ashby jobs link "
    "(like https://jobs.lever.co/acme)."
)
MAX_COMPANY = 200


class BoardError(ValueError):
    """A board link or a move that can't be done; the message is shown."""


class BoardRow(SQLModel, table=True):
    __tablename__ = "job_boards"
    __table_args__ = (UniqueConstraint("ats", "token", name="uq_job_boards_ats_token"),)

    id: str = Field(primary_key=True)
    company: str
    ats: str
    token: str
    careers_url: str = Field(sa_column=Column(Text, nullable=False))
    added_at: str
    last_checked_at: str | None = None
    last_error: str = ""
    open_count: int = 0  # jobs listed on the board at the last good check
    match_count: int = 0  # ... of which fit the job profile (the pre-filter)
    last_new: int = 0  # ... of which were new to the jobs inbox


@dataclass(frozen=True)
class BoardLink:
    ats: str
    token: str

    @property
    def careers_url(self) -> str:
        return _PAGES[self.ats].format(quote(self.token))


@dataclass(frozen=True)
class Board:
    id: str
    company: str
    ats: str
    token: str
    careers_url: str
    added_at: datetime
    last_checked_at: datetime | None
    last_error: str
    open_count: int
    match_count: int
    last_new: int

    @property
    def ats_label(self) -> str:
        return ATS_NAMES.get(self.ats, self.ats)

    @property
    def id_prefix(self) -> str:
        """Its postings' ``external_id``s start with this (``"<token>:"``)."""
        return f"{self.token}:"


def _token(ats: str, raw: str) -> str:
    """A token as the ATS expects it: Greenhouse and Ashby ignore case (kept
    lower case, so one board can't be added twice); Lever doesn't."""
    token = unquote(raw).strip()
    if not _TOKEN.match(token) or token.lower() in _NOT_TOKENS:
        raise BoardError(BAD_LINK)
    return token if ats == LEVER else token.lower()


def parse_board_link(url: str) -> BoardLink:
    """The board a careers link points at. Recognised:

    - Greenhouse: ``boards.greenhouse.io/<token>`` and
      ``job-boards.greenhouse.io/<token>`` (also with ``/jobs/<id>``), and
      ``boards.greenhouse.io/embed/job_board?for=<token>``;
    - Lever: ``jobs.lever.co/<site>`` (also a job's link);
    - Ashby: ``jobs.ashbyhq.com/<name>`` (also a job's link);
    - and each one's public API link.

    Anything else raises ``BoardError`` asking for one of those."""
    text = str(url or "").strip()
    if not text:
        raise BoardError(BAD_LINK)
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        raise BoardError(BAD_LINK) from exc
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    ats = _HOSTS.get(host)
    if parts.scheme not in ("http", "https") or ats is None:
        raise BoardError(BAD_LINK)
    segments = [s for s in parts.path.split("/") if s]
    if ats == GREENHOUSE and segments[:1] == ["embed"]:
        # boards.greenhouse.io/embed/job_board?for=<token> (or job_app?for=...)
        raw = (parse_qs(parts.query).get("for") or [""])[0]
    elif host == "boards-api.greenhouse.io":
        # boards-api.greenhouse.io/v1/boards/<token>/jobs
        raw = (
            segments[2]
            if segments[:2] == ["v1", "boards"] and len(segments) > 2
            else ""
        )
    elif host == "api.lever.co":
        # api.lever.co/v0/postings/<site>
        raw = (
            segments[2]
            if segments[:2] == ["v0", "postings"] and len(segments) > 2
            else ""
        )
    elif host == "api.ashbyhq.com":
        # api.ashbyhq.com/posting-api/job-board/<name>
        raw = (
            segments[2]
            if segments[:2] == ["posting-api", "job-board"] and len(segments) > 2
            else ""
        )
    else:
        raw = segments[0] if segments else ""
    return BoardLink(ats, _token(ats, raw))


def company_from_token(token: str) -> str:
    """A readable name when none was given ("acme-labs" -> "Acme Labs")."""
    words = re.split(r"[-_.\s]+", token)
    return " ".join(w[:1].upper() + w[1:] for w in words if w)[:MAX_COMPANY]


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _aware(value: str | None) -> datetime | None:
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(timezone.utc)


def _board(row: BoardRow) -> Board:
    return Board(
        id=row.id,
        company=row.company,
        ats=row.ats,
        token=row.token,
        careers_url=row.careers_url,
        added_at=_aware(row.added_at),
        last_checked_at=_aware(row.last_checked_at),
        last_error=row.last_error,
        open_count=row.open_count,
        match_count=row.match_count,
        last_new=row.last_new,
    )


class JobBoards:
    """The ``job_boards`` table: the boards being watched."""

    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, BoardRow)

    def add(self, url: str, company: str = "", *, now: datetime | None = None) -> Board:
        """Watch the board ``url`` points at, as ``company`` (from its token if
        not given). Raises ``BoardError`` for a link that isn't a board's, or a
        board already watched."""
        link = parse_board_link(url)
        name = " ".join(str(company or "").split()) or company_from_token(link.token)
        if len(name) > MAX_COMPANY:
            raise BoardError("The company name is too long.")
        with session_scope(self._engine) as session:
            got = session.execute(
                conflict_insert(session, BoardRow)
                .values(
                    id="b" + secrets.token_hex(5),
                    company=name,
                    ats=link.ats,
                    token=link.token,
                    careers_url=link.careers_url,
                    added_at=_iso(_now(now)),
                    last_error="",
                    open_count=0,
                    match_count=0,
                    last_new=0,
                )
                .on_conflict_do_nothing(index_elements=["ats", "token"])
                .returning(BoardRow.id)
            ).first()
        if got is None:
            there = self.find(link)
            label = there.company if there else link.token
            raise BoardError(
                f"You're already watching {label}'s {ATS_NAMES[link.ats]} board."
            )
        return self.get(got[0])

    def get(self, board_id: str) -> Board | None:
        with session_scope(self._engine) as session:
            row = session.get(BoardRow, board_id)
            return _board(row) if row else None

    def find(self, link: BoardLink) -> Board | None:
        """The watched board ``link`` points at (``None`` if not watched)."""
        with session_scope(self._engine) as session:
            row = session.exec(
                select(BoardRow).where(
                    BoardRow.ats == link.ats, BoardRow.token == link.token
                )
            ).first()
            return _board(row) if row else None

    def boards(self, ats: str | None = None) -> list[Board]:
        """Every watched board (only ``ats``'s, if given), by company."""
        query = select(BoardRow).order_by(BoardRow.company, BoardRow.id)
        if ats is not None:
            query = query.where(BoardRow.ats == ats)
        with session_scope(self._engine) as session:
            return [_board(row) for row in session.exec(query).all()]

    def waiting(self, ats: str) -> bool:
        """Whether one of ``ats``'s boards was added and not checked yet."""
        with session_scope(self._engine) as session:
            return (
                session.exec(
                    select(BoardRow.id)
                    .where(BoardRow.ats == ats, BoardRow.last_checked_at.is_(None))
                    .limit(1)
                ).first()
                is not None
            )

    def remove(self, board_id: str) -> Board:
        """Stop watching a board (its jobs stay in the inbox). ``KeyError`` if
        there's no such board."""
        board = self.get(board_id)
        if board is None:
            raise KeyError(board_id)
        with session_scope(self._engine) as session:
            session.execute(delete(BoardRow).where(BoardRow.id == board_id))
        return board

    def record_check(
        self,
        board_id: str,
        *,
        now: datetime,
        open_count: int = 0,
        match_count: int = 0,
        new: int = 0,
        error: str = "",
    ) -> None:
        """How a check of the board went: ``open_count`` jobs listed,
        ``match_count`` of them fit the profile and ``new`` were new to the
        inbox; or it failed with ``error`` (the counts from before stay)."""
        values: dict = {"last_checked_at": _iso(now), "last_error": str(error)[:300]}
        if not error:
            values.update(open_count=open_count, match_count=match_count, last_new=new)
        with session_scope(self._engine) as session:
            session.execute(
                update(BoardRow).where(BoardRow.id == board_id).values(**values)
            )
