"""Companies' Greenhouse, Lever and Ashby job boards as job sources (#194).

One ``BoardSource`` per ATS (``greenhouse``, ``lever``, ``ashby``; its name is
each posting's source). When it's due, it reads every watched board of its
ATS (``feed/job_boards.py``) from the ATS's public JSON API, one board at a
time:

- Greenhouse: ``boards-api.greenhouse.io/v1/boards/<token>/jobs?content=true``
  (the description is HTML-escaped HTML);
- Lever: ``api.lever.co/v0/postings/<site>?mode=json``;
- Ashby: ``api.ashbyhq.com/posting-api/job-board/<name>?includeCompensation=true``.

A board lists every open job, so ``since`` isn't needed: each check maps all
of them to ``NewPosting``s (``external_id`` ``"<token>:<job id>"``, apply kind
``ats``), keeps the newest ``PER_BOARD`` that pass the job profile's cheap
pre-filter (``feed/job_filter.py``), and returns those; ``JobPostings.add``
drops the ones already in the inbox. Jobs of the board's that are no longer
listed are expired (``JobPostings.expire``). Each board's check (open, fit,
new, or its error) is kept on its ``job_boards`` row; one failing board never
stops the others, and the source fails only when every board did.

The interval is ``DAILY_AGENT_JOB_BOARD_HOURS`` (default 4), except that a
newly added board makes its ATS due at once. Requests are polite: a timeout,
one board at a time, and a generic ``User-Agent``. Only the three API hosts
are fetched, with URLs rebuilt from each board's checked token.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote

import httpx

from ..feed.job_boards import ASHBY, ATS_NAMES, GREENHOUSE, LEVER, Board, JobBoards
from ..feed.job_filter import prefilter
from ..feed.job_postings import (
    ATS,
    MAX_SHORT,
    JobPostings,
    NewPosting,
    PostingError,
    dedup_key,
)
from ..feed.job_profile import JobProfile
from ..feed.story_queue import first_line, now_utc

_LOG = logging.getLogger(__name__)

API_URLS = {
    GREENHOUSE: "https://boards-api.greenhouse.io/v1/boards/{}/jobs?content=true",
    LEVER: "https://api.lever.co/v0/postings/{}?mode=json",
    ASHBY: "https://api.ashbyhq.com/posting-api/job-board/{}?includeCompensation=true",
}
_JOB_PAGES = {
    GREENHOUSE: "https://job-boards.greenhouse.io/{}/jobs/{}",
    LEVER: "https://jobs.lever.co/{}/{}",
    ASHBY: "https://jobs.ashbyhq.com/{}/{}",
}
HEADERS = {"User-Agent": "daily-agent job watcher", "Accept": "application/json"}
TIMEOUT_SECONDS = 30.0  # a big company's Ashby board is ~15 MB
DEFAULT_HOURS = 4.0
PER_BOARD = 30  # jobs kept per board per check, newest first
DESCRIPTION_CHARS = 12_000
_OLDEST = datetime.min.replace(tzinfo=timezone.utc)


class BoardFetchError(RuntimeError):
    """A board couldn't be read; the message is shown on its row."""


@dataclass(frozen=True)
class Listed:
    """A job on a board, and when it was posted (or last changed), for
    keeping the newest."""

    posting: NewPosting
    moment: datetime | None


# --- HTML to text --------------------------------------------------------------- #
_BLOCKS = {
    "p",
    "div",
    "br",
    "ul",
    "ol",
    "li",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "tr",
    "table",
    "section",
    "article",
    "blockquote",
    "pre",
    "hr",
}


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._hidden += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._hidden = max(0, self._hidden - 1)
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._hidden:
            self.parts.append(data)


