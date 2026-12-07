"""Accounts on application sites for Apply in my Chrome (#246). Offline: the
``security`` CLI is a fake."""

from __future__ import annotations

import string
import subprocess
from pathlib import Path

from daily_agent.feed.chrome_apply import DriveRequest
from daily_agent.sources import chrome_driver as cd
from daily_agent.sources.site_accounts import (
    SERVICE,
    WORKDAY,
    Keychain,
    SiteAccount,
    is_workday,
    make_password,
    site_of,
)


class FakeSecurity:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], str] = {}
        self.calls: list[list[str]] = []

    def __call__(self, args):
        args = list(args)
        self.calls.append(args)
        service, site = args[args.index("-s") + 1], args[args.index("-a") + 1]
        if args[1] == "find-generic-password":
            found = self.items.get((service, site))
            return subprocess.CompletedProcess(
                args, 0 if found else 44, (found or "") + "\n", ""
            )
        self.items[(service, site)] = args[args.index("-w") + 1]
        return subprocess.CompletedProcess(args, 0, "", "")


def test_site_of_skips_the_readers_own_sites():
    wd = "https://morningstar.wd5.myworkdayjobs.com/en-US/morningstar/job/x/apply"
    assert (
        site_of("https://www.linkedin.com/jobs/view/1", wd)
        == "morningstar.wd5.myworkdayjobs.com"
    )
    assert site_of("", "https://accounts.google.com/x") == ""
    assert site_of("https://www.naukri.com/job") == ""


def test_password_meets_usual_rules():
    for _ in range(50):
        pw = make_password()
        assert len(pw) == 20
        assert any(c in string.ascii_uppercase for c in pw)
        assert any(c in string.ascii_lowercase for c in pw)
        assert any(c in string.digits for c in pw)
        assert any(not c.isalnum() for c in pw)


def test_keychain_makes_once_then_reuses():
    fake = FakeSecurity()
    chain = Keychain(run=fake)
    first = chain.account("acme.wd1.myworkdayjobs.com", "me@example.com")
    assert first.new and first.password
    again = chain.account("acme.wd1.myworkdayjobs.com", "me@example.com")
    assert not again.new and again.password == first.password
    other = chain.account("beta.wd3.myworkdayjobs.com", "me@example.com")
    assert other.password != first.password
    assert any("-U" in c for c in fake.calls)


def test_is_workday():
    assert is_workday("acme.wd1.myworkdayjobs.com")
    assert is_workday("wd3.myworkdaysite.com")
    assert is_workday("WD5.MYWORKDAY.COM")
    assert not is_workday("jobs.lever.co")
    assert not is_workday("notmyworkdayjobs.com")
    assert not is_workday("")


def test_every_workday_site_gets_the_one_workday_password():
    fake = FakeSecurity()
    fake.items[(SERVICE, WORKDAY)] = "Shared!pw1"
    chain = Keychain(run=fake)
    first = chain.account("acme.wd1.myworkdayjobs.com", "me@example.com")
    assert first.password == "Shared!pw1" and first.new
    # The site's entry is recorded, so the next run knows the account exists.
    assert fake.items[(SERVICE, "acme.wd1.myworkdayjobs.com")] == "Shared!pw1"
    again = chain.account("acme.wd1.myworkdayjobs.com", "me@example.com")
    assert again.password == "Shared!pw1" and not again.new
    other = chain.account("beta.wd3.myworkdayjobs.com", "me@example.com")
    assert other.password == "Shared!pw1" and other.new


def test_an_older_workday_password_is_kept_but_the_shared_one_is_given():
    fake = FakeSecurity()
    fake.items[(SERVICE, "acme.wd1.myworkdayjobs.com")] = "OldRandom#9"
    fake.items[(SERVICE, WORKDAY)] = "Shared!pw1"
    got = Keychain(run=fake).account("acme.wd1.myworkdayjobs.com", "me@example.com")
    # Known account: Claude signs in, and resets it to the shared one if needed.
    assert got.password == "Shared!pw1" and not got.new
    assert fake.items[(SERVICE, "acme.wd1.myworkdayjobs.com")] == "OldRandom#9"


def test_other_sites_keep_their_own_passwords():
    fake = FakeSecurity()
    fake.items[(SERVICE, WORKDAY)] = "Shared!pw1"
    got = Keychain(run=fake).account("jobs.lever.co", "me@example.com")
    assert got.new and got.password != "Shared!pw1"


def test_without_a_workday_password_workday_sites_get_their_own():
    fake = FakeSecurity()
    chain = Keychain(run=fake)
    a = chain.account("acme.wd1.myworkdayjobs.com", "me@example.com")
    b = chain.account("beta.wd3.myworkdayjobs.com", "me@example.com")
    assert a.password != b.password


def request(**over) -> DriveRequest:
    values = dict(
        title="SE",
        company="Acme",
        location="Mumbai",
        job_url="https://acme.wd1.myworkdayjobs.com/acme/job/x",
        description="",
        profile={"email": "me@example.com"},
        resume_path=Path("/tmp/x/cv.pdf"),
        resume_label="Backend",
    )
    values.update(over)
    return DriveRequest(**values)


def test_prompt_carries_the_account_and_the_rules():
    account = SiteAccount(
        "acme.wd1.myworkdayjobs.com", "me@example.com", "S3cret!pw", new=True
    )
    prompt = cd.build_prompt(request(), account)
    assert '"password": "S3cret!pw"' in prompt and '"known_account": false' in prompt
    assert "S3cret" not in cd.build_prompt(request())
    assert "create the account with them" in cd.SYSTEM_PROMPT
    assert "mail.google.com" in cd.SYSTEM_PROMPT
    assert "Never solve a CAPTCHA" in cd.SYSTEM_PROMPT


def test_driver_picks_the_application_sites_account():
    fake = FakeSecurity()
    driver = cd.ClaudeInChrome("claude-code:opus", accounts=Keychain(run=fake))
    got = driver.account_for(request())
    assert got.site == "acme.wd1.myworkdayjobs.com" and got.email == "me@example.com"
    assert driver.account_for(request(profile={})) is None
    assert (
        driver.account_for(request(job_url="https://www.linkedin.com/jobs/view/1"))
        is None
    )


def test_accounts_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("DAILY_AGENT_APPLY_CREATE_ACCOUNTS", "false")
    assert cd.ClaudeInChrome("claude-code:opus").accounts is None
    monkeypatch.delenv("DAILY_AGENT_APPLY_CREATE_ACCOUNTS")
    assert cd.ClaudeInChrome("claude-code:opus").accounts is not None


def test_keychain_failure_means_no_account():
    def broken(args):
        return subprocess.CompletedProcess(args, 1, "", "denied")

    driver = cd.ClaudeInChrome("claude-code:opus", accounts=Keychain(run=broken))
    assert driver.account_for(request()) is None
