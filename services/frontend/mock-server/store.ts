import {
  getMockMappingSuggestions,
  getMockReleases,
  getMockRequests,
  searchMockReleaseSources,
} from './mockData';
import {
  DISCOVER_CATALOGUE,
  DISCOVER_ROOT_FOLDERS,
  type DiscoverCatalogueEntry,
  localizeEntry,
} from './mockDiscover';
import { generateMockIndexerHistory } from './mockIndexerHistory';
import { MOCK_FAILING_INDEXER_IDS, MOCK_INDEXERS } from './mockIndexers';
import { generateMockRequestLogs, generateMockTaskLogs, stampLogEntry } from './mockLogs';
import type {
  Indexer,
  IndexerEventType,
  IndexerHistoryEntry,
  IndexerTestResult,
  LibraryFolder,
  LogComponent,
  LogService,
  MediaSearchResult,
  MediaRequest,
  MediaType,
  Release,
  ReleaseFile,
  ReleaseFileMappingSuggestion,
  ReleaseSearchResult,
  ReleaseWarning,
  RequestLogEntry,
  RequestLogLevel,
  RootFolder,
  ScheduledTask,
  SeasonEpisodesResponse,
  SeasonOption,
  SeriesSeasonsResponse,
  SyncJob,
  SyncJobKind,
  SyncJobTrigger,
} from '../src/types';

type RequestStatus = MediaRequest['status'];
type RequestType = MediaRequest['type'];
type RequestSortKey = 'created_desc' | 'created_asc' | 'title_asc' | 'title_desc';

// ISO timestamps compare lexicographically; the title sorts mirror the API's.
const REQUEST_SORTERS: Record<RequestSortKey, (a: MediaRequest, b: MediaRequest) => number> = {
  created_desc: (a, b) => b.created_at.localeCompare(a.created_at),
  created_asc: (a, b) => a.created_at.localeCompare(b.created_at),
  title_asc: (a, b) => a.title.localeCompare(b.title),
  title_desc: (a, b) => b.title.localeCompare(a.title),
};
type ReleaseStatus = Release['status'];

/** The same threshold the backend applies after collapsing Loguru's levels. */
const LOG_LEVEL_SEVERITY: Record<RequestLogLevel, number> = {
  debug: 0,
  info: 1,
  warning: 2,
  error: 3,
};

type EnqueueSyncJobPayload = {
  kinds: SyncJobKind[];
  trigger: SyncJobTrigger;
};

/** How long a mock job pretends to be queued, then running, before finishing. */
const MOCK_JOB_QUEUED_MS = 1_500;
const MOCK_JOB_RUNNING_MS = 4_000;

/** How far a release in flight moves each time someone asks for a refresh. */
const MOCK_REFRESH_PROGRESS_STEP = 17;

const MOCK_TASK_INTERVALS: Record<SyncJobKind, number> = {
  sonarr_sync: 3_600,
  radarr_sync: 3_600,
  release_sync: 30,
  export: 300,
  regrab: 600,
};

const MOCK_TASK_ORDER: SyncJobKind[] = [
  'sonarr_sync',
  'radarr_sync',
  'release_sync',
  'export',
  'regrab',
];

const MOCK_TASK_RESULTS: Record<SyncJobKind, Record<string, unknown>> = {
  sonarr_sync: { created: 0, updated: 2, completed: 1 },
  radarr_sync: { created: 1, updated: 1, completed: 0 },
  release_sync: {
    synced: 3,
    unchanged: 2,
    failed: 0,
    not_found: 0,
    completed: 1,
    requests_updated: 1,
  },
  export: { succeeded: 1, failed: 0 },
  regrab: { checked: 5, regrabbed: 1, failed: 0, deferred: 12, skipped: false },
};

type NewMediaRequestPayload = {
  type: RequestType;
  title: string;
  year: number;
  poster_url?: string;
  overview?: string;
  genres?: string[];
  imdb_id?: string;
  runtime?: number;
  season_number?: number;
  total_episodes?: number;
  series_title?: string;
  series_year?: number;
};

type UpdateMediaRequestPayload = Partial<NewMediaRequestPayload> & {
  status?: RequestStatus;
};

type NewReleasePayload = {
  magnet_link: string;
  request_ids: string[];
  name?: string;
  quality?: string;
  source?: string;
  keep_existing_files?: boolean;
};

type QueueDownloadPayload = {
  requestId: string;
  releaseId: string;
  keepExistingFiles?: boolean;
};

type UpdateFileMappingPayload = {
  file_id: string;
  request_mapping?: ReleaseFile['request_mapping'];
  ignored?: boolean;
};

const DEFAULT_POSTER = (title: string) =>
  `https://via.placeholder.com/300x450.png?text=${encodeURIComponent(title)}`;

const clone = <T>(value: T): T => JSON.parse(JSON.stringify(value));

/**
 * Mirrors how the backend orders a search that spans both media types: the
 * closest titles first, so movies and series interleave by relevance.
 */
const titleScore = (title: string, term: string): number => {
  const candidate = title.toLowerCase();
  if (candidate === term) {
    return 0;
  }
  if (candidate.startsWith(term)) {
    return 1;
  }
  return candidate.includes(term) ? 2 : 3;
};

const randomId = () => {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return Math.random().toString(36).slice(2);
};

type MappingLike = ReleaseFile['request_mapping'];

const mappingTargetKey = (mapping: MappingLike): string | null => {
  if (!mapping) return null;
  if (mapping.mapping_type === 'movie') {
    return `movie:${mapping.request_id}`;
  }
  if (mapping.season != null && mapping.episode != null) {
    return `series:${mapping.request_id}:${mapping.season}:${mapping.episode}`;
  }
  return null;
};

/**
 * Mirrors the backend's ReleaseWarningEvaluator closely enough to exercise the
 * UI: files across releases that resolve to the same request/season/episode (or
 * movie request) are flagged. Keyed on request id rather than a resolved
 * Sonarr/Radarr id, since the fixtures carry no such id.
 */
