"""Jobs applied to on their site by the Mac (#238, #240), shown with Instahyre:
one job's attempt (button, status checks, outcomes, stops, dry run), the
Ask-loop step (which jobs, the daily limit, how each outcome moves the job,
sign-outs, errors), resume work skipping them, /jobs hiding them until
applied, and the wiring. Naukri's own attempt is in test_naukri_apply.py.
Offline: a fake browser shaped like Instahyre's page and answers (seen on
2026-12-04); tmp_path SQLite (or Postgres in CI)."""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from daily_agent import cli
from daily_agent.feed.job_postings import (
    APPLIED as STATE_APPLIED,
)
from daily_agent.feed.job_postings import (
    APPROVED,
    FAILED as STATE_FAILED,
    READY,
    SCORED,
    SKIPPED,
    JobPostings,
    NewPosting,
)
from daily_agent.feed.job_search import JobSearch
from daily_agent.sources import job_portals
from daily_agent.sources.portal_apply import InstahyreApply
from daily_agent.sources.job_portals import (
    ALREADY,
    APPLIED,
    CLOSED,
    DECLINED,
    FAILED,
    INSTAHYRE,
    INSTAHYRE_APPLY_BUTTON,
    INSTAHYRE_APPLY_CAPTURE,
    WOULD_APPLY,
    Fetched,
    Loaded,
    PortalStopped,
    instahyre_apply,
)
from daily_agent.web.app import create_app

NOW = datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc)
IST = timezone(timedelta(hours=5, minutes=30))


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "instahyre.db")


def ih_url(job_id: int) -> str:
    return f"https://www.instahyre.com/job-{job_id}-backend-engineer-at-acme-bangalore/"


class FakeInstahyre:
    """Instahyre for one session: each job's page, its status (0 pending, 1
    applied, 2 declined; ``None``: closed), and what Apply now does."""

    def __init__(self, statuses=None, *, button=True, on_click=None, page=None):
        self.statuses = dict(statuses or {})
        self.button = button
        self.on_click = on_click  # job id -> list[Fetched] ("" = default)
        self.page = page  # a Loaded every page answers with (sign-outs)
        self.calls: list[tuple] = []
        self.opened = 0
        self._at = ""

    @asynccontextmanager
    async def __call__(self):
        self.opened += 1
        yield self

    async def goto(self, url, *, capture=""):
        self.calls.append(("goto", url))
        self._at = re.search(r"/job-(\d+)-", url).group(1)
        return self.page or Loaded(url, "Backend Engineer job at Acme - Instahyre")

    async def fetch(self, url, *, method="GET", body=None, headers=None):
        self.calls.append(("fetch", url))
        job_id = url.rstrip("/").rsplit("/", 1)[1]
        status = self.statuses.get(job_id, 0)
        if status is None:
            return Fetched(404, {"detail": "Not found"})
        if status == "logged_out":
            return Fetched(401, {"logged_out": True})
        return Fetched(
            200,
            {"id": int(job_id), "is_active": True, "opp_interview_status": status},
        )

    async def has(self, selector):
        self.calls.append(("has", selector))
        return self.button

    async def click(self, selector, *, capture=""):
        self.calls.append(("click", selector, capture))
        if not self.button:
            return None
        if self.on_click is not None:
            return self.on_click(self._at)
        self.statuses[self._at] = 1  # Instahyre has it as applied now
        return [Fetched(200, {"opp_id": 1, "applied_on": "2026-12-04"})]


def attempt(fake, job_id=493219, **kw):
    return asyncio.run(instahyre_apply(fake, str(job_id), ih_url(job_id), **kw))


# --- one job --------------------------------------------------------------------- #
def test_apply_clicks_apply_now_and_checks_it_took():
    fake = FakeInstahyre()
    assert attempt(fake).outcome == APPLIED
    clicks = [c for c in fake.calls if c[0] == "click"]
    assert clicks == [("click", INSTAHYRE_APPLY_BUTTON, INSTAHYRE_APPLY_CAPTURE)]
    assert "submitChoice(opp, true)" in INSTAHYRE_APPLY_BUTTON
    # The status was checked before and after the click.
    fetches = [c for c in fake.calls if c[0] == "fetch"]
    assert len(fetches) == 2 and fetches[0][1].endswith("/employer_public_jobs/493219")


