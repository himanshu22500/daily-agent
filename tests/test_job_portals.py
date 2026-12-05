"""Naukri and Instahyre from the logged-in session (#236): reading each site's
answers, telling a sign-out or a refusal apart, the two sources against a fake
browser (lists, the profile pre-filter, known jobs, the read cap, closed jobs,
stops), Naukri's keyword searches (#256), the day's wait after a stop, and the
CLI wiring. Offline: the answers below are shaped like the sites' real ones
(seen on 2026-12-04) with made-up values; ``fixtures/naukri/search.json`` is a
real search answer (2026-12-05) cut down, with made-up company names;
tmp_path SQLite (or Postgres in CI)."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from daily_agent import cli
from daily_agent.feed.job_postings import (
    ATS,
    EXTERNAL,
    UNKNOWN,
    JobPostings,
    NewPosting,
)
from daily_agent.feed.job_profile import JobProfile, Profile
from daily_agent.feed.job_sync import JobSync
from daily_agent.sources import job_portals
from daily_agent.sources.job_portals import (
    INSTAHYRE,
    INSTAHYRE_JOB_API,
    NAUKRI,
    NAUKRI_RECOM_API,
    NAUKRI_RECOMMENDED,
    NAUKRI_SEARCH_CAPTURE,
    STOPPED_WAIT,
    Fetched,
    InstahyreSource,
    Loaded,
    NaukriSearch,
    NaukriSource,
    PortalStopped,
    fetch_stop,
    instahyre_full,
    instahyre_jobs,
    instahyre_listed,
    naukri_closed,
    naukri_clusters,
    naukri_full,
    naukri_jobs,
    naukri_listed,
    naukri_searches,
    naukri_turn,
    ordinary_user_agent,
    page_stop,
    portal_sources,
    stopped,
)

NOW = datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 4)
SEARCH_ANSWER = json.loads(
    (Path(__file__).parent / "fixtures" / "naukri" / "search.json").read_text()
)


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "portals.db")


# --- answers shaped like the sites' own ---------------------------------------- #
def n_job(job_id, title, company, *, days_ago=1, place="Bengaluru", apply=False):
    created = NOW - timedelta(days=days_ago)
    return {
        "title": title,
        "jobId": job_id,
        "companyName": company,
        "footerPlaceholderLabel": f"{days_ago} Days Ago",
        "tagsAndSkills": "Python,Django,AWS",
        "placeholders": [
            {"type": "experience", "label": "3-6 Yrs"},
            {"type": "salary", "label": "Not disclosed"},
            {"type": "location", "label": place},
        ],
        "jdURL": f"/job-listings-{title.lower().replace(' ', '-')}-{job_id}",
        "jobDescription": "Build <b>backend</b> services.<br><br>Own the APIs.",
        "createdDate": int(created.timestamp() * 1000),
        "companyApplyJob": apply,
    }


def recom(*jobs, clusters=("preference", "profile")):
    return {
        "noOfJobs": len(jobs),
        "jobDetails": list(jobs),
        "isLoggedIn": True,
        "recommendedClusters": [
            {"clusterId": c, "clusterTitle": c.title(), "jobCount": 1} for c in clusters
        ],
        "listingTitle": "Recommended Jobs",
    }


def n_detail(
    job_id, *, apply_url="", title="Senior Backend Engineer", company="Acme Corp"
):
    details = {
        "jobId": job_id,
        "title": title,
        "companyDetail": {"name": company, "details": "<p>About Acme</p>"},
        "description": "<p>We build <strong>payments</strong>.</p><ul><li>Python</li>"
        "<li>Postgres</li></ul>",
        "locations": [{"label": "Bengaluru"}, {"label": "Remote"}],
        "minimumExperience": 4,
        "maximumExperience": 8,
        "salaryDetail": {"label": "25-35 Lacs P.A."},
        "employmentType": "Full Time, Permanent",
        "roleCategory": "Software Development",
        "keySkills": {
            "other": [{"label": "Python", "id": "1"}, {"label": "AWS", "id": "2"}],
            "preferred": [{"label": "Kafka", "id": "3"}],
        },
        "createdDate": "2026-12-01 10:00:00",
    }
    if apply_url:
        details["applyRedirectUrl"] = apply_url
    return {"loggedIn": True, "jobDetails": details}


def i_item(job_id, title, company, *, strong=False, active=True, places="Bangalore"):
    return {
        "id": f"9{job_id}",
        "is_active": True,
        "is_strong_match": strong,
        "employer": {
            "company_name": company,
            "instahyre_note": f"{company} makes things.",
        },
        "job": {
            "id": job_id,
            "title": title,
            "hiring_company_name": company,
            "opportunity_url": f"/job-{job_id}-{title.lower().replace(' ', '-')}/",
            "locations": places,
            "keywords": ["Python", "Go"],
            "is_active": active,
        },
    }


def matching(*items, next_page=None):
    return {
        "meta": {
            "offset": 0,
            "limit": 30,
            "total_count": len(items),
            "next": next_page,
        },
        "objects": list(items),
    }


def i_detail(job_id, *, active=True):
    return {
        "id": job_id,
        "title": "Backend Engineer",
        "is_active": active,
        "locations": ["Bangalore", "Pune"],
        "keywords": ["Python", "Kubernetes"],
        "description": "<html><body><p>Scale our <b>platform</b>.</p></body></html>",
        "workex_min": 3,
        "workex_max": 6,
        "job_function_names": ["Backend Development"],
    }


# --- reading Naukri --------------------------------------------------------------- #
def test_naukri_list_job_becomes_a_posting():
    new = naukri_listed(n_job("031226000001", "Backend Engineer", "Acme Corp"))
    assert new.source == NAUKRI and new.external_id == "031226000001"
    assert new.url == (
        "https://www.naukri.com/job-listings-backend-engineer-031226000001"
    )
    assert (new.title, new.company, new.location) == (
        "Backend Engineer",
        "Acme Corp",
        "Bengaluru",
    )
    assert new.description.startswith("Build backend services.")
    assert "Experience: 3-6 Yrs" in new.description
    assert "Skills: Python, Django, AWS" in new.description
    assert new.posted_at == NOW - timedelta(days=1)
    assert new.apply_kind == UNKNOWN


@pytest.mark.parametrize(
    "change",
    [
        {"jobId": ""},
        {"jobId": "abc"},
        {"title": ""},
        {"companyName": None},
        {"jdURL": "https://evil.example/job-listings-x"},
    ],
)
def test_naukri_list_job_without_what_it_needs_is_dropped(change):
    assert naukri_listed({**n_job("031226000001", "X", "Y"), **change}) is None


def test_naukri_lists_merge_once_each_newest_first():
    old = n_job("031226000001", "Backend Engineer", "Acme", days_ago=9)
    new = n_job("031226000002", "Software Engineer", "Beta", days_ago=0)
    jobs = naukri_jobs([recom(old), recom(new, old), {"jobDetails": None}, "junk"])
    assert [j.external_id for j in jobs] == ["031226000002", "031226000001"]


def test_naukri_tabs_come_from_the_answer_or_the_defaults():
    assert naukri_clusters([recom(clusters=("apply", "preference"))]) == [
        "apply",
        "preference",
    ]
    assert naukri_clusters([]) == list(job_portals.NAUKRI_CLUSTERS)
    weird = {"recommendedClusters": [{"clusterId": "bad id!"}, "x"]}
    assert naukri_clusters([weird]) == list(job_portals.NAUKRI_CLUSTERS)


def test_naukri_job_page_fills_in_the_full_post():
    listed = naukri_listed(n_job("031226000001", "Backend Engineer", "Acme"))
    full = naukri_full(listed, n_detail("031226000001"))
    assert full.title == "Senior Backend Engineer"
    assert full.company == "Acme Corp"
    assert full.location == "Bengaluru, Remote"
    assert full.description.startswith("We build payments.\n- Python\n- Postgres")
    for line in (
        "Experience: 4–8 years",
        "Salary: 25-35 Lacs P.A.",
        "Key skills: Python, AWS",
        "Nice to have: Kafka",
    ):
        assert line in full.description
    assert full.posted_at == listed.posted_at  # the list's moment wins
    assert full.apply_kind == UNKNOWN and full.apply_url == ""
    # No description: the listed job, unchanged.
    assert naukri_full(listed, {"jobDetails": {"description": ""}}) is listed
    assert naukri_full(listed, None) is listed


def test_naukri_company_site_apply_link_is_kept():
    listed = naukri_listed(n_job("031226000001", "Backend Engineer", "Acme"))
    ats = naukri_full(
        listed, n_detail("1", apply_url="https://jobs.lever.co/acme/123/apply")
    )
    assert ats.apply_kind == ATS and ats.apply_url.startswith("https://jobs.lever")
    site = naukri_full(listed, n_detail("1", apply_url="https://acme.com/careers/9"))
    assert site.apply_kind == EXTERNAL


def test_naukri_closed_job_lands_on_a_search():
    job_id = "031226048364"
    assert naukri_closed(
        "https://www.naukri.com/data-scientist-jobs-in-bengaluru?expJD=true", job_id
    )
    assert not naukri_closed(
        f"https://www.naukri.com/job-listings-data-scientist-{job_id}", job_id
    )


# --- reading Instahyre ---------------------------------------------------------- #
def test_instahyre_match_becomes_a_posting():
    new, strong = instahyre_listed(
        i_item(442739, "Backend Engineer", "Acme", strong=True)
    )
    assert strong
    assert new.source == INSTAHYRE and new.external_id == "442739"
    assert new.url == "https://www.instahyre.com/job-442739-backend-engineer/"
    assert new.location == "Bangalore"
    assert "Skills: Python, Go" in new.description
    assert "About the company: Acme makes things." in new.description
    multi = instahyre_listed(i_item(1, "SDE", "Beta", places="Bangalore,Pune"))[0]
    assert multi.location == "Bangalore, Pune"


def test_instahyre_closed_or_broken_matches_are_dropped():
    assert instahyre_listed(i_item(1, "SDE", "Acme", active=False)) is None
    assert instahyre_listed({**i_item(1, "SDE", "Acme"), "is_active": False}) is None
    broken = i_item(1, "SDE", "Acme")
    broken["job"]["opportunity_url"] = "https://elsewhere.example/job-1/"
    assert instahyre_listed(broken) is None


def test_instahyre_strong_matches_come_first_once_each():
    weak = i_item(1, "SDE", "Acme")
    strong = i_item(2, "Backend Engineer", "Beta", strong=True)
    jobs = instahyre_jobs([matching(weak, strong), matching(weak), None])
    assert [j.external_id for j in jobs] == ["2", "1"]


def test_instahyre_full_post():
    listed = instahyre_listed(i_item(7, "SDE", "Acme"))[0]
    full = instahyre_full(listed, i_detail(7))
    assert full.title == "Backend Engineer"
    assert full.location == "Bangalore, Pune"
    assert full.description.startswith("Scale our platform.")
    assert "Experience: 3–6 years" in full.description
    assert "Job functions: Backend Development" in full.description
    assert instahyre_full(listed, {"description": " "}) is listed


# --- stops ---------------------------------------------------------------------- #
def test_login_pages_and_block_pages_stop_the_check():
    login = Loaded(
        "https://www.naukri.com/nlogin/login?URL=//www.naukri.com/x", "Login"
    )
    assert page_stop(NAUKRI, login).startswith("Signed out of Naukri")
    i_login = Loaded("https://www.instahyre.com/login/?next=/candidate/", "Login")
    assert page_stop(INSTAHYRE, i_login).startswith("Signed out of Instahyre")
    for title in ("Access Denied", "Just a moment...", "Attention Required!"):
        why = page_stop(NAUKRI, Loaded("https://www.naukri.com/mnjuser/x", title))
        assert why.startswith("Naukri refused the check")
    fine = Loaded(NAUKRI_RECOMMENDED, "Recommended Jobs | Mynaukri")
    assert page_stop(NAUKRI, fine) == ""


def test_answers_that_stop_the_check():
    assert fetch_stop(INSTAHYRE, Fetched(401, {"logged_out": True})).startswith(
        "Signed out"
    )
    assert fetch_stop(NAUKRI, Fetched(200, {"isLoggedIn": False})).startswith(
        "Signed out"
    )
    captcha = fetch_stop(NAUKRI, Fetched(406, {"message": "recaptcha required"}))
    assert captcha.startswith("Naukri refused the check (HTTP 406: recaptcha required)")
    assert fetch_stop(NAUKRI, Fetched(429, None)).startswith("Naukri refused")
    assert fetch_stop(NAUKRI, Fetched(200, recom())) == ""
    assert fetch_stop(NAUKRI, Fetched(500, None)) == ""  # an outage, not a stop


def test_stopped_knows_its_own_messages():
    assert stopped(NAUKRI, job_portals.signed_out(NAUKRI))
    assert stopped(NAUKRI, job_portals.refused(NAUKRI, "HTTP 403"))
    assert not stopped(NAUKRI, "Timeout 45000ms exceeded")
    assert not stopped(NAUKRI, job_portals.signed_out(INSTAHYRE))


def test_headless_user_agent_is_made_ordinary():
    agent = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) HeadlessChrome/158.0.0.0 Safari/537.36"
    )
    assert "HeadlessChrome" not in ordinary_user_agent(agent)
    assert "Chrome/158.0.0.0" in ordinary_user_agent(agent)


# --- the sources, with a fake browser ---------------------------------------------- #
class FakeBrowser:
    """Pages and in-page requests by URL; records every call."""

    def __init__(self, pages=None, answers=None):
        self.pages = pages or {}  # url regex -> Loaded
        self.answers = answers or {}  # (method, url regex) -> Fetched or [Fetched]
        self.calls: list[tuple] = []
        self.opened = 0

    @asynccontextmanager
    async def __call__(self):
        self.opened += 1
        yield self

    async def goto(self, url, *, capture=""):
        self.calls.append(("goto", url, capture))
        for pattern, loaded in self.pages.items():
            if re.search(pattern, url):
                return loaded
        raise AssertionError(f"unexpected page {url}")

    async def fetch(self, url, *, method="GET", body=None, headers=None):
        self.calls.append((method, url, body))
        for (verb, pattern), got in self.answers.items():
            if verb == method and re.search(pattern, url):
                if isinstance(got, list):
                    return got.pop(0)
                if callable(got):
                    return got(body)
                return got
        raise AssertionError(f"unexpected {method} {url}")


async def _no_sleep(_seconds):
    return None


def naukri(db, fake, **kw):
    kw.setdefault("searches", 0)  # the searches' own tests turn them on
    return NaukriSource(db, browser=fake, sleep=_no_sleep, **kw)


def instahyre(db, fake, **kw):
    return InstahyreSource(db, browser=fake, sleep=_no_sleep, **kw)


def _job_page(job_id):
    return Loaded(
        f"https://www.naukri.com/job-listings-x-{job_id}",
        "Job",
        captured=[n_detail(job_id, title="", company="")],
    )


def naukri_fake(home_jobs=(), tab_jobs=None, pages=None):
    """Recommended jobs (``home_jobs``) and its tabs (``tab_jobs``: cluster ->
    jobs); every job's page has a full post unless ``pages`` says otherwise."""
    tab_jobs = tab_jobs or {}

    def tab(body):
        cluster = json.loads(body)["clusterId"]
        return Fetched(200, recom(*tab_jobs.get(cluster, ()), clusters=()))

    routes = {
        re.escape(NAUKRI_RECOMMENDED): Loaded(
            NAUKRI_RECOMMENDED,
            "Recommended Jobs | Mynaukri",
            captured=[recom(*home_jobs, clusters=tuple(tab_jobs) or ("preference",))],
        ),
        **(pages or {}),
    }
    fake = FakeBrowser(
        pages=routes, answers={("POST", re.escape(NAUKRI_RECOM_API)): tab}
    )
    original = fake.goto

    async def goto(url, *, capture=""):
        if "/job-listings-" in url and not any(
            re.search(p, url) for p in (pages or {})
        ):
            fake.calls.append(("goto", url, capture))
            return _job_page(url.rsplit("-", 1)[1])
        return await original(url, capture=capture)

    fake.goto = goto
    return fake


