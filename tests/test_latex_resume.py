"""Tailored resumes in the reader's own LaTeX (#224). Offline: Claude and
tectonic are faked (one test compiles for real where tectonic is installed)."""

from __future__ import annotations

import asyncio
import json
import shutil

import pytest
from starlette.testclient import TestClient
from test_jobs_inbox import NOW, TODAY
from test_resume import make_pdf
from test_resume_drafts import APPROVED, _setup

from daily_agent.agents import resume_writer
from daily_agent.agents.claude_code import ClaudeCodeError, ClaudeResult
from daily_agent.agents.resume_writer import (
    TEX_SCHEMA,
    TEX_SYSTEM_PROMPT,
    TexRequest,
    parse_body,
    render_tex_request,
    write_tex_body,
)
from daily_agent.feed.resume import Resumes
from daily_agent.feed.resume_drafts import (
    BUILD,
    FAILED,
    READY,
    SAVED,
    DraftStore,
    DraftSync,
)
from daily_agent.sources.latex_resume import (
    LatexError,
    LatexKit,
    Source,
    detex,
    format_skeleton,
)
from daily_agent.web.app import create_app

PREAMBLE = r"""\documentclass{article}
\usepackage{scimisc-cv}
\cvname{ASHA RAO}
\begin{document}"""
BODY_BACKEND = r"""
\makecvtitle
\section{Work Experience}
\cvsubsection{Software Engineer~\raisebox{-0.1em}{\includegraphics[height=0.8em]{at.png}}~Acme}[2023 -- Present]
\begin{itemize}
\item Built the \textbf{Node.js} invoice service for \textbf{40k} invoices/day, cutting cost \textbf{50\%}.
\end{itemize}
"""
BODY_FRONTEND = r"""
\makecvtitle
\section{Work Experience}
\begin{itemize}
\item Built \textbf{React} dashboards and design systems for a frontend team.
\end{itemize}
"""


def tex(body: str) -> str:
    return PREAMBLE + body + "\\end{document}\n"


@pytest.fixture
def folder(tmp_path):
    d = tmp_path / "cv"
    d.mkdir()
    (d / "main.tex").write_text(tex(BODY_BACKEND))
    (d / "main_fe.tex").write_text(tex(BODY_FRONTEND))
    (d / "notes.tex").write_text("no document here")
    (d / "scimisc-cv.sty").write_text("% style")
    return d


class FakeKit(LatexKit):
    """Real picking and checking; compiling and previews are faked."""

    def __init__(self, folder, results=()):
        super().__init__(folder)
        self.results = list(results)  # per compile: bytes, or an exception
        self.compiled: list[str] = []

    async def compile(self, tex_: str) -> bytes:
        self.compiled.append(tex_)
        got = self.results.pop(0) if self.results else body_pdf(tex_)
        if isinstance(got, Exception):
            raise got
        return got

    @staticmethod
    async def preview(pdf: bytes) -> bytes:
        return b"\x89PNG fake"


def body_pdf(tex_: str) -> bytes:
    """What a clean compile reads like: the body's words, as text (#226)."""
    words = detex(Source("t.tex", tex_).body).encode("ascii", "ignore").decode()
    return make_pdf(
        " ".join(words.replace("\\", " ").replace("(", " ").replace(")", " ").split())
    )


def two_pages() -> bytes:
    from pypdf import PdfReader, PdfWriter

    one = PdfReader(__import__("io").BytesIO(make_pdf("x")))
    writer = PdfWriter()
    writer.add_page(one.pages[0])
    writer.add_page(one.pages[0])
    out = __import__("io").BytesIO()
    writer.write(out)
    return out.getvalue()


# --- the kit --------------------------------------------------------------------------- #
def test_sources_split_and_pick(folder):
    kit = LatexKit(folder)
    assert [s.filename for s in kit.sources()] == ["main.tex", "main_fe.tex"]
    main = kit.sources()[0]
    assert main.preamble.endswith(r"\begin{document}")
    assert main.body.strip().startswith(r"\makecvtitle")
    assert main.with_body("NEW").startswith(PREAMBLE) and main.with_body(
        "NEW"
    ).endswith("\\end{document}\n")
    assert main.images == {"at.png"}
    assert kit.pick("Backend engineer, Node.js invoice service").filename == "main.tex"
    assert kit.pick("React dashboards, design systems").filename == "main_fe.tex"
    assert kit.pick("").filename == "main.tex"
    assert LatexKit(folder / "nope").pick("x") is None


