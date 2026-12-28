"""The applications board (#193): the activity log, silent applications, the
funnel, and the pages. Offline: tmp_path SQLite (or Postgres in CI)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from starlette.testclient import TestClient

from daily_agent.agents.assistant_agent import Action
from daily_agent.db import session_scope
from daily_agent.feed.assistant import Applier, AssistantStore, undo
from daily_agent.feed.job_board import (
    build_board,
    card,
    follow_up_request,
    funnel,
    silent_applications,
    silent_days,
    source_label,
)
from daily_agent.feed.job_search import (
    APPLIED,
    ASSISTANT,
    CREATED,
    GMAIL,
    INTERVIEWING,
    NOTE,
    OFFER,
    REJECTED,
    SCREENING,
    STAGE,
    WISHLIST,
    WITHDRAWN,
    YOU,
    CompanyRow,
    JobError,
    JobSearch,
)
from daily_agent.web.app import create_app

TODAY = date(2026, 12, 1)
UTC = timezone.utc


def ago(days: int, hour: int = 6) -> datetime:
    """A moment ``days`` before TODAY (UTC)."""
    return datetime(2026, 12, 1, hour, 0, tzinfo=UTC) - timedelta(days=days)


@pytest.fixture
def jobs(tmp_path) -> JobSearch:
    return JobSearch(str(tmp_path / "board.db"))


def legacy(jobs: JobSearch, company_id: str, name: str, **values) -> None:
    """A company stored before the log existed (no events)."""
    stamp = values.pop("created_at", ago(20).isoformat())
    with session_scope(jobs._engine) as session:
        session.add(
            CompanyRow(
                id=company_id, name=name, created_at=stamp, updated_at=stamp, **values
            )
        )


# --- the log ---------------------------------------------------------------- #


def test_adding_and_moving_a_company_is_logged_with_who_did_it(jobs):
    zepto = jobs.save_company({"name": "Zepto", "stage": WISHLIST}, now=ago(5))
    (added,) = jobs.events(zepto.id)
    assert (added.kind, added.to_stage, added.by) == (CREATED, WISHLIST, YOU)
    assert added.label == "Added to Wishlist" and added.by_label == "You"

    # An edit that keeps the stage logs nothing; a stage change does.
    jobs.save_company({"name": "Zepto", "stage": WISHLIST, "role": "SDE"}, zepto.id)
    assert len(jobs.events(zepto.id)) == 1
    jobs.save_company(
        {"name": "Zepto", "stage": APPLIED}, zepto.id, by=ASSISTANT, now=ago(4)
    )
    moved = jobs.set_stage(
        zepto.id,
        SCREENING,
        by=GMAIL,
        detail="Recruiter replied",
        ref="https://mail.google.com/mail/u/0/#inbox/abc",
        now=ago(2),
    )
    assert jobs.set_stage(zepto.id, SCREENING) is None  # already there
    assert [
        (e.kind, e.from_stage, e.to_stage, e.by) for e in jobs.events(zepto.id)
    ] == [
        (STAGE, APPLIED, SCREENING, GMAIL),
        (STAGE, WISHLIST, APPLIED, ASSISTANT),
        (CREATED, "", WISHLIST, YOU),
    ]
    assert moved.label == "Applied → Screening" and moved.by_label == "From Gmail"
    assert moved.detail == "Recruiter replied" and moved.ref_href.startswith("https://")
    assert moved.moment == ago(2)

    with pytest.raises(JobError, match="Unknown actor"):
        jobs.set_stage(zepto.id, OFFER, by="martians")
    with pytest.raises(JobError, match="Unknown actor"):
        jobs.save_company({"name": "X"}, by="martians")
    assert len(jobs.events(zepto.id)) == 3  # nothing half-done


def test_notes_and_last_activity(jobs):
    zepto = jobs.save_company({"name": "Zepto"}, now=ago(9))
    swiggy = jobs.save_company({"name": "Swiggy"}, now=ago(8))
    note = jobs.add_event(
        zepto.id,
        NOTE,
        detail="  Called the\nrecruiter ",
        ref="javascript:x",
        now=ago(1),
    )
    assert note.label == "Called the recruiter" and note.ref_href == ""
    last = jobs.last_activity([zepto.id, swiggy.id, "nope"])
    assert last[zepto.id].id == note.id and last[swiggy.id].kind == CREATED
    assert set(jobs.history()) == {zepto.id, swiggy.id}
    with pytest.raises(JobError):
        jobs.add_event(zepto.id, STAGE)  # moves go through set_stage
    with pytest.raises(KeyError):
        jobs.add_event("nope", NOTE, detail="x")


def test_a_logged_move_can_be_undone_while_it_is_the_latest(jobs):
    """The Undo #196's automatic moves will use."""
    zepto = jobs.save_company({"name": "Zepto"}, now=ago(9))
    rejected = jobs.set_stage(zepto.id, REJECTED, by=GMAIL, now=ago(1))
    undone = jobs.undo_event(rejected.id, now=ago(0))
    assert undone.undone and jobs.company(zepto.id).stage == APPLIED
    assert jobs.events(zepto.id)[0].undone  # still in the log, marked
    assert jobs.last_activity([zepto.id])[zepto.id].kind == CREATED
    assert jobs.undo_event(rejected.id).undone  # twice is fine

    screen = jobs.set_stage(zepto.id, SCREENING, by=GMAIL)
    jobs.set_stage(zepto.id, INTERVIEWING)
    with pytest.raises(JobError, match="moved since"):
        jobs.undo_event(screen.id)
    added = jobs.events(zepto.id)[-1]
    with pytest.raises(JobError, match="Only a stage move"):
        jobs.undo_event(added.id)
    with pytest.raises(KeyError):
        jobs.undo_event(999_999)


