"""Write and test your own solution to a DSA problem card (#164).

A DSA problem card (``dsa``) can carry a **test set**: the entry the tests
call, the test cases, how results compare, an optional adapter (linked-list or
tree builders appended to the code under test), and starter code. The reader
writes a solution in the card's editor and runs it against the tests on the
feed server, in the same isolated child Python that checks a writer's
solution (``feed/dsa_check.py``).

Test sets come from two places:

- the daily DSA writer (``feed/dsa_daily.py``) keeps the tests its problem's
  optimal solution passed, so every new daily problem can be coded;
- ``backfill_tests`` writes one for older cards (the Blinkit pack, earlier
  daily problems) with Claude: a signature, a reference solution and tests,
  kept only when the reference solution passes them. A card that fails twice
  is marked, so it isn't retried on every pass.

Each card keeps the reader's latest attempt (``prep_code_attempts``): the code,
when it ran and how many tests passed, so the editor reopens where they left
off, on any device.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sqlmodel import Field, SQLModel, select

from ..db import conflict_insert, create_tables, make_engine, session_scope
from .dsa_check import (
    ANY_ORDER,
    CLASS,
    EXACT,
    FUNCTION,
    Case,
    CheckResult,
    check_solution,
)
from .insights_store import InsightRow
from .prep_tracks import PROBLEM_TYPE

MAX_CODE_CHARS = 20_000
KEEP_OUTPUT = 2_000  # characters of print output kept per test
RUN_TIMEOUT_SECONDS = 10.0
WRITER, BACKFILL = "writer", "backfill"

_TYPING = ("Optional", "List", "Dict", "Tuple", "Set", "Deque", "Any", "Union")


class CodeTestRow(SQLModel, table=True):
    __tablename__ = "prep_code_tests"

    key: str = Field(primary_key=True)  # the card's insight key
    entry: str = ""
    kind: str = FUNCTION
    compare: str = EXACT
    adapter: str = ""
    starter: str = ""
    tests: str = ""  # JSON [[args, expected], ...]; "" when writing one failed
    origin: str = WRITER
    error: str = ""
    created_at: str


class CodeAttemptRow(SQLModel, table=True):
    __tablename__ = "prep_code_attempts"

    key: str = Field(primary_key=True)
    code: str
    ran_at: str
    passed: int = 0
    total: int = 0
    error: str = ""


@dataclass(frozen=True)
class TestSet:
    __test__ = False  # not a pytest class

    entry: str
    tests: list[Case]
    kind: str = FUNCTION
    compare: str = EXACT
    adapter: str = ""
    starter: str = ""

    def code_under_test(self, code: str) -> str:
        """The reader's code, plus the adapter when there is one."""
        if not self.adapter:
            return code
        return f"{code.rstrip()}\n\n\n{self.adapter}\n"


