"""Apply for jobs ready to apply to on Greenhouse, Lever and Ashby forms, on the Mac (#197).

The last step of the job-hunt autopilot's *apply*. ``ApplySync.run_once`` is
one pass, run in the applying loop (``JobLoops.applying``) where ``claude`` is:

1. **Queue.** Every job ready to apply to (approved, with its resume final,
   #232) with an apply kind of ``ats`` on Greenhouse, Lever or Ashby
   (``application_target``) that has no attempt yet gets one. Nothing is
   ever started for a job the reader didn't approve.
2. **Prepare** (one per pass). A browser (``FormDriver``; Playwright on the
   installed Chrome, ``sources/ats_apply.py``) opens the public form and reads
   every field. Contact fields, the resume upload and voluntary
   self-identification questions are answered here; the reader's answers from
   an earlier attempt are kept; Claude answers the rest
   (``agents/application_writer.py``) or marks them ``needs_you``. The packet
   waits for the reader's review (``DAILY_AGENT_APPLY_REVIEW``, on by
   default), or goes straight to sending with review off, unless something
   needs the reader.
3. **Send** (one per pass, before preparing). The form is opened again and
   filled from the packet. In ``dry_run`` mode (the default) it stops there,
   with a screenshot, and nothing reaches the company: the resume is only
   attached in ``submit`` mode (Lever and Ashby read it as soon as it is).
   In ``submit`` mode it's submitted, and a confirmation page or text marks the job applied
   (which creates its Companies row). At most ``per_day`` are submitted per
   local day, ``gap`` apart.

**It stops and hands over** (the attempt ``needs_you``, the job ``failed``
with the reason, a Telegram message with the link to the prepared answers) on
a CAPTCHA, a sign-in or account wall, a required field it can't fill, a
failed upload, an unexpected page, or no confirmation after submitting.
"""

from __future__ import annotations

import logging
import re
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Protocol

from ..agents.application_writer import Proposal, WriteRequest
from .application_notes import ApplicationNotes
from .job_applications import (
    APPLIED as SENT,
    CANCELLED,
    CHECKBOX,
    DRY,
    DRY_RUN,
    FILE,
    FROM_CLAUDE,
    FROM_DECLINE,
    FROM_EARLIER,
    FROM_PROFILE,
    FROM_RESUME,
    MODES,
    MULTISELECT,
    NEEDS_YOU,
    OFF,
    PREPARING,
    QUEUED,
    SELECT,
    SUBMIT,
    TEXTAREA,
    Application,
    ApplicationError,
    Applications,
    FormField,
    PacketField,
    application_target,
    earlier_answers,
    summary,
)
from .job_postings import READY, JobPostings, Posting
from .job_profile import JobProfile, Profile
from .job_search import JobSearch
from .resume import Resume, Resumes
from .story_queue import SyncReport, first_line, now_utc

_LOG = logging.getLogger(__name__)

PER_DAY = 10
GAP = timedelta(minutes=2)
_STRICT = {OFF: 0, DRY: 1, SUBMIT: 2}


def apply_mode(value: object) -> str:
    """``DAILY_AGENT_AUTO_APPLY`` as a mode: ``off`` (also false/0/no),
    ``dry_run`` or ``submit``. Anything else is ``off``."""
    text = str(value or "").strip().lower().replace("-", "_")
    if text in ("dryrun", "dry"):
        text = DRY
    return text if text in MODES else OFF


def stricter(a: str, b: str) -> str:
    """The more careful of two modes (off < dry_run < submit)."""
    return a if _STRICT.get(a, 0) <= _STRICT.get(b, 0) else b


class HandOver(Exception):
    """Stop, and hand the application to the reader; the message says why."""


@dataclass(frozen=True)
class SubmitResult:
    ok: bool  # a confirmation was seen
    detail: str = ""  # what showed it, or what was seen instead
    url: str = ""  # the page after submitting


