# Data model

Schema defined in `services/backend/src/domain/models.py`, enums in
`services/backend/src/domain/enums.py`, migrations in `services/backend/alembic/versions/`.
SQLite by default, PostgreSQL via `asyncpg`.

## Tables

```
media_requests ──┬── release_request_links ──┬── releases ── release_files
                 │   (many-to-many)          │                    │
                 └───────────────────────────────── mapped_request_id
                     (SET NULL)

media_requests ──┬── request_warnings ──── releases
                 │   (request_id, release_id both nullable-on-release FKs)

users ──┬── media_requests.owner_user_id      (SET NULL)
         ├── refresh_tokens.user_id           (CASCADE)
         └── service_api_keys.user_id         (CASCADE)

sync_jobs         standalone: one row per on-demand task run
scheduled_tasks   one row per task kind, holding its schedule state
app_settings      at most one row: runtime setting overrides
```

Logs are **not** in the database. `/logs` parses Loguru's JSON file sink through
`infrastructure/logs/reader.py`.

### `media_requests`

One movie, or one season of one series. `id` is a 64-char string (application-generated, not a
sequence).

Shared: `media_type`, `status`, `title`, `year`, `overview`, `poster_url`, `genres` (JSON list),
`localizations` (JSON dict), `runtime_minutes`, `imdb_id`, `created_at`, `updated_at`,
`exported_at`, `newest_release_published_at`.

Series-only: `season_number`, `total_episodes`, `aired_episodes`, `downloaded_episodes`,
`series_title`, `series_year`, `sonarr_series_id`. Movie-only: `radarr_movie_id`.

`aired_episodes` and `downloaded_episodes` are Sonarr's `episode_count` and
`episode_file_count` for the season, written by every sync. They are stored rather than derived
so the API never has to ask Sonarr for them, and nullable so rows that predate the columns
report `episode_counts: null` instead of a misleading "nothing downloaded". The API derives the
three numbers the UI shows from them — downloaded, pending (`aired − downloaded`, clamped at
zero) and unaired (`total − aired`, clamped at zero) — in
`application/use_cases/requests/mappers.py`. The missing-seasons refresh is not the only writer:
the sweep that settles a season Sonarr no longer reports as missing stores Sonarr's own
`episode_count` and `episode_file_count` in the same pass that decides its status, since leaving
the missing list is what stops the counts being refreshed — and `pending` is derived from them,
so a stale `downloaded_episodes` reads as an episode still to fetch. Where the sweep has no
answer for a season, the stored counts stand and `downloaded_episodes` falls back to
`aired_episodes`, because Sonarr only drops a season from that list once it has everything.

Leaving Sonarr's missing list is not the same as being finished: a season that is still airing
leaves it every week and returns when the next episode is wanted. A request is therefore only
completed once there are neither pending nor unaired episodes left, and one with episodes still
to air goes back to `pending` rather than closing — which is also what keeps it actionable for a
release grabbed by hand, since `regrab` has no indexer result to refresh it from. An
`ArrCompletion` carries `has_unaired` for exactly that reason: both arrs call a season complete
once its aired episodes hold files, so a verdict that admits unaired episodes is not taken as
final and falls through to the release rules instead.

`ArrCompletion.is_upcoming` is the stronger statement, and separate for that reason: nothing has
aired at all, so no indexer can be holding anything yet. A season is upcoming when Sonarr's
`episode_count` is zero against a non-zero `total_episode_count`; a movie is upcoming when
Radarr's own `isAvailable` is false, which is Radarr's verdict against the user's configured
minimum availability rather than a date releasarr compares itself. A Radarr that omits the field
counts as available, since defaulting the other way would park an entire library on `upcoming`.
The resulting `upcoming` status only ever replaces the final fallback to `pending` — a
pre-air leak that is actually transferring still reads as `downloading` — and it is excluded
from the list page's `active` tab alongside `completed`, because neither has work a search could
pick up. A recompute with no arr verdict leaves an `upcoming` request alone rather than dropping
it to `pending`: only a sync knows whether something has aired since.

