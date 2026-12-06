"""The job pipeline's own loops (#259), offline.

- The loop split: the Ask loop keeps questions, interviews, the assistant,
  research and messages; find + score, resume work, applying, and the quick
  things (Apply in my Chrome starts, folder copies) each run in a loop of
  their own, and the reader's actions wake the right one.
- Scoring runs a few Claude calls at once, never more than ``parallel``.
- The Naukri / Instahyre sources and applies take turns with the jobs
  browser's profile.
- The Claude plan's limit: the reset time is read from the error, every call
  then fails fast until it, and claimed work goes back without counting an
  attempt.

Fake Claude callables, fake browsers, tmp_path SQLite (or Postgres in CI).
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import Session
from starlette.testclient import TestClient
from test_jobs_inbox import NOW, TODAY, job
from test_portal_apply import NOW as SITE_NOW
from test_portal_apply import FakeInstahyre, applier
from test_portal_apply import add as add_site_job
from test_resume_drafts import APPROVED as EDITS
from test_resume_drafts import _printer, _writer
from test_resume_drafts import _setup as draft_setup
from test_resume_prep import _setup as prep_setup
from test_resume_tailoring import _setup as tailor_setup

from daily_agent import cli
from daily_agent.agents.claude_code import (
    PLAN_GATE,
    PLAN_LIMIT_WAIT,
    ClaudeCodeError,
    PlanGate,
    PlanLimitError,
    is_plan_limit,
    parse_output,
    plan_reset,
    run_claude,
)
from daily_agent.agents.job_matcher import Match
from daily_agent.config import Settings
from daily_agent.feed.insights_store import InsightStore
from daily_agent.feed.job_apply import ApplySync
from daily_agent.feed.job_loops import (
    APPLYING,
    JOBS,
    QUICK,
    RESUMES,
    ApplyWork,
    JobLoops,
    QuickWork,
    ResumeWork,
)
from daily_agent.feed.job_postings import MAX_SCORE_ATTEMPTS, NEW, SCORED, JobPostings
from daily_agent.feed.job_profile import JobProfile
from daily_agent.feed.job_sync import JobSync
from daily_agent.feed.questions import QuestionSync
from daily_agent.feed.resume_drafts import BUILD, DraftRow, DraftStore, DraftSync
from daily_agent.feed.resume_prep import PLANNING as PREP_PLANNING
from daily_agent.feed.resume_prep import PrepStore, ResumePrep
from daily_agent.feed.resume_tailoring import PENDING as PLAN_PENDING
from daily_agent.feed.resume_tailoring import TailorRow, TailorStore, TailorSync
from daily_agent.feed.story_queue import SyncReport
from daily_agent.models import Insight
from daily_agent.sources import job_portals
from daily_agent.sources.portal_apply import MAX_TRIES
from daily_agent.web.app import create_app

UTC = timezone.utc
NIGHT = datetime(2026, 12, 4, 20, 0, tzinfo=UTC)  # 01:30 in India
LIMIT = "claude error 429: You've hit your 5-hour limit · resets 4:40am (Asia/Calcutta)"


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "loops.db")


def limited(resets_at: datetime = NOW + timedelta(hours=3)) -> PlanLimitError:
    return PlanLimitError(LIMIT, resets_at=resets_at)


def _attempts(engine, row_class, key: str) -> int:
    with Session(engine) as session:
        return session.get(row_class, key).attempts


# --- the plan's limit: reading the reset time ----------------------------------------- #
@pytest.mark.parametrize(
    ("text", "resets"),
    [
        (LIMIT, datetime(2026, 12, 4, 23, 10)),  # 4:40am India = 23:10 UTC
        (
            "You've hit your limit · resets 3pm (Europe/London)",
            datetime(2026, 12, 5, 15, 0),
        ),
        (
            "Weekly limit reached ∙ resets Dec 7, 4am (Asia/Kolkata)",
            datetime(2026, 12, 6, 22, 30),
        ),
        # 1am has passed today: tomorrow's.
        ("5-hour limit reached ∙ resets 1am (UTC)", datetime(2026, 12, 5, 1, 0)),
        (
            "usage limit · resets at 16:00 (UTC)",
            datetime(2026, 12, 4, 16, 0) + timedelta(1),
        ),
    ],
)
def test_the_reset_time_is_read_from_the_error(text, resets):
    assert is_plan_limit(text)
    # A minute after the reset, so the first call after it doesn't hit it again.
    assert plan_reset(text, now=NIGHT) == resets.replace(tzinfo=UTC) + timedelta(
        minutes=1
    )


def test_unreadable_or_unbelievable_resets_are_none():
    for text in (
        "Usage limit reached",
        "limit · resets 13pm (UTC)",
        "limit · resets Foo 7, 4am (UTC)",
        "Claude AI usage limit reached|1764900000",  # a year ago
    ):
        assert plan_reset(text, now=NIGHT) is None, text
    soon = int((NIGHT + timedelta(hours=2)).timestamp())
    assert plan_reset(f"Claude AI usage limit reached|{soon}", now=NIGHT) == (
        NIGHT + timedelta(hours=2, minutes=1)
    )


def test_other_errors_are_not_the_plan_limit():
    assert not is_plan_limit("Overloaded")
    assert not is_plan_limit("boom: not signed in")
    assert not is_plan_limit("Output token limit reached")
    assert not is_plan_limit("Prompt is too long: context limit")
    assert is_plan_limit("Rate limited", 429) and is_plan_limit("x", "429")


# --- the plan's limit: the process-wide pause ----------------------------------------- #
def test_the_gate_pauses_until_the_reset_and_logs_once_each_way(caplog):
    caplog.set_level(logging.WARNING, logger="daily_agent.agents.claude_code")
    now = [NIGHT]
    gate = PlanGate(clock=lambda: now[0])
    error = gate.limit_hit(LIMIT)
    assert isinstance(error, ClaudeCodeError) and str(error) == LIMIT
    resets = datetime(2026, 12, 4, 23, 11, tzinfo=UTC)
    assert error.resets_at == resets and gate.paused_until() == resets
    # Another call hitting it meanwhile (no reset time): one pause, as long.
    assert gate.limit_hit("claude error 429: limit").resets_at == resets
    with pytest.raises(PlanLimitError) as raised:
        gate.check()
    assert raised.value.resets_at == resets and "paused until" in str(raised.value)
    now[0] = resets
    gate.check()  # passes
    assert gate.paused_until() is None
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2
    assert lines[0].startswith("Claude plan limit hit (claude error 429: You've hit")
    assert "pausing Claude work until" in lines[0]
    assert lines[1] == "Claude plan limit has reset: resuming Claude work."


def test_without_a_reset_time_it_pauses_for_a_while():
    gate = PlanGate(clock=lambda: NIGHT)
    assert gate.limit_hit("claude error 429: x").resets_at == NIGHT + PLAN_LIMIT_WAIT


def _result(message: str, status=None) -> bytes:
    event = {"type": "result", "subtype": "success", "is_error": True}
    event.update(result=message, api_error_status=status)
    return json.dumps(event).encode()


def test_a_plan_limit_reply_pauses_every_call():
    with pytest.raises(PlanLimitError, match="^claude error 429: You've hit") as hit:
        parse_output(
            _result(
                "You've hit your 5-hour limit · resets 4:40am (Asia/Calcutta)", 429
            ),
            want_structured=False,
        )
    assert PLAN_GATE.paused_until() == hit.value.resets_at
    PLAN_GATE.reset()
    with pytest.raises(ClaudeCodeError) as other:
        parse_output(_result("Overloaded", 529), want_structured=False)
    assert not isinstance(other.value, PlanLimitError)
    assert PLAN_GATE.paused_until() is None


def _script(tmp_path, body: str):
    script = tmp_path / "claude"
    script.write_text(f"#!{sys.executable}\n{body}")
    script.chmod(0o755)
    return script


async def test_while_paused_claude_is_not_even_started(tmp_path, monkeypatch):
    started = tmp_path / "started"
    script = _script(tmp_path, f"open({str(started)!r}, 'w').write('x')\n")
    monkeypatch.setenv("DAILY_AGENT_CLAUDE_BIN", str(script))
    PLAN_GATE.limit_hit("claude error 429: hit your limit")
    with pytest.raises(PlanLimitError, match="paused until"):
        await run_claude("x", model="claude-code:sonnet", system_prompt="s")
    assert not started.exists()
    PLAN_GATE.reset()
    with pytest.raises(ClaudeCodeError):  # it runs again (and prints nothing)
        await run_claude("x", model="claude-code:sonnet", system_prompt="s")
    assert started.exists()


async def test_a_plan_limit_on_stderr_pauses_too(tmp_path, monkeypatch):
    body = (
        "import sys\n"
        'print("You\'ve hit your limit · resets 4am (UTC)", file=sys.stderr)\n'
        "sys.exit(1)\n"
    )
    monkeypatch.setenv("DAILY_AGENT_CLAUDE_BIN", str(_script(tmp_path, body)))
    with pytest.raises(PlanLimitError, match="exited 1: You've hit your limit"):
        await run_claude("x", model="claude-code:sonnet", system_prompt="s")
    assert PLAN_GATE.paused_until() is not None


# --- parallel scoring ----------------------------------------------------------------- #
@pytest.mark.parametrize("parallel", [1, 2, 3])
def test_scoring_runs_at_most_parallel_calls_at_once(db, parallel):
    JobProfile(db).save({"roles": "Backend"})
    running, peak = [0], [0]

    async def score(request):
        running[0] += 1
        peak[0] = max(peak[0], running[0])
        await asyncio.sleep(0.02)
        running[0] -= 1
        return Match(80, "ok", ["a", "b"], [])

    sync = JobSync(
        db,
        [],
        score,
        today=lambda: TODAY,
        per_run=5,
        parallel=parallel,
        clock=lambda: NOW,
    )
    for n in range(1, 6):
        sync.postings.add(job(n, title=f"Job {n}"), now=NOW)
    report = asyncio.run(sync.run_once())
    assert (report.written, report.remaining) == (5, 0)
    assert peak[0] == parallel
    assert len(sync.postings.by_state(SCORED)) == 5


def test_two_at_once_by_default_and_from_the_setting(db):
    async def score(request):  # pragma: no cover - never called
        raise AssertionError

    assert JobSync(db, [], score, today=lambda: TODAY).parallel == 2
    settings = Settings(_env_file=None, db_path=db, job_score_parallel=3)
    assert cli._job_sync(settings, "claude-code:x").parallel == 3


def test_a_plan_limit_puts_jobs_back_without_counting_a_try(db):
    JobProfile(db).save({"roles": "Backend"})
    hit = [True]

    async def score(request):
        if hit[0]:
            raise limited()
        return Match(80, "ok", ["a", "b"], [])

    sync = JobSync(db, [], score, today=lambda: TODAY, clock=lambda: NOW)
    sync.postings.add(job(1, title="Job 1"), now=NOW)
    sync.postings.add(job(2, title="Job 2"), now=NOW)
    for _ in range(MAX_SCORE_ATTEMPTS + 2):
        report = asyncio.run(sync.run_once())
        assert (report.written, report.failed, report.remaining) == (0, 0, 2)
        assert len(report.errors) == 2 and "429" in report.errors[0]
    waiting = sync.postings.by_state(NEW)
    assert [(p.score_attempts, p.score_error) for p in waiting] == [(0, "")] * 2
    hit[0] = False
    assert asyncio.run(sync.run_once()).written == 2


# --- the resume steps wait out the limit too ------------------------------------------ #
def test_tailoring_waits_out_a_plan_limit(db):
    _, _, (posting_id,) = tailor_setup(db, 88)
    store = TailorStore(db)
    store.request(posting_id, now=NOW)

    async def tailor(request):
        raise limited()

    sync = TailorSync(db, tailor, today=lambda: TODAY, clock=lambda: NOW, auto=False)
    for _ in range(4):
        report = asyncio.run(sync.run_once())
        assert report.failed == 0 and len(report.errors) == 1
    assert store.get(posting_id).state == PLAN_PENDING
    assert _attempts(store._engine, TailorRow, posting_id) == 0


def test_a_draft_build_waits_out_a_plan_limit(db):
    base, posting = draft_setup(db)
    drafts = DraftStore(db)
    drafts.build(posting.id, base.id, EDITS, now=NOW)

    async def write(request):
        raise limited()

    sync = DraftSync(db, write, _printer, today=lambda: TODAY, clock=lambda: NOW)
    for _ in range(4):
        assert asyncio.run(sync.run_once()).failed == 0
    assert drafts.get(posting.id).state == BUILD
    assert _attempts(drafts._engine, DraftRow, posting.id) == 0


def test_the_resume_prep_waits_out_a_plan_limit(db):
    # #268: the prep itself calls no Claude; its plans wait out the limit.
    _, _, posting = prep_setup(db)

    async def tailor(request):
        raise limited()

    prep = ResumePrep(db, clock=lambda: NOW)
    loop = ResumeWork(
        resume_prep=prep,
        tailor=TailorSync(
            db, tailor, today=lambda: TODAY, clock=lambda: NOW, auto=False
        ),
    )
    for _ in range(4):
        assert asyncio.run(loop.run_once()).failed == 0
    assert PrepStore(db).get(posting.id).state == PREP_PLANNING
    store = TailorStore(db)
    assert store.get(posting.id).state == PLAN_PENDING
    assert _attempts(store._engine, TailorRow, posting.id) == 0


# --- and so do Ask answers and on-site applies ---------------------------------------- #
async def test_a_question_waits_for_the_reset_without_counting_an_attempt(db):
    InsightStore(db).add(
        Insight(
            key="insight:x",
            text="Back off.",
            title="Back off",
            type="gotcha",
            tags=[],
            source_session="s1",
            captured_at=NOW,
        )
    )
    asked: list = []
    reset = NOW + timedelta(hours=3)

    async def answer(request):
        asked.append(request)
        raise limited(reset)

    sync = QuestionSync(db, answer, clock=lambda: NOW)
    sync.store.ask("insight:x", "Why?", now=NOW)
    report = await sync.run_once()
    assert report.failed == 0
    (question,) = sync.store.thread("insight:x")
    assert question.retrying and question.attempts == 0
    assert question.retry_at == reset and question.error.startswith("claude error 429")
    await sync.run_once()  # not before the reset
    assert len(asked) == 1


def test_applying_on_a_job_site_waits_out_a_plan_limit(db):
    posting = add_site_job(db, 1, score=90)

    class Limited(FakeInstahyre):
        async def goto(self, url, *, capture=""):
            raise limited(SITE_NOW + timedelta(hours=2))

    clock = [SITE_NOW]
    step = applier(db, Limited(), clock=clock)
    report = asyncio.run(step.run_once())
    assert (report.checked, report.failed) == (1, 0)
    clock[0] = SITE_NOW + timedelta(hours=1)
    assert asyncio.run(step.run_once()).checked == 0  # waits for the reset
    for n in range(1, MAX_TRIES + 2):  # more passes than tries: none counted
        clock[0] = SITE_NOW + timedelta(hours=3 * n)
        assert asyncio.run(step.run_once()).failed == 0
    assert JobPostings(db).get(posting.id).state == SCORED
    step.browser = FakeInstahyre()
    assert asyncio.run(step.run_once()).written == 1


# --- one opener of the jobs browser at a time ---------------------------------------- #
class FakeChrome:
    """``ChromeBrowser``'s shape: a profile directory, opened and closed."""

    events: list[str] = []

    def __init__(self, profile_dir=None, *, headless=True):
        self.profile_dir = profile_dir or job_portals.PROFILE_DIR

    async def __aenter__(self):
        self.events.append("open")
        await asyncio.sleep(0.01)
        return self

    async def __aexit__(self, *exc):
        self.events.append("close")


