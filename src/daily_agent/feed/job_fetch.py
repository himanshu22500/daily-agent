"""Read a pasted job link (#242): its title, company, location and full
description, so adding a job on ``/jobs`` needs only the link.

``fetch_job(url)`` tries, in order:

1. Workday (``<tenant>.wdN.myworkdayjobs.com/[<locale>/]<site>/job/...``):
   the public CXS JSON at ``/wday/cxs/<tenant>/<site>/job/...``;
2. Greenhouse, Lever and Ashby job links (``target_from_link``): their
   public job APIs, mapped like a watched board's jobs (``ats_boards``);
3. any other page: its ``JobPosting`` JSON-LD;
4. else the page's ``<title>`` (and ``og:site_name`` as the company) with its
   visible text as the description, when that text is a sensible size.

It returns ``None`` when nothing usable could be read, and never raises: the
reader then types the title and company. The fetch runs in the web request
(async httpx, short timeouts, a normal browser ``User-Agent``), only to
http(s), never to a loopback, private or link-local address (checked on every
request, redirects included), and reads at most ``MAX_PAGE_BYTES``.
"""

from __future__ import annotations

import html
import ipaddress
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import quote, urlsplit

import httpx

from ..sources.ats_boards import fetch_board, greenhouse_jobs, html_text, lever_jobs
from .job_applications import target_from_link
from .job_boards import ASHBY, GREENHOUSE, LEVER, Board
from .job_postings import MAX_DESCRIPTION, MAX_SHORT

_LOG = logging.getLogger(__name__)

TIMEOUT_SECONDS = 15.0
MAX_PAGE_BYTES = 3 * 1024 * 1024
# The visible text of a page with no job data is used only in this range:
# shorter is an app shell, longer is a whole careers site.
MIN_PAGE_TEXT, MAX_PAGE_TEXT = 300, 30_000
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}
_HTML_ACCEPT = "text/html,application/xhtml+xml,*/*;q=0.8"

_WORKDAY_HOST = re.compile(r"^([a-z0-9-]+)\.wd\d+\.myworkdayjobs\.com$")
_ENTITY_CODE = re.compile(r"_|\d|legal entity", re.IGNORECASE)
_BODY = re.compile(r"<body[\s>]", re.IGNORECASE)
_LOCALE = re.compile(r"^[a-z]{2}(-[A-Za-z]{2})?$")


@dataclass(frozen=True)
class FetchedJob:
    """What a job link said; any field may be empty."""

    title: str = ""
    company: str = ""
    location: str = ""
    description: str = ""

    def as_form(self) -> dict[str, str]:
        return {
            "title": self.title,
            "company": self.company,
            "location": self.location,
            "description": self.description,
        }


JobFetcher = Callable[[str], Awaitable["FetchedJob | None"]]


class _Refused(Exception):
    """A link this server won't fetch (a private address)."""


