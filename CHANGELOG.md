# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.23.0] - 2026-12-24

### Added

- **A request's episodes say when each was downloaded.** `GET /requests/{id}/episodes` answers with
  `downloaded_at`, the moment Sonarr imported the episode's current file; replacing the file moves
  it.

## [0.22.0] - 2026-12-23

### Added

- **Checking a request for updates says what each release came to.**
  `POST /requests/{id}/releases/refresh` answers with `checks`, one entry per release: replaced, up
  to date, gone from its indexer, indexer unavailable and so on. With `?release_id=` it checks that
  one release only.

### Fixed

- **An indexer that failed is no longer reported as having dropped the release.** Prowlarr answers
  a timeout, a server error or a lost login with an empty result. Both the scheduled re-grab check
  and the manual refresh now ask it whether the indexer failed before saying the release is gone.

## [0.21.3] - 2026-12-23

### Fixed

- **A traceback no longer carries a key into the logs.** The message and its fields were masked, but
  the traceback added after them quoted the failed request as it was, to the container output, the
  log file and the logs page. It is now masked too, along with what the web server prints for a
  crash, and so are keys in headers, JSON and `user:password@` addresses. The logs page also masks
  what earlier versions have already written. Passkeys, qBittorrent session cookies and bare bearer
  tokens are covered as well.
- **A connection test of a key with non-Latin letters says it failed** instead of an internal error.
- **A client that fails to close no longer leaves the other replaced ones open.**

## [0.21.2] - 2026-12-23

### Fixed

- **A key or password saved in Settings no longer breaks its service.** It was kept as plain text in
  memory, so the connection test and the client of that service failed on it, and the settings
  response carried it unmasked. It is now masked like one set in the environment; the stored value
  needs no re-entry.
- **A saved setting takes effect at once.** The API kept using the clients built before the save
  until it was restarted.
- **Sending a masked secret back keeps the stored one** instead of saving the asterisks as the key,
  the connection test probes with the stored one, and a value typed after the mask is refused.
- **A failed connection test no longer quotes the key** (a TMDB v3 one, or one with a stray space)
  in the reason it gives.

## [0.21.1] - 2026-12-21

### Changed

- **A user with no media folders set reaches every request.** An empty `allowed_root_folders` always
  let the user add to any folder, and now it opens the requests in all of them as well: such a user
  sees, changes and deletes any request, as an admin does. Set folders on the users who should be
  limited to them. Without a person at hand (automapping, the export) the rule stays narrow: only the
  user's own requests and the ones their release is already mapped to.

## [0.21.0] - 2026-12-21

### Added

- **A user's media folders open the requests in them.** Until now a user without "view all requests"
  reached only the requests they added. Now they also reach every request whose title lives in one of
  their `allowed_root_folders`, whoever added it and even when nobody did: they see it, change it,
  download for it, map files to it and delete it, and the releases of such requests show in their
  list and open for them. A folder matches as a whole (`/Media/TV` is not `/Media/TV Shows`), the
  trailing separator does not count, no folders open nothing (the user keeps their own requests),
  and a request whose folder is not known is reached by its owner alone. Admins, "view all" users
  and the service key are as before. A torrent or release shared with a request the user cannot
  reach can still be seen but not changed. `GET /requests?owner=` takes the caller's own id from such
  a user and refuses any other with 403.
- **Requests carry their root folder.** New `root_folder_path` on a request (read only, `null` while
  unknown), filled by both syncs with Sonarr and Radarr, the full one and the one that runs when a
  title is requested, and set on every request of a series when its folder is moved. A root folder
  list that cannot be read leaves the stored folder as it was and does not fail the sync. New column
  (migration `a9d4e6b2c801`); the first sync after the update fills it in.
- The users form says what the folders open, and a request of another user in the viewer's folder
  reads the owner's name instead of "Unowned".
- **A request names its owner.** New read-only `owner_name` on a request (display name, else
  username; `null` without an owner or when the user is gone), so a user without access to the
  users list sees whose a request in their folders is instead of "Another user". Only the name is
  given, and only with a request the caller sees; a page of requests reads the names in one query.

