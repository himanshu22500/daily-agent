"""Messages with people in the job search, and Gmail (#174). Offline: Gmail
is an httpx.MockTransport; tmp_path SQLite (or Postgres in CI)."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from starlette.testclient import TestClient

from daily_agent.db_copy import STORE_MODULES
from daily_agent.feed.job_search import JobSearch
from daily_agent.feed.messages import (
    DRAFT,
    FAILED,
    GMAIL,
    IN,
    OUT,
    QUEUED,
    SENT,
    WHATSAPP,
    Incoming,
    MessageError,
    MessageStore,
    MessageSync,
    Sent,
    clean_handle,
)
from daily_agent.sources.gmail import (
    Gmail,
    consent_url,
    exchange_code,
    parse_message,
    without_quote,
)
from daily_agent.web.app import create_app

NOW = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "msg.db")


def _in(
    text="Hi",
    *,
    ext="m1",
    thread="t1",
    handle="ankit@x.com",
    at=NOW,
    direction=IN,
    subject="Blinkit role",
):
    return Incoming(
        GMAIL,
        thread,
        ext,
        handle,
        direction,
        text,
        at,
        subject=subject,
        ref=f"<{ext}@x>",
    )


@pytest.mark.parametrize(
    "channel, raw, clean",
    [
        (GMAIL, " Ankit@X.com ", "ankit@x.com"),
        (GMAIL, "mailto:a@b.co", "a@b.co"),
        (WHATSAPP, "+91 98765-43210", "919876543210"),
        (WHATSAPP, "9876543210", "919876543210"),
        ("linkedin", "https://www.linkedin.com/in/Ankit-S/?x=1", "ankit-s"),
        ("linkedin", "ankit-s", "ankit-s"),
        (GMAIL, "", ""),
    ],
)
def test_handles_are_cleaned(channel, raw, clean):
    assert clean_handle(channel, raw) == clean


@pytest.mark.parametrize(
    "channel, raw", [(GMAIL, "ankit"), (WHATSAPP, "123"), ("linkedin", "a b")]
)
def test_bad_handles_are_refused(channel, raw):
    with pytest.raises(MessageError):
        clean_handle(channel, raw)


def test_messages_land_in_threads_and_find_their_person(db):
    store = MessageStore(db)
    # A thread found before its person had a handle...
    assert store.add([_in("Hello", at=NOW - timedelta(hours=1))], now=NOW) == 1
    assert store.threads() == []  # nobody's yet
    store.set_handles("p1", {"gmail": "Ankit@x.com"})
    (thread,) = store.threads()
    assert (
        thread.person_id == "p1" and thread.unread and thread.subject == "Blinkit role"
    )
    # ...new messages come once, newest sets the preview.
    found = [
        _in("Hello", at=NOW - timedelta(hours=1)),
        _in("Following up", ext="m2", at=NOW),
    ]
    assert store.add(found, now=NOW) == 1
    assert [m.text for m in store.messages("p1")] == ["Hello", "Following up"]
    assert store.threads("p1")[0].last_snippet == "Following up"
    assert [t.person_id for t in store.unread()] == ["p1"]
    store.mark_read("p1")
    assert store.unread() == []
    with pytest.raises(MessageError, match="belongs to someone else"):
        store.set_handles("p2", {"gmail": "ankit@x.com"})
    store.forget_person("p1")
    assert store.threads() == [] and "messages" in STORE_MODULES


def test_replies_queue_with_the_right_subject_and_thread(db):
    store = MessageStore(db)
    with pytest.raises(MessageError, match="Add their Email first"):
        store.queue("p1", GMAIL, "hi", now=NOW)
    store.set_handles("p1", {"gmail": "ankit@x.com", "whatsapp": "9876543210"})
    with pytest.raises(MessageError, match="needs a subject"):
        store.queue("p1", GMAIL, "hi", now=NOW)
    first = store.queue("p1", GMAIL, "hi", subject="Referral", now=NOW)
    assert (first.to, first.thread_id, first.state) == ("ankit@x.com", "", QUEUED)
    store.add([_in()], now=NOW)
    reply = store.queue("p1", GMAIL, "thanks!", now=NOW)
    assert reply.subject == "Re: Blinkit role" and reply.thread_id == "gmail:t1"
    wa = store.queue("p1", WHATSAPP, "hey", now=NOW)
    assert wa.to == "919876543210" and wa.subject == ""
    with pytest.raises(MessageError):
        store.queue("p1", GMAIL, "  ", now=NOW)


def test_the_outbox_claims_sends_and_retries(db):
    store = MessageStore(db)
    store.set_handles("p1", {"gmail": "ankit@x.com"})
    out = store.queue("p1", GMAIL, "hi", subject="Hello", now=NOW)
    (claimed,) = store.claim_sends(GMAIL, now=NOW)
    assert claimed.id == out.id and store.claim_sends(GMAIL, now=NOW) == []
    store.send_failed(out.id, "boom")
    assert store.outgoing(out.id).state == QUEUED  # tried again
    for _ in range(2):
        store.claim_sends(GMAIL, now=NOW)
        store.send_failed(out.id, "boom")
    assert store.outgoing(out.id).state == FAILED
    store.edit_draft(out.id, send=True, text="hi again")
    (again,) = store.claim_sends(GMAIL, now=NOW)
    store.sent(again, Sent("t9", "m9", NOW, "<m9@x>"), author="me@x.com", now=NOW)
    assert store.outgoing(out.id).state == SENT
    (msg,) = store.messages("p1")
    assert (msg.direction, msg.text, msg.ref) == (OUT, "hi again", "<m9@x>")
    draft = store.queue("p1", GMAIL, "draft", subject="x", now=NOW, state=DRAFT)
    assert store.claim_sends(GMAIL, now=NOW) == []  # drafts wait for Send
    store.discard(draft.id)
    assert store.outbox("p1") == []


class FakeChannel:
    channel = GMAIL

    def __init__(self):
        self.sent, self.fetches = [], []

    async def account(self):
        return "me@x.com"

    async def fetch(self, handles, *, since):
        self.fetches.append((list(handles), since))
        return [_in("New reply", ext="r1", thread="t1")]

    async def send(self, out, *, reply_to):
        self.sent.append((out.text, reply_to.ref if reply_to else None))
        return Sent("t1", "s1", NOW)


def test_a_sync_sends_then_fetches_but_not_too_often(db):
    store = MessageStore(db)
    store.set_handles("p1", {"gmail": "ankit@x.com"})
    store.add([_in()], now=NOW)
    store.queue("p1", GMAIL, "thanks", now=NOW)
    clock = [NOW]
    fake = FakeChannel()
    sync = MessageSync(db, [fake], clock=lambda: clock[0])
    report = asyncio.run(sync.run_once())
    assert fake.sent == [("thanks", "<m1@x>")]
    assert fake.fetches == [(["ankit@x.com"], None)]
    assert report.written == 2  # one sent, one new
    clock[0] = NOW + timedelta(minutes=1)
    asyncio.run(sync.run_once())
    assert len(fake.fetches) == 1  # not again within 5 minutes
    clock[0] = NOW + timedelta(minutes=6)
    asyncio.run(sync.run_once())
    assert fake.fetches[-1][1] == NOW
    assert store.sync_state(GMAIL).account == "me@x.com"


def test_a_handle_added_later_gets_its_older_messages(db):
    """#188: a person added after the first sync must not only see messages
    newer than the channel's last sync."""
    store = MessageStore(db)
    store.set_handles("p1", {"gmail": "ankit@x.com"})
    clock = [NOW]
    fake = FakeChannel()
    sync = MessageSync(db, [fake], clock=lambda: clock[0])
    asyncio.run(sync.run_once())
    assert fake.fetches == [(["ankit@x.com"], None)]

    # A minute later (inside the 5-minute throttle) a second person is added:
    # their history is fetched on the very next pass, from the beginning.
    clock[0] = NOW + timedelta(minutes=1)
    store.set_handles("p2", {"gmail": "riya@x.com"})
    asyncio.run(sync.run_once())
    assert fake.fetches[-1] == (["riya@x.com"], None)
    assert len(fake.fetches) == 2

    # Only once: afterwards both are fetched together, since the last sync.
    clock[0] = NOW + timedelta(minutes=6)
    asyncio.run(sync.run_once())
    handles, since = fake.fetches[-1]
    assert (sorted(handles), since) == (["ankit@x.com", "riya@x.com"], NOW)
    assert len(fake.fetches) == 3

    # Removing a handle and adding it back fetches its history again.
    store.set_handles("p2", {})
    store.set_handles("p2", {"gmail": "riya@x.com"})
    clock[0] = NOW + timedelta(minutes=7)
    asyncio.run(sync.run_once())
    assert fake.fetches[-1] == (["riya@x.com"], None)


