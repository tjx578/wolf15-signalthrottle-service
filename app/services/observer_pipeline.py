from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Protocol

from app.config import settings
from app.services.owner_read_models import OwnerReadModelRebuildService
from app.services.reducer_worker import (
    DurableReducerWorker,
    ReducerRunResult,
    ReducerRunStatus,
)


logger = logging.getLogger(__name__)


class ReducerWorker(Protocol):
    async def run_once(self) -> ReducerRunResult: ...


class OwnerRebuilder(Protocol):
    async def rebuild(self, *, promote: bool = False) -> Any: ...


async def run_observer_pipeline_cycle(
    worker: ReducerWorker,
    rebuilder: OwnerRebuilder,
    *,
    needs_rebuild: bool,
) -> tuple[bool, ReducerRunStatus]:
    """Run one reducer claim and publish only after the queue becomes idle."""

    result = await worker.run_once()
    if result.status in {ReducerRunStatus.DONE, ReducerRunStatus.QUARANTINED}:
        return True, result.status
    if result.status == ReducerRunStatus.IDLE and needs_rebuild:
        await rebuilder.rebuild(promote=True)
        return False, result.status
    return needs_rebuild, result.status


async def observer_pipeline_loop(stop_event: asyncio.Event) -> None:
    """Drain observer jobs and atomically publish owner generations.

    The loop exists only when explicitly enabled. It performs no network,
    strategy, command, broker, or execution action.
    """

    worker = DurableReducerWorker(
        lease_owner=f"{settings.service_name}:observer:{os.getpid()}"
    )
    rebuilder = OwnerReadModelRebuildService()
    needs_rebuild = True

    while not stop_event.is_set():
        run_immediately = False
        try:
            needs_rebuild, status = await run_observer_pipeline_cycle(
                worker,
                rebuilder,
                needs_rebuild=needs_rebuild,
            )
            run_immediately = status in {
                ReducerRunStatus.DONE,
                ReducerRunStatus.QUARANTINED,
            }
        except Exception as exc:
            needs_rebuild = True
            logger.exception("Observer pipeline cycle failed: %s", exc)

        if run_immediately:
            continue
        try:
            await asyncio.wait_for(
                stop_event.wait(),
                timeout=settings.observer_pipeline_poll_seconds,
            )
        except TimeoutError:
            continue