const computeMappingOverlapWarnings = (releases: Release[]): Map<string, ReleaseWarning[]> => {
  const buckets = new Map<string, Array<{ releaseId: string; fileId: string }>>();

  releases.forEach((release) => {
    release.files.forEach((file) => {
      const key = mappingTargetKey(file.request_mapping);
      if (!key) return;
      const bucket = buckets.get(key) ?? [];
      bucket.push({ releaseId: release.id, fileId: file.id });
      buckets.set(key, bucket);
    });
  });

  const fileIdsByRelease = new Map<string, Set<string>>();
  const relatedByRelease = new Map<string, Set<string>>();

  buckets.forEach((entries) => {
    if (entries.length < 2) return;
    const releaseIds = new Set(entries.map((entry) => entry.releaseId));
    entries.forEach(({ releaseId, fileId }) => {
      if (!fileIdsByRelease.has(releaseId)) fileIdsByRelease.set(releaseId, new Set());
      fileIdsByRelease.get(releaseId)!.add(fileId);
      if (!relatedByRelease.has(releaseId)) relatedByRelease.set(releaseId, new Set());
      releaseIds.forEach((id) => {
        if (id !== releaseId) relatedByRelease.get(releaseId)!.add(id);
      });
    });
  });

  const warnings = new Map<string, ReleaseWarning[]>();
  fileIdsByRelease.forEach((fileIds, releaseId) => {
    warnings.set(releaseId, [
      {
        code: 'mapping_overlap',
        file_ids: Array.from(fileIds).sort(),
        related_release_ids: Array.from(relatedByRelease.get(releaseId) ?? []).sort(),
        details: null,
      },
    ]);
  });

  return warnings;
};

/**
 * Combines the freshly computed `mapping_overlap` warning with any other code
 * already seeded on the release (`regrab_indexer_unavailable`,
 * `release_not_listed`), the same way the backend's `rows_to_release_warnings`
 * merges every code from the `request_warnings` table.
 */
const mergeReleaseWarnings = (
  release: Release,
  overlapWarnings: Map<string, ReleaseWarning[]>,
): ReleaseWarning[] => [
  ...(release.warnings ?? []).filter((warning) => warning.code !== 'mapping_overlap'),
  ...(overlapWarnings.get(release.id) ?? []),
];

export class MockStore {
  private requestsCache: MediaRequest[] | null = null;
  private releasesCache: Release[] | null = null;
  private searchResultsByRequest: Record<string, ReleaseSearchResult[]> = {};
  // Every result handed out, by id, for the .torrent download, which like the
  // backend's resolves only what a search has returned.
  private searchResultsById = new Map<string, ReleaseSearchResult>();
  private requestLogsByRequestId: Record<string, RequestLogEntry[]> = {};
  private taskLogsCache: RequestLogEntry[] | null = null;
  // Which requests the mock has already "re-grabbed" once, so a second press of
  // the refresh button behaves like a check that found nothing to replace.
  private regrabbedRequestIds = new Set<string>();
  private indexersCache: Indexer[] | null = null;
  private indexerHistoryCache: IndexerHistoryEntry[] | null = null;
  private syncJobs: SyncJob[] = [];
  // Root folder per series or movie, keyed like the *arr would key it. Absent
  // means the first configured folder, which is where the mock library starts.
  private libraryFolders: Record<string, string> = {};
  // Cloned because adding media mutates it, standing in for the *arr library.
  private discoverCatalogue: DiscoverCatalogueEntry[] = DISCOVER_CATALOGUE.map((entry) =>
    clone(entry),
  );

  private async ensureRequests(): Promise<MediaRequest[]> {
    if (!this.requestsCache) {
      const requests = await getMockRequests();
      // The seed rows stand for requests the sync has already seen in Sonarr and
      // Radarr, which is what stamps the library ids on them; the seasons of one
      // series share its id.
      const seriesIds = new Map<string, number>();
      this.requestsCache = requests.map((request, index) => {
        const copy = clone(request);
        if (copy.type === 'series') {
          if (!seriesIds.has(copy.series_title)) {
            seriesIds.set(copy.series_title, seriesIds.size + 1);
          }
          copy.sonarr_series_id ??= seriesIds.get(copy.series_title);
        } else {
          copy.radarr_movie_id ??= index + 1;
        }
        return copy;
      });
    }
    return this.requestsCache;
  }

  private async ensureReleases(): Promise<Release[]> {
    if (!this.releasesCache) {
      const releases = await getMockReleases();
      this.releasesCache = releases.map((release) => clone(release));
    }
    return this.releasesCache;
  }

  private async ensureRequestLogs(requestId: string): Promise<RequestLogEntry[]> {
    if (this.requestLogsByRequestId[requestId]) {
      return this.requestLogsByRequestId[requestId];
    }

    const requests = await this.ensureRequests();
    const request = requests.find((item) => item.id === requestId);
    if (!request) {
      this.requestLogsByRequestId[requestId] = [];
      return this.requestLogsByRequestId[requestId];
    }

    this.requestLogsByRequestId[requestId] = generateMockRequestLogs(request);
    return this.requestLogsByRequestId[requestId];
  }

  async listRequests(
    filters: {
      status?: RequestStatus;
      type?: RequestType;
      hasWarnings?: boolean;
      activeOnly?: boolean;
      search?: string;
      sort?: RequestSortKey;
    } = {},
  ): Promise<MediaRequest[]> {
    const { status, type, hasWarnings, activeOnly, search, sort = 'created_desc' } = filters;
    const requests = await this.ensureRequests();

    let result = requests;
    if (status) {
      result = result.filter((request) => request.status === status);
    }
    if (activeOnly) {
      result = result.filter(
        (request) => request.status !== 'completed' && request.status !== 'upcoming',
      );
    }
    if (type) {
      result = result.filter((request) => request.type === type);
    }
    if (hasWarnings !== undefined) {
      result = result.filter((request) => (request.warnings?.length ?? 0) > 0 === hasWarnings);
    }
    if (search) {
      // Matches the backend: every title the request is known by, translations
      // included, with yo folded to ye.
      const fold = (text: string) => text.toLowerCase().replaceAll('\u0451', '\u0435');
      const needle = fold(search);
      result = result.filter((request) =>
        [
          request.title,
          request.type === 'series' ? request.series_title : null,
          ...Object.values(request.localizations ?? {}).map((localization) => localization.title),
        ].some((title) => title && fold(title).includes(needle)),
      );
    }
    result = [...result].sort(REQUEST_SORTERS[sort]);

    return Promise.all(result.map((request) => this.cloneWithReleaseAge(request)));
  }

  async getRequest(id: string): Promise<MediaRequest | null> {
    const requests = await this.ensureRequests();
    const request = requests.find((item) => item.id === id);
    return request ? this.cloneWithReleaseAge(request) : null;
  }

  // The backend derives this from the linked releases instead of storing it on
  // the request, so the mock has to derive it too or the age never moves.
  private async cloneWithReleaseAge(request: MediaRequest): Promise<MediaRequest> {
    const releases = await this.ensureReleases();
    const published = releases
      .filter((release) => release.request_ids.includes(request.id))
      .map((release) => release.published_date)
      .filter((value): value is string => Boolean(value));
    const newest = published.reduce<string | null>(
      (latest, value) =>
        latest === null || new Date(value).getTime() > new Date(latest).getTime() ? value : latest,
      null,
    );
    return { ...clone(request), newest_release_published_at: newest };
  }

