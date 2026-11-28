"""Windows 11 Light & Dark theme detection and color palettes.

Defaults to Auto via Windows registry ``SystemUsesLightTheme``, with crisp,
high-contrast palettes tailored for light mint/frosted and dark taskbars.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

from agent_hud.config import THEME_DARK, THEME_LIGHT
from agent_hud.models import AgentStatus

FONT_FAMILIES = ("Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", "sans-serif")
FONT_FAMILY = '"Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", sans-serif'
_FONTS_CHECKED = False


def ensure_fonts_loaded() -> None:
    """Register Windows system fonts if QPA (e.g. offscreen) loaded zero fonts."""
    global _FONTS_CHECKED
    if _FONTS_CHECKED:
        return
    _FONTS_CHECKED = True
    try:
        from pathlib import Path
        from PySide6.QtGui import QFontDatabase

        if QFontDatabase.families():
            return
        fonts_dir = Path(r"C:\Windows\Fonts")
        for fname in ("segoeui.ttf", "segoeuib.ttf", "msyh.ttc", "arial.ttf"):
            fpath = fonts_dir / fname
            if fpath.exists():
                QFontDatabase.addApplicationFont(str(fpath))
    except Exception:
        pass


@dataclass(frozen=True)
class ThemePalette:
    """Resolved visual tokens for taskbar strip, procedural bots, and popover."""

    is_light: bool
    name: str

    # Taskbar strip surfaces
    strip_hover_bg: str
    strip_active_bg: str
    strip_border: str
    strip_slot_hover_bg: str
    strip_badge_bg: str
    strip_badge_text: str
    strip_badge_border: str

    # Procedural bot colors
    bot_ink: str
    bot_eye: str
    bot_pupil: str
    bot_ring_track: str
    bot_sign_fg: str
    bot_sign_bg: str
    deepseek_fin: str
    deepseek_soft: str

    # Popover / dialog surfaces
    popover_bg: str
    popover_border: str
    card_bg: str
    card_border: str
    card_subtle_bg: str
    text_primary: str
    text_secondary: str
    text_muted: str
    divider: str
    button_bg: str
    button_hover_bg: str
    button_border: str
    input_bg: str
    input_border: str

    # Progress & badges
    bar_track: str
    notice_bg: str
    notice_border: str
    notice_text: str
    zero_token_bg: str
    zero_token_fg: str

    # Status colors
    status_working: str
    status_idle: str
    status_done: str
    status_warning: str
    status_offline: str

    # Model family colors (Antigravity breakdown)
    family_gemini: str
    family_gpt: str
    family_claude: str
    family_other: str

    # Accent / balance
    accent_primary: str
    balance_bg: str
    balance_fg: str
    balance_border: str

    def status_color(self, status: AgentStatus) -> str:
        """Return the semantic accent color for an ``AgentStatus``."""
        mapping = {
            AgentStatus.WORKING: self.status_working,
            AgentStatus.IDLE: self.status_idle,
            AgentStatus.DONE: self.status_done,
            AgentStatus.WARNING: self.status_warning,
            AgentStatus.OFFLINE: self.status_offline,
        }
        return mapping.get(status, self.status_offline)

    def family_color(self, family: str) -> str:
        """Return the chart color for a model family name."""
        key = family.strip().lower()
        if key == "gemini":
            return self.family_gemini
        if key == "gpt":
            return self.family_gpt
        if key in ("claude code", "claude"):
            return self.family_claude
        return self.family_other


LIGHT_PALETTE = ThemePalette(
    is_light=True,
    name="light",
    # Designed to harmonize with light mint / frosted Windows 11 taskbars
    strip_hover_bg="rgba(255, 255, 255, 0.56)",
    strip_active_bg="rgba(255, 255, 255, 0.72)",
    strip_border="rgba(20, 34, 42, 0.12)",
    strip_slot_hover_bg="rgba(20, 34, 42, 0.07)",
    strip_badge_bg="rgba(255, 255, 255, 0.78)",
    strip_badge_text="#16202a",
    strip_badge_border="rgba(20, 34, 42, 0.13)",
    bot_ink="#1b2230",
    bot_eye="#f8fafc",
    bot_pupil="#1b2230",
    bot_ring_track="rgba(27, 34, 48, 0.14)",
    bot_sign_fg="#111827",
    bot_sign_bg="rgba(255, 255, 255, 0.82)",
    deepseek_fin="#3f5ae6",
    deepseek_soft="#c9d4ff",
    popover_bg="#f4f9f7",
    popover_border="#cbd8d3",
    card_bg="#ffffff",
    card_border="#dbe6e2",
    card_subtle_bg="#f1f6f4",
    text_primary="#111827",
    text_secondary="#374151",
    text_muted="#6b7280",
    divider="#e4ece9",
    button_bg="#eef4f2",
    button_hover_bg="#e1ebe7",
    button_border="#cedbd6",
    input_bg="#ffffff",
    input_border="#c4d1cc",
    bar_track="#e5ece9",
    notice_bg="#fff8eb",
    notice_border="#f3d8a3",
    notice_text="#8a4f07",
    zero_token_bg="#e4f3ec",
    zero_token_fg="#0f6b47",
    status_working="#059669",
    status_idle="#4f6378",
    status_done="#16a34a",
    status_warning="#d97706",
    status_offline="#94a3b8",
    family_gemini="#2563eb",
    family_gpt="#10a37f",
    family_claude="#d97757",
    family_other="#7c3aed",
    accent_primary="#2563eb",
    balance_bg="#eef2ff",
    balance_fg="#1e3a8a",
    balance_border="#c7d2fe",
)


DARK_PALETTE = ThemePalette(
    is_light=False,
    name="dark",
    strip_hover_bg="rgba(255, 255, 255, 0.10)",
    strip_active_bg="rgba(255, 255, 255, 0.15)",
    strip_border="rgba(255, 255, 255, 0.14)",
    strip_slot_hover_bg="rgba(255, 255, 255, 0.10)",
    strip_badge_bg="rgba(30, 34, 42, 0.85)",
    strip_badge_text="#f1f5f9",
    strip_badge_border="rgba(255, 255, 255, 0.14)",
    bot_ink="#f5f6f8",
    bot_eye="#0d0d0f",
    bot_pupil="#f5f6f8",
    bot_ring_track="rgba(255, 255, 255, 0.18)",
    bot_sign_fg="#ffffff",
    bot_sign_bg="rgba(13, 13, 15, 0.68)",
    deepseek_fin="#3f5ae6",
    deepseek_soft="#c9d4ff",
    popover_bg="#1a1d23",
    popover_border="#2e3440",
    card_bg="#22262e",
    card_border="#323845",
    card_subtle_bg="#1b1f26",
    text_primary="#f3f4f6",
    text_secondary="#cbd5e1",
    text_muted="#94a3b8",
    divider="#2d333f",
    button_bg="#2a2f3a",
    button_hover_bg="#353b48",
    button_border="#3e4554",
    input_bg="#181b20",
    input_border="#3a4150",
    bar_track="#313744",
    notice_bg="#2b2417",
    notice_border="#5c4720",
    notice_text="#fbbf24",
    zero_token_bg="#162d24",
    zero_token_fg="#6ee7b7",
    status_working="#34d399",
    status_idle="#94a3b8",
    status_done="#4ade80",
    status_warning="#fbbf24",
    status_offline="#64748b",
    family_gemini="#60a5fa",
    family_gpt="#34d399",
    family_claude="#f59e0b",
    family_other="#a78bfa",
    accent_primary="#60a5fa",
    balance_bg="#1e2642",
    balance_fg="#bfdbfe",
    balance_border="#334173",
)


def detect_system_light_theme() -> bool:
    """Read Windows ``SystemUsesLightTheme`` from HKCU Personalize registry key.

    Returns ``True`` (light theme) as safe default if unavailable.
    """
    if sys.platform != "win32":
        return True
    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            val, _ = winreg.QueryValueEx(key, "SystemUsesLightTheme")
            return bool(int(val))
    except OSError:
        return True
    except (ValueError, TypeError):
        return True


def resolve_theme(mode: str, system_is_light: bool | None = None) -> ThemePalette:
    """Resolve theme mode (``auto`` | ``light`` | ``dark``) into a ``ThemePalette``."""
    normalized = (mode or "").strip().lower()
    if normalized == THEME_LIGHT:
        return LIGHT_PALETTE
    if normalized == THEME_DARK:
        return DARK_PALETTE
    is_light = detect_system_light_theme() if system_is_light is None else bool(system_is_light)
    return LIGHT_PALETTE if is_light else DARK_PALETTE


# ---------------------------------------------------------------------------
# Shared UI formatting helpers & demo snapshot
# ---------------------------------------------------------------------------


def format_tokens(count: int) -> str:
    """Format token counts compactly (e.g. ``840``, ``12.4K``, ``1.28M``, ``2.4B``)."""
    n = max(0, int(count))
    if n < 1_000:
        return str(n)
    if n < 1_000_000:
        val = n / 1_000.0
        return f"{val:.1f}K" if val < 100 else f"{val:.0f}K"
    if n < 1_000_000_000:
        val = n / 1_000_000.0
        return f"{val:.2f}M" if val < 10 else f"{val:.1f}M"
    val = n / 1_000_000_000.0
    return f"{val:.2f}B"


def format_relative_time(timestamp: float, now: float | None = None) -> str:
    """Format a unix timestamp into a concise relative string."""
    import time

    if timestamp <= 0:
        return "—"
    ref = time.time() if now is None else now
    diff = max(0, int(ref - timestamp))
    if diff < 60:
        return "just now"
    if diff < 3600:
        return f"{diff // 60}m ago"
    if diff < 86400:
        return f"{diff // 3600}h ago"
    return f"{diff // 86400}d ago"


def status_label(status: AgentStatus) -> str:
    """Human-readable label for ``AgentStatus``."""
    return {
        AgentStatus.WORKING: "Working",
        AgentStatus.IDLE: "Idle",
        AgentStatus.DONE: "Done",
        AgentStatus.WARNING: "Attention",
        AgentStatus.OFFLINE: "Offline",
    }.get(status, "Offline")


def create_demo_snapshot(now: float | None = None) -> "HudSnapshot":
    """Build a realistic read-only demo ``HudSnapshot`` for ``--demo`` and ``--screenshot``."""
    import time
    from agent_hud.models import (
        AgentSnapshot,
        BalanceInfo,
        HudSnapshot,
        ModelFamilyUsage,
        QuotaWindow,
        TaskItem,
        TokenBreakdown,
    )

    ts = time.time() if now is None else now

    openai_snap = AgentSnapshot(
        agent_id="openai",
        display_name="ChatGPT / Codex",
        status=AgentStatus.WORKING,
        is_running=True,
        tokens_today=TokenBreakdown(
            input_tokens=284_500, cached_tokens=198_200, output_tokens=24_800, reasoning_tokens=14_300
        ),
        tokens_24h=TokenBreakdown(
            input_tokens=412_000, cached_tokens=285_000, output_tokens=36_100, reasoning_tokens=21_400
        ),
        tokens_7d=TokenBreakdown(
            input_tokens=2_480_000, cached_tokens=1_790_000, output_tokens=188_000, reasoning_tokens=94_000
        ),
        tokens_total=TokenBreakdown(
            input_tokens=14_620_000, cached_tokens=10_410_000, output_tokens=1_120_000, reasoning_tokens=480_000
        ),
        quotas=[
            QuotaWindow(
                label="5h Window",
                used_percent=28.0,
                remaining_percent=72.0,
                reset_in_text="resets in 2h 41m",
            ),
            QuotaWindow(
                label="7d Window",
                used_percent=41.0,
                remaining_percent=59.0,
                reset_in_text="resets in 4d 6h",
            ),
        ],
        balances=[BalanceInfo(currency="USD", amount=18.50, available=True, label="Credits")],
        tasks=[
            TaskItem(
                session_id="codex-101",
                title="win32_taskbar.py UIA inspection",
                status=AgentStatus.WORKING,
                model="gpt-5.3-codex",
                updated_at=ts - 45,
                detail="Running read-only sandbox review",
            ),
            TaskItem(
                session_id="codex-100",
                title="Session JSONL token parser checks",
                status=AgentStatus.DONE,
                model="gpt-5.3-codex",
                updated_at=ts - 1840,
                detail="Completed 12 unit assertions",
            ),
        ],
        account_label="Plus · Local Codex",
        last_updated=ts,
    )

    antigravity_snap = AgentSnapshot(
        agent_id="antigravity",
        display_name="Antigravity",
        status=AgentStatus.WORKING,
        is_running=True,
        tokens_today=TokenBreakdown(
            input_tokens=960_000, cached_tokens=620_000, output_tokens=92_000, reasoning_tokens=48_000
        ),
        tokens_24h=TokenBreakdown(
            input_tokens=1_340_000, cached_tokens=870_000, output_tokens=128_000, reasoning_tokens=64_000
        ),
        tokens_7d=TokenBreakdown(
            input_tokens=6_820_000, cached_tokens=4_310_000, output_tokens=590_000, reasoning_tokens=295_000
        ),
        tokens_total=TokenBreakdown(
            input_tokens=32_400_000, cached_tokens=21_100_000, output_tokens=2_840_000, reasoning_tokens=1_310_000
        ),
        model_families=[
            ModelFamilyUsage(
                family="Gemini",
                tokens=TokenBreakdown(
                    input_tokens=3_920_000, cached_tokens=2_500_000, output_tokens=310_000, reasoning_tokens=180_000
                ),
                models={
                    "gemini-3-pro": TokenBreakdown(input_tokens=2_610_000, output_tokens=210_000, reasoning_tokens=140_000),
                    "gemini-2.5-flash": TokenBreakdown(input_tokens=1_310_000, output_tokens=100_000, reasoning_tokens=40_000),
                },
            ),
            ModelFamilyUsage(
                family="GPT",
                tokens=TokenBreakdown(
                    input_tokens=1_280_000, cached_tokens=790_000, output_tokens=115_000, reasoning_tokens=55_000
                ),
                models={
                    "gpt-5.3-codex": TokenBreakdown(input_tokens=1_280_000, output_tokens=115_000, reasoning_tokens=55_000),
                },
            ),
            ModelFamilyUsage(
                family="Claude Code",
                tokens=TokenBreakdown(
                    input_tokens=1_620_000, cached_tokens=1_020_000, output_tokens=165_000, reasoning_tokens=60_000
                ),
                models={
                    "claude-sonnet-4-5": TokenBreakdown(input_tokens=1_120_000, output_tokens=118_000, reasoning_tokens=40_000),
                    "claude-opus-4-5": TokenBreakdown(input_tokens=500_000, output_tokens=47_000, reasoning_tokens=20_000),
                },
            ),
        ],
        quotas=[
            QuotaWindow(
                label="Gemini 5h",
                used_percent=22.0,
                remaining_percent=78.0,
                reset_in_text="3h 15m",
            ),
            QuotaWindow(
                label="Claude/GPT 5h",
                used_percent=0.0,
                remaining_percent=100.0,
            ),
            QuotaWindow(
                label="Gemini 7d",
                used_percent=9.0,
                remaining_percent=91.0,
                reset_in_text="6d 12h",
            ),
            QuotaWindow(
                label="Claude/GPT 7d",
                used_percent=0.0,
                remaining_percent=100.0,
            ),
        ],
        tasks=[
            TaskItem(
                session_id="agy-01",
                title="Procedural Win11 HUD swarm build",
                status=AgentStatus.WORKING,
                model="claude-sonnet-4-5",
                updated_at=ts - 18,
                detail="bots-ui · taskbar-shell · adapters",
            ),
            TaskItem(
                session_id="agy-02",
                title="Antigravity context viewer telemetry",
                status=AgentStatus.DONE,
                model="gemini-3-pro",
                updated_at=ts - 3420,
                detail="Indexed local session summaries",
            ),
        ],
        account_label="Local Workspace · Multi-Model",
        last_updated=ts,
    )

    deepseek_snap = AgentSnapshot(
        agent_id="deepseek",
        display_name="DeepSeek Harness",
        status=AgentStatus.IDLE,
        is_running=False,
        tokens_today=TokenBreakdown(
            input_tokens=148_000, cached_tokens=96_000, output_tokens=19_500, reasoning_tokens=32_400
        ),
        tokens_24h=TokenBreakdown(
            input_tokens=210_000, cached_tokens=140_000, output_tokens=28_000, reasoning_tokens=45_000
        ),
        tokens_7d=TokenBreakdown(
            input_tokens=1_490_000, cached_tokens=980_000, output_tokens=195_000, reasoning_tokens=310_000
        ),
        tokens_total=TokenBreakdown(
            input_tokens=6_240_000, cached_tokens=4_120_000, output_tokens=740_000, reasoning_tokens=1_180_000
        ),
        balances=[
            BalanceInfo(currency="CNY", amount=48.62, available=True, label="Available Balance"),
            BalanceInfo(currency="USD", amount=6.71, available=True, label="USD Equivalent"),
        ],
        tasks=[
            TaskItem(
                session_id="dsh-902",
                title="Refactor async zstd transcript reader",
                status=AgentStatus.DONE,
                model="deepseek-reasoner",
                updated_at=ts - 920,
                detail="Saved 38% prompt tokens via cache",
            ),
            TaskItem(
                session_id="dsh-901",
                title="Local harness config validation",
                status=AgentStatus.IDLE,
                model="deepseek-chat",
                updated_at=ts - 7400,
                detail="Waiting for next command",
            ),
        ],
        account_label="DeepSeek API",
        last_updated=ts,
    )

    return HudSnapshot(
        agents={
            "openai": openai_snap,
            "antigravity": antigravity_snap,
            "deepseek": deepseek_snap,
        },
        updated_at=ts,
    )

