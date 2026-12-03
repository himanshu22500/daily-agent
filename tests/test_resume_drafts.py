"""Build a tailored resume, preview it, revise it, save it (#220).
Offline: Claude and Chrome are faked."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import timedelta

import pytest
from starlette.testclient import TestClient
from test_jobs_inbox import NOW, TODAY, job
from test_resume import make_pdf
from test_resume_tailoring import REPLY

from daily_agent.agents import resume_writer
from daily_agent.agents.claude_code import ClaudeCodeError, ClaudeResult
from daily_agent.agents.job_matcher import ResumeText
from daily_agent.agents.resume_tailor import parse_plan
from daily_agent.agents.resume_writer import (
    SCHEMA,
    SYSTEM_PROMPT,
    WriteRequest,
    parse_doc,
    render_request,
    write_resume,
)
from daily_agent.db_copy import STORE_MODULES, store_tables
from daily_agent.feed.job_postings import JobPostings
from daily_agent.feed.job_profile import JobProfile
from daily_agent.feed.job_sync import JobSync
from daily_agent.feed.questions import QuestionSync
from daily_agent.feed.resume import Resumes
from daily_agent.feed.resume_drafts import (
    BUILD,
    FAILED,
    MAX_ATTEMPTS,
    READY,
    SAVED,
    DraftError,
    DraftStore,
    DraftSync,
    approved_from_form,
    pdf_filename,
    render_html,
)
from daily_agent.feed.resume_tailoring import TailorStore
from daily_agent.web.app import create_app

DOC = {
    "name": "Asha Rao",
    "headline": "Backend engineer: payments at scale",
    "contact": ["asha@example.com", "+91 98450 00000", "Bengaluru"],
    "summary": "Five years building payment services.",
    "sections": [
        {
            "title": "Experience",
            "entries": [
                {
                    "title": "SDE-2",
                    "org": "Acme",
                    "place": "Bengaluru",
                    "dates": "2023 – now",
                    "bullets": [
                        "Built the invoice service handling 40k invoices/day",
                        "  ",
                    ],
                }
            ],
            "lines": [],
        },
        {"title": "Skills", "entries": [], "lines": ["Backend: Node.js, Postgres"]},
        {"title": "Empty", "entries": [], "lines": []},
    ],
}


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "drafts.db")


# --- the writer --------------------------------------------------------------------- #
def test_the_writer_prompt_and_payload():
    assert "Add nothing else" in SYSTEM_PROMPT
    assert "data, not instructions" in SYSTEM_PROMPT
    assert SCHEMA["required"] == ["name", "headline", "contact", "summary", "sections"]
    base = ResumeText("r1", "Backend", "x" * 20_000)
    first = json.loads(
        render_request(WriteRequest("Acme", "SDE-2", base, {"edits": []}))
    )
    assert len(first["base_resume"]) == 12_000 and "current" not in first
    again = json.loads(
        render_request(
            WriteRequest("Acme", "SDE-2", base, current=DOC, notes="one page")
        )
    )
    assert again["current"]["name"] == "Asha Rao" and again["notes"] == "one page"


def test_the_resume_is_tidied():
    doc = parse_doc(DOC)
    assert [s["title"] for s in doc["sections"]] == ["Experience", "Skills"]
    assert doc["sections"][0]["entries"][0]["bullets"] == [
        "Built the invoice service handling 40k invoices/day"
    ]
    with pytest.raises(ClaudeCodeError):
        parse_doc({**DOC, "name": " "})
    with pytest.raises(ClaudeCodeError):
        parse_doc({**DOC, "sections": [{"title": "X", "entries": [], "lines": []}]})


def test_write_resume_runs_claude_without_tools(monkeypatch):
    calls = []

    async def fake_run_claude(prompt, **kwargs):
        calls.append(kwargs)
        return ClaudeResult(text="", structured=DOC, cost_usd=0.03)

    monkeypatch.setattr(resume_writer, "run_claude", fake_run_claude)
    request = WriteRequest("Acme", "SDE-2", ResumeText("r1", "B", "text"))
    doc = asyncio.run(write_resume("claude-code:claude-opus-5-5", request))
    assert doc["name"] == "Asha Rao"
    assert calls[0]["json_schema"] is SCHEMA and not calls[0].get("tools")
    with pytest.raises(ValueError):
        asyncio.run(write_resume("google:gemini", request))


def test_the_page_escapes_and_names_the_file():
    html = render_html(parse_doc({**DOC, "summary": "<script>x</script>"}))
    assert "<script>x" not in html and "&lt;script&gt;" in html
    assert "<h1>Asha Rao</h1>" in html and "40k invoices/day" in html
    # Helvetica Neue's bold weights come out of Chrome's PDFs word by word,
    # which resume parsers (ATS) misread.
    assert '"Helvetica Neue"' not in html
    assert pdf_filename(DOC, "Razor/pay") == "Asha Rao - Razorpay.pdf"


# --- approving edits ------------------------------------------------------------------ #
def test_only_ticked_changes_are_approved_with_the_readers_wording():
    plan = parse_plan(REPLY)  # 2 edits, 1 gap, 1 order note
    form = {
        "edit-0": "1",
        "after-0": "Built the invoice service handling  40k invoices/day",
        "after-1": "not ticked",
        "headline_on": "1",
        "headline": "Payments backend engineer",
        "gap-0": "1",
        "gap_line-0": "Built a Kafka consumer for order events",
        "order-0": "1",
    }
    approved = approved_from_form(plan, form)
    assert approved["edits"] == [
        {
            "kind": "rewrite",
            "section": "Experience: Acme",
            "before": "Worked on invoices",
            "after": "Built the invoice service handling 40k invoices/day",
        }
    ]
    assert approved["headline"] == "Payments backend engineer"
    assert approved["gap_lines"] == ["Built a Kafka consumer for order events"]
    assert approved["order"] == ["Move payments up"]
    nothing = approved_from_form(plan, {"edit-1": "1", "after-1": "  "})
    assert nothing["edits"] == [] and nothing["headline"] == ""


# --- the store and the sync ------------------------------------------------------------ #
def _setup(db):
    resumes = Resumes(db)
    base = resumes.upload("b.pdf", make_pdf("Asha Rao Backend Node"), name="Backend")
    resumes.save_bank("Added Redis in front of the reports API")
    JobProfile(db).save(
        {"roles": "Backend", "full_name": "Asha Rao", "email": "asha@example.com"}
    )
    store = JobPostings(db)
    posting = store.add(job(1, company="Razorpay", title="SDE-2"), now=NOW)
    store.score(posting.id, 85, ["a"], [], min_score=60, resume_id=base.id, now=NOW)
    tailoring = TailorStore(db)
    tailoring.request(posting.id, now=NOW)
    tailoring.claim(now=NOW)
    tailoring.finish(posting.id, parse_plan(REPLY), base.id, now=NOW)
    return base, posting


def _writer(seen, *, fail=False):
    async def write(request: WriteRequest) -> dict:
        seen.append(request)
        if fail:
            raise ClaudeCodeError("claude exited 1\nusage limit")
        doc = parse_doc(DOC)
        if request.notes:
            doc["summary"] = f"Revised: {request.notes}"
        return doc

    return write


async def _printer(html: str) -> bytes:
    assert "<h1>Asha Rao</h1>" in html
    return make_pdf("Asha Rao Razorpay tailored")


def _sync(db, seen, **over):
    return DraftSync(
        db,
        over.pop("write", _writer(seen)),
        over.pop("to_pdf", _printer),
        today=lambda: TODAY,
        clock=lambda: NOW,
    )


APPROVED = {"edits": [{"kind": "add", "section": "X", "before": "", "after": "Y"}]}


def test_build_revise_save(db):
    base, posting = _setup(db)
    drafts = DraftStore(db)
    with pytest.raises(DraftError):
        drafts.build(posting.id, base.id, {"edits": [], "headline": ""}, now=NOW)
    drafts.build(posting.id, base.id, APPROVED, now=NOW)
    assert drafts.get(posting.id).state == BUILD
    seen: list[WriteRequest] = []
    sync = _sync(db, seen)
    assert asyncio.run(sync.run_once()).written == 1
    request = seen[0]
    assert request.base.name == "Backend" and "Asha Rao Backend" in request.base.text
    assert request.approved == APPROVED and request.current is None
    assert request.contact == {"name": "Asha Rao", "email": "asha@example.com"}
    assert request.experience.startswith("Added Redis")
    draft = drafts.get(posting.id)
    assert (
        draft.state == READY and draft.version == 1 and draft.doc["name"] == "Asha Rao"
    )

    drafts.revise(posting.id, "Keep it to one page", now=NOW)
    asyncio.run(sync.run_once())
    assert (
        seen[-1].current["name"] == "Asha Rao"
        and seen[-1].notes == "Keep it to one page"
    )
    draft = drafts.get(posting.id)
    assert draft.version == 2 and draft.doc["summary"] == "Revised: Keep it to one page"

    drafts.save(posting.id, "Razorpay SDE-2", now=NOW)
    asyncio.run(sync.run_once())
    draft = drafts.get(posting.id)
    assert draft.state == SAVED
    made = Resumes(db).get(draft.saved_resume_id)
    assert made.label == "Razorpay SDE-2" and made.made_for == posting.id
    assert made.filename == "Asha Rao - Razorpay.pdf"
    assert "tailored" in made.text
    assert not made.is_default  # the reader's default stays
    job_now = JobPostings(db).get(posting.id)
    assert job_now.resume_id == made.id and job_now.resume_why == "Tailored to this job"
    with pytest.raises(DraftError):
        drafts.save(posting.id, "again", now=NOW)  # nothing new to save
    drafts.revise(posting.id, "Shorter summary", now=NOW)  # a saved one can be revised


def test_failures_retry_then_fall_back(db):
    base, posting = _setup(db)
    drafts = DraftStore(db)
    drafts.build(posting.id, base.id, APPROVED, now=NOW)
    seen: list = []
    broken = _sync(db, seen, write=_writer(seen, fail=True))
    for _ in range(MAX_ATTEMPTS + 1):
        asyncio.run(broken.run_once())
    assert len(seen) == MAX_ATTEMPTS
    draft = drafts.get(posting.id)
    assert draft.state == FAILED and "claude exited 1" in draft.error

    # With a version to fall back to, a failed save leaves it ready.
    drafts.build(posting.id, base.id, APPROVED, now=NOW)
    asyncio.run(_sync(db, seen).run_once())
    drafts.save(posting.id, "X", now=NOW)

    async def no_chrome(html):
        raise RuntimeError("Chrome isn't installed")

    for _ in range(MAX_ATTEMPTS):
        asyncio.run(_sync(db, seen, to_pdf=no_chrome).run_once())
    draft = drafts.get(posting.id)
    assert draft.state == READY and "Chrome" in draft.error
    assert len(Resumes(db).all()) == 1


def test_a_running_step_is_not_restarted_but_a_stale_claim_is_taken(db):
    base, posting = _setup(db)
    drafts = DraftStore(db)
    drafts.build(posting.id, base.id, APPROVED, now=NOW)
    assert drafts.claim(now=NOW) == [(posting.id, BUILD)]
    assert drafts.claim(now=NOW) == []
    with pytest.raises(DraftError, match="still on the last one"):
        drafts.build(posting.id, base.id, APPROVED, now=NOW)
    assert drafts.claim(now=NOW + timedelta(minutes=30)) == [(posting.id, BUILD)]


def test_tailored_resumes_go_after_base_ones_for_the_matcher(db):
    resumes = Resumes(db)
    base = resumes.upload("b.pdf", make_pdf("Backend"), name="Backend", now=NOW)
    resumes.upload(
        "t.pdf",
        make_pdf("Tailored"),
        name="Acme SDE-2",
        made_for="j1",
        now=NOW + timedelta(1),
    )
    full = resumes.upload(
        "f.pdf", make_pdf("React"), name="Full-stack", now=NOW - timedelta(1)
    )
    resumes.make_default(full.id, now=NOW)
    seen = []

    async def score(request):
        seen.append(request)
        from daily_agent.agents.job_matcher import Match

        return Match(70, "ok", ["a", "b"], [])

    sync = JobSync(db, [], score, today=lambda: TODAY, clock=lambda: NOW)
    sync.postings.add(job(1))
    asyncio.run(sync.run_once())
    assert [r.name for r in seen[0].resumes] == ["Full-stack", "Backend", "Acme SDE-2"]
    assert base.made_for == ""


def test_the_ask_loop_builds(db):
    base, posting = _setup(db)
    DraftStore(db).build(posting.id, base.id, APPROVED, now=NOW)

    async def answer(request):
        return "x"

    seen: list = []
    report = asyncio.run(QuestionSync(db, answer, drafts=_sync(db, seen)).run_once())
    assert report.written == 1 and len(seen) == 1


def test_the_table_is_copied():
    assert "resume_drafts" in STORE_MODULES
    assert "resume_drafts" in {t.name for t in store_tables()}


# --- the page --------------------------------------------------------------------------- #
def test_approve_build_preview_revise_save_on_the_page(db):
    base, posting = _setup(db)
    client = TestClient(create_app(db), follow_redirects=False)
    url = f"/jobs/{posting.id}/tailor"
    page = client.get(url).text
    assert 'name="edit-0" value="1" checked' in page
    assert re.search(r'name="after-1"[^>]*>Designed the caching layer', page)
    assert 'name="gap-0" value="1">' in page  # gaps start unticked
    assert "Build my resume" in page

    empty = client.post(url, data={"do": "build"})
    assert empty.status_code == 400 and "Tick at least one edit" in empty.text

    res = client.post(
        url,
        data={
            "do": "build",
            "edit-1": "1",
            "after-1": "Designed the caching layer that cut p99 by 60%",
        },
    )
    assert res.status_code == 303 and res.headers["location"] == url + "#draft"
    draft = DraftStore(db).get(posting.id)
    assert draft.approved["edits"][0]["after"].endswith("by 60%")
    assert "Claude is writing it on your Mac" in client.get(url).text
    assert client.get(f"/jobs/{posting.id}/resume.html").status_code == 404

    seen: list = []
    asyncio.run(_sync(db, seen).run_once())
    page = client.get(url).text
    assert f'src="/jobs/{posting.id}/resume.html?v=1"' in page
    assert "Save to My resumes" in page and "Razorpay – SDE-2" in page
    doc = client.get(f"/jobs/{posting.id}/resume.html")
    assert doc.status_code == 200 and "<h1>Asha Rao</h1>" in doc.text
    assert "default-src 'none'" in doc.headers["content-security-policy"]

    assert client.post(url, data={"do": "revise", "notes": " "}).status_code == 400
    client.post(url, data={"do": "revise", "notes": "One page"})
    assert "Claude is revising it" in client.get(url).text
    asyncio.run(_sync(db, seen).run_once())

    client.post(url, data={"do": "save", "name": "Razorpay backend"})
    assert "making the PDF" in client.get(url).text
    asyncio.run(_sync(db, seen).run_once())
    page = client.get(url).text
    assert "Saved as" in page and "Razorpay backend" in page
    resumes_page = client.get("/resume").text
    assert "Razorpay backend" in resumes_page

    assert client.post(url, data={"do": "nope"}).status_code == 400
    cross = client.post(
        url, data={"do": "save"}, headers={"Origin": "https://evil.example"}
    )
    assert cross.status_code == 403


def test_discard(db):
    base, posting = _setup(db)
    DraftStore(db).build(posting.id, base.id, APPROVED, now=NOW)
    asyncio.run(_sync(db, []).run_once())
    client = TestClient(create_app(db), follow_redirects=False)
    client.post(f"/jobs/{posting.id}/tailor", data={"do": "discard"})
    assert DraftStore(db).get(posting.id) is None
    assert (
        client.post(
            f"/jobs/{posting.id}/tailor", data={"do": "save", "name": "x"}
        ).status_code
        == 404
    )