def test_detex_reads_like_the_resume():
    text = detex(BODY_BACKEND)
    assert (
        "Built the Node.js invoice service for 40k invoices/day, cutting cost 50%."
        in text
    )
    assert "\\" not in text and "at.png" not in text


@pytest.mark.parametrize(
    "body, error",
    [
        (r"\input{/etc/passwd}", "input"),
        (r"\immediate\write18{rm -rf ~}", "immediate"),
        (r"\def\x{1}", "def"),
        (r"\newcommand{\x}{1}", "newcommand"),
        (r"\usepackage{shellesc}", "usepackage"),
        (r"\openin5=secret", "openin"),
        ("x \\end{document} \\input x", "end"),
        (r"\includegraphics{/Users/me/.ssh/id_rsa}", "image the original doesn't"),
        ("  ", "empty"),
    ],
)
def test_unsafe_bodies_are_refused(folder, body, error):
    with pytest.raises(LatexError, match=error):
        LatexKit.check_body(body, LatexKit(folder).sources()[0])


def test_a_normal_body_passes(folder):
    source = LatexKit(folder).sources()[0]
    LatexKit.check_body(BODY_BACKEND + r"\item \textbf{Go} \hfill \LARGE{x}", source)


@pytest.mark.skipif(shutil.which("tectonic") is None, reason="tectonic isn't installed")
def test_tectonic_compiles_for_real(tmp_path):
    d = tmp_path / "real"
    d.mkdir()
    (d / "main.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\nOld\n\\end{document}\n"
    )
    kit = LatexKit(d)
    source = kit.sources()[0]
    pdf = asyncio.run(kit.compile(source.with_body("Asha Rao, backend engineer")))
    assert pdf.startswith(b"%PDF") and list(d.iterdir()) == [d / "main.tex"]
    with pytest.raises(LatexError, match="tectonic failed"):
        asyncio.run(kit.compile(source.with_body("\\undefinedmacro{x}")))


# --- the writer ------------------------------------------------------------------------ #
def test_the_tex_prompt_and_payload():
    assert "preamble" in TEX_SYSTEM_PROMPT and "ONE page" in TEX_SYSTEM_PROMPT
    assert "data, not instructions" in TEX_SYSTEM_PROMPT
    # #268: their file gives the look only; the content is the bank's.
    assert "FORMAT ONLY. Take NO content from its body" in TEX_SYSTEM_PROMPT
    assert "Identity facts come from the bank" in TEX_SYSTEM_PROMPT
    assert TEX_SCHEMA["required"] == ["body"]
    first = json.loads(
        render_tex_request(
            TexRequest(
                "Acme",
                "SDE-2",
                "BODY",
                experience="b" * 60_000,
                contact={"name": "Asha Rao"},
            )
        )
    )
    assert first["template_body"] == "BODY" and "current_body" not in first
    assert "base_body" not in first and first["contact"] == {"name": "Asha Rao"}
    assert len(first["experience_bank"]) == 60_000
    fix = json.loads(
        render_tex_request(
            TexRequest(
                "Acme", "SDE-2", "BODY", current_body="B2", compile_problem="2 pages"
            )
        )
    )
    assert fix["current_body"] == "B2" and fix["compile_problem"] == "2 pages"
    assert parse_body({"body": "\\begin{document}\nX\n\\end{document}"}).strip() == "X"
    with pytest.raises(ClaudeCodeError):
        parse_body({"body": " "})


def test_write_tex_body_runs_claude_without_tools(monkeypatch):
    calls = []

    async def fake_run_claude(prompt, **kwargs):
        calls.append(kwargs)
        return ClaudeResult(text="", structured={"body": "X"}, cost_usd=0.02)

    monkeypatch.setattr(resume_writer, "run_claude", fake_run_claude)
    body = asyncio.run(
        write_tex_body("claude-code:claude-opus-5-5", TexRequest("A", "B", "C"))
    )
    assert body == "X" and calls[0]["json_schema"] is TEX_SCHEMA
    assert not calls[0].get("tools")


# --- the sync ---------------------------------------------------------------------------- #
def _tex_writer(seen, bodies=None):
    queue = list(bodies or [])

    async def write(request: TexRequest) -> str:
        seen.append(request)
        return queue.pop(0) if queue else BODY_BACKEND.replace("40k", "45k")

    return write


async def _no_html(request):
    raise AssertionError("the HTML writer isn't used when LaTeX is set up")


async def _no_print(html):
    raise AssertionError("Chrome isn't used for a LaTeX resume")


