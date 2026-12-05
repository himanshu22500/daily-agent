"""Naukri and Instahyre jobs, read from the reader's own logged-in session (#236).

The reader logs in once, in a Chrome profile kept only for this
(``PROFILE_DIR``, never their everyday Chrome): ``daily-agent jobs login``
opens it, and the sites' cookies stay in it. No password is ever stored.
Then every ``DAILY_AGENT_JOB_PORTAL_HOURS`` (default 2), on the Mac, each
site's source opens that profile headless and reads the jobs the site already
recommends to the reader, the way its own pages do:

- **Naukri.** The Recommended jobs page, then each of its tabs (preferences,
  profile, similar jobs, handpicked, based on applies): ``POST
  /jobapi/v2/search/recom-jobs`` with the tab's ``clusterId``, asked from inside
  the page. Then a few keyword searches (#256) from the job profile, taking
  turns from check to check: each search's page is opened and the search answer
  it fetches (``/jobapi/v3/search``) kept, since that API refuses requests that
  don't come from Naukri's own page. A job's full post (``/jobapi/v4/job/<id>``)
  needs a token Naukri's own page makes, so it's read by opening the job's page
  and keeping that response.
- **Instahyre.** The Opportunities page, then the reader's matched jobs
  (``/api/v1/candidate_opportunities/candidate_matching``, strong matches
  first); a job's full post is ``/api/v1/employer_public_jobs/<id>``.

Both lists go through the job profile's cheap pre-filter
(``feed/job_filter.py``); jobs already in the inbox are dropped, and only the
first ``reads`` new ones (newest first on Naukri) have their full post read,
a few seconds apart. The rest wait for the next check. A post that can't be
read keeps the list's summary.

**The sources only read.** They never apply, save, follow or message
anything. Applying is ``portal_apply.py``'s (#238, #240), with the helpers
at the end of this module and in ``naukri_apply.py``.

**It stops at once** when a site signs the reader out (its login page, a 401)
or refuses the check (Akamai's "Access Denied", Cloudflare's "Just a moment",
a CAPTCHA, 403/406/429). The source's error then says so (``/jobs`` shows it)
and the next check waits ``STOPPED_WAIT`` (a day), unless the reader logs in
again with ``daily-agent jobs login``, which checks straight after.

Headless Chrome names itself ``HeadlessChrome`` in its user agent, and both
sites refuse that; the browser uses the installed Chrome's ordinary user agent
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

NAUKRI, INSTAHYRE = "naukri", "instahyre"
PORTALS = (NAUKRI, INSTAHYRE)
PROFILE_DIR = Path.home() / ".local" / "state" / "daily-agent" / "jobs-browser"
LOGIN_URLS = {
    NAUKRI: "https://www.naukri.com/nlogin/login",
    INSTAHYRE: "https://www.instahyre.com/login/",
}

DEFAULT_HOURS = 2.0
STOPPED_WAIT = timedelta(hours=24)
READS = 25  # full posts read per site per check
PAUSE = (3.0, 6.0)  # seconds between pages
DESCRIPTION_CHARS = 12_000
LOAD_TIMEOUT_MS = 45_000
CAPTURE_WAIT_MS = 20_000
CLICK_TIMEOUT_MS = 5_000
APPEAR_WAIT_MS = 15_000
SETTLE_MS = 1_500  # after a click: until the page sent nothing new this long
MAX_SETTLE_MS = 15_000
TYPE_DELAY_MS = 30  # between keys, typing into a page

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

# --- Instahyre ------------------------------------------------------------------ #
INSTAHYRE_BASE = "https://www.instahyre.com/"
INSTAHYRE_OPPORTUNITIES = (
    "https://www.instahyre.com/candidate/opportunities/?matching=true"
)
INSTAHYRE_MATCHING_API = (
    "https://www.instahyre.com/api/v1/candidate_opportunities/candidate_matching"
    "?companies=&company_size=&industry_type=&interest_facet=0&job_categories="
    "&job_functions=&job_type=&location=&limit={limit}&offset={offset}"
)
INSTAHYRE_JOB_API = "https://www.instahyre.com/api/v1/employer_public_jobs/{id}"
INSTAHYRE_PAGE_SIZE = 30
INSTAHYRE_MAX_PAGES = 4
INSTAHYRE_HEADERS = {"accept": "application/json, text/plain, */*"}
# Applying (#238): a job page's "Apply now" (the same button the reader
# clicks), and the request it sends.
INSTAHYRE_APPLY_BUTTON = (
    'button[ng-click="submitChoice(opp, true)"], '
    'button[ng-click="submitChoiceNonMatching()"]'
)
INSTAHYRE_APPLY_CAPTURE = r"/api/v1/candidate_opportunities/candidate_matching/apply/"
# Instahyre's OFFER_STATUSES (a job's ``opp_interview_status`` for the reader).
OFFER_PENDING, OFFER_ACCEPTED, OFFER_DECLINED = 0, 1, 2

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

    async def has(self, selector: str) -> bool:
        """Whether a visible ``selector`` shows up on the page (soon)."""
        ...

    async def click(
        self,
        selector: str,
        *,
        capture: str = "",
        wait_ms: int = CAPTURE_WAIT_MS,
        settle_ms: int = SETTLE_MS,
    ) -> list[Fetched] | None:
        """Click the first visible ``selector`` and return the answers to the
        requests matching ``capture`` that it caused (``None``: no such
        element showed up on the page). It waits up to ``wait_ms`` for the
        first, then until none came for ``settle_ms``."""
        ...

    async def fill(self, selector: str, text: str) -> bool:
        """Type ``text`` into the first visible ``selector`` (a text box),
        replacing what's there, key by key; ``False`` if it didn't show up."""
        ...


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

    async def _shown(self, selector: str):
        """The first visible ``selector``, waiting for the page's scripts to
        draw it; ``None`` if it doesn't show up."""
        target = self._page.locator(selector).filter(visible=True).first
        try:
            await target.wait_for(state="visible", timeout=APPEAR_WAIT_MS)
        except Exception:  # noqa: BLE001 - a timeout: not there
            return None
        return target

    async def has(self, selector: str) -> bool:
        return await self._shown(selector) is not None

    async def click(
        self,
        selector: str,
        *,
        capture: str = "",
        wait_ms: int = CAPTURE_WAIT_MS,
        settle_ms: int = SETTLE_MS,
    ) -> list[Fetched] | None:
        page = self._page
        target = await self._shown(selector)
        if target is None:
            return None
        wanted = re.compile(capture) if capture else None
        # Each answer is read as it comes: the page may move on right after
        # (Naukri opens its confirmation page), and its body with it.
        kept: list[asyncio.Future] = []

        def keep(response) -> None:
            if wanted is not None and wanted.search(response.url):
                kept.append(asyncio.ensure_future(_fetched(response)))

        page.on("response", keep)
        try:
            # Instahyre keeps Apply now disabled until the job has loaded; a
            # click on a disabled button lands on the link around it.
            waited = 0
            while not await target.is_enabled() and waited < APPEAR_WAIT_MS:
                await page.wait_for_timeout(500)
                waited += 500
            try:
                await target.click(timeout=CLICK_TIMEOUT_MS)
            except Exception:  # noqa: BLE001 - something lies over it: click it directly
                await target.dispatch_event("click")
            waited = 0
            while wanted is not None and not kept and waited < wait_ms:
                await page.wait_for_timeout(250)
                waited += 250
            # The page settles: until it sent nothing new for settle_ms.
            seen, quiet, waited = len(kept), 0, 0
            while quiet < settle_ms and waited < MAX_SETTLE_MS:
                await page.wait_for_timeout(250)
                waited += 250
                quiet = 0 if len(kept) != seen else quiet + 250
                seen = len(kept)
        finally:
            page.remove_listener("response", keep)
        return [await answer for answer in kept]

    async def fill(self, selector: str, text: str) -> bool:
        target = await self._shown(selector)
        if target is None:
            return False
        await target.click(timeout=CLICK_TIMEOUT_MS)
        await target.press("ControlOrMeta+a")
        await target.press("Backspace")
        await target.press_sequentially(text, delay=TYPE_DELAY_MS)
        return True


