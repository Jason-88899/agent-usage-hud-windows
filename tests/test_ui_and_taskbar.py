"""Tests for Windows 11 taskbar docking math, theme detection, config, and headless UI."""

from __future__ import annotations

from pathlib import Path
import sys

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QSize, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

from agent_hud.app import (
    HudController,
    TaskbarStripWindow,
    compute_context_menu_pos,
    compute_drag_origin_offset,
    main as app_main,
    render_screenshots,
    sanitize_snapshot_for_smoke,
)
from agent_hud.config import (
    DOCK_AUTO_START,
    DOCK_CUSTOM_X,
    DOCK_LEFT_OF_TRAY,
    THEME_DARK,
    THEME_LIGHT,
    HudConfig,
    load_config,
    save_config,
)
from agent_hud.models import (
    AgentSnapshot,
    AgentStatus,
    HudSnapshot,
    ModelFamilyUsage,
    QuotaWindow,
    TokenBreakdown,
)
from agent_hud.ui.bot_engine import BotMotion, get_asset_path, load_bot_form
from agent_hud.ui.bot_widget import TaskbarStripWidget, _compact_badge_text, select_primary_quota
from agent_hud.ui.popover import PopoverWindow
from agent_hud.ui.settings_dialog import SettingsDialog
from agent_hud.ui.theme import DARK_PALETTE, LIGHT_PALETTE, create_demo_snapshot, resolve_theme
from agent_hud.win32_taskbar import (
    Rect,
    Win32TaskbarLocator,
    _get_win32_libs,
    compute_dock_rect,
)


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def test_dock_rect_centered_start_button() -> None:
    """Places strip immediately to the left of the centered Win11 Start button."""
    tray = Rect(0, 1032, 1920, 1080)
    start = Rect(790, 1036, 832, 1076)
    notify = Rect(1680, 1032, 1920, 1080)

    dock = compute_dock_rect(
        strip_width=132,
        strip_height=38,
        tray_rect=tray,
        start_rect=start,
        notify_rect=notify,
        taskbar_al=1,
        user_offset_x=0,
        dock_mode=DOCK_AUTO_START,
        dpi_scale=1.0,
    )

    assert dock.strategy == "start_left"
    assert dock.x == 790 - 132 - 8
    assert dock.y == 1032 + (48 - 38) // 2
    assert dock.width == 132
    assert dock.height == 38


def test_dock_rect_centered_start_with_dpi_and_offset() -> None:
    """Scales strip dimensions and user X offset cleanly under 150% DPI."""
    tray = Rect(0, 1008, 1920, 1080)  # 72px physical = 48 DIPs
    start = Rect(780, 1014, 834, 1074)
    notify = Rect(1650, 1008, 1920, 1080)

    dock = compute_dock_rect(
        strip_width=120,
        strip_height=36,
        tray_rect=tray,
        start_rect=start,
        notify_rect=notify,
        taskbar_al=1,
        user_offset_x=-10,
        dock_mode=DOCK_AUTO_START,
        dpi_scale=1.5,
    )

    # 120 * 1.5 = 180, gap = 8 * 1.5 = 12, offset = -10 * 1.5 = -15
    assert dock.strategy == "start_left"
    assert dock.width == 180
    assert dock.height == 54
    assert dock.x == 780 - 180 - 12 - 15
    assert dock.y == 1008 + (72 - 54) // 2


def test_dock_rect_left_aligned_falls_back_to_tray_notify() -> None:
    """Falls back to left of TrayNotifyWnd when Start is left-aligned or tight."""
    tray = Rect(0, 1032, 1920, 1080)
    start_left = Rect(4, 1036, 48, 1076)
    notify = Rect(1690, 1032, 1920, 1080)

    dock_al0 = compute_dock_rect(
        strip_width=132,
        strip_height=38,
        tray_rect=tray,
        start_rect=start_left,
        notify_rect=notify,
        taskbar_al=0,
        dock_mode=DOCK_AUTO_START,
        dpi_scale=1.0,
    )
    assert dock_al0.strategy == "tray_notify_left"
    assert dock_al0.x == 1690 - 132 - 10

    dock_tight = compute_dock_rect(
        strip_width=132,
        strip_height=38,
        tray_rect=tray,
        start_rect=start_left,
        notify_rect=notify,
        taskbar_al=1,
        dock_mode=DOCK_AUTO_START,
        dpi_scale=1.0,
    )
    assert dock_tight.strategy == "tray_notify_left"
    assert dock_tight.x == 1690 - 132 - 10

    dock_no_start = compute_dock_rect(
        strip_width=132,
        strip_height=38,
        tray_rect=tray,
        start_rect=None,
        notify_rect=notify,
        taskbar_al=1,
        dock_mode=DOCK_AUTO_START,
        dpi_scale=1.0,
    )
    assert dock_no_start.strategy == "tray_notify_left"
    assert dock_no_start.x == 1690 - 132 - 10

    dock_explicit = compute_dock_rect(
        strip_width=132,
        strip_height=38,
        tray_rect=tray,
        start_rect=Rect(800, 1036, 842, 1076),
        notify_rect=notify,
        taskbar_al=1,
        dock_mode=DOCK_LEFT_OF_TRAY,
        dpi_scale=1.0,
    )
    assert dock_explicit.strategy == "tray_notify_left"
    assert dock_explicit.x == 1690 - 132 - 10