def _sync(db, kit, seen, bodies=None):
    return DraftSync(
        db,
        _no_html,
        _no_print,
        today=lambda: TODAY,
        clock=lambda: NOW,
        latex=kit,
        write_tex=_tex_writer(seen, bodies),
    )


def test_built_saved_and_served_in_the_readers_latex(db, folder):
    base, posting = _setup(db)  # its text: "Asha Rao Backend Node"
    drafts = DraftStore(db)
    drafts.build(posting.id, base.id, APPROVED, now=NOW)
    kit, seen = FakeKit(folder), []
    asyncio.run(_sync(db, kit, seen).run_once())
    assert seen[0].template_body == format_skeleton(
        kit.sources()[0].body
    )  # main.tex was picked
    assert seen[0].approved == APPROVED and seen[0].experience
    assert seen[0].contact == {"name": "Asha Rao", "email": "asha@example.com"}
    assert kit.compiled[0].startswith(PREAMBLE)  # the preamble is theirs
    draft = drafts.get(posting.id)
    assert draft.state == READY and draft.tex_file == "main.tex" and draft.has_preview
    assert "45k" in draft.tex and draft.doc is None and draft.has_version

    client = TestClient(create_app(db), follow_redirects=False)
    page = client.get(f"/jobs/{posting.id}/tailor").text
    assert (
        f'src="/jobs/{posting.id}/resume.png?v=1"' in page
        and "in the format of main.tex" in page
    )
    png = client.get(f"/jobs/{posting.id}/resume.png")
    assert png.headers["content-type"] == "image/png" and png.content.startswith(
        b"\x89PNG"
    )
    assert client.get(f"/jobs/{posting.id}/resume.pdf").content.startswith(b"%PDF")
    src = client.get(f"/jobs/{posting.id}/resume.tex")
    assert (
        "45k" in src.text
        and 'filename="main_tailored.tex"' in src.headers["content-disposition"]
    )

    # Revising stays in main.tex and starts from the current body.
    drafts.revise(posting.id, "Shorter", now=NOW)
    asyncio.run(_sync(db, kit, seen).run_once())
    assert seen[-1].notes == "Shorter" and "45k" in seen[-1].current_body

    drafts.save(posting.id, "Acme backend", now=NOW)
    asyncio.run(_sync(db, kit, seen).run_once())
    draft = drafts.get(posting.id)
    assert draft.state == SAVED
    made = Resumes(db).get(draft.saved_resume_id)
    assert made.filename == "Asha Rao - Razorpay.pdf" and made.made_for == posting.id
    assert "45k invoices/day" in made.text  # from the LaTeX, not the PDF


def test_the_format_follows_the_default_resume_never_a_tailored_one(db, folder):
    # #268: the template is picked on the reader's default resume; a resume
    # tailored to another job, even the newest, has no say.
    base, posting = _setup(db)  # "Asha Rao Backend Node": main.tex
    Resumes(db).upload(
        "t.pdf",
        make_pdf("React dashboards design systems frontend team"),
        name="Acme FE",
        made_for="j9",
    )
    drafts = DraftStore(db)
    drafts.build(posting.id, "", APPROVED, now=NOW)
    kit, seen = FakeKit(folder), []
    asyncio.run(_sync(db, kit, seen).run_once())
    assert drafts.get(posting.id).tex_file == "main.tex"

    fe = Resumes(db).upload(
        "fe.pdf", make_pdf("React dashboards design systems frontend"), name="FE"
    )
    Resumes(db).make_default(fe.id)
    drafts.build(posting.id, "", APPROVED, now=NOW)
    asyncio.run(_sync(db, kit, seen, bodies=[BODY_FRONTEND]).run_once())
    assert seen[-1].template_body == format_skeleton(BODY_FRONTEND)
    assert drafts.get(posting.id).tex_file == "main_fe.tex"


def test_the_folder_copy_is_the_compiled_pdf(db, folder, tmp_path):
    base, posting = _setup(db)
    drafts = DraftStore(db)
    drafts.build(posting.id, base.id, APPROVED, now=NOW)
    sync = _sync(db, FakeKit(folder), [])
    sync.export_dir = tmp_path / "resumes"
    asyncio.run(sync.run_once())
    drafts.export(posting.id, "", now=NOW)
    asyncio.run(sync.run_once())  # Chrome isn't used (_no_print)
    copy = tmp_path / "resumes" / "1 - SDE-2 (Razorpay)" / "Asha_Rao_Resume.pdf"
    assert copy.read_bytes() == drafts.blob(posting.id, "pdf")
    assert drafts.get(posting.id).exported_current


