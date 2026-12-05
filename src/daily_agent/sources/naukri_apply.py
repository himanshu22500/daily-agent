"""Applying to one Naukri job on Naukri, in the logged-in jobs browser (#240).

Naukri's own **Apply** sends the resume on the reader's Naukri profile, so
the Mac applies to those jobs itself (``portal_apply.NaukriApply``). A job
that sends applicants to the company's site ("Apply on company site") isn't
applied to here: it goes back to the catalogue with its link, where a
tailored resume can be sent.

``naukri_apply`` opens the job's page and reads its details
(``/jobapi/v4/job/<id>``, the page's own request):

- ``applyDate`` → already applied; an apply link → the company's site; a
  closed job (sent to ``?expJD=true``) → closed.
- Otherwise it clicks **Apply**, the reader's own button. Naukri answers
  (``POST .../apply-workflow/v1/apply``) either "You have successfully
  applied", or with the recruiter's questions (``questionnaire``) in a chat
  drawer.
- Questions: ``answer`` (Claude, from the job profile, its answers bank and
  the resume; ``agents/application_writer.py``) answers them all first. If a
  required one needs the reader, nothing is answered: the job goes back to
  them with the question. Otherwise each question the chat asks is answered
  the way the reader would: typed into its text box, or its choice ticked,
  then Save (``.../chatbot-services/botapi/v5/respond``). Questions Naukri
  already has answers for are skipped by the chat itself; optional ones
  Claude can't answer are skipped ("Skip this question"). After the last one
  the chat sends the application.
- Then the job's page must show it applied (``applyDate``).

Shapes seen on 2026-12-04: question types "Text Box", "List Menu" and
"Radio Button" (one choice), "Check Box" (several).
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable

from ..agents.application_writer import Proposal
from ..feed.job_applications import MULTISELECT, SELECT, TEXT, TEXTAREA, FormField
from .job_portals import (
    ALREADY,
    APPLIED,
    CLOSED,
    COMPANY_SITE,
    FAILED,
    NAUKRI,
    NAUKRI_BASE,
    NAUKRI_JOB_CAPTURE,
    NEEDS_YOU,
    WOULD_APPLY,
    Attempt,
    Browser,
    Fetched,
    PortalStopped,
    _site_url,
    _text,
    fetch_stop,
    naukri_apply_url,
    naukri_closed,
    page_stop,
)

APPLY_BUTTON = "#apply-button"
APPLY_CAPTURE = r"/apply-workflow/v\d+/apply\b"
# Naukri's answers while applying: the apply call and the chat's replies.
CHAT_CAPTURE = APPLY_CAPTURE + r"|/chatbot-services/botapi/v\d+/respond\b"
CHAT_TEXT = '.chatbot_SendMessageContainer [contenteditable="true"]'
CHAT_SAVE = ".sendMsgbtn_container .sendMsg"
SKIP = "Skip this question"
CHAT_SETTLE_MS = 4_000  # the chat sends the application ~2 s after the last answer
CHOICE_WAIT_MS = 2_500  # a chip sends at once; a tick waits for Save
MAX_QUESTIONS = 30

# Naukri's question types, as the application writer's field kinds.
KINDS = {
    "text box": TEXT,
    "text area": TEXTAREA,
    "textarea": TEXTAREA,
    "list menu": SELECT,
    "radio button": SELECT,
    "drop down": SELECT,
    "dropdown": SELECT,
    "check box": MULTISELECT,
    "checkbox": MULTISELECT,
}

Answerer = Callable[[list[FormField]], Awaitable[dict[str, Proposal]]]
_ID = re.compile(r"^\d{6,20}$")


def _norm(text: str) -> str:
    return " ".join(str(text or "").split()).rstrip(" ?").lower()


def _job(captured: list[object]) -> dict | None:
    for body in captured:
        job = body.get("jobDetails") if isinstance(body, dict) else None
        if isinstance(job, dict):
            return job
    return None


def applied_in(body: object, job_id: str) -> bool:
    """Whether an apply answer says the job was applied to."""
    if not isinstance(body, dict):
        return False
    status = body.get("applyStatus")
    if isinstance(status, dict) and status.get(job_id) == 200:
        return True
    return any(
        isinstance(job, dict)
        and str(job.get("jobId")) == job_id
        and job.get("status") == 200
        for job in body.get("jobs") or ()
    )


def _said(body: object) -> str:
    """What Naukri said about the application, if anything."""
    if not isinstance(body, dict):
        return ""
    for job in body.get("jobs") or ():
        if isinstance(job, dict) and _text(job.get("message")):
            return _text(job.get("message"))
    return _text(body.get("message"))


def questions_of(body: object, job_id: str) -> list[FormField]:
    """The recruiter's questions in an apply answer, as form fields (``key``:
    Naukri's question id; ``kind`` "" for a type the Mac can't answer)."""
    if not isinstance(body, dict):
        return []
    for job in body.get("jobs") or ():
        if not isinstance(job, dict) or str(job.get("jobId")) != job_id:
            continue
        fields = []
        for q in (job.get("questionnaire") or ())[:MAX_QUESTIONS]:
            if not isinstance(q, dict) or not _text(q.get("questionId")):
                continue
            options = (
                q.get("answerOption") if isinstance(q.get("answerOption"), dict) else {}
            )
            fields.append(
                FormField(
                    key=_text(q.get("questionId")),
                    label=_text(q.get("questionName"), 500),
                    kind=KINDS.get(_norm(q.get("questionType")), ""),
                    required=bool(q.get("isMandatory")),
                    options=tuple(_text(o) for o in options.values() if _text(o)),
                )
            )
        return fields
    return []


def _asked(state: dict) -> str:
    """The question the chat is showing: the last thing it said."""
    said = [
        _text(s.get("response"), 500)
        for s in state.get("speechResponse") or ()
        if isinstance(s, dict) and _text(s.get("response"))
    ]
    return said[-1] if said else ""


def _quoted(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def choice(text: str) -> str:
    """A choice in the chat: its radio or checkbox's label (``for`` is the
    option's text), or a chip."""
    q = _quoted(text)
    return f'label[for="{q}"], .chatbot_Chip:has-text("{q}")'