### Fixed

- **Automapping and the export do not follow a user's folders to other people's requests.** A pack
  grabbed for one season of the user's own no longer imports its other seasons into the requests of
  other people in their folders: without a person at hand, the folders open only the requests the
  release is bound to (picked at the grab, or mapped to by hand), read before the pass runs. A
  disabled user has no folders. Calls made by a person are as before.
- **A sync no longer puts back the folder a title was moved out of.** Both syncs read the folders
  of the requests before the library and write a folder only if it is still what they read, so a
  move made while a sync ran stays. A move made directly in Sonarr or Radarr is picked up by the
  next sync.
- **A move the *arr took is kept when reading it back fails**: the requests get the new folder, and
  the call still reports the failure.
- A user's folder list is compared with the trailing separator ignored when moving a title, as
  everywhere else.

## [0.20.0] - 2026-12-18

### Added

- **A hand-made mapping now outlives the release.** A person's edit of a file (put on a season and
  episode, or ruled out) is remembered on the request, by the file name without folders, extension
  and the group's technical tags (`[Group]`, `[CRC32]`, `(BDRip 1080p x264 FLAC)`; `(OVA)` or
  `(Extended)` stay in the key). A name with no letter (`05`) is not remembered, and a hint that
  puts a file on a season does not apply to a file whose path names another season. A new release
  of the same request, whether from a replacement, another grab or the bot's search, puts a file with that name where it was put, or leaves it out, before
  reading its name. Handing a file back to automapping forgets it. New table `request_file_hints`
  (migration `c7e2a9d4b158`).

### Fixed

- **Extras are no longer numbered as episodes.** A video file in a folder such as `Bonus`, `BD Menu`,
  `Extras`, `NCOP`, `Trailers` or named `NCOP`, `NCED`, `Menu`, `Trailer`, `PV`, `CM`, `Preview` gets
  no season or episode from automapping, and is not listed among the files a re-grab could not
  map. The folder the whole torrent sits in is not checked, a word of the request's title is not an
  extra word (`The Menu`, `Trailer Park Boys`, `Extra Ordinary`), and a name with `S01E02` or
  `1x02` is an episode whatever its words; folders of extras inside the torrent still count.
  `Vol.N` is no longer read as an episode number, nor counted on from the previous file.
  Mappings set by hand are untouched.

## [0.19.0] - 2026-12-16

### Added

- **`GET /releases/page` reads NNM-Club topics and AniLibria releases.** `tracker` can now be
  `nnmclub` or `anilibria`. NNM-Club (`nnmclub.to/forum/viewtopic.php?t=N`) is read like
  RuTracker, from the first post; the file list it hides from guests is reported as missing.
  AniLibria (`anilibria.tv/release/<alias>.html` or `aniliberty.top/anime/releases/release/<alias>`)
  is read from its JSON API: the voices and whether the subtitles are burnt in, but not tracks or
  languages, which AniLibria does not publish.

## [0.18.0] - 2026-12-15

### Added

- **`GET /releases/page` reads the page of a release on its tracker.** Give it a `release_id` -
  a result of your own search, or a stored release you may see - or a `url` you were sent, and
  it returns what the RuTracker or RuTor topic says: the dubs, the audio and subtitle tracks and
  the sections of the description. The answer is always `200` with a `status` (`read`,
  `not_found`, `unavailable`, `unparseable` or `unsupported`) and a `page` when it was read. The
  address that is opened is built from the tracker and the topic number, never taken from the
  caller or from a result, and a link to any other host is `unsupported`. At most two pages are
  read from a tracker at a time, a page read is kept for ten minutes, and a page that takes more
  than 25 seconds to get is `unavailable`. The page's `url` is always the tracker's public
  address, even when it was read from a configured mirror.

## [0.17.3] - 2026-12-12

### Fixed