def test_deleting_a_company_takes_its_log(jobs):
    zepto = jobs.save_company({"name": "Zepto"})
    jobs.set_stage(zepto.id, SCREENING)
    jobs.delete_company(zepto.id)
    assert jobs.events(zepto.id) == []


# --- the assistant: attribution and Undo ------------------------------------ #


def test_the_assistants_changes_are_logged_as_its_and_undo_puts_them_back(jobs):
    store = AssistantStore(jobs.db_path)
    zepto = jobs.save_company({"name": "Zepto", "stage": APPLIED})
    gone = jobs.save_company({"name": "Swiggy", "stage": APPLIED})
    jobs.set_stage(gone.id, SCREENING)
    applier = Applier(jobs, TODAY)
    applier.apply(
        [
            Action("add_company", fields={"name": "Blinkit", "stage": INTERVIEWING}),
            Action("update_company", zepto.id, fields={"stage": SCREENING}),
            Action("delete_company", gone.id),
        ]
    )
    blinkit = next(c for c in jobs.companies() if c.name == "Blinkit")
    assert [(e.kind, e.by) for e in jobs.events(blinkit.id)] == [(CREATED, ASSISTANT)]
    (moved, _) = jobs.events(zepto.id)
    assert (moved.from_stage, moved.to_stage, moved.by) == (
        APPLIED,
        SCREENING,
        ASSISTANT,
    )

    turn = store.say("do things", now=ago(0))
    store.record(turn.id, "ok", applier.changes, now=ago(0))
    for index in reversed(range(3)):
        undo(store, jobs, turn.id, index)
    assert jobs.company(blinkit.id) is None and jobs.events(blinkit.id) == []
    # Zepto is back in Applied; the assistant's move stays, marked undone.
    assert jobs.company(zepto.id).stage == APPLIED
    moved = jobs.events(zepto.id)[0]
    assert moved.undone and moved.by == ASSISTANT
    assert jobs.last_activity([zepto.id])[zepto.id].kind == CREATED
    # Swiggy comes back with its whole log.
    assert jobs.company(gone.id).stage == SCREENING
    assert [e.kind for e in jobs.events(gone.id)] == [STAGE, CREATED]