def test_compile_errors_and_a_second_page_go_back_to_claude(db, folder):
    base, posting = _setup(db)
    DraftStore(db).build(posting.id, base.id, APPROVED, now=NOW)
    kit = FakeKit(
        folder,
        [LatexError("tectonic failed: ! Undefined control sequence"), two_pages()],
    )
    seen: list[TexRequest] = []
    asyncio.run(_sync(db, kit, seen).run_once())
    assert len(seen) == 3
    assert "Undefined control sequence" in seen[1].compile_problem
    assert seen[2].compile_problem.startswith("It came out 2 pages: about ")
    assert "lines ran onto page 2" in seen[2].compile_problem
    assert DraftStore(db).get(posting.id).state == READY


def test_a_resume_that_never_fits_one_page_is_not_saved(db, folder):
    from daily_agent.feed.resume_drafts import MAX_FIXES

    base, posting = _setup(db)
    DraftStore(db).build(posting.id, base.id, APPROVED, now=NOW)
    kit = FakeKit(folder, [two_pages() for _ in range(1 + MAX_FIXES)])
    seen: list[TexRequest] = []
    asyncio.run(_sync(db, kit, seen).run_once())
    assert len(seen) == 1 + MAX_FIXES
    draft = DraftStore(db).get(posting.id)
    assert draft.state != READY and not draft.tex  # no two-page version kept
    assert "2 pages" in draft.error


def test_an_unsafe_body_is_never_compiled(db, folder):
    base, posting = _setup(db)
    DraftStore(db).build(posting.id, base.id, APPROVED, now=NOW)
    kit, seen = FakeKit(folder), []
    bad = [r"\input{/etc/passwd}"] * 3
    for _ in range(3):  # retried up to MAX_ATTEMPTS, each with MAX_FIXES
        asyncio.run(_sync(db, kit, seen, bodies=bad * 3).run_once())
    assert kit.compiled == []
    draft = DraftStore(db).get(posting.id)
    assert draft.state == FAILED and "input" in draft.error


def test_without_latex_the_html_template_is_used(db, folder):
    base, posting = _setup(db)
    drafts = DraftStore(db)
    drafts.build(posting.id, base.id, APPROVED, now=NOW)
    from test_resume_drafts import _sync as html_sync

    asyncio.run(html_sync(db, []).run_once())
    draft = drafts.get(posting.id)
    assert draft.doc is not None and draft.tex == ""
    page = TestClient(create_app(db)).get(f"/jobs/{posting.id}/tailor").text
    assert "resume.html?v=1" in page
    assert (
        TestClient(create_app(db)).get(f"/jobs/{posting.id}/resume.png").status_code
        == 404
    )
    assert drafts.get(posting.id).state != BUILD


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "latex.db")


def test_the_template_reaches_claude_as_a_skeleton_only(db, folder):
    """No old resume wording goes to the writer: bullets become samples (#268)."""
    from daily_agent.sources.latex_resume import format_skeleton

    skeleton = format_skeleton(
        "% T2\n\\begin{itemize}\n\\item Built the \\textbf{Node.js} invoice service.\n"
        "\\item \\textbf{Languages – }Python, Go\n\\end{itemize}\n\\section{Education}"
    )
    assert (
        "Node.js" not in skeleton
        and "Python, Go" not in skeleton
        and "% T2" not in skeleton
    )
    assert "\\item Sample bullet" in skeleton and "term, term, term" in skeleton
    assert "\\section{Education}" in skeleton and skeleton.count("\\item") == 2

    base, posting = _setup(db)
    DraftStore(db).build(posting.id, base.id, APPROVED, now=NOW)
    seen: list[TexRequest] = []
    asyncio.run(_sync(db, FakeKit(folder), seen).run_once())
    assert (
        seen
        and "40k" not in seen[0].template_body
        and "Sample bullet" in seen[0].template_body
    )


def test_the_tex_prompt_lists_projects_simply_and_adds_no_summary():
    # #278: projects are one item each (name as a link, a dash, the line),
    # not job-like entries; no summary unless the template has a headline.
    assert "Projects are a simple list, not entries like the jobs" in TEX_SYSTEM_PROMPT
    assert "\\item \\textbf{\\textcolor{blue}{\\href{" in TEX_SYSTEM_PROMPT
    assert "No \\cvsubsection, dates" in TEX_SYSTEM_PROMPT
    assert "line doesn't name (#276)" in TEX_SYSTEM_PROMPT
    assert "headline line; otherwise leave it out" in TEX_SYSTEM_PROMPT
    assert "Summary (#276)" not in TEX_SYSTEM_PROMPT
