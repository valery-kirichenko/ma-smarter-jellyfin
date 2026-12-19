"""Play a stereo master while retaining the original Jellyfin track identity."""

from __future__ import annotations

import json
import math
import os
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

import mutagen
from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
from music_assistant_models.enums import ConfigEntryType, ContentType, StreamType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from .loudness import stereo_loudness

EXTENSIONS = (".flac", ".m4a", ".mp3", ".wav", ".ogg", ".opus", ".aiff")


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

    def _candidate(self, relative: PurePosixPath) -> Path:
        """Use an explicit override or a unique exact stem in the same relative directory."""
        if self.root.resolve(strict=True) != self.root or not self.root.is_relative_to(
            self.media.resolve(strict=True)
        ):
            raise ValueError("Invalid stereo root")
        overrides = self.root / "stereo-map.json"
        if overrides.is_file():
            if overrides.is_symlink() or overrides.stat().st_size > 4_000_000:
                raise ValueError("Invalid stereo-map.json")
            mapping = json.loads(overrides.read_text(encoding="utf-8-sig"))
            if not isinstance(mapping, dict):
                raise ValueError("Expected a JSON object in stereo-map.json")
            key = relative.as_posix()
            if key in mapping:
                target = Path(mapping[key])
                if target.is_absolute() or ".." in target.parts:
                    raise ValueError("Expected a relative target in stereo-map.json")
                return self.root / target
        expected = self.root.joinpath(*relative.parts)
        folder = expected.parent
        if folder.resolve(strict=True) != folder:
            raise ValueError("Symlink in stereo folder")
        matches = [
            entry
            for entry in folder.iterdir()
            if entry.stem == expected.stem and entry.suffix.lower() in EXTENSIONS
        ]
        if len(matches) != 1:
            raise ValueError(f"{len(matches)} exact matches, expected one")
        return matches[0]

    def _probe(self, file: Path, item_id: str, instance: str) -> StreamDetails:
        """Read the actual stereo file's header and duration. Do not copy Atmos gain."""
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
            return StreamDetails(
                provider=instance,
                item_id=item_id,
                audio_format=AudioFormat(
                    content_type=ContentType.try_parse(file.suffix[1:].lower()),
                    codec_type=ContentType.try_parse(codec) if codec else ContentType.UNKNOWN,
                    sample_rate=rate,
                    bit_depth=getattr(info, "bits_per_sample", None) or 16,
                    bit_rate=getattr(info, "bitrate", None),
                    channels=2,
                ),
                stream_type=StreamType.LOCAL_FILE,
                path=str(file),
                size=metadata.st_size,
                data={"mtime_ns": metadata.st_mtime_ns},
                loudness=loudness,
                loudness_album=album,
                duration=duration,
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
            file = self._candidate(relative)
            details = self._probe(file, item_id, instance)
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
        logger.info("Using stereo master for Jellyfin item %s (%s)", item_id, file.suffix)
        return details
