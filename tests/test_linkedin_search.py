"""LinkedIn jobs from LinkedIn's public guest search (#257): queries from the
job profile, rotation, paging, the prefilter and dedup, reading jobs in full,
pacing, stopping on a 429 / challenge, and the wiring. Offline: the search
and job pages are saved fixtures in tests/fixtures/linkedin (or cards built
in the same markup); LinkedIn is an httpx.MockTransport; tmp_path SQLite (or
Postgres in CI)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from daily_agent import cli
from daily_agent.config import Settings
from daily_agent.feed.job_postings import (
    EASY_APPLY,
    EXTERNAL,
    JobPostings,
    NewPosting,
    SourceStopped,
)
from daily_agent.feed.job_profile import JobProfile, Profile
from daily_agent.feed.job_sync import JobSync
from daily_agent.sources.curl_transport import CurlTransport
from daily_agent.sources.linkedin_alerts import (
    LinkedInAlerts,
    job_id_of,
    parse_guest_page,
)
from daily_agent.sources.linkedin_search import (
    NAME,
    SEARCH_URL,
    STOPPED,
    STOPPED_WAIT,
    LinkedInSearch,
    Query,
    keywords_for,
    parse_search_page,
    queries,
)

FIXTURES = Path(__file__).parent / "fixtures" / "linkedin"
NOW = datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc)
PROFILE = {
    "roles": "Software Engineer, Backend Engineer, SDE2, SDE1, Golang Developer, "
    "Node Developer, Developer, AI Engineer, LLM/GenAI Engineer",
    "locations": "Bengaluru, Gurugram, Mumbai, Bangalore",
    "remote_ok": "1",
    "avoid": "Frontend",
}


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def card(
    job: str,
    title: str,
    company: str = "Acme",
    location: str = "Bengaluru, Karnataka, India",
    ago: str = "3 hours ago",
) -> str:
    """One result, in the guest search's markup."""
    return f"""<li><div class="base-card base-card--link base-search-card
      job-search-card" data-entity-urn="urn:li:jobPosting:{job}">
      <a class="base-card__full-link" href="https://in.linkedin.com/jobs/view/x-{job}?position=1">
      <span class="sr-only">{title}</span></a>
      <div class="base-search-card__info">
      <h3 class="base-search-card__title">{title}</h3>
      <h4 class="base-search-card__subtitle"><a class="hidden-nested-link"
        href="https://in.linkedin.com/company/acme">{company}</a></h4>
      <div class="base-search-card__metadata">
      <span class="job-search-card__location">{location}</span>
      <time class="job-search-card__listdate" datetime="2026-12-05">{ago}</time>
      </div></div></div></li>"""


def page(*cards: str) -> str:
    return "<!DOCTYPE html>" + "".join(cards)


def full_page(prefix: str, title: str = "Backend Engineer") -> str:
    """Ten fitting results: a full page, so the next one is asked for."""
    return page(
        *(card(f"{prefix}{i:02d}", title, f"Co {prefix}{i}") for i in range(10))
    )


class FakeLinkedIn:
    """LinkedIn's guest endpoints. ``searches`` maps (keywords, location,
    start) to (status, body); ``jobs`` maps a job id to (status, body); a
    job not listed gets the on-site guest page."""

    def __init__(self, searches=None, jobs=None) -> None:
        self.searches = searches or {}
        self.jobs = jobs or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        headers = {"set-cookie": "bcookie=v2; Path=/; Domain=.linkedin.com"}
        if request.url.path.endswith("/search"):
            q = request.url.params
            key = (q["keywords"], q["location"], int(q["start"]))
            status, body = self.searches.get(key, (200, ""))
        else:
            job = job_id_of(str(request.url)) or request.url.path.rsplit("/", 1)[1]
            status, body = self.jobs.get(job, (200, fixture("guest_onsite.html")))
        if status in (301, 302, 303):
            headers["location"] = body
            body = ""
        return httpx.Response(status, text=body, headers=headers)

    @property
    def asked(self) -> list[str]:
        """Each request: "search <keywords> @ <location> +<start>" or the job id."""
        out = []
        for r in self.requests:
            if r.url.path.endswith("/search"):
                q = r.url.params
                out.append(f"search {q['keywords']} @ {q['location']} +{q['start']}")
            else:
                out.append(job_id_of(str(r.url)) or r.url.path.rsplit("/", 1)[1])
        return out


