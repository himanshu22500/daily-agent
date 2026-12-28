"""LinkedIn jobs from LinkedIn's own job emails, read through Gmail (#195).

LinkedIn already emails the jobs it finds for the reader (job alerts, "jobs
you may be interested in"). This source reads those emails with the
connected Gmail; **the LinkedIn account is never signed in to or driven.**

- **Finding.** ``Gmail.search`` for mail from ``SENDERS`` since the last good
  check (the first check looks back ``FIRST_LOOKBACK``), every ``INTERVAL``.
  Each email's HTML is parsed into jobs (``parse_alert``): the job ids come
  from its ``linkedin.com/(comm/)jobs/view/<id>`` links, the title from the
  link's text, and the company and location from the next lines of the same
  card. The plain-text part fills in what the HTML lacked. A job in two
  emails is one job.
- **Reading the job post, logged out, from this Mac only.** LinkedIn's guest
  page for a job (``GUEST_URL``) has the full description, the location, when
  it was posted, and how it's applied to: ``apply-link-onsite`` is Easy
  Apply, ``apply-link-offsite`` the company's site (its link is kept). No
  cookies, one request every 2-3 s, at most ``ENRICH_PER_RUN`` a run. A 429
  or 999 (LinkedIn slowing us down) or the sign-in wall stops reading for the
  rest of the run; those jobs keep the email's info. A job already in the
  inbox isn't fetched again. (``/jobs/view/<id>`` answers plain HTTP with a
  JavaScript challenge, so it isn't used.)

- **Tidying up** (``tidy``, #302). After each check, a job email moves to
  Gmail's Trash once every job in it is applied to, skipped or expired. One
  with a job still waiting, one that couldn't be applied to, or one that isn't
  in the inbox stays, and so do starred emails and emails no job was read from.

The source is wired only on the Mac where Gmail is connected
(``cli._job_sync``), so these requests come from the home IP, never the
server. ``daily-agent jobs alerts --dry-run`` shows what it would add.
"""

from __future__ import annotations

import asyncio
import html as htmllib
import logging
import random
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

from ..feed.job_postings import (
    APPLIED,
    EASY_APPLY,
    EXPIRED,
    EXTERNAL,
    SKIPPED,
    UNKNOWN,
    JobPostings,
    NewPosting,
    Posting,
    PostingError,
)

_LOG = logging.getLogger(__name__)

SOURCE = "linkedin"
# LinkedIn's job emails: job alerts, "jobs you may be interested in" and
# other recommendations. (jobs-noreply also sends application updates; those
# are left out by subject.)
SENDERS = (
    "jobalerts-noreply@linkedin.com",
    "jobs-listings@linkedin.com",
    "jobs-noreply@linkedin.com",
)
QUERY = "from:(" + " OR ".join(SENDERS) + ') -subject:"your application"'
INTERVAL = timedelta(minutes=30)
FIRST_LOOKBACK = timedelta(days=7)
# Mail can show up in a search a little after it arrived; seen jobs are
# skipped, so looking back a bit further costs nothing.
OVERLAP = timedelta(hours=1)
MAILS_PER_RUN = 50
# Tidying up (#302): how far back, and the states nothing more happens in.
TIDY_LOOKBACK = timedelta(days=30)
TIDY_MAILS = 100
FINISHED = (APPLIED, SKIPPED, EXPIRED)

GUEST_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}"
JOB_URL = "https://www.linkedin.com/jobs/view/{id}/"
# An ordinary browser's Accept headers; no cookies are ever sent.
GUEST_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
ENRICH_PER_RUN = 25
PAUSE = (2.0, 3.0)  # seconds between guest page requests
TIMEOUT = 20.0
THROTTLED = (429, 999)  # 999: LinkedIn's "go away" (cloud IPs, bursts)

MAX_SHORT = 200