def test_dock_rect_non_interactive_fallback() -> None:
    """Returns deterministic primary-monitor bottom-edge rect when Shell_TrayWnd is absent."""
    dock = compute_dock_rect(
        strip_width=132,
        strip_height=38,
        tray_rect=None,
        start_rect=None,
        notify_rect=None,
        fallback_screen_size=(1920, 1080),
        dpi_scale=1.0,
    )
    assert dock.strategy == "fallback"
    assert dock.width == 132
    assert dock.height == 38
    assert 0 < dock.x < 1920 - 132
    assert dock.y == 1080 - 48 + (48 - 38) // 2


def test_dock_rect_custom_mode_clamped() -> None:
    """Custom X mode clamps within taskbar bounds."""
    tray = Rect(0, 1032, 1920, 1080)
    dock = compute_dock_rect(
        strip_width=132,
        strip_height=38,
        tray_rect=tray,
        start_rect=None,
        notify_rect=None,
        user_offset_x=500,
        dock_mode=DOCK_CUSTOM_X,
        dpi_scale=1.0,
    )
    assert dock.strategy == "custom"
    assert dock.x == 16 + 500


def test_theme_resolution() -> None:
    """Resolves auto, light, and dark themes cleanly."""
    assert resolve_theme(THEME_LIGHT, system_is_light=False) is LIGHT_PALETTE
    assert resolve_theme(THEME_DARK, system_is_light=True) is DARK_PALETTE
    assert resolve_theme("auto", system_is_light=True) is LIGHT_PALETTE
    assert resolve_theme("auto", system_is_light=False) is DARK_PALETTE


def test_config_roundtrip_and_sanitization(tmp_path: Path) -> None:
    """Persists HudConfig safely and masks secrets in to_safe_dict."""
    cfg_path = tmp_path / "WinAgentHUD" / "config.json"
    cfg = HudConfig(
        dock_position=DOCK_LEFT_OF_TRAY,
        x_offset=-24,
        theme=THEME_DARK,
        refresh_interval_s=7,
        show_compact_badge=False,
        auto_start=True,
        deepseek_api_key="sk-secret-value-12345",
    )
    saved = save_config(cfg, cfg_path)
    assert saved == cfg_path
    loaded = load_config(cfg_path)
    assert loaded == cfg
    safe = loaded.to_safe_dict()
    assert safe["deepseek_api_key"] == "***"
    assert "sk-secret-value-12345" not in str(safe)


def test_headless_strip_and_popover_rendering(tmp_path: Path) -> None:
    """Renders strip, popover, settings dialog, and --screenshot PNGs headlessly."""
    _ensure_qapp()
    snap = create_demo_snapshot()

    strip = TaskbarStripWidget(palette=LIGHT_PALETTE, show_compact_badge=True)
    strip.update_snapshot(snap)
    assert strip.strip_width > 120
    assert len(strip.slot_rects()) == 3

    strip_win = TaskbarStripWindow(strip)
    assert strip_win.width() == strip.strip_width

    pop = PopoverWindow(palette=DARK_PALETTE)
    pop.update_snapshot(snap)
    pop.position_above(QRect(700, 1036, 210, 38), QRect(0, 0, 1920, 1032))
    assert pop.y() + pop.height() <= 1032
    assert pop.x() >= 4

    dlg = SettingsDialog(HudConfig(), palette=LIGHT_PALETTE)
    assert dlg.get_config().dock_position == DOCK_AUTO_START
    dlg.close()

    out_dir = tmp_path / "screens"
    written = render_screenshots(out_dir, snap)
    assert len(written) == 8
    expected = {
        "strip_light.png",
        "strip_dark.png",
        "strip_hover_light.png",
        "strip_hover_dark.png",
        "popover_light.png",
        "popover_dark.png",
        "popover_antigravity_light.png",
        "popover_deepseek_dark.png",
    }
    assert {p.name for p in written} == expected
    for p in written:
        assert p.exists()
        assert p.stat().st_size > 1000


def test_sanitize_snapshot_for_smoke_omits_chat_text() -> None:
    """Smoke summary never leaks task titles, details, or secret keys."""
    snap = create_demo_snapshot()
    snap.agents["openai"].tasks[0].title = "SECRET_PROMPT_TEXT_DO_NOT_LEAK"
    snap.agents["openai"].tasks[0].detail = "PRIVATE_DETAIL_DO_NOT_LEAK"
    sanitized = sanitize_snapshot_for_smoke(snap)
    serialized = str(sanitized)
    assert "SECRET_PROMPT_TEXT_DO_NOT_LEAK" not in serialized
    assert "PRIVATE_DETAIL_DO_NOT_LEAK" not in serialized
    assert set(sanitized["agents"].keys()) == {"openai", "antigravity", "deepseek"}
    ag_families = [f["family"] for f in sanitized["agents"]["antigravity"]["model_families"]]
    assert ag_families == ["Gemini", "GPT", "Claude Code"]


