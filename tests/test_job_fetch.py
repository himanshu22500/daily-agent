"""Reading a pasted job link (#242): Workday's CXS JSON, Greenhouse / Lever /
Ashby APIs, a page's JobPosting JSON-LD, else its text; and the /jobs POST
that uses it. Offline: httpx.MockTransport and a fake fetcher."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from starlette.testclient import TestClient

from daily_agent.feed.job_fetch import FetchedJob, _workday_api, fetch_job, page_job
from daily_agent.feed.job_postings import NEW, READY, JobPostings, NewPosting
from daily_agent.web.app import create_app

WORKDAY_LINK = (
    "https://morningstar.wd5.myworkdayjobs.com/en-US/morningstar/job/Mumbai/"
    "Software-Engineer_REQ-059223-1"
)
WORKDAY_API = (
    "https://morningstar.wd5.myworkdayjobs.com/wday/cxs/morningstar/morningstar/"
    "job/Mumbai/Software-Engineer_REQ-059223-1"
)


def fetch(url: str, handler) -> FetchedJob | None:
    return asyncio.run(fetch_job(url, transport=httpx.MockTransport(handler)))


def test_workday_links_map_to_the_cxs_api():
    assert _workday_api(WORKDAY_LINK) == (WORKDAY_API, "morningstar")
    bare = WORKDAY_LINK.replace("/en-US", "")
    assert _workday_api(bare) == (WORKDAY_API, "morningstar")
    assert _workday_api("https://morningstar.wd5.myworkdayjobs.com/morningstar") is None
    assert _workday_api("https://example.com/morningstar/job/x/y") is None


def test_workday_jobs_are_read_from_their_json():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert str(request.url) == WORKDAY_API
        return httpx.Response(
            200,
            json={
                "jobPostingInfo": {
                    "title": "Software Engineer",
                    "location": "Mumbai",
                    "timeType": "Full time",
                    "jobDescription": "<p>Build things.</p><ul><li>Python</li></ul>",
                    "externalUrl": WORKDAY_LINK,
                },
            },
        )

    found = fetch(WORKDAY_LINK, handler)
    assert found == FetchedJob(
        title="Software Engineer",
        company="Morningstar",  # the tenant, when no hiring organization
        location="Mumbai",
        description="Full time\n\nBuild things.\n- Python",
    )
    assert seen[0].headers["accept"] == "application/json"
    assert "Mozilla" in seen[0].headers["user-agent"]

    def named(request):
        return httpx.Response(
            200,
            json={
                "hiringOrganization": {"name": "Morningstar, Inc."},
                "jobPostingInfo": {"title": "SDE", "location": "Mumbai"},
            },
        )

    assert fetch(WORKDAY_LINK, named).company == "Morningstar, Inc."

    def entity(request):  # what Morningstar's really says
        return httpx.Response(
            200,
            json={
                "hiringOrganization": {
                    "name": "I10_MstarIndiaPvtLtd Morningstar India Private Ltd. "
                    "(Delhi) Legal Entity"
                },
                "jobPostingInfo": {"title": "SDE", "location": "Mumbai"},
            },
        )

    assert fetch(WORKDAY_LINK, entity).company == "Morningstar"


def test_greenhouse_and_lever_jobs_use_their_apis():
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://boards-api.greenhouse.io/v1/boards/acme/jobs/42":
            return httpx.Response(
                200,
                json={
                    "id": 42,
                    "title": "Backend Engineer",
                    "company_name": "Acme Corp",
                    "location": {"name": "Bengaluru"},
                    "content": "&lt;p&gt;Go and Postgres&lt;/p&gt;",
                },
            )
        if url == "https://api.lever.co/v0/postings/acme-labs/abc-1?mode=json":
            return httpx.Response(
                200,
                json={
                    "id": "abc-1",
                    "text": "SDE-2",
                    "categories": {"location": "Pune"},
                    "descriptionPlain": "Node.js",
                },
            )
        return httpx.Response(404)

    gh = fetch("https://job-boards.greenhouse.io/acme/jobs/42", handler)
    assert gh == FetchedJob(
        "Backend Engineer", "Acme Corp", "Bengaluru", "Go and Postgres"
    )
    lever = fetch("https://jobs.lever.co/acme-labs/abc-1", handler)
    assert lever == FetchedJob("SDE-2", "Acme Labs", "Pune", "Node.js")


def test_ashby_jobs_are_found_on_their_board():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.ashbyhq.com"
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {"id": "other", "title": "Designer"},
                    {
                        "id": "j-7",
                        "title": "Data Engineer",
                        "location": "Remote",
                        "descriptionPlain": "Spark",
                    },
                ]
            },
        )

    found = fetch("https://jobs.ashbyhq.com/acme/j-7", handler)
    assert (found.title, found.company, found.location) == (
        "Data Engineer",
        "Acme",
        "Remote",
    )
    assert found.description == "Spark"


LD_PAGE = """<html><head><title>Careers</title>
<meta property="og:site_name" content="Acme Careers">
<script type="application/ld+json">{"@context": "https://schema.org",
 "@graph": [{"@type": "WebSite"}, {"@type": "JobPosting",
 "title": "Staff Engineer &amp; Lead",
 "hiringOrganization": {"@type": "Organization", "name": "Acme"},
 "jobLocation": [{"@type": "Place", "address": {"addressLocality": "Bengaluru",
   "addressRegion": "KA", "addressCountry": {"name": "IN"}}}],
 "description": "&lt;p&gt;Lead the platform team.&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Kafka&lt;/li&gt;&lt;/ul&gt;"}]}
