"""LinkedIn jobs from LinkedIn's public job search, logged out (#257).

LinkedIn's job-alert emails (#195) bring few jobs; its search brings many.
This source reads LinkedIn's **public guest search** (what the logged-out
jobs page loads more results from), **never signed in**: no account and no
cookies, so the reader's LinkedIn account is never involved.

- **Queries** come from the job profile: each role in each city, then remote
  in India when remote is fine (``queries``). Roles that need the same words
  ("SDE2", "Software Engineer") are one query, searched with the plainest
  spelling; "LLM/GenAI Engineer" is two ("LLM Engineer", "GenAI Engineer");
  a role that's only "Developer" or "Engineer" isn't searched (that's every
  job; it still widens the title filter). Each query asks for jobs posted in
  the last 24 hours at associate or mid-senior level (``f_TPR``, ``f_E``).
- **Rotation.** A check runs only ``per_check`` of the queries, the next
  ones in turn: which ones follows from the check's time slot (one slot per
  ``interval``), so nothing is stored and a restart doesn't start over.
- **Pages.** Up to ``pages`` pages of 10 per query. A short page ends the
  query, and so does a page with nothing that wasn't already known.
- **Filter.** Results go through ``job_filter.prefilter`` (titles, cities,
  avoid words); jobs already in the inbox (this id, or the same job from
  elsewhere) are dropped; the newest ``max_new`` left are read in full from
  the job's public page, the card's own link: the description, and how it's
  applied to (``read_guest_page`` parses it; the guest ``jobPosting`` API
  refused this IP in testing while the public page answered). Each new job
  costs a Claude score, hence the cap. Searching stops once that many are
  waiting to be read.
- **Pacing.** One request at a time, 3-8 s apart (random), no cookies, with
  a browser's User-Agent, sent through the system's ``curl``
  (``CurlTransport``: LinkedIn refuses Python's own HTTP stack, whatever its
  headers). A 429 / 999, the sign-in wall or a challenge page stops the check
  at once (``SourceStopped``): the jobs already read are kept, the stop is
  recorded in ``job_sources``, and the next check waits ``STOPPED_WAIT``.

Postings are ``source="linkedin"`` with LinkedIn's job id, like the email
alerts, so a job found both ways is one job. Checks are recorded under their
own name, ``linkedin_search``, so the two sources keep separate intervals and
errors. Wired only where ``claude`` runs (the Mac; ``cli._job_sync``), so the
requests come from the home IP, never the server.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx

from ..feed.job_filter import prefilter, role_words, words
from ..feed.job_postings import (
    JobPostings,
    NewPosting,
    PostingError,
    SourceStopped,
    city_of,
)
from ..feed.job_profile import JobProfile, Profile
from .curl_transport import CurlTransport
from .linkedin_alerts import (
    GUEST_HEADERS,
    JOB_URL,
    MAX_SHORT,
    SOURCE,
    THROTTLED,
    TIMEOUT,
    GuestJob,
    Node,
    Throttled,
    job_id_of,
    parse_html,
    posted_at,
    read_guest_page,
    text_of,
)

_LOG = logging.getLogger(__name__)

NAME = "linkedin_search"  # its checks in job_sources; its jobs are SOURCE
SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
PAGE_SIZE = 10  # results per page; a shorter page is the last
POSTED_WITHIN = "r86400"  # f_TPR: the last 24 hours
LEVELS = "3,4"  # f_E: associate, mid-senior
REMOTE_ONLY = "2"  # f_WT: remote
COUNTRY = "India"  # where remote jobs are searched (the reader is in India)
# An ordinary browser's request headers; still no cookies.
HEADERS = {
    **GUEST_HEADERS,
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}

DEFAULT_HOURS = 2.5
QUERIES = 3  # searches per check
PAGES = 1  # pages per search
MAX_NEW = 15  # new jobs read in full (so scored) per check
PAUSE = (3.0, 8.0)  # seconds between requests
STOPPED = "LinkedIn stopped the search"  # how a stop's error starts
# LinkedIn's guest limits are per IP and short-lived; skip a couple of checks.
STOPPED_WAIT = timedelta(hours=6)

_URN = re.compile(r"urn:li:jobPosting:(\d+)")
_SIGN_IN = re.compile(r"authwall|login|signup|checkpoint", re.IGNORECASE)
# A page with no jobs that says one of these is LinkedIn refusing, not "no
# results" (its challenge is a script that reloads the page).
_CHALLENGE = re.compile(
    r"authwall|checkpoint|challenge|captcha|http-equiv=[\"']?refresh", re.IGNORECASE
)
_BRACKETS = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_SLASH = re.compile(r"\s*/\s*")
# A role whose words are only these isn't searched: it would be every job.
_TOO_BROAD = frozenset({"engineer"})


# --- queries ----------------------------------------------------------------------- #
@dataclass(frozen=True)
class Query:
    keywords: str  # "Backend Engineer"
    place: str  # "Bengaluru", or COUNTRY for remote
    remote: bool = False

    def params(self, start: int = 0) -> dict[str, str]:
        params = {
            "keywords": self.keywords,
            "location": self.place,
            "f_TPR": POSTED_WITHIN,
            "f_E": LEVELS,
        }
        if self.remote:
            params["f_WT"] = REMOTE_ONLY
        params["start"] = str(start)
        return params

    @property
    def label(self) -> str:
        return f"{self.keywords} in {'remote ' if self.remote else ''}{self.place}"


def keywords_for(role: str) -> list[str]:
    """What a role is searched as: without bracketed notes, and one search
    per alternative ("LLM/GenAI Engineer" -> "LLM Engineer", "GenAI
    Engineer")."""
    plain = " ".join(_SLASH.sub("/", _BRACKETS.sub(" ", str(role or ""))).split())
    parts = plain.split(" ")
    for i, part in enumerate(parts):
        if "/" in part:
            found: list[str] = []
            for alternative in filter(None, part.split("/")):
                found += keywords_for(
                    " ".join([*parts[:i], alternative, *parts[i + 1 :]])
                )
            return found
    return [plain] if plain else []


def _plainness(keywords: str, needed: frozenset[str]) -> tuple[int, int]:
    """How plainly ``keywords`` says its words (lower is plainer): words
    beyond the ones needed ("2", "II") first, then shorter is less plain
    (an abbreviation)."""
    return (sum(1 for w in words(keywords) if w not in needed), -len(keywords))


def queries(profile: Profile) -> list[Query]:
    """Every search the profile asks for, in order: each role (once per set
    of words a title needs) in each city, then remote in India when remote
    is fine. With no cities and no remote, India as a whole."""
    spelled: dict[frozenset[str], str] = {}  # first seen order
    for role in profile.roles:
        for keywords in keywords_for(role):
            needed = frozenset(role_words(keywords))
            if not needed or needed <= _TOO_BROAD:
                continue
            best = spelled.get(needed)
            if best is None or _plainness(keywords, needed) < _plainness(best, needed):
                spelled[needed] = keywords
    places: dict[str, Query] = {}
    for city in profile.locations:
        city = " ".join(str(city or "").split())
        if city and city_of(city) not in places and city_of(city) != "remote":
            places[city_of(city)] = Query("", city)  # remote: remote_ok says
    if profile.remote_ok:
        places["remote"] = Query("", COUNTRY, remote=True)
    if not places:
        places["india"] = Query("", COUNTRY)
    return [
        replace(where, keywords=keywords)
        for keywords in spelled.values()
        for where in places.values()
    ]


# --- the search page --------------------------------------------------------------- #
@dataclass(frozen=True)
class SearchCard:
    """A job as the search results show it."""

    job_id: str
    title: str
    company: str = ""
    location: str = ""
    posted: str = ""  # "22 hours ago"
    listed_on: str = ""  # "2026-12-04"
    link: str = ""  # its public page: https://in.linkedin.com/jobs/view/<slug>-<id>


def _short(text: str) -> str:
    return text[:MAX_SHORT].strip()


def _card_link(node: Node) -> str:
    """The card's link to the job's public page, without tracking params."""
    link = next((n for n in node.walk() if n.tag == "a" and n.attrs.get("href")), None)
    if link is None:
        return ""
    parts = urlsplit(link.attrs["href"])
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not (
        host == "linkedin.com" or host.endswith(".linkedin.com")
    ):
        return ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _card_id(node: Node, link: str) -> str:
    urn = _URN.search(node.attrs.get("data-entity-urn", ""))
    return urn.group(1) if urn else job_id_of(link)


def parse_search_page(markup: str) -> list[SearchCard]:
    """A ``seeMoreJobPostings/search`` page's jobs, in order, once each."""
    cards: dict[str, SearchCard] = {}
    for node in parse_html(markup).walk():
        if "base-search-card" not in node.classes and not node.attrs.get(
            "data-entity-urn"
        ):
            continue
        link = _card_link(node)
        job = _card_id(node, link)
        if not job or job in cards:
            continue
        when = next((n for n in node.walk() if n.tag == "time"), None)
        card = SearchCard(
            job_id=job,
            title=_short(text_of(node.first("base-search-card__title"))),
            company=_short(text_of(node.first("base-search-card__subtitle"))),
            location=_short(text_of(node.first("job-search-card__location"))),
            posted=text_of(when),
            listed_on=when.attrs.get("datetime", "") if when is not None else "",
            link=link if job_id_of(link) == job else "",
        )
        if card.title:
            cards[job] = card
    return list(cards.values())


async def search_page(
    client: httpx.AsyncClient, query: Query, start: int = 0
) -> list[SearchCard]:
    """One page of a search's results (``[]`` past the last). Raises
    ``Throttled`` on a 429 / 999, the sign-in wall, a challenge page, or no
    connection."""
    client.cookies.clear()  # never send cookies back
    try:
        reply = await client.get(SEARCH_URL, params=query.params(start))
    except httpx.HTTPError as exc:
        raise Throttled(f"couldn't reach LinkedIn ({type(exc).__name__})") from exc
    if reply.status_code in THROTTLED:
        raise Throttled(f"LinkedIn said {reply.status_code}")
    if reply.is_redirect:
        if _SIGN_IN.search(reply.headers.get("location", "")):
            raise Throttled("LinkedIn asked to sign in")
        return []
    if reply.status_code != 200:
        return []  # past the last page (400), a hiccup: this search ends
    cards = parse_search_page(reply.text)
    if not cards and _CHALLENGE.search(reply.text):
        raise Throttled("LinkedIn showed a challenge page")
    return cards


# --- the source -------------------------------------------------------------------- #
@dataclass
class SearchRun:
    """How the last ``find`` went (for logs)."""

    queries: list[str] = field(default_factory=list)  # their labels
    pages: int = 0  # search pages fetched
    listed: int = 0  # distinct jobs on them
    unfit: int = 0  # didn't fit the profile
    known: int = 0  # already in the inbox
    read: int = 0  # read in full: these are returned
    gone: int = 0  # job page not usable (closed, ...)
    stopped: str = ""  # why the check stopped early

    def summary(self) -> str:
        text = (
            f"{len(self.queries)} search(es), {self.pages} page(s), "
            f"{self.listed} job(s): {self.unfit} didn't fit your profile, "
            f"{self.known} already in the inbox, {self.read} read in full"
        )
        if self.gone:
            text += f", {self.gone} job page(s) not usable"
        if self.stopped:
            text += f"; stopped: {self.stopped}"
        return text


Sleep = Callable[[float], Awaitable[None]]


def _stop_reason(exc: Throttled) -> str:
    """The error a stop is recorded with. Only LinkedIn's own refusals start
    with ``STOPPED`` (and so wait ``STOPPED_WAIT``); no connection is tried
    again at the usual time."""
    if isinstance(exc.__cause__, httpx.HTTPError):
        return str(exc)
    return f"{STOPPED}: {exc}"


class LinkedInSearch:
    """A ``JobSource``: LinkedIn's public job search, for the job profile."""

    name = NAME

    def __init__(
        self,
        db_path: str | Path,
        *,
        every: timedelta = timedelta(hours=DEFAULT_HOURS),
        per_check: int = QUERIES,
        pages: int = PAGES,
        max_new: int = MAX_NEW,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
        pause: Callable[[], float] = lambda: random.uniform(*PAUSE),
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.postings = JobPostings(db_path)
        self.profiles = JobProfile(db_path)
        self.every = every
        self.per_check = max(1, per_check)
        self.pages = max(1, pages)
        self.max_new = max(0, max_new)
        self.transport = transport or CurlTransport(timeout=TIMEOUT)
        self.sleep = sleep
        self.pause = pause
        self.clock = clock
        self.last_run = SearchRun()

    @property
    def interval(self) -> timedelta:
        """``every``; at least ``STOPPED_WAIT`` after LinkedIn stopped a
        check."""
        state = self.postings.source_state(self.name)
        if state is not None and state.last_error.startswith(STOPPED):
            return max(self.every, STOPPED_WAIT)
        return self.every

    def pick(self, every: list[Query], now: datetime) -> list[Query]:
        """This check's queries: ``per_check`` of them, the next in turn
        for ``now``'s time slot."""
        if len(every) <= self.per_check:
            return list(every)
        slot = int(now.timestamp() // max(self.every.total_seconds(), 60.0))
        start = slot * self.per_check % len(every)
        return [every[(start + i) % len(every)] for i in range(self.per_check)]

    async def find(self, *, since: datetime | None) -> list[NewPosting]:
        """New jobs from this check's searches, read in full. Each search
        covers the last 24 hours, so ``since`` isn't used. Raises
        ``SourceStopped`` (with the jobs read so far) when LinkedIn refuses."""
        run = self.last_run = SearchRun()
        profile = self.profiles.get()
        picked = self.pick(queries(profile), self.clock())
        run.queries = [q.label for q in picked]
        found: list[NewPosting] = []
        if not picked or not self.max_new:
            return found
        try:
            async with httpx.AsyncClient(
                transport=self.transport,
                timeout=TIMEOUT,
                follow_redirects=False,
                headers=HEADERS,
            ) as client:
                links: dict[str, str] = {}
                fresh = await self.search(client, picked, profile, run, links)
                await self.read(client, fresh, found, run, links)
        except Throttled as exc:
            run.stopped = _stop_reason(exc)
            _LOG.warning("LinkedIn search: %s", run.summary())
            raise SourceStopped(run.stopped, found) from exc
        _LOG.info("LinkedIn search: %s", run.summary())
        return found

    async def _rest(self, run: SearchRun) -> None:
        """The pause before every request but a check's first."""
        if run.pages or run.read or run.gone:
            await self.sleep(self.pause())

    async def search(
        self,
        client: httpx.AsyncClient,
        picked: list[Query],
        profile: Profile,
        run: SearchRun,
        links: dict[str, str],
    ) -> list[NewPosting]:
        """The jobs ``picked`` find that fit the profile and aren't in the
        inbox, as the search shows them: the newest ``max_new``. Each job's
        public page goes into ``links``."""
        seen: set[str] = set()
        fresh: list[NewPosting] = []
        for query in picked:
            for page in range(self.pages):
                if len(fresh) >= self.max_new:
                    break
                await self._rest(run)
                cards = await search_page(client, query, page * PAGE_SIZE)
                run.pages += 1
                listed = [self._posting(c) for c in cards if c.job_id not in seen]
                seen.update(c.job_id for c in cards)
                links.update((c.job_id, c.link) for c in cards if c.link)
                run.listed += len(listed)
                fits = prefilter(listed, profile, cap=len(listed))
                run.unfit += len(listed) - len(fits)
                new = [p for p in fits if not self._known(p)]
                run.known += len(fits) - len(new)
                fresh += new
                unknown = len(listed) - (len(fits) - len(new))
                if len(cards) < PAGE_SIZE or not unknown:
                    break  # the last page, or nothing past what's known
        now = self.clock()
        fresh.sort(key=lambda p: p.posted_at or now - timedelta(days=365), reverse=True)
        return fresh[: self.max_new]

    async def read(
        self,
        client: httpx.AsyncClient,
        fresh: list[NewPosting],
        found: list[NewPosting],
        run: SearchRun,
        links: dict[str, str],
    ) -> None:
        """Each of ``fresh`` with its public job page read (the card's link,
        as a browser would open it), into ``found`` as it goes, so a stop
        keeps what was read."""
        for posting in fresh:
            await self._rest(run)
            page = await read_guest_page(
                client,
                posting.external_id,
                url=links.get(posting.external_id) or posting.url,
            )
            if page is None or not page.usable:
                run.gone += 1
                continue
            full = self._full(posting, page)
            if full is None:
                run.gone += 1
                continue
            found.append(full)
            run.read += 1

    def _posting(self, card: SearchCard) -> NewPosting:
        when = posted_at(card.posted, self.clock())
        if when is None and card.listed_on:
            try:
                when = datetime.fromisoformat(card.listed_on).replace(
                    tzinfo=timezone.utc
                )
            except ValueError:
                when = None
        return NewPosting(
            source=SOURCE,
            external_id=card.job_id,
            url=JOB_URL.format(id=card.job_id),
            title=card.title,
            company=card.company,
            location=card.location,
            posted_at=when,
        )

    def _full(self, posting: NewPosting, page: GuestJob) -> NewPosting | None:
        """``posting`` with its job page's description and apply info."""
        company = posting.company or page.company
        if not company:
            return None
        return replace(
            posting,
            title=posting.title or page.title,
            company=company,
            location=posting.location or page.location,
            description=page.description,
            apply_url=page.apply_url,
            apply_kind=page.apply_kind,
            posted_at=posting.posted_at or posted_at(page.posted, self.clock()),
        )

    def _known(self, posting: NewPosting) -> bool:
        """Already in the inbox (this job id, or the same job from elsewhere)."""
        try:
            return self.postings.duplicate_of(posting) is not None
        except PostingError:
            return False
