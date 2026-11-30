"""Code it: write and test your own solution on a DSA card (#164). Offline:
fake writers stand in for Claude; code runs in the local interpreter, isolated
(``feed/dsa_check.py``), and the DB is tmp_path SQLite (or Postgres in CI)."""

from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pytest
from starlette.testclient import TestClient

from daily_agent.agents.dsa_writer import parse_test_set, render_test_set_request
from daily_agent.db_copy import STORE_MODULES
from daily_agent.feed.code_practice import (
    CodeError,
    CodePractice,
    DraftRequest,
    TestDraft,
    TestSet,
    backfill_tests,
    node_classes,
    run_code,
    starter_code,
)
from daily_agent.feed.dsa_check import CLASS, Case
from daily_agent.feed.prep_tracks import (
    DRILL_TYPE,
    DSA,
    PROBLEM_TYPE,
    PrepItem,
    PrepItems,
    item_key,
)
from daily_agent.web.app import create_app

from test_dsa_writer import SOLUTION

NOW = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
FETCH = {"X-Requested-With": "fetch"}
KEY = item_key("dsa-blinkit-r1", "a-top-k")
OTHER = item_key("dsa-blinkit-r1", "shelf-cache-z")  # sorts after KEY
DRILL = item_key("dsa-drills", "d1")
SIGNATURE = "def top_k_skus(orders: list[int], k: int) -> list[int]:"
TESTS = TestSet(
    entry="top_k_skus",
    tests=[
        Case([[101, 101, 202], 1], [101]),
        Case([[7], 1], [7]),
        Case([[5, 5, 4, 4, 9], 2], [4, 5]),
    ],
    starter=starter_code(SIGNATURE),
)
WRONG = "def top_k_skus(orders, k):\n    print('k is', k)\n    return sorted(set(orders), reverse=True)[:k]\n"


@pytest.fixture
def db(tmp_path) -> str:
    path = str(tmp_path / "code.db")
    PrepItems(path).put(
        "dsa-blinkit-r1",
        "Blinkit DSA pack",
        [
            PrepItem(
                KEY,
                PROBLEM_TYPE,
                "Top-K SKUs",
                "Return the top k.\n\n### Pattern\nHeap",
                ["heap"],
            ),
            PrepItem(
                OTHER,
                PROBLEM_TYPE,
                "Shelf Cache",
                "Design a cache.\n\n### Pattern\nLRU",
                ["ds-design"],
            ),
            PrepItem(
                DRILL,
                DRILL_TYPE,
                "A drill",
                "Which?\nA) x\n\n### Answer\nA) x",
                ["heap", "drill"],
            ),
        ],
        track=DSA,
        now=NOW,
    )
    return path


# --- starter code ------------------------------------------------------------ #


def test_a_function_signature_gets_a_pass_body():
    assert starter_code(SIGNATURE) == SIGNATURE + "\n    pass\n"


def test_a_class_signature_indents_its_methods_and_imports_typing_names():
    signature = (
        "class ShelfCache:\n"
        "def __init__(self, capacity: int):\n"
        "def get(self, sku: int) -> Optional[int]:"
    )
    assert starter_code(signature, CLASS) == (
        "from typing import Optional\n\n\n"
        "class ShelfCache:\n"
        "    def __init__(self, capacity: int):\n"
        "        pass\n\n"
        "    def get(self, sku: int) -> Optional[int]:\n"
        "        pass\n"
    )


def test_node_classes_come_from_the_solution():
    solution = (
        "class ListNode:\n    def __init__(self, val=0, next=None):\n"
        "        self.val, self.next = val, next\n\n\n"
        "class Helper:\n    pass\n\n\n"
        "def reverse(head):\n    return head\n"
    )
    nodes = node_classes(solution)
    assert nodes.startswith("class ListNode:") and "Helper" not in nodes
    starter = starter_code(
        "def reverse(head: Optional[ListNode]) -> Optional[ListNode]:", prelude=nodes
    )
    assert starter.startswith("from typing import Optional\n\n\nclass ListNode:")
    assert starter.endswith("    pass\n")
    assert node_classes("def broken(:") == ""


# --- storage --------------------------------------------------------------- #


def test_a_test_set_round_trips_and_marks_cards_ready(db):
    practice = CodePractice(db)
    assert practice.tests(KEY) is None
    assert [key for key, _, _ in practice.missing()] == [KEY, OTHER]  # no drills
    practice.put_tests(KEY, TESTS, now=NOW)
    assert practice.tests(KEY) == TESTS
    assert [key for key, _, _ in practice.missing()] == [OTHER]
    assert practice.counts() == (1, 2)
    with pytest.raises(ValueError):
        practice.put_tests(KEY, TestSet(entry="f", tests=[]))


