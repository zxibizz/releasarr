"""Search external providers for candidate releases."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

from loguru._logger import Logger

from src.application.interfaces.indexers import IndexerDirectory, IndexerRecord
from src.application.interfaces.releases import (
    ReleaseSearchResultRecord,
    ReleaseSearchResults,
    ReleaseSearchService,
    ReleaseSearchUnavailableError,
)
from src.application.use_cases.indexers.exceptions import ProwlarrNotConfiguredError
from src.application.use_cases.indexers.list_indexers import derive_health
from src.application.use_cases.releases.commands import SearchReleaseSourcesCommand
from src.application.use_cases.releases.dto import (
    IndexerSearchFailureDTO,
    ReleaseSearchResponseDTO,
    SearchIndexerDTO,
)
from src.application.use_cases.releases.found_releases import FoundReleases
from src.application.use_cases.releases.mappers import search_results_to_dto
from src.core.logging import get_logger
from src.domain.enums import IndexerHealth, LogComponent

DEFAULT_TIMEOUT_SECONDS = 40.0
DEFAULT_INDEXER_TIMEOUT_SECONDS = 45.0
DEFAULT_RETRIES = 1
DEFAULT_CONCURRENCY = 5
# A fan-out answers within this long, under the 55s an API client waits.
DEFAULT_SEARCH_DEADLINE_SECONDS = 50.0
# With less than this left before the deadline an attempt is not worth starting.
DEFAULT_MIN_ATTEMPT_SECONDS = 1.0
DEADLINE_REASON = "search deadline reached"


async def _searchable_indexers(directory: IndexerDirectory) -> list[IndexerRecord]:
    return [
        indexer
        for indexer in await directory.list_indexers()
        if indexer.enabled and indexer.supports_search
    ]


class ListSearchIndexersUseCase:
    """List the indexers a release search fans out to.

    A client that searches them one at a time can show the fast indexers'
    results while a slow one is still answering.
    """

    def __init__(
        self, search_service: ReleaseSearchService, *, directory: IndexerDirectory
    ) -> None:
        self._search_service = search_service
        self._directory = directory

    async def execute(self) -> list[SearchIndexerDTO]:
        if not self._search_service.is_configured or not self._directory.is_configured:
            raise ProwlarrNotConfiguredError
        return [
            SearchIndexerDTO(indexer_id=indexer.indexer_id, name=indexer.name)
            for indexer in await _searchable_indexers(self._directory)
        ]


class SearchReleaseSourcesUseCase:
    """Orchestrate release source searches, one indexer at a time.

    Prowlarr's own aggregate ``/search`` sweeps every indexer in a single call,
    so one unresponsive indexer stalls (and, with the shared HTTP client's own
    retries, re-stalls) the whole search. Querying indexers individually lets a
    dead one fail on its own schedule while the rest still answer, at the cost
    of an extra ``list_indexers()`` round trip per search. An indexer Prowlarr
    is already backing off is reported as failed without being queried at all,
    since Prowlarr will refuse it regardless.

    A timeout is never retried: some indexers are slow on every query
    (Prowlarr's Anidub opens each result's page in turn, two seconds apart),
    and Prowlarr is still working on the first attempt, so a second one would
    only double the wait and the load on the tracker. Other failures get
    ``retries`` more attempts. Scoped to one indexer, nothing else waits on the
    answer, so the search gets ``indexer_timeout_seconds``.

    A fan-out also has one deadline for all of it, ``search_deadline_seconds``
    from the moment the indexers start being queried: waiting for a concurrency
    slot counts against it, and each attempt gets ``timeout_seconds`` or what is
    left, whichever is shorter. An indexer the deadline cuts off, or leaves less
    than ``min_attempt_seconds`` for, is reported as failed and the rest are
    returned. A search scoped to one indexer has no such deadline.
    """

    def __init__(
        self,
        search_service: ReleaseSearchService,
        *,
        directory: IndexerDirectory,
        found_releases: FoundReleases,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        indexer_timeout_seconds: float = DEFAULT_INDEXER_TIMEOUT_SECONDS,
        retries: int = DEFAULT_RETRIES,
        concurrency: int = DEFAULT_CONCURRENCY,
        search_deadline_seconds: float = DEFAULT_SEARCH_DEADLINE_SECONDS,
        min_attempt_seconds: float = DEFAULT_MIN_ATTEMPT_SECONDS,
        logger: Logger | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._search_service = search_service
        self._directory = directory
        self._found_releases = found_releases
        self._timeout_seconds = timeout_seconds
        self._indexer_timeout_seconds = indexer_timeout_seconds
        self._retries = retries
        self._concurrency = concurrency
        self._search_deadline_seconds = search_deadline_seconds
        self._min_attempt_seconds = min_attempt_seconds
        self._logger = logger or get_logger(LogComponent.USECASE_RELEASE_SEARCH)
        self._clock = clock or (lambda: datetime.now(UTC))

    async def execute(self, command: SearchReleaseSourcesCommand) -> ReleaseSearchResponseDTO:
        if not self._search_service.is_configured or not self._directory.is_configured:
            raise ProwlarrNotConfiguredError

        candidates = await _searchable_indexers(self._directory)
        if command.indexer_id is not None:
            return await self._execute_one(command, command.indexer_id, candidates)
        if not candidates:
            empty = ReleaseSearchResults(results=[], query=command.query, total_results=0)
            self._log_completed(command, results=0, searched=0, failed=0)
            return search_results_to_dto(empty)

        # Prowlarr's own back-off (BLOCKED) means it has already given up on an
        # indexer for a while; querying it anyway would just eat the timeout
        # budget on a request Prowlarr will refuse. DEGRADED indexers - past
        # failures but not currently backed off - are still worth trying.
        now = self._clock()
        blocked: list[IndexerSearchFailureDTO] = []
        queryable: list[IndexerRecord] = []
        for indexer in candidates:
            if derive_health(indexer, now) is IndexerHealth.BLOCKED:
                blocked.append(self._blocked_failure(indexer, command))
            else:
                queryable.append(indexer)

        semaphore = asyncio.Semaphore(self._concurrency)
        deadline = asyncio.get_running_loop().time() + self._search_deadline_seconds
        outcomes = await asyncio.gather(
            *(
                self._search_one(
                    indexer,
                    command,
                    semaphore,
                    timeout_seconds=self._timeout_seconds,
                    deadline=deadline,
                )
                for indexer in queryable
            )
        )

        merged: list[ReleaseSearchResultRecord] = []
        failures: list[IndexerSearchFailureDTO] = [*blocked]
        for outcome in outcomes:
            if isinstance(outcome, IndexerSearchFailureDTO):
                failures.append(outcome)
            else:
                merged.extend(outcome.results)

        # Each indexer's own results arrive pre-sorted; re-sort once merged so
        # the combined list is globally ordered rather than indexer-by-indexer.
        merged.sort(key=lambda result: (-(result.seeders or 0), result.release_name.lower()))
        combined = ReleaseSearchResults(
            results=merged, query=command.query, total_results=len(merged)
        )
        self._log_completed(
            command,
            results=len(merged),
            searched=len(candidates),
            failed=len(failures),
        )
        return search_results_to_dto(
            combined, failed_indexers=failures, searched_indexers=len(candidates)
        )

    async def _execute_one(
        self,
        command: SearchReleaseSourcesCommand,
        indexer_id: int,
        candidates: list[IndexerRecord],
    ) -> ReleaseSearchResponseDTO:
        indexer = next((item for item in candidates if item.indexer_id == indexer_id), None)
        outcome: ReleaseSearchResults | IndexerSearchFailureDTO
        if indexer is None:
            # The client's indexer list can be a moment stale: one switched off
            # since is reported like any other indexer that did not answer.
            outcome = IndexerSearchFailureDTO(
                indexer_id=indexer_id,
                name=str(indexer_id),
                reason="not an enabled indexer that supports search",
            )
        elif derive_health(indexer, self._clock()) is IndexerHealth.BLOCKED:
            outcome = self._blocked_failure(indexer, command)
        else:
            outcome = await self._search_one(
                indexer,
                command,
                asyncio.Semaphore(1),
                timeout_seconds=self._indexer_timeout_seconds,
            )

        if isinstance(outcome, IndexerSearchFailureDTO):
            empty = ReleaseSearchResults(results=[], query=command.query, total_results=0)
            self._log_completed(command, results=0, searched=1, failed=1)
            return search_results_to_dto(empty, failed_indexers=[outcome], searched_indexers=1)

        self._log_completed(command, results=len(outcome.results), searched=1, failed=0)
        return search_results_to_dto(outcome, failed_indexers=[], searched_indexers=1)

    def _log_completed(
        self,
        command: SearchReleaseSourcesCommand,
        *,
        results: int,
        searched: int,
        failed: int,
    ) -> None:
        """Record a finished search against the request it was run from.

        A request's activity view filters the log file on ``request_id``, so a
        manual search only shows up there when the line carries it.
        """
        self._logger.info(
            "Release search completed",
            request_id=command.request_id,
            query=command.query,
            indexer_id=command.indexer_id,
            results=results,
            searched_indexers=searched,
            failed_indexers=failed,
        )

    def _blocked_failure(
        self, indexer: IndexerRecord, command: SearchReleaseSourcesCommand
    ) -> IndexerSearchFailureDTO:
        self._logger.info(
            "Skipping indexer blocked by Prowlarr",
            request_id=command.request_id,
            indexer_id=indexer.indexer_id,
            indexer=indexer.name,
            disabled_till=indexer.disabled_till,
        )
        return IndexerSearchFailureDTO(
            indexer_id=indexer.indexer_id,
            name=indexer.name,
            reason=f"blocked by Prowlarr until {indexer.disabled_till}",
        )

    async def _search_one(
        self,
        indexer: IndexerRecord,
        command: SearchReleaseSourcesCommand,
        semaphore: asyncio.Semaphore,
        *,
        timeout_seconds: float,
        deadline: float | None = None,
    ) -> ReleaseSearchResults | IndexerSearchFailureDTO:
        """Search one indexer; ``deadline`` is on the event loop's clock."""
        loop = asyncio.get_running_loop()
        last_reason = DEADLINE_REASON
        attempts = 0
        # The last moment an attempt may still start.
        cutoff = None if deadline is None else deadline - self._min_attempt_seconds
        try:
            async with asyncio.timeout_at(cutoff):
                await semaphore.acquire()
        except TimeoutError:
            pass
        else:
            try:
                for _attempt in range(self._retries + 1):
                    budget = timeout_seconds
                    if deadline is not None:
                        remaining = deadline - loop.time()
                        if remaining < self._min_attempt_seconds:
                            break
                        budget = min(timeout_seconds, remaining)
                    attempts += 1
                    try:
                        # The provider's own HTTP timeout would otherwise cut a
                        # deadline longer than it short.
                        results = await asyncio.wait_for(
                            self._search_service.search(
                                command.query,
                                request_id=command.request_id,
                                indexer_id=indexer.indexer_id,
                                timeout_seconds=budget,
                            ),
                            timeout=budget,
                        )
                        if command.user_id is not None:
                            self._found_releases.remember(
                                command.user_id, command.request_id, results.results
                            )
                        return results
                    except TimeoutError:
                        last_reason = (
                            DEADLINE_REASON
                            if budget < timeout_seconds
                            else f"timed out after {timeout_seconds}s"
                        )
                        break
                    except ReleaseSearchUnavailableError as exc:
                        last_reason = str(exc)
            finally:
                semaphore.release()

        self._logger.warning(
            "Indexer search failed",
            request_id=command.request_id,
            indexer_id=indexer.indexer_id,
            indexer=indexer.name,
            reason=last_reason,
            attempts=attempts,
        )
        return IndexerSearchFailureDTO(
            indexer_id=indexer.indexer_id,
            name=indexer.name,
            reason=last_reason,
        )


__all__ = ["ListSearchIndexersUseCase", "SearchReleaseSourcesUseCase"]
