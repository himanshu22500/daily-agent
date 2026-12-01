"""The job search: companies, rounds and people to follow up with (#167).
Offline: tmp_path SQLite (or Postgres in CI)."""

from __future__ import annotations

import re
from datetime import date

import pytest
from starlette.testclient import TestClient

from daily_agent.db_copy import STORE_MODULES
from daily_agent.feed.job_search import (
    APPLIED,
    INTERVIEWING,
    OFFER,
    PASSED,
    REJECTED,
    JobError,
    JobSearch,
    Person,
)
from daily_agent.web.app import create_app

TODAY = date(2026, 12, 1)


@pytest.fixture
def jobs(tmp_path) -> JobSearch:
    return JobSearch(str(tmp_path / "jobs.db"))


def test_a_company_saves_and_the_pipeline_orders_by_stage(jobs):
    zepto = jobs.save_company({"name": " Zepto ", "role": "Backend", "stage": APPLIED})
    blinkit = jobs.save_company(
        {
            "name": "Blinkit",
            "role": "SDE-2",
            "stage": INTERVIEWING,
            "link": "blinkit.com/careers/1",
            "next_on": "2026-12-03",
        }
    )
    swiggy = jobs.save_company({"name": "Swiggy", "stage": REJECTED})
    meesho = jobs.save_company({"name": "Meesho", "stage": OFFER})
    assert zepto.name == "Zepto" and zepto.prep_tag == "zepto"
    assert blinkit.link == "https://blinkit.com/careers/1"
    assert [c.name for c in jobs.companies()] == [
        "Meesho",
        "Blinkit",
        "Zepto",
        "Swiggy",
    ]
    assert not jobs.company(swiggy.id).active and meesho.stage_label == "Offer"

    jobs.save_company(
        {"name": "Blinkit", "stage": OFFER, "prep_tag": "Blinkit Q-Commerce"},
        blinkit.id,
    )
    updated = jobs.company(blinkit.id)
    assert updated.stage == OFFER and updated.prep_tag == "blinkit-q-commerce"
    assert updated.role == ""  # a save replaces every field
    jobs.set_stage(blinkit.id, INTERVIEWING)
    assert jobs.company(blinkit.id).stage == INTERVIEWING


@pytest.mark.parametrize(
    "form, error",
    [
        ({"name": "  "}, "The company is required."),
        ({"name": "X", "stage": "dreaming"}, "Unknown stage."),
        ({"name": "X", "next_on": "next week"}, "The next step's date isn't a date."),
        ({"name": "X" * 201}, "The company is too long."),
    ],
)
def test_a_bad_company_form_is_refused(jobs, form, error):
    with pytest.raises(JobError, match=re.escape(error)):
        jobs.save_company(form)
    with pytest.raises(KeyError):
        jobs.save_company({"name": "X"}, "nope")


def test_rounds_keep_time_order_and_show_what_is_ahead(jobs):
    blinkit = jobs.save_company({"name": "Blinkit", "stage": INTERVIEWING})
    other = jobs.save_company({"name": "Zepto"})
    design = jobs.save_round(blinkit.id, {"kind": "design", "at": "2026-12-03T10:00"})
    screen = jobs.save_round(
        blinkit.id, {"kind": "recruiter", "at": "2026-11-20", "outcome": PASSED}
    )
    later = jobs.save_round(other.id, {"kind": "dsa", "at": "2026-12-30T09:30"})
    jobs.save_round(blinkit.id, {"kind": "lld"})  # no date yet
    assert [r.kind for r in jobs.rounds(blinkit.id)] == ["recruiter", "design", "lld"]
    assert design.label == "System design" and design.time == "10:00"
    assert screen.day == "2026-11-20" and screen.time == ""

    ahead = jobs.rounds_ahead(TODAY)
    assert [(a.round.id, a.company.name) for a in ahead] == [(design.id, "Blinkit")]
    assert [a.round.id for a in jobs.rounds_ahead(TODAY, days=40)] == [
        design.id,
        later.id,
    ]
    jobs.save_round(
        blinkit.id, {"kind": "design", "at": design.at, "outcome": PASSED}, design.id
    )
    assert jobs.rounds_ahead(TODAY) == []  # done, not ahead
    with pytest.raises(KeyError):
        jobs.save_round(other.id, {"kind": "dsa"}, design.id)  # not its round
    with pytest.raises(JobError):
        jobs.save_round(blinkit.id, {"kind": "dsa", "at": "soon"})

    jobs.delete_round(blinkit.id, screen.id)
    assert len(jobs.rounds(blinkit.id)) == 2


