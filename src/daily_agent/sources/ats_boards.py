"""Reading one job from a company's Greenhouse, Lever or Ashby board, for a
pasted job link (``feed/job_fetch.py``, #242).

Each ATS's public JSON API is read, and its jobs are mapped to
``NewPosting``s (``external_id`` ``"<token>:<job id>"``, apply kind ``ats``):

- Greenhouse: ``boards-api.greenhouse.io/v1/boards/<token>/jobs?content=true``
  (the description is HTML-escaped HTML; one job: ``.../jobs/<id>``);
- Lever: ``api.lever.co/v0/postings/<site>?mode=json`` (one job:
  ``.../<site>/<id>``);
- Ashby: ``api.ashbyhq.com/posting-api/job-board/<name>?includeCompensation=true``
  (no one-job API: the board, then the job on it).

Companies' boards used to be followed for new jobs here (#194). That was
dropped (#286): jobs come only from LinkedIn now.
"""

from __future__ import annotations

import html
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import quote

import httpx

from ..feed.job_applications import ASHBY, ATS_NAMES, GREENHOUSE, LEVER
from ..feed.job_postings import ATS, MAX_SHORT, NewPosting
from ..feed.story_queue import first_line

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
DESCRIPTION_CHARS = 12_000


@dataclass(frozen=True)
class Board:
    """A company's board on one ATS: ``token`` is what follows the host in its
    link (``jobs.lever.co/<token>``)."""

    ats: str
    token: str
    company: str

    @property
    def id_prefix(self) -> str:
        """Its postings' ``external_id``s start with this (``"<token>:"``)."""
        return f"{self.token}:"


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
