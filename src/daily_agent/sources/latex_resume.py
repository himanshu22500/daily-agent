"""The reader's own LaTeX resume, compiled on the Mac (#224).

``DAILY_AGENT_RESUME_LATEX_DIR`` points at the folder the reader builds
their resume from: one or more ``.tex`` variants (``main.tex``,
``main_edra.tex``, …) with their ``.sty`` and images. A tailored resume
(#220) is written in that format, so it looks exactly like theirs:

- ``pick`` chooses the variant whose text best matches the resume being
  tailored.
- Claude rewrites only the **body** (between ``\\begin{document}`` and
  ``\\end{document}``). The preamble, macros and style file stay the
  reader's, byte for byte.
- ``check_body`` refuses LaTeX that could read or write files or redefine
  things before anything is compiled, because the job post Claude read is
  untrusted. Images are limited to the ones the original uses.
- ``compile`` copies the folder to a scratch directory and runs
  ``tectonic`` there, so the reader's folder is never written to.
  ``preview`` renders page 1 to PNG with macOS ``sips``, so phones (where
  Chrome won't show a PDF inline) see it too.
- Each build is then checked the way resume parsers read it (#226,
  ``feed/resume_check``); one that doesn't read cleanly goes back to Claude
  like a second page, and fails rather than being saved. XeTeX needs help to
  pass: see "Resume PDFs that parsers can read" in docs/decisions.md for
  what the style file must set (real spaces, no hyphenation).
"""

from __future__ import annotations

import asyncio
import io
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

BEGIN, END = r"\begin{document}", r"\end{document}"
COMPILE_TIMEOUT = 180.0
MAX_BODY = 40_000

# Primitives and commands a body never needs that could read or write files,
# run programs or redefine what the preamble set up.
_FORBIDDEN = re.compile(
    r"\\(input|include|includeonly|InputIfFileExists|openin|openout|read|readline|"
    r"write|immediate|special|catcode|def|edef|gdef|xdef|let|futurelet|csname|"
    r"newcommand|renewcommand|providecommand|DeclareRobustCommand|NewDocumentCommand|"
    r"RenewDocumentCommand|usepackage|RequirePackage|documentclass|directlua|"
    r"latelua|ShellEscape|write18|pdffilemoddate|pdfmdfivesum|filemodtime|"
    r"verbatiminput|lstinputlisting|includepdf|import|subimport|end\{document\}|"
    r"begin\{document\})(?![A-Za-z])"
)
_GRAPHIC = re.compile(r"\\includegraphics\s*(\[[^\]]*\])?\s*\{([^}]*)\}")
# An \item's text runs to the next \item or the end of its list.
_ITEM = re.compile(r"(\\item\b)(.*?)(?=\\item\b|\\end\{itemize\})", re.S)
# A skills line starts with its bold group name: \textbf{Languages – }...
_GROUP = re.compile(r"\\textbf\{[^{}]*\}")
SAMPLE_BULLET = r" Sample bullet: an action on \textbf{a key term}, what it did, \textbf{a figure}, the result."
SAMPLE_SKILLS = r" \textbf{Group – }term, term, term"


class LatexError(RuntimeError):
    """The body was refused, or tectonic failed; the message says why."""


@dataclass(frozen=True)
class Source:
    filename: str
    tex: str

    @property
    def preamble(self) -> str:
        return self.tex[: self.tex.index(BEGIN) + len(BEGIN)]

    @property
    def body(self) -> str:
        start = self.tex.index(BEGIN) + len(BEGIN)
        return self.tex[start : self.tex.rindex(END)]

    @property
    def tail(self) -> str:
        return self.tex[self.tex.rindex(END) :]

    def with_body(self, body: str) -> str:
        return self.preamble + "\n" + body.strip("\n") + "\n\n" + self.tail

    @property
    def images(self) -> set[str]:
        return {m.group(2).strip() for m in _GRAPHIC.finditer(self.tex)}


def detex(tex: str) -> str:
    """Rough plain text of LaTeX, for matching and search (not display)."""
    text = re.sub(r"(?<!\\)%.*", "", tex)
    text = re.sub(r"\\href\{[^}]*\}", "", text)
    text = re.sub(r"\\(textcolor|color|definecolor)\{[^}]*\}", "", text)
    text = re.sub(
        r"\\(includegraphics|raisebox|vspace|hspace)\*?(\[[^\]]*\])?\{[^}]*\}",
        " ",
        text,
    )
    text = re.sub(r"\\(begin|end)\{[^}]*\}(\[[^\]]*\])?", "\n", text)
    text = text.replace(r"\item", "\n•").replace(r"\\", "\n")
    text = re.sub(r"\\rightarrow", "→", text)
    text = re.sub(r"\\([%$&#_{}])", r"\1", text)
    text = re.sub(r"\\[A-Za-z]+\*?", " ", text)
    text = re.sub(r"\}\s*[\[{]", " ", text).replace("~", " ")
    text = re.sub(r"[{}]", "", text)
    text = re.sub(r"\[(?=[^\]]*\])", " ", text).replace("]", " ")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def hrefs(tex: str) -> list[str]:
    """The link targets of ``\\href{...}`` in ``tex`` (#226)."""
    return re.findall(r"\\href\{([^}]*)\}", tex)


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{3,}", text.lower())}


