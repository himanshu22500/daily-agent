"""Watched careers boards (#194): board links, the job_boards store, the
Greenhouse / Lever / Ashby sources, the profile pre-filter, expiry, and the
Watching panel and CLI. Offline: each ATS is an httpx.MockTransport serving
fixture JSON in the shape its public API documents; tmp_path SQLite (or
Postgres in CI)."""

from __future__ import annotations

import asyncio
import copy
import html
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from daily_agent import cli
from daily_agent.db_copy import STORE_MODULES, store_tables
from daily_agent.feed.job_boards import (
    ASHBY,
    GREENHOUSE,
    LEVER,
    BoardError,
    JobBoards,
    parse_board_link,
)
from daily_agent.feed.job_filter import (
    avoided,
    location_fits,
    prefilter,
    title_fits,
)
from daily_agent.feed.job_postings import (
    APPLIED,
    READY,
    ATS,
    EXPIRED,
    NEW,
    SCORED,
    SKIPPED,
    JobPostings,
    NewPosting,
)
from daily_agent.feed.job_profile import JobProfile, Profile
from daily_agent.feed.job_search import JobSearch
from daily_agent.feed.job_sync import JobSync
from daily_agent.sources.ats_boards import (
    HEADERS,
    BoardSource,
    board_sources,
    html_text,
)
from daily_agent.web.app import create_app

NOW = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 1)
BAD_LINK = "Paste the company&#39;s Greenhouse, Lever or Ashby jobs link"


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "boards.db")


# --- fixture JSON, in each API's documented shape ---------------------------------- #
def _gh_job(job_id: int, title: str, location: str, published: str, **over) -> dict:
    job = {
        "absolute_url": f"https://job-boards.greenhouse.io/acme/jobs/{job_id}",
        "data_compliance": [{"type": "gdpr", "requires_consent": False}],
        "internal_job_id": job_id + 1000,
        "location": {"name": location},
        "metadata": None,
        "id": job_id,
        "updated_at": "2026-11-28T07:32:56-05:00",
        "requisition_id": "REQ-1",
        "title": title,
        "company_name": "Acme",
        "first_published": published,
        "language": "en",
        # Greenhouse sends the post as HTML-escaped HTML.
        "content": html.escape(
            "<div><p><strong>About the role</strong></p><p>Build payment&nbsp;APIs "
            "in Go &amp; Postgres.</p><ul><li><p>3+ years</p></li><li>Kafka</li></ul>"
            "<script>track()</script></div>"
        ),
        "departments": [{"id": 1, "name": "Engineering", "child_ids": []}],
        "offices": [{"id": 2, "name": location, "location": location}],
    }
    job.update(over)
    return job


GREENHOUSE_JSON = {
    "jobs": [
        _gh_job(
            4001,
            "Senior Backend Engineer II",
            "Bengaluru, Karnataka, India",
            "2026-11-20T09:00:00-05:00",
        ),
        _gh_job(
            4002,
            "Account Executive",
            "Bengaluru, Karnataka, India",
            "2026-11-25T09:00:00-05:00",
        ),
        _gh_job(
            4003,
            "Software Engineer, Backend",
            "San Francisco, CA",
            "2026-11-26T09:00:00-05:00",
        ),
        _gh_job(
            4004,
            "Software Engineer, Payments",
            "Remote - India",
            "2026-11-27T09:00:00-05:00",
        ),
    ],
    "meta": {"total": 4},
}