def test_naukri_reads_tabs_filters_and_caps(db):
    JobProfile(db).save({"roles": "Backend engineer", "locations": "Bangalore"})
    a = n_job("031226000001", "Backend Engineer", "Acme", days_ago=1)
    b = n_job("031226000002", "Senior Backend Developer", "Beta", days_ago=0)
    c = n_job("031226000003", "Data Analyst", "Gamma", days_ago=0)  # role: no
    d = n_job("031226000004", "Backend Engineer", "Delta", place="Chennai")  # city: no
    e = n_job("031226000005", "Backend Engineer II", "Eps", days_ago=5)
    fake = naukri_fake(
        home_jobs=[a], tab_jobs={"preference": [b, c], "profile": [d, e]}
    )
    source = naukri(db, fake, reads=2)
    found = asyncio.run(source.find(since=None))
    # Newest first, the first two that fit, each with its full post.
    assert [p.external_id for p in found] == ["031226000002", "031226000001"]
    assert all("We build payments." in p.description for p in found)
    run = source.last_run
    assert (run.listed, run.fit, run.known, run.read) == (5, 3, 0, 2)
    tabs = [json.loads(c[2])["clusterId"] for c in fake.calls if c[0] == "POST"]
    assert tabs == ["preference", "profile"]
    # The job page is opened with its v4 answer captured.
    opened = [c for c in fake.calls if c[0] == "goto" and "/job-listings-" in c[1]]
    assert opened[0][2] == r"/jobapi/v4/job/031226000002\b"


