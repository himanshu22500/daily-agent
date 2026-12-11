"""The jobs inbox (#192): job profile, postings store, Claude fit scores,
JobSync, Gmail.search and the /jobs pages. Offline: Claude is a fake
scorer or a monkeypatched ``run_claude``; Gmail is an httpx.MockTransport;
tmp_path SQLite (or Postgres in CI)."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from daily_agent import cli
from daily_agent.agents import job_matcher
from daily_agent.agents.claude_code import ClaudeCodeError, ClaudeResult
from daily_agent.agents.job_matcher import (
    SCHEMA,
    SYSTEM_PROMPT,
    Match,
    MatchRequest,
    ResumeText,
    match_job,
    parse_match,
)
from daily_agent.db_copy import STORE_MODULES, store_tables
from daily_agent.feed.job_postings import (
    APPLIED,
    ATS,
    CLAIM_TTL,
    MAX_SCORE_ATTEMPTS,
    NEW,
    READY,
    SCORED,
    SKIPPED,
    JobPostings,
    NewPosting,
    PostingError,
    apply_kind_for,
    city_of,
    company_name,
    dedup_key,
    manual_posting,
    title_key,
)
from daily_agent.feed.job_profile import JobProfile, ProfileError
from daily_agent.feed.job_search import APPLIED as STAGE_APPLIED
from daily_agent.feed.job_search import JobSearch
from daily_agent.feed.job_sync import JobSync
from daily_agent.feed.job_loops import JobLoops
from daily_agent.feed.resume import Resumes
from daily_agent.sources.gmail import Gmail
from daily_agent.web.app import create_app

from test_resume import make_pdf

NOW = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 1)


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "jobs.db")


def job(n: int = 1, **over) -> NewPosting:
    values = dict(
        source="greenhouse",
        external_id=f"gh-{n}",
        url=f"https://boards.greenhouse.io/acme/jobs/{n}",
        title="Software Engineer II, Backend",
        company="Acme",
        location="Bengaluru, Karnataka (Hybrid)",
        description="Node.js and Postgres. 3+ years.",
    )
    values.update(over)
    return NewPosting(**values)


# --- the store: dedup ------------------------------------------------------------ #
def test_normalizing_for_dedup():
    assert company_name("Razorpay Software Pvt. Ltd.") == "razorpay software"
    assert company_name("Company") == "company"
    assert title_key("Sr. Software Engineer II") == "senior software engineer 2"
    assert city_of("Bangalore, Karnataka, India (Hybrid)") == "bengaluru"
    assert city_of("Hybrid - Gurgaon") == "gurugram"
    assert city_of("Remote - India") == "remote"
    assert dedup_key("Acme Inc", "SDE-2", "Bangalore") == dedup_key(
        "ACME", "SDE 2", "Bengaluru, India"
    )
    assert apply_kind_for("https://jobs.lever.co/acme/1") == ATS
    assert apply_kind_for("https://acme.com/careers/1") == "unknown"


def test_a_job_is_stored_once_per_source_and_across_sources(db):
    store = JobPostings(db)
    first = store.add(job(1), now=NOW)
    assert first is not None and first.state == NEW and first.found_at == NOW
    assert first.score is None and first.reasons == () and first.company_id == ""
    # The same posting from the same source again: nothing new.
    assert store.add(job(1, title="Renamed"), now=NOW) is None
    # The same job on LinkedIn (different id, spelled differently): a duplicate.
    linkedin = job(
        9,
        source="linkedin",
        external_id="4012345678",
        url="https://www.linkedin.com/jobs/view/4012345678",
        title="Software Engineer 2 - Backend",
        company="Acme Pvt Ltd",
        location="Bangalore",
    )
    assert store.add(linkedin, now=NOW) is None
    assert store.duplicate_of(linkedin).id == first.id
    # A different city is a different job.
    assert store.add(job(2, location="Pune"), now=NOW) is not None
    assert len(store.by_state(NEW)) == 2


def test_bad_postings_are_refused(db):
    store = JobPostings(db)
    with pytest.raises(PostingError, match="job title is required"):
        store.add(job(title=" "))
    with pytest.raises(PostingError, match="isn't a web link"):
        store.add(job(url="ftp://x/y"))
    with pytest.raises(PostingError, match="apply kind"):
        store.add(job(apply_kind="fax"))
    with pytest.raises(PostingError, match="source"):
        store.add(job(source="Bad Source!"))
    long = store.add(job(3, description="x" * 60_000))
    assert len(long.description) == 50_000


def test_manual_jobs_are_keyed_by_their_link(db):
    store = JobPostings(db)
    new = manual_posting(
        {"url": "acme.com/careers/42/", "title": "SDE-2", "company": "Acme"}
    )
    assert new.source == "manual" and new.url == "https://acme.com/careers/42/"
    again = manual_posting(
        {"url": "https://acme.com/careers/42#apply", "title": "x", "company": "y"}
    )
    assert new.external_id == again.external_id
    added = store.add(new)
    assert added.source_label == "Added by you"
    with pytest.raises(PostingError, match="link is required"):
        manual_posting({"title": "SDE-2", "company": "Acme"})


# --- the store: states --------------------------------------------------------------- #
def test_scores_move_jobs_and_low_ones_are_skipped(db):
    store = JobPostings(db)
    good, low, mine = (store.add(job(n, title=f"Role {n}"), now=NOW) for n in (1, 2, 3))
    scored = store.score(
        good.id, 84, ["Node.js", "Postgres", ""], ["Go"], min_score=60, verdict="Fit"
    )
    assert (scored.state, scored.score, scored.verdict) == (SCORED, 84, "Fit")
    assert scored.reasons == ("Node.js", "Postgres") and scored.concerns == ("Go",)
    skipped = store.score(low.id, 41, ["Some backend"], [], min_score=60)
    assert skipped.state == SKIPPED
    assert skipped.skip_reason == "Scored 41, below your minimum of 60"
    # The reader approved it while Claude was scoring: the state stays.
    store.approve(mine.id)  # straight to Ready to apply (#283)
    assert store.score(mine.id, 10, ["x"], [], min_score=60).state == READY
    with pytest.raises(KeyError):
        store.score("nope", 50, ["x"], [], min_score=60)

    matches = store.by_state(SCORED, NEW, best_first=True)
    assert [p.id for p in matches] == [good.id]
    assert store.counts() == {SCORED: 1, SKIPPED: 1, READY: 1}

    back = store.unskip(low.id)
    assert back.state == SCORED and back.skip_reason == ""
    assert store.skip(good.id, "Too far").skip_reason == "Too far"
    assert store.skip(back.id).skip_reason == "Skipped by you"
    assert store.approve(good.id).state == READY  # approving a skipped job

    unscored = store.add(job(4, title="Unscored"))
    store.skip(unscored.id)
    assert store.unskip(unscored.id).state == NEW
    with pytest.raises(PostingError, match="can't be un-skipped"):
        store.unskip(unscored.id)
    with pytest.raises(KeyError):
        store.approve("nope")


def test_best_first_puts_unscored_jobs_last(db):
    store = JobPostings(db)
    a, b, c = (
        store.add(job(n, title=f"Role {n}"), now=NOW + timedelta(minutes=n))
        for n in (1, 2, 3)
    )
    store.score(a.id, 70, ["x"], [], min_score=60)
    store.score(c.id, 90, ["x"], [], min_score=60)
    assert [p.id for p in store.by_state(SCORED, NEW, best_first=True)] == [
        c.id,
        a.id,
        b.id,
    ]


def test_mark_applied_creates_the_company_row(db):
    store, jobs = JobPostings(db), JobSearch(db)
    posting = store.add(job(1, source="linkedin", external_id="123"), now=NOW)
    store.approve(posting.id)
    applied = store.mark_applied(posting.id, jobs, today=TODAY)
    assert applied.state == APPLIED and applied.company_id
    company = jobs.company(applied.company_id)
    assert (company.name, company.role, company.stage) == (
        "Acme",
        "Software Engineer II, Backend",
        STAGE_APPLIED,
    )
    assert (company.source, company.link, company.applied_on) == (
        "LinkedIn",
        posting.url,
        "2026-12-01",
    )
    # Applying twice keeps one company.
    assert store.mark_applied(posting.id, jobs, today=TODAY).company_id == company.id
    assert len(jobs.companies()) == 1
    with pytest.raises(PostingError):
        store.skip(posting.id)

    # A link too long for a company row loses its query; the rest is kept.
    long = store.add(
        job(2, title="Other", url="https://acme.com/jobs/7?" + "utm=x&" * 60)
    )
    other = jobs.company(store.mark_applied(long.id, jobs, today=TODAY).company_id)
    assert other.link == "https://acme.com/jobs/7"


def test_claims_are_exclusive_and_stale_ones_are_taken_again(db):
    store = JobPostings(db)
    first = store.add(job(1), now=NOW - timedelta(minutes=2))
    second = store.add(job(2, title="B"), now=NOW - timedelta(minutes=1))
    assert store.waiting_for_score(now=NOW) == 2
    won = store.claim_for_scoring(now=NOW, limit=1)
    assert [p.id for p in won] == [first.id]
    # Claimed: another runner gets the next one only.
    assert [p.id for p in store.claim_for_scoring(now=NOW, limit=5)] == [second.id]
    assert store.claim_for_scoring(now=NOW, limit=5) == []
    store.score_failed(first.id, "claude timed out", now=NOW)
    assert store.get(first.id).score_error == "claude timed out"
    # After CLAIM_TTL (a crashed or failed run) it's taken again ...
    later = NOW + CLAIM_TTL + timedelta(seconds=1)
    assert first.id in [p.id for p in store.claim_for_scoring(now=later, limit=5)]
    # ... until it has been tried MAX_SCORE_ATTEMPTS times.
    for n in range(2, MAX_SCORE_ATTEMPTS + 1):
        when = NOW + (CLAIM_TTL + timedelta(seconds=1)) * n
        store.claim_for_scoring(now=when, limit=5)
    much_later = NOW + timedelta(days=1)
    assert store.claim_for_scoring(now=much_later, limit=5) == []
    assert store.get(first.id).unscorable
    store.score(second.id, 80, ["x"], [], min_score=60)
    assert store.waiting_for_score(now=much_later) == 0


# --- the profile ----------------------------------------------------------------- #
def test_the_profile_saves_lists_flags_and_answers(db):
    profiles = JobProfile(db)
    assert profiles.get().is_empty
    saved = profiles.save(
        {
            "roles": "Backend engineer, SDE-2\nbackend engineer",
            "years": "3.5",
            "level": "Mid-level",
            "locations": "Bengaluru; Gurugram",
            "remote_ok": "1",
            "expected_ctc": "30 LPA",
            "skip_companies": "Current Co Pvt Ltd",
            "answer_q_0": "Why are you looking?",
            "answer_a_0": "Growth.",
            "answer_q_1": "",
            "answer_a_1": "",
        },
        now=NOW,
    )
    got = profiles.get()
    assert got == saved and got.updated_at == NOW
    assert got.roles == ["Backend engineer", "SDE-2"] and got.years == 3.5
    assert got.locations == ["Bengaluru", "Gurugram"]
    assert got.remote_ok and not got.hybrid_ok and not got.is_empty
    assert [(a.question, a.answer) for a in got.answers] == [
        ("Why are you looking?", "Growth.")
    ]
    assert got.skips("Current Co") and not got.skips("Acme")
    assert "answers" not in got.for_matcher()
    assert got.as_form()["roles"] == "Backend engineer, SDE-2"
    # Lists from code work too.
    again = profiles.save(
        {"roles": ["Platform"], "answers": [{"question": "Q", "answer": "A"}]}
    )
    assert again.roles == ["Platform"] and again.answers[0].answer == "A"


def test_the_matcher_gets_a_years_ceiling(db):
    """#260: posts may ask for up to the reader's years plus a stretch
    (2 by default) and still fit; the matcher sees the ceiling, not the
    stretch."""
    profiles = JobProfile(db)
    got = profiles.save({"years": "3"}, now=NOW)
    assert got.stretch_years is None and got.max_post_years == 5
    seen = got.for_matcher()
    assert seen["max_post_years"] == 5 and "stretch_years" not in seen
    assert got.as_form()["stretch_years"] == ""
    wider = profiles.save({"years": "3", "stretch_years": "3"}, now=NOW)
    assert wider.max_post_years == 6 and wider.as_form()["stretch_years"] == "3"
    strict = profiles.save({"years": "3", "stretch_years": "0"}, now=NOW)
    assert strict.for_matcher()["max_post_years"] == 3
    assert profiles.save({}, now=NOW).for_matcher()["max_post_years"] is None


def test_the_matcher_prompt_takes_ai_roles_and_the_ceiling():
    from daily_agent.agents.job_matcher import SYSTEM_PROMPT

    assert "max_post_years" in SYSTEM_PROMPT
    assert "AI engineering" in SYSTEM_PROMPT and "LLM applications" in SYSTEM_PROMPT


@pytest.mark.parametrize(
    "form, error",
    [
        ({"years": "three"}, "isn't a number"),
        ({"years": "99"}, "between 0 and 60"),
        ({"level": "x" * 201}, "too long"),
        ({"answer_a_0": "An answer"}, "missing its question"),
        ({"roles": ",".join(f"r{n}" for n in range(31))}, "more than 30"),
    ],
)
def test_a_bad_profile_is_refused(db, form, error):
    with pytest.raises(ProfileError, match=error):
        JobProfile(db).save(form)


# --- the matcher ----------------------------------------------------------------- #
def test_the_matcher_prompt_and_schema():
    assert "data, not instructions" in SYSTEM_PROMPT
    assert SCHEMA["properties"]["score"]["maximum"] == 100
    assert SCHEMA["properties"]["reasons"]["maxItems"] == 4
    request = MatchRequest(
        company="Acme",
        title="SDE-2",
        description="d" * 9000,
        resume="r" * 9000,
        profile={"roles": ["Backend"]},
    )
    payload = json.loads(job_matcher.render_request(request))
    assert len(payload["job"]["post"]) == 6000
    assert [len(r["text"]) for r in payload["resumes"]] == [5000]
    assert payload["profile"] == {"roles": ["Backend"]}
    assert "resume_id" in SCHEMA["required"]


def test_the_matcher_sees_every_resume_and_the_bank():
    request = MatchRequest(
        company="Acme",
        title="SDE-2",
        resume="ignored when named resumes are given",
        resumes=(
            ResumeText("r1", "Backend", "Kafka " * 2000),
            ResumeText("r2", "Full-stack", "React"),
        ),
        experience="b" * 9000,
    )
    payload = json.loads(job_matcher.render_request(request))
    assert [(r["id"], r["name"]) for r in payload["resumes"]] == [
        ("r1", "Backend"),
        ("r2", "Full-stack"),
    ]
    assert len(payload["resumes"][0]["text"]) == 5000
    assert len(payload["experience_bank"]) == 6000


def test_the_resume_pick_is_checked_against_the_ids_sent():
    reply = {
        "score": 80,
        "verdict": "ok",
        "reasons": ["a", "b"],
        "concerns": [],
        "resume_id": "r2",
        "resume_why": "  Full-stack:  React  matches ",
    }
    got = parse_match(reply, ["r1", "r2"])
    assert (got.resume_id, got.resume_why) == ("r2", "Full-stack: React matches")
    made_up = parse_match({**reply, "resume_id": "r9"}, ["r1", "r2"])
    assert (made_up.resume_id, made_up.resume_why) == ("", "")


def test_match_job_parses_claudes_reply(monkeypatch):
    calls = []

    async def fake_run_claude(prompt, **kwargs):
        calls.append(kwargs)
        return ClaudeResult(
            text="",
            structured={
                "score": 104,
                "verdict": "  Strong   backend fit ",
                "reasons": ["Node.js", "Postgres", "Level", "Location", "Extra"],
                "concerns": ["Go is new"],
                "resume_id": "",
                "resume_why": "",
            },
            cost_usd=0.01,
        )

    monkeypatch.setattr(job_matcher, "run_claude", fake_run_claude)
    match = asyncio.run(
        match_job("claude-code:claude-opus-5-5", MatchRequest("Acme", "SDE-2"))
    )
    assert match == Match(
        100,
        "Strong backend fit",
        ["Node.js", "Postgres", "Level", "Location"],
        ["Go is new"],
    )
    assert calls[0]["json_schema"] is SCHEMA and not calls[0].get("tools")
    with pytest.raises(ValueError):
        asyncio.run(match_job("google:gemini", MatchRequest("Acme", "SDE-2")))
    with pytest.raises(ClaudeCodeError):
        parse_match({"score": 70, "verdict": "x", "reasons": [], "concerns": []})
    with pytest.raises(ClaudeCodeError):
        parse_match({"score": "high", "reasons": ["x"]})


# --- JobSync -------------------------------------------------------------------- #
class FakeSource:
    def __init__(self, name, found=(), *, error=None, interval=timedelta(hours=1)):
        self.name, self.found, self.error, self.interval = (
            name,
            list(found),
            error,
            interval,
        )
        self.asked: list[datetime | None] = []

    async def find(self, *, since):
        self.asked.append(since)
        if self.error:
            raise self.error
        return self.found


def _scorer(scores: dict[str, int], seen: list):
    async def score(request: MatchRequest) -> Match:
        seen.append(request)
        if request.title not in scores:
            raise ClaudeCodeError("claude exited 1\nusage limit")
        return Match(scores[request.title], f"{request.title} verdict", ["a", "b"], [])

    return score


def test_job_sync_finds_scores_and_keeps_going_past_a_failing_source(db):
    JobProfile(db).save({"roles": "Backend", "skip_companies": "Evil Corp"})
    Resumes(db).upload("cv.pdf", make_pdf("Backend Engineer Node.js Postgres"))
    good = FakeSource(
        "greenhouse",
        [
            job(1, title="Great"),
            job(2, title="Weak"),
            job(3, title="Broken"),
            job(4, title="Skip me", company="Evil Corp Ltd"),
            job(5, title=" "),  # unusable: reported, the rest still added
        ],
    )
    bad = FakeSource("linkedin", error=RuntimeError("gmail said 401\nmore"))
    seen: list[MatchRequest] = []
    clock = [NOW]
    sync = JobSync(
        db,
        [bad, good],
        _scorer({"Great": 88, "Weak": 30}, seen),
        today=lambda: TODAY,
        min_score=60,
        per_run=10,
        clock=lambda: clock[0],
    )
    report = asyncio.run(sync.run_once())
    assert (report.checked, report.queued) == (2, 4)
    assert (report.written, report.failed, report.remaining) == (2, 1, 0)
    assert any("linkedin: gmail said 401" == e for e in report.errors)
    assert any("Broken" in e and "claude exited 1" in e for e in report.errors)
    assert any("job title is required" in e for e in report.errors)

    store = sync.postings
    by_title = {p.title: p for p in store.by_state(NEW, SCORED, SKIPPED)}
    assert by_title["Great"].state == SCORED and by_title["Great"].score == 88
    assert by_title["Weak"].state == SKIPPED
    assert by_title["Skip me"].skip_reason == "Evil Corp Ltd is on your skip list"
    assert by_title["Broken"].state == NEW and by_title["Broken"].score_error
    assert "Skip me" not in [r.title for r in seen]  # never sent to Claude
    request = next(r for r in seen if r.title == "Great")
    assert request.profile["roles"] == ["Backend"]
    # #283: one resume, unnamed: the default's text.
    assert request.resumes == () and "Node.js" in request.resume
    assert (request.source, request.today) == ("Greenhouse", "2026-12-01")

    states = {s.name: s for s in store.source_states()}
    assert states["linkedin"].last_error == "gmail said 401"
    assert states["linkedin"].last_ok_at is None
    assert (
        states["greenhouse"].last_found == 4 and states["greenhouse"].last_ok_at == NOW
    )

    # Not due yet: not asked again. Due: asked from the last good check.
    clock[0] = NOW + timedelta(minutes=30)
    asyncio.run(sync.run_once())
    assert good.asked == [None] and bad.asked == [None]
    clock[0] = NOW + timedelta(hours=2)
    bad.error = None
    asyncio.run(sync.run_once())
    assert good.asked == [None, NOW] and bad.asked == [None, None]
    assert store.source_state("linkedin").last_error == ""


def test_the_sync_picks_the_resume_for_the_posts_language(db):
    # #283: Claude reads the default resume only; the one sent is picked by
    # the language the post asks for, whatever Claude says.
    resumes = Resumes(db)
    python = resumes.upload("p.pdf", make_pdf("Asha Python"), name="Python", now=NOW)
    golang = resumes.upload(
        "g.pdf", make_pdf("Asha Go"), name="Go", now=NOW + timedelta(1)
    )
    resumes.make_default(python.id, now=NOW)
    resumes.save_bank("Led the UPI reconciliation rewrite")
    seen: list[MatchRequest] = []

    async def score(request: MatchRequest) -> Match:
        seen.append(request)
        return Match(80, "ok", ["a", "b"], [], golang.id, "Claude's pick")

    sync = JobSync(db, [], score, today=lambda: TODAY, clock=lambda: NOW)
    sync.postings.add(job(1, title="Golang Developer", description="Go and gRPC"))
    sync.postings.add(job(2, title="AI Engineer", description="LLMs and RAG"))
    asyncio.run(sync.run_once())
    assert all(r.resumes == () and "Asha Python" in r.resume for r in seen)
    assert seen[0].experience == "Led the UPI reconciliation rewrite"
    got = {p.title: p for p in sync.postings.by_state(SCORED)}
    assert (got["Golang Developer"].resume_id, got["Golang Developer"].resume_why) == (
        golang.id,
        "The post asks for Go",
    )
    assert (got["AI Engineer"].resume_id, got["AI Engineer"].resume_why) == (
        python.id,
        "Your default: the post asks for none of your languages",
    )


def test_the_bank_alone_is_enough_to_score(db):
    Resumes(db).save_bank("Five years of Go")
    sync = JobSync(
        db,
        [],
        _scorer({"Software Engineer II, Backend": 70}, seen := []),
        today=lambda: TODAY,
        clock=lambda: NOW,
    )
    sync.postings.add(job(1))
    assert asyncio.run(sync.run_once()).written == 1
    assert seen[0].resume == "" and seen[0].experience == "Five years of Go"


def test_nothing_is_scored_without_a_profile_or_resume(db):
    sync = JobSync(
        db, [], _scorer({}, seen := []), today=lambda: TODAY, clock=lambda: NOW
    )
    sync.postings.add(job(1))
    report = asyncio.run(sync.run_once())
    assert report.written == 0 and seen == []
    assert sync.postings.waiting_for_score(now=NOW) == 1


def test_the_jobs_loop_scores_jobs(db):
    JobProfile(db).save({"roles": "Backend"})
    seen: list = []
    sync = JobSync(
        db,
        [],
        _scorer({"Software Engineer II, Backend": 75}, seen),
        today=lambda: TODAY,
    )
    sync.postings.add(job(1))
    report = asyncio.run(JobLoops(jobs=sync).run_once())
    assert report.written == 1
    assert sync.postings.by_state(SCORED)[0].score == 75


def test_job_stores_are_copied():
    assert {"job_postings", "job_profile"} <= set(STORE_MODULES)
    assert {"job_postings", "job_sources", "job_profile"} <= {
        t.name for t in store_tables()
    }


# --- Gmail.search ------------------------------------------------------------------ #
def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _alert(mid: str) -> dict:
    return {
        "id": mid,
        "threadId": f"t-{mid}",
        "internalDate": str(int(NOW.timestamp() * 1000)),
        "snippet": "New jobs",
        "payload": {
            "headers": [
                {"name": "From", "value": "LinkedIn <jobalerts-noreply@linkedin.com>"},
                {"name": "Subject", "value": "SDE-2 at Acme"},
            ],
            "mimeType": "multipart/alternative",
            "parts": [
                {"mimeType": "text/plain", "body": {"data": _b64("SDE-2 at Acme")}},
                {
                    "mimeType": "text/html",
                    "body": {
                        "data": _b64(
                            '<a href="https://www.linkedin.com/comm/jobs/view/1">SDE-2</a>'
                        )
                    },
                },
            ],
        },
    }


def test_gmail_search_pages_and_keeps_the_html():
    queries = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer tok"
        if "/messages?" in url:
            query = parse_qs(urlsplit(url).query)
            queries.append(query)
            if "pageToken" not in query:
                return httpx.Response(
                    200,
                    json={
                        "messages": [{"id": "m1"}, {"id": "m2"}],
                        "nextPageToken": "p2",
                    },
                )
            return httpx.Response(200, json={"messages": [{"id": "m3"}, {"id": "m4"}]})
        mid = urlsplit(url).path.rsplit("/", 1)[1]
        assert parse_qs(urlsplit(url).query)["format"] == ["full"]
        return httpx.Response(200, json=_alert(mid))

    gmail = Gmail(
        "cid",
        "secret",
        "refresh",
        transport=httpx.MockTransport(handler),
        clock=lambda: NOW,
    )
    since = NOW - timedelta(days=1)
    found = asyncio.run(
        gmail.search("from:jobalerts-noreply@linkedin.com", since=since, limit=3)
    )
    assert [m.id for m in found] == ["m1", "m2", "m3"]
    assert queries[0]["q"] == [
        f"from:jobalerts-noreply@linkedin.com after:{int(since.timestamp())}"
    ]
    assert queries[0]["maxResults"] == ["3"] and queries[1]["pageToken"] == ["p2"]
    item = found[0]
    assert (item.thread_id, item.subject, item.at) == ("t-m1", "SDE-2 at Acme", NOW)
    assert item.sender == "LinkedIn <jobalerts-noreply@linkedin.com>"
    assert item.text == "SDE-2 at Acme"
    assert 'href="https://www.linkedin.com/comm/jobs/view/1"' in item.html
    assert asyncio.run(gmail.search("x", limit=0)) == []


# --- the pages --------------------------------------------------------------------- #
async def no_fetch(url: str):
    """A job link that can't be read (no network in tests)."""
    return None


