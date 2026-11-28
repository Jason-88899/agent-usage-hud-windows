"""PySide6 UI package for Win Agent HUD."""

from agent_hud.ui.bot_engine import BotMotion, BotSpec, get_bot_spec, paint_bot
from agent_hud.ui.bot_widget import AGENT_ORDER, TaskbarStripWidget
from agent_hud.ui.popover import PopoverWindow
from agent_hud.ui.settings_dialog import SettingsDialog
from agent_hud.ui.theme import (
    DARK_PALETTE,
    LIGHT_PALETTE,
    ThemePalette,
    create_demo_snapshot,
    detect_system_light_theme,
    format_relative_time,
    format_tokens,
    resolve_theme,
    status_label,
)

__all__ = [
    "AGENT_ORDER",
    "BotMotion",
    "BotSpec",
    "DARK_PALETTE",
    "LIGHT_PALETTE",
    "PopoverWindow",
    "SettingsDialog",
    "TaskbarStripWidget",
    "ThemePalette",
    "create_demo_snapshot",
    "detect_system_light_theme",
    "format_relative_time",
    "format_tokens",
    "get_bot_spec",
    "paint_bot",
    "resolve_theme",
    "status_label",
]