  async createRequest(payload: NewMediaRequestPayload): Promise<MediaRequest> {
    const requests = await this.ensureRequests();

    if (payload.type === 'movie') {
      if (typeof payload.runtime !== 'number' || !payload.imdb_id) {
        throw new Error('Movie requests require runtime and imdb_id');
      }
    }

    if (payload.type === 'series') {
      if (
        typeof payload.season_number !== 'number' ||
        typeof payload.total_episodes !== 'number' ||
        !payload.series_title ||
        typeof payload.series_year !== 'number' ||
        !payload.imdb_id
      ) {
        throw new Error(
          'Series requests require season, episode counts, series metadata, and imdb_id',
        );
      }
    }

    const now = new Date().toISOString();
    const base = {
      id: randomId(),
      title: payload.title,
      year: payload.year,
      poster_url: payload.poster_url || DEFAULT_POSTER(payload.title),
      overview: payload.overview || 'No overview provided.',
      genres: payload.genres || [],
      status: 'pending' as RequestStatus,
      created_at: now,
      updated_at: now,
      warnings: [],
    };

    let request: MediaRequest;
    if (payload.type === 'movie') {
      request = {
        ...base,
        type: 'movie',
        runtime: payload.runtime!,
        imdb_id: payload.imdb_id!,
      };
    } else {
      request = {
        ...base,
        type: 'series',
        season_number: payload.season_number!,
        total_episodes: payload.total_episodes!,
        series_title: payload.series_title!,
        series_year: payload.series_year!,
        imdb_id: payload.imdb_id!,
      };
    }

    requests.unshift(request);
    return clone(request);
  }

  async updateRequest(
    id: string,
    payload: UpdateMediaRequestPayload,
  ): Promise<MediaRequest | null> {
    const requests = await this.ensureRequests();
    const request = requests.find((item) => item.id === id);
    if (!request) {
      return null;
    }

    if (payload.title) request.title = payload.title;
    if (payload.year) request.year = payload.year;
    if (payload.poster_url) request.poster_url = payload.poster_url;
    if (payload.overview) request.overview = payload.overview;
    if (payload.genres) request.genres = payload.genres;
    if (payload.status) request.status = payload.status;

    if (request.type === 'movie') {
      if (typeof payload.runtime === 'number') request.runtime = payload.runtime;
      if (payload.imdb_id) request.imdb_id = payload.imdb_id;
    } else {
      if (typeof payload.season_number === 'number') request.season_number = payload.season_number;
      if (typeof payload.total_episodes === 'number')
        request.total_episodes = payload.total_episodes;
      if (payload.series_title) request.series_title = payload.series_title;
      if (typeof payload.series_year === 'number') request.series_year = payload.series_year;
      if (payload.imdb_id) request.imdb_id = payload.imdb_id;
    }

    request.updated_at = new Date().toISOString();
    return clone(request);
  }

  /**
   * Removing a request also unmonitors what produced it, as the real endpoint
   * does. Without that the season stays wanted and the request would be rebuilt
   * the moment the catalogue was read again.
   */
  async deleteRequest(id: string): Promise<boolean> {
    const requests = await this.ensureRequests();
    const index = requests.findIndex((item) => item.id === id);
    if (index === -1) {
      return false;
    }

    const [removed] = requests.splice(index, 1);
    if (removed.type === 'series') {
      const entry = this.discoverCatalogue.find(
        (candidate) => candidate.type === 'series' && candidate.title === removed.series_title,
      );
      if (entry) {
        entry.monitored_seasons = (entry.monitored_seasons ?? []).filter(
          (season) => season !== removed.season_number,
        );
      }
    }
    return true;
  }

  async listReleases(
    filters: {
      status?: ReleaseStatus;
      requestId?: string;
    } = {},
  ): Promise<Release[]> {
    const releases = await this.ensureReleases();
    const warningsByRelease = computeMappingOverlapWarnings(releases);
    let result = releases;

    if (filters.status) {
      result = result.filter((release) => release.status === filters.status);
    }
    if (filters.requestId) {
      result = result.filter((release) => release.request_ids.includes(filters.requestId!));
    }

    return result.map((release) =>
      clone({ ...release, warnings: mergeReleaseWarnings(release, warningsByRelease) }),
    );
  }

  async listRequestLogs(
    filters: {
      requestId?: string;
      task?: SyncJobKind;
      service?: LogService;
      component?: LogComponent;
      minLevel?: RequestLogLevel;
    } = {},
  ): Promise<RequestLogEntry[]> {
    const { requestId, task, service, component, minLevel } = filters;

    if (requestId) {
      const logs = await this.ensureRequestLogs(requestId);
      return this.sortedCopy(this.select(logs, service, component, minLevel));
    }

    if (!this.taskLogsCache) {
      this.taskLogsCache = generateMockTaskLogs();
    }

    if (task) {
      return this.sortedCopy(
        this.select(
          this.taskLogsCache.filter((log) => log.metadata?.task === task),
          service,
          component,
          minLevel,
        ),
      );
    }

    const requests = await this.ensureRequests();
    const aggregated: RequestLogEntry[] = [...this.taskLogsCache];
    for (const req of requests) {
      aggregated.push(...(await this.ensureRequestLogs(req.id)));
    }

    return this.sortedCopy(this.select(aggregated, service, component, minLevel));
  }

  private select(
    logs: RequestLogEntry[],
    service: LogService | undefined,
    component: LogComponent | undefined,
    minLevel: RequestLogLevel | undefined,
  ): RequestLogEntry[] {
    let selected = logs;
    if (service) {
      selected = selected.filter((log) => log.metadata?.service === service);
    }
    if (component) {
      selected = selected.filter((log) => log.component === component);
    }
    if (minLevel) {
      // A threshold, matching the backend: warning also means error.
      const floor = LOG_LEVEL_SEVERITY[minLevel];
      selected = selected.filter((log) => LOG_LEVEL_SEVERITY[log.level] >= floor);
    }
    return selected;
  }

  private sortedCopy(logs: RequestLogEntry[]): RequestLogEntry[] {
    const copy = clone(logs) as RequestLogEntry[];
    copy.sort((a, b) => b.occurredAt - a.occurredAt);
    return copy;
  }