def test_uia_null_com_pointer_triggers_localized_fallback(monkeypatch) -> None:
    """Falsy non-None COM pointers (comtypes NULL pointers) trigger Start name fallback."""
    if sys.platform != "win32":
        return

    class _NullComPtr:
        def __bool__(self) -> bool:
            return False

        @property
        def CurrentBoundingRectangle(self):
            raise AssertionError("Null COM pointer must never be dereferenced")

    class _FakeRect:
        left = 810
        top = 1036
        right = 852
        bottom = 1076

    class _ValidElem:
        CurrentBoundingRectangle = _FakeRect()

    class _FakeRoot:
        def __init__(self) -> None:
            self.calls = 0

        def FindFirst(self, _scope, _cond):
            self.calls += 1
            if self.calls == 1:
                return _NullComPtr()  # Simulates comtypes NULL POINTER(IUIAutomationElement)
            return _ValidElem()

    class _FakeUia:
        def __init__(self) -> None:
            self.root = _FakeRoot()

        def ElementFromHandle(self, _hwnd):
            return self.root

        def CreatePropertyCondition(self, _prop_id, _val):
            return object()

        def CreateOrCondition(self, _a, _b):
            return object()

        def CreateAndCondition(self, _a, _b):
            return object()

    loc = Win32TaskbarLocator()
    fake_uia = _FakeUia()
    monkeypatch.setattr(loc, "_ensure_uia", lambda: fake_uia)
    rect = loc.find_start_button_rect(12345)
    assert rect == Rect(810, 1036, 852, 1076)
    assert fake_uia.root.calls == 2


def test_win32_prototypes_configured_for_64bit_handles() -> None:
    """Win32 DLL prototypes explicitly declare 64-bit-safe handle types."""
    if sys.platform != "win32":
        return
    from ctypes import wintypes

    user32, _, shell32 = _get_win32_libs()
    assert user32.FindWindowW.restype is wintypes.HWND
    assert user32.FindWindowExW.restype is wintypes.HWND
    assert user32.GetForegroundWindow.restype is wintypes.HWND
    assert user32.MonitorFromWindow.restype is wintypes.HMONITOR
    assert user32.GetDC.restype is wintypes.HDC
    assert user32.SetWindowPos.argtypes[0] is wintypes.HWND
    assert shell32.SHQueryUserNotificationState.argtypes is not None


def test_official_assets_and_bot_forms_preserve_colors(tmp_path: Path, monkeypatch) -> None:
    """All 3 official PNGs + NOTICE.txt load from any cwd and preserve vibrant colorFields."""
    _ensure_qapp()
    monkeypatch.chdir(tmp_path)

    assets_dir = get_asset_path("openai").parent
    assert (assets_dir / "NOTICE.txt").exists()
    for agent_id in ("openai", "antigravity", "deepseek"):
        asset_path = get_asset_path(agent_id)
        assert asset_path.exists()
        assert asset_path.stat().st_size > 1000

        for is_light in (True, False):
            form = load_bot_form(agent_id, is_light=is_light)
            assert len(form.logo_radii) == 360
            assert len(form.body_radii) == 360
            assert not form.artwork.isNull()
            assert not form.artwork_hi.isNull()

    # OpenAI monochrome tinting in Light (#1d1d1f) vs Dark (#ffffff)
    light_oai = load_bot_form("openai", is_light=True)
    dark_oai = load_bot_form("openai", is_light=False)
    assert light_oai.field is None
    assert dark_oai.field is None
    assert light_oai.ink == "#1d1d1f"
    assert dark_oai.ink == "#ffffff"

    # Antigravity & DeepSeek colorFields remain vibrant (non-monochrome chroma)
    for agent_id in ("antigravity", "deepseek"):
        form = load_bot_form(agent_id, is_light=True)
        assert form.field is not None
        assert not form.field.isNull()
        chromas = []
        for y in range(0, form.field.height(), 6):
            for x in range(0, form.field.width(), 6):
                c = form.field.pixelColor(x, y)
                chromas.append(max(c.red(), c.green(), c.blue()) - min(c.red(), c.green(), c.blue()))
        assert max(chromas) > 60


def test_bot_motion_rest_and_hover_morph_lifecycle() -> None:
    """Unhovered bots stay at morph==0 even when WORKING; hover morphs -> 1, greets, and unmorphs."""
    for agent_id in ("openai", "antigravity", "deepseek"):
        m = BotMotion(agent_id, seed=7)
        m.set_status(AgentStatus.WORKING, 0.0)
        for i in range(1, 30):
            m.step(i * 0.05, (0.0, 0.0))
        assert m.morph == 0.0
        assert not m.is_animating_actively()

    # DeepSeek hover morph + 0.30s greeting hop & fin wave + unhover ramp back to 0
    ds = BotMotion("deepseek", seed=11)
    ds.set_hovered(True, 0.0, aim_x=0.4)
    saw_greeting = False
    max_fin_wave = 0.0
    max_hop_abs = 0.0
    for i in range(1, 35):
        t = i * 0.02
        ds.step(t, (0.4, -0.2))
        if ds.greeting is not None:
            saw_greeting = True
            max_fin_wave = max(max_fin_wave, abs(ds.flap.left), abs(ds.flap.right))
            max_hop_abs = max(max_hop_abs, abs(ds.pose.y))
    assert abs(ds.morph - 1.0) < 1e-6
    assert saw_greeting
    assert max_fin_wave > 10.0
    assert max_hop_abs > 0.01

    # Unhover clears greeting and smoothly ramps morph back to 0.0
    ds.set_hovered(False, 0.70)
    assert ds.greeting is None
    for i in range(1, 30):
        ds.step(0.70 + i * 0.02, (0.0, 0.0))
    assert ds.morph == 0.0

    # OpenAI includes 'turn' among micro-acts
    oai = BotMotion("openai", seed=3)
    oai.set_hovered(True, 0.0)
    seen_acts: set[str] = set()
    for step_idx in range(40):
        oai._pick_act(step_idx * 2.0)
        if oai.act_kind:
            seen_acts.add(oai.act_kind)
    assert "turn" in seen_acts