def test_a_failed_card_is_left_alone_until_retried(db):
    practice = CodePractice(db)
    practice.mark_failed(OTHER, "the reference solution failed", now=NOW)
    assert practice.tests(OTHER) is None
    assert practice.missing() == [(KEY, "Top-K SKUs", practice.missing()[0][2])]
    assert [k for k, _, _ in practice.missing(retry_failed=True)] == [KEY, OTHER]
    assert practice.failed() == [(OTHER, "the reference solution failed")]
    assert "code_practice" in STORE_MODULES


def test_the_latest_attempt_is_kept(db):
    practice = CodePractice(db)
    assert practice.attempt(KEY) is None
    practice.save_attempt(KEY, "first", now=NOW)
    attempt = practice.save_attempt(KEY, "second", now=NOW)
    assert practice.attempt(KEY) == attempt
    assert attempt.code == "second" and not attempt.ok


# --- running ----------------------------------------------------------------- #


async def test_a_right_solution_passes_every_test():
    result = await run_code(TESTS, SOLUTION)
    assert result.ok and result.passed == 3
    assert [case.passed for case in result.cases] == [True, True, True]


async def test_a_wrong_solution_shows_each_test_and_what_it_printed():
    result = await run_code(TESTS, WRONG)
    assert (result.passed, result.total) == (1, 3)
    first, second, third = result.cases
    assert (first.passed, first.got, first.expected) == (False, [202], [101])
    assert second.passed and second.stdout == "k is 1\n"
    assert (third.passed, third.got, third.stdout) == (False, [9, 5], "k is 2\n")


async def test_an_error_names_its_line():
    result = await run_code(
        TESTS, "def top_k_skus(orders, k):\n    return orders[99]\n"
    )
    assert result.passed == 0
    assert result.cases[0].error == "IndexError: list index out of range (line 2)"
    broken = await run_code(TESTS, "def top_k_skus(orders, k)\n    return []\n")
    assert broken.error.startswith("the solution doesn't load: SyntaxError")


async def test_empty_or_huge_code_is_refused():
    with pytest.raises(CodeError):
        await run_code(TESTS, "   \n")
    with pytest.raises(CodeError):
        await run_code(TESTS, "#" * 20_001)


async def test_the_adapter_is_appended_to_the_readers_code():
    tests = TestSet(
        entry="check",
        tests=[Case([[1, 2]], 3)],
        adapter="def check(xs):\n    return total(xs)\n",
    )
    result = await run_code(tests, "def total(xs):\n    return sum(xs)")
    assert result.ok


# --- backfill ------------------------------------------------------------------ #


def _draft(solution: str = SOLUTION, signature: str = SIGNATURE) -> TestDraft:
    return TestDraft(
        signature=signature,
        solution=solution,
        tests=TestSet(entry=TESTS.entry, tests=TESTS.tests),
        raw={"solution": solution},
    )


async def test_backfill_keeps_only_sets_whose_solution_passes(db):
    practice = CodePractice(db)
    requests: list[DraftRequest] = []
    drafts = {KEY: [_draft()], OTHER: [_draft(WRONG), _draft(WRONG)]}

    async def write(request: DraftRequest) -> TestDraft:
        requests.append(request)
        key = KEY if request.title == "Top-K SKUs" else OTHER
        return drafts[key].pop(0)

    report = await backfill_tests(practice, write, now=lambda: NOW)
    assert (report.written, report.failed) == (1, 1)
    stored = practice.tests(KEY)
    assert stored.starter == SIGNATURE + "\n    pass\n"
    assert stored.tests == TESTS.tests
    # The failure went back once with what failed, then the card was marked.
    assert [r.title for r in requests] == ["Top-K SKUs", "Shelf Cache", "Shelf Cache"]
    assert requests[2].previous == {"solution": WRONG}
    assert "passed 1 of 3 tests" in requests[2].issues[0]
    assert practice.missing() == []
    assert practice.failed()[0][0] == OTHER
    assert (await backfill_tests(practice, write)).written == 0  # nothing left


async def test_a_writer_error_marks_the_card_and_goes_on(db):
    practice = CodePractice(db)

    async def write(request):
        if request.title == "Top-K SKUs":
            raise RuntimeError("claude -p exited 1\nusage limit")
        return _draft()

    report = await backfill_tests(practice, write)
    assert (report.written, report.failed) == (1, 1)
    assert practice.failed() == [(KEY, "claude -p exited 1")]


