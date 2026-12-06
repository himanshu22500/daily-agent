"""Build a tailored resume, preview it, revise it, save it (#220).
Offline: Claude and Chrome are faked."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from test_jobs_inbox import NOW, TODAY, job
from test_resume import make_pdf
from test_resume_tailoring import BANK, REPLY, bank_plan

from daily_agent.agents import resume_writer
from daily_agent.agents.claude_code import ClaudeCodeError, ClaudeResult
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
from daily_agent.feed.job_postings import READY as READY_TO_APPLY
from daily_agent.feed.job_postings import JobPostings
from daily_agent.feed.job_profile import JobProfile
from daily_agent.feed.job_sync import JobSync
from daily_agent.feed.job_loops import ResumeWork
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
    clean_label,
    default_label,
    export_pdf,
    next_number,
    pdf_filename,
    render_html,
    resume_filename,
    shown_path,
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
    # #268: a new resume from the bank; the approved lines are its content.
    assert "from scratch" in SYSTEM_PROMPT and "Add no other content" in SYSTEM_PROMPT
    assert "Identity facts come from the bank" in SYSTEM_PROMPT
    assert "Never invent or change an employer" in SYSTEM_PROMPT
    # #278: projects are plain lines, "<name> – <line>", naming no tech
    # their approved line doesn't (#276).
    assert "Projects are a simple list (#278)" in SYSTEM_PROMPT
    assert "approved line doesn't name (#276)" in SYSTEM_PROMPT
    assert "data, not instructions" in SYSTEM_PROMPT
    assert SCHEMA["required"] == ["name", "headline", "contact", "summary", "sections"]
    first = json.loads(
        render_request(
            WriteRequest("Acme", "SDE-2", {"edits": []}, experience="b" * 60_000)
        )
    )
    assert len(first["experience_bank"]) == 60_000  # the whole bank
    assert "base_resume" not in first and "current" not in first
    again = json.loads(
        render_request(WriteRequest("Acme", "SDE-2", current=DOC, notes="one page"))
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
    request = WriteRequest("Acme", "SDE-2", experience="bank")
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


# --- approving lines ------------------------------------------------------------------ #
def test_only_ticked_lines_are_approved_with_the_readers_wording():
    plan = bank_plan()  # 2 lines, 1 gap, 1 order note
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
            "kind": "add",
            "section": "Experience: Acme",
            "before": "",
            "after": "Built the invoice service handling 40k invoices/day",
        }
    ]
    assert approved["headline"] == "Payments backend engineer"
    assert approved["gap_lines"] == ["Built a Kafka consumer for order events"]
    assert approved["order"] == ["Move payments up"]
    assert approved["from_bank"] is True  # #268: written from the bank
    nothing = approved_from_form(plan, {"edit-1": "1", "after-1": "  "})
    assert nothing["edits"] == [] and nothing["headline"] == ""
    assert approved_from_form(parse_plan(REPLY), {})["from_bank"] is False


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
    tailoring.finish(posting.id, bank_plan(), now=NOW)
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


APPROVED = {
    "edits": [{"kind": "add", "section": "X", "before": "", "after": "Y"}],
    "from_bank": True,
}


def test_build_revise_save(db):
    base, posting = _setup(db)
    drafts = DraftStore(db)
    with pytest.raises(DraftError):
        drafts.build(posting.id, base.id, {"edits": [], "headline": ""}, now=NOW)
    with pytest.raises(DraftError, match="at least one line"):  # bank: a line
        drafts.build(posting.id, "", {"headline": "X", "from_bank": True}, now=NOW)
    drafts.build(posting.id, "", APPROVED, now=NOW)
    assert drafts.get(posting.id).state == BUILD
    seen: list[WriteRequest] = []
    sync = _sync(db, seen)
    assert asyncio.run(sync.run_once()).written == 1
    request = seen[0]
    assert not hasattr(request, "base")  # #268: no uploaded resume, only the bank
    assert request.approved == APPROVED and request.current is None
    assert request.contact == {"name": "Asha Rao", "email": "asha@example.com"}
    assert request.experience == BANK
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
    assert job_now.state == READY_TO_APPLY  # finalised: only applying is left (#232)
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
    assert drafts.claim(now=NOW + timedelta(minutes=30)) == []  # a long build
    assert drafts.claim(now=NOW + timedelta(minutes=61)) == [(posting.id, BUILD)]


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


def test_builds_wait_for_the_bank_but_saves_go_on(db):
    # #268: nothing to write from, so no Claude call; a build waits, unfailed.
    base, posting = _setup(db)
    other = JobPostings(db).add(job(2, company="Acme", title="SRE"), now=NOW)
    drafts = DraftStore(db)
    drafts.build(posting.id, "", APPROVED, now=NOW)
    seen: list = []
    asyncio.run(_sync(db, seen).run_once())
    drafts.save(posting.id, "Razorpay", now=NOW)
    drafts.build(other.id, "", APPROVED, now=NOW)
    Resumes(db).save_bank("")
    for _ in range(MAX_ATTEMPTS + 1):
        asyncio.run(_sync(db, seen).run_once())
    assert len(seen) == 1  # only the first build, before the bank was emptied
    assert drafts.get(other.id).state == BUILD  # waits
    assert drafts.get(posting.id).state == SAVED  # the save needs no Claude
    Resumes(db).save_bank(BANK)
    asyncio.run(_sync(db, seen).run_once())
    assert len(seen) == 2 and drafts.get(other.id).state == READY


def test_changes_planned_against_a_resume_are_not_built(db):
    # Before #268 the approved changes were edits to a base resume; there's
    # no base any more, so they fail at once and a new plan is asked for.
    base, posting = _setup(db)
    old = {"edits": [{"kind": "rewrite", "section": "X", "before": "A", "after": "B"}]}
    drafts = DraftStore(db)
    drafts.build(posting.id, base.id, old, now=NOW)
    seen: list = []
    report = asyncio.run(_sync(db, seen).run_once())
    draft = drafts.get(posting.id)
    assert seen == [] and report.failed == 1
    assert draft.state == FAILED and "make a new plan" in draft.error
    # A version built before can still be revised: that starts from it.
    drafts.build(posting.id, "", APPROVED, now=NOW)
    asyncio.run(_sync(db, seen).run_once())
    from daily_agent.db import make_engine, session_scope
    from daily_agent.feed.resume_drafts import DraftRow

    with session_scope(make_engine(db)) as session:
        row = session.get(DraftRow, posting.id)
        row.approved = json.dumps(old)
        session.add(row)
    drafts.revise(posting.id, "One page", now=NOW)
    asyncio.run(_sync(db, seen).run_once())
    assert seen[-1].notes == "One page" and drafts.get(posting.id).version == 2


def test_the_resume_loop_builds(db):
    base, posting = _setup(db)
    DraftStore(db).build(posting.id, base.id, APPROVED, now=NOW)
    seen: list = []
    report = asyncio.run(ResumeWork(drafts=_sync(db, seen)).run_once())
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
    assert empty.status_code == 400 and "Tick at least one line" in empty.text
    assert "A new resume from your experience bank" in page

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
    assert draft.approved["from_bank"] and draft.base_resume_id == ""
    assert "Claude is writing it on your Mac, from your experience bank" in (
        client.get(url).text
    )
    assert client.get(f"/jobs/{posting.id}/resume.html").status_code == 404

    seen: list = []
    asyncio.run(_sync(db, seen).run_once())
    page = client.get(url).text
    assert f'src="/jobs/{posting.id}/resume.html?v=1"' in page
    assert "✓ Finalise" in page and "Razorpay – SDE-2" in page
    doc = client.get(f"/jobs/{posting.id}/resume.html")
    assert doc.status_code == 200 and "<h1>Asha Rao</h1>" in doc.text
    assert "default-src 'none'" in doc.headers["content-security-policy"]

    assert client.post(url, data={"do": "revise", "notes": " "}).status_code == 400
    client.post(url, data={"do": "revise", "notes": "One page"})
    assert "Claude is revising it" in client.get(url).text
    asyncio.run(_sync(db, seen).run_once())

    client.post(url, data={"do": "save", "name": "Razorpay backend"})
    assert "finalising it" in client.get(url).text
    asyncio.run(_sync(db, seen).run_once())
    page = client.get(url).text
    assert "Final:" in page and "Razorpay backend" in page
    assert "it&#39;s in Ready to apply" in page or "it's in Ready to apply" in page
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


# --- a copy in the reader's resumes folder (#228) ---------------------------------------- #
def test_folder_and_file_names():
    assert (
        default_label("Backend Developer (Golang)", "Adsremedy")
        == "Backend Developer, Golang (Adsremedy)"
    )
    assert default_label("SDE-2", "Razorpay") == "SDE-2 (Razorpay)"
    assert default_label("", "") == "Resume"
    assert clean_label(' ..a/b: c?\n"d" ') == "a b c d"
    assert clean_label("4 - Backend (Acme)") == "Backend (Acme)"
    assert len(clean_label("x" * 200)) == 80
    assert resume_filename("Himanshu Mishra") == "Himanshu_Mishra_Resume.pdf"
    assert resume_filename("  ") == "Resume.pdf"


def test_the_next_number_and_saving_again(tmp_path):
    root = tmp_path / "resumes"
    for name in (
        "1 - SWE (Edra Labs)",
        "2 - SWE (Edra Labs)",
        "3 - AI Engineer (Edra Labs, RAG + Evals)",
        "old stuff",
    ):
        (root / name).mkdir(parents=True)
    (root / "10 - not a folder.pdf").write_bytes(b"x")
    assert next_number(root) == 4

    first = export_pdf(root, "Backend Developer (Adsremedy)", "A_B_Resume.pdf", b"v1")
    assert first == root / "4 - Backend Developer (Adsremedy)" / "A_B_Resume.pdf"
    assert first.read_bytes() == b"v1"
    shown = str(first)  # what the page keeps (``~`` only under the home folder)

    again = export_pdf(
        root, "Backend Developer (Adsremedy)", "A_B_Resume.pdf", b"v2", previous=shown
    )
    assert again == first and first.read_bytes() == b"v2"
    renamed = export_pdf(
        root, "Go Backend (Adsremedy)", "A_B_Resume.pdf", b"v3", previous=shown
    )
    assert renamed == root / "4 - Go Backend (Adsremedy)" / "A_B_Resume.pdf"
    assert renamed.read_bytes() == b"v3" and not first.parent.exists()
    assert not [p for p in renamed.parent.iterdir() if p.name.startswith(".")]

    # The reader deleted it: the next number, not the old one.
    (root / "5 - Taken").mkdir()
    renamed.unlink()
    renamed.parent.rmdir()
    fresh = export_pdf(
        root, "Go Backend (Adsremedy)", "A_B_Resume.pdf", b"v4", previous=str(renamed)
    )
    assert fresh.parent.name == "6 - Go Backend (Adsremedy)"
    assert shown_path(Path.home() / "Downloads" / "x.pdf") == "~/Downloads/x.pdf"


def _counting_printer(calls):
    async def to_pdf(html: str) -> bytes:
        calls.append(html)
        return make_pdf(f"Asha Rao printed {len(calls)}")

    return to_pdf


def test_save_to_the_resumes_folder(db, tmp_path):
    base, posting = _setup(db)
    drafts = DraftStore(db)
    drafts.build(posting.id, base.id, APPROVED, now=NOW)
    with pytest.raises(DraftError, match="Wait for this version"):
        drafts.export(posting.id, "x", now=NOW)
    printed: list[str] = []
    root = tmp_path / "resumes"
    sync = DraftSync(
        db,
        _writer([]),
        _counting_printer(printed),
        today=lambda: TODAY,
        clock=lambda: NOW,
        export_dir=root,
    )
    asyncio.run(sync.run_once())

    drafts.export(posting.id, "", now=NOW)  # blank: "Role (Company)"
    assert drafts.get(posting.id).exporting
    assert asyncio.run(sync.run_once()).written == 1
    pdf = root / "1 - SDE-2 (Razorpay)" / "Asha_Rao_Resume.pdf"
    assert pdf.read_bytes().startswith(b"%PDF") and len(printed) == 1
    draft = drafts.get(posting.id)
    assert not draft.exporting and draft.exported_current
    assert draft.exported_to == str(pdf) and draft.exported_version == 1

    # A revision is a new version: the folder copy is behind until saved again,
    # into the same numbered folder (renamed when the name changed).
    drafts.revise(posting.id, "One page", now=NOW)
    asyncio.run(sync.run_once())
    assert not drafts.get(posting.id).exported_current
    drafts.export(posting.id, "SDE-2 Payments (Razorpay)", now=NOW)
    asyncio.run(sync.run_once())
    moved = root / "1 - SDE-2 Payments (Razorpay)" / "Asha_Rao_Resume.pdf"
    assert moved.exists() and not pdf.parent.exists()
    assert drafts.get(posting.id).exported_current

    # Once saved to My resumes, the folder gets that same PDF, not a new print.
    drafts.save(posting.id, "Razorpay", now=NOW)
    asyncio.run(sync.run_once())
    draft = drafts.get(posting.id)
    drafts.export(posting.id, "", now=NOW)  # blank keeps the last name
    before = len(printed)
    asyncio.run(sync.run_once())
    assert len(printed) == before
    assert moved.read_bytes() == Resumes(db).file(draft.saved_resume_id)[1]


def test_a_failed_folder_copy_shows_why_and_can_be_asked_again(db, tmp_path):
    base, posting = _setup(db)
    drafts = DraftStore(db)
    drafts.build(posting.id, base.id, APPROVED, now=NOW)
    asyncio.run(_sync(db, []).run_once())
    drafts.export(posting.id, "Razorpay", now=NOW)

    # No folder set (not the Mac): nothing is claimed; it waits.
    asyncio.run(_sync(db, []).run_once())
    assert drafts.get(posting.id).exporting

    blocked = tmp_path / "a-file"
    blocked.write_text("not a folder")
    broken = DraftSync(
        db,
        _writer([]),
        _printer,
        today=lambda: TODAY,
        clock=lambda: NOW,
        export_dir=blocked,
    )
    report = asyncio.run(broken.run_once())
    draft = drafts.get(posting.id)
    assert report.failed == 1 and not draft.exporting and draft.export_error
    assert not draft.exported_to and draft.state == READY  # the draft is untouched

    good = DraftSync(
        db,
        _writer([]),
        _printer,
        today=lambda: TODAY,
        clock=lambda: NOW,
        export_dir=tmp_path / "resumes",
    )
    drafts.export(posting.id, "Razorpay", now=NOW)
    asyncio.run(good.run_once())
    draft = drafts.get(posting.id)
    assert draft.exported_current and not draft.export_error


def test_a_folder_copy_is_claimed_once_and_a_newer_ask_still_waits(db):
    base, posting = _setup(db)
    drafts = DraftStore(db)
    drafts.build(posting.id, base.id, APPROVED, now=NOW)
    asyncio.run(_sync(db, []).run_once())
    drafts.export(posting.id, "A", now=NOW)
    ((claimed, asked_at),) = drafts.claim_exports(now=NOW)
    assert claimed == posting.id and drafts.claim_exports(now=NOW) == []
    assert drafts.claim_exports(now=NOW + timedelta(minutes=30)) != []  # stale

    drafts.export(posting.id, "B", now=NOW + timedelta(seconds=5))  # asked again
    drafts.exported(posting.id, asked_at, "~/resumes/1 - A/x.pdf", 1)
    draft = drafts.get(posting.id)
    assert draft.exported_to == "~/resumes/1 - A/x.pdf" and draft.exporting
    assert drafts.claim_exports(now=NOW + timedelta(minutes=31)) != []


def test_an_older_drafts_table_gains_the_folder_columns(db):
    from sqlalchemy import text

    from daily_agent.db import make_engine

    engine = make_engine(db)  # Postgres too, when the suite runs on it
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE resume_drafts (posting_id TEXT PRIMARY KEY,"
                " base_resume_id TEXT NOT NULL, approved TEXT NOT NULL,"
                " notes TEXT NOT NULL, doc TEXT NOT NULL, name TEXT NOT NULL,"
                " state TEXT NOT NULL, saved_resume_id TEXT NOT NULL,"
                " version INTEGER NOT NULL, requested_at TEXT NOT NULL,"
                " claimed_at TEXT, updated_at TEXT NOT NULL,"
                " attempts INTEGER NOT NULL, error TEXT NOT NULL)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO resume_drafts VALUES ('j1', 'r1', '{}', '', '', '',"
                " 'ready', '', 1, :at, NULL, :at, 0, '')"
            ),
            {"at": NOW.isoformat()},
        )
    draft = DraftStore(db).get("j1")
    assert (draft.tex, draft.exported_to, draft.exported_version) == ("", "", 0)
    assert not draft.exporting


def test_save_to_the_folder_on_the_page(db, tmp_path):
    base, posting = _setup(db)
    client = TestClient(create_app(db), follow_redirects=False)
    url = f"/jobs/{posting.id}/tailor"
    DraftStore(db).build(posting.id, base.id, APPROVED, now=NOW)
    assert "Save to my resumes folder" not in client.get(url).text  # no version yet
    assert client.post(url, data={"do": "export"}).status_code == 400
    asyncio.run(_sync(db, []).run_once())

    page = client.get(url).text
    assert "Save to my resumes folder" in page
    assert 'name="folder" maxlength="80" value="SDE-2 (Razorpay)"' in page
    res = client.post(url, data={"do": "export", "folder": "SDE-2 / Payments"})
    assert res.status_code == 303 and res.headers["location"] == url + "#draft"
    page = client.get(url).text
    assert "saving it to your resumes folder" in page
    assert 'http-equiv="refresh"' in page

    sync = DraftSync(
        db,
        _writer([]),
        _printer,
        today=lambda: TODAY,
        clock=lambda: NOW,
        export_dir=tmp_path / "resumes",
    )
    asyncio.run(sync.run_once())
    page = client.get(url).text
    assert "In your resumes folder" in page and "1 - SDE-2 Payments" in page
    assert "Asha_Rao_Resume.pdf" in page and 'http-equiv="refresh"' not in page
    assert "Save to the folder again" in page
