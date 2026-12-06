"""Resume PDFs read the way parsers read them (#226). Offline: hand-made PDFs
reproduce each failure (no space characters, glyphs without a Unicode map,
hyphenated line ends, links without text)."""

from __future__ import annotations

import asyncio

import pytest
from starlette.testclient import TestClient
from test_jobs_inbox import NOW
from test_latex_resume import FakeKit, _sync, folder  # noqa: F401
from test_resume_drafts import APPROVED, _setup
from typer.testing import CliRunner

from daily_agent.cli import app as cli_app
from daily_agent.feed import resume_check as rc
from daily_agent.feed.resume import ResumeRow, Resumes, pdf_text
from daily_agent.feed.resume_drafts import BUILD, FAILED, READY, DraftStore
from daily_agent.web.app import create_app

HELVETICA = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
# No width for the space character: pypdf can't tell a word gap from kerning.
NO_SPACE_WIDTH = (
    b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /FirstChar 45 "
    b"/LastChar 122 /Widths [" + b" ".join([b"500"] * 78) + b"] >>"
)
# A CID font without a ToUnicode map (what broke an XeLaTeX build's digits).
NO_UNICODE = (
    b"<< /Type /Font /Subtype /Type0 /BaseFont /Carlito /Encoding /Identity-H "
    b"/DescendantFonts [<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Carlito "
    b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
    b"/FontDescriptor << /Type /FontDescriptor /FontName /Carlito /Flags 32 "
    b"/FontBBox [0 0 1000 1000] /ItalicAngle 0 /Ascent 900 /Descent -200 "
    b"/CapHeight 700 /StemV 80 >> /DW 500 >>] >>"
)

HEADER = [
    "Asha Rao",
    "asha.rao@example.com | +91-9876543210 | linkedin.com/in/asharao | github.com/asharao",
]
LINKS = (
    "mailto:asha.rao@example.com",
    "tel:+919876543210",
    "https://www.linkedin.com/in/asharao/",
    "https://github.com/asharao",
)
BODY = [
    "Software Engineer @ Acme, November 2025 - Present",
    "Built the Node.js invoice service for 40k invoices/day, cutting cost 50%.",
]


def _esc(text: str) -> bytes:
    return text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)").encode()


def build_pdf(lines=(), *, ops: bytes = b"", links=()) -> bytes:
    """A one-page PDF: each line in Helvetica, then any raw content ``ops``
    (fonts F1 Helvetica, F2 without a space width, F3 without Unicode), and a
    link annotation per URI."""
    stream = b"".join(
        b"BT /F1 11 Tf 72 %d Td (" % (740 - 16 * n) + _esc(line) + b") Tj ET\n"
        for n, line in enumerate(lines)
    )
    stream += ops
    annots = [
        b"<< /Type /Annot /Subtype /Link /Rect [72 %d 300 %d] /Border [0 0 0] "
        b"/A << /S /URI /URI (" % (100 + 12 * n, 110 + 12 * n) + _esc(uri) + b") >> >>"
        for n, uri in enumerate(links)
    ]
    first_annot = 8
    refs = b" ".join(b"%d 0 R" % (first_annot + n) for n in range(len(annots)))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R /F2 6 0 R /F3 7 0 R >> >>"
        + (b" /Annots [" + refs + b"]" if annots else b"")
        + b" >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        HELVETICA,
        NO_SPACE_WIDTH,
        NO_UNICODE,
        *annots,
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


def glued(words: list[str], y: int = 400) -> bytes:
    """Words placed one by one, a narrow gap and no space character between
    them (like XeTeX): pdfminer sees the gaps, pypdf doesn't."""
    ops, x = b"", 0.0
    for w in words:
        ops += b"%.2f 0 Td (%s) Tj " % (x, w.encode())
        x = 5.5 * len(w) + 0.8  # F2 glyphs are 0.5 em wide at 11 pt
    return b"BT /F2 11 Tf 72 %d Td " % y + ops + b"ET\n"


