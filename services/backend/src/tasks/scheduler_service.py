"""Standalone background worker that runs periodic and on-demand tasks.

This is intentionally a separate process entrypoint (run via
``python -m src.tasks.scheduler_service``) and is never started inside the
FastAPI app, honouring the "no implicit background schedulers in the web app"
architecture principle. It reuses the shared application container so it picks
up the same settings, logging, and clients as the API.

Each task keeps its own loop, driven by the last execution time recorded in the
database so schedules survive a restart. A separate loop drains the jobs the API
queues for manual runs and download-client hooks.
"""

from __future__ import annotations

import asyncio
import signal
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from loguru import logger

from src.application.use_cases.tasks.definitions import DEFAULT_INTERVALS, TASK_ORDER
from src.core.container import AppContainer, get_container
from src.core.logging import get_logger
from src.domain.enums import LogComponent, LogService, SyncJobKind, SyncJobStatus
from src.tasks.sync_jobs import SyncJobRunner
from src.tasks.sync_steps import SyncSteps

if TYPE_CHECKING:
    from loguru import Logger
else:
    Logger = logger.__class__

JOB_POLL_INTERVAL = 5
# How soon a task loop asks again after failing to read its schedule.
SCHEDULE_RETRY_SECONDS = 30
SHUTDOWN_TIMEOUT_SECONDS = 10
# Upper bound on retained job history, trimmed after each drained job.
JOB_HISTORY_LIMIT = 200


