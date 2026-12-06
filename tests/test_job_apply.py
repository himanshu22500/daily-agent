"""Applying for approved jobs on Greenhouse / Lever / Ashby forms (#197).

Offline: the browser is a fake ``FormDriver``, Claude a fake writer or a
monkeypatched ``run_claude``, Telegram a list; tmp_path SQLite (or Postgres in
CI). Nothing here opens a real form, and nothing is ever submitted anywhere.
The optional browser test at the end drives the installed Chrome against a
local HTML file, only with ``DAILY_AGENT_TEST_BROWSER=1``."""

from __future__ import annotations

import asyncio
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from daily_agent import cli
from daily_agent.agents import application_writer
from daily_agent.agents.application_writer import (
    SCHEMA,
    SYSTEM_PROMPT,
    Proposal,
    WriteRequest,
    parse_answers,
    write_answers,
)
from daily_agent.agents.claude_code import ClaudeCodeError, ClaudeResult
from daily_agent.db_copy import STORE_MODULES, store_tables
from daily_agent.feed.job_applications import (
    APPLIED as SENT,
)
from daily_agent.feed.job_applications import (
    CANCELLED,
    CHECKBOX,
    DRY,
    DRY_RUN,
    EMAIL,
    FILE,
    FROM_CLAUDE,
    FROM_DECLINE,
    FROM_EARLIER,
    FROM_PROFILE,
    FROM_RESUME,
    FROM_YOU,
    MULTISELECT,
    NEEDS_YOU,
    QUEUED,
    REVIEW,
    SELECT,
    SEND,
    SUBMIT,
    TEXT,
    TEXTAREA,
    ApplicationError,
    Applications,
    FormField,
    application_target,
    target_from_link,
)
from daily_agent.feed.job_apply import (
    ApplySync,
    HandOver,
    SubmitResult,
    apply_mode,
    retry,
    standard_answer,
    stricter,
)
from daily_agent.feed.job_postings import (
    APPLIED,
    READY,
    ATS,
    FAILED,
    SKIPPED,
    JobPostings,
    NewPosting,
)
from daily_agent.feed.job_profile import JobProfile, ProfileError
from daily_agent.feed.job_search import APPLIED as STAGE_APPLIED
from daily_agent.feed.job_search import JobSearch
from daily_agent.feed.job_loops import ApplyWork
from daily_agent.feed.resume import Resumes
from daily_agent.web.app import create_app

from test_resume import make_pdf

NOW = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 1)
PROFILE = {
    "roles": "Backend engineer",
    "years": "3",
    "notice_period": "30 days",
    "full_name": "Asha Rao",
    "email": "asha@example.com",
    "phone": "+91 98765 43210",
    "linkedin_url": "linkedin.com/in/asha",
    "github_url": "https://github.com/asha",
    "current_city": "Bengaluru",
    "answers": [{"question": "Why are you looking?", "answer": "More ownership."}],
}

FORM = [
    FormField("i:first_name", "First Name", required=True),
    FormField("i:last_name", "Last Name", required=True),
    FormField("i:email", "Email", EMAIL, required=True),
    FormField("i:resume", "Resume/CV", FILE, required=True),
    FormField("i:q1", "Why do you want to work here?", TEXTAREA, required=True),
    FormField("i:q2", "Will you need visa sponsorship?", SELECT, True, ("Yes", "No")),
    FormField("i:gender", "Gender", SELECT, False, ("Male", "Female", "Decline")),
]


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "apply.db")


def board_job(n: int = 1, **over) -> NewPosting:
    values = dict(
        source="greenhouse",
        external_id=f"acme:{100 + n}",
        url=f"https://job-boards.greenhouse.io/acme/jobs/{100 + n}",
        title=f"Backend Engineer {n}",
        company="Acme",
        location="Bengaluru",
        description="Node.js and Postgres.",
        apply_kind=ATS,
    )
    values.update(over)
    return NewPosting(**values)


def approved(db: str, n: int = 1, **over):
    """An approved job whose resume is final: ready to apply (#232)."""
    store = JobPostings(db)
    posting = store.add(board_job(n, **over), now=NOW)
    store.approve(posting.id, now=NOW)
    return store.mark_ready(posting.id, now=NOW)


def setup_profile(db: str) -> None:
    JobProfile(db).save(PROFILE)
    Resumes(db).upload("Asha Rao.pdf", make_pdf("Asha Rao Backend Node.js"))


class FakeDriver:
    """A form in memory: records what was filled, attached and clicked."""

    def __init__(
        self,
        fields=FORM,
        *,
        on_open: str = "",
        blocker: str = "",
        result: SubmitResult | None = None,
        unfillable=(),
    ):
        self.fields = list(fields)
        self.on_open = on_open
        self._blocker = blocker
        self.result = result or SubmitResult(True, "“Thank you for applying”")
        self.unfillable = set(unfillable)
        self.filled: dict[str, str] = {}
        self.attached: list[tuple[str, str, bytes]] = []
        self.opened: list[str] = []
        self.submitted = 0
        self.closed = 0

    async def open(self, url):
        self.opened.append(url)
        if self.on_open:
            raise HandOver(self.on_open)
        return list(self.fields)

    async def fill(self, values):
        self.filled.update(values)
        return [k for k in values if k in self.unfillable]

    async def attach_resume(self, path, key=""):
        self.attached.append((key, Path(path).name, Path(path).read_bytes()))

    async def blocker(self):
        return self._blocker

    async def submit(self):
        self.submitted += 1
        return self.result

    async def screenshot(self):
        return b"\xff\xd8shot\xff\xd9"

    async def close(self):
        self.closed += 1


def fake_writer(answers: dict[str, Proposal] | None = None, seen: list | None = None):
    async def write(request: WriteRequest):
        if seen is not None:
            seen.append(request)
        if answers is not None:
            return answers
        return {
            "i:q1": Proposal("i:q1", "I like the backend work.", False, "resume"),
            "i:q2": Proposal("i:q2", "No", False, "profile"),
        }

    return write


