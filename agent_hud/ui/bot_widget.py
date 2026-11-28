"""Compact Windows 11 taskbar strip widget displaying the 3 animated robot mascots."""

from __future__ import annotations

import math
import time
from typing import Sequence

from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QWidget

from agent_hud.models import AgentSnapshot, AgentStatus, HudSnapshot, QuotaWindow
from agent_hud.ui.bot_engine import BotMotion, paint_bot
from agent_hud.ui.theme import (
    FONT_FAMILIES,
    FONT_FAMILY,
    LIGHT_PALETTE,
    DARK_PALETTE,
    ThemePalette,
    create_demo_snapshot,
    ensure_fonts_loaded,
    format_tokens,
)

AGENT_ORDER: tuple[str, ...] = ("openai", "antigravity", "deepseek")


def _parse_rgba(color_str: str) -> QColor:
    """Parse ``rgba(r, g, b, a)`` or hex string into a ``QColor``."""
    s = color_str.strip()
    if s.startswith("rgba(") and s.endswith(")"):
        parts = [p.strip() for p in s[5:-1].split(",")]
        if len(parts) == 4:
            r, g, b = int(parts[0]), int(parts[1]), int(parts[2])
            a = float(parts[3])
            return QColor(r, g, b, int(round(max(0.0, min(1.0, a)) * 255)))
    return QColor(s)


def select_primary_quota(snap: AgentSnapshot | None) -> QuotaWindow | None:
    """Select the quota shown on the taskbar badge and ring."""
    if snap is None or not snap.quotas:
        return None
    if snap.agent_id == "openai":
        return next((q for q in snap.quotas if q.label in ("5h", "5h Window")), None)
    five_h_windows = [q for q in snap.quotas if "5h" in q.label.lower()]
    if five_h_windows:
        return min(five_h_windows, key=lambda q: q.remaining_percent)
    return snap.quotas[0]


def _compact_badge_text(snap: AgentSnapshot | None) -> str:
    """Compute a short 1-token status/quota micro-badge for the taskbar strip."""
    if snap is None:
        return "—"
    if snap.agent_id in ("openai", "antigravity"):
        q = select_primary_quota(snap)
        if q is not None:
            return f"{int(round(max(0.0, min(100.0, q.remaining_percent))))}%"
    if snap.agent_id == "deepseek":
        for bal in snap.balances:
            if bal.available:
                sym = "¥" if bal.currency.upper() == "CNY" else ("$" if bal.currency.upper() == "USD" else "")
                if bal.amount >= 100:
                    return f"{sym}{bal.amount:.0f}"
                return f"{sym}{bal.amount:.1f}"
    today_total = snap.tokens_today.total_tokens
    if today_total > 0:
        return format_tokens(today_total)
    if snap.status == AgentStatus.WORKING:
        return "LIVE"
    if snap.status == AgentStatus.OFFLINE:
        return "OFF"
    return "0"


