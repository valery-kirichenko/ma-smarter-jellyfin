"""Play a stereo master while retaining the original Jellyfin track identity."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

import mutagen
from music_assistant_models.config_entries import (
    ConfigEntry,
    ConfigValueOption,
    ProviderConfig,
)
from music_assistant_models.enums import ConfigEntryType, ContentType, StreamType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import MultiPartPath, StreamDetails

from .loudness import combine_loudness, stereo_loudness

EXTENSIONS = (".flac", ".m4a", ".mp3", ".wav", ".ogg", ".opus", ".aiff")
_MAX_TRACK_RANGE = 100
_MAX_IMPLICIT_PARTS = 10
_MAX_PROBED_CANDIDATES = 20
_MIN_SCORE_WITH_DURATION = 65.0
_MIN_SCORE_NO_DURATION = 50.0
_MIN_TITLE_NO_DURATION = 35.0
_MIN_SCORE_MARGIN = 15.0
_RANGE_PREFIX = re.compile(r"^\s*(\d+)[-–—](\d+)(?:\s*[-–—._\s]|$)")
_TRACK_PREFIX = re.compile(r"^\s*(\d+)(?:\s*[-–—._\s]|$)")
_EDITION_PHRASE = re.compile(r"\b(?:(?:19|20)\d{2}\s+remaster(?:ed)?|(?:16|24)\s*bit|\d+\s*khz)\b")
_EDITION_NOISE = frozenset(
    {
        "atmos",
        "dolby",
        "spatial",
        "stereo",
        "lossless",
        "hires",
        "remaster",
        "remastered",
        "eac3",
        "ddp",
        "truehd",
        "24bit",
        "16bit",
    }
)

type TrackKey = tuple[str, int, int] | tuple[str, int]


@dataclass(frozen=True)
class _ProbedFile:
    """Validated metadata for one stereo audio file."""

    file: Path
    audio_format: AudioFormat
    duration: float
    size: int
    mtime_ns: int
    loudness: float | None
    loudness_album: float | None


def normalize_stem(stem: str) -> tuple[str, ...]:
    """Compare stems ignoring case, punctuation and leading zeroes on numbers."""
    text = unicodedata.normalize("NFKC", stem).casefold()
    text = text.replace("'", "").replace("\u2019", "")
    tokens = re.findall(r"[^\W_]+", text)
    return tuple(str(int(tok)) if tok.isascii() and tok.isdigit() else tok for tok in tokens)


def leading_track_key(stem: str) -> TrackKey | None:
    """Extract a leading track number, disc-track pair or track range from a filename stem."""
    if match := _RANGE_PREFIX.match(stem):
        raw_start, raw_end = match.group(1), match.group(2)
        if raw_start.isascii() and raw_end.isascii():
            start, end = int(raw_start), int(raw_end)
            # Treat single-digit-to-zero-padded (e.g. 1-03) or non-increasing pairs as disc-track.
            if (len(raw_start) == 1 and len(raw_end) >= 2 and raw_end.startswith("0")) or (
                start >= end
            ):
                return ("disc_track", start, end)
            if end - start < _MAX_TRACK_RANGE:
                return ("range", start, end)
            return None
    if match := _TRACK_PREFIX.match(stem):
        raw = match.group(1)
        if raw.isascii():
            return ("track", int(raw))
    return None


def _strip_track_prefix(stem: str) -> str:
    """Remove a leading track number, disc-track pair or range from a filename stem."""
    if leading_track_key(stem) is None:
        return stem
    if (match := _RANGE_PREFIX.match(stem)) and (
        match.group(1).isascii() and match.group(2).isascii()
    ):
        return stem[match.end() :]
    if (match := _TRACK_PREFIX.match(stem)) and match.group(1).isascii():
        return stem[match.end() :]
    return stem


def title_tokens(stem: str, *, strip_prefix: bool = True) -> frozenset[str]:
    """Extract normalized title tokens, ignoring common Atmos/remaster format tags."""
    raw = _strip_track_prefix(stem) if strip_prefix else stem
    text = unicodedata.normalize("NFKC", raw).casefold()
    text = text.replace("'", "").replace("\u2019", "")
    cleaned = _EDITION_PHRASE.sub(" ", text)
    tokens = [
        str(int(tok)) if tok.isascii() and tok.isdigit() else tok
        for tok in re.findall(r"[^\W_]+", cleaned)
    ]
    stripped = frozenset(tok for tok in tokens if tok not in _EDITION_NOISE)
    if stripped:
        return stripped
    fallback = [
        str(int(tok)) if tok.isascii() and tok.isdigit() else tok
        for tok in re.findall(r"[^\W_]+", text)
    ]
    return frozenset(fallback)


def title_similarity(expected: frozenset[str], candidate: frozenset[str]) -> float:
    """Compute token-set F1 similarity in [0.0, 1.0]."""
    if not expected or not candidate:
        return 0.0
    overlap = len(expected & candidate)
    return 2.0 * overlap / (len(expected) + len(candidate))


def duration_score(expected: float, actual: float) -> float:
    """Score agreement between Jellyfin duration and stereo file/parts duration."""
    diff = abs(actual - expected)
    rel = diff / max(expected, 1.0)
    if diff <= 2.0 or rel <= 0.015:
        return 35.0
    excess_rel = (diff - 2.0) / max(expected, 1.0)
    if (diff <= 5.0 and excess_rel <= 0.15) or rel <= 0.03:
        return 25.0
    if (diff <= 12.0 and excess_rel <= 0.25) or rel <= 0.08:
        return 10.0
    if (diff <= 25.0 and excess_rel <= 0.35) or rel <= 0.15:
        return -15.0
    return -40.0


def _track_score(
    expected_key: TrackKey | None,
    candidate_keys: Sequence[TrackKey | None],
    *,
    explicit_range: bool,
) -> float:
    """Score agreement between leading track numbers or ranges."""
    if len(candidate_keys) == 1:
        cand_key = candidate_keys[0]
        if expected_key is None or cand_key is None:
            return 0.0
        return 30.0 if expected_key == cand_key else -5.0
    if explicit_range:
        return 30.0
    first_key = candidate_keys[0]
    if expected_key is None or first_key is None:
        return 0.0
    if expected_key == first_key:
        return 15.0
    if (
        expected_key[0] == "track"
        and first_key[0] == "disc_track"
        and expected_key[1] == first_key[2]
    ):
        return 10.0
    return -5.0


def _same_audio_format(left: AudioFormat, right: AudioFormat) -> bool:
    """Return True when two files can be stream-copied in a multi-part concat."""
    return (
        left.content_type,
        left.codec_type,
        left.sample_rate,
        left.bit_depth,
        left.channels,
    ) == (
        right.content_type,
        right.codec_type,
        right.sample_rate,
        right.bit_depth,
        right.channels,
    )


def _expected_duration(track: dict, source: dict) -> float | None:
    """Read Jellyfin's track duration in seconds from RunTimeTicks when available."""
    ticks = track.get("RunTimeTicks")
    if ticks is None:
        ticks = source.get("RunTimeTicks")
    if isinstance(ticks, int | float) and not isinstance(ticks, bool) and ticks > 0:
        seconds = float(ticks) / 10_000_000.0
        if math.isfinite(seconds) and seconds > 0:
            return seconds
    return None


