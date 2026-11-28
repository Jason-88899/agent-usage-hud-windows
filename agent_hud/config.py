"""Local configuration management for Win Agent HUD.

Stores user preferences in ``%LOCALAPPDATA%\\WinAgentHUD\\config.json``.
Never logs or exposes secret fields such as ``deepseek_api_key``.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

DOCK_AUTO_START = "auto_start"
DOCK_LEFT_OF_TRAY = "left_of_tray"
DOCK_CUSTOM_X = "custom_x"
VALID_DOCK_POSITIONS = (DOCK_AUTO_START, DOCK_LEFT_OF_TRAY, DOCK_CUSTOM_X)

THEME_AUTO = "auto"
THEME_LIGHT = "light"
THEME_DARK = "dark"
VALID_THEMES = (THEME_AUTO, THEME_LIGHT, THEME_DARK)


def default_config_path() -> Path:
    """Return the default per-user configuration file path."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        base = Path(local_app_data)
    else:
        base = Path.home() / "AppData" / "Local"
    return base / "WinAgentHUD" / "config.json"


@dataclass
class HudConfig:
    """Persistent configuration for Win Agent HUD."""

    dock_position: str = DOCK_AUTO_START
    x_offset: int = 0
    theme: str = THEME_AUTO
    refresh_interval_s: int = 4
    show_compact_badge: bool = True
    auto_start: bool = False
    deepseek_api_key: str = ""

    def normalized(self) -> HudConfig:
        """Return a copy with validated and clamped option values."""
        dock = self.dock_position if self.dock_position in VALID_DOCK_POSITIONS else DOCK_AUTO_START
        theme = self.theme if self.theme in VALID_THEMES else THEME_AUTO
        try:
            offset = int(self.x_offset)
        except (TypeError, ValueError):
            offset = 0
        offset = max(-4000, min(4000, offset))
        try:
            interval = int(round(float(self.refresh_interval_s)))
        except (TypeError, ValueError):
            interval = 4
        interval = max(1, min(300, interval))
        return HudConfig(
            dock_position=dock,
            x_offset=offset,
            theme=theme,
            refresh_interval_s=interval,
            show_compact_badge=bool(self.show_compact_badge),
            auto_start=bool(self.auto_start),
            deepseek_api_key=str(self.deepseek_api_key or "").strip(),
        )

    def to_safe_dict(self) -> dict[str, Any]:
        """Return a sanitized dictionary safe for logging or diagnostics."""
        data = asdict(self)
        data["deepseek_api_key"] = "***" if self.deepseek_api_key else ""
        return data


def load_config(path: Path | None = None) -> HudConfig:
    """Load configuration from disk, returning defaults if missing or invalid."""
    cfg_path = path or default_config_path()
    if not cfg_path.exists():
        return HudConfig()
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return HudConfig()
    if not isinstance(raw, dict):
        return HudConfig()

    return HudConfig(
        dock_position=str(raw.get("dock_position", DOCK_AUTO_START)),
        x_offset=raw.get("x_offset", 0),
        theme=str(raw.get("theme", THEME_AUTO)),
        refresh_interval_s=raw.get("refresh_interval_s", 4),
        show_compact_badge=bool(raw.get("show_compact_badge", True)),
        auto_start=bool(raw.get("auto_start", False)),
        deepseek_api_key=str(raw.get("deepseek_api_key", "") or ""),
    ).normalized()


def save_config(config: HudConfig, path: Path | None = None) -> Path:
    """Persist configuration safely to disk and return the written path."""
    cfg_path = path or default_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    clean = config.normalized()
    payload = json.dumps(asdict(clean), indent=2, ensure_ascii=False)
    tmp_path = cfg_path.with_suffix(".tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    tmp_path.replace(cfg_path)
    return cfg_path
