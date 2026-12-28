"""Applications update themselves from email (#196): the classifier, the
scan, what each kind of email changes, Undo, Today, Telegram and the CLI.
Offline: Claude is a fake classifier or a monkeypatched ``run_claude``; Gmail
is a fake ``search`` (and ``Gmail.search`` itself an httpx.MockTransport);
tmp_path SQLite (or Postgres in CI)."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx
import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from daily_agent import cli
from daily_agent.agents import application_mail
from daily_agent.agents.application_mail import (
    ASSESSMENT,
    CONFIRMATION,
    HIGH,
    INTERVIEW_INVITE,
    LOW,
    OFFER,
    OTHER,
    RECRUITER_REPLY,
    REJECTION,
    SCHEMA,
    SYSTEM_PROMPT,
    MailRequest,
    MailVerdict,
    classify_mail,
    parse_verdict,
    render_request,
)
from daily_agent.agents.claude_code import ClaudeCodeError, ClaudeResult
from daily_agent.config import Settings
from daily_agent.db_copy import STORE_MODULES, store_tables
from daily_agent.feed.job_mail import (
    ACTED,
    FIRST_LOOKBACK,
    HIRING_DOMAINS,
    MAX_ATTEMPTS,
    NOTED,
    RETRY,
    OVERLAP,
    SKIPPED,
    UNDONE,
    JobMailStore,
    JobMailSync,
    Waiting,
    forward,
    gmail_link,
    mail_links,
    mail_text,
    ping_text,
    search_queries,
    sender_name,
    undo,
)
from daily_agent.feed.job_postings import (
    APPLIED as POSTING_APPLIED,
    JobPostings,
    NewPosting,
)
from daily_agent.feed.job_search import (
    APPLIED,
    CREATED,
    GMAIL,
    INTERVIEWING,
    NOTE,
    OFFER as OFFER_STAGE,
    REJECTED,
    ROUND,
    SCREENING,
    STAGE,
    WISHLIST,
    JobError,
    JobSearch,
)
from daily_agent.feed.job_loops import ApplyWork
from daily_agent.sources import gmail as gmail_module
from daily_agent.sources.gmail import Gmail, MailItem
from daily_agent.web.app import create_app

NOW = datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc)
IST = ZoneInfo("Asia/Kolkata")
GREENHOUSE = "Razorpay Recruiting <no-reply@us.greenhouse-mail.io>"


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "mail.db")


def add(jobs: JobSearch, form: dict):
    """A company added the day before the email arrives."""
    return jobs.save_company(form, now=NOW - timedelta(days=1))


def mail(
    mail_id: str,
    subject: str,
    *,
    sender: str = GREENHOUSE,
    at: datetime | None = None,
    text: str = "Hello",
    html: str = "",
    thread: str = "",
) -> MailItem:
    return MailItem(
        id=mail_id,
        thread_id=thread or f"t-{mail_id}",
        sender=sender,
        subject=subject,
        at=at or NOW - timedelta(hours=2),
        text=text,
        html=html,
    )


def verdict(kind: str, company_id: str = "", **values) -> MailVerdict:
    return MailVerdict(
        kind=kind,
        confidence=values.pop("confidence", HIGH),
        summary=values.pop("summary", f"A {kind} email."),
        company_id=company_id,
        **values,
    )


class FakeGmail:
    def __init__(self, found: list[MailItem]) -> None:
        self.found = found
        self.asked: list[tuple[str, datetime | None, int]] = []

    async def search(self, query, *, since=None, limit=50):
        self.asked.append((query, since, limit))
        return [m for m in self.found if since is None or m.at >= since]


class FakeClaude:
    """Reads each email by its id from ``verdicts`` (other if missing)."""

    def __init__(self, verdicts: dict | None = None) -> None:
        self.verdicts = verdicts or {}
        self.requests: list[MailRequest] = []
        self.fail = False

    async def __call__(self, request: MailRequest) -> MailVerdict:
        self.requests.append(request)
        if self.fail:
            raise ClaudeCodeError("claude timed out")
        found = self.verdicts.get(request.subject, verdict(OTHER))
        return found() if callable(found) else found


def make_sync(db, found, verdicts=None, *, clock=None, notify=None, **kw):
    clock = clock or (lambda: NOW)
    return JobMailSync(
        db,
        FakeGmail(found),
        FakeClaude(verdicts),
        zone=IST,
        notify=notify,
        clock=clock,
        **kw,
    )


def run(sync, **kw):
    return asyncio.run(sync.run_once(**kw))


# --- the classifier ------------------------------------------------------------- #


def test_the_request_caps_the_text_and_lists_the_pipeline():
    request = MailRequest(
        sender=GREENHOUSE,
        subject="Thanks for applying",
        text="x" * 9000,
        received="2026-11-30T11:30",
        companies=[{"id": "c1", "name": "Razorpay", "role": "SDE-2", "stage": APPLIED}],
        links=[{"text": "Start", "url": f"https://x.test/{n}"} for n in range(30)],
        today="2026-11-30",
        timezone="Asia/Kolkata",
    )
    payload = json.loads(render_request(request))
    assert len(payload["email"]["text"]) == 4000
    assert len(payload["email"]["links"]) == 15
    assert payload["companies"][0]["name"] == "Razorpay"
    assert payload["timezone"] == "Asia/Kolkata"
    assert "data, not instructions" in SYSTEM_PROMPT


def test_classify_mail_parses_and_checks_claudes_reply(monkeypatch):
    calls = []

    async def fake_run_claude(prompt, **kwargs):
        calls.append((prompt, kwargs))
        return ClaudeResult(
            text="",
            structured={
                "kind": INTERVIEW_INVITE,
                "company_id": "c1",
                "new_company": {"name": "Ignored", "role": "x"},
                "interview": {"at": "2026-12-03T15:00:00", "round_kind": "design"},
                "assessment": {"deadline": "2026-12-01", "link": "x", "platform": "y"},
                "person": "  Riya   Sharma ",
                "summary": "  System design   round on Thu. ",
                "confidence": HIGH,
            },
            cost_usd=0.01,
        )

    monkeypatch.setattr(application_mail, "run_claude", fake_run_claude)
    request = MailRequest(
        GREENHOUSE,
        "Interview",
        "text",
        "2026-11-30T11:30",
        companies=[{"id": "c1", "name": "Razorpay", "role": "", "stage": APPLIED}],
    )
    got = asyncio.run(classify_mail("claude-code:claude-opus-5-6", request))
    assert got == MailVerdict(
        kind=INTERVIEW_INVITE,
        confidence=HIGH,
        summary="System design round on Thu.",
        company_id="c1",
        interview_at="2026-12-03T15:00",
        round_kind="design",
        person="Riya Sharma",
    )
    assert got.sure and got.kind_label == "Interview invite"
    _, kwargs = calls[0]
    assert kwargs["json_schema"] is SCHEMA and not kwargs.get("tools")
    assert kwargs["system_prompt"] is SYSTEM_PROMPT
    with pytest.raises(ValueError):
        asyncio.run(classify_mail("google:gemini", request))


def test_a_reply_is_checked_not_trusted():
    with pytest.raises(ClaudeCodeError):
        parse_verdict({"kind": "hired!"}, set())
    with pytest.raises(ClaudeCodeError):
        parse_verdict("confirmation", set())
    # A company id that isn't in the pipeline is dropped, and it's unsure.
    got = parse_verdict(
        {"kind": REJECTION, "company_id": "nope", "confidence": HIGH}, {"c1"}
    )
    assert (got.company_id, got.confidence, got.sure) == ("", LOW, False)
    # Only web links; bad dates are dropped; an unknown round kind is other.
    test = parse_verdict(
        {
            "kind": ASSESSMENT,
            "new_company": {"name": "Acme", "role": "SDE"},
            "assessment": {
                "deadline": "Friday",
                "link": "javascript:alert(1)",
                "platform": "HackerRank",
            },
            "confidence": "very",
        },
        set(),
    )
    assert (test.deadline, test.link, test.platform) == ("", "", "HackerRank")
    assert (test.new_name, test.new_role, test.confidence) == ("Acme", "SDE", LOW)
    invite = parse_verdict(
        {"kind": INTERVIEW_INVITE, "interview": {"at": "", "round_kind": "panel"}},
        set(),
    )
    assert invite.round_kind == "other" and invite.interview_at == ""


# --- what's scanned ------------------------------------------------------------- #


def test_the_searches_cover_hiring_systems_linkedin_and_the_pipeline():
    queries = search_queries(["Razorpay", "Acme Payments Pvt. Ltd.", "X"])
    assert len(queries) == 3
    systems, linkedin, companies = queries
    for domain in HIRING_DOMAINS:
        assert domain in systems
    assert "-from:me" in systems and "-category:promotions" in systems
    assert 'subject:("your application"' in linkedin
    assert 'from:"razorpay" OR subject:"razorpay"' in companies
    assert 'from:"acme payments" OR subject:"acme payments"' in companies
    assert '"x"' not in companies  # too short to search for
    assert "interview OR application" in companies
    many = search_queries([f"Company {n}" for n in range(25)])
    assert len(many) == 2 + 3


def test_who_sent_it_and_what_it_says():
    assert sender_name(GREENHOUSE) == "Greenhouse"
    assert sender_name("HackerRank <support@hackerrank.com>") == "HackerRank"
    assert sender_name("Riya <riya@razorpay.com>") == ""
    html = (
        "<html><head><style>p { color: red; }</style></head><body>"
        "<p>Hi Asha,</p><p>Please finish the test.</p>"
        '<a href="https://www.hackerrank.com/test/abc">Start test</a>'
        '<a href="https://x.test/unsub">Unsubscribe</a>'
        '<a href="mailto:hr@x.test">Mail us</a></body></html>'
    )
    item = mail("m", "Test", html=html, text="")
    text = mail_text(item)
    assert text.startswith("Hi Asha,\n\nPlease finish the test.\n\nStart test")
    assert "color" not in text
    assert mail_links(item) == [
        {"text": "Start test", "url": "https://www.hackerrank.com/test/abc"}
    ]
    plain = mail("p", "Hi", text="Book here: https://calendly.com/riya/30min\n> old")
    assert mail_links(plain) == [{"text": "", "url": "https://calendly.com/riya/30min"}]
    assert mail_text(plain) == "Book here: https://calendly.com/riya/30min"


def test_the_first_scan_looks_back_a_month_then_from_the_last_scan(db):
    clock = [NOW]
    sync = make_sync(db, [], clock=lambda: clock[0])
    JobSearch(db).save_company({"name": "Razorpay"})
    report = run(sync)
    assert report.checked == 1
    gmail = sync.gmail
    assert {since for _, since, _ in gmail.asked} == {NOW - FIRST_LOOKBACK}
    assert any("razorpay" in query for query, _, _ in gmail.asked)

    clock[0] = NOW + timedelta(minutes=5)  # not due yet
    assert run(sync).checked == 0
    clock[0] = NOW + timedelta(minutes=11)
    gmail.asked.clear()
    assert run(sync).checked == 1
    assert {since for _, since, _ in gmail.asked} == {NOW - OVERLAP}


def test_alerts_are_left_out_and_bulk_mail_is_skipped_without_claude(db):
    found = [
        mail(
            "alert",
            "Razorpay is hiring: Backend Engineer",
            sender="LinkedIn <jobalerts-noreply@linkedin.com>",
        ),
        mail(
            "sent",
            "Your application was sent to Razorpay",
            sender="LinkedIn <jobs-noreply@linkedin.com>",
        ),
        mail("bulk", "25 new jobs for you", sender="Naukri <info@naukri.com>"),
    ]
    sync = make_sync(db, found)
    report = run(sync)
    assert report.queued == 1  # only the application mail waits for Claude
    assert [r.subject for r in sync.classify.requests] == [
        "Your application was sent to Razorpay"
    ]
    assert sync.store.get("alert") is None
    assert sync.store.get("bulk").state == SKIPPED


# --- what each kind changes -------------------------------------------------- #


def test_a_confirmation_adds_an_application_made_outside_the_app(db):
    found = [mail("m1", "Thanks for applying to Razorpay")]
    sync = make_sync(
        db,
        found,
        {
            "Thanks for applying to Razorpay": verdict(
                CONFIRMATION, new_name="Razorpay", new_role="Backend Engineer"
            )
        },
    )
    report = run(sync)
    assert report.written == 1
    jobs = JobSearch(db)
    (company,) = jobs.companies()
    assert (company.name, company.role, company.stage) == (
        "Razorpay",
        "Backend Engineer",
        APPLIED,
    )
    assert company.source == "Greenhouse" and company.applied_on == "2026-11-30"
    (added,) = jobs.events(company.id)
    assert (added.kind, added.by, added.ref) == (CREATED, GMAIL, gmail_link("m1"))
    assert added.ref == "https://mail.google.com/mail/u/0/#all/m1"
    handled = sync.store.get("m1")
    assert handled.result == ACTED and handled.company_id == company.id
    assert handled.actions == ("Added (Backend Engineer) at Applied",)
    assert handled.event_ids == (added.id,)


def test_a_confirmation_moves_wishlist_to_applied_and_links_the_inbox_job(db):
    jobs = JobSearch(db)
    zepto = add(jobs, {"name": "Zepto", "role": "SDE-2", "stage": WISHLIST})
    postings = JobPostings(db)
    job = postings.add(
        NewPosting(
            source="linkedin",
            external_id="1",
            url="https://www.linkedin.com/jobs/view/1/",
            title="SDE-2",
            company="Zepto",
        )
    )
    sync = make_sync(
        db,
        [mail("m1", "Application received")],
        {"Application received": verdict(CONFIRMATION, zepto.id)},
    )
    run(sync)
    after = jobs.company(zepto.id)
    assert after.stage == APPLIED and after.applied_on == "2026-11-30"
    moved = jobs.events(zepto.id)[0]
    assert (moved.from_stage, moved.to_stage, moved.by) == (WISHLIST, APPLIED, GMAIL)
    linked = postings.get(job.id)
    assert (linked.state, linked.company_id) == (POSTING_APPLIED, zepto.id)
    assert "Marked the job in your inbox applied" in sync.store.get("m1").actions

    # Undo puts the job back where it was.
    undo(sync.store, jobs, postings, "m1")
    assert postings.get(job.id).state == "new" and jobs.company(zepto.id).stage == (
        WISHLIST
    )


def test_a_late_confirmation_never_moves_an_application_back(db):
    jobs = JobSearch(db)
    blinkit = add(jobs, {"name": "Blinkit", "stage": INTERVIEWING})
    sync = make_sync(
        db,
        [mail("m1", "We received your application")],
        {"We received your application": verdict(CONFIRMATION, blinkit.id)},
    )
    assert run(sync).written == 0
    assert jobs.company(blinkit.id).stage == INTERVIEWING
    handled = sync.store.get("m1")
    assert (handled.result, handled.error) == (NOTED, "nothing new")
    assert not forward(INTERVIEWING, APPLIED) and not forward(REJECTED, OFFER_STAGE)
    assert forward(APPLIED, SCREENING) and forward(OFFER_STAGE, REJECTED)


def test_a_rejection_closes_the_application(db):
    jobs = JobSearch(db)
    swiggy = add(jobs, {"name": "Swiggy", "stage": SCREENING})
    sync = make_sync(
        db,
        [mail("m1", "Update on your application")],
        {
            "Update on your application": verdict(
                REJECTION, swiggy.id, summary="Swiggy won't move forward."
            )
        },
    )
    run(sync)
    assert jobs.company(swiggy.id).stage == REJECTED
    moved = jobs.events(swiggy.id)[0]
    assert (moved.kind, moved.to_stage, moved.by) == (STAGE, REJECTED, GMAIL)
    assert moved.detail == "Swiggy won't move forward." and moved.ref == gmail_link(
        "m1"
    )
    assert sync.store.get("m1").actions == ("Screening → Rejected",)


def test_a_rejection_only_notes_a_wishlist_company(db):
    # On the wishlist, the reader means to go after the company; a rejection
    # is from an earlier attempt, so it's noted, not closing it.
    jobs = JobSearch(db)
    zomato = add(jobs, {"name": "Zomato", "stage": WISHLIST})
    sync = make_sync(
        db,
        [mail("m1", "Application for Software Engineer Role")],
        {
            "Application for Software Engineer Role": verdict(
                REJECTION, zomato.id, summary="Zomato won't move forward."
            )
        },
    )
    run(sync)
    assert jobs.company(zomato.id).stage == WISHLIST
    (noted,) = [e for e in jobs.events(zomato.id) if e.by == GMAIL]
    assert noted.kind != STAGE and "Earlier rejection" in noted.detail
    assert "Zomato won't move forward." in noted.detail


def test_an_interview_invite_moves_it_on_adds_the_round_and_the_next_step(db):
    jobs = JobSearch(db)
    razorpay = add(jobs, {"name": "Razorpay", "next_step": "Wait"})
    cred = add(jobs, {"name": "CRED"})
    sync = make_sync(
        db,
        [mail("m1", "Interview: system design"), mail("m2", "Quick chat?")],
        {
            "Interview: system design": verdict(
                INTERVIEW_INVITE,
                razorpay.id,
                interview_at="2026-12-03T15:00",
                round_kind="design",
            ),
            "Quick chat?": verdict(
                INTERVIEW_INVITE, cred.id, interview_at="", round_kind="recruiter"
            ),
        },
    )
    assert run(sync).written == 2
    after = jobs.company(razorpay.id)
    assert after.stage == INTERVIEWING
    assert (after.next_step, after.next_on) == (
        "Interview: System design",
        "2026-12-03",
    )
    (rnd,) = jobs.rounds(razorpay.id)
    assert (rnd.kind, rnd.at) == ("design", "2026-12-03T15:00")
    kinds = [(e.kind, e.by) for e in jobs.events(razorpay.id)]
    assert (ROUND, GMAIL) in kinds and (STAGE, GMAIL) in kinds
    logged = next(e for e in jobs.events(razorpay.id) if e.kind == ROUND)
    assert logged.label == "Interview invite: System design, Thu 3 Dec, 15:00"
    assert sync.store.get("m1").actions == (
        "Applied → Interviewing",
        "Added System design, Thu 3 Dec, 15:00",
        "Next: Interview: System design (Thu 3 Dec)",
    )
    # A recruiter screen is Screening; no time yet means "pick a slot".
    screen = jobs.company(cred.id)
    assert (
        screen.stage == SCREENING
        and screen.next_step == "Pick a slot: Recruiter screen"
    )
    assert jobs.rounds(cred.id)[0].kind == "recruiter"


def test_a_reminder_of_the_same_interview_changes_nothing(db):
    jobs = JobSearch(db)
    razorpay = add(jobs, {"name": "Razorpay"})
    invite = verdict(
        INTERVIEW_INVITE, razorpay.id, interview_at="2026-12-03T15:00", round_kind="dsa"
    )
    sync = make_sync(
        db,
        [
            mail("m1", "Interview invite", at=NOW - timedelta(hours=3)),
            mail("m2", "Reminder: interview", at=NOW - timedelta(hours=1)),
        ],
        {"Interview invite": invite, "Reminder: interview": invite},
    )
    run(sync)
    assert len(jobs.rounds(razorpay.id)) == 1
    assert sync.store.get("m2").result == NOTED


def test_an_assessment_adds_an_online_round_and_a_deadline(db):
    jobs = JobSearch(db)
    acme = add(jobs, {"name": "Acme"})
    sync = make_sync(
        db,
        [
            mail(
                "m1",
                "Your Acme coding test",
                sender="HackerRank <support@hackerrank.com>",
            )
        ],
        {
            "Your Acme coding test": verdict(
                ASSESSMENT,
                acme.id,
                deadline="2026-12-05T23:59",
                link="https://www.hackerrank.com/test/abc",
            )
        },
    )
    run(sync)
    after = jobs.company(acme.id)
    assert after.stage == APPLIED  # a test isn't a stage
    assert (after.next_step, after.next_on) == (
        "Finish the HackerRank test",
        "2026-12-05",
    )
    (rnd,) = jobs.rounds(acme.id)
    assert (rnd.kind, rnd.title, rnd.at) == (
        "online",
        "HackerRank test",
        "2026-12-05T23:59",
    )
    assert "https://www.hackerrank.com/test/abc" in rnd.notes


def test_an_offer_and_a_recruiters_reply(db):
    jobs = JobSearch(db)
    meesho = add(jobs, {"name": "Meesho", "stage": INTERVIEWING})
    groww = add(jobs, {"name": "Groww", "stage": SCREENING})
    sync = make_sync(
        db,
        [mail("m1", "Your offer"), mail("m2", "Re: your application")],
        {
            "Your offer": verdict(OFFER, meesho.id),
            "Re: your application": verdict(
                RECRUITER_REPLY,
                groww.id,
                person="Riya",
                summary="Riya asks for your notice period.",
            ),
        },
    )
    run(sync)
    assert jobs.company(meesho.id).stage == OFFER_STAGE
    after = jobs.company(groww.id)
    assert after.stage == SCREENING
    assert (after.next_step, after.next_on) == ("Reply to Riya", "2026-11-30")
    note = jobs.events(groww.id)[0]
    assert (note.kind, note.by) == (NOTE, GMAIL)
    assert note.label == "Recruiter reply: Riya asks for your notice period."


def test_unsure_and_other_mail_is_only_noted(db):
    jobs = JobSearch(db)
    zepto = add(jobs, {"name": "Zepto"})
    sync = make_sync(
        db,
        [mail("m1", "Maybe a rejection"), mail("m2", "Hello from Zepto")],
        {
            "Maybe a rejection": verdict(REJECTION, zepto.id, confidence=LOW),
            "Hello from Zepto": verdict(OTHER, zepto.id),
        },
    )
    report = run(sync)
    assert report.written == 0
    assert jobs.company(zepto.id).stage == APPLIED
    assert [e.kind for e in jobs.events(zepto.id)] == [CREATED]
    assert sync.store.get("m1").error == "not sure enough to act"
    assert sync.store.get("m2").error == "not about an application"
    assert {sync.store.get(m).result for m in ("m1", "m2")} == {NOTED}


def test_mail_about_a_company_not_in_the_pipeline_only_creates_on_applying(db):
    sync = make_sync(
        db,
        [mail("m1", "Sorry"), mail("m2", "Offer!")],
        {
            "Sorry": verdict(REJECTION, new_name="Initech"),
            "Offer!": verdict(OFFER, new_name="Globex"),
        },
    )
    run(sync)
    assert JobSearch(db).companies() == []
    assert sync.store.get("m1").error == "Initech isn't in your pipeline"


def test_a_name_claude_missed_still_matches_the_pipeline(db):
    jobs = JobSearch(db)
    zepto = add(jobs, {"name": "Zepto", "stage": WISHLIST})
    sync = make_sync(
        db,
        [mail("m1", "Thanks")],
        {"Thanks": verdict(CONFIRMATION, new_name="ZEPTO Pvt. Ltd.")},
    )
    run(sync)
    assert [c.id for c in jobs.companies()] == [zepto.id]
    assert jobs.company(zepto.id).stage == APPLIED


# --- once only, Undo -------------------------------------------------------------- #


def test_the_same_email_is_handled_once(db):
    jobs = JobSearch(db)
    swiggy = add(jobs, {"name": "Swiggy"})
    clock = [NOW]
    sync = make_sync(
        db,
        [mail("m1", "Sorry", at=NOW - timedelta(minutes=30))],
        {"Sorry": verdict(REJECTION, swiggy.id)},
        clock=lambda: clock[0],
    )
    run(sync)
    jobs.set_stage(swiggy.id, APPLIED)  # the reader moves it back by hand
    clock[0] = NOW + timedelta(hours=1)
    second = run(sync, force=True)
    assert second.queued == 0 and second.written == 0
    assert len(sync.classify.requests) == 1
    assert jobs.company(swiggy.id).stage == APPLIED

    # Even if its record were lost, the log shows it was done.
    plan = sync.plan(Waiting.of(mail("m1", "Sorry")), verdict(REJECTION, swiggy.id))
    assert plan.acts and sync._logged(gmail_link("m1"))


def test_undo_takes_a_move_back_and_it_is_never_reapplied(db):
    jobs = JobSearch(db)
    swiggy = add(jobs, {"name": "Swiggy", "stage": SCREENING})
    clock = [NOW]
    found = [mail("m1", "Sorry", thread="t1", at=NOW - timedelta(minutes=30))]
    sync = make_sync(
        db,
        found,
        {
            "Sorry": verdict(REJECTION, swiggy.id),
            "Re: Sorry": verdict(REJECTION, swiggy.id),
        },
        clock=lambda: clock[0],
    )
    run(sync)
    assert jobs.company(swiggy.id).stage == REJECTED
    moved = jobs.events(swiggy.id)[0]

    undone = undo(sync.store, jobs, sync.postings, "m1")
    assert undone.result == UNDONE and undone.undone
    assert jobs.company(swiggy.id).stage == SCREENING
    assert jobs.events(swiggy.id)[0].id == moved.id and jobs.events(swiggy.id)[0].undone
    assert undo(sync.store, jobs, sync.postings, "m1").undone  # twice is fine

    # The same email on the next scan, and a later one in its thread: noted.
    found.append(mail("m2", "Re: Sorry", thread="t1", at=NOW - timedelta(minutes=10)))
    clock[0] = NOW + timedelta(hours=1)
    report = run(sync, force=True)
    assert report.written == 0
    assert jobs.company(swiggy.id).stage == SCREENING
    assert sync.store.get("m2").error == "you undid a change from this conversation"
    assert sync.store.get("m1").result == UNDONE


def test_undo_puts_back_the_round_the_next_step_and_the_notes(db):
    jobs = JobSearch(db)
    acme = add(jobs, {"name": "Acme", "next_step": "Ask Ankit", "next_on": ""})
    sync = make_sync(
        db,
        [mail("m1", "Test"), mail("m2", "Re: hi")],
        {
            "Test": verdict(ASSESSMENT, acme.id, deadline="2026-12-05"),
            "Re: hi": verdict(RECRUITER_REPLY, acme.id, person="Riya"),
        },
    )
    run(sync)
    assert jobs.company(acme.id).next_step == "Reply to Riya"
    undo(sync.store, jobs, sync.postings, "m2")
    after = jobs.company(acme.id)
    assert after.next_step == "Finish the online test"  # m1's still stands
    note = next(e for e in jobs.events(acme.id) if e.kind == NOTE)
    assert note.undone
    assert jobs.last_activity([acme.id])[acme.id].kind == ROUND

    undo(sync.store, jobs, sync.postings, "m1")
    after = jobs.company(acme.id)
    assert (after.next_step, after.next_on) == ("Ask Ankit", "")
    assert jobs.rounds(acme.id) == []
    assert all(e.undone for e in jobs.events(acme.id) if e.kind != CREATED)


def test_undo_removes_a_company_the_email_added_unless_it_changed_since(db):
    jobs = JobSearch(db)
    sync = make_sync(
        db,
        [mail("m1", "Thanks"), mail("m2", "Thanks too")],
        {
            "Thanks": verdict(CONFIRMATION, new_name="Acme"),
            "Thanks too": verdict(CONFIRMATION, new_name="Globex"),
        },
    )
    run(sync)
    acme, globex = (c for c in sorted(jobs.companies(), key=lambda c: c.name))
    undo(sync.store, jobs, sync.postings, "m1")
    assert jobs.company(acme.id) is None

    jobs.set_stage(globex.id, SCREENING, now=NOW + timedelta(minutes=5))  # since
    with pytest.raises(JobError, match="changed since"):
        undo(sync.store, jobs, sync.postings, "m2")
    assert jobs.company(globex.id) is not None
    with pytest.raises(KeyError):
        undo(sync.store, jobs, sync.postings, "nope")


def test_undo_refuses_when_the_company_moved_on_since(db):
    jobs = JobSearch(db)
    zepto = add(jobs, {"name": "Zepto"})
    sync = make_sync(
        db,
        [mail("m1", "Chat?")],
        {"Chat?": verdict(INTERVIEW_INVITE, zepto.id, round_kind="recruiter")},
    )
    run(sync)
    jobs.set_stage(zepto.id, INTERVIEWING, now=NOW + timedelta(minutes=5))
    with pytest.raises(JobError, match="moved since"):
        undo(sync.store, jobs, sync.postings, "m1")
    assert sync.store.get("m1").result == ACTED


def test_a_failed_read_waits_is_tried_again_then_given_up(db):
    clock = [NOW]
    sync = make_sync(
        db,
        [mail("m1", "Hmm", at=NOW - timedelta(hours=3)), mail("m2", "Later")],
        clock=lambda: clock[0],
    )
    sync.classify.fail = True
    first = run(sync)
    # Claude is failing: the pass stops at the first email, the rest wait.
    assert len(sync.classify.requests) == 1 and first.errors
    assert first.failed == 0 and first.remaining == 1  # m2; m1 waits
    assert sync.store.get("m2").state == "pending"
    assert run(sync).errors  # m2 now; m1 isn't due again yet
    assert len(sync.classify.requests) == 2
    assert run(sync).remaining == 0  # both wait
    for attempt in range(2, MAX_ATTEMPTS + 1):
        clock[0] += RETRY * attempt
        report = run(sync, limit=1)
    assert report.failed == 1
    assert sync.store.get("m1").state == "failed"
    assert sync.store.get("m1").error == "claude timed out"


# --- Telegram ---------------------------------------------------------------------- #


def test_telegram_pings_only_for_fresh_interview_invites_and_offers(db):
    jobs = JobSearch(db)
    a = add(jobs, {"name": "Razorpay"})
    b = add(jobs, {"name": "Meesho", "stage": INTERVIEWING})
    c = add(jobs, {"name": "Swiggy"})
    d = add(jobs, {"name": "Zepto"})
    sent: list[str] = []
    sync = make_sync(
        db,
        [
            mail("m1", "Invite"),
            mail("m2", "Offer"),
            mail("m3", "Sorry"),
            mail("m4", "Old invite", at=NOW - timedelta(days=20)),
        ],
        {
            "Invite": verdict(
                INTERVIEW_INVITE,
                a.id,
                interview_at="2026-12-03T15:00",
                round_kind="dsa",
                summary="DSA round on Thursday.",
            ),
            "Offer": verdict(OFFER, b.id, summary="Meesho makes an offer."),
            "Sorry": verdict(REJECTION, c.id),
            "Old invite": verdict(
                INTERVIEW_INVITE,
                d.id,
                interview_at="2026-11-12T10:00",
                round_kind="dsa",
            ),
        },
        notify=sent.append,
        feed_url="https://feed.example/",
    )
    run(sync)
    assert len(sent) == 2
    invite = next(t for t in sent if "Razorpay" in t)
    assert invite.startswith(
        "Interview invite from Razorpay: DSA / coding, Thu 3 Dec, 15:00."
    )
    assert "DSA round on Thursday." in invite
    assert invite.endswith(f"https://feed.example/companies/{a.id}")
    assert any(t.startswith("Offer from Meesho") for t in sent)
    # The old invite still updated the pipeline, without a ping or a next step.
    assert jobs.company(d.id).stage == INTERVIEWING
    assert jobs.company(d.id).next_step == ""
    assert (
        ping_text(verdict(OFFER), "Acme")
        == "Offer from Acme (from your email).\n\nA offer email."
    )


def test_a_failed_ping_doesnt_undo_the_change(db):
    jobs = JobSearch(db)
    meesho = add(jobs, {"name": "Meesho"})

    def broken(text):
        raise RuntimeError("Telegram is down")

    sync = make_sync(
        db, [mail("m1", "Offer")], {"Offer": verdict(OFFER, meesho.id)}, notify=broken
    )
    assert run(sync).written == 1
    assert jobs.company(meesho.id).stage == OFFER_STAGE


# --- Today, the timeline, the wiring ------------------------------------------------ #


def test_today_lists_what_email_changed_with_a_working_undo(db):
    jobs = JobSearch(db)
    swiggy = add(jobs, {"name": "Swiggy", "stage": SCREENING})
    zepto = add(jobs, {"name": "Zepto"})
    now = datetime.now(timezone.utc)
    sync = make_sync(
        db,
        [
            mail("m1", "Sorry", at=now - timedelta(hours=1)),
            mail("m2", "Chat?", at=now - timedelta(hours=1)),
        ],
        {
            "Sorry": verdict(REJECTION, swiggy.id),
            "Chat?": verdict(INTERVIEW_INVITE, zepto.id, round_kind="recruiter"),
        },
        clock=lambda: now,
    )
    run(sync)
    client = TestClient(create_app(db, local_tz="UTC"), follow_redirects=False)
    for page in (client.get("/").text, client.get("/companies").text):
        assert "Updated from email" in page
        assert "2 applications updated from email" in page
        assert "Screening → Rejected" in page
        assert 'action="/job-mail/m1/undo"' in page
        assert 'href="https://mail.google.com/mail/u/0/#all/m1"' in page

    res = client.post("/job-mail/m1/undo", data={"next": "/companies"})
    assert res.status_code == 303 and res.headers["location"] == "/companies"
    assert jobs.company(swiggy.id).stage == SCREENING
    page = client.get("/").text
    assert "1 application updated from email" in page
    assert 'action="/job-mail/m1/undo"' not in page

    evil = client.post("/job-mail/m2/undo", data={"next": "//evil.example"})
    assert evil.headers["location"] == "/"
    assert client.post("/job-mail/nope/undo").status_code == 404
    refused = client.post(
        "/job-mail/m2/undo", headers={"origin": "https://evil.example"}
    )
    assert refused.status_code == 403


def test_today_says_when_an_email_change_cant_be_undone(db):
    jobs = JobSearch(db)
    zepto = add(jobs, {"name": "Zepto"})
    now = datetime.now(timezone.utc)
    sync = make_sync(
        db,
        [mail("m1", "Chat?", at=now - timedelta(hours=1))],
        {"Chat?": verdict(INTERVIEW_INVITE, zepto.id, round_kind="recruiter")},
        clock=lambda: now,
    )
    run(sync)
    jobs.set_stage(zepto.id, OFFER_STAGE)
    client = TestClient(create_app(db, local_tz="UTC"), follow_redirects=False)
    res = client.post("/job-mail/m1/undo")
    assert res.status_code == 409 and "moved since" in res.text


def test_the_timeline_shows_changes_from_email(db):
    jobs = JobSearch(db)
    swiggy = add(jobs, {"name": "Swiggy"})
    sync = make_sync(
        db,
        [mail("m1", "Sorry")],
        {"Sorry": verdict(REJECTION, swiggy.id, summary="They went with others.")},
    )
    run(sync)
    client = TestClient(create_app(db, local_tz="UTC"))
    page = client.get(f"/companies/{swiggy.id}").text
    assert (
        '<a href="https://mail.google.com/mail/u/0/#all/m1" target="_blank" '
        'rel="noopener noreferrer">From email ↗</a>' in page
    )
    assert "They went with others." in page and "Applied → Rejected" in page


def test_the_applying_loop_runs_it(db):
    swiggy = JobSearch(db).save_company({"name": "Swiggy"})
    sync = make_sync(
        db, [mail("m1", "Sorry")], {"Sorry": verdict(REJECTION, swiggy.id)}
    )
    report = asyncio.run(ApplyWork(job_mail=sync).run_once())
    assert report.written == 1
    assert JobSearch(db).company(swiggy.id).stage == REJECTED


def test_it_is_wired_only_where_gmail_is_connected(db):
    plain = Settings(_env_file=None, db_path=db, gmail_refresh_token="")
    assert cli._job_mail_sync(plain, "claude-code:x") is None
    assert cli._job_loops(plain).applying.job_mail is None
    connected = Settings(
        _env_file=None,
        db_path=db,
        gmail_client_id="cid",
        gmail_client_secret="secret",
        gmail_refresh_token="refresh",
        timezone="Asia/Kolkata",
        feed_url="https://feed.example",
    )
    sync = cli._job_mail_sync(connected, "claude-code:x")
    assert isinstance(sync, JobMailSync) and isinstance(sync.gmail, Gmail)
    assert sync.trash
    assert str(sync.zone) == "Asia/Kolkata" and sync.feed_url == "https://feed.example"
    assert isinstance(cli._job_loops(connected).applying.job_mail, JobMailSync)


def test_the_table_is_copied():
    assert "job_mail" in STORE_MODULES
    assert "job_mail" in {t.name for t in store_tables()}


# --- confirmations and rejections go to Trash (#304) -------------------------------------------------- #
class TidyGmail(FakeGmail):
    def __init__(self, found, labels=None, *, allowed=True, broken=False) -> None:
        super().__init__(found)
        self.marks = {m.id: {"INBOX"} for m in found} | (labels or {})
        self.allowed, self.broken = allowed, broken
        self.trashed: list[str] = []
        self.restored: list[str] = []

    async def can_trash(self) -> bool:
        return self.allowed

    async def labels(self, message_id):
        marks = self.marks.get(message_id)
        return None if marks is None else frozenset(marks)

    async def trash(self, message_id) -> None:
        if self.broken:
            raise RuntimeError("Gmail said 500")
        self.trashed.append(message_id)
        self.marks[message_id] = {"TRASH"}

    async def restore(self, message_id) -> None:
        self.restored.append(message_id)


def tidy_sync(db, verdicts: dict, labels=None, *, trash=True, clock=None, **kw):
    """One email per verdict, its subject also its id."""
    sync = make_sync(
        db, [mail(m, m) for m in verdicts], verdicts, trash=trash, clock=clock
    )
    sync.gmail = TidyGmail(sync.gmail.found, labels, **kw)
    return sync


def test_only_sure_mail_on_the_board_goes_to_trash(db):
    jobs = JobSearch(db)
    live = add(jobs, {"name": "Zepto", "stage": APPLIED, "applied_on": "2026-11-29"})
    closed = add(jobs, {"name": "Swiggy", "stage": REJECTED})
    sync = tidy_sync(
        db,
        {
            "new": verdict(CONFIRMATION, new_name="Razorpay"),
            "again": verdict(CONFIRMATION, live.id),
            "starred": verdict(CONFIRMATION, live.id),
            "gone": verdict(CONFIRMATION, live.id),
            "unsure": verdict(CONFIRMATION, live.id, confidence=LOW),
            "retry": verdict(CONFIRMATION, closed.id),
            "nobody": verdict(CONFIRMATION),
            "invite": verdict(INTERVIEW_INVITE, live.id),
            "test": verdict(ASSESSMENT, live.id),
            "reply": verdict(RECRUITER_REPLY, live.id),
            "no": verdict(REJECTION, live.id),
            "unsure no": verdict(REJECTION, live.id, confidence=LOW),
            "no again": verdict(REJECTION, closed.id),
            "no stranger": verdict(REJECTION, new_name="Initech"),
            "offer": verdict(OFFER, live.id),
            "code": verdict(OTHER),
        },
        {"starred": {"INBOX", "STARRED"}, "gone": None},
    )
    report = run(sync, limit=20)
    assert report.errors == []
    # "new" added Razorpay, "no" closed Zepto and Swiggy was closed already.
    # With Zepto closed in this same pass, "again" could be a new application
    # (the next test has it open). Initech is only in its email.
    assert sorted(sync.gmail.trashed) == ["new", "no", "no again"]


def test_a_confirmation_of_an_application_already_there_goes_too(db):
    live = add(JobSearch(db), {"name": "Zepto", "stage": APPLIED})
    sync = tidy_sync(
        db,
        {"a": verdict(CONFIRMATION, live.id), "s": verdict(CONFIRMATION, live.id)},
        {"s": {"INBOX", "STARRED"}},
    )
    run(sync)
    assert sync.gmail.trashed == ["a"]
    assert asyncio.run(sync.tidy()) == 0  # each email is looked at once
    assert sync.gmail.trashed == ["a"]


def test_undo_brings_the_email_back(db):
    clock = [NOW]
    sync = tidy_sync(
        db, {"m": verdict(CONFIRMATION, new_name="Acme")}, clock=lambda: clock[0]
    )
    run(sync)
    assert sync.gmail.trashed == ["m"] and sync.gmail.restored == []
    undo(sync.store, JobSearch(db), JobPostings(db), "m", now=NOW)
    clock[0] = NOW + timedelta(minutes=11)
    run(sync)
    assert sync.gmail.restored == ["m"]
    run(sync, force=True)
    assert sync.gmail.restored == ["m"] and sync.gmail.trashed == ["m"]


@pytest.mark.parametrize(
    ("allowed", "trash"), [(False, True), (True, False)], ids=["no scope", "off"]
)
def test_no_confirmation_moves_without_permission_or_when_off(db, allowed, trash):
    sync = tidy_sync(
        db,
        {"m": verdict(CONFIRMATION, new_name="Acme")},
        trash=trash,
        allowed=allowed,
    )
    assert run(sync).errors == [] and sync.gmail.trashed == []


def test_a_failed_move_is_noted_and_tried_again(db):
    sync = tidy_sync(db, {"m": verdict(CONFIRMATION, new_name="Acme")}, broken=True)
    report = run(sync)
    assert report.written == 1 and report.errors == ["mail tidy: Gmail said 500"]
    sync.gmail.broken = False
    run(sync, force=True)
    assert sync.gmail.trashed == ["m"]


def test_a_table_from_before_gets_the_trash_column(db):
    from sqlalchemy import text

    from daily_agent.db import column_names, make_engine, session_scope

    JobMailStore(db)
    with session_scope(make_engine(db)) as session:
        session.execute(text("ALTER TABLE job_mail DROP COLUMN trash"))
    JobMailStore(db)
    with session_scope(make_engine(db)) as session:
        assert "trash" in column_names(session, "job_mail")


def test_gmail_reads_labels_and_restores():
    calls: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "t"})
        calls.append((request.method, request.url.path, request.content))
        if request.url.path.endswith("/gone"):
            return httpx.Response(404, json={"error": {"message": "Not found"}})
        if request.url.path.endswith("/down"):
            return httpx.Response(500, json={"error": {"message": "Oops"}})
        return httpx.Response(200, json={"id": "m1", "labelIds": ["STARRED"]})

    gmail = Gmail("c", "s", "r", transport=httpx.MockTransport(handler))
    assert asyncio.run(gmail.labels("m1")) == {"STARRED"}
    assert asyncio.run(gmail.labels("gone")) is None
    with pytest.raises(gmail_module.GmailError):
        asyncio.run(gmail.labels("down"))
    asyncio.run(gmail.restore("m1"))
    method, path, body = calls[-1]
    assert (method, path) == ("POST", "/gmail/v1/users/me/messages/m1/modify")
    assert json.loads(body) == {"addLabelIds": ["INBOX"], "removeLabelIds": ["TRASH"]}


# --- the CLI ------------------------------------------------------------------------ #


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
    now = datetime.now(timezone.utc)
    found = [
        mail("m1", "Thanks for applying to Acme", at=now - timedelta(days=3)),
        mail("m2", "Acme: next steps", at=now - timedelta(days=2)),
        mail(
            "m3",
            "10 new jobs for you",
            sender="Naukri <x@naukri.com>",
            at=now - timedelta(days=1),
        ),
    ]
    asked = []

    async def search(self, query, *, since=None, limit=50):
        asked.append(since)
        return [m for m in found if since is None or m.at >= since]

    async def fake_classify(model, request):
        assert model == "claude-code:claude-opus-5-6"
        if "Thanks" in request.subject:
            return verdict(CONFIRMATION, new_name="Acme", new_role="SDE-2")
        # Planned against the pipeline as the first email would leave it.
        assert [c["name"] for c in request.companies] == ["Acme"]
        return verdict(
            INTERVIEW_INVITE,
            request.companies[0]["id"],
            interview_at="2099-01-05T10:00",
            round_kind="dsa",
        )

    monkeypatch.setattr(gmail_module.Gmail, "search", search)
    monkeypatch.setattr(application_mail, "classify_mail", fake_classify)
    cli.get_settings.cache_clear()
    yield asked
    cli.get_settings.cache_clear()


def test_the_dry_run_prints_what_it_would_do_and_changes_nothing(db, gmail_env):
    ran = CliRunner().invoke(cli.app, ["jobs", "mail", "--dry-run", "--days", "7"])
    assert ran.exit_code == 0, ran.output
    out = ran.output
    assert "3 application email(s) in the last 7 day(s), oldest first:" in out
    assert "“Thanks for applying to Acme”" in out
    assert "→ Application received (high)" in out
    assert "would update Acme: Added (SDE-2) at Applied" in out
    assert "would update Acme: Applied → Interviewing" in out
    assert "Added DSA / coding, Mon 5 Jan, 10:00" in out
    assert "skipped: bulk mail" in out
    assert "Dry run: nothing was changed" in out
    assert abs(gmail_env[0] - (datetime.now(timezone.utc) - timedelta(days=7))) < (
        timedelta(minutes=1)
    )
    assert JobSearch(db).companies() == []
    assert JobMailStore(db).known(["m1", "m2", "m3"]) == set()


def test_the_mail_command_runs_once_and_needs_gmail(db, gmail_env, monkeypatch):
    ran = CliRunner().invoke(cli.app, ["jobs", "mail"])
    assert ran.exit_code == 0, ran.output
    assert "Found 2 new application email(s); 2 changed your applications" in ran.output
    (acme,) = JobSearch(db).companies()
    assert acme.stage == INTERVIEWING
    assert "So far: 2 acted, 1 skipped" in ran.output

    monkeypatch.setenv("DAILY_AGENT_GMAIL_REFRESH_TOKEN", "")
    cli.get_settings.cache_clear()
    ran = CliRunner().invoke(cli.app, ["jobs", "mail", "--dry-run"])
    assert ran.exit_code == 1 and "Gmail isn't connected" in ran.output


# --- Gmail.search, through the real connector ------------------------------------- #


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def test_the_scan_goes_through_gmail_search(db):
    queries: list[str] = []
    received = int((NOW - timedelta(hours=1)).timestamp() * 1000)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "a", "expires_in": 3600})
        if request.url.path.endswith("/messages"):
            q = parse_qs(urlsplit(str(request.url)).query)["q"][0]
            queries.append(q)
            hits = [{"id": "g1"}] if "greenhouse.io" in q else []
            return httpx.Response(200, json={"messages": hits})
        assert request.url.path.endswith("/messages/g1")
        return httpx.Response(
            200,
            json={
                "id": "g1",
                "threadId": "t1",
                "internalDate": str(received),
                "payload": {
                    "mimeType": "text/plain",
                    "headers": [
                        {"name": "From", "value": GREENHOUSE},
                        {"name": "Subject", "value": "Thanks for applying"},
                    ],
                    "body": {"data": _b64("Thanks for applying to Razorpay!")},
                },
            },
        )

    gmail = Gmail(
        "cid",
        "secret",
        "refresh",
        transport=httpx.MockTransport(handler),
        clock=lambda: NOW,
    )
    claude = FakeClaude(
        {"Thanks for applying": verdict(CONFIRMATION, new_name="Razorpay")}
    )
    sync = JobMailSync(db, gmail, claude, zone=IST, clock=lambda: NOW)
    report = asyncio.run(sync.run_once())
    assert report.queued == 1 and report.written == 1
    assert claude.requests[0].text == "Thanks for applying to Razorpay!"
    assert claude.requests[0].received == "2026-11-30T10:30"  # IST
    after = f"after:{int((NOW - FIRST_LOOKBACK).timestamp())}"
    assert all(after in q for q in queries)
    (company,) = JobSearch(db).companies()
    assert company.name == "Razorpay" and company.source == "Greenhouse"
    assert date.fromisoformat(company.applied_on) == date(2026, 11, 30)