def test_undoing_after_it_moved_on_logs_the_move_back(jobs):
    store = AssistantStore(jobs.db_path)
    zepto = jobs.save_company({"name": "Zepto"})
    applier = Applier(jobs, TODAY)
    applier.apply([Action("update_company", zepto.id, fields={"stage": SCREENING})])
    jobs.set_stage(zepto.id, INTERVIEWING)  # you moved it on since
    turn = store.say("move it", now=ago(0))
    store.record(turn.id, "ok", applier.changes, now=ago(0))
    undo(store, jobs, turn.id, 0)
    assert jobs.company(zepto.id).stage == APPLIED
    back = jobs.events(zepto.id)[0]
    assert (back.from_stage, back.to_stage, back.by, back.detail) == (
        INTERVIEWING,
        APPLIED,
        YOU,
        "Undo",
    )


# --- silent applications ---------------------------------------------------- #


def _silent(jobs, company, *, stale_days=14, zone=UTC):
    return silent_days(
        jobs.company(company.id),
        jobs.events(company.id),
        TODAY,
        zone=zone,
        stale_days=stale_days,
    )


@pytest.mark.parametrize("days, silent", [(13, None), (14, 14), (30, 30)])
def test_an_application_goes_silent_after_stale_days(jobs, days, silent):
    applied = (TODAY - timedelta(days=days)).isoformat()
    # Added today, though it went out earlier: adding it isn't a reply.
    zepto = jobs.save_company({"name": "Zepto", "applied_on": applied}, now=ago(0))
    assert _silent(jobs, zepto) == silent


def test_the_silent_clock_restarts_with_activity_but_not_with_moves_into_applied(
    jobs,
):
    applied = (TODAY - timedelta(days=20)).isoformat()
    zepto = jobs.save_company(
        {"name": "Zepto", "stage": WISHLIST, "applied_on": applied}, now=ago(30)
    )
    jobs.set_stage(zepto.id, APPLIED, now=ago(1))  # moved late: still silent
    assert _silent(jobs, zepto) == 20
    jobs.add_event(zepto.id, NOTE, detail="Followed up", now=ago(14))
    assert _silent(jobs, zepto) == 14
    note = jobs.add_event(zepto.id, NOTE, detail="Recruiter called", now=ago(13))
    assert _silent(jobs, zepto) is None
    assert note.kind == NOTE
    assert _silent(jobs, zepto, stale_days=0) is None  # off
    jobs.set_stage(zepto.id, SCREENING)
    assert _silent(jobs, zepto) is None  # not in Applied


def test_without_an_applied_date_the_clock_starts_when_it_went_to_applied(jobs):
    zepto = jobs.save_company({"name": "Zepto", "stage": WISHLIST}, now=ago(40))
    jobs.set_stage(zepto.id, APPLIED, now=ago(15))
    assert _silent(jobs, zepto) == 15
    # An undone move doesn't count as a sign of life.
    moved = jobs.set_stage(zepto.id, SCREENING, by=GMAIL, now=ago(3))
    jobs.undo_event(moved.id, now=ago(2))
    assert _silent(jobs, zepto) == 15
    # Added straight to Applied, with no date: from the day it was added.
    swiggy = jobs.save_company({"name": "Swiggy"}, now=ago(14))
    assert _silent(jobs, swiggy) == 14
    # Stored before the log: from its created_at.
    legacy(jobs, "old", "Old", stage=APPLIED, created_at=ago(16).isoformat())
    assert _silent(jobs, jobs.company("old")) == 16


def test_days_count_in_the_readers_zone(jobs):
    # 20:00 UTC on Nov 16 is already Nov 17 in Kolkata.
    zepto = jobs.save_company({"name": "Zepto"}, now=ago(15, hour=20))
    assert _silent(jobs, zepto) == 15
    assert _silent(jobs, zepto, zone=ZoneInfo("Asia/Kolkata")) == 14


