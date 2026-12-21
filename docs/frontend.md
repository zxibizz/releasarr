# Frontend guide

Concrete patterns for `services/frontend/`. Paths are relative to `services/frontend/`. See
[`architecture.md`](architecture.md) for how the slices fit together, and
[`../services/frontend/README.md`](../services/frontend/README.md) for the file-mapping
internals.

## Stack

React 19 + Vite + TypeScript, Mantine 9 for UI, TanStack Query 5 for server state, React Router
7 for routing, i18next for strings. npm, `package-lock.json`. Dark mode only —
`forceColorScheme="dark"` in `src/main.tsx`, no toggle.

`@/` aliases `src/` in both `vite.config.ts` and `tsconfig.json`. TypeScript is strict with
`noUnusedLocals` and `noUnusedParameters`; `npm run build` runs `tsc --noEmit` first.

## The HTTP layer

Everything goes through one wrapper, `src/lib/api/client.ts`:

```typescript
apiRequest<T>(path: string, options?: {
  method?: 'GET' | 'POST' | 'PATCH' | 'PUT' | 'DELETE';
  body?: unknown;
  query?: Record<string, string | number | boolean | undefined | null>;
  signal?: AbortSignal;
}): Promise<T>
```

It resolves the base URL from `VITE_API_URL` (default `http://localhost:8001/api`), attaches
`Authorization: Bearer <token>` from an in-memory access token (never `localStorage` — see
"Auth" below), sends `credentials: 'include'` so the httpOnly refresh cookie travels with every
request, drops empty query values, and normalizes every failure into an `ApiError` carrying
`status` and `details`. An empty body yields `undefined`, so `apiRequest<void>(…)` works for
204s; a 202 is an ordinary success whose JSON body is returned.

A 401 from anything other than `/auth/login|refresh|setup|logout` triggers exactly one shared
`POST /auth/refresh` — `refreshSession()` in the same module is the *only* way a session is
restored, so concurrent 401s and `AuthProvider`'s bootstrap share its in-flight promise instead of
asking the server to rotate one cookie twice — then retries the original request once. If the
refresh itself fails, the token is cleared, every `onAuthExpired` subscriber fires (`AuthProvider`
is the only current subscriber, and drops the session to `anonymous`), and the caller receives an
`ApiError` carrying `SESSION_EXPIRED_MESSAGE`: the backend's own message names the access token,
which is an implementation detail to show someone who is on their way to the login page.

In the UI, surface errors with `getErrorMessage(error, fallback)` from `src/utils/errors.ts`
rather than reading `error.message` directly.

## Feature slice anatomy

A slice owns its endpoints, its cache keys, and its UI.

```
features/<name>/
  api.ts        Plain object of async functions calling apiRequest
  queries.ts    Key factory, exported query configs, useQuery/useMutation hooks
  keys.ts       Only when a shared key would create an import cycle (see discover/)
  pages/        Route components
  components/   Feature-local UI
```

### api.ts

Export a single object. Encode path params, unwrap response envelopes here, and pass `signal`
through so React Query can cancel:

```typescript
const encode = encodeURIComponent;

export const releasesApi = {
  byRequest: async (requestId: string, signal?: AbortSignal): Promise<Release[]> => {
    const response = await apiRequest<ReleasesResponse>(
      `/requests/${encode(requestId)}/releases`, { signal },
    );
    return response.releases;
  },

  search: (query: string, requestId?: string, signal?: AbortSignal) =>
    apiRequest<ReleaseSearchResponse>('/releases/search', {
      signal, query: { q: query, request_id: requestId },
    }),

  remove: (releaseId: string) =>
    apiRequest<void>(`/releases/${encode(releaseId)}`, { method: 'DELETE' }),
};
```

Encoding is not optional for releases: their ids are Prowlarr GUIDs, commonly forum URLs.

Query param keys are the API's `snake_case`, not camelCase.

### queries.ts

Keys are hierarchical factories, `as const`, so a parent key invalidates its children:

```typescript
export const requestKeys = {
  all: ['requests'] as const,
  lists: () => [...requestKeys.all, 'list'] as const,
  list: (filters?: RequestListFilters) => { /* serialized filters appended */ },
  detail: (id: string) => [...requestKeys.all, 'detail', id] as const,
  episodes: (id: string) => [...requestKeys.all, 'episodes', id] as const,
};
```

Export the query *config* separately from the hook, so route loaders can reuse it:

```typescript
export const releasesByRequestQuery = (requestId: string) => ({
  queryKey: releaseKeys.byRequest(requestId),
  queryFn: ({ signal }: { signal: AbortSignal }) => releasesApi.byRequest(requestId, signal),
});
```

