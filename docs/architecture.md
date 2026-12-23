# Architecture

How the pieces fit together, and why they are arranged this way. Read this before
[`backend.md`](backend.md) or [`frontend.md`](frontend.md).

## Process model

Three processes, one container image:

```
        ┌─────────────────────────────────────────────┐
        │  nginx  :8050          (paths after the     │
        │                         URL base, if any)   │
        │    /        → /static  (built frontend)     │
        │    /api/v1/ → localhost:8000/api/v1/        │
        │    /ping    → localhost:8000/ping           │
        └──────────────────┬──────────────────────────┘
                           │
        ┌──────────────────▼──────────┐   ┌───────────────────────────┐
        │  uvicorn  :8000             │   │  scheduler worker         │
        │  src.api.app:app            │   │  src.tasks.scheduler_…    │
        │                             │   │                           │
        │  enqueues rows in sync_jobs │──▶│  claims them, runs tasks  │
        └─────────────────────────────┘   └───────────────────────────┘
```

[s6-overlay](https://github.com/just-containers/s6-overlay) is PID 1 and supervises all three.
The `/etc/cont-init.d` steps run first, in order: `00-mode` validates `RELEASARR_MODE`,
`01-prepare` hands `/config` to `PUID`:`PGID`, `02-auth-secret` generates
`/config/auth-secret` when `RELEASARR_AUTH_SECRET` is unset and exports it to the services, and
`03-migrations` runs `alembic upgrade head` — a failure there takes the container down rather
than serving against a stale schema. `04-nginx-site` then reads the effective URL base (the
environment's, or the one saved in Settings, via `python -m src.api.url_base`) and renders
`/etc/nginx/releasarr.conf.template` into the nginx site — which is why a URL base change takes a
restart, as it does in the \*arr apps. The three services in `/etc/services.d` come up afterwards,
uvicorn and the scheduler dropped to `PUID`:`PGID`, each restarted on its own if it dies.
`RELEASARR_MODE=web` parks the scheduler and `worker` parks nginx and uvicorn (and skips the
migrations), so the same image runs as two containers against a shared Postgres. The tree
lives in `cicd/containers/prod/root/`, copied to `/` at build time.

Each service has a `log/run` that pipes it through `s6-log`, which tags every line with `[api]`,
`[scheduler]`, or `[nginx]` — otherwise one container's stream mixes three processes with no way
to tell them apart. The `run` scripts start with `exec 2>&1` because s6 pipes only fd 1 to the
logger, and both uvicorn and Loguru write to stderr. nginx is pointed at `/dev/stdout` and
`/dev/stderr` for the same reason, which also stops it filling `/var/log/nginx` inside the
container, where nothing rotates it.

nginx is the only place the URL base exists on the server side. It strips it before proxying, so
the API always sees `/api/v1/...` and `/ping`; the static files are linked in under the base
path; and the one `<base href="/" />` in `index.html` is rewritten to it. The frontend is built
with relative URLs (`base: './'`), so assets, the manifest, the service worker, the router's
`basename` and the API client all resolve against that tag — one build serves any URL base. The
backend reads `url_base` only for what the browser sees: the refresh cookie's path and
`/system/status`.

nginx also sets the cache headers the built frontend depends on. `/sw.js`, `/index.html` and the
manifest are always revalidated — a cached service worker would pin a browser to a build the
server no longer has, with no later deploy able to reach it — while `/assets/` is immutable,
which is safe because Vite hashes those names. That same location answers a missing asset with a
404 instead of the SPA fallback, so a stale `index.html` cannot hand the browser HTML where it
expects JavaScript. See [`../services/frontend/docs/pwa.md`](../services/frontend/docs/pwa.md).

Two details of that arrangement look like faults and are not. s6 warns at boot that
`/etc/s6-overlay/s6-rc.d` is empty, because the services use the older `services.d` layout — four
shell scripts rather than the sixteen files the `s6-rc` format needs for the same three daemons
and one init step. And `docker stop` reports exit code 137 even when shutdown was orderly, since
s6 ends its own halt sequence with a kill.

`docker-compose.dev.yaml` keeps the same split but gives each process its own container with the
source bind-mounted and reload enabled, and lets the Vite dev server stand in for nginx and the
built bundle — it proxies `/api` through unchanged exactly as nginx does, so the two
environments agree on URLs.

**The API never executes background work.** `POST /tasks/…` writes `sync_jobs` rows and returns
`202` with a `Location` header; the scheduler picks them up within seconds. This keeps the web
process free of implicit schedulers, and means "run now" behaves identically whether it came
from the UI, an operator, or qBittorrent's completion hook.

Because the two processes write one file each, records never interleave on disk and a rotation in
one cannot move the other's history. The reader merges the two files by time, which is what makes a
request's activity view complete: the API logs accepting the request and the scheduler logs the work
it queued. See [`../services/backend/docs/tasks.md`](../services/backend/docs/tasks.md).

The API also logs its own requests rather than leaving that to uvicorn, whose loggers do not
propagate into Loguru — so a request and the work it went on to trigger are both on disk, each
tagged with the process that wrote it.

## The contract

`openapi.yaml` at the repo root is the single source of truth for the HTTP surface. Three
consumers:

| Consumer | How it uses the spec |
| --- | --- |
| Backend | `tests/api/test_openapi_contract.py` asserts FastAPI's generated spec covers every operation in the document. Pydantic schemas in `src/schemas/` mirror it by hand — there is no Python codegen. |
| Frontend | `npm run codegen` regenerates `src/lib/api/generated/types.ts` with `openapi-typescript`. `src/types.ts` re-exports the schemas the app uses. |
| Mock server | `services/frontend/mock-server/` implements the same document, and serves it at `/openapi.yaml`. |

The spec's `servers` entry is `/api/v1`, and FastAPI mounts every router under that same
`API_PREFIX` (`src/api/paths.py`), so a path in the spec is the app's path minus the prefix. Only
`/ping` lives outside it, unauthenticated and out of the contract, as in the \*arr apps.

## Authentication and authorization

Every request carries one of two credentials: an `Authorization: Bearer` access token (a human
session, 15 minutes, issued by `/auth/login`) or the service key (long-lived, always admin —
for the bot and similar integrations, not bound to any particular user), sent as an `X-Api-Key`
header or, as the \*arr apps also accept it, an `?apikey=` query parameter. nginx logs that
parameter as `(removed)` and uvicorn runs without an access log, so it never reaches a log. Both resolve to
the same `Principal` (`src/application/use_cases/auth/permissions.py`), which is what every route
depends on via `require_user` / `require_admin` / `require_permission(...)` — see
[`backend.md`](backend.md#auth-and-permissions).

A session's refresh token is the one piece of this that is not a bearer token: it lives in an
httpOnly cookie (`releasarr_refresh`, path `<url base>/api/v1/auth`, set by `POST /auth/login|refresh`), so
`services/frontend/src/lib/api/client.ts` never touches it directly. It reads the access token
from memory instead, and reacts to a `401` by refreshing once and retrying. That refresh is the
client's `refreshSession()`, used by `AuthProvider`'s bootstrap too, so however many requests 401
at once — or however many times React StrictMode mounts the provider — the server is asked to
rotate the cookie once. See [`frontend.md`](frontend.md#auth).

Permissions are flat and per-user, not role hierarchies: `role` is `admin` or `user`, and four
independent booleans (`view all requests`, `tasks`, `indexers`, `logs`) plus a root-folder
allow-list apply only to `user`. An admin bypasses every one of them. `media_requests.owner_user_id`
and `media_requests.root_folder_path` are the data this all gates (a user reaches their own requests
and those in their folders), releases included, through the requests they serve — NULL for a request no human owns (everything
`sonarr_sync`/`radarr_sync` create, plus anything added via the service key), set once at
creation for anything a signed-in user adds, and reassignable afterwards only by an admin. See
[`data-model.md`](data-model.md#ownership-and-permissions).

Before any of this exists, `GET /auth/setup` reports whether a first admin still needs to be
created; the frontend's `RequireAuth` sends a browser there instead of `/login` until one has
been.

## Backend layers

Dependencies point inward. Nothing in `application/` may import FastAPI, SQLAlchemy models, or
`infrastructure/`.

```
src/
  api/               FastAPI routers, auth dependency, exception handlers.
                     Thin: schema → command → use case → DTO → schema.
  schemas/           Pydantic models at the HTTP boundary. All extend APIModel.
  application/
    use_cases/       One class per operation, grouped by area.
                     commands.py (input) / dto.py (output) / mappers.py / exceptions.py
    interfaces/      Protocols the use cases depend on, plus the record dataclasses
                     those protocols pass around.
    queries/         Read models that bypass use cases (logs, release summary).
    utility/         Torrent name parsing, file matching, language codes, UNSET sentinel.
  infrastructure/    The implementations: sonarr/, radarr/, prowlarr/, qbittorrent/,
                     tvdb/, tmdb/, http/ (BaseHttpClient), logs/ (file reader),
                     and the SQLAlchemy repositories.
  domain/            models.py (ORM entities) and enums.py. No behaviour.
  db/                Declarative Base, DBManager (session/transaction), repository base.
  tasks/             Task step implementations, the scheduler worker, a Typer CLI.
  core/              container.py (DI composition root) and logging.py.
  settings/          AppSettings (pydantic-settings, RELEASARR_ prefix).
```

Two properties this buys, both load-bearing:

**Integrations degrade rather than crash.** Because ports are `Protocol`s, an unconfigured
provider still arrives as an object that reports `is_configured`, so no call site handles `None`
and nothing pretends to work in its place. The app boots and the UI works; only grabbing and
downloading are inert, and they say so.

**Use cases are testable without HTTP or a database.** `tests/fakes.py` provides protocol
implementations backed by dicts, so use case tests construct the class directly.

## Frontend structure

Feature-sliced. Each slice owns its endpoints and its React Query keys.

```
src/
  features/
    requests/    api.ts, queries.ts, filtering.ts, useRequestFilters.ts,
                 localization.ts, pages/, components/
    releases/    api.ts, queries.ts, components/, fileMapping/
    discover/    api.ts, queries.ts, keys.ts, pages/, components/
    tasks/       api.ts, queries.ts, pages/  (also hosts useSyncWatcher)
    logs/        api.ts, queries.ts, services.ts, useLogFilters.ts,
                 pages/ (one merged stream), components/, LogsModal.tsx
  components/    Shared presentational pieces (StatusBadge, Panel, ResponsiveModal, …)
  lib/           api/client.ts (the only fetch wrapper), api/generated/, i18n.ts, queryClient.ts
  utils/         formatters, files, errors, status (the one place status colors live)
  hooks/         useIsMobile
  locales/       resources.ts — en + ru in one file
  router.tsx     Routes, lazy loading, loaders that warm the query cache
  App.tsx        AppShell, nav, useSyncWatcher
```

`queryClient.ts` sets a global `staleTime` of 30s. Polling is deliberately narrow: only
`features/tasks/queries.ts` sets `refetchInterval` (2s for active jobs, 10s for scheduled
tasks). `useSyncWatcher`, mounted once in `AppLayout`, watches those jobs and invalidates
`requestKeys.all` / `releaseKeys.all` when one finishes — which is how a completed background
import shows up in the UI without every page polling.

## How a request flows end to end

1. **`sonarr_sync` / `radarr_sync`** reconcile `media_requests` with the *arr libraries
   themselves: every monitored season of every series and every monitored movie is a request,
   including the ones nothing is currently missing from. TVDB/TMDB metadata is fetched only for
   rows with no localizations stored. Uniqueness is `(sonarr_series_id, season_number)` for
   series and `radarr_movie_id` for movies. The sweep owns both ends of the lifecycle: a season
   whose aired episodes all hold files reads as `completed`, one that is still airing stays on
   `pending`, and a request whose season or movie the *arr no longer monitors — or no longer
   has — is deleted. An empty library answer is distrusted and prunes nothing, because the
   likelier reading is an *arr mid-restart.
2. **A human picks a release.** `GET /releases/search` proxies Prowlarr;
   `POST /requests/{id}/releases/download` hands the magnet or `.torrent` to qBittorrent and
   writes a `releases` row plus a `release_request_links` row. `ReleaseGrabFinalizer` marks the
   request `downloading` and runs the auto-mapper.
3. **`release_sync`** refreshes progress, speeds, seeders, and status from qBittorrent every 30
   seconds. A release becomes `completed` when qBittorrent reports full progress *and* a
   completion timestamp — a finished torrent keeps seeding, so its reported state alone cannot
   be used. One the export has already imported no longer counts as in flight, so a torrent
   that is only still there to seed cannot hold its request on `downloading`.
4. **Files get mapped.** `PUT /releases/{id}/files/mapping` stores, per file, a request plus
   (for series) a season and episode. `GET …/mapping/suggestions` offers the auto-mapper's
   guesses; the human confirms or overrides. Saving mappings for an already-finished release
   queues an `export` immediately rather than waiting out the interval.
5. **`export`** takes releases that are finished and not yet exported, resolves the download
   directory from qBittorrent, and calls Sonarr's and Radarr's manual import commands with
   absolute paths. It then asks both apps whether they now hold the request in full, and only
   closes the request if they say yes. Every request the import actually carried files for is
   stamped with an `exported_at`, including the ones that stay open because the release only
   covered part of a season. The release sync queues a run as soon as it sees a download turn
   completed, so the five-minute interval is a fallback rather than the main path.
6. **`regrab`** re-searches Prowlarr for tracked releases, compares info hashes, and
   re-downloads when the indexer has replaced the torrent (repacks), putting the release back to
   `downloading` so the export queue cannot import the files the replacement is still replacing.
   The check on one release lives in `ReleaseRegrapper`
   (`application/use_cases/releases/regrab.py`), which the sweep runs over every candidate and
   `POST /requests/{id}/releases/refresh` runs over one request's — together with reading that
   request's releases back from qBittorrent, and settling its status, freshness and overlap
   warnings. Refresh is what both halves of a release's life need, scoped to a request and
   without waiting out the task intervals; it needs both integrations, so it answers 503 rather
   than doing half the job. The answer says what each release came to (`checks`), and
   `?release_id=` narrows both passes to one release.

   A re-grab also reads the replacement torrent's file list, because the release it rewrites is
   the row the export imports by: files the release already had keep their mappings, files the
   replacement adds are automapped on their own, and a replacement that does not carry a stored
   file is refused before anything is queued. See
   [`services/backend/docs/file-mapping.md`](../services/backend/docs/file-mapping.md#re-grabbing-a-release).

   The sweep itself is paced because trackers throttle a client that asks too much at once: each
   indexer gets a per-run allowance, computed so its backlog spreads evenly over five runs unless
   a ceiling binds, and each run takes the releases that have waited longest
   (`releases.regrab_checked_at`). Two checks against the same indexer are additionally kept a
   delay apart. A release only its own indexer can be asked about is skipped when Prowlarr no
   longer lists that indexer, rather than searched for unscoped. See
   [`services/backend/docs/tasks.md`](../services/backend/docs/tasks.md#re-grab-pacing).

Ordering matters: `export` can only import what `release_sync` has already marked completed,
which is why a `sync_all` queues them in that order.

## Deployment

`.github/workflows/ci.yml` runs lint, typecheck, tests, migrations on SQLite and Postgres, and
an image build on every push and pull request. Pushing a `v*` tag runs
`.github/workflows/release.yml`, which reruns CI, checks the tag against the version in the
source, and publishes the multi-arch image to `ghcr.io` with a GitHub release. The release
steps are in [`CONTRIBUTING.md`](../CONTRIBUTING.md#releasing).