LEVER_JSON = [
    {
        "id": "3c3c4e8a-1111-4b25-914d-1eea058a3e01",
        "text": "SDE 2 - Backend (Payments)",
        "categories": {
            "commitment": "Full-time",
            "department": "Engineering",
            "location": "Bangalore, Karnataka",
            "team": "Payments",
            "allLocations": ["Bangalore, Karnataka", "Mumbai, Maharashtra"],
        },
        "country": "IN",
        "createdAt": 1795000000000,  # epoch milliseconds
        "description": "<div><b>About us</b></div><div>We build payments.</div>",
        "descriptionPlain": "About us\nWe build payments. ",
        "lists": [
            {
                "text": "What you'll do",
                "content": "<li>Own services end to end</li><li>Ship weekly</li>",
            }
        ],
        "additional": "<div>Equal opportunity employer.</div>",
        "additionalPlain": "Equal opportunity employer.",
        "hostedUrl": "https://jobs.lever.co/acme/3c3c4e8a-1111-4b25-914d-1eea058a3e01",
        "applyUrl": (
            "https://jobs.lever.co/acme/3c3c4e8a-1111-4b25-914d-1eea058a3e01/apply"
        ),
        "workplaceType": "hybrid",
    },
    {
        "id": "9f9f0000-2222-4b25-914d-1eea058a3e02",
        "text": "Sales Development Representative",
        "categories": {"location": "Bangalore, Karnataka", "allLocations": []},
        "createdAt": 1795100000000,
        "descriptionPlain": "Sell things.",
        "lists": [],
        "additionalPlain": "",
        "hostedUrl": "https://jobs.lever.co/acme/9f9f0000-2222-4b25-914d-1eea058a3e02",
        "applyUrl": (
            "https://jobs.lever.co/acme/9f9f0000-2222-4b25-914d-1eea058a3e02/apply"
        ),
        "workplaceType": "onsite",
    },
]

ASHBY_JSON = {
    "apiVersion": "1",
    "jobs": [
        {
            "id": "8fb1615c-34bf-47c4-a1d1-b7b2f836bbd3",
            "title": "Software Engineer, Platform",
            "department": "Engineering",
            "team": "Platform",
            "employmentType": "FullTime",
            "location": "Remote",
            "shouldDisplayCompensationOnJobPostings": True,
            "secondaryLocations": [
                {"location": "Bengaluru", "address": {"postalAddress": {}}}
            ],
            "publishedAt": "2026-11-29T02:20:02.702+00:00",
            "isListed": True,
            "isRemote": True,
            "workplaceType": "Remote",
            "address": {"postalAddress": {"addressCountry": "India"}},
            "jobUrl": "https://jobs.ashbyhq.com/acme/8fb1615c-34bf-47c4-a1d1-b7b2f836bbd3",
            "applyUrl": (
                "https://jobs.ashbyhq.com/acme/8fb1615c-34bf-47c4-a1d1-b7b2f836bbd3"
                "/application"
            ),
            "descriptionHtml": "<h3>About the team</h3><p>Platform work.</p>",
            "descriptionPlain": "About the team\n\nPlatform work.",
            "compensation": {
                "compensationTierSummary": "₹40L – ₹55L • Offers Equity",
                "scrapeableCompensationSalarySummary": "₹40L - ₹55L",
                "compensationTiers": [],
                "summaryComponents": [],
            },
        },
        {
            "id": "unlisted-0000",
            "title": "Software Engineer, Secret",
            "location": "Bengaluru",
            "isListed": False,
            "publishedAt": "2026-11-29T02:20:02.702+00:00",
            "jobUrl": "https://jobs.ashbyhq.com/acme/unlisted-0000",
            "applyUrl": "https://jobs.ashbyhq.com/acme/unlisted-0000/application",
            "descriptionPlain": "Hidden.",
        },
    ],
}


class FakeBoards:
    """The three ATS APIs, serving whatever ``data`` holds per URL path."""

    def __init__(self) -> None:
        self.data = {
            "/v1/boards/acme/jobs": copy.deepcopy(GREENHOUSE_JSON),
            "/v0/postings/acme": copy.deepcopy(LEVER_JSON),
            "/posting-api/job-board/acme": copy.deepcopy(ASHBY_JSON),
        }
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path not in self.data:
            return httpx.Response(404, json={"status": 404, "error": "Job not found"})
        body = self.data[request.url.path]
        if isinstance(body, Exception):
            raise body
        if isinstance(body, int):
            return httpx.Response(body, text="oops")
        return httpx.Response(200, json=body)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def _source(db, ats, fake, **kw) -> BoardSource:
    return BoardSource(db, ats, transport=fake.transport, clock=lambda: NOW, **kw)


def _find(source: BoardSource) -> list[NewPosting]:
    return asyncio.run(source.find(since=None))


