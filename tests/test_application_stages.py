"""The application pipeline's stages (#232, #283): Matches → Ready to apply
→ Applied; Resume only while the reader changes a job's resume."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient
from test_jobs_inbox import NOW, TODAY, job
from test_resume import make_pdf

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
    # #283: approving goes straight to Ready to apply, with its resume.
    ready = store.approve(posting.id, "r9", "  Backend:  closest  ", now=NOW)
    assert (ready.state, ready.resume_id, ready.resume_why) == (
        READY,
        "r9",
        "Backend: closest",
    )
    with pytest.raises(PostingError, match="can't be approved"):
        store.approve(posting.id, now=NOW)
    assert store.reopen_resume(posting.id, now=NOW).state == APPROVED
    assert store.mark_ready(posting.id, now=NOW).resume_id == "r9"  # pick kept

    # A match can be made ready directly; failed (auto-apply handed it back)
    # can be made ready again, and can go back to change the resume.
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
    python = resumes.upload("p.pdf", make_pdf("Asha Rao Python"), name="Python")
    golang = resumes.upload("g.pdf", make_pdf("Asha Rao Go"), name="Go")
    store = JobPostings(db)
    posting = store.add(job(1, title="SDE-2", company="Razorpay"), now=NOW)
    store.score(
        posting.id,
        85,
        ["a"],
        [],
        min_score=60,
        resume_id=golang.id,
        resume_why="The post asks for Go",
        now=NOW,
    )
    client = TestClient(create_app(db), follow_redirects=False)
    tabs = client.get("/jobs").text
    for label in ("Matches", "Resume", "Ready to apply", "Applied", "Skipped"):
        assert f">{label}" in tabs
    assert "tailor" not in tabs.lower()

    res = client.post(f"/jobs/{posting.id}", data={"do": "approve"})
    assert res.headers["location"] == f"/jobs?tab=ready#job-{posting.id}"
    ready = store.get(posting.id)
    assert (ready.state, ready.resume_id) == (READY, golang.id)
    assert ready.resume_why == "The post asks for Go"
    page = client.get("/jobs?tab=ready").text
    assert "Resume:" in page and "📄 Go" in page
    assert "Apply on the site ↗" in page and "Change the resume" in page
    assert 'Ready to apply <span class="count">1</span>' in page

    res = client.post(f"/jobs/{posting.id}", data={"do": "reopen"})
    assert res.headers["location"] == f"/jobs?tab=resume#job-{posting.id}"
    assert store.get(posting.id).state == APPROVED
    page = client.get("/jobs?tab=resume").text
    assert '<select name="resume_id">' in page and "Send it" in page
    assert f'<option value="{golang.id}" selected>Go</option>' in page

    # Another resume: the reader's choice.
    res = client.post(
        f"/jobs/{posting.id}", data={"do": "ready", "resume_id": python.id}
    )
    assert res.headers["location"] == f"/jobs?tab=ready#job-{posting.id}"
    sent = store.get(posting.id)
    assert (sent.state, sent.resume_id, sent.resume_why) == (
        READY,
        python.id,
        "Your choice",
    )
    client.post(f"/jobs/{posting.id}", data={"do": "reopen"})
    assert (
        client.post(
            f"/jobs/{posting.id}", data={"do": "ready", "resume_id": "nope"}
        ).status_code
        == 400
    )
    # The same one again keeps its reason.
    client.post(f"/jobs/{posting.id}", data={"do": "ready", "resume_id": python.id})
    assert store.get(posting.id).resume_why == "Your choice"


def test_approving_picks_a_resume_when_the_job_has_none(db):
    # A pasted job is approved before it's scored: its resume is picked then.
    resumes = Resumes(db)
    resumes.upload("p.pdf", make_pdf("Asha Rao Python"), name="Python")
    java = resumes.upload("j.pdf", make_pdf("Asha Rao Java"), name="Java")
    store = JobPostings(db)
    posting = store.add(
        job(1, title="Java Developer", description="Spring Boot services"), now=NOW
    )
    client = TestClient(create_app(db), follow_redirects=False)
    client.post(f"/jobs/{posting.id}", data={"do": "approve"})
    ready = store.get(posting.id)
    assert (ready.state, ready.resume_id) == (READY, java.id)
    assert ready.resume_why == "The post asks for Java"