- **Episodes named by their air date are matched.** A file such as `Show (05.12.2026).mkv`, with
  no episode number, is mapped to the episode Sonarr lists as aired on that day, when there is
  exactly one. An episode number spelled out in the name (`S01E05`, `1x05`, `E05`) still wins.
  Bare numbers in a dated name are no longer read as episodes: `12.12.2026` used to give episode
  12, and `Show 2 (05.12.2026)` or `Show - 05 (12.12.2026)` are now matched by date only. Files
  matched by date are not counted on from when numbering their neighbours. All of this applies
  only to a date that one video file of the release carries: files sharing a date (the day a
  pack was put together) are numbered as before.

## [0.17.2] - 2026-12-12

### Changed

- **A release search waits 40 seconds for each indexer, up from 10.** Slow trackers were reported
  as failed on every search. A timeout is no longer retried, so a tracker is not asked a second
  time while the first request is still running; other errors are retried as before. A value of
  `prowlarr_search_timeout` set in the environment or saved in Settings → Network still wins.
  A search across all indexers now ends within 50 seconds, waiting and retries included: indexers
  that have not answered by then are listed as failed and the other results are returned.

## [0.17.1] - 2026-12-12

### Fixed

- **Episode numbers written with a Cyrillic «х» are read as `x`.** Names such as
  `03х05` from Russian trackers, where the separator is the Cyrillic letter, now give season 3
  episode 5, the same as `03x05`. Resolutions such as `1280х720` are not taken for episode numbers.

## [0.17.0] - 2026-12-12

### Added

- **The season list says how much of a season there is.** `GET /discover/series/{tvdbId}/seasons`
  reports `aired` and `with_files` for each season of a series in the library.
- **A release can be added to fill the gaps only.** With `keep_existing_files` (on
  `POST /releases` and on both ways of grabbing for a request) the import leaves alone every
  episode or movie the library already has a file for, going by what is there at import time,
  and each file left out says so in `skip_reason`. The scheduled re-grab passes over such a
  release; refreshing its request still re-grabs it, and the flag stays. Without the flag
  nothing changes.

### Fixed

- **An unmonitored season holding some of its episodes no longer reads as downloaded.** Sonarr
  counts such a season by the files it has; the episodes themselves are counted now.

## [0.16.2] - 2026-12-12

### Fixed

- **A release deleted while it was being re-grabbed no longer leaves the replacement torrent in
  the download client.** The torrent is removed only when no other release uses it.
- **Deleting a request, recording file imports and updating a release take the release lock
  first.** They no longer fail on a concurrent delete or deadlock with each other.

## [0.16.1] - 2026-12-12

### Fixed

- **Every write to a release reads it under a lock first.** Deleting, unlinking, file mapping and
  file sync each read the release before changing it, so a link committed meanwhile is not
  cascaded away, and writes to the same release queue in one order.
- **Deleting or replacing a release removes the torrent it has at that moment.** A re-grab may
  have changed the torrent since the release was read, and the requests it serves are settled
  against what it is then.

## [0.16.0] - 2026-12-11

### Security

- **A user reaches only their own requests' releases.** Listing, pausing, resuming, remapping and
  deleting a release, grabbing one, refreshing a request and changing its seasons or episodes
  checked that the caller was signed in, not whose request it was. Somebody else's request or
  release now answers 404 everywhere, as it already did when opening a request. A release that
  serves several users' requests can be seen by each of them and changed only by an admin or
  somebody with "view all requests" (`release_shared`). Nothing changes for either of those.
- **Dropping a season somebody else requested is refused** (`seasons_requested_by_others`), as
  it deletes their request.
- **A grab goes to the request it was searched for.** Search results were kept in one table for
  everybody, so a second search for the same title, or the nightly re-grab check, could send a
  grab to another request. They are now kept per user and request; one found for another
  request is refused (`release_found_for_another_request`).
- **A magnet can no longer name every torrent.** A release registered with the info hash `all`
  would, when deleted, have deleted every torrent in qBittorrent along with its files. Nor can a
  torrent that belongs to somebody else's release be registered again (`torrent_taken`), or
  another line be slipped into the link to add a second one.
- **Deleting a release no longer takes the files of another.** Two releases can be the same
  torrent, found on two indexers, and deleting or replacing one deleted the torrent behind both.
  It now stays until the last of them goes. Where the other one is somebody else's, only an admin
  or somebody with "view all requests" may pause, remap or delete either.