# --- links ------------------------------------------------------------------------ #
@pytest.mark.parametrize(
    "url, ats, token",
    [
        ("https://boards.greenhouse.io/acme", GREENHOUSE, "acme"),
        ("boards.greenhouse.io/Acme/jobs/4012345", GREENHOUSE, "acme"),
        ("https://job-boards.greenhouse.io/acme", GREENHOUSE, "acme"),
        (
            "https://job-boards.greenhouse.io/acme/jobs/40123?gh_src=x",
            GREENHOUSE,
            "acme",
        ),
        (
            "https://boards.greenhouse.io/embed/job_board?for=acme&b=https%3A%2F%2Facme.com",
            GREENHOUSE,
            "acme",
        ),
        ("https://boards-api.greenhouse.io/v1/boards/acme/jobs", GREENHOUSE, "acme"),
        ("https://jobs.lever.co/acme", LEVER, "acme"),
        ("jobs.lever.co/AcmeCo/3c3c4e8a-1111/apply", LEVER, "AcmeCo"),  # case kept
        ("https://api.lever.co/v0/postings/acme?mode=json", LEVER, "acme"),
        ("https://jobs.ashbyhq.com/Acme", ASHBY, "acme"),
        ("https://jobs.ashbyhq.com/acme/8fb1615c/application", ASHBY, "acme"),
        ("https://api.ashbyhq.com/posting-api/job-board/acme", ASHBY, "acme"),
    ],
)
def test_board_links_are_recognised(url, ats, token):
    link = parse_board_link(url)
    assert (link.ats, link.token) == (ats, token)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://acme.com/careers",
        "https://careers.airbnb.com/positions/8365363?gh_jid=8365363",
        "https://www.linkedin.com/jobs/view/4012345678",
        "https://boards.greenhouse.io/",
        "https://boards.greenhouse.io/embed/job_board",
        "https://jobs.lever.co",
        "ftp://jobs.lever.co/acme",
        "https://evil.example/jobs.lever.co/acme",
        "https://jobs.lever.co.evil.example/acme",
        "https://boards.greenhouse.io/%3Cscript%3E",
    ],
)
def test_other_links_get_a_clear_error(url):
    with pytest.raises(BoardError, match="Greenhouse, Lever or Ashby jobs link"):
        parse_board_link(url)


def test_board_pages_are_rebuilt_from_the_token():
    assert (
        parse_board_link("boards.greenhouse.io/embed/job_board?for=acme").careers_url
        == "https://job-boards.greenhouse.io/acme"
    )
    assert (
        parse_board_link("https://jobs.lever.co/acme/1/apply?x=1").careers_url
        == "https://jobs.lever.co/acme"
    )
    assert (
        parse_board_link("https://jobs.ashbyhq.com/acme/1").careers_url
        == "https://jobs.ashbyhq.com/acme"
    )


# --- the store -------------------------------------------------------------------- #
def test_boards_are_added_listed_and_removed(db):
    boards = JobBoards(db)
    lever = boards.add("https://jobs.lever.co/acme-labs", now=NOW)
    assert (lever.company, lever.ats, lever.token) == ("Acme Labs", LEVER, "acme-labs")
    assert lever.ats_label == "Lever" and lever.added_at == NOW
    assert lever.last_checked_at is None and lever.open_count == 0
    gh = boards.add("https://boards.greenhouse.io/zeta/jobs/1", "  Zeta  Pay ")
    assert gh.company == "Zeta Pay" and gh.id_prefix == "zeta:"
    with pytest.raises(BoardError, match="already watching Zeta Pay's Greenhouse"):
        boards.add("https://job-boards.greenhouse.io/ZETA")
    with pytest.raises(BoardError, match="Greenhouse, Lever or Ashby"):
        boards.add("https://acme.com/careers")
    assert [b.company for b in boards.boards()] == ["Acme Labs", "Zeta Pay"]
    assert [b.id for b in boards.boards(GREENHOUSE)] == [gh.id]
    assert boards.find(parse_board_link("boards.greenhouse.io/zeta")).id == gh.id
    assert boards.waiting(LEVER) and not boards.waiting(ASHBY)

    boards.record_check(lever.id, now=NOW, open_count=40, match_count=5, new=2)
    checked = boards.get(lever.id)
    assert (checked.open_count, checked.match_count, checked.last_new) == (40, 5, 2)
    assert checked.last_checked_at == NOW and not boards.waiting(LEVER)
    later = NOW + timedelta(hours=4)
    boards.record_check(lever.id, now=later, error="Lever answered 503.")
    failed = boards.get(lever.id)
    assert failed.last_error == "Lever answered 503." and failed.open_count == 40
    assert failed.last_checked_at == later

    assert boards.remove(lever.id).company == "Acme Labs"
    assert [b.id for b in boards.boards()] == [gh.id]
    with pytest.raises(KeyError):
        boards.remove(lever.id)