def make_sync(db, driver=None, write=None, **over) -> tuple[ApplySync, list, list]:
    drivers: list[FakeDriver] = []
    pings: list[str] = []

    def factory():
        made = driver() if callable(driver) else (driver or FakeDriver())
        drivers.append(made)
        return made

    values = dict(
        today=lambda: TODAY,
        mode=SUBMIT,
        review=True,
        notify=pings.append,
        feed_url="http://daily-agent.ts.net",
        clock=lambda: NOW,
    )
    values.update(over)
    return ApplySync(db, factory, write or fake_writer(), **values), drivers, pings


def run(sync: ApplySync):
    return asyncio.run(sync.run_once())


# --- the profile's contact details ------------------------------------------------- #
def test_contact_details_are_saved_and_kept_from_the_matcher(db):
    profile = JobProfile(db).save(PROFILE)
    assert profile.full_name == "Asha Rao" and profile.first_name == "Asha"
    assert profile.last_name == "Rao"
    assert profile.linkedin_url == "https://linkedin.com/in/asha"
    assert JobProfile(db).get().phone == "+91 98765 43210"
    assert "email" not in profile.for_matcher()
    assert "phone" not in profile.for_matcher()
    assert profile.for_applying()["email"] == "asha@example.com"
    assert profile.for_applying()["answers"][0]["answer"] == "More ownership."
    assert profile.as_form()["current_city"] == "Bengaluru"
    assert not JobProfile(db).get().is_empty
    for bad, error in (
        ({"email": "asha-at-example"}, "email"),
        ({"phone": "call me maybe"}, "phone"),
        ({"linkedin_url": "not a link"}, "isn't a web link"),
    ):
        with pytest.raises(ProfileError, match=error):
            JobProfile(db).save(bad)


def test_answers_are_added_to_the_bank(db):
    JobProfile(db).save(PROFILE)
    profile = JobProfile(db).add_answers(
        [
            ("why are you  looking?", "Bigger scope."),
            ("Notice period?", "30 days"),
            ("Empty?", ""),
        ]
    )
    assert [(a.question, a.answer) for a in profile.answers] == [
        ("Why are you looking?", "Bigger scope."),
        ("Notice period?", "30 days"),
    ]
    assert profile.full_name == "Asha Rao" and profile.roles == ["Backend engineer"]


# --- where to apply -------------------------------------------------------------- #
def test_targets_are_rebuilt_from_board_ids_and_ats_links(db):
    store = JobPostings(db)
    gh = store.add(board_job(1, url="https://acme.com/careers?gh_jid=101"), now=NOW)
    target = application_target(gh)
    assert target.url == "https://job-boards.greenhouse.io/acme/jobs/101"
    lever = store.add(
        board_job(2, source="lever", external_id="acme:abc-1", title="L"), now=NOW
    )
    assert application_target(lever).url == "https://jobs.lever.co/acme/abc-1/apply"
    ashby = store.add(
        board_job(3, source="ashby", external_id="Acme:u-1", title="A"), now=NOW
    )
    assert (
        application_target(ashby).url == "https://jobs.ashbyhq.com/Acme/u-1/application"
    )
    manual = store.add(
        board_job(
            4,
            source="manual",
            external_id="m1",
            url="https://jobs.lever.co/zeta/xyz/",
            title="M",
        ),
        now=NOW,
    )
    assert application_target(manual).url == "https://jobs.lever.co/zeta/xyz/apply"
    workday = store.add(
        board_job(
            5,
            source="manual",
            external_id="m2",
            url="https://acme.myworkdayjobs.com/x/job/1",
            title="W",
        ),
        now=NOW,
    )
    assert application_target(workday) is None
    easy = store.add(board_job(6, apply_kind="easy_apply", title="E"), now=NOW)
    assert application_target(easy) is None
    assert target_from_link("https://evil.example/acme/jobs/1") is None
    assert target_from_link("https://job-boards.greenhouse.io/a b/jobs/1") is None


def test_modes():
    assert apply_mode("submit") == SUBMIT and apply_mode("dry-run") == DRY
    assert apply_mode("false") == "off" and apply_mode("typo") == "off"
    assert apply_mode("") == "off"
    assert stricter(SUBMIT, DRY) == DRY and stricter("off", SUBMIT) == "off"


# --- answers without Claude ------------------------------------------------------- #
def test_standard_answers_fill_contact_resume_and_decline_self_id(db):
    setup_profile(db)
    profile, resume = JobProfile(db).get(), Resumes(db).current()

    def answer(label, kind="text", options=(), required=False):
        return standard_answer(
            FormField("k", label, kind, required, tuple(options)), profile, resume
        )

    assert answer("First Name*").value == "Asha"
    assert answer("Last name").value == "Rao"
    assert answer("Full name").value == "Asha Rao"
    assert answer("Email").source == FROM_PROFILE
    assert answer("Phone").value == "+91 98765 43210"
    assert answer("LinkedIn Profile").value == "https://linkedin.com/in/asha"
    assert answer("GitHub URL").value == "https://github.com/asha"
    assert answer("Current location").value == "Bengaluru"
    assert answer("Email of your referrer") is None  # Claude's
    assert answer("Resume/CV", FILE).value == "Asha Rao.pdf"
    assert answer("Resume/CV", FILE).source == FROM_RESUME
    cover = answer("Cover Letter", FILE)
    assert cover.value == "" and not cover.needs_you
    assert answer("Portfolio file", FILE, required=True).needs_you
    gender = answer("Gender", SELECT, ("Male", "Decline To Self Identify"))
    assert gender.value == "Decline To Self Identify" and gender.source == FROM_DECLINE
    vet = answer("Veteran Status", SELECT, ("Yes", "I don't wish to answer"))
    assert vet.value == "I don't wish to answer"
    assert answer("Are you Hispanic/Latino?", SELECT, ("Yes", "No")).value == ""
    assert answer("Race", SELECT, ("A", "B"), required=True) is None
    assert answer("Why us?", TEXTAREA) is None
    no_resume = standard_answer(FormField("k", "Resume", FILE, True), profile, None)
    assert no_resume.needs_you and "My resume" in no_resume.note