def source(db, linkedin, *, sleeps=None, clock=lambda: NOW, **kw) -> LinkedInSearch:
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return LinkedInSearch(
        db,
        transport=httpx.MockTransport(linkedin),
        sleep=sleep,
        pause=lambda: 5.0,
        clock=clock,
        **kw,
    )


@pytest.fixture
def db(tmp_path) -> str:
    path = str(tmp_path / "jobs.db")
    JobProfile(path).save(PROFILE)
    return path


def _profile() -> Profile:
    """``PROFILE`` as the store would hold it."""
    return Profile(
        roles=[r.strip() for r in PROFILE["roles"].split(",")],
        locations=[c.strip() for c in PROFILE["locations"].split(",")],
        remote_ok=True,
        avoid=["Frontend"],
    )


def one_query(db: str, **profile) -> None:
    """A profile with one search: Backend Engineer in Bengaluru."""
    JobProfile(db).save(
        {"roles": "Backend Engineer", "locations": "Bengaluru", **profile}
    )


# --- the search page and the queries ------------------------------------------------- #
def test_a_search_page_parses_into_cards():
    cards = parse_search_page(fixture("guest_search.html"))
    assert len(cards) == 10 and len({c.job_id for c in cards}) == 10
    first = cards[0]
    assert first.job_id == "4498567497"
    assert first.title == "Software Engineer II"
    assert first.company == "Snapmint"
    assert first.location == "Bangalore Urban, Karnataka, India"
    assert (first.posted, first.listed_on) == ("22 hours ago", "2026-12-04")
    # Its public page, without the tracking params.
    assert first.link == (
        "https://in.linkedin.com/jobs/view/software-engineer-ii-at-snapmint-4498567497"
    )
    assert cards[2].company == "Rohde & Schwarz"  # entities decoded
    assert parse_search_page("") == [] and parse_search_page("<html></html>") == []


def test_a_card_without_its_urn_takes_the_id_from_its_link():
    markup = card("4111111111", "Backend Engineer").replace(
        'data-entity-urn="urn:li:jobPosting:4111111111"', ""
    )
    assert [c.job_id for c in parse_search_page(markup)] == ["4111111111"]


def test_the_public_job_page_reads_like_the_guest_page():
    job = parse_guest_page(fixture("guest_view.html"))
    assert (job.title, job.company) == ("Software Engineer II", "Snapmint")
    assert job.location == "Bangalore Urban, Karnataka, India"
    assert job.posted == "23 hours ago" and job.apply_kind == EASY_APPLY
    assert "Seniority level: Associate" in job.description
    assert len(job.description) > 1000


def test_roles_become_search_keywords():
    assert keywords_for("LLM/GenAI Engineer") == ["LLM Engineer", "GenAI Engineer"]
    assert keywords_for("Backend / Platform Engineer") == [
        "Backend Engineer",
        "Platform Engineer",
    ]
    assert keywords_for("SDE-2 (Backend)") == ["SDE-2"]
    assert keywords_for("  ") == []


def test_queries_come_from_the_profile_once_each():
    found = queries(_profile())
    terms = list(dict.fromkeys(q.keywords for q in found))
    # SDE2 / SDE1 are Software Engineer; "Developer" alone isn't searched.
    assert terms == [
        "Software Engineer",
        "Backend Engineer",
        "Golang Developer",
        "Node Developer",
        "AI Engineer",
        "LLM Engineer",
        "GenAI Engineer",
    ]
    places = list(dict.fromkeys((q.place, q.remote) for q in found))
    # Bangalore is Bengaluru; remote is searched across India.
    assert places == [
        ("Bengaluru", False),
        ("Gurugram", False),
        ("Mumbai", False),
        ("India", True),
    ]
    assert len(found) == 7 * 4
    remote = Query("Backend Engineer", "India", remote=True).params(10)
    assert remote == {
        "keywords": "Backend Engineer",
        "location": "India",
        "f_TPR": "r86400",
        "f_E": "3,4",
        "f_WT": "2",
        "start": "10",
    }
    assert "f_WT" not in Query("Backend Engineer", "Mumbai").params()


