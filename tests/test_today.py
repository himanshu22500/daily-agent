"""Today and the app shell (#168). Offline: tmp_path SQLite (or Postgres in CI)."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

import pytest
from starlette.testclient import TestClient

from daily_agent.feed.code_practice import CodePractice, TestSet
from daily_agent.feed.dsa_check import Case
from daily_agent.feed.job_search import INTERVIEWING, JobSearch
from daily_agent.feed.prep_grades import GOT, GradeStore
from daily_agent.feed.prep_tracks import (
    CARD_TYPE,
    DESIGN,
    DESIGN_TYPE,
    DSA,
    PROBLEM_TYPE,
    RESUME,
    PrepItem,
    PrepItems,
    item_key,
)
from daily_agent.feed.today import build_today
from daily_agent.feed.web_feed import WebFeed
from daily_agent.web.app import _feed_url, create_app

NOW = datetime(2026, 11, 30, 4, 0, tzinfo=timezone.utc)
TODAY = date(2026, 11, 30)
OLD_DSA = item_key("dsa-daily", "old")
NEW_DSA = item_key("dsa-daily", "new")
DESIGN_KEY = item_key("design-daily", "rate")


@pytest.fixture
def db(tmp_path) -> str:
    path = str(tmp_path / "today.db")
    items = PrepItems(path)
    for key, title, when in (
        (OLD_DSA, "Old Problem", -1),
        (NEW_DSA, "Rider Batching", 0),
    ):
        items.put(
            "dsa-daily",
            "Daily DSA",
            [
                PrepItem(
                    key, PROBLEM_TYPE, title, "Do it.\n\n### Pattern\nHeap", ["heap"]
                )
            ],
            track=DSA,
            now=NOW + timedelta(days=when),
        )
    items.put(
        "design-daily",
        "Daily system design",
        [
            PrepItem(
                DESIGN_KEY,
                DESIGN_TYPE,
                "Design a rate limiter",
                "How?\n\n### Design\nX",
                [],
            )
        ],
        track=DESIGN,
        now=NOW,
    )
    items.put(
        "resume-x",
        "Resume",
        [
            PrepItem(item_key("resume-x", f"q{i}"), CARD_TYPE, f"Q{i}?", "A", [])
            for i in range(3)
        ],
        track=RESUME,
        now=NOW,
    )
    jobs = JobSearch(path)
    blinkit = jobs.save_company(
        {
            "name": "Blinkit",
            "stage": INTERVIEWING,
            "prep_tag": "blinkit",
            "role": "SDE-2",
        }
    )
    jobs.save_round(blinkit.id, {"kind": "design", "at": "2026-11-30T16:00"})
    jobs.save_round(blinkit.id, {"kind": "hiring-manager", "at": "2026-12-04T10:30"})
    jobs.save_company(
        {"name": "Zepto", "next_step": "Ping recruiter", "next_on": "2026-11-29"}
    )
    jobs.save_person(
        {"name": "Ankit", "follow_up_on": "2026-11-28", "follow_up_note": "Thank him"}
    )
    jobs.save_person({"name": "Later", "follow_up_on": "2026-12-09"})
    return path


def test_today_gathers_rounds_follow_ups_and_practice(db):
    practice = CodePractice(db)
    practice.put_tests(NEW_DSA, TestSet(entry="f", tests=[Case([1], 1)]))
    practice.save_attempt(NEW_DSA, "def f(x): return x")
    t = build_today(
        TODAY,
        jobs=JobSearch(db),
        feed=WebFeed(db),
        practice=practice,
        interview_on=date(2026, 12, 9),
    )
    assert [(a.company.name, a.round.kind) for a in t.rounds] == [
        ("Blinkit", "design"),
        ("Blinkit", "hiring-manager"),
    ]
    assert [p.name for p in t.follow_ups] == ["Ankit"]
    assert [c.name for c in t.next_steps] == ["Zepto"]
    assert t.to_do == 3  # Ankit, Zepto's next step, today's round
    assert t.dsa.key == NEW_DSA and t.dsa.title == "Rider Batching"  # the newest
    assert t.dsa.attempt.code == "def f(x): return x"
    assert t.design.key == DESIGN_KEY
    assert t.due == {"resume": 3, "dsa": 2, "design": 1, "cs": 0} and t.cards_due == 6
    assert t.pipeline == [
        ("applied", "Applied", 1),
        ("interviewing", "Interviewing", 1),
    ]
    assert t.days_left == 9


def test_cards_seen_and_not_due_yet_leave_the_count(db):
    feed = WebFeed(db)
    GradeStore(db).grade(NEW_DSA, GOT)  # back in a week
    assert feed.prep_due()["dsa"] == 1


@pytest.fixture
def client(db) -> TestClient:
    # The pages use the real date: give Blinkit a round that's always ahead,
    # or "Coming up" empties once the fixture's fixed dates pass.
    jobs = JobSearch(db)
    blinkit = next(c for c in jobs.companies() if c.name == "Blinkit")
    soon = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT10:30")
    jobs.save_round(blinkit.id, {"kind": "hiring-manager", "at": soon})
    return TestClient(create_app(db, interview_date="2099-01-01"))


def test_home_is_today(client):
    page = client.get("/").text
    assert "<title>Today · Prep</title>" in page
    assert "Rider Batching" in page and "Design a rate limiter" in page
    assert "Ankit" in page and "Thank him" in page and "Ping recruiter" in page
    assert "Prepare for Blinkit" in page and "tag=blinkit" in page
    assert 'class="side-link on" href="/">Today' in page
    assert 'class="rail"' not in page  # Today is the panel, in full
    assert "<title>Today · Prep</title>" in client.get("/today").text


def test_other_pages_carry_the_today_panel_and_mark_their_section(client):
    companies = client.get("/companies").text
    assert 'class="rail"' in companies and "Coming up" in companies
    assert 'class="side-link on" href="/companies"' in companies
    practice = client.get("/?view=interview&track=dsa").text
    assert 'class="side-sub on" href="/?view=interview&amp;track=dsa"' in practice
    assert '<a class="bn on" href="/?view=interview">' in practice
    reading = client.get("/?view=latest").text
    assert 'class="side-sub on" href="/?view=latest"' in reading
    assert 'class="tab on" href="/?view=latest"' in reading
    progress = client.get("/progress").text
    assert 'class="side-link on" href="/progress"' in progress


def test_a_dsa_problem_opens_wide_with_its_editor_beside_it(client, db):
    CodePractice(db).put_tests(NEW_DSA, TestSet(entry="f", tests=[Case([1], 1)]))
    page = client.get("/i/" + NEW_DSA.replace(":", "%3A")).text
    assert 'class="reader-body is-wide"' in page
    assert re.search(r'<div class="dsa-split">.*?<div class="dsa-code">', page, re.S)
    assert page.lstrip().startswith("<!doctype html>")


def test_feed_links_always_name_their_view():
    assert _feed_url("interview", home="interview") == "/?view=interview"
    assert _feed_url(home="for-you") == "/?view=for-you"
    assert _feed_url("latest", q="x", home="for-you") == "/?view=latest&q=x"
