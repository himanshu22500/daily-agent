"""Naukri jobs, read from the reader's own logged-in session (#236).

The reader logs in once, in a Chrome profile kept only for this
(``PROFILE_DIR``, never their everyday Chrome): ``daily-agent jobs login``
opens it, and the site's cookies stay in it. No password is ever stored.
Then every ``DAILY_AGENT_JOB_PORTAL_HOURS`` (default 2), on the Mac, the
source opens that profile headless and reads the jobs Naukri already
recommends to the reader, the way its own pages do: the Recommended jobs page, then each of its tabs (preferences,
  profile, similar jobs, handpicked, based on applies): ``POST
  /jobapi/v2/search/recom-jobs`` with the tab's ``clusterId``, asked from inside
  the page. Then a few keyword searches (#256) from the job profile, taking
  turns from check to check: each search's page is opened and the search answer
  it fetches (``/jobapi/v3/search``) kept, since that API refuses requests that
  don't come from Naukri's own page. A job's full post (``/jobapi/v4/job/<id>``)
  needs a token Naukri's own page makes, so it's read by opening the job's page
  and keeping that response.

The list goes through the job profile's cheap pre-filter
(``feed/job_filter.py``); jobs already in the inbox are dropped, and only the
first ``reads`` new ones (newest first on Naukri) have their full post read,
a few seconds apart. The rest wait for the next check. A post that can't be
read keeps the list's summary.

**The source only reads.** It never applies, saves, follows or messages
anything. Jobs applied to on Naukri itself (with the resume on the reader's
Naukri profile) aren't used any more (#283): only the ones that send
applicants to the company's own site get an apply link (``naukri_full``);
the rest are skipped at scoring (``feed/job_sync.py``). Instahyre (#236,
#238) was dropped then too: its jobs can only be applied to on Instahyre.

**It stops at once** when a site signs the reader out (its login page, a 401)
or refuses the check (Akamai's "Access Denied", Cloudflare's "Just a moment",
a CAPTCHA, 403/406/429). The source's error then says so (``/jobs`` shows it)
and the next check waits ``STOPPED_WAIT`` (a day), unless the reader logs in
again with ``daily-agent jobs login``, which checks straight after.

Headless Chrome names itself ``HeadlessChrome`` in its user agent, and
Naukri refuses that; the browser uses the installed Chrome's ordinary user agent
instead. Playwright is imported only when the browser opens, so the feed
server never loads it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from collections.abc import Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol
from urllib.parse import quote, urlencode, urljoin, urlsplit

from ..feed.job_filter import avoided, prefilter, role_words, title_fits
from ..feed.job_postings import (
    _CITY_ALIASES,
    EXTERNAL,
    MAX_SHORT,
    UNKNOWN,
    JobPostings,
    NewPosting,
    PostingError,
    apply_kind_for,
    source_label,
)
from ..feed.job_profile import JobProfile, Profile
from .ats_boards import html_text
from .browser_lock import locked

_LOG = logging.getLogger(__name__)

NAUKRI = "naukri"
PORTALS = (NAUKRI,)
PROFILE_DIR = Path.home() / ".local" / "state" / "daily-agent" / "jobs-browser"
LOGIN_URLS = {
    NAUKRI: "https://www.naukri.com/nlogin/login",
}

DEFAULT_HOURS = 2.0
STOPPED_WAIT = timedelta(hours=24)
READS = 25  # full posts read per site per check
PAUSE = (3.0, 6.0)  # seconds between pages
DESCRIPTION_CHARS = 12_000
LOAD_TIMEOUT_MS = 45_000
CAPTURE_WAIT_MS = 20_000

# --- Naukri --------------------------------------------------------------------- #
NAUKRI_BASE = "https://www.naukri.com/"
NAUKRI_RECOMMENDED = "https://www.naukri.com/mnjuser/recommendedjobs"
NAUKRI_RECOM_API = "https://www.naukri.com/jobapi/v2/search/recom-jobs"
NAUKRI_RECOM_CAPTURE = r"/jobapi/v2/search/recom-jobs"
NAUKRI_JOB_CAPTURE = r"/jobapi/v4/job/{id}\b"
# The Recommended jobs tabs, when the page doesn't list them itself.
NAUKRI_CLUSTERS = ("preference", "profile", "similar_jobs", "RecoCID_recommended")
# The headers Naukri's own page sends with recom-jobs.
NAUKRI_HEADERS = {
    "appid": "105",
    "systemid": "Naukri",
    "accept": "application/json",
    "content-type": "application/json",
    "gid": "LOCATION,INDUSTRY,EDUCATION,FAREA_ROLE",
    "x-requested-with": "XMLHttpRequest",
}
_NAUKRI_ID = re.compile(r"^\d{6,20}$")
IST = timezone(timedelta(hours=5, minutes=30))
# Keyword searches (#256): the answer a search page fetches, how many searches
# a check runs (they take turns), and how fresh their jobs must be (days).
NAUKRI_SEARCH_CAPTURE = r"/jobapi/v3/search\b"
NAUKRI_SEARCHES = 4
NAUKRI_JOB_AGE = 3
# Backend and AI searches besides the profile's own roles; each one runs only
# when its title would fit those roles (so the pre-filter would keep its jobs).
NAUKRI_KEYWORDS = (
    "Backend Developer",
    "Golang Developer",
    "Java Backend Developer",
    "Node Developer",
    "Python Developer",
    "AI Engineer",
    "LLM Engineer",
    "Generative AI Engineer",
)

# --- why a check stopped -------------------------------------------------------- #
_BLOCKED_TITLES = re.compile(
    r"access denied|just a moment|attention required|are you a robot|captcha"
    r"|verify you are human|request blocked",
    re.I,
)
_LOGIN_PATHS = re.compile(r"^/(nlogin|login)\b", re.I)
_SIGNED_OUT = "Signed out of {label}"
_REFUSED = "{label} refused the check"


def signed_out(site: str) -> str:
    return (
        _SIGNED_OUT.format(label=source_label(site))
        + ": on the Mac, run `daily-agent jobs login` to log in again."
    )


def refused(site: str, why: str) -> str:
    return (
        _REFUSED.format(label=source_label(site))
        + f" ({why}); next try in a day, or sooner after `daily-agent jobs login`."
    )


def stopped(site: str, error: str) -> bool:
    """Whether a source's last error was a stop (signed out or refused)."""
    label = source_label(site)
    return error.startswith(
        (_SIGNED_OUT.format(label=label), _REFUSED.format(label=label))
    )