def test_the_plainest_spelling_is_searched_whatever_the_order():
    found = queries(Profile(roles=["SDE2", "Software Engineer", "SDE1"]))
    assert [(q.keywords, q.place, q.remote) for q in found] == [
        ("Software Engineer", "India", False)  # no cities or remote: all India
    ]
    assert queries(Profile(roles=["Developer"], locations=["Pune"])) == []
    # "Remote" isn't a place to search; remote_ok decides remote.
    remote = queries(Profile(roles=["Backend Engineer"], locations=["Remote"]))
    assert [(q.place, q.remote) for q in remote] == [("India", False)]


def test_each_check_runs_the_next_few_queries_in_turn(db):
    every = queries(_profile())
    search = source(db, FakeLinkedIn(), per_check=4)
    hours = search.every
    picks = [search.pick(every, NOW + n * hours) for n in range(7)]
    assert all(len(p) == 4 for p in picks)
    ran = [q for p in picks for q in p]
    assert sorted(ran, key=every.index) == every  # all 28, once each
    # The turn comes from the time, so a restart carries on where it was.
    again = source(db, FakeLinkedIn(), per_check=4)
    assert again.pick(every, NOW + 3 * hours) == picks[3]
    assert search.pick(every[:3], NOW) == every[:3]


# --- finding ---------------------------------------------------------------------- #
def test_find_searches_filters_dedups_and_reads_jobs_in_full(db):
    one_query(db)
    JobPostings(db).add(
        NewPosting(
            source="linkedin",  # from the email alerts
            external_id="4000000003",
            url="https://www.linkedin.com/jobs/view/4000000003/",
            title="Backend Engineer",
            company="Known Co",
            location="Bengaluru",
        ),
        now=NOW,
    )
    linkedin = FakeLinkedIn(
        searches={
            ("Backend Engineer", "Bengaluru", 0): (
                200,
                page(
                    card("4000000001", "Backend Engineer II", ago="5 hours ago"),
                    card("4000000002", "Senior Backend Developer", "Globex"),
                    card("4000000003", "Backend Engineer", "Known Co"),
                    card("4000000004", "Frontend Engineer"),  # avoided
                    card("4000000005", "Data Analyst"),  # not a role
                    card("4000000006", "Backend Engineer", location="Pune, India"),
                    card("4000000001", "Backend Engineer II"),  # repeated
                ),
            ),
        },
        jobs={"4000000002": (200, fixture("guest_offsite.html"))},
    )
    sleeps: list[float] = []
    search = source(db, linkedin, sleeps=sleeps)
    found = asyncio.run(search.find(since=None))
    # A short page is the last; only the two new, fitting jobs are read.
    assert linkedin.asked == [
        "search Backend Engineer @ Bengaluru +0",
        "4000000002",  # posted most recently: read first
        "4000000001",
    ]
    assert sleeps == [5.0, 5.0]  # a pause before every request but the first
    # Each job is read from its card's link, as a browser would open it.
    assert (
        str(linkedin.requests[1].url)
        == "https://in.linkedin.com/jobs/view/x-4000000002"
    )
    for request in linkedin.requests:
        assert "cookie" not in request.headers  # never sent back
        assert "Chrome/" in request.headers["user-agent"]
    by_id = {p.external_id: p for p in found}
    assert list(by_id) == ["4000000002", "4000000001"]
    globex = by_id["4000000002"]
    assert globex.source == "linkedin"
    assert globex.url == "https://www.linkedin.com/jobs/view/4000000002/"
    assert (globex.title, globex.company) == ("Senior Backend Developer", "Globex")
    assert globex.location == "Bengaluru, Karnataka, India"
    assert globex.apply_kind == EXTERNAL
    assert globex.apply_url.startswith("https://careers.globex.com/jobs/98765")
    assert "Globex moves money" in globex.description
    assert globex.posted_at == NOW - timedelta(hours=3)
    assert by_id["4000000001"].apply_kind == EASY_APPLY
    assert by_id["4000000001"].posted_at == NOW - timedelta(hours=5)
    run = search.last_run
    assert (run.listed, run.unfit, run.known, run.read) == (6, 3, 1, 2)
    assert "1 search(es), 1 page(s), 6 job(s)" in run.summary()