class FormDriver(Protocol):
    """A browser on one application form. ``open`` returns the form's fields
    (raising ``HandOver`` on a CAPTCHA, a sign-in wall or a page with no
    form); ``fill`` returns the keys it couldn't fill; ``blocker`` is why a
    person must take over now ("" if nothing). ``submit`` clicks the form's
    submit button and waits for a confirmation."""

    async def open(self, url: str) -> list[FormField]: ...

    async def fill(self, values: dict[str, str]) -> list[str]: ...

    async def attach_resume(self, path: Path, key: str = "") -> None: ...

    async def blocker(self) -> str: ...

    async def submit(self) -> SubmitResult: ...

    async def screenshot(self) -> bytes: ...

    async def close(self) -> None: ...


DriverFactory = Callable[[], FormDriver]
Writer = Callable[[WriteRequest], Awaitable[dict[str, Proposal]]]
Notifier = Callable[[str], None]


# --- answers that don't need Claude ------------------------------------------------- #
def _label(text: str) -> str:
    text = re.sub(r"[*✱:?]+", " ", str(text or "").lower())
    return " ".join(text.split())


_CONTACT: list[tuple[re.Pattern, str]] = [
    (re.compile(r"^(legal )?(first|given) name$"), "first_name"),
    (re.compile(r"^(legal )?(last|family) name$|^surname$"), "last_name"),
    (re.compile(r"^(your |legal )?(full )?name$"), "full_name"),
    (re.compile(r"^(your )?e-?mail( address)?$"), "email"),
    (
        re.compile(
            r"^(your )?(phone|mobile|cell|telephone|contact)( phone)?( number)?$"
        ),
        "phone",
    ),
    (re.compile(r"^linkedin( profile)?( url| link)?$"), "linkedin_url"),
    (
        re.compile(
            r"^(github|portfolio|website|personal website)( profile)?( url| link)?$"
        ),
        "github_url",
    ),
    (
        re.compile(
            r"^(current )?(city|location)$|^current (city|location)( of residence)?$"
            r"|^where are you (currently )?(based|located)$"
        ),
        "current_city",
    ),
]
_RESUME = re.compile(r"\b(resume|résumé|cv)\b")
_SELF_ID = re.compile(
    r"gender|race|racial|ethnic|hispanic|latin[oa]|veteran|disabilit|"
    r"sexual orientation|transgender|lgbt|self[- ]identif"
)
_DECLINE = re.compile(
    r"decline|prefer not|don.?t wish|do not wish|not wish to|choose not|"
    r"rather not|not to (say|answer|disclose|self)|wish to answer"
)
# The self-identification topics, so an answer the reader banked for one
# (their gender, say) isn't taken as an answer to another (disability).
_SELF_ID_TOPICS = (
    ("gender", re.compile(r"gender|transgender|pronoun")),
    ("race", re.compile(r"\brac(e|ial)\b|ethnic|hispanic|latin[oa]")),
    ("veteran", re.compile(r"veteran")),
    ("disability", re.compile(r"disabilit")),
    ("orientation", re.compile(r"sexual orientation|lgbt")),
)


def _self_id_topics(text: str) -> set[str]:
    low = text.lower()
    return {name for name, pattern in _SELF_ID_TOPICS if pattern.search(low)}


def _banked_self_id(profile: Profile) -> set[str]:
    """The self-identification topics the reader answered in their answers
    bank (an answer that itself declines doesn't count)."""
    topics: set[str] = set()
    for a in profile.answers:
        if a.answer.strip() and not _DECLINE.search(a.answer.lower()):
            topics |= _self_id_topics(a.question)
    return topics


def _contact_value(profile: Profile, name: str) -> str:
    return getattr(profile, name, "") or ""


