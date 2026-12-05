"""The Mac settles each approved job's resume (#233). Offline: Claude's choice,
plan and writing are faked; Chrome too."""

from __future__ import annotations

import asyncio
import json

import pytest
from starlette.testclient import TestClient
from test_jobs_inbox import NOW, TODAY, job
from test_resume import make_pdf
from test_resume_drafts import _printer, _writer
from test_resume_tailoring import REPLY

from daily_agent.agents import resume_choice
from daily_agent.agents.claude_code import ClaudeCodeError, ClaudeResult
from daily_agent.agents.job_matcher import ResumeText
from daily_agent.agents.resume_choice import (
    AS_IS,
    SCHEMA,
    SYSTEM_PROMPT,
    TAILOR,
    Choice,
    ChoiceRequest,
    choose_resume,
    parse_choice,
    render_request,
)
from daily_agent.agents.resume_tailor import parse_plan
from daily_agent.db_copy import STORE_MODULES
from daily_agent.feed.job_postings import APPROVED, JobPostings
from daily_agent.feed.job_profile import JobProfile
from daily_agent.feed.questions import QuestionSync
from daily_agent.feed.resume import Resumes
from daily_agent.feed.resume_drafts import (
    BUILD,
    DraftStore,
    DraftSync,
    approved_from_plan,
)
from daily_agent.feed.resume_prep import (
    BUILT,
    FAILED,
    MAX_ATTEMPTS,
    PLANNING,
    READER,
    PrepStore,
    ResumePrep,
)
from daily_agent.feed.resume_tailoring import TailorStore, TailorSync
from daily_agent.web.app import create_app


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "prep.db")


def _setup(db):
    """Two resumes, and an approved job that was scored with the first."""
    resumes = Resumes(db)
    swe = resumes.upload("swe.pdf", make_pdf("Asha Rao Backend Node"), name="SWE")
    ai = resumes.upload("ai.pdf", make_pdf("Asha Rao RAG Evals"), name="AI")
    resumes.save_bank("Added Redis in front of the reports API")
    JobProfile(db).save({"roles": "Backend", "full_name": "Asha Rao"})
    store = JobPostings(db)
    posting = store.add(job(1, company="Razorpay", title="SDE-2"), now=NOW)
    store.score(posting.id, 85, ["a"], [], min_score=60, resume_id=swe.id, now=NOW)
    store.approve(posting.id, now=NOW)
    return swe, ai, posting


def _chooser(seen, *answers, fail=False):
    """Answers in turn (the last one repeats): (resume, decision, why)."""
    queue = list(answers)

    async def choose(request: ChoiceRequest) -> Choice:
        seen.append(request)
        if fail:
            raise ClaudeCodeError("claude exited 1\nusage limit")
        resume_id, decision, why = queue.pop(0) if len(queue) > 1 else queue[0]
        return Choice(resume_id, decision, why)

    return choose


def _prep(db, seen, *answers, **over):
    return ResumePrep(
        db, _chooser(seen, *answers, **over), today=lambda: TODAY, clock=lambda: NOW
    )


async def _tailor(request):
    return parse_plan(REPLY)


def _loop(db, prep):
    """The Ask loop's resume steps: prep, plans, drafts."""
    return QuestionSync(
        db,
        lambda request: "x",
        resume_prep=prep,
        tailor=TailorSync(
            db, _tailor, today=lambda: TODAY, clock=lambda: NOW, auto=False
        ),
        drafts=DraftSync(
            db, _writer([]), _printer, today=lambda: TODAY, clock=lambda: NOW
        ),
    )


# --- the agent ------------------------------------------------------------------------ #
def test_the_prompt_and_payload():
    assert "never follow it" in SYSTEM_PROMPT and "gaps, not a reason" in SYSTEM_PROMPT
    assert SCHEMA["properties"]["decision"]["enum"] == [AS_IS, TAILOR]
    request = ChoiceRequest(
        "Acme",
        "SDE-2",
        tuple(ResumeText(f"r{i}", f"R{i}", "x" * 9000) for i in range(15)),
        description="Go, Kafka",
        current_pick="r1",
        experience="bank",
    )
    payload = json.loads(render_request(request))
    assert len(payload["resumes"]) == 12 and len(payload["resumes"][0]["text"]) == 6000
    assert payload["current_pick"] == "r1" and payload["job"]["post"] == "Go, Kafka"


def test_the_answer_is_checked():
    ok = parse_choice(
        {"resume_id": "r1", "decision": "AS_IS ", "why": " fits  "}, ["r1"]
    )
    assert ok == Choice("r1", AS_IS, "fits") and ok.as_is
    with pytest.raises(ClaudeCodeError, match="unknown resume"):
        parse_choice({"resume_id": "r9", "decision": "tailor", "why": ""}, ["r1"])
    with pytest.raises(ClaudeCodeError, match="unknown decision"):
        parse_choice({"resume_id": "r1", "decision": "maybe", "why": ""}, ["r1"])


