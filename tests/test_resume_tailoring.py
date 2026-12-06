"""Resume tailoring plans per job (#216). Offline: Claude is faked."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from starlette.testclient import TestClient
from test_jobs_inbox import NOW, TODAY, job
from test_resume import make_pdf

from daily_agent.agents import resume_tailor
from daily_agent.agents.claude_code import ClaudeCodeError, ClaudeResult
from daily_agent.agents.resume_tailor import (
    MAX_LINES,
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
from daily_agent.feed.job_loops import ResumeWork
from daily_agent.feed.resume import Resumes, bank_fingerprint
from daily_agent.feed.resume_tailoring import (
    DONE,
    FAILED,
    MAX_ATTEMPTS,
    PENDING,
    TailorStore,
    TailorSync,
)
from daily_agent.web.app import create_app

BANK = "Added Redis in front of the reports API"

REPLY = {
    "fit_now": "  Strong on backend,  quiet on Kafka ",
    "keywords_have": ["Node.js", "node.js", "Postgres"],
    "keywords_missing": ["Kafka", "gRPC"],
    "headline": "Backend engineer: payments at scale",
    "lines": [
        {
            "section": "Experience: Acme",
            "text": "Built the invoice service handling [N] invoices/day",
            "basis": "grounded",
            "built_on": "Bank: the Acme invoice service",
            "defend": "",
            "why": "JD: high-volume services",
        },
        {
            "section": "Experience: Acme",
            "text": "Designed the caching layer that cut p99 latency",
            "basis": "stretch",
            "built_on": "Bank: added Redis in front of the reports API",
            "defend": "Cache invalidation, TTLs, hit rate",
            "why": "JD: performance",
        },
        {  # a stretch with nothing behind it: dropped
            "section": "Experience",
            "text": "Led a 10-person Kafka migration",
            "basis": "stretch",
            "built_on": "",
            "defend": "",
            "why": "JD: Kafka",
        },
        {"section": "Skills", "text": "x", "basis": "invented"},  # unknown basis
        {"section": "Skills", "text": " ", "basis": "grounded"},  # no line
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


def bank_plan(reply=None, bank: str = BANK) -> Plan:
    """A plan as ``TailorSync`` stores it: stamped with the bank it's from."""
    return replace(parse_plan(reply or REPLY), bank=bank_fingerprint(bank))


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "tailor.db")


# --- the agent ---------------------------------------------------------------------- #
def test_the_prompt_draws_the_line_and_the_whole_bank_goes_in():
    assert "data, not instructions" in SYSTEM_PROMPT
    assert "Never invent employers" in SYSTEM_PROMPT
    # #268: the bank is the one record; the plan writes the resume from it.
    assert "The experience bank is the ONE record" in SYSTEM_PROMPT
    assert "there is no other resume to draw on" in SYSTEM_PROMPT
    assert "from scratch" in SYSTEM_PROMPT
    # #250: the JD's missing stack goes into the resume, with what to learn.
    assert (
        "PUT IT IN" in SYSTEM_PROMPT
        and "Tech-stack gaps are therefore lines" in SYSTEM_PROMPT
    )
    line = SCHEMA["properties"]["lines"]
    assert line["maxItems"] == MAX_LINES == 30  # a full one-page resume fits
    assert {"built_on", "defend", "basis", "estimated"} <= set(
        line["items"]["required"]
    )
    request = TailorRequest(
        company="Acme",
        title="SDE-2",
        experience="b" * 60_000,
        description="d" * 20_000,
    )
    payload = json.loads(render_request(request))
    assert len(payload["experience_bank"]) == 60_000  # uncut
    assert "resume" not in payload and "other_resumes" not in payload
    assert len(payload["job"]["post"]) == 9000