def format_skeleton(body: str) -> str:
    """A resume body as a layout sample only (#268): comment lines dropped and
    every ``\\item``'s text replaced by a sample, so none of an old resume's
    wording reaches Claude. Headings, roles, dates and commands stay."""
    kept = "\n".join(
        line for line in body.splitlines() if not line.lstrip().startswith("%")
    )

    def sample(match: re.Match) -> str:
        text = match.group(2)
        trail = text[len(text.rstrip()) :]
        skills = _GROUP.match(text.strip()) is not None
        return match.group(1) + (SAMPLE_SKILLS if skills else SAMPLE_BULLET) + trail

    return _ITEM.sub(sample, kept)


def page_count(pdf: bytes) -> int:
    from pypdf import PdfReader

    return len(PdfReader(io.BytesIO(pdf)).pages)


def overflow_lines(pdf: bytes) -> int:
    """How many lines of text ran past the first page."""
    from pypdf import PdfReader

    pages = PdfReader(io.BytesIO(pdf)).pages[1:]
    return sum(
        1
        for page in pages
        for line in (page.extract_text() or "").splitlines()
        if line.strip()
    )


class LatexKit:
    def __init__(self, folder: str | Path) -> None:
        self.folder = Path(folder).expanduser()

    def sources(self) -> list[Source]:
        """The resume variants: top-level ``.tex`` files with a document."""
        found = []
        for path in sorted(self.folder.glob("*.tex")):
            tex = path.read_text(encoding="utf-8", errors="replace")
            if BEGIN in tex and END in tex:
                found.append(Source(path.name, tex))
        return found

    def pick(self, resume_text: str) -> Source | None:
        """The variant whose words overlap most with ``resume_text``."""
        sources = self.sources()
        if not sources:
            return None
        target = _words(resume_text)
        if not target:
            return next((s for s in sources if s.filename == "main.tex"), sources[0])

        def overlap(source: Source) -> float:
            words = _words(detex(source.body))
            return len(words & target) / max(1, len(words | target))

        return max(sources, key=overlap)

    @staticmethod
    def check_body(body: str, source: Source) -> None:
        if not body.strip():
            raise LatexError("the body is empty")
        if len(body) > MAX_BODY:
            raise LatexError("the body is too long")
        bad = _FORBIDDEN.search(body)
        if bad:
            raise LatexError(f"the body uses \\{bad.group(1)}, which isn't allowed")
        allowed = source.images
        for m in _GRAPHIC.finditer(body):
            if m.group(2).strip() not in allowed:
                raise LatexError(
                    f"the body uses an image the original doesn't: {m.group(2)}"
                )

    async def compile(self, tex: str) -> bytes:
        """``tex`` compiled with tectonic, next to a copy of the folder."""
        with tempfile.TemporaryDirectory(prefix="daily-agent-tex-") as scratch:
            work = Path(scratch) / "resume"
            shutil.copytree(
                self.folder,
                work,
                ignore=shutil.ignore_patterns(".git", "*.pdf", "archive*", "*.zip"),
            )
            (work / "tailored.tex").write_text(tex, encoding="utf-8")
            proc = await asyncio.create_subprocess_exec(
                "tectonic",
                "--chatter",
                "minimal",
                "-o",
                str(work),
                str(work / "tailored.tex"),
                cwd=str(work),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), COMPILE_TIMEOUT)
            except TimeoutError as exc:
                proc.kill()
                raise LatexError("tectonic timed out") from exc
            pdf = work / "tailored.pdf"
            if proc.returncode != 0 or not pdf.exists():
                log = out.decode(errors="replace")
                errors = [line for line in log.splitlines() if "error" in line.lower()]
                raise LatexError(
                    "tectonic failed: "
                    + " | ".join((errors or log.splitlines())[-6:])[:1500]
                )
            return pdf.read_bytes()

    @staticmethod
    async def preview(pdf: bytes) -> bytes:
        """Page 1 as a PNG, ~1400px tall (macOS ``sips``)."""
        with tempfile.TemporaryDirectory(prefix="daily-agent-png-") as scratch:
            src, out = Path(scratch) / "r.pdf", Path(scratch) / "r.png"
            src.write_bytes(pdf)
            proc = await asyncio.create_subprocess_exec(
                "sips",
                "-s",
                "format",
                "png",
                "-Z",
                "1600",
                str(src),
                "--out",
                str(out),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), 60)
            return out.read_bytes() if out.exists() else b""
