"""httpx requests sent through the system's ``curl`` (#257).

LinkedIn's guest pages refuse Python's own HTTP stack: in testing, httpx got
a 429 for a search that ``curl``, with the same User-Agent and headers, got
200 for a second later (it tells them apart by the TLS / HTTP/2 handshake,
which no header changes). ``CurlTransport`` runs each request with ``curl``
instead, so callers keep plain ``httpx.AsyncClient`` code (and tests keep
``httpx.MockTransport``).

``curl`` is given the request's method, URL and headers, never a cookie, and
never follows a redirect (the 3xx comes back as is). It negotiates and
decodes compression itself. A ``curl`` that can't run or reach the site
raises ``httpx.ConnectError``.
"""

from __future__ import annotations

import asyncio
import shutil

import httpx

# Request headers curl sets itself, or that are never sent.
_NOT_SENT = {
    "host",
    "accept-encoding",
    "connection",
    "content-length",
    "transfer-encoding",
    "cookie",
}
# Response headers that described the body as sent; curl has decoded it.
_NOT_KEPT = {"content-encoding", "content-length", "transfer-encoding"}


def parse_reply(out: bytes) -> tuple[int, list[tuple[str, str]], bytes]:
    """curl's ``--dump-header -`` output as (status, headers, body); a
    ``100 Continue`` block before the answer is skipped."""
    rest = out
    while True:
        head, gap, body = rest.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split()
        if not gap or len(parts) < 2 or not parts[1].isdigit():
            raise ValueError("curl gave no HTTP answer")
        status, rest = int(parts[1]), body
        if not 100 <= status < 200:
            break
    headers = []
    for line in lines[1:]:
        name, _, value = line.partition(":")
        if name.strip() and name.strip().lower() not in _NOT_KEPT:
            headers.append((name.strip(), value.strip()))
    return status, headers, rest


class CurlTransport(httpx.AsyncBaseTransport):
    """An httpx transport that sends each request with ``curl``."""

    def __init__(self, curl: str | None = None, *, timeout: float = 20.0) -> None:
        self.curl = curl or shutil.which("curl") or "curl"
        self.timeout = timeout

    def command(self, request: httpx.Request, *, body: bool = False) -> list[str]:
        command = [
            self.curl,
            "--silent",
            "--show-error",
            "--compressed",
            "--dump-header",
            "-",
            "--max-time",
            f"{self.timeout:g}",
            "--request",
            request.method,
        ]
        for raw_name, raw_value in request.headers.raw:  # names as written
            name, value = raw_name.decode("latin-1"), raw_value.decode("latin-1")
            if name.lower() not in _NOT_SENT:
                command += ["--header", f"{name}: {value}"]
        if body:
            command += ["--data-binary", "@-"]
        return [*command, "--url", str(request.url)]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        try:
            process = await asyncio.create_subprocess_exec(
                *self.command(request, body=bool(body)),
                stdin=asyncio.subprocess.PIPE if body else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise httpx.ConnectError(
                f"curl didn't run: {exc}", request=request
            ) from exc
        out, err = await process.communicate(body or None)
        if process.returncode:
            said = err.decode(errors="replace").strip()[:200]
            raise httpx.ConnectError(
                f"curl failed ({process.returncode}): {said}", request=request
            )
        try:
            status, headers, content = parse_reply(out)
        except ValueError as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        return httpx.Response(status, headers=headers, content=content, request=request)
