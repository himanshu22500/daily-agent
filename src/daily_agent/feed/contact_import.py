"""Import people from a chat (#180), and the Mac's side of chat requests.

The app can't reach WhatsApp or Gmail itself (they're connected on the Mac),
so it queues a request in ``msg_jobs`` and the Mac's message loop answers it
(``ChatRequests.run``):

- **chats**: the recent chats on every connected channel, so the reader can
  pick one (each marked if its person is already in the app);
- **import**: read one chat, parse the contact cards in it, and have Claude
  list the people worth adding (``agents/contact_extractor.py``).

The reader reviews the list in the app, edits or unticks, and ``add_people``
adds what's left: companies (matched by name, else added to the Wishlist),
people (matched by number or email, else new) and their handles, so their
own chats sync from then on.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import date, datetime, timedelta

import re

from ..agents.contact_extractor import Candidate, ExtractRequest, as_dicts
from ..agents.outreach_finder import OutreachRequest, to_candidate
from .job_search import WISHLIST, JobError, JobSearch
from .messages import (
    CHANNELS,
    FIND_OUTREACH,
    GMAIL,
    IMPORT_CHAT,
    LINKEDIN,
    LIST_CHATS,
    WHATSAPP,
    JobQueue,
    MessageError,
    MessageStore,
    clean_handle,
    parse_vcard,
)
from .story_queue import first_line

_LOG = logging.getLogger(__name__)

CHAT_DAYS = 60
OUTREACH_CHATS = 80  # most recent unknown chats read per scan
OUTREACH_LINES = 15
OUTREACH_BATCH = 12
# A chat goes to Claude only if one of these is in it (#181): personal chats
# never leave the Mac.
JOB_WORDS = re.compile(
    r"\b(job|jobs|role|roles|opening|openings|position|vacanc\w*|hiring|hire|"
    r"recruit\w*|referr?al|refer|interview\w*|resume|cv|jd|offer|ctc|salary|"
    r"notice period|application|applied|apply|round|hr|sde|engineer\w*|"
    r"backend|developer|opportunit\w*|linkedin|portfolio|naukri|career)\b",
    re.IGNORECASE,
)

Finder = Callable[[OutreachRequest], Awaitable[tuple[str, list[dict]]]]

Extractor = Callable[[ExtractRequest], Awaitable[tuple[str, list[Candidate]]]]


def known_state(jobs: JobSearch, mail: MessageStore) -> dict:
    """Who and what is already in the app, for Claude to match against."""
    return {
        "people": [
            {
                "name": p.name,
                "company": (
                    jobs.company(p.company_id).name
                    if p.company_id and jobs.company(p.company_id)
                    else ""
                ),
                **mail.handles(p.id),
            }
            for p in jobs.people()
        ],
        "companies": [c.name for c in jobs.companies()],
    }


def known_handles(mail: MessageStore) -> set[str]:
    return {
        f"{channel}:{handle}"
        for channel in CHANNELS
        for handle in mail.channel_handles(channel)
    }


class ChatRequests:
    """Answers the app's chat requests on the Mac."""

    def __init__(
        self,
        db_path,
        *,
        extract: Extractor,
        find: Finder | None = None,
        today: Callable[[], date],
        clock: Callable[[], datetime],
    ) -> None:
        self.queue = JobQueue(db_path)
        self.jobs = JobSearch(db_path)
        self.mail = MessageStore(db_path)
        self.extract = extract
        self.find = find
        self.today = today
        self.clock = clock
        self.handlers = {
            LIST_CHATS: self._chats,
            IMPORT_CHAT: self._import,
            FIND_OUTREACH: self._outreach,
        }

    async def run(self, connectors: list) -> list[str]:
        """Answer what's waiting; returns errors in words."""
        errors = []
        by_channel = {c.channel: c for c in connectors}
        for job in self.queue.claim(now=self.clock()):
            handler = self.handlers.get(job.kind)
            if handler is None:
                continue  # another part of the Mac handles it (#181)
            try:
                result = await handler(job.params, by_channel)
            except Exception as exc:  # noqa: BLE001 - shown in the app
                self.queue.fail(job.id, first_line(exc), now=self.clock())
                errors.append(f"{job.kind}: {first_line(exc)}")
                continue
            self.queue.finish(job.id, result, now=self.clock())
        return errors

    async def _chats(self, params: dict, connectors: dict) -> dict:
        since = self.clock() - timedelta(days=int(params.get("days") or CHAT_DAYS))
        known = known_handles(self.mail)
        chats, problems = [], []
        for channel, connector in connectors.items():
            try:
                found = await connector.recent_chats(since=since)
            except Exception as exc:  # noqa: BLE001 - the other channel still lists
                problems.append(f"{CHANNELS.get(channel, channel)}: {first_line(exc)}")
                continue
            for chat in found:
                chats.append(
                    {
                        **asdict(chat),
                        "last_at": chat.last_at.isoformat(),
                        "known": f"{channel}:{chat.handle}" in known,
                    }
                )
        chats.sort(key=lambda c: c["last_at"], reverse=True)
        return {"chats": chats, "problems": problems}

    async def _import(self, params: dict, connectors: dict) -> dict:
        channel = params.get("channel", "")
        connector = connectors.get(channel)
        if connector is None:
            raise MessageError(
                f"{CHANNELS.get(channel, channel)} isn't connected on the Mac"
            )
        name, lines = await connector.read_chat(params.get("chat_id", ""))
        cards = [
            asdict(card)
            for line in lines
            for card in map(parse_vcard, line.vcards)
            if card is not None
        ]
        summary, candidates = await self.extract(
            ExtractRequest(
                chat_name=params.get("name") or name,
                channel=CHANNELS.get(channel, channel),
                lines=[
                    {
                        "who": line.author
                        or ("me" if line.direction == "out" else name),
                        "text": line.text,
                        "at": line.at.isoformat()[:16],
                    }
                    for line in lines
                    if line.text
                ],
                cards=cards,
                known=known_state(self.jobs, self.mail),
                today=self.today().isoformat(),
            )
        )
        return {
            "chat": params.get("name") or name,
            "channel": channel,
            "summary": summary,
            "candidates": as_dicts(candidates),
        }

    async def _outreach(self, params: dict, connectors: dict) -> dict:
        """Job-search chats not in the app yet, from the last ``days``."""
        if self.find is None:
            raise MessageError("finding outreach isn't set up on the Mac")
        since = self.clock() - timedelta(days=int(params.get("days") or 30))
        known = known_handles(self.mail)
        unknown = []
        for channel, connector in connectors.items():
            try:
                chats = await connector.recent_chats(since=since)
            except Exception:  # noqa: BLE001 - the other channel still counts
                continue
            unknown += [
                c
                for c in chats
                if not c.is_group and c.handle and f"{channel}:{c.handle}" not in known
            ]
        unknown.sort(key=lambda c: c.last_at, reverse=True)
        unknown = unknown[:OUTREACH_CHATS]
        chats, by_ref = [], {}
        for n, chat in enumerate(unknown):
            try:
                _, lines = await connectors[chat.channel].read_chat(
                    chat.id, limit=OUTREACH_LINES
                )
            except Exception:  # noqa: BLE001 - skip a chat that won't open
                continue
            lines = [line for line in lines if line.text][-OUTREACH_LINES:]
            if not any(JOB_WORDS.search(line.text) for line in lines):
                continue  # never sent to Claude
            ref = f"c{n}"
            by_ref[ref] = chat
            chats.append(
                {
                    "ref": ref,
                    "channel": CHANNELS[chat.channel],
                    "name": chat.name,
                    "messages": [
                        {
                            "who": "me" if line.direction == "out" else chat.name,
                            "text": line.text[:500],
                            "at": line.at.isoformat()[:16],
                        }
                        for line in lines
                    ],
                }
            )
        candidates, summaries = [], []
        for i in range(0, len(chats), OUTREACH_BATCH):
            summary, picks = await self.find(
                OutreachRequest(
                    today=self.today().isoformat(), chats=chats[i : i + OUTREACH_BATCH]
                )
            )
            summaries.append(summary)
            for pick in picks:
                chat = by_ref.get(pick["ref"])
                if chat is not None:
                    candidates.append(
                        to_candidate(pick, channel=chat.channel, handle=chat.handle)
                    )
        found = len(candidates)
        return {
            "summary": (
                f"Looked at {len(unknown)} recent chats not in your list; "
                f"{len(chats)} mentioned work, {found} look like job-search outreach."
            )
            + (" " + summaries[0] if len(summaries) == 1 and summaries[0] else ""),
            "candidates": as_dicts(candidates),
        }