def test_cli_screenshot_produces_eight_pngs(tmp_path: Path) -> None:
    """``main(['--screenshot', ...])`` outputs all 8 resting, hover-composite, and popover PNGs."""
    _ensure_qapp()
    out_dir = tmp_path / "cli_shots"
    rc = app_main(["--screenshot", str(out_dir)])
    assert rc == 0
    expected = (
        "strip_light.png",
        "strip_dark.png",
        "strip_hover_light.png",
        "strip_hover_dark.png",
        "popover_light.png",
        "popover_dark.png",
        "popover_antigravity_light.png",
        "popover_deepseek_dark.png",
    )
    for name in expected:
        p = out_dir / name
        assert p.exists()
        assert p.stat().st_size > 1000


def _make_mouse_event(
    etype: QEvent.Type,
    local_pos: QPointF,
    global_pos: QPointF,
    button: Qt.MouseButton = Qt.MouseButton.NoButton,
    buttons: Qt.MouseButton = Qt.MouseButton.NoButton,
) -> QMouseEvent:
    return QMouseEvent(
        etype,
        local_pos,
        local_pos,
        global_pos,
        button,
        buttons,
        Qt.KeyboardModifier.NoModifier,
    )


def test_grip_handle_separation_and_plain_drag_vs_icon_click() -> None:
    """Grip is strictly left of slots; grip hover doesn't morph bots; plain drag works only on grip."""
    _ensure_qapp()
    strip = TaskbarStripWidget(palette=LIGHT_PALETTE, show_compact_badge=True)
    strip.update_snapshot(create_demo_snapshot())
    strip._timer.stop()

    grip = strip.grip_rect()
    slots = strip.slot_rects()
    assert grip.width() == strip.GRIP_WIDTH
    assert grip.right() < min(r.left() for r in slots.values())
    for r in slots.values():
        assert not grip.intersects(r)

    hovered_events: list[str] = []
    left_events: list[bool] = []
    drag_started: list[bool] = []
    drag_deltas: list[int] = []
    drag_finished: list[int] = []
    clicked_agents: list[str] = []

    strip.hover_entered.connect(hovered_events.append)
    strip.hover_left.connect(lambda: left_events.append(True))
    strip.drag_started.connect(lambda: drag_started.append(True))
    strip.offset_dragged.connect(drag_deltas.append)
    strip.offset_drag_finished.connect(drag_finished.append)
    strip.clicked.connect(clicked_agents.append)

    # 1. Hovering over grip_rect must NOT emit hover_entered or morph any bot
    grip_center = grip.center()
    strip.mouseMoveEvent(
        _make_mouse_event(QEvent.Type.MouseMove, grip_center, grip_center)
    )
    assert hovered_events == []
    assert strip._grip_hovered is True
    assert strip._hovered_agent is None
    assert all(m.morph == 0.0 and not m.hovered for m in strip._motions.values())

    # 2. Moving onto an agent slot emits hover_entered, then back onto grip emits hover_left
    oai_center = slots["openai"].center()
    strip.mouseMoveEvent(
        _make_mouse_event(QEvent.Type.MouseMove, oai_center, oai_center)
    )
    assert hovered_events == ["openai"]
    assert strip._motions["openai"].hovered is True

    strip.mouseMoveEvent(
        _make_mouse_event(QEvent.Type.MouseMove, grip_center, grip_center)
    )
    assert len(left_events) == 1
    assert strip._hovered_agent is None
    assert all(not m.hovered for m in strip._motions.values())

    # 3. Plain left-drag on grip_rect emits drag_started, offset_dragged, offset_drag_finished
    strip.mousePressEvent(
        _make_mouse_event(
            QEvent.Type.MouseButtonPress,
            grip_center,
            QPointF(500.0, 1050.0),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
        )
    )
    strip.mouseMoveEvent(
        _make_mouse_event(
            QEvent.Type.MouseMove,
            QPointF(grip_center.x() + 45.0, grip_center.y()),
            QPointF(545.0, 1050.0),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
        )
    )
    strip.mouseReleaseEvent(
        _make_mouse_event(
            QEvent.Type.MouseButtonRelease,
            QPointF(grip_center.x() + 45.0, grip_center.y()),
            QPointF(545.0, 1050.0),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
        )
    )
    assert drag_started == [True]
    assert drag_deltas == [45]
    assert drag_finished == [45]

    # 4. Plain left-press + move + release on an agent icon must NOT drag
    drag_started.clear()
    drag_deltas.clear()
    drag_finished.clear()
    strip.mousePressEvent(
        _make_mouse_event(
            QEvent.Type.MouseButtonPress,
            oai_center,
            QPointF(600.0, 1050.0),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
        )
    )
    strip.mouseMoveEvent(
        _make_mouse_event(
            QEvent.Type.MouseMove,
            QPointF(oai_center.x() + 30.0, oai_center.y()),
            QPointF(630.0, 1050.0),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
        )
    )
    strip.mouseReleaseEvent(
        _make_mouse_event(
            QEvent.Type.MouseButtonRelease,
            QPointF(oai_center.x() + 30.0, oai_center.y()),
            QPointF(630.0, 1050.0),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
        )
    )
    assert drag_started == []
    assert drag_deltas == []
    assert drag_finished == []
    assert clicked_agents == ["openai"]