def html_text(markup: str) -> str:
    """Readable text from a job post's HTML: a line per paragraph or heading,
    "- " per list item, no blank lines."""
    parser = _Text()
    parser.feed(str(markup or ""))
    parser.close()
    lines: list[str] = []
    bullet = False
    for raw in "".join(parser.parts).replace("\xa0", " ").splitlines():
        line = " ".join(raw.split())
        if line == "-":  # an item whose text starts in a nested block
            bullet = True
        elif line:
            lines.append(f"- {line}" if bullet else line)
            bullet = False
    return "\n".join(lines)


# --- mapping each ATS's jobs --------------------------------------------------------- #
def _one_line(value: object, limit: int = MAX_SHORT) -> str:
    return " ".join(str(value or "").split())[:limit].strip()


def _moment(value: object) -> datetime | None:
    """An ISO time or epoch milliseconds (Lever) as an aware datetime."""
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            seconds = value / 1000 if value > 1e11 else value
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        if isinstance(value, str) and value.strip():
            moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _location(places: Sequence[object], mode: str = "") -> str:
    """Places joined ("Bengaluru / Remote"), with the work mode if it isn't
    already said ("Bengaluru (Hybrid)")."""
    seen: list[str] = []
    for place in places:
        text = _one_line(place)
        if text and text.lower() not in (s.lower() for s in seen):
            seen.append(text)
    text = " / ".join(seen)
    if mode and mode.lower() not in text.lower():
        text = f"{text} ({mode})" if text else mode
    return _one_line(text)


def _description(*parts: str) -> str:
    """Parts of a post as one text: tidy lines, at most one blank line in a
    row, capped at ``DESCRIPTION_CHARS``."""
    lines: list[str] = []
    for part in parts:
        for raw in str(part or "").replace("\xa0", " ").splitlines() + [""]:
            line = raw.rstrip()
            if line.strip() or (lines and lines[-1]):
                lines.append(line if line.strip() else "")
    return "\n".join(lines).strip()[:DESCRIPTION_CHARS].strip()


def _jobs_list(data: object, ats: str, key: str | None) -> list[dict]:
    jobs = data.get(key) if key and isinstance(data, dict) else data
    if not isinstance(jobs, list):
        raise BoardFetchError(f"{ATS_NAMES[ats]} sent a reply that isn't a job list.")
    return [job for job in jobs if isinstance(job, dict)]


def _posting(board: Board, job_id: object, title: object, **values) -> NewPosting:
    job_id = str(job_id).strip()
    page = _JOB_PAGES[board.ats].format(quote(board.token), quote(job_id, safe=""))
    return NewPosting(
        source=board.ats,
        external_id=f"{board.id_prefix}{job_id}",
        title=_one_line(title),
        company=board.company,
        apply_kind=ATS,
        **{**values, "url": values.get("url") or page},
    )


def greenhouse_jobs(data: object, board: Board) -> list[Listed]:
    """Greenhouse's ``{"jobs": [...]}``: ``content`` is HTML-escaped HTML."""
    found = []
    for job in _jobs_list(data, GREENHOUSE, "jobs"):
        if not job.get("id") or not _one_line(job.get("title")):
            continue
        link = str(job.get("absolute_url") or "").strip()
        posted = _moment(job.get("first_published"))
        found.append(
            Listed(
                _posting(
                    board,
                    job["id"],
                    job["title"],
                    url=link,
                    apply_url=link,
                    location=_location([(job.get("location") or {}).get("name")]),
                    description=_description(
                        html_text(html.unescape(str(job.get("content") or "")))
                    ),
                    posted_at=posted,
                ),
                posted or _moment(job.get("updated_at")),
            )
        )
    return found


_LEVER_MODES = {"remote": "Remote", "hybrid": "Hybrid"}


