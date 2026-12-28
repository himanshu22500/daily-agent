"""LinkedIn jobs from LinkedIn's job emails (#195): parsing the emails,
reading the logged-out guest page, the 429 stop, the dry run and the /jobs
hint. Offline: the emails and pages are sanitised fixtures in
tests/fixtures/linkedin; Gmail is a fake; LinkedIn is an httpx.MockTransport;
tmp_path SQLite (or Postgres in CI)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from daily_agent import cli
from daily_agent.config import Settings
from daily_agent.feed.job_postings import (
    EASY_APPLY,
    EXTERNAL,
    UNKNOWN,
    JobPostings,
    NewPosting,
)
from daily_agent.feed.job_profile import JobProfile
from daily_agent.feed.job_sync import JobSync
from daily_agent.feed.messages import MessageStore
from daily_agent.sources import gmail as gmail_module
from daily_agent.sources.gmail import MODIFY_SCOPE, Gmail, MailItem
from daily_agent.sources.linkedin_alerts import (
    FIRST_LOOKBACK,
    GUEST_URL,
    OVERLAP,
    SENDERS,
    LinkedInAlerts,
    is_job_mail,
    job_id_of,
    parse_alert,
    parse_alert_text,
    parse_guest_page,
    posted_at,
)
from daily_agent.web.app import create_app

FIXTURES = Path(__file__).parent / "fixtures" / "linkedin"
NOW = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)

ACME, GLOBEX, INITECH = "4087654321", "4081234567", "4090001111"
HOOLI, UMBRELLA = "4095556667", "4093334445"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def mail(mid: str, subject: str, html: str, text: str = "") -> MailItem:
    return MailItem(
        id=mid,
        thread_id=f"t-{mid}",
        sender="LinkedIn <jobalerts-noreply@linkedin.com>",
        subject=subject,
        at=NOW,
        text=text,
        html=html,
    )


def mails() -> list[MailItem]:
    """Newest first, as Gmail returns them; the second has no text part, so
    Umbrella's location is left for the guest page."""
    return [
        mail(
            "m3",
            "Your application was sent to Acme Payments",
            '<a href="https://www.linkedin.com/comm/jobs/view/4000000001/">Staff '
            "Engineer</a><p>Acme Payments</p>",
        ),
        mail(
            "m2",
            "Jobs you may be interested in",
            fixture("jobs_you_may_like.html"),
        ),
        mail("m1", "Your job alert for software engineer", fixture("job_alert.html")),
    ]


class FakeGmail:
    def __init__(self, found: list[MailItem]) -> None:
        self.found = found
        self.asked: list[tuple[str, datetime | None, int]] = []

    async def search(self, query, *, since=None, limit=50):
        self.asked.append((query, since, limit))
        return list(self.found)


class FakeLinkedIn:
    """LinkedIn's guest pages: ``pages`` maps a job id to (status, body)."""

    def __init__(self, pages: dict[str, tuple[int, str]]) -> None:
        self.pages = pages
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        job = request.url.path.rsplit("/", 1)[1]
        status, body = self.pages.get(job, (404, "Not found"))
        headers = {"set-cookie": "bcookie=v2; Path=/; Domain=.linkedin.com"}
        if status in (301, 302, 303):
            headers["location"] = body
            body = ""
        return httpx.Response(status, text=body, headers=headers)

    @property
    def asked(self) -> list[str]:
        return [r.url.path.rsplit("/", 1)[1] for r in self.requests]


def source(gmail, linkedin, postings=None, *, sleeps=None, **kw) -> LinkedInAlerts:
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return LinkedInAlerts(
        gmail,
        postings,
        transport=httpx.MockTransport(linkedin),
        sleep=sleep,
        pause=lambda: 2.5,
        clock=lambda: NOW,
        **kw,
    )


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "jobs.db")