class PortalStopped(RuntimeError):
    """The site signed the reader out or refused the check; the message says
    what to do."""


# --- the browser ---------------------------------------------------------------- #
@dataclass
class Loaded:
    """A page that was opened: where it ended up, its title, and the JSON
    bodies of the responses it was asked to keep."""

    url: str
    title: str
    captured: list[object] = field(default_factory=list)


@dataclass
class Fetched:
    """A request made from inside the page: its status and JSON body (or
    ``None`` when it wasn't JSON)."""

    status: int
    body: object | None = None


class Browser(Protocol):
    async def goto(self, url: str, *, capture: str = "") -> Loaded: ...

    async def fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        body: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> Fetched: ...


BrowserFactory = Callable[[], AbstractAsyncContextManager[Browser]]

_FETCH_JS = r"""
async ([url, method, body, headers]) => {
  const r = await fetch(url, {method, body, headers, credentials: 'include'});
  return {status: r.status, text: await r.text()};
}
"""

_USER_AGENT = ""  # the installed Chrome's ordinary user agent, once known


def ordinary_user_agent(agent: str) -> str:
    """``agent`` without headless Chrome's tell."""
    return agent.replace("HeadlessChrome/", "Chrome/")


class ChromeBrowser:
    """The installed Chrome on ``PROFILE_DIR`` (Playwright, ``channel="chrome"``),
    one page, as an async context manager."""

    def __init__(self, profile_dir: Path | None = None, *, headless: bool = True):
        self.profile_dir = Path(profile_dir or PROFILE_DIR)
        self.headless = headless
        self._pw = None
        self._context = None
        self._page = None

    async def _launch(self, user_agent: str | None):
        return await self._pw.chromium.launch_persistent_context(
            str(self.profile_dir),
            channel="chrome",
            headless=self.headless,
            user_agent=user_agent,
            viewport={"width": 1280, "height": 900},
            locale="en-US",
            accept_downloads=False,
            # An ordinary Chrome: no "controlled by automated software" bar.
            ignore_default_args=["--enable-automation"],
            args=["--disable-blink-features=AutomationControlled"],
        )

    async def __aenter__(self) -> ChromeBrowser:
        global _USER_AGENT
        from playwright.async_api import async_playwright  # Mac only

        if not self.profile_dir.is_dir():
            raise PortalStopped(
                "No saved job-site session on this machine: run "
                "`daily-agent jobs login` on the Mac."
            )
        self._pw = await async_playwright().start()
        try:
            agent = _USER_AGENT if self.headless else None
            self._context = await self._launch(agent or None)
            if self.headless and not agent:
                page = await self._page_of(self._context)
                seen = await page.evaluate("navigator.userAgent")
                _USER_AGENT = ordinary_user_agent(seen)
                if _USER_AGENT != seen:
                    await self._context.close()
                    self._context = await self._launch(_USER_AGENT)
            self._page = await self._page_of(self._context)
            self._page.set_default_timeout(LOAD_TIMEOUT_MS)
        except BaseException:
            await self.__aexit__(None, None, None)
            raise
        return self

    @staticmethod
    async def _page_of(context):
        return context.pages[0] if context.pages else await context.new_page()

    async def __aexit__(self, *exc) -> None:
        try:
            if self._context is not None:
                await self._context.close()
        finally:
            self._context = self._page = None
            if self._pw is not None:
                await self._pw.stop()
                self._pw = None

    async def goto(self, url: str, *, capture: str = "") -> Loaded:
        page = self._page
        wanted = re.compile(capture) if capture else None
        kept: list = []

        def keep(response) -> None:
            if wanted is not None and wanted.search(response.url):
                kept.append(response)

        page.on("response", keep)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=LOAD_TIMEOUT_MS)
            if wanted is not None:
                waited = 0
                while not kept and waited < CAPTURE_WAIT_MS:
                    if _LOGIN_PATHS.search(urlsplit(page.url).path):
                        break  # signed out: what was wanted won't come
                    await page.wait_for_timeout(500)
                    waited += 500
            await page.wait_for_timeout(1500)  # the page settles
        finally:
            page.remove_listener("response", keep)
        bodies: list[object] = []
        for response in kept:
            try:
                bodies.append(await response.json())
            except Exception:  # noqa: BLE001 - not JSON (a block page): skipped
                continue
        return Loaded(url=page.url, title=await page.title(), captured=bodies)

    async def fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        body: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> Fetched:
        got = await self._page.evaluate(_FETCH_JS, [url, method, body, headers or {}])
        try:
            parsed = json.loads(got["text"])
        except (TypeError, ValueError):
            parsed = None
        return Fetched(status=int(got["status"]), body=parsed)


