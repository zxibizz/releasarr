# Integrations

Every external service the backend talks to, what it asks for, and how it behaves when
unconfigured. Adapters live in `src/infrastructure/<service>/`; the ports they implement are in
`src/application/interfaces/`.

## At a glance

| Service | Setting | Default | API path appended | Unconfigured |
| --- | --- | --- | --- | --- |
| Sonarr | `RELEASARR_SONARR_URL` | `http://localhost:8989` | `/api/v3` | Client exists, errors on first call |
| Radarr | `RELEASARR_RADARR_URL` | `http://localhost:7878` | `/api/v3` | Client exists, errors on first call |
| Prowlarr | `RELEASARR_PROWLARR_URL` | *(empty)* | `/api/v1` | reports `is_configured = False`; the indexer endpoints and release search raise |
| qBittorrent | `RELEASARR_QBITTORRENT_URL` | *(empty)* | `/api/v2` | reports `is_configured = False`; the release operations raise, the scheduler's steps skip |
| TVDB | `RELEASARR_TVDB_BASE_URL` | `https://api4.thetvdb.com/v4` | none | reports `is_configured = False`; use cases degrade |
| TMDB | `RELEASARR_TMDB_BASE_URL` | `https://api.themoviedb.org/3` | none | reports `is_configured = False`; use cases degrade |

**The \*arr and qBittorrent URLs are the app's own address**, URL base included, the way every
other \*arr client takes them. Each client passes its setting through
`api_base_url()` (`src/infrastructure/http/base.py`), which appends the API path unless the URL
already ends in it — so a value from an older configuration, suffix and all, still works. TVDB and
TMDB are not \*arr apps and their base URLs are used verbatim.

Degradation is decided once, in `src/core/container.py`, not at the call site. This is why the
app boots with nothing configured.

Where a provider is optional per deployment the port itself says so: `IndexerDirectory`,
`TvdbService`, `TmdbService`, `ReleaseSearchService`, `ReleaseDownloadService` and
`ReleaseLifecycleService` each declare `is_configured`, and the adapter answers from the
settings it was built with, so a caller branches on a value instead of on an absent object.

Nothing stands in for a provider that is missing. A stub cannot download, and one that
answered successfully made a misconfigured deployment look like a working one, so a public
endpoint reports the missing configuration instead and a background step skips its work.
What counts as configured differs per service: Prowlarr needs both URL and key; TVDB and TMDB
need only the key, since their base URLs always have a default; qBittorrent needs URL,
username and password.

## The shared HTTP client

`src/infrastructure/http/base.py` backs Sonarr, Radarr, Prowlarr, and TMDB. Not qBittorrent
(session cookies, own retry logic) and not TVDB (bearer token flow via `httpx.Auth`).

| Behaviour | Value |
| --- | --- |
| Default timeout | 15s |
| Attempts | 3 (2 retries) |
| Backoff | `0.2 * 2^attempt` seconds |
| Retried on | Transport errors, and status `429`, `500`, `502`, `503`, `504` |
| Failure | `HttpClientError`, mapped to HTTP 502 by `DOMAIN_ERROR_MAP` |

Every client takes a `transport` parameter so tests can inject `httpx.MockTransport`. Keep it
when adding one.

## Sonarr

`SonarrHttpClient` implements `SonarrService`. Auth is `X-Api-Key` on every request; an empty
key raises `HttpClientError` at call time with the name of the env var to set.

| Method | Path | Used for |
| --- | --- | --- |
| GET | `/series` | The whole library, with per-season counts and monitoring, for `sonarr_sync` |
| GET | `/series/{id}` | Series details for the add-request flow |
| GET | `/series/lookup` | Search (`term=…`) and TVDB lookup (`term=tvdb:{id}`) |
| POST | `/series` | Add a series |
| PUT | `/series/{id}` | Apply season monitoring |
| GET | `/episode` | Episodes for a series, with files |
| GET | `/history/series` | Past imports (`eventType=3`), to recognise a file imported before releasarr recorded it |
| DELETE | `/series/{id}` | Delete a series nothing is wanted from |
| PUT | `/series/editor` | Move a series to another root folder (`moveFiles: true`) |
| GET | `/rootfolder`, `/qualityprofile` | Library folders and profiles for the add flow |
| POST | `/manualimport` | Import preview, to validate before committing |
| GET | `/parse` | Quality and languages from the release name, for a file the preview refuses for its name |
| POST | `/command` | Queue the `ManualImport` command (`importMode: copy`) |
| GET | `/command/{id}` | Poll that command |