# --- reading HTML (the standard library's parser, as a small tree) -------------- #
_VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "source",
    "track",
    "wbr",
}
_HIDDEN = {"head", "style", "script", "title", "noscript", "template"}
_BLOCK = {
    "address",
    "article",
    "aside",
    "blockquote",
    "button",
    "center",
    "dd",
    "div",
    "dl",
    "dt",
    "footer",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hr",
    "li",
    "ol",
    "p",
    "pre",
    "section",
    "table",
    "tbody",
    "td",
    "tfoot",
    "th",
    "thead",
    "tr",
    "ul",
}
# Blocks that end a paragraph (a blank line in a description).
_PARA = {
    "article",
    "blockquote",
    "dl",
    "footer",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "ol",
    "p",
    "pre",
    "section",
    "table",
    "ul",
}
COMMENT = "#comment"
_INVISIBLE = re.compile("[­͏​-‏⁠﻿]")


@dataclass
class Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list = field(default_factory=list)  # Node | str
    parent: Node | None = None

    @property
    def classes(self) -> set[str]:
        return set(self.attrs.get("class", "").split())

    def walk(self) -> Iterable[Node]:
        for child in self.children:
            if isinstance(child, Node):
                yield child
                yield from child.walk()

    def first(self, *classes: str) -> Node | None:
        """The first element (in page order) with any of ``classes``."""
        wanted = set(classes)
        return next((n for n in self.walk() if n.classes & wanted), None)


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#root")
        self._at = self.root

    def handle_starttag(self, tag, attrs):
        node = Node(tag, {k: v or "" for k, v in attrs}, parent=self._at)
        self._at.children.append(node)
        if tag not in _VOID:
            self._at = node

    def handle_startendtag(self, tag, attrs):
        self._at.children.append(
            Node(tag, {k: v or "" for k, v in attrs}, parent=self._at)
        )

    def handle_endtag(self, tag):
        node = self._at
        while node is not self.root and node.tag != tag:
            node = node.parent
        if node is not self.root:  # a stray end tag is ignored
            self._at = node.parent

    def handle_data(self, data):
        self._at.children.append(data)

    def handle_comment(self, data):
        self._at.children.append(Node(COMMENT, children=[data], parent=self._at))


def parse_html(markup: str) -> Node:
    builder = _TreeBuilder()
    builder.feed(markup or "")
    builder.close()
    return builder.root


def _squash(text: str) -> str:
    return " ".join(_INVISIBLE.sub("", text).split())


def text_of(node: Node | None, *, rich: bool = False) -> str:
    """A node's text. ``rich`` keeps paragraphs (a blank line), lines and
    list items ("- ") of a job description; otherwise it's one line."""
    if node is None:
        return ""
    out: list[str] = []
    owed = [0]  # line breaks due before the next text (at most 2)

    def gap(n: int, *, add: bool = False) -> None:
        owed[0] = min(2, owed[0] + n) if add else max(owed[0], n)

    def put(text: str) -> None:
        text = re.sub(r"\s+", " ", _INVISIBLE.sub("", text))
        if not text.strip():
            if not owed[0]:
                out.append(" ")
            return
        if owed[0] and out:
            out.append("\n" * owed[0] if rich else " ")
        owed[0] = 0
        out.append(text)

    def walk(n: Node) -> None:
        for child in n.children:
            if isinstance(child, str):
                put(child)
                continue
            if child.tag in _HIDDEN or child.tag == COMMENT:
                continue
            if child.tag == "br":
                gap(1, add=True)
                continue
            size = 2 if child.tag in _PARA else 1 if child.tag in _BLOCK else 0
            gap(size)
            if rich and child.tag == "li":
                put("- ")
            walk(child)
            gap(size)

    walk(node)
    if not rich:
        return _squash("".join(out))
    lines = [" ".join(line.split()) for line in "".join(out).split("\n")]
    return "\n".join(lines).strip()