def chrome(*, headless: bool = True, profile_dir: Path | None = None) -> BrowserFactory:
    # One opener of the profile at a time: finding and applying share it (#259).
    return lambda: locked(ChromeBrowser(profile_dir, headless=headless))


# --- stops ---------------------------------------------------------------------- #
def page_stop(site: str, page: Loaded) -> str:
    """Why an opened page means the check must stop ("" if it doesn't)."""
    if _LOGIN_PATHS.search(urlsplit(page.url).path):
        return signed_out(site)
    match = _BLOCKED_TITLES.search(page.title or "")
    if match:
        return refused(site, f"the page said {match.group(0)!r}")
    return ""


def fetch_stop(site: str, got: Fetched) -> str:
    """Why a request's answer means the check must stop ("" if it doesn't)."""
    body = got.body if isinstance(got.body, dict) else {}
    if got.status == 401 or body.get("logged_out") or body.get("isLoggedIn") is False:
        return signed_out(site)
    if got.status in (403, 406, 429):
        said = str(body.get("message") or "").strip()
        return refused(site, f"HTTP {got.status}" + (f": {said}" if said else ""))
    return ""


# --- reading Naukri --------------------------------------------------------------- #
def _text(value: object, limit: int = MAX_SHORT) -> str:
    return " ".join(str(value or "").split())[:limit].strip()


