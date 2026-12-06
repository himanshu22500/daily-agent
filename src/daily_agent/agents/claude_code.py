"""Run model work through the local Claude Code CLI (issue #95).

``claude-code:<model>`` model strings (e.g. ``claude-code:sonnet``,
``claude-code:haiku``) run headless ``claude -p`` with the Mac's signed-in
Claude Code, instead of an API key or cloud credentials that expire.

Every call is locked down, because prompts carry untrusted transcript text:

- ``--tools ""``: no tools at all (no shell, no file access, no web);
  ``--strict-mcp-config`` with no config: no MCP servers.
- ``disableAllHooks``: the user's ``SessionEnd`` hook would otherwise start a
  flush that calls ``claude`` again.
- ``--no-session-persistence``: no transcript is written, so the sweep never
  reads its own prompts back as a "session".
- ``--system-prompt`` replaces Claude Code's agent prompt with the task's, and
  the run happens in an empty directory, so no project ``CLAUDE.md`` is loaded.
- ``ANTHROPIC_API_KEY``/``ANTHROPIC_AUTH_TOKEN`` are not passed on, so the
  call always uses Claude Code's own sign-in.

Images (issue #107) are sent as base64 image blocks in a single
``--input-format stream-json`` user message, so the model can read them
without being given any tool to open files.

The Claude plan's usage limit (issue #259): a reply saying the limit was hit
("You've hit your 5-hour limit · resets 4:40am (Asia/Calcutta)", or a bare 429)
raises ``PlanLimitError`` with the reset time, and pauses ``PLAN_GATE`` until
then. While it's paused every call fails fast with ``PlanLimitError`` without
starting ``claude``, so the background loops wait instead of burning attempts.

Lost access (issue #274): "Not logged in · Please run /login", an expired or
revoked token, or an account without Claude Code raises ``AccessLostError`` (a
``PlanLimitError``) and pauses ``ACCESS_GATE`` for ``ACCESS_WAIT``, so queued
work waits the same way instead of being marked failed.

The Antigravity backup (issue #274, ``agents/antigravity.py``):
``DAILY_AGENT_ANTIGRAVITY`` (``backup_mode``) is ``off`` (the default: Claude
only), ``auto`` (Claude first, and ``agy -p`` while Claude Code has lost access
or isn't installed; not for the plan limit, which only pauses), or ``always``
(every call goes to ``agy``). ``run_claude`` routes the call, so the writers
work unchanged on either.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Sequence
from zoneinfo import ZoneInfo

_LOG = logging.getLogger(__name__)

PREFIX = "claude-code:"
DEFAULT_TIMEOUT_SECONDS = 300.0
# Dropped from the child's environment:
# - set by a parent Claude Code session (e.g. when the SessionEnd hook runs a
#   flush); a child `claude -p` must start as a fresh top-level run;
# - API credentials, which would override Claude Code's own sign-in. The CLI
#   loads `.env` into the environment, and a stale key there turned every
#   background call into "401 Invalid API key" (issue #97). Claude Code's own
#   settings (e.g. `apiKeyHelper`) still apply.
_DROPPED_VARS = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SSE_PORT",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
)


# What Claude accepts as image input.
IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")


class ClaudeCodeError(RuntimeError):
    """``claude -p`` failed, timed out, or returned no usable output."""


class PlanLimitError(ClaudeCodeError):
    """The Claude plan's usage limit was hit: no call works until ``resets_at``.

    Work that counts attempts puts the item back without counting one."""

    def __init__(self, message: str, *, resets_at: datetime) -> None:
        super().__init__(message)
        self.resets_at = resets_at


class AccessLostError(PlanLimitError):
    """Claude Code can't be used (signed out, a revoked token, no access on the
    account): like the plan limit, the work waits for ``resets_at`` instead of
    counting a failed attempt (#274)."""


# --- the plan's usage limit (#259) ------------------------------------------------ #
# How long to pause when the reply doesn't say when the limit resets, and the
# longest pause believed (a weekly limit resets within 7 days).
PLAN_LIMIT_WAIT = timedelta(minutes=30)
MAX_PLAN_WAIT = timedelta(days=8)
_RESET_MARGIN = timedelta(minutes=1)  # resume just after the reset, not before

_LIMIT_HIT = re.compile(
    r"hit your\b[^.\n]{0,40}\blimit"
    r"|\b(?:usage|5-hour|weekly|session|daily|plan|opus|sonnet)\s+limit\b",
    re.IGNORECASE,
)
# "resets 4:40am (Asia/Calcutta)", "resets 3pm", "resets Dec 7, 4am (UTC)",
# "resets at 16:00".
_RESETS = re.compile(
    r"\bresets\s+(?:at\s+)?"
    r"(?:(?P<month>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2}),?\s+(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>[ap])?\.?m?\.?"
    r"(?:\s*\((?P<zone>[^)]+)\))?",
    re.IGNORECASE,
)
_EPOCH = re.compile(r"\|\s*(\d{10})\b")  # "Claude AI usage limit reached|1764900000"
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def is_plan_limit(text: str, status: Any = None) -> bool:
    """Whether a failed call's message (or HTTP ``status``) says the plan's
    usage limit was hit."""
    if str(status or "").strip() == "429":
        return True
    return bool(_LIMIT_HIT.search(text) or (_RESETS.search(text) and "limit" in text))


# --- lost access (#274) ----------------------------------------------------------- #
# How long Claude work pauses when Claude Code has lost access, before it's
# tried again (the backup, in `auto`, answers meanwhile).
ACCESS_WAIT = timedelta(minutes=30)
# "Not logged in · Please run /login" (what a signed-out `claude -p` says),
# "Invalid API key · Please run /login", "OAuth token has expired", ...
_ACCESS_LOST = re.compile(
    r"not logged in|please run /login|invalid api key"
    r"|oauth token (?:has )?(?:expired|been revoked|revoked)"
    r"|does not have access to claude|credit balance is too low"
    r"|organization has been disabled|authentication_error",
    re.IGNORECASE,
)


def is_access_lost(text: str, status: Any = None) -> bool:
    """Whether a failed call says Claude Code can't be used at all: signed out,
    a bad or expired credential, no access (HTTP 401 / 403)."""
    if str(status or "").strip() in ("401", "403"):
        return True
    return bool(_ACCESS_LOST.search(text))


# Old zone names Claude Code may print (it reads the zone from the OS), and the
# current name of each: a system without the old links (CI's Ubuntu) has only
# the current one.
_ZONE_ALIASES = {
    "asia/calcutta": "Asia/Kolkata",
    "asia/katmandu": "Asia/Kathmandu",
    "asia/saigon": "Asia/Ho_Chi_Minh",
    "asia/rangoon": "Asia/Yangon",
    "asia/dacca": "Asia/Dhaka",
    "europe/kiev": "Europe/Kyiv",
}


def _zone(name: str | None, now: datetime) -> tzinfo:
    if name:
        name = name.strip()
        for candidate in (name, _ZONE_ALIASES.get(name.lower(), "")):
            if not candidate:
                continue
            try:
                return ZoneInfo(candidate)
            except (KeyError, ValueError):  # ZoneInfoNotFoundError is a KeyError
                continue
    return now.astimezone().tzinfo or timezone.utc  # this machine's zone


def plan_reset(text: str, *, now: datetime) -> datetime | None:
    """When the limit resets, read from the message (UTC); ``None`` if it
    doesn't say, or says something unbelievable."""
    epoch = _EPOCH.search(text)
    if epoch:
        moment = datetime.fromtimestamp(int(epoch.group(1)), tz=timezone.utc)
    else:
        found = _RESETS.search(text)
        if not found:
            return None
        hour, minute = int(found["hour"]), int(found["minute"] or 0)
        half = (found["half"] or "").lower()
        if half:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if half == "p" else 0)
        if hour > 23 or minute > 59:
            return None
        zone = _zone(found["zone"], now)
        local = now.astimezone(zone)
        if found["month"]:
            month = found["month"].lower()
            if month not in _MONTHS:
                return None
            try:
                moment = datetime(
                    local.year,
                    _MONTHS.index(month) + 1,
                    int(found["day"]),
                    hour,
                    minute,
                    tzinfo=zone,
                )
            except ValueError:
                return None
            if moment < local - timedelta(days=1):  # "Jan 2" read on Dec 30
                moment = moment.replace(year=local.year + 1)
        else:
            moment = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if moment <= local:
                moment += timedelta(days=1)
    moment = moment.astimezone(timezone.utc)
    if not now < moment <= now + MAX_PLAN_WAIT:
        return None
    return moment + _RESET_MARGIN


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _shown(moment: datetime) -> str:
    """A reset time for the log, in this machine's zone."""
    return moment.astimezone().strftime("%H:%M %Z (%Y-%m-%d)")