def test_board_store_is_copied():
    assert "job_boards" in STORE_MODULES
    assert "job_boards" in {t.name for t in store_tables()}


# --- each ATS ------------------------------------------------------------------- #
def test_greenhouse_jobs_are_read_and_mapped(db):
    JobBoards(db).add("https://boards.greenhouse.io/acme", "Acme")
    fake = FakeBoards()
    found = _find(_source(db, GREENHOUSE, fake))
    (request,) = fake.requests
    assert str(request.url) == (
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"
    )
    assert request.headers["user-agent"] == HEADERS["User-Agent"]
    assert "daily-agent" in request.headers["user-agent"]
    # An empty profile passes everything, newest first.
    assert [p.external_id for p in found] == [
        "acme:4004",
        "acme:4003",
        "acme:4002",
        "acme:4001",
    ]
    job = found[-1]
    assert job.source == GREENHOUSE and job.apply_kind == ATS
    assert job.title == "Senior Backend Engineer II" and job.company == "Acme"
    assert job.location == "Bengaluru, Karnataka, India"
    assert job.url == job.apply_url == "https://job-boards.greenhouse.io/acme/jobs/4001"
    assert job.posted_at == datetime(2026, 11, 20, 14, 0, tzinfo=timezone.utc)
    # Unescaped, stripped to text; scripts dropped; list items kept as bullets.
    assert job.description == (
        "About the role\nBuild payment APIs in Go & Postgres.\n- 3+ years\n- Kafka"
    )


def test_lever_jobs_are_read_and_mapped(db):
    JobBoards(db).add("https://jobs.lever.co/acme", "Acme")
    fake = FakeBoards()
    found = _find(_source(db, LEVER, fake))
    assert (
        str(fake.requests[0].url) == "https://api.lever.co/v0/postings/acme?mode=json"
    )
    job = next(p for p in found if p.title.startswith("SDE"))
    assert job.external_id == "acme:3c3c4e8a-1111-4b25-914d-1eea058a3e01"
    assert job.url == LEVER_JSON[0]["hostedUrl"]
    assert job.apply_url == LEVER_JSON[0]["applyUrl"] and job.apply_kind == ATS
    assert job.location == "Bangalore, Karnataka / Mumbai, Maharashtra (Hybrid)"
    assert job.posted_at == datetime.fromtimestamp(1795000000, tz=timezone.utc)
    assert job.description == (
        "About us\nWe build payments.\n\nWhat you'll do\n- Own services end to "
        "end\n- Ship weekly\n\nEqual opportunity employer."
    )
    other = next(p for p in found if p.title.startswith("Sales"))
    assert other.location == "Bangalore, Karnataka"  # onsite isn't added


def test_ashby_jobs_are_read_and_mapped(db):
    JobBoards(db).add("https://jobs.ashbyhq.com/acme", "Acme")
    fake = FakeBoards()
    found = _find(_source(db, ASHBY, fake))
    assert str(fake.requests[0].url) == (
        "https://api.ashbyhq.com/posting-api/job-board/acme?includeCompensation=true"
    )
    (job,) = found  # the unlisted job is left out
    assert job.external_id == "acme:8fb1615c-34bf-47c4-a1d1-b7b2f836bbd3"
    assert job.url == ASHBY_JSON["jobs"][0]["jobUrl"]
    assert job.apply_url.endswith("/application") and job.apply_kind == ATS
    assert job.location == "Remote / Bengaluru"
    assert job.posted_at == datetime(
        2026, 11, 29, 2, 20, 2, 702000, tzinfo=timezone.utc
    )
    assert job.description.startswith("Compensation: ₹40L – ₹55L • Offers Equity\n\n")
    assert job.description.endswith("About the team\n\nPlatform work.")