Things that will surprise you:

- **The import preview refuses a file whose name holds no episode Sonarr can read**
  (`Koori_no_Jouheki_2_[09].mkv`), with a 500 `Unable to parse episode info from path`, even
  though releasarr hands it the episode ids. One such file fails the whole batch. The
  `ManualImport` command has no such check and imports onto the episodes it is given, so the
  client previews the files one by one, and for a refused file takes quality and languages from
  `/parse` of the release name instead (Unknown quality if that reads nothing too).
- **`/series` is the sync's only read**, and it is not paginated. The wanted list is not
  consulted at all: a season with every aired episode filed is absent from it, and releasarr
  still wants a request for it. The sweep adopts every monitored season, refreshes the rows it
  already has, and deletes the rows whose season or series is no longer monitored or no longer
  there. An empty answer prunes nothing — that reading is a restarting Sonarr, not a wiped
  library.
- **`wait_for_series_episodes`** polls `/series/{id}` every second for up to 30s after an add,
  because Sonarr both populates episodes and settles monitoring asynchronously. It returns once
  the requested seasons report episodes *and* `addOptions` has gone from the payload — Sonarr
  clears those last, after the post-add pass has rewritten season and episode monitoring, so
  anything read or written before that is overwritten seconds later. A timeout is *not* an
  error — it returns whatever it last read, so the caller must cope with an incomplete season
  list and with `has_add_options` still set.
- **`_await_command`** polls for up to 300s and treats a timeout as success. A slow Sonarr
  therefore looks like a successful import.
- **`manual_import` swallows HTTP errors and returns `False`.** The export use case turns that
  into a raised `RuntimeError`, which is what increments `export_failures_count`.
- **Adding a series posts the lookup payload back verbatim**, with
  `searchForMissingEpisodes: false` — Releasarr grabs releases itself and must not have Sonarr
  racing it.
- **The add names no monitoring strategy, and that is deliberate.** Sonarr applies the
  `seasons` flags of the same payload only when `addOptions.monitor` is left out; naming one
  replaces them wholesale, and `all` — the reading that sounds right for "monitor the episodes
  of these seasons" — marks every season monitored once the series is scanned (the post-add
  pass runs `SetEpisodeMonitoredStatus` with the strategy, and every season holding a monitored
  episode is flagged monitored). Both `IgnoreEpisodes*` flags are sent as `false` because they
  default to `on`, and either one on leaves the flagged seasons' episodes unmonitored, so they
  stay out of Sonarr's wanted list and out of our own sync.
- **The add is checked afterwards rather than trusted.** What Sonarr ends up monitoring is its
  own decision, taken after the scan that follows the add, and a season selection it does not
  apply is invisible until the next sync adopts every monitored season it finds as a request of
  its own. `AddMediaRequestUseCase._confine_to_requested_seasons` reads the settled series back
  and unmonitors anything outside the request, logging a warning when it has to. Only a series
  just added is corrected this way: nothing else can have monitored those seasons a moment ago,
  so nothing of the user's is taken away.
- **`apply_season_monitoring` is additive and safe**: monitor wins over unmonitor, seasons not
  mentioned keep their current flag.
- **`delete_series` is asked for only after reading the series back and finding it empty**: no
  season monitored, no future-seasons flag, no episode file, and no request of ours still naming
  it. It never asks Sonarr to delete files, and Sonarr answers a delete with an empty 200, which
  is why it goes through `request_no_content` rather than the JSON helper.
- Lookup results for series already in the library carry a non-zero `id`; absent ones report
  `id: 0`. That is how the discover flow knows what is already in Sonarr.
- The manual-import preview sends `quality: {quality: {id: 0}}` and `languages: []` so Sonarr
  infers both from the filename rather than accepting a guess.

## Radarr

`RadarrHttpClient` implements `RadarrService`. Same `X-Api-Key` auth, same retry, command
polling, and error-swallowing behaviour as Sonarr.