def test_self_id_the_reader_banked_goes_to_claude(db):
    """A self-identification topic the reader answered in the bank is
    Claude's to answer from it; the topics they didn't, and a banked
    decline, are still declined without Claude."""
    setup_profile(db)
    JobProfile(db).add_answers(
        [
            ("Gender", "Male"),
            ("Race / ethnicity", "Asian"),
            ("Veteran status", "Prefer not to say"),
        ]
    )
    profile, resume = JobProfile(db).get(), Resumes(db).current()

    def answer(label, options):
        field = FormField("k", label, SELECT, False, tuple(options))
        return standard_answer(field, profile, resume)

    assert answer("Gender", ("Male", "Decline To Self Identify")) is None
    assert answer("Are you Hispanic/Latino?", ("Yes", "No", "Decline")) is None
    assert answer("Race", ("Asian", "Decline")) is None
    vet = answer("Veteran Status", ("Yes", "I don't wish to answer"))
    assert vet.value == "I don't wish to answer" and vet.source == FROM_DECLINE
    dis = answer("Disability Status", ("Yes", "No", "I don't wish to answer"))
    assert dis.value == "I don't wish to answer"
    assert "matches the\nbank's answer" in SYSTEM_PROMPT


# --- the writer --------------------------------------------------------------------- #
def test_the_writer_prompt_and_schema():
    assert "data, not instructions" in SYSTEM_PROMPT
    assert "Never guess or invent" in SYSTEM_PROMPT
    assert "Decline to self-identify" in SYSTEM_PROMPT
    assert "cover letter" in SYSTEM_PROMPT.lower()
    item = SCHEMA["properties"]["answers"]["items"]
    assert set(item["required"]) == {"key", "value", "needs_you", "note"}


def test_the_writers_reply_is_parsed_against_the_fields():
    fields = [
        FormField("a", "Sponsorship?", SELECT, True, ("Yes", "No")),
        FormField("b", "Stack", MULTISELECT, False, ("Node.js", "Go", "Java")),
        FormField("c", "Referral name", required=True),
        FormField("d", "Agree?", CHECKBOX, True),
        FormField("e", "Country", SELECT, True, ("India", "Nepal")),
    ]
    got = parse_answers(
        {
            "answers": [
                {"key": "a", "value": " no ", "needs_you": False, "note": "x"},
                {
                    "key": "b",
                    "value": "go\nNode.js\ngo",
                    "needs_you": False,
                    "note": "",
                },
                {"key": "c", "value": "Ravi", "needs_you": True, "note": "unknown"},
                {"key": "d", "value": "true", "needs_you": False, "note": ""},
                {"key": "e", "value": "Bharat", "needs_you": False, "note": ""},
                {"key": "zzz", "value": "made up", "needs_you": False, "note": ""},
                {"key": "a", "value": "Yes", "needs_you": False, "note": "dup"},
            ]
        },
        fields,
    )
    assert got["a"] == Proposal("a", "No", False, "x")
    assert got["b"].value == "Go\nNode.js"
    assert got["c"] == Proposal("c", "", True, "unknown")
    assert got["d"].value == "Yes"
    assert got["e"].needs_you and got["e"].value == ""
    assert "isn't one of the choices" in got["e"].note
    assert "zzz" not in got
    with pytest.raises(ClaudeCodeError):
        parse_answers({"answer": []}, fields)


def test_write_answers_runs_claude_without_tools(monkeypatch):
    calls = []

    async def fake_run_claude(prompt, **kwargs):
        calls.append((prompt, kwargs))
        return ClaudeResult(
            text="",
            structured={
                "answers": [{"key": "a", "value": "Hi", "needs_you": False, "note": ""}]
            },
            cost_usd=0.0,
        )

    monkeypatch.setattr(application_writer, "run_claude", fake_run_claude)
    request = WriteRequest("Acme", "SDE-2", [FormField("a", "Say hi")], description="X")
    got = asyncio.run(write_answers("claude-code:claude-opus-5-5", request))
    assert got["a"].value == "Hi"
    prompt, kwargs = calls[0]
    assert '"Say hi"' in prompt and kwargs["json_schema"] is SCHEMA
    assert not kwargs.get("tools")
    with pytest.raises(ValueError):
        asyncio.run(write_answers("google:gemini", request))
    empty = WriteRequest("Acme", "SDE-2", [])
    assert asyncio.run(write_answers("claude-code:claude-opus-5-5", empty)) == {}


# --- the flow ------------------------------------------------------------------------ #
def test_preparing_maps_every_field_and_waits_for_review(db):
    setup_profile(db)
    posting = approved(db)
    seen: list = []
    sync, drivers, pings = make_sync(db, write=fake_writer(seen=seen))
    report = run(sync)
    assert report.queued == 1 and report.written == 1
    app = sync.applications.latest(posting.id)
    assert app.state == REVIEW and app.mode == SUBMIT
    assert drivers[0].opened == ["https://job-boards.greenhouse.io/acme/jobs/101"]
    assert drivers[0].closed == 1 and drivers[0].submitted == 0
    by_key = {f.key: f for f in app.fields}
    assert [f.key for f in app.fields] == [f.key for f in FORM]
    assert by_key["i:first_name"].value == "Asha"
    assert by_key["i:email"].source == FROM_PROFILE
    assert by_key["i:resume"].value == "Asha Rao.pdf"
    assert by_key["i:q1"].source == FROM_CLAUDE and by_key["i:q1"].bankable
    assert by_key["i:gender"].value == "Decline" and not by_key["i:gender"].bankable
    assert not by_key["i:email"].bankable
    # Claude only saw the questions the profile couldn't answer, plus the
    # profile (contact details and answers bank) and the resume.
    (request,) = seen
    assert [f.key for f in request.fields] == ["i:q1", "i:q2"]
    assert request.profile["answers"][0]["question"] == "Why are you looking?"
    assert "Node.js" in request.resume and request.company == "Acme"
    assert app.ready_to_send and not pings
    # A second pass doesn't start another attempt or reopen the form.
    run(sync)
    assert len(sync.applications.history(posting.id)) == 1 and len(drivers) == 1


