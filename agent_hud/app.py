"""Main PySide6 application orchestration for Win Agent HUD."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import logging
from pathlib import Path
import sys
import time
from typing import Any

from PySide6.QtCore import QObject, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QCursor, QGuiApplication, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QVBoxLayout, QWidget

from agent_hud.config import (
    DOCK_AUTO_START,
    DOCK_CUSTOM_X,
    HudConfig,
    load_config,
    save_config,
)
from agent_hud.models import AgentSnapshot, AgentStatus, HudSnapshot, TokenBreakdown
from agent_hud.ui.bot_engine import BotMotion, paint_bot
from agent_hud.ui.bot_widget import TaskbarStripWidget
from agent_hud.ui.popover import PopoverWindow
from agent_hud.ui.settings_dialog import SettingsDialog
from agent_hud.ui.theme import (
    LIGHT_PALETTE,
    ThemePalette,
    create_demo_snapshot,
    resolve_theme,
)
from agent_hud.win32_taskbar import (
    DockRect,
    Win32TaskbarLocator,
    apply_taskbar_window_styles,
    enable_per_monitor_dpi_awareness,
    is_fullscreen_active,
    position_taskbar_window,
    read_system_uses_light_theme,
    reassert_topmost,
    set_autostart,
)

logger = logging.getLogger(__name__)


def _token_dict(tb: TokenBreakdown) -> dict[str, int]:
    return {
        "input_tokens": int(tb.input_tokens),
        "cached_tokens": int(tb.cached_tokens),
        "output_tokens": int(tb.output_tokens),
        "reasoning_tokens": int(tb.reasoning_tokens),
        "total_tokens": int(tb.total_tokens),
    }


def sanitize_snapshot_for_smoke(snapshot: HudSnapshot) -> dict[str, Any]:
    """Convert a ``HudSnapshot`` into a sanitized JSON-safe dict without secrets or chat text."""
    agents_out: dict[str, Any] = {}
    for agent_id, snap in snapshot.agents.items():
        families_out = []
        for fam in snap.model_families:
            families_out.append(
                {
                    "family": fam.family,
                    "tokens": _token_dict(fam.tokens),
                    "models": {m: _token_dict(tb) for m, tb in fam.models.items()},
                }
            )
        agents_out[agent_id] = {
            "agent_id": snap.agent_id,
            "display_name": snap.display_name,
            "status": snap.status.value,
            "is_running": bool(snap.is_running),
            "account_label": snap.account_label,
            "notice": snap.notice,
            "tokens_today": _token_dict(snap.tokens_today),
            "tokens_24h": _token_dict(snap.tokens_24h),
            "tokens_7d": _token_dict(snap.tokens_7d),
            "tokens_total": _token_dict(snap.tokens_total),
            "model_families": families_out,
            "quotas": [
                {
                    "label": q.label,
                    "used_percent": round(float(q.used_percent), 2),
                    "remaining_percent": round(float(q.remaining_percent), 2),
                    "reset_in_text": q.reset_in_text,
                }
                for q in snap.quotas
            ],
            "balances": [
                {
                    "currency": b.currency,
                    "amount": round(float(b.amount), 4),
                    "available": bool(b.available),
                    "label": b.label,
                }
                for b in snap.balances
            ],
            "tasks_count": len(snap.tasks),
            "tasks_meta": [
                {
                    "status": t.status.value,
                    "model": t.model,
                    "updated_at": round(float(t.updated_at), 3),
                }
                for t in snap.tasks[:10]
            ],
            "last_updated": round(float(snap.last_updated), 3),
        }
    return {
        "updated_at": round(float(snapshot.updated_at), 3),
        "agents": agents_out,
    }


def _render_hover_composite_pixmap(
    snapshot: HudSnapshot,
    light: bool,
    scale: float = 2.0,
) -> QPixmap:
    """Render a 3-row composite hovering ChatGPT, Antigravity, and DeepSeek in turn."""
    rows = [
        TaskbarStripWidget.render_preview_pixmap(
            snapshot,
            light=light,
            scale=scale,
            simulate_taskbar=True,
            hovered_agent=agent_id,
        )
        for agent_id in ("openai", "antigravity", "deepseek")
    ]
    gap = 6
    row_w = rows[0].width() / scale
    row_h = rows[0].height() / scale
    total_h = row_h * len(rows) + gap * (len(rows) - 1)

    composite = QPixmap(int(round(row_w * scale)), int(round(total_h * scale)))
    composite.setDevicePixelRatio(scale)
    composite.fill(Qt.GlobalColor.transparent)
    painter = QPainter(composite)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    for idx, row_pix in enumerate(rows):
        painter.drawPixmap(0, int(round(idx * (row_h + gap))), row_pix)
    painter.end()
    return composite


def render_screenshots(output_dir: Path, snapshot: HudSnapshot | None = None) -> list[Path]:
    """Render headless light/dark taskbar, hover composite, and popover PNGs into ``output_dir``."""
    output_dir.mkdir(parents=True, exist_ok=True)
    snap = snapshot or create_demo_snapshot()

    specs = [
        ("strip_light.png", TaskbarStripWidget.render_preview_pixmap(snap, light=True, scale=2.0, simulate_taskbar=True)),
        ("strip_dark.png", TaskbarStripWidget.render_preview_pixmap(snap, light=False, scale=2.0, simulate_taskbar=True)),
        ("strip_hover_light.png", _render_hover_composite_pixmap(snap, light=True, scale=2.0)),
        ("strip_hover_dark.png", _render_hover_composite_pixmap(snap, light=False, scale=2.0)),
        ("popover_light.png", PopoverWindow.render_preview_pixmap(snap, light=True, scale=2.0)),
        ("popover_dark.png", PopoverWindow.render_preview_pixmap(snap, light=False, scale=2.0)),
        (
            "popover_antigravity_light.png",
            PopoverWindow.render_preview_pixmap(snap, light=True, scale=2.0, active_agent="antigravity"),
        ),
        (
            "popover_deepseek_dark.png",
            PopoverWindow.render_preview_pixmap(snap, light=False, scale=2.0, active_agent="deepseek"),
        ),
    ]
    written: list[Path] = []
    for filename, pixmap in specs:
        out_path = output_dir / filename
        if not pixmap.save(str(out_path), "PNG"):
            raise RuntimeError(f"Failed to write screenshot PNG: {out_path}")
        written.append(out_path)
    return written


def compute_drag_origin_offset(current_dock: DockRect, current_config: HudConfig) -> int:
    """Compute the ``DOCK_CUSTOM_X`` logical ``x_offset`` matching ``current_dock.x`` with zero jump."""
    if current_dock.tray_rect is None:
        return int(current_config.x_offset)
    scale = max(0.5, float(current_dock.dpi_scale or 1.0))
    return int(round((current_dock.x - current_dock.tray_rect.left) / scale)) - 16


def compute_context_menu_pos(
    global_pos: QPoint,
    strip_top: int,
    menu_size: QSize,
    work_area: QRect,
) -> QPoint:
    """Position a context menu strictly above ``strip_top`` and clamped inside ``work_area``."""
    max_x = max(work_area.left() + 4, work_area.right() - menu_size.width() - 4)
    x = max(work_area.left() + 4, min(global_pos.x(), max_x))
    y = max(
        work_area.top() + 4,
        min(strip_top - menu_size.height() - 6, work_area.bottom() - menu_size.height() - 4),
    )
    return QPoint(x, y)


def _create_tray_icon(palette: ThemePalette = LIGHT_PALETTE) -> QIcon:
    """Create a crisp procedural tray icon without external image assets."""
    size = 64
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    motion = BotMotion("antigravity", seed=7)
    motion.set_status(AgentStatus.WORKING, 0.0)
    motion.step(0.5, (0.0, 0.0))
    paint_bot(
        painter,
        motion,
        pix.rect().adjusted(4, 4, -4, -4).toRectF(),
        palette=palette,
        draw_sign=False,
    )
    painter.end()
    return QIcon(pix)


def _create_aggregator(deepseek_api_key: str = ""):
    """Instantiate ``HudAggregator`` with optional DeepSeek API key override."""
    from agent_hud.adapters.aggregator import HudAggregator

    try:
        return HudAggregator(deepseek_api_key=deepseek_api_key)
    except TypeError:
        return HudAggregator()


def run_smoke_real(deepseek_api_key: str = "") -> dict[str, Any]:
    """Run a single live read-only adapter cycle and return sanitized JSON data."""
    cfg = load_config()
    key = deepseek_api_key or cfg.deepseek_api_key
    agg = _create_aggregator(key)
    snapshot = agg.collect()
    return sanitize_snapshot_for_smoke(snapshot)


class TaskbarStripWindow(QWidget):
    """Frameless, non-activating topmost tool window hosting ``TaskbarStripWidget``."""

    def __init__(self, strip_widget: TaskbarStripWidget, parent: QWidget | None = None) -> None:
        super().__init__(
            parent,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self.strip_widget = strip_widget
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(strip_widget)
        self.sync_size()

    def sync_size(self) -> None:
        self.setFixedSize(self.strip_widget.sizeHint())

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        apply_taskbar_window_styles(int(self.winId()))


class HudController(QObject):
    """Coordinates docking, theme tracking, flyout hover/click, tray icon, and polling."""

    _snapshot_ready = Signal(object)

    def __init__(self, demo_mode: bool = False, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._demo_mode = demo_mode
        self._config: HudConfig = load_config()
        self._palette: ThemePalette = self._resolve_current_palette()
        self._locator = Win32TaskbarLocator()
        self._aggregator = None if demo_mode else _create_aggregator(self._config.deepseek_api_key)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hud-poll")
        self._refresh_in_flight = False
        self._last_dock_rect: DockRect | None = None
        self._hidden_for_fullscreen = False
        self._drag_origin_offset: int | None = None
        self._modal_open = False
        self._menu_open = False

        # Hover & flyout state
        self._strip_hovered = False
        self._popover_hovered = False
        self._active_hover_agent: str | None = None
        self._was_mouse_down = False

        # Windows & widgets
        self._strip_widget = TaskbarStripWidget(
            palette=self._palette,
            show_compact_badge=self._config.show_compact_badge,
        )
        self._strip_window = TaskbarStripWindow(self._strip_widget)
        self._popover = PopoverWindow(palette=self._palette)

        # System tray
        self._tray = QSystemTrayIcon(_create_tray_icon(self._palette), self)
        self._tray.setToolTip("Win Agent HUD (Zero-token monitor)")
        self._tray.activated.connect(self._on_tray_activated)
        self._tray_menu = self._build_context_menu()
        self._tray.setContextMenu(self._tray_menu)

        # Wire signals
        self._snapshot_ready.connect(self._on_snapshot_ready, Qt.ConnectionType.QueuedConnection)
        self._strip_widget.clicked.connect(self._on_strip_clicked)
        self._strip_widget.hover_entered.connect(self._on_strip_hover_entered)
        self._strip_widget.hover_left.connect(self._on_strip_hover_left)
        self._strip_widget.drag_started.connect(self._on_drag_started)
        self._strip_widget.offset_dragged.connect(self._on_offset_dragged)
        self._strip_widget.offset_drag_finished.connect(self._on_offset_drag_finished)
        self._strip_widget.context_menu_requested.connect(self._show_context_menu)

        self._popover.hovered_changed.connect(self._on_popover_hovered_changed)
        self._popover.refresh_requested.connect(self.trigger_refresh)
        self._popover.settings_requested.connect(self.open_settings)
        self._popover.quit_requested.connect(self.quit_app)

        # Timers
        self._hover_open_timer = QTimer(self)
        self._hover_open_timer.setSingleShot(True)
        self._hover_open_timer.setInterval(140)
        self._hover_open_timer.timeout.connect(self._on_hover_open_timeout)

        self._hover_close_timer = QTimer(self)
        self._hover_close_timer.setSingleShot(True)
        self._hover_close_timer.setInterval(260)
        self._hover_close_timer.timeout.connect(self._maybe_close_popover)

        self._outside_click_timer = QTimer(self)
        self._outside_click_timer.setInterval(75)
        self._outside_click_timer.timeout.connect(self._poll_outside_click)

        self._dock_timer = QTimer(self)
        self._dock_timer.setInterval(500)
        self._dock_timer.timeout.connect(self._on_dock_tick)

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(self._config.refresh_interval_s * 1000)
        self._refresh_timer.timeout.connect(self.trigger_refresh)

        app = QGuiApplication.instance()
        if app is not None:
            app.screenAdded.connect(lambda _s: self._reposition_strip(force=True))
            app.screenRemoved.connect(lambda _s: self._reposition_strip(force=True))

    def start(self) -> None:
        """Show the taskbar strip, start polling & docking timers, and load initial data."""
        self._tray.show()
        self._strip_window.show()
        self._reposition_strip(force=True)
        self._dock_timer.start()
        if self._demo_mode:
            self._on_snapshot_ready(create_demo_snapshot())
        else:
            self.trigger_refresh()
            self._refresh_timer.start()

    def shutdown(self) -> None:
        """Stop timers and shut down background executor cleanly."""
        self._dock_timer.stop()
        self._refresh_timer.stop()
        self._outside_click_timer.stop()
        self._hover_open_timer.stop()
        self._hover_close_timer.stop()
        self._tray.hide()
        self._popover.close()
        self._strip_window.close()
        self._executor.shutdown(wait=False)

    def quit_app(self) -> None:
        self.shutdown()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    # ------------------------------------------------------------------
    # Telemetry refresh
    # ------------------------------------------------------------------

    def trigger_refresh(self) -> None:
        if self._demo_mode:
            self._on_snapshot_ready(create_demo_snapshot())
            return
        if self._refresh_in_flight or self._aggregator is None:
            return
        self._refresh_in_flight = True
        agg = self._aggregator

        def _worker() -> None:
            try:
                snap = agg.collect()
            except Exception as exc:
                logger.warning("Adapter collection failed: %s", exc)
                snap = HudSnapshot(updated_at=time.time())
            self._snapshot_ready.emit(snap)

        self._executor.submit(_worker)

    def _on_snapshot_ready(self, snapshot: HudSnapshot) -> None:
        self._refresh_in_flight = False
        self._strip_widget.update_snapshot(snapshot)
        changed_layout = self._popover.update_snapshot(snapshot)
        if self._popover.isVisible() and changed_layout:
            self._position_popover(anchor_agent=self._popover.active_agent)

    # ------------------------------------------------------------------
    # Theme & Docking
    # ------------------------------------------------------------------

    def _resolve_current_palette(self) -> ThemePalette:
        sys_light = read_system_uses_light_theme(default=True)
        return resolve_theme(self._config.theme, system_is_light=sys_light)

    def _sync_theme_if_needed(self) -> None:
        new_pal = self._resolve_current_palette()
        if new_pal.name != self._palette.name:
            self._palette = new_pal
            self._strip_widget.set_theme(new_pal)
            self._popover.set_theme(new_pal)
            self._tray.setIcon(_create_tray_icon(new_pal))

    def _on_dock_tick(self) -> None:
        self._sync_theme_if_needed()
        if self._menu_open or self._modal_open:
            return

        ignore = {int(self._strip_window.winId())}
        if self._popover.isVisible():
            ignore.add(int(self._popover.winId()))

        if is_fullscreen_active(ignore_hwnds=ignore):
            if not self._hidden_for_fullscreen:
                self._hidden_for_fullscreen = True
                self._close_popover()
                self._strip_window.hide()
            return

        if self._hidden_for_fullscreen:
            self._hidden_for_fullscreen = False
            self._strip_window.show()
            self._reposition_strip(force=True)
            return

        self._reposition_strip(force=False)

    def _reposition_strip(self, force: bool = False) -> None:
        self._strip_window.sync_size()
        strip_w = self._strip_widget.strip_width
        strip_h = self._strip_widget.STRIP_HEIGHT

        dock = self._locator.get_dock_rect(
            strip_width=strip_w,
            strip_height=strip_h,
            user_offset_x=self._config.x_offset,
            dock_mode=self._config.dock_position,
        )

        hwnd = int(self._strip_window.winId())
        changed = (
            force
            or self._last_dock_rect is None
            or dock.x != self._last_dock_rect.x
            or dock.y != self._last_dock_rect.y
            or dock.width != self._last_dock_rect.width
            or dock.height != self._last_dock_rect.height
        )
        self._last_dock_rect = dock

        if changed:
            if sys.platform == "win32":
                position_taskbar_window(hwnd, dock, show=False)
            else:
                self._strip_window.move(dock.logical_x, dock.logical_y)
            if self._popover.isVisible():
                self._position_popover(anchor_agent=self._popover.active_agent)
        elif not (self._menu_open or self._modal_open):
            reassert_topmost(hwnd)
            if self._popover.isVisible():
                reassert_topmost(int(self._popover.winId()))

    # ------------------------------------------------------------------
    # Popover flyout & hover / outside-click handling
    # ------------------------------------------------------------------

    def _position_popover(self, anchor_agent: str | None = None) -> None:
        target_agent = anchor_agent if anchor_agent is not None else self._popover.active_agent
        strip_top_left = self._strip_window.mapToGlobal(QPoint(0, 0))
        if (
            strip_top_left == QPoint(0, 0)
            and self._last_dock_rect is not None
            and (self._last_dock_rect.logical_x != 0 or self._last_dock_rect.logical_y != 0)
        ):
            strip_top_left = QPoint(
                self._last_dock_rect.logical_x,
                self._last_dock_rect.logical_y,
            )
        slots = self._strip_widget.slot_rects()
        if target_agent is not None and target_agent in slots:
            slot = slots[target_agent].toRect()
            slot_offset = self._strip_widget.mapTo(self._strip_window, slot.topLeft())
            anchor_rect = QRect(
                strip_top_left.x() + slot_offset.x(),
                strip_top_left.y(),
                slot.width(),
                self._strip_window.height(),
            )
        else:
            anchor_rect = QRect(strip_top_left, self._strip_window.size())
        screen = (
            QGuiApplication.screenAt(anchor_rect.center())
            or self._strip_window.screen()
            or QGuiApplication.primaryScreen()
        )
        work_area = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1040)
        self._popover.position_above(anchor_rect, work_area)

    def _on_hover_open_timeout(self) -> None:
        self._open_popover(self._active_hover_agent)

    def _open_popover(self, agent_id: str | None = None) -> None:
        if self._hidden_for_fullscreen or self._modal_open:
            return
        self._hover_close_timer.stop()
        self._popover.set_active_agent(agent_id)
        self._position_popover(anchor_agent=agent_id)
        if not self._popover.isVisible():
            self._popover.show()
            apply_taskbar_window_styles(int(self._popover.winId()))
        else:
            reassert_topmost(int(self._popover.winId()))
        self._strip_widget.set_popover_open(True)
        self._was_mouse_down = self._is_any_mouse_button_down()
        if not self._outside_click_timer.isActive():
            self._outside_click_timer.start()

    def _close_popover(self) -> None:
        self._hover_open_timer.stop()
        self._hover_close_timer.stop()
        self._outside_click_timer.stop()
        if self._popover.isVisible():
            self._popover.hide()
        self._strip_widget.set_popover_open(False)

    def _on_strip_clicked(self, agent_id: str) -> None:
        self._hover_open_timer.stop()
        if self._popover.isVisible() and self._popover.active_agent == agent_id:
            self._close_popover()
        else:
            self._open_popover(agent_id)

    def _on_strip_hover_entered(self, agent_id: str) -> None:
        self._strip_hovered = True
        self._active_hover_agent = agent_id
        self._hover_close_timer.stop()
        if self._popover.isVisible():
            self._popover.set_active_agent(agent_id)
            self._position_popover(anchor_agent=agent_id)
        elif not self._hover_open_timer.isActive():
            self._hover_open_timer.start()

    def _on_strip_hover_left(self) -> None:
        self._strip_hovered = False
        self._active_hover_agent = None
        self._hover_open_timer.stop()
        if self._popover.isVisible() and not self._popover_hovered:
            self._hover_close_timer.start()

    def _on_popover_hovered_changed(self, hovered: bool) -> None:
        self._popover_hovered = hovered
        if hovered:
            self._hover_close_timer.stop()
        elif not self._strip_hovered and self._popover.isVisible():
            self._hover_close_timer.start()

    def _is_cursor_near_hud(self) -> bool:
        pos = QCursor.pos()
        strip_geo = QRect(
            self._strip_window.mapToGlobal(QPoint(0, 0)),
            self._strip_window.size(),
        ).adjusted(-6, -12, 6, 6)
        if strip_geo.contains(pos):
            return True
        if self._popover.isVisible():
            pop_geo = QRect(
                self._popover.mapToGlobal(QPoint(0, 0)),
                self._popover.size(),
            ).adjusted(-4, -4, 4, 12)
            if pop_geo.contains(pos):
                return True
        return False

    def _maybe_close_popover(self) -> None:
        if self._modal_open or self._menu_open:
            return
        if self._strip_hovered or self._popover_hovered or self._is_cursor_near_hud():
            return
        self._close_popover()

    @staticmethod
    def _is_any_mouse_button_down() -> bool:
        if sys.platform != "win32":
            return False
        try:
            from agent_hud.win32_taskbar import _get_win32_libs

            user32, _, _ = _get_win32_libs()
            # VK_LBUTTON = 0x01, VK_RBUTTON = 0x02
            return bool(
                (user32.GetAsyncKeyState(0x01) & 0x8000)
                or (user32.GetAsyncKeyState(0x02) & 0x8000)
            )
        except Exception:
            return False

    def _poll_outside_click(self) -> None:
        if not self._popover.isVisible():
            self._outside_click_timer.stop()
            return
        if self._modal_open or self._menu_open:
            return
        down = self._is_any_mouse_button_down()
        if down and not self._was_mouse_down:
            if not self._is_cursor_near_hud():
                self._close_popover()
        self._was_mouse_down = down

    # ------------------------------------------------------------------
    # Grip Drag / Shift+Drag offset & Settings / Tray menu
    # ------------------------------------------------------------------

    def _current_dock_rect(self) -> DockRect:
        if self._last_dock_rect is not None:
            return self._last_dock_rect
        return self._locator.get_dock_rect(
            strip_width=self._strip_widget.strip_width,
            strip_height=self._strip_widget.STRIP_HEIGHT,
            user_offset_x=self._config.x_offset,
            dock_mode=self._config.dock_position,
        )

    def _on_drag_started(self) -> None:
        self._close_popover()
        dock = self._current_dock_rect()
        origin = compute_drag_origin_offset(dock, self._config)
        self._drag_origin_offset = origin
        self._config = replace(self._config, dock_position=DOCK_CUSTOM_X, x_offset=origin)

    def _on_offset_dragged(self, delta: int) -> None:
        if self._drag_origin_offset is None:
            self._on_drag_started()
        assert self._drag_origin_offset is not None
        new_offset = max(-4000, min(4000, self._drag_origin_offset + delta))
        self._config = replace(self._config, dock_position=DOCK_CUSTOM_X, x_offset=new_offset)
        self._reposition_strip(force=True)

    def _on_offset_drag_finished(self, delta: int) -> None:
        base = (
            self._drag_origin_offset
            if self._drag_origin_offset is not None
            else compute_drag_origin_offset(self._current_dock_rect(), self._config)
        )
        self._drag_origin_offset = None
        new_offset = max(-4000, min(4000, base + delta))
        self._config = replace(
            self._config, dock_position=DOCK_CUSTOM_X, x_offset=new_offset
        ).normalized()
        self._reposition_strip(force=True)
        if self._last_dock_rect is not None and self._last_dock_rect.tray_rect is not None:
            clamped_offset = compute_drag_origin_offset(self._last_dock_rect, self._config)
            self._config = replace(self._config, x_offset=clamped_offset).normalized()
        save_config(self._config)

    def _build_context_menu(self) -> QMenu:
        menu = QMenu()
        act_toggle = QAction("Show / Hide Details", menu)
        act_toggle.triggered.connect(
            lambda: self._close_popover() if self._popover.isVisible() else self._open_popover()
        )
        menu.addAction(act_toggle)

        act_refresh = QAction("Refresh Now", menu)
        act_refresh.triggered.connect(self.trigger_refresh)
        menu.addAction(act_refresh)

        act_settings = QAction("Settings...", menu)
        act_settings.triggered.connect(self.open_settings)
        menu.addAction(act_settings)

        act_reset_x = QAction("Reset Position", menu)
        act_reset_x.triggered.connect(self._reset_offset)
        menu.addAction(act_reset_x)

        menu.addSeparator()

        act_quit = QAction("Quit", menu)
        act_quit.triggered.connect(self.quit_app)
        menu.addAction(act_quit)
        return menu

    def _show_context_menu(self, global_pos: QPoint) -> None:
        self._close_popover()
        strip_top = self._strip_window.mapToGlobal(QPoint(0, 0)).y()
        if (
            strip_top == 0
            and self._last_dock_rect is not None
            and self._last_dock_rect.logical_y != 0
        ):
            strip_top = self._last_dock_rect.logical_y
        screen = (
            QGuiApplication.screenAt(global_pos)
            or self._strip_window.screen()
            or QGuiApplication.primaryScreen()
        )
        work_area = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1040)
        popup_pos = compute_context_menu_pos(
            global_pos,
            strip_top=strip_top,
            menu_size=self._tray_menu.sizeHint(),
            work_area=work_area,
        )
        self._menu_open = True
        try:
            self._tray_menu.exec(popup_pos)
        finally:
            self._menu_open = False

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            if self._popover.isVisible():
                self._close_popover()
            else:
                self._open_popover()

    def _reset_offset(self) -> None:
        self._config = replace(
            self._config, dock_position=DOCK_AUTO_START, x_offset=0
        ).normalized()
        save_config(self._config)
        self._reposition_strip(force=True)

    def open_settings(self) -> None:
        if self._modal_open:
            return
        self._close_popover()
        self._modal_open = True
        try:
            dlg = SettingsDialog(self._config, palette=self._palette)
            dlg.config_saved.connect(self._apply_new_config)
            dlg.exec()
        finally:
            self._modal_open = False

    def _apply_new_config(self, new_cfg: HudConfig) -> None:
        old_key = self._config.deepseek_api_key
        old_autostart = self._config.auto_start
        self._config = new_cfg.normalized()
        save_config(self._config)

        if self._config.auto_start != old_autostart:
            set_autostart(self._config.auto_start)

        self._strip_widget.set_compact_badge(self._config.show_compact_badge)
        self._refresh_timer.setInterval(self._config.refresh_interval_s * 1000)
        self._sync_theme_if_needed()
        self._reposition_strip(force=True)

        if not self._demo_mode and (self._config.deepseek_api_key != old_key or self._aggregator is None):
            self._aggregator = _create_aggregator(self._config.deepseek_api_key)
        self.trigger_refresh()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="win-agent-hud",
        description="Strictly read-only Windows 11 taskbar HUD for local AI coding agents.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run the taskbar HUD with realistic sample telemetry data.",
    )
    parser.add_argument(
        "--screenshot",
        metavar="OUTPUT_DIR",
        help="Render headless light/dark taskbar and popover PNG previews into OUTPUT_DIR and exit 0.",
    )
    parser.add_argument(
        "--smoke-real",
        action="store_true",
        help="Run one live read-only adapter cycle, print sanitized JSON summary, and exit 0.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for Win Agent HUD."""
    enable_per_monitor_dpi_awareness()
    args = parse_args(argv)

    if args.smoke_real:
        summary = run_smoke_real()
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)

    if args.screenshot:
        out_dir = Path(args.screenshot)
        paths = render_screenshots(out_dir)
        for p in paths:
            print(str(p))
        return 0

    controller = HudController(demo_mode=bool(args.demo))
    controller.start()
    return int(app.exec())