def test_by_default_requests_go_through_curl_like_a_browser(db, monkeypatch):
    """LinkedIn refuses Python's own HTTP stack, so the requests go through
    the system's curl, with Chrome's User-Agent and no cookies."""
    from daily_agent.sources import curl_transport

    ran: list[tuple[str, ...]] = []

    class Done:
        returncode = 0

        def __init__(self, out: bytes) -> None:
            self.out = out

        async def communicate(self, data=None):
            return self.out, b""

    async def fake_curl(*command, **kw):
        ran.append(command)
        url = command[command.index("--url") + 1]
        body = (
            page(card("4000000001", "Backend Engineer"))
            if "/search?" in url
            else fixture("guest_offsite.html")
        )
        head = "HTTP/2 200 \r\ncontent-type: text/html; charset=utf-8\r\n"
        return Done(f"{head}set-cookie: bcookie=v2\r\n\r\n{body}".encode())

    monkeypatch.setattr(curl_transport.asyncio, "create_subprocess_exec", fake_curl)
    one_query(db)
    search = LinkedInSearch(db, sleep=lambda s: asyncio.sleep(0), clock=lambda: NOW)
    assert isinstance(search.transport, CurlTransport)
    (found,) = asyncio.run(search.find(since=None))
    assert found.external_id == "4000000001" and found.apply_kind == EXTERNAL
    search_url = ran[0][ran[0].index("--url") + 1]
    assert search_url.startswith(SEARCH_URL + "?keywords=Backend+Engineer")
    assert ran[1][-1] == "https://in.linkedin.com/jobs/view/x-4000000001"  # the card's
    for command in ran:
        headers = [command[i + 1] for i, a in enumerate(command) if a == "--header"]
        assert any(h.startswith("User-Agent: Mozilla/5.0") for h in headers)
        assert not any(h.lower().startswith("cookie") for h in headers)


def test_full_pages_are_followed_up_to_the_cap_and_known_pages_end_it(db):
    one_query(db)
    linkedin = FakeLinkedIn(
        searches={
            ("Backend Engineer", "Bengaluru", 0): (200, full_page("40000001")),
            ("Backend Engineer", "Bengaluru", 10): (200, full_page("40000002")),
            ("Backend Engineer", "Bengaluru", 20): (200, full_page("40000003")),
        }
    )
    found = asyncio.run(source(db, linkedin, pages=2, max_new=40).find(since=None))
    searched = [a for a in linkedin.asked if a.startswith("search")]
    assert searched == [
        "search Backend Engineer @ Bengaluru +0",
        "search Backend Engineer @ Bengaluru +10",  # not +20: two pages a search
    ]
    assert len(found) == 20
    store = JobPostings(db)
    for posting in found:
        store.add(posting, now=NOW)
    # Next time the first page holds only known jobs, so the search ends there.
    linkedin.requests.clear()
    assert asyncio.run(source(db, linkedin, pages=2).find(since=None)) == []
    assert linkedin.asked == ["search Backend Engineer @ Bengaluru +0"]


def test_new_jobs_are_capped_per_check(db):
    one_query(db)
    linkedin = FakeLinkedIn(
        searches={
            ("Backend Engineer", "Bengaluru", 0): (200, full_page("40000001")),
            ("Backend Engineer", "Bengaluru", 10): (200, full_page("40000002")),
        }
    )
    found = asyncio.run(source(db, linkedin, max_new=3).find(since=None))
    assert len(found) == 3
    # Enough were waiting after the first page, so no second page was asked for.
    assert linkedin.asked[0] == "search Backend Engineer @ Bengaluru +0"
    assert len(linkedin.asked) == 1 + 3


def test_a_profile_without_roles_searches_nothing(tmp_path):
    db = str(tmp_path / "empty.db")
    linkedin = FakeLinkedIn()
    assert asyncio.run(source(db, linkedin).find(since=None)) == []
    assert linkedin.requests == []


# --- stopping ------------------------------------------------------------------------ #
@pytest.mark.parametrize(
    "reply, why",
    [
        ((429, "Too many requests"), "LinkedIn said 429"),
        ((999, ""), "LinkedIn said 999"),
        ((302, "https://www.linkedin.com/authwall?trk=x"), "LinkedIn asked to sign in"),
        ((200, fixture("guest_challenge.html")), "LinkedIn showed a challenge page"),
    ],
)
def test_being_refused_while_searching_stops_the_check(db, reply, why):
    one_query(db)
    linkedin = FakeLinkedIn(searches={("Backend Engineer", "Bengaluru", 0): reply})
    with pytest.raises(SourceStopped) as stopped:
        asyncio.run(source(db, linkedin).find(since=None))
    assert str(stopped.value) == f"{STOPPED}: {why}"
    assert stopped.value.found == []
    assert len(linkedin.requests) == 1