def test_naukri_skips_jobs_already_in_the_inbox(db):
    a = n_job("031226000001", "Backend Engineer", "Acme")
    b = n_job("031226000002", "Software Engineer", "Beta")
    JobPostings(db).add(naukri_listed(a), now=NOW)
    # The same job found on LinkedIn counts as known too.
    JobPostings(db).add(
        NewPosting(
            source="linkedin",
            external_id="999",
            url="https://www.linkedin.com/jobs/view/999/",
            title="Software Engineer",
            company="Beta",
            location="Bengaluru",
        ),
        now=NOW,
    )
    source = naukri(db, naukri_fake(home_jobs=[a, b]))
    assert asyncio.run(source.find(since=None)) == []
    assert source.last_run.known == 2


def test_naukri_closed_job_is_left_out_and_unread_post_keeps_the_summary(db):
    a = n_job("031226000001", "Backend Engineer", "Acme", days_ago=0)
    b = n_job("031226000002", "Software Engineer", "Beta", days_ago=1)
    c = n_job("031226000003", "Platform Engineer", "Gamma", days_ago=2)
    pages = {
        r"000001$": Loaded(
            "https://www.naukri.com/backend-engineer-jobs?expJD=true", "Backend Jobs"
        ),
        r"000002$": Loaded("https://www.naukri.com/job-listings-x-031226000002", "Job"),
    }
    source = naukri(db, naukri_fake(home_jobs=[a, b, c], pages=pages))
    found = asyncio.run(source.find(since=None))
    assert [p.external_id for p in found] == ["031226000002", "031226000003"]
    assert found[0].description.startswith("Build backend services.")  # summary
    run = source.last_run
    assert (run.gone, run.unread, run.read) == (1, 1, 1)


