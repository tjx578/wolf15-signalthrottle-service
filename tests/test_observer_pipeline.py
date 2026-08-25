from __future__ import annotations

import asyncio

import pytest

from app.services.observer_pipeline import run_observer_pipeline_cycle
from app.services.reducer_worker import ReducerRunResult, ReducerRunStatus


class _Worker:
    def __init__(self, *statuses: ReducerRunStatus) -> None:
        self._statuses = iter(statuses)

    async def run_once(self) -> ReducerRunResult:
        return ReducerRunResult(status=next(self._statuses))


class _Rebuilder:
    def __init__(self) -> None:
        self.promotions: list[bool] = []

    async def rebuild(self, *, promote: bool = False) -> object:
        self.promotions.append(promote)
        return object()


def test_pipeline_drains_jobs_before_one_atomic_promotion() -> None:
    async def scenario() -> tuple[bool, bool, list[bool]]:
        worker = _Worker(ReducerRunStatus.DONE, ReducerRunStatus.IDLE)
        rebuilder = _Rebuilder()
        dirty, first = await run_observer_pipeline_cycle(
            worker,
            rebuilder,
            needs_rebuild=False,
        )
        dirty, second = await run_observer_pipeline_cycle(
            worker,
            rebuilder,
            needs_rebuild=dirty,
        )
        return (
            first == ReducerRunStatus.DONE,
            second == ReducerRunStatus.IDLE,
            rebuilder.promotions,
        )

    first_done, second_idle, promotions = asyncio.run(scenario())

    assert first_done is True
    assert second_idle is True
    assert promotions == [True]


@pytest.mark.parametrize(
    "status",
    [ReducerRunStatus.RETRY_WAIT, ReducerRunStatus.STALE_LEASE],
)
def test_pipeline_does_not_publish_while_work_is_unsettled(
    status: ReducerRunStatus,
) -> None:
    async def scenario() -> tuple[bool, list[bool]]:
        rebuilder = _Rebuilder()
        dirty, _ = await run_observer_pipeline_cycle(
            _Worker(status),
            rebuilder,
            needs_rebuild=True,
        )
        return dirty, rebuilder.promotions

    dirty, promotions = asyncio.run(scenario())

    assert dirty is True
    assert promotions == []