CLEAN = build_pdf(HEADER + BODY, links=LINKS)
SENTENCE = "Porting high-traffic production workflows to AI-native experiences".split()
RUN_TOGETHER = build_pdf(
    HEADER,
    ops=b"".join(glued(SENTENCE * 3, y=400 - 14 * n) for n in range(3)),
    links=LINKS,
)
JUNK = build_pdf(
    HEADER, ops=b"BT /F3 11 Tf 72 400 Td <01750173017501780175017301750178> Tj ET\n"
)


def codes(problems) -> list[str]:
    return [p.code for p in problems]


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "check.db")


# --- the check ---------------------------------------------------------------------- #
def test_a_clean_resume_reads_cleanly():
    assert rc.check(CLEAN) == []
    expected = "\n".join(BODY)
    assert (
        rc.check(CLEAN, expected=expected, links=["https://github.com/asharao/"]) == []
    )


def test_words_run_together_without_space_characters():
    problems = rc.check(RUN_TOGETHER)
    assert codes(problems) == [rc.RUN_TOGETHER]
    assert "Portinghigh-traffic" in problems[0].message and problems[0].blocking
    # The layout-aware reader still gets the words, so Claude reads those.
    text = pdf_text(RUN_TOGETHER)
    assert "production workflows to AI-native experiences" in text


def test_glyphs_without_a_unicode_map_are_junk():
    problems = rc.check(JUNK)
    assert codes(problems) == [rc.JUNK]
    assert "junk" in problems[0].message and problems[0].blocking


def test_words_split_across_lines():
    pdf = build_pdf(
        HEADER
        + ["Fixed planner misestimates with ex-", "tended statistics and pg_trgm."],
        links=LINKS,
    )
    problems = rc.check(pdf, expected="planner misestimates with extended statistics")
    assert codes(problems) == [rc.SPLIT_WORDS]  # "extended" isn't also "missing"
    assert "“ex-/tended”" in problems[0].message


def test_contact_details_only_as_links_are_named():
    pdf = build_pdf(["Asha Rao", "LinkedIn | GitHub"] + BODY, links=LINKS)
    problems = rc.check(pdf)
    assert codes(problems) == [rc.NO_EMAIL, rc.NO_PHONE, rc.LINK_ONLY, rc.LINK_ONLY]
    text = rc.summary(problems)
    assert "Your email (asha.rao@example.com) is only a link" in text
    assert "Your LinkedIn (linkedin.com/in/asharao) is only a link" in text
    assert not any(p.blocking for p in problems)  # advice, not a broken PDF
    bare = rc.check(build_pdf(["Asha Rao"] + BODY))
    assert "No email address in the text." in rc.summary(bare)


def test_a_repository_link_is_not_a_profile():
    assert rc.profile("https://github.com/asharao/daily-agent") is None
    assert rc.profile("https://www.linkedin.com/company/acme/") is None
    assert rc.profile("https://in.linkedin.com/in/asharao") == (
        "LinkedIn",
        "linkedin.com/in/asharao",
    )


def test_words_and_links_the_source_has_must_come_out():
    problems = rc.check(
        CLEAN,
        expected="Built the Node.js invoice service on Kubernetes for 40k invoices/day",
        links=["https://acme.example/", "https://github.com/asharao"],
    )
    assert codes(problems) == [rc.MISSING_WORDS, rc.MISSING_LINKS]
    assert "“kubernetes”" in problems[0].message
    assert "https://acme.example" in problems[1].message


def test_unreadable_files_and_empty_pages():
    assert codes(rc.check(b"%PDF-1.4 not really")) == [rc.NO_TEXT]
    assert codes(rc.check(build_pdf())) == [rc.NO_TEXT]


def test_problems_are_stored_and_read_back():
    problems = rc.check(JUNK)
    assert rc.loads(rc.dumps(problems)) == tuple(problems)
    assert rc.loads(rc.dumps([])) == ()
    assert rc.loads("") is None and rc.loads("not json") is None


