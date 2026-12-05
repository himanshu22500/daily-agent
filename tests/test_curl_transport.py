"""httpx requests sent through curl (#257): the command, the reply parsed
back, and failures. Offline: curl is never run; the subprocess is a fake."""

from __future__ import annotations

import asyncio
import re

import httpx
import pytest

from daily_agent.sources import curl_transport
from daily_agent.sources.curl_transport import CurlTransport, parse_reply


class Process:
    def __init__(self, out: bytes = b"", err: bytes = b"", code: int = 0) -> None:
        self.out, self.err, self.returncode = out, err, code
        self.sent: bytes | None = None

    async def communicate(self, data=None):
        self.sent = data
        return self.out, self.err


@pytest.fixture
def curl(monkeypatch):
    """The fake curl: set ``.reply`` to the Process it returns; ``.ran``
    holds each command."""

    class Fake:
        reply = Process(b"HTTP/2 200 \r\ncontent-type: text/html\r\n\r\n<p>hi</p>")
        ran: list[tuple[str, ...]] = []
        kwargs: list[dict] = []

    async def run(*command, **kw):
        Fake.ran.append(command)
        Fake.kwargs.append(kw)
        return Fake.reply

    monkeypatch.setattr(curl_transport.asyncio, "create_subprocess_exec", run)
    return Fake


def get(url: str, **kw) -> httpx.Response:
    async def go():
        async with httpx.AsyncClient(
            transport=CurlTransport("/usr/bin/curl", timeout=7), **kw
        ) as client:
            return await client.get(url, headers={"Cookie": "li_at=secret"})

    return asyncio.run(go())


def test_a_request_becomes_a_curl_command_and_its_reply_a_response(curl):
    curl.reply = Process(
        b"HTTP/2 429 \r\ncontent-type: text/html; charset=utf-8\r\n"
        b"content-encoding: gzip\r\ncontent-length: 3\r\n\r\nSlow down \xe2\x80\x94 please"
    )
    reply = get(
        "https://www.linkedin.com/jobs?keywords=a b&start=10",
        headers={"User-Agent": "Mozilla/5.0 Chrome/131", "Accept-Language": "en"},
    )
    assert reply.status_code == 429
    assert reply.text == "Slow down — please"  # curl decoded it; no gzip left
    assert "content-encoding" not in reply.headers
    (command,) = curl.ran
    assert command[0] == "/usr/bin/curl"
    assert command[command.index("--max-time") + 1] == "7"
    assert command[command.index("--request") + 1] == "GET"
    assert "--compressed" in command and "--location" not in command
    assert command[-2:] == (
        "--url",
        "https://www.linkedin.com/jobs?keywords=a%20b&start=10",
    )
    headers = [command[i + 1] for i, a in enumerate(command) if a == "--header"]
    assert "User-Agent: Mozilla/5.0 Chrome/131" in headers
    assert "Accept-Language: en" in headers
    assert not any(
        h.lower().startswith(("cookie", "host", "accept-encoding")) for h in headers
    )
    assert curl.kwargs[0]["stdin"] == asyncio.subprocess.DEVNULL


def test_a_redirect_comes_back_as_is(curl):
    curl.reply = Process(
        b"HTTP/1.1 302 Found\r\nLocation: https://www.linkedin.com/authwall?x=1\r\n\r\n"
    )
    reply = get("https://www.linkedin.com/jobs")
    assert reply.status_code == 302
    assert reply.headers["location"] == "https://www.linkedin.com/authwall?x=1"


def test_a_continue_block_is_skipped():
    status, headers, body = parse_reply(
        b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 201 Created\r\nX-A: 1\r\n\r\nok"
    )
    assert (status, headers, body) == (201, [("X-A", "1")], b"ok")


def test_a_body_is_sent_on_stdin(curl):
    async def go():
        async with httpx.AsyncClient(transport=CurlTransport("curl")) as client:
            return await client.post("https://example.com/x", content=b"payload")

    asyncio.run(go())
    assert "--data-binary" in curl.ran[0]
    assert curl.reply.sent == b"payload"


@pytest.mark.parametrize(
    "process, said",
    [
        (Process(err=b"curl: (6) Could not resolve host", code=6), "curl failed (6)"),
        (Process(out=b"garbage"), "curl gave no HTTP answer"),
    ],
)
def test_curl_failing_is_a_connect_error(curl, process, said):
    curl.reply = process
    with pytest.raises(httpx.ConnectError, match=re.escape(said)):
        get("https://www.linkedin.com/jobs")


def test_no_curl_is_a_connect_error(monkeypatch):
    async def missing(*command, **kw):
        raise FileNotFoundError("curl")

    monkeypatch.setattr(curl_transport.asyncio, "create_subprocess_exec", missing)
    with pytest.raises(httpx.ConnectError, match="curl didn't run"):
        get("https://www.linkedin.com/jobs")