async def _use(factory, name: str, *, fail: bool = False) -> None:
    async with factory() as _browser:
        FakeChrome.events.append(f"{name} in")
        await asyncio.sleep(0.02)
        if fail:
            raise RuntimeError("the page broke")
        FakeChrome.events.append(f"{name} out")


async def test_finding_and_applying_take_turns_with_the_jobs_browser(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(job_portals, "ChromeBrowser", FakeChrome)
    monkeypatch.setattr(FakeChrome, "events", [])
    find, apply = job_portals.chrome(), job_portals.chrome(headless=False)
    await asyncio.gather(_use(find, "find"), _use(apply, "apply"))
    assert FakeChrome.events == [
        "open",
        "find in",
        "find out",
        "close",
        "open",
        "apply in",
        "apply out",
        "close",
    ]
    # A failure inside lets the next one in.
    FakeChrome.events.clear()
    results = await asyncio.gather(
        _use(find, "find", fail=True), _use(apply, "apply"), return_exceptions=True
    )
    assert isinstance(results[0], RuntimeError) and results[1] is None
    assert FakeChrome.events[-3:] == ["apply in", "apply out", "close"]
    # Another profile isn't held up.
    FakeChrome.events.clear()
    other = job_portals.chrome(profile_dir=tmp_path / "other")
    await asyncio.gather(_use(find, "find"), _use(other, "other"))
    assert FakeChrome.events.index("other in") < FakeChrome.events.index("find out")


# --- the loop split ------------------------------------------------------------------- #
class Step:
    """A sync that records its passes (and ``advance``, for resume prep)."""

    def __init__(self, name: str, calls: list, report: SyncReport | None = None):
        self.name, self.calls = name, calls
        self.report = report or SyncReport()

    async def run_once(self) -> SyncReport:
        self.calls.append(self.name)
        return self.report

    def advance(self, report=None) -> int:
        self.calls.append(f"{self.name}.advance")
        return 0


def test_resume_work_decides_then_plans_then_builds():
    calls: list = []
    work = ResumeWork(
        resume_prep=Step("prep", calls, SyncReport(written=1)),
        tailor=Step("tailor", calls, SyncReport(written=1, failed=1)),
        drafts=Step("drafts", calls, SyncReport(errors=["x"])),
    )
    report = asyncio.run(work.run_once())
    assert calls == ["prep", "tailor", "prep.advance", "drafts"]
    assert (report.written, report.failed, report.errors) == (2, 1, ["x"])
    assert asyncio.run(ResumeWork().run_once()) == SyncReport()


def test_apply_work_applies_then_reads_the_mail():
    calls: list = []
    work = ApplyWork(
        apply=Step("ats", calls, SyncReport(written=1, remaining=4)),
        portal_apply=[Step("instahyre", calls), Step("naukri", calls)],
        job_mail=Step("mail", calls, SyncReport(written=1, remaining=2)),
    )
    report = asyncio.run(work.run_once())
    assert calls == ["ats", "instahyre", "naukri", "mail"]
    # Only the mail backlog keeps the loop going (as in the Ask loop before).
    assert (report.written, report.remaining) == (2, 2)


def test_job_loops_run_the_stages_that_are_on():
    calls: list = []
    loops = JobLoops(jobs=Step(JOBS, calls), quick=Step(QUICK, calls))
    assert [name for name, _ in loops.loops()] == [JOBS, QUICK]
    asyncio.run(loops.run_once())
    assert calls == [JOBS, QUICK]


def test_quick_work_starts_chrome_runs_then_copies_to_the_folder():
    calls: list = []

    class Drafts:
        async def run_exports(self) -> SyncReport:
            calls.append("exports")
            return SyncReport(written=1)

        async def run_once(self):  # pragma: no cover - the resume loop's
            raise AssertionError("builds never run in the quick loop")

    work = QuickWork(chrome_apply=Step("chrome", calls), drafts=Drafts())
    report = asyncio.run(work.run_once())
    assert calls == ["chrome", "exports"] and report.written == 1


async def test_a_folder_copy_does_not_wait_behind_a_build(db, tmp_path):
    base, posting = draft_setup(db)
    drafts = DraftStore(db)
    drafts.build(posting.id, base.id, EDITS, now=NOW)
    folder = tmp_path / "resumes"
    sync = DraftSync(
        db,
        _writer([]),
        _printer,
        today=lambda: TODAY,
        clock=lambda: NOW,
        export_dir=folder,
    )
    assert (await sync.run_once()).written == 1  # version 1
    building, release = asyncio.Event(), asyncio.Event()
    write = sync.write

    async def slow_write(request):  # a revision that takes minutes
        building.set()
        await release.wait()
        return await write(request)

    sync.write = slow_write
    other = JobPostings(db).add(job(2, company="Swiggy", title="SDE-2"), now=NOW)
    drafts.build(other.id, base.id, EDITS, now=NOW)  # another job's build
    resumes = asyncio.create_task(ResumeWork(drafts=sync).run_once())
    await building.wait()
    drafts.export(posting.id, "SDE-2", now=NOW)  # "Save to my resumes folder"
    report = await asyncio.wait_for(QuickWork(drafts=sync).run_once(), 5)
    assert report.written == 1 and len(list(folder.rglob("*.pdf"))) == 1
    assert not resumes.done()  # the build is still going
    release.set()
    assert (await resumes).written == 1


def test_the_cli_splits_the_ask_loop_from_the_job_loops(db):
    settings = Settings(_env_file=None, db_path=db)
    ask = cli._question_sync(settings)
    for gone in ("jobs", "apply", "job_mail", "tailor", "drafts", "resume_prep"):
        assert not hasattr(ask, gone), gone
    assert not hasattr(ask, "portal_apply") and not hasattr(ask, "chrome_apply")
    loops = cli._job_loops(settings)
    assert isinstance(loops.jobs, JobSync) and loops.jobs.parallel == 2
    assert isinstance(loops.resumes.resume_prep, ResumePrep)
    assert isinstance(loops.resumes.tailor, TailorSync)
    assert isinstance(loops.resumes.drafts, DraftSync)
    assert isinstance(loops.applying.apply, ApplySync)
    assert loops.applying.portal_apply == []  # no jobs-browser session here
    assert loops.applying.job_mail is None  # no Gmail here
    assert loops.quick.drafts is loops.resumes.drafts  # folder copies, at once
    if sys.platform != "darwin":
        assert loops.quick.chrome_apply is None  # Apply in my Chrome: Mac only


def _until(check, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.02)
    raise AssertionError("timed out")


class AskSteps(QuestionSync):
    """The Ask loop, recording its passes."""

    calls: list

    async def run_once(self, *, limit=None) -> SyncReport:
        self.calls.append("ask")
        return SyncReport()


def _ready_job(db, n: int):
    store = JobPostings(db)
    posting = store.add(
        job(
            n,
            title=f"Job {n}",
            external_id=f"acme:{n}",
            apply_kind="ats",
            url=f"https://boards.greenhouse.io/acme/jobs/{n}",
        ),
        now=NOW,
    )
    store.score(posting.id, 80, ["a"], [], min_score=60, now=NOW)
    store.approve(posting.id, now=NOW)
    return store.mark_ready(posting.id, now=NOW)


def test_the_web_app_runs_each_loop_and_wakes_the_right_one(db):
    calls: list = []
    ask = AskSteps(db, lambda request: "x")
    ask.calls = calls
    loops = JobLoops(
        jobs=Step(JOBS, calls),
        resumes=Step(RESUMES, calls),
        applying=Step(APPLYING, calls),
        quick=Step(QUICK, calls),
    )
    first, second = _ready_job(db, 1), _ready_job(db, 2)
    app = create_app(
        db,
        questions=ask,
        question_loop=True,
        question_poll_seconds=3600,  # only a wake starts another pass
        job_loops=loops,
        job_loop=True,
        job_fetcher=None,
    )

    def wakes(post, stage: str) -> None:
        calls.clear()
        res = post()
        assert res.status_code == 303, res.text
        _until(lambda: stage in calls)
        time.sleep(0.1)
        assert calls == [stage]

    with TestClient(app, follow_redirects=False) as client:
        _until(lambda: len(calls) == 5)  # every loop's first pass
        assert sorted(calls) == sorted(["ask", JOBS, RESUMES, APPLYING, QUICK])
        wakes(
            lambda: client.post(
                "/jobs/boards", data={"url": "https://jobs.lever.co/acme/3c3c/apply"}
            ),
            JOBS,
        )
        wakes(
            lambda: client.post(
                "/jobs",
                data={
                    "url": "https://acme.com/careers/42",
                    "title": "Backend Engineer",
                    "company": "Acme",
                    "description": "Go and Postgres.",
                },
            ),
            RESUMES,
        )
        wakes(lambda: client.post(f"/jobs/{first.id}", data={"do": "retry"}), APPLYING)
        wakes(lambda: client.post(f"/jobs/{second.id}", data={"do": "chrome"}), QUICK)
        wakes(lambda: client.post("/assistant", data={"text": "Hi"}), "ask")


def test_the_folder_copy_wakes_the_quick_loop_and_edits_the_resume_loop(db):
    base, posting = draft_setup(db)
    DraftStore(db).build(posting.id, base.id, EDITS, now=NOW)
    asyncio.run(
        DraftSync(
            db, _writer([]), _printer, today=lambda: TODAY, clock=lambda: NOW
        ).run_once()
    )
    calls: list = []
    loops = JobLoops(resumes=Step(RESUMES, calls), quick=Step(QUICK, calls))
    app = create_app(db, job_loops=loops, job_loop=True, question_poll_seconds=3600)
    url = f"/jobs/{posting.id}/tailor"
    with TestClient(app, follow_redirects=False) as client:
        _until(lambda: len(calls) == 2)
        for form, stage in (
            ({"do": "export", "folder": "SDE-2"}, QUICK),
            ({"do": "revise", "notes": "one page"}, RESUMES),
        ):
            calls.clear()
            assert client.post(url, data=form).status_code == 303
            _until(lambda: stage in calls)
            time.sleep(0.1)
            assert calls == [stage]


def test_without_job_loop_the_pipeline_never_runs(db):
    # The feed server (no claude, #114) builds the loops but never starts them.
    calls: list = []
    app = create_app(db, job_loops=JobLoops(jobs=Step(JOBS, calls)), job_loop=False)
    with TestClient(app) as client:
        client.get("/jobs")
        time.sleep(0.1)
    assert calls == []
