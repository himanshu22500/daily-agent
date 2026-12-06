"""Preview a resume as an image on the tailoring page (#230). Offline: the
PDFs are built in the test and drawn with PDFium."""

from __future__ import annotations

import struct
import zlib

import pytest
from starlette.testclient import TestClient
from test_jobs_inbox import NOW, job
from test_resume import make_pdf

from daily_agent.feed.job_postings import JobPostings
from daily_agent.feed.resume import Resumes
from daily_agent.feed.resume_image import PreviewError, first_page_png, png
from daily_agent.feed.resume_tailoring import TailorStore
from daily_agent.web.app import create_app


def decode(image: bytes) -> tuple[int, int, bytes]:
    """(width, height, filtered rows) of a PNG made by ``png``."""
    assert image.startswith(b"\x89PNG\r\n\x1a\n")
    at, chunks = 8, {}
    while at < len(image):
        (length,) = struct.unpack(">I", image[at : at + 4])
        kind, body = image[at + 4 : at + 8], image[at + 8 : at + 8 + length]
        (crc,) = struct.unpack(">I", image[at + 8 + length : at + 12 + length])
        assert crc == zlib.crc32(kind + body)
        chunks[kind] = body
        at += 12 + length
    width, height, depth, color = struct.unpack(">IIBB", chunks[b"IHDR"][:10])
    assert (depth, color) == (8, 2) and b"IEND" in chunks
    return width, height, zlib.decompress(chunks[b"IDAT"])


def test_png_encodes_rgb_rows_and_skips_stride_padding():
    rgb = bytes([255, 0, 0, 0, 255, 0, 9, 9]) + bytes([0, 0, 255, 1, 2, 3, 9, 9])
    width, height, rows = decode(png(rgb, (2, 2), stride=8))
    assert (width, height) == (2, 2)
    assert rows == b"\x00" + rgb[:6] + b"\x00" + rgb[8:14]


def test_page_one_is_drawn_at_the_preview_width():
    image = first_page_png(make_pdf("Asha Rao Backend Engineer"), width=400)
    width, height, rows = decode(image)
    assert width == 400 and height == round(400 * 792 / 612)  # US Letter
    line = 1 + width * 3  # a filter byte, then RGB
    pixels = b"".join(rows[y * line + 1 : (y + 1) * line] for y in range(height))
    inked = sum(1 for b in pixels if b < 200)
    assert 0 < inked < len(pixels) // 50  # the text line, on a white page
    assert first_page_png(make_pdf("Asha Rao Backend Engineer"), width=400) == image


@pytest.mark.parametrize("data", [b"", b"not a pdf", b"%PDF-1.4\n%%EOF"])
def test_a_broken_pdf_has_no_preview(data):
    with pytest.raises(PreviewError):
        first_page_png(data)


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "preview.db")


def test_the_image_route(db):
    resume = Resumes(db).upload("a.pdf", make_pdf("Asha Rao"), name="Backend")
    client = TestClient(create_app(db))
    res = client.get(f"/resume/{resume.id}.png")
    assert res.status_code == 200 and res.headers["content-type"] == "image/png"
    assert decode(res.content)[0] == 1000
    assert client.get("/resume/nope.png").status_code == 404


def test_the_tailoring_page_previews_the_resume_sent_as_is(db):
    # #268: a tailored resume is built from the bank, so the dropdown only
    # picks a resume to send as is; the job's own is previewed.
    resumes = Resumes(db)
    ai = resumes.upload("ai.pdf", make_pdf("Asha Rao AI RAG"), name="AI resume")
    swe = resumes.upload("swe.pdf", make_pdf("Asha Rao Backend"), name="SWE resume")
    postings = JobPostings(db)
    posting = postings.add(job(1, company="Frayto", title="Backend Developer"), now=NOW)
    postings.score(
        posting.id,
        80,
        ["a"],
        [],
        min_score=60,
        resume_id=ai.id,
        resume_why="Closest to the JD's Python services",
        now=NOW,
    )
    client = TestClient(create_app(db))
    url = f"/jobs/{posting.id}/tailor"

    page = client.get(url).text
    assert "Or send a resume as is" in page
    assert f'<img src="/resume/{ai.id}.png" alt="Page 1 of AI resume"' in page
    assert f'href="/resume/{ai.id}.pdf"' in page
    assert "Why: Closest to the JD&#39;s Python services" in page
    assert '<span class="kw" data-peek-pick>This job\'s</span>' in page
    assert f'data-pick="{ai.id}"' in page
    assert f'<option value="{ai.id}" data-label="AI resume" selected>' in page
    assert f'<option value="{swe.id}" data-label="SWE resume">' in page

    # Asking for a plan picks no resume: the preview stays the job's own.
    TailorStore(db).request(posting.id, now=NOW)
    page = client.get(url).text
    assert f'<option value="{ai.id}" data-label="AI resume" selected>' in page
    assert "data-peek-pick hidden" not in page


def test_no_resumes_no_preview(db):
    posting = JobPostings(db).add(job(1), now=NOW)
    page = TestClient(create_app(db)).get(f"/jobs/{posting.id}/tailor").text
    assert "data-peek" not in page and "Or send a resume as is" not in page
    assert "Add your work to the experience bank on" in page