@dataclass(frozen=True)
class Attempt:
    key: str
    code: str
    ran_at: datetime
    passed: int
    total: int
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and self.total > 0 and self.passed == self.total


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _aware(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


# --- starter code ---------------------------------------------------------- #


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def node_classes(solution: str) -> str:
    """The node classes (``ListNode``, ``TreeNode``) a solution defines, as
    written: a reader's code needs them for the tests' adapter."""
    try:
        tree = ast.parse(solution)
    except SyntaxError:
        return ""
    blocks = [
        ast.get_source_segment(solution, node) or ""
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name.endswith("Node")
    ]
    return "\n\n\n".join(b for b in blocks if b)


def starter_code(signature: str, kind: str = FUNCTION, *, prelude: str = "") -> str:
    """Code to start from: the signature with ``pass`` bodies, the typing
    names it uses imported, and ``prelude`` (e.g. node classes) first.

    A class signature may list its methods unindented ("the class line and
    its methods' def lines"); they're indented under the class.
    """
    lines = [line.rstrip() for line in signature.strip("\n").splitlines()]
    lines = [line for line in lines if line.strip()]
    if not lines:
        return ""
    if kind == CLASS:
        in_class = False
        for i, line in enumerate(lines):
            if line.startswith("class "):
                in_class = True
            elif in_class and _indent(line) == 0 and line.lstrip().startswith("def "):
                lines[i] = "    " + line
    out: list[str] = []
    for i, line in enumerate(lines):
        out.append(line)
        if not line.endswith(":"):
            continue
        following = lines[i + 1] if i + 1 < len(lines) else ""
        if following and _indent(following) > _indent(line):
            continue
        out.append(" " * (_indent(line) + 4) + "pass")
        if following and line.lstrip().startswith("def "):
            out.append("")
    body = "\n".join(out).rstrip()
    used = [name for name in _TYPING if re.search(rf"\b{name}\b", body)]
    head = []
    if used:
        head.append(f"from typing import {', '.join(used)}")
    if prelude.strip():
        head.append(prelude.strip())
    return "\n\n\n".join([*head, body]) + "\n"


# --- storage ----------------------------------------------------------------- #


def _dump_tests(tests: Sequence[Case]) -> str:
    return json.dumps([[case.args, case.expected] for case in tests])


def _load_tests(raw: str) -> list[Case]:
    return [Case(args, expected) for args, expected in json.loads(raw or "[]")]


class CodePractice:
    def __init__(self, db_path: str | Path) -> None:
        self._engine = make_engine(str(db_path))
        create_tables(self._engine, CodeTestRow, CodeAttemptRow)

    # test sets
    def put_tests(
        self,
        key: str,
        tests: TestSet,
        *,
        origin: str = WRITER,
        now: datetime | None = None,
    ) -> None:
        if not tests.tests:
            raise ValueError("a test set needs tests")
        if tests.kind not in (FUNCTION, CLASS) or tests.compare not in (
            EXACT,
            ANY_ORDER,
        ):
            raise ValueError("unknown entry kind or compare mode")
        values = dict(
            entry=tests.entry,
            kind=tests.kind,
            compare=tests.compare,
            adapter=tests.adapter,
            starter=tests.starter,
            tests=_dump_tests(tests.tests),
            origin=origin,
            error="",
            created_at=_iso(now or datetime.now(timezone.utc)),
        )
        self._upsert(key, values)

    def mark_failed(self, key: str, error: str, *, now: datetime | None = None) -> None:
        """Writing a test set for ``key`` failed: don't try again by itself."""
        self._upsert(
            key,
            dict(
                tests="",
                origin=BACKFILL,
                error=error[:500],
                created_at=_iso(now or datetime.now(timezone.utc)),
            ),
        )

    def _upsert(self, key: str, values: dict) -> None:
        with session_scope(self._engine) as session:
            session.execute(
                conflict_insert(session, CodeTestRow)
                .values(key=key, **values)
                .on_conflict_do_update(index_elements=["key"], set_=values)
            )

    def tests(self, key: str) -> TestSet | None:
        with session_scope(self._engine) as session:
            row = session.get(CodeTestRow, key)
        if row is None or not row.tests:
            return None
        return TestSet(
            entry=row.entry,
            tests=_load_tests(row.tests),
            kind=row.kind,
            compare=row.compare,
            adapter=row.adapter,
            starter=row.starter,
        )

    def missing(
        self, *, limit: int | None = None, retry_failed: bool = False
    ) -> list[tuple[str, str, str]]:
        """``(key, title, text)`` of DSA problem cards with no test set,
        newest first (the daily problems the reader is on); with
        ``retry_failed`` also the ones that failed."""
        with session_scope(self._engine) as session:
            done = select(CodeTestRow.key)
            if retry_failed:
                done = done.where(CodeTestRow.tests != "")
            query = (
                select(InsightRow.key, InsightRow.title, InsightRow.text)
                .where(InsightRow.type == PROBLEM_TYPE)
                .where(InsightRow.key.not_in(done))
                .order_by(InsightRow.captured_at.desc(), InsightRow.key)
            )
            if limit is not None:
                query = query.limit(limit)
            rows = session.exec(query).all()
        return [(key, title or "", text) for key, title, text in rows]

    def failed(self) -> list[tuple[str, str]]:
        """``(key, error)`` for cards whose test set couldn't be written."""
        with session_scope(self._engine) as session:
            rows = session.exec(
                select(CodeTestRow.key, CodeTestRow.error).where(
                    CodeTestRow.tests == ""
                )
            ).all()
        return [(key, error) for key, error in rows]

    def counts(self) -> tuple[int, int]:
        """``(problems with a test set, DSA problems)``."""
        with session_scope(self._engine) as session:
            problems = set(
                session.exec(
                    select(InsightRow.key).where(InsightRow.type == PROBLEM_TYPE)
                ).all()
            )
            ready = set(
                session.exec(
                    select(CodeTestRow.key).where(CodeTestRow.tests != "")
                ).all()
            )
        return len(problems & ready), len(problems)

    # attempts
    def attempt(self, key: str) -> Attempt | None:
        with session_scope(self._engine) as session:
            row = session.get(CodeAttemptRow, key)
        if row is None:
            return None
        return Attempt(
            row.key, row.code, _aware(row.ran_at), row.passed, row.total, row.error
        )

    def save_attempt(
        self,
        key: str,
        code: str,
        result: CheckResult | None = None,
        *,
        now: datetime | None = None,
    ) -> Attempt:
        """Keep ``code`` as the card's latest attempt (with how it ran)."""
        moment = now or datetime.now(timezone.utc)
        values = dict(
            code=code,
            ran_at=_iso(moment),
            passed=result.passed if result else 0,
            total=result.total if result else 0,
            error=(result.error if result else "")[:500],
        )
        with session_scope(self._engine) as session:
            session.execute(
                conflict_insert(session, CodeAttemptRow)
                .values(key=key, **values)
                .on_conflict_do_update(index_elements=["key"], set_=values)
            )
        return Attempt(
            key, code, moment, values["passed"], values["total"], values["error"]
        )


class CodeError(ValueError):
    """The code can't be run as sent (empty, too long, no tests)."""


async def run_code(
    tests: TestSet,
    code: str,
    *,
    timeout: float = RUN_TIMEOUT_SECONDS,
) -> CheckResult:
    """Run the reader's ``code`` against ``tests``, isolated, keeping prints."""
    if not code.strip():
        raise CodeError("Write some code first.")
    if len(code) > MAX_CODE_CHARS:
        raise CodeError(f"That's over {MAX_CODE_CHARS:,} characters.")
    return await check_solution(
        tests.code_under_test(code),
        tests.tests,
        entry=tests.entry,
        kind=tests.kind,
        compare=tests.compare,
        timeout=timeout,
        keep_output=KEEP_OUTPUT,
    )


# --- backfill: test sets for older cards ------------------------------------- #


@dataclass(frozen=True)
class TestDraft:
    """What Claude writes for an older card: a signature, a reference
    solution and tests (``agents/dsa_writer.write_test_set``)."""

    __test__ = False  # not a pytest class

    signature: str
    solution: str
    tests: TestSet
    raw: dict = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class DraftRequest:
    title: str
    text: str  # the card: statement, then its revealed steps
    previous: dict | None = None
    issues: list[str] = field(default_factory=list)


DraftWriter = Callable[[DraftRequest], Awaitable[TestDraft]]


@dataclass
class BackfillReport:
    written: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)