def test_silent_applications_list_the_people_you_know_there(jobs):
    zepto = jobs.save_company(
        {"name": "Zepto", "role": "Backend", "applied_on": "2026-11-01"}
    )
    jobs.save_company({"name": "Fresh", "applied_on": "2026-11-28"})
    swiggy = jobs.save_company({"name": "Swiggy", "applied_on": "2026-11-15"})
    jobs.save_person({"name": "Riya", "title": "Recruiter", "company_id": zepto.id})
    jobs.save_person({"name": "Elsewhere"})
    found = silent_applications(jobs, TODAY)
    assert [(c.company.name, c.silent_days) for c in found] == [
        ("Zepto", 30),
        ("Swiggy", 16),
    ]
    assert [p.name for p in found[0].people] == ["Riya"] and found[1].people == ()
    assert silent_applications(jobs, TODAY, stale_days=0) == []

    text = follow_up_request(found[0])
    assert text.startswith(
        "Draft a short, polite follow-up on my application to Zepto (Backend): "
        "I applied on 2026-11-01 and haven't heard back in 30 days."
    )
    assert "Riya (Recruiter)" in text
    assert "don't know anyone there" in follow_up_request(found[1])
    assert swiggy.id == found[1].company.id


def test_a_card_says_how_long_ago_it_went_out(jobs):
    zepto = jobs.save_company({"name": "Zepto", "applied_on": "2026-11-30"})
    wish = jobs.save_company({"name": "Later", "stage": WISHLIST})
    k = card(jobs.company(zepto.id), jobs.events(zepto.id), TODAY, zone=UTC)
    assert (k.applied_on, k.applied_ago, k.last.kind) == (
        "2026-11-30",
        "yesterday",
        CREATED,
    )
    k = card(jobs.company(wish.id), jobs.events(wish.id), TODAY, zone=UTC)
    assert k.applied_ago == "" and not k.silent


# --- the funnel ------------------------------------------------------------- #


def test_the_funnel_counts_each_source_by_the_furthest_stage_reached(jobs):
    def company(name, source, *stages, applied_on=""):
        made = jobs.save_company(
            {
                "name": name,
                "source": source,
                "stage": stages[0],
                "applied_on": applied_on,
            }
        )
        for stage in stages[1:]:
            jobs.set_stage(made.id, stage)
        return made

    company("A", "Referral (Ankit)", APPLIED, SCREENING, INTERVIEWING, REJECTED)
    company("B", "referral (Riya)", OFFER)
    company("C", "LinkedIn", APPLIED, REJECTED)  # no reply: rejected from Applied
    company("D", "LinkedIn", APPLIED, SCREENING)
    company("E", "", APPLIED)
    company("F", "LinkedIn", WISHLIST)  # never applied
    company("G", "LinkedIn", WISHLIST, WITHDRAWN)  # never applied
    company("H", "LinkedIn", WITHDRAWN, applied_on="2026-11-02")  # did apply
    gmail = company("I", "Careers page", APPLIED)
    wrong = jobs.set_stage(gmail.id, OFFER, by=GMAIL)
    jobs.undo_event(wrong.id)  # an undone move doesn't count

    rows, total = funnel(jobs.companies(), jobs.history())
    assert [
        (r.source, r.applied, r.replied, r.interviewing, r.offers) for r in rows
    ] == [
        ("LinkedIn", 3, 1, 0, 0),
        ("Referral", 2, 2, 2, 1),
        ("Careers page", 1, 0, 0, 0),
        ("Other", 1, 0, 0, 0),
    ]
    assert (
        total.source,
        total.applied,
        total.replied,
        total.interviewing,
        total.offers,
    ) == (
        "All",
        7,
        3,
        2,
        1,
    )
    assert rows[0].reply_rate == 33
    assert source_label("  Careers  page (Zepto) ") == "Careers page"
    one, alone = funnel([jobs.companies()[0]], jobs.history())
    assert len(one) == 1 and alone is None