@pytest.mark.parametrize(
    ("status", "outcome", "why"),
    [
        (1, ALREADY, ""),
        (2, DECLINED, "You said Not interested on Instahyre"),
        (None, CLOSED, "No longer open on Instahyre"),
    ],
)
def test_jobs_already_settled_on_instahyre_are_not_clicked(status, outcome, why):
    fake = FakeInstahyre({"493219": status})
    got = attempt(fake)
    assert (got.outcome, got.why) == (outcome, why)
    assert not [c for c in fake.calls if c[0] == "click"]


def test_no_button_fails_with_why():
    got = attempt(FakeInstahyre(button=False))
    assert got == job_portals.Attempt(FAILED, "Instahyre showed no Apply now button")


def test_apply_answered_ok_counts_even_if_the_status_lags():
    fake = FakeInstahyre(on_click=lambda _id: [Fetched(201, {"opp_id": 9})])
    assert attempt(fake).outcome == APPLIED


def test_apply_refused_or_silent_fails_with_what_instahyre_said():
    said = FakeInstahyre(
        on_click=lambda _id: [Fetched(400, {"error": "Profile incomplete"})]
    )
    got = attempt(said)
    assert got.outcome == FAILED and "Profile incomplete" in got.why
    silent = attempt(FakeInstahyre(on_click=lambda _id: []))
    assert silent.outcome == FAILED and "sent nothing" in silent.why


def test_signed_out_raises():
    login = Loaded("https://www.instahyre.com/login/?next=/job-1/", "Login - Instahyre")
    with pytest.raises(PortalStopped, match="Signed out of Instahyre"):
        attempt(FakeInstahyre(page=login))
    with pytest.raises(PortalStopped, match="Signed out of Instahyre"):
        attempt(FakeInstahyre({"493219": "logged_out"}))
    refused = FakeInstahyre(on_click=lambda _id: [Fetched(403, {"detail": "no"})])
    with pytest.raises(PortalStopped, match="Instahyre refused"):
        attempt(refused)


def test_dry_run_only_looks_for_the_button():
    fake = FakeInstahyre()
    assert attempt(fake, dry_run=True).outcome == WOULD_APPLY
    assert not [c for c in fake.calls if c[0] == "click"]
    assert attempt(FakeInstahyre(button=False), dry_run=True).outcome == FAILED


def test_not_an_instahyre_link_is_never_opened():
    fake = FakeInstahyre()
    got = asyncio.run(instahyre_apply(fake, "1", "https://evil.example/job-1-x/"))
    assert got.outcome == FAILED and fake.calls == []


# --- the Ask-loop step ---------------------------------------------------------- #
def add(db, job_id, *, source=INSTAHYRE, score=80, state=SCORED, company="Acme"):
    store = JobPostings(db)
    url = {
        INSTAHYRE: ih_url(job_id),
        "naukri": f"https://www.naukri.com/job-listings-x-{job_id}",
    }.get(source, f"https://www.linkedin.com/jobs/view/{job_id}")
    posting = store.add(
        NewPosting(
            source=source,
            external_id=str(job_id),
            url=url,
            title=f"Backend Engineer {job_id}",
            company=f"{company} {job_id}",
            location="Bangalore",
        ),
        now=NOW,
    )
    if score is not None:
        posting = store.score(posting.id, score, ["fit"], [], min_score=60, now=NOW)
    if state == APPROVED:
        posting = store.approve(posting.id, now=NOW)
    elif state == READY:
        posting = store.mark_ready(posting.id, now=NOW)
    return posting


async def _no_sleep(_s):
    return None


def applier(db, fake, clock=None, **kw):
    clock = clock or [NOW]
    return InstahyreApply(
        db,
        browser=fake,
        sleep=_no_sleep,
        zone=IST,
        clock=lambda: clock[0],
        **kw,
    )