def test_a_failed_first_fetch_is_tried_again(db):
    store = MessageStore(db)
    store.set_handles("p1", {"gmail": "ankit@x.com"})
    fake = FakeChannel()
    fails = [True]
    real_fetch = fake.fetch

    async def flaky(handles, *, since):
        if fails[0]:
            raise RuntimeError("daemon down")
        return await real_fetch(handles, since=since)

    fake.fetch = flaky
    clock = [NOW]
    sync = MessageSync(db, [fake], clock=lambda: clock[0])
    report = asyncio.run(sync.run_once())
    assert report.errors and store.unfetched_handles(GMAIL) == ["ankit@x.com"]
    fails[0] = False
    clock[0] = NOW + timedelta(minutes=10)
    asyncio.run(sync.run_once())
    assert fake.fetches == [(["ankit@x.com"], None)]
    assert store.unfetched_handles(GMAIL) == []


# --- Gmail --------------------------------------------------------------------- #


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _raw(mid, frm, to, text, *, thread="t1", ms=1764567600000):
    return {
        "id": mid,
        "threadId": thread,
        "internalDate": str(ms),
        "snippet": "snip",
        "payload": {
            "headers": [
                {"name": "From", "value": frm},
                {"name": "To", "value": to},
                {"name": "Subject", "value": "SDE-2 at Blinkit"},
                {"name": "Message-ID", "value": f"<{mid}@mail>"},
            ],
            "mimeType": "multipart/alternative",
            "parts": [{"mimeType": "text/plain", "body": {"data": _b64(text)}}],
        },
    }


