"""The Mac settles each approved job's resume (#233), from the experience bank
alone (#268). Offline: Claude's plan and writing are faked; Chrome too."""

from __future__ import annotations

import asyncio
import json

import pytest
from starlette.testclient import TestClient
from test_jobs_inbox import NOW, job
from test_resume import make_pdf
from test_resume_drafts import _printer, _writer
from test_resume_tailoring import BANK, REPLY, bank_plan

from daily_agent.agents.resume_tailor import parse_plan
from daily_agent.db_copy import STORE_MODULES
from daily_agent.feed.job_loops import ResumeWork
from daily_agent.feed.job_postings import APPROVED, JobPostings
from daily_agent.feed.job_profile import JobProfile
from daily_agent.feed.resume import Resumes, bank_fingerprint
from daily_agent.feed.resume_drafts import (
    BUILD,
    READY,
    DraftStore,
    DraftSync,
    approved_from_plan,
)
from daily_agent.feed.resume_prep import (
    BUILT,
    FAILED,
    FINAL,
    PLANNING,
    READER,
    PrepRow,
    PrepStore,
    ResumePrep,
)
from daily_agent.feed.resume_tailoring import MAX_ATTEMPTS, TailorStore, TailorSync
from daily_agent.web.app import create_app

TODAY = NOW.date()


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "prep.db")


def _setup(db, *, bank=BANK):
    """Two resumes of the reader's (SWE the default), the bank, and an
    approved job that was scored with the first."""
    resumes = Resumes(db)
    swe = resumes.upload("swe.pdf", make_pdf("Asha Rao Backend Node"), name="SWE")
    ai = resumes.upload("ai.pdf", make_pdf("Asha Rao RAG Evals"), name="AI")
    resumes.make_default(swe.id)
    if bank:
        resumes.save_bank(bank)
    JobProfile(db).save({"roles": "Backend", "full_name": "Asha Rao"})
    store = JobPostings(db)
    posting = store.add(job(1, company="Razorpay", title="SDE-2"), now=NOW)
    store.score(posting.id, 85, ["a"], [], min_score=60, resume_id=ai.id, now=NOW)
    store.approve(posting.id, now=NOW)
    return swe, ai, posting


def _prep(db, **over):
    return ResumePrep(db, clock=lambda: NOW, **over)


def _tailor(seen=None, *, fail=False):
    async def tailor(request):
        if seen is not None:
            seen.append(request)
        if fail:
            raise RuntimeError("claude exited 1")
        return parse_plan(REPLY)

    return tailor


def _loop(db, prep, seen=None, **over):
    """The resume loop: prep, plans, drafts (#259)."""
    return ResumeWork(
        resume_prep=prep,
        tailor=TailorSync(
            db,
            _tailor(seen, **over),
            today=lambda: TODAY,
            clock=lambda: NOW,
            auto=False,
        ),
        drafts=DraftSync(
            db, _writer([]), _printer, today=lambda: TODAY, clock=lambda: NOW
        ),
    )


def test_every_line_is_built_but_no_gap():
    plan = bank_plan()
    approved = approved_from_plan(plan)
    assert [e["after"] for e in approved["edits"]] == [e.after for e in plan.edits]
    assert approved["headline"] == "Backend engineer: payments at scale"
    assert approved["gap_lines"] == [] and approved["order"] == plan.order
    assert approved["from_bank"] is True


# --- planning -------------------------------------------------------------------------- #
def test_a_job_is_planned_from_the_bank_without_picking_a_resume(db):
    swe, ai, posting = _setup(db)
    # A resume tailored to another job, newest of all, is never the original.
    Resumes(db).upload("t.pdf", make_pdf("Asha Rao Go"), name="Go", made_for="j9")
    report = asyncio.run(_prep(db).run_once())
    assert report.written == 1
    row = PrepStore(db).get(posting.id)
    assert row.state == PLANNING and row.resume_id == swe.id
    assert row.why == "Built from your experience bank"
    job_now = JobPostings(db).get(posting.id)  # the original to send as is
    assert (job_now.state, job_now.resume_id, job_now.resume_why) == (
        APPROVED,
        swe.id,
        "Your default resume",
    )
    plan = TailorStore(db).get(posting.id)
    assert plan.waiting and plan.resume_id == ""


