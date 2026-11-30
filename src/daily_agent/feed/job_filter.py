"""A cheap first filter for jobs found in bulk (#194).

A company's job board lists every open job (hundreds, at a big company);
Claude shouldn't be asked to score them all. Before anything reaches the jobs
inbox, each job is checked against the job profile, without a model:

- **Title.** It must fit one of the profile's roles, by loose word matching:
  every word of a role (without level words like "Senior", "II" or "SDE-2"'s
  "2", and without anything in brackets) must be in the title, in any order.
  "Backend engineer" fits "Senior Backend Engineer II" and "Software
  Engineer, Backend"; "SDE-2" fits "Software Development Engineer II".
  Spellings are folded first: back-end/backend, developer/engineer, SDE/SWE =
  software engineer, SRE = site reliability, ML = machine learning, plurals.
- **Location.** It must name one of the profile's cities (Bangalore =
  Bengaluru, and the other aliases ``job_postings`` knows), or be remote
  when remote is fine. A remote job tied to somewhere else ("Remote, USA",
  "Brazil - Remote") doesn't count: the reader is in India, so only remote
  jobs that name nothing else, India or APAC pass. A location that says
  nothing usable (empty, "Multiple locations", just "India") passes. With no
  cities and remote not ticked, every location passes; with only remote
  ticked, only remote jobs do.
- **Avoid words.** A title with one of the profile's avoid words is dropped
  (the title only: a description mentions too much in passing).

An empty part of the profile doesn't filter. The source caps what it keeps
per board (newest first) either way, so even an empty profile can't flood
the inbox. Must-have keywords, level, pay and the rest are Claude's to judge.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from .job_postings import _CITY_ALIASES, NewPosting
from .job_profile import Profile

_WORD = re.compile(r"[a-z0-9]+")
# Spellings folded before comparing words.
_PHRASES = (
    (re.compile(r"\bback\s*-?\s*end\b"), "backend"),
    (re.compile(r"\bfront\s*-?\s*end\b"), "frontend"),
    (re.compile(r"\bfull\s*-?\s*stack\b"), "fullstack"),
    (re.compile(r"\bdev\s*-?\s*ops\b"), "devops"),
    (re.compile(r"\bmachine\s+learning\b"), "ml"),
    (re.compile(r"\bsite\s+reliability\b"), "sre"),
    (re.compile(r"\bsoftware\s+development\s+engineer"), "software engineer"),
    (re.compile(r"\b([a-z]+)(\d+)\b"), r"\1 \2"),  # "sde2" -> "sde 2", "l4"
)
_WORDS = {
    "sde": ("software", "engineer"),
    "swe": ("software", "engineer"),
    "sre": ("sre", "engineer"),
    "sr": ("senior",),
    "jr": ("junior",),
    "eng": ("engineer",),
    "engg": ("engineer",),
    "dev": ("engineer",),
    "developer": ("engineer",),
    "programmer": ("engineer",),
}
# Words about level, not the role: left out of a role before matching.
_LEVELS = {
    "senior",
    "junior",
    "staff",
    "principal",
    "mid",
    "level",
    "entry",
    "experienced",
    "i",
    "ii",
    "iii",
    "iv",
    "l",
}
_BRACKETS = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_WORK_MODE = re.compile(r"\b(hybrid|on-?site|in[- ]office|work from office|wfo)\b")
_REMOTE = re.compile(r"\b(remote|work from home|wfh|distributed)\b")
# The reader's own region (they're in India, as the city aliases assume): a
# job there, or remote from there, could be in any of their cities.
HOME_REGION = {"india", "in", "apac", "asia", "pacific"}
# A location made only of these says nothing about where the job is.
_VAGUE = {
    "multiple",
    "locations",
    "location",
    "various",
    "flexible",
    "tbd",
    "other",
    "n",
    "a",
    "anywhere",
    "worldwide",
    "global",
    "international",
    *HOME_REGION,
}
_ALIASES = sorted(_CITY_ALIASES.items(), key=lambda kv: -len(kv[0]))


def _fold(word: str) -> str:
    """Plurals: "engineers" -> "engineer" (both sides fold the same way)."""
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def words(text: str) -> list[str]:
    """A title or role as comparable words ("Sr. Back-end Developers" ->
    ["senior", "backend", "engineer"])."""
    text = str(text or "").lower()
    for pattern, replacement in _PHRASES:
        text = pattern.sub(replacement, text)
    out: list[str] = []
    for word in _WORD.findall(text):
        out.extend(_fold(w) for w in _WORDS.get(word, (word,)))
    return out


def role_words(role: str) -> set[str]:
    """The words a title needs to fit ``role``: no levels, numbers or
    bracketed notes ("SDE-2 (Backend)" -> {"software", "engineer"})."""
    return {
        w
        for w in words(_BRACKETS.sub(" ", str(role or "")))
        if w not in _LEVELS and not w.isdigit()
    }


def title_fits(title: str, roles: Iterable[str]) -> bool:
    """Whether ``title`` fits one of ``roles`` (any title, with no roles)."""
    wanted = [needed for needed in map(role_words, roles) if needed]
    if not wanted:
        return True
    have = set(words(title))
    return any(needed <= have for needed in wanted)


def _place(text: str) -> str:
    """A location or city as comparable words, aliases folded ("Bangalore
    Urban, Karnataka (Hybrid)" -> "bengaluru karnataka")."""
    plain = " ".join(_WORD.findall(_WORK_MODE.sub(" ", str(text or "").lower())))
    for alias, city in _ALIASES:
        plain = re.sub(rf"\b{re.escape(alias)}\b", city, plain)
    return plain


def location_fits(location: str, profile: Profile) -> bool:
    """Whether ``location`` names one of the profile's cities, or is remote
    (from the reader's region) while remote is fine. An unusable location
    passes."""
    cities = [c for c in map(_place, profile.locations) if c]
    if not cities and not profile.remote_ok:
        return True
    text = _place(location)
    if set(text.split()) <= _VAGUE:
        return True
    if any(re.search(rf"\b{re.escape(city)}\b", text) for city in cities):
        return True
    # Remote, and nowhere else but the reader's region ("Remote - India").
    return (
        profile.remote_ok
        and bool(_REMOTE.search(text))
        and set(_REMOTE.sub(" ", text).split()) <= _VAGUE
    )


def avoided(title: str, avoid: Iterable[str]) -> str:
    """The first avoid word in ``title`` ("" if none)."""
    have = f" {' '.join(words(title))} "
    for word in avoid:
        needle = " ".join(words(word))
        if needle and f" {needle} " in have:
            return word
    return ""


def fits(posting: NewPosting, profile: Profile) -> bool:
    """Whether a found job is worth storing (and Claude's time)."""
    return (
        title_fits(posting.title, profile.roles)
        and location_fits(posting.location, profile)
        and not avoided(posting.title, profile.avoid)
    )


def prefilter(
    postings: Iterable[NewPosting], profile: Profile, *, cap: int
) -> list[NewPosting]:
    """The first ``cap`` of ``postings`` (give them newest first) that fit."""
    kept: list[NewPosting] = []
    for posting in postings:
        if len(kept) >= cap:
            break
        if fits(posting, profile):
            kept.append(posting)
    return kept