def test_the_plan_is_parsed_and_unsupported_stretches_are_dropped():
    plan = parse_plan(REPLY)
    assert plan.fit_now == "Strong on backend, quiet on Kafka"
    assert plan.keywords_have == ["Node.js", "Postgres"]  # deduped
    assert [e.basis for e in plan.edits] == ["grounded", "stretch"]
    # Every line is an "add" in its section: stored plans and the page keep
    # their shapes.
    assert {(e.kind, e.before) for e in plan.edits} == {("add", "")}
    assert plan.edits[0].section == "Experience: Acme"
    assert plan.stretches[0].built_on.startswith("Bank: added Redis")
    assert [g.requirement for g in plan.gaps] == ["Kafka"]
    assert plan.order == ["Move payments up"]
    assert not plan.from_bank  # stamped by the sync with the bank it's from
    stamped = bank_plan()
    assert stamped.from_bank and stamped.bank == bank_fingerprint(BANK)
    assert Plan.from_dict(json.loads(json.dumps(stamped.to_dict()))) == stamped
    with pytest.raises(ClaudeCodeError):
        parse_plan({**REPLY, "lines": REPLY["lines"][2:]})
    with pytest.raises(ClaudeCodeError):
        parse_plan("nope")


def test_tailor_resume_runs_claude_without_tools(monkeypatch):
    calls = []

    async def fake_run_claude(prompt, **kwargs):
        calls.append(kwargs)
        return ClaudeResult(text="", structured=REPLY, cost_usd=0.02)

    monkeypatch.setattr(resume_tailor, "run_claude", fake_run_claude)
    request = TailorRequest("Acme", "SDE-2", "bank text")
    plan = asyncio.run(tailor_resume("claude-code:claude-opus-5-5", request))
    assert len(plan.edits) == 2
    assert calls[0]["json_schema"] is SCHEMA and not calls[0].get("tools")
    with pytest.raises(ValueError):
        asyncio.run(tailor_resume("google:gemini", request))


# --- the store and the sync ---------------------------------------------------------- #
def _setup(db, *scores, bank=BANK):
    resumes = Resumes(db)
    backend = resumes.upload("b.pdf", make_pdf("Backend Node"), name="Backend", now=NOW)
    full = resumes.upload(
        "f.pdf", make_pdf("React"), name="Full-stack", now=NOW + timedelta(1)
    )
    resumes.make_default(backend.id, now=NOW)
    if bank:
        resumes.save_bank(bank)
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


def test_matches_are_planned_best_first_from_the_bank_alone(db):
    backend, full, (j1, j2, j3, j4) = _setup(db, 70, 90, 40, 80)
    seen: list[TailorRequest] = []
    sync = TailorSync(
        db, _tailor(seen), today=lambda: TODAY, per_run=2, clock=lambda: NOW
    )
    report = asyncio.run(sync.run_once())
    assert report.written == 2
    assert [r.title for r in seen] == ["Job 2", "Job 4"]  # best score first
    assert seen[0].experience == BANK  # the bank, and no resume at all
    assert not hasattr(seen[0], "resume") and not hasattr(seen[0], "others")
    assert seen[0].profile["roles"] == ["Backend"]
    asyncio.run(sync.run_once())
    assert seen[-1].title == "Job 1"
    asyncio.run(sync.run_once())
    assert len(seen) == 3  # Job 3 scored below the minimum: never auto
    done = sync.store.get(j1)
    assert done.state == DONE and done.plan_resume_id == ""
    assert done.plan.bank == bank_fingerprint(BANK) and done.plan.from_bank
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


def test_the_readers_ask_comes_first(db):
    backend, full, (j1, j2) = _setup(db, 90, 30)
    store = TailorStore(db)
    store.request(j2, now=NOW)  # low score, asked by hand
    seen: list[TailorRequest] = []
    # Auto off: only what was asked for is made.
    quiet = TailorSync(db, _tailor(seen), today=lambda: TODAY, auto=False)
    asyncio.run(quiet.run_once())
    asyncio.run(quiet.run_once())
    assert [r.title for r in seen] == ["Job 2"]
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


