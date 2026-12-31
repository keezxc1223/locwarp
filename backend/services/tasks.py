"""Fire-and-forget tasks that cannot be garbage-collected mid-run."""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger("locwarp")

# asyncio itself only keeps weak references to tasks.
_tasks: set[asyncio.Task] = set()


def spawn(coro) -> asyncio.Task:
    """Run *coro* in the background, keep it alive and log its failure."""
    task = asyncio.create_task(coro)
    _tasks.add(task)

    def _on_done(t: asyncio.Task) -> None:
        _tasks.discard(t)
        if not t.cancelled() and t.exception() is not None:
            logger.error("background task crashed: %s", t.exception(), exc_info=t.exception())

    task.add_done_callback(_on_done)
    return task