def test_waiting_is_instahyre_good_fits_and_approved_ones_best_first(db):
    good = add(db, 1, score=90)
    ok = add(db, 2, score=70)
    approved = add(db, 3, score=55, state=APPROVED)  # the reader wanted it
    ready = add(db, 4, score=65, state=READY)
    add(db, 5, score=40)  # below the minimum: skipped when scored
    add(db, 6, score=None)  # not scored yet
    add(db, 7, source="naukri", score=95)  # not Instahyre
    step = applier(db, FakeInstahyre())
    assert [p.id for p in step.waiting()] == [good.id, ok.id, ready.id, approved.id]


def test_a_pass_applies_and_moves_each_job_on(db):
    applied = add(db, 1, score=90)
    already = add(db, 2, score=85)
    declined = add(db, 3, score=80)
    fake = FakeInstahyre({"2": 1, "3": 2})
    step = applier(db, fake, per_run=5)
    report = asyncio.run(step.run_once())
    assert (report.checked, report.written, report.remaining) == (3, 2, 0)
    store = JobPostings(db)
    for posting in (applied, already):
        after = store.get(posting.id)
        assert after.state == STATE_APPLIED and after.company_id
    company = JobSearch(db).company(store.get(applied.id).company_id)
    assert company.stage == "applied" and company.source == "Instahyre"
    assert company.applied_on == "2026-12-04"  # the local (India) day
    gone = store.get(declined.id)
    assert gone.state == SKIPPED and "Not interested" in gone.skip_reason
    assert fake.opened == 1  # one browser for the pass


def test_failed_attempt_is_handed_back_with_why(db):
    posting = add(db, 1, score=90)
    step = applier(db, FakeInstahyre(button=False))
    report = asyncio.run(step.run_once())
    after = JobPostings(db).get(posting.id)
    assert after.state == STATE_FAILED
    assert after.skip_reason == "Instahyre showed no Apply now button"
    assert report.failed == 1
    assert step.waiting() == []  # not tried again until the reader says so


def test_per_run_and_per_day_limits(db):
    for n in range(1, 6):
        add(db, n, score=90 - n)
    clock = [NOW]
    step = applier(db, FakeInstahyre(), clock=clock, per_run=2, per_day=3)
    assert asyncio.run(step.run_once()).written == 2
    assert asyncio.run(step.run_once()).written == 1  # today's third
    third = asyncio.run(step.run_once())
    assert third.written == 0 and third.checked == 0 and third.remaining == 2
    assert step.applied_today() == 3
    clock[0] = NOW + timedelta(days=1)  # a new local day
    assert asyncio.run(step.run_once()).written == 2


def test_sign_out_is_recorded_on_the_source_and_stops_trying(db):
    add(db, 1, score=90)
    add(db, 2, score=85)
    login = Loaded("https://www.instahyre.com/login/", "Login - Instahyre")
    fake = FakeInstahyre(page=login)
    step = applier(db, fake, per_run=5)
    report = asyncio.run(step.run_once())
    assert report.errors and "Signed out of Instahyre" in report.errors[0]
    assert len([c for c in fake.calls if c[0] == "goto"]) == 1
    state = JobPostings(db).source_state(INSTAHYRE)
    assert state.last_error.startswith("Signed out of Instahyre")
    # Nothing is tried while signed out; a good check (after `jobs login`)
    # clears it.
    assert asyncio.run(step.run_once()).checked == 0
    JobPostings(db).record_check(INSTAHYRE, now=NOW, found=0)
    step.browser = FakeInstahyre()
    assert asyncio.run(step.run_once()).written == 2


def test_browser_that_wont_open_waits_a_while(db):
    add(db, 1, score=90)

    @asynccontextmanager
    async def broken():
        raise RuntimeError("ProcessSingleton: profile in use\nmore")
        yield  # pragma: no cover

    clock = [NOW]
    step = applier(db, broken, clock=clock)
    report = asyncio.run(step.run_once())
    assert report.errors == ["instahyre apply: ProcessSingleton: profile in use"]
    step.browser = FakeInstahyre()
    assert asyncio.run(step.run_once()).checked == 0  # still waiting
    clock[0] = NOW + timedelta(minutes=31)
    assert asyncio.run(step.run_once()).written == 1


