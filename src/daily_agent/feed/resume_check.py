"""Does a resume PDF read correctly in resume parsers? (#226)

Recruiters' systems (an ATS, Instahyre, Naukri, ...) don't look at a resume,
they read its text. A PDF can look perfect and still read wrong:

- **Junk characters.** Glyphs with no Unicode mapping come out as ``ŵųŵŸ`` /
  ``(cid:373)``. It happened to every digit of an XeLaTeX build: the dates,
  the numbers and the email address were unreadable.
- **Words run together.** A PDF without space characters leaves the reader
  to infer the gaps. Simple readers (``pypdf``, and the tools built on it)
  don't, and get ``Portinghigh-trafficproduction…``.
- **Words split across lines.** Hyphenation turns ``extended`` into ``ex-`` +
  ``tended``, so a keyword search misses it.
- **Contact details only as links.** "LinkedIn" with the URL only inside the
  link never reaches a parser that reads text.

``check`` reads the PDF the way parsers do, with a simple reader (``pypdf``)
and a layout-aware one (``pdfminer.six``), and names each problem in plain
words. Given the source (a LaTeX build, #224) it also lists the words and
links the PDF lost. ``BLOCKING`` problems are the ones a tailored build must
not have; the rest are advice for the reader's own uploads.
"""

from __future__ import annotations

import io
import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

_LOG = logging.getLogger(__name__)

NO_TEXT, JUNK, RUN_TOGETHER, SPLIT_WORDS = "no_text", "junk", "run_together", "split"
MISSING_WORDS, MISSING_LINKS = "missing_words", "missing_links"
NO_EMAIL, NO_PHONE, LINK_ONLY = "no_email", "no_phone", "link_only"
BLOCKING = frozenset(
    {NO_TEXT, JUNK, RUN_TOGETHER, SPLIT_WORDS, MISSING_WORDS, MISSING_LINKS}
)

LONG_WORD = 25  # a "word" this long is usually several run together
MIN_JUNK = 5  # a few odd glyphs are icons; more is text that can't be read
SHOW = 6  # examples quoted in a message


@dataclass(frozen=True)
class Problem:
    code: str
    message: str

    @property
    def blocking(self) -> bool:
        return self.code in BLOCKING


@dataclass(frozen=True)
class Reading:
    """What parsers get from a PDF."""

    simple: str  # pypdf: no layout analysis, like the simplest parsers
    layout: str  # pdfminer.six: infers spaces and lines from positions
    links: tuple[str, ...]  # the URIs of its link annotations
    readable: bool = True  # False: not a PDF either reader could open


# --- reading ----------------------------------------------------------------------- #
def simple_text(data: bytes) -> tuple[str, tuple[str, ...]]:
    """pypdf's text and link URIs (raises on a PDF it can't open)."""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages, links = [], []
    for page in reader.pages:
        pages.append(page.extract_text() or "")
        for annot in page.get("/Annots") or []:
            action = annot.get_object().get("/A") or {}
            uri = action.get("/URI") if hasattr(action, "get") else None
            if uri:
                links.append(str(uri))
    return "\n".join(pages), tuple(links)


def layout_text(data: bytes) -> str:
    """pdfminer.six's text, "" if it can't read the file."""
    try:
        from pdfminer.high_level import extract_text

        return extract_text(io.BytesIO(data)) or ""
    except Exception as exc:  # noqa: BLE001 - a damaged PDF; pypdf may still read it
        _LOG.info("pdfminer couldn't read a PDF: %s", exc)
        return ""


def read(data: bytes) -> Reading:
    try:
        simple, links = simple_text(data)
    except Exception:  # noqa: BLE001 - reported as unreadable below
        simple, links = "", ()
    layout = layout_text(data)
    return Reading(simple, layout, links, readable=bool(simple or layout))


# --- looking at the text ------------------------------------------------------------- #
_URLISH = re.compile(r"@|://|www\.|\.(com|in|io|org|net|dev|ai)/", re.I)


def run_together(text: str) -> list[str]:
    """The words that are really several run together (``Portinghigh…``)."""
    tokens = text.split()
    long = [t for t in tokens if len(t) >= LONG_WORD and not _URLISH.search(t)]
    return long if len(long) >= 3 and len(long) >= 0.05 * max(1, len(tokens)) else []


_JUNK = re.compile(r"\(cid:\d+\)|[�-\x00-\x08\x0b\x0c\x0e-\x1f]")


def junk(text: str) -> list[str]:
    """Each unreadable glyph, with a little of what's around it."""
    out = []
    for m in _JUNK.finditer(text):
        start = max(0, m.start() - 12)
        out.append(" ".join(text[start : m.end() + 12].split()))
    return out if len(out) >= MIN_JUNK else []


_SPLIT = re.compile(r"\b([A-Za-z]{2,})-[ \t]*\n\s*([a-z]{2,})\b")


def split_words(text: str) -> list[str]:
    """Words broken at a line end: ``ex-/tended``."""
    return [f"{a}-/{b}" for a, b in _SPLIT.findall(text)]


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"\+?\d[\d \-().]{8,}\d")


def _has_phone(text: str) -> bool:
    return any(len(re.sub(r"\D", "", m)) >= 10 for m in _PHONE.findall(text))


