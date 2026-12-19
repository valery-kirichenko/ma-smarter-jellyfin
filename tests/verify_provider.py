"""Exercise DEV SERVER discovery and playback using a local library fixture."""

import asyncio
import json
import logging
import os
import shutil
import tempfile
import wave
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from music_assistant.controllers.cache import CacheController
from music_assistant.controllers.community_catalog.loader import ProviderLoader
from music_assistant.controllers.streams.audio_analysis import (
    LOUDNESS_ANALYSIS_DOMAIN,
    LOUDNESS_PROVIDER_PRIORITY,
    SMART_FADES_ANALYSIS_DOMAIN,
    AudioAnalysisController,
)
from music_assistant.controllers.translations import TranslationController
from music_assistant.helpers.provider_manifest import read_manifest_file
from music_assistant.helpers.util import load_provider_module
from music_assistant.mass import MusicAssistant
from music_assistant.models.audio_analysis import AudioAnalysisData
from music_assistant.providers import jellyfin
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import MediaType, ProviderTier, StreamType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.translations import TRANSLATION_RESOLVER
from mutagen.id3 import TXXX
from mutagen.wave import WAVE


async def check():
    with tempfile.TemporaryDirectory() as storage:
        async with AsyncExitStack() as stack:
            await verify(storage, stack)


