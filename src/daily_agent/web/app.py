"""The web feed: a scrollable page over every stored insight (issues #77, #80).

Server-rendered HTML plus a little vanilla JS (infinite scroll, in-place
save/hide, on-screen view tracking, a "new insights" pill). No frontend build.
Every action also works without JS through plain form posts and redirects.

It only reads the insight store and writes reader state (``web_feed_state``,
``web_feed_sessions``); the outbox and Telegram delivery are untouched.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import subprocess
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Sequence
from urllib.parse import parse_qs, quote, urlencode

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import (
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from ..agents.company_researcher import SECTIONS as RESEARCH_SECTIONS
from ..feed.company_research import ResearchStore
from ..feed.contact_import import add_people
from ..feed.resume import MAX_BANK, ResumeError, Resumes, bank_fingerprint
from ..feed.resume_drafts import (
    DraftError,
    DraftStore,
    approved_from_form,
    default_label,
    render_html as render_resume_doc,
)
from ..feed.resume_image import PreviewError, first_page_png
from ..feed.resume_prep import PrepStore as ResumePrepStore
from ..feed.resume_tailoring import TailorStore
from ..feed.messages import (
    CHANNELS,
    FIND_OUTREACH,
    IMPORT_CHAT,
    LIST_CHATS,
    JobQueue,
    MessageError,
    MessageStore,
    handle_link,
    show_phone,
)
from ..feed.assistant import AssistantError, AssistantStore, undo
from ..feed.code_practice import MAX_CODE_CHARS, CodeError, CodePractice, run_code
from ..feed.slides import SlideStore
from ..feed.follow_ups import nudge_request
from ..feed.today import build_today
from ..feed.covers import CoverStore, cover_slug
from ..feed.job_board import STALE_DAYS, build_board, follow_up_request
from ..feed.job_board import card as application_card
from ..feed.job_mail import JobMailStore
from ..feed.job_mail import undo as undo_mail
from ..feed.job_search import (
    ACTIVE,
    APPLIED,
    CLOSE_REASONS,
    NOTE,
    OUTCOMES,
    ROUND_KINDS,
    STAGES,
    JobError,
    JobSearch,
)
from ..feed.instagram_posts import InstagramStore, InstagramSync, shortcode_of
from ..feed.job_boards import BoardError, JobBoards
from ..feed.job_postings import (
    APPLIED as JOB_APPLIED,
    APPROVED as JOB_APPROVED,
    EXPIRED as JOB_EXPIRED,
    FAILED as JOB_FAILED,
    NEW as JOB_NEW,
    READY as JOB_READY,
    SCORED as JOB_SCORED,
    SKIPPED as JOB_SKIPPED,
    JobPostings,
    PostingError,
    manual_posting,
)
from ..feed.job_fetch import JobFetcher, fetch_job
from ..feed.job_profile import JobProfile, ProfileError, answer_pairs
from ..feed.chrome_apply import ChromeApplyError, ChromeRuns
from ..feed.job_applications import (
    REVIEW as APPLY_REVIEW,
    ApplicationError,
    Applications,
    application_target,
)
from ..feed.job_apply import retry as retry_application
from ..feed.job_loops import APPLYING, JOBS, LOOPS, QUICK, RESUMES, JobLoops
from ..feed.mock_interviews import DEFAULT_QUESTIONS, InterviewError, InterviewStore
from ..feed.preferences import Preferences
from ..feed.prep import PrepStore, PrepSync
from ..feed.prep_drill import PrepDrill, drill_forever
from ..feed.prep_grades import GOT, GRADES, MISSED, GradeStore
from ..feed.prep_progress import PrepProgress, interview_day, local_zone
from ..feed.prep_tracks import DESIGN, DSA, RESUME, TRACKS, slug
from ..feed.prep_view import reveal_label, steps_of, tag_label
from ..feed.questions import QuestionError, QuestionStore, QuestionSync
from ..feed.ratings import DOWN, UP, Ratings
from ..feed.story_queue import now_utc, sync_forever
from ..feed.videos import VideoStore, VideoSync
from ..feed.web_feed import FOR_YOU, INTERVIEW, PREP_TYPES, VIEWS, WebFeed
from ..sources.instagram import InstagramAuthError, InstagramError, is_instagram_link
from ..sources.job_portals import PORTALS, stopped
from ..sources.youtube import BadSourceLink, YouTubeError
from .render import (
    ago,
    ago_long,
    back_in,
    cover_style,
    inline_markdown,
    inline_spans,
    kinds,
    label,
    longdate,
    source_hue,
    source_initial,
    type_class,
    until,
)

HERE = Path(__file__).parent

# action -> (WebFeed method name, value)
_ACTIONS = {
    "save": ("set_saved", True),
    "unsave": ("set_saved", False),
    "hide": ("set_hidden", True),
    "unhide": ("set_hidden", False),
}
# 👍 / 👎 / Undo (issue #126): rate an item; 👎 also hides it.
_RATE_ACTIONS = (UP, DOWN, "unrate")
# Old bookmarks: the chronological view used to be called "all".
_VIEW_ALIASES = {"all": "latest"}
MAX_SEEN_BATCH = 500
MAX_SEEN_BODY = 64 * 1024
MAX_FORM_BODY = 8 * 1024
# Code sent to "Run tests" (#164), urlencoded (up to 3 bytes become 9).
MAX_CODE_BODY = MAX_CODE_CHARS * 9 + 1024
MAX_PARALLEL_RUNS = 2
MAX_JOB_FORM = 64 * 1024  # notes can be long
# A pasted job description (up to 50,000 characters) or the answers bank.
MAX_POSTING_FORM = 400 * 1024
# The jobs inbox's tabs (#192): which posting states each one lists. An
# approved job is in Resume until its resume is final, then Ready to apply
# (#232); an auto-apply attempt that handed it back (failed) is there too.
_JOB_TABS: dict[str, tuple[str, tuple[str, ...]]] = {
    "matches": ("Matches", (JOB_SCORED, JOB_NEW)),
    "resume": ("Resume", (JOB_APPROVED,)),
    "ready": ("Ready to apply", (JOB_READY, JOB_FAILED)),
    "applied": ("Applied", (JOB_APPLIED,)),
    "skipped": ("Skipped", (JOB_SKIPPED, JOB_EXPIRED)),
}


# States a site-applied job (#238, #240) is hidden in: still on its way to
# applied.
_SITE_WAITING = (JOB_NEW, JOB_SCORED, JOB_APPROVED, JOB_READY)


def _job_tab(state: str) -> str:
    return next(
        (tab for tab, (_, states) in _JOB_TABS.items() if state in states), "matches"
    )


def _feed_url(
    view: str = "", type: str = "", q: str = "", *, home: str = FOR_YOU, **extra: str
) -> str:
    """A feed link. Bare ``/`` is the Today page (#168), so a feed link always
    names its view; ``home`` (#162) is the view when none is given."""
    view = view or home
    params = {"view": view, "type": type, "q": q, **extra}
    query = urlencode({k: v for k, v in params.items() if v})
    return "/?" + query if query else "/"


def _reader_url(key: str, back: str = "", **params: str) -> str:
    """``/i/<key>``, opened from ``back`` (its close link), with ``params``."""
    query = urlencode({k: v for k, v in {"from": back, **params}.items() if v})
    return f"/i/{quote(key, safe='')}" + ("?" + query if query else "")


# The Interview tab's decks (#137): what "every ... that's due" counts.
_DECK_NAMES = {
    "": "card",
    RESUME: "question",
    DSA: "DSA card",
    DESIGN: "system design card",
}


def _safe_next(value: str | None) -> str:
    """Only allow local redirects (no open redirect via ``next``).

    Browsers treat ``/\\`` like ``//`` (scheme-relative), so both are refused.
    """
    if value and value.startswith("/") and value[1:2] not in ("/", "\\"):
        return value
    return "/"


def _py(value: object, limit: int = 600) -> str:
    """A test's value as Python writes it (``None``, ``True``, ``'a'``)."""
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _day(value: str) -> str:
    """``2026-12-03`` -> ``Thu, 3 Dec`` (a year only when it isn't this one)."""
    try:
        day = date.fromisoformat(str(value)[:10])
    except ValueError:
        return str(value)
    label = f"{day:%a}, {day.day} {day:%b}"
    return label if day.year == date.today().year else f"{label} {day.year}"


def _call_link(person, handles: dict[str, str] | None) -> str:
    """A ``tel:`` link for someone with a number: the phone they were saved
    with, else their WhatsApp number (every WhatsApp contact has a phone)."""
    if person.contact_href.startswith("tel:"):
        return person.contact_href
    number = (handles or {}).get("whatsapp", "")
    return "tel:+" + number if number else ""


def _reach_link(person, handles: dict[str, str] | None) -> str:
    """How to message someone from their card: the contact they were saved
    with, else a WhatsApp chat, an email or a LinkedIn profile from the
    handles their messages sync on. A bare phone is left to the Call button
    unless there's nothing else."""
    handles = handles or {}
    if person.contact_href and not person.contact_href.startswith("tel:"):
        return person.contact_href
    for channel in ("whatsapp", "gmail", "linkedin"):
        link = handle_link(channel, handles.get(channel, ""))
        if link:
            return link
    return ""


def _same_origin(request: Request) -> bool:
    """Reject cross-site POSTs (a page elsewhere can't flip reader state)."""
    origin = request.headers.get("origin")
    if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
        return False
    site = request.headers.get("sec-fetch-site")
    return site in (None, "same-origin", "none")


def _asset_version() -> str:
    """Short hash of the static files, appended to their URLs (cache-busting)."""
    digest = hashlib.sha1()
    for name in ("app.css", "app.js", "sw.js"):
        digest.update((HERE / "static" / name).read_bytes())
    return digest.hexdigest()[:10]


def _running_commit() -> str:
    """The git commit this server runs ("" outside a checkout), for /version:
    deploy-on-merge waits for it after a restart (issue #128)."""
    try:
        done = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=HERE,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


async def _form_lists(request: Request, limit: int) -> dict[str, list[str]]:
    """A urlencoded form body with every value per field (multi-selects)."""
    body = await request.body()
    if len(body) > limit:
        return {}
    return parse_qs(body.decode(errors="replace"), keep_blank_values=True)


async def _form(request: Request, limit: int = MAX_FORM_BODY) -> dict[str, str]:
    """A small urlencoded form body (first value per field)."""
    body = await request.body()
    if len(body) > limit:
        return {}
    fields = parse_qs(body.decode(errors="replace"), keep_blank_values=True)
    return {name: values[0] for name, values in fields.items()}


def create_app(
    db_path: str | Path,
    *,
    page_size: int = 20,
    prep_mix: float = 0.5,
    allowed_hosts: Sequence[str] | None = None,
    drill: PrepDrill | None = None,
    local_tz: str = "Asia/Kolkata",
    interview_date: str = "",
    videos: VideoSync | None = None,
    instagram: InstagramSync | None = None,
    video_loop: bool = False,
    video_idle_seconds: float = 600.0,
    prep: PrepSync | None = None,
    prep_loop: bool = False,
    questions: QuestionSync | None = None,
    question_loop: bool = False,
    question_poll_seconds: float = 15.0,
    job_loops: JobLoops | None = None,
    job_loop: bool = False,
    work_insights: bool = True,
    home: str = FOR_YOU,
    follow_up_after_days: int = 4,
    stale_application_days: int = STALE_DAYS,
    job_fetcher: JobFetcher | None = fetch_job,
) -> Starlette:
    """Build the feed app.

    ``allowed_hosts`` restricts the ``Host`` header (requests for any other name
    get a 400). The CLI always sets it: without it, a hostile website could use
    DNS rebinding to point its own name at this loopback server and read the
    feed. ``None`` disables the check (tests).

    ``videos`` lets the Sources page follow YouTube channels (issue #99), and
    ``instagram`` Instagram accounts (issue #107; ``None`` until connected).
    With ``video_loop`` the server also writes their stories in the background.
    With ``prep`` and ``prep_loop`` it writes queued interview-prep concept
    explainers (issue #108). Questions asked under an item are always stored;
    with ``questions`` and ``question_loop`` the server also answers them,
    checking for new ones every ``question_poll_seconds`` (issue #119). The
    same loop runs mock-interview turns (``questions.interviews``, #133).
    With ``job_loops`` and ``job_loop`` the job pipeline runs beside it in
    loops of its own (find and score, resumes, applying, and a quick one for
    Apply in my Chrome and folder copies; #259), at the same poll interval,
    each woken by the reader's actions.

    ``prep_mix`` is the share of a For you edition that is interview prep
    while the reader's Prep mode switch is on (issue #132).

    ``drill`` sends the Telegram prep drill in the background; ``local_tz``
    and ``interview_date`` set the progress page's days (issue #136).

    Interview-prep focus (issue #162): with ``work_insights`` off the feed
    hides work insights everywhere, and ``home`` is the tab ``/`` opens.

    An application in Applied with nothing logged for
    ``stale_application_days`` is silent (#193): marked on the board and
    listed on Today.

    ``job_fetcher`` reads a job pasted on ``/jobs`` from its link (#242;
    ``feed/job_fetch.fetch_job``); ``None`` turns the fetch off.
    """
    home = _VIEW_ALIASES.get(home, home)
    if home not in VIEWS:
        raise ValueError(f"unknown home tab {home!r}; pick one of {', '.join(VIEWS)}")
    feed = WebFeed(db_path, work_insights=work_insights)

    def feed_url(view: str = "", type: str = "", q: str = "", **extra: str) -> str:
        return _feed_url(view, type, q, home=home, **extra)

    covers = CoverStore(db_path)
    slide_store = SlideStore(db_path)
    video_store = videos.store if videos is not None else VideoStore(db_path)
    ig_store = instagram.store if instagram is not None else InstagramStore(db_path)
    prep_store = prep.store if prep is not None else PrepStore(db_path)
    question_store = (
        questions.store if questions is not None else QuestionStore(db_path)
    )
    ratings = Ratings(db_path)
    grades = GradeStore(db_path)
    practice = CodePractice(db_path)
    runs = asyncio.Semaphore(MAX_PARALLEL_RUNS)
    jobs = JobSearch(db_path)
    mail = MessageStore(db_path)
    chat_jobs = JobQueue(db_path)
    resumes = Resumes(db_path)
    tailoring = TailorStore(db_path)
    drafts = DraftStore(db_path)
    resume_preps = ResumePrepStore(db_path)  # the Mac's resume work (#233)
    research = ResearchStore(db_path)
    postings = JobPostings(db_path)
    job_profile = JobProfile(db_path)
    job_mail = JobMailStore(db_path)  # applications updated from email (#196)
    job_boards = JobBoards(db_path)
    applications = Applications(db_path)  # applications the Mac sends (#197)
    chrome_runs = ChromeRuns(db_path)  # Apply in my Chrome (#243)
    assistant = (
        questions.assistant.store
        if questions is not None and questions.assistant is not None
        else AssistantStore(db_path)
    )
    prefs = Preferences(db_path)
    # Once: practice cards that views (not grades) scheduled away come back,
    # now that only a grade moves a practice card.
    if prefs.get("prep_views_released") is None:
        feed.release_ungraded_prep(set(grades.latest()))
        prefs.set("prep_views_released", "1")
    prep_progress = PrepProgress(db_path)
    zone = local_zone(local_tz)
    interview_on = interview_day(interview_date)
    commit = _running_commit()
    wake = asyncio.Event()
    ig_wake = asyncio.Event()
    ask_wake = asyncio.Event()
    # The job pipeline's loops (#259), each woken when the reader acts.
    job_wakes = {stage: asyncio.Event() for stage in LOOPS}
    find_wake, resume_wake = job_wakes[JOBS], job_wakes[RESUMES]
    apply_wake, quick_wake = job_wakes[APPLYING], job_wakes[QUICK]

    def post_media(key: str):
        """What to show for an Instagram story (None for anything else)."""
        shortcode = shortcode_of(key)
        return ig_store.media(shortcode) if shortcode else None

    def post_slides(post) -> list[dict[str, str]]:
        """An Instagram carousel's images as card slides (#157)."""
        return [{"src": post.image_url(n), "caption": ""} for n in range(post.images)]

    def slides_of(key: str) -> list[dict[str, str]]:
        """A slide story's slides for its card (#158); [] if it has none."""
        found = slide_store.summary(key)
        if found is None:
            return []
        version, captions = found
        ref, v = quote(key, safe=""), quote(version, safe="")
        return [
            {"src": f"/slides/{n}/{ref}?v={v}", "caption": caption}
            for n, caption in enumerate(captions)
        ]

    def cover_url(key: str) -> str:
        """URL of the insight's illustrated cover, or "" if it has none."""
        slug = cover_slug(key)
        version = covers.version(key) if slug else None
        if not version:
            return ""
        return f"/covers/{slug}.svg?v={quote(version, safe='')}"

    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters.update(
        md=inline_markdown,
        ago=ago,
        until=until,
        label=label,
        type_class=type_class,
        longdate=longdate,
        ago_long=ago_long,
        kinds=kinds,
        mdi=inline_spans,
        back_in=back_in,
        tag_label=tag_label,
        reveal=reveal_label,
        py=lambda value: _py(value),
        day=lambda value: _day(value),
    )

    def last_grade(key: str):
        """A prep card's latest grade (None if never graded)."""
        return grades.latest([key]).get(key)

    templates.env.globals.update(
        steps_of=steps_of,
        reader_url=_reader_url,
        last_grade=last_grade,
        due_of=feed.due_at,
        grade_names=GRADES,
        track_names=TRACKS,
        deck_names=_DECK_NAMES,
        code_tests_for=practice.tests,
        code_attempt=practice.attempt,
    )
    templates.env.globals.update(
        quote=lambda s: quote(s, safe=""),
        feed_url=feed_url,
        cover_style=cover_style,
        cover_url=cover_url,
        post_media=post_media,
        post_slides=post_slides,
        slides_of=slides_of,
        questions_for=question_store.thread,
        rating_of=ratings.get,
        source_hue=source_hue,
        source_initial=source_initial,
        asset_version=_asset_version(),
    )

    def _for_you(request: Request, type_: str, partial: bool) -> Response | dict:
        params = request.query_params
        edition = params.get("session") or ""
        try:
            offset = int(params.get("offset") or 0)
        except ValueError:
            return PlainTextResponse("Invalid offset.", status_code=400)
        # Prep mode (#132) mixes prep into the all-types deck; a type chip
        # still shows just that type.
        prep_on = prep_mix > 0 and prefs.prep_mode()
        mix = prep_mix if prep_on and not type_ else 0.0

        def build() -> str:
            return feed.new_edition(type=type_ or None, prep_mix=mix)

        if not edition:
            if partial:
                return PlainTextResponse("Missing session.", status_code=400)
            edition, offset = build(), 0
        try:
            page = feed.edition_page(edition, offset=offset, limit=page_size)
        except KeyError:
            if partial:
                return templates.TemplateResponse(
                    request,
                    "_expired.html",
                    {"fresh_url": feed_url(view=FOR_YOU)},
                    status_code=410,
                )
            edition = build()
            page = feed.edition_page(edition, offset=0, limit=page_size)
            offset = 0
        return {
            "prep_mode": prep_on,
            "prep_mixed": mix > 0,
            "entries": page.entries,
            "session_id": edition,
            "first_page": offset == 0,
            "more_url": (
                # The chip's type rides along, so a later page knows the
                # edition wasn't a prep mix.
                feed_url(
                    view=FOR_YOU,
                    type=type_,
                    session=edition,
                    offset=str(page.next_offset),
                )
                if page.next_offset is not None
                else None
            ),
            "next_revisit": None
            if page.next_offset is not None
            else feed.next_revisit_at(prep=mix > 0),
        }

    def _chronological(
        request: Request, view: str, type_: str, q: str
    ) -> Response | dict:
        cursor = request.query_params.get("cursor") or None
        try:
            page = feed.page(
                view=view, type=type_ or None, query=q, cursor=cursor, limit=page_size
            )
        except ValueError as exc:
            return PlainTextResponse(str(exc), status_code=400)
        filters = {"view": view, "type": type_, "q": q}
        return {
            "entries": page.entries,
            # Views in a chronological list count once per page load.
            "session_id": request.query_params.get("pv")
            or "p-" + secrets.token_urlsafe(6),
            "first_page": cursor is None,
            "more_url": (
                feed_url(**filters, cursor=page.next_cursor)
                if page.next_cursor
                else None
            ),
        }

    def _interview(
        request: Request, deck: dict[str, str], partial: bool
    ) -> Response | dict:
        """The Interview tab: a practice deck rebuilt on every visit (#117),
        of one track, resume point and tag (``deck``; #137)."""
        params = request.query_params
        edition = params.get("session") or ""
        narrow = {name: value or None for name, value in deck.items() if name != "all"}
        try:
            offset = int(params.get("offset") or 0)
        except ValueError:
            return PlainTextResponse("Invalid offset.", status_code=400)

        def build() -> str:
            return feed.new_edition(
                interview=True, browse=deck.get("all") == "1", **narrow
            )

        if not edition:
            if partial:
                return PlainTextResponse("Missing session.", status_code=400)
            edition, offset = build(), 0
        try:
            page = feed.edition_page(edition, offset=offset, limit=page_size)
        except KeyError:
            if partial:
                return templates.TemplateResponse(
                    request,
                    "_expired.html",
                    {"fresh_url": feed_url(view=INTERVIEW)},
                    status_code=410,
                )
            edition, offset = build(), 0
            page = feed.edition_page(edition, offset=0, limit=page_size)
        return {
            "entries": page.entries,
            "session_id": edition,
            "first_page": offset == 0,
            "more_url": (
                feed_url(
                    view=INTERVIEW,
                    **deck,
                    session=edition,
                    offset=str(page.next_offset),
                )
                if page.next_offset is not None
                else None
            ),
            "next_revisit": None
            if page.next_offset is not None
            else feed.next_revisit_at(interview=True, **narrow),
        }

    def _deck(params) -> dict[str, str]:
        """The Interview deck a URL asks for: ``track``, ``tag`` and ``point``
        (a resume point implies the Resume track; old links carry only it)."""
        track = params.get("track") or ""
        track = track if track in TRACKS else ""
        point = (params.get("point") or "").strip().lower()[:20]
        if point and track in ("", RESUME):
            track = RESUME
        else:
            point = ""
        return {
            "track": track,
            "tag": slug(params.get("tag") or "", limit=40),
            "point": point,
            # Browse every card of the deck, due or not.
            "all": "1" if params.get("all") == "1" else "",
        }

    def today_summary():
        return build_today(
            today(),
            jobs=jobs,
            feed=feed,
            practice=practice,
            interview_on=interview_on,
            mail=mail,
            zone=zone,
            wait_days=follow_up_after_days,
            stale_days=stale_application_days,
            job_mail=job_mail,
        )

    templates.env.globals.update(today_summary=today_summary, nudge_text=nudge_request)

    def today_page(request: Request) -> Response:
        """Today (#168): what's due across the job search and practice."""
        return templates.TemplateResponse(request, "today.html", {})

    def index(request: Request) -> Response:
        params = request.query_params
        if not params:
            return today_page(request)
        view = params.get("view") or home
        view = _VIEW_ALIASES.get(view, view)
        if view not in VIEWS:
            return PlainTextResponse(f"Unknown view: {view}", status_code=400)
        type_ = params.get("type") or ""
        q = params.get("q") or ""
        deck = _deck(params)
        partial = params.get("partial") == "1"
        if view in (FOR_YOU, "latest") and type_ in PREP_TYPES and not partial:
            # Old links to the Interview/Concept chips: prep has its own tab now.
            return RedirectResponse(feed_url(view=INTERVIEW), status_code=303)

        if view == FOR_YOU:
            result = _for_you(request, type_, partial)
        elif view == INTERVIEW:
            result = _interview(request, deck, partial)
        else:
            result = _chronological(request, view, type_, q)
        if isinstance(result, Response):
            return result
        filters = {"view": view, "type": type_, "q": q}
        if view == INTERVIEW:
            filters = {"view": view, **deck}
        context = {
            **result,
            "filters": filters,
            "show_revisit": view in (FOR_YOU, INTERVIEW),
            "next_url": feed_url(**filters),
        }
        if view not in (FOR_YOU, INTERVIEW) and context["more_url"]:
            # Keep one page-load id across this list's infinite scroll.
            context["more_url"] += "&pv=" + quote(context["session_id"], safe="")
        if partial:
            return templates.TemplateResponse(request, "_cards.html", context)
        context.update(
            prep_toggle=prep_mix > 0,
            views=VIEWS,
            types=feed.types(),
            # Track chips hide empty tracks (unless picked); points sit
            # under Resume.
            tracks=[
                (track, name, count)
                for track, name, count in feed.interview_tracks()
                if count or track == deck["track"]
            ]
            if view == INTERVIEW
            else [],
            points=feed.interview_points()
            if view == INTERVIEW and deck["track"] == RESUME
            else [],
            unseen=feed.unseen_count(),
            opened_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        return templates.TemplateResponse(request, "index.html", context)

    async def prep_switch(request: Request) -> Response:
        """The Prep mode switch on For you (issue #132). Body: ``on=1|0``."""
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        on = (await _form(request)).get("on")
        if on not in ("0", "1"):
            return PlainTextResponse("Expected on=1 or on=0.", status_code=400)
        await run_in_threadpool(prefs.set_prep_mode, on == "1")
        # A fresh For you edition, built with the new setting.
        return RedirectResponse(feed_url(view=FOR_YOU), status_code=303)

    def progress(request: Request) -> Response:
        """How prepared the reader is (#136). Read-only, so the server shows
        it too."""
        return templates.TemplateResponse(
            request,
            "progress.html",
            {
                "p": prep_progress.build(
                    now=datetime.now(timezone.utc),
                    zone=zone,
                    interview_date=interview_on,
                )
            },
        )

    sw_body = (
        (HERE / "static" / "sw.js")
        .read_text()
        .replace("__VERSION__", templates.env.globals["asset_version"])
    )

    def service_worker(request: Request) -> Response:
        """The installed app's service worker (issue #154), served from the root
        so it controls every page. no-cache: the browser checks for a new one on
        each visit, so a deploy reaches the phone the next time it's opened."""
        return Response(
            sw_body,
            media_type="text/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    def version(request: Request) -> Response:
        """The commit this server runs (deploy-on-merge's health check)."""
        return JSONResponse({"commit": commit})

    def new_count(request: Request) -> Response:
        try:
            since = datetime.fromisoformat(request.query_params.get("since") or "")
        except ValueError:
            return PlainTextResponse("Invalid 'since' timestamp.", status_code=400)
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        return JSONResponse({"count": feed.count_published_after(since)})

    async def seen(request: Request) -> Response:
        """Record cards that were on screen (posted by the page, often as a beacon)."""
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        body = await request.body()
        if len(body) > MAX_SEEN_BODY:
            return PlainTextResponse("Too large.", status_code=413)
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            return PlainTextResponse("Invalid JSON.", status_code=400)
        keys = payload.get("keys") if isinstance(payload, dict) else None
        session_id = payload.get("session") if isinstance(payload, dict) else None
        if (
            not isinstance(keys, list)
            or len(keys) > MAX_SEEN_BATCH
            or not all(isinstance(k, str) for k in keys)
            or not isinstance(session_id, str)
            or not 0 < len(session_id) <= 64
        ):
            return PlainTextResponse(
                "Expected {keys: [...], session}.", status_code=400
            )
        counted = await run_in_threadpool(
            feed.record_views, keys, session_id=session_id
        )
        return JSONResponse({"counted": counted})

    def act(request: Request) -> Response:
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        key = request.path_params["key"]
        if request.path_params["action"] in _RATE_ACTIONS:
            return rate(request, key, request.path_params["action"])
        action = _ACTIONS.get(request.path_params["action"])
        if action is None:
            return PlainTextResponse("Unknown action.", status_code=404)
        method, value = action
        if not getattr(feed, method)(key, value):
            return PlainTextResponse("No such insight.", status_code=404)
        next_url = _safe_next(request.query_params.get("next"))
        if request.headers.get("x-requested-with") != "fetch":
            return RedirectResponse(next_url, status_code=303)
        entry = feed.entry(key)
        # Answer with the fragment the page swaps in: the reader, or the card
        # (a hidden card collapses to an undo note).
        reading = request.query_params.get("as") == "reader"
        if reading:
            fragment = "_reader.html"
        elif request.path_params["action"] == "hide":
            fragment = "_hidden.html"
        else:
            fragment = "_card.html"
        return templates.TemplateResponse(
            request,
            fragment,
            {
                "entry": entry,
                "next_url": next_url,
                "close_url": next_url,
                "show_revisit": request.query_params.get("v") in (FOR_YOU, INTERVIEW),
                # Which deck the card belongs to, for its own action links.
                "filters": {"view": request.query_params.get("v") or ""},
                "related": feed.related(key) if reading else [],
            },
        )

    def rate(request: Request, key: str, action: str) -> Response:
        """👍, 👎 (also hides the item) or Undo (issue #126).

        Answers a fetch with what the page swaps in: the card (``as=card``; a
        👎 folds it into an undo note), the reader's rate box (``as=rate``),
        or the whole reader (``as=reader``).
        """
        if feed.entry(key) is None:
            return PlainTextResponse("No such insight.", status_code=404)
        if action == "unrate":
            gone = ratings.clear(key)
            if gone is not None and gone.down:
                feed.set_hidden(key, False)
        else:
            ratings.rate(key, action)
            # 👎 removes it; 👍 brings back an item hidden earlier.
            feed.set_hidden(key, action == DOWN)
        next_url = _safe_next(request.query_params.get("next"))
        if request.headers.get("x-requested-with") != "fetch":
            return RedirectResponse(next_url, status_code=303)
        entry = feed.entry(key)
        shown_as = request.query_params.get("as")
        if shown_as == "rate":
            fragment = "_rate.html"
        elif shown_as == "reader":
            fragment = "_reader.html"
        elif action == DOWN:
            fragment = "_rated.html"
        else:
            fragment = "_card.html"
        return templates.TemplateResponse(
            request,
            fragment,
            {
                "entry": entry,
                "next_url": next_url,
                "close_url": next_url,
                "show_revisit": request.query_params.get("v") in (FOR_YOU, INTERVIEW),
                "filters": {"view": request.query_params.get("v") or ""},
                "related": feed.related(key) if shown_as == "reader" else [],
            },
        )

    async def rate_reasons(request: Request) -> Response:
        """Why a 👎 (optional; the sheet after it). Body: ``reasons=a,b``."""
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        key = request.path_params["key"]
        codes = (await _form(request)).get("reasons", "").split(",")
        saved = await run_in_threadpool(ratings.set_reasons, key, codes)
        if not saved:
            return PlainTextResponse("Rate it 👎 first.", status_code=409)
        return JSONResponse({"reasons": list(ratings.get(key).reasons)})

    async def grade(request: Request) -> Response:
        """Got it / Shaky / Missed on a prep card (#137), or a drill's picked
        option, which grades itself: right is got it, wrong is missed.

        Body: ``grade=got|shaky|missed`` or ``choice=A..D``. A fetch gets back
        what the page swaps in: the grade box, or with ``as=steps`` the
        drill's steps. A plain form post returns to the reader with every
        step open, the grade shown and the drill's pick marked.
        """
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        entry = feed.entry(request.path_params["key"])
        if entry is None or not entry.gradable:
            return PlainTextResponse("No such prep card.", status_code=404)
        form = await _form(request)
        choice = form.get("choice", "").strip().upper()
        given = form.get("grade", "")
        if choice:
            drill = steps_of(entry.type, entry.text).drill
            if drill is None or drill.option(choice) is None:
                return PlainTextResponse("No such option.", status_code=400)
            given = GOT if drill.right(choice) else MISSED
        if given not in GRADES:
            return PlainTextResponse("Unknown grade.", status_code=400)
        await run_in_threadpool(grades.grade, entry.key, given)
        back = _safe_next(request.query_params.get("from"))
        if request.headers.get("x-requested-with") != "fetch":
            shown = {"choice": choice} if choice else {"steps": "all"}
            target = _reader_url(entry.key, back, **shown, graded=given)
            return RedirectResponse(target + "#grade", status_code=303)
        as_steps = request.query_params.get("as") == "steps"
        return templates.TemplateResponse(
            request,
            "_steps.html" if as_steps else "_grade.html",
            {"entry": entry, "close_url": back, "graded": given, "choice": choice},
        )

    async def run(request: Request) -> Response:
        """Run the reader's code against a DSA card's tests (#164).

        Body: ``code``. It runs here, in the isolated child Python that checks
        the writers' solutions, and is kept as the card's latest attempt. A
        fetch gets the editor back with the results; a plain form post gets
        the reader page with them.
        """
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        entry = feed.entry(request.path_params["key"])
        tests = practice.tests(entry.key) if entry is not None else None
        if tests is None:
            return PlainTextResponse("No tests for this card.", status_code=404)
        code = (await _form(request, MAX_CODE_BODY)).get("code", "")
        code = code.replace("\r\n", "\n")
        result, error = None, ""
        try:
            async with runs:
                result = await run_code(tests, code)
        except CodeError as exc:
            error = str(exc)
        if result is not None:
            await run_in_threadpool(practice.save_attempt, entry.key, code, result)
        context = {
            "entry": entry,
            "close_url": _safe_next(request.query_params.get("from")),
            "code": code,
            "run": result,
            "run_error": error,
            "code_open": True,
        }
        status = 400 if error else 200
        if request.headers.get("x-requested-with") == "fetch":
            return templates.TemplateResponse(
                request, "_code.html", context, status_code=status
            )
        return templates.TemplateResponse(
            request,
            "reader_page.html",
            {**_reader_context(request, entry), **context},
            status_code=status,
        )

    # --- job search: companies and people (#167) ------------------------- #
    def today():
        return datetime.now(zone).date()

    templates.env.globals.update(
        stage_names=STAGES,
        round_kinds=ROUND_KINDS,
        outcome_names=OUTCOMES,
        company_of=jobs.company,
        channel_names=CHANNELS,
        close_reasons=CLOSE_REASONS,
        reach_link=_reach_link,
        call_link=_call_link,
        show_phone=show_phone,
        current_resume=resumes.current,
        unread_threads=mail.unread,
        person_of=jobs.person,
    )

    def _jobs_page(request, name: str, context: dict, status: int = 200):
        return templates.TemplateResponse(
            request,
            name,
            {"today": today().isoformat(), **context},
            status_code=status,
        )

    def _companies_page(request, *, error="", form=None, status=200):
        """The pipeline as a board (one column per stage; a phone shows one
        stage at a time, picked with ``stage``), or as the list (#193)."""
        companies = jobs.companies()
        params = request.query_params
        view = "list" if params.get("view") == "list" else "board"
        board = build_board(jobs, today(), zone=zone, stale_days=stale_application_days)
        counts = {stage: len(cards) for stage, _, cards in board.columns}
        tab = params.get("stage", "")
        if tab not in ACTIVE:
            tab = next((s for s in (APPLIED, *ACTIVE) if counts.get(s)), APPLIED)
        here = "/companies?" + urlencode(
            {"view": "list"} if view == "list" else {"stage": tab}
        )
        return _jobs_page(
            request,
            "companies.html",
            {
                "companies": companies,
                "groups": [
                    (stage, name, [c for c in companies if c.stage == stage])
                    for stage, name in STAGES.items()
                ],
                "view": view,
                "board": board,
                "tab": tab,
                "here": here,
                "error": error,
                "form": form or {},
            },
            status,
        )

    def _company_page(request, company, *, error="", form=None, status=200):
        return _jobs_page(
            request,
            "company.html",
            {
                "c": company,
                "rounds": jobs.rounds(company.id),
                "research": research.get(company.id),
                "research_sections": RESEARCH_SECTIONS,
                "people": jobs.people(company.id),
                "events": jobs.events(company.id),
                "error": error,
                "form": form,
            },
            status,
        )

    def _follow_up(company) -> None:
        """Ask the assistant to draft a follow-up on a silent application
        (the "Draft a nudge" path, #179), and log that you did."""
        application = application_card(
            company,
            jobs.events(company.id),
            today(),
            zone=zone,
            stale_days=stale_application_days,
            people=tuple(jobs.people(company.id)),
        )
        assistant.say(follow_up_request(application), now=datetime.now(timezone.utc))
        jobs.add_event(company.id, NOTE, detail="Asked the assistant for a follow-up")

    async def companies(request: Request) -> Response:
        """The pipeline (GET) or a new company (POST)."""
        if request.method == "GET":
            return _companies_page(request)
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form(request, MAX_JOB_FORM)
        try:
            company = await run_in_threadpool(jobs.save_company, form)
        except JobError as exc:
            return _companies_page(request, error=str(exc), form=form, status=400)
        return RedirectResponse(f"/companies/{company.id}", status_code=303)

    async def company(request: Request) -> Response:
        """One company: GET shows it; POST ``do=save|stage|delete``, a
        round's ``do=round-add|round-save|round-delete``, or
        ``do=follow-up`` (a draft from the assistant). A stage move goes
        back to ``next`` when given (the board)."""
        company_id = request.path_params["id"]
        found = jobs.company(company_id)
        if found is None:
            return PlainTextResponse("No such company.", status_code=404)
        if request.method == "GET":
            return _company_page(request, found)
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form(request, MAX_JOB_FORM)
        do = form.get("do", "save")
        anchor = ""
        try:
            if do == "save":
                await run_in_threadpool(jobs.save_company, form, company_id)
            elif do == "research":
                await run_in_threadpool(
                    research.request, company_id, now=datetime.now(timezone.utc)
                )
                ask_wake.set()
                anchor = "#research"
            elif do == "stage":
                await run_in_threadpool(jobs.set_stage, company_id, form.get("stage"))
                if form.get("next"):
                    back = _safe_next(form.get("next"))
                    return RedirectResponse(f"{back}#co-{company_id}", status_code=303)
            elif do == "follow-up":
                try:
                    await run_in_threadpool(_follow_up, found)
                except AssistantError as exc:
                    return PlainTextResponse(str(exc), status_code=exc.status)
                ask_wake.set()  # the Mac's own server answers right away
                return RedirectResponse("/assistant#latest", status_code=303)
            elif do == "delete":
                await run_in_threadpool(jobs.delete_company, company_id)
                return RedirectResponse("/companies", status_code=303)
            elif do in ("round-add", "round-save"):
                saved = await run_in_threadpool(
                    jobs.save_round,
                    company_id,
                    form,
                    form.get("round", "") if do == "round-save" else "",
                )
                anchor = f"#round-{saved.id}"
            elif do == "round-delete":
                await run_in_threadpool(
                    jobs.delete_round, company_id, form.get("round", "")
                )
                anchor = "#rounds"
            else:
                return PlainTextResponse("Unknown action.", status_code=400)
        except JobError as exc:
            return _company_page(request, found, error=str(exc), form=form, status=400)
        except KeyError:
            return PlainTextResponse("Not found.", status_code=404)
        return RedirectResponse(f"/companies/{company_id}{anchor}", status_code=303)

    def _people_page(request, *, error="", form=None, status=200):
        query = " ".join(request.query_params.get("q", "").split())[:100]
        inactive = request.query_params.get("show") == "inactive"
        everyone = jobs.people()
        if query:
            everyone = [p for p in everyone if _person_matches(p, query)]
        shown = [p for p in everyone if p.active != inactive]
        return _jobs_page(
            request,
            "people.html",
            {
                "people": shown,
                "query": query,
                "inactive": inactive,
                "active_count": sum(p.active for p in everyone),
                "inactive_count": sum(not p.active for p in everyone),
                "handles_of": mail.all_handles(),
                "companies": jobs.companies(),
                "error": error,
                "form": form or {},
            },
            status,
        )

    def _person_matches(person, query: str) -> bool:
        """Every word of ``query`` is in their name, role, company, contact
        or notes (any case)."""
        company = jobs.company(person.company_id) if person.company_id else None
        haystack = " ".join(
            (
                person.name,
                person.title,
                company.name if company else "",
                person.contact,
                person.notes,
            )
        ).lower()
        return all(word in haystack for word in query.lower().split())

    async def people(request: Request) -> Response:
        """Everyone to keep in touch with (GET), or a new person (POST)."""
        if request.method == "GET":
            return _people_page(request)
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form(request, MAX_JOB_FORM)
        try:
            person = await run_in_threadpool(jobs.save_person, form)
        except JobError as exc:
            return _people_page(request, error=str(exc), form=form, status=400)
        back = _safe_next(form.get("next"))
        return RedirectResponse(
            back if back != "/" else f"/people/{person.id}", status_code=303
        )

    async def person(request: Request) -> Response:
        """One person: GET shows them; POST ``do=save|done|snooze|delete``."""
        person_id = request.path_params["id"]
        found = jobs.person(person_id)
        if found is None:
            return PlainTextResponse("No such person.", status_code=404)
        if request.method == "GET":
            await run_in_threadpool(mail.mark_read, person_id)
            return _person_page(request, found)
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form(request, MAX_JOB_FORM)
        do = form.get("do", "save")
        back = _safe_next(form.get("next"))
        try:
            if do == "draft-outreach":
                text = _outreach_request(found, form)
                await run_in_threadpool(
                    assistant.say, text, now=datetime.now(timezone.utc)
                )
                ask_wake.set()
                return RedirectResponse("/assistant#latest", status_code=303)
            if do in ("handles", "send", "draft-send", "discard"):
                anchor = await run_in_threadpool(_message_action, person_id, do, form)
                if do in ("send", "draft-send"):
                    ask_wake.set()  # the Mac's own server sends right away
                return RedirectResponse(f"/people/{person_id}{anchor}", status_code=303)
            if do == "save":
                await run_in_threadpool(jobs.save_person, form, person_id)
            elif do == "close":
                await run_in_threadpool(
                    jobs.close_person, person_id, today(), form.get("reason", "")
                )
            elif do == "reopen":
                await run_in_threadpool(jobs.reopen_person, person_id)
            elif do == "done":
                await run_in_threadpool(jobs.follow_up_done, person_id, today())
            elif do == "snooze":
                try:
                    days = int(form.get("days") or 0)
                except ValueError:
                    days = 0
                await run_in_threadpool(jobs.snooze, person_id, today(), days)
            elif do == "delete":
                await run_in_threadpool(jobs.delete_person, person_id)
                await run_in_threadpool(mail.forget_person, person_id)
                return RedirectResponse("/people", status_code=303)
            else:
                return PlainTextResponse("Unknown action.", status_code=400)
        except MessageError as exc:
            return _person_page(
                request, found, msg_error=str(exc), msg_form=form, status=exc.status
            )
        except JobError as exc:
            return _person_page(request, found, error=str(exc), form=form, status=400)
        return RedirectResponse(
            back if back != "/" else f"/people/{person_id}", status_code=303
        )

    def _person_page(
        request, found, *, error="", form=None, msg_error="", msg_form=None, status=200
    ):
        return _jobs_page(
            request,
            "person.html",
            {
                "p": found,
                "companies": jobs.companies(),
                "error": error,
                "form": form,
                "handles": mail.handles(found.id),
                "conversation": mail.messages(found.id),
                "outbox": mail.outbox(found.id),
                "outbox_files": {
                    o.id: mail.attachment(o.id) for o in mail.outbox(found.id)
                },
                "msg_error": msg_error,
                "msg_form": msg_form or {},
            },
            status,
        )

    def _message_action(person_id: str, do: str, form: dict) -> str:
        """Handles, a reply to send, or a draft (#174); returns the anchor."""
        now = datetime.now(timezone.utc)
        if do == "handles":
            mail.set_handles(person_id, {c: form.get(c, "") for c in CHANNELS})
            return "#messages"
        if do == "send":
            current = resumes.current() if form.get("attach") == "1" else None
            mail.queue(
                person_id,
                form.get("channel", ""),
                form.get("text", ""),
                subject=form.get("subject", ""),
                now=now,
                resume_id=current.id if current else "",
            )
            return "#messages-end"
        outbox_id = form.get("outbox", "")
        found = mail.outgoing(outbox_id)
        if found is None or found.person_id != person_id:
            raise MessageError("No such message.", status=404)
        if do == "draft-send":
            mail.edit_draft(outbox_id, send=True, text=form.get("text"))
        else:
            mail.discard(outbox_id)
        return "#messages-end"

    OUTREACH_PURPOSES = {
        "referral": "asking them for a referral",
        "cold": "reaching out about a role at their company",
        "follow-up": "following up on my last message",
        "thanks": "thanking them",
        "catch-up": "reconnecting before asking for anything",
    }

    def _outreach_request(person, form: dict) -> str:
        """What "Draft outreach" asks the assistant (#187)."""
        purpose = OUTREACH_PURPOSES.get(form.get("purpose", ""), "reaching out")
        channel = CHANNELS.get(form.get("channel", ""), "the best channel")
        company = jobs.company(person.company_id) if person.company_id else None
        text = (
            f"Draft a message to {person.name}"
            + (f" ({company.name})" if company else "")
            + f" on {channel}, {purpose}. Use my resume"
            + (" and the research on " + company.name if company else "")
            + "."
        )
        if form.get("attach") == "1":
            text += " Attach my resume."
        extra = " ".join(str(form.get("notes", "")).split())[:600]
        if extra:
            text += f" Also: {extra}"
        return text

    # --- jobs inbox (#192) ----------------------------------------------- #
    def _jobs_inbox(
        request,
        *,
        error="",
        form=None,
        status=200,
        board_error="",
        board_form=None,
    ):
        tab = request.query_params.get("tab", "")
        tab = "resume" if tab == "approved" else tab  # the old tab's links
        tab = tab if tab in _JOB_TABS else "matches"
        counts = postings.counts()
        listed = postings.by_state(*_JOB_TABS[tab][1], best_first=tab == "matches")
        # Jobs applied to on their site (Instahyre #238, Naukri #240) aren't
        # listed until they're applied, skipped or handed back: the Mac
        # applies.
        on_site = [p for p in postings.by_state(*_SITE_WAITING) if p.applies_on_site]
        for p in on_site:
            counts[p.state] = counts.get(p.state, 0) - 1
        hidden = {p.id for p in on_site}
        listed = [p for p in listed if p.id not in hidden]
        return _jobs_page(
            request,
            "jobs.html",
            {
                "tab": tab,
                "tabs": {
                    name: (label, sum(counts.get(s, 0) for s in states))
                    for name, (label, states) in _JOB_TABS.items()
                },
                "postings": listed,
                # Applications the Mac prepares and sends (#197).
                "packets": applications.latest_for(p.id for p in listed),
                # Apply in my Chrome (#243): the latest run per job.
                "chrome": chrome_runs.latest_for(p.id for p in listed),
                # The resume Claude picked per job (#215), by id.
                "resumes_by_id": {r.id: r for r in resumes.all()},
                # Resume tailoring plans (#216) and tailored drafts (#220).
                "tailored": tailoring.for_postings(p.id for p in listed),
                "drafts": drafts.for_postings(p.id for p in listed),
                "preps": resume_preps.for_postings(p.id for p in listed),
                # Nothing is tailored until the bank has their work (#268).
                "bank_empty": not resumes.bank().strip(),
                "appliable": {p.id for p in listed if application_target(p)},
                "profile": job_profile.get(),
                "linkedin_hint": _linkedin_hint(),
                # Naukri / Instahyre checks that stopped (#236): what to do.
                "portal_stops": _portal_stops(),
                # Jobs the Mac will apply to on their site (#238, #240).
                "site_applying": sum(p.state != JOB_NEW for p in on_site),
                "site_names": " and ".join(
                    sorted({p.source_label for p in on_site if p.state != JOB_NEW})
                ),
                "error": error,
                "form": form or {},
                # Watched careers boards (#194).
                "boards": job_boards.boards(),
                "board_error": board_error,
                "board_form": board_form or {},
                "boards_open": bool(board_error)
                or request.query_params.get("boards") == "1",
            },
            status,
        )

    def _portal_stops() -> list[str]:
        """Why a job site's checks stopped (signed out, refused), per site."""
        return [
            state.last_error
            for state in postings.source_states()
            if state.name in PORTALS and stopped(state.name, state.last_error)
        ]

    def _linkedin_hint() -> str:
        """The LinkedIn job alerts setup hint (#195): "connect" while Gmail
        isn't connected, "alerts" until a LinkedIn job email brings a job,
        then "" (no hint)."""
        if postings.counts_by_source().get("linkedin"):
            return ""
        gmail = mail.sync_state("gmail")
        return "alerts" if gmail is not None and gmail.account else "connect"

    async def jobs_inbox(request: Request) -> Response:
        """The jobs inbox (GET, ``?tab=``), or a job added by hand (POST)."""
        if request.method == "GET":
            return _jobs_inbox(request)
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form(request, MAX_POSTING_FORM)
        try:
            manual_posting(form)  # the link is usable before it's fetched
            # Only the link is needed (#242): what the page says fills the
            # rest, and what the reader typed wins.
            typed = {k: str(v).strip() for k, v in form.items() if str(v).strip()}
            if job_fetcher is not None and not all(
                typed.get(k) for k in ("title", "company", "description")
            ):
                fetched = await job_fetcher(manual_posting(form).url)
                if fetched is not None:
                    form = {**form, **fetched.as_form(), **typed}
            if not (form.get("title") and form.get("company")):
                raise PostingError(
                    "Couldn't read this job from its link. Type its title and "
                    "company (and paste the job description, so Claude can "
                    "tailor your resume to it)."
                )
            new = manual_posting(form)
            added = await run_in_threadpool(postings.add, new)
            found = added or await run_in_threadpool(postings.duplicate_of, new)
            if added is not None:
                # Pasted means wanted: approved straight away, so the Mac's
                # resume prep picks and tailors its resume.
                found = await run_in_threadpool(postings.approve, added.id)
        except PostingError as exc:
            return _jobs_inbox(request, error=str(exc), form=form, status=400)
        if added is not None:
            resume_wake.set()  # the Mac starts on its resume on its next pass
        if found is None:  # added and deleted meanwhile; nothing to show
            return RedirectResponse("/jobs", status_code=303)
        return RedirectResponse(
            f"/jobs?tab={_job_tab(found.state)}#job-{found.id}", status_code=303
        )

    async def job_action(request: Request) -> Response:
        """A job's ``do=approve|skip|unskip|applied``; ``do=ready`` sends its
        picked resume as is (Ready to apply), ``do=reopen`` goes back to
        change it (#232)."""
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        posting_id = request.path_params["id"]
        form = await _form(request)
        do = form.get("do", "")
        try:
            if do == "approve":
                done = await run_in_threadpool(postings.approve, posting_id)
            elif do == "skip":
                done = await run_in_threadpool(
                    postings.skip, posting_id, form.get("reason", "")
                )
            elif do == "unskip":
                done = await run_in_threadpool(postings.unskip, posting_id)
            elif do == "ready":
                done = await run_in_threadpool(
                    lambda: postings.mark_ready(
                        posting_id, why=_sent_as_is(postings.get(posting_id))
                    )
                )
            elif do == "reopen":
                done = await run_in_threadpool(postings.reopen_resume, posting_id)
                await run_in_threadpool(
                    applications.cancel_open, posting_id, "You're changing the resume"
                )
                await run_in_threadpool(
                    chrome_runs.cancel_open, posting_id, "You're changing the resume"
                )
            elif do == "applied":
                done = await run_in_threadpool(
                    lambda: postings.mark_applied(posting_id, jobs, today=today())
                )
                await run_in_threadpool(
                    applications.cancel_open, posting_id, "You applied yourself"
                )
                await run_in_threadpool(
                    chrome_runs.cancel_open, posting_id, "You marked it applied"
                )
                return RedirectResponse(
                    f"/jobs?tab=applied#job-{done.id}", status_code=303
                )
            elif do == "retry":  # prepare the application again (#197)
                await run_in_threadpool(
                    retry_application, applications, postings, posting_id
                )
                apply_wake.set()
                return RedirectResponse(f"/jobs/{posting_id}/apply", status_code=303)
            elif do in _CHROME_DO:  # Apply in my Chrome (#243)
                done = await run_in_threadpool(
                    _chrome_move, posting_id, do, str(form.get("note") or "")
                )
                quick_wake.set()  # started at once
                return RedirectResponse(
                    f"/jobs?tab={_job_tab(done.state)}#job-{done.id}", status_code=303
                )
            else:
                return PlainTextResponse("Unknown action.", status_code=400)
        except KeyError:
            return PlainTextResponse("No such job.", status_code=404)
        except (PostingError, JobError, ApplicationError, ChromeApplyError) as exc:
            return _jobs_inbox(request, error=str(exc), status=400)
        if do == "skip":
            await run_in_threadpool(
                applications.cancel_open, posting_id, "You skipped the job"
            )
            await run_in_threadpool(
                chrome_runs.cancel_open, posting_id, "You skipped the job"
            )
        back = _safe_next(form.get("next"))
        if back == "/":
            back = f"/jobs?tab={_job_tab(done.state)}#job-{done.id}"
        return RedirectResponse(back, status_code=303)

    _CHROME_DO = ("chrome", "chrome_continue", "chrome_submit", "chrome_stop")

    def _chrome_move(posting_id: str, do: str, note: str):
        """Start, continue, submit or stop applying in Chrome; the job."""
        posting = postings.get(posting_id)
        if posting is None:
            raise KeyError(posting_id)
        if do == "chrome":
            if posting.state not in ("ready", "failed") or posting.applies_on_site:
                raise ChromeApplyError(
                    "Only a job that's ready to apply can be applied to in Chrome."
                )
            chrome_runs.request(posting_id)
        elif do == "chrome_continue":
            chrome_runs.proceed(posting_id, note)
        elif do == "chrome_submit":
            chrome_runs.submit(posting_id, note)
        else:
            chrome_runs.stop(posting_id)
        return posting

    def _sent_as_is(posting) -> str:
        """The reason kept for a resume sent as is: the pick's own, if any."""
        return (posting.resume_why if posting else "") or "Sent as is"

    async def jobs_boards(request: Request) -> Response:
        """Watch a careers board: a pasted link and an optional company."""
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form(request)
        try:
            board = await run_in_threadpool(
                job_boards.add, form.get("url", ""), form.get("company", "")
            )
        except BoardError as exc:
            return _jobs_inbox(
                request, board_error=str(exc), board_form=form, status=400
            )
        find_wake.set()  # the Mac reads the new board on its next pass
        return RedirectResponse(f"/jobs?boards=1#board-{board.id}", status_code=303)

    async def jobs_board(request: Request) -> Response:
        """A watched board's ``do=remove``."""
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form(request)
        if form.get("do") != "remove":
            return PlainTextResponse("Unknown action.", status_code=400)
        try:
            await run_in_threadpool(job_boards.remove, request.path_params["id"])
        except KeyError:
            return PlainTextResponse("No such board.", status_code=404)
        return RedirectResponse("/jobs?boards=1#boards", status_code=303)

    # --- resume tailoring (#216) ------------------------------------------ #
    def _tailor_page(request, posting, *, error="", status=200):
        found = tailoring.get(posting.id)
        plan = found.plan if found else None
        bank = resumes.bank()
        # What "Send it as is" sends, previewed under its dropdown (#230).
        picked = resumes.for_job(posting.resume_id)
        draft = drafts.get(posting.id)
        return _jobs_page(
            request,
            "job_tailor.html",
            {
                "p": posting,
                "export_label": (draft.export_label if draft else "")
                or default_label(posting.title, posting.company),
                "t": found,
                "picked": picked,
                "selected": picked,
                "resumes": resumes.all(),
                # #268: a plan is written from the bank alone.
                "bank_empty": not bank.strip(),
                "old_plan": plan is not None and not plan.from_bank,
                "bank_changed": plan is not None
                and plan.from_bank
                and plan.bank != bank_fingerprint(bank),
                "draft": draft,
                "saved_resume": (
                    resumes.get(draft.saved_resume_id)
                    if draft and draft.saved_resume_id
                    else None
                ),
                "error": error,
            },
            status,
        )

    async def job_tailor(request: Request) -> Response:
        """A job's resume tailoring plan and its resume draft (GET). POST:
        ask for a plan (from the experience bank, #268), send a ``resume`` as
        is (``do=as_is``), or act on the draft (#220): ``do=build`` with the
        approved lines, ``do=revise`` with ``notes``,
        ``do=save`` with ``name``, ``do=export`` with ``folder`` (a copy in
        the resumes folder on the Mac, #228), ``do=discard``."""
        posting = postings.get(request.path_params["id"])
        if posting is None:
            return PlainTextResponse("No such job.", status_code=404)
        if request.method == "GET":
            return _tailor_page(request, posting)
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form(request, MAX_POSTING_FORM)
        do = form.get("do", "")
        here = f"/jobs/{posting.id}/tailor"
        try:
            if do == "build":
                found = tailoring.get(posting.id)
                if found is None or found.plan is None:
                    raise DraftError("There's no plan to build from yet.")
                if not found.plan.from_bank:
                    raise DraftError(
                        "This plan was made against one of your resumes. Make a "
                        "new plan: it's built from your experience bank."
                    )
                approved = approved_from_form(found.plan, form)
                await run_in_threadpool(
                    lambda: drafts.build(posting.id, "", approved, now=now_utc())
                )
                here += "#draft"
            elif do == "revise":
                await run_in_threadpool(
                    lambda: drafts.revise(
                        posting.id, form.get("notes", ""), now=now_utc()
                    )
                )
                here += "#draft"
            elif do == "save":
                await run_in_threadpool(
                    lambda: drafts.save(posting.id, form.get("name", ""), now=now_utc())
                )
                here += "#draft"
            elif do == "export":
                await run_in_threadpool(
                    lambda: drafts.export(
                        posting.id, form.get("folder", ""), now=now_utc()
                    )
                )
                here += "#draft"
            elif do == "discard":
                await run_in_threadpool(drafts.discard, posting.id)
            elif do == "as_is":  # this resume is final (#232)
                chosen = str(form.get("resume") or "") or posting.resume_id
                if resumes.get(chosen) is None:
                    return PlainTextResponse("No such resume.", status_code=404)
                why = (
                    _sent_as_is(posting)
                    if chosen == posting.resume_id
                    else "Your choice, sent as is"
                )
                try:
                    await run_in_threadpool(
                        lambda: postings.mark_ready(posting.id, chosen, why)
                    )
                except PostingError as exc:
                    return _tailor_page(request, posting, error=str(exc), status=400)
                return RedirectResponse(
                    f"/jobs?tab=ready#job-{posting.id}", status_code=303
                )
            elif do in ("", "tailor"):  # waits while the bank is empty (#268)
                await run_in_threadpool(
                    lambda: tailoring.request(posting.id, now=now_utc())
                )
            else:
                return PlainTextResponse("Unknown action.", status_code=400)
        except KeyError:
            return PlainTextResponse("No draft yet.", status_code=404)
        except DraftError as exc:
            return _tailor_page(request, posting, error=str(exc), status=400)
        if do == "export":
            quick_wake.set()  # copied to the folder at once, even mid-build
        elif do != "discard":
            resume_wake.set()  # the Mac picks it up on its next pass
        return RedirectResponse(here, status_code=303)

    def job_resume_file(request: Request) -> Response:
        """The LaTeX draft's PNG preview, compiled PDF or source (#224)."""
        posting_id, kind = request.path_params["id"], request.path_params["kind"]
        draft = drafts.get(posting_id)
        if draft is None or not draft.tex:
            return PlainTextResponse("No LaTeX draft yet.", status_code=404)
        if kind == "tex":
            name = (draft.tex_file or "resume.tex").removesuffix(".tex")
            return Response(
                draft.tex,
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="{name}_tailored.tex"',
                    "Cache-Control": "no-store",
                },
            )
        data = drafts.blob(posting_id, "preview" if kind == "png" else "pdf")
        if not data:
            return PlainTextResponse("Not there yet.", status_code=404)
        return Response(
            data,
            media_type="image/png" if kind == "png" else "application/pdf",
            headers={
                "Content-Disposition": "inline",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    def job_resume_doc(request: Request) -> Response:
        """The draft resume as its own page (the preview's iframe)."""
        draft = drafts.get(request.path_params["id"])
        if draft is None or draft.doc is None:
            return PlainTextResponse("No resume draft yet.", status_code=404)
        return Response(
            render_resume_doc(draft.doc),
            media_type="text/html",
            headers={
                # Model-written text: inline styles only, nothing else runs.
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    # --- applications the Mac prepares and sends (#197) -------------------- #
    def _apply_page(request, posting, *, error="", typed=None, status=200):
        attempts = applications.history(posting.id)
        return _jobs_page(
            request,
            "job_apply.html",
            {
                "p": posting,
                "app": attempts[0] if attempts else None,
                "earlier": attempts[1:6],
                "target": application_target(posting),
                "typed": typed or {},
                "error": error,
                "saved": request.query_params.get("saved", ""),
            },
            status,
        )

    async def job_apply(request: Request) -> Response:
        """A job's application packet (GET), or the reader's edits, Send, or
        Prepare again (POST ``do=save|send|retry``)."""
        posting = postings.get(request.path_params["id"])
        if posting is None:
            return PlainTextResponse("No such job.", status_code=404)
        if request.method == "GET":
            return _apply_page(request, posting)
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form_lists(request, MAX_POSTING_FORM)
        do = (form.get("do") or [""])[0]
        back = f"/jobs/{posting.id}/apply"
        if do == "retry":
            try:
                await run_in_threadpool(
                    retry_application, applications, postings, posting.id
                )
            except ApplicationError as exc:
                return _apply_page(request, posting, error=str(exc), status=400)
            apply_wake.set()
            return RedirectResponse(back, status_code=303)
        if do not in ("save", "send"):
            return PlainTextResponse("Unknown action.", status_code=400)
        app = applications.latest(posting.id)
        if app is None or app.state != APPLY_REVIEW:
            return _apply_page(
                request,
                posting,
                error="This application isn't waiting for review any more.",
                status=409,
            )
        values: dict[str, str] = {}
        bank: set[str] = set()
        for name, keys in form.items():
            n = name[1:]
            if not (name.startswith("k") and n.isdigit()):
                continue
            key = keys[0]
            values[key] = "\n".join(v for v in form.get(f"v{n}", []) if v.strip())
            if form.get(f"b{n}"):
                bank.add(key)
        try:
            done = await run_in_threadpool(
                lambda: applications.edit(app.id, values, send=do == "send")
            )
        except ApplicationError as exc:
            return _apply_page(
                request, posting, error=str(exc), typed=values, status=400
            )
        saved = [(f.label, f.value) for f in done.fields if f.key in bank and f.value]
        if saved:
            try:
                await run_in_threadpool(job_profile.add_answers, saved)
            except ProfileError as exc:
                return _apply_page(request, posting, error=str(exc), status=400)
        if do == "send":
            apply_wake.set()  # the Mac's own server sends it right away
            return RedirectResponse(back + "?saved=sent", status_code=303)
        return RedirectResponse(back + "?saved=1", status_code=303)

    def job_apply_shot(request: Request) -> Response:
        """An attempt's screenshot (JPEG, from the shared database)."""
        app = applications.get(request.path_params["attempt"])
        if app is None or app.posting_id != request.path_params["id"]:
            return PlainTextResponse("No such screenshot.", status_code=404)
        data = applications.screenshot(app.id)
        if data is None:
            return PlainTextResponse("No such screenshot.", status_code=404)
        return Response(
            data,
            media_type="image/jpeg",
            headers={
                "Content-Security-Policy": "default-src 'none'",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=86400",
            },
        )

    def _profile_page(request, f: dict, *, error="", status=200):
        return _jobs_page(
            request,
            "job_profile.html",
            {
                "f": f,
                "answers": [*answer_pairs(f), ("", ""), ("", "")],
                "saved": request.query_params.get("saved") == "1" and not error,
                "error": error,
            },
            status,
        )

    async def job_profile_page(request: Request) -> Response:
        """The job profile (GET), or saving it (POST)."""
        if request.method == "GET":
            return _profile_page(request, job_profile.get().as_form())
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form(request, MAX_POSTING_FORM)
        try:
            await run_in_threadpool(job_profile.save, form)
        except ProfileError as exc:
            return _profile_page(request, form, error=str(exc), status=400)
        return RedirectResponse("/jobs/profile?saved=1", status_code=303)

    def messages_page(request: Request) -> Response:
        """Every conversation with someone in the job search (#174)."""
        # Unread replies sit on top so the sidebar badge points at
        # something you can see; the rest follow, latest first.
        unread = mail.unread()
        seen = {t.id for t in unread}
        threads = [t for t in mail.threads() if t.id not in seen]
        return _jobs_page(
            request,
            "messages.html",
            {
                "unread": unread,
                "threads": threads,
                "states": {c: mail.sync_state(c) for c in CHANNELS},
            },
        )

    # --- import people from a chat (#180) ------------------------------- #
    CHAT_LIST_FRESH = 15 * 60

    async def import_page(request: Request) -> Response:
        """GET: recent chats (asked of the Mac); POST ``do=list`` to load
        them again, or a chat to read for people."""
        if request.method == "POST":
            if not _same_origin(request):
                return PlainTextResponse("Cross-site request refused.", status_code=403)
            form = await _form(request)
            now = datetime.now(timezone.utc)
            if form.get("do") == "list":
                chat_jobs.ask(LIST_CHATS, {"days": 60}, now=now)
                ask_wake.set()
                return RedirectResponse("/messages/import", status_code=303)
            if form.get("channel") not in CHANNELS or not form.get("chat_id"):
                return PlainTextResponse("Pick a chat.", status_code=400)
            job = chat_jobs.ask(
                IMPORT_CHAT,
                {
                    "channel": form["channel"],
                    "chat_id": form["chat_id"][:200],
                    "name": form.get("name", "")[:200],
                },
                now=now,
            )
            ask_wake.set()
            return RedirectResponse(f"/messages/import/{job.id}", status_code=303)
        latest = chat_jobs.latest(LIST_CHATS)
        fresh = latest is not None and (
            latest.waiting
            or (datetime.now(timezone.utc) - latest.created_at).total_seconds()
            < CHAT_LIST_FRESH
        )
        q = (request.query_params.get("q") or "").strip().lower()
        chats = []
        if latest is not None and latest.state == "done":
            chats = [
                c
                for c in latest.result.get("chats", [])
                if not q or q in (c["name"] + " " + c["handle"]).lower()
            ]
        return _jobs_page(
            request,
            "import.html",
            {"job": latest, "fresh": fresh, "chats": chats[:150], "q": q},
        )

    async def outreach(request: Request) -> Response:
        """Find my outreach (#181): POST ``days`` to ask the Mac."""
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form(request)
        days = form.get("days", "30")
        if days not in ("14", "30", "60", "90"):
            return PlainTextResponse("Pick 14, 30, 60 or 90 days.", status_code=400)
        job = chat_jobs.ask(
            FIND_OUTREACH, {"days": int(days)}, now=datetime.now(timezone.utc)
        )
        ask_wake.set()
        return RedirectResponse(f"/messages/import/{job.id}", status_code=303)

    async def import_review(request: Request) -> Response:
        """The people Claude found in a chat: review, edit, add (POST)."""
        job = chat_jobs.get(request.path_params["job"])
        if job is None or job.kind not in (IMPORT_CHAT, FIND_OUTREACH):
            return PlainTextResponse("No such import.", status_code=404)
        if request.method == "GET":
            return _jobs_page(
                request, "import_review.html", {"job": job, "added": [], "problems": []}
            )
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form(request, MAX_JOB_FORM)
        fields = (
            "name",
            "phone",
            "email",
            "linkedin",
            "company",
            "role",
            "note",
            "follow_up_on",
        )
        rows = []
        for i in range(60):
            if form.get(f"keep_{i}") != "1":
                continue
            rows.append({f: form.get(f"{f}_{i}", "") for f in fields})
        added, problems = await run_in_threadpool(add_people, jobs, mail, rows)
        return _jobs_page(
            request,
            "import_review.html",
            {"job": job, "added": added, "problems": problems},
        )

    # --- my resumes (#186, #215) ---------------------------------------- #
    async def resume_page(request: Request) -> Response:
        """The resumes: GET shows them; POST uploads a PDF (multipart
        ``file`` and ``name``), or ``do=rename|default|delete`` one
        (``id``, ``name``), or saves the experience bank (``do=bank``)."""
        error = ""
        status = 200
        bank_form = None
        if request.method == "POST":
            if not _same_origin(request):
                return PlainTextResponse("Cross-site request refused.", status_code=403)
            if int(request.headers.get("content-length") or 0) > 6 * 1024 * 1024:
                return PlainTextResponse("That file is over 5 MB.", status_code=413)
            form = await request.form()
            do = str(form.get("do") or "")
            target = str(form.get("id") or form.get("delete") or "")
            try:
                if do == "bank":
                    bank_form = str(form.get("bank") or "")
                    await run_in_threadpool(resumes.save_bank, bank_form)
                    return RedirectResponse("/resume?saved=bank#bank", status_code=303)
                if form.get("delete") or do == "delete":
                    await run_in_threadpool(resumes.delete, target)
                elif do == "rename":
                    await run_in_threadpool(
                        resumes.rename, target, str(form.get("name") or "")
                    )
                elif do == "default":
                    await run_in_threadpool(resumes.make_default, target)
                else:
                    upload = form.get("file")
                    if upload is None or not hasattr(upload, "read"):
                        raise ResumeError("Pick a PDF first.")
                    data = await upload.read()
                    made = await run_in_threadpool(
                        lambda: resumes.upload(
                            upload.filename or "",
                            data,
                            name=str(form.get("name") or ""),
                        )
                    )
                    if form.get("default") == "1":
                        await run_in_threadpool(resumes.make_default, made.id)
                return RedirectResponse("/resume", status_code=303)
            except KeyError:
                return PlainTextResponse("No such resume.", status_code=404)
            except ResumeError as exc:
                error, status = str(exc), 400
        # Resumes uploaded before parse checks (#226) are checked once, here.
        await run_in_threadpool(resumes.check_unchecked)
        return _jobs_page(
            request,
            "resume.html",
            {
                "versions": resumes.all(),
                "bank": resumes.bank() if bank_form is None else bank_form,
                "max_bank": MAX_BANK,
                "saved": request.query_params.get("saved", ""),
                "error": error,
            },
            status,
        )

    def resume_file(request: Request) -> Response:
        found = resumes.file(request.path_params["id"])
        if found is None:
            return PlainTextResponse("No such resume.", status_code=404)
        filename, data = found
        return Response(
            data,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'inline; filename="{filename}"',
                "Cache-Control": "private, max-age=3600",
            },
        )

    def resume_image(request: Request) -> Response:
        """Page 1 of a resume as a PNG: a preview phones can show (#230)."""
        found = resumes.file(request.path_params["id"])
        if found is None:
            return PlainTextResponse("No such resume.", status_code=404)
        try:
            image = first_page_png(found[1])  # a sync route: off the event loop
        except PreviewError as exc:
            return PlainTextResponse(f"No preview: {exc}", status_code=422)
        return Response(
            image,
            media_type="image/png",
            headers={"Cache-Control": "private, max-age=300"},
        )

    # --- the assistant (#173) ------------------------------------------- #
    def _assistant_page(request, *, error="", text="", status=200):
        partial = request.headers.get("x-requested-with") == "fetch" or (
            request.query_params.get("partial") == "1"
        )
        context = {
            "turns": assistant.recent(),
            "waiting": assistant.any_waiting(),
            "error": error,
            "text": text,
        }
        name = "_assistant_thread.html" if partial else "assistant.html"
        return templates.TemplateResponse(request, name, context, status_code=status)

    async def assistant_page(request: Request) -> Response:
        """The conversation (GET), or a new message (POST ``text``)."""
        if request.method == "GET":
            return _assistant_page(request)
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        text = (await _form(request, MAX_JOB_FORM)).get("text", "")
        try:
            await run_in_threadpool(assistant.say, text, now=datetime.now(timezone.utc))
        except AssistantError as exc:
            return _assistant_page(
                request, error=str(exc), text=text, status=exc.status
            )
        ask_wake.set()  # the Mac's own server answers right away
        if request.headers.get("x-requested-with") == "fetch":
            return _assistant_page(request)
        return RedirectResponse("/assistant#latest", status_code=303)

    async def job_mail_undo(request: Request) -> Response:
        """Undo what one email changed (#196); back to ``next``."""
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form(request)
        try:
            await run_in_threadpool(
                undo_mail, job_mail, jobs, postings, request.path_params["id"]
            )
        except KeyError:
            return PlainTextResponse("No such email.", status_code=404)
        except JobError as exc:
            return PlainTextResponse(str(exc), status_code=409)
        return RedirectResponse(_safe_next(form.get("next")), status_code=303)

    async def assistant_undo(request: Request) -> Response:
        """Undo one change (POST ``change`` = its index in the turn)."""
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form(request)
        try:
            index = int(form.get("change", ""))
        except ValueError:
            return PlainTextResponse("Which change?", status_code=400)
        try:
            await run_in_threadpool(
                undo, assistant, jobs, request.path_params["turn"], index, mail
            )
        except AssistantError as exc:
            return PlainTextResponse(str(exc), status_code=exc.status)
        if request.headers.get("x-requested-with") == "fetch":
            return _assistant_page(request)
        turn = request.path_params["turn"]
        return RedirectResponse(f"/assistant#turn-{turn}", status_code=303)

    def card(request: Request) -> Response:
        """One feed card, to refresh it after acting on it in the reader."""
        entry = feed.entry(request.path_params["key"])
        if entry is None:
            return PlainTextResponse("No such insight.", status_code=404)
        return templates.TemplateResponse(
            request,
            "_card.html",
            {
                "entry": entry,
                "next_url": _safe_next(request.query_params.get("next")),
                "show_revisit": request.query_params.get("v") in (FOR_YOU, INTERVIEW),
                # Which deck the card belongs to, for its own action links.
                "filters": {"view": request.query_params.get("v") or ""},
            },
        )

    def _reader_context(request: Request, entry) -> dict:
        params = request.query_params
        choice = (params.get("choice") or "").upper()
        graded = params.get("graded") or ""
        return {
            "entry": entry,
            "close_url": _safe_next(params.get("from")),
            "session_id": "r-" + secrets.token_urlsafe(6),
            "related": feed.related(entry.key),
            # A prep card's state after a grade without JS (#137): every step
            # open, the grade just given, and a drill's picked option.
            "steps_open": params.get("steps") == "all",
            "graded": graded if graded in GRADES else "",
            "choice": choice if choice in ("A", "B", "C", "D") else "",
        }

    def reader(request: Request) -> Response:
        """An insight opened like an article: overlay fragment or standalone page."""
        entry = feed.entry(request.path_params["key"])
        if entry is None:
            return PlainTextResponse("No such insight.", status_code=404)
        context = _reader_context(request, entry)
        if request.query_params.get("partial") == "1":
            return templates.TemplateResponse(request, "_reader.html", context)
        return templates.TemplateResponse(request, "reader_page.html", context)

    # Mock interviews in the Ask box of interview-prep cards (issue #133).
    interviews = questions.interviews if questions is not None else None
    interview_store = (
        interviews.store if interviews is not None else InterviewStore(db_path)
    )
    interview_questions = (
        interviews.questions if interviews is not None else DEFAULT_QUESTIONS
    )

    def ask_thread(asked: list, mocks: list) -> list[tuple[str, object]]:
        """Questions and mock interviews on an item, as one chat in time order."""
        items = [(q.asked_at, "q", q) for q in asked]
        items += [(iv.started_at, "mock", iv) for iv in mocks]
        items.sort(key=lambda item: (item[0], item[1]))
        return [(kind, item) for _, kind, item in items]

    templates.env.globals.update(
        interviews_for=interview_store.for_item,
        can_interview=lambda entry: entry.type in PREP_TYPES,
        interview_questions=interview_questions,
        ask_thread=ask_thread,
    )

    def _ask_refused(request: Request, entry, error: Exception, text: str):
        """The Ask box again with the error, and what was typed kept."""
        status = getattr(error, "status", 400)
        context = {"entry": entry, "ask_error": str(error), "ask_text": text}
        if request.headers.get("x-requested-with") == "fetch":
            return templates.TemplateResponse(
                request, "_ask.html", context, status_code=status
            )
        return templates.TemplateResponse(
            request,
            "reader_page.html",
            {**_reader_context(request, entry), **context},
            status_code=status,
        )

    async def ask(request: Request) -> Response:
        """The "Ask about this" box under an item: GET its thread, POST a
        question (Claude answers it on the Mac; issue #119)."""
        entry = feed.entry(request.path_params["key"])
        if entry is None:
            return PlainTextResponse("No such insight.", status_code=404)
        fetched = request.headers.get("x-requested-with") == "fetch"
        if request.method == "GET":
            return templates.TemplateResponse(request, "_ask.html", {"entry": entry})
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        text = (await _form(request)).get("question", "")
        try:
            question = await run_in_threadpool(
                question_store.ask, entry.key, text, now=datetime.now(timezone.utc)
            )
        except QuestionError as exc:
            return _ask_refused(request, entry, exc, text)
        ask_wake.set()  # answered right away when this server is the Mac's
        if fetched:
            return templates.TemplateResponse(request, "_ask.html", {"entry": entry})
        return RedirectResponse(
            f"/i/{quote(entry.key, safe='')}#ask-{question.id}", status_code=303
        )

    async def interview(request: Request) -> Response:
        """A mock interview on a prep card (issue #133). POST ``do=start``, or
        ``do=reply`` / ``do=end`` ("End & grade") with the ``interview`` id
        and the ``answer``. Claude's side runs on the Mac, like Ask."""
        entry = feed.entry(request.path_params["key"])
        if entry is None:
            return PlainTextResponse("No such insight.", status_code=404)
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        form = await _form(request)
        step = form.get("do") or ("reply" if form.get("interview") else "start")
        text = form.get("answer", "")
        now = datetime.now(timezone.utc)
        try:
            if entry.type not in PREP_TYPES:
                raise InterviewError("Mock interviews are for interview-prep cards.")
            if step == "start":
                current = await run_in_threadpool(
                    interview_store.start,
                    entry.key,
                    questions=interview_questions,
                    now=now,
                )
            elif step in ("reply", "end"):
                current = await run_in_threadpool(
                    interview_store.answer,
                    entry.key,
                    form.get("interview", ""),
                    text,
                    end=step == "end",
                    now=now,
                )
            else:
                raise InterviewError("Unknown step.")
        except InterviewError as exc:
            return _ask_refused(request, entry, exc, text)
        ask_wake.set()  # the Mac's own server starts on it right away
        if request.headers.get("x-requested-with") == "fetch":
            return templates.TemplateResponse(request, "_ask.html", {"entry": entry})
        return RedirectResponse(
            f"/i/{quote(entry.key, safe='')}#turn-{current.turns[-1].id}",
            status_code=303,
        )

    def post_image(request: Request) -> Response:
        """A stored Instagram image (downloaded once; Instagram's URLs expire)."""
        shortcode = shortcode_of("ig:" + request.path_params["shortcode"])
        image = (
            ig_store.image(shortcode, request.path_params["n"]) if shortcode else None
        )
        if image is None:
            return PlainTextResponse("No such image.", status_code=404)
        return Response(
            image.data,
            media_type=image.content_type,
            headers={
                "Content-Security-Policy": "default-src 'none'",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=604800",
            },
        )

    def cover(request: Request) -> Response:
        """An illustrated cover. Model-drawn SVG, so served fully locked down."""
        name = request.path_params["name"]
        svg = covers.get(f"insight:{name}") if cover_slug(name) == name else None
        if svg is None:
            return PlainTextResponse("No such cover.", status_code=404)
        return Response(
            svg,
            media_type="image/svg+xml",
            headers={
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=31536000, immutable",
            },
        )

    def slide_image(request: Request) -> Response:
        """One slide of a slide story: model-drawn SVG, served locked down."""
        slides = slide_store.get(request.path_params["key"])
        n = request.path_params["n"]
        if not 0 <= n < len(slides):
            return PlainTextResponse("No such slide.", status_code=404)
        return Response(
            slides[n].svg,
            media_type="image/svg+xml",
            headers={
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=31536000, immutable",
            },
        )

    def _sources_page(
        request: Request, *, error: str = "", link: str = "", status_code: int = 200
    ) -> Response:
        return templates.TemplateResponse(
            request,
            "sources.html",
            {
                "sources": video_store.statuses() + ig_store.statuses(),
                "prep": prep_store.progress(),
                "error": error,
                "link": link,
                "can_follow": videos is not None or instagram is not None,
                "instagram": instagram is not None,
                "background": video_loop,
            },
            status_code=status_code,
        )

    async def sources(request: Request) -> Response:
        """Followed YouTube channels; POST a link to follow one."""
        if request.method == "GET":
            return _sources_page(request)
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        link = (await _form(request)).get("link", "").strip()[:500]
        if is_instagram_link(link):
            return await _follow_instagram(request, link)
        if videos is None:
            return _sources_page(
                request,
                error="Following channels isn't available on this server.",
                link=link,
                status_code=503,
            )
        try:
            await videos.follow(link)
        except BadSourceLink as exc:
            return _sources_page(request, error=str(exc), link=link, status_code=400)
        except YouTubeError as exc:
            return _sources_page(
                request,
                error=f"Couldn't reach YouTube ({exc}). Try again in a minute.",
                link=link,
                status_code=502,
            )
        wake.set()
        return RedirectResponse("/sources", status_code=303)

    async def _follow_instagram(request: Request, link: str) -> Response:
        if instagram is None:
            return _sources_page(
                request,
                error=(
                    "Instagram isn't connected yet. On the Mac, run "
                    "`daily-agent instagram connect`, then restart the feed."
                ),
                link=link,
                status_code=503,
            )
        try:
            await instagram.follow(link)
        except BadSourceLink as exc:
            return _sources_page(request, error=str(exc), link=link, status_code=400)
        except InstagramAuthError as exc:
            return _sources_page(request, error=str(exc), link=link, status_code=502)
        except InstagramError as exc:
            return _sources_page(
                request,
                error=f"Couldn't reach Instagram ({exc}). Try again in a minute.",
                link=link,
                status_code=502,
            )
        ig_wake.set()
        return RedirectResponse("/sources", status_code=303)

    async def unfollow(request: Request) -> Response:
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        source_id = (await _form(request)).get("id", "")
        store = ig_store if source_id.startswith("instagram:") else video_store
        store.unfollow(source_id, now=datetime.now(timezone.utc))
        return RedirectResponse("/sources", status_code=303)

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        tasks = []
        if drill is not None:
            tasks.append(asyncio.create_task(drill_forever(drill)))
        if video_loop:
            for sync, event in ((videos, wake), (instagram, ig_wake)):
                if sync is not None:
                    tasks.append(
                        asyncio.create_task(
                            sync_forever(sync, event, idle=video_idle_seconds)
                        )
                    )
        if prep is not None and prep_loop:
            tasks.append(
                asyncio.create_task(
                    sync_forever(prep, asyncio.Event(), idle=video_idle_seconds)
                )
            )
        if questions is not None and question_loop:
            tasks.append(
                asyncio.create_task(
                    sync_forever(questions, ask_wake, idle=question_poll_seconds)
                )
            )
        if job_loops is not None and job_loop:
            for stage, sync in job_loops.loops():
                tasks.append(
                    asyncio.create_task(
                        sync_forever(sync, job_wakes[stage], idle=question_poll_seconds)
                    )
                )
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    middleware = (
        [Middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))]
        if allowed_hosts
        else []
    )
    return Starlette(
        middleware=middleware,
        lifespan=lifespan,
        routes=[
            Route("/", index),
            Route("/sources", sources, methods=["GET", "POST"]),
            Route("/sources/unfollow", unfollow, methods=["POST"]),
            Route("/progress", progress),
            Route("/today", today_page),
            Route("/assistant", assistant_page, methods=["GET", "POST"]),
            Route("/assistant/{turn}/undo", assistant_undo, methods=["POST"]),
            Route("/job-mail/{id}/undo", job_mail_undo, methods=["POST"]),
            Route("/companies", companies, methods=["GET", "POST"]),
            Route("/companies/{id}", company, methods=["GET", "POST"]),
            Route("/jobs", jobs_inbox, methods=["GET", "POST"]),
            Route("/jobs/profile", job_profile_page, methods=["GET", "POST"]),
            Route("/jobs/boards", jobs_boards, methods=["POST"]),
            Route("/jobs/boards/{id}", jobs_board, methods=["POST"]),
            Route("/jobs/{id}", job_action, methods=["POST"]),
            Route("/jobs/{id}/apply", job_apply, methods=["GET", "POST"]),
            Route("/jobs/{id}/tailor", job_tailor, methods=["GET", "POST"]),
            Route("/jobs/{id}/resume.html", job_resume_doc),
            Route("/jobs/{id}/resume.{kind:str}", job_resume_file),
            Route("/jobs/{id}/apply/{attempt}.jpg", job_apply_shot),
            Route("/people", people, methods=["GET", "POST"]),
            Route("/people/{id}", person, methods=["GET", "POST"]),
            Route("/messages", messages_page),
            Route("/resume", resume_page, methods=["GET", "POST"]),
            Route("/resume/{id}.pdf", resume_file),
            Route("/resume/{id}.png", resume_image),
            Route("/messages/import", import_page, methods=["GET", "POST"]),
            Route("/messages/outreach", outreach, methods=["POST"]),
            Route("/messages/import/{job}", import_review, methods=["GET", "POST"]),
            Route("/new-count", new_count),
            Route("/version", version),
            Route("/sw.js", service_worker),
            Route("/prefs/prep-mode", prep_switch, methods=["POST"]),
            Route("/seen", seen, methods=["POST"]),
            Route("/items/{key:path}/grade", grade, methods=["POST"]),
            Route("/items/{key:path}/run", run, methods=["POST"]),
            Route("/items/{key:path}/ask", ask, methods=["GET", "POST"]),
            Route("/items/{key:path}/interview", interview, methods=["POST"]),
            Route("/items/{key:path}/reasons", rate_reasons, methods=["POST"]),
            Route("/items/{key:path}/{action}", act, methods=["POST"]),
            Route("/card/{key:path}", card),
            Route("/covers/{name}.svg", cover),
            Route("/slides/{n:int}/{key:path}", slide_image),
            Route("/ig/{shortcode}/{n:int}.jpg", post_image),
            Route("/i/{key:path}", reader),
            Mount(
                "/static", StaticFiles(directory=str(HERE / "static")), name="static"
            ),
        ],
    )
