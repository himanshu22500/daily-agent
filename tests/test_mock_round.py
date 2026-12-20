"""Study cards from lumen-desk mock interview rounds (prep import-mock)."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from daily_agent import cli
from daily_agent.feed.prep_tracks import (
    DESIGN_TYPE,
    FUNDAMENTAL_TYPE,
    FUNDAMENTALS,
    PROBLEM_TYPE,
    TRACKS,
    split_steps,
    track_of,
)
from daily_agent.feed.insights_store import InsightStore
from daily_agent.sources.mock_round import (
    mock_source,
    parse_mock_round,
    read_mock_round,
)
from daily_agent.sources.practice_pack import PackError

ISOLATION = {
    "id": "q7-read-committed",
    "kind": "concept",
    "question": "What anomaly can still happen under read committed that repeatable read prevents?",
    "say": "Non-repeatable reads. Each statement takes a fresh snapshot, so reading a row twice can give two values.",
    "points": ["Fresh snapshot per statement", "Repeatable read keeps one snapshot"],
    "missed": "You called it a dirty read; read committed already prevents those.",
    "follow_up": {
        "question": "Does repeatable read stop phantoms?",
        "answer": "In Postgres, yes.",
    },
    "tags": ["isolation-levels", "databases"],
    "result": "shaky",
}
GIL = {
    "kind": "python",
    "question": "What does the GIL protect?",
    "say": "CPython's own state, mainly reference counts.",
    "points": ["Reference counts"],
    "missed": "",
    "result": "got",
}
DESIGN_Q = {
    "kind": "design",
    "question": "How would you make a write-back cache durable?",
    "say": "Log each write first.",
}
BEHAV = {
    "kind": "behavioral",
    "question": "Tell me about yourself.",
    "say": "I build backends.",
}


def _round(*cards, **extra):
    return {
        "version": 1,
        "round_id": "2026-12-19_0021-cs",
        "label": "Mock round · 19 Dec · CS",
        "cards": list(cards),
        **extra,
    }


def test_cards_go_to_their_tracks_and_reveal_in_steps():
    mock = parse_mock_round(_round(ISOLATION, GIL, DESIGN_Q, BEHAV), name="x")
    assert (
        mock.source_id == mock_source("2026-12-19_0021-cs") == "mock-2026-12-19-0021-cs"
    )
    assert mock.track == FUNDAMENTALS and TRACKS[FUNDAMENTALS] == "CS & Python"
    assert [i.type for i in mock.items] == [
        FUNDAMENTAL_TYPE,
        FUNDAMENTAL_TYPE,
        DESIGN_TYPE,
    ]
    assert track_of(FUNDAMENTAL_TYPE) == FUNDAMENTALS
    assert mock.skipped == ["Tell me about yourself. (behavioral)"]

    card = mock.items[0]
    assert card.key == "prep:mock-2026-12-19-0021-cs:q7-read-committed"
    assert card.title == ISOLATION["question"]
    prompt, steps = split_steps(card.text)
    assert prompt.endswith("_Mock round · 19 Dec · CS · you: shaky_")
    assert [s.title for s in steps] == [
        "Say it",
        "Key points",
        "What you missed",
        "Likely follow-up",
    ]
    assert (
        steps[1].body
        == "- Fresh snapshot per statement\n- Repeatable read keeps one snapshot"
    )
    assert steps[3].body.startswith("**Does repeatable read stop phantoms?**")
    assert card.tags == ["isolation-levels", "databases"]

    gil = mock.items[1]
    assert [s.title for s in split_steps(gil.text)[1]] == [
        "Say it",
        "Key points",
    ]  # nothing missed
    assert "python" in gil.tags


def test_bad_cards_are_skipped_not_fatal():
    mock = parse_mock_round(
        _round(
            {"kind": "concept"},
            {"kind": "concept", "question": "Why?"},
            "junk",
            ISOLATION,
            ISOLATION,
        ),
        name="x",
    )
    assert len(mock.items) == 1
    assert mock.skipped == [
        "a card with no question",
        "Why? (no answer)",
        "not a card",
        f"{ISOLATION['question']} (asked twice)",
    ]


def test_coding_and_ood_go_to_dsa():
    coding = {
        "kind": "coding",
        "question": "Two sum",
        "say": "A hash map of seen values.",
    }
    mock = parse_mock_round(
        _round(coding, {**coding, "kind": "ood", "question": "Parking lot"}), name="x"
    )
    assert [i.type for i in mock.items] == [PROBLEM_TYPE, PROBLEM_TYPE]


def test_unreadable_files(tmp_path):
    with pytest.raises(PackError):
        read_mock_round(tmp_path / "missing.study.json")
    bad = tmp_path / "bad.study.json"
    bad.write_text("{nope")
    with pytest.raises(PackError):
        read_mock_round(bad)
    bad.write_text(json.dumps({"cards": "no"}))
    with pytest.raises(PackError):
        read_mock_round(bad)
    bad.write_text(json.dumps(_round(ISOLATION, version=2)))
    with pytest.raises(PackError):
        read_mock_round(bad)


def test_round_id_falls_back_to_the_file_name(tmp_path):
    path = tmp_path / "2026-12-19_0021-cs.study.json"
    path.write_text(json.dumps({"cards": [GIL]}))
    assert read_mock_round(path).source_id == "mock-2026-12-19-0021-cs"


@pytest.fixture
def run(tmp_path, monkeypatch):
    db = tmp_path / "prep.db"
    monkeypatch.setenv("DAILY_AGENT_DB_PATH", str(db))
    cli.get_settings.cache_clear()

    def invoke(*args: str):
        result = CliRunner().invoke(cli.app, ["prep", *args])
        result.text = " ".join(result.output.split())
        return result

    yield invoke, db
    cli.get_settings.cache_clear()


def test_import_mock_is_rerunnable(run, tmp_path):
    invoke, db = run
    path = tmp_path / "2026-12-19_0021-cs.study.json"
    path.write_text(json.dumps(_round(ISOLATION, GIL, BEHAV)))

    first = invoke("import-mock", str(path))
    assert first.exit_code == 0, first.output
    assert "2 card(s). 2 added, 0 updated, 0 removed." in first.text
    assert "Skipped: Tell me about yourself. (behavioral)" in first.text
    store = InsightStore(db)
    row = store.get("prep:mock-2026-12-19-0021-cs:q7-read-committed")
    assert row is not None and row.type == FUNDAMENTAL_TYPE and row.status == "web-only"

    # The same round again, one answer rewritten and one question dropped.
    path.write_text(json.dumps(_round({**ISOLATION, "say": "Non-repeatable reads."})))
    again = invoke("import-mock", str(path))
    assert "1 card(s). 0 added, 1 updated, 1 removed." in again.text

    path.write_text("[]")
    bad = invoke("import-mock", str(path))
    assert bad.exit_code == 1 and "no cards list" in bad.text