def _years(low: object, high: object) -> str:
    low, high = _text(low), _text(high)
    if low and high and low != high:
        return f"{low}–{high} years"
    return f"{low or high} years" if (low or high) else ""


def _description(text: str, facts: Iterable[tuple[str, str]]) -> str:
    """A post's text, then a line per known fact ("Experience: 3–6 years")."""
    lines = [f"{name}: {value}" for name, value in facts if value]
    parts = [text.strip()] if text.strip() else []
    if lines:
        parts.append("\n".join(lines))
    return "\n\n".join(parts)[:DESCRIPTION_CHARS]


def _site_url(base: str, link: object) -> str:
    """``link`` on ``base``'s site, absolute ("" if it points elsewhere)."""
    url = urljoin(base, str(link or "").strip())
    if (urlsplit(url).hostname or "") != (urlsplit(base).hostname or ""):
        return ""
    return url


def _naukri_moment(value: object) -> datetime | None:
    """Naukri's ``createdDate``: epoch milliseconds (lists) or "YYYY-MM-DD
    HH:MM:SS" in India time (a job's page)."""
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value / 1000, timezone.utc)
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
    except ValueError:
        return None


def _placeholders(job: dict) -> dict[str, str]:
    return {
        str(p.get("type")): _text(p.get("label"))
        for p in job.get("placeholders") or ()
        if isinstance(p, dict)
    }


def naukri_listed(job: dict) -> NewPosting | None:
    """A job from a Naukri list (``jobDetails[]``), with the list's summary as
    its description (``None`` when it lacks an id, title, company or link)."""
    job_id = _text(job.get("jobId"))
    url = _site_url(NAUKRI_BASE, job.get("jdURL"))
    title, company = _text(job.get("title")), _text(job.get("companyName"))
    if not (_NAUKRI_ID.match(job_id) and url and title and company):
        return None
    shown = _placeholders(job)
    skills = ", ".join(
        s.strip() for s in str(job.get("tagsAndSkills") or "").split(",") if s.strip()
    )
    return NewPosting(
        source=NAUKRI,
        external_id=job_id,
        url=url,
        title=title,
        company=company,
        location=shown.get("location", ""),
        description=_description(
            html_text(job.get("jobDescription") or ""),
            (
                ("Experience", shown.get("experience", "")),
                ("Salary", shown.get("salary", "")),
                ("Skills", skills),
            ),
        ),
        posted_at=_naukri_moment(job.get("createdDate")),
    )


def naukri_jobs(bodies: Iterable[object]) -> list[NewPosting]:
    """Every job in recom-jobs (or search) answers, once each, newest first."""
    seen: dict[str, NewPosting] = {}
    for body in bodies:
        rows = body.get("jobDetails") if isinstance(body, dict) else None
        for job in rows or ():
            new = naukri_listed(job) if isinstance(job, dict) else None
            if new is not None and new.external_id not in seen:
                seen[new.external_id] = new
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(seen.values(), key=lambda p: p.posted_at or oldest, reverse=True)


