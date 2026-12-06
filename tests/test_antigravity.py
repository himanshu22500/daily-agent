"""The Antigravity backup for Claude Code (#274), all offline.

Fake `agy` and `claude` scripts stand in for the CLIs: they record how they
were called and print canned results.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
from datetime import datetime, timezone

import pytest
from typer.testing import CliRunner

from daily_agent import cli
from daily_agent.agents import antigravity
from daily_agent.agents.antigravity import AGY_GATE, run_agy, usage_reset
from daily_agent.agents.claude_code import (
    ACCESS_GATE,
    ACCESS_WAIT,
    PLAN_LIMIT_WAIT,
    SPEND,
    AccessLostError,
    ClaudeCodeError,
    ImageInput,
    PlanLimitError,
    backup_mode,
    claude_available,
    is_access_lost,
    run_claude,
)

T0 = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
SCHEMA = {
    "type": "object",
    "properties": {"item": {"$ref": "#/$defs/Item"}},
    "required": ["item"],
    "$defs": {"Item": {"type": "object", "properties": {"word": {"type": "string"}}}},
}

FAKE_AGY = """\
import hashlib, json, os, sys, time
argv = sys.argv[1:]
if argv[:1] == ["usage"]:
    print(os.environ.get("FAKE_AGY_USAGE", ""))
    sys.exit(0)
files = {}
for name in sorted(os.listdir(os.getcwd())):
    with open(name, "rb") as fh:
        data = fh.read()
    files[name] = data.decode() if name.endswith(".md") else hashlib.sha256(data).hexdigest()
record = {"argv": argv, "stdin": sys.stdin.read(), "cwd": os.getcwd(), "files": files}
with open(os.environ["FAKE_AGY_LOG"], "a") as fh:
    fh.write(json.dumps(record) + "\\n")
mode = os.environ.get("FAKE_AGY_MODE", "ok")
model = argv[argv.index("--model") + 1] if "--model" in argv else ""

def envelope(**fields):
    reply = {"conversation_id": "c1", "status": "SUCCESS", "response": "",
             "duration_seconds": 1.0, "num_turns": 1, "usage": {}}
    reply.update(fields)
    print(json.dumps(reply))

if mode == "sleep":
    time.sleep(30)
if mode == "quota":
    envelope(status="ERROR", error="RESOURCE_EXHAUSTED (429): Individual quota reached")
    sys.exit(1)
if mode == "error":
    envelope(status="ERROR", error="something broke\\nmore detail")
    sys.exit(1)
if mode == "crash":
    print("Error: authentication required", file=sys.stderr)
    sys.exit(2)
if mode == "unknown_model" and model:
    envelope(status="ERROR", error=f'invalid model selection (--model "{model}"): '
             f"model {model} is not recognized as a known model")
    sys.exit(1)
if mode == "trailing":
    envelope(response='Here it is.\\n{"word": "trailing"}\\n')
    sys.exit(0)
envelope(response=os.environ.get("FAKE_AGY_TEXT", "from agy"),
         structured_output=json.loads(os.environ.get("FAKE_AGY_JSON", "null")))
"""

FAKE_CLAUDE = """\
import json, os, sys
with open(os.environ["FAKE_CLAUDE_LOG"], "a") as fh:
    fh.write("call\\n")
mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
if mode == "logged_out":  # what a signed-out `claude -p` prints
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True,
                      "result": "Not logged in · Please run /login"}))
    sys.exit(1)
if mode == "bad_key_stderr":
    print("Invalid API key · Please run /login", file=sys.stderr)
    sys.exit(1)
if mode == "limit":
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True,
                      "api_error_status": 429, "result": "You've hit your limit"}))
    sys.exit(1)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "result": "from claude",
                  "structured_output": json.loads(os.environ.get("FAKE_CLAUDE_JSON", "null")),
                  "total_cost_usd": 0.1}))