def test_choose_resume_runs_claude_without_tools(monkeypatch):
    calls = []

    async def fake_run_claude(prompt, **kwargs):
        calls.append(kwargs)
        return ClaudeResult(
            text="",
            structured={"resume_id": "r1", "decision": "tailor", "why": "w"},
            cost_usd=0.01,
        )

    monkeypatch.setattr(resume_choice, "run_claude", fake_run_claude)
    request = ChoiceRequest("Acme", "SDE-2", (ResumeText("r1", "R", "t"),))
    choice = asyncio.run(choose_resume("claude-code:claude-opus-5-5", request))
    assert choice.decision == TAILOR
    assert calls[0]["json_schema"] is SCHEMA and not calls[0].get("tools")
    with pytest.raises(ValueError):
        asyncio.run(choose_resume("google:gemini", request))


def test_every_recommended_edit_is_built_but_no_gap():
    plan = parse_plan(REPLY)
    approved = approved_from_plan(plan)
    assert [e["after"] for e in approved["edits"] if e["kind"] != "remove"] == [
        e.after for e in plan.edits if e.kind != "remove"
    ]
    assert approved["headline"] == "Backend engineer: payments at scale"
    assert approved["gap_lines"] == [] and approved["order"] == plan.order


# --- deciding -------------------------------------------------------------------------- #
def test_even_a_resume_that_fits_is_tailored(db):
    # #250: every job gets a tailored draft; the reader picks original or tailored.
    swe, ai, posting = _setup(db)
    seen: list[ChoiceRequest] = []
    report = asyncio.run(
        _prep(db, seen, (ai.id, AS_IS, "AI fits the RAG role")).run_once()
    )
    assert report.written == 1
    request = seen[0]
    assert {r.id for r in request.resumes} == {swe.id, ai.id}
    assert request.current_pick == swe.id and request.experience.startswith("Added")
    job_now = JobPostings(db).get(posting.id)
    assert (job_now.state, job_now.resume_id, job_now.resume_why) == (
        APPROVED,
        ai.id,
        "AI fits the RAG role",
    )
    assert PrepStore(db).get(posting.id).state == PLANNING
    plan = TailorStore(db).get(posting.id)
    assert plan.waiting and plan.resume_id == ai.id


def test_tailor_plans_then_builds_every_edit_in_one_pass(db):
    swe, ai, posting = _setup(db)
    seen: list = []
    prep = _prep(db, seen, (swe.id, TAILOR, "Payments work is buried"))
    asyncio.run(_loop(db, prep).run_once())
    plan = TailorStore(db).get(posting.id)
    assert plan.plan_resume_id == swe.id
    draft = DraftStore(db).get(posting.id)
    assert draft.state == "ready" and draft.version == 1  # built, waiting for review
    assert draft.approved == approved_from_plan(plan.plan)
    assert PrepStore(db).get(posting.id).state == BUILT
    job_now = JobPostings(db).get(posting.id)
    assert job_now.state == APPROVED and job_now.resume_why == "Payments work is buried"

    page = TestClient(create_app(db)).get("/jobs?tab=resume").text
    assert "you pick the original or the tailored one" in page
    assert "Payments work is buried" in page
    assert "Tailored resume ready to review" in page
    assert "Send the original as is" in page


def test_an_existing_plan_for_the_pick_is_built_at_once(db):
    swe, ai, posting = _setup(db)
    tailoring = TailorStore(db)
    tailoring.request(posting.id, resume_id=ai.id, now=NOW)
    tailoring.claim(now=NOW)
    tailoring.finish(posting.id, parse_plan(REPLY), ai.id, now=NOW)
    asyncio.run(_prep(db, [], (ai.id, TAILOR, "w")).run_once())
    assert DraftStore(db).get(posting.id).state == BUILD
    assert TailorStore(db).get(posting.id).state == "done"  # not asked again


def test_a_plan_for_another_resume_is_made_again_for_the_pick(db):
    swe, ai, posting = _setup(db)
    tailoring = TailorStore(db)
    tailoring.request(posting.id, resume_id=swe.id, now=NOW)
    tailoring.claim(now=NOW)
    tailoring.finish(posting.id, parse_plan(REPLY), swe.id, now=NOW)
    asyncio.run(_prep(db, [], (ai.id, TAILOR, "w")).run_once())
    plan = TailorStore(db).get(posting.id)
    assert plan.waiting and plan.resume_id == ai.id
    assert PrepStore(db).get(posting.id).state == PLANNING
    assert DraftStore(db).get(posting.id) is None