</script></head><body>Apply</body></html>"""


def test_pages_are_read_from_their_job_posting_json_ld():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=LD_PAGE, headers={"content-type": "text/html; charset=utf-8"}
        )

    found = fetch("https://careers.acme.com/jobs/1", handler)
    assert found == FetchedJob(
        title="Staff Engineer & Lead",
        company="Acme",
        location="Bengaluru, KA, IN",
        description="Lead the platform team.\n- Kafka",
    )


def test_a_page_without_job_data_gives_its_text_only_when_sensibly_sized():
    body = "<p>" + "We build payment rails for India. " * 20 + "</p>"
    page = (
        "<html><head><title>SDE-2 | Acme</title>"
        '<meta property="og:site_name" content="Acme"></head>'
        f"<body><script>var x = 1;</script>{body}</body></html>"
    )
    found = page_job(page)
    assert (found.title, found.company) == ("SDE-2 | Acme", "Acme")
    assert found.description.startswith("We build payment rails") and "var x" not in (
        found.description
    )
    assert page_job("<html><title>Jobs</title><body>Loading…</body></html>") is None


def test_unreadable_links_give_nothing():
    assert fetch("https://example.com/job", lambda r: httpx.Response(500)) is None
    assert (
        fetch(
            "https://example.com/job.pdf",
            lambda r: httpx.Response(
                200, content=b"%PDF", headers={"content-type": "application/pdf"}
            ),
        )
        is None
    )

    def broken(request):
        raise httpx.ConnectTimeout("slow")

    assert fetch("https://example.com/job", broken) is None
    # A Workday reply that isn't a job falls back to the page, then gives up.
    assert fetch(WORKDAY_LINK, lambda r: httpx.Response(200, json=[])) is None


def test_private_addresses_are_not_fetched():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, text=LD_PAGE, headers={"content-type": "text/html"})

    for url in (
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8000/",
        "http://localhost/",
        "http://[::1]/",
        "http://10.0.0.5/job",
    ):
        assert fetch(url, handler) is None
    assert calls == []

    def redirect(request):
        if request.url.host == "careers.acme.com":
            return httpx.Response(302, headers={"location": "http://192.168.1.1/"})
        calls.append(request)
        return httpx.Response(200, text=LD_PAGE)

    assert fetch("https://careers.acme.com/jobs/1", redirect) is None
    assert calls == []


# --- the /jobs POST ------------------------------------------------------------------ #
@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "jobs.db")


def app_with(db, fetched: FetchedJob | None, seen: list[str]) -> TestClient:
    async def fetcher(url: str):
        seen.append(url)
        return fetched

    return TestClient(create_app(db, job_fetcher=fetcher), follow_redirects=False)


def test_a_pasted_link_is_read_approved_and_typed_values_win(db):
    seen: list[str] = []
    client = app_with(
        db,
        FetchedJob("Software Engineer", "Morningstar", "Mumbai", "Build things."),
        seen,
    )
    res = client.post("/jobs", data={"url": WORKDAY_LINK, "title": "", "company": ""})
    assert res.status_code == 303 and seen == [WORKDAY_LINK]
    store = JobPostings(db)
    (posting,) = store.by_state(READY)  # approved: Ready to apply (#283)
    assert res.headers["location"] == f"/jobs?tab=ready#job-{posting.id}"
    assert (posting.title, posting.company, posting.location) == (
        "Software Engineer",
        "Morningstar",
        "Mumbai",
    )
    assert posting.description == "Build things." and posting.url == WORKDAY_LINK

    res = client.post(
        "/jobs",
        data={
            "url": "https://careers.acme.com/2",
            "title": "Platform Engineer",
            "location": "Pune",
        },
    )
    other = store.get(res.headers["location"].rsplit("#job-", 1)[1])
    assert (other.title, other.company, other.location) == (
        "Platform Engineer",  # typed
        "Morningstar",  # read
        "Pune",  # typed
    )
    assert other.state == READY


def test_a_duplicate_paste_leaves_the_job_as_it_is(db):
    store = JobPostings(db)
    there = store.add(
        NewPosting(
            source="greenhouse",
            external_id="acme:1",
            url="https://job-boards.greenhouse.io/acme/jobs/1",
            title="Software Engineer",
            company="Morningstar",
            location="Mumbai",
        )
    )
    client = app_with(db, FetchedJob("Software Engineer", "Morningstar", "Mumbai"), [])
    res = client.post("/jobs", data={"url": WORKDAY_LINK})
    assert res.headers["location"] == f"/jobs?tab=matches#job-{there.id}"
    assert store.get(there.id).state == NEW and len(store.by_state(READY)) == 0


def test_an_unreadable_link_asks_for_the_title_and_company(db):
    client = app_with(db, None, [])
    res = client.post("/jobs", data={"url": "https://example.com/job/1"})
    assert res.status_code == 400
    assert "Type its title and company" in res.text
    assert 'value="https://example.com/job/1"' in res.text
    # Part of it was read: what was read is put in the form to finish.
    client = app_with(db, FetchedJob(title="SDE-2", description="JD text"), [])
    res = client.post("/jobs", data={"url": "https://example.com/job/1"})
    assert res.status_code == 400 and 'value="SDE-2"' in res.text
    assert "JD text" in res.text
    # Typed by hand, nothing needs reading.
    seen: list[str] = []
    client = app_with(db, None, seen)
    res = client.post(
        "/jobs",
        data={
            "url": "https://example.com/job/1",
            "title": "SDE-2",
            "company": "Acme",
            "description": json.dumps("all of it"),
        },
    )
    assert res.status_code == 303 and seen == []