def lever_jobs(data: object, board: Board) -> list[Listed]:
    """Lever's list of postings: ``text`` is the title, ``createdAt`` epoch
    milliseconds, and the post is the description plus its lists."""
    found = []
    for job in _jobs_list(data, LEVER, None):
        if not job.get("id") or not _one_line(job.get("text")):
            continue
        categories = job.get("categories") or {}
        places = categories.get("allLocations") or [categories.get("location")]
        lists = [
            "\n".join(
                filter(
                    None, (_one_line(item.get("text")), html_text(item.get("content")))
                )
            )
            for item in job.get("lists") or []
            if isinstance(item, dict)
        ]
        created = _moment(job.get("createdAt"))
        found.append(
            Listed(
                _posting(
                    board,
                    job["id"],
                    job["text"],
                    url=str(job.get("hostedUrl") or "").strip(),
                    apply_url=str(job.get("applyUrl") or "").strip(),
                    location=_location(
                        places if isinstance(places, list) else [places],
                        _LEVER_MODES.get(str(job.get("workplaceType") or ""), ""),
                    ),
                    description=_description(
                        job.get("descriptionPlain")
                        or html_text(job.get("description") or ""),
                        *lists,
                        job.get("additionalPlain")
                        or html_text(job.get("additional") or ""),
                    ),
                    posted_at=created,
                ),
                created,
            )
        )
    return found


def ashby_jobs(data: object, board: Board) -> list[Listed]:
    """Ashby's ``{"jobs": [...]}``; unlisted jobs are left out, and the pay
    (``compensationTierSummary``) leads the description."""
    found = []
    for job in _jobs_list(data, ASHBY, "jobs"):
        if job.get("isListed") is False:
            continue
        if not job.get("id") or not _one_line(job.get("title")):
            continue
        mode = str(job.get("workplaceType") or "")
        if not mode and job.get("isRemote"):
            mode = "Remote"
        secondary = [
            s.get("location")
            for s in job.get("secondaryLocations") or []
            if isinstance(s, dict)
        ]
        pay = ""
        if job.get("shouldDisplayCompensationOnJobPostings") is not False:
            comp = job.get("compensation") or {}
            pay = _one_line(
                comp.get("compensationTierSummary")
                or comp.get("scrapeableCompensationSalarySummary")
            )
        published = _moment(job.get("publishedAt"))
        found.append(
            Listed(
                _posting(
                    board,
                    job["id"],
                    job["title"],
                    url=str(job.get("jobUrl") or "").strip(),
                    apply_url=str(job.get("applyUrl") or "").strip(),
                    location=_location(
                        [job.get("location"), *secondary],
                        mode if mode in ("Remote", "Hybrid") else "",
                    ),
                    description=_description(
                        f"Compensation: {pay}" if pay else "",
                        job.get("descriptionPlain")
                        or html_text(job.get("descriptionHtml") or ""),
                    ),
                    posted_at=published,
                ),
                published,
            )
        )
    return found


_PARSERS: dict[str, Callable[[object, Board], list[Listed]]] = {
    GREENHOUSE: greenhouse_jobs,
    LEVER: lever_jobs,
    ASHBY: ashby_jobs,
}


async def fetch_board(client: httpx.AsyncClient, board: Board) -> list[Listed]:
    """Every job listed on ``board``; raises ``BoardFetchError``."""
    label = ATS_NAMES[board.ats]
    url = API_URLS[board.ats].format(quote(board.token, safe=""))
    try:
        res = await client.get(url)
    except httpx.HTTPError as exc:
        raise BoardFetchError(
            f"Couldn't reach {label}: {first_line(exc) or type(exc).__name__}"
        ) from exc
    if res.status_code == 404:
        raise BoardFetchError(
            f"{label} has no job board called {board.token!r}; check the link."
        )
    if res.status_code >= 400:
        raise BoardFetchError(f"{label} answered {res.status_code}.")
    try:
        data = res.json()
    except ValueError as exc:
        raise BoardFetchError(f"{label} sent a reply that isn't JSON.") from exc
    return _PARSERS[board.ats](data, board)


