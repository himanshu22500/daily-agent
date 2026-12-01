"""Follow-ups from the messages, both ways (#179). Offline: tmp_path SQLite
(or Postgres in CI); messages are stored as a connector would."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest
from starlette.testclient import TestClient

from daily_agent.feed.follow_ups import nudge_request, reconcile, waiting_on_reply
from daily_agent.feed.job_search import JobSearch
from daily_agent.feed.messages import (
    GMAIL,
    IN,
    OUT,
    WHATSAPP,
    Incoming,
    MessageStore,
    MessageSync,
)
from daily_agent.feed.prep_drill import agenda_text
from daily_agent.feed.prep_progress import local_zone
from daily_agent.web.app import create_app

IST = local_zone("Asia/Kolkata")
TODAY = date(2026, 12, 10)
NOON = datetime(2026, 12, 10, 6, 30, tzinfo=timezone.utc)  # 12:00 IST


def at(day: int, hour: int = 12) -> datetime:
    return datetime(2026, 12, day, hour, tzinfo=IST).astimezone(timezone.utc)


def msg(
    direction, day, *, channel=WHATSAPP, handle="919876543210", ext=None, text="hi"
):
    return Incoming(
        channel, handle, ext or f"{direction}{day}", handle, direction, text, at(day)
    )


@pytest.fixture
def setup(tmp_path):
    db = str(tmp_path / "fu.db")
    jobs, mail = JobSearch(db), MessageStore(db)
    return db, jobs, mail


def _person(jobs, mail, name="Priya", *, edited, **fields):
    person = jobs.save_person({"name": name, **fields}, now=edited)
    mail.set_handles(
        person.id,
        {"whatsapp": "9876543210"}
        if name == "Priya"
        else {"gmail": f"{name.lower()}@x.com"},
    )
    return person


def test_a_message_you_send_anywhere_ticks_the_follow_up(setup):
    _, jobs, mail = setup
    priya = _person(
        jobs, mail, follow_up_on="2026-12-09", follow_up_note="Ask status", edited=at(5)
    )
    mail.add([msg(OUT, 3), msg(IN, 4)], now=NOON)
    # Older than the follow-up: it only records the contact.
    assert reconcile(jobs, mail, zone=IST, today=TODAY) == [
        "Priya: last contacted 2026-12-03"
    ]
    assert jobs.person(priya.id).follow_up_on == "2026-12-09"
    mail.add([msg(OUT, 9, ext="nudge")], now=NOON)  # sent from the phone
    assert reconcile(jobs, mail, zone=IST, today=TODAY) == [
        "Priya: follow-up done (you wrote on 2026-12-09)"
    ]
    done = jobs.person(priya.id)
    assert (done.follow_up_on, done.last_contacted_on) == ("", "2026-12-09")
    assert reconcile(jobs, mail, zone=IST, today=TODAY) == []  # once


def test_messages_update_last_contacted_without_touching_a_later_follow_up(setup):
    _, jobs, mail = setup
    priya = _person(jobs, mail, follow_up_on="2026-12-20", edited=at(1))
    mail.add([msg(OUT, 5)], now=NOON)
    assert reconcile(jobs, mail, zone=IST, today=TODAY) == [
        "Priya: last contacted 2026-12-05"
    ]
    person = jobs.person(priya.id)
    assert (person.follow_up_on, person.last_contacted_on) == (
        "2026-12-20",
        "2026-12-05",
    )


def test_people_who_havent_replied_are_waiting(setup):
    _, jobs, mail = setup
    priya = _person(jobs, mail, edited=at(1))
    ankit = _person(jobs, mail, "Ankit", edited=at(1))
    mail.add([msg(IN, 2), msg(OUT, 3)], now=NOON)  # Priya: you wrote last, 7 days
    mail.add([msg(OUT, 8, channel=GMAIL, handle="ankit@x.com")], now=NOON)  # 2 days
    (w,) = waiting_on_reply(jobs, mail, zone=IST, today=TODAY)
    assert (w.person.id, w.days, w.since, w.channel_label) == (
        priya.id,
        7,
        date(2026, 12, 3),
        "WhatsApp",
    )
    assert len(waiting_on_reply(jobs, mail, zone=IST, today=TODAY, after_days=2)) == 2
    assert "Draft a short, friendly follow-up to Priya on WhatsApp" in nudge_request(w)
    mail.add([msg(IN, 9, ext="reply")], now=NOON)  # she replied
    assert waiting_on_reply(jobs, mail, zone=IST, today=TODAY) == []
    assert ankit  # still waiting at 2 days only


def test_the_sync_reconciles_after_each_pass(setup):
    db, jobs, mail = setup
    calls = []

    class Quiet:
        channel = WHATSAPP

        async def account(self):
            return "me"

        async def fetch(self, handles, *, since):
            return []

        async def send(self, out, *, reply_to):
            raise AssertionError

    sync = MessageSync(db, [Quiet()], after=lambda: calls.append(1))
    asyncio.run(sync.run_once())

    def broken():
        raise RuntimeError("db down")

    sync.after = broken
    report = asyncio.run(sync.run_once())
    assert calls == [1] and report.errors == ["follow-ups: db down"]


def test_waiting_shows_in_telegram_and_today(setup):
    db, jobs, mail = setup
    _person(jobs, mail, edited=datetime.now(timezone.utc) - timedelta(days=9))
    week_ago = datetime.now(timezone.utc) - timedelta(days=7)
    mail.add(
        [Incoming(WHATSAPP, "919876543210", "o1", "919876543210", OUT, "hi", week_ago)],
        now=NOON,
    )
    today = datetime.now(IST).date()
    waiting = waiting_on_reply(jobs, mail, zone=IST, today=today)
    assert "• No reply from Priya in 7 days (WhatsApp)" in agenda_text(
        jobs, today, waiting=waiting
    )
    page = TestClient(create_app(db, local_tz="Asia/Kolkata")).get("/").text
    assert "Waiting on a reply" in page and "Draft a nudge" in page
    assert "Draft a short, friendly follow-up to Priya on WhatsApp" in page


def test_a_silence_older_than_a_month_isnt_waiting(setup):
    _, jobs, mail = setup
    _person(jobs, mail, edited=at(1))
    mail.add(
        [
            Incoming(
                WHATSAPP,
                "919876543210",
                "old",
                "919876543210",
                OUT,
                "hi",
                at(1) - timedelta(days=300),
            )
        ],
        now=NOON,
    )
    assert waiting_on_reply(jobs, mail, zone=IST, today=TODAY) == []


def test_inactive_people_arent_waiting(setup):
    _, jobs, mail = setup
    priya = _person(jobs, mail, edited=at(1))
    mail.add([msg(OUT, 3)], now=NOON)
    assert len(waiting_on_reply(jobs, mail, zone=IST, today=TODAY)) == 1
    jobs.close_person(priya.id, TODAY, "rejected")
    assert waiting_on_reply(jobs, mail, zone=IST, today=TODAY) == []