# --- parsing the emails ------------------------------------------------------------- #
def test_a_job_alert_email_parses_into_jobs():
    jobs = parse_alert(fixture("job_alert.html"))
    assert [j.job_id for j in jobs] == [ACME, GLOBEX, INITECH]  # the repeat is one
    by_id = {j.job_id: j for j in jobs}
    # "Company · Location" on one line; the Easy Apply badge is noted.
    acme = by_id[ACME]
    assert (acme.title, acme.company) == ("Senior Backend Engineer", "Acme Payments")
    assert acme.location == "Bengaluru, Karnataka, India (Hybrid)"
    assert acme.easy_apply and acme.url == f"https://www.linkedin.com/jobs/view/{ACME}/"
    # Company and location on their own lines; the salary and "View job" skipped.
    globex = by_id[GLOBEX]
    assert (globex.title, globex.company, globex.location) == (
        "Backend Engineer (Payments)",
        "Globex Corporation",
        "Bengaluru, Karnataka, India",
    )
    assert not globex.easy_apply
    # The whole card is one link.
    initech = by_id[INITECH]
    assert (initech.title, initech.company, initech.location) == (
        "Software Engineer II & Platform",
        "Initech",
        "Bengaluru (On-site)",
    )


def test_a_jobs_you_may_be_interested_in_email_and_its_plain_text():
    html = fixture("jobs_you_may_like.html")
    jobs = {j.job_id: j for j in parse_alert(html)}
    assert list(jobs) == [HOOLI, UMBRELLA, GLOBEX]
    assert jobs[HOOLI].title == "Software Engineer, Search Infrastructure"
    assert (jobs[HOOLI].company, jobs[HOOLI].location) == (
        "Hooli",
        "Gurugram, Haryana, India (On-site)",
    )
    # The title in the path, and no location in this card's HTML.
    assert (jobs[UMBRELLA].title, jobs[UMBRELLA].company) == (
        "SDE 2 - Platform",
        "Umbrella Corp",
    )
    assert jobs[UMBRELLA].location == ""
    assert jobs[GLOBEX].location == "Bengaluru, Karnataka, India (Hybrid)"
    # The plain-text part fills in what the HTML lacked.
    text = fixture("jobs_you_may_like.txt")
    filled = {j.job_id: j for j in parse_alert(html, text)}
    assert filled[UMBRELLA].location == "India (Remote)"
    assert filled[HOOLI] == jobs[HOOLI]
    # And the plain text alone is enough when there's no usable HTML.
    alone = {j.job_id: j for j in parse_alert("<p>Hi</p>", text)}
    assert alone[GLOBEX].company == "Globex Corporation"
    assert set(parse_alert_text(text)) == {HOOLI, UMBRELLA, GLOBEX}


def test_job_ids_come_only_from_job_links():
    assert job_id_of(
        "https://www.linkedin.com/comm/jobs/view/4087654321/?trackingId=x%3D&refId=y"
    ) == ("4087654321")
    assert job_id_of("https://in.linkedin.com/jobs/view/4087654321") == "4087654321"
    assert (
        job_id_of("https://www.linkedin.com/jobs/view/sde-2-at-acme-4093334445?trk=x")
        == "4093334445"
    )
    wrapped = (
        "https://www.linkedin.com/e/v2?url=https%3A%2F%2Fwww.linkedin.com%2Fcomm"
        "%2Fjobs%2Fview%2F4081234567%2F%3FtrackingId%3Dabc"
    )
    assert job_id_of(wrapped) == "4081234567"
    for other in (
        "https://www.linkedin.com/comm/jobs/search?keywords=engineer",
        "https://www.linkedin.com/comm/jobs/collections/recommended",
        "https://www.linkedin.com/jobs/view/externalApply/4081234567?url=x",
        "https://www.linkedin.com/comm/psettings/email-unsubscribe",
        "https://www.linkedin.com/company/acme",
        "https://example.com/jobs/view/4081234567",
        "",
    ):
        assert job_id_of(other) == "", other


def test_application_updates_are_not_job_emails():
    assert is_job_mail("Your job alert for software engineer")
    assert is_job_mail('"application engineer": Acme and more')
    assert not is_job_mail("Your application was sent to Acme")
    assert not is_job_mail("Your application was viewed by Globex")