`status` has exactly one place that decides what a request's releases and its arr imply:
`RequestStateDeriver` (`application/use_cases/requests/state.py`), invoked through
`RecomputeRequestStateUseCase` (`application/use_cases/requests/recompute_state.py`). Sonarr and
Radarr are the only authority on `completed` — the sync use cases pass their verdict in as an
`ArrCompletion`, and no other code path is allowed to set or clear that status. Everything else
the release set implies — `downloading`, `importing`, `failed`, `monitoring`, and falling back
to `pending` once nothing is left in flight or worth regrabbing — is derived from the linked
releases alone. `importing` is a completed release still waiting on the arr: the download is
done and the import has not landed, which reads very differently from an actual transfer when
the import is stuck. The one direct write of `status` outside the recompute is user intent:
explicitly re-requesting a completed season or movie reopens it to `pending`, which no verdict
can express — the next sync's verdict settles it again.
The recompute also settles `MAPPING_OVERLAP` warnings and `newest_release_published_at` in the
same pass, since all three depend on the same release set. It runs synchronously from every
release-lifecycle use case (grab, delete, remap, replace, regrab, export) and from the
`release_sync` task, so a request's card does not wait for the next scheduled sync to catch up —
including when a request's last release is deleted, which used to leave it stuck on its last
status forever.

Once a request has nothing in flight but still holds a release sourced from an indexer, the
recompute moves it to `monitoring` rather than leaving it `pending`: that release is what
`regrab` looks for candidates against, and a hand-grabbed release never qualifies.

`newest_release_published_at` is the latest `releases.published_at` linked to the request, kept
in sync by the same recompute rather than computed at read time — storing it lets a future filter
or sort use it in SQL without joining every request's releases.

`exported_at` is stamped by the `export` task at the moment Sonarr or Radarr accept a release's
files for that request, and is what the request card shows on its left. It is deliberately set
for partly-filled seasons too — the question it answers is "when did this last reach the arr",
not "when did it finish" — and stays NULL when the arr filled the request by itself, which is
not an export by releasarr.


Constraints, and what they mean:

| Constraint | Encodes |
| --- | --- |
| `ck_media_requests_movie_series_fields` | A movie row must have `season_number` and `total_episodes` NULL. |
| `uq_media_requests_sonarr_series_season` | One request per Sonarr series + season. This is what makes `sonarr_sync` idempotent. |
| `uq_media_requests_radarr_movie` | One request per Radarr movie, for the same reason. |

`localizations` is `{ "eng": {"title": …, "overview": …}, "rus": {…} }`, populated from TVDB/TMDB
according to `RELEASARR_METADATA_LANGUAGES`. The frontend reads it per UI locale and does not
fall back across languages.

Responses add a read-only `owner_name`: the owner's `display_name` when not empty, else their
`username`; null without an owner or when the user is gone. The repository reads the names of a
page of requests with one query on `users` and gives away nothing else of the user; the name
travels only with a request the caller already sees.

`owner_user_id` is a nullable FK to `users.id` (`SET NULL`). NULL means the request has no
owning user — the state every request created by `sonarr_sync`/`radarr_sync` starts in and stays
in unless an admin reassigns it, or a human added it themselves through `/discover/requests`, in
which case it is set once, at creation, and never overwritten by a later sync (see
`sync_sonarr.py`/`sync_radarr.py`'s `owner_user_id` parameter, applied only on the
`existing is None` branch). A request without an owner is visible to a caller whose effective
scope is unrestricted (an admin, a user with `can_view_all_requests`, or one with an empty
`allowed_root_folders`), and to a user whose
`allowed_root_folders` hold the request's `root_folder_path` — see "Ownership and permissions"
below.