def test_naukri_signed_out_raises_before_reading_anything(db):
    fake = FakeBrowser(
        pages={
            re.escape(NAUKRI_RECOMMENDED): Loaded(
                "https://www.naukri.com/nlogin/login?URL=//www.naukri.com/mnjuser/x",
                "Jobseeker's Login",
            )
        }
    )
    with pytest.raises(PortalStopped, match="Signed out of Naukri"):
        asyncio.run(naukri(db, fake).find(since=None))
    assert [c[0] for c in fake.calls] == ["goto"]


def test_naukri_captcha_on_a_tab_raises(db):
    fake = naukri_fake(home_jobs=[n_job("031226000001", "Backend Engineer", "A")])
    fake.answers = {
        ("POST", re.escape(NAUKRI_RECOM_API)): Fetched(
            406, {"message": "recaptcha required"}
        )
    }
    with pytest.raises(PortalStopped, match="recaptcha required"):
        asyncio.run(naukri(db, fake).find(since=None))


def test_a_stop_while_reading_keeps_what_was_read(db):
    a = n_job("031226000001", "Backend Engineer", "Acme", days_ago=0)
    b = n_job("031226000002", "Software Engineer", "Beta", days_ago=1)
    pages = {r"000002$": Loaded("https://www.naukri.com/x", "Access Denied")}
    source = naukri(db, naukri_fake(home_jobs=[a, b], pages=pages))
    found = asyncio.run(source.find(since=None))
    assert [p.external_id for p in found] == ["031226000001"]
    assert source.last_run.stopped.startswith("Naukri refused the check")