def _short(question: str) -> str:
    return question if len(question) <= 110 else question[:107].rstrip() + "…"


async def _answer(
    browser: Browser, field: FormField, value: str
) -> list[Fetched] | None:
    """Answer the question the chat is showing; Naukri's replies (``None``
    when the page didn't show what was needed)."""
    if field.kind in (TEXT, TEXTAREA):
        if not value:  # optional: the chat offers a chip to skip it
            return await browser.click(
                choice(SKIP), capture=CHAT_CAPTURE, settle_ms=CHAT_SETTLE_MS
            )
        if not await browser.fill(CHAT_TEXT, value):
            return None
    else:
        for pick in value.split("\n") if value else [SKIP]:
            got = await browser.click(
                choice(pick),
                capture=CHAT_CAPTURE,
                wait_ms=CHOICE_WAIT_MS,
                settle_ms=CHAT_SETTLE_MS,
            )
            if got is None:
                return None
            if got:  # a chip: sent as soon as it was picked
                return got
    return await browser.click(
        CHAT_SAVE, capture=CHAT_CAPTURE, settle_ms=CHAT_SETTLE_MS
    )


def _stop_on(answers: list[Fetched]) -> None:
    for got in answers:
        why = fetch_stop(NAUKRI, got)
        if why:
            raise PortalStopped(why)


async def _converse(
    browser: Browser,
    job_id: str,
    fields: list[FormField],
    values: dict[str, str],
    state: object,
    answered: list[FormField],
) -> tuple[list[Fetched], str]:
    """Answer each question the chat asks (kept in ``answered``), until it
    sends the application. Naukri's answers on the way, and why it stopped
    early ("" if it didn't)."""
    by_name = {_norm(f.label): f for f in fields}
    sent: list[Fetched] = []
    for _ in range(len(fields) + 2):
        if not isinstance(state, dict):
            return sent, "Naukri's questions stopped answering"
        # isLeafNode marks the chat's last step, which may still be a question
        # (the last one): answer it, then the chat sends the application.
        last = bool(state.get("isLeafNode"))
        asked = _asked(state)
        field = by_name.get(_norm(asked))
        if field is None or field in answered:
            if last:
                return sent, ""
            return sent, f"Naukri said: “{_short(asked) or 'nothing'}”"
        got = await _answer(browser, field, values.get(field.key, ""))
        if got is None:
            return sent, f"Couldn't answer “{_short(field.label)}” on Naukri's page"
        _stop_on(got)
        sent.extend(got)
        answered.append(field)
        if last or any(applied_in(g.body, job_id) for g in got):
            return sent, ""
        replies = [
            g.body
            for g in got
            if isinstance(g.body, dict) and "speechResponse" in g.body
        ]
        if not replies:
            return sent, f"Naukri didn't answer after “{_short(field.label)}”"
        state = replies[-1]
    return sent, "Naukri kept asking"


