"""Reading one job from a company's Greenhouse, Lever or Ashby board, for a
pasted link (``sources/ats_boards.py``, #242). Boards aren't followed for new
jobs any more (#286). Offline: each ATS is an httpx.MockTransport serving
fixture JSON in the shape its public API documents."""

from __future__ import annotations

import asyncio
import copy
import html
from datetime import datetime, timezone

import httpx

from daily_agent.feed.job_applications import ASHBY, GREENHOUSE, LEVER
from daily_agent.feed.job_postings import ATS
from daily_agent.sources.ats_boards import (
    Board,
    BoardFetchError,
    fetch_board,
    html_text,
)


# --- fixture JSON, in each API's documented shape ---------------------------------- #
def _gh_job(job_id: int, title: str, location: str, published: str, **over) -> dict:
    job = {
        "absolute_url": f"https://job-boards.greenhouse.io/acme/jobs/{job_id}",
        "data_compliance": [{"type": "gdpr", "requires_consent": False}],
        "internal_job_id": job_id + 1000,
        "location": {"name": location},
        "metadata": None,
        "id": job_id,
        "updated_at": "2026-11-28T07:32:56-05:00",
        "requisition_id": "REQ-1",
        "title": title,
        "company_name": "Acme",
        "first_published": published,
        "language": "en",
        # Greenhouse sends the post as HTML-escaped HTML.
        "content": html.escape(
            "<div><p><strong>About the role</strong></p><p>Build payment&nbsp;APIs "
            "in Go &amp; Postgres.</p><ul><li><p>3+ years</p></li><li>Kafka</li></ul>"
            "<script>track()</script></div>"
        ),
        "departments": [{"id": 1, "name": "Engineering", "child_ids": []}],
        "offices": [{"id": 2, "name": location, "location": location}],
    }
    job.update(over)
    return job


GREENHOUSE_JSON = {
    "jobs": [
        _gh_job(
            4001,
            "Senior Backend Engineer II",
            "Bengaluru, Karnataka, India",
            "2026-11-20T09:00:00-05:00",
        ),
        _gh_job(
            4002,
            "Account Executive",
            "Bengaluru, Karnataka, India",
            "2026-11-25T09:00:00-05:00",
        ),
        _gh_job(
            4003,
            "Software Engineer, Backend",
            "San Francisco, CA",
            "2026-11-26T09:00:00-05:00",
        ),
        _gh_job(
            4004,
            "Software Engineer, Payments",
            "Remote - India",
            "2026-11-27T09:00:00-05:00",
        ),
    ],
    "meta": {"total": 4},
}

LEVER_JSON = [
    {
        "id": "3c3c4e8a-1111-4b25-914d-1eea058a3e01",
        "text": "SDE 2 - Backend (Payments)",
        "categories": {
            "commitment": "Full-time",
            "department": "Engineering",
            "location": "Bangalore, Karnataka",
            "team": "Payments",
            "allLocations": ["Bangalore, Karnataka", "Mumbai, Maharashtra"],
        },
        "country": "IN",
        "createdAt": 1795000000000,  # epoch milliseconds
        "description": "<div><b>About us</b></div><div>We build payments.</div>",
        "descriptionPlain": "About us\nWe build payments. ",
        "lists": [
            {
                "text": "What you'll do",
                "content": "<li>Own services end to end</li><li>Ship weekly</li>",
            }
        ],
        "additional": "<div>Equal opportunity employer.</div>",
        "additionalPlain": "Equal opportunity employer.",
        "hostedUrl": "https://jobs.lever.co/acme/3c3c4e8a-1111-4b25-914d-1eea058a3e01",
        "applyUrl": (
            "https://jobs.lever.co/acme/3c3c4e8a-1111-4b25-914d-1eea058a3e01/apply"
        ),
        "workplaceType": "hybrid",
    },
    {
        "id": "9f9f0000-2222-4b25-914d-1eea058a3e02",
        "text": "Sales Development Representative",
        "categories": {"location": "Bangalore, Karnataka", "allLocations": []},
        "createdAt": 1795100000000,
        "descriptionPlain": "Sell things.",
        "lists": [],
        "additionalPlain": "",
        "hostedUrl": "https://jobs.lever.co/acme/9f9f0000-2222-4b25-914d-1eea058a3e02",
        "applyUrl": (
            "https://jobs.lever.co/acme/9f9f0000-2222-4b25-914d-1eea058a3e02/apply"
        ),
        "workplaceType": "onsite",
    },
]

ASHBY_JSON = {
    "apiVersion": "1",
    "jobs": [
        {
            "id": "8fb1615c-34bf-47c4-a1d1-b7b2f836bbd3",
            "title": "Software Engineer, Platform",
            "department": "Engineering",
            "team": "Platform",
            "employmentType": "FullTime",
            "location": "Remote",
            "shouldDisplayCompensationOnJobPostings": True,
            "secondaryLocations": [
                {"location": "Bengaluru", "address": {"postalAddress": {}}}
            ],
            "publishedAt": "2026-11-29T02:20:02.702+00:00",
            "isListed": True,
            "isRemote": True,
            "workplaceType": "Remote",
            "address": {"postalAddress": {"addressCountry": "India"}},
            "jobUrl": "https://jobs.ashbyhq.com/acme/8fb1615c-34bf-47c4-a1d1-b7b2f836bbd3",
            "applyUrl": (
                "https://jobs.ashbyhq.com/acme/8fb1615c-34bf-47c4-a1d1-b7b2f836bbd3"
                "/application"
            ),
            "descriptionHtml": "<h3>About the team</h3><p>Platform work.</p>",
            "descriptionPlain": "About the team\n\nPlatform work.",
            "compensation": {
                "compensationTierSummary": "₹40L – ₹55L • Offers Equity",
                "scrapeableCompensationSalarySummary": "₹40L - ₹55L",
                "compensationTiers": [],
                "summaryComponents": [],
            },
        },
        {
            "id": "unlisted-0000",
            "title": "Software Engineer, Secret",
            "location": "Bengaluru",
            "isListed": False,
            "publishedAt": "2026-11-29T02:20:02.702+00:00",
            "jobUrl": "https://jobs.ashbyhq.com/acme/unlisted-0000",
            "applyUrl": "https://jobs.ashbyhq.com/acme/unlisted-0000/application",
            "descriptionPlain": "Hidden.",
        },
    ],
}