def naukri_closed(url: str, job_id: str) -> bool:
    """Whether opening a job's page ended somewhere else: Naukri sends a
    closed job's link to a search for similar jobs (``?expJD=true``)."""
    parts = urlsplit(url)
    return "expJD=true" in parts.query or job_id not in parts.path


def naukri_clusters(bodies: Iterable[object]) -> list[str]:
    """The Recommended jobs tabs a recom-jobs answer lists (its own default
    list when none do)."""
    found: list[str] = []
    for body in bodies:
        clusters = body.get("recommendedClusters") if isinstance(body, dict) else None
        for cluster in clusters or ():
            name = _text(cluster.get("clusterId") if isinstance(cluster, dict) else "")
            if (
                name
                and name not in found
                and re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", name)
            ):
                found.append(name)
    return found or list(NAUKRI_CLUSTERS)


def _labels(items: object) -> list[str]:
    return [
        _text(item.get("label"))
        for item in items or ()
        if isinstance(item, dict) and item.get("label")
    ]


def _apply_kind(apply_url: str) -> str:
    """Applied to on Naukri (unknown), or on the company's site: its ATS when
    the link is a known one."""
    if not apply_url:
        return UNKNOWN
    kind = apply_kind_for(apply_url)
    return EXTERNAL if kind == UNKNOWN else kind


def naukri_apply_url(job: dict) -> str:
    """Where a Naukri job (``/jobapi/v4/job/<id>``'s ``jobDetails``) sends
    applicants: the company's site ("Apply on company site"), or "" when it's
    applied to on Naukri itself."""
    for key in ("applyRedirectUrl", "companyApplyUrl", "applyUrl"):
        link = _text(job.get(key), 2000)
        if link.startswith(("https://", "http://")):
            return link
    return ""


def naukri_full(listed: NewPosting, body: object) -> NewPosting:
    """``listed`` with its job page's details (``/jobapi/v4/job/<id>``); as it
    was when the answer has no description."""
    job = body.get("jobDetails") if isinstance(body, dict) else None
    if not isinstance(job, dict) or not str(job.get("description") or "").strip():
        return listed
    places = ", ".join(_labels(job.get("locations"))) or listed.location
    skills = job.get("keySkills") if isinstance(job.get("keySkills"), dict) else {}
    must = _labels(skills.get("other"))
    nice = _labels(skills.get("preferred"))
    salary = (
        job.get("salaryDetail") if isinstance(job.get("salaryDetail"), dict) else {}
    )
    company = (
        job.get("companyDetail") if isinstance(job.get("companyDetail"), dict) else {}
    )
    apply_url = naukri_apply_url(job)
    return replace(
        listed,
        title=_text(job.get("title")) or listed.title,
        company=_text(company.get("name")) or listed.company,
        location=places,
        description=_description(
            html_text(job.get("description") or ""),
            (
                (
                    "Experience",
                    _years(job.get("minimumExperience"), job.get("maximumExperience")),
                ),
                ("Salary", _text(salary.get("label"))),
                ("Employment", _text(job.get("employmentType"))),
                ("Role", _text(job.get("roleCategory"))),
                ("Key skills", ", ".join(must)),
                ("Nice to have", ", ".join(nice)),
            ),
        ),
        apply_url=apply_url,
        apply_kind=_apply_kind(apply_url),
        posted_at=listed.posted_at or _naukri_moment(job.get("createdDate")),
    )


# --- searching Naukri (#256) ------------------------------------------------------ #
_BRACKETED = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_REMOTE_PLACE = re.compile(r"^(remote|work from home|wfh|anywhere)$", re.I)
_TOO_BROAD = frozenset({"engineer"})  # "Developer" alone would list every job


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