  async getRelease(id: string): Promise<Release | null> {
    const releases = await this.ensureReleases();
    const release = releases.find((item) => item.id === id);
    if (!release) return null;
    const warningsByRelease = computeMappingOverlapWarnings(releases);
    return clone({ ...release, warnings: mergeReleaseWarnings(release, warningsByRelease) });
  }

  /** Releases already linked to a request, before a new grab decides their fate. */
  async existingReleasesFor(requestId: string): Promise<Release[]> {
    const releases = await this.ensureReleases();
    return releases
      .filter((release) => release.request_ids.includes(requestId))
      .map((release) => clone(release));
  }

  /**
   * Stand-in for the on-demand refresh. Nothing here can reach an indexer, so the
   * re-grab is simulated once per request - the first refresh swaps a completed
   * release for a fresh torrent, which is what makes the toast reachable without
   * a backend. Every refresh appends the lines the real per-release check writes,
   * so the request's activity view fills as the button is pressed.
   *
   * The releases still in flight are moved too, so the button visibly does
   * something even on a request with nothing finished to replace.
   */
  async refreshRequestReleases(requestId: string): Promise<{
    releases: Release[];
    statuses_updated: number;
    regrabbed: number;
  }> {
    // Slow enough that the button's spinner is visible, the way the real one is
    // while it searches an indexer.
    await new Promise((resolve) => setTimeout(resolve, 600));

    const releases = await this.ensureReleases();
    const linked = releases.filter((release) => release.request_ids.includes(requestId));

    let statusesUpdated = 0;
    for (const release of linked) {
      if (release.status !== 'downloading' && release.status !== 'pending') {
        continue;
      }
      release.progress = Math.min(100, release.progress + MOCK_REFRESH_PROGRESS_STEP);
      if (release.progress >= 100) {
        release.status = 'completed';
        release.download_speed = 0;
        release.completed_date = new Date().toISOString();
      }
      statusesUpdated += 1;
    }

    const regrabbedRelease = this.regrabOne(requestId, linked);
    await this.appendCheckLogs(requestId, linked, regrabbedRelease);

    const warningsByRelease = computeMappingOverlapWarnings(releases);
    return {
      releases: linked.map((release) =>
        clone({ ...release, warnings: mergeReleaseWarnings(release, warningsByRelease) }),
      ),
      statuses_updated: statusesUpdated,
      regrabbed: regrabbedRelease ? 1 : 0,
    };
  }

  /**
   * Hand one completed release a fresh torrent, at most once per request.
   *
   * The real check re-downloads only when the indexer reissued the torrent, which
   * is a decision no mock can make; doing it once keeps the second press honest.
   * The replacement also brings a file the release did not have, which is what the
   * real one reads out of the newer torrent; the one added here is deliberately
   * left unmapped so the warning that asks for a human is reachable too.
   */
  private regrabOne(requestId: string, linked: Release[]): Release | null {
    if (this.regrabbedRequestIds.has(requestId)) {
      return null;
    }

    const completed = linked.find((release) => release.status === 'completed');
    if (!completed) {
      return null;
    }

    this.regrabbedRequestIds.add(requestId);
    completed.status = 'downloading';
    completed.progress = 0;
    completed.download_speed = 0;
    completed.completed_date = null;

    const added: ReleaseFile = {
      id: `${completed.id}-regrab-${completed.files.length + 1}`,
      name: `${completed.name}.REPACK.extra.mkv`,
      size: 512 * 1024 * 1024,
      path: `${completed.name}.REPACK.extra.mkv`,
    };
    completed.files = [...completed.files, added];
    completed.warnings = [
      ...(completed.warnings ?? []).filter((warning) => warning.code !== 'regrab_files_unmapped'),
      {
        code: 'regrab_files_unmapped',
        file_ids: [added.id],
        related_release_ids: [],
        details: { file_ids: [added.id], file_count: 1 },
      },
    ];
    return completed;
  }

  /**
   * The line `ReleaseRegrapper` writes per release it checked, one for each
   * request holding the release - which here is the one being refreshed.
   */
  private async appendCheckLogs(
    requestId: string,
    linked: Release[],
    regrabbedRelease: Release | null,
  ): Promise<void> {
    const logs = await this.ensureRequestLogs(requestId);

    for (const release of linked) {
      const regrabbed = release.id === regrabbedRelease?.id;
      logs.push(
        stampLogEntry({
          id: `${requestId}-check-${release.id}-${Date.now()}`,
          level: 'info',
          message: regrabbed
            ? 'Re-grabbed updated release'
            : 'Release is up to date on its indexer',
          source: 'src.application.use_cases.releases.regrab',
          metadata: {
            service: 'api',
            request_id: requestId,
            release_id: release.id,
            release_name: release.name,
            ...(release.torrent_source ? { indexer: release.torrent_source } : {}),
            info_hash: release.hash,
          },
        }),
      );

      if (regrabbed) {
        logs.push(
          stampLogEntry({
            id: `${requestId}-files-${release.id}-${Date.now()}`,
            level: 'info',
            message: "Recorded the replacement torrent's files",
            source: 'src.application.use_cases.releases.regrab',
            metadata: {
              service: 'api',
              request_id: requestId,
              release_id: release.id,
              file_count: release.files.length,
              added_file_count: 1,
              mapped_file_count: 0,
            },
          }),
        );
      }
    }
  }

  /**
   * Apply a `replace` decision: a release grabbed only for this request is
   * dropped entirely, one shared with other requests only loses this link.
   */
  async replaceExistingReleases(requestId: string, keepReleaseId: string): Promise<void> {
    const releases = await this.ensureReleases();
    for (let index = releases.length - 1; index >= 0; index -= 1) {
      const release = releases[index];
      if (release.id === keepReleaseId || !release.request_ids.includes(requestId)) {
        continue;
      }
      if (release.request_ids.length === 1) {
        releases.splice(index, 1);
      } else {
        release.request_ids = release.request_ids.filter((id) => id !== requestId);
      }
    }
  }

  async addRelease(payload: NewReleasePayload): Promise<Release> {
    const releases = await this.ensureReleases();
    const now = new Date();
    const hashFromMagnet = (() => {
      const match = payload.magnet_link.match(/btih:([^&]+)/i);
      if (match && match[1]) {
        return match[1].toLowerCase();
      }
      return randomId().replace(/-/g, '');
    })();
    const newRelease: Release = {
      id: randomId(),
      name: payload.name ?? `Manual-${now.getTime()}`,
      hash: hashFromMagnet,
      size: 0,
      files: [
        {
          id: randomId(),
          name: 'placeholder.mkv',
          size: 0,
          path: '/downloads/placeholder.mkv',
        },
      ],
      status: 'pending',
      progress: 0,
      download_speed: 0,
      upload_speed: 0,
      seeders: 0,
      leechers: 0,
      ratio: 0,
      added_date: now.toISOString(),
      request_ids: payload.request_ids,
      torrent_source: payload.source ?? 'manual',
      quality: payload.quality ?? 'unknown',
      warnings: [],
      keep_existing_files: Boolean(payload.keep_existing_files),
    };

    releases.unshift(newRelease);
    return clone(newRelease);
  }