def test_auto_start_to_custom_x_zero_jump_and_clamping() -> None:
    """Switching from auto_start to custom_x on drag start has zero X jump and clamps cleanly."""
    tray = Rect(0, 1008, 1920, 1080)
    start = Rect(780, 1014, 834, 1074)
    notify = Rect(1650, 1008, 1920, 1080)
    cfg = HudConfig(dock_position=DOCK_AUTO_START, x_offset=0)

    for dpi_scale in (1.0, 1.5):
        auto_dock = compute_dock_rect(
            strip_width=258,
            strip_height=38,
            tray_rect=tray,
            start_rect=start,
            notify_rect=notify,
            taskbar_al=1,
            user_offset_x=0,
            dock_mode=DOCK_AUTO_START,
            dpi_scale=dpi_scale,
        )
        origin_offset = compute_drag_origin_offset(auto_dock, cfg)
        custom_dock = compute_dock_rect(
            strip_width=258,
            strip_height=38,
            tray_rect=tray,
            start_rect=start,
            notify_rect=notify,
            taskbar_al=1,
            user_offset_x=origin_offset,
            dock_mode=DOCK_CUSTOM_X,
            dpi_scale=dpi_scale,
        )
        assert abs(custom_dock.x - auto_dock.x) <= 1

        # Clamps cleanly inside taskbar edges
        left_clamped = compute_dock_rect(
            strip_width=258,
            strip_height=38,
            tray_rect=tray,
            start_rect=start,
            notify_rect=notify,
            user_offset_x=-3000,
            dock_mode=DOCK_CUSTOM_X,
            dpi_scale=dpi_scale,
        )
        right_clamped = compute_dock_rect(
            strip_width=258,
            strip_height=38,
            tray_rect=tray,
            start_rect=start,
            notify_rect=notify,
            user_offset_x=3000,
            dock_mode=DOCK_CUSTOM_X,
            dpi_scale=dpi_scale,
        )
        assert left_clamped.x == tray.left + round(4 * dpi_scale)
        assert right_clamped.x == tray.right - round(258 * dpi_scale) - round(4 * dpi_scale)


def test_select_primary_quota_and_antigravity_5h_badge() -> None:
    """select_primary_quota picks the limiting 5h window and Antigravity badge displays XX%."""
    assert select_primary_quota(None) is None

    empty_snap = AgentSnapshot(
        agent_id="antigravity",
        display_name="Antigravity",
        status=AgentStatus.WORKING,
        tokens_today=TokenBreakdown(input_tokens=32_100_000),
        quotas=[],
    )
    assert select_primary_quota(empty_snap) is None
    assert _compact_badge_text(empty_snap) == "32.1M"

    non_5h_snap = AgentSnapshot(
        agent_id="antigravity",
        display_name="Antigravity",
        quotas=[
            QuotaWindow(label="Gemini 7d", used_percent=12.0, remaining_percent=88.0),
            QuotaWindow(label="Weekly", used_percent=5.0, remaining_percent=95.0),
        ],
    )
    assert select_primary_quota(non_5h_snap) == non_5h_snap.quotas[0]
    assert _compact_badge_text(non_5h_snap) == "88%"

    multi_5h_snap = AgentSnapshot(
        agent_id="antigravity",
        display_name="Antigravity",
        tokens_today=TokenBreakdown(input_tokens=1_200_000),
        quotas=[
            QuotaWindow(label="Claude/GPT 5h", used_percent=0.0, remaining_percent=100.0),
            QuotaWindow(label="Gemini 7d", used_percent=20.0, remaining_percent=80.0),
            QuotaWindow(label="Gemini 5h", used_percent=25.5, remaining_percent=74.5),
        ],
    )
    picked = select_primary_quota(multi_5h_snap)
    assert picked is not None
    assert picked.label == "Gemini 5h"
    assert _compact_badge_text(multi_5h_snap) == "74%"

    demo = create_demo_snapshot()
    ag_demo = demo.agents["antigravity"]
    ag_labels = [q.label for q in ag_demo.quotas]
    assert ag_labels == ["Gemini 5h", "Claude/GPT 5h", "Gemini 7d", "Claude/GPT 7d"]
    assert select_primary_quota(ag_demo).label == "Gemini 5h"
    assert _compact_badge_text(ag_demo) == "78%"
    assert _compact_badge_text(demo.agents["openai"]) == "72%"
    assert _compact_badge_text(demo.agents["deepseek"]) == "¥48.6"


def test_popover_set_active_agent_visibility_and_height_shrinking() -> None:
    """Filtering PopoverWindow to one agent hides others, shrinks height, and preserves on refresh."""
    _ensure_qapp()
    snap = create_demo_snapshot()
    pop = PopoverWindow(palette=LIGHT_PALETTE)
    try:
        pop.update_snapshot(snap)
        assert pop.active_agent is None
        assert all(not c.isHidden() for c in pop._cards.values())
        h_all = pop.height()

        pop.set_active_agent("antigravity")
        assert pop.active_agent == "antigravity"
        assert not pop._cards["antigravity"].isHidden()
        assert pop._cards["openai"].isHidden()
        assert pop._cards["deepseek"].isHidden()
        h_ag = pop.height()
        assert h_ag < h_all

        pop.set_active_agent("deepseek")
        assert pop.active_agent == "deepseek"
        assert not pop._cards["deepseek"].isHidden()
        assert pop._cards["openai"].isHidden()
        assert pop._cards["antigravity"].isHidden()
        h_ds = pop.height()
        assert h_ds < h_ag

        # Refreshing snapshot must preserve active_agent filtering & compact height
        pop.update_snapshot(snap)
        assert pop.active_agent == "deepseek"
        assert not pop._cards["deepseek"].isHidden()
        assert pop._cards["antigravity"].isHidden()
        assert pop.height() == h_ds

        # Invalid agent ID normalizes back to None (all 3 cards visible)
        pop.set_active_agent("invalid-agent")
        assert pop.active_agent is None
        assert all(not c.isHidden() for c in pop._cards.values())
        assert pop.height() == h_all

        # Preview pixmaps match single-card vs full-overview height proportions
        full_pix = PopoverWindow.render_preview_pixmap(snap, light=True, scale=1.0)
        ag_pix = PopoverWindow.render_preview_pixmap(
            snap, light=True, scale=1.0, active_agent="antigravity"
        )
        ds_pix = PopoverWindow.render_preview_pixmap(
            snap, light=False, scale=1.0, active_agent="deepseek"
        )
        assert ds_pix.height() < ag_pix.height() < full_pix.height()
    finally:
        pop.close()