# --- the guest page ---------------------------------------------------------------- #
def test_guest_pages_give_the_post_and_how_to_apply():
    offsite = parse_guest_page(fixture("guest_offsite.html"))
    assert offsite.apply_kind == EXTERNAL
    assert (
        offsite.apply_url
        == "https://careers.globex.com/jobs/98765?gh_src=linkedin&lang=en"
    )
    assert (offsite.title, offsite.company, offsite.location) == (
        "Backend Engineer (Payments)",
        "Globex Corporation",
        "Bengaluru, Karnataka, India",
    )
    assert offsite.posted == "2 days ago"
    text = offsite.description
    assert text.startswith("About the role\n\nGlobex moves money")
    assert "You'll build the payment APIs" in text  # source line breaks folded
    assert "- Own reliability: on-call, SLOs, incident reviews" in text
    assert "distributed systems & payments" in text
    assert text.endswith(
        "Seniority level: Mid-Senior level\nEmployment type: "
        "Full-time\nJob function: Engineering and Information Technology"
    )
    assert "Show more" not in text and "Apply" not in text.split("\n")[0]

    onsite = parse_guest_page(fixture("guest_onsite.html"))
    assert (onsite.apply_kind, onsite.apply_url) == (EASY_APPLY, "")
    assert onsite.location == "Hyderabad, Telangana, India"
    assert "- Python or Go" in onsite.description

    assert parse_guest_page("<html><body>Sign in</body></html>").apply_kind == UNKNOWN
    assert not parse_guest_page("").usable


def test_posted_times():
    assert posted_at("2 days ago", NOW) == NOW - timedelta(days=2)
    assert posted_at("1 week ago", NOW) == NOW - timedelta(weeks=1)
    assert posted_at("Reposted 3 hours ago", NOW) == NOW - timedelta(hours=3)
    assert posted_at("an hour ago", NOW) == NOW - timedelta(hours=1)
    assert posted_at("Just now", NOW) == NOW
    assert posted_at("", NOW) is None and posted_at("Over 200 applicants", NOW) is None


# --- the source -------------------------------------------------------------------- #
def test_find_reads_new_emails_dedups_and_enriches_slowly(db):
    gmail = FakeGmail(mails())
    linkedin = FakeLinkedIn(
        {
            UMBRELLA: (200, fixture("guest_onsite.html")),
            GLOBEX: (200, fixture("guest_offsite.html")),
        }
    )
    sleeps: list[float] = []
    alerts = source(gmail, linkedin, JobPostings(db), sleeps=sleeps)
    sync = JobSync(
        db, [alerts], score=None, today=lambda: NOW.date(), clock=lambda: NOW
    )
    report = asyncio.run(sync.find())

    # The first check looks back a week, for every LinkedIn job sender.
    query, since, _ = gmail.asked[0]
    assert since == NOW - FIRST_LOOKBACK
    assert all(sender in query for sender in SENDERS)
    # Globex is in both emails: one job. The application update is skipped.
    assert report.queued == 5 and report.errors == []
    assert alerts.last_run.emails == [
        "Jobs you may be interested in",
        "Your job alert for software engineer",
    ]
    assert linkedin.asked == [HOOLI, UMBRELLA, GLOBEX, ACME, INITECH]
    # Slowly, logged out: a pause between requests, never a cookie back.
    assert sleeps == [2.5] * 4
    assert all("cookie" not in r.headers for r in linkedin.requests)
    assert all(r.headers["accept"].startswith("text/html") for r in linkedin.requests)
    assert str(linkedin.requests[0].url) == GUEST_URL.format(id=HOOLI)
    run = alerts.last_run
    assert (run.jobs, run.known, run.enriched, run.missed) == (5, 0, 2, 3)
    assert run.stopped == ""

    stored = {p.external_id: p for p in sync.postings.by_state("new")}
    assert set(stored) == {HOOLI, UMBRELLA, GLOBEX, ACME, INITECH}
    assert all(p.source == "linkedin" for p in stored.values())
    globex = stored[GLOBEX]
    assert globex.url == f"https://www.linkedin.com/jobs/view/{GLOBEX}/"
    assert (globex.apply_kind, globex.apply_url) == (
        EXTERNAL,
        "https://careers.globex.com/jobs/98765?gh_src=linkedin&lang=en",
    )
    assert "Go and Java on Postgres" in globex.description
    assert globex.posted_at == NOW - timedelta(days=2)
    # The alert had no location for Umbrella: the guest page's is used.
    umbrella = stored[UMBRELLA]
    assert umbrella.apply_kind == EASY_APPLY
    assert umbrella.location == "Hyderabad, Telangana, India"
    # No guest page: the email's info is kept, and its Easy Apply badge.
    acme = stored[ACME]
    assert (acme.title, acme.company, acme.description) == (
        "Senior Backend Engineer",
        "Acme Payments",
        "",
    )
    assert acme.apply_kind == EASY_APPLY and stored[HOOLI].apply_kind == UNKNOWN

    # The next check asks from the last good one (a little before), and jobs
    # already stored aren't fetched again.
    linkedin.requests.clear()
    asyncio.run(sync.find(force=True))
    assert gmail.asked[1][1] == NOW - OVERLAP
    assert linkedin.asked == [] and alerts.last_run.known == 5