- **A user's files replace only what they asked for.** A file could be mapped to any season of the
  series, and automapping linked a pack to every season's request and to any movie its files are
  named after, so an import could replace episodes and movies of others. A user's own release now
  goes only to their own requests, and to the season or movie each is for (`mapping_not_allowed`);
  that leaves out season 0. An admin, or somebody with "view all requests", still maps any file
  anywhere, and their packs are still linked to the whole series. A `.torrent` whose paths lead out
  of the download directory is refused.
- **A torrent releasarr did not add is not its to delete.** A user could register one that was in
  qBittorrent already, and delete it along with its files. They are now refused (`torrent_taken`),
  and deleting a release leaves such a torrent alone, whoever added it. Nor are files deleted that
  another torrent has as well.
- **A pack an admin grabbed is not for a user to delete** for the one season of it they requested.
  A release that also serves a request without an owner is changed only by whoever grabbed it, or
  by an admin.
- **What a series' requests have in common is left to whoever reaches all of them**: moving it to
  another root folder (`series_shared`), switching seasons still to come, and dropping a monitored
  season that has no request yet.
- **A season or movie whose files are in the library is not free to ask for, even with no
  request.** Withdrawing a request, or dropping the tracking in Sonarr or Radarr, leaves the files
  behind and nothing asking for them, and a user could then ask for them and import over them.
  Asking is now answered `skipped` with `already_in_library` and nothing is written; picking such
  a season in the season list is a 403 `seasons_in_library`; and a series with such seasons is
  not one a user may move to another folder. If Sonarr or Radarr does not answer, it is a refusal.
  An admin, or somebody with "view all requests", asks for anything as before.
- **Only an admin, or somebody with "view all requests", moves a request to another season**
  (`PATCH` with `season_number`, 403 `forbidden` for anyone else). Moving one's own request to
  a season with files was a way round the mapping limits and the one for specials.
- **Root folder limits hold for titles in the library already**, not only for new ones
  (`root_folder_not_allowed`).
- **A magnet naming several torrents is refused.** The one that was checked could be another than
  the one downloaded.
- **A stranger cannot keep an account locked one attempt at a time.** The failed logins before a
  lockout kept counting after it, so a single wrong password started the next one. They now
  expire with the lockout, so it takes as many wrong passwords again.
- **Wrong passwords tried at the same time all count.** Only one or two of a batch did, so a
  batch of guesses got past the lockout.

### Changed

- **A request created through `POST /requests` belongs to whoever created it**, not to nobody.
- **Asking for a title that has a request, somebody else's or nobody's, changes nothing.** It
  reopened that request and turned on monitoring in Sonarr or Radarr. It now says that the title
  is in the library already, or requested already: `POST /discover/requests` answers with
  `skipped`, and the UI shows it instead of "Monitoring updated". An admin, or somebody with
  "view all requests", still reopens any request.
- **A magnet link needs a whole info hash**: 40 hex digits, or 32 characters of base32.

### Fixed

- **A collection no longer puts a movie of another user into one's own.** Their request was left
  out before the files were matched, so the one movie left took the biggest file, whichever it
  was; a file such as `OVA.01` or `Special 1` was taken for the only season left in the same
  way. Files are now matched against every request, and what is another's is left out afterwards.
- **Replacing a release no longer deletes one that another request got meanwhile.** Whether the
  release was the request's alone was decided before the indexer and qBittorrent were asked, so
  a season linked to it in between lost its release and torrent. The request is now unlinked and
  the release deleted, only if nobody else has it, in one step.
- **A grab for a request that does not exist no longer reaches qBittorrent**, where the torrent
  stayed behind. It answers 404 `request_not_found`; it was a 409 `release_download_conflict`.
- **Replacing a season of a pack leaves the rest of it editable.** The files mapped to that season
  are now ignored in the pack. They kept a mapping its owner could no longer save.
- **Moving a request to a season that already has one answers 409** `season_number_taken`
  instead of a server error. Two users asking for one thing at once get a request and an answer
  that it is requested already.
- **A season one asks for is one's own** even if the hourly sync makes the request of it first.