def test_a_reply_loses_its_quoted_part():
    text = "Sure, Friday works.\n\nOn Mon, 1 Dec 2026 at 10:00, Me <me@x.com> wrote:\n> old"
    assert without_quote(text) == "Sure, Friday works."
    assert without_quote("Line\n> quoted\nmore") == "Line\nmore"


def test_gmail_messages_parse_with_their_direction():
    handles = {"ankit@x.com"}
    inbound = parse_message(
        _raw("a", "Ankit <Ankit@x.com>", "me@x.com", "Hi there"),
        me="me@x.com",
        handles=handles,
    )
    assert (inbound.direction, inbound.handle, inbound.text, inbound.ref) == (
        IN,
        "ankit@x.com",
        "Hi there",
        "<a@mail>",
    )
    outbound = parse_message(
        _raw("b", "Me <me@x.com>", "ankit@x.com, z@y.com", "Thanks"),
        me="me@x.com",
        handles=handles,
    )
    assert (outbound.direction, outbound.handle) == (OUT, "ankit@x.com")
    assert (
        parse_message(
            _raw("c", "z@y.com", "me@x.com", "spam"), me="me@x.com", handles=handles
        )
        is None
    )


def test_gmail_reads_and_sends_through_the_api():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        url = str(request.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer tok"
        if url.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": "Me@x.com"})
        if "/messages?" in url:
            q = parse_qs(urlsplit(url).query)["q"][0]
            assert "from:ankit@x.com OR to:ankit@x.com" in q and "after:" in q
            return httpx.Response(200, json={"messages": [{"id": "a"}]})
        if url.endswith("/messages/send"):
            return httpx.Response(200, json={"id": "s1", "threadId": "t1"})
        return httpx.Response(200, json=_raw("a", "ankit@x.com", "me@x.com", "Hello!"))

    gmail = Gmail(
        "cid",
        "secret",
        "refresh",
        transport=httpx.MockTransport(handler),
        clock=lambda: NOW,
    )
    found = asyncio.run(gmail.fetch(["ankit@x.com"], since=None))
    assert [(m.text, m.direction) for m in found] == [("Hello!", IN)]
    token_calls = [c for c in calls if "oauth2" in str(c.url)]
    assert len(token_calls) == 1  # the access token is reused

    from daily_agent.feed.messages import Message, Outgoing

    out = Outgoing(
        "o1",
        "p1",
        GMAIL,
        "ankit@x.com",
        "gmail:t1",
        "Re: SDE-2",
        "Thanks!",
        QUEUED,
        NOW,
    )
    last = Message("gmail:a", "gmail:t1", GMAIL, IN, "", "Hello!", NOW, "<a@mail>")
    sent = asyncio.run(gmail.send(out, reply_to=last))
    assert (sent.thread_external_id, sent.external_id) == ("t1", "s1")
    body = json.loads(calls[-1].content)
    assert body["threadId"] == "t1"
    mail = message_from_bytes(base64.urlsafe_b64decode(body["raw"]))
    assert mail["To"] == "ankit@x.com" and mail["In-Reply-To"] == "<a@mail>"
    assert mail.get_payload().strip() == "Thanks!"


def test_connecting_gmail():
    url = consent_url("cid", "http://127.0.0.1:5555", "chal", "st")
    query = parse_qs(urlsplit(url).query)
    assert query["access_type"] == ["offline"] and query["code_challenge"] == ["chal"]
    assert "gmail.send" in query["scope"][0] and "gmail.readonly" in query["scope"][0]
    assert "gmail.modify" in query["scope"][0]  # finished job alerts to Trash

    def handler(request):
        form = parse_qs(request.content.decode())
        assert form["code_verifier"] == ["ver"] and form["grant_type"] == [
            "authorization_code"
        ]
        return httpx.Response(200, json={"refresh_token": "r1", "access_token": "a"})

    token = exchange_code(
        "cid",
        "s",
        "code",
        redirect_uri="http://x",
        verifier="ver",
        transport=httpx.MockTransport(handler),
    )
    assert token == "r1"


# --- pages ------------------------------------------------------------------------- #


def test_a_persons_page_saves_handles_and_sends(db):
    jobs, store = JobSearch(db), MessageStore(db)
    ankit = jobs.save_person({"name": "Ankit"})
    client = TestClient(create_app(db), follow_redirects=False)
    page = client.get(f"/people/{ankit.id}").text
    assert (
        "How to reach Ankit" in page and 'class="msg-compose"' not in page
    )  # no composer yet
    res = client.post(
        f"/people/{ankit.id}",
        data={"do": "handles", "gmail": "Ankit@x.com", "whatsapp": "9876543210"},
    )
    assert res.headers["location"] == f"/people/{ankit.id}#messages"
    assert store.handles(ankit.id) == {
        "gmail": "ankit@x.com",
        "whatsapp": "919876543210",
    }
    bad = client.post(
        f"/people/{ankit.id}", data={"do": "send", "channel": "gmail", "text": "hi"}
    )
    assert (
        bad.status_code == 400
        and "needs a subject" in bad.text
        and ">hi</textarea>" in bad.text
    )
    client.post(
        f"/people/{ankit.id}",
        data={"do": "send", "channel": "whatsapp", "text": "Hey Ankit"},
    )
    page = client.get(f"/people/{ankit.id}").text
    assert "Sending from your Mac" in page and "Hey Ankit" in page

    draft = store.queue(
        ankit.id, "gmail", "Thank you!", subject="Thanks", now=NOW, state=DRAFT
    )
    assert "Draft from the assistant" in client.get(f"/people/{ankit.id}").text
    client.post(
        f"/people/{ankit.id}",
        data={"do": "draft-send", "outbox": draft.id, "text": "Thank you so much!"},
    )
    assert (
        store.outgoing(draft.id).state == QUEUED
        and store.outgoing(draft.id).text == "Thank you so much!"
    )
    assert (
        client.post(
            f"/people/{ankit.id}", data={"do": "discard", "outbox": "nope"}
        ).status_code
        == 404
    )


def test_replies_show_in_messages_today_and_the_sidebar(db):
    jobs, store = JobSearch(db), MessageStore(db)
    ankit = jobs.save_person({"name": "Ankit"})
    store.set_handles(ankit.id, {"gmail": "ankit@x.com"})
    store.add([_in("Can you do Friday?")], now=NOW)
    client = TestClient(create_app(db))
    inbox = client.get("/messages").text
    assert (
        "Ankit" in inbox
        and "Can you do Friday?" in inbox
        and "Email: not connected" in inbox
    )
    assert 'class="side-badge">1<' in inbox
    assert "Replies" in client.get("/").text
    client.get(f"/people/{ankit.id}")  # reading it marks it read
    assert 'class="side-badge"' not in client.get("/messages").text


def test_the_assistant_drafts_and_undo_discards(db):
    from daily_agent.agents.assistant_agent import Action
    from daily_agent.feed.assistant import Applier, AssistantStore, job_state, undo

    jobs, store = JobSearch(db), MessageStore(db)
    ankit = jobs.save_person({"name": "Ankit"})
    store.set_handles(ankit.id, {"gmail": "ankit@x.com"})
    assert job_state(jobs, store)["people"][0]["reach"] == ["gmail"]
    applier = Applier(jobs, NOW.date(), store)
    applier.apply(
        [
            Action(
                "draft_message",
                ankit.id,
                fields={
                    "channel": "gmail",
                    "text": "Thanks for the referral!",
                    "subject": "Thank you",
                },
            ),
            Action(
                "draft_message", ankit.id, fields={"channel": "whatsapp", "text": "hi"}
            ),
        ]
    )
    assert [c.label for c in applier.changes] == [
        "Drafted Email to Ankit (review and send on their page)"
    ]
    assert applier.problems == [
        "draft message: Add their WhatsApp first (Edit → WhatsApp)."
    ]
    (draft,) = store.outbox(ankit.id)
    assert draft.state == DRAFT and draft.subject == "Thank you"
    turns = AssistantStore(db)
    turn = turns.say("draft it", now=NOW)
    turns.record(turn.id, "Drafted.", applier.changes, now=NOW)
    undo(turns, jobs, turn.id, 0, store)
    assert store.outbox(ankit.id) == []


def test_unread_threads_sit_on_top_with_a_dot(db):
    jobs, store = JobSearch(db), MessageStore(db)
    ankit = jobs.save_person({"name": "Ankit"})
    priya = jobs.save_person({"name": "Priya"})
    store.set_handles(ankit.id, {"gmail": "ankit@x.com"})
    store.set_handles(priya.id, {"gmail": "priya@x.com"})
    # Ankit's reply is older than the note you sent Priya, so by date alone it
    # would sit below hers and the sidebar badge would point at nothing visible.
    store.add([_in("Can you do Friday?", at=NOW - timedelta(days=10))], now=NOW)
    store.add(
        [
            _in(
                "Following up",
                ext="m2",
                thread="t2",
                handle="priya@x.com",
                direction=OUT,
            )
        ],
        now=NOW,
    )
    client = TestClient(create_app(db))
    page = client.get("/messages").text
    assert "Unread <span" in page and page.count('class="unread-dot"') == 1
    assert page.index("Can you do Friday?") < page.index("Everything else")
    assert page.index("Everything else") < page.index("Following up")
    client.get(f"/people/{ankit.id}")  # reading it clears the section
    page = client.get("/messages").text
    assert "unread-dot" not in page and "Everything else" not in page
    assert "Can you do Friday?" in page and "Following up" in page


@pytest.mark.parametrize(
    "stored, shown",
    [
        ("919876543210", "+91 98765 43210"),
        ("14155550123", "+14155550123"),
        ("", ""),
    ],
)
def test_stored_phones_show_with_a_plus_and_country_code(stored, shown):
    from daily_agent.feed.messages import show_phone

    assert show_phone(stored) == shown
    if stored:  # what's shown saves back as the same handle
        assert clean_handle(WHATSAPP, shown) == stored


def test_handles_become_links():
    from daily_agent.feed.messages import handle_link

    assert handle_link(WHATSAPP, "919876543210") == "https://wa.me/919876543210"
    assert handle_link(GMAIL, "a@b.co") == "mailto:a@b.co"
    assert handle_link("linkedin", "ankit-s") == "https://www.linkedin.com/in/ankit-s/"
    assert handle_link(WHATSAPP, "") == ""


def test_all_handles_are_grouped_by_person(db):
    store = MessageStore(db)
    store.set_handles("p1", {WHATSAPP: "9876543210", GMAIL: "a@b.co"})
    store.set_handles("p2", {"linkedin": "ankit-s"})
    assert store.all_handles() == {
        "p1": {WHATSAPP: "919876543210", GMAIL: "a@b.co"},
        "p2": {"linkedin": "ankit-s"},
    }