# --- the emails --------------------------------------------------------------------- #
_JOB_LINK = re.compile(
    r"linkedin\.com/(?:comm/)?jobs/view/(?:[^/?#\s\"'<>]*?-)?(\d{6,})(?=[/?#&\s\"'<>]|$)",
    re.IGNORECASE,
)
_COMPANY_LINK = re.compile(r"linkedin\.com/(?:comm/)?company/", re.IGNORECASE)
# Link texts that aren't a job's title ("View job", "See all jobs", ...).
_GENERIC = re.compile(
    r"^(view|view job|view jobs|view details|see job|see jobs|see more|show more|"
    r"apply|apply now|easy apply|save|save job|unsubscribe|learn more|help|"
    r"manage job alerts|manage alerts|job alert settings|edit alert|more jobs|"
    r"(see|view|search)( all| other| for)?( \d[\d,+]*)?( more| new| other)? jobs?"
    r"( on linkedin)?)$",
    re.IGNORECASE,
)
# Lines in a job card that are neither the company nor the location.
_BADGE = re.compile(
    r"^(easy apply|promoted( by hirer)?|actively (recruiting|hiring|reviewing.*)|"
    r"new|viewed|applied|saved|reposted.*|hiring multiple candidates|"
    r"top applicant|fast[- ]growing.*|in your network|be an early applicant|"
    r"responses managed off linkedin|apply with resume.*|"
    r"(over )?\d[\d,+]* (school |company )?(alumni|alum|connections?|applicants?|"
    r"employees?)\b.*|"
    r"(your )?(skills?|profile) match.*|.*\b\d+ of \d+ skills\b.*|.*\d+% match.*|"
    r"(\d+|an?|one) (second|minute|hour|day|week|month|year)s? ago|just now|"
    r".*[₹$€£].*|.*\b(lpa|ctc)\b.*|.*/(yr|hr|mo|month|year|hour)\b.*)$",
    re.IGNORECASE,
)
_SEPARATOR = re.compile(r"\s+[·•|]\s+")
_NOT_ALERTS = re.compile(
    r"\b(your application|you applied|application (was )?(sent|viewed|submitted))\b",
    re.IGNORECASE,
)


def job_id_of(url: str) -> str:
    """LinkedIn's job id in a link (``""`` if it isn't a job's link): plain,
    with tracking params, with the title in the path, or percent-encoded in a
    redirect."""
    if not url:
        return ""
    for candidate in (url, unquote(url), unquote(unquote(url))):
        match = _JOB_LINK.search(candidate)
        if match:
            return match.group(1)
    return ""


def _norm(text: str) -> str:
    return re.sub(r"^[^\w]+|[^\w)]+$", "", text).strip()


def _generic(text: str) -> bool:
    return bool(_GENERIC.match(_norm(text)))


def _badge(text: str) -> bool:
    return bool(_BADGE.match(_norm(text) or text))


def _cut(text: str) -> str:
    return _squash(text)[:MAX_SHORT].strip()


@dataclass(frozen=True)
class AlertJob:
    """A job as a LinkedIn email showed it."""

    job_id: str
    title: str
    company: str = ""
    location: str = ""
    easy_apply: bool = False  # the card said "Easy Apply"

    @property
    def url(self) -> str:
        return JOB_URL.format(id=self.job_id)

    def merged(self, other: AlertJob) -> AlertJob:
        """This job, with what it lacked filled in from ``other``."""
        return replace(
            self,
            title=self.title or other.title,
            company=self.company or other.company,
            location=self.location or other.location,
            easy_apply=self.easy_apply or other.easy_apply,
        )


@dataclass(frozen=True)
class _Line:
    text: str
    href: str = ""


def _lines(root: Node) -> tuple[list[_Line], dict[str, str]]:
    """The email as lines of text, each with the link it's in (if any), and
    each job's logo ``alt`` text (usually the company)."""
    lines: list[_Line] = []
    logos: dict[str, str] = {}
    buf: list[str] = []
    buf_href = [""]

    def flush() -> None:
        text = _squash("".join(buf))
        if text:
            lines.append(_Line(text, buf_href[0]))
        buf.clear()

    def walk(node: Node, href: str) -> None:
        for child in node.children:
            if isinstance(child, str):
                if child.strip():
                    if buf and buf_href[0] != href:
                        flush()
                    buf_href[0] = href
                buf.append(child)
                continue
            tag = child.tag
            if tag in _HIDDEN or tag == COMMENT:
                continue
            if tag == "img":
                job = job_id_of(href)
                alt = re.sub(r"(?i)\s+logo$", "", _squash(child.attrs.get("alt", "")))
                if job and alt and alt.lower() != "linkedin":
                    logos.setdefault(job, alt)
                continue
            inner = child.attrs.get("href", "") if tag == "a" else href
            breaks = tag in _BLOCK or tag in ("a", "br")
            if breaks:
                flush()
            walk(child, inner)
            if breaks:
                flush()

    walk(root, "")
    flush()
    return lines, logos