def test_a_test_set_reply_parses():
    draft = parse_test_set(
        {
            "signature": f"```python\n{SIGNATURE}\n```",
            "solution": SOLUTION,
            "entry": "top_k_skus",
            "entry_kind": "function",
            "test_adapter": "",
            "compare": "any_order",
            "tests": [
                {"input": "[[101, 101, 202], 1]", "expected": "[101]"},
                {"input": "[[7], 1]", "expected": "[7]"},
                {"input": "[[5, 5, 4, 4, 9], 2]", "expected": "[4, 5]"},
                {"input": "[[1, 2, 3], 3]", "expected": "[1, 2, 3]"},
            ],
        }
    )
    assert draft.signature == SIGNATURE
    assert draft.tests.compare == "any_order" and len(draft.tests.tests) == 4
    payload = render_test_set_request(DraftRequest("T", "card", {"a": 1}, ["bad"]))
    assert '"previous_attempt": {"a": 1}' in payload and '"issues": ["bad"]' in payload


# --- the card's editor ------------------------------------------------------------ #


@pytest.fixture
def client(db) -> TestClient:
    CodePractice(db).put_tests(KEY, TESTS, now=NOW)
    return TestClient(create_app(db))


def _run_url(key: str) -> str:
    return f"/items/{quote(key, safe='')}/run?from=%2F%3Fview%3Dinterview"


def test_a_card_with_tests_has_an_editor_with_its_starter_code(client):
    page = client.get(f"/i/{quote(KEY, safe='')}").text
    assert 'class="code-pad" id="code"' in page
    assert "Python · 3 tests" in page
    box = re.search(r"<textarea[^>]*data-code-box>(.*?)</textarea>", page, re.S)
    assert html.unescape(box.group(1)) == TESTS.starter
    # A card without tests (or a drill) has none.
    # A problem whose tests aren't written yet says so; a drill has no panel.
    pending = client.get(f"/i/{quote(OTHER, safe='')}").text
    assert "code-pending" in pending and "data-code-box" not in pending
    assert "code-pad" not in client.get(f"/i/{quote(DRILL, safe='')}").text


def test_running_with_js_answers_with_the_results(client, db):
    res = client.post(_run_url(KEY), data={"code": WRONG}, headers=FETCH)
    assert res.status_code == 200
    assert "data-code" in res.text and "<html" not in res.text
    assert "1 of 3 tests passed" in res.text
    assert res.text.count('class="run-case is-fail"') == 2
    assert "k is 2" in html.unescape(res.text)
    assert "<code>[5, 5, 4, 4, 9], 2</code>" in res.text  # Python-style input
    attempt = CodePractice(db).attempt(KEY)
    assert (attempt.code, attempt.passed, attempt.total) == (WRONG, 1, 3)
    # The reader reopens with the attempt and its last result.
    page = client.get(f"/i/{quote(KEY, safe='')}").text
    assert 'class="code-chip is-fail">1/3<' in page
    assert html.unescape(WRONG.rstrip("\n")) in html.unescape(page)


def test_a_passing_run_says_so(client, db):
    res = client.post(_run_url(KEY), data={"code": SOLUTION}, headers=FETCH)
    assert "All 3 tests passed" in res.text
    assert CodePractice(db).attempt(KEY).ok


def test_running_without_js_comes_back_to_the_reader(client):
    res = client.post(_run_url(KEY), data={"code": SOLUTION})
    assert res.status_code == 200
    assert "<html" in res.text and "All 3 tests passed" in res.text


def test_bad_runs_are_refused(client):
    empty = client.post(_run_url(KEY), data={"code": " "}, headers=FETCH)
    assert empty.status_code == 400 and "Write some code first." in empty.text
    assert client.post(_run_url(OTHER), data={"code": "x"}).status_code == 404
    assert client.post(_run_url("prep:nope"), data={"code": "x"}).status_code == 404
    cross = client.post(
        _run_url(KEY),
        data={"code": SOLUTION},
        headers={"Origin": "https://evil.example"},
    )
    assert cross.status_code == 403


def test_the_newest_cards_get_tests_first(db):
    newer = item_key("dsa-daily", "fresh")
    PrepItems(db).put(
        "dsa-daily",
        "Daily DSA",
        [PrepItem(newer, PROBLEM_TYPE, "Fresh", "Today's.\n\n### Pattern\nHeap", [])],
        track=DSA,
        now=NOW + timedelta(days=1),
    )
    assert [k for k, _, _ in CodePractice(db).missing()] == [newer, KEY, OTHER]


def test_a_run_offers_the_grade_right_there(client):
    passed = client.post(_run_url(KEY), data={"code": SOLUTION}, headers=FETCH).text
    assert 'class="run-grade"' in passed
    assert 'value="got" class="grade-btn g-got is-suggested"' in passed
    failed = client.post(
        _run_url(KEY),
        data={"code": "def top_k_skus(o, k):\n    return []\n"},
        headers=FETCH,
    ).text
    assert 'value="missed" class="grade-btn g-missed is-suggested"' in failed