# --- the source ---------------------------------------------------------------------- #
class BoardSource:
    """A ``JobSource`` for every watched board on one ATS."""

    def __init__(
        self,
        db_path: str | Path,
        ats: str,
        *,
        every: timedelta = timedelta(hours=DEFAULT_HOURS),
        per_board: int = PER_BOARD,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] = now_utc,
    ) -> None:
        if ats not in API_URLS:
            raise ValueError(f"Unknown job board system {ats!r}.")
        self.name = ats
        self.ats = ats
        self.every = every
        self.per_board = max(1, per_board)
        self.boards = JobBoards(db_path)
        self.postings = JobPostings(db_path)
        self.profiles = JobProfile(db_path)
        self._transport = transport
        self.clock = clock

    @property
    def interval(self) -> timedelta:
        """``every``, but due at once while a new board waits for its first
        check (a check stamps every board, so this can't repeat)."""
        return timedelta(0) if self.boards.waiting(self.ats) else self.every

    async def find(self, *, since: datetime | None) -> list[NewPosting]:
        """The jobs that fit the profile on every board of this ATS (newest
        ``per_board`` each). Boards list every open job, so ``since`` isn't
        used; duplicates are dropped by ``JobPostings.add``."""
        boards = self.boards.boards(self.ats)
        if not boards:
            return []
        profile = self.profiles.get()
        found: list[NewPosting] = []
        failed: list[str] = []
        async with httpx.AsyncClient(
            transport=self._transport,
            timeout=TIMEOUT_SECONDS,
            headers=HEADERS,
            follow_redirects=True,
        ) as client:
            for board in boards:
                try:
                    listed = await fetch_board(client, board)
                except Exception as exc:  # noqa: BLE001 - recorded; others go on
                    error = first_line(exc)
                    self.boards.record_check(board.id, now=self.clock(), error=error)
                    failed.append(f"{board.company}: {error}")
                    _LOG.warning("Job board %s (%s): %s", board.company, board.ats, exc)
                    continue
                found.extend(self._checked(board, listed, profile))
        if failed and len(failed) == len(boards):
            raise BoardFetchError("; ".join(failed))
        return found

    def _checked(self, board: Board, listed: list[Listed], profile) -> list[NewPosting]:
        """A board that was read: expire what's gone, keep what fits, and
        record the check."""
        listed = sorted(listed, key=lambda item: item.moment or _OLDEST, reverse=True)
        postings = [item.posting for item in listed]
        kept = prefilter(postings, profile, cap=self.per_board)
        self.postings.expire(
            self.ats,
            {p.external_id for p in postings},
            prefix=board.id_prefix,
            reason=f"No longer on {board.company}'s {board.ats_label} board",
            now=self.clock(),
        )
        new = self._new_among(kept)
        self.boards.record_check(
            board.id,
            now=self.clock(),
            open_count=len(postings),
            match_count=len(kept),
            new=new,
        )
        _LOG.info(
            "Job board %s (%s): %d open, %d fit the profile, %d new",
            board.company,
            board.ats,
            len(postings),
            len(kept),
            new,
        )
        return kept

    def _new_among(self, kept: list[NewPosting]) -> int:
        """How many of ``kept`` aren't in the inbox yet (nor twice in it)."""
        keys: set[str] = set()
        new = 0
        for posting in kept:
            key = dedup_key(posting.company, posting.title, posting.location)
            if key in keys:
                continue
            keys.add(key)
            try:
                if self.postings.duplicate_of(posting) is None:
                    new += 1
            except PostingError:
                pass  # unusable; JobSync reports it when it's added
        return new


def board_sources(
    db_path: str | Path,
    *,
    hours: float = DEFAULT_HOURS,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], datetime] = now_utc,
) -> list[BoardSource]:
    """The Greenhouse, Lever and Ashby sources, checked every ``hours``."""
    every = timedelta(hours=max(0.25, float(hours)))
    return [
        BoardSource(db_path, ats, every=every, transport=transport, clock=clock)
        for ats in (GREENHOUSE, LEVER, ASHBY)
    ]