def test_instahyre_pages_through_matches_and_reads_posts(db):
    first = matching(
        i_item(1, "Backend Engineer", "Acme"),
        i_item(2, "Backend Engineer", "Beta", strong=True),
        next_page="/api/v1/...&offset=30",
    )
    second = matching(i_item(3, "Software Engineer", "Gamma"))
    fake = FakeBrowser(
        pages={
            "opportunities": Loaded(
                job_portals.INSTAHYRE_OPPORTUNITIES, "Opportunities - Instahyre"
            )
        },
        answers={
            ("GET", r"candidate_matching\?.*offset=0$"): Fetched(200, first),
            ("GET", r"candidate_matching\?.*offset=30$"): Fetched(200, second),
            ("GET", r"employer_public_jobs/1$"): Fetched(404, {}),
            ("GET", r"employer_public_jobs/2$"): Fetched(200, i_detail(2)),
            ("GET", r"employer_public_jobs/3$"): Fetched(
                200, i_detail(3, active=False)
            ),
        },
    )
    source = instahyre(db, fake)
    found = asyncio.run(source.find(since=None))
    assert [p.external_id for p in found] == ["2"]
    assert found[0].description.startswith("Scale our platform.")
    run = source.last_run
    assert (run.listed, run.read, run.gone) == (3, 1, 2)
    assert INSTAHYRE_JOB_API.format(id=2) in [c[1] for c in fake.calls]


def test_instahyre_logged_out_answer_raises(db):
    fake = FakeBrowser(
        pages={
            "opportunities": Loaded(
                job_portals.INSTAHYRE_OPPORTUNITIES, "Opportunities"
            )
        },
        answers={("GET", "candidate_matching"): Fetched(401, {"logged_out": True})},
    )
    with pytest.raises(PortalStopped, match="Signed out of Instahyre"):
        asyncio.run(instahyre(db, fake).find(since=None))