def _company_and_place(info: list[str]) -> tuple[str, str]:
    """A card's company and location from the lines after its title:
    "Acme · Bengaluru (Hybrid)", or "Acme" then "Bengaluru"."""
    if not info:
        return "", ""
    parts = [p for p in _SEPARATOR.split(info[0]) if p.strip()]
    if len(parts) > 1:
        return parts[0], " · ".join(parts[1:])
    return info[0], (info[1] if len(info) > 1 else "")


def parse_alert(markup: str, text: str = "") -> list[AlertJob]:
    """The jobs in one LinkedIn job email, in the order shown, once each.

    From the HTML: links are grouped by job id; the title is the job link's
    first text that isn't "View job" and the like; the company and location
    are the card's next lines (badges like "Easy Apply", "3 connections" or a
    salary are skipped). A card ends at another job's link or any other link.
    The plain text (``text``), if given, fills in what the HTML lacked."""
    lines, logos = _lines(parse_html(markup))
    jobs: dict[str, AlertJob] = {}
    for i, line in enumerate(lines):
        job = job_id_of(line.href)
        if not job or _generic(line.text) or _badge(line.text):
            continue
        if job in jobs and jobs[job].company:
            continue  # seen (a "recently viewed" repeat): the first card wins
        info: list[str] = []
        easy = False
        for after in lines[i + 1 : i + 9]:
            other = job_id_of(after.href)
            if other and other != job:
                break  # the next card
            if after.href and not other and not _COMPANY_LINK.search(after.href):
                break  # "See all jobs", the footer
            if _norm(after.text).lower() == "easy apply":
                easy = True
                continue
            if after.text.lower() == line.text.lower() or _generic(after.text):
                continue
            if _badge(after.text):
                continue
            info.append(after.text)
            if len(info) == 2:
                break
        company, place = _company_and_place(info)
        found = AlertJob(
            job_id=job,
            title=_cut(line.text),
            company=_cut(company or logos.get(job, "")),
            location=_cut(place),
            easy_apply=easy,
        )
        jobs[job] = jobs[job].merged(found) if job in jobs else found
    if text:
        from_text = parse_alert_text(text)
        for job, known in jobs.items():
            if job in from_text:
                jobs[job] = known.merged(from_text[job])
        if not jobs:
            jobs = dict(from_text)
    return [job for job in jobs.values() if job.title]


def parse_alert_text(text: str) -> dict[str, AlertJob]:
    """Jobs from a LinkedIn email's plain-text part: each job is a few lines
    (title, company, location) followed by its "View job: <link>" line."""
    found: dict[str, AlertJob] = {}
    block: list[str] = []
    for raw in (text or "").splitlines():
        line = _squash(raw)
        job = job_id_of(line)
        if job:
            if job not in found:
                card = [x for x in block if not _generic(x) and not _badge(x)]
                title, company, place = "", "", ""
                if card and len(_SEPARATOR.split(card[-1])) > 1:
                    company, place = _company_and_place(card[-1:])
                    title = card[-2] if len(card) > 1 else ""
                elif len(card) >= 3:
                    title, company, place = card[-3:]
                elif len(card) == 2:
                    title, company = card
                if title:
                    found[job] = AlertJob(job, _cut(title), _cut(company), _cut(place))
            block = []
        elif line and not re.fullmatch(r"[-=_*~ ]+", line):
            block.append(line)
        elif line:
            block = []
    return found


def is_job_mail(subject: str) -> bool:
    """Whether a LinkedIn email is about jobs to look at (application
    updates aren't)."""
    return not _NOT_ALERTS.search(subject or "")