def test_a_job_stored_from_another_source_is_not_fetched(db):
    store = JobPostings(db)
    store.add(
        NewPosting(
            source="greenhouse",
            external_id="gh-1",
            url="https://boards.greenhouse.io/globex/jobs/1",
            title="Backend Engineer (Payments)",
            company="Globex Corporation",
            location="Bangalore",
        )
    )
    linkedin = FakeLinkedIn({})
    alerts = source(FakeGmail(mails()[2:]), linkedin, store)
    found = asyncio.run(alerts.find(since=NOW))
    assert [p.external_id for p in found] == [ACME, INITECH]
    assert linkedin.asked == [ACME, INITECH] and alerts.last_run.known == 1


@pytest.mark.parametrize(
    "reply, why",
    [
        ((429, "Too many requests"), "LinkedIn said 429"),
        ((999, ""), "LinkedIn said 999"),
        ((302, "https://www.linkedin.com/authwall?trk=x"), "LinkedIn asked to sign in"),
    ],
)
def test_being_slowed_down_stops_reading_pages_for_the_run(reply, why):
    linkedin = FakeLinkedIn(
        {UMBRELLA: (200, fixture("guest_onsite.html")), GLOBEX: reply}
    )
    alerts = source(FakeGmail(mails()), linkedin)
    found = asyncio.run(alerts.find(since=NOW))  # no error
    assert linkedin.asked == [HOOLI, UMBRELLA, GLOBEX]  # nothing after the stop
    assert alerts.last_run.stopped == why
    assert why in alerts.last_run.summary()
    by_id = {p.external_id: p for p in found}
    assert list(by_id) == [HOOLI, UMBRELLA, GLOBEX, ACME, INITECH]  # all kept
    assert by_id[UMBRELLA].apply_kind == EASY_APPLY
    assert (
        by_id[GLOBEX].description == ""
        and by_id[GLOBEX].company == "Globex Corporation"
    )


def test_reading_pages_is_capped_per_run():
    linkedin = FakeLinkedIn({})
    alerts = source(FakeGmail(mails()), linkedin, enrich_limit=2)
    found = asyncio.run(alerts.find(since=NOW))
    assert len(found) == 5 and linkedin.asked == [HOOLI, UMBRELLA]


def test_a_broken_email_doesnt_stop_the_others(monkeypatch):
    from daily_agent.sources import linkedin_alerts

    real = linkedin_alerts.parse_alert

    def flaky(markup, text=""):
        if "Top job picks" in markup:
            raise ValueError("odd markup")
        return real(markup, text)

    monkeypatch.setattr(linkedin_alerts, "parse_alert", flaky)
    alerts = source(FakeGmail(mails()), FakeLinkedIn({}), enrich_limit=0)
    found = asyncio.run(alerts.find(since=NOW))
    assert [p.external_id for p in found] == [ACME, GLOBEX, INITECH]


# --- finished emails go to Trash (#302) --------------------------------------------- #
class TidyGmail(FakeGmail):
    def __init__(self, found, *, allowed: bool = True, broken: bool = False) -> None:
        super().__init__(found)
        self.allowed, self.broken = allowed, broken
        self.trashed: list[str] = []

    async def can_trash(self) -> bool:
        return self.allowed

    async def trash(self, message_id: str) -> None:
        if self.broken:
            raise RuntimeError("Gmail said 500")
        self.trashed.append(message_id)