| Method | Path | Used for |
| --- | --- | --- |
| GET | `/movie` | The whole library, with `hasFile` and `monitored`, for `radarr_sync` |
| GET | `/movie/{id}` | Movie details for the add-request flow |
| GET | `/history/movie` | Past imports (`eventType=3`), to recognise a file imported before releasarr recorded it |
| GET | `/movie/lookup` | Search and TMDB lookup (`term=tmdb:{id}`) |
| POST | `/movie` | Add a movie |
| PUT | `/movie/{id}` | Set `monitored` |
| DELETE | `/movie/{id}` | Delete a movie nothing is wanted from |
| PUT | `/movie/editor` | Move a movie to another root folder (`moveFiles: true`) |
| GET | `/rootfolder`, `/qualityprofile` | Add flow |
| POST | `/manualimport`, `/command`, GET `/command/{id}` | Import and poll |

Radarr-specific:

- **`minimumAvailability: "released"`** on add. The sync no longer reads the wanted list, so
  this only governs when Radarr itself starts searching; anything stricter would leave a movie
  Radarr monitors — and releasarr tracks — out of Radarr's own queue.
- `addOptions.searchForMovie: false`, for the same reason as Sonarr.
- `set_movie_monitored` no-ops when the flag already matches.
- **`delete_movie`** is the counterpart of Sonarr's `delete_series`, asked for on the same
  reading: a movie with no file of its own and no request of ours left. Files are never deleted.

## Prowlarr

`ProwlarrReleaseSearchService` implements `ReleaseSearchService`. Auth is `X-Api-Key`. Timeout
is `RELEASARR_PROWLARR_TIMEOUT`, default 20s — longer than the shared default because an
indexer sweep is slow.

| Method | Path | Used for |
| --- | --- | --- |
| GET | `/search` | `query`, `type=search`, plus one `categories` param per configured category |
| GET | *(absolute URL)* | `fetch_torrent()` against a result's `downloadUrl`, only on the configured origin |

Result mapping, which is where the field names stop matching:

| Prowlarr | Record |
| --- | --- |
| `guid` | `release_id` — and later the `releases.id` primary key |
| `title` | `release_name` |
| `magnetUrl` / `downloadUrl` | `magnet_link` / `torrent_file_url` |
| `infoUrl` | `info_url` |
| `indexer` | `source` |
| `publishDate` | `publish_date` (`Z` normalized to `+00:00`) |

A result is **dropped** if it has no `title` or `guid`, or if it has neither a magnet nor a
download URL — there would be nothing to grab. Results are sorted by seeders descending, then
name.

`ReleaseSearchResultRecord.query` is the one field that is not Prowlarr's: it is the query the
search was made with, carried on every result so a grab can record what found the release.

**Prowlarr's links never leave the server.** Prowlarr answers a search with `downloadUrl` — and,
for some indexers, `magnetUrl` — pointing back at itself, `apikey=` in the query string. Both are
kept on the record for the server's own use; what the API returns is `torrent_file_url` as a path
to `GET /releases/search/torrent?release_id=…`, which resolves the result from the cache below and
fetches the file through `fetch_torrent()`, and `magnet_link` only when it is a `magnet:` URI.
`fetch_torrent()` refuses any link whose scheme, host, port or URL base differs from
`RELEASARR_PROWLARR_URL`, since the client would send its `X-Api-Key` there too: Prowlarr builds
the links from the address it was asked on, so a search made here always matches. Its errors
(`TorrentFetchError`, 502 `torrent_fetch_failed`) name the status code, never the link, and the
logging patcher masks credentials in structured fields as well as in the message.

Three behaviours worth knowing:

- **Results are cached in memory** by `release_id` on every successful search, and
  `resolve(release_id)` reads only that cache. `QueueReleaseDownloadUseCase` relies on this to
  turn the id the UI posted back into a grabbable result, which means **a grab must follow a
  search in the same process lifetime.** A restart between the two loses the result.
- **Magnet vs torrent file:** the grab prefers `torrent_file_url`, fetches it, and parses the
  torrent to get the info hash *and the file list*. Only if that fails does it fall back to the
  magnet — and a magnet carries no file list, so the mapping UI comes up empty. See
  [`file-mapping.md`](file-mapping.md). Both go through `fetch_download()`, because either can be a
  Prowlarr link: Prowlarr answers one leading to a magnet with a redirect to it (read off the
  `Location`, redirects are not followed) and one leading to a file with the file. What it yields is
  checked before qBittorrent is asked: the release row is keyed by the magnet's info hash, and a
  grab failing after the add would leave a torrent in the client that no release knows about. A
  result yielding neither is refused with `release_download_failed` and nothing is queued.