def test_hud_controller_single_agent_hover_switch_and_click_toggle() -> None:
    """HudController opens single-agent popover on hover/click, switches dynamically, and toggles."""
    _ensure_qapp()
    ctrl = HudController(demo_mode=True)
    try:
        ctrl._on_snapshot_ready(create_demo_snapshot())
        ctrl._strip_window.sync_size()
        ctrl._strip_window.move(700, 1036)

        # Hover enters Antigravity -> schedules timer; firing opens single-agent popover anchored to Antigravity
        ctrl._on_strip_hover_entered("antigravity")
        assert ctrl._active_hover_agent == "antigravity"
        assert ctrl._hover_open_timer.isActive()
        ctrl._hover_open_timer.stop()
        ctrl._on_hover_open_timeout()

        assert ctrl._popover.isVisible()
        assert ctrl._popover.active_agent == "antigravity"
        ag_x = ctrl._popover.x()
        ag_h = ctrl._popover.height()

        # Moving cursor across strip to DeepSeek switches immediately without closing
        ctrl._on_strip_hover_entered("deepseek")
        assert ctrl._popover.isVisible()
        assert ctrl._popover.active_agent == "deepseek"
        ds_x = ctrl._popover.x()
        ds_h = ctrl._popover.height()
        assert ds_x > ag_x
        assert ds_h < ag_h

        # Clicking the already-active agent toggles popover closed
        ctrl._on_strip_clicked("deepseek")
        assert not ctrl._popover.isVisible()

        # Clicking OpenAI opens OpenAI; clicking Antigravity switches instead of closing; clicking Antigravity closes
        ctrl._on_strip_clicked("openai")
        assert ctrl._popover.isVisible()
        assert ctrl._popover.active_agent == "openai"

        ctrl._on_strip_clicked("antigravity")
        assert ctrl._popover.isVisible()
        assert ctrl._popover.active_agent == "antigravity"

        ctrl._on_strip_clicked("antigravity")
        assert not ctrl._popover.isVisible()

        # Tray / overview open keeps active_agent=None (all 3 cards)
        ctrl._open_popover(None)
        assert ctrl._popover.isVisible()
        assert ctrl._popover.active_agent is None
        assert all(not c.isHidden() for c in ctrl._popover._cards.values())
    finally:
        ctrl.shutdown()


def test_popover_no_downward_drift_on_repeated_refreshes() -> None:
    """Repeated update_snapshot + processEvents cycles never drift PopoverWindow below taskbar."""
    import copy
    from agent_hud.models import TaskItem

    _ensure_qapp()
    strip_rect = QRect(700, 1036, 210, 38)
    work_area = QRect(0, 0, 1920, 1032)
    bottom_limit = min(strip_rect.top() - 4, work_area.bottom() - 4)

    base_snap = create_demo_snapshot()
    pop = PopoverWindow(palette=LIGHT_PALETTE)
    try:
        pop.update_snapshot(base_snap)
        pop.position_above(strip_rect, work_area)
        pop.show()
        QApplication.processEvents()
        QApplication.processEvents()

        initial_geo = pop.geometry()
        assert initial_geo.bottom() <= bottom_limit

        # Variant snapshots changing task counts, notices, and quota counts
        small_snap = copy.deepcopy(base_snap)
        small_snap.agents["antigravity"].tasks = []
        small_snap.agents["antigravity"].quotas = small_snap.agents["antigravity"].quotas[:2]
        small_snap.agents["openai"].tasks = small_snap.agents["openai"].tasks[:1]

        tall_snap = copy.deepcopy(base_snap)
        tall_snap.agents["antigravity"].notice = (
            "Long wrapping notice banner across multiple lines to force layout height recalculation."
        )
        tall_snap.agents["antigravity"].tasks = [
            TaskItem(
                session_id=f"t-{i}",
                title=f"Background task number {i} with a longer descriptive title",
                status=AgentStatus.WORKING,
                model="claude-sonnet-4-5",
                updated_at=base_snap.updated_at - i * 10,
            )
            for i in range(3)
        ]

        # Simulate multiple 4s background refresh cycles & agent filter switches
        for snap_cycle in (small_snap, tall_snap, base_snap, small_snap, tall_snap, base_snap):
            pop.update_snapshot(snap_cycle)
            QApplication.processEvents()
            QApplication.processEvents()
            geo = pop.geometry()
            assert geo.bottom() <= bottom_limit
            assert geo.top() >= work_area.top() + 4
            assert geo.height() <= work_area.height() - 16

        # Returning to base_snap must restore exact initial geometry (zero cumulative drift)
        assert pop.geometry() == initial_geo

        # Switching active_agent while visible also preserves bottom anchoring
        for target in ("antigravity", "deepseek", "openai", None):
            pop.set_active_agent(target)
            QApplication.processEvents()
            QApplication.processEvents()
            assert pop.geometry().bottom() <= bottom_limit
            assert pop.geometry().top() >= work_area.top() + 4
        assert pop.geometry() == initial_geo
    finally:
        pop.close()