def _tidy(db, gmail, **kw):
    store = JobPostings(db)
    alerts = source(gmail, FakeLinkedIn({}), store, enrich_limit=0, **kw)
    sync = JobSync(
        db, [alerts], score=None, today=lambda: NOW.date(), clock=lambda: NOW
    )
    return store, alerts, sync


def test_an_email_goes_to_trash_once_all_its_jobs_are_dealt_with(db):
    empty = mail("m0", "Your job alert for software engineer", "<p>No jobs</p>")
    gmail = TidyGmail([*mails(), empty])
    store, alerts, sync = _tidy(db, gmail, trash=True)
    assert asyncio.run(sync.find()).errors == []
    assert gmail.trashed == []  # every job is still waiting
    assert "-is:starred" in gmail.asked[-1][0]

    jobs = {p.external_id: p.id for p in store.by_state("new")}
    store.skip(jobs[ACME], "no", now=NOW)
    store.skip(jobs[GLOBEX], "no", now=NOW)
    assert asyncio.run(alerts.tidy()) == 0  # Initech is still open
    store.skip(jobs[INITECH], "no", now=NOW)
    # m2 has other open jobs, m3 is an application update, m0 has no jobs.
    assert asyncio.run(alerts.tidy()) == 1
    assert gmail.trashed == ["m1"]


def test_an_email_with_a_job_not_in_the_inbox_stays(db):
    gmail = TidyGmail(mails())
    _, alerts, _ = _tidy(db, gmail, trash=True)
    assert asyncio.run(alerts.tidy()) == 0 and gmail.trashed == []


@pytest.mark.parametrize(
    ("allowed", "trash"), [(False, True), (True, False)], ids=["no scope", "off"]
)
def test_nothing_moves_without_permission_or_when_off(db, allowed, trash):
    gmail = TidyGmail(mails(), allowed=allowed)
    store, alerts, sync = _tidy(db, gmail, trash=trash)
    asyncio.run(sync.find())
    for posting in store.by_state("new"):
        store.skip(posting.id, "no", now=NOW)
    assert asyncio.run(alerts.tidy()) == 0 and gmail.trashed == []


def test_a_failed_tidy_is_noted_and_the_check_still_counts(db):
    gmail = TidyGmail(mails(), broken=True)
    store, _, sync = _tidy(db, gmail, trash=True)
    asyncio.run(sync.find())
    for posting in store.by_state("new"):
        store.skip(posting.id, "no", now=NOW)
    report = asyncio.run(sync.find(force=True))
    assert report.errors == ["linkedin: tidy: Gmail said 500"]
    state = store.source_state("linkedin")
    assert state.last_ok_at == NOW and not state.last_error


@pytest.mark.parametrize("scope", [f"other {MODIFY_SCOPE}", "other", None])
def test_gmail_trashes_one_message_and_knows_if_it_may(scope):
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            body = {"access_token": "t", "expires_in": 3600}
            return httpx.Response(200, json=body | ({"scope": scope} if scope else {}))
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={"id": "m1"})

    gmail = Gmail("c", "s", "r", transport=httpx.MockTransport(handler))
    assert asyncio.run(gmail.can_trash()) is (scope == f"other {MODIFY_SCOPE}")
    asyncio.run(gmail.trash("m1"))
    assert calls == [("POST", "/gmail/v1/users/me/messages/m1/trash")]


# --- wiring, the CLI and the page ------------------------------------------------- #
def test_the_source_is_wired_only_where_gmail_is_connected(db):
    plain = Settings(_env_file=None, db_path=db, gmail_refresh_token="")
    names = [s.name for s in cli._job_sync(plain, "claude-code:x").sources]
    assert "linkedin" not in names  # the careers boards (#194) are always there
    connected = Settings(
        _env_file=None,
        db_path=db,
        gmail_client_id="cid",
        gmail_client_secret="secret",
        gmail_refresh_token="refresh",
    )
    (found,) = [
        s
        for s in cli._job_sync(connected, "claude-code:x").sources
        if s.name == "linkedin"
    ]
    assert isinstance(found, LinkedInAlerts) and found.trash
    assert "LinkedIn's job alert emails" in cli._GMAIL_GUIDE