- **"All indexers unavailable" is not an error, unless the search was scoped to one indexer.**
  On a 400, the body is checked for `"all selected indexers"`. Unscoped (`indexer_id=None`),
  that matches and an empty result set is returned instead of raising. Scoped to a single
  indexer, the same message means that indexer is down, and `search()` raises
  `ReleaseSearchUnavailableError` instead. Any other 400 propagates as `HttpClientError`.

### Searching indexers one at a time

`SearchReleaseSourcesUseCase` does not make Prowlarr's own aggregate `/search` call. Instead it
calls `ProwlarrIndexerDirectory.list_indexers()`, keeps the ones that are `enabled` and
`supports_search`, and fans out one `search(query, indexer_id=...)` per indexer under an
`asyncio.Semaphore`. This exists because Prowlarr's own sweep serializes on whichever indexer
answers last, so one dead indexer stalls (and, with the shared HTTP client's retries, re-stalls)
every search. Each indexer instead gets its own timeout and retry budget:

| Setting | Default | Env var |
| --- | --- | --- |
| Per-indexer timeout | `40.0`s | `RELEASARR_PROWLARR_SEARCH_TIMEOUT` |
| Retries per indexer | `1` | `RELEASARR_PROWLARR_SEARCH_RETRIES` |
| Concurrent indexers | `5` | `RELEASARR_PROWLARR_SEARCH_CONCURRENCY` |
| Whole fan-out deadline | `50.0`s | not configurable |

Retries live in the use case, not `BaseHttpClient`: `ProwlarrReleaseSearchService.search()` calls
`BaseHttpClient.request(..., retries=0)`, so a use-case-level retry never becomes a
client-level retry on top of it. Results from every indexer that answered are merged and
re-sorted by seeders. A timeout is not retried, since Prowlarr is still working on the first
attempt; a `ReleaseSearchUnavailableError` is. Indexers that time out or exhaust their retries are reported back as `failed_indexers` on `ReleaseSearchResponse`
rather than failing the whole search.

The fan-out as a whole ends 50s after the indexers start being queried (`list_indexers()` is not
counted). Waiting for a concurrency slot counts against it, and each attempt, retries included,
gets the per-indexer timeout or the time left, whichever is shorter; with under 1s left no attempt
starts. An indexer cut off this way is in `failed_indexers` with `search deadline reached` (or its
last error, if only the retry was skipped). `list_indexers()` itself failing (Prowlarr unreachable)
still fails the request with a 502 — there is no per-indexer list to fall back to.

The UI does not wait for that merged answer. It asks `GET /releases/search/indexers`
(`ListSearchIndexersUseCase`, the same enabled-and-searchable filter) for the list, then calls
`GET /releases/search?indexer_id=...` once per indexer and shows each one's results as they
arrive. Scoped like that, nothing else waits on the answer, so the search gets
`RELEASARR_PROWLARR_INDEXER_SEARCH_TIMEOUT` (`45.0`s, under nginx's 60s proxy timeout) instead
of the fan-out's: some indexers are slow on every query — Prowlarr's Anidub opens each result's
page in turn, two seconds apart, about 30s a search. As in the fan-out, a timeout is not retried
and errors are. The deadline is passed down as
`search(..., timeout_seconds=...)`, because the client's own `RELEASARR_PROWLARR_TIMEOUT` would
otherwise cut it short.

An indexer Prowlarr is currently backing off (`derive_health(...) is IndexerHealth.BLOCKED`,
i.e. `disabled_till` in the future) is reported as failed **without being queried at all** —
Prowlarr would refuse it anyway, so attempting it would only spend the timeout budget. A
`DEGRADED` indexer (past failures, not currently backed off) is still attempted.

When Prowlarr is not configured, the use case raises `ProwlarrNotConfiguredError` (503). There is
no stand-in search service to answer instead, and an empty result set would read as "no results"
rather than "no Prowlarr".

A completed search logs `Release search completed` with the query, the result count, and how many
indexers were searched and failed, bound with `request_id=` when the search was run from a
request — that binding is what puts the line on the request's `/logs` activity view. The
per-indexer lines (`Skipping indexer blocked by Prowlarr`, `Indexer search failed`) carry the same
binding, so a partial failure is visible there too.

`ReleaseRegrapper` (`application/use_cases/releases/regrab.py`, driven by both
`RegrabOutdatedReleasesUseCase` and the on-demand refresh) scopes the same way: it maps a
release's stored `torrent_source` (the indexer name Prowlarr reported at grab time) back to an
indexer id via `list_indexers()`, and searches only that indexer instead of sweeping all of
them. An unknown name, or a directory that cannot be read, means the check is skipped with a
warning bound to the release's requests — not widened to the unscoped sweep, which would put the
query to every tracker at once and is what the sweep's pacing exists to avoid. Nothing is
written about it either way: no answer was received, so there is nothing to warn a user about.
If that search raises `ReleaseSearchUnavailableError` (the indexer is
banned or not responding), it does not treat it as a bug: it logs a warning against every
request the release belongs to (`request_id=`, picked up by that request's `/logs` activity
view), and persists a `regrab_indexer_unavailable` row per request in `request_warnings` (see
[`docs/data-model.md`](../../../docs/data-model.md#request_warnings)) scoped to that one release
via `RequestWarningRepository.replace_for_releases`. The next release the loop checks is
unaffected either way — a request with several releases must not have one release's fresh
failure wiped out just because a sibling release answered.

Prowlarr also answers a timeout, a server error or a lost login with `200` and an empty list,
noting the failure only against the indexer. So on an empty result the indexer list is read
again: if the indexer is now unusable, its `most_recent_failure` is no older than the search
(give or take a few seconds of clock skew), or the list cannot be read, the check is treated
exactly as an unanswered one.

The row clears the moment that same release gets a valid search response again, match or not;
it is not tied to the release actually changing.

A search that *does* answer, but returns no result carrying the release's own id, is the other
way this check fails: the indexer dropped the release or reissued it under a new one. That
persists `release_not_listed` with `{indexer}` in `details`, scoped and cleared the same way,
except that only finding the release again clears it — an indexer answering without it is
precisely the condition, so clearing on any valid response would make the row unreachable.

The replacement itself is then read before it is queued: one extra `fetch_torrent` per *actual*
re-grab, paid for only once the hash comparison has already decided the download happens. It is
used for the file check alone — the download still goes out as whatever the search result carried
— and it is what lets the release's stored files follow the new torrent (see
[`file-mapping.md`](file-mapping.md#re-grabbing-a-release)). A replacement that does not carry
every file the release already has is refused before anything is queued
(`ReleaseRegrabRejectedError`) and flagged with `regrab_files_missing`; one whose file list cannot
be read is downloaded without that reconciliation and leaves both file codes alone. That refusal
also removes the release from the sweep's candidates until the row clears — a release whose
replacement the indexer keeps reissuing short a file is retried by the on-demand refresh rather
than by the sweep.

`mapping_overlap` (see `application/use_cases/releases/warnings.py`) is the third code sharing
this table, written by `RequestWarningSynchronizer` instead — that one clears per-request rather
than per-release, since it is recomputed over a request's whole release set at once.

Every step of that check is logged against each request holding the release, not just the two
failures: `ReleaseRegrapper._log_for_requests` emits the record per `request_id`, so a sweep
nobody watched still leaves `Checking release for updates` (naming the indexer and the replayed
query) followed by its outcome — `Release is up to date on its indexer`, `Release is no longer
listed by its indexer`, or the re-grab itself — on the request's activity view. The check writes
no summary line — the per-release record is the summary — and `SyncSteps.regrab` only reports
itself when there was no candidate release to check at all.

### Indexer health

`ProwlarrIndexerDirectory` implements `IndexerDirectory`, backing the indexers page. Same base
URL and auth as the search service, resolved separately in `ServiceContainer.indexer_directory`.

| Method | Path | Used for |
| --- | --- | --- |
| GET | `/indexer` | Every indexer: `enable`, `protocol`, `privacy`, `priority`, `supports*`, `indexerUrls` |
| GET | `/indexerstatus` | Only the ones Prowlarr is backing off: `disabledTill`, `mostRecentFailure`, `initialFailure` |
| GET | `/indexer/{id}` | The definition to post back to `test` |
| POST | `/indexer/test` | Body is that definition verbatim |
| POST | `/indexer/testall` | No body; returns `[{id, validationFailures}]` |

Four things about this pair of endpoints are easy to get wrong:

- **`/indexerstatus` is a failure log, not a status list.** It holds nothing for a healthy
  indexer, so an empty array means everything is fine rather than nothing is known. The
  `status` field on `/indexer` looks like it would save the second call, but Prowlarr does not
  populate it reliably on the list route.
- **The `********` round-trip is deliberate.** Prowlarr masks api-key and password fields when
  it hands out a definition, and `SchemaBuilder.ReadFromSchema` restores the stored value when
  it reads that sentinel back against the resource `id`. So posting the definition unchanged
  tests with real credentials; stripping or rewriting the masked fields would break it.
- **`testall` answers 400 when any indexer fails,** carrying the same per-indexer body as a
  success. The status code is a summary, so the body is parsed either way. It also skips
  indexers that are switched off.
- **Health is derived in the use case, not here.** The adapter reports raw flags and
  timestamps; `derive_health` compares `disabled_till` against now. A cleared `enable` outranks
  the failure log, because that is a deliberate choice rather than a back-off that expires.

**An unconfigured Prowlarr raises** `ProwlarrNotConfiguredError` (503), here and on release
search. This page exists to answer "are my indexers working", and an empty list reads as "no
indexers" rather than "no Prowlarr".

## qBittorrent

Three classes, split by concern:

| Class | Role |
| --- | --- |
| `QbittorrentClient` | Low-level Web API wrapper. Implements no application port. |
| `QbittorrentReleaseDownloadService` | `ReleaseDownloadService` — add, delete, resolve save path |
| `QbittorrentReleaseLifecycleService` | `ReleaseLifecycleService` — pause, resume |

| Method | Path | Used for |
| --- | --- | --- |
| POST | `/auth/login` | Form login with username and password |
| POST | `/torrents/add` | Magnet (`urls`) or uploaded `.torrent` (`fileselect[]`), with both `stopped` (5.x) and `paused` (4.x) |
| POST | `/torrents/stop`, `/torrents/start` | By lowercased hash; on a `404` (4.x) retried as `/torrents/pause`, `/torrents/resume` |
| GET | `/torrents/info` | One torrent by hash, or a list filtered by category/tag |
| GET | `/torrents/files` | The paths of a torrent's files, to tell whether another torrent has them too |
| POST | `/torrents/delete` | By hash, with `deleteFiles` |

**Auth is a session cookie, not a key.** The client logs in lazily, and on a `403` it clears
its session, logs in again, and retries the request once. That single retry is the whole
recovery story.

**Identity is the info hash, never the release id.** A `releases.id` is a Prowlarr GUID — often
a forum URL — so every qBittorrent call uses `info_hash`, parsed from the magnet when the
release row is created. `QbittorrentReleaseLifecycleService` takes a parameter named
`release_id` but is passed the info hash by its caller.

**Adds** set `autoTMM: false`, `contentLayout: Original`, and apply the optional
`savepath`, `category`, and tags. Tags always include the `request_id`, prefixed with
`RELEASARR_QBITTORRENT_TAG_PREFIX` when set, which is what makes Releasarr's torrents findable
in the qBittorrent UI.

**The download directory for export** comes from `get_download_directory(info_hash)`: the
torrent's own `save_path` if `/torrents/info` reports one, otherwise the configured
`RELEASARR_QBITTORRENT_SAVE_PATH`. This is the value joined onto each file's relative path to
build the absolute path Sonarr and Radarr import from, which is why **Releasarr and the *arrs
must see the same filesystem**.

Error handling here is deliberately lenient, because a half-failed torrent operation should not
block the database from being tidied: `pause`/`resume` return `False`, `get_torrent` returns
`None`, `list_torrents` returns `[]`, and `delete_torrent` swallows errors including 404. Only
`add` raises.

When the client reports itself unconfigured, the scheduler skips release sync entirely and
records `reason: qbittorrent_not_configured` rather than failing the job. The public release
operations instead raise `QbittorrentNotConfiguredError` (503): a pause or a grab that quietly
did nothing is worse than one that says why it could not.

## TVDB

`TvdbHttpClient` implements `TvdbService`. Used for series metadata and the discover search.

| Method | Path | Used for |
| --- | --- | --- |
| POST | `/login` | Token exchange, body `{"apiKey": …}` |
| GET | `/series/{id}/extended` | Series metadata with `meta=translations` |
| GET | `/search` | Series search (`type=series`) |
| POST | `/web/search/queries` | `follower_count` for the search hits — see below |

**The v4 token flow** lives in a private `_TvdbAuth(httpx.Auth)`: on the first authenticated
request it posts the API key to `/login`, reads `data.token`, and sends
`Authorization: Bearer …` thereafter. Double-checked locking with an `asyncio.Lock` keeps
concurrent callers to one login. The token is cached for the client's lifetime and **there is
no refresh on 401** — only the initial login exists, so an expired token means restarting the
process.

TVDB does not use `BaseHttpClient`, so it gets no retries.

Season handling: only seasons with `type.type == "official"` are returned, which is broadcast
order and matches what Sonarr uses. Translations are filtered to the configured languages;
passing an empty language list yields no translations at all rather than everything.

A TVDB failure during sync is logged, cached as `None` for that run, and the sync continues with
Sonarr-only metadata. Discover search is stricter and raises
`MetadataProviderUnavailableError` for series when TVDB is absent.

**Follower counts come from an endpoint TVDB does not document.** Discover search ranks hits
partly by popularity, and `/v4/search` carries none: the `score` field that holds it lives only
on `/series/{id}`, and v4 offers no way to batch or sort by it, so reading it there would mean
one request per hit. `POST /web/search/queries` is the Algolia index behind thetvdb.com's own
search box, and it returns `follower_count` inline — the same number `/series/{id}` reports as
`score`. It takes an object-valued `params` rather than Algolia's usual query string:

```json
{"requests": [{"indexName": "TVDB", "params": {"query": "…", "filters": "type:series", "hitsPerPage": 20}}]}
```

It sits outside `/v4`, takes no API key, and appears in no published schema, so it is wired up
as an enrichment and never as a source of results. `search_series` issues it concurrently with
`/v4/search` — about 45ms on top of a 260ms search rather than the sum — and `_follower_counts`
returns `None` on any failure, whereupon `_popularity` falls back to counting how many languages
the series has been translated into. That proxy is coarser but tracks a following closely enough
to order a result list, and it comes free with the `/v4/search` response.

The fallback is all-or-nothing by design: a result set must be scored on one scale, or hits end
up ranked by which signal happened to be available for them. A hit the index simply does not
know gets `0`, which is where an entry below the index's own cutoff belongs anyway.

## TMDB

`TmdbHttpClient` implements `TmdbService`.

| Method | Path | Used for |
| --- | --- | --- |
| GET | `/movie/{id}/translations` | Localized titles and overviews |
| GET | `/search/movie` | Movie search |

**Auth is dual-mode, chosen by inspecting the token's shape**: a value containing a `.` is
treated as a v4 JWT and sent as `Authorization: Bearer …`; anything else is a v3 key and is
merged into every request as an `api_key` query param.

It deliberately **never fetches the base `/movie/{id}` record**. Radarr already supplies title,
poster, and genres; TMDB is only asked for what Radarr cannot provide. Poster URLs in search
results are built client-side from `https://image.tmdb.org/t/p/w500` plus `poster_path`.

## Metadata languages

`RELEASARR_METADATA_LANGUAGES` defaults to `("eng",)`. Three-letter ISO 639-2 is the
canonical storage form, and it reaches the `media_requests.localizations` JSON column in that
form.

The providers disagree on codes, so `src/application/utility/languages.py` bridges them —
`to_two_letter` / `to_three_letter`, accepting both terminological and bibliographic variants
(`deu`/`ger`) and stripping locale suffixes (`pt-BR` → `pt`). TVDB speaks three-letter codes
natively; TMDB speaks two, so the client converts in both directions and takes the first
non-empty value when a language has regional variants (`en-US` and `en-GB`).

`src/application/utility/localization.py` decides what lands in the flat `title` and `overview`
columns: `LocalizationPicker` prefers the configured languages in order, falls back to any
available translation, and finally to what the *arr app reported.
`merge_default_localization` folds the *arr's own title and overview into the `eng` slot, so a
request always has something to display even with no metadata provider configured.

## Release pages (RuTracker, RuTor, NNM-Club, AniLibria)

`src/infrastructure/release_pages/` reads what a release holds - the dubs, the audio
tracks, the subtitles, the episode list - from its topic page, because the release name
says little of it. `GET /releases/page` is the one way in (below).

- **Address.** `identify_tracker(url, rutracker_url=...)` is a pure function: the host
  (compared whole, never by suffix) names the tracker and the path gives the topic number.
  RuTracker is `rutracker.org|net|nl` and the host of `RELEASARR_RUTRACKER_URL` (default
  `https://rutracker.org`, set it to a mirror), path `/forum/viewtopic.php?t=<digits>`;
  RuTor is `rutor.info|is`, path `/torrent/<digits>`. A login in the address, a port other
  than the default (or the mirror's own), an IP, another scheme or host: refused. The address
  that is opened is built again (`page_url`) from the setting and the number; the one a
  caller sent is never opened. The page's own `url` is not that address but the
  tracker's public one (`public_page_url`, from the tracker and number alone), so a
  private mirror's host never reaches a client.
- **NNM-Club and AniLibria.** NNM-Club is `nnmclub.to`, path `/forum/viewtopic.php?t=<digits>`,
  read as HTML in cp1251 like RuTracker (first post only; a missing topic is an HTTP 200 with
  "Темы, которую вы запросили, не существует", read as `not_found`; the file list is hidden
  from a guest, which the page says and marks `truncated`). AniLibria's site is a SPA that
  redirects, so it is read from its JSON API instead (`anilibria.py`): a link is
  `anilibria.tv/release/<alias>.html` or `aniliberty.top|www.aniliberty.top/anime/releases/release/<alias>[/...]`
  (alias `[a-z0-9]+(-[a-z0-9]+)*`, up to 200 characters, and it is the topic number of `TrackerRef`),
  the one request is `https://aniliberty.top/api/v1/anime/releases/<alias>` (`application/json`
  only, the same client and limits), and the releases' torrents come inside it. It names the
  voices (`members`, role `voicing`) and whether the subtitles are burnt in, never tracks or
  languages. The JSON is untrusted: a key that is missing, `null` or of another type is skipped.
- **Reading.** `ReleasePageClient` sends no cookie or key, follows no redirect (a 3xx is a
  refusal), asks for `Accept-Encoding: identity` and refuses a body that comes encoded anyway
  (the 1 MB ceiling counts bytes as read, and a packed body would grow past it), stops at
  1 MB, gives up after 15 s as a whole, ignores the proxy settings of the environment and
  decodes with the charset of the header or of `<meta>` when it is one of utf-8, windows-1251,
  koi8-r, iso-8859-1, iso-8859-5 (RuTracker is cp1251). `ReleasePageReader.read` ends in one of
  `read`, `not_found`, `unavailable` (no answer, redirect, too large, empty body) or
  `unparseable`.
- **Parsing.** Standard-library `html.parser`; only the description - the first post on
  RuTracker, the `table#details` cell on RuTor - never the comments. The result
  (`ReleasePage`) is `translation`, `audio`, `subtitles`, `sections` (spoilers, without
  screenshots and thanks; MediaInfo cut to its tracks and 1500 characters) and the rest of
  the description as `text`, 8000 characters in all: the text is cut first, then the other
  spoilers, and the fields last. Anything left out - an entry past 40 or over 300 characters,
  a spoiler past 30, a page nested deeper than the parser follows - sets `truncated`. The
  parse is linear in the page and runs in a thread (`ReleasePageReader`), not on the event
  loop. What a page says is written by whoever posted it - data,
  never instructions.
- **In the API.** `GET /releases/page` takes exactly one of `release_id` and `url` (422
  otherwise; each up to 1024 characters) and always answers 200 once the caller may ask:
  `status` is `read` (with `page`), `not_found`, `unavailable`, `unparseable` or
  `unsupported` (a host that is neither tracker, a path that is no topic, or a release with no
  link). `FetchReleasePageUseCase` settles the right first: a `release_id` is looked up in the
  caller's own searches (`FoundReleases`), then among the stored releases the caller may see
  (`RequestAccess.require_release`, as `GET /releases/{id}`), and anything else - another
  user's result, a hidden release, an unknown id - is the same 404. The link comes from
  `info_url`, or from the id itself when there is none (RuTracker's id is the topic's address);
  a `url` is only read for its tracker and number, as above. The application sees the
  trackers through `ReleasePageSource` (`TrackerReleasePageSource` is the adapter). Why a page
  was not read goes to the log (tracker, topic number, a fixed reason), never to the client.
  `ReleasePageReads` keeps at most two reads going per tracker and holds pages that were read
  for 10 minutes (100 at most, the oldest dropped first); a page that was not read is asked for
  again. A read, with the wait for its turn, is cut off after 25 s as `unavailable`. It sits after the rights check, so it holds public tracker content and not one user's.

## Shutdown

`AppContainer.shutdown()` calls `aclose()` on any resolved service that has one — tvdb, tmdb,
sonarr, radarr, release_search — and closes the qBittorrent client. A new adapter holding an
`httpx.AsyncClient` should expose `aclose()` and be added to that list.