def test_review_off_sends_straight_after_preparing(db):
    setup_profile(db)
    posting = approved(db)
    sync, drivers, pings = make_sync(db, review=False)
    run(sync)  # prepares, and sends it right away
    assert sync.applications.latest(posting.id).state == SEND
    run(sync)
    driver = drivers[-1]
    assert driver.submitted == 1
    assert driver.filled["i:first_name"] == "Asha" and "i:resume" not in driver.filled
    assert driver.attached[0][:2] == ("i:resume", "Asha Rao.pdf")
    assert driver.attached[0][2].startswith(b"%PDF")
    app = sync.applications.latest(posting.id)
    assert app.state == SENT and app.has_screenshot
    assert app.answers_sent["First Name"] == "Asha"
    assert sync.applications.screenshot(app.id).startswith(b"\xff\xd8")
    done = sync.postings.get(posting.id)
    assert done.state == APPLIED
    company = JobSearch(db).company(done.company_id)
    assert company.name == "Acme" and company.stage == STAGE_APPLIED
    assert pings and pings[-1].startswith("Applied: Backend Engineer 1 at Acme")
    assert "/jobs/" + posting.id + "/apply" in pings[-1]


def test_the_resume_claude_picked_is_the_one_sent(db):
    setup_profile(db)  # "Asha Rao.pdf" is the default
    picked = Resumes(db).upload(
        "Asha Platform.pdf", make_pdf("Asha Rao Platform Kubernetes"), name="Platform"
    )
    Resumes(db).make_default(Resumes(db).all()[-1].id)
    store = JobPostings(db)
    posting = store.add(board_job(), now=NOW)
    store.score(posting.id, 85, ["a"], [], min_score=60, resume_id=picked.id, now=NOW)
    store.mark_ready(posting.id, now=NOW)
    sync, drivers, _ = make_sync(db, review=False)
    run(sync)
    run(sync)
    assert drivers[-1].attached[0][1] == "Asha Platform.pdf"
    fields = sync.applications.latest(posting.id).fields
    assert any(f.value == "Asha Platform.pdf" for f in fields)


def test_needs_you_waits_for_the_reader_even_with_review_off(db):
    setup_profile(db)
    posting = approved(db)
    answers = {
        "i:q1": Proposal("i:q1", "", True, "only you know"),
        "i:q2": Proposal("i:q2", "No", False, ""),
    }
    sync, drivers, pings = make_sync(db, write=fake_writer(answers), review=False)
    run(sync)
    app = sync.applications.latest(posting.id)
    assert app.state == REVIEW and [f.key for f in app.needs_you] == ["i:q1"]
    assert pings and "1 question(s)" in pings[0]
    with pytest.raises(ApplicationError, match="Answer these first"):
        sync.applications.edit(app.id, {}, send=True)
    with pytest.raises(ApplicationError, match="Pick one of the choices"):
        sync.applications.edit(app.id, {"i:q2": "Maybe"})
    done = sync.applications.edit(
        app.id, {"i:q1": "  Your payments work.  ", "i:q2": "no"}, send=True
    )
    assert done.state == SEND and done.field("i:q1").source == FROM_YOU
    assert done.field("i:q1").value == "Your payments work."
    assert done.field("i:q2").value == "No"
    assert not done.field("i:q1").needs_you
    run(sync)
    assert drivers[-1].filled["i:q1"] == "Your payments work."
    assert sync.postings.get(posting.id).state == APPLIED


def test_a_required_field_left_empty_hands_over(db):
    setup_profile(db)
    posting = approved(db)
    sync, drivers, pings = make_sync(db, review=False)
    run(sync)
    app = sync.applications.latest(posting.id)
    # The form gained a required question since it was prepared.
    sync.driver = lambda: FakeDriver(
        FORM + [FormField("i:new", "Start date?", required=True)]
    )
    run(sync)
    done = sync.applications.get(app.id)
    assert done.state == NEEDS_YOU and "“Start date?” is new" in done.error
    assert sync.postings.get(posting.id).state == FAILED
    assert sync.postings.get(posting.id).skip_reason.startswith("Needs you:")


def test_a_captcha_stops_and_hands_over(db):
    setup_profile(db)
    posting = approved(db)
    sync, drivers, pings = make_sync(db, review=False)
    run(sync)
    sync.driver = lambda: FakeDriver(blocker="There's a CAPTCHA on the form")
    run(sync)
    app = sync.applications.latest(posting.id)
    assert app.state == NEEDS_YOU and "CAPTCHA" in app.error
    assert app.has_screenshot
    assert sync.postings.get(posting.id).state == FAILED
    assert pings[-1].startswith("Needs you: Backend Engineer 1 at Acme")
    assert "ready to copy" in pings[-1]
    # A CAPTCHA right as the form opens, while preparing, also hands over.
    other = approved(db, 2)
    sync2, _, _ = make_sync(
        db, driver=lambda: FakeDriver(on_open="There's a CAPTCHA on the form")
    )
    run(sync2)
    assert sync2.applications.latest(other.id).state == NEEDS_YOU
    assert sync2.postings.get(other.id).state == FAILED


def test_no_confirmation_after_submitting_says_it_may_have_gone_through(db):
    setup_profile(db)
    posting = approved(db)
    sync, _, pings = make_sync(
        db,
        driver=lambda: FakeDriver(result=SubmitResult(False, "No confirmation")),
        review=False,
    )
    run(sync)
    run(sync)
    app = sync.applications.latest(posting.id)
    assert app.state == NEEDS_YOU and "check your email" in app.error
    assert sync.postings.get(posting.id).state == FAILED


def test_a_field_that_wont_fill_hands_over(db):
    setup_profile(db)
    posting = approved(db)
    sync, _, _ = make_sync(
        db, driver=lambda: FakeDriver(unfillable={"i:q2"}), review=False
    )
    run(sync)
    run(sync)
    app = sync.applications.latest(posting.id)
    assert app.state == NEEDS_YOU and "Couldn't fill in" in app.error