def test_plans_then_builds_every_line_in_one_pass(db):
    swe, ai, posting = _setup(db)
    seen: list = []
    asyncio.run(_loop(db, _prep(db), seen).run_once())
    assert len(seen) == 1 and seen[0].experience == BANK
    plan = TailorStore(db).get(posting.id)
    assert plan.plan.bank == bank_fingerprint(BANK)
    draft = DraftStore(db).get(posting.id)
    assert draft.state == READY and draft.version == 1  # built, waiting for review
    assert draft.approved == approved_from_plan(plan.plan)
    assert PrepStore(db).get(posting.id).state == BUILT

    page = TestClient(create_app(db)).get("/jobs?tab=resume").text
    assert "you pick the original or the tailored one" in page
    assert "Built from your experience bank" in page
    assert "Tailored resume ready to review" in page
    assert "Send the original as is" in page


def test_an_existing_plan_from_this_bank_is_built_at_once(db):
    swe, ai, posting = _setup(db)
    tailoring = TailorStore(db)
    tailoring.request(posting.id, now=NOW)
    tailoring.claim(now=NOW)
    tailoring.finish(posting.id, bank_plan(), now=NOW)
    asyncio.run(_prep(db).run_once())
    assert DraftStore(db).get(posting.id).state == BUILD
    assert TailorStore(db).get(posting.id).state == "done"  # not asked again


def test_a_plan_from_before_the_bank_is_made_again(db):
    swe, ai, posting = _setup(db)
    tailoring = TailorStore(db)
    tailoring.request(posting.id, now=NOW)
    tailoring.claim(now=NOW)
    tailoring.finish(posting.id, parse_plan(REPLY), now=NOW)  # no bank: old
    asyncio.run(_prep(db).run_once())
    assert TailorStore(db).get(posting.id).waiting
    assert PrepStore(db).get(posting.id).state == PLANNING
    assert DraftStore(db).get(posting.id) is None


def test_a_failed_plan_is_shown(db):
    swe, ai, posting = _setup(db)
    loop = _loop(db, _prep(db), fail=True)
    for _ in range(MAX_ATTEMPTS + 1):
        asyncio.run(loop.run_once())
    found = PrepStore(db).get(posting.id)
    assert found.state == FAILED and "claude exited 1" in found.error
    page = TestClient(create_app(db)).get("/jobs?tab=resume").text
    assert (
        "Couldn&#39;t settle the resume" in page or "Couldn't settle the resume" in page
    )


def test_the_card_says_claude_is_planning(db):
    swe, ai, posting = _setup(db)
    PrepStore(db).request(posting.id, now=NOW)
    page = TestClient(create_app(db)).get("/jobs?tab=resume").text
    assert "Claude is planning a resume for this job from your experience bank" in page


# --- an empty bank ---------------------------------------------------------------------- #
def test_nothing_runs_while_the_bank_is_empty(db):
    swe, ai, posting = _setup(db, bank="")
    seen: list = []
    loop = _loop(db, _prep(db, auto_finalise=True, to_pdf=_printer), seen)
    for _ in range(MAX_ATTEMPTS + 2):
        report = asyncio.run(loop.run_once())
        assert (report.written, report.failed, report.errors) == (0, 0, [])
    assert seen == [] and PrepStore(db).get(posting.id) is None
    assert JobPostings(db).get(posting.id).state == APPROVED  # waits, not failed
    page = TestClient(create_app(db)).get("/jobs?tab=resume").text
    assert "add it to the experience bank" in page

    Resumes(db).save_bank(BANK)
    asyncio.run(loop.run_once())
    assert len(seen) == 1 and DraftStore(db).get(posting.id).state == READY