@dataclass(frozen=True)
class NaukriSearch:
    """One keyword search on Naukri: in one city, remote jobs only, or (with
    neither) anywhere. Naukri's search page takes one city: given several, it
    keeps the first and drops the other filters."""

    keyword: str
    city: str = ""
    remote: bool = False

    def url(self, *, years: float | None = None, days: int = NAUKRI_JOB_AGE) -> str:
        """The search's page, the way Naukri's own search box links it, for
        someone with ``years`` of experience and jobs posted in the last
        ``days``."""
        path = f"{_slug(self.keyword)}-jobs"
        query = {"k": self.keyword.lower()}
        if self.city:
            path += f"-in-{_slug(self.city)}"
            query["l"] = self.city.lower()
        if years is not None:
            query["experience"] = str(int(years))
        if days > 0:
            query["jobAge"] = str(days)
        if self.remote:
            query["wfhType"] = "2"
        return f"{NAUKRI_BASE}{path}?{urlencode(query, quote_via=quote)}"


def _city(place: str) -> str:
    """A profile city as Naukri spells it ("Bangalore" -> "bengaluru")."""
    plain = " ".join(re.findall(r"[a-z0-9]+", place.lower()))
    return _CITY_ALIASES.get(plain, plain)


def naukri_searches(profile: Profile) -> list[NaukriSearch]:
    """Every search the profile asks for, in the order they take turns: each
    keyword (the profile's roles, then the ``NAUKRI_KEYWORDS`` that fit them;
    a role too broad to search, like "Developer", left out, and the same role
    spelt twice searched once) in each of its cities, then remote when remote
    is fine. None without roles."""
    keywords: list[str] = []
    seen: set[frozenset[str]] = set()
    extras = [
        k
        for k in NAUKRI_KEYWORDS
        if title_fits(k, profile.roles) and not avoided(k, profile.avoid)
    ]
    for keyword in [*profile.roles, *extras] if profile.roles else ():
        keyword = _text(_BRACKETED.sub(" ", keyword))
        needed = frozenset(role_words(keyword))
        if not needed or needed <= _TOO_BROAD or needed in seen:
            continue
        seen.add(needed)
        keywords.append(keyword)
    cities: list[str] = []
    remote = profile.remote_ok
    for place in profile.locations:
        if _REMOTE_PLACE.match(_text(place)):
            remote = True
            continue
        city = _city(place)
        if city and city not in cities:
            cities.append(city)
    places = [(city, False) for city in cities] + ([("", True)] if remote else [])
    return [
        NaukriSearch(keyword, city, only_remote)
        for keyword in keywords
        for city, only_remote in places or [("", False)]
    ]


def naukri_turn(searches: list[NaukriSearch], count: int, slot: int) -> list:
    """The ``count`` searches whose turn it is at check ``slot``: each check
    takes the next ones, round the list."""
    if not searches or count <= 0:
        return []
    count = min(count, len(searches))
    start = (slot * count) % len(searches)
    return [searches[(start + i) % len(searches)] for i in range(count)]


# --- the sources ------------------------------------------------------------------ #
@dataclass
class PortalRun:
    """What one check did, for the dry run and the log."""

    listed: int = 0
    searched: int = 0  # keyword searches run (Naukri, #256)
    fit: int = 0
    known: int = 0
    read: int = 0
    unread: int = 0  # full post not read (kept the list's summary)
    gone: int = 0  # closed since it was listed: left out
    stopped: str = ""  # a stop partway, after some jobs were read

    def summary(self) -> str:
        searches = f" (with {self.searched} searches)" if self.searched else ""
        text = (
            f"{self.listed} listed{searches}, {self.fit} fit your profile, "
            f"{self.known} already in the inbox, {self.read} full posts read"
        )
        if self.unread:
            text += f", {self.unread} kept the list's summary"
        if self.gone:
            text += f", {self.gone} no longer open"
        if self.stopped:
            text += f"; stopped early: {self.stopped}"
        return text


Sleep = Callable[[float], Awaitable[None]]