class TaskbarStripWidget(QWidget):
    """Compact horizontal strip of 3 animated bots for the Windows 11 taskbar.

    Signals:
        clicked(str): Emitted on left click with the clicked ``agent_id``.
        hover_entered(str): Emitted when mouse enters an agent slot.
        hover_left(): Emitted when the cursor leaves the agent slots or strip.
        drag_started(): Emitted when dragging begins on the left grip (or Shift+Drag).
        offset_dragged(int): Emitted during drag with cumulative logical pixel deltaX.
        offset_drag_finished(int): Emitted when drag ends with total deltaX.
        context_menu_requested(QPoint): Emitted on right click with global screen coordinates.
    """

    clicked = Signal(str)
    hover_entered = Signal(str)
    hover_left = Signal()
    drag_started = Signal()
    offset_dragged = Signal(int)
    offset_drag_finished = Signal(int)
    context_menu_requested = Signal(QPoint)

    STRIP_HEIGHT = 38
    GRIP_WIDTH = 14

    def __init__(
        self,
        palette: ThemePalette = LIGHT_PALETTE,
        show_compact_badge: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        ensure_fonts_loaded()
        self._palette: ThemePalette = palette
        self._show_compact_badge: bool = show_compact_badge
        self._snapshot: HudSnapshot = HudSnapshot()
        self._motions: dict[str, BotMotion] = {
            agent_id: BotMotion(agent_id, seed=idx + 101)
            for idx, agent_id in enumerate(AGENT_ORDER)
        }
        self._hovered_agent: str | None = None
        self._grip_hovered: bool = False
        self._strip_hovered: bool = False
        self._cursor_pos: QPointF | None = None
        self._popover_open: bool = False

        # Grip drag (plain left-drag) / Shift+Drag state
        self._dragging: bool = False
        self._drag_start_global_x: int = 0
        self._drag_last_delta: int = 0

        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(self.STRIP_HEIGHT)
        self._sync_fixed_size()

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._on_tick)
        self._adjust_timer_cadence()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def strip_width(self) -> int:
        return self._compute_width()

    def sizeHint(self) -> QSize:
        return QSize(self._compute_width(), self.STRIP_HEIGHT)

    def set_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.update()

    def set_compact_badge(self, enabled: bool) -> None:
        if self._show_compact_badge == enabled:
            return
        self._show_compact_badge = enabled
        self._sync_fixed_size()
        self.update()

    def set_popover_open(self, is_open: bool) -> None:
        if self._popover_open != is_open:
            self._popover_open = is_open
            self.update()

    def update_snapshot(self, snapshot: HudSnapshot) -> None:
        self._snapshot = snapshot
        now = time.monotonic()
        for agent_id in AGENT_ORDER:
            snap = snapshot.agents.get(agent_id)
            status = snap.status if snap is not None else AgentStatus.OFFLINE
            self._motions[agent_id].set_status(status, now)
        self._adjust_timer_cadence()
        self.update()

    def grip_rect(self) -> QRectF:
        """Compute bounding rectangle for the left-edge embossed dotted drag grip."""
        pad_y = 3.0
        slot_h = float(self.height()) - 2.0 * pad_y
        return QRectF(5.0, pad_y, float(self.GRIP_WIDTH), slot_h)

    def slot_rects(self) -> dict[str, QRectF]:
        """Compute bounding rectangles for the 3 bot slots in local coordinates."""
        pad_y = 3.0
        gap = 4.0
        slot_w = self._slot_width()
        slot_h = float(self.height()) - 2.0 * pad_y
        rects: dict[str, QRectF] = {}
        x = self.grip_rect().right() + 3.0
        for agent_id in AGENT_ORDER:
            rects[agent_id] = QRectF(x, pad_y, slot_w, slot_h)
            x += slot_w + gap
        return rects

    # ------------------------------------------------------------------
    # Rendering & animation loop
    # ------------------------------------------------------------------

    def _slot_width(self) -> float:
        return 74.0 if self._show_compact_badge else 38.0

    def _compute_width(self) -> int:
        left_lead = 5.0 + float(self.GRIP_WIDTH) + 3.0
        right_pad = 6.0
        gap = 4.0
        n = len(AGENT_ORDER)
        return int(round(left_lead + n * self._slot_width() + (n - 1) * gap + right_pad))

    def _sync_fixed_size(self) -> None:
        self.setFixedSize(self._compute_width(), self.STRIP_HEIGHT)

    def _adjust_timer_cadence(self) -> None:
        if not self.isVisible():
            if self._timer.isActive():
                self._timer.stop()
            return
        active = self._strip_hovered or any(
            m.is_animating_actively() for m in self._motions.values()
        )
        if active:
            if self._timer.interval() != 16:
                self._timer.setInterval(16)
            if not self._timer.isActive():
                self._timer.start(16)
        elif self._timer.isActive():
            self._timer.stop()

    def _on_tick(self) -> None:
        now = time.monotonic()
        rects = self.slot_rects()
        for agent_id in AGENT_ORDER:
            motion = self._motions[agent_id]
            aim = self._aim_for_slot(rects[agent_id])
            motion.step(now, aim)
        self._adjust_timer_cadence()
        self.update()

    def _aim_for_slot(self, slot_rect: QRectF) -> tuple[float, float]:
        if not self._strip_hovered or self._cursor_pos is None:
            return (0.0, 0.0)
        bot_side = min(slot_rect.height(), 30.0)
        cx = slot_rect.left() + (bot_side / 2.0) + 2.0
        cy = slot_rect.center().y()
        dx = (self._cursor_pos.x() - cx) / 48.0
        dy = (self._cursor_pos.y() - cy) / 28.0
        return (max(-1.0, min(1.0, dx)), max(-1.0, min(1.0, dy)))

    def paintEvent(self, event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        self._paint_into(painter, QRectF(self.rect()))
        painter.end()

    def _paint_into(self, painter: QPainter, bounds: QRectF) -> None:
        pal = self._palette

        # Subtle frosted pill container (light & transparent by default; crisp highlight on hover/open)
        pill_rect = bounds.adjusted(1.0, 2.0, -1.0, -2.0)
        radius = pill_rect.height() / 2.0
        if self._popover_open:
            bg = _parse_rgba(pal.strip_active_bg)
            border = _parse_rgba(pal.strip_border)
        elif self._strip_hovered:
            bg = _parse_rgba(pal.strip_hover_bg)
            border = _parse_rgba(pal.strip_border)
        else:
            bg = _parse_rgba(pal.strip_hover_bg)
            bg.setAlpha(int(bg.alpha() * 0.35))
            border = _parse_rgba(pal.strip_border)
            border.setAlpha(int(border.alpha() * 0.45))

        painter.setBrush(bg)
        painter.setPen(QPen(border, 1.0))
        painter.drawRoundedRect(pill_rect, radius, radius)

        self._paint_grip(painter, pill_rect)

        rects = self.slot_rects()
        for agent_id in AGENT_ORDER:
            slot = rects[agent_id]
            self._paint_slot(painter, agent_id, slot)

    def _paint_grip(self, painter: QPainter, pill_rect: QRectF) -> None:
        """Paint Windows Language Bar-style embossed dotted drag handle and divider."""
        pal = self._palette
        grip = self.grip_rect()
        active = self._grip_hovered or self._dragging

        painter.save()
        if active:
            hover_bg = _parse_rgba(pal.strip_slot_hover_bg)
            painter.setBrush(hover_bg)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(grip.adjusted(0.5, 1.0, -0.5, -1.0), 7.0, 7.0)

        # 6 embossed circular dots (2.0px diameter, 3.8px spacing) centered vertically
        cx = grip.center().x()
        cy = grip.center().y()
        dot_d = 2.0
        dot_r = dot_d / 2.0
        spacing = 3.8
        if pal.is_light:
            bevel = QColor(255, 255, 255, 220 if active else 180)
            core = QColor(22, 36, 46, 155 if active else 96)
        else:
            bevel = QColor(0, 0, 0, 165)
            core = QColor(210, 220, 232, 175 if active else 108)

        painter.setPen(Qt.PenStyle.NoPen)
        for i in range(6):
            dy = cy + (i - 2.5) * spacing
            painter.setBrush(bevel)
            painter.drawEllipse(QPointF(cx + 0.5, dy + 0.6), dot_r, dot_r)
            painter.setBrush(core)
            painter.drawEllipse(QPointF(cx, dy), dot_r, dot_r)

        # Subtle vertical hairline divider separating drag handle from agent slots
        div_x = grip.right() + 1.5
        div_color = QColor(20, 34, 42, 30) if pal.is_light else QColor(255, 255, 255, 34)
        painter.setPen(QPen(div_color, 1.0))
        painter.drawLine(QPointF(div_x, pill_rect.top() + 6.0), QPointF(div_x, pill_rect.bottom() - 6.0))
        painter.restore()

    def _paint_slot(self, painter: QPainter, agent_id: str, slot: QRectF) -> None:
        pal = self._palette
        snap = self._snapshot.agents.get(agent_id)
        status = snap.status if snap is not None else AgentStatus.OFFLINE
        motion = self._motions[agent_id]

        # Subtle individual slot hover backing
        if self._hovered_agent == agent_id:
            painter.save()
            painter.setBrush(_parse_rgba(pal.strip_slot_hover_bg))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(slot, 10.0, 10.0)
            painter.restore()

        # Bot canvas on left of slot (or centered if no compact badge)
        bot_side = min(slot.height(), 30.0)
        if self._show_compact_badge:
            bot_x = slot.left() + 3.0
        else:
            bot_x = slot.center().x() - bot_side / 2.0
        bot_rect = QRectF(bot_x, slot.center().y() - bot_side / 2.0, bot_side, bot_side)

        # Optional subtle quota ring around bot when quota window exists
        primary_quota = select_primary_quota(snap)
        if primary_quota is not None:
            rem = max(0.0, min(100.0, primary_quota.remaining_percent))
            ring_rect = bot_rect.adjusted(-1.0, -1.0, 1.0, 1.0)
            painter.save()
            track_pen = QPen(_parse_rgba(pal.bot_ring_track), 1.6)
            track_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(track_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(ring_rect)

            arc_color = QColor(pal.status_color(status))
            arc_pen = QPen(arc_color, 1.8)
            arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(arc_pen)
            span = int(round(-360.0 * (rem / 100.0) * 16.0))
            painter.drawArc(ring_rect, 90 * 16, span)
            painter.restore()

        # Draw official resting logo or hovered morphed bot with clean ring padding
        show_sign = motion.morph > 0.0 and motion.sign in ("question", "z")
        paint_bot(
            painter,
            motion,
            bot_rect.adjusted(1.0, 1.0, -1.0, -1.0),
            palette=pal,
            draw_sign=show_sign,
        )

        # Crisp status indicator dot at bottom-right of bot
        dot_d = 6.5
        dot_rect = QRectF(
            bot_rect.right() - dot_d + 0.5,
            bot_rect.bottom() - dot_d + 0.5,
            dot_d,
            dot_d,
        )
        painter.save()
        dot_ring = QColor("#ffffff" if pal.is_light else "#181b20")
        painter.setBrush(QColor(pal.status_color(status)))
        painter.setPen(QPen(dot_ring, 1.3))
        painter.drawEllipse(dot_rect)
        painter.restore()

        # Compact micro-badge (e.g. "72%", "1.1M", "¥48.6")
        if self._show_compact_badge:
            badge_text = _compact_badge_text(snap)
            badge_x = bot_rect.right() + 4.0
            badge_w = max(26.0, slot.right() - badge_x - 2.0)
            badge_h = 16.0
            badge_rect = QRectF(
                badge_x,
                slot.center().y() - badge_h / 2.0,
                badge_w,
                badge_h,
            )
            painter.save()
            font = painter.font()
            font.setFamilies(list(FONT_FAMILIES))
            font.setPixelSize(9)
            font.setWeight(font.Weight.DemiBold)
            painter.setFont(font)

            painter.setBrush(_parse_rgba(pal.strip_badge_bg))
            painter.setPen(QPen(_parse_rgba(pal.strip_badge_border), 0.8))
            painter.drawRoundedRect(badge_rect, 6.0, 6.0)

            painter.setPen(QColor(pal.strip_badge_text))
            painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text)
            painter.restore()

    # ------------------------------------------------------------------
    # Mouse interaction (grip drag, hover gaze, click, right-click)
    # ------------------------------------------------------------------

    def _hit_test_grip(self, pos: QPointF) -> bool:
        return self.grip_rect().contains(pos)

    def _hit_test_agent(self, pos: QPointF) -> str | None:
        for agent_id, rect in self.slot_rects().items():
            if rect.contains(pos):
                return agent_id
        return None

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        if self._dragging:
            delta = int(round(event.globalPosition().x())) - self._drag_start_global_x
            if delta != self._drag_last_delta:
                self._drag_last_delta = delta
                self.offset_dragged.emit(delta)
            event.accept()
            return

        pos = event.position()
        self._cursor_pos = pos
        now = time.monotonic()

        if self._hit_test_grip(pos):
            had_agent_hover = self._strip_hovered or (self._hovered_agent is not None)
            self._grip_hovered = True
            self._strip_hovered = False
            if self._hovered_agent is not None:
                self._hovered_agent = None
                for motion in self._motions.values():
                    motion.set_hovered(False, now)
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            if had_agent_hover:
                self.hover_left.emit()
            self._adjust_timer_cadence()
            self.update()
            super().mouseMoveEvent(event)
            return

        self._grip_hovered = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        hit = self._hit_test_agent(pos)
        was_strip_hovered = self._strip_hovered
        self._strip_hovered = hit is not None

        if hit != self._hovered_agent:
            self._hovered_agent = hit
            for agent_id in AGENT_ORDER:
                aim_x = self._aim_for_slot(self.slot_rects()[agent_id])[0]
                self._motions[agent_id].set_hovered(agent_id == hit, now, aim_x=aim_x)
            if hit is not None:
                self.hover_entered.emit(hit)
            elif was_strip_hovered:
                self.hover_left.emit()
        elif hit is not None and not was_strip_hovered:
            self.hover_entered.emit(hit)

        self._adjust_timer_cadence()
        self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        had_agent_hover = self._strip_hovered or (self._hovered_agent is not None)
        self._grip_hovered = False
        self._strip_hovered = False
        self._hovered_agent = None
        self._cursor_pos = None
        now = time.monotonic()
        for motion in self._motions.values():
            motion.set_hovered(False, now)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._adjust_timer_cadence()
        self.update()
        if had_agent_hover:
            self.hover_left.emit()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            in_grip = self._hit_test_grip(pos)
            shift_held = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            if in_grip or shift_held:
                self._dragging = True
                self._drag_start_global_x = int(round(event.globalPosition().x()))
                self._drag_last_delta = 0
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                self.drag_started.emit()
                event.accept()
                return
            hit = self._hit_test_agent(pos)
            if hit is not None:
                self.clicked.emit(hit)
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton:
            self.context_menu_requested.emit(event.globalPosition().toPoint())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            delta = int(round(event.globalPosition().x())) - self._drag_start_global_x
            self._dragging = False
            in_grip = self._hit_test_grip(event.position())
            self.setCursor(
                Qt.CursorShape.OpenHandCursor if in_grip else Qt.CursorShape.PointingHandCursor
            )
            self.offset_drag_finished.emit(delta)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self._adjust_timer_cadence()

    def hideEvent(self, event) -> None:  # type: ignore[override]
        super().hideEvent(event)
        self._adjust_timer_cadence()

    # ------------------------------------------------------------------
    # Headless preview / screenshot rendering
    # ------------------------------------------------------------------

    @classmethod
    def render_preview_pixmap(
        cls,
        snapshot: HudSnapshot | None = None,
        light: bool = True,
        scale: float = 2.0,
        simulate_taskbar: bool = True,
        show_compact_badge: bool = True,
        hovered_agent: str | None = None,
    ) -> QPixmap:
        """Render a crisp HiDPI preview pixmap of the taskbar strip for ``--screenshot``."""
        palette = LIGHT_PALETTE if light else DARK_PALETTE
        snap = snapshot or create_demo_snapshot()
        widget = cls(palette=palette, show_compact_badge=show_compact_badge)
        widget._timer.stop()
        widget.update_snapshot(snap)
        if hovered_agent in AGENT_ORDER:
            widget._strip_hovered = True
            widget._hovered_agent = hovered_agent
            m = widget._motions[hovered_agent]
            m.set_hovered(True, 0.0, aim_x=0.25)
            for step_idx in range(25):
                m.step(step_idx * 0.02, (0.25, -0.10))
        else:
            for agent_id in AGENT_ORDER:
                widget._motions[agent_id].step(0.0, (0.0, 0.0))

        strip_w = widget.width()
        strip_h = widget.height()

        if not simulate_taskbar:
            pix = QPixmap(int(round(strip_w * scale)), int(round(strip_h * scale)))
            pix.setDevicePixelRatio(scale)
            pix.fill(Qt.GlobalColor.transparent)
            p = QPainter(pix)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            widget._paint_into(p, QRectF(0, 0, strip_w, strip_h))
            p.end()
            return pix

        # Simulated Windows 11 taskbar strip (light-mint frosted or dark mica) with Start button on right
        bar_w = strip_w + 180
        bar_h = 48
        pix = QPixmap(int(round(bar_w * scale)), int(round(bar_h * scale)))
        pix.setDevicePixelRatio(scale)
        pix.fill(Qt.GlobalColor.transparent)

        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        grad = QLinearGradient(0, 0, bar_w, 0)
        if light:
            grad.setColorAt(0.0, QColor("#d4ede5"))
            grad.setColorAt(0.5, QColor("#e2f3ed"))
            grad.setColorAt(1.0, QColor("#d7eee7"))
        else:
            grad.setColorAt(0.0, QColor("#1b1f26"))
            grad.setColorAt(0.5, QColor("#20252d"))
            grad.setColorAt(1.0, QColor("#1b1f26"))
        p.fillRect(QRectF(0, 0, bar_w, bar_h), grad)

        # Top hairline
        p.setPen(QPen(QColor(255, 255, 255, 165) if light else QColor(255, 255, 255, 28), 1.0))
        p.drawLine(0, 0, bar_w, 0)

        # Draw HUD strip 8px to the left of simulated Start button
        start_x = strip_w + 26
        strip_x = start_x - 8 - strip_w
        strip_y = (bar_h - strip_h) / 2.0
        p.save()
        p.translate(strip_x, strip_y)
        widget._paint_into(p, QRectF(0, 0, strip_w, strip_h))
        p.restore()

        # Draw simulated Windows 11 Start button (4 blue panes)
        win_size = 20.0
        win_x = start_x + 6.0
        win_y = (bar_h - win_size) / 2.0
        pane = (win_size - 2.0) / 2.0
        c_tl = QColor("#29b6f6") if light else QColor("#4fc3f7")
        c_tr = QColor("#1e88e5") if light else QColor("#29b6f6")
        c_bl = QColor("#039be5") if light else QColor("#29b6f6")
        c_br = QColor("#0277bd") if light else QColor("#0288d1")
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c_tl)
        p.drawRoundedRect(QRectF(win_x, win_y, pane, pane), 1.5, 1.5)
        p.setBrush(c_tr)
        p.drawRoundedRect(QRectF(win_x + pane + 2.0, win_y, pane, pane), 1.5, 1.5)
        p.setBrush(c_bl)
        p.drawRoundedRect(QRectF(win_x, win_y + pane + 2.0, pane, pane), 1.5, 1.5)
        p.setBrush(c_br)
        p.drawRoundedRect(QRectF(win_x + pane + 2.0, win_y + pane + 2.0, pane, pane), 1.5, 1.5)

        # Subtle simulated Win11 Search pill next to Start
        search_rect = QRectF(win_x + win_size + 14.0, (bar_h - 28.0) / 2.0, 96.0, 28.0)
        p.setBrush(QColor(255, 255, 255, 165) if light else QColor(255, 255, 255, 24))
        p.setPen(QPen(QColor(20, 34, 42, 24) if light else QColor(255, 255, 255, 30), 1.0))
        p.drawRoundedRect(search_rect, 14.0, 14.0)
        p.setPen(QColor("#4b5563" if light else "#cbd5e1"))
        f = p.font()
        f.setFamilies(list(FONT_FAMILIES))
        f.setPixelSize(11)
        p.setFont(f)
        p.drawText(search_rect.adjusted(12, 0, 0, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, "Search")

        p.end()
        return pix