class PlanGate:
    """Process-wide pause for Claude calls while the plan's limit holds.

    ``limit_hit`` pauses it (one log line); ``check`` raises ``PlanLimitError``
    while paused, and logs one line when the pause is over. Subclasses pause
    other work the same way (``AccessGate``; Antigravity's quota)."""

    HIT = "Claude plan limit hit (%s): pausing Claude work until %s."
    OVER = "Claude plan limit has reset: resuming Claude work."
    PAUSED = "Claude plan limit: paused until {}"
    ERROR: type[PlanLimitError] = PlanLimitError
    WAIT = PLAN_LIMIT_WAIT  # when the reply doesn't say

    def __init__(self, clock=_now) -> None:
        self.clock = clock
        self._until: datetime | None = None

    def paused_until(self, now: datetime | None = None) -> datetime | None:
        """The reset time while paused; ``None`` once it's passed."""
        until = self._until
        if until is None:
            return None
        if (now or self.clock()) < until:
            return until
        self._until = None
        _LOG.warning(self.OVER)
        return None

    def limit_hit(
        self,
        detail: str,
        *,
        text: str = "",
        now: datetime | None = None,
        until: datetime | None = None,
    ) -> PlanLimitError:
        """Pause until ``until``, else the reset that ``detail`` (or the whole
        reply, ``text``) names, else for ``WAIT``; the error to raise."""
        moment = now or self.clock()
        until = (
            until or plan_reset(f"{detail}\n{text}", now=moment) or moment + self.WAIT
        )
        current = self.paused_until(moment)
        if current is None:
            _LOG.warning(self.HIT, detail[:120], _shown(until))
        if current is None or until > current:
            self._until = until
        return self.ERROR(detail, resets_at=self._until or until)

    def check(self, now: datetime | None = None) -> None:
        """Raise ``PlanLimitError`` while paused."""
        until = self.paused_until(now)
        if until is not None:
            raise self.ERROR(self.PAUSED.format(_shown(until)), resets_at=until)

    def reset(self) -> None:
        self._until = None