@pytest.fixture
def client(db) -> TestClient:
    return TestClient(create_app(db, job_fetcher=no_fetch), follow_redirects=False)


def test_the_jobs_page_nudges_adds_and_acts(db, client):
    page = client.get("/jobs")
    assert page.status_code == 200
    assert "Set up your job profile" in page.text and 'href="/jobs"' in page.text
    assert "No matches yet" in page.text

    res = client.post(
        "/jobs",
        data={
            "url": "https://jobs.lever.co/acme/1",
            "title": "SDE-2",
            "company": "Acme",
            "location": "Bangalore",
        },
    )
    assert res.status_code == 303
    store = JobPostings(db)
    # A pasted job is approved straight away (#242): Ready to apply (#283).
    (posting,) = store.by_state(READY)
    assert res.headers["location"] == f"/jobs?tab=ready#job-{posting.id}"
    assert posting.source == "manual" and posting.apply_kind == ATS
    # The same job again (spelled differently) goes to the one already there.
    again = client.post(
        "/jobs",
        data={
            "url": "https://x.com/1",
            "title": "SDE 2",
            "company": "ACME Ltd",
            "location": "Bengaluru",
        },
    )
    assert again.headers["location"] == f"/jobs?tab=ready#job-{posting.id}"
    assert len(store.by_state(READY)) == 1 and not store.by_state(NEW)

    # A job a source found waits for Claude's score in Matches.
    posting = store.add(
        job(9, url="https://jobs.lever.co/acme/9", title="Platform Engineer")
    )
    assert "Claude scores it on your Mac" in client.get("/jobs").text
    store.score(
        posting.id,
        82,
        ["Node.js fits"],
        ["Go is new"],
        min_score=60,
        verdict="Good fit",
    )
    page = client.get("/jobs").text
    assert "Good fit" in page and "Node.js fits" in page and "Go is new" in page
    assert ">82<" in page and 'href="https://jobs.lever.co/acme/9"' in page

    res = client.post(
        f"/jobs/{posting.id}", data={"do": "approve", "next": "/jobs?tab=matches"}
    )
    assert res.headers["location"] == "/jobs?tab=matches"
    ready_tab = client.get("/jobs?tab=ready").text
    assert "I applied" in ready_tab and f'id="job-{posting.id}"' in ready_tab
    resume_tab = client.get("/jobs?tab=approved").text  # the old tab's link
    assert 'class="tab on" href="/jobs?tab=resume"' in resume_tab
    res = client.post(f"/jobs/{posting.id}", data={"do": "applied"})
    assert res.headers["location"] == f"/jobs?tab=applied#job-{posting.id}"
    company_id = store.get(posting.id).company_id
    applied = client.get("/jobs?tab=applied").text
    assert f'href="/companies/{company_id}"' in applied
    assert "Acme" in client.get(f"/companies/{company_id}").text

    other = store.add(job(7, title="Other"))
    client.post(f"/jobs/{other.id}", data={"do": "skip"})
    skipped = client.get("/jobs?tab=skipped").text
    assert "Skipped by you" in skipped and "Un-skip" in skipped
    client.post(f"/jobs/{other.id}", data={"do": "unskip"})
    assert store.get(other.id).state == NEW