class FakeBoards:
    """The three ATS APIs, serving whatever ``data`` holds per URL path."""

    def __init__(self) -> None:
        self.data = {
            "/v1/boards/acme/jobs": copy.deepcopy(GREENHOUSE_JSON),
            "/v0/postings/acme": copy.deepcopy(LEVER_JSON),
            "/posting-api/job-board/acme": copy.deepcopy(ASHBY_JSON),
        }
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path not in self.data:
            return httpx.Response(404, json={"status": 404, "error": "Job not found"})
        body = self.data[request.url.path]
        if isinstance(body, Exception):
            raise body
        if isinstance(body, int):
            return httpx.Response(body, text="oops")
        return httpx.Response(200, json=body)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def _read(ats: str, fake: FakeBoards, token: str = "acme"):
    async def go():
        async with httpx.AsyncClient(transport=fake.transport) as client:
            return await fetch_board(client, Board(ats, token, "Acme"))

    return [item.posting for item in asyncio.run(go())]


# --- each ATS ------------------------------------------------------------------- #
def test_greenhouse_jobs_are_read_and_mapped():
    fake = FakeBoards()
    found = _read(GREENHOUSE, fake)
    (request,) = fake.requests
    assert str(request.url) == (
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"
    )
    assert sorted(p.external_id for p in found) == [
        "acme:4001",
        "acme:4002",
        "acme:4003",
        "acme:4004",
    ]
    job = next(p for p in found if p.external_id == "acme:4001")
    assert job.source == GREENHOUSE and job.apply_kind == ATS
    assert job.title == "Senior Backend Engineer II" and job.company == "Acme"
    assert job.location == "Bengaluru, Karnataka, India"
    assert job.url == job.apply_url == "https://job-boards.greenhouse.io/acme/jobs/4001"
    assert job.posted_at == datetime(2026, 11, 20, 14, 0, tzinfo=timezone.utc)
    # Unescaped, stripped to text; scripts dropped; list items kept as bullets.
    assert job.description == (
        "About the role\nBuild payment APIs in Go & Postgres.\n- 3+ years\n- Kafka"
    )


def test_lever_jobs_are_read_and_mapped():
    fake = FakeBoards()
    found = _read(LEVER, fake)
    assert (
        str(fake.requests[0].url) == "https://api.lever.co/v0/postings/acme?mode=json"
    )
    job = next(p for p in found if p.title.startswith("SDE"))
    assert job.external_id == "acme:3c3c4e8a-1111-4b25-914d-1eea058a3e01"
    assert job.url == LEVER_JSON[0]["hostedUrl"]
    assert job.apply_url == LEVER_JSON[0]["applyUrl"] and job.apply_kind == ATS
    assert job.location == "Bangalore, Karnataka / Mumbai, Maharashtra (Hybrid)"
    assert job.posted_at == datetime.fromtimestamp(1795000000, tz=timezone.utc)
    assert job.description == (
        "About us\nWe build payments.\n\nWhat you'll do\n- Own services end to "
        "end\n- Ship weekly\n\nEqual opportunity employer."
    )
    other = next(p for p in found if p.title.startswith("Sales"))
    assert other.location == "Bangalore, Karnataka"  # onsite isn't added


def test_ashby_jobs_are_read_and_mapped():
    fake = FakeBoards()
    found = _read(ASHBY, fake)
    assert str(fake.requests[0].url) == (
        "https://api.ashbyhq.com/posting-api/job-board/acme?includeCompensation=true"
    )
    (job,) = found  # the unlisted job is left out
    assert job.external_id == "acme:8fb1615c-34bf-47c4-a1d1-b7b2f836bbd3"
    assert job.url == ASHBY_JSON["jobs"][0]["jobUrl"]
    assert job.apply_url.endswith("/application") and job.apply_kind == ATS
    assert job.location == "Remote / Bengaluru"
    assert job.posted_at == datetime(
        2026, 11, 29, 2, 20, 2, 702000, tzinfo=timezone.utc
    )
    assert job.description.startswith("Compensation: ₹40L – ₹55L • Offers Equity\n\n")
    assert job.description.endswith("About the team\n\nPlatform work.")


def test_a_board_that_isnt_there_says_so():
    try:
        _read(LEVER, FakeBoards(), token="nope")
    except BoardFetchError as exc:
        assert "Lever has no job board called 'nope'" in str(exc)
    else:
        raise AssertionError("expected BoardFetchError")


def test_html_text():
    assert html_text("<p>One</p><p>Two&nbsp;<b>bold</b></p>") == "One\nTwo bold"
    assert html_text("<ul><li><p>A</p></li><li>B</li></ul>") == "- A\n- B"
    assert html_text("<style>x{}</style><div>Hi<br>there</div>") == "Hi\nthere"
    assert html_text("") == ""