def profile(uri: str) -> tuple[str, str] | None:
    """("LinkedIn", "linkedin.com/in/x") for a profile link, else None. A
    repository (github.com/user/repo) isn't a profile."""
    parts = urlsplit(uri.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = [p for p in parts.path.split("/") if p]
    if host.endswith("linkedin.com") and len(path) >= 2 and path[0] == "in":
        return "LinkedIn", f"linkedin.com/in/{path[1]}"
    if host == "github.com" and len(path) == 1:
        return "GitHub", f"github.com/{path[0]}"
    return None


_FOLD = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-"})
_LIGATURES = {"ﬁ": "fi", "ﬂ": "fl", "ﬀ": "ff", "ﬃ": "ffi", "ﬄ": "ffl"}


def _fold(text: str) -> str:
    for lig, plain in _LIGATURES.items():
        text = text.replace(lig, plain)
    return text.translate(_FOLD).lower()


def words(text: str) -> list[str]:
    """The words of ``text`` a parser would match on (lowercased, without
    surrounding punctuation, at least one letter or digit)."""
    out = []
    for token in _fold(text).split():
        token = token.strip(".,;:!?()[]{}\"'|•·*")
        if len(token) >= 2 and re.search(r"[a-z0-9]", token):
            out.append(token)
    return out


def missing_words(expected: str, layout: str) -> list[str]:
    """Words of ``expected`` that don't come out of the PDF. Spacing and line
    breaks are ignored (run-together and split words are their own
    problems), so only words that are truly lost or garbled count."""
    squashed = re.sub(r"\s+", "", _fold(layout))
    unhyphened = squashed.replace("-", "")
    lost: list[str] = []
    for word in dict.fromkeys(words(expected)):
        compact = re.sub(r"\s+", "", word)
        if compact in squashed or compact.replace("-", "") in unhyphened:
            continue
        lost.append(word)
    return lost


def _norm_link(uri: str) -> str:
    return uri.strip().rstrip("/").lower()


# --- the check ------------------------------------------------------------------------ #
def analyse(
    reading: Reading, *, expected: str = "", links: Iterable[str] = ()
) -> list[Problem]:
    if not reading.readable or not (reading.simple.strip() or reading.layout.strip()):
        return [
            Problem(
                NO_TEXT,
                "No text could be read from this PDF (a scan or an image?), so "
                "parsers see an empty resume.",
            )
        ]
    found: list[Problem] = []
    both = reading.simple + "\n" + reading.layout

    bad = junk(both)
    if bad:
        found.append(
            Problem(
                JUNK,
                f"{len(bad)} characters come out as junk, e.g. “{bad[0]}”: parsers "
                "can't read those letters or digits (often the dates, numbers or "
                "email). The font has no Unicode map for them; rebuild the PDF.",
            )
        )
    glued = run_together(reading.simple)
    if glued:
        found.append(
            Problem(
                RUN_TOGETHER,
                f"Simple parsers read the words run together, e.g. “{glued[0][:60]}…”: "
                "the PDF has no space characters between words.",
            )
        )
    split = split_words(reading.layout)
    if split:
        found.append(
            Problem(
                SPLIT_WORDS,
                "Words are split across lines ("
                + ", ".join(f"“{s}”" for s in split[:SHOW])
                + "), so a keyword search misses them: turn hyphenation off.",
            )
        )

    if expected:
        lost = missing_words(expected, reading.layout)
        if lost:
            found.append(
                Problem(
                    MISSING_WORDS,
                    f"{len(lost)} word(s) don't come out of the PDF: "
                    + ", ".join(f"“{w}”" for w in lost[:SHOW]),
                )
            )
    wanted = {_norm_link(u) for u in links if u.strip()}
    if wanted:
        have = {_norm_link(u) for u in reading.links}
        gone = sorted(wanted - have)
        if gone:
            found.append(
                Problem(
                    MISSING_LINKS,
                    "These links are missing from the PDF: " + ", ".join(gone[:SHOW]),
                )
            )

    flat = re.sub(r"\s+", "", _fold(both))
    uris = [u.strip() for u in reading.links]
    if not _EMAIL.search(both):
        mailto = next((u for u in uris if u.lower().startswith("mailto:")), "")
        found.append(
            Problem(
                NO_EMAIL,
                f"Your email ({mailto[7:]}) is only a link, not text: write it out."
                if mailto
                else "No email address in the text.",
            )
        )
    if not _has_phone(both):
        tel = next((u for u in uris if u.lower().startswith("tel:")), "")
        found.append(
            Problem(
                NO_PHONE,
                f"Your phone ({tel[4:]}) is only a link, not text: write it out."
                if tel
                else "No phone number in the text.",
            )
        )
    seen = set()
    for uri in uris:
        got = profile(uri)
        if got is None or got[1] in seen:
            continue
        seen.add(got[1])
        if got[1].lower() not in flat:
            found.append(
                Problem(
                    LINK_ONLY,
                    f"Your {got[0]} ({got[1]}) is only a link, so parsers that read "
                    f"text never see it: write the URL out.",
                )
            )
    return found


def check(
    data: bytes, *, expected: str = "", links: Iterable[str] = ()
) -> list[Problem]:
    """The problems parsers would have with this PDF ([] if it reads cleanly)."""
    return analyse(read(data), expected=expected, links=links)


def blocking(problems: Iterable[Problem]) -> list[Problem]:
    return [p for p in problems if p.blocking]


def summary(problems: Iterable[Problem]) -> str:
    return " ".join(p.message for p in problems)


def dumps(problems: Iterable[Problem]) -> str:
    return json.dumps([[p.code, p.message] for p in problems], ensure_ascii=False)


def loads(stored: str) -> tuple[Problem, ...] | None:
    """Stored problems; None if never checked ("")."""
    if not stored:
        return None
    try:
        return tuple(Problem(str(c), str(m)) for c, m in json.loads(stored))
    except (ValueError, TypeError):
        return None
