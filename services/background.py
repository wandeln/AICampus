"""Background tasks inside the app process."""

import asyncio
import logging

logger = logging.getLogger(__name__)

_TASKS: set[asyncio.Task] = set()


def _task_done(t: asyncio.Task) -> None:
    _TASKS.discard(t)
    if not t.cancelled():
        exc = t.exception()
        if exc is not None:
            logger.error("Background task ended unexpectedly with error: %s", exc)


def spawn_job(coro) -> asyncio.Task:
    """asyncio.create_task + strong reference: the event loop only holds weak
    references, so the GC could otherwise silently collect a running task."""
    t = asyncio.create_task(coro)
    _TASKS.add(t)
    t.add_done_callback(_task_done)
    return t
