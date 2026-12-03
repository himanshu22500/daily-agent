"""The application pipeline's stages (#232): Matches → Resume → Ready to apply
→ Applied. Offline: Claude and Chrome are faked, the folder is ``tmp_path``."""

from __future__ import annotations

import asyncio

import pytest
from starlette.testclient import TestClient
from test_jobs_inbox import NOW, TODAY, job
from test_resume import make_pdf
from test_resume_drafts import APPROVED as EDITS
from test_resume_drafts import _printer, _setup, _writer

from daily_agent.feed.job_postings import (
    APPROVED,
    EXPIRED,
    FAILED,
    READY,
    SKIPPED,
    JobPostings,
    PostingError,
)
from daily_agent.feed.job_search import JobSearch
from daily_agent.feed.resume import Resumes
from daily_agent.feed.resume_drafts import DraftStore, DraftSync
from daily_agent.web.app import create_app


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "stages.db")


def scored(db, n=1, **over):
    store = JobPostings(db)
    posting = store.add(job(n, **{"title": f"Job {n}", **over}), now=NOW)
    return store.score(posting.id, 80, ["a"], [], min_score=60, now=NOW)


def test_ready_and_back(db):
    store = JobPostings(db)
    posting = scored(db)
    store.approve(posting.id, now=NOW)
    ready = store.mark_ready(posting.id, "r9", "  Backend:  closest  ", now=NOW)
    assert (ready.state, ready.resume_id, ready.resume_why) == (
        READY,
        "r9",
        "Backend: closest",
    )
    assert store.reopen_resume(posting.id, now=NOW).state == APPROVED
    assert store.mark_ready(posting.id, now=NOW).resume_id == "r9"  # pick kept

    # Finalising a match approves it; failed (auto-apply handed it back) can
    # be made ready again, and can go back to change the resume.
    other = scored(db, 2)
    assert store.mark_ready(other.id, now=NOW).state == READY
    assert store.mark_failed(other.id, "CAPTCHA", now=NOW).state == FAILED
    assert store.mark_ready(other.id, now=NOW).state == READY
    assert store.skip(other.id, now=NOW).state == SKIPPED

    applied = scored(db, 3)
    store.mark_applied(applied.id, JobSearch(db), today=TODAY, now=NOW)
    with pytest.raises(PostingError, match="can't be marked ready to apply"):
        store.mark_ready(applied.id, now=NOW)
    with pytest.raises(PostingError):
        store.reopen_resume(scored(db, 4).id, now=NOW)  # only ready or failed


def test_a_ready_job_taken_down_expires(db):
    store = JobPostings(db)
    posting = store.add(
        job(1, source="greenhouse", external_id="acme:1", company="Acme"), now=NOW
    )
    store.mark_ready(posting.id, now=NOW)
    assert store.expire("greenhouse", set(), prefix="acme:", now=NOW) == 1
    assert store.get(posting.id).state == EXPIRED


def test_the_stages_on_the_jobs_page(db):
    resumes = Resumes(db)
    cv = resumes.upload("b.pdf", make_pdf("Asha Rao Backend"), name="Backend")
    store = JobPostings(db)
    posting = store.add(job(1, title="SDE-2", company="Razorpay"), now=NOW)
    store.score(
        posting.id,
        85,
        ["a"],
        [],
        min_score=60,
        resume_id=cv.id,
        resume_why="Backend: payments",
        now=NOW,
    )
    client = TestClient(create_app(db), follow_redirects=False)
    tabs = client.get("/jobs").text
    for label in ("Matches", "Resume", "Ready to apply", "Applied", "Skipped"):
        assert f">{label}" in tabs

    client.post(f"/jobs/{posting.id}", data={"do": "approve"})
    page = client.get("/jobs?tab=resume").text
    assert "Work on the resume →" in page and "Send it as is" in page
    assert f'href="/jobs/{posting.id}/tailor"' in page

    res = client.post(f"/jobs/{posting.id}", data={"do": "ready"})
    assert res.headers["location"] == f"/jobs?tab=ready#job-{posting.id}"
    ready = store.get(posting.id)
    assert ready.state == READY and ready.resume_why == "Backend: payments"
    page = client.get("/jobs?tab=ready").text
    assert "Final resume:" in page and "📄 Backend" in page
    assert "Apply on the site ↗" in page and "Change the resume" in page
    assert 'Ready to apply <span class="count">1</span>' in page

    res = client.post(f"/jobs/{posting.id}", data={"do": "reopen"})
    assert res.headers["location"] == f"/jobs?tab=resume#job-{posting.id}"
    assert store.get(posting.id).state == APPROVED


