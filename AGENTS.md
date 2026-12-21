# AGENTS.md

Instructions for AI coding agents working on **Smarter Jellyfin** (`valery-kirichenko/ma-smarter-jellyfin`).

## Purpose & Scope

Smarter Jellyfin is a standalone Music Assistant community provider (`domain: smarter_jellyfin`) derived from Music Assistant's built-in Jellyfin provider. It substitutes local two-channel stereo masters at playback time for Jellyfin Dolby Atmos (E-AC-3) tracks while preserving the original Jellyfin track IDs, library entries, favorites, and playlists.

- Target runtime: Music Assistant Community Catalog (Marketplace) releases and official **Music Assistant DEV SERVER** loading from branch `master`.
- Keep all changes self-contained inside this provider. Do not require Music Assistant core patches, custom server builds, or replacing the built-in `jellyfin` provider.
- Community Catalog releases are published via SemVer GitHub Releases (`vMAJOR.MINOR.PATCH`).

## Repository Layout

- `smarter_jellyfin/__init__.py` — Provider entry point (`SmarterJellyfinProvider`), Jellyfin API calls, favorites, playlist edits, `open_local_file`, and `get_stream_details`.
- `smarter_jellyfin/substitutions.py` — Config entries, path/symlink security boundary (`StereoMaster.open_file`), hybrid stereo file matching (fast path + guarded scored fallback), multi-part `MultiPartPath` probing, and `StreamDetails` construction.
- `smarter_jellyfin/loudness.py` — ReplayGain / R128 tag parsing (`stereo_loudness`), multi-part loudness aggregation (`combine_loudness`), and source-change loudness/duration cache isolation (`MasterLoudness`).
- `smarter_jellyfin/parsers.py` — Jellyfin item parsers and original Jellyfin loudness parsing.
- `smarter_jellyfin/setup_flow.py` — Password and Quick Connect setup flows.
- `smarter_jellyfin/const.py` — Domain and Jellyfin field constants.
- `smarter_jellyfin/manifest.json`, `strings.json`, `translations/` — Provider metadata and UI labels (`translations/<locale>.json` must match Music Assistant's built-in locale filename, e.g. `ru_RU.json`, so `TranslationController.ensure_locale_loaded` merges it).
- `tests/verify_provider.py` — Offline end-to-end verification suite against Music Assistant nightly (discovery, setup, substitutions, scoring, loudness, gapless flow, and `ffmpeg` multi-part concat/seek).
- `.github/workflows/ci.yml` — Nightly community provider validation + Dockerized `verify_provider.py` run.

## Key Invariants

### Identity & Substitution Boundary
- Never alter Jellyfin item IDs, favorites targets, or playlist memberships. Substitution happens only when building `StreamDetails` in `get_stream_details()`.
- Keep `smarter_jellyfin` isolated from the built-in `jellyfin` provider so both can load side by side without symbol collisions.
- Library selection (`CONF_LIBRARIES = "libraries"`) is a required multi-select (`LIBRARIES_ALL = "all"` or one or more specific Jellyfin music library IDs; mixing `"all"` with specific IDs is rejected) that filters `get_library_artists`, `get_library_albums`, `get_library_tracks`, and `search` (`artist`/`album`/`track`). Selecting `["all"]` (also the settings default) includes all accessible music libraries; specific IDs with no matching Jellyfin libraries must return empty rather than silently importing everything. `get_config_entries()` runs before `handle_async_init()` during load, so it must return `options=[]` when `self._client` is not yet initialized and populate live options (leading with `"all"`, cached fallback on transient errors, and disabled entries for stale stored IDs) once connected.

### File Matching & Multi-Part Playback (`substitutions.py`)
- Resolution order inside the matching relative folder:
  1. `stereo-map.json` override (relative string or non-empty ordered list of relative paths).
  2. Exact filename stem match (ignoring extension).
  3. Normalized filename stem match (NFKC, casefolded, apostrophes removed, punctuation ignored, leading zeroes trimmed on ASCII digits).
  4. Guarded scored fallback combining edition-cleaned title similarity, leading track number/disc-track/range agreement, and Jellyfin `RunTimeTicks` vs stereo duration.
- Edition noise stripping removes only mastering/channel markers (`Dolby Atmos`, `2024 Remaster`, `Stereo`, `24-bit`, `96kHz`, etc.) and must preserve version words such as `Live`, `Acoustic`, `Remix`, `Instrumental`, and `Radio Edit`.
- Never silently substitute a wrong track: scored fallback requires both a minimum confidence score and a runner-up margin, and rejects duration-mismatched or ambiguous candidates.
- Multi-part matches (`list[MultiPartPath]`) must share identical container, codec, sample rate, bit depth, and 2 channels (required by MA's `ffmpeg -f concat -acodec copy` stream copy).
- **MA short-part quirk**: Music Assistant's `get_parts_from_position()` skips parts with `duration <= 2.0` even at `seek_position=0`. Omit per-part `duration` (`None`) on `MultiPartPath` whenever any part is `<= 2.0s`.

### Local File Security (`StereoMaster.open_file`)
- Every stereo file read (both during probing and during playback/seek via `open_local_file`) must go through `StereoMaster.open_file()`.
- Enforce: every configured substitute pair root strictly under `/media`, allowed `EXTENSIONS`, no `..`, no symlinks (`resolve(strict=True)` + `O_NOFOLLOW`), regular file (`S_ISREG`), and `/proc/self/fd/<fd>` re-verification on POSIX.
- Multiple folder pairs are configured via dynamic `ACTION` entries (`add_folder_pair`, `remove_folder_pair:<slot>`) with stable slot keys (`original_folder` / `substitute_folder` for slot 1, `original_folder_<slot>` / `substitute_folder_<slot>` for slots >= 2), matched by most specific original folder prefix first. Codec filtering uses the required multi-select `substitute_codecs` entry (`"all"` or one or more specific codecs).

### Loudness & Gapless Isolation (`loudness.py`)
- Never copy Atmos loudness onto a stereo substitute. Read stereo ReplayGain / R128 tags (stripping NUL bytes from iTunes freeform atoms and splitting `R128_*_GAIN` on whitespace). For multi-part files, combine loudness via duration-weighted energy mean only when every part has a valid tag; otherwise return `None` so MA measures the concatenated stream.
- Persist source identity in cache category `1` (`allow_bypass=False`) so favorite edits (which clear category `0`) and normal cache clears do not wipe the marker.
- On source switches (Atmos <-> stereo, file edits, tag edits), delete only `PROVIDER_LOUDNESS_DOMAIN` and `LOUDNESS_ANALYSIS_DOMAIN` rows/failures plus MA's `MEASURED_DURATION_CACHE` entry. Never wipe unrelated analysis (e.g. Smart Fades) or the full library.
- Keep `max_concurrent_streams` unrestricted and report probed stereo duration in `StreamDetails.duration` so gapless Queue Flow Mode and `declared_frames` stay sample-accurate.

## Verification & Style

- **Offline test suite (matches CI)**:
  ```bash
  docker run --rm --network none --env PYTHONDEVMODE=1 \
    --volume "$PWD:/repo:ro" --entrypoint python \
    ghcr.io/music-assistant/server:nightly -IB /repo/tests/verify_provider.py
  ```
- **Lint & format**:
  ```bash
  uvx ruff check --extend-select S105 .
  uvx ruff format --check --line-length 100 smarter_jellyfin tests
  ```
- Keep new code covered by unit and integration assertions in `tests/verify_provider.py`, including `ffmpeg`-backed tests when touching audio decoding, gapless flow, or multi-part playback.
- After pushing to `master`, confirm both GitHub Actions jobs in `.github/workflows/ci.yml` pass.

## Privacy & Public Hygiene

- This is a public repository. Never include personal NAS/host paths, credentials, access tokens, or personal album/track names in code, tests, logs, README, or commit messages. Use generic placeholders (`Artist/Album/01 - Title.m4a`, `Alpha`/`Beta`/`Gamma`, `/music/atmos`, `/media/stereo`).
- Keep `README.md` focused on the current standalone installation workflows (Music Assistant Marketplace / Community Catalog and DEV SERVER).