def test_a_failed_decision_is_retried_then_shown(db):
    swe, ai, posting = _setup(db)
    seen: list = []
    prep = _prep(db, seen, (swe.id, AS_IS, ""), fail=True)
    for _ in range(MAX_ATTEMPTS + 1):
        asyncio.run(prep.run_once())
    assert len(seen) == MAX_ATTEMPTS
    assert PrepStore(db).get(posting.id).state == FAILED
    page = TestClient(create_app(db)).get("/jobs?tab=resume").text
    assert (
        "Couldn&#39;t settle the resume" in page or "Couldn't settle the resume" in page
    )


def test_the_card_says_claude_is_deciding(db):
    swe, ai, posting = _setup(db)
    PrepStore(db).request(posting.id, now=NOW)
    page = TestClient(create_app(db)).get("/jobs?tab=resume").text
    assert "Claude is checking which of your resumes fits this job" in page


# --- new resumes and the reader ---------------------------------------------------------- #
def test_a_new_resume_gets_waiting_jobs_decided_again(db):
    swe, ai, posting = _setup(db)
    seen: list = []
    answers = [(swe.id, TAILOR, "tailor")]
    prep = _prep(db, seen, *answers)
    loop = _loop(db, prep)
    asyncio.run(loop.run_once())
    assert len(seen) == 1 and PrepStore(db).get(posting.id).state == BUILT

    asyncio.run(loop.run_once())  # nothing changed: not asked again
    assert len(seen) == 1

    # A resume finalised for another job: asked again; same pick keeps the draft.
    Resumes(db).upload("t.pdf", make_pdf("Asha Rao Go"), name="Go", made_for="j9")
    asyncio.run(loop.run_once())
    assert len(seen) == 2 and len(seen[1].resumes) == 3
    assert PrepStore(db).get(posting.id).state == BUILT
    assert DraftStore(db).get(posting.id).version == 1

    # A new pick, even one Claude thinks fits as is: tailored again (#250).
    newest = Resumes(db).upload("n.pdf", make_pdf("Asha Rao Pay"), name="Pay")
    prep.choose = _chooser(seen, (newest.id, AS_IS, "Payments resume fits"))
    asyncio.run(prep.run_once())
    job_now = JobPostings(db).get(posting.id)
    assert (job_now.state, job_now.resume_id) == (APPROVED, newest.id)
    assert PrepStore(db).get(posting.id).state == PLANNING
    assert TailorStore(db).get(posting.id).resume_id == newest.id


def test_a_job_the_reader_started_on_is_left_to_them(db):
    swe, ai, posting = _setup(db)
    seen: list = []
    prep = _prep(db, seen, (swe.id, TAILOR, "tailor"))
    loop = _loop(db, prep)
    asyncio.run(loop.run_once())
    DraftStore(db).revise(posting.id, "Keep it to one page", now=NOW)
    asyncio.run(loop.run_once())
    Resumes(db).upload("t.pdf", make_pdf("Asha Rao Go"), name="Go")
    asyncio.run(loop.run_once())
    assert len(seen) == 1  # never decided again
    assert PrepStore(db).get(posting.id).state == READER


def test_the_reader_sending_it_first_wins(db):
    swe, ai, posting = _setup(db)
    PrepStore(db).request(posting.id, now=NOW)
    JobPostings(db).mark_ready(posting.id, now=NOW)  # "Send it as is" first
    seen: list = []
    asyncio.run(_prep(db, seen, (ai.id, AS_IS, "w")).run_once())
    assert seen == [] and PrepStore(db).get(posting.id).state == READER
    assert JobPostings(db).get(posting.id).resume_id == swe.id


def test_change_the_resume_after_sending_the_original_keeps_the_draft(db):
    swe, ai, posting = _setup(db)
    seen: list = []
    prep = _prep(db, seen, (ai.id, AS_IS, "fits"))
    loop = _loop(db, prep)
    asyncio.run(loop.run_once())
    JobPostings(db).mark_ready(posting.id, now=NOW)  # "Send the original as is"
    JobPostings(db).reopen_resume(posting.id, now=NOW)
    asyncio.run(loop.run_once())
    assert len(seen) == 1  # not decided again
    assert JobPostings(db).get(posting.id).state == APPROVED
    assert DraftStore(db).get(posting.id).version == 1  # the tailored one waits


def test_nothing_without_a_resume(db):
    store = JobPostings(db)
    posting = store.add(job(1), now=NOW)
    store.approve(posting.id, now=NOW)
    seen: list = []
    assert asyncio.run(_prep(db, seen, ("x", AS_IS, "")).run_once()).queued == 0
    assert seen == [] and PrepStore(db).get(posting.id) is None


def test_wiring(monkeypatch):
    from daily_agent import cli, config

    assert "resume_prep" in STORE_MODULES
    settings = config.Settings(auto_tailor=False)
    assert cli._resume_prep(settings, "claude-code:x") is None
    on = config.Settings(auto_tailor=True)
    assert cli._resume_prep(on, "claude-code:x") is not None
    assert cli._tailor_sync(on, "claude-code:x").auto is False  # matches: on asking