Hooks are named `use` + domain + qualifier: `useReleasesByRequest`, `useReleaseActions`,
`useUpdateFileMappings`, `useRequestSeasons`, `useRemoveRequest`.

Invalidation: prefer the narrowest key you have (`releaseKeys.byRequest(id)` over
`releaseKeys.all`). Cross-feature invalidation is normal and expected — season updates invalidate
`discoverKeys.all`, and saving file mappings invalidates `taskKeys.jobsRoot` because it may have
queued an export. On removal, `removeQueries` the detail key and invalidate the list.

`staleTime` defaults to 30s globally in `src/lib/queryClient.ts`. Override only with a reason —
`useSuggestedFileMappings` sets `staleTime: 0` because a cached mapping suggestion is worse than
none. Polling is the exception and each instance carries its own reason: the job queue while
work is running, Prowlarr's indexer list, and the newest page of the log. The logs page follows
only page 1, because every call makes the server re-read and parse each log file it can reach.

## Types and codegen

```
../../openapi.yaml  →  npm run codegen  →  src/lib/api/generated/types.ts  →  src/types.ts
```

`src/lib/api/generated/types.ts` is **committed but generated** — never hand-edit it. It is in
ESLint's ignore list. `src/types.ts` is the hand-maintained re-export layer; add a line there
when the app needs a new schema:

```typescript
type Schemas = components['schemas'];
export type MediaRequest = Schemas['MediaRequest'];
```

When the contract changes: edit `../../openapi.yaml`, run `npm run codegen`, extend `src/types.ts`,
update the affected `api.ts`/`queries.ts`, and update the mock server. Commit the regenerated
file.

## Routing

`src/router.tsx` defines `/login` and `/setup` as standalone routes (no shell, no auth guard),
and nests everything else under `RequireAuth` → `AppLayout`, with per-branch `RequirePermission`
for the admin-only sections:

| Path | Component | Loading | Guard |
| --- | --- | --- | --- |
| `/login` | `LoginPage` | eager | none |
| `/setup` | `SetupPage` | eager | none |
| `/` | `RequestsPage` | eager | `RequireAuth` |
| `/request/:id` | `RequestDetailPage` | lazy | `RequireAuth` |
| `/add` | `AddRequestPage` | lazy | `RequireAuth` |
| `/settings` | `SettingsLayout` | lazy | `RequireAuth` (index → `/settings/general`) |
| `/settings/users` | `UsersPage` | lazy | `RequireAuth` + `RequirePermission('manage_users')` |
| `/system/tasks` | `TasksPage` | lazy | `RequireAuth` + `RequirePermission('tasks')` |
| `/system/indexers` | `IndexersPage` | lazy | `RequireAuth` + `RequirePermission('indexers')` |
| `/system/logs` | `LogsPage` | lazy | `RequireAuth` + `RequirePermission('logs')` |
| `*` | `NotFound` | eager | `RequireAuth` |

The nav splits configuration from operations the way the *arrs do. **Settings** (`/settings/*`)
edits configuration through `features/settings/`: a layout with a section sidebar (a `Select` on
mobile) wrapping an `<Outlet/>`, and one page per section. **System** (`/system/*`) holds the
operational views — the task queue, indexer health, and the log viewer — which are read-only
operations rather than configuration. Only the Users page lives under Settings while remaining
reachable to a non-admin holding `manage_users`; the old `/system/users` path redirects there.
Each config section page uses `SettingsSectionForm`, which renders every field the `/settings`
registry declares for that section; a field the environment pins renders read-only with a lock
badge, and a `requires_restart` field carries a note. External-services and metadata sections add
per-integration connection-test buttons backed by `POST /settings/test/{integration}`.

Loaders warm the cache with `ensureQueryData` so pages paint with data, and they run it through
`prefetchWhenOnline`. That wrapper is not decoration: a loader that awaits a query React Query
has paused because the browser is offline never settles, and the router then shows its hydration
fallback forever instead of the offline screen below the loaders. Note the deliberate split on the
detail route: it blocks on the request, but only *prefetches* releases.

```typescript
const requestDetailLoader = async ({ params }: LoaderFunctionArgs) => {
  await prefetchWhenOnline(async () => {
    await queryClient.ensureQueryData(requestDetailQuery(params.id));
    void queryClient.prefetchQuery(releasesByRequestQuery(params.id));
  });
  return null;
};
```

`src/App.tsx` holds the AppShell: fixed header, flat `NAV_ITEMS` (requests, add) plus two grouped
menus — Settings and System — rendered as `Menu` dropdowns on desktop (`visibleFrom="sm"`) and as
labeled sections in the mobile `Drawer` (`hiddenFrom="sm"`). Group items are filtered by permission
before rendering, so a group with nothing visible is dropped. It also mounts
`useSyncWatcher()` exactly once — see [`architecture.md`](architecture.md).

