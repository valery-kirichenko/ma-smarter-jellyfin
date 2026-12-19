"""Play a stereo master while retaining the original Jellyfin track identity."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

import mutagen
from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
from music_assistant_models.enums import ConfigEntryType, ContentType, StreamType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import MultiPartPath, StreamDetails

from .loudness import combine_loudness, stereo_loudness

EXTENSIONS = (".flac", ".m4a", ".mp3", ".wav", ".ogg", ".opus", ".aiff")
_MAX_TRACK_RANGE = 100
_RANGE_PREFIX = re.compile(r"^\s*(\d+)[-–—](\d+)(?:\s*[-–—._\s]|$)")
_TRACK_PREFIX = re.compile(r"^\s*(\d+)(?:\s*[-–—._\s]|$)")


def normalize_stem(stem: str) -> tuple[str, ...]:
    """Compare stems ignoring case, punctuation and leading zeroes on numbers."""
    text = unicodedata.normalize("NFKC", stem).casefold()
    text = text.replace("'", "").replace("\u2019", "")
    tokens = re.findall(r"[^\W_]+", text)
    return tuple(str(int(tok)) if tok.isascii() and tok.isdigit() else tok for tok in tokens)


def leading_track_key(stem: str) -> tuple[str, int, int] | tuple[str, int] | None:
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


def substitution_entries() -> tuple[ConfigEntry, ...]:
    """Build fresh settings for each provider instance."""
    switch = "enable_substitutions"
    options = {"category": "substitutions", "requires_reload": True}
    dependent = {**options, "depends_on": switch}
    return (
        ConfigEntry(key=switch, type=ConfigEntryType.BOOLEAN, default_value=False, **options),
        ConfigEntry(
            key="original_folder",
            type=ConfigEntryType.STRING,
            default_value=DEFAULT_ORIGINAL,
            validate=valid_original,
            **dependent,
        ),
        ConfigEntry(
            key="substitute_folder",
            type=ConfigEntryType.STRING,
            default_value=DEFAULT_SUBSTITUTE,
            validate=valid_target,
            **dependent,
        ),
        ConfigEntry(key="eac3_only", type=ConfigEntryType.BOOLEAN, default_value=True, **dependent),
        ConfigEntry(
            key="fallback_to_jellyfin",
            type=ConfigEntryType.BOOLEAN,
            default_value=True,
            **dependent,
        ),
    )


@dataclass(frozen=True)
class StereoMaster:
    """One read-only mapping for an administrator's Jellyfin account."""

    prefix: str
    root: Path
    fallback: bool = True
    media: Path = Path("/media")
    eac3_only: bool = True

    @classmethod
    def from_config(cls, config: ProviderConfig) -> StereoMaster:
        """Use only the current provider instance's settings."""
        if not config.get_value("enable_substitutions", False):
            return cls("", Path("/media"))
        prefix = str(config.get_value("original_folder") or DEFAULT_ORIGINAL).strip()
        target = str(config.get_value("substitute_folder") or DEFAULT_SUBSTITUTE).strip()
        if not valid_original(prefix) or not valid_target(target):
            raise ValueError("Check the original and substitute folders in Smarter Jellyfin")
        return cls(
            prefix,
            Path(target),
            bool(config.get_value("fallback_to_jellyfin", True)),
            eac3_only=bool(config.get_value("eac3_only", True)),
        )

    def open_file(self, path: str, flags: int) -> int:
        """Accept only regular files in the configured media directory, including on seek."""
        file = Path(path)
        root = self.root.resolve(strict=True)
        if (
            not self.prefix
            or not root.is_relative_to(self.media.resolve(strict=True))
            or root != self.root
            or file.suffix.lower() not in EXTENSIONS
            or not file.is_relative_to(root)
            or ".." in file.parts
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

    def _override(self, relative: PurePosixPath) -> list[Path] | None:
        """Resolve a string or ordered list of relative targets from stereo-map.json."""
        overrides = self.root / "stereo-map.json"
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
            resolved.append(self.root / target)
        return resolved

    def _candidates(self, relative: PurePosixPath) -> list[Path]:
        """Match an explicit override, exact stem, normalized stem or leading track number/range."""
        if self.root.resolve(strict=True) != self.root or not self.root.is_relative_to(
            self.media.resolve(strict=True)
        ):
            raise ValueError("Invalid stereo root")
        if (override := self._override(relative)) is not None:
            return override
        expected = self.root.joinpath(*relative.parts)
        folder = expected.parent
        if folder.resolve(strict=True) != folder:
            raise ValueError("Symlink in stereo folder")
        audio_files = [
            entry
            for entry in folder.iterdir()
            if entry.suffix.lower() in EXTENSIONS and not entry.is_dir()
        ]
        # Step 1: exact filename stem match (ignoring extension).
        exact = [entry for entry in audio_files if entry.stem == expected.stem]
        if len(exact) == 1:
            return exact
        if len(exact) > 1:
            raise ValueError(f"{len(exact)} exact matches, expected one")
        # Step 2: normalized filename stem match (no special symbols, trimmed leading zeroes).
        if wanted := normalize_stem(expected.stem):
            normalized = [entry for entry in audio_files if normalize_stem(entry.stem) == wanted]
            if len(normalized) == 1:
                return normalized
            if len(normalized) > 1:
                raise ValueError(f"{len(normalized)} normalized matches, expected one")
        # Step 3: leading track number, disc-track pair, or track-number range -> individual files.
        key = leading_track_key(expected.stem)
        if key is None:
            raise ValueError("0 matches, expected one")
        same_key = [entry for entry in audio_files if leading_track_key(entry.stem) == key]
        if len(same_key) == 1:
            return same_key
        if len(same_key) > 1:
            raise ValueError(f"{len(same_key)} track-number matches, expected one")
        if key[0] == "range":
            _, start, end = key
            by_track: dict[int, list[Path]] = {}
            for entry in audio_files:
                entry_key = leading_track_key(entry.stem)
                if entry_key is not None and entry_key[0] == "track":
                    by_track.setdefault(entry_key[1], []).append(entry)
            parts: list[Path] = []
            for track_num in range(start, end + 1):
                hits = by_track.get(track_num, [])
                if len(hits) != 1:
                    raise ValueError(
                        f"{len(hits)} matches for track {track_num} in range {start}-{end}"
                    )
                parts.append(hits[0])
            return parts
        raise ValueError("0 matches, expected one")

    def _probe_file(
        self, file: Path
    ) -> tuple[AudioFormat, float, int, int, float | None, float | None]:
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
            codec = getattr(info, "codec", "")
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
            return fmt, duration, metadata.st_size, metadata.st_mtime_ns, loudness, album

    def _probe(self, files: list[Path], item_id: str, instance: str) -> StreamDetails:
        """Read one or more stereo files' headers and durations. Do not copy Atmos gain."""
        probed = [(file, *self._probe_file(file)) for file in files]
        first_file, first_fmt, first_dur, first_size, first_mtime, first_loud, first_alb = probed[0]
        if len(probed) == 1:
            return StreamDetails(
                provider=instance,
                item_id=item_id,
                audio_format=first_fmt,
                stream_type=StreamType.LOCAL_FILE,
                path=str(first_file),
                size=first_size,
                data={"mtime_ns": first_mtime},
                loudness=first_loud,
                loudness_album=first_alb,
                duration=first_dur,
                can_seek=True,
                allow_seek=True,
            )
        # MA's multi-file concat uses stream copy, so every part must share the same audio format.
        ref = (
            first_fmt.content_type,
            first_fmt.codec_type,
            first_fmt.sample_rate,
            first_fmt.bit_depth,
            first_fmt.channels,
        )
        for _, fmt, *_ in probed[1:]:
            if (
                fmt.content_type,
                fmt.codec_type,
                fmt.sample_rate,
                fmt.bit_depth,
                fmt.channels,
            ) != ref:
                raise ValueError("Stereo parts must share the same audio format")
        # MA's get_parts_from_position skips parts <= 2s even at seek 0; omit part durations then.
        part_durations = all(dur > 2.0 for _, _, dur, *_ in probed)
        return StreamDetails(
            provider=instance,
            item_id=item_id,
            audio_format=first_fmt,
            stream_type=StreamType.LOCAL_FILE,
            path=[
                MultiPartPath(path=str(file), duration=dur if part_durations else None)
                for file, _, dur, *_ in probed
            ],
            size=sum(size for _, _, _, size, *_ in probed),
            data={"parts": [(size, mtime) for _, _, _, size, mtime, *_ in probed]},
            loudness=combine_loudness([(loud, dur) for _, _, dur, _, _, loud, _ in probed]),
            loudness_album=combine_loudness([(alb, dur) for _, _, dur, _, _, _, alb in probed]),
            duration=sum(dur for _, _, dur, *_ in probed),
            can_seek=True,
            allow_seek=True,
        )

    def resolve(self, track: dict, instance: str, logger) -> StreamDetails | None:
        """Decide on audio after the authenticated Jellyfin lookup, before stream creation."""
        if not self.prefix:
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
        if self.eac3_only and str(audio.get("Codec", "")).lower() not in {"eac3", "e-ac-3", "ec-3"}:
            return None
        if not track.get("CanDownload") or track.get("PlayAccess", "Full") != "Full":
            return None
        item_id = track["Id"]
        path = track.get("Path") or source.get("Path")
        try:
            if not path:
                raise ValueError("Missing Jellyfin path")
            relative = relative_name(path, self.prefix)
            if relative is None:
                return None
            files = self._candidates(relative)
            details = self._probe(files, item_id, instance)
        except (
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            mutagen.MutagenError,
        ) as err:
            logger.warning(
                "Stereo master unavailable for Jellyfin item %s (%s). %s",
                item_id,
                str(err) if type(err) is ValueError else type(err).__name__,
                "Using Jellyfin audio." if self.fallback else "Playback blocked.",
            )
            if self.fallback:
                return None
            raise MediaNotFoundError("No matching stereo master available") from err
        if len(files) == 1:
            logger.info("Using stereo master for Jellyfin item %s (%s)", item_id, files[0].suffix)
        else:
            logger.info(
                "Using %d stereo master parts for Jellyfin item %s (%s)",
                len(files),
                item_id,
                files[0].suffix,
            )
        return details