class AccessGate(PlanGate):
    """Process-wide pause for Claude calls while Claude Code has lost access
    (#274): tried again after ``ACCESS_WAIT``."""

    HIT = "Claude Code unavailable (%s): pausing Claude work until %s."
    OVER = "Claude Code pause is over: trying Claude again."
    PAUSED = "Claude Code unavailable: paused until {}"
    ERROR = AccessLostError
    WAIT = ACCESS_WAIT


PLAN_GATE = PlanGate()
ACCESS_GATE = AccessGate()


@dataclass(frozen=True)
class ClaudeResult:
    text: str
    structured: Any
    cost_usd: float


@dataclass(frozen=True)
class ImageInput:
    media_type: str  # one of IMAGE_TYPES
    data: bytes


@dataclass
class Spend:
    """Running totals for this process (what Claude Code reports per call)."""

    calls: int = 0
    cost_usd: float = 0.0
    antigravity_calls: int = 0  # the backup (#274) reports no cost


SPEND = Spend()

# --- the Antigravity backup (#274) ------------------------------------------------ #
BACKUP_MODES = ("off", "auto", "always")
_BACKUP_ALIASES = {"": "off", "false": "off", "no": "off", "0": "off",
                   "on": "auto", "true": "auto", "yes": "auto", "1": "auto"}  # fmt: skip


def backup_mode() -> str:
    """``DAILY_AGENT_ANTIGRAVITY``: ``off`` (Claude only, the default),
    ``auto`` (Antigravity while Claude Code has lost access or isn't
    installed) or ``always`` (Antigravity for every call). Read on each call,
    like ``DAILY_AGENT_CLAUDE_BIN``; anything else is ``off``, with a warning."""
    raw = os.environ.get("DAILY_AGENT_ANTIGRAVITY", "").strip().lower()
    mode = _BACKUP_ALIASES.get(raw, raw)
    if mode in BACKUP_MODES:
        return mode
    _LOG.warning("DAILY_AGENT_ANTIGRAVITY=%r isn't off, auto or always: off.", raw)
    return "off"


def is_claude_code(model: str) -> bool:
    return isinstance(model, str) and model.startswith(PREFIX)


def model_alias(model: str) -> str:
    alias = model.removeprefix(PREFIX).strip()
    if not alias:
        raise ValueError(f"no model after {PREFIX!r} in {model!r}")
    return alias


def claude_binary() -> str:
    """``DAILY_AGENT_CLAUDE_BIN``, else ``claude`` on PATH, else ~/.local/bin."""
    configured = os.environ.get("DAILY_AGENT_CLAUDE_BIN", "").strip()
    if configured:
        return configured
    found = shutil.which("claude")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "claude"
    return str(fallback)


