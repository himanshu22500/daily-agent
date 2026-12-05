"""Naukri jobs applied to on Naukri by the Mac (#240): one job's attempt
(already applied, closed, company site, Apply, the recruiter's questions in
Naukri's chat, handing over what only the reader can answer, stops, dry
run), the Ask-loop step (which jobs, how each outcome moves the job, Claude's
request), the catalogue keeping company-site jobs, /jobs and Try again, and
the wiring. Offline: a fake browser shaped like Naukri's page, apply and chat
answers (seen on 2026-12-04); tmp_path SQLite (or Postgres in CI)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from daily_agent import cli
from daily_agent.agents.application_writer import Proposal
from daily_agent.feed.job_applications import MULTISELECT, SELECT, TEXT
from daily_agent.feed.job_postings import APPLIED as STATE_APPLIED
from daily_agent.feed.job_postings import (
    APPROVED,
    ATS,
    READY,
    SCORED,
    SKIPPED,
    JobPostings,
    NewPosting,
)
from daily_agent.feed.job_postings import FAILED as STATE_FAILED
from daily_agent.sources import job_portals
from daily_agent.sources.job_portals import (
    ALREADY,
    APPLIED,
    CLOSED,
    COMPANY_SITE,
    FAILED,
    NAUKRI,
    NEEDS_YOU,
    WOULD_APPLY,
    Fetched,
    Loaded,
    PortalStopped,
)
from daily_agent.sources.naukri_apply import (
    APPLY_BUTTON,
    CHAT_SAVE,
    CHAT_TEXT,
    SKIP,
    applied_in,
    choice,
    naukri_apply,
    questions_of,
)
from daily_agent.sources.portal_apply import NaukriApply
from daily_agent.web.app import create_app

NOW = datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc)
IST = timezone(timedelta(hours=5, minutes=30))
JOB = "021226010095"

# The recruiter's questions, as Naukri sends them.
CTC = {
    "questionId": "53846594",
    "questionName": "What is your current CTC in Lacs per annum?",
    "questionType": "Text Box",
    "isMandatory": False,
    "answerOption": {},
}
NOTICE = {
    "questionId": "53846596",
    "questionName": "What is your notice period?",
    "questionType": "List Menu",
    "isMandatory": False,
    "answerOption": {"0": "15 Days or less", "1": "1 Month", "2": "2 Months"},
}
CITIES = {
    "questionId": "53937679",
    "questionName": "Which of these locations are you willing to relocate to?",
    "questionType": "Check Box",
    "isMandatory": True,
    "answerOption": {"1": "Bengaluru", "2": "Chennai", "3": "Hyderabad"},
}
GENAI = {
    "questionId": "53937681",
    "questionName": "How many years of experience do you have in Generative Ai ?",
    "questionType": "Radio Button",
    "isMandatory": True,
    "answerOption": {"1": "No experience", "2": "<3 years", "3": "3-5 years"},
}


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "naukri.db")


def nk_url(job_id: str = JOB) -> str:
    return f"https://www.naukri.com/job-listings-ai-backend-engineer-acme-bengaluru-{job_id}"


def said(*lines, leaf=False, **extra) -> dict:
    """A chat reply (``botapi/v5/respond``, or the apply's ``chatbotResponse``)."""
    return {
        "speechResponse": [{"response": line, "type": "text"} for line in lines],
        "options": [],
        "isLeafNode": leaf,
        **extra,
    }


def applied_answer(job_id: str = JOB) -> dict:
    return {
        "statusCode": 0,
        "jobs": [
            {
                "status": 200,
                "message": "You have successfully applied to this job.",
                "jobId": job_id,
            }
        ],
        "applyStatus": {job_id: 200},
    }


class FakeNaukri:
    """Naukri for one session: each job's page and details, what Apply does,
    and the recruiter's chat, asking ``asks`` (question names) in order."""

    def __init__(
        self,
        *,
        applied=False,
        closed=False,
        redirect="",
        hide=False,
        questions=(),
        asks=None,
        chips=False,
        button=True,
        page=None,
        on_apply=None,
        after=None,
        leaf_last=False,
    ):
        self.applied = applied
        self.closed = closed
        self.redirect = redirect
        self.hide = hide
        self.questions = list(questions)
        self.asks = (
            [q["questionName"] for q in self.questions] if asks is None else asks
        )
        self.chips = chips  # choices drawn as chips: picking one sends it
        self.button = button
        self.page = page
        self.on_apply = on_apply  # the Apply click's answers, instead
        self.after = after  # what the chat says after an answer, instead
        # Naukri marks its last question as the leaf (seen 2026-12-05).
        self.leaf_last = leaf_last
        self.calls: list[tuple] = []
        self.opened = 0
        self.at = 0  # the question the chat is showing

    @asynccontextmanager
    async def __call__(self):
        self.opened += 1
        yield self

    async def goto(self, url, *, capture=""):
        self.calls.append(("goto", url))
        if self.page is not None:
            return self.page
        if self.closed:
            return Loaded(
                "https://www.naukri.com/ai-engineer-jobs-in-bengaluru?expJD=true",
                "AI Engineer Jobs",
            )
        job = {
            "jobId": JOB,
            "title": "AI Backend Engineer",
            "description": "<p>Build agents.</p>",
            "hideApplyButton": self.hide,
        }
        if self.applied:
            job["applyDate"] = "2026-12-04 12:08:51"
        if self.redirect:
            job["applyRedirectUrl"] = self.redirect
        return Loaded(url, "AI Backend Engineer - Acme", [{"jobDetails": job}])

    async def fetch(self, url, **kw):  # pragma: no cover - not used on Naukri
        raise AssertionError("no fetch")

    async def has(self, selector):
        self.calls.append(("has", selector))
        return self.button

    async def fill(self, selector, text):
        self.calls.append(("fill", selector, text))
        return selector == CHAT_TEXT

    async def click(self, selector, *, capture="", wait_ms=0, settle_ms=0):
        self.calls.append(("click", selector))
        if selector == APPLY_BUTTON:
            if not self.button:
                return None
            if self.on_apply is not None:
                return self.on_apply()
            if not self.questions:
                self.applied = True
                return [Fetched(200, applied_answer())]
            reply = {
                "statusCode": 0,
                "jobs": [{"jobId": JOB, "questionnaire": self.questions}],
                "chatbotResponse": said(
                    "Hi, thank you for showing interest. Kindly answer all the "
                    "recruiter's questions to successfully apply for the job.",
                    self.asks[0],
                ),
            }
            return [Fetched(200, reply)]
        if selector == CHAT_SAVE:
            return self._next()
        if selector == choice(SKIP) and not self._choices():
            return self._next()  # a text question's skip chip
        return self._next() if self.chips else []

    def _choices(self) -> bool:
        asked = self.asks[self.at]
        q = next(q for q in self.questions if q["questionName"] == asked)
        return q["questionType"] != "Text Box"

    def _next(self) -> list[Fetched]:
        if self.after is not None:
            return [Fetched(200, self.after)]
        self.at += 1
        if self.at < len(self.asks):
            leaf = self.leaf_last and self.at == len(self.asks) - 1
            return [Fetched(200, said(self.asks[self.at], leaf=leaf))]
        self.applied = True
        leaf = said("Thank you for your responses.", leaf=True, isApply=True)
        return [Fetched(200, leaf), Fetched(200, applied_answer())]

    def did(self, kind):
        return [c[1:] for c in self.calls if c[0] == kind]


def answers(values: dict, seen: list | None = None):
    """Claude, answering by question id: a value, or ``None`` for
    needs_you (a missing id is left empty)."""

    async def answer(fields):
        if seen is not None:
            seen.append(fields)
        return {
            f.key: Proposal(
                f.key, values.get(f.key) or "", values.get(f.key, "") is None, ""
            )
            for f in fields
        }

    return answer


def attempt(fake, *, answer=None, job_id=JOB, url=None, **kw):
    return asyncio.run(
        naukri_apply(fake, job_id, url or nk_url(job_id), answer=answer, **kw)
    )


# --- one job: no questions --------------------------------------------------------- #
def test_apply_clicks_apply_and_checks_the_page_says_applied():
    fake = FakeNaukri()
    assert attempt(fake).outcome == APPLIED
    assert fake.did("click") == [(APPLY_BUTTON,)]
    assert len(fake.did("goto")) == 2  # the page, before and after


@pytest.mark.parametrize(
    ("kw", "outcome", "why"),
    [
        ({"applied": True}, ALREADY, ""),
        ({"closed": True}, CLOSED, "No longer open on Naukri"),
        ({"hide": True}, FAILED, "Naukri shows no Apply button for this job"),
    ],
)
def test_jobs_settled_on_naukri_are_not_clicked(kw, outcome, why):
    fake = FakeNaukri(**kw)
    got = attempt(fake)
    assert (got.outcome, got.why) == (outcome, why)
    assert fake.did("click") == []


def test_a_company_site_job_is_not_applied_to_here():
    link = "https://jobs.smartrecruiters.com/Nagarro1/744000164773959"
    fake = FakeNaukri(redirect=link)
    got = attempt(fake)
    assert (got.outcome, got.link) == (COMPANY_SITE, link)
    assert fake.did("click") == []


def test_apply_not_taken_fails_with_what_naukri_said():
    refused = {
        "statusCode": 0,
        "jobs": [{"jobId": JOB, "status": 409, "message": "Daily quota exhausted"}],
    }
    fake = FakeNaukri(on_apply=lambda: [Fetched(200, refused)])
    got = attempt(fake)
    assert got.outcome == FAILED and "Daily quota exhausted" in got.why
    silent = attempt(FakeNaukri(on_apply=lambda: []))
    assert silent.outcome == FAILED and "sent nothing" in silent.why
    assert attempt(FakeNaukri(button=False)).why == "Naukri showed no Apply button"


def test_sent_counts_even_if_the_page_lags():
    fake = FakeNaukri(on_apply=lambda: [Fetched(200, applied_answer())])
    assert attempt(fake).outcome == APPLIED  # the page never showed applyDate


def test_signed_out_or_refused_raises():
    login = Loaded("https://www.naukri.com/nlogin/login?URL=x", "Login - Naukri")
    with pytest.raises(PortalStopped, match="Signed out of Naukri"):
        attempt(FakeNaukri(page=login))
    refused = FakeNaukri(on_apply=lambda: [Fetched(403, None)])
    with pytest.raises(PortalStopped, match="Naukri refused"):
        attempt(refused)


def test_dry_run_only_looks_for_the_button():
    fake = FakeNaukri()
    assert attempt(fake, dry_run=True).outcome == WOULD_APPLY
    assert fake.did("click") == [] and fake.did("has") == [(APPLY_BUTTON,)]
    assert attempt(FakeNaukri(button=False), dry_run=True).outcome == FAILED


def test_not_a_naukri_link_is_never_opened():
    fake = FakeNaukri()
    got = attempt(fake, url="https://evil.example/job-listings-x-021226010095")
    assert got.outcome == FAILED and fake.calls == []
    assert attempt(fake, job_id="../../x").outcome == FAILED and fake.calls == []


# --- one job: the recruiter's questions -------------------------------------------- #
def test_questions_are_answered_in_the_chat_then_it_applies():
    seen: list = []
    fake = FakeNaukri(questions=[CTC, NOTICE, CITIES, GENAI])
    claude = answers(
        {
            "53846594": "25",
            "53846596": "15 Days or less",
            "53937679": "Bengaluru\nHyderabad",
            "53937681": "<3 years",
        },
        seen,
    )
    got = attempt(fake, answer=claude)
    assert (got.outcome, got.why) == (APPLIED, "answered 4 of Naukri's questions")
    # Claude saw every question as a form field.
    fields = {f.key: f for f in seen[0]}
    assert (fields["53846594"].kind, fields["53846594"].required) == (TEXT, False)
    assert fields["53846596"].kind == SELECT
    assert fields["53846596"].options == ("15 Days or less", "1 Month", "2 Months")
    assert (fields["53937679"].kind, fields["53937679"].required) == (MULTISELECT, True)
    assert fields["53937681"].kind == SELECT
    # Typed and ticked like the reader would, each followed by Save.
    assert fake.did("fill") == [(CHAT_TEXT, "25")]
    assert fake.did("click") == [
        (APPLY_BUTTON,),
        (CHAT_SAVE,),
        (choice("15 Days or less"),),
        (CHAT_SAVE,),
        (choice("Bengaluru"),),
        (choice("Hyderabad"),),
        (CHAT_SAVE,),
        (choice("<3 years"),),
        (CHAT_SAVE,),
    ]


def test_questions_the_chat_skips_are_not_answered():
    # Naukri already has the notice period: the chat asks only the CTC.
    fake = FakeNaukri(questions=[CTC, NOTICE], asks=[CTC["questionName"]])
    claude = answers({"53846594": "25", "53846596": "1 Month"})
    assert attempt(fake, answer=claude).outcome == APPLIED
    assert fake.did("click") == [(APPLY_BUTTON,), (CHAT_SAVE,)]


def test_optional_questions_claude_cant_answer_are_skipped():
    fake = FakeNaukri(questions=[CTC, NOTICE])
    got = attempt(fake, answer=answers({}))
    assert got == job_portals.Attempt(
        APPLIED, "answered 0 of Naukri's questions, skipped 2 optional"
    )
    assert fake.did("fill") == []
    assert fake.did("click") == [
        (APPLY_BUTTON,),
        (choice(SKIP),),  # the text question's chip sends at once
        (choice(SKIP),),
        (CHAT_SAVE,),
    ]


def test_choices_drawn_as_chips_send_without_save():
    fake = FakeNaukri(questions=[GENAI], chips=True)
    claude = answers({"53937681": "3-5 years"})
    assert attempt(fake, answer=claude).outcome == APPLIED
    assert fake.did("click") == [(APPLY_BUTTON,), (choice("3-5 years"),)]


def test_a_required_question_only_the_reader_can_answer_hands_it_over():
    fake = FakeNaukri(questions=[CTC, CITIES])
    got = attempt(fake, answer=answers({"53846594": "25", "53937679": None}))
    assert got.outcome == NEEDS_YOU
    assert got.why == (
        "Naukri asks “Which of these locations are you willing to relocate to?”"
    )
    assert fake.did("fill") == [] and fake.did("click") == [(APPLY_BUTTON,)]


def test_a_required_question_of_an_unknown_kind_hands_it_over():
    date_q = {
        "questionId": "1",
        "questionName": "When can you join?",
        "questionType": "Calendar",
        "isMandatory": True,
        "answerOption": {},
    }
    seen: list = []
    fake = FakeNaukri(questions=[CTC, date_q])
    got = attempt(fake, answer=answers({"53846594": "25"}, seen))
    assert (got.outcome, got.why) == (NEEDS_YOU, "Naukri asks “When can you join?”")
    assert [f.key for f in seen[0]] == ["53846594"]  # Claude isn't asked it


def test_without_claude_required_questions_need_the_reader():
    got = attempt(FakeNaukri(questions=[CITIES]), answer=None)
    assert got.outcome == NEEDS_YOU


def test_an_answer_naukri_didnt_take_stops_with_what_it_said():
    fake = FakeNaukri(questions=[CTC], after=said("Please enter a valid number"))
    got = attempt(fake, answer=answers({"53846594": "twenty"}))
    assert got.outcome == FAILED
    assert got.why == "Naukri said: “Please enter a valid number”"


def test_a_choice_missing_from_the_page_stops():
    class NoLabel(FakeNaukri):
        async def click(self, selector, **kw):
            if selector.startswith("label["):
                self.calls.append(("click", selector))
                return None
            return await super().click(selector, **kw)

    got = attempt(NoLabel(questions=[GENAI]), answer=answers({"53937681": "<3 years"}))
    assert got.outcome == FAILED and "Couldn't answer “How many years" in got.why


def test_naukri_shapes():
    reply = {"statusCode": 0, "jobs": [{"jobId": JOB, "questionnaire": [CTC, CITIES]}]}
    fields = questions_of(reply, JOB)
    assert [(f.key, f.kind, f.required) for f in fields] == [
        ("53846594", TEXT, False),
        ("53937679", MULTISELECT, True),
    ]
    assert questions_of(reply, "999") == [] and questions_of(None, JOB) == []
    assert applied_in(applied_answer(), JOB) and not applied_in(reply, JOB)
    assert applied_in({"applyStatus": {JOB: 200}}, JOB)
    # Option text goes into the selector quoted.
    assert choice('Say "hi"') == (
        'label[for="Say \\"hi\\""], .chatbot_Chip:has-text("Say \\"hi\\"")'
    )


# --- the Ask-loop step ------------------------------------------------------------- #
def add(
    db, job_id, *, score=80, state=SCORED, source=NAUKRI, apply_url="", company="Acme"
):
    store = JobPostings(db)
    posting = store.add(
        NewPosting(
            source=source,
            external_id=job_id,
            url=nk_url(job_id),
            title=f"AI Engineer {job_id[-2:]}",
            company=f"{company} {job_id[-2:]}",
            location="Bengaluru",
            description="Build agents.",
            apply_url=apply_url,
        ),
        now=NOW,
    )
    if score is not None:
        posting = store.score(posting.id, score, ["fit"], [], min_score=60, now=NOW)
    if state == APPROVED:
        posting = store.approve(posting.id, now=NOW)
    elif state == READY:
        posting = store.mark_ready(posting.id, now=NOW)
    return posting


async def _no_sleep(_s):
    return None


def applier(db, fake, **kw):
    return NaukriApply(
        db, browser=fake, sleep=_no_sleep, zone=IST, clock=lambda: NOW, **kw
    )


SITE = "https://jobs.smartrecruiters.com/Acme/1"


def test_waiting_is_naukri_jobs_applied_on_naukri(db):
    good = add(db, "021226000001", score=90)
    approved = add(db, "021226000002", score=50, state=APPROVED)
    add(db, "021226000003", score=95, apply_url=SITE)  # the company's site
    add(db, "021226000004", score=40)  # below the minimum
    add(db, "000000000005", source="instahyre", score=95)  # not Naukri
    assert [p.id for p in applier(db, FakeNaukri()).waiting()] == [good.id, approved.id]


def test_a_pass_applies_and_moves_each_job_on(db):
    posting = add(db, JOB, score=90)
    step = applier(db, FakeNaukri())
    report = asyncio.run(step.run_once())
    assert (report.checked, report.written, report.remaining) == (1, 1, 0)
    after = JobPostings(db).get(posting.id)
    assert after.state == STATE_APPLIED and after.company_id


def test_a_company_site_job_goes_back_to_the_catalogue(db):
    # Read from the list only: it looked like a Naukri apply until opened.
    posting = add(db, JOB, score=90)
    step = applier(db, FakeNaukri(redirect=SITE))
    asyncio.run(step.run_once())
    after = JobPostings(db).get(posting.id)
    assert (after.state, after.apply_url, after.apply_kind) == (SCORED, SITE, ATS)
    assert not after.applies_on_site and step.waiting() == []


def test_needs_you_hands_it_back_with_the_question(db):
    posting = add(db, JOB, score=90)
    step = applier(db, FakeNaukri(questions=[CITIES]), write=None)
    report = asyncio.run(step.run_once())
    after = JobPostings(db).get(posting.id)
    assert after.state == STATE_FAILED and report.failed == 1
    assert after.skip_reason.startswith("Naukri asks “Which of these locations")
    assert step.waiting() == []


def test_closed_is_skipped(db):
    posting = add(db, JOB, score=90)
    asyncio.run(applier(db, FakeNaukri(closed=True)).run_once())
    after = JobPostings(db).get(posting.id)
    assert (after.state, after.skip_reason) == (SKIPPED, "No longer open on Naukri")


def test_claude_gets_the_job_the_profile_and_the_resume(db):
    posting = add(db, JOB, score=90)
    asked = []

    async def write(request):
        asked.append(request)
        return {f.key: Proposal(f.key, "Bengaluru", False, "") for f in request.fields}

    step = applier(db, FakeNaukri(questions=[CITIES]), write=write)
    assert asyncio.run(step.run_once()).written == 1
    request = asked[0]
    assert (request.company, request.title) == (posting.company, posting.title)
    assert request.description == "Build agents." and request.url == posting.url
    assert [f.label for f in request.fields] == [CITIES["questionName"]]
    assert request.today == "2026-12-04" and isinstance(request.profile, dict)


def test_per_site_daily_limits_count_only_this_site(db):
    from daily_agent.feed.job_search import JobSearch

    ih = add(db, "000000000009", source="instahyre", score=90)
    JobPostings(db).mark_applied(ih.id, JobSearch(db), today=date(2026, 12, 4), now=NOW)
    add(db, JOB, score=90)
    step = applier(db, FakeNaukri(), per_day=1)
    assert step.applied_today() == 0
    assert asyncio.run(step.run_once()).written == 1
    assert step.applied_today() == 1


# --- the catalogue, /jobs and Try again ---------------------------------------------- #
def test_resume_work_leaves_naukri_applied_jobs_alone(db):
    from daily_agent.feed.resume_prep import ResumePrep

    on_naukri = add(db, "021226000001", score=90, state=APPROVED)
    on_site = add(db, "021226000002", score=90, state=APPROVED, apply_url=SITE)

    async def never(_request):
        raise AssertionError("not called")

    prep = ResumePrep(db, never, today=lambda: date(2026, 12, 4), clock=lambda: NOW)
    prep.queue("fingerprint")
    assert prep.store._raw(on_naukri.id) is None
    assert prep.store._raw(on_site.id) is not None


def test_jobs_page_lists_company_site_jobs_and_hides_naukri_applied_ones(db):
    add(db, "021226000001", score=90, company="Hidden")
    add(db, "021226000002", score=90, apply_url=SITE, company="Listed")
    add(db, "000000000003", source="instahyre", score=90, company="Also")
    client = TestClient(create_app(db), follow_redirects=False)
    page = client.get("/jobs").text
    assert "Listed 02" in page and "Hidden 01" not in page and "Also 03" not in page
    assert (
        "2 Instahyre and Naukri jobs the Mac will apply to on the site itself" in page
    )


def test_try_again_puts_a_handed_back_job_back_in_the_queue(db):
    posting = add(db, JOB, score=90)
    JobPostings(db).mark_failed(posting.id, "Naukri asks “Which city?”")
    client = TestClient(create_app(db), follow_redirects=False)
    ready = client.get("/jobs?tab=ready").text
    assert "Naukri asks “Which city?”" in ready and "Try again" in ready
    assert "Change the resume" not in ready
    res = client.post(f"/jobs/{posting.id}", data={"do": "ready"})
    assert res.status_code == 303
    assert JobPostings(db).get(posting.id).state == READY
    assert [p.id for p in applier(db, FakeNaukri()).waiting()] == [posting.id]


def test_set_apply_link_keeps_the_state(db):
    posting = add(db, JOB, score=90, state=APPROVED)
    store = JobPostings(db)
    after = store.set_apply_link(posting.id, "https://careers.acme.com/jobs/1", now=NOW)
    assert (after.state, after.apply_kind) == (APPROVED, "external")
    with pytest.raises(Exception, match="apply link"):
        store.set_apply_link(posting.id, "")
    with pytest.raises(KeyError):
        store.set_apply_link("nope", SITE)


# --- wiring ----------------------------------------------------------------------- #
def test_wired_only_where_a_session_was_saved_and_on(monkeypatch, tmp_path, db):
    settings = SimpleNamespace(
        db=db,
        job_portals=True,
        naukri_apply=True,
        instahyre_apply=True,
        job_min_score=70,
        naukri_apply_per_day=5,
        instahyre_apply_per_day=4,
        timezone="Asia/Kolkata",
    )
    monkeypatch.setattr(job_portals, "PROFILE_DIR", tmp_path / "missing")
    assert cli._naukri_apply(settings, "claude-code:opus") is None
    assert cli._portal_apply(settings, "claude-code:opus") == []
    saved = tmp_path / "jobs-browser"
    saved.mkdir()
    monkeypatch.setattr(job_portals, "PROFILE_DIR", saved)
    step = cli._naukri_apply(settings, "claude-code:opus")
    assert (step.min_score, step.per_day, step.site) == (70, 5, NAUKRI)
    assert step.write is not None
    assert [s.site for s in cli._portal_apply(settings, "claude-code:opus")] == [
        "instahyre",
        NAUKRI,
    ]
    settings.naukri_apply = False
    assert cli._naukri_apply(settings, "claude-code:opus") is None


def test_the_last_question_marked_leaf_is_still_answered():
    """Naukri sends the last question with isLeafNode: it must be answered,
    or the application is never sent (Grid Dynamics, 2026-12-05)."""
    questions = [
        {
            "questionId": "1",
            "questionName": "Total Experience",
            "questionType": "Text Box",
            "isMandatory": True,
            "answerOption": {},
        },
        {
            "questionId": "2",
            "questionName": "Current Location or Willing to Work in Below Location",
            "questionType": "Check Box",
            "isMandatory": True,
            "answerOption": {"1": "Bangalore", "2": "Hyderabad"},
        },
    ]
    fake = FakeNaukri(questions=questions, leaf_last=True, chips=True)
    got = attempt(fake, answer=answers({"1": "3", "2": "Bangalore"}))
    assert got.outcome == APPLIED
    assert (choice("Bangalore"),) in fake.did("click")