def test_dry_run_fills_but_never_submits(db):
    setup_profile(db)
    posting = approved(db)
    sync, drivers, pings = make_sync(db, mode=DRY, review=False)
    run(sync)
    run(sync)
    driver = drivers[-1]
    # A dry run sends nothing to the company: no resume upload either.
    assert driver.submitted == 0 and driver.filled and not driver.attached
    app = sync.applications.latest(posting.id)
    assert app.state == DRY_RUN and app.mode == DRY and app.has_screenshot
    assert "not submitted" in app.result and "resume not attached" in app.result
    assert sync.postings.get(posting.id).state == READY
    assert not pings
    # It isn't tried again by itself; "Prepare again" queues a new attempt
    # that keeps the earlier answers.
    run(sync)
    assert len(sync.applications.history(posting.id)) == 1
    later = NOW + timedelta(minutes=5)
    sync.clock = lambda: later
    again = retry(sync.applications, sync.postings, posting.id, now=later)
    assert again.state == QUEUED
    run(sync)
    newest = sync.applications.latest(posting.id)
    assert newest.id == again.id
    assert newest.field("i:q1").source == FROM_EARLIER


def test_a_packet_prepared_as_a_dry_run_stays_one(db):
    setup_profile(db)
    posting = approved(db)
    sync, drivers, _ = make_sync(db, mode=DRY)
    run(sync)
    app = sync.applications.latest(posting.id)
    sync.applications.edit(app.id, {}, send=True)
    sync.mode = SUBMIT  # flipped on the Mac after the reader saw "dry run"
    run(sync)
    assert drivers[-1].submitted == 0
    assert sync.applications.latest(posting.id).state == DRY_RUN


def test_mode_off_does_nothing(db):
    setup_profile(db)
    posting = approved(db)
    sync, drivers, _ = make_sync(db, mode="off")
    report = run(sync)
    assert report.queued == 0 and not drivers
    assert sync.applications.latest(posting.id) is None


def test_the_daily_cap_and_the_gap(db):
    setup_profile(db)
    first, second = approved(db, 1), approved(db, 2)
    clock = [NOW]
    sync, drivers, _ = make_sync(db, review=False, per_day=1, clock=lambda: clock[0])
    run(sync)  # prepares one
    run(sync)  # sends it, prepares nothing
    run(sync)  # prepares the other
    states = {sync.postings.get(p.id).state for p in (first, second)}
    assert states == {APPLIED, READY}
    later = first if sync.postings.get(first.id).state == READY else second
    assert sync.applications.latest(later.id).state == SEND
    clock[0] = NOW + timedelta(minutes=10)
    report = run(sync)
    assert report.waiting == 1
    waiting = sync.applications.latest(later.id)
    assert waiting.state == SEND and "limit of 1" in waiting.error
    assert sum(d.submitted for d in drivers) == 1
    # The next local day (Asia/Kolkata midnight is 18:30 UTC) it goes.
    sync.zone = timezone(timedelta(hours=5, minutes=30))
    clock[0] = datetime(2026, 12, 1, 19, 0, tzinfo=timezone.utc)
    run(sync)
    assert sync.postings.get(second.id).state == APPLIED
    assert sync.postings.get(first.id).state == APPLIED
    # The gap: a third right after waits.
    third = approved(db, 3)
    sync.per_day = 10
    run(sync)  # prepares
    clock[0] += timedelta(seconds=30)
    assert run(sync).waiting == 1
    clock[0] += timedelta(minutes=3)
    run(sync)
    assert sync.postings.get(third.id).state == APPLIED


def test_a_send_cut_short_is_never_retried(db):
    setup_profile(db)
    posting = approved(db)
    clock = [NOW]
    sync, drivers, pings = make_sync(db, review=False, clock=lambda: clock[0])
    run(sync)
    app = sync.applications.latest(posting.id)
    assert sync.applications.claim_to_send(app.id, now=NOW)  # then the Mac died
    clock[0] = NOW + timedelta(minutes=30)
    run(sync)
    done = sync.applications.get(app.id)
    assert done.state == NEEDS_YOU and "stopped while sending" in done.error
    assert all(d.submitted == 0 for d in drivers)
    assert sync.postings.get(posting.id).state == FAILED


def test_preparing_failures_are_retried_then_handed_over(db):
    setup_profile(db)
    posting = approved(db)
    clock = [NOW]

    async def broken(request):
        raise ClaudeCodeError("claude timed out")

    sync, _, _ = make_sync(db, write=broken, clock=lambda: clock[0])
    report = run(sync)
    assert report.failed == 1 and "claude timed out" in report.errors[0]
    for _ in range(2):
        clock[0] += timedelta(minutes=25)
        run(sync)
    app = sync.applications.latest(posting.id)
    assert app.state == NEEDS_YOU and "Couldn't prepare" in app.error


def test_a_job_moved_by_hand_is_not_sent(db):
    setup_profile(db)
    posting = approved(db)
    sync, drivers, _ = make_sync(db, review=False)
    run(sync)
    sync.postings.skip(posting.id, now=NOW)
    run(sync)
    assert sync.applications.latest(posting.id).state == CANCELLED
    assert all(d.submitted == 0 for d in drivers)
    assert sync.postings.get(posting.id).state == SKIPPED


def test_only_approved_ats_jobs_are_queued(db):
    setup_profile(db)
    store = JobPostings(db)
    store.add(board_job(1), now=NOW)  # scored at most, never approved
    workday = store.add(
        board_job(
            2,
            source="manual",
            external_id="w",
            url="https://acme.myworkdayjobs.com/1",
            title="W",
        ),
        now=NOW,
    )
    store.mark_ready(workday.id, now=NOW)
    sync, drivers, _ = make_sync(db)
    assert run(sync).queued == 0 and not drivers