def _installed(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def claude_installed() -> bool:
    """Whether the ``claude`` CLI itself is installed here."""
    return _installed(claude_binary())


def claude_available() -> bool:
    """Whether model work can run here: the ``claude`` CLI is installed, or
    ``agy`` is and the backup would use it (``backup_mode``). The feed server
    has neither."""
    from .antigravity import agy_available  # it imports this module

    mode = backup_mode()
    if mode == "always":
        return agy_available()
    return claude_installed() or (mode == "auto" and agy_available())


def inline_refs(schema: dict) -> dict:
    """A JSON schema with local ``$defs`` references expanded in place."""
    defs = schema.get("$defs", {})

    def expand(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                return expand(defs[ref.split("/")[-1]])
            return {k: expand(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [expand(v) for v in node]
        return node

    return expand(schema)


def build_args(
    binary: str,
    *,
    model: str,
    system_prompt: str,
    json_schema: dict | None,
    stream: bool = False,
    tools: Sequence[str] = (),
    effort: str | None = None,
) -> list[str]:
    """``stream``: read one stream-json message (with images) from stdin.
    ``tools``: built-in tools the call may use, pre-approved (e.g. web search
    for company research, #187); none by default. ``effort``: the thinking
    effort (low, medium, high, xhigh, max); the CLI's default when ``None``."""
    io = (
        ["--input-format", "stream-json", "--output-format", "stream-json"]
        + ["--verbose"]  # required by stream-json output with -p
        if stream
        else ["--output-format", "json"]
    )
    args = [
        binary,
        "-p",
        "--model",
        model_alias(model),
        *io,
        "--tools",
        ",".join(tools),
        *(["--allowedTools", ",".join(tools)] if tools else []),
        "--strict-mcp-config",
        "--settings",
        json.dumps({"disableAllHooks": True}),
        "--no-session-persistence",
        "--system-prompt",
        system_prompt,
    ]
    if json_schema is not None:
        args += ["--json-schema", json.dumps(inline_refs(json_schema))]
    if effort:
        args += ["--effort", effort]
    return args


def child_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _DROPPED_VARS}


def stream_message(prompt: str, images: Sequence[ImageInput]) -> str:
    """One stream-json user message: the images, then the prompt."""
    content: list[dict] = [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": image.media_type,
                "data": base64.b64encode(image.data).decode(),
            },
        }
        for image in images
    ]
    content.append({"type": "text", "text": prompt})
    message = {"type": "user", "message": {"role": "user", "content": content}}
    return json.dumps(message) + "\n"


def _result_event(stdout: bytes) -> dict:
    """The ``result`` event: the whole reply (json) or one of its lines (stream)."""
    lines = stdout.decode(errors="replace").strip().splitlines()
    last: Any = None
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if last is None:
            last = event
        if isinstance(event, dict) and event.get("type") == "result":
            return event
    if isinstance(last, dict):
        return last
    raise ClaudeCodeError("claude returned no JSON result")


def parse_output(stdout: bytes, *, want_structured: bool) -> ClaudeResult:
    data = _result_event(stdout)
    message = str(data.get("result") or "").strip()
    if data.get("is_error") or data.get("subtype") not in (None, "success"):
        status = data.get("api_error_status")
        detail = message.splitlines()[0][:200] if message else "unknown error"
        error = f"claude error{f' {status}' if status else ''}: {detail}"
        if is_plan_limit(message, status):  # pauses every Claude call (#259)
            raise PLAN_GATE.limit_hit(error, text=message)
        if is_access_lost(message, status):  # so does lost access (#274)
            raise ACCESS_GATE.limit_hit(error)
        raise ClaudeCodeError(error)
    structured = data.get("structured_output")
    if want_structured and structured is None:
        raise ClaudeCodeError("claude returned no structured output")
    try:
        cost = float(data.get("total_cost_usd") or 0.0)
    except (TypeError, ValueError):
        cost = 0.0
    return ClaudeResult(text=message, structured=structured, cost_usd=cost)


def stdin_file(text: str):
    """The prompt as an unlinked temporary file to hand ``claude`` as its
    stdin: all of it is there the moment the process starts. Through a pipe
    it's written only when the event loop gets to it, and ``claude -p`` gives
    up on input that doesn't come within a few seconds ("Input must be
    provided either through stdin…"); a blocking call elsewhere in the
    process (a database connect timing out) used to cause that."""
    handle = tempfile.TemporaryFile()
    handle.write(text.encode())
    handle.flush()
    handle.seek(0)
    return handle


async def run_claude(
    prompt: str,
    *,
    model: str,
    system_prompt: str,
    json_schema: dict | None = None,
    images: Sequence[ImageInput] = (),
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    binary: str | None = None,
    tools: Sequence[str] = (),
    effort: str | None = None,
) -> ClaudeResult:
    """One model call: locked-down ``claude -p`` (``call_claude``), or the
    Antigravity backup when ``backup_mode`` says so (#274).

    In ``auto``, a call that finds Claude Code signed out or without access
    is answered by ``agy`` instead, and so is every call while ``ACCESS_GATE``
    holds or ``claude`` isn't installed. The plan limit isn't lost access:
    ``PlanLimitError`` is raised as always, and the work waits for the reset.
    """
    for image in images:
        if image.media_type not in IMAGE_TYPES:
            raise ValueError(f"unsupported image type {image.media_type!r}")
    mode = backup_mode()
    backup = {
        "system_prompt": system_prompt,
        "json_schema": json_schema,
        "images": images,
        "timeout": timeout,
        "tools": tools,
    }
    if _use_backup(mode):
        return await _run_backup(prompt, **backup)
    try:
        return await call_claude(
            prompt,
            model=model,
            system_prompt=system_prompt,
            json_schema=json_schema,
            images=images,
            timeout=timeout,
            binary=binary,
            tools=tools,
            effort=effort,
        )
    except AccessLostError as exc:
        if not _use_backup(mode):
            raise
        _LOG.warning("The Antigravity backup answers until %s.", _shown(exc.resets_at))
        return await _run_backup(prompt, **backup)


def _use_backup(mode: str) -> bool:
    """Whether this call goes to Antigravity: always, or in ``auto`` while
    Claude Code can't be used (and ``agy`` is here to take over)."""
    if mode == "always":
        return True
    if mode != "auto":
        return False
    from .antigravity import agy_available  # it imports this module

    if not agy_available():
        return False
    return ACCESS_GATE.paused_until() is not None or not claude_installed()


async def _run_backup(prompt: str, **kwargs: Any) -> ClaudeResult:
    from .antigravity import run_agy  # it imports this module

    return await run_agy(prompt, **kwargs)


async def call_claude(
    prompt: str,
    *,
    model: str,
    system_prompt: str,
    json_schema: dict | None = None,
    images: Sequence[ImageInput] = (),
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    binary: str | None = None,
    tools: Sequence[str] = (),
    effort: str | None = None,
) -> ClaudeResult:
    """One locked-down ``claude -p`` call; the prompt goes in on stdin (a
    file, ``stdin_file``).

    ``images`` are shown to the model before the prompt. While the plan's
    limit holds (``PLAN_GATE``) or Claude Code has lost access
    (``ACCESS_GATE``), raises ``PlanLimitError`` without calling.
    """
    PLAN_GATE.check()
    ACCESS_GATE.check()
    for image in images:
        if image.media_type not in IMAGE_TYPES:
            raise ValueError(f"unsupported image type {image.media_type!r}")
    args = build_args(
        binary or claude_binary(),
        model=model,
        system_prompt=system_prompt,
        json_schema=json_schema,
        stream=bool(images),
        tools=tools,
        effort=effort,
    )
    stdin = stream_message(prompt, images) if images else prompt
    with (
        tempfile.TemporaryDirectory(prefix="daily-agent-claude-") as workdir,
        stdin_file(stdin) as given,
    ):
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=given,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=workdir,
                env=child_env(),
            )
        except FileNotFoundError as exc:
            raise ClaudeCodeError(f"claude CLI not found at {args[0]}") from exc
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise ClaudeCodeError(f"claude timed out after {timeout:.0f}s") from exc
    if not stdout.strip():
        detail = stderr.decode(errors="replace").strip().splitlines()
        error = (
            f"claude exited {proc.returncode}: {(detail or ['no output'])[-1][:200]}"
        )
        tail = "\n".join(detail[-5:])
        if is_plan_limit(tail):
            raise PLAN_GATE.limit_hit(error, text=tail)
        if is_access_lost(tail):
            raise ACCESS_GATE.limit_hit(error)
        raise ClaudeCodeError(error)
    result = parse_output(stdout, want_structured=json_schema is not None)
    SPEND.calls += 1
    SPEND.cost_usd += result.cost_usd
    return result
