"""Find my outreach (#181). Offline: a fake connector and a fake finder."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest
from starlette.testclient import TestClient

from daily_agent.agents.outreach_finder import parse_picks
from daily_agent.feed.contact_import import JOB_WORDS, ChatRequests
from daily_agent.feed.job_search import JobSearch
from daily_agent.feed.messages import (
    FIND_OUTREACH,
    GMAIL,
    IN,
    OUT,
    WHATSAPP,
    ChatLine,
    ChatSummary,
    JobQueue,
    MessageStore,
)
from daily_agent.web.app import create_app

NOW = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)

CHATS = {
    "mom@c.us": ("Mom", "919800000001", False, ["Khana kha liya?", "Call me tonight"]),
    "fam@g.us": ("Family", "", True, ["Interview kaisa gaya?"]),  # a group
    "priya@c.us": (
        "+91 98111 22233",
        "919811122233",
        False,
        [
            "Hi Priya, Rahul's brother here. Could you refer me for the backend role at Swiggy?"
        ],
    ),
    "ankit@c.us": ("Ankit", "919876543210", False, ["Referral done!"]),  # already known
    "t-recruiter": (
        "Neha (Zepto)",
        "neha@zepto.com",
        False,
        ["Thanks for applying, can we schedule the first round?"],
    ),
}


class Fake:
    def __init__(self, channel):
        self.channel = channel

    async def recent_chats(self, *, since):
        return [
            ChatSummary(
                self.channel, cid, name, handle, group, NOW - timedelta(hours=i), False
            )
            for i, (cid, (name, handle, group, _)) in enumerate(CHATS.items())
            if (self.channel == GMAIL) == ("@" in handle)
        ]

    async def read_chat(self, chat_id, *, limit=15):
        name, _, _, texts = CHATS[chat_id]
        return name, [
            ChatLine(OUT if t.startswith("Hi") else IN, "", t, NOW) for t in texts
        ]


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "out.db")
    ankit = JobSearch(path).save_person({"name": "Ankit"})
    MessageStore(path).set_handles(ankit.id, {"whatsapp": "9876543210"})
    return path


def test_only_unknown_work_chats_reach_claude_and_come_back_as_people(db):
    sent = []

    async def find(request):
        sent.append(request)
        refs = {c["name"]: c["ref"] for c in request.chats}
        return "Two outreach chats.", [
            {
                "ref": refs["+91 98111 22233"],
                "name": "Priya",
                "company": "Swiggy",
                "role": "Backend",
                "status": "you asked for a referral, no reply yet",
                "note": "Rahul's friend",
                "follow_up_on": "2026-12-04",
            },
            {
                "ref": refs["Neha (Zepto)"],
                "name": "Neha",
                "company": "Zepto",
                "role": "Recruiter",
                "status": "wants to schedule round 1",
                "note": "",
                "follow_up_on": "",
            },
            {
                "ref": "nope",
                "name": "Ghost",
                "company": "",
                "role": "",
                "status": "",
                "note": "",
                "follow_up_on": "",
            },
        ]

    async def extract(request):
        raise AssertionError

    requests = ChatRequests(
        db,
        extract=extract,
        find=find,
        today=lambda: date(2026, 12, 1),
        clock=lambda: NOW,
    )
    job = requests.queue.ask(FIND_OUTREACH, {"days": 30}, now=NOW)
    assert asyncio.run(requests.run([Fake(WHATSAPP), Fake(GMAIL)])) == []
    (request,) = sent
    assert sorted(c["name"] for c in request.chats) == [
        "+91 98111 22233",
        "Neha (Zepto)",
    ]  # not Mom, the group or Ankit
    result = requests.queue.get(job.id).result
    assert result["summary"].startswith(
        "Looked at 3 recent chats not in your list; 2 mentioned work, 2 look like"
    )
    priya, neha = result["candidates"]
    assert (priya["phone"], priya["channel"], priya["status"]) == (
        "919811122233",
        WHATSAPP,
        "you asked for a referral, no reply yet",
    )
    assert (neha["email"], neha["phone"]) == ("neha@zepto.com", "")


def test_job_words():
    assert JOB_WORDS.search("Can you refer me?") and JOB_WORDS.search("what's the CTC")
    assert not JOB_WORDS.search("Khana kha liya? Call me tonight")
    assert not JOB_WORDS.search("Rolex watch")  # whole words only


def test_picks_parse():
    summary, picks = parse_picks(
        {
            "summary": "x",
            "picks": [{"ref": "c1", "name": " Priya "}, {"name": "no ref"}],
        }
    )
    assert picks == [
        {
            "ref": "c1",
            "name": "Priya",
            "company": "",
            "role": "",
            "status": "",
            "note": "",
            "follow_up_on": "",
        }
    ]


def test_the_button_asks_the_mac(db):
    client = TestClient(create_app(db), follow_redirects=False)
    assert "Find my outreach" in client.get("/messages").text
    res = client.post("/messages/outreach", data={"days": "30"})
    page = client.get(res.headers["location"]).text
    assert "Looking through your recent chats" in page
    (job,) = JobQueue(db).claim(now=datetime.now(timezone.utc))
    assert job.params == {"days": 30}
    assert client.post("/messages/outreach", data={"days": "7"}).status_code == 400
