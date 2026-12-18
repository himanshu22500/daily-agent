"""Study cards from a lumen-desk mock interview round.

lumen-desk's mock interviewer (a practice app for live interviews) writes
``<report>.study.json`` next to each round's report: one card per question the
candidate answered, with the answer as it would be said out loud, the key
points, what the candidate got wrong or left out, and the likeliest follow-up.
``prep import-mock`` puts them in the Interview tab: CS and Python questions in
the CS & Python track, system design in System design, coding and
object-oriented design in DSA. Behavioral questions are skipped: answers about
your own work come from the experience bank, not from a mock round.

A card reveals in steps: Say it, Key points, What you missed (only when
something was), Likely follow-up. Each round is its own source
(``mock-<round id>``), so importing the same file again updates its cards in
place and keeps what you've seen and graded.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from ..feed.prep_tracks import (
    DESIGN,
    DESIGN_TYPE,
    DSA,
    FUNDAMENTAL_TYPE,
    FUNDAMENTALS,
    PROBLEM_TYPE,
    PrepItem,
    item_key,
    join_steps,
    slug,
)
from .practice_pack import PackError

MOCK_LABEL = "Mock round"
FORMAT_VERSION = 1

# lumen-desk deck kind -> (track, prep type).
KIND_TRACKS: dict[str, tuple[str, str]] = {
    "concept": (FUNDAMENTALS, FUNDAMENTAL_TYPE),
    "python": (FUNDAMENTALS, FUNDAMENTAL_TYPE),
    "design": (DESIGN, DESIGN_TYPE),
    "coding": (DSA, PROBLEM_TYPE),
    "ood": (DSA, PROBLEM_TYPE),
}
# How the candidate did, as the round's review judged it (shown on the card).
RESULTS = {"got": "got it", "shaky": "shaky", "missed": "missed"}


@dataclass
class MockRound:
    source_id: str
    label: str
    track: str  # the track most of its cards went to
    items: list[PrepItem]
    skipped: list[str] = field(default_factory=list)


def mock_source(round_id: str) -> str:
    """``"2026-12-19_0021-cs"`` -> ``"mock-2026-12-19-0021-cs"``."""
    return f"mock-{slug(round_id)}"


def _text(value: object) -> str:
    return " ".join(str(value).split()) if isinstance(value, (str, int, float)) else ""


def _card(raw: dict, source_id: str, label: str) -> tuple[str, PrepItem] | str:
    """``(track, item)``, or why the card was skipped."""
    question = _text(raw.get("question"))
    kind = _text(raw.get("kind")).lower()
    if not question:
        return "a card with no question"
    if kind not in KIND_TRACKS:
        return f"{question} ({kind or 'no kind'})"
    track, type_ = KIND_TRACKS[kind]

    steps: list[tuple[str, str]] = []
    if say := _text(raw.get("say")):
        steps.append(("Say it", say))
    points = [p for p in (_text(x) for x in raw.get("points") or []) if p]
    if points:
        steps.append(("Key points", "\n".join(f"- {p}" for p in points)))
    if missed := _text(raw.get("missed")):
        steps.append(("What you missed", missed))
    follow = raw.get("follow_up") if isinstance(raw.get("follow_up"), dict) else {}
    if follow_q := _text(follow.get("question")):
        answer = _text(follow.get("answer"))
        steps.append(("Likely follow-up", f"**{follow_q}**\n\n{answer}".strip()))
    if not steps:
        return f"{question} (no answer)"

    result = RESULTS.get(_text(raw.get("result")).lower())
    note = f"_{label}{f' · you: {result}' if result else ''}_"
    tags = [_text(t) for t in raw.get("tags") or [] if _text(t)]
    if kind == "python":
        tags.append("python")
    item = PrepItem(
        key=item_key(source_id, _text(raw.get("id")) or question),
        type=type_,
        title=question,
        text=join_steps(f"{question}\n\n{note}", steps),
        tags=tags,
    )
    return track, item


def parse_mock_round(raw: object, *, name: str) -> MockRound:
    """Cards from a study file's JSON; ``name`` is the fallback round id."""
    if not isinstance(raw, dict) or not isinstance(raw.get("cards"), list):
        raise PackError("not a mock round study file: no cards list")
    version = raw.get("version", FORMAT_VERSION)
    if not isinstance(version, int) or version > FORMAT_VERSION:
        raise PackError(f"study file version {version!r} is newer than this importer")
    source_id = mock_source(_text(raw.get("round_id")) or name)
    label = _text(raw.get("label")) or MOCK_LABEL
    items: list[PrepItem] = []
    tracks: list[str] = []
    skipped: list[str] = []
    seen: set[str] = set()
    for card in raw["cards"]:
        got = _card(card, source_id, label) if isinstance(card, dict) else "not a card"
        if isinstance(got, str):
            skipped.append(got)
            continue
        track, item = got
        if item.key in seen:
            skipped.append(f"{item.title} (asked twice)")
            continue
        seen.add(item.key)
        items.append(item)
        tracks.append(track)
    track = Counter(tracks).most_common(1)[0][0] if tracks else FUNDAMENTALS
    return MockRound(source_id, label, track, items, skipped)


def read_mock_round(path: str | Path) -> MockRound:
    file = Path(path).expanduser()
    if not file.is_file():
        raise PackError(f"not a file: {file}")
    try:
        raw = json.loads(file.read_text())
    except json.JSONDecodeError as exc:
        raise PackError(f"not JSON: {file} ({exc})") from exc
    name = file.name.removesuffix(".json").removesuffix(".study")
    return parse_mock_round(raw, name=name)