# --- Naukri's keyword searches (#256) -------------------------------------------- #
def test_naukri_search_answer_reads_like_recommendations():
    found = naukri_jobs([SEARCH_ANSWER])
    assert [p.external_id for p in found] == [
        "051226015953",
        "041226026420",
        "021226503075",
        "021226000104",
    ]  # newest first
    first = found[0]
    assert (first.source, first.title, first.company, first.location) == (
        NAUKRI,
        "Generative AI Engineer",
        "Beta Systems",
        "Remote",
    )
    assert first.url == (
        "https://www.naukri.com/job-listings-generative-ai-engineer-beta-systems"
        "-india-2-to-5-years-051226015953"
    )
    assert "Experience: 2-5 Yrs" in first.description
    assert "Salary: 15-30 Lacs PA" in first.description


def test_search_url_is_the_one_naukris_search_box_opens():
    city = NaukriSearch("Backend Engineer", "bengaluru")
    assert city.url(years=3) == (
        "https://www.naukri.com/backend-engineer-jobs-in-bengaluru"
        "?k=backend%20engineer&l=bengaluru&experience=3&jobAge=3"
    )
    remote = NaukriSearch("AI Engineer", remote=True)
    assert remote.url(years=3.5, days=1) == (
        "https://www.naukri.com/ai-engineer-jobs"
        "?k=ai%20engineer&experience=3&jobAge=1&wfhType=2"
    )
    anywhere = NaukriSearch("Node Developer").url()
    assert (
        anywhere
        == "https://www.naukri.com/node-developer-jobs?k=node%20developer&jobAge=3"
    )


def test_searches_come_from_the_profiles_roles_cities_and_remote():
    profile = Profile(
        roles=[
            "Software Engineer",
            "Backend Engineer",
            "SDE2",  # = Software Engineer: searched once
            "Golang Developer",
            "Developer",  # too broad to search alone
        ],
        locations=["Bangalore", "Gurugram", "Bengaluru", "Remote"],
        years=3,
    )
    searches = naukri_searches(profile)
    keywords = list(dict.fromkeys(s.keyword for s in searches))
    # The roles first; then the backend / AI keywords that fit them ("Developer"
    # fits them all), the same role spelt differently only once.
    assert keywords == [
        "Software Engineer",
        "Backend Engineer",
        "Golang Developer",
        "Java Backend Developer",
        "Node Developer",
        "Python Developer",
        "AI Engineer",
        "LLM Engineer",
        "Generative AI Engineer",
    ]
    # Each keyword in each city (Bangalore = Bengaluru), then remote: "Remote"
    # in the cities counts as remote being fine.
    assert searches[:3] == [
        NaukriSearch("Software Engineer", "bengaluru"),
        NaukriSearch("Software Engineer", "gurugram"),
        NaukriSearch("Software Engineer", remote=True),
    ]
    assert len(searches) == 9 * 3


def test_extra_keywords_only_when_they_fit_the_roles_and_arent_avoided():
    narrow = Profile(roles=["Backend Engineer"], remote_ok=True, avoid=["Java"])
    assert naukri_searches(narrow) == [NaukriSearch("Backend Engineer", remote=True)]
    with_ai = Profile(roles=["Backend Engineer", "AI Engineer (LLM)"])
    keywords = [s.keyword for s in naukri_searches(with_ai)]
    # No cities and remote not ticked: anywhere. Brackets are notes, not words.
    assert keywords == [
        "Backend Engineer",
        "AI Engineer",
        "Java Backend Developer",
        "Generative AI Engineer",
    ]
    assert naukri_searches(with_ai)[0] == NaukriSearch("Backend Engineer")
    assert naukri_searches(Profile(locations=["Mumbai"], remote_ok=True)) == []


def test_searches_take_turns_round_the_list():
    searches = list(range(10))
    assert naukri_turn(searches, 4, 0) == [0, 1, 2, 3]
    assert naukri_turn(searches, 4, 1) == [4, 5, 6, 7]
    assert naukri_turn(searches, 4, 2) == [8, 9, 0, 1]
    assert naukri_turn(searches, 20, 7) == searches
    assert naukri_turn(searches, 0, 3) == []
    assert naukri_turn([], 4, 3) == []


def _search_profile(db):
    JobProfile(db).save(
        {
            "roles": "Backend Engineer, AI Engineer",
            "locations": "Bengaluru",
            "remote_ok": "1",
            "years": "3",
        }
    )


def _slot_clock(slot, every=timedelta(hours=2)):
    """A clock at check ``slot`` of the searches' turns."""
    moment = datetime.fromtimestamp(slot * every.total_seconds() + 60, timezone.utc)
    return lambda: moment