  async queueReleaseDownload(payload: QueueDownloadPayload): Promise<Release> {
    const releases = await this.ensureReleases();
    const now = new Date();
    const candidates = this.searchResultsByRequest[payload.requestId] ?? [];
    const candidate = candidates.find((item) => item.release_id === payload.releaseId);

    if (!candidate) {
      throw new Error('release_candidate_not_found');
    }

    const sanitizeName = (name: string) => name.replace(/[^a-z0-9.-]+/gi, '.');
    const normalizedName = sanitizeName(candidate.release_name);
    const fallbackFileName = `${normalizedName || 'downloaded.release'}.mkv`;
    const parseSizeLabel = (label?: string): number => {
      if (!label) return 0;
      const match = label.match(/([0-9]+(?:\.[0-9]+)?)\s*(kb|mb|gb|tb)/i);
      if (!match) return 0;
      const value = Number.parseFloat(match[1]);
      const unit = match[2].toLowerCase();
      const multipliers: Record<string, number> = {
        kb: 1024,
        mb: 1024 ** 2,
        gb: 1024 ** 3,
        tb: 1024 ** 4,
      };
      return Math.floor(value * (multipliers[unit] ?? 1));
    };
    const numericSize = parseSizeLabel(candidate.size);
    const hashFromMagnet = (() => {
      if (candidate.magnet_link) {
        const match = candidate.magnet_link.match(/btih:([^&]+)/i);
        if (match && match[1]) {
          return match[1].toLowerCase();
        }
      }
      return randomId().replace(/-/g, '');
    })();

    const newRelease: Release = {
      id: candidate.release_id || randomId(),
      name: candidate.release_name,
      hash: hashFromMagnet,
      size: numericSize,
      files: [
        {
          id: randomId(),
          name: fallbackFileName,
          size: numericSize,
          path: `/downloads/${fallbackFileName}`,
        },
      ],
      status: 'downloading',
      progress: 1,
      download_speed: 1024 * 1024,
      upload_speed: 0,
      seeders: Math.max(10, Math.floor(Math.random() * 800)),
      leechers: Math.floor(Math.random() * 120),
      ratio: 0,
      added_date: now.toISOString(),
      request_ids: [payload.requestId],
      torrent_source: candidate.source ?? 'manual-search',
      quality: candidate.quality ?? 'unknown',
      info_url: candidate.info_url ?? null,
      published_date: candidate.publish_date ?? null,
      warnings: [],
      keep_existing_files: Boolean(payload.keepExistingFiles),
    };

    releases.unshift(newRelease);
    return clone(newRelease);
  }

  async deleteRelease(id: string): Promise<boolean> {
    const releases = await this.ensureReleases();
    const index = releases.findIndex((item) => item.id === id);
    if (index === -1) {
      return false;
    }
    releases.splice(index, 1);
    return true;
  }

  async pauseRelease(id: string): Promise<boolean> {
    const releases = await this.ensureReleases();
    const release = releases.find((item) => item.id === id);
    if (!release) return false;
    if (release.status === 'completed') return false;
    release.status = 'pending';
    release.progress = Math.min(release.progress, 99);
    release.download_speed = 0;
    return true;
  }

  async resumeRelease(id: string): Promise<boolean> {
    const releases = await this.ensureReleases();
    const release = releases.find((item) => item.id === id);
    if (!release) return false;
    release.status = 'downloading';
    if (release.progress < 5) {
      release.progress = 5;
    }
    release.download_speed = Math.max(release.download_speed, 1024 * 1024);
    return true;
  }

  /** Whether any entry is both ignored and mapped, which the backend refuses with a 400. */
  static hasIgnoredMapping(mappings: UpdateFileMappingPayload[]): boolean {
    return mappings.some((mapping) => mapping.ignored && mapping.request_mapping);
  }

  async updateFileMappings(
    releaseId: string,
    mappings: UpdateFileMappingPayload[],
  ): Promise<boolean> {
    const releases = await this.ensureReleases();
    const release = releases.find((item) => item.id === releaseId);
    if (!release) return false;
    if (!Array.isArray(mappings) || mappings.length === 0) {
      return false;
    }

    let success = true;

    mappings.forEach((mapping) => {
      const file = release.files.find((item) => item.id === mapping.file_id);
      if (!file) {
        success = false;
        return;
      }

      file.ignored = Boolean(mapping.ignored) && !mapping.request_mapping;

      if (mapping.request_mapping) {
        const requestMapping = clone(mapping.request_mapping);
        if (requestMapping.mapping_type === 'movie') {
          file.request_mapping = {
            request_id: requestMapping.request_id,
            request_title: requestMapping.request_title,
            mapping_type: 'movie',
          };
        } else {
          const season =
            typeof requestMapping.season === 'number' && requestMapping.season >= 0
              ? requestMapping.season
              : 1;
          const episode =
            typeof requestMapping.episode === 'number' && requestMapping.episode > 0
              ? requestMapping.episode
              : 1;
          file.request_mapping = {
            request_id: requestMapping.request_id,
            request_title: requestMapping.request_title,
            mapping_type: 'series',
            season,
            episode,
          };
        }
      }
      if (mapping.request_mapping === null) {
        file.request_mapping = undefined;
      }
    });

    return success;
  }

  async suggestedFileMappings(releaseId: string): Promise<ReleaseFileMappingSuggestion[] | null> {
    const releases = await this.ensureReleases();
    if (!releases.some((item) => item.id === releaseId)) {
      return null;
    }

    // Only offer what is not already settled, as the server does.
    const release = releases.find((item) => item.id === releaseId);
    const suggestions = (await getMockMappingSuggestions(releaseId)) ?? [];
    return suggestions.filter((suggestion) => {
      const file = release?.files.find((item) => item.id === suggestion.file_id);
      return !file?.request_mapping && !file?.ignored;
    });
  }

  findSearchResult(releaseId: string): ReleaseSearchResult | null {
    const result = this.searchResultsById.get(releaseId);
    return result ? clone(result) : null;
  }