"""


def _script(path, body):
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o755)
    return path


@pytest.fixture
def agy(tmp_path, monkeypatch):
    log = tmp_path / "agy-calls.jsonl"
    script = _script(tmp_path / "agy", FAKE_AGY)
    monkeypatch.setenv("DAILY_AGENT_AGY_BIN", str(script))
    monkeypatch.setenv("FAKE_AGY_LOG", str(log))
    monkeypatch.chdir(tmp_path)

    def calls() -> list[dict]:
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    return calls


@pytest.fixture
def claude(tmp_path, monkeypatch):
    log = tmp_path / "claude-calls.txt"
    script = _script(tmp_path / "claude", FAKE_CLAUDE)
    monkeypatch.setenv("DAILY_AGENT_CLAUDE_BIN", str(script))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))

    def calls() -> int:
        return len(log.read_text().splitlines()) if log.exists() else 0

    return calls


def _flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


def _prompt(call: dict) -> str:
    (text,) = [a for a in call["argv"] if a.startswith("--print=")]
    return text.removeprefix("--print=")


# --- one agy call ---------------------------------------------------------------- #
async def test_a_call_runs_agy_headless_with_the_task_in_one_prompt(agy, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_JSON", '{"item": {"word": "ok"}}')
    before = SPEND.antigravity_calls

    result = await run_agy(
        "the task", system_prompt="Be brief.", json_schema=SCHEMA, timeout=120
    )

    assert result.structured == {"item": {"word": "ok"}}
    assert result.text == "from agy" and result.cost_usd == 0.0
    assert SPEND.antigravity_calls == before + 1
    (call,) = agy()
    argv = call["argv"]
    assert _flag(argv, "--output-format") == "json"
    assert _flag(argv, "--print-timeout") == "120s"
    assert _flag(argv, "--model") == "gemini-4-hydrogen-high"
    assert "--dangerously-skip-permissions" in argv  # tools on (maintainer's call)
    assert "--disable-slash-commands" in argv
    schema = json.loads(_flag(argv, "--json-schema"))
    assert "$defs" not in schema and schema["properties"]["item"]["type"] == "object"
    assert argv[-1].startswith("--print=")  # one argument, after every flag
    prompt = _prompt(call)
    assert prompt.startswith("# Instructions\n\nBe brief.\n\n# Task\n\n")
    assert prompt.endswith("\n\nthe task") and "answer directly" in prompt
    assert call["stdin"] == ""  # closed, not an open pipe
    assert call["cwd"] != os.getcwd() and not os.path.exists(call["cwd"])
    assert call["files"] == {}


async def test_the_model_can_be_set(agy, monkeypatch):
    monkeypatch.setenv("DAILY_AGENT_ANTIGRAVITY_MODEL", "gemini-4-hydrogen-medium")
    await run_agy("x", system_prompt="s")
    assert _flag(agy()[0]["argv"], "--model") == "gemini-4-hydrogen-medium"


async def test_images_are_files_in_the_runs_folder(agy):
    png, jpeg = b"\x89PNG fake", b"\xff\xd8 fake"
    await run_agy(
        "describe them",
        system_prompt="s",
        images=[ImageInput("image/png", png), ImageInput("image/jpeg", jpeg)],
    )
    (call,) = agy()
    assert call["files"] == {
        "image-1.png": hashlib.sha256(png).hexdigest(),
        "image-2.jpg": hashlib.sha256(jpeg).hexdigest(),
    }
    assert "in this order: image-1.png, image-2.jpg" in _prompt(call)


async def test_a_prompt_too_long_for_one_argument_goes_in_a_file(agy, monkeypatch):
    monkeypatch.setattr(antigravity, "INLINE_LIMIT", 100)
    await run_agy("a long task " * 20, system_prompt="The rules.")
    (call,) = agy()
    written = call["files"]["task.md"]
    assert (
        written.startswith("# Instructions\n\nThe rules.") and "a long task" in written
    )
    assert "task.md" in _prompt(call) and "a long task" not in _prompt(call)


async def test_web_research_is_allowed_when_the_call_asks_for_it(agy):
    await run_agy("research Acme", system_prompt="s", tools=("WebSearch", "WebFetch"))
    prompt = _prompt(agy()[0])
    assert "Search and read the web" in prompt and "answer directly" not in prompt


async def test_structured_answer_read_from_the_reply_when_not_given(agy, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_MODE", "trailing")
    result = await run_agy("x", system_prompt="s", json_schema=SCHEMA)
    assert result.structured == {"word": "trailing"}


async def test_missing_structured_output_is_an_error(agy):
    with pytest.raises(ClaudeCodeError, match="no structured output"):
        await run_agy("x", system_prompt="s", json_schema=SCHEMA)


async def test_failures_surface_as_claude_code_errors(agy, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_MODE", "error")
    with pytest.raises(ClaudeCodeError, match=r"^antigravity error: something broke$"):
        await run_agy("x", system_prompt="s")
    monkeypatch.setenv("FAKE_AGY_MODE", "crash")
    with pytest.raises(ClaudeCodeError, match="agy exited 2: Error: authentication"):
        await run_agy("x", system_prompt="s")
    assert AGY_GATE.paused_until() is None  # neither is a quota error


async def test_a_quota_error_pauses_until_the_reset_agy_reports(agy, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_MODE", "quota")
    monkeypatch.setenv(
        "FAKE_AGY_USAGE",
        "Gemini Models\tWeekly Limit Remaining\t40%\t2026-11-05T09:00:00Z\n"
        "Gemini Models\tFive Hour Limit Remaining\t0%\t2026-11-01T12:30:00Z",
    )
    monkeypatch.setattr(AGY_GATE, "clock", lambda: T0)

    with pytest.raises(PlanLimitError) as raised:
        await run_agy("x", system_prompt="s")
    resets = datetime(2026, 11, 1, 12, 31, tzinfo=timezone.utc)
    assert raised.value.resets_at == resets
    assert not isinstance(raised.value, AccessLostError)

    with pytest.raises(PlanLimitError, match="Antigravity limit: paused until"):
        await run_agy("x", system_prompt="s")
    assert len(agy()) == 1  # the second call never started agy


async def test_a_quota_error_without_a_reset_waits_the_default(agy, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_MODE", "quota")
    monkeypatch.setattr(AGY_GATE, "clock", lambda: T0)
    with pytest.raises(PlanLimitError) as raised:
        await run_agy("x", system_prompt="s")
    assert raised.value.resets_at == T0 + PLAN_LIMIT_WAIT


async def test_an_unknown_model_is_retried_on_agys_default(agy, monkeypatch, caplog):
    monkeypatch.setenv("FAKE_AGY_MODE", "unknown_model")
    monkeypatch.setenv("DAILY_AGENT_ANTIGRAVITY_MODEL", "gemini-retired")
    with caplog.at_level(logging.WARNING):
        result = await run_agy("x", system_prompt="s")
    assert result.text == "from agy"
    first, second = agy()
    assert _flag(first["argv"], "--model") == "gemini-retired"
    assert "--model" not in second["argv"]
    assert "doesn't know model 'gemini-retired'" in caplog.text


async def test_a_hung_call_is_killed(agy, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_MODE", "sleep")
    monkeypatch.setattr(antigravity, "_GRACE_SECONDS", 0.0)
    with pytest.raises(ClaudeCodeError, match="timed out"):
        await run_agy("x", system_prompt="s", timeout=0.5)


async def test_a_missing_agy_is_reported(tmp_path, monkeypatch):
    monkeypatch.setenv("DAILY_AGENT_AGY_BIN", str(tmp_path / "nope"))
    with pytest.raises(ClaudeCodeError, match="agy CLI not found"):
        await run_agy("x", system_prompt="s")


def test_usage_reset_takes_the_latest_used_up_limit():
    usage = (
        "Gemini Models\tWeekly Limit Remaining\t0%\t2026-11-04T00:00:00Z\n"
        "Gemini Models\tFive Hour Limit Remaining\t0%\t2026-11-01T12:00:00Z\n"
        "Other\tFive Hour Limit Remaining\t80%\t2026-11-09T00:00:00Z\n"
    )
    assert usage_reset(usage, now=T0) == datetime(
        2026, 11, 4, 0, 1, tzinfo=timezone.utc
    )
    assert (
        usage_reset("Gemini Models\tWeekly\t100%\t2026-11-04T00:00:00Z", now=T0) is None
    )
    assert usage_reset("Gemini\tFive Hour\t0%\t2026-10-01T00:00:00Z", now=T0) is None
    assert usage_reset("", now=T0) is None


# --- when the backup answers ------------------------------------------------------ #
def test_backup_mode_reads_the_setting(monkeypatch):
    for raw, mode in [("", "off"), ("off", "off"), ("on", "auto"), ("auto", "auto"),
                      ("ALWAYS", "always"), ("sometimes", "off")]:  # fmt: skip
        monkeypatch.setenv("DAILY_AGENT_ANTIGRAVITY", raw)
        assert backup_mode() == mode, raw


def test_lost_access_messages():
    for text in ["Not logged in · Please run /login", "Invalid API key · Please run /login",
                 "OAuth token has expired. Please obtain a new token",
                 "Your account does not have access to Claude Code"]:  # fmt: skip
        assert is_access_lost(text), text
    assert is_access_lost("", status=401) and is_access_lost("", status="403")
    assert not is_access_lost("You've hit your limit · resets 4am", status=429)
    assert not is_access_lost("claude returned no structured output")


async def test_off_uses_claude_only(agy, claude):
    result = await run_claude("x", model="claude-code:opus", system_prompt="s")
    assert result.text == "from claude" and claude() == 1 and agy() == []


async def test_always_sends_every_call_to_agy(agy, claude, monkeypatch):
    monkeypatch.setenv("DAILY_AGENT_ANTIGRAVITY", "always")
    result = await run_claude("x", model="claude-code:opus", system_prompt="s")
    assert result.text == "from agy" and claude() == 0 and len(agy()) == 1


async def test_auto_takes_over_while_claude_code_is_signed_out(
    agy, claude, monkeypatch, caplog
):
    monkeypatch.setenv("DAILY_AGENT_ANTIGRAVITY", "auto")
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "logged_out")
    with caplog.at_level(logging.WARNING):
        first = await run_claude("one", model="claude-code:opus", system_prompt="s")
    assert first.text == "from agy" and claude() == 1
    assert "Claude Code unavailable (claude error: Not logged in" in caplog.text
    assert "The Antigravity backup answers until" in caplog.text
    assert ACCESS_GATE.paused_until() is not None

    second = await run_claude("two", model="claude-code:opus", system_prompt="s")
    assert second.text == "from agy" and claude() == 1  # Claude isn't retried yet
    assert [_prompt(c).endswith(w) for c, w in zip(agy(), ["one", "two"])] == [True] * 2

    ACCESS_GATE.reset()  # the pause is over: Claude is tried again
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ok")
    third = await run_claude("three", model="claude-code:opus", system_prompt="s")
    assert third.text == "from claude" and claude() == 2


async def test_auto_answers_with_agy_when_claude_isnt_installed(
    agy, monkeypatch, tmp_path
):
    monkeypatch.setenv("DAILY_AGENT_ANTIGRAVITY", "auto")
    monkeypatch.setenv("DAILY_AGENT_CLAUDE_BIN", str(tmp_path / "no-claude"))
    result = await run_claude("x", model="claude-code:opus", system_prompt="s")
    assert result.text == "from agy"


async def test_auto_still_waits_out_the_plan_limit(agy, claude, monkeypatch):
    monkeypatch.setenv("DAILY_AGENT_ANTIGRAVITY", "auto")
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "limit")
    with pytest.raises(PlanLimitError) as raised:
        await run_claude("x", model="claude-code:opus", system_prompt="s")
    assert not isinstance(raised.value, AccessLostError) and agy() == []


async def test_signed_out_work_waits_instead_of_failing(claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "logged_out")
    monkeypatch.setattr(ACCESS_GATE, "clock", lambda: T0)
    with pytest.raises(AccessLostError) as raised:  # a PlanLimitError: no try counted
        await run_claude("x", model="claude-code:opus", system_prompt="s")
    assert isinstance(raised.value, PlanLimitError)
    assert raised.value.resets_at == T0 + ACCESS_WAIT
    with pytest.raises(AccessLostError, match="Claude Code unavailable: paused until"):
        await run_claude("x", model="claude-code:opus", system_prompt="s")
    assert claude() == 1  # the second call failed fast


async def test_a_bad_credential_on_stderr_counts_as_lost_access(claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "bad_key_stderr")
    with pytest.raises(AccessLostError):
        await run_claude("x", model="claude-code:opus", system_prompt="s")


async def test_auto_without_agy_waits_like_off(claude, monkeypatch):
    monkeypatch.setenv("DAILY_AGENT_ANTIGRAVITY", "auto")  # agy: conftest's missing one
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "logged_out")
    with pytest.raises(AccessLostError):
        await run_claude("x", model="claude-code:opus", system_prompt="s")


def test_claude_available_follows_the_backup(agy, claude, monkeypatch, tmp_path):
    missing = str(tmp_path / "missing")
    assert claude_available()  # claude installed, backup off
    monkeypatch.setenv("DAILY_AGENT_ANTIGRAVITY", "always")
    assert claude_available()
    monkeypatch.setenv("DAILY_AGENT_AGY_BIN", missing)
    assert not claude_available()  # always needs agy
    monkeypatch.setenv("DAILY_AGENT_ANTIGRAVITY", "auto")
    assert claude_available()  # claude is enough
    monkeypatch.setenv("DAILY_AGENT_CLAUDE_BIN", missing)
    assert not claude_available()
    monkeypatch.setenv("DAILY_AGENT_AGY_BIN", str(tmp_path / "agy"))
    assert claude_available()  # agy alone, in auto
    monkeypatch.setenv("DAILY_AGENT_ANTIGRAVITY", "off")
    assert not claude_available()  # agy alone isn't used when off


# --- daily-agent backup check ----------------------------------------------------- #
def _check(monkeypatch, tmp_path):
    monkeypatch.setenv("DAILY_AGENT_DB_PATH", str(tmp_path / "t.db"))
    cli.get_settings.cache_clear()
    try:
        return CliRunner().invoke(cli.app, ["backup", "check"])
    finally:
        cli.get_settings.cache_clear()


def test_backup_check_runs_both_and_shows_the_quota(agy, claude, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_AGY_JSON", '{"word": "ready"}')
    monkeypatch.setenv("FAKE_CLAUDE_JSON", '{"word": "ready"}')
    monkeypatch.setenv(
        "FAKE_AGY_USAGE",
        "Gemini Models\tWeekly Limit Remaining\t90%\t2026-12-13T21:03:39Z",
    )
    result = _check(monkeypatch, tmp_path)
    assert result.exit_code == 0, result.output
    assert "Backup mode: off" in result.output
    assert "Claude Code: ok, answered" in result.output
    assert "Antigravity: ok, answered" in result.output
    assert "quota: Gemini Models  Weekly Limit Remaining  90%" in result.output


def test_backup_check_fails_when_the_backup_cant_answer(
    agy, claude, monkeypatch, tmp_path
):
    monkeypatch.setenv("FAKE_CLAUDE_JSON", '{"word": "ready"}')
    monkeypatch.setenv("FAKE_AGY_MODE", "crash")
    result = _check(monkeypatch, tmp_path)
    assert result.exit_code == 1
    assert "Antigravity: FAILED, agy exited 2" in result.output
    assert "The backup isn't ready" in result.output


def test_backup_check_without_agy(claude, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_CLAUDE_JSON", '{"word": "ready"}')
    result = _check(monkeypatch, tmp_path)
    assert result.exit_code == 1 and "Antigravity: not installed" in result.output