def test_follow_ups_come_due_and_get_done_or_snoozed(jobs):
    blinkit = jobs.save_company({"name": "Blinkit"})
    ankit = jobs.save_person(
        {
            "name": "Ankit",
            "title": "Referred me",
            "company_id": blinkit.id,
            "follow_up_on": "2026-11-29",
            "follow_up_note": "Thank him",
        }
    )
    riya = jobs.save_person({"name": "Riya", "follow_up_on": "2026-12-01"})
    jobs.save_person({"name": "Later", "follow_up_on": "2026-12-09"})
    jobs.save_person({"name": "Aaron"})
    assert [p.name for p in jobs.follow_ups_due(TODAY)] == ["Ankit", "Riya"]
    assert [p.name for p in jobs.people()] == ["Ankit", "Riya", "Later", "Aaron"]
    assert [p.name for p in jobs.people(blinkit.id)] == ["Ankit"]

    jobs.follow_up_done(ankit.id, TODAY)
    done = jobs.person(ankit.id)
    assert (done.follow_up_on, done.follow_up_note, done.last_contacted_on) == (
        "",
        "",
        "2026-12-01",
    )
    jobs.snooze(riya.id, TODAY, 3)
    assert jobs.person(riya.id).follow_up_on == "2026-12-04"
    assert jobs.follow_ups_due(TODAY) == []
    with pytest.raises(JobError):
        jobs.snooze(riya.id, TODAY, 0)
    with pytest.raises(JobError, match="Unknown company"):
        jobs.save_person({"name": "X", "company_id": "nope"})


def test_deleting_a_company_keeps_its_people(jobs):
    blinkit = jobs.save_company({"name": "Blinkit"})
    jobs.save_round(blinkit.id, {"kind": "dsa"})
    ankit = jobs.save_person({"name": "Ankit", "company_id": blinkit.id})
    jobs.delete_company(blinkit.id)
    assert jobs.company(blinkit.id) is None and jobs.rounds(blinkit.id) == []
    assert jobs.person(ankit.id).company_id == ""
    assert "job_search" in STORE_MODULES


def test_companies_due_are_live_ones_past_their_next_step(jobs):
    jobs.save_company({"name": "Due", "next_on": "2026-12-01"})
    jobs.save_company({"name": "Closed", "stage": REJECTED, "next_on": "2026-11-01"})
    jobs.save_company({"name": "Later", "next_on": "2026-12-02"})
    assert [c.name for c in jobs.companies_due(TODAY)] == ["Due"]


@pytest.mark.parametrize(
    "contact, href",
    [
        ("ankit@blinkit.com", "mailto:ankit@blinkit.com"),
        ("https://linkedin.com/in/ankit", "https://linkedin.com/in/ankit"),
        ("+91 98765 43210", "tel:+919876543210"),
        ("919876543210", "tel:+919876543210"),
        ("98765 43210", "tel:+919876543210"),
        ("098765 43210", "tel:+919876543210"),
        ("+1 (415) 555-0123", "tel:+14155550123"),
        ("met at a meetup", ""),
    ],
)
def test_a_contact_becomes_a_link(contact, href):
    assert Person("i", "n", "", "", contact, "", "", "", "").contact_href == href


# --- pages --------------------------------------------------------------------- #