def relative_name(path: str, prefix: str) -> PurePosixPath | None:
    """Compare whole path components using Jellyfin's filesystem conventions."""
    cls = PureWindowsPath if PureWindowsPath(prefix).drive else PurePosixPath
    parent = cls(prefix)
    if not parent.is_absolute() or not parent.name or ".." in parent.parts:
        raise ValueError("Set the absolute Jellyfin Atmos folder, including its name")
    source = cls(path)
    if not source.is_relative_to(parent):
        return None
    relative = source.relative_to(parent)
    if not relative.name or ".." in relative.parts or "\\" in relative.as_posix():
        return None
    return PurePosixPath(*relative.parts)


DEFAULT_ORIGINAL = "/music/atmos"
DEFAULT_SUBSTITUTE = "/media/stereo"
CONF_ENABLE_SUBSTITUTIONS = "enable_substitutions"
CONF_ORIGINAL_FOLDER = "original_folder"
CONF_SUBSTITUTE_FOLDER = "substitute_folder"
CONF_SUBSTITUTE_CODECS = "substitute_codecs"
CONF_FALLBACK_TO_JELLYFIN = "fallback_to_jellyfin"
ACTION_ADD_FOLDER_PAIR = "add_folder_pair"
ACTION_REMOVE_FOLDER_PAIR_PREFIX = "remove_folder_pair:"
CODECS_ALL = "all"
SUPPORTED_CODECS: tuple[str, ...] = (
    CODECS_ALL,
    "eac3",
    "truehd",
    "ac3",
    "dts",
    "flac",
    "alac",
    "aac",
    "mp3",
    "opus",
    "vorbis",
    "pcm",
    "dsd",
)
_SUPPORTED_CODEC_SET = frozenset(SUPPORTED_CODECS)
_EXTRA_PAIR_KEY = re.compile(r"^(?:original|substitute)_folder_([2-9]\d*)$")


