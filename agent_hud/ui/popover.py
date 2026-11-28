"""Upward flyout popover window for Win Agent HUD (strictly read-only)."""

from __future__ import annotations

import time
from typing import Iterable

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QMouseEvent, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from agent_hud.models import (
    AgentSnapshot,
    AgentStatus,
    BalanceInfo,
    HudSnapshot,
    ModelFamilyUsage,
    QuotaWindow,
    TaskItem,
    TokenBreakdown,
)
from agent_hud.ui.bot_engine import BotMotion, paint_bot
from agent_hud.ui.theme import (
    DARK_PALETTE,
    FONT_FAMILY,
    LIGHT_PALETTE,
    ThemePalette,
    create_demo_snapshot,
    ensure_fonts_loaded,
    format_relative_time,
    format_tokens,
    status_label,
)

AGENT_ORDER: tuple[str, ...] = ("openai", "antigravity", "deepseek")
ANTIGRAVITY_FAMILIES: tuple[str, ...] = ("Gemini", "GPT", "Claude Code")


class _MiniBotAvatar(QWidget):
    """Official logo avatar that morphs into an interactive animated bot on hover."""

    def __init__(self, agent_id: str, palette: ThemePalette, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._agent_id = agent_id
        self._palette = palette
        self._motion = BotMotion(agent_id, seed=42)
        self._aim: tuple[float, float] = (0.0, 0.0)
        self.setFixedSize(30, 30)
        self.setMouseTracking(True)

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._on_tick)

    def set_state(self, status: AgentStatus, palette: ThemePalette) -> None:
        self._palette = palette
        self._motion.set_status(status, time.monotonic())
        self.update()

    def _aim_from_pos(self, pos: QPointF) -> tuple[float, float]:
        hw = max(1.0, self.width() / 2.0)
        hh = max(1.0, self.height() / 2.0)
        dx = max(-1.0, min(1.0, (pos.x() - hw) / hw))
        dy = max(-1.0, min(1.0, (pos.y() - hh) / hh))
        return (dx, dy)

    def _on_tick(self) -> None:
        self._motion.step(time.monotonic(), self._aim)
        self.update()
        if not self._motion.is_animating_actively():
            self._timer.stop()

    def enterEvent(self, event) -> None:  # type: ignore[override]
        pos = event.position() if hasattr(event, "position") else QPointF(self.width() / 2.0, self.height() / 2.0)
        self._aim = self._aim_from_pos(pos)
        self._motion.set_hovered(True, time.monotonic(), aim_x=self._aim[0])
        if not self._timer.isActive():
            self._timer.start()
        super().enterEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        self._aim = self._aim_from_pos(event.position())
        if not self._motion.hovered:
            self._motion.set_hovered(True, time.monotonic(), aim_x=self._aim[0])
        if not self._timer.isActive():
            self._timer.start()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        self._aim = (0.0, 0.0)
        self._motion.set_hovered(False, time.monotonic())
        if self._motion.is_animating_actively() and not self._timer.isActive():
            self._timer.start()
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:  # type: ignore[override]
        self._timer.stop()
        if self._motion.hovered:
            self._aim = (0.0, 0.0)
            self._motion.set_hovered(False, time.monotonic())
        super().hideEvent(event)

    def paintEvent(self, event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        paint_bot(
            painter,
            self._motion,
            QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0),
            palette=self._palette,
            draw_sign=False,
        )
        painter.end()


class _SegmentedFamilyBar(QWidget):
    """Horizontal stacked proportional bar for Antigravity model families."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._segments: list[tuple[str, int, QColor]] = []
        self._track_color = QColor("#e5ece9")
        self.setFixedHeight(8)

    def set_segments(self, segments: list[tuple[str, int, QColor]], track_color: str) -> None:
        self._segments = segments
        self._track_color = QColor(track_color)
        self.update()

    def paintEvent(self, event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(0.0, 0.0, float(self.width()), float(self.height()))
        clip = QPainterPath()
        clip.addRoundedRect(rect, 4.0, 4.0)
        painter.setClipPath(clip)
        painter.fillRect(rect, self._track_color)

        total = sum(max(0, val) for _, val, _ in self._segments)
        if total > 0:
            x = 0.0
            w_total = float(self.width())
            for idx, (_, val, color) in enumerate(self._segments):
                if val <= 0:
                    continue
                seg_w = (w_total - x) if idx == len(self._segments) - 1 else max(3.0, w_total * (val / total))
                painter.fillRect(QRectF(x, 0.0, seg_w, rect.height()), color)
                x += seg_w
        painter.end()


class _ElidedLabel(QLabel):
    """Single-line QLabel that cleanly elides long English/Chinese task titles."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._full_text = text
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def full_text(self) -> str:
        return self._full_text

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        self.setToolTip(text)
        self._update_elision()

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._update_elision()

    def _update_elision(self) -> None:
        metrics = QFontMetrics(self.font())
        avail = max(40, self.width() - 2)
        elided = metrics.elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail)
        if elided != self._full_text:
            for suffix in ("...", "…"):
                if elided.endswith(suffix) and len(elided) > len(suffix):
                    prefix = elided[: -len(suffix)].rstrip(" :·,-")
                    if prefix:
                        elided = prefix + suffix
                    break
        self.setText(elided)


