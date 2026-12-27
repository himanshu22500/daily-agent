"""Accounts on job application sites, for Apply in my Chrome (#246).

Workday (and many other ATSs) wants an account per company before it shows the
form. Rather than stop there, Claude creates the account with the reader's
email and the reader's one password for such sites, and signs in with it the
next time.

- **One password for every site** (#296, the reader's choice): made once (16
  characters, all four kinds, so it passes the stricter rules) and kept in the
  Mac's login Keychain (generic password, service ``daily-agent-apply``,
  account ``shared``). Never in the database, never on the server. Each site
  it's used on also gets an entry (account = the host), so the next run knows
  an account exists.
- A job found on LinkedIn doesn't say which site it leads to, so the login is
  given without one, with the Workday password beside it.
- Only for the company's own application site: never for the sites the reader
  is already signed in to (LinkedIn, Google, the job boards).
- The reader can see or copy it in Keychain Access, and Chrome offers to save
  it to Google Password Manager when Claude submits it.

**Workday: one login for every site** (#281). When the Keychain has the
reader's Workday password (same service, account ``workday``), every Workday
host gets that one instead of its own. Set or change it with::

    security add-generic-password -U -s daily-agent-apply -a workday -w '<password>'

A Workday site with no account yet has its entry recorded with the shared
password, so the next run knows an account exists. A site that already has an
older password of its own keeps that entry: the shared password is given, and
when sign-in fails Claude resets the account to it ("Forgot password"). Other
sites work the same way with theirs.
"""

from __future__ import annotations

import secrets
import string
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

SERVICE = "daily-agent-apply"
# Never make an account on these: the reader's own sign-ins live there.
NOT_APPLY_SITES = (
    "linkedin.com",
    "google.com",
    "gmail.com",
    "naukri.com",
    "instahyre.com",
    "indeed.com",
    "glassdoor.com",
    "glassdoor.co.in",
    "wellfound.com",
)
_SYMBOLS = "!@#$"  # the ones nearly every site accepts
# The Keychain account holding the one password for every Workday site (#281).
# Not a host (no dot), so it never clashes with a site's own entry.
WORKDAY = "workday"
# The Keychain account holding the one password for every other site (#296).
SHARED = "shared"
WORKDAY_HOSTS = ("myworkdayjobs.com", "myworkdaysite.com", "myworkday.com")

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


@dataclass(frozen=True)
class SiteAccount:
    site: str  # the host; "" when it isn't known yet (a LinkedIn link)
    email: str
    password: str
    new: bool  # no account exists yet as far as we know
    workday_password: str = ""  # for when the job turns out to be on Workday


def site_of(*urls: str) -> str:
    """The application site's host: the first of ``urls`` that isn't one of
    the reader's own sites; "" if none."""
    for url in urls:
        host = (urlsplit(str(url or "").strip()).hostname or "").lower()
        if not host:
            continue
        if any(host == s or host.endswith("." + s) for s in NOT_APPLY_SITES):
            continue
        return host
    return ""


def is_workday(site: str) -> bool:
    """Whether ``site`` (a host) is a Workday application site."""
    host = str(site or "").lower()
    return any(host == h or host.endswith("." + h) for h in WORKDAY_HOSTS)


def make_password(length: int = 16) -> str:
    """Upper, lower, digit and symbol, as most ATS password rules want."""
    pools = (string.ascii_uppercase, string.ascii_lowercase, string.digits, _SYMBOLS)
    every = "".join(pools)
    chars = [secrets.choice(pool) for pool in pools]
    chars += [secrets.choice(every) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def _run(args: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), capture_output=True, text=True, timeout=20)


class Keychain:
    """The passwords, in the macOS login Keychain (``security``)."""

    def __init__(self, run: Runner = _run, service: str = SERVICE) -> None:
        self.run = run
        self.service = service

    def get(self, site: str) -> str | None:
        done = self.run(
            ["security", "find-generic-password", "-s", self.service, "-a", site, "-w"]
        )
        if done.returncode != 0:
            return None
        return done.stdout.rstrip("\n") or None

    def put(self, site: str, password: str) -> None:
        done = self.run(
            [
                "security",
                "add-generic-password",
                "-U",
                "-s",
                self.service,
                "-a",
                site,
                "-l",
                f"daily-agent apply: {site}",
                "-w",
                password,
            ]
        )
        if done.returncode != 0:
            raise RuntimeError(
                f"couldn't save the password in the Keychain: {done.stderr.strip()[:200]}"
            )

    def shared(self) -> str:
        """The one password for every site but Workday, made the first time."""
        found = self.get(SHARED)
        if found:
            return found
        password = make_password()
        self.put(SHARED, password)
        return password

    def account(self, site: str, email: str) -> SiteAccount:
        """The login for ``site``: the reader's Workday password there when
        it's set (#281), else the shared one (#296). ``site`` "": not known
        yet, so both are given."""
        workday = self.get(WORKDAY) or ""
        if not site:
            return SiteAccount("", email, self.shared(), True, workday)
        on_workday = bool(workday) and is_workday(site)
        password = workday if on_workday else self.shared()
        found = self.get(site)
        if found is None:  # remember an account is made with it
            self.put(site, password)
        return SiteAccount(
            site, email, password, found is None, "" if on_workday else workday
        )