# --- stored resumes ------------------------------------------------------------------ #
def test_uploads_are_checked_and_shown(db):
    resumes = Resumes(db)
    good = resumes.upload("good.pdf", CLEAN, now=NOW)
    bad = resumes.upload("old.pdf", RUN_TOGETHER, now=NOW)
    assert good.reads_cleanly and good.problems == ()
    assert codes(bad.problems) == [rc.RUN_TOGETHER] and not bad.reads_cleanly
    assert "production workflows" in bad.text  # pdfminer's text, with spaces

    page = TestClient(create_app(db)).get("/resume").text
    assert page.count("Reads cleanly in resume parsers") == 1
    assert "Resume parsers won't read this correctly" in page
    assert "the PDF has no space characters" in page


def test_resumes_from_before_the_check_are_checked_once(db):
    from sqlalchemy import update

    from daily_agent.db import make_engine, session_scope

    resumes = Resumes(db)
    made = resumes.upload("old.pdf", JUNK, now=NOW)
    with session_scope(make_engine(db)) as session:
        session.execute(update(ResumeRow).values(parse_check=""))
    assert resumes.get(made.id).problems is None
    assert resumes.check_unchecked() == 1
    assert codes(resumes.get(made.id).problems) == [rc.JUNK]
    assert resumes.check_unchecked() == 0
    with pytest.raises(KeyError):
        resumes.check("nope")


def test_the_cli_checks_files_and_stored_resumes(db, tmp_path, monkeypatch):
    good, bad = tmp_path / "good.pdf", tmp_path / "bad.pdf"
    good.write_bytes(CLEAN)
    bad.write_bytes(JUNK)
    runner = CliRunner()
    ok = runner.invoke(cli_app, ["resume", "check", str(good)])
    assert ok.exit_code == 0 and "good.pdf: reads cleanly" in " ".join(
        ok.output.split()
    )
    fail = runner.invoke(cli_app, ["resume", "check", str(good), str(bad)])
    assert fail.exit_code == 1 and "junk" in fail.output

    monkeypatch.setenv("DAILY_AGENT_DB_PATH", db)
    from daily_agent import config

    config.get_settings.cache_clear()
    try:
        Resumes(db).upload("cv.pdf", CLEAN, name="Backend", now=NOW)
        stored = runner.invoke(cli_app, ["resume", "check"])
    finally:
        config.get_settings.cache_clear()
    assert stored.exit_code == 0
    assert "Backend: reads cleanly" in " ".join(stored.output.split())


# --- tailored LaTeX builds (#224) ------------------------------------------------------ #
def test_a_build_parsers_cant_read_goes_back_to_claude_then_fails(db, folder):  # noqa: F811
    base, posting = _setup(db)
    DraftStore(db).build(posting.id, base.id, APPROVED, now=NOW)
    from daily_agent.feed.resume_drafts import MAX_FIXES

    kit, seen = FakeKit(folder, [JUNK] * (1 + MAX_FIXES)), []
    asyncio.run(_sync(db, kit, seen).run_once())
    assert len(seen) == 1 + MAX_FIXES
    assert "doesn't read correctly in resume parsers" in seen[1].compile_problem
    assert "junk" in seen[1].compile_problem
    draft = DraftStore(db).get(posting.id)
    assert draft.state in (FAILED, BUILD) and not draft.has_version
    assert "read correctly in resume parsers" in draft.error


def test_a_build_that_reads_cleanly_is_kept(db, folder):  # noqa: F811
    base, posting = _setup(db)
    DraftStore(db).build(posting.id, base.id, APPROVED, now=NOW)
    kit, seen = FakeKit(folder, [RUN_TOGETHER]), []  # then a clean one
    asyncio.run(_sync(db, kit, seen).run_once())
    assert len(seen) == 2 and "run together" in seen[1].compile_problem
    assert DraftStore(db).get(posting.id).state == READY
