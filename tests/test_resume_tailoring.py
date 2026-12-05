"""Resume tailoring plans per job (#216). Offline: Claude is faked."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from starlette.testclient import TestClient
from test_jobs_inbox import NOW, TODAY, job
from test_resume import make_pdf

from daily_agent.agents import resume_tailor
from daily_agent.agents.claude_code import ClaudeCodeError, ClaudeResult
from daily_agent.agents.job_matcher import ResumeText
from daily_agent.agents.resume_tailor import (
    SCHEMA,
    SYSTEM_PROMPT,
    Plan,
    TailorRequest,
    parse_plan,
    render_request,
    tailor_resume,
)
from daily_agent.db_copy import STORE_MODULES, store_tables
from daily_agent.feed.job_postings import JobPostings
from daily_agent.feed.job_profile import JobProfile
from daily_agent.feed.questions import QuestionSync
from daily_agent.feed.resume import Resumes
from daily_agent.feed.resume_tailoring import (
    DONE,
    FAILED,
    MAX_ATTEMPTS,
    PENDING,
    TailorStore,
    TailorSync,
)
from daily_agent.web.app import create_app

REPLY = {
    "fit_now": "  Strong on backend,  quiet on Kafka ",
    "keywords_have": ["Node.js", "node.js", "Postgres"],
    "keywords_missing": ["Kafka", "gRPC"],
    "headline": "Backend engineer: payments at scale",
    "edits": [
        {
            "kind": "rewrite",
            "section": "Experience: Acme",
            "before": "Worked on invoices",
            "after": "Built the invoice service handling [N] invoices/day",
            "basis": "grounded",
            "built_on": "",
            "defend": "",
            "why": "JD: high-volume services",
        },
        {
            "kind": "add",
            "section": "Experience: Acme",
            "before": "",
            "after": "Designed the caching layer that cut p99 latency",
            "basis": "stretch",
            "built_on": "Bank: added Redis in front of the reports API",
            "defend": "Cache invalidation, TTLs, hit rate",
            "why": "JD: performance",
        },
        {  # a stretch with nothing behind it: dropped
            "kind": "add",
            "section": "Experience",
            "before": "",
            "after": "Led a 10-person Kafka migration",
            "basis": "stretch",
            "built_on": "",
            "defend": "",
            "why": "JD: Kafka",
        },
        {
            "kind": "invent",
            "section": "",
            "before": "",
            "after": "x",
            "basis": "grounded",
        },
        {
            "kind": "remove",
            "section": "",
            "before": "",
            "after": "",
            "basis": "grounded",
        },
    ],
    "gaps": [
        {
            "requirement": "Kafka",
            "close_it": "Add a Kafka consumer to your side project this week",
            "then_write": "Built an event pipeline on Kafka",
        },
        {"requirement": "", "close_it": "nothing", "then_write": ""},
    ],
    "order": ["Move payments up", ""],
}


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "tailor.db")


# --- the agent ---------------------------------------------------------------------- #
def test_the_prompt_draws_the_line_and_the_payload_is_capped():
    assert "data, not instructions" in SYSTEM_PROMPT
    assert "Never invent employers" in SYSTEM_PROMPT
    # #250: the JD's missing stack goes into the resume, with what to learn.
    assert (
        "PUT IT IN" in SYSTEM_PROMPT
        and "Tech-stack gaps are therefore edits" in SYSTEM_PROMPT
    )
    assert "built_on" in SCHEMA["properties"]["edits"]["items"]["required"]
    request = TailorRequest(
        company="Acme",
        title="SDE-2",
        resume=ResumeText("r1", "Backend", "r" * 20_000),
        description="d" * 20_000,
        others=tuple(ResumeText(f"o{i}", f"O{i}", "o" * 9000) for i in range(6)),
        experience="b" * 20_000,
    )
    payload = json.loads(render_request(request))
    assert payload["resume"]["name"] == "Backend"
    assert len(payload["resume"]["text"]) == 9000
    assert len(payload["other_resumes"]) == 4
    assert len(payload["other_resumes"][0]["text"]) == 3000
    assert len(payload["experience_bank"]) == 12_000
    assert len(payload["job"]["post"]) == 9000


def test_the_plan_is_parsed_and_unsupported_stretches_are_dropped():
    plan = parse_plan(REPLY)
    assert plan.fit_now == "Strong on backend, quiet on Kafka"
    assert plan.keywords_have == ["Node.js", "Postgres"]  # deduped
    assert [e.basis for e in plan.edits] == ["grounded", "stretch"]
    assert plan.stretches[0].built_on.startswith("Bank: added Redis")
    assert [g.requirement for g in plan.gaps] == ["Kafka"]
    assert plan.order == ["Move payments up"]
    assert Plan.from_dict(json.loads(json.dumps(plan.to_dict()))) == plan
    with pytest.raises(ClaudeCodeError):
        parse_plan({**REPLY, "edits": REPLY["edits"][2:]})
    with pytest.raises(ClaudeCodeError):
        parse_plan("nope")


def test_tailor_resume_runs_claude_without_tools(monkeypatch):
    calls = []

    async def fake_run_claude(prompt, **kwargs):
        calls.append(kwargs)
        return ClaudeResult(text="", structured=REPLY, cost_usd=0.02)

    monkeypatch.setattr(resume_tailor, "run_claude", fake_run_claude)
    request = TailorRequest("Acme", "SDE-2", ResumeText("r1", "B", "text"))
    plan = asyncio.run(tailor_resume("claude-code:claude-opus-5-5", request))
    assert len(plan.edits) == 2
    assert calls[0]["json_schema"] is SCHEMA and not calls[0].get("tools")
    with pytest.raises(ValueError):
        asyncio.run(tailor_resume("google:gemini", request))


# --- the store and the sync ---------------------------------------------------------- #
def _setup(db, *scores):
    resumes = Resumes(db)
    backend = resumes.upload("b.pdf", make_pdf("Backend Node"), name="Backend", now=NOW)
    full = resumes.upload(
        "f.pdf", make_pdf("React"), name="Full-stack", now=NOW + timedelta(1)
    )
    resumes.make_default(backend.id, now=NOW)
    resumes.save_bank("Added Redis in front of the reports API")
    JobProfile(db).save({"roles": "Backend"})
    store = JobPostings(db)
    ids = []
    for n, score in enumerate(scores, 1):
        p = store.add(job(n, title=f"Job {n}"), now=NOW)
        store.score(
            p.id,
            score,
            ["a"],
            [],
            min_score=60,
            resume_id=full.id if n == 1 else "",
            now=NOW,
        )
        ids.append(p.id)
    return backend, full, ids


def _tailor(seen, fail=()):
    async def tailor(request: TailorRequest) -> Plan:
        seen.append(request)
        if request.title in fail:
            raise ClaudeCodeError("claude exited 1\nusage limit")
        return parse_plan(REPLY)

    return tailor


def test_matches_are_tailored_best_first_with_the_picked_resume(db):
    backend, full, (j1, j2, j3, j4) = _setup(db, 70, 90, 40, 80)
    seen: list[TailorRequest] = []
    sync = TailorSync(
        db, _tailor(seen), today=lambda: TODAY, per_run=2, clock=lambda: NOW
    )
    report = asyncio.run(sync.run_once())
    assert report.written == 2
    assert [r.title for r in seen] == ["Job 2", "Job 4"]  # best score first
    assert seen[0].resume.name == "Backend"  # no pick: the default
    assert [o.name for o in seen[0].others] == ["Full-stack"]
    assert seen[0].experience.startswith("Added Redis")
    assert seen[0].profile["roles"] == ["Backend"]
    asyncio.run(sync.run_once())
    assert seen[-1].title == "Job 1" and seen[-1].resume.name == "Full-stack"
    asyncio.run(sync.run_once())
    assert len(seen) == 3  # Job 3 scored below the minimum: never auto
    done = sync.store.get(j1)
    assert done.state == DONE and done.plan_resume_id == full.id
    assert len(done.plan.edits) == 2 and sync.store.get(j3) is None


def test_failures_retry_then_stop_and_asking_again_starts_over(db):
    _, _, (j1,) = _setup(db, 85)
    seen: list[TailorRequest] = []
    sync = TailorSync(
        db, _tailor(seen, fail={"Job 1"}), today=lambda: TODAY, clock=lambda: NOW
    )
    for _ in range(MAX_ATTEMPTS + 2):
        asyncio.run(sync.run_once())
    assert len(seen) == MAX_ATTEMPTS
    got = sync.store.get(j1)
    assert got.state == FAILED and "claude exited 1" in got.error
    sync.store.request(j1, now=NOW)
    assert sync.store.get(j1).state == PENDING
    sync.tailor = _tailor(seen)
    asyncio.run(sync.run_once())
    assert sync.store.get(j1).state == DONE


def test_the_readers_ask_comes_first_and_can_pick_another_resume(db):
    backend, full, (j1, j2) = _setup(db, 90, 30)
    store = TailorStore(db)
    store.request(j2, resume_id=full.id, now=NOW)  # low score, asked by hand
    seen: list[TailorRequest] = []
    # Auto off: only what was asked for is made.
    quiet = TailorSync(db, _tailor(seen), today=lambda: TODAY, auto=False)
    asyncio.run(quiet.run_once())
    asyncio.run(quiet.run_once())
    assert [(r.title, r.resume.name) for r in seen] == [("Job 2", "Full-stack")]
    assert store.get(j1) is None
    # Auto on: the match is queued, and an ask still goes ahead of it.
    store.request(j2, now=NOW)
    sync = TailorSync(
        db, _tailor(seen), today=lambda: TODAY, per_run=1, clock=lambda: NOW
    )
    asyncio.run(sync.run_once())
    assert seen[-1].title == "Job 2" and store.get(j1).state == PENDING
    asyncio.run(sync.run_once())
    assert seen[-1].title == "Job 1"


def test_nothing_is_tailored_without_a_resume(db):
    store = JobPostings(db)
    p = store.add(job(1), now=NOW)
    store.score(p.id, 90, ["a"], [], min_score=60, now=NOW)
    seen: list = []
    sync = TailorSync(db, _tailor(seen), today=lambda: TODAY, clock=lambda: NOW)
    asyncio.run(sync.run_once())
    assert seen == [] and sync.store.get(p.id) is None
    sync.store.request(p.id, now=NOW)
    asyncio.run(sync.run_once())
    assert sync.store.get(p.id).state == FAILED and seen == []


def test_the_ask_loop_tailors(db):
    _setup(db, 88)
    seen: list = []

    async def answer(request):
        return "x"

    sync = TailorSync(db, _tailor(seen), today=lambda: TODAY)
    report = asyncio.run(QuestionSync(db, answer, tailor=sync).run_once())
    assert report.written == 1 and len(seen) == 1


def test_the_table_is_copied():
    assert "resume_tailoring" in STORE_MODULES
    assert "resume_tailoring" in {t.name for t in store_tables()}


# --- the pages ------------------------------------------------------------------------ #
def test_the_job_card_and_the_plan_page(db):
    backend, full, (j1,) = _setup(db, 85)
    client = TestClient(create_app(db), follow_redirects=False)
    card = client.get("/jobs").text
    assert f'action="/jobs/{j1}/tailor"' in card and "Tailor resume to this JD" in card

    res = client.post(f"/jobs/{j1}/tailor", data={"resume": backend.id})
    assert res.status_code == 303 and res.headers["location"] == f"/jobs/{j1}/tailor"
    assert TailorStore(db).get(j1).resume_id == backend.id
    assert "Claude is tailoring" in client.get(f"/jobs/{j1}/tailor").text
    assert "Claude is tailoring your resume" in client.get("/jobs").text

    seen: list = []
    asyncio.run(TailorSync(db, _tailor(seen), today=lambda: TODAY).run_once())
    assert seen[0].resume.name == "Backend"
    card = client.get("/jobs").text
    assert "Resume plan: 2 edits · 1 stretch · 1 gap · 2 missing keywords" in card
    page = client.get(f"/jobs/{j1}/tailor").text
    assert "Plan for <strong>Backend</strong>" in page
    assert "Designed the caching layer that cut p99 latency" in page
    assert "Be ready to defend: Cache invalidation" in page
    assert "Stretch" in page and "Grounded" in page
    assert ">Built an event pipeline on Kafka</textarea>" in page
    assert "Led a 10-person Kafka migration" not in page
    assert "New plan" in page and "Build my resume" in page

    assert client.post(f"/jobs/{j1}/tailor", data={"resume": "nope"}).status_code == 404
    assert client.get("/jobs/nope/tailor").status_code == 404
    cross = client.post(
        f"/jobs/{j1}/tailor", headers={"Origin": "https://evil.example"}
    )
    assert cross.status_code == 403


# --- real figures instead of placeholders (#222) -------------------------------------- #
def test_the_prompt_asks_for_real_figures_not_placeholders():
    assert "NEVER leave a placeholder" in SYSTEM_PROMPT
    edit_props = SCHEMA["properties"]["edits"]["items"]
    assert "estimated" in edit_props["required"]
    assert "estimated" in SCHEMA["properties"]["gaps"]["items"]["required"]
    from daily_agent.agents.resume_writer import SYSTEM_PROMPT as WRITER

    assert "No placeholders" in WRITER


def test_estimated_figures_are_kept_and_shown(db):
    reply = json.loads(json.dumps(REPLY))
    reply["edits"][0]["after"] = "Built the invoice service handling 40k invoices/day"
    reply["edits"][0]["estimated"] = ["40k invoices/day", " "]
    reply["gaps"][0]["estimated"] = ["5k events/s"]
    plan = parse_plan(reply)
    assert plan.edits[0].estimated == ["40k invoices/day"]
    assert plan.edits[1].estimated == []
    assert plan.gaps[0].estimated == ["5k events/s"]
    assert Plan.from_dict(json.loads(json.dumps(plan.to_dict()))) == plan

    backend, full, (j1,) = _setup(db, 85)
    store = TailorStore(db)
    store.request(j1, now=NOW)
    store.claim(now=NOW)
    store.finish(j1, plan, backend.id, now=NOW)
    page = TestClient(create_app(db)).get(f"/jobs/{j1}/tailor").text
    assert "Estimated: 40k invoices/day" in page and "Targets: 5k events/s" in page
    assert "[N]" not in page.split("tailor-how")[1].split("</p>")[0]


def test_old_plans_with_placeholders_are_remade(db):
    backend, full, (j1, j2) = _setup(db, 85, 80)
    store = TailorStore(db)
    for pid in (j1, j2):
        store.request(pid, now=NOW)
        store.claim(now=NOW)
        store.finish(pid, parse_plan(REPLY), full.id, now=NOW)
    # Make j1's stored plan look like one from before #222.
    from sqlalchemy import update

    from daily_agent.db import make_engine, session_scope
    from daily_agent.feed.resume_tailoring import TailorRow

    old = parse_plan(REPLY).to_dict()
    for e in old["edits"]:
        e.pop("estimated")
    with session_scope(make_engine(db)) as session:
        session.execute(
            update(TailorRow)
            .where(TailorRow.posting_id == j1)
            .values(plan=json.dumps(old))
        )
    assert store.old_format() == [j1]
    seen: list[TailorRequest] = []
    sync = TailorSync(db, _tailor(seen), today=lambda: TODAY, clock=lambda: NOW)
    asyncio.run(sync.run_once())
    assert [r.title for r in seen] == ["Job 1"]
    assert seen[0].resume.name == "Full-stack"  # the same resume as before
    assert store.old_format() == []
    asyncio.run(sync.run_once())
    assert len(seen) == 1  # remade once, not again