class SchedulerService:
    """Runs the periodic tasks and the on-demand job queue until shutdown."""

    def __init__(self, container: AppContainer | None = None) -> None:
        self._shutdown = False
        self._closed = False
        self.container = container or get_container()
        self.container.startup(service=LogService.SCHEDULER)
        self.logger: Logger = get_logger(LogComponent.SCHEDULER)
        self.steps = SyncSteps(container=self.container)

    async def start(self) -> None:
        self.logger.info("Starting scheduler service")
        await self._register_tasks()
        await self._reclaim_interrupted_jobs()

        # A task group, so a loop that dies cancels its siblings before the
        # shared clients are closed under them.
        try:
            async with asyncio.TaskGroup() as group:
                for kind in TASK_ORDER:
                    group.create_task(self._run_scheduled_loop(kind))
                group.create_task(self._run_job_queue_loop())
        except asyncio.CancelledError:
            self.logger.info("Scheduler tasks cancelled")
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.logger.info("Shutting down scheduler service")
        self._shutdown = True
        # Closing the pool talks to the database, which may be the very thing
        # that is gone; a hang here would keep the process from exiting.
        try:
            await asyncio.wait_for(self.container.shutdown(), SHUTDOWN_TIMEOUT_SECONDS)
        except TimeoutError:
            self.logger.warning("Container shutdown timed out")

    async def _register_tasks(self) -> None:
        """Make every known task visible to the API, even before its first run."""

        repository = self.container.repositories.scheduled_tasks
        for kind, interval in DEFAULT_INTERVALS.items():
            try:
                await repository.register(kind=kind, interval_seconds=interval)
            except Exception as exc:
                self.logger.exception(f"Failed to register task {kind.value}: {exc}")

    async def _reclaim_interrupted_jobs(self) -> None:
        """Fail jobs a previous process left running.

        This process is the only consumer of the queue, so anything still
        marked running at startup died with its worker.
        """

        try:
            stale = await self.container.repositories.sync_jobs.fail_running(
                error="Scheduler restarted before the job finished"
            )
        except Exception as exc:
            self.logger.exception(f"Failed to reclaim interrupted jobs: {exc}")
            return

        if stale:
            self.logger.warning(f"Failed {stale} job(s) interrupted by a restart")

    async def _run_scheduled_loop(self, kind: SyncJobKind) -> None:
        while not self._shutdown:
            try:
                delay = await self._seconds_until_due(kind)
            except Exception as exc:
                # A database that went away - a postgres restart is enough - lands
                # here. Let out, it would end this loop, and through `gather` every
                # other one, while the process stayed up running nothing.
                self.logger.bind(task=kind.value).exception(
                    f"Failed to read schedule for {kind.value}: {exc}"
                )
                delay = min(SCHEDULE_RETRY_SECONDS, DEFAULT_INTERVALS[kind])

            if delay > 0:
                await self._sleep(delay)
                continue

            await self._run_scheduled(kind)

    async def _seconds_until_due(self, kind: SyncJobKind) -> float:
        """Seconds remaining before ``kind`` is due, or 0 when it should run now."""

        # Reload settings and the interval from the row, so edits made through
        # the settings API take effect without a restart.
        try:
            await self.container.apply_settings_updates()
        except Exception as exc:
            self.logger.exception(f"Failed to refresh settings: {exc}")

        record = await self.container.repositories.scheduled_tasks.get(kind)
        interval = record.interval_seconds if record is not None else DEFAULT_INTERVALS[kind]
        last_execution = record.last_execution if record else None
        if last_execution is None:
            return 0.0

        if last_execution.tzinfo is None:
            last_execution = last_execution.replace(tzinfo=UTC)

        elapsed = (datetime.now(UTC) - last_execution).total_seconds()
        return max(0.0, interval - elapsed)

    async def _run_scheduled(self, kind: SyncJobKind) -> None:
        """Run one task on its schedule and record the outcome."""

        # Scheduled runs leave no job history, so these lines are all the logs
        # view has to show for them. Tagging them keeps the task filter honest.
        task_logger = self.logger.bind(task=kind.value)

        started = time.monotonic()
        status = SyncJobStatus.COMPLETED
        error: str | None = None
        summary: dict[str, object] = {}

        try:
            summary = await self.steps.for_kind(kind)()
        except Exception as exc:
            status = SyncJobStatus.FAILED
            error = str(exc)
            task_logger.exception(f"Task {kind.value} failed: {exc}")

        duration_ms = int((time.monotonic() - started) * 1000)

        if status is SyncJobStatus.COMPLETED:
            task_logger.debug(f"Task {kind.value} complete ({duration_ms}ms): {summary}")

        try:
            await self.container.repositories.scheduled_tasks.record_run(
                kind,
                status=status,
                duration_ms=duration_ms,
                error=error,
            )
        except Exception as exc:
            task_logger.exception(f"Failed to record run of {kind.value}: {exc}")
            # Without a recorded execution the loop would spin, so back off - but
            # only as long as a failed schedule read does, or an hourly task
            # would sit out an hour after a database blip.
            await self._sleep(min(SCHEDULE_RETRY_SECONDS, DEFAULT_INTERVALS[kind]))

    async def _run_job_queue_loop(self) -> None:
        """Drain jobs queued over the API."""

        runner = SyncJobRunner(
            repository=self.container.repositories.sync_jobs,
            steps=self.steps,
            logger=self.logger,
        )

        while not self._shutdown:
            try:
                await self.container.apply_settings_updates()
            except Exception as exc:
                self.logger.exception(f"Failed to refresh settings: {exc}")
            try:
                # Keep draining while work remains so a burst of queued jobs is
                # not spread across poll intervals.
                drained = False
                while not self._shutdown and await runner.run_next() is not None:
                    drained = True

                if drained:
                    await self.container.repositories.sync_jobs.prune(keep=JOB_HISTORY_LIMIT)
            except Exception as exc:
                self.logger.exception(f"Job queue failed: {exc}")
            await self._sleep(JOB_POLL_INTERVAL)

    async def _sleep(self, seconds: float) -> None:
        """Sleep in short slices so shutdown is observed promptly."""

        remaining = seconds
        step = 1.0
        while remaining > 0 and not self._shutdown:
            await asyncio.sleep(min(step, remaining))
            remaining -= step


async def main() -> None:
    """Entry point for the scheduler worker process."""

    service = SchedulerService()
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    service_task = asyncio.create_task(service.start())
    stop_task = asyncio.create_task(stop_event.wait())
    await asyncio.wait({service_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)

    if not stop_event.is_set():
        # Nothing asked the service to stop, so a task loop died and took the
        # rest down with it (see `start`). Exiting hands the restart to the
        # supervisor; staying up would leave a process that runs nothing.
        stop_task.cancel()
        error = None if service_task.cancelled() else service_task.exception()
        service.logger.opt(exception=error).error("Scheduler stopped unexpectedly; exiting")
        raise SystemExit(1)

    await service.shutdown()
    service_task.cancel()
    try:
        await service_task
    except asyncio.CancelledError:
        pass


if __name__ == "__main__":
    asyncio.run(main())
