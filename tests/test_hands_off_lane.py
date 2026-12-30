"""The hands-off lane (#258): auto-approve (straight to Ready to apply, #283),
auto-queue Apply in my Chrome, auto-submit when sure. Offline: Claude
(scoring, the Chrome run) is a fake; tmp_path SQLite."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient
from test_jobs_inbox import NOW, TODAY, job
from test_resume import make_pdf

from daily_agent.agents.job_matcher import Match
from daily_agent.feed import chrome_apply as ca
from daily_agent.feed.chrome_apply import (
    APPLIED,
    AUTO_IF_SURE,
    CONFIRM,
    NEEDS_YOU,
    QUEUED,
    ChromeApply,
    ChromeRuns,
    DriveRequest,
    Outcome,
    submit_policy,
)
from daily_agent.feed.job_postings import (
    READY,
    SCORED,
    SKIPPED,
    JobPostings,
)
from daily_agent.feed.job_postings import APPLIED as JOB_APPLIED
from daily_agent.feed.job_profile import JobProfile
from daily_agent.feed.job_sync import JobSync
from daily_agent.feed.resume import Resumes
from daily_agent.sources import chrome_driver as cd
from daily_agent.web.app import create_app


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "lane.db")


# --- 1. auto-approve ------------------------------------------------------------------ #
def _scored(db, n, score, **over):
    store = JobPostings(db)
    posting = store.add(job(n, **over), now=NOW)
    return store.score(posting.id, score, ["a"], [], min_score=60, now=NOW)


def test_auto_approve_takes_good_matches_only(db):
    store = JobPostings(db)
    good = _scored(db, 1, 82, title="Backend Engineer")
    edge = _scored(db, 2, 70, title="Platform Engineer")
    low = _scored(db, 3, 65, title="Data Engineer")
    best = _scored(db, 5, 90, title="SDE Linked", apply_url="https://x.io/a")
    skipped_co = _scored(db, 6, 95, company="Globex", title="SRE")
    done = store.auto_approve(
        min_score=70, skips=lambda c: c == "Globex", now=NOW + timedelta(minutes=1)
    )
    assert [p.id for p in done] == [best.id, good.id, edge.id]  # best first
    for p in (good, edge, best):
        now = store.get(p.id)
        assert now.state == READY and now.auto_approved is not None
    for p in (low, skipped_co):
        assert store.get(p.id).state == SCORED and store.get(p.id).auto_approved is None
    assert store.auto_approve(min_score=0) == []  # 0 is off


def test_a_post_with_no_text_waits_for_the_reader(db):
    """Its score is a guess from the title (#308): never approved by itself,
    and skipped only when the title alone is a misfit."""
    store = JobPostings(db)

    def scored(n, score, text):
        posting = store.add(job(n, title=f"Role {n}", description=text), now=NOW)
        return store.score(posting.id, score, ["a"], [], min_score=75, now=NOW)

    high = scored(1, 90, "")
    middling = scored(2, 60, " \n ")
    misfit = scored(3, 49, "")
    read_low = scored(4, 74, "Python and Postgres")
    read_good = scored(5, 75, "Python and Postgres")
    assert [high.state, middling.state] == [SCORED, SCORED]
    assert misfit.state == SKIPPED and "minimum of 50" in misfit.skip_reason
    assert read_low.state == SKIPPED and "minimum of 75" in read_low.skip_reason
    assert [p.id for p in store.auto_approve(min_score=75, now=NOW)] == [read_good.id]
    assert store.get(high.id).state == SCORED
    # The reader can still approve it.
    assert store.approve(high.id, now=NOW).state == READY


def test_a_lower_minimum_still_holds_for_a_post_with_no_text(db):
    store = JobPostings(db)
    posting = store.add(job(1, description=""), now=NOW)
    assert store.score(posting.id, 45, ["a"], [], min_score=40, now=NOW).state == SCORED


def test_a_job_the_reader_skipped_is_never_approved_again(db):
    store = JobPostings(db)
    posting = _scored(db, 1, 90)
    store.auto_approve(min_score=70, now=NOW)
    store.skip(posting.id, now=NOW)
    store.unskip(posting.id, now=NOW)  # back to Matches: the reader's call now
    assert store.auto_approve(min_score=70, now=NOW) == []
    assert store.get(posting.id).state == SCORED


def test_job_sync_approves_after_scoring(db):
    Resumes(db).save_bank("Five years of Go")
    JobProfile(db).save({"roles": "Backend", "skip_companies": "Initech"})

    async def score(request):
        return Match(88 if request.company != "Weak Co" else 40, "ok", [], [])

    def sync(auto):
        return JobSync(
            db, [], score, today=lambda: TODAY, clock=lambda: NOW, auto_approve=auto
        )

    off = sync(0)
    first = off.postings.add(job(1), now=NOW)
    asyncio.run(off.run_once())
    assert off.postings.get(first.id).state == SCORED  # off: waits for the reader

    on = sync(70)
    weak = on.postings.add(job(2, company="Weak Co", title="X"), now=NOW)
    asyncio.run(on.run_once())
    assert on.postings.get(first.id).state == READY  # the backlog too
    assert on.postings.get(weak.id).state == SKIPPED  # below the minimum
    # A company put on the skip list after scoring is never approved.
    late = on.postings.add(job(3, company="Initech", title="Y"), now=NOW)
    on.postings.score(late.id, 90, [], [], min_score=60, now=NOW)
    on.approve_matches()
    assert on.postings.get(late.id).state == SCORED


# --- 3 + 4. auto-queue Chrome and submit when sure ---------------------------------------- #
def _ready(db, n, score, **over):
    resumes = Resumes(db)
    cv = resumes.current() or resumes.upload(
        "cv.pdf", make_pdf("Backend Engineer Python"), name="Backend CV"
    )
    store = JobPostings(db)
    posting = store.add(
        job(n, title=f"Engineer {n}", company=over.pop("company", f"Co{n}"), **over),
        now=NOW,
    )
    store.score(posting.id, score, [], [], min_score=0, resume_id=cv.id, now=NOW)
    return store.mark_ready(posting.id, cv.id, "fits", now=NOW)


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


def _chrome(db, tmp_path, outcomes, seen, notes, **over):
    outcomes = list(outcomes)

    async def drive(request: DriveRequest) -> Outcome:
        seen.append(request)
        return outcomes.pop(0)

    return ChromeApply(
        db,
        drive,
        today=over.pop("today", lambda: TODAY),
        workdir=tmp_path / "work",
        notify=notes.append,
        feed_url="https://feed.example",
        clock=over.pop("clock", Clock()),
        **{"auto": True, "submit": AUTO_IF_SURE, **over},
    )


async def _pass(app):
    await app.run_once()
    await app.wait()


def test_ready_jobs_are_queued_best_first_one_at_a_time(db, tmp_path):
    low, high = _ready(db, 1, 72), _ready(db, 2, 91)
    seen, notes = [], []
    app = _chrome(
        db,
        tmp_path,
        [Outcome("failed", "The job closed"), Outcome("needs_you", "CAPTCHA")],
        seen,
        notes,
    )
    asyncio.run(_pass(app))
    assert [r.title for r in seen] == ["Engineer 2"]
    runs = ChromeRuns(db)
    assert runs.latest(high.id).auto_queued and runs.latest(high.id).state == "failed"
    asyncio.run(_pass(app))
    assert [r.title for r in seen] == ["Engineer 2", "Engineer 1"]
    assert runs.latest(low.id).state == NEEDS_YOU
    asyncio.run(_pass(app))  # a stopped run stays for the reader: never again
    assert len(seen) == 2 and len(runs.posting_ids()) == 2


def test_nothing_is_queued_while_a_run_waits_or_when_off(db, tmp_path):
    a, b = _ready(db, 1, 80), _ready(db, 2, 90)
    runs = ChromeRuns(db)
    runs.request(a.id, now=NOW)  # the reader's own tap
    app = _chrome(db, tmp_path, [], [], [], auto=True)
    app.queue_next()
    assert runs.latest(b.id) is None  # one waiting already
    runs.stop(a.id)
    off = _chrome(db, tmp_path, [], [], [], auto=False)
    assert off.queue_next() is None
    skip = _chrome(db, tmp_path, [], [], [], skip=lambda p: p.id == b.id)
    assert skip.queue_next() is None  # b is another lane's; a had a run
    assert runs.latest(b.id) is None


def test_the_daily_cap(db, tmp_path):
    ids = [_ready(db, n, 80 + n).id for n in range(1, 4)]
    day = [TODAY]
    app = _chrome(db, tmp_path, [], [], [], per_day=2, today=lambda: day[0])
    runs = ChromeRuns(db)

    def queue_and_finish():
        run = app.queue_next()
        if run is not None:
            claimed = runs.claim(now=NOW)
            runs.finish(claimed.id, CONFIRM, message="filled", now=NOW)
        return run

    assert queue_and_finish() and queue_and_finish()
    assert queue_and_finish() is None  # 2 a day
    assert runs.auto_count(TODAY.isoformat()) == 2
    day[0] = TODAY + timedelta(days=1)
    assert queue_and_finish().posting_id == ids[0]  # the next day, the last one


def test_auto_submit_when_sure_sends_one_telegram_line(db, tmp_path):
    posting = _ready(db, 1, 90, company="Acme")
    seen, notes = [], []
    app = _chrome(
        db, tmp_path, [Outcome("applied", "Thanks for applying")], seen, notes
    )
    asyncio.run(_pass(app))
    request = seen[0]
    assert request.submit_if_sure and not request.may_submit
    run = ChromeRuns(db).latest(posting.id)
    assert run.state == APPLIED and run.auto_submitted
    assert JobPostings(db).get(posting.id).state == JOB_APPLIED
    assert len(notes) == 1
    line = notes[0]
    assert "Acme" in line and "Engineer 1" in line and "Backend CV" in line
    assert f"https://feed.example/jobs?tab=applied#job-{posting.id}" in line
    assert "\n" not in line

    page = TestClient(create_app(db)).get("/jobs?tab=applied").text
    assert "in your Chrome, submitted automatically" in page


def test_a_guess_stops_it_and_is_shown(db, tmp_path):
    posting = _ready(db, 1, 90)
    seen, notes = [], []
    guesses = (("Willing to work Saturdays?", "Yes"),)
    app = _chrome(
        db,
        tmp_path,
        [
            Outcome("needs_you", "Solve the CAPTCHA", guesses=guesses),
            Outcome("ready_to_submit", "All filled", guesses=(("Visa?", "No"),)),
        ],
        seen,
        notes,
    )
    asyncio.run(_pass(app))
    runs = ChromeRuns(db)
    assert runs.latest(posting.id).guesses == guesses
    runs.proceed(posting.id, "solved")
    asyncio.run(_pass(app))
    assert not seen[1].submit_if_sure  # a guess on record: never by itself again
    run = runs.latest(posting.id)
    assert run.state == CONFIRM and not run.auto_submitted
    assert run.guesses == (("Willing to work Saturdays?", "Yes"), ("Visa?", "No"))
    assert "guessed 2 answer(s)" in notes[-1] and "Visa? → No" in notes[-1]

    page = TestClient(create_app(db)).get("/jobs?tab=ready").text
    assert "Claude guessed 2 answers" in page and "Willing to work Saturdays?" in page
    assert "Queued automatically" in page and 'value="chrome_submit"' in page

    runs.stop(posting.id)
    runs.request(posting.id)  # "Try again in my Chrome": a new run, same job
    app = _chrome(db, tmp_path, [Outcome("ready_to_submit", "ok")], seen, notes)
    asyncio.run(_pass(app))
    assert not seen[2].submit_if_sure  # the earlier guess would come back
    assert ("Visa?", "No") not in runs.latest(posting.id).guesses

    runs.submit(posting.id)  # the reader's go-ahead, as before
    app = _chrome(db, tmp_path, [Outcome("applied", "Done")], seen, notes)
    asyncio.run(_pass(app))
    assert seen[3].may_submit and not seen[3].submit_if_sure
    assert not runs.latest(posting.id).auto_submitted
    assert "Applied in your Chrome" in notes[-1]


def test_confirm_policy_never_submits_by_itself(db, tmp_path):
    posting = _ready(db, 1, 90)
    seen = []
    app = _chrome(
        db,
        tmp_path,
        [Outcome("ready_to_submit", "filled")],
        seen,
        [],
        submit=submit_policy("confirm"),
    )
    asyncio.run(_pass(app))
    assert not seen[0].submit_if_sure and not seen[0].may_submit
    assert ChromeRuns(db).latest(posting.id).state == CONFIRM
    assert submit_policy("Auto-If-Sure") == AUTO_IF_SURE
    assert submit_policy("yolo") == "confirm"  # unknown: the careful one


def test_earlier_answers_reach_the_next_run(db, tmp_path):
    posting = _ready(db, 1, 90)
    ChromeRuns(db).request(posting.id, now=NOW)
    seen = []
    app = _chrome(
        db,
        tmp_path,
        [
            Outcome("needs_you", "OTP", answers=(("Notice period?", "30 days"),)),
            Outcome("ready_to_submit", "ok"),
        ],
        seen,
        [],
    )
    asyncio.run(_pass(app))
    ChromeRuns(db).proceed(posting.id)
    asyncio.run(_pass(app))
    assert seen[1].earlier_answers == (("Notice period?", "30 days"),)
    prompt = cd.build_prompt(seen[1])
    assert "already said" in prompt and "30 days" in prompt


def test_the_queued_run_is_shown_and_stoppable(db, tmp_path):
    posting = _ready(db, 1, 90)
    app = _chrome(db, tmp_path, [], [], [])
    assert app.queue_next().state == QUEUED
    client = TestClient(create_app(db), follow_redirects=False)
    page = client.get("/jobs?tab=ready").text
    assert "Queued automatically" in page and 'value="chrome_stop"' in page
    client.post(f"/jobs/{posting.id}", data={"do": "chrome_stop"})
    assert ChromeRuns(db).latest(posting.id).state == "stopped"
    assert app.queue_next() is None  # never queued again by itself
    client.post(f"/jobs/{posting.id}", data={"do": "chrome"})  # the reader can
    assert ChromeRuns(db).latest(posting.id).state == QUEUED


# --- the driver ----------------------------------------------------------------------------- #
def _request(**over) -> DriveRequest:
    from pathlib import Path

    values = dict(
        title="SE",
        company="Acme",
        location="Mumbai",
        job_url="https://acme.wd5.myworkdayjobs.com/acme/job/x",
        description="",
        profile={"full_name": "A B", "answers": []},
        resume_path=Path("/tmp/x/cv.pdf"),
        resume_label="Backend",
    )
    values.update(over)
    return DriveRequest(**values)


def test_the_prompt_says_when_it_may_submit():
    sure = cd.build_prompt(_request(submit_if_sure=True))
    assert "only if you're sure" in sure and "guesses" in sure
    assert "Don't submit" not in sure
    told = cd.build_prompt(_request(may_submit=True, submit_if_sure=True))
    assert "gave the go-ahead to submit:" in told and "only if" not in told
    never = cd.build_prompt(_request())
    assert "Don't submit" in never and "only if you're sure" not in never
    assert "Never solve a CAPTCHA" in cd.SYSTEM_PROMPT  # still stops for those
    assert "only if sure" in cd.SYSTEM_PROMPT


def test_guesses_are_in_the_schema_and_parsed(tmp_path):
    args = cd.build_args("claude", model="claude-code:opus", config_path=tmp_path / "m")
    schema = json.loads(args[args.index("--json-schema") + 1])
    assert "guesses" in schema["required"]
    out = cd.outcome_from(
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "result": "",
                "structured_output": {
                    "status": "ready_to_submit",
                    "message": "filled",
                    "progress": "",
                    "tab_url": "",
                    "answers": [],
                    "guesses": [
                        {"question": " Visa? ", "answer": " No "},
                        {"question": "", "answer": "x"},
                    ],
                },
            }
        ).encode()
    )
    assert out.guesses == (("Visa?", "No"),)


# --- side by side (#300) ------------------------------------------------------------------ #
class Side:
    """An app whose runs go on until the test ends them, by job title."""

    def __init__(self, db, tmp_path, **over):
        self.clock = Clock()
        self.going: dict[str, asyncio.Future] = {}
        self.notes: list[str] = []
        self.app = _chrome(
            db,
            tmp_path,
            [],
            [],
            self.notes,
            clock=self.clock,
            **{"parallel": 3, **over},
        )
        self.app.drive = self.drive

    async def drive(self, request):
        ended = self.going[request.title] = asyncio.get_running_loop().create_future()
        try:
            return await ended
        finally:
            del self.going[request.title]

    async def tick(self, seconds=30):
        self.clock.now += timedelta(seconds=seconds)
        await self.app.run_once()
        await asyncio.sleep(0)

    async def end(self, title, outcome):
        self.going[title].set_result(outcome)
        for _ in range(5):
            await asyncio.sleep(0)

    async def end_all(self):
        for title in list(self.going):
            await self.end(title, Outcome("failed", "closed"))
        await self.app.wait()


def test_up_to_three_runs_go_on_side_by_side(db, tmp_path):
    for n in range(1, 6):
        _ready(db, n, 90 - n)

    async def scenario():
        side = Side(db, tmp_path)
        await side.tick()
        assert sorted(side.going) == ["Engineer 1"]
        await side.tick(5)  # too soon after the first: LinkedIn gets one at a time
        assert sorted(side.going) == ["Engineer 1"]
        assert not ChromeRuns(db).waiting()  # nor is it queued yet
        await side.tick()
        await side.tick()
        assert sorted(side.going) == ["Engineer 1", "Engineer 2", "Engineer 3"]
        await side.tick()  # full
        assert len(side.going) == 3 and len(ChromeRuns(db).posting_ids()) == 3
        await side.end("Engineer 2", Outcome("applied", "Thanks"))
        await side.tick()
        assert sorted(side.going) == ["Engineer 1", "Engineer 3", "Engineer 4"]
        await side.end_all()

    asyncio.run(scenario())


def test_the_daily_cap_counts_runs_side_by_side(db, tmp_path):
    for n in range(1, 5):
        _ready(db, n, 80)

    async def scenario():
        side = Side(db, tmp_path, per_day=2)
        for _ in range(4):
            await side.tick()
        assert len(side.going) == 2
        await side.end_all()

    asyncio.run(scenario())


def test_two_jobs_at_one_company_never_go_on_together(db, tmp_path):
    first = _ready(db, 1, 95, company="Acme")
    second = _ready(db, 2, 94, company="ACME ")
    _ready(db, 3, 60, company="Other")

    async def scenario():
        side = Side(db, tmp_path)
        await side.tick()
        await side.tick()  # the other company's, though Acme's scored higher
        assert sorted(side.going) == ["Engineer 1", "Engineer 3"]
        runs = ChromeRuns(db)
        assert runs.latest(second.id) is None
        runs.request(second.id, now=side.clock.now)  # the reader's own tap waits too
        await side.tick()
        assert runs.latest(second.id).state == QUEUED
        await side.end("Engineer 1", Outcome("applied", "Thanks"))
        assert runs.latest(first.id).state == APPLIED
        await side.tick()
        assert sorted(side.going) == ["Engineer 2", "Engineer 3"]
        await side.end_all()

    asyncio.run(scenario())


def test_a_linkedin_warning_starts_nothing_more_while_others_finish(db, tmp_path):
    for n in range(1, 5):
        _ready(db, n, 90 - n)

    async def scenario():
        side = Side(db, tmp_path)
        await side.tick()
        await side.tick()
        await side.end(
            "Engineer 1", Outcome("needs_you", "Security check", linkedin_warning=True)
        )
        await side.tick()
        await side.tick()
        assert sorted(side.going) == ["Engineer 2"]
        await side.end_all()
        await side.tick()
        assert side.going == {} and len(ChromeRuns(db).posting_ids()) == 2

    asyncio.run(scenario())


def test_only_a_dead_macs_run_is_handed_back(db, tmp_path):
    ours, dead = _ready(db, 1, 90), _ready(db, 2, 80)

    async def scenario():
        side = Side(db, tmp_path, auto=False)
        runs = ChromeRuns(db)
        runs.request(dead.id, now=NOW)
        runs.claim(now=NOW)  # another process took it, and died
        runs.request(ours.id, now=NOW)
        await side.tick()
        await side.tick(ca.STALE_AFTER.total_seconds() + 60)
        assert runs.latest(dead.id).state == NEEDS_YOU
        assert runs.latest(ours.id).state == "running"
        await side.end_all()

    asyncio.run(scenario())


def test_runs_side_by_side_start_one_chrome(monkeypatch, tmp_path):
    started, up = [], []

    async def ensure(url, profile):
        if not up:
            started.append(url)
            await asyncio.sleep(0.01)
            up.append(url)

    async def no_claude(*args, **kwargs):
        raise RuntimeError("no claude here")

    monkeypatch.setattr(cd, "ensure_chrome", ensure)
    monkeypatch.setattr(cd.asyncio, "create_subprocess_exec", no_claude)
    driver = cd.ClaudeInChrome("claude-code:opus", binary="claude")
    driver.accounts = None

    def request(n):
        folder = tmp_path / str(n)
        folder.mkdir()
        return DriveRequest(
            title="SE",
            company="Acme",
            location="",
            job_url="https://x.io/a",
            description="",
            profile={},
            resume_path=folder / "cv.pdf",
            resume_label="CV",
        )

    async def scenario():
        await asyncio.gather(
            *(driver(request(n)) for n in range(3)), return_exceptions=True
        )

    asyncio.run(scenario())
    assert len(started) == 1
    assert "Other applications may be going on" in cd.SYSTEM_PROMPT


# --- wiring ------------------------------------------------------------------------------- #
def test_settings_and_wiring(monkeypatch):
    from daily_agent import cli, config

    defaults = config.Settings(_env_file=None)
    assert defaults.job_auto_approve_score == 70
    assert defaults.chrome_apply_auto and defaults.chrome_apply_per_day == 30
    assert defaults.chrome_apply_submit == AUTO_IF_SURE

    settings = config.Settings(_env_file=None, job_auto_approve_score=75)
    assert cli._job_sync(settings, "claude-code:x").auto_approve == 75

    monkeypatch.setattr("sys.platform", "darwin")
    chrome = cli._chrome_apply(
        config.Settings(
            _env_file=None,
            chrome_apply_per_day=5,
            chrome_apply_submit="confirm",
            auto_apply="submit",
        ),
        "claude-code:x",
    )
    assert chrome.auto and chrome.per_day == 5 and chrome.submit == "confirm"
    assert defaults.chrome_apply_parallel == chrome.parallel == 1  # one, unless set
    for asked, got in ((2, 2), (0, 1), (9, ca.MAX_PARALLEL)):
        some = config.Settings(_env_file=None, chrome_apply_parallel=asked)
        assert cli._chrome_apply(some, "claude-code:x").parallel == got
    assert chrome.skip is not None  # the ATS lane submits: its jobs aren't queued
    dry = cli._chrome_apply(config.Settings(_env_file=None), "claude-code:x")
    assert dry.submit == AUTO_IF_SURE
    easy = SimpleNamespace(apply_kind="easy_apply", apply_url="", url="")
    unknown = SimpleNamespace(apply_kind="unknown", apply_url="", url="")
    site = SimpleNamespace(apply_kind="external", apply_url="", url="")
    assert not any(dry.skip(job) for job in (easy, unknown, site))
    held = cli._chrome_apply(
        config.Settings(_env_file=None, chrome_apply_easy=False), "claude-code:x"
    )  # Easy Apply jobs wait for the reader (#292)
    assert held.skip(easy) and held.skip(unknown) and not held.skip(site)


def test_only_the_readers_google_account_is_used():
    assert "only the one with the email in the reader's profile" in cd.SYSTEM_PROMPT
    assert ca.PER_DAY == 30


def test_the_driver_leaves_jobs_that_pay_below_the_readers_current_pay():
    base = dict(
        title="SE",
        company="Acme",
        location="Mumbai",
        job_url="https://www.linkedin.com/jobs/view/1",
        description="",
        resume_path=Path("/tmp/x/cv.pdf"),
        resume_label="Backend",
    )
    prompt = cd.build_prompt(DriveRequest(profile={"current_ctc": "25"}, **base))
    assert "## The lowest pay the reader takes\n\n25 a year" in prompt
    assert "lowest pay" not in cd.build_prompt(DriveRequest(profile={}, **base))
    assert "is below it, don't apply" in cd.SYSTEM_PROMPT
