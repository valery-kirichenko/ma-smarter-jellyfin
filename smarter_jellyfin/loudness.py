"""Keep Music Assistant's loudness for a Jellyfin ID tied to the selected recording."""

from __future__ import annotations

import asyncio
import hashlib
import math
from typing import TYPE_CHECKING

from music_assistant.constants import LOUDNESS_MEASUREMENT_MIN_LUFS
from music_assistant.controllers.streams.audio_analysis import (
    LOUDNESS_ANALYSIS_DOMAIN,
    PROVIDER_LOUDNESS_DOMAIN,
)
from music_assistant.controllers.streams.constants import (
    AA_TABLE_ANALYSIS,
    AA_TABLE_FAILURES,
)
from music_assistant.helpers.audio import (
    MEASURED_DURATION_CACHE_CATEGORY,
    MEASURED_DURATION_CACHE_PROVIDER,
)
from music_assistant_models.enums import MediaType, StreamType

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant_models.streamdetails import StreamDetails

# Favorite edits clear category zero. A source change must still be detected after one.
_SOURCE_CATEGORY = 1


def stereo_loudness(tags) -> tuple[float | None, float | None]:
    """Read Vorbis comments, ID3 TXXX frames or iTunes freeform tags from Mutagen."""
    values = {}
    for key, value in (tags or {}).items():
        name = key.rsplit(":", 1)[-1].upper()
        if name not in {
            "REPLAYGAIN_TRACK_GAIN",
            "REPLAYGAIN_ALBUM_GAIN",
            "R128_TRACK_GAIN",
            "R128_ALBUM_GAIN",
        }:
            continue
        value = getattr(value, "text", value)
        if isinstance(value, (tuple, list)):
            value = value[0] if value else None
        if value is None:
            continue
        if isinstance(value, bytes):
            value = value.decode("ascii", errors="replace")
        text = str(value).strip(" \t\r\n\x00").lower()
        if text:
            values[name] = text

    def read(level: str) -> float | None:
        for kind in ("R128", "REPLAYGAIN"):
            if not (raw := values.get(f"{kind}_{level}_GAIN")):
                continue
            try:
                # Match Music Assistant's Q7.8 R128 and ReplayGain 2.0 references.
                if kind == "R128":
                    lufs = -23.0 - int(raw.split()[0]) / 256
                else:
                    lufs = -18.0 - float(raw.removesuffix("db").strip())
            except (ValueError, OverflowError):
                continue
            if math.isfinite(lufs) and LOUDNESS_MEASUREMENT_MIN_LUFS < lufs <= 0:
                return lufs
        return None

    return read("TRACK"), read("ALBUM")


def combine_loudness(parts: list[tuple[float | None, float]]) -> float | None:
    """Return duration-weighted loudness in LUFS when every part has a valid tag."""
    if not parts or any(loudness is None or duration <= 0 for loudness, duration in parts):
        return None
    total = sum(duration for _, duration in parts)
    energy = sum(
        duration * 10 ** (loudness / 10) for loudness, duration in parts if loudness is not None
    )
    if total <= 0 or energy <= 0:
        return None
    lufs = 10 * math.log10(energy / total)
    if math.isfinite(lufs) and LOUDNESS_MEASUREMENT_MIN_LUFS < lufs <= 0:
        return round(lufs, 2)
    return None


class MasterLoudness:
    """Serialize changes to the recording behind a provider's stable track ID."""

    def __init__(self, mass: MusicAssistant) -> None:
        self.mass = mass
        self.lock = asyncio.Lock()

    async def prepare(self, stream: StreamDetails) -> StreamDetails:
        """Finish invalidation and tag writes before MA reads cached analysis."""
        analysis = self.mass.streams.audio_analysis
        if not analysis.database_ready or stream.media_type != MediaType.TRACK:
            return stream
        key = f"master-v1:{stream.item_id}"
        source = "original"
        if stream.stream_type == StreamType.LOCAL_FILE:
            # Store a digest only. The file stat comes from the same open handle as its tags.
            path_key = (
                tuple((part.path, part.duration) for part in stream.path)
                if isinstance(stream.path, list)
                else stream.path
            )
            identity = (
                path_key,
                stream.size,
                stream.data,
                stream.loudness,
                stream.loudness_album,
            )
            source = hashlib.sha256(repr(identity).encode()).hexdigest()

        async with self.lock:
            previous = await self.mass.cache.get(
                key, provider=stream.provider, category=_SOURCE_CATEGORY, allow_bypass=False
            )
            # On upgrade, an unmarked track may carry an earlier Atmos measurement.
            # Ordinary Jellyfin tracks that never had substitutes need no cache changes.
            changed = previous != source and (previous is not None or source != "original")
            if changed:
                match = {
                    "media_type": MediaType.TRACK.value,
                    "item_id": stream.item_id,
                    "provider": stream.provider,
                }
                # MA's general reset would also erase unrelated analysis and relationships.
                async with analysis.database.deferred_commit():
                    for domain in (PROVIDER_LOUDNESS_DOMAIN, LOUDNESS_ANALYSIS_DOMAIN):
                        await analysis.database.delete(
                            AA_TABLE_ANALYSIS, {**match, "aa_provider_domain": domain}
                        )
                    await analysis.database.delete(
                        AA_TABLE_FAILURES, {**match, "aa_provider_domain": LOUDNESS_ANALYSIS_DOMAIN}
                    )
                # Drop stale measured duration so gapless/file delivery uses the new recording's length.
                await self.mass.cache.delete(
                    stream.uri,
                    provider=MEASURED_DURATION_CACHE_PROVIDER,
                    category=MEASURED_DURATION_CACHE_CATEGORY,
                )
            if stream.loudness is not None:
                await analysis.set_track_loudness(
                    item_id=stream.item_id,
                    provider_instance_id_or_domain=stream.provider,
                    loudness=stream.loudness,
                    loudness_album=stream.loudness_album,
                )
            if changed:
                await self.mass.cache.set(
                    key,
                    source,
                    provider=stream.provider,
                    category=_SOURCE_CATEGORY,
                    persistent=True,
                    expiration=3650 * 86400,
                )
        return stream