## [0.15.0] - 2026-12-01

### Added

- **A file can be mapped to a special.** The mapping editor takes season 0, Sonarr's specials,
  on any request of the series, so an OVA shipped inside a season pack is filed with the
  series' specials instead of over a regular episode. No specials request is needed.

## [0.14.3] - 2026-11-29

### Fixed

- **The scheduler no longer stops for good when the database restarts.** A postgres restart
  (an image update is enough) made one task loop fail to read its schedule, which shut down
  every other loop while the process stayed up: no syncs, no imports, until the container was
  restarted by hand. The loop now retries after 30 seconds, and a scheduler that stops on its
  own exits so s6 starts it again.

## [0.14.2] - 2026-11-29

### Fixed

- **Episodes whose file name Sonarr cannot read are imported.** Sonarr's import preview refuses
  a file named without an episode number it recognises (`Koori_no_Jouheki_2_[09].mkv`), and with
  it every other file of the release, so the export failed five times and gave up even though
  the files were mapped. Such a file is now imported onto the episode it is mapped to, with the
  quality and languages Sonarr reads from the release name.

## [0.14.1] - 2026-11-13

### Changed

- **Files imported before 0.14.0 are skipped too.** The export now recognises a file it holds no
  record for from Sonarr's or Radarr's history: when the arr's current file was created by an
  import from this file's path after the release last finished downloading, the file is treated
  as already delivered and recorded. Before, the first re-export of such a release imported every
  file once more.

## [0.14.0] - 2026-11-13

### Changed

- **A re-export imports only what changed.** A re-grab, or a saved mapping edit, used to hand
  every file of the release to Sonarr or Radarr again, replacing episodes the library already had
  from the last import. Each file now remembers the episode or movie it went to and the file the
  arr made of it; the next export skips a file whose download, target and library file are all
  still the same. The library side is matched by the arr's file id, not by size or hash, so files
  muxarr remuxed on the way in are recognised too. A file is imported again when the re-grab
  replaced it, when it was remapped, or when the arr's file was replaced or deleted since (a
  manual import, an upgrade).

## [0.13.4] - 2026-11-13

### Security

- **Release search no longer shows Prowlarr's API key.** A search result's `torrent_file_url` was
  Prowlarr's own download link, key included, and so was `magnet_link` for indexers whose magnets
  Prowlarr hands out through itself; any signed-in user could read it. `torrent_file_url` is now
  a path to releasarr's new `GET /api/v1/releases/search/torrent`, which fetches the file from
  Prowlarr on the server, and `magnet_link` is only filled with a real magnet. Rotating the
  Prowlarr API key after upgrading is advisable.

### Fixed

- **Grabbing a release whose magnet Prowlarr hands out through itself no longer leaves a stray
  torrent in qBittorrent.** When its .torrent could not be read, the grab sent Prowlarr's link to
  qBittorrent and only then failed to record the release, so the torrent downloaded with no
  release behind it. The magnet is now read from Prowlarr's answer first, and a result that yields
  neither a torrent file nor a magnet is refused before anything is queued.

## [0.13.3] - 2026-11-12

### Changed

- **One button manages a request.** The **Manage seasons** and **Folder** buttons are now a single
  **Manage** button at the end of the status row, opening one window with **Seasons** and
  **Folder** tabs; a movie opens straight on its folder. On a phone the two buttons were cut to a
  few letters.

## [0.13.2] - 2026-11-12

### Added

- **Move a title to another library folder.** The **Folder** button on a request page moves its
  series or movie, files included, to another of Sonarr's or Radarr's root folders, for when it
  was added to the wrong library. A series moves as a whole, every season with it. A user
  limited to some folders may only move between folders they are allowed.

### Changed

- **Release search shows each indexer's results as soon as it answers.** A slow indexer used
  to hold back the whole list, and one that is slow on every query (Prowlarr's Anidub takes
  about 30 seconds) timed out and was dropped after 20. Now the fast indexers' results appear
  at once, **Waiting for …** names the ones still searching, and a single indexer gets
  `RELEASARR_PROWLARR_INDEXER_SEARCH_TIMEOUT` (45 seconds) to answer. The API adds
  `GET /releases/search/indexers` and an `indexer_id` filter on `GET /releases/search`.

