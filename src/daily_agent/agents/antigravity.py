"""The Antigravity CLI (``agy -p``) as the backup for Claude Code (issue #274).

``DAILY_AGENT_ANTIGRAVITY`` (``claude_code.backup_mode``) decides when it runs:
``off`` (the default), ``auto`` (while Claude Code has lost access or isn't
installed) or ``always``. ``claude_code.run_claude`` routes the call here, so
every writer works unchanged on either.

How one call maps onto ``agy`` (checked against agy 1.2.4):

- Antigravity's own agent prompt can't be replaced, so the task's system
  prompt goes at the top of the prompt. The prompt is one ``--print=``
  argument (``agy`` doesn't read stdin when given one, and stdin is closed:
  an open one made older versions drop their output). A prompt too long for
  one argument (``INLINE_LIMIT``) is written to ``task.md`` in the run's
  folder, and ``agy`` is told to read it.
- Headless ``agy`` takes no image blocks, so images are written to the run's
  folder (a fresh, otherwise empty temporary directory) and the prompt names
  them; ``agy`` opens them with its own tools.
- Tools are on (``--dangerously-skip-permissions``): the maintainer's choice
  (2026-12-07), knowing prompts carry untrusted text (emails, job posts,
  transcripts). ``--disable-slash-commands`` keeps a prompt line starting
  with ``/`` from running a command.
- ``--json-schema`` gives ``structured_output``, as Claude Code does.
- No cost is reported: calls are counted in ``SPEND.antigravity_calls``.
- A quota error pauses ``AGY_GATE`` until the reset ``agy usage`` reports, so
  queued work waits (``PlanLimitError``) instead of failing.
- A model ``agy`` doesn't know (renamed, retired) is retried once on its
  default model, with a warning.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence

from .claude_code import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_PLAN_WAIT,
    SPEND,
    ClaudeCodeError,
    ClaudeResult,
    ImageInput,
    PlanGate,
    child_env,
    inline_refs,
)

_LOG = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-4-hydrogen-high"
# One argument and the environment share ARG_MAX (1 MiB on macOS): a prompt
# longer than this goes in a file.
INLINE_LIMIT = 200_000  # bytes, UTF-8
TASK_FILE = "task.md"
_GRACE_SECONDS = 30.0  # past --print-timeout before the process is killed
_USAGE_TIMEOUT = 30.0
_RESET_MARGIN_SECONDS = 60  # resume just after the reset, not before
_EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}
# A tool name a Claude call asks for, and the note that tells agy it may.
_WEB_TOOLS = {"WebSearch", "WebFetch"}

_QUOTA = re.compile(
    r"resource[_ ]exhausted|quota|rate[- ]?limit|too many requests|\b429\b"
    r"|limit (?:reached|exceeded)|usage limit",
    re.IGNORECASE,
)
# "invalid model selection (--model "x" ...): model x is not recognized ..."
_UNKNOWN_MODEL = re.compile(
    r"invalid model selection|not recognized as a known model", re.IGNORECASE
)
# "Gemini Models<TAB>Five Hour Limit Remaining<TAB>0%<TAB>2026-12-07T02:03:39Z"
_USAGE_ROW = re.compile(
    r"(?P<left>\d+(?:\.\d+)?)%\s+"
    r"(?P<at>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2}))"
)


class AgyGate(PlanGate):
    """Process-wide pause for Antigravity calls while its quota is used up."""

    HIT = "Antigravity limit hit (%s): pausing Antigravity work until %s."
    OVER = "Antigravity limit has reset: resuming Antigravity work."
    PAUSED = "Antigravity limit: paused until {}"


AGY_GATE = AgyGate()


def agy_binary() -> str:
    """``DAILY_AGENT_AGY_BIN``, else ``agy`` on PATH, else ~/.local/bin/agy."""
    configured = os.environ.get("DAILY_AGENT_AGY_BIN", "").strip()
    if configured:
        return configured
    return shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")


def agy_available() -> bool:
    """Whether the ``agy`` CLI is installed here."""
    path = agy_binary()
    return os.path.isfile(path) and os.access(path, os.X_OK)


def agy_model() -> str:
    """``DAILY_AGENT_ANTIGRAVITY_MODEL`` (see ``agy models``), else
    ``DEFAULT_MODEL``."""
    return os.environ.get("DAILY_AGENT_ANTIGRAVITY_MODEL", "").strip() or DEFAULT_MODEL


def task_text(
    prompt: str,
    *,
    system_prompt: str,
    image_names: Sequence[str] = (),
    tools: Sequence[str] = (),
) -> str:
    """The whole task as one prompt: the instructions Claude would get as its
    system prompt, then the images to look at, then the task itself."""
    notes = []
    if image_names:
        notes.append(
            "The images for this task are these files in the current folder, in "
            f"this order: {', '.join(image_names)}. Look at every one before you "
            "answer."
        )
    if _WEB_TOOLS & set(tools):
        notes.append("Search and read the web as the instructions need.")
    else:
        notes.append(
            "Everything you need is in this message"
            + (" and those images" if image_names else "")
            + ", so you can answer directly."
        )
    return (
        f"# Instructions\n\n{system_prompt.strip()}\n\n"
        f"# Task\n\n{' '.join(notes)}\n\n{prompt}"
    )


def build_args(
    binary: str,
    *,
    text: str,
    model: str,
    json_schema: dict | None,
    timeout: float,
) -> list[str]:
    """``text`` is the whole prompt, as one ``--print=`` argument (a ``-p``
    followed by text that starts with ``--`` would be refused)."""
    args = [
        binary,
        "--output-format",
        "json",
        "--print-timeout",
        f"{max(1, int(timeout))}s",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
    ]
    if model:
        args += ["--model", model]
    if json_schema is not None:
        args += ["--json-schema", json.dumps(inline_refs(json_schema))]
    args.append(f"--print={text}")
    return args


def _envelope(stdout: bytes) -> dict | None:
    """The JSON envelope ``agy --output-format json`` prints, if any."""
    text = stdout.decode(errors="replace").strip()
    candidates = [text, *reversed(text.splitlines())]
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and "status" in data:
            return data
    return None


def _trailing_json(text: str) -> Any:
    """The last line of ``text`` that is a JSON object or array, else None:
    ``agy`` also ends its reply with the structured answer."""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith(("{", "[")):
            continue
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    return None


def parse_output(data: dict, *, want_structured: bool) -> ClaudeResult:
    """A successful envelope as a ``ClaudeResult`` (no cost is reported)."""
    text = str(data.get("response") or "").strip()
    structured = data.get("structured_output")
    if want_structured and structured is None:
        structured = _trailing_json(text)
        if structured is None:
            raise ClaudeCodeError("antigravity returned no structured output")
    return ClaudeResult(text=text, structured=structured, cost_usd=0.0)


def _first_line(text: str) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return (lines[0] if lines else "unknown error")[:200]


def usage_reset(text: str, *, now: datetime) -> datetime | None:
    """When work can resume, from ``agy usage``: the latest reset among the
    limits with nothing left (UTC), just after it; ``None`` if none is used up
    or the time is unbelievable."""
    resets = []
    for row in _USAGE_ROW.finditer(text):
        if float(row["left"]) > 0:
            continue
        try:
            moment = datetime.fromisoformat(row["at"].replace("Z", "+00:00"))
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        if now < moment <= now + MAX_PLAN_WAIT:
            resets.append(moment.astimezone(timezone.utc))
    if not resets:
        return None
    return max(resets) + timedelta(seconds=_RESET_MARGIN_SECONDS)


async def usage_text(binary: str | None = None) -> str:
    """What ``agy usage`` prints (quota left and reset times); "" on failure."""
    try:
        proc = await asyncio.create_subprocess_exec(
            binary or agy_binary(),
            "usage",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=child_env(),
        )
    except OSError:
        return ""
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), _USAGE_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return ""
    return stdout.decode(errors="replace")


async def _call(
    prompt: str,
    *,
    system_prompt: str,
    json_schema: dict | None,
    images: Sequence[ImageInput],
    timeout: float,
    tools: Sequence[str],
    binary: str,
    model: str,
) -> tuple[dict | None, str]:
    """One ``agy -p`` run: (the envelope, "") on success, else (None, the
    error on its first line, then the end of stderr, for telling a quota
    error apart)."""
    with tempfile.TemporaryDirectory(prefix="daily-agent-agy-") as workdir:
        folder = Path(workdir)
        names = []
        for number, image in enumerate(images, start=1):
            extension = _EXTENSIONS.get(image.media_type)
            if extension is None:
                raise ValueError(f"unsupported image type {image.media_type!r}")
            name = f"image-{number}.{extension}"
            (folder / name).write_bytes(image.data)
            names.append(name)
        text = task_text(
            prompt, system_prompt=system_prompt, image_names=names, tools=tools
        )
        if len(text.encode()) > INLINE_LIMIT:
            (folder / TASK_FILE).write_text(text, encoding="utf-8")
            text = (
                f"Your whole task is in the file {TASK_FILE} in the current folder. "
                "Read all of it, start to end, then do exactly what it says."
            )
        args = build_args(
            binary, text=text, model=model, json_schema=json_schema, timeout=timeout
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=workdir,
                env=child_env(),
            )
        except FileNotFoundError as exc:
            raise ClaudeCodeError(f"agy CLI not found at {binary}") from exc
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout + _GRACE_SECONDS
            )
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise ClaudeCodeError(
                f"antigravity timed out after {timeout:.0f}s"
            ) from exc
    data = _envelope(stdout)
    if data is not None and str(data.get("status") or "").upper() == "SUCCESS":
        return data, ""
    tail = "\n".join(stderr.decode(errors="replace").strip().splitlines()[-5:])
    if data is not None:
        error = "antigravity error: " + str(
            data.get("error") or f"status {data.get('status')}"
        )
    else:
        error = f"agy exited {proc.returncode}: {_first_line(tail or 'no output')}"
    return None, f"{error}\n{tail}".strip()


async def run_agy(
    prompt: str,
    *,
    system_prompt: str,
    json_schema: dict | None = None,
    images: Sequence[ImageInput] = (),
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    tools: Sequence[str] = (),
    binary: str | None = None,
    model: str | None = None,
) -> ClaudeResult:
    """One ``agy -p`` call standing in for ``claude -p``.

    While its quota is used up (``AGY_GATE``), raises ``PlanLimitError``
    without calling."""
    AGY_GATE.check()
    binary = binary or agy_binary()
    model = agy_model() if model is None else model
    call = {
        "system_prompt": system_prompt,
        "json_schema": json_schema,
        "images": images,
        "timeout": timeout,
        "tools": tools,
        "binary": binary,
    }
    data, error = await _call(prompt, model=model, **call)
    if data is None and model and _UNKNOWN_MODEL.search(error):
        _LOG.warning(
            "Antigravity doesn't know model %r: using its default model. Set "
            "DAILY_AGENT_ANTIGRAVITY_MODEL to one `agy models` lists.",
            model,
        )
        data, error = await _call(prompt, model="", **call)
    if data is None:
        detail = _first_line(error)
        if _QUOTA.search(error):
            reset = usage_reset(await usage_text(binary), now=AGY_GATE.clock())
            raise AGY_GATE.limit_hit(detail, until=reset)
        raise ClaudeCodeError(detail)
    result = parse_output(data, want_structured=json_schema is not None)
    SPEND.antigravity_calls += 1
    return result


# --- `daily-agent backup check` -------------------------------------------------- #
CHECK_PROMPT = 'Reply with the word "ready".'
CHECK_SYSTEM = (
    "You are checking that a model backend works. Answer in the format asked."
)
CHECK_SCHEMA = {
    "type": "object",
    "properties": {"word": {"type": "string"}},
    "required": ["word"],
}
CHECK_TIMEOUT = 180.0


@dataclass(frozen=True)
class Probe:
    """How one backend answered the check."""

    name: str
    ok: bool
    detail: str
    seconds: float


async def probe(name: str, call: Callable[..., Awaitable[ClaudeResult]]) -> Probe:
    """One tiny structured call through ``call`` (``run_agy``, or
    ``call_claude`` with a model): did a usable answer come back?"""
    start = time.monotonic()
    try:
        result = await call(
            CHECK_PROMPT,
            system_prompt=CHECK_SYSTEM,
            json_schema=CHECK_SCHEMA,
            timeout=CHECK_TIMEOUT,
        )
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        return Probe(name, False, _first_line(str(exc)), time.monotonic() - start)
    seconds = time.monotonic() - start
    answer = result.structured if isinstance(result.structured, dict) else {}
    if str(answer.get("word") or "").strip():
        return Probe(name, True, "answered", seconds)
    return Probe(name, False, "no answer in the reply", seconds)
