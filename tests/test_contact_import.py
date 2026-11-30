"""Import people from a chat (#180). Offline: fake connectors and a fake
extractor stand in for WhatsApp, Gmail and Claude; tmp_path SQLite."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from starlette.testclient import TestClient

from daily_agent.agents.contact_extractor import (
    Candidate,
    parse_candidates,
    render_request,
    ExtractRequest,
)
from daily_agent.feed.contact_import import ChatRequests, add_people
from daily_agent.feed.job_search import WISHLIST, JobSearch
from daily_agent.feed.messages import (
    IMPORT_CHAT,
    IN,
    LIST_CHATS,
    OUT,
    WHATSAPP,
    ChatLine,
    ChatSummary,
    JobQueue,
    MessageStore,
    parse_vcard,
)
from daily_agent.sources.whatsapp import WhatsApp
from daily_agent.web.app import create_app

NOW = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)
CARD = "BEGIN:VCARD\nVERSION:3.0\nFN:Ankit Sharma\nORG:Blinkit;\nTITLE:SDE-3\nitem1.TEL;waid=919876543210:+91 98765 43210\nEND:VCARD"


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "imp.db")


def test_contact_cards_parse():
    card = parse_vcard(CARD)
    assert (card.name, card.phones, card.org, card.title) == (
        "Ankit Sharma",
        ("919876543210",),
        "Blinkit",
        "SDE-3",
    )
    assert (
        parse_vcard("BEGIN:VCARD\nN:Rao;Priya;;;\nEMAIL:Priya@x.com\nEND:VCARD").name
        == "Priya Rao"
    )
    assert parse_vcard("BEGIN:VCARD\nTEL:123\nEND:VCARD") is None


def test_the_queue_hands_each_request_to_one_runner(db):
    queue = JobQueue(db)
    job = queue.ask(LIST_CHATS, {"days": 30}, now=NOW)
    assert queue.latest(LIST_CHATS).id == job.id and job.waiting
    (claimed,) = queue.claim(now=NOW)
    assert claimed.params == {"days": 30} and queue.claim(now=NOW) == []
    queue.finish(job.id, {"chats": []}, now=NOW)
    assert queue.get(job.id).result == {"chats": []} and not queue.get(job.id).waiting
    old = queue.ask(LIST_CHATS, {}, now=NOW - timedelta(days=3))
    queue.ask(LIST_CHATS, {}, now=NOW)  # asking clears old requests
    assert queue.get(old.id) is None


class FakeWhatsApp:
    channel = WHATSAPP

    async def recent_chats(self, *, since):
        return [
            ChatSummary(
                WHATSAPP,
                "919811111111@c.us",
                "Rahul (brother)",
                "919811111111",
                False,
                NOW,
                False,
                "contacts for you",
            ),
            ChatSummary(
                WHATSAPP,
                "919876543210@c.us",
                "Ankit",
                "919876543210",
                False,
                NOW - timedelta(days=1),
                True,
                "thanks!",
            ),
        ]

    async def read_chat(self, chat_id, *, limit=120):
        assert chat_id == "919811111111@c.us"
        return "Rahul (brother)", [
            ChatLine(
                IN,
                "Rahul (brother)",
                "Talk to these two, Riya at Swiggy can refer you",
                NOW,
            ),
            ChatLine(IN, "Rahul (brother)", "", NOW, vcards=(CARD,)),
            ChatLine(OUT, "me", "thanks bhai", NOW),
        ]


def test_the_mac_lists_chats_and_reads_one_for_people(db):
    mail = MessageStore(db)
    ankit = JobSearch(db).save_person({"name": "Ankit"})
    mail.set_handles(ankit.id, {"whatsapp": "9876543210"})
    seen = []

    async def extract(request):
        seen.append(request)
        return "Two contacts.", [
            Candidate("Riya", company="Swiggy", note="From Rahul: can refer")
        ]

    requests = ChatRequests(
        db, extract=extract, today=lambda: date(2026, 12, 1), clock=lambda: NOW
    )
    queue = requests.queue
    listing = queue.ask(LIST_CHATS, {"days": 30}, now=NOW)
    reading = queue.ask(
        IMPORT_CHAT,
        {
            "channel": WHATSAPP,
            "chat_id": "919811111111@c.us",
            "name": "Rahul (brother)",
        },
        now=NOW,
    )
    missing = queue.ask(IMPORT_CHAT, {"channel": "gmail", "chat_id": "t1"}, now=NOW)
    errors = asyncio.run(requests.run([FakeWhatsApp()]))

    chats = queue.get(listing.id).result["chats"]
    assert [(c["name"], c["known"]) for c in chats] == [
        ("Rahul (brother)", False),
        ("Ankit", True),
    ]
    result = queue.get(reading.id).result
    assert (
        result["summary"] == "Two contacts."
        and result["candidates"][0]["company"] == "Swiggy"
    )
    (request,) = seen
    assert request.cards[0]["name"] == "Ankit Sharma"
    assert request.cards[0]["phones"] == ("919876543210",)
    assert [line["text"] for line in request.lines] == [
        "Talk to these two, Riya at Swiggy can refer you",
        "thanks bhai",
    ]
    assert request.known["people"][0]["whatsapp"] == "919876543210"
    assert queue.get(missing.id).state == "failed" and errors == [
        "import: Email isn't connected on the Mac"
    ]


def test_reviewed_people_are_added_with_companies_and_handles(db):
    jobs, mail = JobSearch(db), MessageStore(db)
    blinkit = jobs.save_company({"name": "Blinkit"})
    ankit = jobs.save_person({"name": "Ankit S"})
    mail.set_handles(ankit.id, {"gmail": "ankit@x.com"})
    mail.set_handles("ghost", {})
    added, problems = add_people(
        jobs,
        mail,
        [
            {
                "name": "Riya Rao",
                "phone": "9811122233",
                "company": "Swiggy",
                "role": "EM",
                "note": "can refer",
                "follow_up_on": "2026-12-03",
            },
            {
                "name": "Ankit Sharma",
                "email": "Ankit@x.com",
                "phone": "919876543210",
                "company": "blinkit",
                "role": "SDE-3",
                "note": "From Rahul",
            },
            {"name": "Bad", "phone": "12"},
        ],
    )
    assert added == ["Added Riya Rao (Swiggy)", "Updated Ankit S (Blinkit)"]
    assert problems == ["Bad: '12' isn't a phone number with a country code."]
    swiggy = next(c for c in jobs.companies() if c.name == "Swiggy")
    assert swiggy.stage == WISHLIST
    riya = next(p for p in jobs.people() if p.name == "Riya Rao")
    assert (riya.title, riya.follow_up_on, riya.follow_up_note) == (
        "EM",
        "2026-12-03",
        "Reach out",
    )
    assert mail.handles(riya.id) == {"whatsapp": "919811122233"}
    merged = jobs.person(ankit.id)
    assert (
        merged.company_id == blinkit.id
        and merged.title == "SDE-3"
        and "From Rahul" in merged.notes
    )
    assert mail.handles(ankit.id) == {
        "gmail": "ankit@x.com",
        "whatsapp": "919876543210",
    }


def test_claudes_reply_parses():
    summary, found = parse_candidates(
        {
            "summary": "One.",
            "candidates": [
                {
                    "name": " Riya ",
                    "phone": "91981",
                    "email": "",
                    "linkedin": "",
                    "company": "Swiggy",
                    "role": "",
                    "note": "",
                    "follow_up_on": "",
                    "known_as": "",
                },
                {"name": ""},
            ],
        }
    )
    assert summary == "One." and [c.name for c in found] == ["Riya"]
    payload = json.loads(
        render_request(
            ExtractRequest(
                "Rahul",
                "WhatsApp",
                [{"who": "Rahul", "text": "x" * 5000, "at": "2026-12-01"}],
            )
        )
    )
    assert len(payload["messages"][0]["text"]) == 1500


def test_whatsapp_lists_and_reads_chats_through_the_daemon():
    def handler(request):
        body = json.loads(request.content or b"{}")
        if request.url.path == "/chats":
            assert body["since"] == int(NOW.timestamp() * 1000)
            return httpx.Response(
                200,
                json={
                    "chats": [
                        {
                            "id": "9198@c.us",
                            "number": "9198",
                            "name": "Rahul",
                            "isGroup": False,
                            "timestamp": 1764567600,
                            "lastFromMe": False,
                            "preview": "hi",
                        },
                        {
                            "id": "123@g.us",
                            "number": "",
                            "name": "Family",
                            "isGroup": True,
                            "timestamp": 1764567000,
                            "lastFromMe": True,
                            "preview": "dinner",
                        },
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "name": "Rahul",
                "messages": [
                    {
                        "id": "a",
                        "fromMe": False,
                        "author": "",
                        "body": "",
                        "vcards": [CARD],
                        "timestamp": 1764567600,
                    },
                    {
                        "id": "b",
                        "fromMe": True,
                        "author": "",
                        "body": "thanks",
                        "vcards": [],
                        "timestamp": 1764567700,
                    },
                ],
            },
        )

    wa = WhatsApp("tok", transport=httpx.MockTransport(handler))
    chats = asyncio.run(wa.recent_chats(since=NOW))
    assert [(c.name, c.handle, c.is_group) for c in chats] == [
        ("Rahul", "9198", False),
        ("Family", "", True),
    ]
    name, lines = asyncio.run(wa.read_chat("9198@c.us"))
    assert (
        name == "Rahul"
        and lines[0].vcards == (CARD,)
        and (lines[1].direction, lines[1].author) == (OUT, "me")
    )


def test_the_import_pages(db):
    client = TestClient(create_app(db), follow_redirects=False)
    page = client.get("/messages/import").text
    assert "Load my recent chats" in page
    assert client.post("/messages/import", data={"do": "list"}).status_code == 303
    assert "Getting your recent chats" in client.get("/messages/import").text
    queue = JobQueue(db)
    (job,) = queue.claim(now=datetime.now(timezone.utc))
    queue.finish(
        job.id,
        {
            "chats": [
                {
                    "channel": "whatsapp",
                    "id": "9198@c.us",
                    "name": "Rahul (brother)",
                    "handle": "9198",
                    "is_group": False,
                    "last_at": NOW.isoformat(),
                    "last_from_me": False,
                    "preview": "contacts",
                    "known": False,
                },
                {
                    "channel": "gmail",
                    "id": "t1",
                    "name": "Recruiter",
                    "handle": "r@x.com",
                    "is_group": False,
                    "last_at": NOW.isoformat(),
                    "last_from_me": True,
                    "preview": "SDE-2",
                    "known": True,
                },
            ],
            "problems": [],
        },
        now=NOW,
    )
    page = client.get("/messages/import").text
    assert "Rahul (brother)" in page and "in your list" in page
    assert "Recruiter" not in client.get("/messages/import?q=rahul").text
    res = client.post(
        "/messages/import",
        data={"channel": "whatsapp", "chat_id": "9198@c.us", "name": "Rahul (brother)"},
    )
    review = res.headers["location"]
    assert "Reading Rahul (brother)" in client.get(review).text
    job_id = review.rsplit("/", 1)[1]
    queue.finish(
        job_id,
        {
            "chat": "Rahul (brother)",
            "channel": "whatsapp",
            "summary": "Two contacts.",
            "candidates": [
                {
                    "name": "Riya",
                    "phone": "9811122233",
                    "email": "",
                    "linkedin": "",
                    "company": "Swiggy",
                    "role": "",
                    "note": "can refer",
                    "follow_up_on": "",
                    "known_as": "",
                    "channel": "",
                    "status": "",
                },
                {
                    "name": "Skip Me",
                    "phone": "",
                    "email": "",
                    "linkedin": "",
                    "company": "",
                    "role": "",
                    "note": "",
                    "follow_up_on": "",
                    "known_as": "",
                    "channel": "",
                    "status": "",
                },
            ],
        },
        now=NOW,
    )
    page = client.get(review).text
    assert "People in Rahul (brother)" in page and "Two contacts." in page
    done = client.post(
        review,
        data={
            "keep_0": "1",
            "name_0": "Riya Rao",
            "phone_0": "9811122233",
            "company_0": "Swiggy",
        },
    )
    assert "Added Riya Rao (Swiggy)" in done.text
    assert [p.name for p in JobSearch(db).people()] == ["Riya Rao"]
    assert (
        client.post(
            "/messages/import", data={"channel": "fax", "chat_id": "x"}
        ).status_code
        == 400
    )
    assert client.get("/messages/import/nope").status_code == 404