# --- the guest job page --------------------------------------------------------------- #
@dataclass(frozen=True)
class GuestJob:
    """What LinkedIn's logged-out job page says about a job."""

    title: str = ""
    company: str = ""
    location: str = ""
    description: str = ""
    posted: str = ""  # "2 days ago"
    apply_kind: str = UNKNOWN
    apply_url: str = ""

    @property
    def usable(self) -> bool:
        return bool(self.title or self.description)


def _offsite_link(link: str) -> str:
    """The company's own link from an offsite apply link: LinkedIn wraps it
    as ``.../jobs/view/externalApply/<id>?url=<the link>``."""
    link = htmllib.unescape(link.strip().strip("\"'").strip())
    if not link:
        return ""
    query = parse_qs(urlsplit(link).query)
    if "linkedin.com" in (urlsplit(link).hostname or "") and query.get("url"):
        link = query["url"][0]
    parts = urlsplit(link)
    if parts.scheme not in ("http", "https") or not parts.hostname or " " in link:
        return ""
    if parts.hostname.endswith("linkedin.com"):
        return ""  # not the company's site
    return link if len(link) <= 2000 else ""


def parse_guest_page(markup: str) -> GuestJob:
    """A ``jobs-guest/jobs/api/jobPosting/<id>`` page as a ``GuestJob``."""
    root = parse_html(markup)
    description = text_of(
        root.first("show-more-less-html__markup") or root.first("description__text"),
        rich=True,
    )
    criteria = []
    for item in root.walk():
        if "description__job-criteria-item" in item.classes:
            name = text_of(item.first("description__job-criteria-subheader"))
            value = text_of(item.first("description__job-criteria-text"))
            if name and value:
                criteria.append(f"{name}: {value}")
    if criteria:
        description = (description + "\n\n" + "\n".join(criteria)).strip()
    company = text_of(root.first("topcard__org-name-link"))
    location = ""
    for node in root.walk():
        if {"topcard__flavor", "topcard__flavor--bullet"} <= node.classes:
            location = text_of(node)
            break
    if not company:
        flavor = root.first("topcard__flavor")
        company = text_of(flavor) if flavor is not None else ""
    kind, apply_url = UNKNOWN, ""
    if "apply-link-offsite" in markup:
        kind = EXTERNAL
        code = next(
            (
                n
                for n in root.walk()
                if n.tag == "code" and n.attrs.get("id") == "applyUrl"
            ),
            None,
        )
        raw = ""
        if code is not None:
            raw = "".join(
                "".join(c.children) if isinstance(c, Node) else c for c in code.children
            )
        if not raw:
            match = re.search(r"https?://[^\"'\s<>]*externalApply/[^\"'\s<>]+", markup)
            raw = match.group(0) if match else ""
        apply_url = _offsite_link(raw)
    elif "apply-link-onsite" in markup:
        kind = EASY_APPLY
    return GuestJob(
        title=_cut(text_of(root.first("top-card-layout__title", "topcard__title"))),
        company=_cut(company),
        location=_cut(location),
        description=description,
        posted=text_of(root.first("posted-time-ago__text")),
        apply_kind=kind,
        apply_url=apply_url,
    )


_AGO = re.compile(
    r"\b(\d+|an?|one)\s+(minute|hour|day|week|month|year)s?\s+ago\b", re.IGNORECASE
)
_UNIT = {
    "minute": timedelta(minutes=1),
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(weeks=1),
    "month": timedelta(days=30),
    "year": timedelta(days=365),
}


def posted_at(ago: str, now: datetime) -> datetime | None:
    """When "2 days ago" was, from ``now`` (``None`` if it isn't a time)."""
    if re.search(r"\bjust now\b", ago or "", re.IGNORECASE):
        return now
    match = _AGO.search(ago or "")
    if not match:
        return None
    count = match.group(1).lower()
    n = int(count) if count.isdigit() else 1
    return now - n * _UNIT[match.group(2).lower()]


# --- the source -------------------------------------------------------------------- #
class Throttled(Exception):
    """LinkedIn asked us to slow down (or to sign in): stop for this run."""