# --- adding what the reader kept ----------------------------------------------- #


def _company_id(jobs: JobSearch, name: str) -> str:
    name = " ".join(name.split())
    if not name:
        return ""
    for company in jobs.companies():
        if company.name.lower() == name.lower():
            return company.id
    return jobs.save_company({"name": name, "stage": WISHLIST}).id


def add_people(
    jobs: JobSearch, mail: MessageStore, rows: list[dict]
) -> tuple[list[str], list[str]]:
    """Add the reviewed people; returns ``(what was added, problems)``."""
    added, problems = [], []
    for row in rows:
        name = " ".join(str(row.get("name", "")).split())
        if not name:
            continue
        try:
            handles = {
                WHATSAPP: clean_handle(WHATSAPP, row.get("phone", "")),
                GMAIL: clean_handle(GMAIL, row.get("email", "")),
                LINKEDIN: clean_handle(LINKEDIN, row.get("linkedin", "")),
            }
        except MessageError as exc:
            problems.append(f"{name}: {exc}")
            continue
        existing = next(
            (
                mail.person_for(ch, h)
                for ch, h in handles.items()
                if h and mail.person_for(ch, h)
            ),
            "",
        )
        company_id = _company_id(jobs, row.get("company", ""))
        try:
            if existing:
                person = jobs.person(existing)
                merged = asdict(person)
                for key, value in (
                    ("company_id", company_id),
                    ("title", row.get("role", "")),
                    ("follow_up_on", row.get("follow_up_on", "")),
                ):
                    if value and not merged.get(key):
                        merged[key] = value
                note = str(row.get("note", "")).strip()
                if note and note not in merged.get("notes", ""):
                    merged["notes"] = (merged.get("notes", "") + "\n" + note).strip()
                person = jobs.save_person(merged, existing)
                verb = "Updated"
            else:
                person = jobs.save_person(
                    {
                        "name": name,
                        "title": row.get("role", ""),
                        "company_id": company_id,
                        "notes": row.get("note", ""),
                        "follow_up_on": row.get("follow_up_on", ""),
                        "follow_up_note": "Reach out"
                        if row.get("follow_up_on")
                        else "",
                    }
                )
                verb = "Added"
            current = mail.handles(person.id)
            mail.set_handles(
                person.id, {**current, **{c: h for c, h in handles.items() if h}}
            )
        except (JobError, MessageError) as exc:
            problems.append(f"{name}: {exc}")
            continue
        company = jobs.company(person.company_id) if person.company_id else None
        added.append(
            f"{verb} {person.name}" + (f" ({company.name})" if company else "")
        )
    return added, problems