class PortalSource:
    """A ``JobSource`` for one job site, read through the logged-in browser
    (see the module docs). ``NaukriSource`` says how to list and read that
    site's jobs."""

    name = ""
    home = ""  # the page opened first (it must show the reader logged in)

    def __init__(
        self,
        db_path: str | Path,
        *,
        browser: BrowserFactory | None = None,
        every: timedelta = timedelta(hours=DEFAULT_HOURS),
        reads: int = READS,
        pause: tuple[float, float] = PAUSE,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.postings = JobPostings(db_path)
        self.profiles = JobProfile(db_path)
        self.browser = browser or chrome()
        self.every = every
        self.reads = max(0, reads)
        self.pause = pause
        self.sleep = sleep
        self.last_run = PortalRun()

    @property
    def interval(self) -> timedelta:
        """``every``; a day after the site signed the reader out or refused."""
        state = self.postings.source_state(self.name)
        if state is not None and stopped(self.name, state.last_error):
            return max(self.every, STOPPED_WAIT)
        return self.every

    async def _rest(self) -> None:
        low, high = self.pause
        if high > 0:
            await self.sleep(random.uniform(low, high))

    async def find(self, *, since: datetime | None) -> list[NewPosting]:
        """New jobs the site lists that fit the profile, the first ``reads``
        of them with their full post. The site's lists are always read whole,
        so ``since`` isn't used. Raises ``PortalStopped``."""
        run = self.last_run = PortalRun()
        profile = self.profiles.get()
        async with self.browser() as browser:
            page = await browser.goto(self.home, capture=self.home_capture)
            why = page_stop(self.name, page)
            if why:
                raise PortalStopped(why)
            listed = await self.list_jobs(browser, page, profile)
            run.listed = len(listed)
            fit = prefilter(listed, profile, cap=len(listed))
            run.fit = len(fit)
            fresh = [p for p in fit if not self._known(p)]
            run.known = run.fit - len(fresh)
            found: list[NewPosting] = []
            for listed_job in fresh[: self.reads]:
                await self._rest()
                try:
                    full = await self.read_job(browser, listed_job)
                except PortalStopped as exc:
                    run.stopped = str(exc)  # keep what was read; next check sees it
                    break
                if full is None:
                    run.gone += 1
                    continue
                if full is listed_job:
                    run.unread += 1
                else:
                    run.read += 1
                found.append(full)
        _LOG.info("%s: %s", source_label(self.name), run.summary())
        return found

    def _known(self, new: NewPosting) -> bool:
        """Already in the inbox (this job, or the same job from elsewhere)."""
        try:
            return self.postings.duplicate_of(new) is not None
        except PostingError:
            return False

    # Each site's own part.
    home_capture = ""

    async def list_jobs(
        self, browser: Browser, page: Loaded, profile: Profile
    ) -> list[NewPosting]:
        raise NotImplementedError

    async def read_job(self, browser: Browser, listed: NewPosting) -> NewPosting | None:
        """``listed`` with its full post (``listed`` itself when the post
        couldn't be read; ``None`` when the job has closed)."""
        raise NotImplementedError


class NaukriSource(PortalSource):
    name = NAUKRI
    home = NAUKRI_RECOMMENDED
    home_capture = NAUKRI_RECOM_CAPTURE

    def __init__(
        self,
        db_path: str | Path,
        *,
        searches: int = NAUKRI_SEARCHES,
        clock: Callable[[], datetime] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(db_path, **kwargs)
        self.searches = max(0, searches)  # keyword searches per check (#256)
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def list_jobs(
        self, browser: Browser, page: Loaded, profile: Profile
    ) -> list[NewPosting]:
        bodies = list(page.captured)
        for cluster in naukri_clusters(page.captured):
            await self._rest()
            got = await browser.fetch(
                NAUKRI_RECOM_API,
                method="POST",
                body=json.dumps(
                    {
                        "clusterId": cluster,
                        "src": "recommClusterApi",
                        "clusterSplitDate": {},
                        "searches": None,
                    }
                ),
                headers=NAUKRI_HEADERS,
            )
            why = fetch_stop(self.name, got)
            if why:
                raise PortalStopped(why)
            if got.status == 200:
                bodies.append(got.body)
        bodies.extend(await self.search(browser, profile))
        return naukri_jobs(bodies)

    def _slot(self) -> int:
        """This check's place in the searches' turns: one per ``every``."""
        every = max(self.every.total_seconds(), 60.0)
        return int(self.clock().timestamp() // every)

    async def search(self, browser: Browser, profile: Profile) -> list[object]:
        """The answers of this check's keyword searches (#256). Each search's
        page is opened like any other and the search answer it fetches kept:
        Naukri's search API refuses requests made any other way. A search
        that fails (a timeout) is skipped; a sign-out or refusal stops the
        check."""
        turn = naukri_turn(naukri_searches(profile), self.searches, self._slot())
        bodies: list[object] = []
        for search in turn:
            await self._rest()
            url = search.url(years=profile.years)
            try:
                page = await browser.goto(url, capture=NAUKRI_SEARCH_CAPTURE)
            except Exception as exc:  # noqa: BLE001 - one search: the rest go on
                _LOG.warning("Naukri: search %s failed: %s", url, exc)
                continue
            why = page_stop(self.name, page)
            if why:
                raise PortalStopped(why)
            bodies.extend(page.captured)
            self.last_run.searched += 1
        return bodies

    async def read_job(self, browser: Browser, listed: NewPosting) -> NewPosting | None:
        page = await browser.goto(
            listed.url,
            capture=NAUKRI_JOB_CAPTURE.format(id=re.escape(listed.external_id)),
        )
        why = page_stop(self.name, page)
        if why:
            raise PortalStopped(why)
        if naukri_closed(page.url, listed.external_id):
            return None
        for body in page.captured:
            full = naukri_full(listed, body)
            if full is not listed:
                return full
        return listed


def portal_sources(
    db_path: str | Path,
    *,
    hours: float = DEFAULT_HOURS,
    reads: int = READS,
    searches: int = NAUKRI_SEARCHES,
    browser: BrowserFactory | None = None,
) -> list[PortalSource]:
    """The Naukri source, checked every ``hours``, running ``searches``
    keyword searches per check."""
    every = timedelta(hours=max(0.5, float(hours)))
    return [
        NaukriSource(
            db_path, browser=browser, every=every, reads=reads, searches=searches
        ),
    ]


# --- logging in ------------------------------------------------------------------ #
async def open_for_login(
    sites: Iterable[str] = PORTALS,
    *,
    profile_dir: Path | None = None,
    wait_for_enter: Callable[[], Awaitable[object]] | None = None,
    timeout: timedelta = timedelta(minutes=20),
) -> None:
    """Open the jobs profile visibly on each site's login page and wait until
    the reader closes the window (or ``wait_for_enter`` returns, or
    ``timeout``); closing it here saves the session."""
    from playwright.async_api import async_playwright  # Mac only

    profile_dir = Path(profile_dir or PROFILE_DIR)
    profile_dir.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            str(profile_dir),
            channel="chrome",
            headless=False,
            no_viewport=True,
            ignore_default_args=["--enable-automation"],
            args=["--disable-blink-features=AutomationControlled"],
        )
        closed = asyncio.Event()
        context.on("close", lambda *_: closed.set())
        first = True
        for site in sites:
            page = (
                context.pages[0]
                if first and context.pages
                else await context.new_page()
            )
            first = False
            await page.goto(LOGIN_URLS[site], wait_until="domcontentloaded")

        async def window_gone() -> None:
            while not closed.is_set() and context.pages:
                await asyncio.sleep(1)

        waits = [asyncio.ensure_future(window_gone())]
        if wait_for_enter is not None:
            waits.append(asyncio.ensure_future(wait_for_enter()))
        try:
            await asyncio.wait(
                waits,
                timeout=timeout.total_seconds(),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in waits:
                task.cancel()
            if not closed.is_set():
                await context.close()  # flushes the cookies to the profile