async def _fetched(response) -> Fetched:
    try:
        body = await response.json()
    except Exception:  # noqa: BLE001 - not JSON (or gone): the status still counts
        body = None
    return Fetched(status=response.status, body=body)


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


# --- reading Instahyre ---------------------------------------------------------- #
def _places(value: object) -> str:
    if isinstance(value, (list, tuple)):
        items = [str(v) for v in value]
    else:
        items = str(value or "").split(",")
    return ", ".join(p.strip() for p in items if p.strip())[:MAX_SHORT]


def instahyre_listed(item: dict) -> tuple[NewPosting, bool] | None:
    """A matched job (``candidate_matching`` ``objects[]``) and whether
    Instahyre calls it a strong match; ``None`` when it's closed or lacks an
    id, title, company or link."""
    job = item.get("job") if isinstance(item.get("job"), dict) else {}
    employer = item.get("employer") if isinstance(item.get("employer"), dict) else {}
    job_id = _text(job.get("id"))
    url = _site_url(INSTAHYRE_BASE, job.get("opportunity_url"))
    title = _text(job.get("title") or job.get("candidate_title"))
    company = _text(job.get("hiring_company_name") or employer.get("company_name"))
    if item.get("is_active") is False or job.get("is_active") is False:
        return None
    if not (job_id.isdigit() and url and title and company):
        return None
    keywords = ", ".join(_text(k) for k in job.get("keywords") or () if _text(k))
    new = NewPosting(
        source=INSTAHYRE,
        external_id=job_id,
        url=url,
        title=title,
        company=company,
        location=_places(job.get("locations")),
        description=_description(
            "",
            (
                ("About the company", _text(employer.get("instahyre_note"), 500)),
                ("Skills", keywords),
            ),
        ),
    )
    return new, bool(item.get("is_strong_match"))


