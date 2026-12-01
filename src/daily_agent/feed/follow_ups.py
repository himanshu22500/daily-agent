"""Follow-ups from the messages themselves, both ways (#179).

From the chats into the app:
- **Last contacted** is the day of your latest message to a person, wherever
  you sent it (the app, WhatsApp on your phone, Gmail).
- **A due follow-up ticks itself** when you've written to them since it was
  set: an outgoing message newer than the person's last edit, on or after the
  day before the follow-up's date.
- **Waiting on a reply**: people whose last message is yours, at least
  ``after_days`` old. Today and the 9am Telegram list show them, with a
  button that asks the assistant to draft a nudge.

From the app into the chats: replies written in the app (or drafted by the
assistant and sent) go out through the channel, which then counts as above.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta, tzinfo

from .job_search import JobSearch, Person
from .messages import CHANNELS, MessageStore

WAIT_DAYS = 4
# Older silences aren't "waiting" any more: a chat from last year that never
# got a reply isn't a follow-up for today.
WAIT_MAX_DAYS = 30


@dataclass(frozen=True)
class Waiting:
    person: Person
    since: date  # the day of your last message
    days: int
    channel: str

    @property
    def channel_label(self) -> str:
        return CHANNELS.get(self.channel, self.channel)


def reconcile(
    jobs: JobSearch, mail: MessageStore, *, zone: tzinfo, today: date
) -> list[str]:
    """Bring people's last contact and follow-ups up to date with their
    messages; returns what changed, in words."""
    changed = []
    for person_id, act in mail.activity().items():
        if act.last_out is None:
            continue
        person = jobs.person(person_id)
        if person is None:
            continue
        sent_on = act.last_out.astimezone(zone).date()
        updated = jobs.updated_at(person_id)
        due = person.follow_up_on
        if (
            due
            and sent_on >= date.fromisoformat(due) - timedelta(days=1)
            and updated is not None
            and act.last_out > updated
        ):
            jobs.follow_up_done(person_id, sent_on)
            changed.append(f"{person.name}: follow-up done (you wrote on {sent_on})")
        elif sent_on.isoformat() > (person.last_contacted_on or ""):
            jobs.mark_contacted(person_id, sent_on)
            changed.append(f"{person.name}: last contacted {sent_on}")
    return changed


def waiting_on_reply(
    jobs: JobSearch,
    mail: MessageStore,
    *,
    zone: tzinfo,
    today: date,
    after_days: int = WAIT_DAYS,
) -> list[Waiting]:
    """People who haven't replied to you in ``after_days`` days or more,
    longest wait first."""
    found = []
    for person_id, act in mail.activity().items():
        if not act.waiting:
            continue
        since = act.last_out.astimezone(zone).date()
        days = (today - since).days
        person = jobs.person(person_id)
        if person is None or not person.active:
            continue
        if not after_days <= days <= WAIT_MAX_DAYS:
            continue
        found.append(Waiting(person, since, days, act.out_channel))
    return sorted(found, key=lambda w: (-w.days, w.person.name.lower()))


def nudge_request(w: Waiting) -> str:
    """What "Draft a nudge" asks the assistant."""
    return (
        f"Draft a short, friendly follow-up to {w.person.name} on {w.channel_label}: "
        f"I last wrote on {w.since.isoformat()} and haven't heard back."
    )