def test_a_stop_keeps_what_was_read_records_it_and_waits(db):
    one_query(db)
    linkedin = FakeLinkedIn(
        searches={("Backend Engineer", "Bengaluru", 0): (200, full_page("40000001"))},
        jobs={"4000000102": (429, "Too many requests")},
    )
    search = source(db, linkedin)
    sync = JobSync(
        db, [search], score=None, today=lambda: NOW.date(), clock=lambda: NOW
    )
    report = asyncio.run(sync.find())
    # Two read in full before the 429; nothing after it.
    read = [a for a in linkedin.asked if not a.startswith("search")]
    assert read == ["4000000100", "4000000101", "4000000102"]
    assert report.queued == 2
    assert report.errors == [f"{NAME}: {STOPPED}: LinkedIn said 429"]
    stored = JobPostings(db).by_state("new")
    assert sorted(p.external_id for p in stored) == ["4000000100", "4000000101"]
    assert all(p.source == "linkedin" for p in stored)
    state = JobPostings(db).source_state(NAME)
    assert state.last_error == f"{STOPPED}: LinkedIn said 429"
    assert state.last_found == 2 and state.last_ok_at is None
    assert JobPostings(db).source_state("linkedin") is None  # the alerts' own
    # The next check waits STOPPED_WAIT, not the usual interval.
    assert search.interval == STOPPED_WAIT
    later = JobSync(
        db,
        [search],
        score=None,
        today=lambda: NOW.date(),
        clock=lambda: NOW + timedelta(hours=3),
    )
    assert asyncio.run(later.find()).checked == 0


def test_no_connection_is_tried_again_at_the_usual_time(db):
    one_query(db)

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    search = source(db, offline)
    sync = JobSync(
        db, [search], score=None, today=lambda: NOW.date(), clock=lambda: NOW
    )
    report = asyncio.run(sync.find())
    assert report.errors == [f"{NAME}: couldn't reach LinkedIn (ConnectError)"]
    assert search.interval == search.every


# --- alongside the email alerts, and the wiring ------------------------------------- #
class NoMail:
    async def search(self, query, *, since=None, limit=50):
        return []


def test_the_search_and_the_alerts_keep_separate_checks(db):
    one_query(db)
    linkedin = FakeLinkedIn(
        searches={
            ("Backend Engineer", "Bengaluru", 0): (
                200,
                page(card("4000000001", "Backend Engineer")),
            )
        }
    )
    alerts = LinkedInAlerts(NoMail(), JobPostings(db), clock=lambda: NOW)
    search = source(db, linkedin)
    sync = JobSync(
        db, [alerts, search], score=None, today=lambda: NOW.date(), clock=lambda: NOW
    )
    assert asyncio.run(sync.find()).queued == 1
    store = JobPostings(db)
    assert {s.name for s in store.source_states()} == {"linkedin", NAME}
    assert store.counts_by_source() == {"linkedin": 1}
    assert alerts.interval != search.interval  # 30 minutes vs 2.5 hours


def test_the_search_is_wired_only_where_claude_runs(db, monkeypatch):
    plain = Settings(_env_file=None, db_path=db, linkedin_search_hours=3)

    def names() -> list[str]:
        return [s.name for s in cli._job_sync(plain, "claude-code:x").sources]

    monkeypatch.setattr(cli, "claude_available", lambda: False)
    assert NAME not in names()  # the server
    monkeypatch.setattr(cli, "claude_available", lambda: True)
    (found,) = [
        s for s in cli._job_sync(plain, "claude-code:x").sources if s.name == NAME
    ]
    assert isinstance(found, LinkedInSearch)
    assert found.every == timedelta(hours=3)
    assert (found.per_check, found.pages, found.max_new) == (3, 1, 15)
    off = Settings(_env_file=None, db_path=db, linkedin_search=False)
    assert NAME not in [s.name for s in cli._job_sync(off, "claude-code:x").sources]