_SIGN_IN = re.compile(r"authwall|login|signup|checkpoint", re.IGNORECASE)


async def read_guest_page(
    client: httpx.AsyncClient, job_id: str, *, url: str = ""
) -> GuestJob | None:
    """A job's logged-out guest page (``None`` if it can't be read). Raises
    ``Throttled`` on a 429 / 999, the sign-in wall, or no connection. The
    LinkedIn search (#257) passes ``url``, the job's public page (the same
    markup, whole), instead of ``GUEST_URL``."""
    client.cookies.clear()  # never send cookies back
    try:
        reply = await client.get(
            url or GUEST_URL.format(id=job_id), headers=GUEST_HEADERS
        )
    except httpx.HTTPError as exc:
        raise Throttled(f"couldn't reach LinkedIn ({type(exc).__name__})") from exc
    if reply.status_code in THROTTLED:
        raise Throttled(f"LinkedIn said {reply.status_code}")
    if reply.is_redirect:
        if _SIGN_IN.search(reply.headers.get("location", "")):
            raise Throttled("LinkedIn asked to sign in")
        return None
    if reply.status_code != 200:
        return None
    page = parse_guest_page(reply.text)
    if not page.usable and "authwall" in reply.text.lower():
        raise Throttled("LinkedIn asked to sign in")
    return page


@dataclass
class AlertsRun:
    """How the last ``find`` went (for logs and the dry run)."""

    emails: list[str] = field(default_factory=list)  # their subjects
    jobs: int = 0  # distinct jobs in them
    known: int = 0  # already in the inbox: skipped, not fetched
    enriched: int = 0  # read from the guest page
    missed: int = 0  # guest page fetched but not usable (gone, ...)
    dropped: int = 0  # no title or company even after that
    stopped: str = ""  # why reading guest pages stopped early

    def summary(self) -> str:
        text = (
            f"{len(self.emails)} email(s), {self.jobs} job(s): "
            f"{self.known} already in the inbox, {self.enriched} read in full"
        )
        if self.missed:
            text += f", {self.missed} job page(s) not usable"
        if self.dropped:
            text += f", {self.dropped} without a title or company"
        if self.stopped:
            text += f"; stopped reading job pages: {self.stopped}"
        return text


Sleep = Callable[[float], Awaitable[None]]