def instahyre_jobs(bodies: Iterable[object]) -> list[NewPosting]:
    """Every matched job in the answers, once each, strong matches first."""
    seen: dict[str, tuple[NewPosting, bool]] = {}
    for body in bodies:
        rows = body.get("objects") if isinstance(body, dict) else None
        for item in rows or ():
            got = instahyre_listed(item) if isinstance(item, dict) else None
            if got is not None and got[0].external_id not in seen:
                seen[got[0].external_id] = got
    ordered = sorted(seen.values(), key=lambda pair: not pair[1])  # stable
    return [new for new, _strong in ordered]


def instahyre_full(listed: NewPosting, body: object) -> NewPosting:
    """``listed`` with its full post (``employer_public_jobs/<id>``); as it
    was when the answer has no description."""
    if not isinstance(body, dict) or not str(body.get("description") or "").strip():
        return listed
    keywords = ", ".join(_text(k) for k in body.get("keywords") or () if _text(k))
    functions = ", ".join(
        _text(f) for f in body.get("job_function_names") or () if _text(f)
    )
    return replace(
        listed,
        title=_text(body.get("title")) or listed.title,
        location=_places(body.get("locations")) or listed.location,
        description=_description(
            html_text(body.get("description") or ""),
            (
                ("Experience", _years(body.get("workex_min"), body.get("workex_max"))),
                ("Skills", keywords),
                ("Job functions", functions),
            ),
        ),
    )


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
    (see the module docs). ``NaukriSource`` and ``InstahyreSource`` say how
    to list and read that site's jobs."""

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


class InstahyreSource(PortalSource):
    name = INSTAHYRE
    home = INSTAHYRE_OPPORTUNITIES

    async def list_jobs(
        self, browser: Browser, page: Loaded, profile: Profile
    ) -> list[NewPosting]:
        bodies: list[object] = []
        for number in range(INSTAHYRE_MAX_PAGES):
            if number:
                await self._rest()
            got = await browser.fetch(
                INSTAHYRE_MATCHING_API.format(
                    limit=INSTAHYRE_PAGE_SIZE, offset=number * INSTAHYRE_PAGE_SIZE
                ),
                headers=INSTAHYRE_HEADERS,
            )
            why = fetch_stop(self.name, got)
            if why:
                raise PortalStopped(why)
            if got.status != 200 or not isinstance(got.body, dict):
                break
            bodies.append(got.body)
            meta = (
                got.body.get("meta") if isinstance(got.body.get("meta"), dict) else {}
            )
            if not meta.get("next"):
                break
        return instahyre_jobs(bodies)

    async def read_job(self, browser: Browser, listed: NewPosting) -> NewPosting | None:
        got = await browser.fetch(
            INSTAHYRE_JOB_API.format(id=listed.external_id), headers=INSTAHYRE_HEADERS
        )
        why = fetch_stop(self.name, got)
        if why:
            raise PortalStopped(why)
        body = got.body if isinstance(got.body, dict) else {}
        if got.status in (404, 410) or body.get("is_active") is False:
            return None
        return instahyre_full(listed, got.body) if got.status == 200 else listed