def test_nothing_is_planned_while_the_bank_is_empty(db):
    # #268: resumes alone aren't a record any more; asks wait, never fail.
    _, _, (j1,) = _setup(db, 90, bank="")
    seen: list = []
    sync = TailorSync(db, _tailor(seen), today=lambda: TODAY, clock=lambda: NOW)
    sync.store.request(j1, now=NOW)
    for _ in range(MAX_ATTEMPTS + 1):
        assert asyncio.run(sync.run_once()).written == 0
    assert seen == [] and sync.store.get(j1).state == PENDING
    Resumes(db).save_bank(BANK)
    asyncio.run(sync.run_once())
    assert len(seen) == 1 and sync.store.get(j1).state == DONE


def test_the_resume_loop_tailors(db):
    _setup(db, 88)
    seen: list = []
    sync = TailorSync(db, _tailor(seen), today=lambda: TODAY)
    report = asyncio.run(ResumeWork(tailor=sync).run_once())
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

    res = client.post(f"/jobs/{j1}/tailor", data={"do": "tailor"})
    assert res.status_code == 303 and res.headers["location"] == f"/jobs/{j1}/tailor"
    assert TailorStore(db).get(j1).waiting
    page = client.get(f"/jobs/{j1}/tailor").text
    assert "Claude is writing a resume for this job from your experience bank" in page
    assert (
        "writing a resume for this job from your experience bank"
        in client.get("/jobs").text
    )

    seen: list = []
    asyncio.run(TailorSync(db, _tailor(seen), today=lambda: TODAY).run_once())
    card = client.get("/jobs").text
    assert "Resume plan: 2 lines · 1 stretch · 1 gap · 2 missing keywords" in card
    page = client.get(f"/jobs/{j1}/tailor").text
    assert "Plan from your experience bank" in page
    assert "Nothing comes from your uploaded resumes" in page
    assert "Designed the caching layer that cut p99 latency" in page
    assert "Be ready to defend: Cache invalidation" in page
    assert "Stretch" in page and "Grounded" in page
    assert ">Built an event pipeline on Kafka</textarea>" in page
    assert "Led a 10-person Kafka migration" not in page
    assert "New plan" in page and "Build my resume" in page
    # No base resume to tailor: the dropdown only sends one as is.
    assert "Or send a resume as is" in page and 'value="as_is"' in page
    assert "Plan for <strong>" not in page

    no_such = client.post(f"/jobs/{j1}/tailor", data={"do": "as_is", "resume": "x"})
    assert no_such.status_code == 404
    assert client.get("/jobs/nope/tailor").status_code == 404
    cross = client.post(
        f"/jobs/{j1}/tailor", headers={"Origin": "https://evil.example"}
    )
    assert cross.status_code == 403


def test_an_empty_bank_says_what_to_do(db):
    _, _, (j1,) = _setup(db, 85, bank="")
    client = TestClient(create_app(db), follow_redirects=False)
    page = client.get(f"/jobs/{j1}/tailor").text
    assert "Add your work to the experience bank on" in page
    assert 'href="/resume#bank"' in page
    client.post(f"/jobs/{j1}/tailor", data={"do": "tailor"})  # waits for the bank
    assert TailorStore(db).get(j1).state == PENDING
    page = client.get(f"/jobs/{j1}/tailor").text
    assert "this job&#39;s plan waits for it" in page or "this job's plan waits" in page
    assert "Claude is writing" not in page
    card = client.get("/jobs").text
    assert "add it to the experience bank" in card


def test_an_old_plan_is_not_built_and_a_changed_bank_is_noted(db):
    backend, full, (j1,) = _setup(db, 85)
    store = TailorStore(db)
    store.request(j1, now=NOW)
    store.claim(now=NOW)
    store.finish(j1, parse_plan(REPLY), now=NOW)  # no bank: made before #268
    client = TestClient(create_app(db), follow_redirects=False)
    url = f"/jobs/{j1}/tailor"
    page = client.get(url).text
    assert "An older plan, made against one of your resumes" in page
    assert "Make a new plan to build a resume" in page
    assert "Build my resume" not in page
    res = client.post(url, data={"do": "build", "edit-0": "1"})
    assert res.status_code == 400 and "Make a new plan" in res.text

    store.request(j1, now=NOW)
    store.claim(now=NOW)
    store.finish(j1, bank_plan(), now=NOW)
    page = client.get(url).text
    assert "Build my resume" in page and "changed since this plan" not in page
    Resumes(db).save_bank(BANK + "\nShipped the ledger service")
    assert "Your experience bank changed since this plan" in client.get(url).text