async def _state(browser: Browser, job_id: str, url: str) -> tuple[bool, dict | None]:
    """Open the job's page: whether it's still open, and its details."""
    page = await browser.goto(
        url, capture=NAUKRI_JOB_CAPTURE.format(id=re.escape(job_id))
    )
    why = page_stop(NAUKRI, page)
    if why:
        raise PortalStopped(why)
    if naukri_closed(page.url, job_id):
        return False, None
    return True, _job(page.captured)


async def naukri_apply(
    browser: Browser,
    job_id: str,
    url: str,
    *,
    answer: Answerer | None = None,
    dry_run: bool = False,
) -> Attempt:
    """Apply to Naukri job ``job_id`` the way the reader would (see the module
    docs). Raises ``PortalStopped`` when signed out or refused."""
    if not _ID.match(job_id) or not _site_url(NAUKRI_BASE, url):
        return Attempt(FAILED, "Not a Naukri job link")
    is_open, job = await _state(browser, job_id, url)
    if not is_open:
        return Attempt(CLOSED, "No longer open on Naukri")
    if job is None:
        raise RuntimeError("Naukri's job page didn't load the job")
    if _text(job.get("applyDate")):
        return Attempt(ALREADY)
    elsewhere = naukri_apply_url(job)
    if elsewhere:
        return Attempt(COMPANY_SITE, "Applied to on the company's site", link=elsewhere)
    if job.get("hideApplyButton"):
        return Attempt(FAILED, "Naukri shows no Apply button for this job")
    if dry_run:
        if await browser.has(APPLY_BUTTON):
            return Attempt(WOULD_APPLY)
        return Attempt(FAILED, "Naukri showed no Apply button")
    first = await browser.click(APPLY_BUTTON, capture=CHAT_CAPTURE)
    if first is None:
        return Attempt(FAILED, "Naukri showed no Apply button")
    _stop_on(first)
    sent = list(first)
    reply = next(
        (g.body for g in first if isinstance(g.body, dict) and "jobs" in g.body), None
    )
    why = ""
    answered: list[FormField] = []
    values: dict[str, str] = {}
    if reply is None:
        why = "Apply sent nothing; Naukri may want something on the page"
    elif not applied_in(reply, job_id):
        fields = questions_of(reply, job_id)
        if not fields:
            said = _said(reply)
            return Attempt(
                FAILED, f"Naukri didn't take it: {said or 'no reason given'}"
            )
        values, missing = await _values(fields, answer)
        if missing is not None:
            return Attempt(NEEDS_YOU, f"Naukri asks “{_short(missing.label)}”")
        more, why = await _converse(
            browser, job_id, fields, values, reply.get("chatbotResponse"), answered
        )
        sent.extend(more)
    # The job's page has the last word.
    _open, after = await _state(browser, job_id, url)
    applied = after is not None and bool(_text(after.get("applyDate")))
    if applied or any(applied_in(g.body, job_id) for g in sent):  # the page may lag
        said = tuple((f.label, values[f.key]) for f in answered if values.get(f.key))
        return Attempt(APPLIED, _answered(answered, values), answers=said)
    return Attempt(FAILED, why or "Naukri didn't show it as applied")


def _answered(answered: list[FormField], values: dict[str, str]) -> str:
    """For the log: how many of the recruiter's questions were answered."""
    if not answered:
        return ""
    skipped = sum(1 for f in answered if not values.get(f.key))
    text = f"answered {len(answered) - skipped} of Naukri's questions"
    return text + (f", skipped {skipped} optional" if skipped else "")


async def _values(
    fields: list[FormField], answer: Answerer | None
) -> tuple[dict[str, str], FormField | None]:
    """An answer per question (Claude's), and the first required question
    without one (``None`` when there's none)."""
    known = [f for f in fields if f.kind]
    proposals = await answer(known) if (answer is not None and known) else {}
    values: dict[str, str] = {}
    for f in fields:
        got = proposals.get(f.key)
        value = got.value if got is not None and not got.needs_you else ""
        if f.kind and value:
            values[f.key] = value
        elif f.required:
            return values, f
    return values, None
