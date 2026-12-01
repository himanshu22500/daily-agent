"""The in-app assistant (#173). Offline: a fake agent stands in for Claude;
tmp_path SQLite (or Postgres in CI)."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timezone

import pytest
from starlette.testclient import TestClient

from daily_agent.agents.assistant_agent import (
    SCHEMA,
    Action,
    AgentReply,
    AgentRequest,
    parse_reply,
    render_request,
)
from daily_agent.db_copy import STORE_MODULES
from daily_agent.feed.assistant import (
    Applier,
    AssistantError,
    AssistantStore,
    AssistantSync,
    job_state,
    undo,
)
from daily_agent.feed.job_search import APPLIED, INTERVIEWING, JobSearch
from daily_agent.feed.questions import QuestionSync
from daily_agent.web.app import create_app

TODAY = date(2026, 12, 1)
NOW = datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "ai.db")


def test_a_reply_parses_and_drops_unknown_ops():
    reply = parse_reply(
        {
            "reply": " Done. ",
            "actions": [
                {
                    "op": "add_company",
                    "target_id": "",
                    "company_id": "",
                    "fields": [{"name": "name", "value": "Blinkit"}],
                },
                {
                    "op": "launch_rockets",
                    "target_id": "",
                    "company_id": "",
                    "fields": [],
                },
            ],
        }
    )
    assert reply.reply == "Done."
    assert reply.actions == [Action("add_company", fields={"name": "Blinkit"})]
    payload = json.loads(
        render_request(
            AgentRequest("hi", "2026-12-01", {"companies": []}, [("a", "b")])
        )
    )
    assert payload["conversation"] == [{"reader": "a", "assistant": "b"}]
    assert SCHEMA["required"] == ["reply", "actions"]


def test_one_message_can_add_a_company_its_round_and_a_person(db):
    jobs = JobSearch(db)
    applier = Applier(jobs, TODAY)
    applier.apply(
        [
            Action(
                "add_company",
                fields={"name": "Blinkit", "role": "SDE-2", "stage": INTERVIEWING},
            ),
            Action(
                "add_round",
                company_id="$0",
                fields={"kind": "hiring-manager", "at": "2026-12-04T15:00"},
            ),
            Action(
                "add_person",
                company_id="$0",
                fields={
                    "name": "Ankit",
                    "title": "Referred me",
                    "follow_up_on": "2026-12-05",
                },
            ),
        ]
    )
    assert applier.problems == []
    assert [c.label for c in applier.changes] == [
        "Added company Blinkit (Interviewing)",
        "Blinkit: added Hiring manager on 2026-12-04 15:00",
        "Added Ankit at Blinkit, follow up 2026-12-05",
    ]
    (company,) = jobs.companies()
    assert jobs.people(company.id)[0].name == "Ankit"


def test_updates_merge_and_say_what_changed(db):
    jobs = JobSearch(db)
    company = jobs.save_company({"name": "Zepto", "role": "Backend", "stage": APPLIED})
    applier = Applier(jobs, TODAY)
    applier.apply(
        [
            Action(
                "update_company",
                company.id,
                fields={"stage": INTERVIEWING, "next_step": "Prep LLD"},
            )
        ]
    )
    assert [c.label for c in applier.changes] == [
        "Zepto: stage Applied → Interviewing, next step Prep LLD"
    ]
    updated = jobs.company(company.id)
    assert updated.role == "Backend" and updated.stage == INTERVIEWING  # merged
    applier.apply([Action("update_company", "nope", fields={"stage": "offer"})])
    applier.apply([Action("update_company", company.id, fields={"stage": "dreaming"})])
    assert applier.problems == [
        "update company: not found",
        "update company: Unknown stage.",
    ]


def test_every_kind_of_change_can_be_undone(db):
    jobs, store = JobSearch(db), AssistantStore(db)
    zepto = jobs.save_company({"name": "Zepto", "stage": APPLIED})
    jobs.save_round(zepto.id, {"kind": "dsa"})
    riya = jobs.save_person(
        {"name": "Riya", "follow_up_on": "2026-11-30", "company_id": zepto.id}
    )
    applier = Applier(jobs, TODAY)
    applier.apply(
        [
            Action("add_company", fields={"name": "Blinkit"}),
            Action("update_company", zepto.id, fields={"stage": "rejected"}),
            Action("follow_up_done", riya.id),
            Action("delete_company", zepto.id),
        ]
    )
    turn = store.say("do things", now=NOW)
    store.record(turn.id, "ok", applier.changes, now=NOW)
    for index in reversed(range(4)):
        undo(store, jobs, turn.id, index)
    assert [c.name for c in jobs.companies()] == ["Zepto"]  # Blinkit gone
    restored = jobs.company(zepto.id)
    assert restored.stage == APPLIED and len(jobs.rounds(zepto.id)) == 1
    person = jobs.person(riya.id)
    assert person.follow_up_on == "2026-11-30" and person.company_id == zepto.id
    assert all(c.undone for c in store.get(turn.id).changes)
    undo(store, jobs, turn.id, 0)  # twice is fine
    with pytest.raises(AssistantError):
        undo(store, jobs, turn.id, 9)


def test_the_mac_answers_with_state_and_history(db):
    jobs = JobSearch(db)
    blinkit = jobs.save_company({"name": "Blinkit"})
    seen: list[AgentRequest] = []

    async def agent(request):
        seen.append(request)
        if len(seen) == 1:
            return AgentReply(
                "Moved it.",
                [
                    Action(
                        "update_company", blinkit.id, fields={"stage": INTERVIEWING}
                    ),
                    Action("delete_person", "ghost"),
                ],
            )
        return AgentReply("You have 1 company.", [])

    sync = AssistantSync(db, agent, today=lambda: TODAY, clock=lambda: NOW)
    first = sync.store.say("Blinkit called me", now=NOW)
    asyncio.run(sync.run_once())
    second = sync.store.say("How many?", now=NOW.replace(minute=5))
    asyncio.run(sync.run_once())

    done = sync.store.get(first.id)
    assert (
        done.done and done.reply == "Moved it.\n\nCouldn't do: delete person: not found"
    )
    assert [c.label for c in done.changes] == ["Blinkit: stage Applied → Interviewing"]
    assert (
        seen[0].today == "2026-12-01"
        and seen[0].state["companies"][0]["name"] == "Blinkit"
    )
    assert seen[1].conversation == [("Blinkit called me", done.reply)]
    assert sync.store.get(second.id).reply == "You have 1 company."
    assert not sync.store.any_waiting()
    assert "assistant" in STORE_MODULES


def test_a_failing_agent_is_retried_later(db):
    async def agent(request):
        raise RuntimeError("claude -p exited 1\nusage limit")

    sync = AssistantSync(db, agent, today=lambda: TODAY, clock=lambda: NOW)
    turn = sync.store.say("hi", now=NOW)
    report = asyncio.run(sync.run_once())
    again = sync.store.get(turn.id)
    assert report.errors == ["assistant: claude -p exited 1"] and again.retrying


def test_the_ask_loop_runs_the_assistant(db):
    async def agent(request):
        return AgentReply("hello", [])

    async def answer(request):
        return "x"

    sync = AssistantSync(db, agent, today=lambda: TODAY, clock=lambda: NOW)
    sync.store.say("hi", now=NOW)
    report = asyncio.run(QuestionSync(db, answer, assistant=sync).run_once())
    assert report.written == 1


def test_the_state_leaves_out_empty_fields(db):
    jobs = JobSearch(db)
    company = jobs.save_company({"name": "Blinkit", "next_on": "2026-12-03"})
    jobs.save_round(company.id, {"kind": "dsa", "at": "2026-12-03T10:00"})
    state = job_state(jobs)
    (c,) = state["companies"]
    assert "role" not in c and c["next_on"] == "2026-12-03"
    assert (
        c["rounds"][0]["at"] == "2026-12-03T10:00"
        and "company_id" not in c["rounds"][0]
    )


# --- pages ----------------------------------------------------------------------- #


def test_the_assistant_page_takes_a_message_and_shows_it_waiting(db):
    client = TestClient(create_app(db), follow_redirects=False)
    page = client.get("/assistant").text
    assert (
        "Tell it what happened" in page
        and 'class="side-link on" href="/assistant"' in page
    )
    res = client.post("/assistant", data={"text": "Blinkit moved me to HM"})
    assert res.status_code == 303 and res.headers["location"] == "/assistant#latest"
    thread = client.get("/assistant?partial=1").text
    assert "Blinkit moved me to HM" in thread and "data-ai-poll" in thread
    assert "Waiting for your Mac" in thread and "<html" not in thread
    empty = client.post(
        "/assistant", data={"text": " "}, headers={"X-Requested-With": "fetch"}
    )
    assert empty.status_code == 400 and "Type something first." in empty.text
    cross = client.post(
        "/assistant", data={"text": "x"}, headers={"Origin": "https://evil.example"}
    )
    assert cross.status_code == 403
    # It's on Today and in the Today panel too.
    assert "data-ai-form" in client.get("/").text
    assert "Tell the assistant" in client.get("/companies").text


def test_undo_from_the_page(db):
    jobs, store = JobSearch(db), AssistantStore(db)
    applier = Applier(jobs, TODAY)
    applier.apply([Action("add_company", fields={"name": "Blinkit"})])
    turn = store.say("add Blinkit", now=NOW)
    store.record(turn.id, "Added.", applier.changes, now=NOW)
    client = TestClient(create_app(db), follow_redirects=False)
    assert "Added company Blinkit" in client.get("/assistant").text
    res = client.post(f"/assistant/{turn.id}/undo", data={"change": "0"})
    assert res.headers["location"] == f"/assistant#turn-{turn.id}"
    assert jobs.companies() == []
    assert "undone" in client.get("/assistant").text
    assert (
        client.post(f"/assistant/{turn.id}/undo", data={"change": "x"}).status_code
        == 400
    )
    assert client.post("/assistant/nope/undo", data={"change": "0"}).status_code == 404


def test_the_assistant_marks_a_rejection_inactive_and_undoes_it(db):
    jobs, store = JobSearch(db), AssistantStore(db)
    tanisha = jobs.save_person({"name": "Tanisha", "follow_up_on": "2026-12-03"})
    applier = Applier(jobs, TODAY)
    applier.apply([Action("close_person", tanisha.id, fields={"reason": "rejected"})])
    closed = jobs.person(tanisha.id)
    assert not closed.active and closed.closed_label == "Rejected"
    assert closed.follow_up_on == ""
    assert applier.changes[0].label == "Tanisha: inactive (Rejected)"
    turn = store.say("Tanisha sent a rejection", now=NOW)
    store.record(turn.id, "ok", applier.changes, now=NOW)
    undo(store, jobs, turn.id, 0)
    back = jobs.person(tanisha.id)
    assert back.active and back.follow_up_on == "2026-12-03"
    applier.apply([Action("close_person", tanisha.id, fields={"reason": "bored"})])
    assert applier.problems == ["close person: Unknown reason."]
