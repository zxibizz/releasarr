# File mapping

Sonarr and Radarr need to be told which file in a torrent is which episode. Releasarr guesses,
then lets a human correct the guess. This is the subsystem that does the guessing, and it is the
one most likely to need tuning when a release group invents a new naming scheme.

The editing UI is documented in [`../../frontend/docs/file-mapping.md`](../../frontend/docs/file-mapping.md).

## The pipeline

1. **Grab** parses the `.torrent` and writes a `release_files` row per file
   (`use_cases/releases/grab.py`).
2. **Auto-map** runs immediately after the grab and persists whatever it can work out
   (`ReleaseAutoMapper.apply`).
3. **Suggestions** re-run the same matcher on demand for the mapping UI, persisting nothing
   (`suggest_file_mappings.py`).
4. **A human** edits and saves, which validates and persists and may re-queue an export
   (`update_file_mappings.py`).
5. **Export** runs the matcher once more to fill any gaps, then imports
   (`export_finished.py`).
6. **A re-grab** reads the replacement torrent's own file list and reconciles the stored rows with
   it (`ReleaseRegrapper.regrab` — see [Re-grabbing a release](#re-grabbing-a-release)).

The matcher runs three times over a release's life. It must therefore be idempotent and must
never clobber a hand correction — see [What survives a re-run](#what-survives-a-re-run). The
re-grab pass is the fourth, and it is deliberately narrow: it may only write the files that
replacement added.

## Where files come from

Only from a parsed `.torrent`. `parse_torrent` (`utility/torrent.py`) reads the file list via
`torrentool`, and `to_release_files` turns each entry into a row with `path` initially equal to
`name`:

```python
def to_release_files(files: Sequence[TorrentFileInfo]) -> list[ReleaseFileRecord]:
    """Turn a torrent's file list into unmapped release file records."""

    return [
        ReleaseFileRecord(
            id=str(uuid4()),
            name=file.name,
            size_bytes=file.size_bytes,
            path=file.name,
            mapping=None,
        )
        for file in files
    ]
```

**A magnet-only grab produces no file rows at all.** `parse_magnet` can recover an info hash and
a display name, but a magnet link carries no file list, and nothing back-fills the rows from
qBittorrent. Both `queue_release_download.py` and `queue_manual_release.py` pass `files=None` in
that case, and the mapping UI stays empty: if you are wondering why a release cannot be mapped,
check whether it was grabbed from a magnet. The one later source of a file list is a re-grab,
which reads the replacement's own `.torrent` when the indexer serves one — see
[Re-grabbing a release](#re-grabbing-a-release).

Rows are inserted at `create_release`, when the file list is non-empty, and by that re-grab — the
only path that adds files to a release which already exists.

## Re-grabbing a release

A re-grab writes over the release row it replaces: same id, new info hash, and the
`last_exported_info_hash=None` re-arm that puts the release back on the export queue. The stored
files have to follow it, since the export imports by their paths.

`reconcile_release_files` (`utility/torrent_files.py`) matches them against the replacement's own
file list — exact relative path first, then the basename when both sides carry the same number of
files under it, which is how a repack that renamed only the torrent's root keeps its mappings:

| Case                                     | What happens                                                                                              |
| ---------------------------------------- | --------------------------------------------------------------------------------------------------------- |
| A stored file the torrent still carries  | The row is repointed at the new name, size and path, and keeps **every** mapping column and `ignored`    |
| A file only the torrent has              | Inserted unmapped, then automapped on its own (`ReleaseAutoMapper.apply_to`)                              |
| A stored file the torrent does not carry | The re-grab is refused outright — nothing queued, nothing written — with a `regrab_files_missing` warning |

That last rule is why the file list is read before anything is queued: a replacement that dropped
a file would leave the release describing something that was never downloaded, and the export
would try to import a path that does not exist.

The refusal is also what takes the release out of the sweep: `get_potential_outdated_releases`
excludes any release holding a `regrab_files_missing` row, because the indexer's answer will not
change between two passes and each check costs a search plus the torrent file it downloads to
compare files. The on-demand refresh on the request still checks it — that is the retry path — and
a replacement that finally carries every stored file clears the row and puts the release back in
the sweep.

Only the added files are automapped. Everything else was resolved once — by hand or by the grab —
and re-deriving a mapping nobody asked to change is how a correction gets lost, which is why
`apply_to` takes the file ids it may write for instead of running `apply` over the release.

A replacement whose file list cannot be read — a magnet-only result, or a torrent file that would
not fetch or parse — is downloaded anyway, with the stored rows left alone and a warning in the
release's request log. No warning row is written in that case: an answer nobody got disproves
nothing, the same rule `release_not_listed` follows.

When the added files map to nothing at all, the release carries `regrab_files_unmapped` naming
those files, so a human can be asked for them. Saving mappings that place every one of them
clears the row (`UpdateReleaseFileMappingsUseCase`), and so does a later re-grab that places one.

## Parsing a name

`utility/release_parsing.py`. No external parser; a cascade of regexes tried strongest-first.

Season and episode together, in precedence order:

| Pattern                          | Matches                                                      |
| -------------------------------- | ------------------------------------------------------------ |
| `s(\d{1,3})[\s._-]*e(\d{1,3})`   | `S01E02`, `s2e7`                                             |
| `season\s*N\s*(episode\|ep)\s*N` | `Season 2 Episode 5`                                         |
| `(\d{1,2})x(\d{1,3})`            | `2x05` — the trailing `(?![\dip])` is what stops `1920x1080` |

Then season-only (`Season 2`, `S2`, `Saison 3`, `Temporada 3`) from the filename stem or, failing
that, by walking parent directories in reverse. Then episode-only (`Episode 5`, `ep5`, `e5`).

`parse_episode` runs these in order, removing matched text as it goes, and validates the result
(season `0..100`, episode `1..999`). A `season_hint` unlocks looser reading but is never
_returned_ as the parsed season, so a hint can never be mistaken for evidence.

### The loose pass, and why it needs a junk filter

Absolute-numbered anime releases look like `[Group] Show - 07 [1080p].mkv` — a bare number and
nothing else. `_LOOSE_EPISODE_PATTERN` will read that, but only when the season is already known
and only if **exactly one** candidate number survives. Two bare numbers is ambiguous and returns
nothing.

A release title containing its own number (`Show Name 2 - 01.mkv`) ties that number against the
real episode in every file of the pack alike, which would otherwise leave the whole pack
unreadable. `ReleaseFileMatcher` works around this per directory: `loose_episode_candidates`
exposes the raw candidate set, and `parse_episode`'s `ignore_title_numbers` lets a caller
discount whatever number every file in the folder has in common before checking for a single
survivor. Discounting is only ever a tie-breaker — when it would empty the set the original
wins, so a name whose real episode number happens to match still resolves.

For this to work, quality tokens have to be stripped first, which is what `_RELEASE_TAGS` and
`_JUNK_PATTERN` are for: resolutions (`1080p`, `1920x1080`), codecs (`x265`, `hevc`, `10bit`),
audio (`ddp`, `atmos`, channel layouts), sources (`web-dl`, `bluray`, `amzn`), meta (`repack`,
`proper`, `v2`), and four-digit years. Without it, `1080p` becomes episode 1080 and `2005`
becomes episode 5.

**The junk filter only applies to the loose pass.** An explicit `S01E02` is trusted as-is. So
when adding a tag to that list you cannot break explicit parsing, which makes it a safe place to
extend. `tests/application/utility/test_release_parsing.py` pins the cases that used to break.

### Movies

`normalize_title` reduces a title to alphanumerics for comparison, Unicode-safe.
`movie_titles` yields candidates from the segment before the first release tag, plus folder
names, and handles the trailing-year ambiguity that makes `Blade Runner 2049` hard.
`parse_year` takes the last `(19|20)\d{2}` in the filename, then in the folders.

`natural_sort_key` splits on digit runs so `E9` sorts before `E10`. Ordering matters to the
matcher, so use it rather than a plain sort.

## Matching files to requests

`utility/file_matcher.py`. There is **no scoring** — it is a chain of precedence rules, which
makes it predictable and testable but means new heuristics have to be slotted in at the right
priority rather than given a weight.

Files are processed in natural-sort order, series first (video files only), then movies over
whatever is left.

```python
hint = self._first_of(
    mapping.season if mapping else None,
    context.seasons.get(directory),
    sole_season,
)
parsed = parse_episode(file.name, file.path, season_hint=hint)

season = self._first_of(mapping.season if mapping else None, parsed.season, hint)
...
episode = self._first_of(
    mapping.episode if mapping else None,
    parsed.episode,
    previous + 1 if previous is not None else None,
)
```

Season precedence is **existing mapping → parsed from name → directory or sole-season hint**.
Episode precedence is **existing mapping → parsed → the previous file's episode plus one**.

That last fallback is how season packs with untitled extras get numbered: within a
`(directory, season)` context, a file with no parseable number continues the sequence from the
file before it in natural-sort order.

`sole_season` is the anime case — when exactly one season appears among the candidate requests,
it becomes the hint that lets the loose pass read a bare `07`.

Requests are indexed by `season_number`, and a file's season decides which request it belongs
to. If a file's season has no request but the file already had a `request_id`, the request is
kept and only the season and episode are updated; this is what repairs a pack that was grabbed
against a single season's request. With neither, the file is skipped.

Movies:

| Case                          | Behaviour                                       |
| ----------------------------- | ----------------------------------------------- |
| One movie request, many files | Map only the **largest file by size**           |
| Several movie requests        | Match on normalized title from `movie_titles()` |
| Colliding titles (a remake)   | Disambiguate on `parse_year` vs `request.year`  |
| Colliding titles, no year     | Leave unmapped                                  |

Title matches must be complete, so `Iron Man 2` does not claim `Iron Man`'s files.
`tests/application/utility/test_file_matcher.py` covers 20-odd of these, including
`Ocean's 8` not being read as season 8.

## Extras are not episodes

A video file whose path has a folder named after an extra, or whose name carries an extra's word,
gets no season and no episode from the matcher (`is_extra_file` in `release_parsing.py`). Words
are whole words in any case, so `Extras` and `BD Menu` match. Three things keep an ordinary file
from being taken for one:

- **The torrent's root folder is not checked.** When every file of the release sits under one
  first folder (`release_root`), that folder is named after the release (`Extra.Ordinary.S01.1080p/`,
  `Show Extras Collection/`) and is skipped; only the folders inside it count. A lone file or files
  with no common folder have no root.
- **A word of the request's title is the title's.** A word of the *file name* (not of a folder) that
  is also a whole word of the title of a request of the release, or of one of its alternate titles,
  is not an extra word: `The Menu (2022)/The.Menu.2022.1080p.mkv`, `Trailer Park Boys - S01E01.mkv`,
  `Show PV 01.mkv` for a request titled `Show PV`. Compared by words, ignoring case.
- **An explicit episode marker wins over the name's words.** A name with `S01E02`, `Season 1 Episode 2`
  or `1x02` is an episode whatever else it says. Folders of extras still apply to it.

The words:

- **Folder words:** `bonus`, `bonuses`, `extra`, `extras`, `menu` (so `BD Menu`, `DVD Menu`), `nc`,
  `ncop`, `nced`, `creditless`, `trailers`, `pv`, `cm`, `featurettes`, `interviews`, `scans`, `omake`.
- **File name words:** `NCOP`, `NCED`, `Menu`, `Trailer`, `PV`, `CM`, `Preview`.
- `Specials` and `SP` are not on the list: a special can be season 0.

An extra is not marked in the database: it is simply left without a mapping, which is also what
keeps it out of the import (the export takes mapped files only). Nothing is asked of a person
for it either: the re-grab warning `regrab_files_unmapped` does not name an extra, and an extra
counts as placed when a save checks whether that warning is answered. The `ignored` flag stays a
human's decision and is not set for it. It also takes no part in the season, shared-date and
title-number reads, so a `NCOP 2` next to `Show 2 - 01` does not change the episode numbers.

A movie request may still take it by title, but only when the release has no series request, so
`The Menu (2022)` is not lost to its own name. A mapping a person set on an extra stands, as any
other.

`Vol.N` / `Volume N` is not a loose episode number (it is a disc, as in `BD Menu Vol.1`), and a
name carrying one is not numbered by the "previous file plus one" fallback either.

## Hints: what a person decided survives a new release

A person's edit is kept on the request, not only on the release file. A replaced release (another
grab, a re-search, the bot's nightly search) has new file rows, and the correction would be lost
with the old ones. `request_file_hints` (migration `c7e2a9d4b158`) holds one row per
`(request_id, file_key)`: the season and episode the file was put on, or `excluded` for a file ruled out.
Deleting a request deletes its hints (`ON DELETE CASCADE`).

**The key** (`file_hint_key`): the file name without folders and extension, lower-cased, `_` read as
a space and whitespace collapsed, with the tags a group puts on the ends taken off, repeatedly: a
leading `[Group]`, and a trailing `[` `]` or `(` `)` that is a CRC32 (8 hex digits) or holds only
technical tokens (resolution `1080p`, `1920x1080`; source `BD`, `BDRip`, `WEB`, `WEB-DL`, `DVD`;
codec `x264`, `x265`, `HEVC`, `AVC`, `Hi10P`, `10bit`; audio `FLAC`, `AAC`, `AC3`, ...; several of
them separated by spaces or commas). Any other bracket stays in the key: `(OVA)`, `(Extended)` and
`(TV)` say which cut it is, so `Show - 05 (OVA)` and `Show - 05` are different keys. A bracket
holding just a number of up to four digits stays too, because `Show - [05]` is the episode.
So `Bonus/BD Menu/[Salender-Raws] Mayo Chiki! BD Menu Vol.1 (BDRip ...).mkv` is
`mayo chiki! bd menu vol.1`, and the same episode from another group or encode has the same key.

A key with **no letter** in it (`05`, `01 - 02`) is the same in every season and show, so it is
neither written nor applied (`is_hintable_key`).

**Writing** (`UpdateReleaseFileMappingsUseCase._remember_hints`, after the save succeeded): for each
file the save *changed* (a file the command leaves as it was writes nothing):

- put on a series season and episode: the hint is stored on the request it was put on;
- ruled out (`ignored`): an `excluded` hint on every request of the release;
- handed back to automapping (no mapping, not ruled out), or moved to a movie: the hint of the key
  is deleted, on the release's requests.

A new edit of the same key replaces the old hint. Only video files are remembered, and not a file
whose key another video file of the same release has as well (`S1/01.mkv`, `S2/01.mkv`): the key
could not tell them apart, so it is skipped on writing and on reading. A failure to write is
logged and does not fail the save. The edit comes in through the same route as before, so a person
cannot leave a hint on a request they could not map the file to by hand.

**Reading** (`ReleaseAutoMapper._hints`, passed to `autocomplete(hints=...)`): the hints of the
requests the release is linked to, the newest winning per key. For a file with no mapping,
after the existing mapping and before its name is parsed, a hint with the same key puts it on that
season and episode of that request (when the request is among the candidates and is not a movie) or
leaves it out (`ignored`). A hint outranks the extras rule and the name, but a hint that puts a file on a season is skipped
when the file's own path names another one (`path_seasons`: a folder that is just `Season N`, `SN` or
the Russian word and a number, or `SxxEyy` / `NxNN` in the name), so `S1`'s `Show - Alpha` hint does
not reach `Season 2/Show - Alpha.mkv` of another release of the same request. An `excluded` hint has no
season and is not checked. It works for any new
release of the request and, on a re-grab, for the files it added. It never overrides a mapping
already on the file, and a hint of another request is not read, so a pack's other seasons are
left to the name.

## What survives a re-run

Because the matcher runs at grab, on every suggestion request, and again at export:

- **Hand-set `season` and `episode` are preserved** — they sit first in the precedence chain.
- **An `ignored` file is skipped outright**, before it is resolved, so it neither gets a mapping
  nor advances its folder's episode count, and `seasons_in` does not count its season. A cleared
  mapping is not enough for this: a file with no mapping is a gap, and the export that every save
  queues fills gaps. That is how a hand-cleared creditless OP got numbered back onto episode 11.
  The matcher only sees the flag as of its own read, though, and an export run can hold that read
  for minutes, so the repository enforces it as well: an update with `ignored=None` (what the
  matcher emits) is dropped for a file that is ignored by the time it lands, and never touches the
  flag. Only a human save passes a real bool.
- **`request_id` is always re-derived** from the season. Deliberate: it is what fixes a pack
  grabbed against one season's request.
- Non-video files, unrequested seasons, and ambiguous bare numbers are skipped rather than
  guessed at.
- A file whose name clearly contains a season _and_ episode but which could not be resolved does
  **not** fall through to the movie pass.

`ReleaseAutoMapper.apply` persists only files whose mapping actually changed, so a re-run over
an already-correct release is a no-op write. `suggest` does the same work without persisting,
and returns only the files it _would_ change — which is why an already-correct release returns
an empty suggestion list rather than confirming every file.

`ReleaseAutoMapper` also widens the candidate request set before matching: sibling seasons of
the same Sonarr series that appear in the files but are not yet linked to the release, and — if
the release has any movie request at all — every outstanding Radarr movie request, so
collection packs can be split across movies.

Out of those it maps files only to the requests whoever grabbed the release may change
(`GrabberScopes`): a pack grabbed by an admin is spread over the whole series, one grabbed by a
restricted user is not. `suggest` goes by the rights of whoever is asking instead. The export checks
every mapping once more and leaves out the files that fail. See
[Ownership and permissions](../../../docs/data-model.md#ownership-and-permissions).

## Saving an edit

`update_file_mappings.py` validates that each `file_id` belongs to the release
(`ReleaseFileNotFoundError` → 404), that a `mapping_type` comes with a `request_id`, and that a
series mapping carries both season and episode (`ValueError` → 400). `domain/models.py` backs
this up with a check constraint, so a series row without season and episode cannot exist:

```python
CheckConstraint(
    "(mapping_type != 'series') OR (season IS NOT NULL AND episode IS NOT NULL)",
    name="ck_release_files_series_mapping",
),
```

If the mapped request is not yet linked to the release, the repository appends it.

Saving then **re-arms the export**, which is the non-obvious part:

```python
await self._repository.update_release(
    command.release_id,
    last_exported_info_hash=None,
    export_failures_count=0,
)
```

Clearing `last_exported_info_hash` makes an already-exported release eligible again, and
zeroing the failure count gives it a fresh five attempts. If the release is `COMPLETED`, an
`EXPORT` job is queued immediately with trigger `API` so the fix applies without waiting for the
scheduler. A still-downloading release is left alone — export runs on completion anyway. A
failure to queue is logged but does not fail the save.

Passing `request_mapping: null` for a file clears its mapping and hands it back to automapping;
adding `ignored: true` clears it and keeps automapping off it. `ignored: true` alongside a mapping
is a `ValueError` → 400, and any entry without the flag un-ignores its file. Leaving the file out
of the `files` list leaves whatever it has. Ignoring a file named by `regrab_files_unmapped`
settles it as mapping it does. The contract says so
(`ReleaseFileMappingInput.request_mapping`, nullable), and both the editor and the automap button
in the UI rely on it.

## Export

`export_finished.py` joins the qBittorrent download directory to each file's relative path with
`posixpath.join`, so *_Releasarr and the *arrs must see the same filesystem at the same paths*_.

Episode IDs are resolved from Sonarr, not from Releasarr's database — the mapping's
`(season, episode)` is looked up against `get_episodes(series_id)`:

```python
for series_id, files in files_by_series.items():
    episodes = await self._sonarr.get_episodes(series_id)
    episode_map = {(ep.season_number, ep.episode_number): ep.id for ep in episodes}

    for file in files:
        ...
        episode_id = episode_map.get((file.mapping.season, file.mapping.episode))
```

A mapping pointing at an episode Sonarr does not have is skipped. Movies need no lookup —
Radarr resolves the file against the movie id.

A file is only exportable if its mapping names a request that has a `sonarr_series_id` or
`radarr_movie_id`. `manual_import` returning `False` becomes a `RuntimeError`, which increments
`export_failures_count`; at five, the release drops out of the export queue and needs a manual
re-map or re-grab to get back in.

### Skipping what the library already holds

A release is exported again whenever `last_exported_info_hash` stops matching: after every re-grab
and every saved edit. Without more, each of those re-imports every file it carries, so the re-grab
that adds one new episode to an airing season replaces every episode it already delivered. The export therefore
leaves out a file whose last import still stands, judged on three things stored on the row
(`imported_target_id`, `imported_arr_file_id`, `imported_size_bytes`):

| Changed since the last import | Detected by | Outcome |
| --- | --- | --- |
| Nothing | all three match | skipped |
| A re-grab replaced the file | `size_bytes` differs from `imported_size_bytes` | imported |
| The file was remapped | the target episode or movie differs | imported |
| The arr's file was replaced or deleted — a manual import, an upgrade | the target holds another file id, or none | imported |

**The library side is compared by the arr's file id only.** Muxarr remuxes files during the
import, so the library copy's size, hash and inode never match the download even when nothing
has changed; Sonarr and Radarr, on the other hand, give every import a new episode or movie file
id and nothing else changes it. That is also why the id is read back after the import rather
than predicted: the export re-reads the episodes (or the movie) once the command has finished and
records a file only when its target now holds a different id than just before. An unchanged id
means the import did not land — Sonarr rejected it, or the command outlived the wait — and the
file stays unrecorded so the next export tries it again. Recording is best effort: the import has
already succeeded by then, and a lost record costs one redundant import later.

A release whose every mappable file was skipped is marked exported without an import, and leaves
its requests' state to the regular sync.

**A file with no matching record can still be recognised from the arr's history** — one imported
before releasarr kept records, or one whose import could not be read back. Sonarr and Radarr
record every import from outside the library with the file id it created (`FileId`) and the path
it came from (`DroppedPath`); their history does not keep a usable size for a manual import. A
file counts as already delivered, and gets its record, when the target's current file id was
created by an import whose source path ends in the file's own path **and** which happened after
`completed_at`. The last condition is what keeps a re-grab safe: it can put new content at the
same path, and it clears `completed_at` so the sync stamps it again when the new content has
finished downloading, so only an import of what is on disk now qualifies. The history is read
once per series or movie, and only for a target that holds a file; one that cannot be read
counts as empty, so the file is imported as before.

### Keeping existing files

A release added with `keep_existing_files` fills gaps only: a mapped file whose episode or movie
already has a file is left out, whoever put that file there, as though the file were `ignored`.
It is asked at import time, of what Sonarr or Radarr holds then, so an episode that arrived after
the grab is kept too, and one deleted since is imported. The two checks above run first: a file
this release itself delivered counts as delivered, not as left out. For that reason the scheduled
re-grab sweep passes over such a release: its own earlier imports would be in the way of a newer
torrent. Refreshing the request by hand still re-grabs it, and a file the new torrent repacks does
not replace the copy in the library.

The file keeps its mapping and records `skip_reason` (`already_in_library`), which the API
reports on it; it takes no part in the overlap warning. Each export settles the reason afresh
for every file. A Radarr that cannot be read fails the export of such a release, where otherwise
it imports. A release with nothing to import and at least one file left out is marked exported,
even if the episode of another file is not in Sonarr yet: that is logged, and the file is not
tried again until the release is exported anew.
