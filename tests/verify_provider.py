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
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientError
from music_assistant.constants import CONF_VALUE_DISABLED
from music_assistant.controllers.cache import CacheController
from music_assistant.controllers.community_catalog.loader import ProviderLoader
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_analysis import (
    LOUDNESS_ANALYSIS_DOMAIN,
    LOUDNESS_PROVIDER_PRIORITY,
    SMART_FADES_ANALYSIS_DOMAIN,
    AudioAnalysisController,
)
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.file_stream import declared_frames
from music_assistant.controllers.translations import TranslationController
from music_assistant.helpers.audio import get_measured_duration, store_measured_duration
from music_assistant.helpers.provider_manifest import read_manifest_file
from music_assistant.helpers.util import load_provider_module
from music_assistant.mass import MusicAssistant
from music_assistant.models.audio_analysis import AudioAnalysisData
from music_assistant.providers import jellyfin
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    CrossfadeMode,
    MediaType,
    ProviderTier,
    StreamType,
    VolumeNormalizationMode,
)
from music_assistant_models.errors import (
    ActionUnavailable,
    MediaNotFoundError,
    QueueEmpty,
)
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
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
    background_tasks: set[asyncio.Task] = set()

    def _create_task(coro, *a, **kw):
        task = asyncio.create_task(coro)
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return task

    mass = SimpleNamespace(
        storage_path=storage,
        cache_path=storage,
        server_id="test-server",
        version="2.11.1",
        http_session=MagicMock(),
        http_session_no_ssl=MagicMock(),
        loop=asyncio.get_running_loop(),
        create_task=_create_task,
        call_later=lambda *a, **kw: None,
        load_provider_config=AsyncMock(),
        logger=logging.getLogger(__name__),
        get_providers=lambda kind: [
            SimpleNamespace(domain=LOUDNESS_ANALYSIS_DOMAIN, available=True),
            SimpleNamespace(domain=SMART_FADES_ANALYSIS_DOMAIN, available=True),
        ],
        config=SimpleNamespace(
            get=lambda key, default=None: default,
            get_raw_core_config_value=lambda domain, key, default: default,
            get_effective_player_queue_config_value=lambda qid, key, default: CONF_VALUE_DISABLED,
            remove=MagicMock(),
        ),
    )
    mass.translations = TranslationController(mass)
    await mass.translations.setup(None)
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
    from music_assistant.providers.smarter_jellyfin.loudness import (
        combine_loudness,
        stereo_loudness,
    )
    from music_assistant.providers.smarter_jellyfin.substitutions import (
        ACTION_ADD_FOLDER_PAIR,
        CODECS_ALL,
        CONF_SUBSTITUTE_CODECS,
        FolderPair,
        StereoMaster,
        codec_matches,
        duration_score,
        leading_track_key,
        normalize_stem,
        relative_name,
        title_similarity,
        title_tokens,
        valid_codecs,
        valid_target,
    )

    sample_folders = {
        "Items": [
            {"Id": "lib-music", "Name": "Music", "CollectionType": "music"},
            {"Id": "lib-atmos", "Name": "Atmos", "CollectionType": "music"},
            {"Id": "lib-movies", "Name": "Movies", "CollectionType": "movies"},
            {"Id": "lib-playlists", "Name": "Playlists", "CollectionType": "playlists"},
        ]
    }
    fake_auth_client = SimpleNamespace(
        _access_token="qc-token",
        _user_id="qc-user",
        get_media_folders=AsyncMock(return_value=sample_folders),
    )
    session = SimpleNamespace(
        mass=mass,
        context=SimpleNamespace(setup_data={}, values={}),
        form=AsyncMock(
            side_effect=[
                {"auth_method": "password"},
                {"url": "https://test.invalid", "username": "example", "password": "dummy"},
                {"libraries": ["all", "lib-atmos"]},
                {"libraries": ["lib-atmos"]},
            ]
        ),
        finish=AsyncMock(),
    )
    with patch.object(
        setup_flow, "authenticate_by_name", AsyncMock(return_value=fake_auth_client)
    ) as mock_auth:
        await setup_flow.run_setup(session)
        assert mock_auth.await_args.args[0].device_id == source.password_device_id(
            mass.server_id, "example"
        )
    assert session.finish.await_args.args[0]["username"] == "example"
    assert session.finish.await_args.kwargs["options"] == {"libraries": ["lib-atmos"]}
    lib_form_entries = session.form.await_args_list[2].args[0]
    assert lib_form_entries[0].required and lib_form_entries[0].value is None
    assert lib_form_entries[0].default_value is None and lib_form_entries[0].validate is None
    assert [opt.value for opt in lib_form_entries[0].options] == [
        source.LIBRARIES_ALL,
        "lib-music",
        "lib-atmos",
    ]
    assert [opt.title for opt in lib_form_entries[0].options] == [None, "Music", "Atmos"]
    assert session.form.await_args_list[3].kwargs["errors"] == {
        "libraries": "libraries_all_conflict"
    }

    # Quick Connect + reconfigure preserves previously selected libraries and passes options.
    async def _run_qc_external(coro, **kwargs):
        coro.close()
        return fake_auth_client

    qc_session = SimpleNamespace(
        mass=mass,
        context=SimpleNamespace(setup_data={}, values={"libraries": ["lib-music"]}),
        form=AsyncMock(
            side_effect=[
                {"auth_method": "quick_connect"},
                {"url": "https://test.invalid"},
                {"libraries": ["lib-music", "lib-atmos"]},
            ]
        ),
        external_until=AsyncMock(side_effect=_run_qc_external),
        finish=AsyncMock(),
    )
    with patch.object(
        setup_flow, "initiate_quick_connect", AsyncMock(return_value=("secret", "123456"))
    ):
        await setup_flow.run_setup(qc_session)
    assert qc_session.form.await_args_list[2].args[0][0].value == ["lib-music"]
    assert qc_session.finish.await_args.kwargs["options"] == {
        "libraries": ["lib-music", "lib-atmos"]
    }

    # Skip library picker cleanly when the account has no music libraries.
    empty_client = SimpleNamespace(get_media_folders=AsyncMock(return_value={"Items": []}))
    empty_session = SimpleNamespace(
        mass=mass,
        context=SimpleNamespace(setup_data={}, values={}),
        form=AsyncMock(
            side_effect=[
                {"auth_method": "password"},
                {"url": "https://test.invalid", "username": "example", "password": "dummy"},
            ]
        ),
        finish=AsyncMock(),
    )
    with patch.object(setup_flow, "authenticate_by_name", AsyncMock(return_value=empty_client)):
        await setup_flow.run_setup(empty_session)
    assert empty_session.finish.await_args.kwargs["options"] is None

    raw = {
        "type": "music",
        "domain": manifest.domain,
        "instance_id": "smarter_jellyfin--local",
        "values": {},
    }
    provider = await source.setup(mass, manifest, ProviderConfig.parse([], raw))
    mass.providers = [provider]
    mass.music = SimpleNamespace(providers=[provider])
    mass.players = SimpleNamespace(get_player=lambda pid: None)
    mass.get_provider = lambda key, return_unavailable=False: (
        provider if key == provider.instance_id else None
    )
    entries = await provider.get_config_entries()
    assert len(entries) == 7
    assert all(
        e.requires_reload
        for e in entries
        if e.type not in (ConfigEntryType.ACTION, ConfigEntryType.DIVIDER)
    )
    assert entries[0].key == source.CONF_LIBRARIES and entries[0].multi_value
    assert entries[0].required and entries[0].default_value == [source.LIBRARIES_ALL]
    assert entries[0].options == []
    codec_entry = next(e for e in entries if e.key == CONF_SUBSTITUTE_CODECS)
    assert (
        codec_entry.multi_value and codec_entry.required and codec_entry.default_value == ["eac3"]
    )
    assert codec_entry.options[0].value == CODECS_ALL
    default = ProviderConfig.parse(entries, raw)
    default.validate()
    assert default.get_value(source.CONF_LIBRARIES) == [source.LIBRARIES_ALL]
    assert default.get_value(CONF_SUBSTITUTE_CODECS) == ["eac3"]
    assert not StereoMaster.from_config(default).enabled
    assert default.get_value("substitute_folder") == "/media/stereo"
    assert source.valid_libraries([source.LIBRARIES_ALL]) and source.valid_libraries(["lib-music"])
    assert not source.valid_libraries([]) and not source.valid_libraries(
        [source.LIBRARIES_ALL, "lib-music"]
    )
    assert not source.valid_libraries([""]) and not source.valid_libraries("lib-music")
    assert valid_codecs([CODECS_ALL]) and valid_codecs(["eac3", "truehd", "dts"])
    assert not valid_codecs([]) and not valid_codecs([CODECS_ALL, "eac3"])
    assert not valid_codecs(["unknown-codec"]) and not valid_codecs("eac3")
    assert codec_matches("e-ac-3", frozenset({"eac3"}))
    assert codec_matches("ec3", frozenset({"eac3"}))
    assert codec_matches("mp4a.a6", frozenset({"eac3"}))
    assert not codec_matches("mp4a.a6", frozenset({"aac"}))
    assert codec_matches("mp4a.a5", frozenset({"ac3"}))
    assert codec_matches("mp4a.69", frozenset({"mp3"}))
    assert codec_matches("mlp", frozenset({"truehd"}))
    assert codec_matches("dca", frozenset({"dts"}))
    assert codec_matches("dts-hd", frozenset({"dts"}))
    assert codec_matches("pcm_s24le", frozenset({"pcm"}))
    assert codec_matches("dsd_lsbf_planar", frozenset({"dsd"}))
    assert codec_matches("mp4a.40.2", frozenset({"aac"}))
    assert codec_matches(None, frozenset({CODECS_ALL}))
    assert not codec_matches("aac", frozenset({"eac3", "truehd"}))
    for bad_libraries in ([], [source.LIBRARIES_ALL, "lib-atmos"]):
        try:
            default.update({"libraries": bad_libraries})
        except ValueError:
            pass
        else:
            raise AssertionError(f"Invalid libraries update was accepted: {bad_libraries!r}")
    for bad_codecs in ([], [CODECS_ALL, "eac3"], ["bogus"]):
        try:
            default.update({CONF_SUBSTITUTE_CODECS: bad_codecs})
        except ValueError:
            pass
        else:
            raise AssertionError(f"Invalid codecs update was accepted: {bad_codecs!r}")
    # Verify dynamic folder pair add/remove actions and sequential display numbering.
    provider.config = default
    added_2 = await provider.handle_config_action(ACTION_ADD_FOLDER_PAIR)
    assert any(e.key == "original_folder_2" for e in added_2)
    assert any(e.key == "substitute_folder_2" for e in added_2)
    added_3 = await provider.handle_config_action(ACTION_ADD_FOLDER_PAIR)
    assert any(e.key == "original_folder_3" for e in added_3)
    provider.config = ProviderConfig.parse(
        added_3,
        {
            **raw,
            "values": {
                "enable_substitutions": True,
                "original_folder": "/Atmos",
                "substitute_folder": "/media/stereo",
                "original_folder_2": "/Surround",
                "substitute_folder_2": "/media/stereo-surround",
                "original_folder_3": "/Spatial",
                "substitute_folder_3": "/media/stereo-spatial",
                CONF_SUBSTITUTE_CODECS: ["eac3", "truehd"],
            },
        },
    )
    provider.config.validate()
    multi_master = StereoMaster.from_config(provider.config)
    assert multi_master.pairs == (
        FolderPair("/Atmos", Path("/media/stereo")),
        FolderPair("/Surround", Path("/media/stereo-surround")),
        FolderPair("/Spatial", Path("/media/stereo-spatial")),
    )
    assert multi_master.codecs == frozenset({"eac3", "truehd"})
    mass.config.remove.reset_mock()
    after_remove = await provider.handle_config_action("remove_folder_pair:2")
    assert not any(e.key == "original_folder_2" for e in after_remove)
    pair3_divider = next(e for e in after_remove if e.key == "folder_pair_3")
    pair3_remove = next(e for e in after_remove if e.key == "remove_folder_pair_3")
    assert pair3_divider.translation_params == ["2"] and pair3_remove.translation_params == ["2"]
    removed_keys = [call.args[0] for call in mass.config.remove.call_args_list]
    assert removed_keys == [
        f"providers/{provider.instance_id}/values/original_folder_2",
        f"providers/{provider.instance_id}/values/substitute_folder_2",
    ]
    # Empty extra pair does not block validation when enable_substitutions is False.
    disabled_with_draft = ProviderConfig.parse(added_2, {**raw, "values": {}})
    disabled_with_draft.validate()
    # Cold-start reload discovers saved extra folder pairs from mass.config even before seeding.
    stored_multi_values = {
        "enable_substitutions": True,
        "original_folder": "/Atmos",
        "substitute_folder": "/media/stereo",
        "original_folder_2": "/Surround",
        "substitute_folder_2": "/media/stereo-surround",
    }
    orig_config_get = mass.config.get
    mass.config.get = lambda key, default=None: (
        stored_multi_values if key == f"providers/{provider.instance_id}/values" else default
    )
    fresh_provider = await source.setup(mass, manifest, ProviderConfig.parse([], raw))
    fresh_entries = await fresh_provider.get_config_entries()
    assert any(e.key == "original_folder_2" for e in fresh_entries)
    fresh_cfg = ProviderConfig.parse(fresh_entries, {**raw, "values": stored_multi_values})
    fresh_cfg.validate()
    assert len(StereoMaster.from_config(fresh_cfg).pairs) == 2
    mass.config.get = orig_config_get
    for bad_action in ("remove_folder_pair:1", "remove_folder_pair:abc", "remove_folder_pair:²"):
        try:
            await provider.handle_config_action(bad_action)
        except ActionUnavailable:
            pass
        else:
            raise AssertionError(f"Invalid folder pair action was accepted: {bad_action}")
    # Remove remaining extra slot 3 so subsequent tests use the base single-pair config.
    await provider.handle_config_action("remove_folder_pair:3")
    raw["values"] = {
        "libraries": ["lib-atmos"],
        "enable_substitutions": True,
        "original_folder": "/Atmos",
        "substitute_folder": "/media/stereo",
        CONF_SUBSTITUTE_CODECS: ["eac3"],
    }
    provider.config = ProviderConfig.parse(entries, raw)
    provider.config.validate()
    with TRANSLATION_RESOLVER.set(mass.translations.get_translation):
        values = provider.config.to_dict()["values"]
        assert values["libraries"]["label"] == "Music libraries"
        assert values["libraries"]["category_label"] == "General"
        assert values[CONF_SUBSTITUTE_CODECS]["label"] == "Codecs to substitute"
        assert values[CONF_SUBSTITUTE_CODECS]["options"][0]["title"] == "All codecs"
        assert values[ACTION_ADD_FOLDER_PAIR]["label"] == "Add folder pair"
        assert all(
            v["label"] and v["category_label"] == "Playback substitutions"
            for key, v in values.items()
            if key != "libraries"
        )
    await mass.translations.ensure_locale_loaded("ru_RU")
    assert (
        mass.translations.get_translation(
            "config_entries.substitute_codecs.label", locale="ru_RU", owner=manifest.domain
        )
        == "Кодеки для замены"
    )
    assert (
        mass.translations.get_translation(
            "config_entries.substitute_codecs.options.all", locale="ru_RU", owner=manifest.domain
        )
        == "Все кодеки"
    )
    assert (
        mass.translations.get_translation(
            "config_entries.add_folder_pair.label", locale="ru_RU", owner=manifest.domain
        )
        == "Добавить пару папок"
    )
    assert (
        mass.translations.get_translation(
            "config_entries.folder_pair.label", locale="ru_RU", owner=manifest.domain, params=["2"]
        )
        == "Пара папок 2"
    )
    assert (
        mass.translations.get_translation(
            "errors.libraries_all_conflict", locale="ru_RU", owner=manifest.domain
        )
        == "Выберите либо «Все музыкальные библиотеки», либо конкретные библиотеки, но не оба варианта сразу."
    )
    assert (
        mass.translations.get_translation(
            "config_entries.remove_folder_pair.label",
            locale="ru_RU",
            owner=manifest.domain,
            params=["2"],
        )
        == "Удалить пару папок 2"
    )
    assert (
        mass.translations.get_translation(
            "config_categories.substitutions", locale="ru_RU", owner=manifest.domain
        )
        == "Замены при воспроизведении"
    )
    assert (
        mass.translations.get_translation(
            "config_entries.libraries.label", locale="ru_RU", owner=manifest.domain
        )
        == "Музыкальные библиотеки"
    )
    assert (
        mass.translations.get_translation(
            "config_entries.libraries.options.all", locale="ru_RU", owner=manifest.domain
        )
        == "Все музыкальные библиотеки"
    )
    assert (
        mass.translations.get_translation(
            "setup_flow.libraries.title", locale="ru_RU", owner=manifest.domain
        )
        == "Выберите музыкальные библиотеки"
    )
    assert (
        mass.translations.get_translation(
            "config_entries.enable_substitutions.label", locale="ru_RU", owner=manifest.domain
        )
        == "Использовать стереозамены"
    )
    assert (
        mass.translations.get_translation(
            "config_entries.password.label", locale="ru_RU", owner=manifest.domain
        )
        == "Пароль"
    )
    assert (
        mass.translations.get_translation(
            "setup_flow.quick_connect_approval.description",
            locale="ru_RU",
            owner=manifest.domain,
            params=["123456"],
        )
        == "Введите код 123456 в Jellyfin Quick Connect, чтобы разрешить подключение."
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
    assert combine_loudness([(-12.0, 10.0), (-12.0, 20.0)]) == -12.0
    assert combine_loudness([(-12.0, 10.0), (None, 20.0)]) is None
    assert normalize_stem("01 - Don't Stop (Remixed + Remastered)") == (
        "1",
        "dont",
        "stop",
        "remixed",
        "remastered",
    )
    assert normalize_stem("1. Dont Stop [Remixed & Remastered]") == normalize_stem(
        "01 - Don't Stop (Remixed + Remastered)"
    )
    assert normalize_stem("01 - 2 Fast") != normalize_stem("12 - Fast")
    assert leading_track_key("01-03 - Part One, Part Two, Part Three (Remastered)") == (
        "range",
        1,
        3,
    )
    assert leading_track_key("1-3. Suite") == ("range", 1, 3)
    assert leading_track_key("01\u201303 Suite") == ("range", 1, 3)
    assert leading_track_key("01 - Title") == ("track", 1)
    assert leading_track_key("1. Title") == ("track", 1)
    assert leading_track_key("01 - 99 Balloons") == ("track", 1)
    assert leading_track_key("01 - 1999") == ("track", 1)
    assert leading_track_key("1-03 - Disc One Track Three") == ("disc_track", 1, 3)
    assert leading_track_key("2-01 - Disc Two Track One") == ("disc_track", 2, 1)
    assert leading_track_key("Intro") is None
    assert title_tokens("01 - Don't Stop (2024 Remaster) [Dolby Atmos]") == frozenset(
        {"dont", "stop"}
    )
    assert title_tokens("01 - 1999") == frozenset({"1999"})
    assert title_tokens("01 - Stereo") == frozenset({"stereo"})
    assert title_tokens("01 - Song (Live)") == frozenset({"song", "live"})
    assert title_tokens("19-2000 (Remix)") == frozenset({"19", "2000", "remix"})
    assert title_tokens("01-03 - Alpha, Beta, Gamma (Remixed + Remastered)") == frozenset(
        {"alpha", "beta", "gamma", "remixed"}
    )
    assert title_similarity(frozenset({"a", "b"}), frozenset({"a", "b"})) == 1.0
    assert title_similarity(frozenset({"a", "b"}), frozenset({"a", "c"})) == 0.5
    assert title_similarity(frozenset(), frozenset({"a"})) == 0.0
    assert duration_score(180.0, 181.5) == 35.0
    assert duration_score(180.0, 184.0) == 25.0
    assert duration_score(180.0, 190.0) == 10.0
    assert duration_score(180.0, 200.0) == -15.0
    assert duration_score(180.0, 220.0) == -40.0
    assert duration_score(9.0, 3.0) == -40.0
    print("Provider manifest, configuration, labels, sign-in flow and folder boundaries passed.")

    track = {
        "Id": "track001",
        "Name": "Title",
        "Type": "Audio",
        "CanDownload": True,
        "PlayAccess": "Full",
        "Path": "/Atmos/Album/01 - Title.m4a",
        "Album": "Album",
        "AlbumId": "alb001",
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
            StereoMaster.from_config(provider.config),
            pairs=(FolderPair("/Atmos", target),),
            media=base,
        )
        assert (await stream()).stream_type == StreamType.HTTP
        # A previous version played Atmos and left loudness, failure, duration and unrelated data.
        track_uri = f"{provider.instance_id}://track/{item.item_id}"
        await store_measured_duration(mass, track_uri, 2.4)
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
        pcm1 = b"\x11\x22\x33\x44" * 44100
        with wave.open(str(file), "wb") as w:
            w.setparams((2, 2, 44100, 0, "NONE", ""))
            w.writeframes(pcm1)
        result = await stream()
        assert result.stream_type == StreamType.LOCAL_FILE and result.path == str(file)
        assert result.item_id == item.item_id and result.provider == provider.instance_id
        assert result.audio_format.channels == 2 and result.audio_format.sample_rate == 44100
        assert result.duration == 1 and result.loudness is None
        assert await stored() is None
        assert await get_measured_duration(mass, track_uri) is None
        assert (await stored("other")).loudness_integrated == -17
        assert [f["item_id"] for f in await aa.get_failures(LOUDNESS_ANALYSIS_DOMAIN)] == ["other"]
        assert (
            await aa.get_audio_analysis(
                item.item_id, provider.instance_id, priority=(SMART_FADES_ANALYSIS_DOMAIN,)
            )
        ).bpm == 120.0
        await measure(-11)
        await store_measured_duration(mass, track_uri, 1.0)
        # Favorite edits (category 0) keep both the source marker and measured duration.
        await provider.set_favorite(item.item_id, MediaType.TRACK, True)
        await stream()
        assert (await stored()).loudness_integrated == -11
        assert await get_measured_duration(mass, track_uri) == 1.0
        # Standard cache clears must also keep the persistent source marker.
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
        provider._stereo = replace(provider._stereo, pairs=())
        assert (await stream()).stream_type == StreamType.HTTP
        assert await stored() is None
        await measure(-24)
        assert (await stream()).stream_type == StreamType.HTTP
        assert (await stored()).loudness_integrated == -24
        provider._stereo = replace(provider._stereo, pairs=(FolderPair("/Atmos", target),))
        assert (await stream()).stream_type == StreamType.LOCAL_FILE
        assert await stored() is None
        print("Source switches, tag edits, measurement reuse and loudness isolation passed.")
        # Verify gapless flow concatenation, exact file frame length, and same-album no-crossfade.
        track2 = {**track, "Id": "track002", "Name": "Next", "Path": "/Atmos/Album/02 - Next.m4a"}
        file2 = album / "02 - Next.wav"
        pcm2 = b"\x55\x66\x77\x88" * 22050
        with wave.open(str(file2), "wb") as w:
            w.setparams((2, 2, 44100, 0, "NONE", ""))
            w.writeframes(pcm2)
        tracks_by_id = {track["Id"]: track, track2["Id"]: track2}
        client._session.get_json = AsyncMock(
            side_effect=lambda path, params=None: tracks_by_id[path.rsplit("/", 1)[-1]]
        )
        sd1 = await provider.get_stream_details("track001", MediaType.TRACK)
        sd2 = await provider.get_stream_details("track002", MediaType.TRACK)
        assert provider.max_concurrent_streams is None
        assert (sd1.duration, sd2.duration) == (1.0, 0.5)
        item2 = source.parse_track(provider.logger, provider.instance_id, client, track2)
        q1 = QueueItem.from_media_item("q1", item)
        q2 = QueueItem.from_media_item("q1", item2)
        q1.streamdetails, q2.streamdetails = sd1, sd2
        sd1.queue_id = sd2.queue_id = "q1"
        pcm_fmt = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16)

        async def _wav_chunks(details):
            with (
                os.fdopen(await provider.open_local_file(details.path), "rb") as fd,
                wave.open(fd, "rb") as reader,
            ):
                yield reader.readframes(reader.getnframes())

        for qitem, expected_frames in ((q1, 44100), (q2, 22050)):
            buf = AudioBuffer(pcm_fmt)
            buf.fill(_wav_chunks(qitem.streamdetails), source_name=qitem.name)
            await buf.ready.wait()
            while buf.is_buffering:
                await asyncio.sleep(0)
            qitem.streamdetails.buffer = buf
            # Atmos catalog duration was 2s, but virtual file delivery uses the exact stereo length.
            assert qitem.duration == 2
            assert declared_frames(qitem, 44100) == expected_frames

        streams_audio = StreamsAudio(mass)
        queue_obj = SimpleNamespace(
            queue_id="q1",
            display_name="Test",
            flow_mode=False,
            overlay_enabled=False,
            overlay_source=None,
        )
        pq_data = SimpleNamespace(session_id="sess1", flow_mode_stream_log=[])
        loaded_ids: list[str] = []

        async def _load_next(queue_id, current_id):
            if current_id == q1.queue_item_id:
                return q2
            raise QueueEmpty

        mass.streams = SimpleNamespace(
            audio_analysis=aa,
            audio=streams_audio,
            audio_processing=MagicMock(),
            get_config_value=lambda key, return_type=None: VolumeNormalizationMode.DISABLED.value,
            get_crossfade_mode=lambda q: CrossfadeMode.DISABLED,
            source_normalizes_audio=lambda sd: False,
        )
        mass.player_queues = SimpleNamespace(
            queue_data=lambda qid: pq_data,
            queue_data_or_none=lambda qid: pq_data if qid == "q1" else None,
            get=lambda qid: queue_obj if qid == "q1" else None,
            get_next_item=lambda qid, item_id: q2 if item_id == q1.queue_item_id else None,
            load_next_queue_item=_load_next,
            track_loaded_in_buffer=lambda qid, item_id: loaded_ids.append(item_id),
            prepare_next_audio_buffer=lambda qid, item_id: None,
            release_unneeded_audio=lambda qid: None,
            register_audio_buffer=lambda *a, **kw: None,
            track_fully_buffered=lambda *a, **kw: None,
            queue_buffer_completed=lambda *a, **kw: None,
            wants_audio=lambda *a, **kw: True,
            fading_into=lambda *a, **kw: False,
            keeps_stream_slot=lambda *a, **kw: False,
            has_stream_slot_to_take_over=lambda *a, **kw: False,
            refuse_held_stream_slot=lambda *a, **kw: False,
            audio_in_scope=lambda *a, **kw: True,
            keep_play_start=lambda *a, **kw: None,
            take_over_stream_slot=lambda *a, **kw: None,
            player_id_for=lambda qid: qid,
            report_source_failure=lambda *a, **kw: (_ for _ in ()).throw(
                AssertionError("Unexpected source failure")
            ),
        )
        assert not streams_audio.crossfade_allowed(
            q1, CrossfadeMode.STANDARD_CROSSFADE, flow_mode=True, next_queue_item=q2
        )
        flow_pcm = b"".join(
            [
                chunk
                async for chunk in streams_audio.get_queue_flow_stream(
                    queue_obj, q1, pcm_fmt, session_id="sess1"
                )
            ]
        )
        assert flow_pcm == pcm1 + pcm2
        assert loaded_ids == [q1.queue_item_id, q2.queue_item_id]
        assert [round(e.seconds_streamed, 3) for e in pq_data.flow_mode_stream_log] == [1.0, 0.5]
        file2.unlink()
        client._session.get_json = AsyncMock(return_value=track)
        print("Gapless flow continuity, exact file frame length and same-album checks passed.")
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
            # Also verify real ffmpeg gapless decoding across two consecutive stereo FLAC files.
            flac1, flac2 = album / "01 - Title.flac", album / "02 - Next.flac"
            wav2 = base / "fixture2.wav"
            with wave.open(str(wav2), "wb") as w:
                w.setparams((2, 2, 44100, 0, "NONE", ""))
                w.writeframes(pcm2)
            for src_wav, dst_flac in ((file, flac1), (wav2, flac2)):
                proc = await asyncio.create_subprocess_exec(
                    ffmpeg, "-loglevel", "error", "-i", str(src_wav), "-c:a", "flac", str(dst_flac)
                )
                assert await proc.wait() == 0
            file.unlink()
            client._session.get_json = AsyncMock(
                side_effect=lambda path, params=None: tracks_by_id[path.rsplit("/", 1)[-1]]
            )
            fsd1 = await provider.get_stream_details("track001", MediaType.TRACK)
            fsd2 = await provider.get_stream_details("track002", MediaType.TRACK)
            fq1, fq2 = QueueItem.from_media_item("q1", item), QueueItem.from_media_item("q1", item2)
            fq1.streamdetails, fq2.streamdetails = fsd1, fsd2
            fsd1.queue_id = fsd2.queue_id = "q1"
            for qitem in (fq1, fq2):
                buf = AudioBuffer(pcm_fmt)
                buf.fill(
                    streams_audio.get_media_stream(qitem.streamdetails, pcm_fmt, slot_holder=buf),
                    source_name=qitem.name,
                )
                await buf.ready.wait()
                while buf.is_buffering:
                    await asyncio.sleep(0)
                assert not buf.has_error, buf._producer_error
                qitem.streamdetails.buffer = buf

            async def _load_next_flac(queue_id, current_id):
                if current_id == fq1.queue_item_id:
                    return fq2
                raise QueueEmpty

            pq_data.flow_mode_stream_log = []
            mass.player_queues.load_next_queue_item = _load_next_flac
            mass.player_queues.get_next_item = lambda qid, item_id: (
                fq2 if item_id == fq1.queue_item_id else None
            )
            ffmpeg_flow_pcm = b"".join(
                [
                    chunk
                    async for chunk in streams_audio.get_queue_flow_stream(
                        queue_obj, fq1, pcm_fmt, session_id="sess1"
                    )
                ]
            )
            assert ffmpeg_flow_pcm == pcm1 + pcm2
            assert declared_frames(fq1, 44100) == 44100 and declared_frames(fq2, 44100) == 22050
            await asyncio.sleep(0.05)
            flac1.unlink()
            flac2.unlink()
            with wave.open(str(file), "wb") as w:
                w.setparams((2, 2, 44100, 0, "NONE", ""))
                w.writeframes(pcm1)
            client._session.get_json = AsyncMock(return_value=track)
            print("FLAC, AAC, ALAC and ffmpeg gapless flow substitutions passed.")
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
        # Codec dropdown selection: match multiple chosen codecs and reject unselected ones.
        provider._stereo = replace(provider._stereo, codecs=frozenset({"eac3", "truehd", "dts"}))
        assert provider._stereo.resolve(
            {**track, "MediaStreams": [{"Type": "Audio", "Codec": "truehd"}]},
            provider.instance_id,
            provider.logger,
        )
        assert provider._stereo.resolve(
            {**track, "MediaStreams": [{"Type": "Audio", "Codec": "dts"}]},
            provider.instance_id,
            provider.logger,
        )
        assert (
            provider._stereo.resolve(
                {**track, "MediaStreams": [{"Type": "Audio", "Codec": "flac"}]},
                provider.instance_id,
                provider.logger,
            )
            is None
        )
        # Multi-pair routing: second pair matches its own root, more specific prefix wins,
        # and open_local_file enforces that paths stay inside one of the configured roots.
        target2 = base / "stereo2"
        deluxe_root = base / "stereo_deluxe"
        (target2 / "Surround").mkdir(parents=True)
        (deluxe_root / "Album").mkdir(parents=True)
        file_pair2 = target2 / "Surround" / "01 - Title.wav"
        file_deluxe = deluxe_root / "Album" / "01 - Title.wav"
        other_media_file = base / "unconfigured" / "01 - Title.wav"
        other_media_file.parent.mkdir(parents=True)
        for p in (file_pair2, file_deluxe, other_media_file):
            with wave.open(str(p), "wb") as w:
                w.setparams((2, 2, 44100, 0, "NONE", ""))
                w.writeframes(pcm1)
        provider._stereo = replace(
            provider._stereo,
            pairs=(
                FolderPair("/Atmos", target),
                FolderPair("/Surround", target2),
                FolderPair("/Atmos/Deluxe", deluxe_root),
            ),
            codecs=frozenset({CODECS_ALL}),
        )
        assert provider._stereo.resolve(
            {**track, "Path": "/Surround/Surround/01 - Title.m4a", "MediaStreams": []},
            provider.instance_id,
            provider.logger,
        ).path == str(file_pair2)
        assert provider._stereo.resolve(
            {**track, "Path": "/Atmos/Deluxe/Album/01 - Title.m4a"},
            provider.instance_id,
            provider.logger,
        ).path == str(file_deluxe)
        # More specific pair failure does not silently fall through to a less specific parent pair.
        parent_deluxe_file = target / "Deluxe" / "Album" / "01 - Missing.wav"
        parent_deluxe_file.parent.mkdir(parents=True)
        with wave.open(str(parent_deluxe_file), "wb") as w:
            w.setparams((2, 2, 44100, 0, "NONE", ""))
            w.writeframes(pcm1)
        try:
            replace(provider._stereo, fallback=False).resolve(
                {**track, "Path": "/Atmos/Deluxe/Album/01 - Missing.m4a"},
                provider.instance_id,
                provider.logger,
            )
        except MediaNotFoundError:
            pass
        else:
            raise AssertionError("More specific folder pair fell through to parent pair")
        # Defense-in-depth: root equal to media root itself is rejected by open_file & resolve.
        root_eq_media = StereoMaster(
            pairs=(FolderPair("/Atmos", base),),
            fallback=False,
            media=base,
            codecs=frozenset({CODECS_ALL}),
        )
        try:
            root_eq_media.open_file(str(file_pair2), os.O_RDONLY)
        except ValueError:
            pass
        else:
            raise AssertionError("root == media was accepted by open_file")
        with os.fdopen(await provider.open_local_file(str(file_pair2)), "rb") as fd:
            assert fd.read(4) == b"RIFF"
        try:
            await provider.open_local_file(str(other_media_file))
        except MediaNotFoundError:
            pass
        else:
            raise AssertionError("File outside configured substitute pairs was accepted")
        provider._stereo = replace(provider._stereo, pairs=(FolderPair("/Atmos", target),))
        assert provider._stereo.resolve(
            {**track, "MediaStreams": []}, provider.instance_id, provider.logger
        )
        renamed = file.with_name("Alternate.wav")
        file.rename(renamed)
        overrides = target / "stereo-map.json"
        overrides.write_text(json.dumps({"Album/01 - Title.m4a": "Album/Alternate.wav"}))
        assert (await stream()).path == str(renamed)
        overrides.unlink()
        # Verify Step 2 (normalized stem), Step 3 (leading track number & range), and list map.
        suite_dir = target / "Suite"
        suite_dir.mkdir()
        pcm_a = b"\x01\x02\x03\x04" * (44100 * 3)
        pcm_b = b"\x05\x06\x07\x08" * (44100 * 3)
        pcm_c = b"\x09\x0a\x0b\x0c" * (44100 * 3)
        part_files: list[Path] = []
        for fname, frames in (
            ("01 - Alpha (Remixed + Remastered).wav", pcm_a),
            ("02 - Beta (Remixed + Remastered).wav", pcm_b),
            ("03 - Gamma (Remixed + Remastered).wav", pcm_c),
            ("4. Delta - Remixed & Remastered!.wav", pcm_a),
            ("05 - Stereo Only Title.wav", pcm_b),
        ):
            p = suite_dir / fname
            with wave.open(str(p), "wb") as w:
                w.setparams((2, 2, 44100, 0, "NONE", ""))
                w.writeframes(frames)
            part_files.append(p)
        # Step 2: punctuation + leading zero differences match without stereo-map.json.
        step2_track = {
            **track,
            "Id": "track_step2",
            "Path": "/Atmos/Suite/04 - Delta (Remixed + Remastered).m4a",
        }
        step2_sd = provider._stereo.resolve(step2_track, provider.instance_id, provider.logger)
        assert step2_sd is not None and step2_sd.path == str(part_files[3])
        # Step 3 (single): same track number + matching duration confirms a different title.
        step3_single = {
            **track,
            "Id": "track_step3_single",
            "Path": "/Atmos/Suite/5 - Atmos Title.m4a",
            "RunTimeTicks": 30_000_000,
        }
        step3_sd = provider._stereo.resolve(step3_single, provider.instance_id, provider.logger)
        assert step3_sd is not None and step3_sd.path == str(part_files[4])
        # Step 3 (range): 01-03 combined Atmos file matches individual stereo files 01, 02, 03.
        range_track = {
            **track,
            "Id": "track_range",
            "Path": "/Atmos/Suite/01-03 - Alpha, Beta, Gamma (Remixed + Remastered).m4a",
            "RunTimeTicks": 90_000_000,
        }
        client._session.get_json = AsyncMock(return_value=range_track)
        range_sd = await provider.get_stream_details("track_range", MediaType.TRACK)
        assert isinstance(range_sd.path, list) and [p.path for p in range_sd.path] == [
            str(part_files[0]),
            str(part_files[1]),
            str(part_files[2]),
        ]
        assert round(range_sd.duration, 3) == 9.0 and range_sd.loudness is None
        assert [p.duration for p in range_sd.path] == [3.0, 3.0, 3.0]
        # Scored fallback: generic suite title on explicit range still matches via range + duration.
        generic_range_sd = provider._stereo.resolve(
            {**range_track, "Path": "/Atmos/Suite/01-03 - Full Suite.m4a"},
            provider.instance_id,
            provider.logger,
        )
        assert isinstance(generic_range_sd.path, list) and [
            p.path for p in generic_range_sd.path
        ] == [str(part_files[0]), str(part_files[1]), str(part_files[2])]
        # Scored fallback: combined Atmos file without a range prefix matches contiguous parts.
        implicit_sd = provider._stereo.resolve(
            {**range_track, "Path": "/Atmos/Suite/01 - Alpha, Beta, Gamma (Dolby Atmos).m4a"},
            provider.instance_id,
            provider.logger,
        )
        assert isinstance(implicit_sd.path, list) and [p.path for p in implicit_sd.path] == [
            str(part_files[0]),
            str(part_files[1]),
            str(part_files[2]),
        ]
        # Scored fallback: shifted track number prefers matching title + duration over wrong track.
        shifted_sd = provider._stereo.resolve(
            {
                **track,
                "Id": "track_shifted",
                "Path": "/Atmos/Suite/05 - Beta (Remixed + Dolby Atmos).m4a",
                "RunTimeTicks": 30_000_000,
            },
            provider.instance_id,
            provider.logger,
        )
        assert shifted_sd is not None and shifted_sd.path == str(part_files[1])
        # Scored fallback: unnumbered file with edition suffix matches both with & without duration.
        standalone = suite_dir / "Standalone.wav"
        with wave.open(str(standalone), "wb") as w:
            w.setparams((2, 2, 44100, 0, "NONE", ""))
            w.writeframes(pcm_a)
        for ticks in (30_000_000, None):
            unnum_sd = provider._stereo.resolve(
                {
                    **track,
                    "Id": "track_unnum",
                    "Path": "/Atmos/Suite/Standalone (Dolby Atmos).m4a",
                    "RunTimeTicks": ticks,
                },
                provider.instance_id,
                provider.logger,
            )
            assert unnum_sd is not None and unnum_sd.path == str(standalone)
        standalone.unlink()
        # Scored fallback safety checks: reject wrong-duration, no-duration track-only & ambiguous.
        strict_stereo = replace(provider._stereo, fallback=False)
        for label, bad_track in (
            (
                "duration mismatch on same track number",
                {
                    **track,
                    "Path": "/Atmos/Suite/05 - Different Song.m4a",
                    "RunTimeTicks": 900_000_000,
                },
            ),
            (
                "missing duration on track-number-only match",
                {
                    **track,
                    "Path": "/Atmos/Suite/05 - Different Song.m4a",
                    "RunTimeTicks": None,
                },
            ),
            (
                "radio edit duration mismatch",
                {
                    **track,
                    "Path": "/Atmos/Suite/01 - Alpha (Radio Edit).m4a",
                    "RunTimeTicks": 3_600_000_000,
                },
            ),
            (
                "incomplete explicit range",
                {**range_track, "Path": "/Atmos/Suite/01-06 - Too Many.m4a"},
            ),
        ):
            try:
                strict_stereo.resolve(bad_track, provider.instance_id, provider.logger)
            except MediaNotFoundError:
                pass
            else:
                raise AssertionError(f"Unsafe scored match was accepted: {label}")
        ambig_a = suite_dir / "07 - Ambiguous (Mix A).wav"
        ambig_b = suite_dir / "07 - Ambiguous (Mix B).wav"
        for ap in (ambig_a, ambig_b):
            with wave.open(str(ap), "wb") as w:
                w.setparams((2, 2, 44100, 0, "NONE", ""))
                w.writeframes(pcm_a)
        try:
            strict_stereo.resolve(
                {
                    **track,
                    "Path": "/Atmos/Suite/07 - Ambiguous.m4a",
                    "RunTimeTicks": 30_000_000,
                },
                provider.instance_id,
                provider.logger,
            )
        except MediaNotFoundError:
            pass
        else:
            raise AssertionError("Ambiguous scored match was accepted")
        ambig_a.unlink()
        ambig_b.unlink()
        # Loudness measurement reuse and part-edit invalidation on multi-part tracks.
        await aa.set_audio_analysis(
            "track_range",
            provider.instance_id,
            LOUDNESS_ANALYSIS_DOMAIN,
            AudioAnalysisData(loudness_integrated=-11.5),
        )
        await provider.get_stream_details("track_range", MediaType.TRACK)
        assert (await stored("track_range")).loudness_integrated == -11.5
        for p in part_files[:3]:
            wt = WAVE(p)
            wt.add_tags()
            wt.tags.add(TXXX(encoding=3, desc="REPLAYGAIN_TRACK_GAIN", text="-6.0 dB"))
            wt.tags.add(TXXX(encoding=3, desc="REPLAYGAIN_ALBUM_GAIN", text="-5.0 dB"))
            wt.save()
        tagged_range = await provider.get_stream_details("track_range", MediaType.TRACK)
        assert (tagged_range.loudness, tagged_range.loudness_album) == (-12.0, -13.0)
        assert (await stored("track_range")).loudness_integrated == -12.0
        assert (await stored("track_range")).loudness_album == -13.0
        # Mismatched sample rate across parts fails cleanly.
        bad_part = suite_dir / "06 - Wrong Rate.wav"
        with wave.open(str(bad_part), "wb") as w:
            w.setparams((2, 2, 48000, 0, "NONE", ""))
            w.writeframes(bytes(48000 * 4))
        overrides.write_text(
            json.dumps(
                {
                    "Suite/custom.m4a": [
                        "Suite/01 - Alpha (Remixed + Remastered).wav",
                        "Suite/06 - Wrong Rate.wav",
                    ]
                }
            )
        )
        try:
            strict_stereo.resolve(
                {**range_track, "Path": "/Atmos/Suite/custom.m4a"},
                provider.instance_id,
                provider.logger,
            )
        except MediaNotFoundError:
            pass
        else:
            raise AssertionError("Mismatched part sample rates were accepted")
        # Explicit list override in stereo-map.json works in custom order.
        overrides.write_text(
            json.dumps(
                {
                    "Suite/custom.m4a": [
                        "Suite/02 - Beta (Remixed + Remastered).wav",
                        "Suite/01 - Alpha (Remixed + Remastered).wav",
                    ]
                }
            )
        )
        custom_sd = strict_stereo.resolve(
            {**range_track, "Path": "/Atmos/Suite/custom.m4a"},
            provider.instance_id,
            provider.logger,
        )
        assert isinstance(custom_sd.path, list) and [p.path for p in custom_sd.path] == [
            str(part_files[1]),
            str(part_files[0]),
        ]
        overrides.unlink()
        if ffmpeg:
            # Verify real ffmpeg multi-part concat & seek through MA's get_media_stream.
            flac_parts: list[Path] = []
            for p in part_files[:3]:
                fp = p.with_suffix(".flac")
                proc = await asyncio.create_subprocess_exec(
                    ffmpeg, "-loglevel", "error", "-i", str(p), "-c:a", "flac", str(fp)
                )
                assert await proc.wait() == 0
                p.unlink()
                flac_parts.append(fp)
            flac_range_sd = await provider.get_stream_details("track_range", MediaType.TRACK)
            assert isinstance(flac_range_sd.path, list) and len(flac_range_sd.path) == 3
            concat_pcm = b"".join(
                [chunk async for chunk in streams_audio.get_media_stream(flac_range_sd, pcm_fmt)]
            )
            assert concat_pcm == pcm_a + pcm_b + pcm_c
            seek_pcm = b"".join(
                [
                    chunk
                    async for chunk in streams_audio.get_media_stream(
                        flac_range_sd, pcm_fmt, seek_position=3
                    )
                ]
            )
            assert seek_pcm == pcm_b + pcm_c
            # Also verify short parts (<= 2s) omit part durations so MA does not skip part 0.
            short_a = b"\x01\x02\x03\x04" * 22050
            short_b = b"\x05\x06\x07\x08" * 22050
            short_dir = target / "Short"
            short_dir.mkdir()
            for fname, frames in (("01 - Intro.wav", short_a), ("02 - Theme.wav", short_b)):
                wp = short_dir / fname
                with wave.open(str(wp), "wb") as w:
                    w.setparams((2, 2, 44100, 0, "NONE", ""))
                    w.writeframes(frames)
                fp = wp.with_suffix(".flac")
                proc = await asyncio.create_subprocess_exec(
                    ffmpeg, "-loglevel", "error", "-i", str(wp), "-c:a", "flac", str(fp)
                )
                assert await proc.wait() == 0
                wp.unlink()
            short_sd = strict_stereo.resolve(
                {
                    **range_track,
                    "Id": "track_short",
                    "Path": "/Atmos/Short/01-02 - Suite.m4a",
                    "RunTimeTicks": 10_000_000,
                },
                provider.instance_id,
                provider.logger,
            )
            assert isinstance(short_sd.path, list) and [p.duration for p in short_sd.path] == [
                None,
                None,
            ]
            short_pcm = b"".join(
                [chunk async for chunk in streams_audio.get_media_stream(short_sd, pcm_fmt)]
            )
            assert short_pcm == short_a + short_b
            for fp in flac_parts:
                fp.unlink()
        client._session.get_json = AsyncMock(return_value=track)
        print("Normalized stem, track-number range and multi-part playback checks passed.")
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

    # Verify library selection: live options, sync filtering, search scoping, and cache clearing.
    class _FakeQuery:
        def __init__(self, items_by_parent, calls, *, parent_id=None, search_term=None, limit=None):
            self._items_by_parent = items_by_parent
            self._calls = calls
            self._parent_id = parent_id
            self._search_term = search_term
            self._limit = limit

        def _clone(self, **updates):
            return _FakeQuery(
                self._items_by_parent,
                self._calls,
                parent_id=updates.get("parent_id", self._parent_id),
                search_term=updates.get("search_term", self._search_term),
                limit=updates.get("limit", self._limit),
            )

        def parent(self, parent_id):
            return self._clone(parent_id=parent_id)

        def search_term(self, term):
            return self._clone(search_term=term)

        def enable_userdata(self):
            return self

        def fields(self, *args):
            return self

        def limit(self, limit):
            return self._clone(limit=limit)

        async def request(self):
            self._calls.append((self._parent_id, self._search_term, self._limit))
            items = list(self._items_by_parent.get(self._parent_id, []))
            if self._limit is not None:
                items = items[: self._limit]
            return {"Items": items}

        async def stream(self, page_size=100):
            self._calls.append((self._parent_id, None, page_size))
            for entry in self._items_by_parent.get(self._parent_id, []):
                yield entry

    def _lib_track(track_id, name):
        return {**track, "Id": track_id, "Name": name}

    def _lib_album(album_id, name):
        return {
            "Id": album_id,
            "Name": name,
            "ImageTags": {},
            "ArtistItems": [{"Id": "a", "Name": "Artist"}],
            "ProviderIds": {},
            "UserData": {"IsFavorite": False},
        }

    def _lib_artist(artist_id, name):
        return {
            "Id": artist_id,
            "Name": name,
            "ImageTags": {},
            "ProviderIds": {},
            "UserData": {"IsFavorite": False},
        }

    artist_calls: list[tuple] = []
    album_calls: list[tuple] = []
    track_calls: list[tuple] = []
    lib_client = SimpleNamespace(
        _session=client._session,
        _session_config=config,
        _access_token="example",
        _user_id="existing",
        base_url="https://test.invalid",
        get_media_folders=AsyncMock(
            return_value={
                "Items": [
                    {"Id": "lib-1", "Name": "Music", "CollectionType": "music"},
                    {"Id": "lib-2", "Name": "Music", "CollectionType": "music"},
                    {"Id": "lib-3", "Name": "Atmos", "CollectionType": "music"},
                    {"Id": "lib-movies", "Name": "Movies", "CollectionType": "movies"},
                ]
            }
        ),
        artists=_FakeQuery(
            {
                None: [_lib_artist("ar-all", "All Artist")],
                "lib-1": [_lib_artist("ar-1", "Alpha Artist"), _lib_artist("ar-shared", "Shared")],
                "lib-2": [_lib_artist("ar-2", "Beta Artist")],
                "lib-3": [_lib_artist("ar-shared", "Shared"), _lib_artist("ar-3", "Gamma Artist")],
            },
            artist_calls,
        ),
        albums=_FakeQuery(
            {
                None: [_lib_album("al-all", "All Album")],
                "lib-1": [_lib_album("al-1", "Alpha Album")],
                "lib-2": [_lib_album("al-2", "Beta Album")],
                "lib-3": [_lib_album("al-3", "Gamma Album")],
            },
            album_calls,
        ),
        tracks=_FakeQuery(
            {
                None: [_lib_track("tr-all", "All Track")],
                "lib-1": [_lib_track("tr-1", "Alpha"), _lib_track("tr-shared", "Shared")],
                "lib-2": [_lib_track("tr-2", "Beta")],
                "lib-3": [_lib_track("tr-shared", "Shared"), _lib_track("tr-3", "Gamma")],
            },
            track_calls,
        ),
    )
    provider._client = lib_client

    # Live config entries include All libraries first, disambiguate names and flag stale IDs.
    provider.config = ProviderConfig.parse(
        entries, {**raw, "values": {**raw["values"], "libraries": ["lib-1", "stale-id"]}}
    )
    live_entries = await provider.get_config_entries()
    live_options = live_entries[0].options
    assert [(o.value, o.title, o.disabled) for o in live_options] == [
        (source.LIBRARIES_ALL, None, False),
        ("lib-1", "Music (lib-1)", False),
        ("lib-2", "Music (lib-2)", False),
        ("lib-3", "Atmos", False),
        ("stale-id", "stale-id", True),
    ]
    live_cfg = ProviderConfig.parse(
        live_entries,
        {**raw, "values": {**raw["values"], "libraries": [source.LIBRARIES_ALL]}},
    )
    with TRANSLATION_RESOLVER.set(mass.translations.get_translation):
        all_opt = live_cfg.to_dict()["values"]["libraries"]["options"][0]
        assert (
            all_opt["value"] == source.LIBRARIES_ALL and all_opt["title"] == "All music libraries"
        )
    # Network error while opening settings falls back to cached libraries.
    lib_client.get_media_folders.side_effect = ClientError("offline")
    fallback_entries = await provider.get_config_entries()
    assert [o.value for o in fallback_entries[0].options] == [
        source.LIBRARIES_ALL,
        "lib-1",
        "lib-2",
        "lib-3",
        "stale-id",
    ]
    lib_client.get_media_folders.side_effect = None

    # All music libraries selection includes all music libraries and keeps search unfiltered.
    provider.config = live_cfg
    assert [a.item_id async for a in provider.get_library_artists()] == [
        "ar-1",
        "ar-shared",
        "ar-2",
        "ar-shared",
        "ar-3",
    ]
    assert [a.item_id async for a in provider.get_library_albums()] == ["al-1", "al-2", "al-3"]
    assert [t.item_id async for t in provider.get_library_tracks()] == [
        "tr-1",
        "tr-shared",
        "tr-2",
        "tr-shared",
        "tr-3",
    ]
    track_calls.clear()
    unfiltered_search = await provider.search(
        "query", [MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK], limit=5
    )
    assert [t.item_id for t in unfiltered_search.tracks] == ["tr-all"]
    assert track_calls == [(None, "query", 5)]

    # Updating selected libraries invalidates category 0 search cache without wiping category 1.
    await mass.cache.set("source-marker", "keep", provider=provider.instance_id, category=1)
    selected_cfg = ProviderConfig.parse(
        live_entries, {**raw, "values": {**raw["values"], "libraries": ["lib-1", "lib-3"]}}
    )
    await provider.update_config(selected_cfg, {f"values/{source.CONF_LIBRARIES}"})
    assert (
        await mass.cache.get("source-marker", provider=provider.instance_id, category=1) == "keep"
    )
    assert [a.item_id async for a in provider.get_library_albums()] == ["al-1", "al-3"]
    assert [t.item_id async for t in provider.get_library_tracks()] == [
        "tr-1",
        "tr-shared",
        "tr-shared",
        "tr-3",
    ]
    track_calls.clear()
    scoped_search = await provider.search(
        "query", [MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK], limit=5
    )
    assert [a.item_id for a in scoped_search.artists] == ["ar-1", "ar-shared", "ar-3"]
    assert [a.item_id for a in scoped_search.albums] == ["al-1", "al-3"]
    assert [t.item_id for t in scoped_search.tracks] == ["tr-1", "tr-shared", "tr-3"]
    assert track_calls == [("lib-1", "query", 5), ("lib-3", "query", 5)]
    limited_search = await provider.search("query", [MediaType.TRACK], limit=2)
    assert [t.item_id for t in limited_search.tracks] == ["tr-1", "tr-shared"]

    # Selecting only a single library issues one parent-scoped search call.
    single_cfg = ProviderConfig.parse(
        live_entries, {**raw, "values": {**raw["values"], "libraries": ["lib-3"]}}
    )
    await provider.update_config(single_cfg, {f"values/{source.CONF_LIBRARIES}"})
    track_calls.clear()
    single_search = await provider.search("query", [MediaType.TRACK], limit=5)
    assert [t.item_id for t in single_search.tracks] == ["tr-shared", "tr-3"]
    assert track_calls == [("lib-3", "query", 5)]

    # Unknown library IDs yield empty results rather than falling back to all libraries.
    missing_cfg = ProviderConfig.parse(
        entries, {**raw, "values": {**raw["values"], "libraries": ["does-not-exist"]}}
    )
    await provider.update_config(missing_cfg, {f"values/{source.CONF_LIBRARIES}"})
    assert [a.item_id async for a in provider.get_library_albums()] == []
    assert [t.item_id async for t in provider.get_library_tracks()] == []
    track_calls.clear()
    empty_search = await provider.search("query", [MediaType.TRACK], limit=5)
    assert empty_search.tracks == [] and track_calls == []
    if background_tasks:
        await asyncio.gather(*list(background_tasks))
    print("Library selection, setup flow options, sync filtering and search scoping passed.")


if __name__ == "__main__":
    asyncio.run(check())