  /**
   * `merge` keeps earlier results grabbable: the UI searches one indexer at a
   * time, and each answer must add to what the request can download rather
   * than replace it.
   */
  async searchReleaseCandidates(
    query: string,
    requestId?: string,
    { merge = false }: { merge?: boolean } = {},
  ): Promise<ReleaseSearchResult[]> {
    const results = await searchMockReleaseSources(query, requestId);
    const clonedResults = results.map((result) => clone(result));
    for (const result of results) {
      this.searchResultsById.set(result.release_id, clone(result));
    }

    if (requestId) {
      const kept = merge
        ? (this.searchResultsByRequest[requestId] ?? []).filter(
            (item) => !clonedResults.some((result) => result.release_id === item.release_id),
          )
        : [];
      this.searchResultsByRequest[requestId] = [...kept, ...clonedResults].map((item) =>
        clone(item),
      );
    }

    return clonedResults;
  }

  /**
   * Mirrors the backend: a task already queued absorbs an equivalent request,
   * and jobs keep the order the caller asked for.
   */
  async enqueueSyncJob(
    payload: EnqueueSyncJobPayload,
  ): Promise<{ jobs: SyncJob[]; created: number }> {
    this.advanceSyncJobs();

    const jobs: SyncJob[] = [];
    let created = 0;

    for (const kind of payload.kinds) {
      const pending = this.syncJobs.find((job) => job.status === 'queued' && job.kind === kind);
      if (pending) {
        jobs.push(clone(pending));
        continue;
      }

      const job: SyncJob = {
        id: randomId(),
        kind,
        status: 'queued',
        trigger: payload.trigger,
        queued_at: new Date().toISOString(),
        started_at: null,
        finished_at: null,
        duration_ms: null,
        error: null,
        result: null,
      };
      this.syncJobs.unshift(job);
      jobs.push(clone(job));
      created += 1;
    }

    return { jobs, created };
  }

  async listSyncJobs(limit = 20): Promise<SyncJob[]> {
    this.advanceSyncJobs();
    return this.syncJobs.slice(0, limit).map((job) => clone(job));
  }

  async getSyncJob(id: string): Promise<SyncJob | null> {
    this.advanceSyncJobs();
    const job = this.syncJobs.find((candidate) => candidate.id === id);
    return job ? clone(job) : null;
  }

  /** Pretends the scheduler has been running each task on its interval. */
  async listScheduledTasks(): Promise<ScheduledTask[]> {
    const now = Date.now();

    return MOCK_TASK_ORDER.map((kind) => {
      const interval = MOCK_TASK_INTERVALS[kind];
      // Place the last run partway through the interval so "next execution"
      // always reads as a plausible future time.
      const lastExecution = new Date(now - interval * 1_000 * 0.4);

      return {
        kind,
        interval_seconds: interval,
        last_execution: lastExecution.toISOString(),
        last_duration_ms: 200 + MOCK_TASK_ORDER.indexOf(kind) * 350,
        last_status: 'completed',
        last_error: null,
        next_execution: new Date(lastExecution.getTime() + interval * 1_000).toISOString(),
      } satisfies ScheduledTask;
    });
  }

  async listIndexers(): Promise<Indexer[]> {
    return this.ensureIndexers().map((indexer) => clone(indexer));
  }

  /** Prowlarr paginates its history server-side, so the page is sliced here. */
  async listIndexerHistory(filters: {
    page: number;
    perPage: number;
    indexerId?: number;
    eventType?: IndexerEventType;
  }): Promise<{ history: IndexerHistoryEntry[]; total: number }> {
    if (this.indexerHistoryCache === null) {
      this.indexerHistoryCache = generateMockIndexerHistory();
    }

    const matches = this.indexerHistoryCache.filter(
      (entry) =>
        (filters.indexerId === undefined || entry.indexer_id === filters.indexerId) &&
        (filters.eventType === undefined || entry.event_type === filters.eventType),
    );

    const start = (filters.page - 1) * filters.perPage;
    return {
      history: matches.slice(start, start + filters.perPage).map((entry) => clone(entry)),
      total: matches.length,
    };
  }

  /**
   * Runs a mock test, mirroring the real effect of a passing one: Prowlarr
   * clears its back-off, so the indexer stops being blocked.
   */
  async testIndexer(id: number): Promise<IndexerTestResult | null> {
    const indexer = this.ensureIndexers().find((candidate) => candidate.id === id);
    if (!indexer) {
      return null;
    }
    return this.runIndexerTest(indexer);
  }

  /** Prowlarr only tests indexers that are switched on. */
  async testAllIndexers(): Promise<IndexerTestResult[]> {
    return this.ensureIndexers()
      .filter((indexer) => indexer.enabled)
      .map((indexer) => this.runIndexerTest(indexer));
  }

  private runIndexerTest(indexer: Indexer): IndexerTestResult {
    if (MOCK_FAILING_INDEXER_IDS.has(indexer.id)) {
      return {
        indexer_id: indexer.id,
        name: indexer.name,
        success: false,
        errors: ['Unable to connect to indexer'],
      };
    }

    indexer.disabled_till = null;
    indexer.most_recent_failure = null;
    indexer.initial_failure = null;
    indexer.health = indexer.enabled ? 'healthy' : 'disabled';

    return { indexer_id: indexer.id, name: indexer.name, success: true, errors: [] };
  }

  private ensureIndexers(): Indexer[] {
    if (this.indexersCache === null) {
      this.indexersCache = MOCK_INDEXERS.map((indexer) => clone(indexer));
    }
    return this.indexersCache;
  }

  /** A null type searches both kinds, as the real endpoint does. */
  async searchDiscoverMedia(
    query: string,
    type: MediaType | null,
    language?: string | null,
  ): Promise<MediaSearchResult[]> {
    const term = query.trim().toLowerCase();
    if (!term) {
      return [];
    }

    const requests = await this.ensureRequests();
    return this.discoverCatalogue
      .filter((entry) => type === null || entry.type === type)
      .map((entry) => ({ entry, localized: localizeEntry(entry, language) }))
      .filter(
        ({ entry, localized }) =>
          entry.title.toLowerCase().includes(term) || localized.title.toLowerCase().includes(term),
      )
      .map(({ entry, localized }) => {
        const related = this.requestsForEntry(requests, entry);
        const seasons = related
          .map((request) => (request.type === 'series' ? request.season_number : null))
          .filter((season): season is number => season !== null)
          .sort((a, b) => a - b);

        return {
          type: entry.type,
          provider_id: entry.provider_id,
          title: localized.title,
          year: entry.year,
          overview: localized.overview,
          poster_url: entry.poster_url,
          in_library: entry.library_id !== undefined,
          library_id: entry.library_id ?? null,
          requested_seasons: seasons,
          request_id: entry.type === 'movie' ? (related[0]?.id ?? null) : null,
          request_status: entry.type === 'movie' ? (related[0]?.status ?? null) : null,
        } satisfies MediaSearchResult;
      })
      .sort((a, b) => titleScore(a.title, term) - titleScore(b.title, term));
  }