def test_a_job_that_keeps_erroring_is_handed_back(db):
    posting = add(db, 1, score=90)

    class Flaky(FakeInstahyre):
        async def goto(self, url, *, capture=""):
            raise TimeoutError("Timeout 45000ms exceeded")

    clock = [NOW]
    step = applier(db, Flaky(), clock=clock)
    for n in range(3):
        clock[0] = NOW + timedelta(hours=n)
        report = asyncio.run(step.run_once())
        assert report.failed == 1
    after = JobPostings(db).get(posting.id)
    assert after.state == STATE_FAILED and "Timeout" in after.skip_reason


def test_dry_run_changes_nothing(db):
    posting = add(db, 1, score=90)
    fake = FakeInstahyre()
    step = applier(db, fake)
    asyncio.run(step.run_once(dry_run=True))
    assert [t.attempt.outcome for t in step.tried] == [WOULD_APPLY]
    assert JobPostings(db).get(posting.id).state == SCORED
    assert not [c for c in fake.calls if c[0] == "click"]


def test_nothing_waiting_opens_no_browser(db):
    add(db, 1, source="naukri", score=90)
    fake = FakeInstahyre()
    assert asyncio.run(applier(db, fake).run_once()).checked == 0
    assert fake.opened == 0


# --- resume work skips them ------------------------------------------------------- #
def test_resume_prep_and_tailoring_leave_instahyre_jobs_alone(db):
    from daily_agent.feed.resume_prep import ResumePrep
    from daily_agent.feed.resume_tailoring import TailorStore

    ih = add(db, 1, score=90, state=APPROVED)
    other = add(db, 2, source="linkedin", score=90, state=APPROVED)

    async def never(_request):
        raise AssertionError("not called")

    prep = ResumePrep(db, never, today=lambda: date(2026, 12, 4), clock=lambda: NOW)
    prep.queue("fingerprint")
    assert prep.store._raw(ih.id) is None
    assert prep.store._raw(other.id) is not None
    assert TailorStore(db).get(ih.id) is None


# --- /jobs ------------------------------------------------------------------------- #
def test_jobs_page_hides_instahyre_jobs_until_applied(db):
    waiting = add(db, 1, score=90, company="Hidden")
    add(db, 2, source="linkedin", score=90, company="Shown")
    failed = add(db, 3, score=88, company="Handed")
    JobPostings(db).mark_failed(failed.id, "Instahyre showed no Apply now button")
    client = TestClient(create_app(db), follow_redirects=False)
    page = client.get("/jobs").text
    assert "Shown 2" in page and "Hidden 1" not in page
    assert "1 Instahyre job the Mac will apply to on the site itself" in page
    assert 'Matches <span class="count">1</span>' in page
    ready = client.get("/jobs?tab=ready").text
    assert "Handed 3" in ready and "Instahyre showed no Apply now button" in ready
    store = JobPostings(db)
    store.mark_applied(waiting.id, JobSearch(db), today=date(2026, 12, 4))
    applied = client.get("/jobs?tab=applied").text
    assert "Hidden 1" in applied
    assert "the Mac will apply to" not in client.get("/jobs").text


# --- wiring ------------------------------------------------------------------------ #
def test_wired_only_where_a_session_was_saved_and_on(monkeypatch, tmp_path, db):
    settings = SimpleNamespace(
        db=db,
        job_portals=True,
        instahyre_apply=True,
        job_min_score=70,
        instahyre_apply_per_day=4,
        timezone="Asia/Kolkata",
    )
    monkeypatch.setattr(job_portals, "PROFILE_DIR", tmp_path / "missing")
    assert cli._instahyre_apply(settings) is None
    saved = tmp_path / "jobs-browser"
    saved.mkdir()
    monkeypatch.setattr(job_portals, "PROFILE_DIR", saved)
    step = cli._instahyre_apply(settings)
    assert (step.min_score, step.per_day) == (70, 4)
    settings.instahyre_apply = False
    assert cli._instahyre_apply(settings) is None