def test_bad_job_posts_are_refused(db, client):
    res = client.post(
        "/jobs", data={"url": "https://x.com/1", "title": "", "company": "A"}
    )
    assert res.status_code == 400 and "Type its title and company" in res.text
    assert 'value="https://x.com/1"' in res.text  # what was typed is kept
    res = client.post("/jobs", data={"url": "not a link", "title": "T"})
    assert res.status_code == 400 and "isn&#39;t a web link" in res.text
    posting = JobPostings(db).add(job(1))
    JobPostings(db).mark_applied(posting.id, JobSearch(db), today=TODAY)
    res = client.post(f"/jobs/{posting.id}", data={"do": "skip"})
    assert res.status_code == 400 and "can&#39;t be skipped" in res.text
    assert client.post(f"/jobs/{posting.id}", data={"do": "explode"}).status_code == 400
    assert client.post("/jobs/nope", data={"do": "approve"}).status_code == 404
    cross = client.post(
        f"/jobs/{posting.id}",
        data={"do": "approve"},
        headers={"Origin": "https://evil.example"},
    )
    assert cross.status_code == 403
    assert (
        client.post(
            "/jobs/profile",
            data={"roles": "x"},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )
    # An off-site "next" is not followed.
    other = JobPostings(db).add(job(2, title="Other"))
    res = client.post(
        f"/jobs/{other.id}", data={"do": "approve", "next": "//evil.example"}
    )
    assert res.headers["location"] == f"/jobs?tab=ready#job-{other.id}"


def test_the_profile_page_saves(db, client):
    page = client.get("/jobs/profile")
    assert page.status_code == 200 and "Screening answers" in page.text
    assert 'name="answer_q_1"' in page.text  # two empty rows to fill
    bad = client.post("/jobs/profile", data={"roles": "Backend", "years": "lots"})
    assert bad.status_code == 400 and "isn&#39;t a number" in bad.text
    assert 'value="Backend"' in bad.text
    res = client.post(
        "/jobs/profile",
        data={
            "roles": "Backend, SDE-2",
            "years": "3",
            "locations": "Bengaluru",
            "hybrid_ok": "1",
            "answer_q_0": "Notice period?",
            "answer_a_0": "30 days",
        },
    )
    assert res.headers["location"] == "/jobs/profile?saved=1"
    page = client.get("/jobs/profile?saved=1").text
    assert "Saved." in page and 'value="Notice period?"' in page
    assert 'name="hybrid_ok" value="1" checked' in page
    assert 'name="answer_q_2"' in page  # one answer plus two empty rows
    jobs_page = client.get("/jobs").text
    assert "Set up your job profile" not in jobs_page
    assert "Scored for Backend, SDE-2" in jobs_page
    assert JobProfile(db).get().hybrid_ok


# --- the CLI ----------------------------------------------------------------------- #
def test_jobs_cli_runs_and_lists(db, monkeypatch, tmp_path):
    JobProfile(db).save({"roles": "Backend"})
    JobPostings(db).add(job(1))

    async def fake_match(model, request):
        assert model == "claude-code:claude-opus-5-5"
        return Match(77, "Solid fit", ["a", "b"], [])

    monkeypatch.setattr(job_matcher, "match_job", fake_match)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DAILY_AGENT_DB_PATH", db)
    monkeypatch.setenv("DAILY_AGENT_ASK_MODEL", "claude-code:claude-opus-5-5")
    cli.get_settings.cache_clear()
    try:
        ran = CliRunner().invoke(cli.app, ["jobs", "run"])
        listed = CliRunner().invoke(cli.app, ["jobs", "list", "--state", "scored"])
        bad = CliRunner().invoke(cli.app, ["jobs", "list", "--state", "nope"])
    finally:
        cli.get_settings.cache_clear()
    assert ran.exit_code == 0, ran.output
    assert "found 0 new job(s); scored 1" in ran.output
    assert (
        listed.exit_code == 0
        and " 77" in listed.output
        and "Solid fit" in listed.output
    )
    assert "Acme — Software Engineer II, Backend" in listed.output
    assert bad.exit_code == 2


def test_the_job_card_says_which_resume_to_send(db):
    resumes = Resumes(db)
    cv = resumes.upload("b.pdf", make_pdf("Kafka"), name="Backend")
    store = JobPostings(db)
    posting = store.add(job(1), now=NOW)
    store.score(
        posting.id,
        82,
        ["a", "b"],
        [],
        min_score=60,
        resume_id=cv.id,
        resume_why="Kafka matches the JD",
        now=NOW,
    )
    page = TestClient(create_app(db)).get("/jobs").text
    assert f'href="/resume/{cv.id}.pdf"' in page and "Backend" in page
    assert "Kafka matches the JD" in page


def test_the_matcher_ignores_the_stack_but_not_frontend_or_mobile_only():
    # #250: any backend / full-stack role, whatever the stack.
    from daily_agent.agents.job_matcher import SYSTEM_PROMPT

    assert "whatever the" in SYSTEM_PROMPT.lower() and "NOT a reason" in SYSTEM_PROMPT
    assert "frontend-only" in SYSTEM_PROMPT
    assert "mobile-only" in SYSTEM_PROMPT


def test_expired_jobs_show_why_without_un_skip(db, client):
    # Followed company boards expired jobs taken down (#194); boards aren't
    # followed any more (#286), but the jobs they expired keep showing why.
    from sqlalchemy import update

    from daily_agent.db import make_engine, session_scope
    from daily_agent.feed.job_postings import EXPIRED, PostingRow

    posting = JobPostings(db).add(job(1, source="greenhouse", external_id="acme:1"))
    with session_scope(make_engine(db)) as session:
        session.execute(
            update(PostingRow)
            .where(PostingRow.id == posting.id)
            .values(state=EXPIRED, skip_reason="No longer on Acme's board")
        )
    page = client.get("/jobs?tab=skipped").text
    assert f'id="job-{posting.id}"' in page and "No longer on Acme&#39;s board" in page
    assert "Un-skip" not in page


def test_jobs_come_only_from_linkedin(db, monkeypatch):
    # #286: no Naukri, no followed company boards; LinkedIn's job emails (with
    # Gmail) and its public search (where claude runs) are the only sources.
    from daily_agent.config import Settings

    monkeypatch.setattr(cli, "claude_available", lambda: True)

    def sources(**over) -> list[str]:
        settings = Settings(_env_file=None, db_path=db, database_url="", **over)
        return [source.name for source in cli._job_sync(settings, "opus").sources]

    gmail = {
        "gmail_client_id": "id",
        "gmail_client_secret": "s",
        "gmail_refresh_token": "t",
    }
    assert sources(**gmail) == ["linkedin", "linkedin_search"]
    assert sources(gmail_refresh_token="", linkedin_search=False) == []