def test_the_applying_loop_runs_the_applications(db):
    setup_profile(db)
    posting = approved(db)
    sync, _, _ = make_sync(db)
    report = asyncio.run(ApplyWork(apply=sync).run_once())
    assert report.written == 1
    assert sync.applications.latest(posting.id).state == REVIEW


def test_the_cli_dry_run_never_submits_or_moves_the_job(db):
    setup_profile(db)
    posting = approved(db)
    answers = {
        "i:q1": Proposal("i:q1", "", True, ""),
        "i:q2": Proposal("i:q2", "No", False, ""),
    }
    sync, drivers, pings = make_sync(db, write=fake_writer(answers), mode=SUBMIT)
    app = asyncio.run(sync.dry_run(posting.id))
    assert app.state == DRY_RUN and app.mode == DRY
    assert "1 required still empty" in app.result
    assert all(d.submitted == 0 for d in drivers) and not drivers[-1].attached
    assert sync.postings.get(posting.id).state == READY and not pings
    with pytest.raises(KeyError):
        asyncio.run(sync.dry_run("nope"))


def test_jobs_apply_cli(db, monkeypatch, tmp_path):
    setup_profile(db)
    posting = approved(db)
    made: list[FakeDriver] = []

    def driver(**kwargs):
        made.append(FakeDriver())
        return made[-1]

    async def fake_write(model, request):
        assert model == "claude-code:claude-opus-5-5"
        return await fake_writer()(request)

    from daily_agent.sources import ats_apply

    monkeypatch.setattr(ats_apply, "PlaywrightForm", driver)
    monkeypatch.setattr(application_writer, "write_answers", fake_write)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DAILY_AGENT_DB_PATH", db)
    monkeypatch.setenv("DAILY_AGENT_AUTO_APPLY", "submit")
    monkeypatch.setenv("DAILY_AGENT_ASK_MODEL", "claude-code:claude-opus-5-5")
    cli.get_settings.cache_clear()
    try:
        ran = CliRunner().invoke(cli.app, ["jobs", "apply", posting.id, "--dry-run"])
        prepared = CliRunner().invoke(cli.app, ["jobs", "apply", posting.id])
        missing = CliRunner().invoke(cli.app, ["jobs", "apply", "nope", "--dry-run"])
    finally:
        cli.get_settings.cache_clear()
    assert ran.exit_code == 0, ran.output
    assert "First Name: Asha" in ran.output and "Dry run done" in ran.output
    assert (tmp_path / f"apply-{posting.id}.jpg").read_bytes().startswith(b"\xff")
    assert all(d.submitted == 0 for d in made)
    assert prepared.exit_code == 0, prepared.output
    assert f"/jobs/{posting.id}/apply" in prepared.output
    assert Applications(db).latest(posting.id).state == REVIEW
    assert missing.exit_code == 1


def test_the_applications_table_is_copied():
    assert "job_applications" in STORE_MODULES
    assert "job_applications" in {t.name for t in store_tables()}


# --- the pages ------------------------------------------------------------------------- #
@pytest.fixture
def client(db) -> TestClient:
    return TestClient(create_app(db), follow_redirects=False)


def _review(db) -> tuple:
    setup_profile(db)
    posting = approved(db)
    answers = {
        "i:q1": Proposal("i:q1", "", True, "only you know"),
        "i:q2": Proposal("i:q2", "No", False, ""),
    }
    sync, drivers, _ = make_sync(db, write=fake_writer(answers))
    run(sync)
    return posting, sync, drivers


def test_the_packet_page_renders_and_sends(db, client):
    posting, sync, drivers = _review(db)
    jobs_page = client.get("/jobs?tab=ready").text
    assert "Application ready to review" in jobs_page and "1 needs you" in jobs_page
    assert f'href="/jobs/{posting.id}/apply"' in jobs_page
    page = client.get(f"/jobs/{posting.id}/apply")
    assert page.status_code == 200
    text = page.text
    assert "Why do you want to work here?" in text and 'value="Asha"' in text
    assert "is-needs" in text and "Needs you" in text
    assert "Asha Rao.pdf" in text and "Send application" in text
    assert "Save to my answers bank" in text
    fields = sync.applications.latest(posting.id).fields
    n = {f.key: i for i, f in enumerate(fields)}
    # A required answer still empty: refused, nothing saved.
    res = client.post(
        f"/jobs/{posting.id}/apply",
        data={"do": "send", f"k{n['i:q2']}": "i:q2", f"v{n['i:q2']}": "Yes"},
    )
    assert res.status_code == 400 and "Answer these first" in res.text
    assert sync.applications.latest(posting.id).field("i:q2").value == "No"
    res = client.post(
        f"/jobs/{posting.id}/apply",
        data={
            "do": "send",
            f"k{n['i:q1']}": "i:q1",
            f"v{n['i:q1']}": "Your payments platform.",
            f"b{n['i:q1']}": "1",
            f"k{n['i:q2']}": "i:q2",
            f"v{n['i:q2']}": "No",
        },
    )
    assert res.headers["location"] == f"/jobs/{posting.id}/apply?saved=sent"
    app = sync.applications.latest(posting.id)
    assert app.state == SEND and app.field("i:q1").value == "Your payments platform."
    bank = {a.question: a.answer for a in JobProfile(db).get().answers}
    assert bank["Why do you want to work here?"] == "Your payments platform."
    assert "submits it" in client.get(f"/jobs/{posting.id}/apply?saved=sent").text
    # Not in review any more: edits are refused.
    again = client.post(f"/jobs/{posting.id}/apply", data={"do": "save"})
    assert again.status_code == 409
    run(sync)
    assert drivers[-1].submitted == 1
    applied = client.get("/jobs?tab=applied").text
    assert "by your Mac" in applied
    done = client.get(f"/jobs/{posting.id}/apply").text
    assert "Thank you for applying" in done
    shot = client.get(f"/jobs/{posting.id}/apply/{app.id}.jpg")
    assert shot.status_code == 200 and shot.headers["content-type"] == "image/jpeg"
    assert shot.headers["content-security-policy"] == "default-src 'none'"
    assert client.get(f"/jobs/other/apply/{app.id}.jpg").status_code == 404


