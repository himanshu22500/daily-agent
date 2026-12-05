"""What each application said, kept in the company's notes (2026-12-05).
Offline: tmp_path SQLite; the drivers are fakes."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone

import pytest

from daily_agent.feed.application_notes import END, START, ApplicationNotes
from daily_agent.feed.chrome_apply import ChromeApply, ChromeRuns, Outcome
from daily_agent.feed.job_postings import JobPostings, NewPosting
from daily_agent.feed.job_profile import JobProfile
from daily_agent.feed.job_search import JobSearch
from daily_agent.feed.resume import Resumes
from daily_agent.sources import chrome_driver as cd

from test_resume import make_pdf

NOW = datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 5)


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "notes.db")


def scored_job(db, n=1):
    postings = JobPostings(db)
    resume = Resumes(db).upload("cv.pdf", make_pdf("Backend Engineer Python"))
    p = postings.add(
        NewPosting(
            source="manual",
            external_id=f"m{n}",
            url=f"https://syfe.example/jobs/{n}",
            title=f"Backend Engineer {n}",
            company="Syfe",
            location="Gurugram",
        ),
        now=NOW,
    )
    postings.score(
        p.id,
        74,
        ["Postgres depth", "Kafka at Edra"],
        ["Stack may be Java/Spring", "Pay not listed"],
        min_score=50,
        verdict="Backend SDE II fits",
        now=NOW,
    )
    return postings.mark_ready(p.id, getattr(resume, "id", resume), "fits", now=NOW)


def test_record_dedupes_and_skips_contact(db):
    notes = ApplicationNotes(db)
    kept = notes.record(
        "p1",
        [("Email", "me@x.com"), ("How have you used AI?", "Built agents"), ("", "x")],
        "Chrome",
        now=NOW,
    )
    assert kept == 1
    notes.record(
        "p1", [("How have you used  AI?", "Built ops agents")], "Chrome", now=NOW
    )
    assert notes.answers("p1") == [
        ("How have you used AI?", "Built ops agents", "Chrome")
    ]


def test_flush_writes_one_block_into_the_company_notes_and_the_bank(db):
    posting = scored_job(db)
    postings, jobs, notes = JobPostings(db), JobSearch(db), ApplicationNotes(db)
    applied = postings.mark_applied(posting.id, jobs, today=TODAY)
    company = jobs.company(applied.company_id)
    form = {"name": company.name, "stage": company.stage, "notes": "Recruiter: Priya"}
    jobs.save_company(form, company.id)

    notes.record(posting.id, [("Why Syfe?", "Fintech scale")], "Chrome", now=NOW)
    assert notes.flush(posting.id, today=TODAY)
    text = jobs.company(company.id).notes
    assert text.startswith("Recruiter: Priya")
    assert START in text and END in text
    assert "Q: Why Syfe?\nA: Fintech scale" in text
    assert "Resume sent:" in text
    assert "Fit (Claude's read): Backend SDE II fits" in text
    assert "- Stack may be Java/Spring" in text

    notes.record(posting.id, [("Notice period", "15 days")], "Chrome", now=NOW)
    notes.flush(posting.id, today=TODAY)
    text = jobs.company(company.id).notes
    assert text.count(START) == 1 and "Q: Notice period" in text
    bank = {a.question: a.answer for a in JobProfile(db).get().answers}
    assert bank["Why Syfe?"] == "Fintech scale"


def test_flush_needs_an_applied_job(db):
    posting = scored_job(db)
    assert not ApplicationNotes(db).flush(posting.id)


def test_chrome_runs_keep_answers_across_runs_and_note_them_when_applied(db, tmp_path):
    posting = scored_job(db)
    ChromeRuns(db).request(posting.id, now=NOW)
    outcomes = [
        Outcome("needs_you", "CAPTCHA", answers=(("How have you used AI?", "Agents"),)),
        Outcome("applied", "Done", answers=(("Why Syfe?", "Scale"),)),
    ]
    seen = []

    async def drive(request):
        seen.append(request)
        return outcomes.pop(0)

    app = ChromeApply(db, drive, today=lambda: TODAY, workdir=tmp_path / "w")

    async def run():
        await app.run_once()
        await app.wait()

    asyncio.run(run())
    assert seen[0].resume_text  # Claude gets the resume's text to answer from
    ChromeRuns(db).proceed(posting.id)
    asyncio.run(run())
    job = JobPostings(db).get(posting.id)
    text = JobSearch(db).company(job.company_id).notes
    assert "Q: How have you used AI?\nA: Agents" in text
    assert "Q: Why Syfe?\nA: Scale" in text


def test_driver_parses_answers_and_prompt_has_the_resume():
    import json

    out = cd.outcome_from(
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "structured_output": {
                    "status": "applied",
                    "message": "ok",
                    "progress": "",
                    "tab_url": "",
                    "answers": [{"question": "Why us?", "answer": "Because"}],
                },
            }
        ).encode()
    )
    assert out.answers == (("Why us?", "Because"),)
    assert (
        "share an" in cd.SYSTEM_PROMPT
        and "needs_you only for facts" in cd.SYSTEM_PROMPT
    )
    assert "answers" in cd.OUTCOME_SCHEMA["required"]