@pytest.fixture
def gmail_env(db, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DAILY_AGENT_DB_PATH", db)
    for name, value in (
        ("CLIENT_ID", "cid"),
        ("CLIENT_SECRET", "s"),
        ("REFRESH_TOKEN", "r"),
    ):
        monkeypatch.setenv(f"DAILY_AGENT_GMAIL_{name}", value)
    asked = []

    async def search(self, query, *, since=None, limit=50):
        asked.append(since)
        return mails()

    monkeypatch.setattr(gmail_module.Gmail, "search", search)
    cli.get_settings.cache_clear()
    yield asked
    cli.get_settings.cache_clear()


def test_the_dry_run_prints_what_it_would_add_and_stores_nothing(db, gmail_env):
    ran = CliRunner().invoke(
        cli.app, ["jobs", "alerts", "--dry-run", "--days", "3", "--enrich", "0"]
    )
    assert ran.exit_code == 0, ran.output
    out = ran.output
    assert "2 LinkedIn job email(s) in the last 3 day(s):" in out
    assert "Your job alert for software engineer" in out
    assert "Your application was sent" not in out
    assert "Would add 5 job(s):" in out
    assert (
        "Acme Payments — Senior Backend Engineer · Bengaluru, Karnataka, India (Hybrid)"
        in out
    )
    assert "[LinkedIn Easy Apply]" in out
    assert f"https://www.linkedin.com/jobs/view/{GLOBEX}/" in out
    assert "Dry run: nothing was stored." in out
    expected = datetime.now(timezone.utc) - timedelta(days=3) - OVERLAP
    assert abs(gmail_env[0] - expected) < timedelta(minutes=1)
    assert JobPostings(db).counts_by_source() == {}

    sources = CliRunner().invoke(cli.app, ["jobs", "sources"])
    assert "No job sources have been checked yet." in sources.output


def test_the_alerts_command_stores_and_sources_shows_it(db, gmail_env, monkeypatch):
    real = cli._linkedin_alerts

    def no_pages(settings):  # no LinkedIn requests from a test
        found = real(settings)
        found.enrich_limit = 0
        return found

    monkeypatch.setattr(cli, "_linkedin_alerts", no_pages)
    ran = CliRunner().invoke(cli.app, ["jobs", "alerts"])
    assert ran.exit_code == 0, ran.output
    assert "Found 5 new job(s)" in ran.output
    assert JobPostings(db).counts_by_source() == {"linkedin": 5}
    shown = CliRunner().invoke(cli.app, ["jobs", "sources"])
    assert "LinkedIn: last checked" in shown.output
    assert "found 5 new; 5 job(s) in all" in shown.output


def test_the_alerts_command_needs_gmail(db, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DAILY_AGENT_DB_PATH", db)
    monkeypatch.setenv("DAILY_AGENT_GMAIL_REFRESH_TOKEN", "")
    cli.get_settings.cache_clear()
    try:
        ran = CliRunner().invoke(cli.app, ["jobs", "alerts", "--dry-run"])
        sources = CliRunner().invoke(cli.app, ["jobs", "sources"])
    finally:
        cli.get_settings.cache_clear()
    assert ran.exit_code == 1 and "Gmail isn't connected" in ran.output
    assert "Gmail isn't connected on this machine" in sources.output


def test_the_jobs_page_hint_until_linkedin_jobs_arrive(db):
    client = TestClient(create_app(db), follow_redirects=False)
    page = client.get("/jobs").text
    assert (
        "Connect Gmail first" in page and "daily-agent messages connect gmail" in page
    )
    assert "Turn on LinkedIn job alerts" not in page

    MessageStore(db).set_sync_state("gmail", account="me@example.com")
    JobProfile(db).save({"roles": "Backend, SDE-2", "locations": "Bengaluru"})
    page = client.get("/jobs").text
    assert "Turn on LinkedIn job alerts" in page and "Connect Gmail first" not in page
    assert "Set alert → Email, Daily" in page
    assert "for Backend, SDE-2 in Bengaluru" in page

    JobPostings(db).add(
        NewPosting(
            source="linkedin",
            external_id=ACME,
            url=f"https://www.linkedin.com/jobs/view/{ACME}/",
            title="Senior Backend Engineer",
            company="Acme Payments",
        )
    )
    page = client.get("/jobs").text
    assert (
        "Turn on LinkedIn job alerts" not in page and "Connect Gmail first" not in page
    )