@pytest.fixture
def client(tmp_path) -> TestClient:
    return TestClient(create_app(str(tmp_path / "web.db")), follow_redirects=False)


def test_adding_a_company_then_a_round_and_a_person(client):
    page = client.get("/companies")
    assert page.status_code == 200 and "Add a company" in page.text

    res = client.post(
        "/companies",
        data={
            "name": "Blinkit",
            "role": "SDE-2",
            "stage": INTERVIEWING,
            "prep_tag": "blinkit",
        },
    )
    assert res.status_code == 303
    url = res.headers["location"]
    company_id = url.rsplit("/", 1)[1]

    res = client.post(
        url, data={"do": "round-add", "kind": "design", "at": "2030-01-05T10:00"}
    )
    assert res.status_code == 303 and "#round-" in res.headers["location"]
    page = client.get(url).text
    assert "System design" in page and "10:00" in page
    assert "Practise for Blinkit" in page and "tag=blinkit" in page

    res = client.post(
        "/people",
        data={
            "name": "Ankit",
            "company_id": company_id,
            "follow_up_on": "2020-01-01",
            "follow_up_note": "Thank him",
            "next": url,
        },
    )
    assert res.headers["location"] == url  # back to the company
    page = client.get(url).text
    assert "Ankit" in page and "Overdue" in page and "Thank him" in page

    listing = client.get("/companies").text
    assert "Interviewing" in listing and "Blinkit" in listing
    people = client.get("/people").text
    assert "1 to follow up" in people


def test_stage_changes_and_deletes(client):
    url = client.post("/companies", data={"name": "Zepto"}).headers["location"]
    client.post(url, data={"do": "stage", "stage": REJECTED})
    assert 'value="rejected" selected' in client.get(url).text
    assert client.post(url, data={"do": "delete"}).headers["location"] == "/companies"
    assert client.get(url).status_code == 404


def test_people_follow_up_actions(client):
    url = client.post(
        "/people", data={"name": "Riya", "follow_up_on": "2020-01-01"}
    ).headers["location"]
    res = client.post(url, data={"do": "snooze", "days": "3", "next": "/people"})
    assert res.headers["location"] == "/people"
    assert "Overdue" not in client.get(url).text
    client.post(url, data={"do": "done"})
    assert "Last contacted" in client.get(url).text
    assert client.post(url, data={"do": "delete"}).headers["location"] == "/people"


def test_bad_forms_and_cross_site_posts_are_refused(client):
    res = client.post("/companies", data={"name": " ", "role": "SDE"})
    assert res.status_code == 400 and "The company is required." in res.text
    assert 'value="SDE"' in res.text  # what was typed is kept
    url = client.post("/companies", data={"name": "X"}).headers["location"]
    bad = client.post(url, data={"do": "round-add", "kind": "dsa", "at": "soon"})
    assert (
        bad.status_code == 400 and "The round&#39;s date isn&#39;t a date" in bad.text
    )
    assert client.post(url, data={"do": "explode"}).status_code == 400
    assert client.post("/people", data={"name": ""}).status_code == 400
    cross = client.post(
        "/companies", data={"name": "Evil"}, headers={"Origin": "https://evil.example"}
    )
    assert cross.status_code == 403
    assert client.get("/people/nope").status_code == 404


def test_people_with_only_a_synced_handle_get_a_contact_button(client):
    url = client.post("/people", data={"name": "Manav"}).headers["location"]
    assert "Contact</a>" not in client.get("/people").text
    client.post(url, data={"do": "handles", "whatsapp": "919876543210"})
    assert 'href="https://wa.me/919876543210"' in client.get("/people").text
    # the number shows with its "+", and saves back unchanged
    assert 'value="+91 98765 43210"' in client.get(url).text
    client.post(url, data={"do": "handles", "whatsapp": "+91 98765 43210"})
    assert 'href="https://wa.me/919876543210"' in client.get("/people").text