  async listDiscoverSeasons(tvdbId: number): Promise<SeriesSeasonsResponse | null> {
    const entry = this.discoverCatalogue.find(
      (candidate) => candidate.type === 'series' && candidate.provider_id === tvdbId,
    );
    if (!entry) {
      return null;
    }
    const response = await this.describeSeasons(entry);
    if (!response.in_library) {
      return response;
    }
    // Only this list counts the episodes, and only for a series in the library.
    return {
      ...response,
      seasons: response.seasons.map((season) => ({
        ...season,
        aired: 8,
        with_files: season.downloaded ? 8 : 0,
      })),
    };
  }

  /**
   * The episodes of the season a request covers, made up from its episode count.
   *
   * Air dates are laid out weekly so that the last two of any season are still
   * to come, and every fourth aired episode is left without a file: between
   * them the three states a row can be in all show up on one page.
   */
  async listRequestEpisodes(requestId: string): Promise<SeasonEpisodesResponse | null> {
    const request = await this.getRequest(requestId);
    if (!request || request.type !== 'series') {
      return null;
    }

    const total = Math.max(0, request.total_episodes);
    const week = 7 * 24 * 60 * 60 * 1000;
    const now = Date.now();

    return {
      season_number: request.season_number,
      episodes: Array.from({ length: total }, (_, index) => {
        const number = index + 1;
        const airDate = new Date(now - (total - 2 - number) * week);
        const aired = airDate.getTime() <= now;
        const hasFile = aired && number % 4 !== 0;
        return {
          episode_number: number,
          title: `Episode ${number}`,
          status: hasFile ? 'downloaded' : aired ? 'missing' : 'unaired',
          air_date: airDate.toISOString(),
          // Around 2 GB an episode, varied a little so the column is not a
          // stack of identical numbers.
          file_size: hasFile ? 1_900_000_000 + number * 37_000_000 : null,
        };
      }),
    };
  }

  /** The seasons of the series a request belongs to, for managing the selection. */
  async listRequestSeasons(requestId: string): Promise<SeriesSeasonsResponse | null> {
    const entry = await this.entryForRequest(requestId);
    return entry ? await this.describeRequestSeasons(entry) : null;
  }

  /**
   * Brings the monitoring of a series in line with the selection. The selection
   * is Sonarr's monitoring, so the difference is taken against the seasons
   * monitored now rather than against the requests: a season already monitored
   * keeps whatever request state it had, and one left out is unmonitored with
   * its request removed.
   */
  async updateRequestSeasons(
    requestId: string,
    payload: { season_numbers: number[]; monitor_new_seasons?: boolean },
  ): Promise<SeriesSeasonsResponse | null> {
    const entry = await this.entryForRequest(requestId);
    if (!entry) {
      return null;
    }

    const desired = [...new Set(payload.season_numbers)].filter((season) => season > 0);
    const known = entry.seasons ?? [];
    if (known.length > 0 && desired.some((season) => !known.includes(season))) {
      throw new Error('invalid_season_selection');
    }

    const monitoredNow = (entry.monitored_seasons ?? []).filter((season) => season > 0);
    const added = desired.filter((season) => !monitoredNow.includes(season));
    const removed = monitoredNow.filter((season) => !desired.includes(season));

    const requests = await this.ensureRequests();
    const related = this.requestsForEntry(requests, entry).filter(
      (request) => request.type === 'series',
    );

    for (const request of related) {
      const season = (request as { season_number: number }).season_number;
      if (removed.includes(season)) {
        await this.deleteRequest(request.id);
      }
    }

    // A dropped season with no request of its own still has to come off the
    // monitored list, which only the request deletion above would have done.
    entry.monitored_seasons = (entry.monitored_seasons ?? []).filter(
      (season) => !removed.includes(season),
    );

    for (const season of added) {
      await this.addDiscoverRequest({
        type: 'series',
        provider_id: entry.provider_id,
        // A series being managed is in the library already, so Sonarr owns its
        // path; the add ignores the one sent for it and only needs it valid.
        root_folder_path: DISCOVER_ROOT_FOLDERS.series[0]?.path ?? '',
        season_numbers: [season],
      });
    }

    entry.monitor_new_seasons = payload.monitor_new_seasons ?? false;
    // Described from the series rather than the request, which may be one of
    // the rows just deleted - as it is whenever its own season was dropped.
    return await this.describeRequestSeasons(entry);
  }

  /** The seasons as the request-scoped endpoint reports them, without a TVDB id. */
  private async describeRequestSeasons(
    entry: DiscoverCatalogueEntry,
  ): Promise<SeriesSeasonsResponse> {
    return { ...(await this.describeSeasons(entry)), tvdb_id: null };
  }

  private async describeSeasons(entry: DiscoverCatalogueEntry): Promise<SeriesSeasonsResponse> {
    const requests = await this.ensureRequests();
    const requestBySeason = new Map(
      this.requestsForEntry(requests, entry)
        .filter((request) => request.type === 'series')
        .map((request) => [(request as { season_number: number }).season_number, request.id]),
    );

    return {
      tvdb_id: entry.provider_id,
      in_library: entry.library_id !== undefined,
      library_id: entry.library_id ?? null,
      monitor_new_seasons: entry.monitor_new_seasons ?? false,
      seasons: (entry.seasons ?? []).map(
        (seasonNumber) =>
          ({
            season_number: seasonNumber,
            monitored: (entry.monitored_seasons ?? []).includes(seasonNumber),
            requested: requestBySeason.has(seasonNumber),
            downloaded: (entry.downloaded_seasons ?? []).includes(seasonNumber),
            request_id: requestBySeason.get(seasonNumber) ?? null,
          }) satisfies SeasonOption,
      ),
    };
  }

  /**
   * The series a request belongs to, or nothing when the request is a movie or
   * the catalogue has no series under that title.
   */
  private async entryForRequest(requestId: string): Promise<DiscoverCatalogueEntry | null> {
    const requests = await this.ensureRequests();
    const request = requests.find((candidate) => candidate.id === requestId);
    if (!request || request.type !== 'series') {
      return null;
    }
    return (
      this.discoverCatalogue.find(
        (candidate) => candidate.type === 'series' && candidate.title === request.series_title,
      ) ?? null
    );
  }