# --- a changed bank and the reader ------------------------------------------------------- #
def test_an_edited_bank_gets_waiting_jobs_planned_again(db):
    swe, ai, posting = _setup(db)
    seen: list = []
    loop = _loop(db, _prep(db), seen)
    asyncio.run(loop.run_once())
    assert len(seen) == 1 and PrepStore(db).get(posting.id).state == BUILT

    asyncio.run(loop.run_once())  # nothing changed: not asked again
    # New resumes don't matter any more (#268): only the bank does.
    Resumes(db).upload("t.pdf", make_pdf("Asha Rao Go"), name="Go", made_for="j9")
    Resumes(db).upload("n.pdf", make_pdf("Asha Rao Pay"), name="Pay")
    asyncio.run(loop.run_once())
    assert len(seen) == 1 and DraftStore(db).get(posting.id).version == 1

    edited = BANK + "\nShipped the ledger service"
    Resumes(db).save_bank(edited)
    asyncio.run(loop.run_once())
    assert len(seen) == 2 and seen[-1].experience == edited
    assert TailorStore(db).get(posting.id).plan.bank == bank_fingerprint(edited)
    assert PrepStore(db).get(posting.id).state == BUILT
    draft = DraftStore(db).get(posting.id)
    assert draft.state == READY and draft.version == 2  # built again


def test_replanning_after_a_bank_edit_is_a_few_jobs_a_pass(db):
    swe, ai, first = _setup(db)
    store = JobPostings(db)
    more = []
    for n in (2, 3):
        p = store.add(job(n, company=f"Co{n}", title=f"SDE {n}"), now=NOW)
        store.score(p.id, 80, ["a"], [], min_score=60, resume_id=swe.id, now=NOW)
        store.approve(p.id, now=NOW)
        more.append(p)
    seen: list = []
    loop = _loop(db, _prep(db, per_run=3), seen)
    asyncio.run(loop.run_once())
    asyncio.run(loop.run_once())
    assert len(seen) == 3

    Resumes(db).save_bank(BANK + "\nShipped the ledger service")
    slow = ResumePrep(db, clock=lambda: NOW, per_run=1)
    asyncio.run(slow.run_once())
    fresh = bank_fingerprint(BANK + "\nShipped the ledger service")
    rows = [PrepStore(db)._raw(p.id) for p in (first, *more)]
    assert sum(r.resume_set == fresh for r in rows) == 1  # one a pass
    assert sum(r.state == BUILT for r in rows) == 2  # the rest wait their turn


def test_a_draft_being_built_is_waited_for_not_taken_from_the_prep(db):
    swe, ai, posting = _setup(db)
    seen: list = []
    loop = _loop(db, _prep(db), seen)
    asyncio.run(loop.run_once())
    drafts = DraftStore(db)
    built_with = drafts.get(posting.id).approved
    drafts.build(posting.id, "", built_with, now=NOW)  # the prep's, built again
    drafts.claim(now=NOW)  # ... and the Mac is on it
    Resumes(db).save_bank(BANK + "\nMore")
    prep = _prep(db)
    asyncio.run(prep.run_once())
    asyncio.run(loop.tailor.run_once())  # the new plan is in
    prep.advance()
    assert PrepStore(db).get(posting.id).state == PLANNING  # waits; not READER


def test_a_job_the_reader_started_on_is_left_to_them(db):
    swe, ai, posting = _setup(db)
    seen: list = []
    loop = _loop(db, _prep(db), seen)
    asyncio.run(loop.run_once())
    DraftStore(db).revise(posting.id, "Keep it to one page", now=NOW)
    asyncio.run(loop.run_once())
    Resumes(db).save_bank(BANK + "\nShipped the ledger service")
    asyncio.run(loop.run_once())
    assert len(seen) == 1  # never planned again
    assert PrepStore(db).get(posting.id).state == READER