def test_html_text():
    assert html_text("<p>One</p><p>Two&nbsp;<b>bold</b></p>") == "One\nTwo bold"
    assert html_text("<ul><li><p>A</p></li><li>B</li></ul>") == "- A\n- B"
    assert html_text("<style>x{}</style><div>Hi<br>there</div>") == "Hi\nthere"
    assert html_text("") == ""


# --- the pre-filter -------------------------------------------------------------- #
@pytest.mark.parametrize(
    "title, roles, fits",
    [
        ("Senior Backend Engineer II", ["Backend engineer"], True),
        ("Software Engineer, Backend", ["Backend engineer"], True),
        ("Sr. Back-end Developer", ["Backend engineer"], True),
        ("Backend Engineering Manager", ["Backend engineer"], False),
        ("Frontend Engineer", ["Backend engineer"], False),
        ("Software Development Engineer II", ["SDE-2"], True),
        ("SDE II", ["SDE 2 (Backend)"], True),
        ("Software Engineer", ["SDE2"], True),
        ("Senior Software Engineer, Payments", ["Software engineer"], True),
        ("Site Reliability Engineer", ["SRE"], True),
        ("Machine Learning Engineer", ["ML engineer"], True),
        ("Full-Stack Engineer", ["Fullstack developer"], True),
        ("Product Manager", ["Backend engineer", "Software engineer"], False),
        ("Anything at all", [], True),
        ("Anything at all", ["Senior"], True),  # only a level: no constraint
    ],
)
def test_titles_fit_roles_loosely(title, roles, fits):
    assert title_fits(title, roles) is fits


@pytest.mark.parametrize(
    "location, cities, remote_ok, fits",
    [
        ("Bengaluru, Karnataka, India", ["Bangalore"], False, True),
        ("Bangalore Urban (Hybrid)", ["Bengaluru"], False, True),
        ("Hybrid - Gurgaon", ["Gurugram"], False, True),
        ("San Francisco / Bengaluru", ["Bangalore"], False, True),
        ("San Francisco, CA", ["Bangalore"], False, False),
        ("Remote - India", ["Bangalore"], False, False),
        ("Remote - India", ["Bangalore"], True, True),
        ("Remote", [], True, True),
        ("Remote (APAC)", ["Pune"], True, True),
        ("Remote, USA", ["Bangalore"], True, False),
        ("Brazil - Remote", [], True, False),
        ("Remote - Bengaluru, India", ["Bangalore"], False, True),
        ("Mumbai", [], True, False),  # only remote is wanted
        ("San Francisco, CA", [], False, True),  # no wishes: anywhere
        ("", ["Bangalore"], False, True),  # unknown passes
        ("Multiple Locations", ["Bangalore"], False, True),
        ("India", ["Bangalore"], False, True),
    ],
)
def test_locations_fit_cities_or_remote(location, cities, remote_ok, fits):
    profile = Profile(locations=cities, remote_ok=remote_ok)
    assert location_fits(location, profile) is fits


def test_avoid_words_and_the_cap():
    assert avoided("Software Engineer Intern", ["intern", "php"]) == "intern"
    assert avoided("Senior PHP Developer", ["PHP"]) == "PHP"
    assert avoided("Internal Tools Engineer", ["intern"]) == ""
    assert avoided("Sales Engineer", ["sale"]) == "sale"  # plurals fold

    def posting(n, title="Backend Engineer", location="Bengaluru"):
        return NewPosting(
            "greenhouse", f"acme:{n}", "https://x.io", title, "Acme", location
        )

    jobs = [
        posting(1),
        posting(2, "Backend Engineer Intern"),
        posting(3, location="Paris"),
        posting(4, "Designer"),
        posting(5),
        posting(6),
    ]
    profile = Profile(
        roles=["Backend engineer"], locations=["Bangalore"], avoid=["intern"]
    )
    assert [p.external_id for p in prefilter(jobs, profile, cap=10)] == [
        "acme:1",
        "acme:5",
        "acme:6",
    ]
    assert [p.external_id for p in prefilter(jobs, profile, cap=2)] == [
        "acme:1",
        "acme:5",
    ]
    assert len(prefilter(jobs, Profile(), cap=4)) == 4  # empty profile: just the cap