@dataclass(frozen=True)
class FolderPair:
    """One original Jellyfin folder mapped to a local stereo substitute root."""

    original: str
    root: Path


def pair_keys(slot: int) -> tuple[str, str]:
    """Return the (original_folder, substitute_folder) config keys for a 1-based pair slot."""
    if slot == 1:
        return CONF_ORIGINAL_FOLDER, CONF_SUBSTITUTE_FOLDER
    return f"{CONF_ORIGINAL_FOLDER}_{slot}", f"{CONF_SUBSTITUTE_FOLDER}_{slot}"


def extra_pair_slots(keys: Iterable[str]) -> list[int]:
    """Return sorted unique extra folder pair slots (>= 2) found in config keys."""
    slots: set[int] = set()
    for key in keys:
        if match := _EXTRA_PAIR_KEY.fullmatch(key):
            slots.add(int(match.group(1)))
    return sorted(slots)


def valid_original(value: object) -> bool:
    """Validate a Jellyfin absolute directory independently of the server OS."""
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        return False
    try:
        relative_name(value.strip(), value.strip())
    except ValueError:
        return False
    return True


def valid_target(value: object) -> bool:
    """Only allow directories below the Home Assistant media mount."""
    if not isinstance(value, str) or "\x00" in value or "\\" in value:
        return False
    path = PurePosixPath(value.strip())
    return (
        path.is_relative_to("/media") and path != PurePosixPath("/media") and ".." not in path.parts
    )


def valid_codecs(value: object) -> bool:
    """Validate a non-empty list of supported audio codecs or the all-codecs option."""
    if not isinstance(value, list) or not value:
        return False
    cleaned: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            return False
        token = item.strip().lower()
        if token not in _SUPPORTED_CODEC_SET:
            return False
        cleaned.add(token)
    return CODECS_ALL not in cleaned or len(cleaned) == 1


def normalize_codec(codec: str) -> str:
    """Map Jellyfin/FFmpeg audio codec identifiers onto supported codec option keys."""
    raw = codec.strip().lower()
    if raw in {"eac3", "ec3", "e-ac-3", "ec-3", "mp4a.a6"}:
        return "eac3"
    if raw in {"truehd", "mlp"}:
        return "truehd"
    if raw in {"ac3", "ac-3", "mp4a.a5"}:
        return "ac3"
    if raw in {"dts", "dca", "dts-hd", "dtshd", "dts_hd", "dts:x", "dtsx"}:
        return "dts"
    if raw.startswith("pcm") or raw in {"wav", "lpcm"}:
        return "pcm"
    if raw.startswith("dsd") or raw in {"dsf", "dff"}:
        return "dsd"
    if raw in {"ogg", "vorbis"}:
        return "vorbis"
    if raw in {"aac", "mp4a"} or raw.startswith("mp4a.40."):
        return "aac"
    if raw in {"mp3", "mpeg", "mp4a.69", "mp4a.6b"}:
        return "mp3"
    return raw


def codec_matches(raw_codec: object, selected: frozenset[str]) -> bool:
    """Return True when a Jellyfin audio stream codec matches the selected codec filter."""
    if CODECS_ALL in selected:
        return True
    if not isinstance(raw_codec, str) or not raw_codec.strip():
        return False
    return normalize_codec(raw_codec) in selected


def _prefix_depth(prefix: str) -> int:
    """Count path components so more specific original folder prefixes match first."""
    cls = PureWindowsPath if PureWindowsPath(prefix).drive else PurePosixPath
    return len(cls(prefix).parts)