def test_naukri_check_runs_its_turn_of_searches_through_the_same_path(db):
    _search_profile(db)
    # The turns: Backend Engineer in Bengaluru / remote, AI Engineer in
    # Bengaluru / remote, then the extras that fit. Slot 1 of 2 a check: AI.
    blr_job = n_job("041226000010", "AI Engineer", "Delta", days_ago=0)
    rec_job = n_job("031226000001", "Backend Engineer", "Acme", days_ago=1)
    known = SEARCH_ANSWER["jobDetails"][2]
    JobPostings(db).add(naukri_listed(known), now=NOW)  # already in the inbox
    pages = {
        r"/ai-engineer-jobs-in-bengaluru\?": Loaded(
            "https://www.naukri.com/ai-engineer-jobs-in-bengaluru",
            "Ai Engineer Jobs In Bengaluru",
            captured=[recom(blr_job, clusters=())],
        ),
        r"/ai-engineer-jobs\?.*wfhType=2": Loaded(
            "https://www.naukri.com/ai-engineer-jobs",
            "Ai Engineer Jobs",
            captured=[SEARCH_ANSWER],
        ),
    }
    fake = naukri_fake(home_jobs=[rec_job], pages=pages)
    source = naukri(db, fake, searches=2, clock=_slot_clock(1))
    found = asyncio.run(source.find(since=None))
    searched = [c for c in fake.calls if c[0] == "goto" and "-jobs" in c[1]]
    assert [(c[1].split("?")[0], c[2]) for c in searched] == [
        ("https://www.naukri.com/ai-engineer-jobs-in-bengaluru", NAUKRI_SEARCH_CAPTURE),
        ("https://www.naukri.com/ai-engineer-jobs", NAUKRI_SEARCH_CAPTURE),
    ]
    assert "experience=3&jobAge=3" in searched[0][1]
    # Recommended and searched jobs together, one source, known ones dropped,
    # each read in full from its own page.
    assert {p.external_id for p in found} == {
        "031226000001",
        "041226000010",
        "051226015953",
        "041226026420",
        "021226503075",
    }
    assert {p.source for p in found} == {NAUKRI}
    assert all("We build payments." in p.description for p in found)
    run = source.last_run
    assert (run.listed, run.searched, run.known, run.read) == (6, 2, 1, 5)
    assert "6 listed (with 2 searches)" in run.summary()
    # The next check takes the next turn.
    source.clock = _slot_clock(2)
    fake.calls.clear()
    asyncio.run(source.find(since=None))
    later = [c[1] for c in fake.calls if c[0] == "goto" and "-jobs" in c[1]]
    assert [u.split("?")[0] for u in later] == [
        "https://www.naukri.com/java-backend-developer-jobs-in-bengaluru",
        "https://www.naukri.com/java-backend-developer-jobs",
    ]


def test_search_reads_are_capped_with_the_rest(db):
    _search_profile(db)
    pages = {
        r"/ai-engineer-jobs\?": Loaded(
            "https://www.naukri.com/ai-engineer-jobs", "Jobs", captured=[SEARCH_ANSWER]
        ),
        r"-jobs(-in-[a-z]+)?\?": Loaded("https://www.naukri.com/x-jobs", "Jobs"),
    }
    source = naukri(
        db, naukri_fake(pages=pages), searches=2, reads=2, clock=_slot_clock(1)
    )
    found = asyncio.run(source.find(since=None))
    assert [p.external_id for p in found] == ["051226015953", "041226026420"]
    assert (source.last_run.fit, source.last_run.read) == (4, 2)


def test_a_failed_search_is_skipped_but_a_block_stops_the_check(db):
    _search_profile(db)
    rec_job = n_job("031226000001", "Backend Engineer", "Acme")
    fake = naukri_fake(home_jobs=[rec_job])
    original = fake.goto

    async def goto(url, *, capture=""):
        if "/backend-engineer-jobs-in-bengaluru?" in url:
            raise TimeoutError("Timeout 45000ms exceeded")
        if "/backend-engineer-jobs?" in url:
            fake.calls.append(("goto", url, capture))
            return Loaded(url, "Backend Engineer Jobs", captured=[recom(clusters=())])
        return await original(url, capture=capture)

    fake.goto = goto
    source = naukri(db, fake, searches=2, clock=_slot_clock(0))
    found = asyncio.run(source.find(since=None))
    assert [p.external_id for p in found] == ["031226000001"]
    assert source.last_run.searched == 1
    # A search page Naukri blocks ends the check, as any other page does.
    blocked = naukri_fake(
        home_jobs=[rec_job],
        pages={
            r"-jobs-in-bengaluru\?": Loaded("https://www.naukri.com/", "Access Denied")
        },
    )
    with pytest.raises(PortalStopped, match="Naukri refused the check"):
        asyncio.run(
            naukri(db, blocked, searches=2, clock=_slot_clock(0)).find(since=None)
        )