# --- the entry point ------------------------------------------------------------- #
async def fetch_job(
    url: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> FetchedJob | None:
    """The job at ``url``, or ``None`` if nothing usable could be read."""
    async with httpx.AsyncClient(
        transport=transport,
        timeout=TIMEOUT_SECONDS,
        follow_redirects=True,
        max_redirects=5,
        headers=BROWSER_HEADERS,
        event_hooks={"request": [_check_request]},
    ) as client:
        try:
            found = await read_job(client, url)
        except Exception as exc:  # a refused address, HTTP, JSON, ...
            _LOG.info("couldn't read the job at %s: %s", url, exc)
            return None
    if found is None or not (found.title or found.description):
        return None
    return found


async def read_job(client: httpx.AsyncClient, url: str) -> FetchedJob | None:
    """The job at ``url`` read with ``client``; raises ``httpx.HTTPError``."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    workday = _workday_api(url)
    if workday is not None:
        api, tenant = workday
        found = await _workday(client, api, tenant)
        if found is not None:
            return found
    target = target_from_link(url)
    if target is not None:
        found = await _ats(client, target.ats, target.token, target.job_id)
        if found is not None:
            return found
    return await _page(client, url)


async def _check_request(request: httpx.Request) -> None:
    host = (request.url.host or "").strip("[]").lower()
    if request.url.scheme not in ("http", "https") or not _public_host(host):
        raise _Refused(f"won't fetch {host or 'that address'}")


def _public_host(host: str) -> bool:
    if not host or host == "localhost" or host.endswith((".localhost", ".local")):
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return True  # a name; resolved by the network
    return address.is_global


# --- Workday ---------------------------------------------------------------------- #
def _workday_api(url: str) -> tuple[str, str] | None:
    """A Workday job link's CXS JSON URL and tenant, or ``None``."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    match = _WORKDAY_HOST.match(host)
    if not match:
        return None
    path = [p for p in parts.path.split("/") if p]
    if path and _LOCALE.match(path[0]) and len(path) > 1 and path[1] != "job":
        path = path[1:]
    if len(path) < 3 or path[1] != "job":
        return None
    tenant = match.group(1)
    rest = "/".join(quote(p, safe="-_.~%") for p in path[2:])
    site = quote(path[0], safe="-_.~%")
    return f"https://{host}/wday/cxs/{tenant}/{site}/job/{rest}", tenant


async def _workday(
    client: httpx.AsyncClient, api: str, tenant: str
) -> FetchedJob | None:
    res = await client.get(api, headers={"Accept": "application/json"})
    if res.status_code >= 400:
        return None
    data = res.json()
    if not isinstance(data, dict):
        return None
    info = data.get("jobPostingInfo")
    if not isinstance(info, dict):
        return None
    org = data.get("hiringOrganization") or info.get("hiringOrganization") or {}
    company = _line(org.get("name") if isinstance(org, dict) else org)
    if _ENTITY_CODE.search(company) or len(company) > 60:
        company = ""  # an internal legal entity ("I10_Mstar... Legal Entity")
    places = [info.get("location"), *(info.get("additionalLocations") or [])]
    location = " / ".join(dict.fromkeys(p for p in map(_line, places) if p))
    time_type = _line(info.get("timeType"))
    text = html_text(str(info.get("jobDescription") or ""))
    if time_type and text:
        text = f"{time_type}\n\n{text}"
    return FetchedJob(
        title=_line(info.get("title")),
        company=company or _pretty(tenant),
        location=_line(location),
        description=_text(text),
    )


# --- Greenhouse, Lever, Ashby ------------------------------------------------------- #
async def _ats(
    client: httpx.AsyncClient, ats: str, token: str, job_id: str
) -> FetchedJob | None:
    board = Board(
        id="",
        company=_pretty(token),
        ats=ats,
        token=token,
        careers_url="",
        added_at=datetime.now(timezone.utc),
        last_checked_at=None,
        last_error="",
        open_count=0,
        match_count=0,
        last_new=0,
    )
    company = ""
    if ats == GREENHOUSE:
        res = await client.get(
            f"https://boards-api.greenhouse.io/v1/boards/{quote(token, safe='')}"
            f"/jobs/{quote(job_id, safe='')}",
            headers={"Accept": "application/json"},
        )
        if res.status_code >= 400:
            return None
        data = res.json()
        if isinstance(data, dict):
            company = _line(data.get("company_name"))
        listed = greenhouse_jobs({"jobs": [data]}, board)
    elif ats == LEVER:
        res = await client.get(
            f"https://api.lever.co/v0/postings/{quote(token, safe='')}"
            f"/{quote(job_id, safe='')}?mode=json",
            headers={"Accept": "application/json"},
        )
        if res.status_code >= 400:
            return None
        listed = lever_jobs([res.json()], board)
    elif ats == ASHBY:  # no one-job API: the board, then the job on it
        try:
            listed = [
                item
                for item in await fetch_board(client, board)
                if item.posting.external_id == f"{board.id_prefix}{job_id}"
            ]
        except Exception as exc:  # BoardFetchError and friends
            _LOG.info("couldn't read the Ashby board %s: %s", token, exc)
            return None
    else:
        return None
    if not listed:
        return None
    job = listed[0].posting
    return FetchedJob(
        title=_line(job.title),
        company=company or _line(job.company),
        location=_line(job.location),
        description=_text(job.description),
    )


# --- any page: JSON-LD, else its text ---------------------------------------------- #
async def _page(client: httpx.AsyncClient, url: str) -> FetchedJob | None:
    async with client.stream("GET", url, headers={"Accept": _HTML_ACCEPT}) as res:
        if res.status_code >= 400:
            return None
        kind = res.headers.get("content-type", "").lower()
        if kind and "html" not in kind:
            return None
        body = bytearray()
        async for chunk in res.aiter_bytes():
            body.extend(chunk)
            if len(body) > MAX_PAGE_BYTES:
                break
        markup = bytes(body[:MAX_PAGE_BYTES]).decode(
            res.encoding or "utf-8", errors="replace"
        )
    return page_job(markup)


def page_job(markup: str) -> FetchedJob | None:
    """The job a page's HTML describes: its JobPosting JSON-LD, else its
    title and visible text (``None`` if neither is usable)."""
    page = _Page()
    page.feed(markup)
    page.close()
    for block in page.ld_json:
        posting = _job_posting(block)
        if posting is not None:
            found = _from_ld(posting)
            if found.title:
                return FetchedJob(
                    title=found.title,
                    company=found.company or _line(page.site_name),
                    location=found.location,
                    description=found.description,
                )
    body = _BODY.search(markup)
    text = html_text(markup[body.start() :] if body else markup)
    if not (MIN_PAGE_TEXT <= len(text) <= MAX_PAGE_TEXT):
        return None
    title = _line(page.title)
    if not title:
        return None
    return FetchedJob(
        title=title, company=_line(page.site_name), description=_text(text)
    )


class _Page(HTMLParser):
    """A page's ``<title>``, ``og:site_name`` and JSON-LD blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.site_name = ""
        self.ld_json: list[object] = []
        self._in: str = ""
        self._buffer: list[str] = []

    def handle_starttag(self, tag, attrs):
        values = {k.lower(): (v or "") for k, v in attrs}
        if tag == "title" and not self.title:
            self._in, self._buffer = "title", []
        elif tag == "script" and "ld+json" in values.get("type", "").lower():
            self._in, self._buffer = "ld", []
        elif tag == "meta" and values.get("property", "").lower() == "og:site_name":
            self.site_name = self.site_name or values.get("content", "")

    def handle_endtag(self, tag):
        if self._in == "title" and tag == "title":
            self.title = "".join(self._buffer)
            self._in = ""
        elif self._in == "ld" and tag == "script":
            try:
                self.ld_json.append(json.loads("".join(self._buffer), strict=False))
            except ValueError:
                pass
            self._in = ""

    def handle_data(self, data):
        if self._in:
            self._buffer.append(data)


def _job_posting(data: object) -> dict | None:
    """The first JobPosting in a JSON-LD block (a list, an ``@graph``...)."""
    if isinstance(data, list):
        for item in data:
            found = _job_posting(item)
            if found is not None:
                return found
        return None
    if not isinstance(data, dict):
        return None
    kind = data.get("@type")
    kinds = kind if isinstance(kind, list) else [kind]
    if "JobPosting" in kinds:
        return data
    return _job_posting(data.get("@graph")) if "@graph" in data else None


def _from_ld(posting: dict) -> FetchedJob:
    org = posting.get("hiringOrganization")
    company = org.get("name") if isinstance(org, dict) else org
    places = posting.get("jobLocation")
    places = places if isinstance(places, list) else [places]
    location = " / ".join(
        dict.fromkeys(p for p in (_place(place) for place in places) if p)
    )
    if str(posting.get("jobLocationType") or "").upper() == "TELECOMMUTE":
        location = f"{location} (Remote)" if location else "Remote"
    description = str(posting.get("description") or "")
    if "<" not in description and "&lt;" in description:
        description = html.unescape(description)
    return FetchedJob(
        title=_line(html.unescape(str(posting.get("title") or ""))),
        company=_line(html.unescape(str(company or ""))),
        location=_line(location),
        description=_text(html_text(description)),
    )


def _place(place: object) -> str:
    if isinstance(place, str):
        return _line(place)
    if not isinstance(place, dict):
        return ""
    address = place.get("address")
    if isinstance(address, str):
        return _line(address)
    if not isinstance(address, dict):
        return _line(place.get("name"))
    country = address.get("addressCountry")
    if isinstance(country, dict):
        country = country.get("name")
    parts = (address.get("addressLocality"), address.get("addressRegion"), country)
    return ", ".join(dict.fromkeys(p for p in map(_line, parts) if p))


# --- helpers ----------------------------------------------------------------------- #
def _line(value: object) -> str:
    return " ".join(str(value or "").split())[:MAX_SHORT].strip()


def _text(value: str) -> str:
    return str(value or "").strip()[:MAX_DESCRIPTION]


def _pretty(name: str) -> str:
    """A tenant or board token as a company name ("acme-labs" -> "Acme Labs")."""
    words = re.split(r"[-_\s]+", str(name or "").strip())
    return " ".join(w[:1].upper() + w[1:] for w in words if w)