def standard_answer(
    field: FormField, profile: Profile, resume: Resume | None
) -> PacketField | None:
    """An answer without Claude, or ``None`` to ask Claude: contact details
    from the profile, the resume upload, and voluntary self-identification
    declined, unless the reader answered that topic in their answers bank
    (then Claude answers it from the bank)."""
    label = _label(field.label)
    if field.kind == FILE:
        if _RESUME.search(label):
            if resume is None:
                return PacketField.of(
                    field,
                    needs_you=True,
                    note="No resume yet: upload it under My resume",
                )
            return PacketField.of(field, value=resume.filename, source=FROM_RESUME)
        # A cover letter or other file: attach it yourself if it's required.
        return PacketField.of(
            field,
            needs_you=field.required,
            note="Attach it on the form yourself" if field.required else "",
        )
    if _SELF_ID.search(label) and field.kind in (SELECT, MULTISELECT):
        if _self_id_topics(label) & _banked_self_id(profile):
            return None  # the reader's own answer is in the bank: Claude's
        decline = next((o for o in field.options if _DECLINE.search(o.lower())), None)
        if decline is not None:
            return PacketField.of(field, value=decline, source=FROM_DECLINE)
        if not field.required:
            return PacketField.of(field, source=FROM_DECLINE, note="Left blank")
        return None
    if field.kind in (SELECT, MULTISELECT, CHECKBOX, TEXTAREA):
        return None
    for pattern, name in _CONTACT:
        if pattern.match(label):
            value = _contact_value(profile, name)
            if not value:
                return None  # Claude may still find it (the resume has it)
            return PacketField.of(field, value=value, source=FROM_PROFILE)
    return None


def bankable(field: PacketField) -> bool:
    """A screening question worth keeping in the answers bank (not contact
    details, files, declined self-identification or yes/no boxes)."""
    return field.kind not in (FILE, CHECKBOX) and field.source not in (
        FROM_PROFILE,
        FROM_RESUME,
        FROM_DECLINE,
    )


def _local_midnight(moment: datetime, zone: tzinfo) -> datetime:
    local = moment.astimezone(zone)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


