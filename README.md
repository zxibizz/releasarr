# Releasarr

[![CI](https://github.com/zxibizz/releasarr/actions/workflows/ci.yml/badge.svg)](https://github.com/zxibizz/releasarr/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Image](https://img.shields.io/badge/ghcr.io-zxibizz%2Freleasarr-blue?logo=docker)](https://github.com/zxibizz/releasarr/pkgs/container/releasarr)

**A hands-on companion for Sonarr and Radarr: pick the release yourself, map its files to episodes, and let Releasarr import the result back into your library.**

<p align="center">
  <img src="docs/screenshots/requests.png" alt="The Releasarr requests dashboard, showing movie and series requests with their download status" width="900">
</p>

Sonarr and Radarr are excellent right up to the point where a release does not fit their
assumptions. A season pack numbered by absolute episode, a dual-audio rip from a tracker with
its own naming, a file layout the import parser cannot read — and the automation quietly gives
up, leaving you to shuffle files around by hand.

Releasarr is the manual path, made pleasant. It takes what Sonarr and Radarr monitor,
searches Prowlarr for it, downloads through qBittorrent, lets you say exactly which file is
which episode, and then hands the result back through Sonarr and Radarr's own manual import.
Your library managers stay the source of truth; Releasarr just handles the awkward middle.

> **Heads up:** this is a personal project, built for one person's setup and shared publicly
> because someone else might find it useful. There is no support promise and no stability
> guarantee — read the code before pointing it at a library you care about.

## Contents

- [Screenshots](#screenshots)
- [What it does](#what-it-does)
- [How a request flows through the system](#how-a-request-flows-through-the-system)
- [Requirements and limitations](#requirements-and-limitations)
- [Getting started](#getting-started)
- [Configuration](#configuration)
- [Upgrading](#upgrading)
- [Development](#development)
- [Architecture](#architecture)
- [Further reading](#further-reading)
- [Credits and disclaimer](#credits-and-disclaimer)

## Screenshots

The screenshots below come from the frontend's mock API, so the data is fictional but every
screen is the real UI. `npm run screenshots` in `services/frontend/` retakes them.

### Following a download

Each request opens onto its releases, with live progress, speeds, seeders, and share ratio
pulled from qBittorrent.

![A movie request page showing a release downloading at 67% with transfer stats and file actions](docs/screenshots/request-detail.png)

### Choosing a release

Search Prowlarr from inside the request, sorted by age, size, seeders, or leechers, and filtered
by release group. Nothing is grabbed until you say so.

![Indexer search results for a movie, listing three candidate releases with quality, age, size and seeder counts](docs/screenshots/release-search.png)

### Mapping files to episodes

The part that makes the rest worthwhile. Every file in a release gets an explicit request,
season, and episode, with bulk-apply, in-order numbering, and server-side suggestions to do the
boring cases for you.

![The file mapping editor, assigning each file in a season pack to a specific season and episode](docs/screenshots/file-mapping.png)

### Adding new media

Search TVDB and TMDB together, then add straight into Sonarr or Radarr. Seasons already in your
library are shown as such, so you only ask for what is genuinely missing.

![The season picker for a series already in Sonarr, showing which seasons are requested, downloaded, or still available](docs/screenshots/discover-seasons.png)

### Watching the machinery

Every recurring task reports its interval, last run, duration, and next run. Manual and
download-client-triggered runs land in a queue you can expand for per-job output and logs.

![The system tasks page, listing five scheduled tasks and a queue of running jobs](docs/screenshots/tasks.png)

### Indexer health

Prowlarr's indexers are listed with their health, protocol, and when each one last failed, and
can be tested from the UI. A search fans out one request per indexer, so one that is down costs
you its results rather than the whole search — and says so.

![The indexers page, listing four indexers with healthy, blocked, degraded, and disabled health badges](docs/screenshots/system-indexers.png)

### Accounts and access

A sign-in per person. Every request belongs to whoever added it, or to nobody when a sync
created it, and a user reaches only what their permissions and root-folder allow-list cover.
Admins manage the accounts here, next to the service API key that integrations authenticate
with.

![The users page, listing an admin and a restricted account above the service API key](docs/screenshots/system-users.png)

## What it does

| Feature | What it means |
| --- | --- |
| **Requests from your library** | Every season Sonarr monitors and every movie Radarr monitors becomes a request — including the ones already complete — enriched with TVDB and TMDB metadata. |
| **Indexer search on demand** | Search Prowlarr per request, or paste a magnet link or upload a `.torrent` yourself. |
| **Indexer health** | Each indexer's health, protocol, priority, and last failure, testable from the UI. A search fans out per indexer, so one that is down costs you its results, not the search. |
| **Download management** | Add, pause, resume, and remove torrents in qBittorrent without leaving the request. |
| **Explicit file mapping** | Say which file is which episode. Suggestions and bulk tools cover the easy cases; you stay in control of the rest. |
| **Import back to the \*arrs** | Finished downloads are handed to Sonarr and Radarr's manual import with absolute paths, and requests close once those apps confirm they hold the media in full. A torrent that finishes is queued for import the moment the release sync sees it, not at the next sweep. |
| **Repack detection** | Releases the indexer has since replaced are re-downloaded automatically — every ten minutes in the background, or on demand from a release list's refresh button, which also pulls the latest download progress. Background checks are capped per indexer per run and spaced out in time, so a large library does not arrive at one tracker as a burst. The replacement's own file list is read back: files the release already had keep their mappings, new ones are mapped on their own, and a torrent that dropped a file is refused rather than grabbed. |
| **Request warnings** | A regrab whose indexer has since gone, a release its indexer no longer lists, files a replacement added that could not be mapped, a replacement missing files the release already has, or two files claiming the same episode, are surfaced on the request rather than left to be noticed later. |
| **Bilingual UI** | English and Russian interface, with titles and overviews fetched in whichever metadata languages you configure. |
| **Operational visibility** | Structured logs, filterable by request or by task, readable from the UI. |
| **Accounts and access** | One sign-in per person, with requests owned by whoever added them. Permissions and a root-folder allow-list decide what a user reaches; admins manage both accounts and the service API key. |

## How a request flows through the system

```
    Sonarr / Radarr                  you                    Prowlarr
   ┌────────────────┐        ┌──────────────────┐        ┌──────────┐
   │   monitored    │───────▶│  media request   │───────▶│  search  │
   │ season / movie │  sync  │                  │  pick  └────┬─────┘
   └────────────────┘        └──────────────────┘             │
           ▲                                                  ▼
           │                                          ┌───────────────┐
           │                                          │  qBittorrent  │
           │                                          └───────┬───────┘
           │                                                  │ progress
           │                     ┌──────────────────┐         ▼
           │                     │   file mapping   │◀── release + files
           │                     │ file → episode   │
           │                     └────────┬─────────┘
           │      manual import           │
           └──────────────────────────────┘
```

Five background tasks keep this moving, all defined in one place and run by a worker process
that is deliberately separate from the web server:

| Task | Default interval | What it does |
| --- | --- | --- |
| `sonarr_sync` | 60m | Reconcile requests with the seasons Sonarr monitors |
| `radarr_sync` | 60m | Reconcile requests with the movies Radarr monitors |
| `release_sync` | 30s | Refresh download progress and state from qBittorrent |
| `export` | 5m | Import finished releases into Sonarr and Radarr |
| `regrab` | 60m | Re-download releases the indexer has since replaced |

The order matters: `export` can only import releases that `release_sync` has already marked
completed.

## Requirements and limitations

| Service | API it talks to | Needed for |
| --- | --- | --- |
| Sonarr | `/api/v3` — Sonarr v4, and v3 which serves the same API | Series requests and import |
| Radarr | `/api/v3` — Radarr v3 and later | Movie requests and import |
| Prowlarr | `/api/v1` | Searching indexers |
| qBittorrent | Web API `/api/v2` — 4.x and 5.x | Downloading |
| TheTVDB | v4, with your own API key | Series metadata and search |
| TMDB | v3, with your own API key | Movie metadata and search |

Worth knowing before you install it:

- **Torrents only, through qBittorrent only.** There is no Usenet support and no other download
  client.
- **It complements Sonarr and Radarr's automatic grabbing rather than replacing it.** Nothing is
  downloaded until someone picks a release.
- **The interface is in English and Russian.**

## Getting started

You will need Docker, plus Sonarr and/or Radarr already running. Prowlarr and qBittorrent are
still worth configuring — without them Releasarr boots and you can look around, but searching
indexers and grabbing releases report themselves as unavailable rather than silently doing
nothing.

The image is published for `linux/amd64` and `linux/arm64` as `ghcr.io/zxibizz/releasarr`.
The \*arr apps can run anywhere Releasarr can reach over HTTP — another machine, a NAS, bare
metal or containers. Copy [`compose.example.yaml`](compose.example.yaml) to `compose.yaml` and
start it:

```bash
curl -fsSLo compose.yaml https://raw.githubusercontent.com/zxibizz/releasarr/master/compose.example.yaml
docker compose up -d
```

Or, without compose:

```bash
docker run -d --name releasarr --restart unless-stopped \
  -p 8050:8050 \
  -e PUID=1000 -e PGID=1000 -e TZ=Etc/UTC \
  -v "$PWD/releasarr-config:/config" \
  ghcr.io/zxibizz/releasarr:0.19.0
```

Open **http://\<host\>:8050**. The first visit lands on a one-time setup screen that creates the
admin account; after that, **Settings** is where everything else goes, the way it is in the \*arr
apps: Sonarr, Radarr and Prowlarr by the address their own UI opens on (`http://sonarr:8989`,
URL base included if they have one) and their API key, qBittorrent by its Web UI address and
login, and the TVDB and TMDB keys. The container itself needs nothing beyond `PUID`, `PGID` and
`TZ`; anything in Settings can still be pinned from the environment instead — see
[Configuration](#configuration).

One container runs the whole thing: nginx serves the frontend and proxies the API under
`/api/v1/`, Alembic migrates on boot, and the scheduler worker runs alongside uvicorn. All three are
supervised by s6-overlay, so a process that dies is restarted on its own, and a failed migration
stops the container instead of leaving it half up. Every line in `docker logs releasarr` is
tagged with the service that wrote it — `[api]`, `[scheduler]`, or `[nginx]`. For Postgres, or
to run the scheduler in a container of its own, use
[`compose.split.example.yaml`](compose.split.example.yaml) instead.

A few things worth knowing before you point it at real data:

- **qBittorrent and Sonarr/Radarr must agree on paths.** Releasarr never opens a media file
  itself — it hands Sonarr and Radarr's manual import the absolute paths qBittorrent reports.
  Those paths have to resolve to the same files wherever Sonarr and Radarr run, which is the same
  rule Sonarr and Radarr's own download handling already needs. Releasarr needs no download or
  library mounts.
- **Everything Releasarr keeps is in `/config`**: the SQLite database, the logs, and
  `auth-secret`, the key that signs sign-in tokens. It is generated on first start unless
  `RELEASARR_AUTH_SECRET` is set; treat it like any other credential. The container writes all
  of it as `PUID`:`PGID`.
- **Over plain HTTP, sign-in just works.** Behind a TLS reverse proxy, set
  `RELEASARR_AUTH_COOKIE_SECURE=true` so the session cookie is never sent unencrypted. Either
  way, do not port-forward it — see [`SECURITY.md`](SECURITY.md).
- **Every route needs a signed-in session**, or, for scripts, the service API key, which an
  admin finds under **Users** — sent as an `X-Api-Key` header or an `?apikey=` query parameter,
  as with the \*arr apps. `GET /api/v1/system/status` describes the instance, and `GET /ping`
  answers without either, for uptime monitors.
- **Behind a reverse proxy on a path** such as `https://example.com/releasarr`, set
  **Settings → General → URL base** to `/releasarr` (or `RELEASARR_URL_BASE`) and restart the
  container. Proxy the whole path through unchanged, as you would for Sonarr's URL base.

Releasarr also **installs as an app**. Use *Install* in Chrome on Android or *Add to Home Screen*
in Safari on iOS, and it launches in its own window and opens without a connection. Two caveats
worth knowing: a service worker only runs in a secure context, so installation and offline support
need `https://` — a TLS reverse proxy in front of the container — or `http://localhost`; on a plain
`http://<lan-ip>:8050` the app works but the manifest is inert. And no API response is ever cached,
so offline means the app shell and an explanation, not your requests.

## Configuration

Releasarr is configured the way the \*arr apps are: in the **Settings** area of the UI, which
stores its values in the database under `/config` and applies them without a container restart
(the few that need one, like the URL base, say so). The environment (variables with a
`RELEASARR_` prefix, or a `.env` file) is an override layer on top, and the only way to set
anything before the first boot. A value set in the environment always wins: such a field renders
read-only in the UI, marked *Set by environment*, so a redeployed container keeps meaning what
its `.env` says. The tables below list the environment variables and their defaults.

### Container

Read by the image's init scripts rather than by Releasarr itself, so none of them appear in the
Settings area.

| Variable | Default | Description |
| --- | --- | --- |
| `PUID` / `PGID` | `1000` | The user and group the API and scheduler run as, and that own everything under `/config` |
| `TZ` | `Etc/UTC` | Time zone for log timestamps |
| `RELEASARR_MODE` | `all` | `all` runs everything; `web` runs the UI and API without the scheduler; `worker` runs only the scheduler. Split modes need Postgres — see [`compose.split.example.yaml`](compose.split.example.yaml) |

### Core

| Variable | Default | Description |
| --- | --- | --- |
| `RELEASARR_AUTH_SECRET` | *(generated in the container)* | Signs access tokens. The container generates one into `/config/auth-secret` when unset; run directly, the app fails to start without it. |
| `RELEASARR_URL_BASE` | *(empty)* | Path to serve under behind a reverse proxy, e.g. `/releasarr`. Takes effect on restart |
| `RELEASARR_DATABASE_URL` | `sqlite+aiosqlite:////config/releasarr.db` in the image, `sqlite+aiosqlite:///./releasarr.db` run directly | Async SQLAlchemy URL; `postgresql+asyncpg://…` also works |
| `RELEASARR_API_HOST` | `0.0.0.0` | Uvicorn bind host when run directly |
| `RELEASARR_API_PORT` | `8001` | Uvicorn bind port when run directly (the image uses 8000 behind nginx) |
| `RELEASARR_LOG_LEVEL` | `INFO` | Console log level; the file sink always keeps at least INFO |
| `RELEASARR_LOG_JSON` | `false` | Emit JSON logs |
| `RELEASARR_LOG_FILE` | `/config/logs/backend.log` in the image, `.logs/backend.log` run directly | The API process's log file, rotated at 10 MB |
| `RELEASARR_SCHEDULER_LOG_FILE` | `/config/logs/scheduler.log` in the image, `.logs/scheduler.log` run directly | The scheduler's own log file, rotated the same way |
| `RELEASARR_LOG_HISTORY_FILES` | `3` | How many rotated files the logs view reaches back through in each file |
| `RELEASARR_DEFAULT_PAGE_SIZE` | `20` | Default page size |
| `RELEASARR_MAX_PAGE_SIZE` | `100` | Largest page size a client may ask for |

### Auth

| Variable | Default | Description |
| --- | --- | --- |
| `RELEASARR_AUTH_ACCESS_TOKEN_TTL_SECONDS` | `900` | Access token lifetime |
| `RELEASARR_AUTH_REFRESH_TOKEN_TTL_SECONDS` | `86400` | Refresh token lifetime for a normal login |
| `RELEASARR_AUTH_REFRESH_REMEMBER_TTL_SECONDS` | `2592000` | Refresh token lifetime with "remember me" checked |
| `RELEASARR_AUTH_COOKIE_SECURE` | `false` | Mark the refresh cookie `Secure`. Turn on behind a TLS reverse proxy; over plain HTTP the browser drops the cookie and sign-in never sticks |
| `RELEASARR_AUTH_COOKIE_SAMESITE` | `lax` | Refresh cookie `SameSite` attribute |
| `RELEASARR_AUTH_MAX_FAILED_LOGINS` | `10` | Failed attempts before an account is locked |
| `RELEASARR_AUTH_LOCKOUT_SECONDS` | `900` | Lockout duration once the limit above is hit |
| `RELEASARR_AUTH_REFRESH_REUSE_GRACE_SECONDS` | `15` | How long a just-rotated refresh token is forgiven as a client racing itself |

### Sonarr and Radarr

| Variable | Default | Description |
| --- | --- | --- |
| `RELEASARR_SONARR_URL` | `http://localhost:8989` | Sonarr's address, URL base included |
| `RELEASARR_SONARR_API_KEY` | *(empty)* | Sonarr API key |
| `RELEASARR_RADARR_URL` | `http://localhost:7878` | Radarr's address, URL base included |
| `RELEASARR_RADARR_API_KEY` | *(empty)* | Radarr API key |
| `RELEASARR_SONARR_QUALITY_PROFILE_ID` | *(first reported)* | Profile used when adding a series |
| `RELEASARR_RADARR_QUALITY_PROFILE_ID` | *(first reported)* | Profile used when adding a movie |

Sonarr and Radarr refuse an add without a quality profile even though Releasarr never grabs by
one, so the first profile they report is used unless you pick one.

### Metadata providers

| Variable | Default | Description |
| --- | --- | --- |
| `RELEASARR_TVDB_API_KEY` | *(empty)* | TVDB v4 API key, for series metadata |
| `RELEASARR_TMDB_API_KEY` | *(empty)* | TMDB API key, for movie metadata |
| `RELEASARR_TVDB_BASE_URL` | `https://api4.thetvdb.com/v4` | TVDB API base |
| `RELEASARR_TMDB_BASE_URL` | `https://api.themoviedb.org/3` | TMDB API base |
| `RELEASARR_METADATA_LANGUAGES` | `("eng",)` | Languages to fetch titles and overviews in, as ISO 639-2 codes in order of preference, e.g. `["eng", "rus"]` |

### Prowlarr

| Variable | Default | Description |
| --- | --- | --- |
| `RELEASARR_PROWLARR_URL` | *(empty — required to search)* | Prowlarr's address, URL base included |
| `RELEASARR_PROWLARR_API_KEY` | *(empty)* | Prowlarr API key |
| `RELEASARR_PROWLARR_CATEGORIES` | *(all)* | Indexer category IDs to restrict searches to |
| `RELEASARR_PROWLARR_TIMEOUT` | `20.0` | Request timeout in seconds |
| `RELEASARR_PROWLARR_SEARCH_TIMEOUT` | `40.0` | Timeout in seconds for a single indexer's search, fanned out one per indexer; not retried |
| `RELEASARR_PROWLARR_INDEXER_SEARCH_TIMEOUT` | `45.0` | Timeout in seconds when the UI searches one indexer on its own, showing each indexer's results as they arrive; not retried |
| `RELEASARR_PROWLARR_SEARCH_RETRIES` | `1` | Retries per indexer after an error (not a timeout) before it is reported as failed |
| `RELEASARR_PROWLARR_SEARCH_CONCURRENCY` | `5` | Maximum indexers searched at once |

### RuTracker

| Variable | Default | Description |
| --- | --- | --- |
| `RELEASARR_RUTRACKER_URL` | `https://rutracker.org` | RuTracker's address, or a mirror's; topic pages are read from here |

### qBittorrent

| Variable | Default | Description |
| --- | --- | --- |
| `RELEASARR_QBITTORRENT_URL` | *(empty — required to download)* | qBittorrent Web UI address |
| `RELEASARR_QBITTORRENT_USERNAME` | *(empty)* | Web UI username |
| `RELEASARR_QBITTORRENT_PASSWORD` | *(empty)* | Web UI password |
| `RELEASARR_QBITTORRENT_SAVE_PATH` | *(client default)* | Override where torrents are saved |
| `RELEASARR_QBITTORRENT_CATEGORY` | *(none)* | Category to add torrents under |
| `RELEASARR_QBITTORRENT_TAG_PREFIX` | *(none)* | Prefix for tags applied to Releasarr's torrents |
| `RELEASARR_QBITTORRENT_PAUSED` | `false` | Add torrents paused |
| `RELEASARR_QBITTORRENT_TIMEOUT` | `15.0` | Request timeout in seconds |
| `RELEASARR_RELEASE_MISSING_GRACE_SECONDS` | `900` | How long a torrent may be absent from qBittorrent before its release is failed |
| `RELEASARR_MAX_REGRABS_PER_INDEXER_PER_EXECUTION` | `20` | How many releases one re-grab run may check from a single indexer |
| `RELEASARR_REGRAB_INDEXER_DELAY_SECONDS` | `2.0` | Minimum gap between two re-grab checks on the same indexer |

Both re-grab settings are editable at runtime under **Settings → Tasks**.

## Upgrading

Pin the image to a version (`ghcr.io/zxibizz/releasarr:0.19.0`), read the
[changelog](CHANGELOG.md) for the releases in between, then bump the tag and
`docker compose up -d`. Migrations run on start, and a failed one stops the container rather
than serving against a half-migrated database. [`docs/upgrading.md`](docs/upgrading.md) covers
the tag scheme, backups, and moving an install from before 0.10.0 onto the `/config` layout.

## Development

The two halves run independently, and the frontend ships with a mock API so you can work on the
UI without a backend, a library, or a tracker. From the repository root, `make setup` installs
both and `make check` runs everything CI does; [`CONTRIBUTING.md`](CONTRIBUTING.md) has the
rest.

### Frontend

```bash
cd services/frontend
npm install
npm run dev:mock
```

That starts an Express mock of the OpenAPI contract on port 8001 and the Vite dev server on
port 3000. Open http://localhost:3000. All the screenshots in this README were taken against
it, and the mock's seeded accounts are `admin`/`admin` and `user`/`user`.

| Script | Purpose |
| --- | --- |
| `npm run dev:mock` | Dev server plus mock API |
| `npm run dev` | Dev server only, against `VITE_API_URL` |
| `npm test` | Vitest suite |
| `npm run lint` | ESLint |
| `npm run codegen` | Regenerate API types from `openapi.yaml` |
| `npm run screenshots` | Recapture the images above — see `services/frontend/docs/screenshots.md` |

### Backend

```bash
cd services/backend
uv sync
uv run alembic upgrade head
uv run fastapi dev src/api/app.py
```

The scheduler is a separate process, by design — nothing recurring runs inside the web server:

```bash
uv run python -m src.tasks.scheduler_service
```

A one-off run of any task is queued over the API: `POST /tasks/run/{kind}`.

| Command | Purpose |
| --- | --- |
| `uv run pytest` | Test suite |
| `uv run ruff check ./src` | Lint (what CI runs) |
| `uv run ruff format ./src` | Format |
| `uv run mypy src` | Type check |

### Both halves in Docker

If you would rather not install Python and Node locally, there is a development stack that
reloads on edit:

```bash
docker compose -f docker-compose.dev.yaml up --build
```

The UI is on **http://localhost:3000** and the API on **http://localhost:8000**, with the
scheduler in its own container as in production. Source is bind-mounted, so host edits reload in
place — uvicorn's `--reload` for the API, watchfiles for the scheduler, Vite's HMR for the UI.
Only a dependency change needs `--build` again. Vite proxies `/api` to the backend, the same
prefix nginx serves it under in production, so the browser stays on a single origin.

Two things to know before bringing it up: it reads the same `.env` as the backend run directly
(copy [`.env.example`](.env.example)), and keeps its SQLite database at
`services/backend/releasarr.db`. Bringing it up starts syncing against whichever Sonarr,
Radarr, and Prowlarr that `.env` points at.

## Architecture

[`openapi.yaml`](openapi.yaml) is the contract, and both sides are generated from or checked
against it: the frontend's types come from `npm run codegen`, and the backend has contract tests
that compare its routes to the spec. The mock API implements the same document, which is why
UI work against mocks stays honest.

The backend is layered, with dependencies pointing inward:

```
api/             FastAPI routers, auth, error handling — no business logic
application/
  use_cases/     One class per operation: requests, releases, discover, tasks, logs
  interfaces/    Protocols the use cases depend on
  utility/       Torrent name parsing, file matching, localization
infrastructure/  The implementations: Sonarr, Radarr, Prowlarr, qBittorrent, TVDB,
                 TMDB, SQLAlchemy repositories, log file reading
domain/          SQLAlchemy entities and enums
tasks/           Standalone task runners, the scheduler worker, and a Typer CLI
core/            Dependency-injection container and Loguru setup
```

Two consequences worth calling out. Integrations are addressed through protocols, so a Prowlarr
or qBittorrent that is not set up degrades rather than crashing the app — it reports
`is_configured` and the endpoint that needs it says so. And the scheduler lives outside the ASGI
app entirely: the API only ever writes rows to `sync_jobs`, and the worker claims them within a
few seconds.

The frontend is feature-sliced — `auth`, `requests`, `releases`, `discover`, `tasks`,
`indexers`, `logs`, `users` — with each feature owning its API calls and its React Query keys,
and a single `apiRequest` wrapper as the only place HTTP happens. Route loaders warm the query
cache so pages have data on first paint.

### Stack

| Layer | Choices |
| --- | --- |
| **Backend** | Python 3.12+, FastAPI, SQLAlchemy 2.0 async, Alembic, Pydantic 2, httpx, Loguru, Typer, `uv` |
| **Frontend** | React 19, Vite, TypeScript, Mantine 9, TanStack Query 5, React Router 7, i18next |
| **Storage** | SQLite by default, PostgreSQL via `asyncpg` |
| **Packaging** | One Docker image: s6-overlay supervising nginx + uvicorn + scheduler worker, or split into web and worker containers |

## Further reading

- [`docs/upgrading.md`](docs/upgrading.md) and [`docs/troubleshooting.md`](docs/troubleshooting.md) — running it: tags, backups, moving from an older layout, and the problems people actually hit
- [`CHANGELOG.md`](CHANGELOG.md) — what changed in each release
- [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`SECURITY.md`](SECURITY.md) — sending a change, and reporting a vulnerability
- [`docs/`](docs/README.md) — developer documentation: architecture, backend and frontend conventions, data model, testing
- [`AGENTS.md`](AGENTS.md) — the short orientation, and the rules that matter most when changing this code
- [`openapi.yaml`](openapi.yaml) — the API contract
- [`services/backend/docs/tasks.md`](services/backend/docs/tasks.md) — background tasks, the scheduler, job queueing, and log filtering in detail
- [`services/frontend/README.md`](services/frontend/README.md) — frontend conventions and the file mapping internals

## Credits and disclaimer

Series metadata comes from [TheTVDB](https://thetvdb.com) and movie metadata from
[TMDB](https://www.themoviedb.org). This product uses the TMDB API but is not endorsed or
certified by TMDB.

Releasarr is an independent project, not affiliated with Sonarr, Radarr, Prowlarr, qBittorrent,
TheTVDB or TMDB. It hosts no content and indexes nothing itself; what you download through it,
and whether you are allowed to, is up to you.