# --- syncing: pre-filter, dedup, expiry -------------------------------------------- #
def _sync(db, fake, clock) -> JobSync:
    async def never(request):
        raise AssertionError("nothing is scored in these tests")

    return JobSync(
        db,
        board_sources(db, hours=4, transport=fake.transport, clock=lambda: clock[0]),
        never,
        today=lambda: TODAY,
        clock=lambda: clock[0],
    )


def test_boards_are_filtered_deduped_and_expired(db):
    JobProfile(db).save(
        {"roles": "Backend engineer, Software engineer", "locations": "Bangalore"}
    )
    boards = JobBoards(db)
    gh = boards.add("https://boards.greenhouse.io/acme", "Acme")
    fake = FakeBoards()
    clock = [NOW]
    sync = _sync(db, fake, clock)
    store = sync.postings

    report = asyncio.run(sync.find())
    # Only the Greenhouse board is watched; Lever and Ashby have nothing to do.
    assert [str(r.url.host) for r in fake.requests] == ["boards-api.greenhouse.io"]
    assert (report.checked, report.queued, report.errors) == (3, 1, [])
    (kept,) = store.by_state(NEW)
    assert kept.external_id == "acme:4001" and kept.source == GREENHOUSE
    board = boards.get(gh.id)
    assert (board.open_count, board.match_count, board.last_new) == (4, 1, 1)
    assert board.last_checked_at == NOW and board.last_error == ""

    # Re-fetched later: nothing new is added twice.
    clock[0] = NOW + timedelta(hours=5)
    report = asyncio.run(sync.find())
    assert report.queued == 0 and len(fake.requests) == 2
    assert boards.get(gh.id).last_new == 0 and len(store.by_state(NEW)) == 1

    # More jobs come in (as if the profile were wider), and some get moved.
    JobProfile(db).save({})
    clock[0] = NOW + timedelta(hours=10)
    asyncio.run(sync.find())
    by_id = {p.external_id: p for p in store.by_state(NEW)}
    assert set(by_id) == {"acme:4001", "acme:4002", "acme:4003", "acme:4004"}
    store.mark_applied(by_id["acme:4001"].id, JobSearch(db), today=TODAY)
    store.skip(by_id["acme:4002"].id, "Not for me")
    store.score(by_id["acme:4003"].id, 80, ["a"], [], min_score=60)
    store.approve(by_id["acme:4004"].id)

    # Every job is taken down: only the open ones expire; applied and skipped stay.
    fake.data["/v1/boards/acme/jobs"] = {"jobs": [], "meta": {"total": 0}}
    clock[0] = NOW + timedelta(hours=15)
    asyncio.run(sync.find())
    states = {p.external_id: p for p in store.by_state(APPLIED, SKIPPED, EXPIRED)}
    assert states["acme:4001"].state == APPLIED
    assert states["acme:4002"].state == SKIPPED
    assert states["acme:4003"].state == EXPIRED and states["acme:4004"].state == EXPIRED
    assert states["acme:4003"].skip_reason == "No longer on Acme's Greenhouse board"
    assert boards.get(gh.id).open_count == 0

    # One comes back: it's open again (scored, since it has a score).
    fake.data["/v1/boards/acme/jobs"] = {"jobs": [GREENHOUSE_JSON["jobs"][2]]}
    clock[0] = NOW + timedelta(hours=20)
    asyncio.run(sync.find())
    back = store.get(states["acme:4003"].id)
    assert back.state == SCORED and back.skip_reason == ""
    assert store.get(states["acme:4004"].id).state == EXPIRED


