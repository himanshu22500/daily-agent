"""One opener at a time for a persistent Chrome profile (#259).

The Naukri and Instahyre sources (finding jobs) and the on-site applies there
(``portal_apply``) all open the jobs browser's saved profile
(``job_portals.PROFILE_DIR``). They run in different background loops, and
Chrome refuses a second opener of the same profile ("Failed to create a
ProcessSingleton for your profile directory"). ``job_portals.chrome()`` wraps
every browser it makes in ``locked``, so whoever comes second waits for the
first to close it.

The lock is per profile directory and per event loop (an ``asyncio.Lock``
belongs to one loop). It only covers this process: ``daily-agent jobs login``
in a terminal is still a separate opener.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

_LOG = logging.getLogger(__name__)

_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]
_LOCKS = weakref.WeakKeyDictionary()


def profile_lock(profile_dir: str | Path) -> asyncio.Lock:
    """The lock for ``profile_dir`` in the running event loop."""
    per_loop = _LOCKS.setdefault(asyncio.get_running_loop(), {})
    key = str(Path(profile_dir).expanduser().absolute())
    return per_loop.setdefault(key, asyncio.Lock())


@asynccontextmanager
async def locked(browser: Any) -> AsyncIterator[Any]:
    """Open ``browser`` (an async context manager with a ``profile_dir``)
    once no one else in this process has its profile open."""
    lock = profile_lock(browser.profile_dir)
    if lock.locked():
        _LOG.info("Waiting for the jobs browser: another job-site task has it.")
    async with lock:
        async with browser as opened:
            yield opened