def test_whatsapp_contacts_can_be_called(client):
    url = client.post("/people", data={"name": "Manav"}).headers["location"]
    assert 'href="tel:' not in client.get("/people").text
    client.post(url, data={"do": "handles", "whatsapp": "98765 43210"})
    people = client.get("/people").text
    assert 'href="tel:+919876543210"' in people  # Call
    assert 'href="https://wa.me/919876543210"' in people  # and message
    assert 'href="tel:+919876543210">Call +91 98765 43210' in client.get(url).text


def test_a_saved_phone_is_called_not_duplicated(client):
    client.post("/people", data={"name": "Chirag", "contact": "919876543210"})
    people = client.get("/people").text
    assert people.count('href="tel:+919876543210"') == 1
    assert "Contact</a>" not in people  # nothing to message them on yet


def test_closing_a_person_drops_their_follow_up_and_sorts_them_last(jobs):
    tanisha = jobs.save_person({"name": "Tanisha", "follow_up_on": "2026-11-30"})
    jobs.save_person({"name": "Zed"})
    assert [p.name for p in jobs.follow_ups_due(TODAY)] == ["Tanisha"]
    jobs.close_person(tanisha.id, TODAY, "rejected")
    assert jobs.follow_ups_due(TODAY) == []
    assert [p.name for p in jobs.people()] == ["Zed", "Tanisha"]
    closed = jobs.person(tanisha.id)
    assert (closed.closed_on, closed.closed_label) == ("2026-12-01", "Rejected")
    jobs.save_person({**closed.__dict__, "notes": "nice"}, tanisha.id)
    assert not jobs.person(tanisha.id).active  # an edit keeps them inactive
    jobs.reopen_person(tanisha.id)
    assert jobs.person(tanisha.id).active


def test_an_old_people_table_gets_the_inactive_columns(tmp_path):
    from sqlalchemy import text

    from daily_agent.db import make_engine

    path = str(tmp_path / "old.db")
    with make_engine(path).begin() as conn:  # SQLite here, Postgres in CI
        conn.execute(
            text(
                "CREATE TABLE job_people (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
                " title TEXT, company_id TEXT, contact TEXT, notes TEXT,"
                " follow_up_on TEXT, follow_up_note TEXT, last_contacted_on TEXT,"
                " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO job_people VALUES ('p1', 'Old', '', '', '', '', '',"
                " '', '', '2026-01-01', '2026-01-01')"
            )
        )
    jobs = JobSearch(path)
    assert jobs.person("p1").active
    jobs.close_person("p1", TODAY)
    assert jobs.person("p1").closed_label == "Inactive"


def test_people_can_be_searched_and_marked_inactive(client):
    blinkit = client.post("/companies", data={"name": "Blinkit"}).headers["location"]
    client.post(
        "/people",
        data={
            "name": "Tanisha Khandelwal",
            "title": "HR",
            "company_id": blinkit.rsplit("/", 1)[1],
        },
    )
    client.post("/people", data={"name": "Ankit"})
    found = client.get("/people?q=blinkit").text  # by company
    assert "Tanisha Khandelwal" in found and ">Ankit<" not in found
    assert "Tanisha" in client.get("/people?q=tanisha%20hr").text
    assert "No people match" in client.get("/people?q=zomato").text

    tanisha = re.search(r'href="(/people/[^"]+)">Tanisha', found).group(1)
    page = client.get(tanisha).text
    assert "Mark inactive" in page
    res = client.post(tanisha, data={"do": "close", "reason": "rejected"})
    assert res.status_code == 303
    assert "Rejected</strong> · inactive since" in client.get(tanisha).text
    active = client.get("/people").text
    assert "Tanisha" not in active and 'Inactive <span class="count">1' in active
    assert "Tanisha" in client.get("/people?show=inactive").text
    assert client.post(tanisha, data={"do": "close", "reason": "x"}).status_code == 400
    client.post(tanisha, data={"do": "reopen"})
    assert "Tanisha" in client.get("/people").text
    assert ">Ankit<" in client.get("/people").text