`root_folder_path` is a nullable string: the library root folder the title lives in, without its
trailing separator, as the last Sonarr/Radarr sync saw it (`root_folder_of` in
`application/utility/root_folders.py`, against the root folder list the *arr reports, read once per
sweep). Both syncs write it, the full sweep and the add-one-title path alike, and moving a title
(`PUT /requests/{id}/library-folder`) writes it on every request of the series, the new folder
too when the *arr took the move and reading it back failed. A list that cannot be read leaves the
stored value alone and does not fail the sync. A sync reads the folders of the requests before it
reads the library and writes a folder only if it is still what was read
(`set_root_folder_if_unchanged`, a condition of the UPDATE itself), so a title moved while the
sync ran keeps the folder it was moved to. A move made in Sonarr or Radarr itself is thus seen from
the next sync on. NULL means unknown. It is
read-only for clients: create and update do not take it, so a caller cannot put a request into a
folder (or onto someone else's Sonarr/Radarr id) to reach what is in it.

### `releases`

One tracked torrent. `id` is a `String(512)` because it is the Prowlarr GUID, commonly a forum
URL; `name` is `Text()` because tracker titles routinely exceed 255 characters once they list
dubs, episode ranges, and release notes. Both widths were set by migration `e1f36b8ac704` after
the originals overflowed.

Identity: `info_hash`, `size_bytes`, `torrent_source`, `quality`, `info_url` (the tracker's own
page for the release, when the indexer reported one; `regrab` refreshes it alongside `name`).

`search_query` is what the indexer was searched with when this release was grabbed, and what
`regrab` searches with again. `name` is the tracker's own title, which some trackers' search
cannot match, so a check that searched it reported a listed release as `release_not_listed`. The
column is NULL for releases grabbed before it existed and for hand-supplied ones — neither has a
query to replay — and the check falls back to `name` for those.

Live stats, refreshed by `release_sync`: `status`, `progress`, `download_speed`, `upload_speed`,
`seeders`, `leechers`, `ratio`, `added_at`, `completed_at`.
Export bookkeeping: `last_exported_info_hash`, `export_failures_count`.
Client reconciliation: `missing_since`.
Where it came from: `grabbed_by_user_id`, `torrent_added`.
How it is imported: `keep_existing_files`.

`keep_existing_files` (bool, default false) is chosen when the release is added: the import leaves
out every file whose episode or movie already has one in the library. A re-grab does not touch it,
and the scheduled re-grab sweep does not pick such a release at all.
See [`file-mapping.md`](../services/backend/docs/file-mapping.md#keeping-existing-files).

`grabbed_by_user_id` is who added the release, and stays with it: the re-grab that replaces its
torrent does not change it. It is not a foreign key, since the service key's user has no row, and
since a deleted user must not turn into NULL. NULL is a release from before the column, and is read
as whichever takes nothing from anybody: as an unrestricted user's when its files are mapped and
imported, which is how they were before, and as nobody's when it comes to who may change it - see
"Ownership and permissions".

`torrent_added` is whether releasarr put the torrent in qBittorrent, and so may delete it. False
is for one that was in there already, and for a release registered through `POST /releases`, which
queues nothing. A second release of a torrent that the first one added counts as having added it.
NULL is a release from before the column, and deletes its torrent as it always did.

`missing_since` is when qBittorrent first stopped reporting the torrent, cleared the moment it
reappears. qBittorrent is the only writer of a release's status, so a removed torrent would
otherwise leave the row at its last-known state forever — including `completed`, which pins its
request on `importing`. Past `RELEASARR_RELEASE_MISSING_GRACE_SECONDS` (default 900s), an
in-flight release whose torrent is still absent is failed. An already-exported one is not
tracked at all: the arr has the files, the torrent was removed after seeding, and `regrab` adds
a fresh one when the indexer has something better. A cycle in which qBittorrent lists no
torrents at all stamps nothing: the sync reads only its own category, so that can also mean the
client was re-categorised, not that the whole library vanished.

`last_exported_info_hash` is how `regrab` and `export` cooperate. The export queue is every
release that is `completed`, has `export_failures_count < 5`, and whose `last_exported_info_hash`
is either NULL or different from its current `info_hash` — so a repack that changes the hash
becomes eligible for import again, and a release that has failed five times stops being retried.
The fifth failure also fails the release: dropping it out of the queue alone would leave the row
`completed` and in flight, which is the same pin as a vanished torrent.

Before counting a failure, an export that has established it cannot proceed — the download
directory is unknown, or neither arr accepted anything — asks whether the library already holds
every file the release carries. Identity there is **byte size**, not merely a file being present:
the arr holding an episode proves nothing about this release, whose copy may be the better one
grabbed to replace what is on disk, and closing on presence alone would silently discard the
upgrade. Both arrs record the size of what they imported and a manual import copies the file
unchanged, so an exact match on every mapped file is what says this release has nothing left to
deliver; it is then marked exported rather than failed. The question is asked only once importing
is known to be impossible, never up front, because a repack maps to episodes the arr already
holds and short-circuiting there would stop it ever being upgraded.

A re-grab puts the release back to `downloading`, `progress` 0, no completion time, and no
missing stamp:
the row cannot go on being eligible while the files the new torrent is downloading are still
replacing the old ones. It becomes `completed` again when the replacement finishes and the next
`release_sync` reads that back.

A release reaches `completed` only when qBittorrent reports full progress **and** a completion
timestamp. Its reported state is not usable for this, because a finished torrent keeps seeding.

### `release_files`

One file inside a release, plus its mapping.

Identity: `release_id` (FK, `CASCADE`), `name`, `size_bytes`, `path` (relative to the download
directory; `export` joins it onto the path qBittorrent reports).

Mapping: `mapping_type` (`movie` | `series` | NULL), `mapped_request_id` (FK, `SET NULL`),
`mapped_request_title`, `season`, `episode`.

`ignored` (bool, default false) records that a human ruled the file out. An ignored file has no
mapping, and the matcher skips it entirely. The flag is what tells it apart from a file nobody
has mapped yet, which automapping would otherwise fill in on the next pass.
Replacing the releases of one request sets it on the files a shared release had for that request,
so that automapping does not link the two again.

`skip_reason` (string, nullable) is why the last export left a mapped file out; the one value is
`already_in_library`, from `keep_existing_files`. Every export sets it anew on all of a release's
files, and only where the mapping is still the one it read; pointing the mapping elsewhere clears
it too. A plain string, so that a new reason needs no enum migration, and a value the running
version does not know reads as null.

`mapped_freely` (bool, default false) is a mapping saved by somebody who may change any request. It
is what lets such a mapping through to the import when the release is somebody else's grab.

Last import: `imported_target_id` (Sonarr episode id or Radarr movie id), `imported_arr_file_id`
(the episode or movie file the arr created), `imported_size_bytes` (the download's size at the
time). Written together by the export after an import lands, never cleared; a re-grab keeps them
while it rewrites `size_bytes`, which is how the next export tells a replaced file from a kept one.
See [`file-mapping.md`](../services/backend/docs/file-mapping.md#skipping-what-the-library-already-holds).

| Constraint | Encodes |
| --- | --- |
| `ck_release_files_series_mapping` | A `series` mapping must carry both season and episode. |

`SET NULL` rather than `CASCADE` on `mapped_request_id` is deliberate: deleting a request should
orphan the mapping, not delete the file row, so the release stays inspectable and remappable.

### `release_request_links`

Composite primary key `(release_id, request_id)`, both `CASCADE`. Many-to-many because one
release can serve several requests — a complete-series pack, or a movie collection.

### `request_file_hints`

What a person decided about a file of a request, so a new release of the request gets it
again. Composite primary key `(request_id, file_key)`; `request_id` is `CASCADE`. `file_key` is the
file name without folders, extension and the group's tags, lower-cased (see
[File mapping](../services/backend/docs/file-mapping.md#hints-what-a-person-decided-survives-a-new-release)).
`excluded` marks a file ruled out; otherwise `season` and `episode` are both set
(`ck_request_file_hints_target`). `updated_at` decides between two requests' hints for one key.

### `request_warnings`

One row per (request, release, code) — a condition worth surfacing on a request but not worth
blocking on. `release_id` is nullable, for a future request-only code that names no release.
`code` is `mapping_overlap`, `regrab_indexer_unavailable`, `release_not_listed`,
`regrab_files_unmapped`, or `regrab_files_missing`; `details` is a JSON blob whose shape is
code-specific (`{file_ids, related_release_ids}` for an overlap, `{reason}` for an indexer that
could not be asked, `{indexer}` for one that dropped the release, `{file_ids, file_count}` for a
replacement whose new files nobody could place, `{missing_files, file_count}` for one that was
refused because it dropped a file the release already had).

| Code | Written by | Cleared by |
| --- | --- | --- |
| `mapping_overlap` | `RequestWarningSynchronizer`, called from every mapping-changing use case (`UpdateReleaseFileMappingsUseCase`, `ReleaseGrabFinalizer.auto_map_files`, `DeleteReleaseUseCase`, `ExistingReleaseReplacer`) and a reconcile pass folded into `release_sync` | A recompute over the request's whole release set that no longer finds the release in an overlapping bucket — see `RequestWarningSynchronizer.sync_for_requests` |
| `regrab_indexer_unavailable` | `ReleaseRegrapper` — driven by the scheduled `regrab` sweep and by `RefreshRequestReleasesUseCase` — on `ReleaseSearchUnavailableError`, or an empty result from an indexer that failed during the search | The same check, the next time that release's own search returns a valid response, whether or not anything changed |
| `release_not_listed` | `ReleaseRegrapper`, same two callers, when the indexer answers but no result carries the release's own id | The same check, once a result matches that id again. An indexer that could not be asked leaves the row alone: an answer nobody got disproves nothing |
| `regrab_files_unmapped` | `ReleaseRegrapper`, same two callers, when the replacement torrent added files and automapping placed none of them | The next re-grab that reconciles the release and places at least one of its new files — or leaves it with none — and `UpdateReleaseFileMappingsUseCase`, once every file the row names carries a mapping |
| `regrab_files_missing` | `ReleaseRegrapper`, same two callers, when the replacement torrent does not carry a file the release already has and the re-grab is therefore refused | A later check whose replacement does carry every stored file. A check that could not read a file list leaves the row alone, for the same reason an unanswered search does. While it is set, `get_potential_outdated_releases` leaves the release out of the sweep's candidates — the row is the exclusion — so only the on-demand refresh retries it |

The codes are deliberately not all scoped the same way — see
[`services/backend/docs/integrations.md`](../services/backend/docs/integrations.md#searching-indexers-one-at-a-time)
for why `mapping_overlap` clears per-request while the four written by the re-grab check clear
per-release.

**Removal is explicit, not left to the FK cascade.** `ondelete="CASCADE"` is set on both FKs for
Postgres correctness, but nothing relies on it: SQLite does not enforce foreign keys (there is no
`PRAGMA foreign_keys=ON` anywhere), and unlinking a release that is shared between requests
violates no FK at all — the row it should clear is scoped by a link table, not by either parent
being deleted. `DeleteReleaseUseCase` and `ExistingReleaseReplacer` both call
`RequestWarningRepository.delete_for_release`/`delete_for_request_release` themselves.

`GET /requests?has_warnings=` filters with an `EXISTS` subquery against this table rather than a
join, so a request with several warning rows is not duplicated in the page.

### `sync_jobs`

The hand-off between the API process and the scheduler process. `kind`, `status`, `trigger`,
`queued_at`, `started_at`, `finished_at`, `error`, `result` (JSON). Indexed on
`(status, queued_at)`, which is the claim query.

One job runs one task, so `sync_all` enqueues five rows. Scheduled runs are **not** recorded
here.

### `scheduled_tasks`

Primary key is `kind` — one row per task, not a history. `interval_seconds`, `last_execution`,
`last_duration_ms`, `last_status`, `last_error`.

Separate from `sync_jobs` so a 30-second task does not write thousands of rows a day, and so the
schedule survives a restart: each interval is measured from `last_execution`, not from process
start.

### `users`

`id` is a UUID hex string. `username` is unique and always stored lower-cased. `password_hash`
is an Argon2 hash (`pwdlib`) — never the plaintext, never logged. `role` is `admin` or `user`;
an admin bypasses every flag below unconditionally (`has_permission()` in
`application/use_cases/auth/permissions.py`). The four `can_access_*` / `can_view_all_requests`
booleans gate one `Permission` each. `allowed_root_folders` is a JSON list of paths; **empty
means unrestricted**, not "nothing allowed" — the same convention `RequestScope` and
`ListRootFoldersUseCase` use. `failed_login_attempts`, `failed_logins_since` and `locked_until`
back the login lockout (`RELEASARR_AUTH_MAX_FAILED_LOGINS` / `RELEASARR_AUTH_LOCKOUT_SECONDS`).
Failures count within a window as long as the lockout, starting at the first of them
(`failed_logins_since`); once it has passed, the next failure starts a count of its own. Without
it a single wrong password after a lockout would start another, and a stranger could keep an
account closed at the price of one request per lockout (of ten, they still can). A login clears all three. While the
lockout lasts, every attempt is refused, the right password included, and none of them extends it.
A failure is counted by a single `UPDATE` that also sets the lockout, and a login is recorded by
one that requires there to be none: attempts made at the same time would otherwise read the same
count, and get an answer each.

### `refresh_tokens`

One row per issued refresh token; only `token_hash` (SHA-256 of the opaque token) is stored, so a
database leak alone cannot mint a session. `family_id` is shared by every token born from one
login: rotating keeps the family id, and presenting a token that was already rotated away revokes
the whole family — the standard response to refresh-token reuse, which most plausibly means the
token was stolen. A replay within `RELEASARR_AUTH_REFRESH_REUSE_GRACE_SECONDS` of that rotation is
the one exception, and only while the family still has a live token: a browser's tabs share one
refresh cookie, so two requests can be sent with it before either response replaces it, and the
loser of that race is not a thief. `remember` records whether "remember me" was checked at login,
so rotation can preserve the original session length instead of collapsing it to a browser session.

### `service_api_keys`

At most one row: the single key (`key`) that authenticates via `X-Api-Key` or `?apikey=`. Stored and shown in
plaintext — it isn't a password, and an admin needs to read it back into whatever integration
uses it, the same as Sonarr/Radarr's own API key. It is not bound to a user — authenticating with
it always yields a full admin `Principal`, the same way Sonarr and Radarr's API keys aren't scoped
to an account. It's generated automatically the first time it's needed
(`GetOrCreateServiceApiKeyUseCase`, run at API startup) rather than created through the UI, and
`RegenerateServiceApiKeyUseCase` replaces it outright — there is no per-key revoke, only rotation.

### `app_settings`

At most one row, like `service_api_keys`. `overrides` is a JSON object of field key to value for
the runtime-editable settings declared in `src/settings/registry.py` — only the fields the
environment does *not* pin; an env-set field is authoritative and its key never appears here.
`revision` is bumped on every write so the API and scheduler processes, each holding their own
resolved settings, can notice a change without a restart: both poll the revision
(`AppContainer.apply_settings_updates()`) and rebuild their integration clients when it moves.

## Ownership and permissions

`RequestScope` (`application/use_cases/auth/permissions.py`) is the one thing that decides which
media requests a caller may see: `unrestricted()` for an admin, `can_view_all_requests` or an empty
`allowed_root_folders` (no folders set is every folder, as for adding), else
`owned_by(user.id, user.allowed_root_folders)`: the user's own requests, plus every request whose
`root_folder_path` is one of their folders, whoever added it and even with no owner. Folders are
compared whole, without a trailing separator (`/Media/TV` is not `/Media/TV Shows`); to a user with
folders set, a request with no known folder is open only if it is their own. `RequestScope.permits(request)` takes the request,
so no caller can check the owner and forget the folder. The same rule is `visible_requests_clause`
(`db/request_visibility.py`) in SQL: `list_requests` and `list_releases` take it as
`visible_to_user_id` + `visible_root_folders`, so totals and pages count only what is visible, and
`RequestAccess` (`application/use_cases/requests/access.py`) checks it for a single resource.
A deleted user (`GrabberScopes`) has no folders, nor has a disabled one. For the passes that run
without a person (automapping and the export, through `GrabberScopes.of(release)`) the folders
open only the requests the release is already bound to (`release.requests`, picked at the grab or
bound by a hand mapping; `RequestScope.folder_request_ids`), read before the pass maps anything:
a pack grabbed for one season does not take the folder's other seasons along. A grabber with no
folders set is narrowed the same way (`RequestScope.bound_to`, `every_folder`). The grabber's own
requests, an admin, the service key and a release with no recorded grabber are as before, and calls
with a person's `principal.scope` are not narrowed. `GET /requests?owner=` takes the caller's own id
from a restricted user (narrowing to their own) and answers 403 for any other.
An out-of-scope request 404s rather than 403s — a 403 would confirm the row exists.

A release has no owner; it goes by the requests it is linked to:

- **Seen** by a caller who sees at least one of them; otherwise it 404s.
- **Changed** — paused, remapped, deleted — by a caller who sees it, while none of its requests
  is another user's. Otherwise it is a 403 `release_shared`, since the caller sees the release
  anyway. A request without an owner stands in the way as well, unless it was the caller who
  grabbed the release: one of theirs that lost its owner must not lock them out of their own
  download, while a pack an admin grabbed is not theirs to delete for a season of it they own.

Its files are imported over what the library holds, so they go only where their grabber could have
put them (`releases/mapping_rights.py`):

- **By hand**, a restricted caller maps a file to a request of theirs, as what it is for: its
  season, or its movie. Anything else is a 403 `mapping_not_allowed`, season 0 included. A mapping
  that is not being changed may be saved again, whoever made it.
- **By name**, automapping considers only the requests of whoever grabbed the release, as their
  rights are at the time. A release with no grabber recorded is mapped like an unrestricted user's:
  none can be added any more, so a restricted user gains nothing by it.
- **At the import** it is checked once more, as a request can be given to somebody else during the
  download. A file that fails is left out with a warning in the log, until somebody who may change
  any request maps it (`mapped_freely`). So is one whose path leads out of the download.

A torrent can back several release rows: the same one found on two indexers, or supplied by hand
as well. And qBittorrent has torrents that are not releasarr's. These rules keep one from costing
another its files:

- **Adding** one whose info hash belongs to a release the caller may not change is refused
  (409 `torrent_taken`). So is, for a restricted caller, one that is in qBittorrent without a
  release; if qBittorrent does not answer, nothing is added.
- **Changing** one is a 403 `release_shared` while any row with the hash serves another user's
  request. An unrestricted caller can add such a row, so the first rule does not rule it out.
- **Deleting** or replacing one, whoever does it, leaves the torrent in qBittorrent until no row
  has its hash (`delete_torrent_if_unused`), and for good if releasarr did not add it.
- **Its files** are left where they are, and only the torrent goes, while another torrent has them:
  one with the same `content_path`, or with a file inside of it. A torrent that a re-grab of the
  same request left behind does not count, or the files of a re-grabbed release could never be
  deleted. If qBittorrent does not answer, the torrent stays and the log says so.

A series is one thing in Sonarr, however many requests its seasons have. While one of them is not
the caller's, nobody's included, they may not move it to another root folder (403 `series_shared`),
and what they say of seasons still to come is ignored. Nor may they drop a season they did not
request, be it one that Sonarr monitors and the sync has not made a request of yet.

Files with no request behind them count as nobody's, and nobody's is not free for the taking: a
season Sonarr has files for (`episode_file_count > 0`) or a movie Radarr has one for (`has_file`)
is answered `skipped` / `already_in_library` to a caller who may not see all requests, and written
nowhere. The same seasons are refused in the season list (403 `seasons_in_library`), and are
among those that keep a user from moving the series (`series_shared`). A Sonarr or Radarr that
does not answer is a refusal. A request's `season_number` is changed only by whoever reaches all
requests: it decides which files an import replaces.

Asking for a title again (`requests/repeat_request.py`) reopens its completed request, where the
caller may change it. Where not - it is another user's, or nobody's - nothing is written, in
Sonarr and Radarr included: the response's `skipped` says that the title is in the library or
requested already, and not whose request it is. A request nobody owns does not become the
caller's, who could then delete its releases along with their files. `REOPEN_COMPLETED` in that
module turns reopening off for everybody. A season that had no request when it was asked for is
the exception: one that the sync makes while Sonarr is being waited for is the caller's.

What a search turned up belongs to the user who searched and the request they searched for
(`FoundReleases`, in memory, up to 5000 results per user until a restart or a settings change). A
grab resolves its `release_id` there and nowhere else, so it can only be one the caller was shown,
and always goes to the request in the path. `GET /releases/page` resolves a `release_id` there
first as well, then among the stored releases the caller may see.

### Known limitations

- **A release outlives its request, and its owner's reach.** Deleting a request only unlinks its
  releases. With no request left, or only ownerless ones, they 404 for the user who grabbed them,
  who cannot grab the torrent again either (`torrent_taken`). An admin has to delete the release.
- **A grab tells an existing release id from an unknown one.** `POST …/releases/download` answers
  409 for the id of any release and 404 for one that is not in the caller's search results, so
  somebody guessing ids can tell that a release exists. They learn nothing else about it.
- **A shared release names the requests it serves.** `request_ids` and the titles in its file
  mappings include those of other users; opening one of them is a 404.
- **An account can still be kept locked**, at the price of ten wrong passwords every fifteen
  minutes; only doing it with one attempt per lockout is ruled out. Counting by account and address
  would take trusting a proxy's `X-Forwarded-For`, which anyone can send, and so a setting for how
  many proxies there are: behind one that hides the addresses, all of them would count as one.
- **A pack grabbed by a user stops at their own seasons.** Its other files are not mapped, not
  even to seasons nobody requested. An admin maps them by hand, or grabs the pack.
- **A request changing hands holds its download back.** Reassigned, or left with nobody when its
  user is deleted, it is no longer the grabber's, so the files are not imported until somebody who
  may change any request saves their mapping. Until then the request stays on `importing`.
- **A rare magnet is refused**: one naming its torrent twice over, by its v1 and its v2 hash.
  qBittorrent could take either for the torrent, and only the one was checked. The `.torrent` file
  works.
- **The sync gives a season to whoever asked for the series last.** One that gets monitored in
  Sonarr itself, or announced, becomes a request of the owner of the series' newest request. It may
  also get there before the request of somebody who is just asking for it, who then is told that
  the season is requested already.
- **Two users adding one new series at once** can undo each other: the one who waited for Sonarr
  longer stops monitoring the season of the other (`_confine_to_requested_seasons`).
- **A torrent can outlive its release unannounced.** Where a release without requests has it too,
  or qBittorrent did not answer, it stays, and only the log says so.
- **The route test goes by names.** It finds routes by `requestId` and `releaseId` in the path,
  and by fields ending in `request_id(s)` or `release_id(s)` elsewhere. The second kind it only
  lists, so that a new one has to be looked at; that the handler checks it takes a test of its own.

## Enums

Stored as their string values, not member names, via `build_enum()` in `models.py`.

| Enum | Values |
| --- | --- |
| `MediaType` | `movie`, `series` |
| `MediaRequestStatus` | `pending`, `searching`, `downloading`, `monitoring`, `importing`, `completed`, `failed` |
| `ReleaseStatus` | `pending`, `downloading`, `completed`, `failed` |
| `EpisodeStatus` | `downloaded`, `missing`, `unaired` |
| `SyncJobKind` | `sonarr_sync`, `radarr_sync`, `release_sync`, `export`, `regrab` |
| `SyncJobStatus` | `queued`, `running`, `completed`, `failed` |
| `SyncJobTrigger` | `api`, `download_client`, `schedule` |
| `RequestLogLevel` | `debug`, `info`, `warning`, `error` |
| `UserRole` | `admin`, `user` |
| `ReleaseFileSkipReason` | `already_in_library` |

`EpisodeStatus.MISSING` is the only one of its three that is actionable: it has aired and Sonarr
holds no file, which is exactly what a release is grabbed to fix.

These values are mirrored in `openapi.yaml` and reach the frontend through codegen, so renaming
one is a four-place change plus a migration.

## Migration history

| Revision | Change |
| --- | --- |
| `c2412e7b4945` | Create core tables |
| `2f6a6434600c` | Add `sonarr_series_id` |
| `9b51f749a7a1` | Add `localizations` |
| `a4c7e2b91f56` | Add Radarr movie support |
| `b7d4c91e2f08` | Create `sync_jobs` |
| `5a168e8321ab` | Add release export fields |
| `e1f36b8ac704` | Widen release text columns |
| `c58f2a91d374` | Add `scheduled_tasks` and per-task jobs |
| `d3e9a17c5b42` | Repair the `sync_job_kind` enum |
| `1c2d3e4f5a6b` | Create `users`, `refresh_tokens`, `service_api_keys` |
| `2d3e4f5a6b7c` | Add `media_requests.owner_user_id` |
| `dfed8040c181` | Add `media_requests.newest_release_published_at`, backfilled from releases |
| `e5b3c7d9a1f2` | Add the `release_not_listed` label to the `request_warning_code` enum |
| `d4b8c1f60a72` | Add the `regrab_files_unmapped` and `regrab_files_missing` labels to the `request_warning_code` enum |
| `7a1f5c2e9d43` | Add `releases.search_query` |
| `c3d4e5f6a7b8` | Add `releases.missing_since` |
| `a1b2c3d4e5f6` | Create `app_settings` |
| `f8c2d6a4b1e9` | Add `release_files.ignored` |
| `d7f2b4c8e610` | Add `users.failed_logins_since` |
| `a4c8e2f6b013` | Add `releases.grabbed_by_user_id`, `releases.torrent_added` and `release_files.mapped_freely` |
| `b6d1f4a9c027` | Add `releases.keep_existing_files` and `release_files.skip_reason` |
| `c7e2a9d4b158` | Create `request_file_hints` |
| `a9d4e6b2c801` | Add `media_requests.root_folder_path` |

## The enum migration trap

`d3e9a17c5b42` exists because `c58f2a91d374` used `batch_alter_table` to change
`sync_job_kind`'s labels. On SQLite that works — enums are VARCHAR plus a CHECK constraint, and
the table is recreated. On PostgreSQL the same operation casts the column to its *existing*
native type and changes nothing, so production kept the old labels (`downloads`, `full`) while
the code expected the new ones.

When changing enum labels, branch on the dialect and write the Postgres path explicitly:

```python
if op.get_bind().dialect.name != "postgresql":
    return
# column → text, delete/rewrite invalid rows, DROP TYPE, CREATE TYPE, cast back
```

Adding a single label can use `ALTER TYPE … ADD VALUE IF NOT EXISTS`. Replacing the whole label
set needs the full rebuild.