# --- the pass ---------------------------------------------------------------------- #
class ApplySync:
    """Queues, prepares and sends applications for approved ATS jobs."""

    def __init__(
        self,
        db_path: str | Path,
        driver: DriverFactory,
        write: Writer,
        *,
        today: Callable[[], date],
        mode: str = DRY,
        review: bool = True,
        per_day: int = PER_DAY,
        gap: timedelta = GAP,
        zone: tzinfo = timezone.utc,
        notify: Notifier | None = None,
        feed_url: str = "",
        clock: Callable[[], datetime] = now_utc,
    ) -> None:
        self.postings = JobPostings(db_path)
        self.applications = Applications(db_path)
        self.profiles = JobProfile(db_path)
        self.resumes = Resumes(db_path)
        self.jobs = JobSearch(db_path)
        self.notes = ApplicationNotes(db_path)
        self.driver = driver
        self.write = write
        self.today = today
        self.mode = apply_mode(mode)
        self.review = review
        self.per_day = max(0, per_day)
        self.gap = gap
        self.zone = zone
        self.notify = notify
        self.feed_url = feed_url
        self.clock = clock

    async def run_once(self, *, limit: int | None = None) -> SyncReport:
        """One pass: queue new approvals, then send one application, or else
        prepare one (one browser session per pass). ``queued`` counts new
        attempts, ``written`` packets prepared and forms sent."""
        report = SyncReport()
        if self.mode == OFF:
            return report
        await self._recover(report)
        report.queued += self.queue_approved()
        if not await self._send_next(report):
            await self._prepare_next(report)
        return report

    def queue_approved(self) -> int:
        """An attempt for every ready Greenhouse/Lever/Ashby job without one.
        A job tried before is only tried again when the reader asks."""
        tried = self.applications.posting_ids()
        added = 0
        for posting in self.postings.by_state(READY):
            target = application_target(posting)
            if target is None or posting.id in tried:
                continue
            self.applications.create(posting.id, target, now=self.clock())
            added += 1
        return added

    # --- preparing ---------------------------------------------------------------- #
    async def _prepare_next(self, report: SyncReport) -> None:
        app = self.applications.claim_to_prepare(now=self.clock())
        if app is None:
            return
        posting = self.postings.get(app.posting_id)
        if posting is None or posting.state != READY:
            self.applications.finish(
                app.id, CANCELLED, result="The job isn't ready to apply any more"
            )
            return
        try:
            done = await self.prepare(app, posting)
        except Exception as exc:  # noqa: BLE001 - retried; never stops the loop
            error = first_line(exc)
            self.applications.prepare_failed(app.id, error, now=self.clock())
            report.failed += 1
            report.errors.append(f"prepare {posting.company}: {error}")
            _LOG.warning("Preparing application %s: %s", app.id, exc)
            return
        if done.state != NEEDS_YOU:
            report.written += 1

    async def read_form(self, url: str) -> list[FormField]:
        driver = self.driver()
        try:
            return await driver.open(url)
        finally:
            await driver.close()

    async def prepare(
        self, app: Application, posting: Posting, *, mode: str | None = None
    ) -> Application:
        """Read the form and build the packet; ``review`` or ``send`` next.
        A ``HandOver`` while reading the form ends the attempt (needs you);
        any other error is raised (the caller retries)."""
        try:
            fields = await self.read_form(app.url)
        except HandOver as stop:
            return self._hand_over(app, posting, str(stop))
        packet = await self.packet(fields, posting, earlier=app.id)
        mode = mode or self.mode
        blocking = [f for f in packet if f.blocking]
        send = not self.review and not blocking and mode != OFF
        done = self.applications.prepared(
            app.id, packet, mode=mode, send=send, now=self.clock()
        )
        if blocking and mode != OFF:
            self._ping(
                f"Needs you: {posting.title} at {posting.company}. "
                f"{len(blocking)} question(s) on the application only you can "
                f"answer.\n{self._link(posting.id)}"
            )
        return done

    async def packet(
        self, fields: list[FormField], posting: Posting, *, earlier: str = ""
    ) -> list[PacketField]:
        """Every field with its proposed answer, in the form's order."""
        profile = self.profiles.get()
        resume = self.resumes.for_job(posting.resume_id)  # Claude's pick (#215)
        before = earlier_answers(
            a for a in self.applications.history(posting.id) if a.id != earlier
        )
        packet: dict[str, PacketField] = {}
        ask: list[FormField] = []
        for f in fields:
            known = standard_answer(f, profile, resume)
            if known is not None:
                packet[f.key] = known
                continue
            old = before.get(f.key)
            if old is not None and old.label == f.label and old.kind == f.kind:
                packet[f.key] = PacketField.of(
                    f, value=old.value, source=FROM_EARLIER, note=old.note
                )
                continue
            ask.append(f)
        proposals = {}
        if ask:
            proposals = await self.write(
                WriteRequest(
                    company=posting.company,
                    title=posting.title,
                    fields=ask,
                    location=posting.location,
                    description=posting.description,
                    url=posting.url,
                    profile=profile.for_applying(),
                    resume=resume.text if resume else "",
                    today=self.today().isoformat(),
                )
            )
        for f in ask:
            got = proposals.get(f.key)
            if got is None:
                packet[f.key] = PacketField.of(
                    f,
                    needs_you=f.required,
                    note="Claude left it" if f.required else "",
                )
            else:
                packet[f.key] = PacketField.of(
                    f,
                    value=got.value,
                    source=FROM_CLAUDE if got.value else "",
                    needs_you=got.needs_you,
                    note=got.note,
                )
        out = [packet[f.key] for f in fields]
        return [replace(f, bankable=bankable(f)) for f in out]

    # --- sending ------------------------------------------------------------------ #
    async def _send_next(self, report: SyncReport) -> bool:
        """Send the next packet the reader approved, unless the cap or the gap
        says wait. Whether the browser was used."""
        for app in self.applications.ready_to_send():
            posting = self.postings.get(app.posting_id)
            if posting is None or posting.state != READY:
                self.applications.finish(
                    app.id, CANCELLED, result="The job isn't ready to apply any more"
                )
                continue
            mode = stricter(app.mode or self.mode, self.mode)
            now = self.clock()
            if mode == SUBMIT:
                since = _local_midnight(now, self.zone)
                if self.applications.submits_since(since) >= self.per_day:
                    self.applications.note(
                        app.id,
                        f"Today's limit of {self.per_day} applications is "
                        "reached; it goes tomorrow.",
                    )
                    report.waiting += 1
                    return False
                last = self.applications.last_sent_at()
                if last is not None and now - last < self.gap:
                    report.waiting += 1
                    return False
            if not self.applications.claim_to_send(app.id, now=now):
                continue
            done = await self.send(app, posting, mode=mode)
            if done.state == NEEDS_YOU:
                report.failed += 1
                report.errors.append(f"apply {posting.company}: {done.error}")
            else:
                report.written += 1
            return True
        return False

    async def send(
        self, app: Application, posting: Posting, *, mode: str, strict: bool = True
    ) -> Application:
        """Fill the form from the packet; submit it in ``submit`` mode. The
        attempt must be ``sending``. With ``strict`` off (the CLI's dry run)
        empty required fields are reported instead of stopping, and the job's
        state is left alone."""
        driver = self.driver()
        packet = {f.key: f for f in app.fields}
        shot = b""
        clicked = False
        try:
            live = await driver.open(app.url)
            on_form = {f.key for f in live}
            new = [f.label for f in live if f.required and f.key not in packet]
            if new:
                raise HandOver(
                    f"The form changed since it was prepared: “{new[0]}” is new"
                )
            empty = [f.label for f in app.fields if f.blocking and f.key in on_form]
            if empty and strict:
                raise HandOver(f"A required field is empty: “{empty[0]}”")
            values = {
                f.key: f.value
                for f in app.fields
                if f.key in on_form and f.kind != FILE and f.value.strip()
            }
            unfilled = set(await driver.fill(values))
            resume = next(
                (
                    f
                    for f in app.fields
                    if f.kind == FILE and f.source == FROM_RESUME and f.key in on_form
                ),
                None,
            )
            # A dry run sends nothing to the company: Lever and Ashby read a
            # resume as soon as it's attached, so it's only attached for real.
            attach = resume is not None and mode == SUBMIT
            if attach:
                await self._attach(driver, resume.key, posting.resume_id)
            failed = [
                packet[k].label for k in unfilled if k in packet and packet[k].required
            ]
            if failed and strict:
                raise HandOver(f"Couldn't fill in “{failed[0]}”")
            why = await driver.blocker()
            if why:
                raise HandOver(why)
            shot = await driver.screenshot()
            sent = summary(f for f in app.fields if f.key in on_form)
            if mode != SUBMIT:
                notes = [f"filled {len(values)} field(s)"]
                if resume is not None:
                    notes.append("resume not attached (a dry run sends nothing)")
                if unfilled:
                    notes.append(f"couldn't fill {len(unfilled)}")
                if empty:
                    notes.append(f"{len(empty)} required still empty")
                return self.applications.finish(
                    app.id,
                    DRY_RUN,
                    result="Dry run: " + ", ".join(notes) + "; not submitted",
                    answers_sent=sent,
                    screenshot=shot,
                    now=self.clock(),
                )
            clicked = True
            result = await driver.submit()
            shot = await self._shot(driver) or shot
            if not result.ok:
                raise HandOver(result.detail or "No confirmation was seen")
        except HandOver as stop:
            shot = shot or await self._shot(driver)
            reason = str(stop)
            if clicked:
                reason += ". It may have gone through: check your email first"
            if not strict:
                return self.applications.finish(
                    app.id,
                    NEEDS_YOU,
                    error=reason,
                    screenshot=shot,
                    now=self.clock(),
                )
            return self._hand_over(app, posting, reason, screenshot=shot)
        except Exception as exc:  # noqa: BLE001 - a send is never retried blindly
            _LOG.warning("Sending application %s: %s", app.id, exc)
            shot = shot or await self._shot(driver)
            reason = f"Something went wrong ({first_line(exc)})"
            if clicked:
                reason += ". It may have gone through: check your email first"
            if not strict:
                return self.applications.finish(
                    app.id, NEEDS_YOU, error=reason, screenshot=shot, now=self.clock()
                )
            return self._hand_over(app, posting, reason, screenshot=shot)
        finally:
            await driver.close()
        done = self.applications.finish(
            app.id,
            SENT,
            result="Applied" + (f": {result.detail}" if result.detail else ""),
            answers_sent=sent,
            screenshot=shot,
            now=self.clock(),
        )
        self.postings.mark_applied(posting.id, self.jobs, today=self.today())
        self.notes.applied(
            posting.id,
            [(f.label, f.value) for f in app.fields if f.value and bankable(f)],
            app.ats_label,
            today=self.today(),
        )
        self._ping(
            f"Applied: {posting.title} at {posting.company}, on {app.ats_label}. "
            f"It's on your Companies board.\n{self._link(posting.id)}"
        )
        return done

    async def _attach(self, driver: FormDriver, key: str, resume_id: str = "") -> None:
        resume = self.resumes.for_job(resume_id)
        found = self.resumes.file(resume.id) if resume else None
        if found is None:
            raise HandOver("No resume to attach: upload it under My resume")
        filename, data = found
        with tempfile.TemporaryDirectory(prefix="daily-agent-apply-") as folder:
            path = Path(folder) / filename
            path.write_bytes(data)
            try:
                await driver.attach_resume(path, key)
            except HandOver:
                raise
            except Exception as exc:  # noqa: BLE001 - the reader attaches it
                raise HandOver(f"The resume upload failed ({first_line(exc)})") from exc

    @staticmethod
    async def _shot(driver: FormDriver) -> bytes:
        try:
            return await driver.screenshot()
        except Exception:  # noqa: BLE001 - a screenshot is a nice-to-have
            return b""

    async def _recover(self, report: SyncReport) -> None:
        """Attempts left ``sending`` by a run that died: never re-sent, since
        the form may have gone through; handed to the reader."""
        for app in self.applications.stale_sending(now=self.clock()):
            posting = self.postings.get(app.posting_id)
            reason = (
                "The Mac stopped while sending it. It may have gone through: "
                "check your email first"
            )
            if posting is None:
                self.applications.finish(app.id, NEEDS_YOU, error=reason)
                continue
            self._hand_over(app, posting, reason)
            report.failed += 1

    def _hand_over(
        self,
        app: Application,
        posting: Posting,
        reason: str,
        *,
        screenshot: bytes | None = None,
    ) -> Application:
        """End the attempt as ``needs_you``, move the job to ``failed`` with
        the reason, and tell the reader."""
        done = self.applications.finish(
            app.id, NEEDS_YOU, error=reason, screenshot=screenshot, now=self.clock()
        )
        try:
            self.postings.mark_failed(posting.id, f"Needs you: {reason}")
        except (KeyError, ValueError):
            pass  # applied or skipped by hand meanwhile
        self._ping(
            f"Needs you: {posting.title} at {posting.company}. {reason}. Your "
            f"answers are ready to copy, with the apply link:\n"
            f"{self._link(posting.id)}"
        )
        return done

    def _link(self, posting_id: str) -> str:
        if not self.feed_url:
            return "It's on the Jobs page."
        return f"{self.feed_url.rstrip('/')}/jobs/{posting_id}/apply"

    def _ping(self, text: str) -> None:
        if self.notify is None:
            return
        try:
            self.notify(text)
        except Exception as exc:  # noqa: BLE001 - the page shows it anyway
            _LOG.warning("Telegram message about an application: %s", exc)

    # --- the CLI ------------------------------------------------------------------ #
    async def dry_run(self, posting_id: str) -> Application:
        """Prepare and fill one job's form now, never submitting, whatever
        the mode, the review setting or the job's state (``jobs apply
        --dry-run``). The attempt is stored, with a screenshot; the job's
        state doesn't change and nothing is sent to Telegram."""
        posting = self.postings.get(posting_id)
        if posting is None:
            raise KeyError(posting_id)
        target = application_target(posting)
        if target is None:
            raise ApplicationError(
                "Only Greenhouse, Lever and Ashby jobs can be applied to from here."
            )
        app = self.applications.create(
            posting.id, target, state=PREPARING, now=self.clock()
        )
        notify, self.notify = self.notify, None
        try:
            try:
                fields = await self.read_form(app.url)
            except HandOver as stop:
                return self.applications.finish(
                    app.id, NEEDS_YOU, error=str(stop), now=self.clock()
                )
            packet = await self.packet(fields, posting, earlier=app.id)
            self.applications.prepared(
                app.id, packet, mode=DRY, send=True, now=self.clock()
            )
            if not self.applications.claim_to_send(app.id, now=self.clock()):
                raise ApplicationError("The attempt was taken by another run.")
            prepared = self.applications.get(app.id)
            return await self.send(prepared, posting, mode=DRY, strict=False)
        finally:
            self.notify = notify

    async def prepare_now(self, posting_id: str) -> Application:
        """Prepare one approved job's packet now, for review in the app
        (``jobs apply`` without ``--dry-run``). Nothing is filled or sent."""
        posting = self.postings.get(posting_id)
        if posting is None:
            raise KeyError(posting_id)
        target = application_target(posting)
        if target is None:
            raise ApplicationError(
                "Only Greenhouse, Lever and Ashby jobs can be applied to from here."
            )
        if posting.state != READY:
            raise ApplicationError("Finish the job's resume first (Ready to apply).")
        latest = self.applications.latest(posting.id)
        if latest is not None and latest.is_open and latest.state != QUEUED:
            raise ApplicationError(
                f"It already has an application: {latest.state_label.lower()}."
            )
        if latest is not None and latest.state == QUEUED:
            app = self.applications.claim_to_prepare(now=self.clock())
            if app is None or app.id != latest.id:
                raise ApplicationError("Another run is preparing it.")
        else:
            app = self.applications.create(
                posting.id, target, state=PREPARING, now=self.clock()
            )
        review, self.review = self.review, True
        try:
            return await self.prepare(app, posting, mode=self.mode)
        finally:
            self.review = review


def retry(
    applications: Applications,
    postings: JobPostings,
    posting_id: str,
    *,
    now: datetime | None = None,
) -> Application:
    """The reader's "Prepare again" / "Try again": a job that needed them is
    ready to apply again, and a new attempt is queued for the Mac (it keeps the
    reader's earlier answers). Raises ``ApplicationError`` when the job can't
    be applied to here, or an attempt is still going."""
    posting = postings.get(posting_id)
    if posting is None:
        raise KeyError(posting_id)
    target = application_target(posting)
    if target is None:
        raise ApplicationError("This job can't be applied to from here.")
    latest = applications.latest(posting_id)
    if latest is not None and latest.is_open:
        raise ApplicationError(
            f"Its application is {latest.state_label.lower()} already."
        )
    if posting.state != READY:
        postings.mark_ready(posting_id, now=now)
    return applications.create(posting_id, target, now=now)