def test_popover_quotas_remaining_bars_order_and_2col_grid() -> None:
    """Antigravity quotas render above Model Family Breakdown in a 2-col grid with remaining% bars."""
    from PySide6.QtWidgets import QFrame, QGridLayout, QLabel, QProgressBar

    _ensure_qapp()
    snap = create_demo_snapshot()
    pop = PopoverWindow(palette=LIGHT_PALETTE)
    try:
        pop.update_snapshot(snap)
        pop.set_active_agent("antigravity")
        pop.position_above(QRect(700, 1036, 210, 38), QRect(0, 0, 1920, 1032))
        pop.show()
        QApplication.processEvents()

        ag_card = pop._cards["antigravity"]
        frames = [
            w for w in ag_card._extra_container.findChildren(QFrame) if w.parent() is ag_card._extra_container
        ]
        assert len(frames) >= 2
        quotas_frame = frames[0]
        families_frame = frames[1]
        assert quotas_frame.objectName() == "QuotasSection"
        # Quotas must be strictly above Model Family Breakdown
        assert quotas_frame.geometry().top() < families_frame.geometry().top()

        # 4 quotas use a 2-column QGridLayout
        assert isinstance(quotas_frame.layout(), QGridLayout)
        bars = quotas_frame.findChildren(QProgressBar)
        assert len(bars) == 4
        # Order: Gemini 5h (78), Claude/GPT 5h (100), Gemini 7d (91), Claude/GPT 7d (100)
        assert [b.value() for b in bars] == [78, 100, 91, 100]

        label_texts = [lbl.text() for lbl in quotas_frame.findChildren(QLabel)]
        assert "Quota Remaining" in label_texts
        assert "Gemini 5h" in label_texts
        assert "Claude/GPT 5h" in label_texts
        assert "Gemini 7d" in label_texts
        assert "Claude/GPT 7d" in label_texts
        assert "100% left" in label_texts
        assert all("0% used" not in t for t in label_texts)
    finally:
        pop.close()


def test_compute_context_menu_pos_above_strip_and_clamped(monkeypatch) -> None:
    """Context menu positions strictly above strip_top, clamps inside work_area, and skips topmost reassert while open."""
    _ensure_qapp()
    work_area = QRect(0, 0, 1920, 1032)
    menu_size = QSize(180, 150)

    # Normal taskbar at bottom
    pos = compute_context_menu_pos(QPoint(750, 1055), strip_top=1036, menu_size=menu_size, work_area=work_area)
    assert pos.x() == 750
    assert pos.y() + menu_size.height() <= 1036
    assert pos.y() >= work_area.top() + 4
    assert pos.y() + menu_size.height() <= work_area.bottom() - 4

    # Even if work_area extends to screen bottom (e.g. auto-hide), menu stays strictly above strip_top
    full_area = QRect(0, 0, 1920, 1080)
    pos_above = compute_context_menu_pos(QPoint(750, 1055), strip_top=1036, menu_size=menu_size, work_area=full_area)
    assert pos_above.y() + menu_size.height() <= 1036 - 6

    # Left & right horizontal clamping
    pos_left = compute_context_menu_pos(QPoint(-30, 1055), strip_top=1036, menu_size=menu_size, work_area=work_area)
    assert pos_left.x() == work_area.left() + 4
    pos_right = compute_context_menu_pos(QPoint(1915, 1055), strip_top=1036, menu_size=menu_size, work_area=work_area)
    assert pos_right.x() == work_area.right() - menu_size.width() - 4

    # Controller _show_context_menu closes popover, positions above strip, and _on_dock_tick skips reassert_topmost
    ctrl = HudController(demo_mode=True)
    try:
        ctrl._on_snapshot_ready(create_demo_snapshot())
        ctrl._strip_window.sync_size()
        ctrl._strip_window.move(700, 1036)
        ctrl._open_popover("antigravity")
        assert ctrl._popover.isVisible()

        reassert_calls: list[int] = []
        monkeypatch.setattr("agent_hud.app.reassert_topmost", lambda hwnd: reassert_calls.append(hwnd))

        # Seed _last_dock_rect, then verify normal reposition reasserts topmost when menu/modal are closed
        ctrl._reposition_strip(force=True)
        reassert_calls.clear()
        ctrl._reposition_strip(force=False)
        assert len(reassert_calls) >= 1
        reassert_calls.clear()

        ctrl._menu_open = True
        ctrl._on_dock_tick()
        ctrl._reposition_strip(force=False)
        assert reassert_calls == []
        ctrl._menu_open = False

        ctrl._modal_open = True
        ctrl._on_dock_tick()
        ctrl._reposition_strip(force=False)
        assert reassert_calls == []
        ctrl._modal_open = False

        # _show_context_menu closes open popover and passes menu position strictly above strip_top
        exec_positions: list[QPoint] = []
        monkeypatch.setattr(ctrl._tray_menu, "exec", lambda p: exec_positions.append(QPoint(p)))
        ctrl._show_context_menu(QPoint(740, 1052))
        assert not ctrl._popover.isVisible()
        assert ctrl._menu_open is False
        assert len(exec_positions) == 1
        strip_top = ctrl._strip_window.mapToGlobal(QPoint(0, 0)).y()
        menu_h = ctrl._tray_menu.sizeHint().height()
        assert exec_positions[0].y() + menu_h <= strip_top
    finally:
        ctrl.shutdown()