def test_saving_edits_keeps_the_review(db, client):
    posting, sync, _ = _review(db)
    fields = sync.applications.latest(posting.id).fields
    n = {f.key: i for i, f in enumerate(fields)}
    res = client.post(
        f"/jobs/{posting.id}/apply",
        data={"do": "save", f"k{n['i:q2']}": "i:q2", f"v{n['i:q2']}": "Maybe"},
    )
    assert res.status_code == 400 and "Pick one of the choices" in res.text
    res = client.post(
        f"/jobs/{posting.id}/apply",
        data={"do": "save", f"k{n['i:q2']}": "i:q2", f"v{n['i:q2']}": "Yes"},
    )
    assert res.headers["location"] == f"/jobs/{posting.id}/apply?saved=1"
    app = sync.applications.latest(posting.id)
    assert app.state == REVIEW and app.field("i:q2").value == "Yes"
    assert app.field("i:q2").source == FROM_YOU


def test_needs_you_shows_the_answers_and_tries_again(db, client):
    setup_profile(db)
    posting = approved(db)
    # (The page's "Try again" stamps the real time: this run is before it.)
    sync, _, _ = make_sync(
        db,
        driver=lambda: FakeDriver(on_open="The form asks you to sign in"),
        clock=lambda: NOW - timedelta(days=400),
    )
    run(sync)
    assert sync.postings.get(posting.id).state == FAILED
    jobs_page = client.get("/jobs?tab=ready").text
    assert "Needs you: The form asks you to sign in" in jobs_page
    assert "Try again" in jobs_page
    page = client.get(f"/jobs/{posting.id}/apply").text
    assert "Your Mac stopped" in page and "open the form" in page
    res = client.post(f"/jobs/{posting.id}", data={"do": "retry"})
    assert res.headers["location"] == f"/jobs/{posting.id}/apply"
    assert sync.postings.get(posting.id).state == READY
    assert sync.applications.latest(posting.id).state == QUEUED
    # Asking again while one is open is refused.
    res = client.post(f"/jobs/{posting.id}/apply", data={"do": "retry"})
    assert res.status_code == 400 and "already" in res.text


def test_marking_applied_by_hand_stops_the_packet(db, client):
    posting, sync, _ = _review(db)
    client.post(f"/jobs/{posting.id}", data={"do": "applied"})
    app = sync.applications.latest(posting.id)
    assert app.state == CANCELLED and app.result == "You applied yourself"


def test_apply_posts_are_same_origin_only(db, client):
    posting, sync, _ = _review(db)
    evil = {"Origin": "https://evil.example"}
    assert (
        client.post(
            f"/jobs/{posting.id}/apply", data={"do": "send"}, headers=evil
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/jobs/{posting.id}/apply",
            data={"do": "retry"},
            headers={"Sec-Fetch-Site": "cross-site"},
        ).status_code
        == 403
    )
    assert client.post(f"/jobs/{posting.id}/apply", data={"do": "x"}).status_code == 400
    assert client.get("/jobs/nope/apply").status_code == 404
    assert sync.applications.latest(posting.id).state == REVIEW


def test_the_profile_page_has_the_contact_fields(db, client):
    page = client.get("/jobs/profile").text
    assert "About you, for application forms" in page and 'name="full_name"' in page
    res = client.post(
        "/jobs/profile",
        data={"roles": "Backend", "full_name": "Asha Rao", "email": "asha@x.io"},
    )
    assert res.status_code == 303
    assert JobProfile(db).get().email == "asha@x.io"
    bad = client.post("/jobs/profile", data={"email": "nope"})
    assert bad.status_code == 400 and "email" in bad.text


def test_other_jobs_keep_open_and_i_applied(db, client):
    store = JobPostings(db)
    lone = store.add(
        board_job(
            9,
            source="manual",
            external_id="w9",
            url="https://acme.myworkdayjobs.com/1",
            title="Workday job",
        ),
        now=NOW,
    )
    store.mark_ready(lone.id, now=NOW)
    page = client.get("/jobs?tab=ready").text
    assert "I applied" in page and "Apply on the site ↗" in page
    assert "Review and send" not in page
    text = client.get(f"/jobs/{lone.id}/apply").text
    assert "only on Greenhouse, Lever and Ashby" in text


# --- a real browser on a local form (optional) -------------------------------------- #
FIXTURE_FORM = """<!doctype html>
<html><body>
<form id="f" onsubmit="event.preventDefault(); document.body.innerHTML =
  '<h1>Thank you for applying!</h1>';">
  <div class="field"><label for="first_name">First Name *</label>
    <input id="first_name" required></div>
  <div class="field"><label for="email">Email *</label>
    <input id="email" name="email" type="email" required></div>
  <div class="field"><label for="resume">Resume/CV *</label>
    <input id="resume" type="file" required></div>
  <div class="field"><label for="why">Why us?</label>
    <textarea id="why" name="why"></textarea></div>
  <div class="field"><label for="visa">Need a visa? *</label>
    <select id="visa" name="visa" required><option value="">Select...</option>
      <option value="1">Yes</option><option value="0">No</option></select></div>
  <fieldset><legend>Work mode</legend>
    <label><input type="radio" name="mode" value="r"> Remote</label>
    <label><input type="radio" name="mode" value="h"> Hybrid</label></fieldset>
  <fieldset><legend>Stack</legend>
    <label><input type="checkbox" name="stack" value="n"> Node.js</label>
    <label><input type="checkbox" name="stack" value="g"> Go</label></fieldset>
  <div class="field"><label><input type="checkbox" name="consent"> I agree</label></div>
  <div class="ashby-application-form-field-entry">
    <label class="ashby-application-form-question-title _required_x">Kotlin?</label>
    <input type="checkbox" name="kotlin" style="display:none">
    <button type="button" onclick="this.parentElement.dataset.v='Yes'">Yes</button>
    <button type="button" onclick="this.parentElement.dataset.v='No'">No</button>
  </div>
  <button type="submit">Submit application</button>
</form></body></html>"""