def test_expire_is_scoped_to_one_board(db):
    store = JobPostings(db)

    def add(external_id, title):
        return store.add(
            NewPosting(GREENHOUSE, external_id, "https://x.io/" + title, title, "Co")
        )

    mine = add("acme:1", "One")
    other_board = add("acmecorp:1", "Two")
    other_source = store.add(
        NewPosting(LEVER, "acme:1", "https://x.io/3", "Three", "Co")
    )
    approved = store.approve(add("acme:2", "Four").id)
    assert approved.state == READY  # approving makes it ready (#283)
    expired = store.expire(GREENHOUSE, [], prefix="acme:", reason="Gone", now=NOW)
    assert expired == 2
    assert (
        store.get(mine.id).state == EXPIRED and store.get(mine.id).skip_reason == "Gone"
    )
    assert store.get(approved.id).state == EXPIRED
    assert store.get(other_board.id).state == NEW
    assert store.get(other_source.id).state == NEW
    # Listed again: back to new (it was never scored).
    assert store.expire(GREENHOUSE, ["acme:1"], prefix="acme:", now=NOW) == 0
    assert store.get(mine.id).state == NEW


def test_a_failing_board_is_recorded_and_the_others_go_on(db):
    boards = JobBoards(db)
    good = boards.add("https://boards.greenhouse.io/acme", "Acme")
    gone = boards.add("https://boards.greenhouse.io/nobody", "Nobody")
    broken = boards.add("https://boards.greenhouse.io/broken", "Broken")
    fake = FakeBoards()
    fake.data["/v1/boards/broken/jobs"] = {"unexpected": True}
    found = _find(_source(db, GREENHOUSE, fake))
    assert len(found) == 4
    assert boards.get(good.id).open_count == 4 and boards.get(good.id).last_error == ""
    assert boards.get(gone.id).last_error == (
        "Greenhouse has no job board called 'nobody'; check the link."
    )
    assert boards.get(broken.id).last_error == (
        "Greenhouse sent a reply that isn't a job list."
    )

    # When every board fails, the source fails (and JobSync records it).
    boards.remove(good.id)
    fake.data["/v1/boards/broken/jobs"] = httpx.ConnectError("connection refused")
    clock = [NOW]
    sync = _sync(db, fake, clock)
    report = asyncio.run(sync.find())
    (error,) = report.errors
    assert error.startswith("greenhouse: Broken: Couldn't reach Greenhouse")
    assert "Nobody: Greenhouse has no job board" in error
    assert sync.postings.source_state(GREENHOUSE).last_error


def test_a_new_board_is_read_on_the_next_pass(db):
    fake = FakeBoards()
    clock = [NOW]
    source = _source(db, LEVER, fake, every=timedelta(hours=4))
    assert source.interval == timedelta(hours=4)
    sync = _sync(db, fake, clock)
    asyncio.run(sync.find())  # first pass: nothing watched
    assert fake.requests == []
    JobBoards(db).add("https://jobs.lever.co/acme", "Acme")
    assert source.interval == timedelta(0)
    clock[0] = NOW + timedelta(minutes=1)
    report = asyncio.run(sync.find())  # not 4 hours later: at once
    assert [r.url.host for r in fake.requests] == ["api.lever.co"]
    assert report.queued == 2 and source.interval == timedelta(hours=4)
    clock[0] = NOW + timedelta(minutes=2)
    asyncio.run(sync.find())
    assert len(fake.requests) == 1  # then every 4 hours again


def test_empty_profile_is_capped_per_board(db):
    JobBoards(db).add("https://boards.greenhouse.io/acme", "Acme")
    found = _find(_source(db, GREENHOUSE, FakeBoards(), per_board=2))
    assert [p.external_id for p in found] == ["acme:4004", "acme:4003"]  # newest
    board = JobBoards(db).boards()[0]
    assert (board.open_count, board.match_count, board.last_new) == (4, 2, 2)


# --- the page --------------------------------------------------------------------- #
@pytest.fixture
def client(db) -> TestClient:
    return TestClient(create_app(db), follow_redirects=False)