def test_popover_zero_jitter_unchanged_snapshot_skips_rebuild(monkeypatch) -> None:
    """Calling update_snapshot twice with unchanged data returns False, keeps widgets & geometry."""
    import copy
    from PySide6.QtWidgets import QWidget

    _ensure_qapp()
    snap = create_demo_snapshot()
    pop = PopoverWindow(palette=LIGHT_PALETTE)
    try:
        # First update establishes known snapshot state
        snap.agents["antigravity"].notice = "Steady telemetry"
        assert pop.update_snapshot(snap) is True
        pop.position_above(QRect(700, 1036, 210, 38), QRect(0, 0, 1920, 1032))
        pop.show()
        QApplication.processEvents()

        initial_geo = pop.geometry()
        before_ids = {
            aid: [id(w) for w in pop._cards[aid]._extra_container.findChildren(QWidget)]
            for aid in ("openai", "antigravity", "deepseek")
        }
        assert all(len(ids) > 0 for ids in before_ids.values())

        # Second update with unchanged data must return False and skip widget rebuild & geometry move
        unchanged = copy.deepcopy(snap)
        assert pop.update_snapshot(unchanged) is False
        QApplication.processEvents()
        assert pop.geometry() == initial_geo
        after_ids = {
            aid: [id(w) for w in pop._cards[aid]._extra_container.findChildren(QWidget)]
            for aid in ("openai", "antigravity", "deepseek")
        }
        assert after_ids == before_ids

        # Mutating Antigravity quota/token data returns True and rebuilds only Antigravity
        changed = copy.deepcopy(snap)
        changed.agents["antigravity"].quotas[0].remaining_percent = 42.0
        assert pop.update_snapshot(changed) is True
        QApplication.processEvents()
        after_changed_ids = {
            aid: [id(w) for w in pop._cards[aid]._extra_container.findChildren(QWidget)]
            for aid in ("openai", "antigravity", "deepseek")
        }
        assert after_changed_ids["antigravity"] != before_ids["antigravity"]
        assert after_changed_ids["openai"] == before_ids["openai"]
        assert after_changed_ids["deepseek"] == before_ids["deepseek"]

        # Mutating Antigravity model_families token count also triggers rebuild
        changed_tok = copy.deepcopy(changed)
        changed_tok.agents["antigravity"].model_families[0].tokens = TokenBreakdown(input_tokens=9_999_000)
        assert pop.update_snapshot(changed_tok) is True
    finally:
        pop.close()

    # HudController._on_snapshot_ready only repositions open popover when changed_layout is True
    ctrl = HudController(demo_mode=True)
    try:
        base = create_demo_snapshot()
        ctrl._on_snapshot_ready(base)
        ctrl._strip_window.sync_size()
        ctrl._strip_window.move(700, 1036)
        ctrl._open_popover("antigravity")

        pos_calls: list[str | None] = []
        monkeypatch.setattr(ctrl, "_position_popover", lambda anchor_agent=None: pos_calls.append(anchor_agent))
        ctrl._on_snapshot_ready(copy.deepcopy(base))
        assert pos_calls == []

        mutated = copy.deepcopy(base)
        mutated.agents["antigravity"].quotas[0].remaining_percent = 12.0
        ctrl._on_snapshot_ready(mutated)
        assert pos_calls == ["antigravity"]
    finally:
        ctrl.shutdown()


def test_popover_antigravity_quota_and_local_token_usage_labels() -> None:
    """Antigravity card distinguishes Quota Remaining from Local Token Usage and renders '0 · unused'."""
    from PySide6.QtWidgets import QFrame, QLabel

    from agent_hud.ui.popover import _ElidedLabel

    _ensure_qapp()
    snap = create_demo_snapshot()
    snap.agents["antigravity"].model_families = [
        ModelFamilyUsage(
            family="Gemini",
            tokens=TokenBreakdown(input_tokens=1_200_000, output_tokens=300_000),
            models={"gemini-2.5-pro": TokenBreakdown(input_tokens=1_200_000, output_tokens=300_000)},
        ),
        ModelFamilyUsage(family="GPT", tokens=TokenBreakdown(), models={}),
        ModelFamilyUsage(family="Claude Code", tokens=TokenBreakdown(), models={}),
    ]

    pop = PopoverWindow(palette=LIGHT_PALETTE)
    try:
        pop.update_snapshot(snap)
        pop.set_active_agent("antigravity")
        ag_card = pop._cards["antigravity"]
        frames = [
            w for w in ag_card._extra_container.findChildren(QFrame) if w.parent() is ag_card._extra_container
        ]
        assert len(frames) >= 2
        quotas_texts = [lbl.text() for lbl in frames[0].findChildren(QLabel)]
        families_texts = [lbl.text() for lbl in frames[1].findChildren(QLabel)]

        assert "Quota Remaining" in quotas_texts
        assert "Local Token Usage (Gemini / GPT / Claude Code)" in families_texts
        assert all("Model Family Breakdown" not in t for t in families_texts)
        assert families_texts.count("0 · unused") == 2
        assert all("0 (0%)" not in t for t in families_texts)

        # _ElidedLabel strips dangling ':' before ellipsis when eliding model chip strings
        elided_lbl = _ElidedLabel("")
        elided_lbl.resize(130, 18)
        elided_lbl.set_full_text("gemini-2.5-pro: 1.50M, gemini-2.5-flash: 400K")
        txt = elided_lbl.text()
        assert not txt.endswith(":...")
        assert not txt.endswith(":…")
    finally:
        pop.close()