@pytest.mark.skipif(
    os.environ.get("DAILY_AGENT_TEST_BROWSER") != "1",
    reason="drives the installed Chrome; set DAILY_AGENT_TEST_BROWSER=1",
)
def test_the_playwright_driver_on_a_local_form(tmp_path):
    from daily_agent.sources.ats_apply import PlaywrightForm

    page = tmp_path / "form.html"
    page.write_text(FIXTURE_FORM)
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(make_pdf("Asha"))

    async def go():
        driver = PlaywrightForm(profile_dir=tmp_path / "profile")
        try:
            fields = await driver.open(page.as_uri())
            by_label = {f.label: f for f in fields}
            assert by_label["First Name"].required
            assert by_label["Resume/CV"].kind == FILE
            assert by_label["Need a visa?"].options == ("Yes", "No")
            assert by_label["Work mode"].kind == SELECT
            assert by_label["Stack"].kind == MULTISELECT
            assert by_label["Kotlin?"].options == ("Yes", "No")
            assert by_label["Kotlin?"].required
            missed = await driver.fill(
                {
                    by_label["First Name"].key: "Asha",
                    by_label["Email"].key: "asha@example.com",
                    by_label["Why us?"].key: "Payments.",
                    by_label["Need a visa?"].key: "No",
                    by_label["Work mode"].key: "Hybrid",
                    by_label["Stack"].key: "Node.js\nGo",
                    by_label["I agree"].key: "Yes",
                    by_label["Kotlin?"].key: "Yes",
                }
            )
            assert missed == []
            await driver.attach_resume(pdf, by_label["Resume/CV"].key)
            assert await driver.blocker() == ""
            assert (await driver.screenshot()).startswith(b"\xff\xd8")
            # A local page only: submitting it just swaps in a thank-you.
            result = await driver.submit()
            assert result.ok
        finally:
            await driver.close()

    asyncio.run(go())


# --- standing answers (2026-12-05) -------------------------------------------- #
def test_years_questions_get_total_experience():
    from daily_agent.agents.application_writer import standing_answer

    profile = {"years": 3.0, "notice_period": "15"}
    for label in (
        "How many years of experience do you have as Full Stack Developer ?",
        "How many years of experience do you have in Fine Tuning and Name the technologies you worked with ?",
        "Total experience (in years)",
        "Relevant exp in Python (yrs)",
    ):
        got = standing_answer(FormField("q", label, TEXT, True), profile)
        assert got is not None and got.value == "3" and not got.needs_you, label
    choice = FormField(
        "q", "Years of experience in React", SELECT, True, ("0-1", "2-4 years", "5+")
    )
    assert standing_answer(choice, profile).value == "2-4 years"
    assert standing_answer(FormField("q", "Why us?", TEXT, True), profile) is None
    assert (
        standing_answer(FormField("q", "Years of experience", TEXT, True), {}) is None
    )


def test_notice_questions_get_the_notice_period():
    from daily_agent.agents.application_writer import standing_answer

    profile = {"years": 3, "notice_period": "15"}
    lwd = FormField(
        "q",
        "If you are serving Notice Period what is your last working day?",
        TEXT,
        True,
    )
    got = standing_answer(lwd, profile)
    assert got.value == "15 days notice period; can join within 15 days"
    pick = FormField(
        "q",
        "What is your notice period?",
        SELECT,
        True,
        ("Immediate", "15 Days or less", "1 Month", "2 Months"),
    )
    assert standing_answer(pick, profile).value == "15 Days or less"
    assert (
        standing_answer(lwd, {"notice_period": "Immediate"}).value == "Immediate joiner"
    )
    assert (
        standing_answer(
            FormField("q", "Notice period (days)", "number", True), profile
        ).value
        == "15"
    )


def test_standing_answers_fill_what_claude_left(monkeypatch):
    fields = [
        FormField(
            "a",
            "How many years of experience do you have as Full Stack Developer ?",
            TEXT,
            True,
        ),
        FormField("b", "Your referral's name", TEXT, True),
        FormField("c", "Years of experience in Go", TEXT, True),
    ]
    raw = {
        "answers": [
            {"key": "a", "value": "", "needs_you": True, "note": "not in resume"},
            {"key": "b", "value": "", "needs_you": True, "note": "unknown"},
            {"key": "c", "value": "2", "needs_you": False, "note": "answers bank"},
        ]
    }

    async def fake_run_claude(prompt, **kwargs):
        return ClaudeResult(text="", structured=raw, cost_usd=0.0)

    monkeypatch.setattr(application_writer, "run_claude", fake_run_claude)
    request = application_writer.WriteRequest(
        company="Cognizant", title="FSD", fields=fields, profile={"years": 3.0}
    )
    got = asyncio.run(application_writer.write_answers("claude-code:opus", request))
    assert got["a"].value == "3" and not got["a"].needs_you
    assert got["b"].needs_you  # still only the reader knows
    assert got["c"].value == "2"  # Claude's (answers bank) answer wins


def test_location_questions_pick_the_preferred_cities():
    from daily_agent.agents.application_writer import standing_answer

    profile = {
        "locations": ["Bengaluru", "Gurugram", "Mumbai"],
        "current_city": "Mumbai",
    }
    multi = FormField(
        "q",
        "Current Location or Willing to Work in Below Location (Hybrid Model- 3 Days)",
        MULTISELECT,
        True,
        ("Bangalore", "Hyderabad", "Chennai"),
    )
    assert standing_answer(multi, profile).value == "Bangalore"
    one = FormField(
        "q", "Preferred location", SELECT, True, ("Pune", "Gurgaon", "Noida")
    )
    assert standing_answer(one, profile).value == "Gurgaon"
    none = FormField("q", "Preferred location", SELECT, True, ("Pune", "Chennai"))
    assert standing_answer(none, profile) is None
    remote = FormField("q", "Work location", SELECT, True, ("Office - Pune", "Remote"))
    assert standing_answer(remote, {**profile, "remote_ok": True}).value == "Remote"