def test_the_watching_panel_adds_and_removes_boards(db, client):
    page = client.get("/jobs")
    assert page.status_code == 200 and "Watch a company's careers page" in page.text
    assert 'action="/jobs/boards"' in page.text

    bad = client.post(
        "/jobs/boards", data={"url": "https://acme.com/careers", "company": "Acme"}
    )
    assert bad.status_code == 400 and BAD_LINK in bad.text
    assert 'value="https://acme.com/careers"' in bad.text  # what was typed is kept
    assert '<details class="add-box boards-box" id="boards" open>' in bad.text

    res = client.post(
        "/jobs/boards",
        data={"url": "https://jobs.lever.co/acme/3c3c/apply", "company": "Acme"},
    )
    (board,) = JobBoards(db).boards()
    assert res.status_code == 303
    assert res.headers["location"] == f"/jobs?boards=1#board-{board.id}"
    page = client.get("/jobs?boards=1").text
    assert "Watching 1 careers board" in page and "waiting for its first check" in page
    assert 'href="https://jobs.lever.co/acme"' in page and ">Acme<" in page

    again = client.post("/jobs/boards", data={"url": "jobs.lever.co/acme"})
    assert again.status_code == 400 and "already watching Acme" in again.text

    JobBoards(db).record_check(
        board.id, now=datetime.now(timezone.utc), open_count=40, match_count=6, new=2
    )
    page = client.get("/jobs").text
    assert "40 open · 6 fit you · 2 new" in page
    JobBoards(db).record_check(
        board.id, now=datetime.now(timezone.utc), error="Lever answered 503."
    )
    assert "Lever answered 503." in client.get("/jobs").text

    cross = client.post(
        f"/jobs/boards/{board.id}",
        data={"do": "remove"},
        headers={"Origin": "https://evil.example"},
    )
    assert cross.status_code == 403
    assert client.post(f"/jobs/boards/{board.id}", data={"do": "x"}).status_code == 400
    res = client.post(f"/jobs/boards/{board.id}", data={"do": "remove"})
    assert res.status_code == 303 and JobBoards(db).boards() == []
    assert client.post("/jobs/boards/nope", data={"do": "remove"}).status_code == 404


def test_expired_jobs_show_why_without_un_skip(db, client):
    store = JobPostings(db)
    posting = store.add(
        NewPosting(GREENHOUSE, "acme:1", "https://x.io/1", "Backend Engineer", "Acme")
    )
    store.expire(GREENHOUSE, [], prefix="acme:", reason="No longer on Acme's board")
    page = client.get("/jobs?tab=skipped").text
    assert f'id="job-{posting.id}"' in page and "No longer on Acme&#39;s board" in page
    assert "Un-skip" not in page


# --- the CLI ---------------------------------------------------------------------- #
def test_jobs_watch_boards_and_unwatch(db, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DAILY_AGENT_DB_PATH", db)
    cli.get_settings.cache_clear()
    run = CliRunner().invoke
    try:
        empty = run(cli.app, ["jobs", "boards"])
        added = run(
            cli.app,
            ["jobs", "watch", "https://jobs.ashbyhq.com/acme", "--company", "Acme"],
        )
        bad = run(cli.app, ["jobs", "watch", "https://acme.com/careers"])
        listed = run(cli.app, ["jobs", "boards"])
        removed = run(cli.app, ["jobs", "unwatch", "jobs.ashbyhq.com/acme/123"])
        missing = run(cli.app, ["jobs", "unwatch", "jobs.ashbyhq.com/acme"])
    finally:
        cli.get_settings.cache_clear()
    assert "No boards watched yet" in empty.output
    assert added.exit_code == 0, added.output
    assert "Watching Acme's Ashby board (https://jobs.ashbyhq.com/acme)" in added.output
    assert bad.exit_code == 2 and "Greenhouse, Lever or Ashby" in bad.output
    assert "Acme [Ashby]" in listed.output and "not checked yet" in listed.output
    assert removed.exit_code == 0 and "Stopped watching Acme's Ashby board" in (
        removed.output
    )
    assert missing.exit_code == 1 and JobBoards(db).boards() == []