def test_the_reader_sending_it_first_wins(db):
    swe, ai, posting = _setup(db)
    PrepStore(db).request(posting.id, now=NOW)
    JobPostings(db).mark_ready(posting.id, now=NOW)  # "Send it as is" first
    asyncio.run(_prep(db).run_once())
    assert PrepStore(db).get(posting.id).state == READER
    assert JobPostings(db).get(posting.id).resume_id == ai.id
    assert TailorStore(db).get(posting.id) is None


def test_change_the_resume_after_sending_the_original_keeps_the_draft(db):
    swe, ai, posting = _setup(db)
    seen: list = []
    loop = _loop(db, _prep(db), seen)
    asyncio.run(loop.run_once())
    JobPostings(db).mark_ready(posting.id, now=NOW)  # "Send the original as is"
    JobPostings(db).reopen_resume(posting.id, now=NOW)
    asyncio.run(loop.run_once())
    assert len(seen) == 1  # not planned again
    assert JobPostings(db).get(posting.id).state == APPROVED
    assert DraftStore(db).get(posting.id).version == 1  # the tailored one waits


# --- plans from before #268 ------------------------------------------------------------- #
def test_old_plans_of_jobs_still_here_are_remade_and_rebuilt(db):
    """At deploy: jobs in the Resume stage planned against a base resume.
    The prep's own are planned again from the bank and rebuilt; a job the
    reader took over, or one already final, is left alone."""
    swe, ai, ours = _setup(db)
    store = JobPostings(db)
    theirs = store.add(job(2, company="Acme", title="SRE"), now=NOW)
    final = store.add(job(3, company="Initech", title="SWE"), now=NOW)
    for p in (theirs, final):
        store.score(p.id, 80, ["a"], [], min_score=60, resume_id=swe.id, now=NOW)
        store.approve(p.id, now=NOW)
    tailoring, drafts, prep_store = TailorStore(db), DraftStore(db), PrepStore(db)
    old_plan = parse_plan(REPLY)  # no bank
    old_approved = {
        "edits": [{"kind": "rewrite", "section": "X", "before": "A", "after": "B"}],
        "headline": "",
        "gap_lines": [],
        "order": [],
    }
    for p in (ours, theirs, final):
        tailoring.request(p.id, now=NOW)
        tailoring.claim(now=NOW)
        tailoring.finish(p.id, old_plan, now=NOW)
        drafts.build(p.id, swe.id, old_approved, now=NOW)
        drafts.claim(now=NOW)
        drafts.built(p.id, {"name": "Asha Rao", "sections": []}, now=NOW)
        prep_store.request(p.id, now=NOW)
    from daily_agent.db import make_engine, session_scope

    states = {ours.id: BUILT, theirs.id: READER, final.id: FINAL}
    with session_scope(make_engine(db)) as session:
        for pid, state in states.items():
            row = session.get(PrepRow, pid)
            row.state, row.resume_set = state, "an-old-resume-set"
            row.built_with = json.dumps(old_approved)
            session.add(row)
    store.mark_ready(final.id, swe.id, "Tailored", now=NOW)

    seen: list = []
    asyncio.run(_loop(db, _prep(db), seen).run_once())
    assert [r.company for r in seen] == ["Razorpay"]
    assert TailorStore(db).get(ours.id).plan.from_bank
    rebuilt = drafts.get(ours.id)
    assert rebuilt.approved["from_bank"] and rebuilt.version == 2
    assert prep_store.get(ours.id).state == BUILT
    for pid in (theirs.id, final.id):
        assert not TailorStore(db).get(pid).plan.from_bank
        assert drafts.get(pid).version == 1


def test_wiring():
    from daily_agent import cli, config

    assert "resume_prep" in STORE_MODULES
    settings = config.Settings(auto_tailor=False)
    assert cli._resume_prep(settings, "claude-code:x") is None
    on = config.Settings(auto_tailor=True)
    prep = cli._resume_prep(on, "claude-code:x")
    assert prep is not None and not hasattr(prep, "choose")  # no Claude pick
    assert cli._tailor_sync(on, "claude-code:x").auto is False  # matches: on asking