# --- real figures instead of placeholders (#222) -------------------------------------- #
def test_the_prompt_asks_for_real_figures_not_placeholders():
    assert "NEVER leave a placeholder" in SYSTEM_PROMPT
    line_props = SCHEMA["properties"]["lines"]["items"]
    assert "estimated" in line_props["required"]
    assert "estimated" in SCHEMA["properties"]["gaps"]["items"]["required"]
    from daily_agent.agents.resume_writer import SYSTEM_PROMPT as WRITER

    assert "No placeholders" in WRITER


def test_estimated_figures_are_kept_and_shown(db):
    reply = json.loads(json.dumps(REPLY))
    reply["lines"][0]["text"] = "Built the invoice service handling 40k invoices/day"
    reply["lines"][0]["estimated"] = ["40k invoices/day", " "]
    reply["gaps"][0]["estimated"] = ["5k events/s"]
    plan = bank_plan(reply)
    assert plan.edits[0].estimated == ["40k invoices/day"]
    assert plan.edits[1].estimated == []
    assert plan.gaps[0].estimated == ["5k events/s"]
    assert Plan.from_dict(json.loads(json.dumps(plan.to_dict()))) == plan

    backend, full, (j1,) = _setup(db, 85)
    store = TailorStore(db)
    store.request(j1, now=NOW)
    store.claim(now=NOW)
    store.finish(j1, plan, now=NOW)
    page = TestClient(create_app(db)).get(f"/jobs/{j1}/tailor").text
    assert "Estimated: 40k invoices/day" in page and "Targets: 5k events/s" in page
    assert "[N]" not in page.split("tailor-how")[1].split("</p>")[0]


def test_old_plans_are_remade_from_the_bank(db):
    # Plans of edits against a base resume (before #268, and before #222
    # without estimated figures) are remade, a few a pass; a job with a
    # draft is the reader's.
    from daily_agent.feed.resume_drafts import DraftStore

    backend, full, (j1, j2, j3) = _setup(db, 85, 80, 75)
    store = TailorStore(db)
    old = parse_plan(REPLY)  # no bank
    for pid in (j1, j2, j3):
        store.request(pid, now=NOW)
        store.claim(now=NOW)
        store.finish(pid, old, now=NOW)
    DraftStore(db).build(j3, "", {"edits": [{"kind": "add"}]}, now=NOW)
    assert set(store.old_format()) == {j1, j2, j3}
    seen: list[TailorRequest] = []
    sync = TailorSync(
        db, _tailor(seen), today=lambda: TODAY, per_run=1, clock=lambda: NOW
    )
    asyncio.run(sync.run_once())
    asyncio.run(sync.run_once())
    assert sorted(r.title for r in seen) == ["Job 1", "Job 2"]  # one a pass
    assert set(store.old_format()) == {j3}
    asyncio.run(sync.run_once())
    assert len(seen) == 2  # remade once, not again; j3 left alone


def test_projects_are_always_kept_and_stack_neutral_off_the_jds_language():
    # #276: projects rewritten for the JD; a project in another language
    # than the JD's names no stack at all, and the JD's languages lead the
    # Skills section instead. #278: 2-3 of them, one line each.
    assert "ALWAYS keep 2-3 projects" in SYSTEM_PROMPT
    assert "ONE line each" in SYSTEM_PROMPT
    assert "don't repeat the name" in SYSTEM_PROMPT
    assert "Projects are rewritten for this JD too" in SYSTEM_PROMPT
    assert "stack-neutral" in SYSTEM_PROMPT
    assert "they name NO language, framework" in SYSTEM_PROMPT
    assert "A project's lines never carry the JD's tech" in SYSTEM_PROMPT
    assert "never in a project's lines" in SYSTEM_PROMPT
    assert '"Languages & Frameworks:' in SYSTEM_PROMPT
    assert "summary" not in SYSTEM_PROMPT.split("`headline`")[1][:200]