def portal_sources(
    db_path: str | Path,
    *,
    hours: float = DEFAULT_HOURS,
    reads: int = READS,
    searches: int = NAUKRI_SEARCHES,
    browser: BrowserFactory | None = None,
) -> list[PortalSource]:
    """The Naukri and Instahyre sources, checked every ``hours``; Naukri also
    runs ``searches`` keyword searches per check."""
    every = timedelta(hours=max(0.5, float(hours)))
    return [
        NaukriSource(
            db_path, browser=browser, every=every, reads=reads, searches=searches
        ),
        InstahyreSource(db_path, browser=browser, every=every, reads=reads),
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


# --- applying on the site (#238 Instahyre, #240 Naukri) -------------------------- #
APPLIED, ALREADY, DECLINED, CLOSED, FAILED, WOULD_APPLY = (
    "applied",
    "already",
    "declined",
    "closed",
    "failed",
    "would_apply",
)
COMPANY_SITE, NEEDS_YOU = "company_site", "needs_you"


@dataclass(frozen=True)
class Attempt:
    """How applying to one job on its site went: ``APPLIED`` (just now),
    ``ALREADY`` (applied there before), ``DECLINED`` (the reader said Not
    interested there), ``CLOSED``, ``FAILED`` (with ``why``), ``WOULD_APPLY``
    (a dry run found the button), ``COMPANY_SITE`` (it's applied to on the
    company's own site, at ``link``) or ``NEEDS_YOU`` (the site asks something
    only the reader can answer: ``why``)."""

    outcome: str
    why: str = ""
    link: str = ""
    # The recruiter's questions answered on the way: (question, answer).
    answers: tuple[tuple[str, str], ...] = ()


def offer_status(body: object) -> int | None:
    """The reader's status on a job (``employer_public_jobs/<id>``)."""
    value = body.get("opp_interview_status") if isinstance(body, dict) else None
    return value if isinstance(value, int) else None


async def _job_state(browser: Browser, job_id: str) -> tuple[bool, int | None]:
    """Whether the job is open, and the reader's status on it."""
    got = await browser.fetch(
        INSTAHYRE_JOB_API.format(id=job_id), headers=INSTAHYRE_HEADERS
    )
    why = fetch_stop(INSTAHYRE, got)
    if why:
        raise PortalStopped(why)
    body = got.body if isinstance(got.body, dict) else {}
    if got.status in (404, 410) or body.get("is_active") is False:
        return False, None
    if got.status != 200:
        raise RuntimeError(f"Instahyre answered HTTP {got.status} for job {job_id}")
    return True, offer_status(body)


def _said(answers: list[Fetched]) -> str:
    for got in reversed(answers):
        body = got.body if isinstance(got.body, dict) else {}
        said = _text(body.get("error") or body.get("message") or body.get("detail"))
        if said:
            return said
    return ""


async def instahyre_apply(
    browser: Browser, job_id: str, url: str, *, dry_run: bool = False
) -> Attempt:
    """Apply to Instahyre job ``job_id`` the way the reader would: open its
    page (``url``) and click Apply now, then check Instahyre has it as
    applied. Raises ``PortalStopped`` when signed out or refused."""
    if not job_id.isdigit() or not _site_url(INSTAHYRE_BASE, url):
        return Attempt(FAILED, "Not an Instahyre job link")
    page = await browser.goto(url)
    why = page_stop(INSTAHYRE, page)
    if why:
        raise PortalStopped(why)
    is_open, status = await _job_state(browser, job_id)
    if not is_open:
        return Attempt(CLOSED, "No longer open on Instahyre")
    if status == OFFER_ACCEPTED:
        return Attempt(ALREADY)
    if status == OFFER_DECLINED:
        return Attempt(DECLINED, "You said Not interested on Instahyre")
    if dry_run:
        if await browser.has(INSTAHYRE_APPLY_BUTTON):
            return Attempt(WOULD_APPLY)
        return Attempt(FAILED, "Instahyre showed no Apply now button")
    answers = await browser.click(
        INSTAHYRE_APPLY_BUTTON, capture=INSTAHYRE_APPLY_CAPTURE
    )
    if answers is None:
        return Attempt(FAILED, "Instahyre showed no Apply now button")
    for got in answers:
        why = fetch_stop(INSTAHYRE, got)
        if why:
            raise PortalStopped(why)
    _open, status = await _job_state(browser, job_id)
    if status == OFFER_ACCEPTED:
        return Attempt(APPLIED)
    if any(200 <= got.status < 300 for got in answers):
        return Attempt(APPLIED)  # sent; its status may lag
    if answers:
        said = _said(answers)
        return Attempt(
            FAILED, f"Instahyre didn't take it: {said or f'HTTP {answers[-1].status}'}"
        )
    return Attempt(
        FAILED,
        "Apply now sent nothing; Instahyre may want something on the page",
    )