A nav item may carry a `badge`, rendered beside its label in both the header and the drawer.
`IndexerAlertBadge` uses this to surface a failing indexer from any page. It calls the same
`useIndexers()` hook as the indexers page, so the shared query key means one poll rather than
two, and it renders nothing on error — an unconfigured Prowlarr must not leave a standing
warning in the header.

Filter state on `/` is URL-synced via `features/requests/useRequestFilters.ts`
(`?type=&status=&sort=&q=&owner=`). Keep new filters in the URL rather than component state. The
`owner` filter and its `Select` in `RequestFilters` only render for a caller with
`view_all_requests` (or an admin); a restricted user's request list is already scoped
server-side, so there is nothing for them to filter by owner.

## Auth

Who is signed in lives in `src/features/auth/`: `AuthProvider.tsx` holds the state, `context.ts`
the context and its `AuthContextValue`, `useAuth.ts` the hook. Those are separate files so the
provider's module exports a component and nothing else — the only shape React Fast Refresh can
hot-reload in place.

`AuthProvider` checks `GET /auth/setup` on mount, and failing that calls the API client's
`refreshSession()` to restore a remembered session before the app renders anything — `status` is
`'loading' | 'setup-required' | 'anonymous' | 'authenticated'`. Restoring a session deliberately
lives in the client rather than here, so the bootstrap cannot race a request that 401s at the
same moment for the one rotation the server allows. `useAuth()` exposes `user`, `isAdmin`,
`hasPermission(permission)`, and the `login` / `completeSetup` / `logout` actions.
`permissions.ts` maps the `Permission` enum onto a `SessionUser`'s flags (`view_all_requests`,
`tasks`, `indexers`, `logs`, `manage_users`), and an admin passes every check.

`RequireAuth` (`features/auth/components/`) gates the whole shell — it sits *above* `AppLayout`
in the route tree, not below, so a logged-out visitor never sees the nav flash before the
redirect. `RequirePermission` gates an individual branch and redirects home rather than to
`/login`, since the visitor is already authenticated. `App.tsx`'s `NAV_ITEMS` carry an optional
`permission` and are filtered through `hasPermission` before rendering, so a restricted user
never sees a link to a page they cannot open.

A request carries its owner's name as a read-only `owner_name` (display name, else username; null
without an owner), next to `owner_user_id`. An admin's `RequestOwner` still resolves
`owner_user_id` against `features/users/queries.ts`'s `useUsersList()` for the reassign control; a
restricted viewer cannot list users, so the badge shows `owner_name`, with no second fetch.
"Another user" is left for an owner id the API gave no name for.

## i18n

`src/locales/resources.ts` holds both locales in one file, keyed by UI area (`nav.*`,
`common.*`, `status.*`, `requestsList.*`, `requestPage.*`, `releaseSearch.*`, `discover.*`,
`tasks.*`, `auth.*`, `users.*`, `serviceKey.*`, `permissions.*`). **Every key must exist in both
`en` and `ru`.**

Plurals differ by language:

```typescript
// en
episodes_one: '{{count}} episode',
episodes_other: '{{count}} episodes',

// ru
episodes_one: '{{count}} серия',
episodes_few: '{{count}} серии',
episodes_many: '{{count}} серий',
episodes_other: '{{count}} серий',
```

Language choice persists to `localStorage` under `releasarr.language`.

**Metadata localization is a separate concern.** `features/requests/localization.ts` maps the UI
locale to a backend metadata language (`en → eng`, `ru → rus`) and picks
`request.localizations[lang]`. It deliberately does not fall back across languages — a missing
translation shows the *arr app's original title, which is also what the indexer indexed it
under. `useRequestTitles` exposes both titles so release search can switch between them.

## Shared components and utils

| Module | Use it for |
| --- | --- |
| `components/StatusBadge` | Any status display. The only renderer of status colors. |
| `components/ResponsiveModal` | Modals — full-screen on mobile automatically. |
| `components/Panel` | Section containers; drops its border on mobile. |
| `components/EmptyState` | Empty/zero-result states. |
| `components/OfflineState` | The "cannot reach the server" screen; the route error boundary renders it too. |
| `components/ServerUnavailable` | The "server answered with 5xx" screen; the auth gate shows it instead of redirecting to `/login`. |
| `components/DataField` | Label/value pairs in mobile card layouts. |
| `utils/status.ts` | `getStatusPresentation` — the single status color/icon table. |
| `utils/formatters.ts` | `formatFileSize`, `formatSpeed`, `formatDate`, `formatDuration`. |
| `utils/files.ts` | `isVideoFile`, `groupFilesByType`, `formatEpisodeCode`. |
| `utils/errors.ts` | `getErrorMessage`, `getErrorInfo`. |