def test_send_as_is_from_the_resume_page(db):
    resumes = Resumes(db)
    ai = resumes.upload("ai.pdf", make_pdf("Asha Rao AI"), name="AI")
    swe = resumes.upload("swe.pdf", make_pdf("Asha Rao SWE"), name="SWE")
    store = JobPostings(db)
    posting = store.add(job(1), now=NOW)
    store.score(posting.id, 80, ["a"], [], min_score=60, resume_id=ai.id, now=NOW)
    store.approve(posting.id, now=NOW)
    client = TestClient(create_app(db), follow_redirects=False)
    url = f"/jobs/{posting.id}/tailor"
    assert "✓ Send it as is" in client.get(url).text

    res = client.post(url, data={"do": "as_is", "resume": swe.id})
    assert res.headers["location"] == f"/jobs?tab=ready#job-{posting.id}"
    ready = store.get(posting.id)
    assert (ready.state, ready.resume_id) == (READY, swe.id)
    assert ready.resume_why == "Your choice, sent as is"
    page = client.get(url).text
    assert (
        "This job&#39;s resume is final" in page or "This job's resume is final" in page
    )
    assert "✓ Send it as is" not in page
    assert client.post(url, data={"do": "as_is", "resume": "nope"}).status_code == 404


def test_finalising_a_tailored_resume_makes_the_job_ready_with_a_folder_copy(
    db, tmp_path
):
    base, posting = _setup(db)
    JobPostings(db).approve(posting.id, now=NOW)
    drafts = DraftStore(db)
    drafts.build(posting.id, base.id, EDITS, now=NOW)
    root = tmp_path / "resumes"
    sync = DraftSync(
        db,
        _writer([]),
        _printer,
        today=lambda: TODAY,
        clock=lambda: NOW,
        export_dir=root,
    )
    asyncio.run(sync.run_once())
    client = TestClient(create_app(db), follow_redirects=False)
    assert "Tailored resume ready to review" in client.get("/jobs?tab=resume").text

    drafts.save(posting.id, "Razorpay SDE-2", now=NOW)
    asyncio.run(sync.run_once())
    draft = drafts.get(posting.id)
    ready = JobPostings(db).get(posting.id)
    assert ready.state == READY and ready.resume_id == draft.saved_resume_id
    copy = root / "1 - SDE-2 (Razorpay)" / "Asha_Rao_Resume.pdf"
    assert copy.read_bytes() == Resumes(db).file(draft.saved_resume_id)[1]
    assert draft.exported_current
    page = client.get("/jobs?tab=ready").text
    assert "Final resume:" in page and "Razorpay SDE-2" in page
    assert "1 - SDE-2 (Razorpay)/Asha_Rao_Resume.pdf" in page


def test_a_job_already_applied_to_keeps_its_state_when_finalised(db):
    base, posting = _setup(db)
    JobPostings(db).mark_applied(posting.id, JobSearch(db), today=TODAY, now=NOW)
    drafts = DraftStore(db)
    drafts.build(posting.id, base.id, EDITS, now=NOW)
    sync = DraftSync(db, _writer([]), _printer, today=lambda: TODAY, clock=lambda: NOW)
    asyncio.run(sync.run_once())
    drafts.save(posting.id, "x", now=NOW)
    asyncio.run(sync.run_once())
    after = JobPostings(db).get(posting.id)
    assert after.state == "applied"
    assert after.resume_id == drafts.get(posting.id).saved_resume_id