def substitution_entries(extra_slots: Sequence[int] = ()) -> tuple[ConfigEntry, ...]:
    """Build fresh substitution settings for a provider instance, including extra folder pairs."""
    switch = CONF_ENABLE_SUBSTITUTIONS
    options = {"category": "substitutions", "requires_reload": True}
    dependent = {**options, "depends_on": switch}
    entries: list[ConfigEntry] = [
        ConfigEntry(key=switch, type=ConfigEntryType.BOOLEAN, default_value=False, **options),
        ConfigEntry(
            key=CONF_ORIGINAL_FOLDER,
            type=ConfigEntryType.STRING,
            default_value=DEFAULT_ORIGINAL,
            validate=valid_original,
            **dependent,
        ),
        ConfigEntry(
            key=CONF_SUBSTITUTE_FOLDER,
            type=ConfigEntryType.STRING,
            default_value=DEFAULT_SUBSTITUTE,
            validate=valid_target,
            **dependent,
        ),
    ]
    for display_index, slot in enumerate(sorted({s for s in extra_slots if s >= 2}), start=2):
        orig_key, sub_key = pair_keys(slot)
        entries.extend(
            (
                ConfigEntry(
                    key=f"folder_pair_{slot}",
                    type=ConfigEntryType.DIVIDER,
                    required=False,
                    translation_key="folder_pair",
                    translation_params=[str(display_index)],
                    category="substitutions",
                    depends_on=switch,
                ),
                ConfigEntry(
                    key=orig_key,
                    type=ConfigEntryType.STRING,
                    required=True,
                    default_value=None,
                    validate=valid_original,
                    translation_key=CONF_ORIGINAL_FOLDER,
                    **dependent,
                ),
                ConfigEntry(
                    key=sub_key,
                    type=ConfigEntryType.STRING,
                    required=True,
                    default_value=None,
                    validate=valid_target,
                    translation_key=CONF_SUBSTITUTE_FOLDER,
                    **dependent,
                ),
                ConfigEntry(
                    key=f"remove_folder_pair_{slot}",
                    type=ConfigEntryType.ACTION,
                    action=f"{ACTION_REMOVE_FOLDER_PAIR_PREFIX}{slot}",
                    required=False,
                    translation_key="remove_folder_pair",
                    translation_params=[str(display_index)],
                    category="substitutions",
                    depends_on=switch,
                ),
            )
        )
    entries.extend(
        (
            ConfigEntry(
                key=ACTION_ADD_FOLDER_PAIR,
                type=ConfigEntryType.ACTION,
                action=ACTION_ADD_FOLDER_PAIR,
                required=False,
                category="substitutions",
                depends_on=switch,
            ),
            ConfigEntry(
                key=CONF_SUBSTITUTE_CODECS,
                type=ConfigEntryType.STRING,
                required=True,
                multi_value=True,
                options=[ConfigValueOption(value=codec) for codec in SUPPORTED_CODECS],
                default_value=["eac3"],
                validate=valid_codecs,
                **dependent,
            ),
            ConfigEntry(
                key=CONF_FALLBACK_TO_JELLYFIN,
                type=ConfigEntryType.BOOLEAN,
                default_value=True,
                **dependent,
            ),
        )
    )
    return tuple(entries)