class LinkedInAlerts:
    """A ``JobSource``: LinkedIn's job emails in the connected Gmail."""

    name = SOURCE
    interval = INTERVAL

    def __init__(
        self,
        gmail,
        postings: JobPostings | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
        pause: Callable[[], float] = lambda: random.uniform(*PAUSE),
        enrich_limit: int = ENRICH_PER_RUN,
        mails: int = MAILS_PER_RUN,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        trash: bool = False,
    ) -> None:
        self.gmail = gmail
        self.trash = trash
        self.postings = postings
        self.transport = transport
        self.sleep = sleep
        self.pause = pause
        self.enrich_limit = max(0, enrich_limit)
        self.mails = mails
        self.clock = clock
        self.last_run = AlertsRun()

    async def find(self, *, since: datetime | None) -> list[NewPosting]:
        run = self.last_run = AlertsRun()
        jobs = await self.read(since=since, run=run)
        fresh = [job for job in jobs if not self._known(job)]
        run.known = len(jobs) - len(fresh)
        found = await self.enrich(fresh, run)
        _LOG.info("LinkedIn job emails: %s", run.summary())
        if run.stopped:
            _LOG.warning(
                "LinkedIn job pages: %s; the rest keep the email's info", run.stopped
            )
        return found

    async def read(self, *, since: datetime | None, run: AlertsRun) -> list[AlertJob]:
        """The jobs in the job emails since ``since`` (newest email first)."""
        start = (since - OVERLAP) if since else self.clock() - FIRST_LOOKBACK
        mails = await self.gmail.search(QUERY, since=start, limit=self.mails)
        jobs: dict[str, AlertJob] = {}
        for mail in mails:
            if not is_job_mail(mail.subject):
                continue
            run.emails.append(mail.subject)
            try:
                found = parse_alert(mail.html, mail.text)
            except Exception as exc:  # noqa: BLE001 - one odd email, not the run
                _LOG.warning("LinkedIn email %s: %s", mail.id, exc)
                continue
            for job in found:
                jobs[job.job_id] = (
                    jobs[job.job_id].merged(job) if job.job_id in jobs else job
                )
        run.jobs = len(jobs)
        return list(jobs.values())

    async def tidy(self) -> int:
        """Move the job emails whose jobs are all dealt with to Trash; how
        many were moved. Nothing without ``trash`` or Gmail's permission."""
        if not self.trash or self.postings is None:
            return 0
        if not await self.gmail.can_trash():
            _LOG.info(
                "Finished job emails stay: run `daily-agent messages connect "
                "gmail` again to allow moving them to Trash"
            )
            return 0
        mails = await self.gmail.search(
            f"{QUERY} -is:starred",
            since=self.clock() - TIDY_LOOKBACK,
            limit=TIDY_MAILS,
        )
        moved = 0
        for mail in mails:
            if is_job_mail(mail.subject) and self._finished(mail):
                await self.gmail.trash(mail.id)
                moved += 1
        if moved:
            _LOG.info("Moved %d finished job email(s) to Trash", moved)
        return moved

    def _finished(self, mail) -> bool:
        """Every job in the email is dealt with (and there is at least one)."""
        try:
            jobs = parse_alert(mail.html, mail.text)
        except Exception as exc:  # noqa: BLE001 - one odd email stays
            _LOG.warning("LinkedIn email %s: %s", mail.id, exc)
            return False
        stored = [self._stored(job) for job in jobs]
        return bool(stored) and all(
            posting is not None and posting.state in FINISHED for posting in stored
        )

    def _known(self, job: AlertJob) -> bool:
        """Already in the inbox (this job id, or the same job from elsewhere)."""
        return self._stored(job) is not None

    def _stored(self, job: AlertJob) -> Posting | None:
        """The inbox's posting for a job in an email."""
        # Without a company yet, only the job id can match ("?" stands in).
        probe = self._posting(replace(job, company=job.company or "?"), None)
        if self.postings is None or probe is None:
            return None
        try:
            return self.postings.duplicate_of(probe)
        except PostingError:
            return None

    async def enrich(self, jobs: list[AlertJob], run: AlertsRun) -> list[NewPosting]:
        """Each job as a ``NewPosting``; up to ``enrich_limit`` of them with
        their guest page read first, one every 2-3 s."""
        found: list[NewPosting] = []
        fetched = 0
        async with httpx.AsyncClient(
            transport=self.transport, timeout=TIMEOUT, follow_redirects=False
        ) as client:
            for job in jobs:
                page = None
                if not run.stopped and fetched < self.enrich_limit:
                    if fetched:
                        await self.sleep(self.pause())
                    fetched += 1
                    try:
                        page = await self.guest_page(client, job.job_id)
                    except Throttled as exc:
                        run.stopped = str(exc)
                    if page is not None and page.usable:
                        run.enriched += 1
                    elif not run.stopped:
                        run.missed += 1
                posting = self._posting(job, page)
                if posting is None:
                    run.dropped += 1
                else:
                    found.append(posting)
        return found

    async def guest_page(
        self, client: httpx.AsyncClient, job_id: str
    ) -> GuestJob | None:
        """The job's guest page (see ``read_guest_page``)."""
        return await read_guest_page(client, job_id)

    def _posting(self, job: AlertJob, page: GuestJob | None) -> NewPosting | None:
        page = page if page is not None and page.usable else GuestJob()
        title = job.title or page.title
        company = page.company or job.company
        if not (title and company):
            return None
        kind = page.apply_kind
        if kind == UNKNOWN and job.easy_apply:
            kind = EASY_APPLY
        return NewPosting(
            source=SOURCE,
            external_id=job.job_id,
            url=job.url,
            title=title,
            company=company,
            location=job.location or page.location,
            description=page.description,
            apply_url=page.apply_url,
            apply_kind=kind,
            posted_at=posted_at(page.posted, self.clock()),
        )
