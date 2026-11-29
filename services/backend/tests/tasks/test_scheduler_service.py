"""The scheduler has to outlive its database going away.

A postgres restart once left the worker process up but running nothing: one task
loop let the connection error out, `gather` passed it on, and the shutdown that
followed stopped every other loop and closed the shared clients.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

from src.application.use_cases.tasks.definitions import TASK_ORDER
from src.core.container import AppContainer
from src.domain.enums import SyncJobKind
from src.tasks import scheduler_service
from src.tasks.scheduler_service import SchedulerService


class FlakyScheduledTasks:
    """Fails the first reads as an unreachable database would, then answers."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.reads = 0
        self.runs: list[SyncJobKind] = []

    async def get(self, kind: SyncJobKind) -> Any:
        self.reads += 1
        if self.reads <= self.failures:
            raise OSError(113, "No route to host")
        return SimpleNamespace(interval_seconds=60, last_execution=None)

    async def record_run(self, kind: SyncJobKind, **_: object) -> None:
        self.runs.append(kind)


class FakeContainer:
    def __init__(self, scheduled_tasks: FlakyScheduledTasks) -> None:
        self.repositories = SimpleNamespace(scheduled_tasks=scheduled_tasks)
        self.closed = False

    def startup(self, *, service: object) -> None:
        return None

    async def apply_settings_updates(self) -> bool:
        return False

    async def shutdown(self) -> None:
        self.closed = True


async def test_a_task_loop_keeps_going_after_the_database_was_unreachable() -> None:
    scheduled_tasks = FlakyScheduledTasks(failures=3)
    container = FakeContainer(scheduled_tasks)
    service = SchedulerService(container=cast(AppContainer, container))
    sleeps: list[float] = []

    async def step() -> dict[str, object]:
        service._shutdown = True
        return {}

    async def no_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    service.steps = cast(Any, SimpleNamespace(for_kind=lambda kind: step))
    with patch.object(service, "_sleep", no_sleep):
        await service._run_scheduled_loop(SyncJobKind.EXPORT)

    assert scheduled_tasks.runs == [SyncJobKind.EXPORT]
    assert sleeps == [scheduler_service.SCHEDULE_RETRY_SECONDS] * 3
    assert container.closed is False


async def test_a_task_not_yet_due_waits_out_the_rest_of_its_interval() -> None:
    class RecentlyRun(FlakyScheduledTasks):
        async def get(self, kind: SyncJobKind) -> Any:
            return SimpleNamespace(interval_seconds=600, last_execution=datetime.now(UTC))

    service = SchedulerService(container=cast(AppContainer, FakeContainer(RecentlyRun(0))))

    delay = await service._seconds_until_due(SyncJobKind.EXPORT)

    assert 590 < delay <= 600


async def test_the_process_exits_when_the_service_stops_on_its_own() -> None:
    """Left running, s6 sees a healthy process and never restarts it."""

    class CrashingService:
        def __init__(self) -> None:
            self.logger = scheduler_service.get_logger(scheduler_service.LogComponent.SCHEDULER)

        async def start(self) -> None:
            raise RuntimeError("loop died")

        async def shutdown(self) -> None:
            return None

    with (
        patch.object(scheduler_service, "SchedulerService", CrashingService),
        pytest.raises(SystemExit) as exit_info,
    ):
        await scheduler_service.main()

    assert exit_info.value.code == 1


async def test_a_loop_that_dies_cancels_the_others_before_the_clients_close() -> None:
    container = FakeContainer(FlakyScheduledTasks(failures=0))
    service = SchedulerService(container=cast(AppContainer, container))
    cancelled: list[SyncJobKind] = []

    async def loop(kind: SyncJobKind) -> None:
        if kind is SyncJobKind.EXPORT:
            raise RuntimeError("loop died")
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            assert container.closed is False
            cancelled.append(kind)
            raise

    async def idle() -> None:
        await asyncio.sleep(3600)

    async def nothing() -> None:
        return None

    with (
        patch.object(service, "_run_scheduled_loop", loop),
        patch.object(service, "_run_job_queue_loop", idle),
        patch.object(service, "_register_tasks", nothing),
        patch.object(service, "_reclaim_interrupted_jobs", nothing),
        pytest.raises(ExceptionGroup),
    ):
        await service.start()

    assert set(cancelled) == set(TASK_ORDER) - {SyncJobKind.EXPORT}
    assert container.closed is True


async def test_shutdown_closes_the_container_once() -> None:
    container = FakeContainer(FlakyScheduledTasks(failures=0))
    closes = 0

    async def count_close() -> None:
        nonlocal closes
        closes += 1

    container.shutdown = count_close  # type: ignore[method-assign]
    service = SchedulerService(container=cast(AppContainer, container))

    await service.shutdown()
    await service.shutdown()

    assert closes == 1


async def test_a_run_that_could_not_be_recorded_is_retried_soon() -> None:
    class UnrecordableRuns(FlakyScheduledTasks):
        async def record_run(self, kind: SyncJobKind, **_: object) -> None:
            raise OSError(113, "No route to host")

    service = SchedulerService(container=cast(AppContainer, FakeContainer(UnrecordableRuns(0))))
    sleeps: list[float] = []

    async def step() -> dict[str, object]:
        return {}

    async def no_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    service.steps = cast(Any, SimpleNamespace(for_kind=lambda kind: step))
    with patch.object(service, "_sleep", no_sleep):
        await service._run_scheduled(SyncJobKind.SONARR_SYNC)

    assert sleeps == [scheduler_service.SCHEDULE_RETRY_SECONDS]