def _on(board) -> dict[str, list[str]]:
    return {
        stage: [k.company.name for k in cards]
        for stage, _, cards in [*board.columns, *board.closed]
    }


def test_the_board_has_only_companies_past_the_application(jobs):
    jobs.save_company({"name": "Zepto", "applied_on": "2026-11-01"})
    jobs.save_company({"name": "Hotstar", "stage": WISHLIST})
    jobs.save_company({"name": "Blinkit", "stage": INTERVIEWING})
    jobs.save_company({"name": "Swiggy", "stage": REJECTED})  # no interview
    late = jobs.save_company({"name": "Mudrex", "stage": INTERVIEWING})
    jobs.set_stage(late.id, REJECTED)
    board = build_board(jobs, TODAY)
    assert _on(board) == {
        "screening": [],
        "interviewing": ["Blinkit"],
        "offer": [],
        "rejected": ["Mudrex"],
        "withdrawn": [],
    }
    assert (board.live_count, board.closed_count) == (1, 1)
    assert (board.applied, board.wishlist) == (1, 1)
    # The funnel still counts every application.
    assert sum(row.applied for row in board.funnel) == 4


@pytest.mark.parametrize(
    ("outcome", "shown"),
    [
        ("upcoming", True),
        ("waiting", True),
        ("passed", True),
        ("failed", False),
        ("cancelled", False),
    ],
)
def test_a_test_or_screening_puts_an_application_on_the_board(jobs, outcome, shown):
    zepto = jobs.save_company({"name": "Zepto", "stage": APPLIED})
    jobs.save_round(zepto.id, {"kind": "online", "outcome": outcome})
    board = build_board(jobs, TODAY)
    assert _on(board)["screening"] == (["Zepto"] if shown else [])
    assert board.applied == (0 if shown else 1)


# --- pages ------------------------------------------------------------------ #


def _today() -> date:
    return datetime.now(UTC).date()


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "web.db")


@pytest.fixture
def client(db) -> TestClient:
    return TestClient(create_app(db, local_tz="UTC"), follow_redirects=False)


def test_the_board_shows_each_application_and_moves_it(client, db):
    jobs = JobSearch(db)
    old = (_today() - timedelta(days=20)).isoformat()
    zepto = jobs.save_company(
        {
            "name": "Zepto",
            "role": "Backend",
            "source": "LinkedIn",
            "applied_on": old,
            "next_step": "Ping the recruiter",
            "next_on": "2020-01-01",
        }
    )
    jobs.save_round(zepto.id, {"kind": "online", "title": "AI screening"})
    blinkit = jobs.save_company({"name": "Blinkit", "stage": INTERVIEWING})
    swiggy = jobs.save_company({"name": "Swiggy", "stage": INTERVIEWING})
    jobs.set_stage(swiggy.id, REJECTED)
    quiet = jobs.save_company({"name": "Hotstar", "stage": APPLIED})

    page = client.get("/companies").text
    assert 'class="board"' in page and 'class="view-toggle"' in page
    assert 'href="/companies" class="on" aria-current="page">Board' in page
    assert f'id="co-{zepto.id}"' in page and "Backend" in page and "LinkedIn" in page
    assert "Applied 20 days ago" in page and "No reply in 20 days" in page
    assert 'class="co-next app-next is-due">Ping the recruiter' in page
    assert "Added to Interviewing" in page  # last activity
    assert "<summary>Closed" in page and "Swiggy" in page
    assert 'class="app-round">AI screening<' in page  # why it's in Screening
    assert f'id="co-{quiet.id}"' not in page
    assert "1 applied with nothing scheduled" in page and "See all companies" in page
    # Phones: stage tabs, the first with a company open.
    assert 'class="board-col stage-screening is-current"' in page
    assert "stage-applied is-current" not in client.get("/companies?stage=applied").text
    assert 'href="/companies?stage=interviewing"' in page
    assert "Funnel by source" not in page  # on the list
    tab = client.get("/companies?stage=interviewing").text
    assert 'class="board-col stage-interviewing is-current"' in tab
    assert 'name="next" value="/companies?stage=interviewing"' in tab

    res = client.post(
        f"/companies/{blinkit.id}",
        data={"do": "stage", "stage": OFFER, "next": "/companies?stage=interviewing"},
    )
    assert res.status_code == 303
    assert res.headers["location"] == f"/companies?stage=interviewing#co-{blinkit.id}"
    assert jobs.company(blinkit.id).stage == OFFER
    assert jobs.events(blinkit.id)[0].to_stage == OFFER
    evil = client.post(
        f"/companies/{blinkit.id}",
        data={"do": "stage", "stage": OFFER, "next": "//evil.example"},
    )
    assert evil.headers["location"] == f"/#co-{blinkit.id}"