class _AgentCard(QFrame):
    """Dedicated monitoring card for one local agent."""

    def __init__(self, agent_id: str, palette: ThemePalette, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.agent_id = agent_id
        self._palette = palette
        self._last_extras_sig: tuple | None = None
        self._applied_palette_name: str | None = None
        self._last_running_state: bool | None = None
        self._last_status_state: AgentStatus | None = None
        self._last_avatar_state: tuple[AgentStatus, str] | None = None
        self.setObjectName(f"AgentCard_{agent_id}")

        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(12, 10, 12, 10)
        self._root.setSpacing(7)

        # Header row: avatar + name/account + running pill + status pill
        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        self._avatar = _MiniBotAvatar(agent_id, palette, self)
        hdr.addWidget(self._avatar, 0, Qt.AlignmentFlag.AlignVCenter)

        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        self._name_lbl = QLabel(self)
        self._sub_lbl = _ElidedLabel("", self)
        title_col.addWidget(self._name_lbl)
        title_col.addWidget(self._sub_lbl)
        hdr.addLayout(title_col, 1)

        self._running_pill = QLabel(self)
        self._status_pill = QLabel(self)
        hdr.addWidget(self._running_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        hdr.addWidget(self._status_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        self._root.addLayout(hdr)

        # Token summary 4-up grid (Today / 24h / 7d / Total)
        self._token_grid = QHBoxLayout()
        self._token_grid.setSpacing(6)
        self._stat_boxes: list[tuple[QFrame, QLabel, QLabel]] = []
        for caption in ("Today", "24h", "7d", "Total"):
            box = QFrame(self)
            box_l = QVBoxLayout(box)
            box_l.setContentsMargins(7, 5, 7, 5)
            box_l.setSpacing(1)
            val_lbl = QLabel("0", box)
            cap_lbl = QLabel(caption, box)
            box_l.addWidget(val_lbl)
            box_l.addWidget(cap_lbl)
            self._token_grid.addWidget(box, 1)
            self._stat_boxes.append((box, val_lbl, cap_lbl))
        self._root.addLayout(self._token_grid)

        self._breakdown_lbl = QLabel(self)
        self._breakdown_lbl.setWordWrap(True)
        self._breakdown_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        self._root.addWidget(self._breakdown_lbl)

        # Dynamic agent-specific container (balances, quotas, model families, tasks, notice)
        self._extra_container = QWidget(self)
        self._extra_layout = QVBoxLayout(self._extra_container)
        self._extra_layout.setContentsMargins(0, 2, 0, 0)
        self._extra_layout.setSpacing(6)
        self._root.addWidget(self._extra_container)

    def invalidate_theme(self) -> None:
        """Force stylesheet and dynamic extras refresh on the next ``update_card`` call."""
        self._applied_palette_name = None
        self._last_extras_sig = None

    @staticmethod
    def _compute_extras_signature(
        snap: AgentSnapshot, palette: ThemePalette, now: float
    ) -> tuple:
        balances_sig = tuple(
            (b.currency, round(float(b.amount), 4), bool(b.available), b.label)
            for b in snap.balances
        )
        quotas_sig = tuple(
            (
                q.label,
                round(float(q.remaining_percent), 1),
                q.reset_in_text,
                q.resets_at,
            )
            for q in snap.quotas
        )
        families_sig: tuple = ()
        if snap.agent_id == "antigravity":
            by_name: dict[str, ModelFamilyUsage] = {f.family: f for f in snap.model_families}
            ordered: list[ModelFamilyUsage] = [
                by_name.get(req, ModelFamilyUsage(family=req))
                for req in ANTIGRAVITY_FAMILIES
            ]
            if "Other" in by_name and by_name["Other"].tokens.total_tokens > 0:
                ordered.append(by_name["Other"])
            families_sig = tuple(
                (
                    fam.family,
                    fam.tokens.total_tokens,
                    tuple(
                        sorted(
                            (m, tb.total_tokens)
                            for m, tb in sorted(
                                fam.models.items(),
                                key=lambda kv: kv[1].total_tokens,
                                reverse=True,
                            )[:3]
                        )
                    ),
                )
                for fam in ordered
            )
        tasks_sig = tuple(
            (
                t.session_id,
                t.title,
                t.status.value,
                t.model,
                format_relative_time(t.updated_at, now),
            )
            for t in snap.tasks[:3]
        )
        return (
            palette.name,
            snap.agent_id,
            balances_sig,
            quotas_sig,
            families_sig,
            tasks_sig,
            snap.notice,
        )

    def update_card(self, snap: AgentSnapshot, palette: ThemePalette, now: float) -> bool:
        self._palette = palette
        palette_changed = self._applied_palette_name != palette.name

        avatar_state = (snap.status, palette.name)
        if avatar_state != self._last_avatar_state:
            self._avatar.set_state(snap.status, palette)
            self._last_avatar_state = avatar_state

        if palette_changed:
            self.setStyleSheet(
                f"""
                QFrame#AgentCard_{self.agent_id} {{
                    background-color: {palette.card_bg};
                    border: 1px solid {palette.card_border};
                    border-radius: 10px;
                }}
                """
            )
            self._name_lbl.setStyleSheet(
                f"color: {palette.text_primary}; font-size: 13px; font-weight: 700; border: none; background: transparent;"
            )
            self._sub_lbl.setStyleSheet(
                f"color: {palette.text_muted}; font-size: 11px; border: none; background: transparent;"
            )
            self._breakdown_lbl.setStyleSheet(
                f"color: {palette.text_secondary}; font-size: 11px; border: none; background: transparent;"
            )

        if self._name_lbl.text() != snap.display_name:
            self._name_lbl.setText(snap.display_name)

        sub_parts: list[str] = []
        if snap.account_label:
            sub_parts.append(snap.account_label)
        if snap.last_updated > 0:
            sub_parts.append(format_relative_time(snap.last_updated, now))
        sub_text = " · ".join(sub_parts) if sub_parts else "Local telemetry"
        if self._sub_lbl.full_text() != sub_text:
            self._sub_lbl.set_full_text(sub_text)

        # Running pill
        if palette_changed or self._last_running_state != snap.is_running:
            run_txt = "● Running" if snap.is_running else "○ Stopped"
            run_col = palette.status_working if snap.is_running else palette.text_muted
            self._running_pill.setText(run_txt)
            self._running_pill.setStyleSheet(
                f"color: {run_col}; background-color: {palette.card_subtle_bg}; "
                f"border: 1px solid {palette.card_border}; border-radius: 8px; "
                f"padding: 2px 7px; font-size: 10px; font-weight: 600;"
            )
            self._last_running_state = snap.is_running

        # Status pill
        if palette_changed or self._last_status_state != snap.status:
            st_col = palette.status_color(snap.status)
            self._status_pill.setText(status_label(snap.status))
            self._status_pill.setStyleSheet(
                f"color: {st_col}; background-color: {palette.card_subtle_bg}; "
                f"border: 1px solid {st_col}; border-radius: 8px; "
                f"padding: 2px 8px; font-size: 10px; font-weight: 700;"
            )
            self._last_status_state = snap.status

        # Token 4-up grid
        buckets = (snap.tokens_today, snap.tokens_24h, snap.tokens_7d, snap.tokens_total)
        for (box, val_lbl, cap_lbl), tb in zip(self._stat_boxes, buckets):
            if palette_changed:
                box.setStyleSheet(
                    f"background-color: {palette.card_subtle_bg}; "
                    f"border: 1px solid {palette.divider}; border-radius: 7px;"
                )
                val_lbl.setStyleSheet(
                    f"color: {palette.text_primary}; font-size: 13px; font-weight: 700; border: none;"
                )
                cap_lbl.setStyleSheet(
                    f"color: {palette.text_muted}; font-size: 10px; border: none;"
                )
            tok_txt = format_tokens(tb.total_tokens)
            if val_lbl.text() != tok_txt:
                val_lbl.setText(tok_txt)

        # Pick best non-zero breakdown for subtitle (Today if nonzero, else Total)
        detail_tb = snap.tokens_today if snap.tokens_today.total_tokens > 0 else snap.tokens_total
        detail_scope = "Today" if snap.tokens_today.total_tokens > 0 else "Total"
        breakdown_txt = (
            f"{detail_scope}: In {format_tokens(detail_tb.input_tokens)} · "
            f"Cached {format_tokens(detail_tb.cached_tokens)} · "
            f"Out {format_tokens(detail_tb.output_tokens)} · "
            f"Reason {format_tokens(detail_tb.reasoning_tokens)}"
        )
        if self._breakdown_lbl.text() != breakdown_txt:
            self._breakdown_lbl.setText(breakdown_txt)

        self._applied_palette_name = palette.name

        sig = self._compute_extras_signature(snap, palette, now)
        if sig != self._last_extras_sig:
            self._last_extras_sig = sig
            self._rebuild_extras(snap, palette, now)
            return True
        return False

    def _clear_extras(self) -> None:
        while self._extra_layout.count():
            item = self._extra_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
            elif item.layout() is not None:
                self._clear_sublayout(item.layout())

    def _clear_sublayout(self, layout) -> None:
        while layout.count():
            child = layout.takeAt(0)
            if child.widget() is not None:
                w = child.widget()
                w.hide()
                w.setParent(None)
                w.deleteLater()
            elif child.layout() is not None:
                self._clear_sublayout(child.layout())

    def _rebuild_extras(self, snap: AgentSnapshot, palette: ThemePalette, now: float) -> None:
        self._clear_extras()

        # DeepSeek prominent balance banner (or Codex credits)
        if snap.balances:
            self._add_balances_section(snap.balances, palette, prominent=(snap.agent_id == "deepseek"))

        # Quota progress bars prominently above Model Family Breakdown
        if snap.quotas:
            self._add_quotas_section(snap.quotas, palette)

        # Antigravity dedicated Gemini / GPT / Claude Code breakdown
        if snap.agent_id == "antigravity":
            self._add_antigravity_families(snap.model_families, palette)

        # Recent tasks
        if snap.tasks:
            self._add_tasks_section(snap.tasks[:3], palette, now)

        # Honest non-intrusive notice banner
        if snap.notice:
            self._add_notice_banner(snap.notice, palette)

        self._extra_layout.invalidate()
        self._extra_layout.activate()
        self._extra_container.updateGeometry()
        self._root.invalidate()
        self._root.activate()
        self.updateGeometry()
        self.adjustSize()

    def _add_balances_section(
        self, balances: list[BalanceInfo], palette: ThemePalette, prominent: bool
    ) -> None:
        avail = [b for b in balances if b.available]
        if not avail and not prominent:
            return
        frame = QFrame(self._extra_container)
        frame.setStyleSheet(
            f"background-color: {palette.balance_bg}; "
            f"border: 1px solid {palette.balance_border}; border-radius: 8px;"
        )
        row = QHBoxLayout(frame)
        row.setContentsMargins(9, 6, 9, 6)
        row.setSpacing(8)

        title = QLabel("Account Balance" if prominent else "Credits", frame)
        title.setStyleSheet(
            f"color: {palette.balance_fg}; font-size: 11px; font-weight: 600; border: none;"
        )
        row.addWidget(title)
        row.addStretch(1)

        parts: list[str] = []
        for bal in balances:
            if not bal.available:
                continue
            cur = bal.currency.upper()
            sym = "¥" if cur == "CNY" else ("$" if cur == "USD" else f"{cur} ")
            parts.append(f"{sym}{bal.amount:.2f} {cur}")
        val_txt = "  ·  ".join(parts) if parts else "Unavailable"
        val_lbl = QLabel(val_txt, frame)
        val_lbl.setStyleSheet(
            f"color: {palette.balance_fg}; font-size: {'13px' if prominent else '12px'}; "
            f"font-weight: 700; border: none;"
        )
        row.addWidget(val_lbl)
        self._extra_layout.addWidget(frame)

    def _build_quota_cell(
        self, q: QuotaWindow, parent: QWidget, palette: ThemePalette
    ) -> QVBoxLayout:
        cell = QVBoxLayout()
        cell.setContentsMargins(0, 0, 0, 0)
        cell.setSpacing(3)

        top = QHBoxLayout()
        top.setSpacing(4)
        lbl = QLabel(q.label, parent)
        lbl.setStyleSheet(
            f"color: {palette.text_primary}; font-size: 11px; font-weight: 600; border: none;"
        )
        top.addWidget(lbl)
        top.addStretch(1)

        rem = max(0.0, min(100.0, float(q.remaining_percent)))
        meta_parts = [f"{rem:.0f}% left"]
        if q.reset_in_text:
            meta_parts.append(q.reset_in_text)
        elif q.resets_at:
            meta_parts.append(f"resets {q.resets_at}")
        meta = QLabel(" · ".join(meta_parts), parent)
        meta.setStyleSheet(f"color: {palette.text_muted}; font-size: 10px; border: none;")
        top.addWidget(meta)
        cell.addLayout(top)

        bar = QProgressBar(parent)
        bar.setRange(0, 100)
        bar.setValue(int(round(rem)))
        bar.setTextVisible(False)
        bar.setFixedHeight(6)
        bar_color = (
            palette.status_warning
            if rem <= 15.0
            else (palette.accent_primary if rem <= 50.0 else palette.status_working)
        )
        bar.setStyleSheet(
            f"""
            QProgressBar {{
                background-color: {palette.bar_track};
                border: none;
                border-radius: 3px;
            }}
            QProgressBar::chunk {{
                background-color: {bar_color};
                border-radius: 3px;
            }}
            """
        )
        cell.addWidget(bar)
        return cell

    def _add_quotas_section(self, quotas: list[QuotaWindow], palette: ThemePalette) -> None:
        box = QFrame(self._extra_container)
        box.setObjectName("QuotasSection")
        box.setStyleSheet(
            f"background-color: {palette.card_subtle_bg}; "
            f"border: 1px solid {palette.divider}; border-radius: 8px;"
        )
        hdr = QLabel("Quota Remaining", box)
        hdr.setStyleSheet(
            f"color: {palette.text_muted}; font-size: 10px; font-weight: 700; border: none;"
        )
        if len(quotas) >= 4:
            grid = QGridLayout(box)
            grid.setContentsMargins(9, 6, 9, 7)
            grid.setHorizontalSpacing(12)
            grid.setVerticalSpacing(6)
            grid.setColumnStretch(0, 1)
            grid.setColumnStretch(1, 1)
            grid.addWidget(hdr, 0, 0, 1, 2)
            for idx, q in enumerate(quotas):
                grid.addLayout(self._build_quota_cell(q, box, palette), 1 + (idx // 2), idx % 2)
        else:
            lay = QVBoxLayout(box)
            lay.setContentsMargins(9, 6, 9, 7)
            lay.setSpacing(5)
            lay.addWidget(hdr)
            for q in quotas:
                lay.addLayout(self._build_quota_cell(q, box, palette))
        self._extra_layout.addWidget(box)

    def _add_antigravity_families(
        self, families: list[ModelFamilyUsage], palette: ThemePalette
    ) -> None:
        """Render Gemini / GPT / Claude Code bars and per-model breakdown (always showing all 3)."""
        by_name: dict[str, ModelFamilyUsage] = {f.family: f for f in families}
        ordered: list[ModelFamilyUsage] = []
        for req in ANTIGRAVITY_FAMILIES:
            ordered.append(by_name.get(req, ModelFamilyUsage(family=req)))
        if "Other" in by_name and by_name["Other"].tokens.total_tokens > 0:
            ordered.append(by_name["Other"])

        box = QFrame(self._extra_container)
        box.setStyleSheet(
            f"background-color: {palette.card_subtle_bg}; "
            f"border: 1px solid {palette.divider}; border-radius: 8px;"
        )
        lay = QVBoxLayout(box)
        lay.setContentsMargins(9, 7, 9, 7)
        lay.setSpacing(5)

        hdr = QLabel("Local Token Usage (Gemini / GPT / Claude Code)", box)
        hdr.setStyleSheet(
            f"color: {palette.text_secondary}; font-size: 11px; font-weight: 700; border: none;"
        )
        lay.addWidget(hdr)

        total_all = sum(max(0, f.tokens.total_tokens) for f in ordered)
        seg_bar = _SegmentedFamilyBar(box)
        seg_bar.set_segments(
            [
                (f.family, f.tokens.total_tokens, QColor(palette.family_color(f.family)))
                for f in ordered
            ],
            palette.bar_track,
        )
        lay.addWidget(seg_bar)

        for fam in ordered:
            fam_total = fam.tokens.total_tokens
            pct = (fam_total / total_all * 100.0) if total_all > 0 else 0.0
            color = palette.family_color(fam.family)

            row = QHBoxLayout()
            row.setSpacing(6)

            dot = QLabel("●", box)
            dot.setStyleSheet(f"color: {color}; font-size: 10px; border: none;")
            row.addWidget(dot)

            name = QLabel(fam.family, box)
            name.setFixedWidth(82)
            name.setStyleSheet(
                f"color: {palette.text_primary}; font-size: 11px; font-weight: 600; border: none;"
            )
            row.addWidget(name)

            mini_bar = QProgressBar(box)
            mini_bar.setRange(0, 100)
            mini_bar.setValue(int(round(pct)))
            mini_bar.setTextVisible(False)
            mini_bar.setFixedHeight(5)
            mini_bar.setStyleSheet(
                f"""
                QProgressBar {{
                    background-color: {palette.bar_track};
                    border: none;
                    border-radius: 2px;
                }}
                QProgressBar::chunk {{
                    background-color: {color};
                    border-radius: 2px;
                }}
                """
            )
            row.addWidget(mini_bar, 1)

            val_text = "0 · unused" if fam_total == 0 else f"{format_tokens(fam_total)} ({pct:.0f}%)"
            val_color = palette.text_muted if fam_total == 0 else palette.text_secondary
            val = QLabel(val_text, box)
            val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            val.setMinimumWidth(84)
            val.setStyleSheet(
                f"color: {val_color}; font-size: 11px; font-weight: 600; border: none;"
            )
            row.addWidget(val)
            lay.addLayout(row)

            if fam.models:
                sorted_models = sorted(
                    fam.models.items(),
                    key=lambda kv: kv[1].total_tokens,
                    reverse=True,
                )[:3]
                chips = ", ".join(
                    f"{m_name}: {format_tokens(m_tb.total_tokens)}"
                    for m_name, m_tb in sorted_models
                )
                sub = _ElidedLabel(chips, box)
                sub.set_full_text(chips)
                sub.setStyleSheet(
                    f"color: {palette.text_muted}; font-size: 10px; padding-left: 16px; border: none;"
                )
                lay.addWidget(sub)

        self._extra_layout.addWidget(box)

    def _add_tasks_section(
        self, tasks: Iterable[TaskItem], palette: ThemePalette, now: float
    ) -> None:
        hdr = QLabel("Recent Tasks", self._extra_container)
        hdr.setStyleSheet(
            f"color: {palette.text_muted}; font-size: 10px; font-weight: 700; border: none;"
        )
        self._extra_layout.addWidget(hdr)

        for task in tasks:
            row = QHBoxLayout()
            row.setSpacing(6)

            dot = QLabel("●", self._extra_container)
            dot.setStyleSheet(
                f"color: {palette.status_color(task.status)}; font-size: 9px; border: none;"
            )
            row.addWidget(dot)

            title = _ElidedLabel(task.title, self._extra_container)
            title.set_full_text(task.title)
            title.setStyleSheet(
                f"color: {palette.text_primary}; font-size: 11px; border: none;"
            )
            row.addWidget(title, 1)

            if task.model:
                model_lbl = QLabel(task.model, self._extra_container)
                model_lbl.setStyleSheet(
                    f"color: {palette.text_secondary}; background-color: {palette.card_subtle_bg}; "
                    f"border: 1px solid {palette.divider}; border-radius: 5px; "
                    f"padding: 1px 5px; font-size: 9px;"
                )
                row.addWidget(model_lbl)

            age_lbl = QLabel(format_relative_time(task.updated_at, now), self._extra_container)
            age_lbl.setStyleSheet(
                f"color: {palette.text_muted}; font-size: 10px; border: none;"
            )
            row.addWidget(age_lbl)
            self._extra_layout.addLayout(row)

    def _add_notice_banner(self, notice: str, palette: ThemePalette) -> None:
        banner = QLabel(notice, self._extra_container)
        banner.setWordWrap(True)
        banner.setStyleSheet(
            f"color: {palette.notice_text}; background-color: {palette.notice_bg}; "
            f"border: 1px solid {palette.notice_border}; border-radius: 7px; "
            f"padding: 5px 8px; font-size: 11px;"
        )
        self._extra_layout.addWidget(banner)


class PopoverWindow(QWidget):
    """Upward Windows 11 frosted-card flyout showing all 3 monitored agents.

    Strictly read-only monitoring view with Refresh, Settings, and Quit actions.
    """

    refresh_requested = Signal()
    settings_requested = Signal()
    quit_requested = Signal()
    hovered_changed = Signal(bool)

    CARD_WIDTH = 472
    OUTER_MARGIN = 8

    def __init__(
        self,
        palette: ThemePalette = LIGHT_PALETTE,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(
            parent,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        ensure_fonts_loaded()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._palette = palette
        self._snapshot = HudSnapshot()
        self._active_agent: str | None = None
        self._last_anchor_rect: QRect | None = None
        self._last_work_area: QRect | None = None
        self._repositioning: bool = False

        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(
            self.OUTER_MARGIN, self.OUTER_MARGIN, self.OUTER_MARGIN, self.OUTER_MARGIN
        )
        outer_layout.setSpacing(0)

        self._shell = QFrame(self)
        self._shell.setObjectName("PopoverShell")
        self._shell.setFixedWidth(self.CARD_WIDTH)
        outer_layout.addWidget(self._shell)

        shell_layout = QVBoxLayout(self._shell)
        shell_layout.setContentsMargins(12, 10, 12, 12)
        shell_layout.setSpacing(8)

        # Header bar
        hdr = QHBoxLayout()
        hdr.setSpacing(6)

        self._title_lbl = QLabel("Win Agent HUD", self._shell)
        hdr.addWidget(self._title_lbl)

        self._badge_lbl = QLabel("Zero-token local monitor", self._shell)
        hdr.addWidget(self._badge_lbl)
        hdr.addStretch(1)

        self._updated_lbl = QLabel("", self._shell)
        hdr.addWidget(self._updated_lbl)

        self._refresh_btn = QPushButton("↻", self._shell)
        self._refresh_btn.setToolTip("Refresh now")
        self._refresh_btn.setFixedSize(26, 24)
        self._refresh_btn.clicked.connect(self.refresh_requested.emit)
        hdr.addWidget(self._refresh_btn)

        self._settings_btn = QPushButton("⚙", self._shell)
        self._settings_btn.setToolTip("Settings")
        self._settings_btn.setFixedSize(26, 24)
        self._settings_btn.clicked.connect(self.settings_requested.emit)
        hdr.addWidget(self._settings_btn)

        self._quit_btn = QPushButton("×", self._shell)
        self._quit_btn.setToolTip("Quit Win Agent HUD")
        self._quit_btn.setFixedSize(26, 24)
        self._quit_btn.clicked.connect(self.quit_requested.emit)
        hdr.addWidget(self._quit_btn)

        shell_layout.addLayout(hdr)

        # Scrollable 3-card container (renders full height unless screen work area is small)
        self._scroll = QScrollArea(self._shell)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setStyleSheet("background: transparent; border: none;")

        self._cards_host = QWidget(self._scroll)
        self._cards_host.setStyleSheet("background: transparent;")
        self._cards_host.setFixedWidth(self.CARD_WIDTH - 24)
        self._cards_layout = QVBoxLayout(self._cards_host)
        self._cards_layout.setContentsMargins(0, 0, 2, 0)
        self._cards_layout.setSpacing(8)

        self._cards: dict[str, _AgentCard] = {}
        for agent_id in AGENT_ORDER:
            card = _AgentCard(agent_id, palette, self._cards_host)
            self._cards[agent_id] = card
            self._cards_layout.addWidget(card)

        self._scroll.setWidget(self._cards_host)
        shell_layout.addWidget(self._scroll)

        self._apply_palette_styles()
        self.update_snapshot(self._snapshot)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def active_agent(self) -> str | None:
        return self._active_agent

    def set_active_agent(self, agent_id: str | None) -> None:
        """Filter the popover to a single agent card, or show all 3 when ``None``."""
        self._active_agent = agent_id if agent_id in AGENT_ORDER else None
        self._apply_active_agent_visibility()
        self._relayout_cards()

    def set_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self._apply_palette_styles()
        for card in self._cards.values():
            card.invalidate_theme()
        self.update_snapshot(self._snapshot)

    def update_snapshot(self, snapshot: HudSnapshot) -> bool:
        self._snapshot = snapshot
        now = time.time()
        updated_txt = (
            format_relative_time(snapshot.updated_at, now) if snapshot.updated_at > 0 else ""
        )
        if self._updated_lbl.text() != updated_txt:
            self._updated_lbl.setText(updated_txt)

        any_rebuilt = False
        visible_rebuilt = False
        self.setUpdatesEnabled(False)
        try:
            for agent_id in AGENT_ORDER:
                snap = snapshot.agents.get(agent_id)
                if snap is None:
                    display = {
                        "openai": "ChatGPT / Codex",
                        "antigravity": "Antigravity",
                        "deepseek": "DeepSeek Harness",
                    }[agent_id]
                    snap = AgentSnapshot(
                        agent_id=agent_id,
                        display_name=display,
                        status=AgentStatus.OFFLINE,
                        is_running=False,
                        notice="No local telemetry found yet.",
                    )
                rebuilt = self._cards[agent_id].update_card(snap, self._palette, now)
                if rebuilt:
                    any_rebuilt = True
                    if self._active_agent is None or self._active_agent == agent_id:
                        visible_rebuilt = True

            self._apply_active_agent_visibility()
        finally:
            self.setUpdatesEnabled(True)

        if visible_rebuilt or (not self.isVisible() and any_rebuilt):
            self._relayout_cards()

        return visible_rebuilt

    def position_above(self, strip_rect: QRect, work_area: QRect) -> None:
        """Center upward above ``strip_rect`` and clamp inside ``work_area``."""
        self._last_anchor_rect = QRect(strip_rect)
        self._last_work_area = QRect(work_area)
        self._apply_anchored_geometry()

    @classmethod
    def render_preview_pixmap(
        cls,
        snapshot: HudSnapshot | None = None,
        light: bool = True,
        scale: float = 2.0,
        active_agent: str | None = None,
    ) -> QPixmap:
        """Render a full-height HiDPI preview pixmap of the popover for ``--screenshot``."""
        from PySide6.QtWidgets import QApplication

        palette = LIGHT_PALETTE if light else DARK_PALETTE
        win = cls(palette=palette)
        win._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        win.update_snapshot(snapshot or create_demo_snapshot())
        win.set_active_agent(active_agent)
        inner_w = win.CARD_WIDTH - 24
        win._cards_host.setFixedWidth(inner_w)
        win._cards_layout.invalidate()
        win._cards_layout.activate()
        win._cards_host.adjustSize()
        QApplication.processEvents()
        cards_h = max(win._cards_host.sizeHint().height(), win._cards_host.minimumSizeHint().height())
        win._scroll.setFixedHeight(cards_h + 6)
        total_h = cards_h + 70 + win.OUTER_MARGIN * 2
        total_w = win.CARD_WIDTH + win.OUTER_MARGIN * 2
        win.setFixedSize(total_w, total_h)
        win.layout().activate()
        QApplication.processEvents()

        pix = QPixmap(int(round(total_w * scale)), int(round(total_h * scale)))
        pix.setDevicePixelRatio(scale)
        pix.fill(Qt.GlobalColor.transparent)
        win.render(pix)
        win.deleteLater()
        return pix

    # ------------------------------------------------------------------
    # Internals & events
    # ------------------------------------------------------------------

    def _apply_active_agent_visibility(self) -> None:
        for aid, card in self._cards.items():
            should_show = self._active_agent is None or aid == self._active_agent
            if card.isHidden() == should_show:
                card.setVisible(should_show)

    def _relayout_cards(self) -> None:
        self._scroll.setMinimumHeight(0)
        self._scroll.setMaximumHeight(16777215)
        inner_w = self.CARD_WIDTH - 24
        self._cards_host.setFixedWidth(inner_w)
        self._cards_layout.invalidate()
        self._cards_layout.activate()
        self._cards_host.adjustSize()
        if self.isVisible() and self._last_anchor_rect is not None and self._last_work_area is not None:
            self._apply_anchored_geometry()
            QTimer.singleShot(0, self._reanchor_if_visible)
        else:
            self._sync_ideal_height()

    def _visible_cards_height(self) -> int:
        inner_w = self.CARD_WIDTH - 24
        self._cards_host.setFixedWidth(inner_w)
        margins = self._cards_layout.contentsMargins()
        card_w = max(1, inner_w - margins.left() - margins.right())
        spacing = max(0, self._cards_layout.spacing())

        visible_heights: list[int] = []
        for aid in AGENT_ORDER:
            card = self._cards[aid]
            if card.isHidden():
                continue
            if card.width() != card_w:
                card.resize(card_w, card.height())
            card._extra_layout.invalidate()
            card._extra_layout.activate()
            card._extra_container.updateGeometry()
            card._root.invalidate()
            card._root.activate()
            card.updateGeometry()
            card_h = max(card.sizeHint().height(), card.minimumSizeHint().height())
            if card.hasHeightForWidth():
                card_h = max(card_h, card.heightForWidth(card_w))
            visible_heights.append(card_h)

        self._cards_layout.invalidate()
        self._cards_layout.activate()
        self._cards_host.updateGeometry()
        self._cards_host.adjustSize()

        sum_h = margins.top() + margins.bottom()
        if visible_heights:
            sum_h += sum(visible_heights) + spacing * (len(visible_heights) - 1)

        return max(
            sum_h,
            self._cards_host.sizeHint().height(),
            self._cards_host.minimumSizeHint().height(),
        )

    def _ideal_height(self, max_cap: int = 900) -> int:
        cards_h = self._visible_cards_height()
        header_and_padding = 62 + self.OUTER_MARGIN * 2
        return min(max_cap, cards_h + header_and_padding)

    @staticmethod
    def _max_height_for_anchor(anchor_rect: QRect, work_area: QRect) -> int:
        return max(240, min(work_area.height() - 16, anchor_rect.top() - work_area.top() - 12))

    def _apply_anchored_geometry(self) -> None:
        if self._last_anchor_rect is None or self._last_work_area is None:
            return
        if self._repositioning:
            return
        self._repositioning = True
        try:
            anchor_rect = self._last_anchor_rect
            work_area = self._last_work_area
            max_h = self._max_height_for_anchor(anchor_rect, work_area)
            target_h = min(self._ideal_height(max_cap=max_h), max_h)
            target_w = self.CARD_WIDTH + self.OUTER_MARGIN * 2

            # Never let QScrollArea minimumHeight force PopoverWindow below bottom_limit
            self._scroll.setMinimumHeight(0)
            self._scroll.setMaximumHeight(16777215)

            bottom_limit = min(anchor_rect.top() - 4, work_area.bottom() - 4)
            y = max(work_area.top() + 4, bottom_limit - target_h)
            x = max(
                work_area.left() + 4,
                min(anchor_rect.center().x() - target_w // 2, work_area.right() - target_w - 4),
            )
            target_rect = QRect(x, y, target_w, target_h)
            if self.geometry() != target_rect:
                self.setGeometry(target_rect)
        finally:
            self._repositioning = False

    def _reanchor_if_visible(self) -> None:
        if self.isVisible() and self._last_anchor_rect is not None and self._last_work_area is not None:
            self._apply_anchored_geometry()

    def _sync_ideal_height(self) -> None:
        if self.isVisible() and self._last_anchor_rect is not None and self._last_work_area is not None:
            self._apply_anchored_geometry()
            return
        cards_h = self._visible_cards_height()
        screen = self.screen()
        max_h = (screen.availableGeometry().height() - 24) if screen else 860
        total_h = min(max_h, cards_h + 62 + self.OUTER_MARGIN * 2)
        scroll_h = max(0, total_h - 62 - self.OUTER_MARGIN * 2)
        self._scroll.setMinimumHeight(min(cards_h, scroll_h))
        self.resize(self.CARD_WIDTH + self.OUTER_MARGIN * 2, total_h)

    def _apply_palette_styles(self) -> None:
        pal = self._palette
        font_css = f"font-family: {FONT_FAMILY};"
        self.setStyleSheet(font_css)
        self._shell.setStyleSheet(
            f"""
            QFrame#PopoverShell {{
                background-color: {pal.popover_bg};
                border: 1px solid {pal.popover_border};
                border-radius: 14px;
            }}
            """
        )
        self._title_lbl.setStyleSheet(
            f"color: {pal.text_primary}; font-size: 13px; font-weight: 700; border: none; background: transparent;"
        )
        self._badge_lbl.setStyleSheet(
            f"color: {pal.zero_token_fg}; background-color: {pal.zero_token_bg}; "
            f"border-radius: 7px; padding: 2px 7px; font-size: 10px; font-weight: 600;"
        )
        self._updated_lbl.setStyleSheet(
            f"color: {pal.text_muted}; font-size: 10px; border: none; background: transparent;"
        )
        btn_css = (
            f"QPushButton {{ color: {pal.text_primary}; background-color: {pal.button_bg}; "
            f"border: 1px solid {pal.button_border}; border-radius: 6px; font-size: 13px; font-weight: 600; }}"
            f"QPushButton:hover {{ background-color: {pal.button_hover_bg}; }}"
        )
        for btn in (self._refresh_btn, self._settings_btn, self._quit_btn):
            btn.setStyleSheet(btn_css)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event) -> None:  # type: ignore[override]
        # Subtle soft drop shadow around the rounded popover shell
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        m = self.OUTER_MARGIN
        shell_rect = QRectF(m, m, self.width() - 2 * m, self.height() - 2 * m)
        for step, alpha in ((4, 10), (2, 18), (1, 26)):
            shadow_color = QColor(0, 0, 0, alpha if self._palette.is_light else alpha + 16)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(shadow_color)
            painter.drawRoundedRect(
                shell_rect.adjusted(-step, -step + 2, step, step + 2),
                14.0 + step,
                14.0 + step,
            )
        painter.end()
        super().paintEvent(event)

    def _clamp_if_anchored(self) -> None:
        if (
            self._repositioning
            or not self.isVisible()
            or self._last_anchor_rect is None
            or self._last_work_area is None
        ):
            return
        bottom_limit = min(self._last_anchor_rect.top() - 4, self._last_work_area.bottom() - 4)
        max_h = self._max_height_for_anchor(self._last_anchor_rect, self._last_work_area)
        if self.geometry().bottom() >= bottom_limit or self.height() > max_h:
            self._apply_anchored_geometry()

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        if self._last_anchor_rect is not None and self._last_work_area is not None:
            self._apply_anchored_geometry()
            QTimer.singleShot(0, self._reanchor_if_visible)

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._clamp_if_anchored()

    def event(self, ev: QEvent) -> bool:  # type: ignore[override]
        res = super().event(ev)
        if ev.type() == QEvent.Type.LayoutRequest:
            self._clamp_if_anchored()
        return res

    def enterEvent(self, event) -> None:  # type: ignore[override]
        self.hovered_changed.emit(True)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        self.hovered_changed.emit(False)
        super().leaveEvent(event)