## [0.13.1] - 2026-11-08

### Fixed

- **An ignored file stays ignored.** An export that was already running when the mapping was
  saved could still map the file it had read as unmapped, and that cleared **Ignore** with it.
  Automatic mapping now never maps a file once it is ignored, however old its read is.

## [0.13.0] - 2026-11-08

### Added

- **Ignore a file in the mapping editor.** A file marked **Ignore** (an extra, a creditless
  OP/ED, an alternate cut) stays unmapped: automatic mapping and the **Map automatically**
  button both leave it alone, and **Stop ignoring** hands it back.

### Fixed

- **Clearing a file's mapping no longer gets undone a moment later.** Saving queues an export,
  and the export's automatic mapping read the cleared file as one nobody had looked at and
  mapped it again — so a pack's bonus files kept landing back on real episodes and failing the
  Sonarr import. Use **Ignore** for files that should never be imported; a plain clear still
  hands the file back to automatic mapping.
- **Searching the request list works in Russian.** It now matches translated titles too, ignores
  letter case in Cyrillic, and treats ё and е as the same letter. Typing no longer swaps the list
  for a loading skeleton or knocks focus out of the search field.

## [0.12.0] - 2026-09-27

The API, its paths and the connection settings now follow the \*arr apps' conventions. Scripts
and monitors that call Releasarr need updating; see
[upgrading from 0.11](https://github.com/zxibizz/releasarr/blob/master/docs/upgrading.md#from-011-to-012).

### Added

- **URL base.** Set **Settings → General → URL base** (or `RELEASARR_URL_BASE`) to, say,
  `/releasarr` and restart, and the whole app — UI, API, installed PWA — is served under that
  path, as the \*arr apps' own URL Base setting does.
- **`?apikey=` authenticates like `X-Api-Key`**, as in the \*arr apps, for tools that can only
  be given a URL. nginx logs it as `(removed)`.
- **`GET /ping`**, unauthenticated, answers `{"status": "OK"}` while the database does — the
  probe uptime monitors already use for Sonarr and Radarr.

### Changed

- **Sonarr, Radarr, Prowlarr and qBittorrent are configured by their own address**, e.g.
  `http://sonarr:8989`, with no `/api/v3` suffix — Releasarr appends the API path. A URL that
  still ends in the old suffix keeps working.
- **The API moved to `/api/v1`.** `GET /api/system` is now `GET /api/v1/system/status` and also
  reports `app_name` and `url_base`. Scripts calling the API need the new prefix.
- **`/api/healthz` and `/api/readyz` are replaced by `/ping`.** The container healthcheck
  follows; update any external monitor that polled them.
- **The refresh cookie now lives at `<url base>/api/v1/auth`**, so everyone signs in once more
  after upgrading. The `RELEASARR_AUTH_COOKIE_PATH` setting is gone; the path follows the URL
  base.

## [0.11.0] - 2026-09-27

The first release with a published image. v0.10.0 was tagged, but its image was never built
and the tag has been withdrawn, so everything listed under it arrives here.

### Added

- **TheTVDB and TMDB are credited** on the Add Request page and in the README, as TMDB's API
  terms require.
- **The README lists what Releasarr talks to and what it does not do**: supported API
  versions, torrents through qBittorrent only, and no URL base.

### Fixed

- **Pausing and resuming works on qBittorrent 5**, which renamed those endpoints to stop and
  start. Adding a torrent paused is honoured there too. qBittorrent 4.x keeps working.

### Changed

- **`Dockerfile.all-in-one` is now `Dockerfile`**, so `docker build .` builds the production
  image. Only matters if you build it yourself.
- **The image runs Python 3.14** (was 3.12), and the frontend is built on Node 26.
  Dependencies are updated to match.
- **The compose examples no longer require `ARR_NETWORK`** or assume the \*arr apps are
  containers on the same host. Existing `compose.yaml` files keep working as they are.

### Removed

- **`POST /api/tasks/sync_downloads`.** The release sync already queues the import as soon as
  it sees a torrent finish, so a qBittorrent completion hook adds nothing. Remove any hook that
  calls it.

## 0.10.0 - 2026-09-26 [YANKED]

First public release.

### Added

- **Published image**: `ghcr.io/zxibizz/releasarr`, for `linux/amd64` and
  `linux/arm64`, with compose examples for a single container on SQLite and for
  a split web/worker deployment on Postgres.
- **`/config` volume with `PUID`/`PGID`**: the database, logs and the generated
  auth secret all live under `/config`, owned by the configured user.
- **`RELEASARR_AUTH_SECRET` is generated on first start** into
  `/config/auth-secret` when not set.
- **`RELEASARR_MODE`** runs the container as `all` (the default), `web` or
  `worker`.
- **Version reporting**: `GET /api/healthz` and the new `GET /api/system` report
  the running version, and the System area shows it.
- **Container healthcheck.**

### Changed

- **The container listens on 8050**, not 80.
- **`RELEASARR_AUTH_COOKIE_SECURE` defaults to `false`**, so logging in works
  over plain HTTP on a LAN. Set it to `true` behind TLS.
- **`RELEASARR_METADATA_LANGUAGES` defaults to English only.**

See [docs/upgrading.md](docs/upgrading.md) for moving an existing install onto
the new layout.

[Unreleased]: https://github.com/zxibizz/releasarr/compare/v0.23.0...HEAD
[0.23.0]: https://github.com/zxibizz/releasarr/releases/tag/v0.23.0
[0.22.0]: https://github.com/zxibizz/releasarr/releases/tag/v0.22.0
[0.21.3]: https://github.com/zxibizz/releasarr/releases/tag/v0.21.3
[0.21.2]: https://github.com/zxibizz/releasarr/releases/tag/v0.21.2
[0.21.1]: https://github.com/zxibizz/releasarr/releases/tag/v0.21.1
[0.21.0]: https://github.com/zxibizz/releasarr/releases/tag/v0.21.0
[0.20.0]: https://github.com/zxibizz/releasarr/releases/tag/v0.20.0
[0.19.0]: https://github.com/zxibizz/releasarr/releases/tag/v0.19.0
[0.18.0]: https://github.com/zxibizz/releasarr/releases/tag/v0.18.0
[0.17.3]: https://github.com/zxibizz/releasarr/releases/tag/v0.17.3
[0.17.2]: https://github.com/zxibizz/releasarr/releases/tag/v0.17.2
[0.17.1]: https://github.com/zxibizz/releasarr/releases/tag/v0.17.1
[0.17.0]: https://github.com/zxibizz/releasarr/releases/tag/v0.17.0
[0.16.2]: https://github.com/zxibizz/releasarr/releases/tag/v0.16.2
[0.16.1]: https://github.com/zxibizz/releasarr/releases/tag/v0.16.1
[0.16.0]: https://github.com/zxibizz/releasarr/releases/tag/v0.16.0
[0.15.0]: https://github.com/zxibizz/releasarr/releases/tag/v0.15.0
[0.14.3]: https://github.com/zxibizz/releasarr/releases/tag/v0.14.3
[0.14.2]: https://github.com/zxibizz/releasarr/releases/tag/v0.14.2
[0.14.1]: https://github.com/zxibizz/releasarr/releases/tag/v0.14.1
[0.14.0]: https://github.com/zxibizz/releasarr/releases/tag/v0.14.0
[0.13.4]: https://github.com/zxibizz/releasarr/releases/tag/v0.13.4
[0.13.3]: https://github.com/zxibizz/releasarr/releases/tag/v0.13.3
[0.13.2]: https://github.com/zxibizz/releasarr/releases/tag/v0.13.2
[0.13.1]: https://github.com/zxibizz/releasarr/releases/tag/v0.13.1
[0.13.0]: https://github.com/zxibizz/releasarr/releases/tag/v0.13.0
[0.12.0]: https://github.com/zxibizz/releasarr/releases/tag/v0.12.0
[0.11.0]: https://github.com/zxibizz/releasarr/releases/tag/v0.11.0