def test_a_board_without_interviews_says_so(client, db):
    JobSearch(db).save_company({"name": "Zepto", "stage": APPLIED})
    page = client.get("/companies").text
    assert "No interviews yet" in page and 'class="board"' not in page
    assert "1 applied with nothing scheduled" in page


def test_the_list_view_is_still_there(client, db):
    JobSearch(db).save_company({"name": "Zepto", "source": "Referral"})
    page = client.get("/companies?view=list").text
    assert 'class="pipeline"' in page and 'class="company-row"' in page
    assert 'class="board"' not in page and "Funnel by source" in page
    assert 'href="/companies?view=list" class="on"' in page
    empty = TestClient(create_app(db + "-empty", local_tz="UTC")).get("/companies").text
    assert "Add a company" in empty and "Funnel by source" not in empty


def test_the_company_page_shows_its_timeline(client, db):
    jobs = JobSearch(db)
    zepto = jobs.save_company({"name": "Zepto"})
    moved = jobs.set_stage(
        zepto.id, SCREENING, by=GMAIL, ref="https://mail.google.com/x", detail="Reply"
    )
    jobs.undo_event(moved.id)
    page = client.get(f"/companies/{zepto.id}").text
    assert 'id="timeline"' in page and "Added to Applied" in page
    assert (
        'class="tl-item tl-stage is-undone"' in page and "Applied → Screening" in page
    )
    assert "From email ↗" in page and 'href="https://mail.google.com/x"' in page
    assert "undone" in page
    legacy(jobs, "old", "Old")
    assert "Nothing logged yet" in client.get("/companies/old").text
    jobs.save_round("old", {"kind": "online"})  # so it's on the board
    assert "Updated " in client.get("/companies").text  # its card


def test_today_lists_silent_applications_and_drafts_a_follow_up(client, db):
    jobs = JobSearch(db)
    old = (_today() - timedelta(days=15)).isoformat()
    zepto = jobs.save_company({"name": "Zepto", "applied_on": old})
    jobs.save_person({"name": "Riya", "title": "Recruiter", "company_id": zepto.id})
    jobs.save_company({"name": "Fresh", "applied_on": _today().isoformat()})

    for page in (client.get("/").text, client.get("/people").text):
        assert "Silent applications" in page and "no reply in 15 days" in page
        assert "Riya" in page and "Draft a follow-up" in page
    assert "Fresh" not in client.get("/").text

    res = client.post(f"/companies/{zepto.id}", data={"do": "follow-up"})
    assert res.status_code == 303 and res.headers["location"] == "/assistant#latest"
    (turn,) = AssistantStore(db).recent()
    assert "follow-up on my application to Zepto" in turn.text
    assert "Riya (Recruiter)" in turn.text
    note = jobs.events(zepto.id)[0]
    assert (note.kind, note.by) == (NOTE, YOU)
    # Asked: it leaves the list until another stretch of silence.
    assert "Silent applications" not in client.get("/").text


def test_silent_applications_are_off_by_default(jobs):
    from daily_agent.config import Settings

    jobs.save_company({"name": "Zepto", "applied_on": "2026-01-01"})
    days = Settings(_env_file=None).stale_application_days
    assert days == 0 and silent_applications(jobs, TODAY, stale_days=days) == []