def test_no_searches_when_off_or_without_roles(db):
    rec_job = n_job("031226000001", "Backend Engineer", "Acme")
    fake = naukri_fake(home_jobs=[rec_job])
    JobProfile(db).save({"locations": "Bengaluru", "remote_ok": "1"})
    asyncio.run(naukri(db, fake, searches=4).find(since=None))  # no roles
    _search_profile(db)
    asyncio.run(naukri(db, fake, searches=0).find(since=None))  # off
    assert not [c for c in fake.calls if c[0] == "goto" and "-jobs" in c[1]]


# --- in the jobs inbox ------------------------------------------------------------ #
def _sync(db, sources, clock):
    async def never(_request):
        raise AssertionError("nothing is scored here")

    return JobSync(
        db, sources=sources, score=never, today=lambda: TODAY, clock=lambda: clock[0]
    )


def test_stop_is_recorded_and_waits_a_day_then_a_login_check_clears_it(db):
    signed_out = FakeBrowser(
        pages={
            re.escape(NAUKRI_RECOMMENDED): Loaded(
                "https://www.naukri.com/nlogin/login", "Login"
            )
        }
    )
    source = naukri(db, signed_out)
    clock = [NOW]
    sync = _sync(db, [source], clock)
    report = asyncio.run(sync.find())
    assert report.errors and "Signed out of Naukri" in report.errors[0]
    assert sync.postings.source_state(NAUKRI).last_error.startswith("Signed out")
    assert source.interval == STOPPED_WAIT
    clock[0] = NOW + timedelta(hours=4)
    assert asyncio.run(sync.find()).checked == 0  # still waiting out the day
    # Logged in again: a forced check (what `jobs login` runs) clears it.
    source.browser = naukri_fake(
        home_jobs=[n_job("031226000001", "Backend Engineer", "A")]
    )
    report = asyncio.run(sync.find(force=True))
    assert report.queued == 1 and not report.errors
    assert sync.postings.source_state(NAUKRI).last_error == ""
    assert source.interval == timedelta(hours=job_portals.DEFAULT_HOURS)


def test_portal_sources_are_both_sites_every_n_hours(db):
    sources = portal_sources(db, hours=2, reads=5, searches=3, browser=FakeBrowser())
    assert [s.name for s in sources] == [NAUKRI, INSTAHYRE]
    assert all(s.interval == timedelta(hours=2) and s.reads == 5 for s in sources)
    assert sources[0].searches == 3
    assert portal_sources(db, hours=0)[0].every == timedelta(minutes=30)
    # The defaults (#256): every 2 h, 25 full posts, 4 searches.
    naukri_default = portal_sources(db)[0]
    assert naukri_default.every == timedelta(hours=2)
    assert (naukri_default.reads, naukri_default.searches) == (25, 4)


# --- CLI wiring -------------------------------------------------------------------- #
def test_portals_are_wired_only_where_a_session_was_saved(monkeypatch, tmp_path, db):
    settings = SimpleNamespace(
        db=db,
        job_portals=True,
        job_portal_hours=3.0,
        job_portal_reads=8,
        naukri_searches=2,
    )
    monkeypatch.setattr(job_portals, "PROFILE_DIR", tmp_path / "missing")
    assert cli._portal_sources(settings) == []
    saved = tmp_path / "jobs-browser"
    saved.mkdir()
    monkeypatch.setattr(job_portals, "PROFILE_DIR", saved)
    wired = cli._portal_sources(settings)
    assert [s.name for s in wired] == [NAUKRI, INSTAHYRE]
    assert wired[0].searches == 2
    settings.job_portals = False
    assert cli._portal_sources(settings) == []


def test_portal_names_reject_unknown_sites():
    assert cli._portal_names("all") == (NAUKRI, INSTAHYRE)
    assert cli._portal_names("Naukri") == (NAUKRI,)
    with pytest.raises(Exception):
        cli._portal_names("monster")


# --- /jobs --------------------------------------------------------------------- #
def test_jobs_page_says_when_a_site_signed_you_out(db):
    from starlette.testclient import TestClient

    from daily_agent.web.app import create_app

    client = TestClient(create_app(db), follow_redirects=False)
    assert "jobs login" not in client.get("/jobs").text
    store = JobPostings(db)
    store.record_check(NAUKRI, now=NOW, error=job_portals.signed_out(NAUKRI))
    store.record_check(INSTAHYRE, now=NOW, error="Timeout 45000ms exceeded")
    page = client.get("/jobs").text
    assert "Signed out of Naukri: on the Mac, run `daily-agent jobs login`" in page
    assert "Timeout" not in page  # an ordinary failure isn't a stop
    store.record_check(NAUKRI, now=NOW, found=3)
    assert "Signed out" not in client.get("/jobs").text
