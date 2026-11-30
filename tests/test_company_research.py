"""Company research and AI outreach drafts (#187). Offline: a fake
researcher stands in for Claude with web search."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone

import pytest
from starlette.testclient import TestClient

from daily_agent.agents.assistant_agent import Action
from daily_agent.agents.claude_code import ClaudeCodeError, build_args
from daily_agent.agents.company_researcher import parse_research
from daily_agent.db_copy import STORE_MODULES
from daily_agent.feed.assistant import Applier, AssistantStore, job_state
from daily_agent.feed.company_research import ResearchStore, ResearchSync
from daily_agent.feed.job_search import JobSearch
from daily_agent.feed.messages import MessageStore
from daily_agent.feed.questions import QuestionSync
from daily_agent.feed.resume import Resumes
from daily_agent.web.app import create_app

from test_resume import make_pdf

NOW = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)
BRIEF = {
    "overview": "Blinkit delivers groceries in ~10 minutes; owned by Eternal.",
    "products": "",
    "size_and_funding": "Part of Eternal (listed).",
    "tech_stack": "Go, Python, Postgres, Kafka.",
    "engineering_culture": "",
    "interview_process": "DSA, LLD, system design, HM.",
    "recent_news": "",
    "why_you_fit": "Your Postgres and Node.js work maps to their order services.",
    "questions_to_ask": "",
    "sources": [{"title": "Wikipedia", "url": "https://en.wikipedia.org/wiki/Blinkit"}],
}


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "res.db")


def test_research_may_use_web_tools_and_nothing_else():
    plain = build_args(
        "claude", model="claude-code:opus", system_prompt="x", json_schema=None
    )
    assert plain[plain.index("--tools") + 1] == "" and "--allowedTools" not in plain
    web = build_args(
        "claude",
        model="claude-code:opus",
        system_prompt="x",
        json_schema=None,
        tools=("WebSearch", "WebFetch"),
    )
    assert web[web.index("--tools") + 1] == "WebSearch,WebFetch"
    assert web[web.index("--allowedTools") + 1] == "WebSearch,WebFetch"


def test_a_brief_keeps_only_real_links():
    brief = parse_research(
        {
            **BRIEF,
            "sources": [
                {"title": "", "url": "https://a.example"},
                {"title": "x", "url": "javascript:alert(1)"},
            ],
        }
    )
    assert brief["sources"] == [
        {"title": "https://a.example", "url": "https://a.example"}
    ]
    with pytest.raises(ClaudeCodeError):
        parse_research({"overview": " "})


def test_research_is_asked_once_done_on_the_mac_and_refreshed(db):
    jobs = JobSearch(db)
    blinkit = jobs.save_company(
        {"name": "Blinkit", "role": "SDE-2", "link": "https://blinkit.com/careers"}
    )
    Resumes(db).upload("cv.pdf", make_pdf("Backend Engineer Node.js Postgres"))
    asked = []

    async def researcher(request):
        asked.append(request)
        return BRIEF

    sync = ResearchSync(
        db, researcher, today=lambda: date(2026, 12, 1), clock=lambda: NOW
    )
    store = sync.store
    store.request(blinkit.id, now=NOW)
    store.request(blinkit.id, now=NOW)  # still pending: no second request
    assert store.get(blinkit.id).waiting
    report = asyncio.run(sync.run_once())
    assert report.written == 1 and len(asked) == 1
    assert (asked[0].company, asked[0].role) == ("Blinkit", "SDE-2")
    assert "Backend Engineer" in asked[0].resume
    done = store.get(blinkit.id)
    assert done.state == "done" and done.brief["tech_stack"].startswith("Go")
    store.request(blinkit.id, now=NOW)  # refresh: the old brief stays meanwhile
    assert store.get(blinkit.id).waiting and store.get(blinkit.id).brief == done.brief
    assert "company_research" in STORE_MODULES


def test_failures_and_deleted_companies_show_on_the_page(db):
    jobs = JobSearch(db)
    zepto = jobs.save_company({"name": "Zepto"})
    gone = jobs.save_company({"name": "Gone"})

    async def researcher(request):
        raise RuntimeError("claude -p exited 1\nlimit")

    sync = ResearchSync(
        db, researcher, today=lambda: date(2026, 12, 1), clock=lambda: NOW
    )
    sync.store.request(zepto.id, now=NOW)
    sync.store.request(gone.id, now=NOW)
    jobs.delete_company(gone.id)
    asyncio.run(sync.run_once())
    assert sync.store.get(zepto.id).error == "claude -p exited 1"
    assert sync.store.get(gone.id).error == "the company was deleted"


def test_the_ask_loop_does_the_research(db):
    company = JobSearch(db).save_company({"name": "Blinkit"})

    async def researcher(request):
        return BRIEF

    async def answer(request):
        return "x"

    sync = ResearchSync(db, researcher, today=lambda: date(2026, 12, 1))
    sync.store.request(company.id, now=NOW)
    asyncio.run(QuestionSync(db, answer, research=sync).run_once())
    assert sync.store.get(company.id).state == "done"


def test_the_assistant_asks_for_research_and_reads_it(db):
    jobs, mail = JobSearch(db), MessageStore(db)
    blinkit = jobs.save_company({"name": "Blinkit"})
    applier = Applier(jobs, NOW.date(), mail)
    applier.apply([Action("research_company", blinkit.id)])
    (change,) = applier.changes
    assert change.kind == "research" and "Researching Blinkit" in change.label
    store = ResearchStore(db)
    assert store.get(blinkit.id).waiting
    store.finish(blinkit.id, BRIEF, now=NOW)
    state = job_state(jobs, mail, "", store.briefs())
    assert state["companies"][0]["research"]["why_you_fit"].startswith("Your Postgres")


def test_the_company_page_researches_and_shows_the_brief(db):
    blinkit = JobSearch(db).save_company({"name": "Blinkit"})
    client = TestClient(create_app(db), follow_redirects=False)
    page = client.get(f"/companies/{blinkit.id}").text
    assert "Research Blinkit" in page and "Don't know much about Blinkit?" in page
    res = client.post(f"/companies/{blinkit.id}", data={"do": "research"})
    assert res.headers["location"].endswith("#research")
    assert (
        "Searching the web on your Mac" in client.get(f"/companies/{blinkit.id}").text
    )
    ResearchStore(db).finish(blinkit.id, BRIEF, now=NOW)
    page = client.get(f"/companies/{blinkit.id}").text
    assert "Go, Python, Postgres, Kafka." in page and "Why you fit" in page
    assert (
        'href="https://en.wikipedia.org/wiki/Blinkit"' in page and ">Refresh<" in page
    )


def test_draft_outreach_asks_the_assistant_with_context(db):
    jobs, mail = JobSearch(db), MessageStore(db)
    blinkit = jobs.save_company({"name": "Blinkit"})
    ankit = jobs.save_person({"name": "Ankit", "company_id": blinkit.id})
    mail.set_handles(ankit.id, {"gmail": "ankit@x.com"})
    Resumes(db).upload("cv.pdf", make_pdf("Backend"))
    client = TestClient(create_app(db), follow_redirects=False)
    assert "Draft outreach with AI" in client.get(f"/people/{ankit.id}").text
    res = client.post(
        f"/people/{ankit.id}",
        data={
            "do": "draft-outreach",
            "purpose": "referral",
            "channel": "gmail",
            "attach": "1",
            "notes": "the SDE-2 backend opening",
        },
    )
    assert res.headers["location"] == "/assistant#latest"
    (turn,) = AssistantStore(db).recent()
    assert turn.text == (
        "Draft a message to Ankit (Blinkit) on Email, asking them for a referral. "
        "Use my resume and the research on Blinkit. Attach my resume. "
        "Also: the SDE-2 backend opening"
    )
