from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
import tomllib
from typing import Any
from typing import cast

from assistant_tools.models import AppConfig
from assistant_tools.models import ExtractConfig
from assistant_tools.models import NetworkConfig
from assistant_tools.models import SearchConfig
from assistant_tools.models import SttConfig
from assistant_tools.models import TgConfig
from assistant_tools.models import TgProfileConfig
from assistant_tools.models import TtsConfig
from assistant_tools.models import VideoConfig
from assistant_tools.models import VttConfig
from assistant_tools.models import XConfig


RETIRED_TTS_KEYS: frozenset[str] = frozenset({"backend", "clean_text"})
DEFAULT_CONFIG_PATH: Path = Path("~/.config/assistant-tools/config.toml").expanduser()


def _section(data: dict[str, Any], key: str) -> dict[str, Any]:
    section_value: Any = data.get(key, {})
    if not isinstance(section_value, dict):
        raise ValueError(f"Config section '{key}' must be a table/object")
    typed_section: dict[object, Any] = cast(dict[object, Any], section_value)
    result: dict[str, Any] = {}
    for section_key, section_item in typed_section.items():
        result[str(section_key)] = section_item
    return result


def load_config(config_path: Path | None = None) -> AppConfig:
    resolved_path: Path = (config_path or DEFAULT_CONFIG_PATH).expanduser()
    raw: dict[str, Any] = {}
    if resolved_path.exists():
        raw = tomllib.loads(resolved_path.read_text())
    else:
        resolved_path.parent.mkdir(parents=True, exist_ok=True)
        resolved_path.write_text(
            '# kit configuration\n'
            '# Docs: https://github.com/kyoukisu/assistant-tools\n\n'
            '[stt]\n'
            '# url = "https://openrouter.ai/api/v1/audio/transcriptions"\n'
            '# api_key = ""\n'
            '# model = "qwen/qwen3-asr-flash-2026-02-10"\n'
        )

    network_config: NetworkConfig = NetworkConfig(**_section(raw, "network"))
    stt_config: SttConfig = SttConfig(**_section(raw, "stt"))
    search_config: SearchConfig = SearchConfig(**_section(raw, "search"))
    extract_config: ExtractConfig = ExtractConfig(**_section(raw, "extract"))
    vtt_config: VttConfig = VttConfig(**_section(raw, "vtt"))
    # backend/clean_text belonged to the removed local engines; old configs still carry them.
    tts_section: dict[str, Any] = {
        key: value for key, value in _section(raw, "tts").items()
        if key not in RETIRED_TTS_KEYS
    }
    tts_config: TtsConfig = TtsConfig(**tts_section)
    video_config: VideoConfig = VideoConfig(**_section(raw, "video"))
    tg_section: dict[str, Any] = _section(raw, "tg")
    raw_profiles: Any = tg_section.pop("profiles", {})
    profile_map: dict[str, TgProfileConfig] = {}
    if raw_profiles:
        if not isinstance(raw_profiles, dict):
            raise ValueError("Config section 'tg.profiles' must be a table/object")
        typed_profiles: dict[object, Any] = cast(dict[object, Any], raw_profiles)
        for profile_name, profile_value in typed_profiles.items():
            if not isinstance(profile_value, dict):
                raise ValueError(
                    f"Config section 'tg.profiles.{profile_name}' must be a table/object"
                )
            typed_profile_value: dict[object, Any] = cast(dict[object, Any], profile_value)
            profile_data: dict[str, Any] = {}
            for key, value in typed_profile_value.items():
                profile_data[str(key)] = value
            profile_map[str(profile_name)] = TgProfileConfig(**profile_data)
    tg_config: TgConfig = TgConfig(**tg_section, profiles=profile_map)
    x_config: XConfig = XConfig(**_section(raw, "x"))

    return AppConfig(
        network=network_config,
        stt=stt_config,
        search=search_config,
        extract=extract_config,
        vtt=vtt_config,
        tts=tts_config,
        video=video_config,
        tg=tg_config,
        x=x_config,
    )


def config_snapshot(config: AppConfig, config_path: Path | None = None) -> dict[str, Any]:
    resolved_path: Path = (config_path or DEFAULT_CONFIG_PATH).expanduser()
    return {
        "config_path": str(resolved_path),
        "config_exists": resolved_path.exists(),
        "config": asdict(config),
    }