## Mobile

`useIsMobile()` wraps `useMediaQuery('(max-width: 47.99em)')`, kept in sync with the breakpoint
in `src/styles/global.css`. Reach for Mantine's responsive props first (`visibleFrom`,
`hiddenFrom`, `px={{ base: 0, sm: 'md' }}`) and use the hook only for branches props cannot
express — full-screen modals, conditional borders, input vs textarea.

Established mobile patterns: filters and sort controls collapse behind a toggle; tables become
cards; notifications move to top-center; long untrusted strings (release names, file paths) get
`className="break-anywhere"`.

## PWA and offline

`vite-plugin-pwa` generates the manifest and a Workbox service worker from `vite.config.ts`, and
only during `npm run build` — dev, tests and the screenshot harness run without a worker. The
precache covers the built shell and every hashed chunk, which is what lets a deep link open
offline.

Nothing under `/api` is cached, in the precache or at runtime. Responses are authenticated and
the refresh cookie rotates exactly once per use, so a replayed response is indistinguishable from
a stolen token. Offline therefore means the shell plus an explanation rather than data:
`useOnlineStatus` drives a standing notification, `RequireAuth` shows the offline screen instead
of a sign-in form that could not submit, and `RouteErrorBoundary` recognises a request that never
reached the server through `isNetworkError`, which is an `ApiError` whose cause is a `TypeError`.

Full detail — the loader trap above, the two halves of the update flow, and how the icons are
regenerated — is in [`../services/frontend/docs/pwa.md`](../services/frontend/docs/pwa.md).

## Styling

Prefer Mantine props for component styling. `src/styles/global.css` is for what props cannot
reach: the page gradient, `font-size: 16px` on mobile inputs (prevents iOS zoom), touch-target
minimums under `@media (pointer: coarse)`, the `safe-area-*` classes that keep fixed chrome out
of a phone's notch and home indicator (detail in
[`../services/frontend/docs/pwa.md`](../services/frontend/docs/pwa.md)), `.break-anywhere`,
reduced-motion overrides, and desktop scrollbars. `src/theme.ts` sets the blue primary,
`clamp()`-based responsive headings, and `respectReducedMotion: true`.

## The mock server

`mock-server/` is an Express implementation of the same OpenAPI document, and it is not
optional upkeep — UI work and every screenshot in the README run against it.

| File | Role |
| --- | --- |
| `index.ts` | Express app; routes mount on an `api` router at `/api`; serves `../../openapi.yaml` |
| `store.ts` | `MockStore` — in-memory state, simulated latency, job lifecycle transitions |
| `mockAuth.ts` | Users, sessions, and service keys — see below |
| `mockData.ts` | Seed requests, releases, search candidates, mapping suggestions |
| `mockDiscover.ts` | Discover catalogue and root folders |
| `mockLogs.ts` | Log entry generation |

Handlers are thin and delegate to `mockStore`; errors match the contract's `{ code, message }`
shape. Sync jobs auto-advance `queued → running → completed` on timers, which is what makes the
tasks page and `useSyncWatcher` demonstrable without a backend.

`mockAuth.ts` seeds two accounts on startup — `admin`/`admin` (full access) and `user`/`user`
(restricted: no tasks/indexers/logs, `allowed_root_folders: ['/media/movies']`, and it owns two
of the seeded requests in `mockData.ts` so its scoped view isn't empty). Set
`MOCK_EMPTY_USERS=1` to start with no users at all and exercise the first-run setup screen. An
`api.use()` middleware resolves the bearer token (or the service key, as `X-Api-Key` or
`?apikey=`) before every route except
`/auth/setup|login|refresh|logout`, attaching the resolved user to `res.locals.user`; route
handlers read it directly rather than re-deriving it.

One quirk to know when testing by hand: release search matches a plain substring against the
scene-style dotted name, so `The Dark Knight` finds nothing while `The.Dark.Knight` returns
three candidates.

## Checklist for a feature change

1. `../../openapi.yaml` → `npm run codegen` → extend `src/types.ts` if needed.
2. Endpoints into `features/<name>/api.ts`.
3. Keys and hooks into `features/<name>/queries.ts`.
4. Strings into **both** locales in `src/locales/resources.ts`.
5. Mock server routes and store updated.
6. Tests colocated, mocking `@/lib/api/client` — see [`testing.md`](testing.md).
7. `npm run lint && npm test && npm run build`.