async def _check_draft(draft: TestDraft) -> list[str]:
    result = await check_solution(
        draft.tests.code_under_test(draft.solution),
        draft.tests.tests,
        entry=draft.tests.entry,
        kind=draft.tests.kind,
        compare=draft.tests.compare,
    )
    if result.ok:
        return []
    if result.error:
        return [f"the reference solution failed: {result.error}"]
    return [
        f"the reference solution passed {result.passed} of {result.total} tests",
        *result.failures[:5],
    ]


async def backfill_tests(
    practice: CodePractice,
    write: DraftWriter,
    *,
    limit: int | None = None,
    retry_failed: bool = False,
    check: Callable[[TestDraft], Awaitable[list[str]]] = _check_draft,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> BackfillReport:
    """Write test sets for up to ``limit`` DSA cards that have none.

    Each draft's reference solution must pass its tests; a failure goes back
    to Claude once with what failed, and a second failure marks the card.
    """
    report = BackfillReport()
    for key, title, text in practice.missing(limit=limit, retry_failed=retry_failed):
        request = DraftRequest(title=title, text=text)
        try:
            draft = await write(request)
            issues = await check(draft)
            if issues:
                draft = await write(
                    DraftRequest(title, text, previous=draft.raw, issues=issues)
                )
                issues = await check(draft)
        except Exception as exc:  # noqa: BLE001 - one card never stops the rest
            issues = [str(exc).splitlines()[0] if str(exc) else type(exc).__name__]
        if issues:
            practice.mark_failed(key, "; ".join(issues), now=now())
            report.failed += 1
            report.errors.append(f"{key}: {'; '.join(issues)}")
            continue
        tests = draft.tests
        if not tests.starter:
            tests = TestSet(
                entry=tests.entry,
                tests=tests.tests,
                kind=tests.kind,
                compare=tests.compare,
                adapter=tests.adapter,
                starter=starter_code(
                    draft.signature,
                    tests.kind,
                    prelude=node_classes(draft.solution) if tests.adapter else "",
                ),
            )
        practice.put_tests(key, tests, origin=BACKFILL, now=now())
        report.written += 1
    return report