@dataclass(frozen=True)
class StereoMaster:
    """Read-only folder pair mappings for an administrator's Jellyfin account."""

    pairs: tuple[FolderPair, ...] = ()
    fallback: bool = True
    media: Path = Path("/media")
    codecs: frozenset[str] = frozenset({"eac3"})

    @property
    def enabled(self) -> bool:
        """Return True when at least one substitution folder pair is configured."""
        return bool(self.pairs)

    @classmethod
    def from_config(cls, config: ProviderConfig) -> StereoMaster:
        """Use only the current provider instance's settings."""
        if not config.get_value(CONF_ENABLE_SUBSTITUTIONS, False):
            return cls()
        pairs: list[FolderPair] = []
        prefix = str(config.get_value(CONF_ORIGINAL_FOLDER) or DEFAULT_ORIGINAL).strip()
        target = str(config.get_value(CONF_SUBSTITUTE_FOLDER) or DEFAULT_SUBSTITUTE).strip()
        if not valid_original(prefix) or not valid_target(target):
            raise ValueError("Check the original and substitute folders in Smarter Jellyfin")
        pairs.append(FolderPair(prefix, Path(target)))
        for slot in extra_pair_slots(config.values.keys()):
            orig_key, sub_key = pair_keys(slot)
            raw_orig = config.get_value(orig_key)
            raw_sub = config.get_value(sub_key)
            extra_orig = str(raw_orig).strip() if isinstance(raw_orig, str) else ""
            extra_sub = str(raw_sub).strip() if isinstance(raw_sub, str) else ""
            if not extra_orig and not extra_sub:
                continue
            if not valid_original(extra_orig) or not valid_target(extra_sub):
                raise ValueError("Check the original and substitute folders in Smarter Jellyfin")
            pairs.append(FolderPair(extra_orig, Path(extra_sub)))
        raw_codecs = config.get_value(CONF_SUBSTITUTE_CODECS)
        codecs = (
            frozenset(item.strip().lower() for item in raw_codecs)  # type: ignore[union-attr]
            if valid_codecs(raw_codecs)
            else frozenset({"eac3"})
        )
        return cls(
            pairs=tuple(pairs),
            fallback=bool(config.get_value(CONF_FALLBACK_TO_JELLYFIN, True)),
            codecs=codecs,
        )

    def _allowed_root_for(self, file: Path) -> Path | None:
        """Return the validated substitute root containing file, or None if outside all roots."""
        media_root = self.media.resolve(strict=True)
        for pair in self.pairs:
            try:
                root = pair.root.resolve(strict=True)
            except OSError:
                continue
            if (
                root == pair.root
                and root != media_root
                and root.is_relative_to(media_root)
                and file.is_relative_to(root)
            ):
                return root
        return None

    def open_file(self, path: str, flags: int) -> int:
        """Accept only regular files in a configured media directory, including on seek."""
        file = Path(path)
        if (
            not self.pairs
            or file.suffix.lower() not in EXTENSIONS
            or ".." in file.parts
            or self._allowed_root_for(file) is None
            or file.resolve(strict=True) != file
            or not file.is_file()
        ):
            raise ValueError("Outside stereo directory or unsupported file")
        fd = os.open(file, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Not a regular stereo file")
            if os.name == "posix" and Path(f"/proc/self/fd/{fd}").resolve(strict=True) != file:
                raise ValueError("Stereo file changed while opening")
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _override(self, root: Path, relative: PurePosixPath) -> list[Path] | None:
        """Resolve a string or ordered list of relative targets from stereo-map.json."""
        overrides = root / "stereo-map.json"
        if not overrides.is_file():
            return None
        if overrides.is_symlink() or overrides.stat().st_size > 4_000_000:
            raise ValueError("Invalid stereo-map.json")
        mapping = json.loads(overrides.read_text(encoding="utf-8-sig"))
        if not isinstance(mapping, dict):
            raise TypeError("Expected a JSON object in stereo-map.json")
        key = relative.as_posix()
        if key not in mapping:
            return None
        raw = mapping[key]
        entries = [raw] if isinstance(raw, str) else raw
        if not isinstance(entries, list) or not entries:
            raise ValueError("Expected a relative path or non-empty list in stereo-map.json")
        resolved: list[Path] = []
        for entry in entries:
            if not isinstance(entry, str) or not entry.strip():
                raise ValueError("Expected a relative path in stereo-map.json")
            target = Path(entry)
            if target.is_absolute() or ".." in target.parts:
                raise ValueError("Expected a relative target in stereo-map.json")
            resolved.append(root / target)
        return resolved

    def _explicit_range_parts(
        self,
        start: int,
        end: int,
        audio_files: Sequence[Path],
        file_keys: dict[Path, TrackKey | None],
    ) -> tuple[Path, ...] | None:
        """Resolve an explicit track range to unique stereo files in track order."""
        by_track: dict[int, list[Path]] = {}
        by_disc: dict[int, dict[int, list[Path]]] = {}
        for entry in audio_files:
            key = file_keys[entry]
            if key is None:
                continue
            if key[0] == "track":
                by_track.setdefault(key[1], []).append(entry)
            elif key[0] == "disc_track":
                by_disc.setdefault(key[1], {}).setdefault(key[2], []).append(entry)
        if all(len(by_track.get(num, ())) == 1 for num in range(start, end + 1)):
            return tuple(by_track[num][0] for num in range(start, end + 1))
        disc_matches = [
            tuple(tracks[num][0] for num in range(start, end + 1))
            for tracks in by_disc.values()
            if all(len(tracks.get(num, ())) == 1 for num in range(start, end + 1))
        ]
        if len(disc_matches) == 1:
            return disc_matches[0]
        return None

    def _implicit_multipart_candidates(
        self,
        expected_tokens: frozenset[str],
        audio_files: Sequence[Path],
        file_keys: dict[Path, TrackKey | None],
        file_tokens: dict[Path, frozenset[str]],
    ) -> list[tuple[Path, ...]]:
        """Build contiguous multi-track slices where every part adds new title token coverage."""
        if len(expected_tokens) < 2:
            return []
        grouped: dict[int | None, dict[int, list[Path]]] = {}
        for entry in audio_files:
            key = file_keys[entry]
            if key is None:
                continue
            if key[0] == "track":
                grouped.setdefault(None, {}).setdefault(key[1], []).append(entry)
            elif key[0] == "disc_track":
                grouped.setdefault(key[1], {}).setdefault(key[2], []).append(entry)
        slices: list[tuple[Path, ...]] = []
        for by_num in grouped.values():
            ordered = sorted((num, hits[0]) for num, hits in by_num.items() if len(hits) == 1)
            for idx, (first_num, first_path) in enumerate(ordered):
                first_overlap = file_tokens[first_path] & expected_tokens
                if not first_overlap:
                    continue
                covered = set(first_overlap)
                current = [first_path]
                prev_num = first_num
                for num, path in ordered[idx + 1 : idx + _MAX_IMPLICIT_PARTS]:
                    if num != prev_num + 1:
                        break
                    new_overlap = (file_tokens[path] & expected_tokens) - covered
                    if not new_overlap:
                        break
                    covered.update(new_overlap)
                    current.append(path)
                    prev_num = num
                    slices.append(tuple(current))
        return slices

    def _scored_match(
        self,
        expected_stem: str,
        audio_files: Sequence[Path],
        expected_duration: float | None,
        fallback_title: str,
        logger,
    ) -> list[_ProbedFile]:
        """Score fallback candidates using track number, cleaned title and duration agreement."""
        expected_key = leading_track_key(expected_stem)
        expected_tokens = title_tokens(expected_stem)
        if not expected_tokens and fallback_title:
            expected_tokens = title_tokens(fallback_title, strip_prefix=False)
        file_keys = {entry: leading_track_key(entry.stem) for entry in audio_files}
        file_tokens = {entry: title_tokens(entry.stem) for entry in audio_files}
        candidates: dict[tuple[Path, ...], bool] = {(entry,): False for entry in audio_files}
        if expected_key is not None and expected_key[0] == "range":
            range_parts = self._explicit_range_parts(
                expected_key[1], expected_key[2], audio_files, file_keys
            )
            if range_parts is not None:
                candidates[range_parts] = True
        else:
            for part_slice in self._implicit_multipart_candidates(
                expected_tokens, audio_files, file_keys, file_tokens
            ):
                candidates.setdefault(part_slice, False)
        plausible: list[tuple[float, float, float, tuple[Path, ...]]] = []
        for files_tuple, explicit_range in candidates.items():
            t_score = _track_score(
                expected_key, [file_keys[p] for p in files_tuple], explicit_range=explicit_range
            )
            cand_tokens = frozenset().union(*(file_tokens[p] for p in files_tuple))
            ti_score = 50.0 * title_similarity(expected_tokens, cand_tokens)
            if t_score <= 0 and ti_score <= 0:
                continue
            plausible.append((t_score + ti_score, t_score, ti_score, files_tuple))
        if not plausible:
            raise ValueError("0 matches, expected one")
        plausible.sort(key=lambda item: item[0], reverse=True)
        probed_cache: dict[Path, _ProbedFile | None] = {}

        def probe_tuple(files_tuple: tuple[Path, ...]) -> list[_ProbedFile] | None:
            parts: list[_ProbedFile] = []
            for file in files_tuple:
                if file not in probed_cache:
                    try:
                        probed_cache[file] = self._probe_file(file)
                    except (
                        OSError,
                        ValueError,
                        TypeError,
                        AttributeError,
                        mutagen.MutagenError,
                    ):
                        probed_cache[file] = None
                info = probed_cache[file]
                if info is None:
                    return None
                if parts and not _same_audio_format(parts[0].audio_format, info.audio_format):
                    return None
                parts.append(info)
            return parts

        scored: list[tuple[float, float, float, float, list[_ProbedFile]]] = []
        for fn_score, t_score, ti_score, files_tuple in plausible[:_MAX_PROBED_CANDIDATES]:
            parts = probe_tuple(files_tuple)
            if parts is None:
                continue
            actual_dur = sum(part.duration for part in parts)
            d_score = (
                duration_score(expected_duration, actual_dur)
                if expected_duration is not None
                else 0.0
            )
            scored.append((fn_score + d_score, t_score, ti_score, d_score, parts))
        if not scored:
            raise ValueError("0 valid stereo matches")
        scored.sort(key=lambda item: item[0], reverse=True)
        best_total, best_t, best_ti, best_d, best_parts = scored[0]
        if expected_duration is not None:
            if best_total < _MIN_SCORE_WITH_DURATION:
                raise ValueError(
                    f"No confident stereo match (best score {best_total:.1f}, "
                    f"need {_MIN_SCORE_WITH_DURATION:.0f})"
                )
        elif best_total < _MIN_SCORE_NO_DURATION or best_ti < _MIN_TITLE_NO_DURATION:
            raise ValueError(
                f"No confident stereo match without duration (best score {best_total:.1f})"
            )
        if len(scored) > 1 and (best_total - scored[1][0]) < _MIN_SCORE_MARGIN:
            raise ValueError(
                f"Ambiguous stereo match (top scores {best_total:.1f} and {scored[1][0]:.1f})"
            )
        logger.debug(
            "Scored stereo match: total=%.1f (track=%.0f, title=%.1f, duration=%.1f, parts=%d)",
            best_total,
            best_t,
            best_ti,
            best_d,
            len(best_parts),
        )
        return best_parts

    def _resolve_probed(
        self,
        root: Path,
        relative: PurePosixPath,
        expected_duration: float | None,
        fallback_title: str,
        logger,
    ) -> list[_ProbedFile]:
        """Use explicit override, exact stem or normalized stem first; fall back to scoring."""
        media_root = self.media.resolve(strict=True)
        if (
            root.resolve(strict=True) != root
            or root == media_root
            or not root.is_relative_to(media_root)
        ):
            raise ValueError("Invalid stereo root")
        if (override := self._override(root, relative)) is not None:
            return [self._probe_file(file) for file in override]
        expected = root.joinpath(*relative.parts)
        folder = expected.parent
        if folder.resolve(strict=True) != folder:
            raise ValueError("Symlink in stereo folder")
        audio_files = [
            entry
            for entry in folder.iterdir()
            if entry.suffix.lower() in EXTENSIONS and not entry.is_dir()
        ]
        # Fast path 1: exact filename stem match (ignoring extension).
        exact = [entry for entry in audio_files if entry.stem == expected.stem]
        if len(exact) == 1:
            return [self._probe_file(exact[0])]
        if len(exact) > 1:
            raise ValueError(f"{len(exact)} exact matches, expected one")
        # Fast path 2: normalized filename stem match (no special symbols, trimmed leading zeroes).
        if wanted := normalize_stem(expected.stem):
            normalized = [entry for entry in audio_files if normalize_stem(entry.stem) == wanted]
            if len(normalized) == 1:
                return [self._probe_file(normalized[0])]
            if len(normalized) > 1:
                raise ValueError(f"{len(normalized)} normalized matches, expected one")
        # Fallback: guarded scoring across single-file and multi-part candidates.
        return self._scored_match(
            expected.stem, audio_files, expected_duration, fallback_title, logger
        )

    def _probe_file(self, file: Path) -> _ProbedFile:
        """Read one validated stereo file's audio format, duration, stat and loudness tags."""
        with os.fdopen(self.open_file(str(file), os.O_RDONLY), "rb") as stream:
            metadata = os.fstat(stream.fileno())
            sound = mutagen.File(stream)
            if sound is None or sound.info.channels != 2:
                raise ValueError("Expected two audio channels")
            info = sound.info
            loudness, album = stereo_loudness(sound.tags)
            rate = int(getattr(info, "sample_rate", 48000))
            duration = float(info.length)
            if rate <= 0 or duration <= 0 or not math.isfinite(duration):
                raise ValueError("Invalid sample rate or duration")
            codec = getattr(info, "codec", None) or ""
            if codec.startswith("mp4a.40."):
                codec = "aac"
            fmt = AudioFormat(
                content_type=ContentType.try_parse(file.suffix[1:].lower()),
                codec_type=ContentType.try_parse(codec) if codec else ContentType.UNKNOWN,
                sample_rate=rate,
                bit_depth=getattr(info, "bits_per_sample", None) or 16,
                bit_rate=getattr(info, "bitrate", None),
                channels=2,
            )
            return _ProbedFile(
                file=file,
                audio_format=fmt,
                duration=duration,
                size=metadata.st_size,
                mtime_ns=metadata.st_mtime_ns,
                loudness=loudness,
                loudness_album=album,
            )

    def _build_stream_details(
        self, probed: list[_ProbedFile], item_id: str, instance: str
    ) -> StreamDetails:
        """Build StreamDetails from one or more probed stereo files without copying Atmos gain."""
        first = probed[0]
        if len(probed) == 1:
            return StreamDetails(
                provider=instance,
                item_id=item_id,
                audio_format=first.audio_format,
                stream_type=StreamType.LOCAL_FILE,
                path=str(first.file),
                size=first.size,
                data={"mtime_ns": first.mtime_ns},
                loudness=first.loudness,
                loudness_album=first.loudness_album,
                duration=first.duration,
                can_seek=True,
                allow_seek=True,
            )
        # MA's multi-file concat uses stream copy, so every part must share the same audio format.
        for part in probed[1:]:
            if not _same_audio_format(first.audio_format, part.audio_format):
                raise ValueError("Stereo parts must share the same audio format")
        # MA's get_parts_from_position skips parts <= 2s even at seek 0; omit part durations then.
        part_durations = all(part.duration > 2.0 for part in probed)
        return StreamDetails(
            provider=instance,
            item_id=item_id,
            audio_format=first.audio_format,
            stream_type=StreamType.LOCAL_FILE,
            path=[
                MultiPartPath(
                    path=str(part.file), duration=part.duration if part_durations else None
                )
                for part in probed
            ],
            size=sum(part.size for part in probed),
            data={"parts": [(part.size, part.mtime_ns) for part in probed]},
            loudness=combine_loudness([(part.loudness, part.duration) for part in probed]),
            loudness_album=combine_loudness(
                [(part.loudness_album, part.duration) for part in probed]
            ),
            duration=sum(part.duration for part in probed),
            can_seek=True,
            allow_seek=True,
        )

    def resolve(self, track: dict, instance: str, logger) -> StreamDetails | None:
        """Decide on audio after the authenticated Jellyfin lookup, before stream creation."""
        if not self.pairs:
            return None
        sources = track.get("MediaSources") or []
        source = sources[0] if sources else {}
        audio = next(
            (
                s
                for s in track.get("MediaStreams") or source.get("MediaStreams") or []
                if s.get("Type") == "Audio"
            ),
            {},
        )
        if not codec_matches(audio.get("Codec"), self.codecs):
            return None
        if not track.get("CanDownload") or track.get("PlayAccess", "Full") != "Full":
            return None
        item_id = track["Id"]
        path = track.get("Path") or source.get("Path")
        expected_duration = _expected_duration(track, source)
        fallback_title = str(track.get("Name") or "")
        if not path:
            logger.warning(
                "Stereo master unavailable for Jellyfin item %s (%s). %s",
                item_id,
                "Missing Jellyfin path",
                "Using Jellyfin audio." if self.fallback else "Playback blocked.",
            )
            if self.fallback:
                return None
            raise MediaNotFoundError("No matching stereo master available")
        matches: list[tuple[int, int, FolderPair, PurePosixPath]] = []
        for idx, pair in enumerate(self.pairs):
            try:
                relative = relative_name(path, pair.original)
            except ValueError:
                continue
            if relative is not None:
                matches.append((-_prefix_depth(pair.original), idx, pair, relative))
        if not matches:
            return None
        matches.sort(key=lambda item: (item[0], item[1]))
        best_depth = matches[0][0]
        matches = [item for item in matches if item[0] == best_depth]
        first_err: Exception | None = None
        for _, _, pair, relative in matches:
            try:
                probed = self._resolve_probed(
                    pair.root, relative, expected_duration, fallback_title, logger
                )
                details = self._build_stream_details(probed, item_id, instance)
            except (
                OSError,
                ValueError,
                TypeError,
                AttributeError,
                mutagen.MutagenError,
            ) as err:
                if first_err is None:
                    first_err = err
                continue
            if len(probed) == 1:
                logger.info(
                    "Using stereo master for Jellyfin item %s (%s)", item_id, probed[0].file.suffix
                )
            else:
                logger.info(
                    "Using %d stereo master parts for Jellyfin item %s (%s)",
                    len(probed),
                    item_id,
                    probed[0].file.suffix,
                )
            return details
        assert first_err is not None
        logger.warning(
            "Stereo master unavailable for Jellyfin item %s (%s). %s",
            item_id,
            str(first_err) if type(first_err) is ValueError else type(first_err).__name__,
            "Using Jellyfin audio." if self.fallback else "Playback blocked.",
        )
        if self.fallback:
            return None
        raise MediaNotFoundError("No matching stereo master available") from first_err
