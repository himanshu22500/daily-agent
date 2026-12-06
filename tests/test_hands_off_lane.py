"""The hands-off tailored lane (#258): auto-approve, auto-finalise the
tailored resume, auto-queue Apply in my Chrome, auto-submit when sure.
Offline: Claude (scoring, planning, writing, the Chrome run) and the PDF
printer are fakes; tmp_path SQLite."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from starlette.testclient import TestClient
from test_jobs_inbox import NOW, TODAY, job
from test_resume import make_pdf
from test_resume_drafts import _printer, _writer
from test_resume_tailoring import BANK, REPLY

from daily_agent.agents.job_matcher import Match
from daily_agent.agents.resume_tailor import parse_plan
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
    APPROVED,
    READY,
    SCORED,
    SKIPPED,
    JobPostings,
)
from daily_agent.feed.job_postings import APPLIED as JOB_APPLIED
from daily_agent.feed.job_profile import JobProfile
from daily_agent.feed.job_sync import JobSync
from daily_agent.feed.job_loops import ResumeWork
from daily_agent.feed.resume import Resumes, bank_fingerprint
from daily_agent.feed.resume_drafts import SAVED, DraftStore, DraftSync
from daily_agent.feed.resume_prep import (
    FINAL,
    FINALISING,
    READER,
    PrepStore,
    ResumePrep,
)
from daily_agent.feed.resume_tailoring import TailorSync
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
    # Naukri's own Apply (#240) has its own lane; a Naukri job with a company
    # link goes through the catalogue like any other.
    on_site = _scored(db, 4, 90, source="naukri", title="SDE Naukri")
    linked = _scored(
        db, 5, 90, source="naukri", title="SDE Linked", apply_url="https://x.io/a"
    )
    skipped_co = _scored(db, 6, 95, company="Globex", title="SRE")
    done = store.auto_approve(
        min_score=70, skips=lambda c: c == "Globex", now=NOW + timedelta(minutes=1)
    )
    assert [p.id for p in done] == [linked.id, good.id, edge.id]  # best first
    for p in (good, edge, linked):
        now = store.get(p.id)
        assert now.state == APPROVED and now.auto_approved is not None
    for p in (low, on_site, skipped_co):
        assert store.get(p.id).state == SCORED and store.get(p.id).auto_approved is None
    assert store.auto_approve(min_score=0) == []  # 0 is off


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
    assert on.postings.get(first.id).state == APPROVED  # the backlog too
    assert on.postings.get(weak.id).state == SKIPPED  # below the minimum
    # A company put on the skip list after scoring is never approved.
    late = on.postings.add(job(3, company="Initech", title="Y"), now=NOW)
    on.postings.score(late.id, 90, [], [], min_score=60, now=NOW)
    on.approve_matches()
    assert on.postings.get(late.id).state == SCORED


# --- 2. auto-finalise ------------------------------------------------------------------- #
def _approved(db):
    resumes = Resumes(db)
    swe = resumes.upload("swe.pdf", make_pdf("Asha Rao Backend Node"), name="SWE")
    resumes.save_bank(BANK)  # #268: what every tailored resume is built from
    JobProfile(db).save({"roles": "Backend", "full_name": "Asha Rao"})
    store = JobPostings(db)
    posting = store.add(job(1, company="Razorpay", title="SDE-2"), now=NOW)
    store.score(posting.id, 85, ["a"], [], min_score=60, resume_id=swe.id, now=NOW)
    store.approve(posting.id, now=NOW)
    return swe, posting


async def _readable(html: str) -> bytes:
    return make_pdf("Asha Rao Razorpay tailored")


async def _unreadable(html: str) -> bytes:  # no spaces: words run together
    return make_pdf(
        "Asha Rao Builtpaymentsreconciliationatscale Ledthemigrationtokafkastreams "
        "Cutp99latencyfromsecondstomillis"
    )


def _lane(db, swe, *, to_pdf=_readable, write=None, plan_fails=False, **over):
    prep = ResumePrep(
        db,
        clock=lambda: NOW,
        auto_finalise=over.pop("auto_finalise", True),
        to_pdf=to_pdf,
    )

    async def tailor(request):
        if plan_fails:
            raise RuntimeError("claude exited 1")
        return parse_plan(REPLY)

    loop = ResumeWork(
        resume_prep=prep,
        tailor=TailorSync(
            db, tailor, today=lambda: TODAY, clock=lambda: NOW, auto=False
        ),
        drafts=DraftSync(
            db, write or _writer([]), _printer, today=lambda: TODAY, clock=lambda: NOW
        ),
    )
    return prep, loop


def _passes(loop, n):
    for _ in range(n):
        asyncio.run(loop.run_once())


def test_the_tailored_resume_is_finalised_by_itself(db):
    swe, posting = _approved(db)
    prep, loop = _lane(db, swe)
    _passes(loop, 1)  # planned, built
    assert DraftStore(db).get(posting.id).state == "ready"
    _passes(loop, 1)  # reads correctly: finalised like the reader's Finalise
    draft = DraftStore(db).get(posting.id)
    assert draft.state == SAVED
    saved = Resumes(db).get(draft.saved_resume_id)
    assert saved.made_for == posting.id
    job_now = JobPostings(db).get(posting.id)
    assert (job_now.state, job_now.resume_id) == (READY, saved.id)
    assert job_now.resume_why == "Tailored to this job"
    _passes(loop, 1)
    found = PrepStore(db).get(posting.id)
    assert found.state == FINAL and found.finalised and found.error == ""

    page = TestClient(create_app(db)).get("/jobs?tab=ready").text
    assert "Tailored resume finalised automatically" in page
    assert "approved automatically" not in page  # approved by the reader here


def test_off_the_reader_still_picks(db):
    swe, posting = _approved(db)
    prep, loop = _lane(db, swe, auto_finalise=False)
    _passes(loop, 3)
    assert JobPostings(db).get(posting.id).state == APPROVED
    assert DraftStore(db).get(posting.id).state == "ready"


def test_a_draft_that_reads_wrong_sends_the_original(db):
    swe, posting = _approved(db)
    prep, loop = _lane(db, swe, to_pdf=_unreadable)
    _passes(loop, 2)
    job_now = JobPostings(db).get(posting.id)
    assert (job_now.state, job_now.resume_id) == (READY, swe.id)
    found = PrepStore(db).get(posting.id)
    assert found.state == FINAL and "read correctly in resume parsers" in found.error
    assert DraftStore(db).get(posting.id).state == "ready"  # still there to use
    page = TestClient(create_app(db)).get("/jobs?tab=ready").text
    assert "Original sent automatically" in page


def test_a_failed_build_sends_the_original(db):
    swe, posting = _approved(db)
    prep, loop = _lane(db, swe, write=_writer([], fail=True))
    _passes(loop, 4)  # the build is tried MAX_ATTEMPTS times
    job_now = JobPostings(db).get(posting.id)
    assert (job_now.state, job_now.resume_id) == (READY, swe.id)
    assert "couldn't be built" in PrepStore(db).get(posting.id).error


def test_a_failed_plan_sends_the_original(db):
    swe, posting = _approved(db)
    prep, loop = _lane(db, swe, plan_fails=True)
    _passes(loop, 5)
    assert JobPostings(db).get(posting.id).state == READY
    assert "couldn't tailor it" in PrepStore(db).get(posting.id).error


def test_the_original_sent_is_their_default_never_a_tailored_resume(db):
    # #268: the matcher may have picked a resume tailored to another job; the
    # one that goes as is when tailoring fails is the reader's default.
    swe, posting = _approved(db)
    other = Resumes(db).upload(
        "t.pdf", make_pdf("Asha Rao Go"), name="Acme Go", made_for="j9"
    )
    JobPostings(db).set_resume(posting.id, other.id, "Matcher's pick", now=NOW)
    prep, loop = _lane(db, swe, plan_fails=True)
    _passes(loop, 5)
    assert PrepStore(db).get(posting.id).state == FINAL
    job_now = JobPostings(db).get(posting.id)
    assert (job_now.state, job_now.resume_id) == (READY, swe.id)
    assert job_now.resume_why == "Your default resume, sent as is"


def test_the_reader_still_wins(db):
    swe, posting = _approved(db)
    prep, loop = _lane(db, swe)
    _passes(loop, 1)
    DraftStore(db).revise(posting.id, "Keep it to one page", now=NOW)
    _passes(loop, 2)
    assert PrepStore(db).get(posting.id).state == READER
    assert JobPostings(db).get(posting.id).state == APPROVED  # theirs to finalise


def test_a_failed_save_sends_the_original(db):
    swe, posting = _approved(db)
    prep, loop = _lane(db, swe)
    _passes(loop, 1)
    # The Mac can't print or save the PDF: tried, then back at ready.
    drafts = DraftStore(db)
    asyncio.run(prep.finalise())
    assert PrepStore(db).get(posting.id).state == FINALISING
    for _ in range(3):
        drafts.claim(now=NOW)
        drafts.fail(posting.id, "Chrome crashed", now=NOW)
    assert drafts.get(posting.id).state == "ready"
    asyncio.run(prep.finalise())
    job_now = JobPostings(db).get(posting.id)
    assert (job_now.state, job_now.resume_id) == (READY, swe.id)
    assert "Chrome crashed" in PrepStore(db).get(posting.id).error


def test_change_the_resume_after_auto_finalise_is_left_to_the_reader(db):
    swe, posting = _approved(db)
    prep, loop = _lane(db, swe)
    _passes(loop, 3)
    assert PrepStore(db).get(posting.id).state == FINAL
    JobPostings(db).reopen_resume(posting.id, now=NOW)
    _passes(loop, 2)
    assert PrepStore(db).get(posting.id).state == READER
    assert JobPostings(db).get(posting.id).state == APPROVED


def test_a_draft_from_an_older_bank_is_rebuilt_before_it_is_finalised(db):
    # #268: after a bank edit, a job built from the old text isn't finalised
    # as it is; it's planned and built again first.
    swe, posting = _approved(db)
    prep, loop = _lane(db, swe)
    _passes(loop, 1)
    assert DraftStore(db).get(posting.id).state == "ready"
    edited = BANK + "\nShipped the ledger service"
    Resumes(db).save_bank(edited)
    assert asyncio.run(prep.finalise(fingerprint=bank_fingerprint(edited))) == 0
    assert JobPostings(db).get(posting.id).state == APPROVED
    _passes(loop, 3)
    draft = DraftStore(db).get(posting.id)
    assert draft.state == SAVED and draft.version == 2  # rebuilt, then finalised
    assert PrepStore(db).get(posting.id).state == FINAL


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
    _ready(db, 3, 99, source="naukri")  # applied on Naukri: not here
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


# --- wiring ------------------------------------------------------------------------------- #
def test_settings_and_wiring(monkeypatch):
    from daily_agent import cli, config

    defaults = config.Settings(_env_file=None)
    assert defaults.job_auto_approve_score == 70 and defaults.auto_finalise
    assert defaults.chrome_apply_auto and defaults.chrome_apply_per_day == 30
    assert defaults.chrome_apply_submit == AUTO_IF_SURE

    settings = config.Settings(
        _env_file=None, job_auto_approve_score=75, auto_finalise=False
    )
    assert cli._job_sync(settings, "claude-code:x").auto_approve == 75
    assert cli._resume_prep(settings, "claude-code:x").auto_finalise is False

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
    assert chrome.skip is not None  # the ATS lane submits: its jobs aren't queued
    dry = cli._chrome_apply(config.Settings(_env_file=None), "claude-code:x")
    assert dry.skip is None and dry.submit == AUTO_IF_SURE
    assert ca.PER_DAY == 30