  private libraryKey(request: MediaRequest): string | null {
    const id = request.type === 'series' ? request.sonarr_series_id : request.radarr_movie_id;
    return id === null || id === undefined ? null : `${request.type}:${id}`;
  }

  private describeLibraryFolder(request: MediaRequest, key: string): LibraryFolder {
    const root = this.libraryFolders[key] ?? DISCOVER_ROOT_FOLDERS[request.type][0].path;
    const name = request.type === 'series' ? request.series_title : request.title;
    return {
      type: request.type,
      root_folder_path: root,
      path: `${root}/${name} (${request.type === 'series' ? request.series_year : request.year})`,
    };
  }

  /** Where a request's series or movie lives; null when it is not in the library. */
  async getLibraryFolder(requestId: string): Promise<LibraryFolder | null> {
    const request = await this.getRequest(requestId);
    const key = request ? this.libraryKey(request) : null;
    return request && key ? this.describeLibraryFolder(request, key) : null;
  }

  /**
   * Moves a request's series or movie to another root folder. A series moves as
   * a whole, so every season's request reports the new folder afterwards.
   */
  async moveLibraryFolder(
    requestId: string,
    rootFolderPath: string,
  ): Promise<LibraryFolder | null> {
    const request = await this.getRequest(requestId);
    const key = request ? this.libraryKey(request) : null;
    if (!request || !key) {
      return null;
    }
    if (!DISCOVER_ROOT_FOLDERS[request.type].some((folder) => folder.path === rootFolderPath)) {
      throw new Error('invalid_root_folder');
    }
    this.libraryFolders[key] = rootFolderPath;
    return this.describeLibraryFolder(request, key);
  }

  async listDiscoverRootFolders(type: MediaType): Promise<RootFolder[]> {
    return DISCOVER_ROOT_FOLDERS[type].map((folder) => clone(folder));
  }

  /**
   * Adds the picked media and returns the resulting requests, mirroring the real
   * endpoint: the rows exist by the time this resolves, and media already in the
   * library is monitored rather than re-added.
   */
  async addDiscoverRequest(payload: {
    type: MediaType;
    provider_id: number;
    root_folder_path: string;
    season_numbers?: number[];
    monitor_new_seasons?: boolean;
  }): Promise<MediaRequest[]> {
    const entry = this.discoverCatalogue.find(
      (candidate) =>
        candidate.type === payload.type && candidate.provider_id === payload.provider_id,
    );
    if (!entry) {
      throw new Error('media_not_found');
    }

    const alreadyInLibrary = entry.library_id !== undefined;
    if (!alreadyInLibrary) {
      const folders = DISCOVER_ROOT_FOLDERS[payload.type];
      if (!folders.some((folder) => folder.path === payload.root_folder_path)) {
        throw new Error('invalid_root_folder');
      }
      entry.library_id = 900 + this.discoverCatalogue.indexOf(entry);
    }

    if (payload.type === 'movie') {
      if (payload.season_numbers?.length) {
        throw new Error('invalid_season_selection');
      }
      const requests = await this.ensureRequests();
      const existing = this.requestsForEntry(requests, entry)[0];
      if (existing) {
        return [clone(existing)];
      }
      const created = await this.createRequest({
        type: 'movie',
        title: entry.title,
        year: entry.year,
        overview: entry.overview,
        poster_url: entry.poster_url ?? undefined,
        runtime: 120,
        imdb_id: `tt${entry.provider_id}`,
      });
      return [created];
    }

    const seasons = [...new Set(payload.season_numbers ?? [])].sort((a, b) => a - b);
    // An added series takes an empty selection as a request for nothing, which
    // is how one Sonarr already covers in full still gets its new-seasons flag
    // set. Adding the series itself needs a season to monitor.
    if (seasons.length === 0 && !alreadyInLibrary) {
      throw new Error('invalid_season_selection');
    }
    const known = entry.seasons ?? [];
    if (known.length > 0 && seasons.some((season) => !known.includes(season))) {
      throw new Error('invalid_season_selection');
    }

    entry.monitored_seasons = [...new Set([...(entry.monitored_seasons ?? []), ...seasons])];
    if (payload.monitor_new_seasons !== undefined) {
      entry.monitor_new_seasons = payload.monitor_new_seasons;
    }

    const created: MediaRequest[] = [];
    for (const seasonNumber of seasons) {
      const requests = await this.ensureRequests();
      const existing = this.requestsForEntry(requests, entry).find(
        (request) => request.type === 'series' && request.season_number === seasonNumber,
      );
      created.push(
        existing
          ? clone(existing)
          : await this.createRequest({
              type: 'series',
              title:
                seasonNumber <= 0
                  ? `${entry.title} - Specials`
                  : `${entry.title} - Season ${seasonNumber}`,
              year: entry.year,
              overview: entry.overview,
              poster_url: entry.poster_url ?? undefined,
              season_number: seasonNumber,
              total_episodes: 10,
              series_title: entry.title,
              series_year: entry.year,
              imdb_id: `tt${entry.provider_id}`,
            }),
      );
    }
    return created;
  }

  /**
   * The real backend joins requests to media on the Sonarr/Radarr id; the mock
   * data carries no such ids, so the title stands in for one.
   */
  private requestsForEntry(
    requests: MediaRequest[],
    entry: DiscoverCatalogueEntry,
  ): MediaRequest[] {
    return requests.filter((request) =>
      request.type === 'series'
        ? entry.type === 'series' && request.series_title === entry.title
        : entry.type === 'movie' && request.title === entry.title,
    );
  }

  /** Moves jobs through queued → running → completed based on elapsed time. */
  private advanceSyncJobs(): void {
    const now = Date.now();

    for (const job of this.syncJobs) {
      const queuedAt = new Date(job.queued_at).getTime();

      if (job.status === 'queued' && now - queuedAt >= MOCK_JOB_QUEUED_MS) {
        job.status = 'running';
        job.started_at = new Date(queuedAt + MOCK_JOB_QUEUED_MS).toISOString();
      }

      if (job.status === 'running') {
        const startedAt = new Date(job.started_at ?? job.queued_at).getTime();
        if (now - startedAt >= MOCK_JOB_RUNNING_MS) {
          job.status = 'completed';
          job.finished_at = new Date(startedAt + MOCK_JOB_RUNNING_MS).toISOString();
          job.duration_ms = MOCK_JOB_RUNNING_MS;
          job.result = MOCK_TASK_RESULTS[job.kind];
        }
      }
    }
  }
}

export const mockStore = new MockStore();