async def verify(storage, stack):
    repo = Path(__file__).resolve().parents[1]
    folder = repo / "smarter_jellyfin"
    _, warnings = await read_manifest_file(folder / "manifest.json")
    assert not warnings, warnings
    mass = SimpleNamespace(
        storage_path=storage,
        cache_path=storage,
        logger=logging.getLogger(__name__),
        get_providers=lambda kind: [
            SimpleNamespace(domain=LOUDNESS_ANALYSIS_DOMAIN, available=True),
            SimpleNamespace(domain=SMART_FADES_ANALYSIS_DOMAIN, available=True),
        ],
        config=SimpleNamespace(get_raw_core_config_value=lambda domain, key, default: default),
    )
    mass.translations = TranslationController(mass)
    mass.cache = CacheController(mass)
    stack.push_async_callback(mass.cache.close)
    await mass.cache.setup(None)
    aa = AudioAnalysisController(SimpleNamespace(mass=mass))
    stack.push_async_callback(aa.close_database)
    await aa.setup_database()
    assert aa.database_ready
    mass.streams = SimpleNamespace(audio_analysis=aa)
    with tempfile.TemporaryDirectory() as server_storage:
        server = MusicAssistant(server_storage, server_storage, dev_providers_paths=[str(repo)])
        server.translations = mass.translations
        stock = await server.register_provider_manifest(
            str(Path(jellyfin.__file__).parent), ProviderTier.CORE
        )
        store = SimpleNamespace(state=SimpleNamespace(installed={}))
        loader = ProviderLoader(server, logging.getLogger(__name__), store, MagicMock(), {})
        assert list(await loader.dev_providers()) == [str(folder)]
        await loader.register(folder)
        manifest = server.get_provider_manifest(folder.name)
        assert manifest.tier == ProviderTier.COMMUNITY
        assert manifest.has_setup_flow and not manifest.self_service
        source = await load_provider_module(manifest)
        assert Path(source.__file__).resolve().parent == folder
        assert manifest.domain == source.DOMAIN == "smarter_jellyfin"
        assert server.get_provider_manifest("jellyfin") is stock
        assert source.parse_track is not jellyfin.parse_track
    print("DEV SERVER discovered Smarter Jellyfin alongside the built-in Jellyfin provider.")

    from music_assistant.providers.smarter_jellyfin import setup_flow
    from music_assistant.providers.smarter_jellyfin.loudness import stereo_loudness
    from music_assistant.providers.smarter_jellyfin.substitutions import (
        StereoMaster,
        relative_name,
        valid_target,
    )

    session = SimpleNamespace(
        mass=mass,
        context=SimpleNamespace(setup_data={}),
        form=AsyncMock(
            side_effect=[
                {"auth_method": "password"},
                {"url": "https://test.invalid", "username": "example", "password": "dummy"},
            ]
        ),
        finish=AsyncMock(),
    )
    await setup_flow.run_setup(session)
    assert session.finish.await_args.args[0]["username"] == "example"
    raw = {
        "type": "music",
        "domain": manifest.domain,
        "instance_id": "smarter_jellyfin--local",
        "values": {},
    }
    provider = await source.setup(mass, manifest, ProviderConfig.parse([], raw))
    mass.get_provider = lambda key: provider if key == provider.instance_id else None
    entries = await provider.get_config_entries()
    assert len(entries) == 5 and all(e.requires_reload for e in entries)
    default = ProviderConfig.parse(entries, raw)
    default.validate()
    assert not StereoMaster.from_config(default).prefix
    assert default.get_value("substitute_folder") == "/media/stereo"
    raw["values"] = {
        "enable_substitutions": True,
        "original_folder": "/Atmos",
        "substitute_folder": "/media/stereo",
    }
    provider.config = ProviderConfig.parse(entries, raw)
    provider.config.validate()
    with TRANSLATION_RESOLVER.set(mass.translations.get_translation):
        values = provider.config.to_dict()["values"]
        assert all(
            v["label"] and v["category_label"] == "Playback substitutions" for v in values.values()
        )
    assert not valid_target("/media/../../etc") and not valid_target("/media")
    assert (
        relative_name(r"D:\Music\ATMOS\Artist\Song.m4a", r"D:\music\atmos").as_posix()
        == "Artist/Song.m4a"
    )
    assert relative_name("/Atmos2/Song.m4a", "/Atmos") is None
    assert relative_name("/Atmos/../Song.m4a", "/Atmos") is None
    assert stereo_loudness(
        {
            "R128_TRACK_GAIN": ["-512 extra"],
            "R128_ALBUM_GAIN": ["0"],
            "REPLAYGAIN_TRACK_GAIN": ["-4 dB"],
        }
    ) == (-21.0, -23.0)
    assert stereo_loudness(
        {
            "----:com.apple.iTunes:replaygain_track_gain": [b"-5.5 dB\x00"],
            "----:com.apple.iTunes:REPLAYGAIN_ALBUM_GAIN": [b"-4.0dB"],
        }
    ) == (-12.5, -14.0)
    assert stereo_loudness({"REPLAYGAIN_ALBUM_GAIN": ["-6.5 dB"]}) == (None, -11.5)
    assert stereo_loudness(
        {
            "REPLAYGAIN_TRACK_GAIN": ["-20 dB"],
            "REPLAYGAIN_ALBUM_GAIN": ["+35 dB"],
            "R128_TRACK_GAIN": ["bad"],
        }
    ) == (None, None)
    assert stereo_loudness(
        {"REPLAYGAIN_TRACK_GAIN": ["-4 dB"], "TXXX:replaygain_track_gain": []}
    ) == (-14.0, None)
    assert stereo_loudness({"REPLAYGAIN_TRACK_GAIN": ["nan dB"]}) == (None, None)
    print("Provider manifest, configuration, labels, sign-in flow and folder boundaries passed.")

    track = {
        "Id": "track001",
        "Name": "Title",
        "Type": "Audio",
        "CanDownload": True,
        "PlayAccess": "Full",
        "Path": "/Atmos/Album/01 - Title.m4a",
        "MediaSources": [{"Container": "m4a"}],
        "MediaStreams": [{"Type": "Audio", "Codec": "eac3", "Channels": 6, "SampleRate": 48000}],
        "ImageTags": {},
        "ArtistItems": [{"Id": "a", "Name": "Artist"}],
        "ProviderIds": {},
        "UserData": {"IsFavorite": True},
        "RunTimeTicks": 20000000,
    }
    config = MagicMock()
    client = SimpleNamespace(
        _session=SimpleNamespace(get_json=AsyncMock(return_value=track)),
        _session_config=config,
        _access_token="example",
        _user_id="existing",
        base_url="https://test.invalid",
    )
    provider._client = client
    item = source.parse_track(provider.logger, provider.instance_id, client, track)
    assert item.favorite and item.item_id == "track001"
    for obj in [
        item,
        source.parse_album(provider.logger, provider.instance_id, client, track),
        source.parse_artist(provider.logger, provider.instance_id, client, track),
        source.parse_playlist(provider.instance_id, client, track),
    ]:
        mapping = next(iter(obj.provider_mappings))
        assert (
            mapping.provider_domain == manifest.domain
            and mapping.provider_instance == provider.instance_id
        )

    async def stream():
        return await provider.get_stream_details(item.item_id, MediaType.TRACK)

    async def stored(item_id=item.item_id):
        return await aa.get_audio_analysis(
            item_id, provider.instance_id, priority=LOUDNESS_PROVIDER_PRIORITY
        )

    async def measure(lufs):
        await aa.set_audio_analysis(
            item.item_id,
            provider.instance_id,
            LOUDNESS_ANALYSIS_DOMAIN,
            AudioAnalysisData(loudness_integrated=lufs),
        )

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp).resolve()
        target = base / "stereo"
        album = target / "Album"
        album.mkdir(parents=True)
        provider._stereo = replace(
            StereoMaster.from_config(provider.config), root=target, media=base
        )
        assert (await stream()).stream_type == StreamType.HTTP
        # A previous version played Atmos and left loudness, failure and unrelated analysis in MA.
        await aa.set_track_loudness(item.item_id, provider.instance_id, -24, -23)
        await aa.set_track_loudness("other", provider.instance_id, -17)
        await measure(-25)
        await aa.record_analysis_failure(
            item.item_id, provider.instance_id, LOUDNESS_ANALYSIS_DOMAIN, "old atmos failure"
        )
        await aa.record_analysis_failure(
            "other", provider.instance_id, LOUDNESS_ANALYSIS_DOMAIN, "other failure"
        )
        await aa.set_audio_analysis(
            item.item_id,
            provider.instance_id,
            SMART_FADES_ANALYSIS_DOMAIN,
            AudioAnalysisData(bpm=120.0),
        )
        assert (await stored()).loudness_integrated == -24
        file = album / "01 - Title.wav"
        with wave.open(str(file), "wb") as w:
            w.setparams((2, 2, 44100, 0, "NONE", ""))
            w.writeframes(bytes(44100 * 4))
        result = await stream()
        assert result.stream_type == StreamType.LOCAL_FILE and result.path == str(file)
        assert result.item_id == item.item_id and result.provider == provider.instance_id
        assert result.audio_format.channels == 2 and result.audio_format.sample_rate == 44100
        assert result.duration == 1 and result.loudness is None
        assert await stored() is None
        assert (await stored("other")).loudness_integrated == -17
        assert [f["item_id"] for f in await aa.get_failures(LOUDNESS_ANALYSIS_DOMAIN)] == ["other"]
        assert (
            await aa.get_audio_analysis(
                item.item_id, provider.instance_id, priority=(SMART_FADES_ANALYSIS_DOMAIN,)
            )
        ).bpm == 120.0
        await measure(-11)
        # Favorite edits (category 0) and standard cache clears must keep the source marker.
        await provider.set_favorite(item.item_id, MediaType.TRACK, True)
        await mass.cache.clear()
        await stream()
        assert (await stored()).loudness_integrated == -11
        track.update(NormalizationGain=6.0, AlbumNormalizationGain=5.0)
        wav_tags = WAVE(file)
        wav_tags.add_tags()
        for field, gain in (("TRACK", "-8.00 dB"), ("ALBUM", "-6.5dB")):
            wav_tags.tags.add(TXXX(encoding=3, desc=f"REPLAYGAIN_{field}_GAIN", text=gain))
        wav_tags.save()
        tagged = await stream()
        assert (tagged.loudness, tagged.loudness_album) == (-10, -11.5)
        assert (await stored()).loudness_integrated == -10
        assert (await stored()).loudness_album == -11.5
        wav_tags.tags.delall("TXXX:REPLAYGAIN_TRACK_GAIN")
        wav_tags.save()
        album_only = await stream()
        assert (album_only.loudness, album_only.loudness_album) == (None, -11.5)
        assert await stored() is None
        await measure(-10.5)
        album_only_again = await stream()
        assert (album_only_again.loudness, album_only_again.loudness_album) == (None, -11.5)
        assert (await stored()).loudness_integrated == -10.5
        wav_tags.delete()
        assert (await stream()).loudness is None and await stored() is None
        await measure(-12)
        backup = base / "backup.wav"
        file.rename(backup)
        original = await stream()
        assert (original.loudness, original.loudness_album) == (-24, -23)
        assert (await stored()).loudness_integrated == -24
        backup.rename(file)
        assert (await stream()).loudness is None and await stored() is None
        await measure(-12)
        await provider.set_favorite(item.item_id, MediaType.TRACK, False)
        await mass.cache.clear()
        del track["NormalizationGain"], track["AlbumNormalizationGain"]
        provider._stereo = replace(provider._stereo, prefix="")
        assert (await stream()).stream_type == StreamType.HTTP
        assert await stored() is None
        await measure(-24)
        assert (await stream()).stream_type == StreamType.HTTP
        assert (await stored()).loudness_integrated == -24
        provider._stereo = replace(provider._stereo, prefix="/Atmos")
        assert (await stream()).stream_type == StreamType.LOCAL_FILE
        assert await stored() is None
        print("Source switches, tag edits, measurement reuse and loudness isolation passed.")
        with os.fdopen(await provider.open_local_file(result.path), "rb") as handle:
            handle.seek(8)
            assert handle.read(4) == b"WAVE"
        if ffmpeg := shutil.which("ffmpeg"):
            wav = base / "fixture.wav"
            file.rename(wav)
            for codec, suffix in (("flac", ".flac"), ("aac", ".m4a"), ("alac", ".m4a")):
                encoded = file.with_suffix(suffix)
                process = await asyncio.create_subprocess_exec(
                    ffmpeg, "-loglevel", "error", "-i", str(wav), "-c:a", codec, str(encoded)
                )
                assert await process.wait() == 0
                if codec == "flac":
                    from mutagen.flac import FLAC

                    audio = FLAC(encoded)
                    audio["replaygain_track_gain"] = "-4.25 dB"
                    audio["replaygain_album_gain"] = "-3 dB"
                    audio.save()
                elif codec == "aac":
                    from mutagen.mp4 import MP4, MP4FreeForm

                    audio = MP4(encoded)
                    audio["----:com.apple.iTunes:replaygain_track_gain"] = [
                        MP4FreeForm(b"-5.5 dB\x00")
                    ]
                    audio["----:com.apple.iTunes:REPLAYGAIN_ALBUM_GAIN"] = [MP4FreeForm(b"-4.0dB")]
                    audio.save()
                match = await stream()
                if codec == "flac":
                    assert (match.loudness, match.loudness_album) == (-13.75, -15)
                elif codec == "aac":
                    assert (match.loudness, match.loudness_album) == (-12.5, -14)
                assert match.path == str(encoded) and match.item_id == item.item_id
                assert match.audio_format.channels == 2 and match.audio_format.sample_rate == 44100
                encoded.unlink()
            wav.rename(file)
            print("FLAC, AAC and ALAC substitutions passed.")
        for changes in (
            {"Path": "/Other/Album/01 - Title.m4a"},
            {"PlayAccess": "None"},
            {"CanDownload": False},
            {"MediaStreams": [{"Type": "Audio", "Codec": "aac"}]},
        ):
            assert (
                provider._stereo.resolve(
                    {**track, **changes}, provider.instance_id, provider.logger
                )
                is None
            )
        provider._stereo = replace(provider._stereo, eac3_only=False)
        assert provider._stereo.resolve(
            {**track, "MediaStreams": []}, provider.instance_id, provider.logger
        )
        renamed = file.with_name("Alternate.wav")
        file.rename(renamed)
        overrides = target / "stereo-map.json"
        overrides.write_text(json.dumps({"Album/01 - Title.m4a": "Album/Alternate.wav"}))
        assert (await stream()).path == str(renamed)
        overrides.unlink()
        provider._stereo = replace(provider._stereo, fallback=False)
        try:
            await stream()
        except MediaNotFoundError:
            pass
        else:
            raise AssertionError("Strict mode accepted a missing file")
        if os.name == "posix":
            outside = base / "outside.wav"
            renamed.rename(outside)
            file.symlink_to(outside)
            try:
                await provider.open_local_file(str(file))
            except MediaNotFoundError:
                pass
            else:
                raise AssertionError("Out-of-folder symlink was accepted")
    for favorite in (True, False):
        await provider.set_favorite(result.item_id, MediaType.TRACK, favorite)
        assert config.session.request.call_args.args == (
            "POST" if favorite else "DELETE",
            "https://test.invalid/Users/existing/FavoriteItems/track001",
        )
    print("Playback, overrides, original item ID, favorite targets and fallback checks passed.")


if __name__ == "__main__":
    asyncio.run(check())
