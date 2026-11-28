"""Themed Settings dialog for Win Agent HUD."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from agent_hud.config import (
    DOCK_AUTO_START,
    DOCK_CUSTOM_X,
    DOCK_LEFT_OF_TRAY,
    THEME_AUTO,
    THEME_DARK,
    THEME_LIGHT,
    HudConfig,
)
from agent_hud.ui.theme import FONT_FAMILY, LIGHT_PALETTE, ThemePalette, ensure_fonts_loaded


class SettingsDialog(QDialog):
    """Configuration dialog for dock placement, theme, polling, startup, and API key."""

    config_saved = Signal(HudConfig)

    def __init__(
        self,
        config: HudConfig,
        palette: ThemePalette = LIGHT_PALETTE,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        ensure_fonts_loaded()
        self._config = config.normalized()
        self._palette = palette

        self.setWindowTitle("Win Agent HUD — Settings")
        self.setModal(True)
        self.setMinimumWidth(410)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        subtitle = QLabel("Read-only local monitor settings (stored in %LOCALAPPDATA%\\WinAgentHUD).", self)
        subtitle.setWordWrap(True)
        self._subtitle_lbl = subtitle
        root.addWidget(subtitle)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        form.setSpacing(10)

        # Dock position
        self._dock_combo = QComboBox(self)
        self._dock_combo.addItem("Auto (Left of Start button)", DOCK_AUTO_START)
        self._dock_combo.addItem("Left of System Tray", DOCK_LEFT_OF_TRAY)
        self._dock_combo.addItem("Custom X position", DOCK_CUSTOM_X)
        idx = self._dock_combo.findData(self._config.dock_position)
        self._dock_combo.setCurrentIndex(max(0, idx))
        form.addRow("Dock position", self._dock_combo)

        # X offset px
        self._offset_spin = QSpinBox(self)
        self._offset_spin.setRange(-4000, 4000)
        self._offset_spin.setSuffix(" px")
        self._offset_spin.setValue(self._config.x_offset)
        self._offset_spin.setToolTip("Fine X offset (or Shift+Drag the taskbar strip)")
        form.addRow("X offset", self._offset_spin)

        # Theme
        self._theme_combo = QComboBox(self)
        self._theme_combo.addItem("Auto (Windows 11 System)", THEME_AUTO)
        self._theme_combo.addItem("Light", THEME_LIGHT)
        self._theme_combo.addItem("Dark", THEME_DARK)
        t_idx = self._theme_combo.findData(self._config.theme)
        self._theme_combo.setCurrentIndex(max(0, t_idx))
        form.addRow("Theme", self._theme_combo)

        # Refresh interval
        self._interval_spin = QSpinBox(self)
        self._interval_spin.setRange(1, 300)
        self._interval_spin.setSuffix(" s")
        self._interval_spin.setValue(self._config.refresh_interval_s)
        form.addRow("Refresh interval", self._interval_spin)

        # Compact badge
        self._compact_cb = QCheckBox("Show compact token/quota micro-badges on taskbar", self)
        self._compact_cb.setChecked(self._config.show_compact_badge)
        form.addRow("", self._compact_cb)

        # Auto-start with Windows
        self._autostart_cb = QCheckBox("Auto-start with Windows", self)
        self._autostart_cb.setChecked(self._config.auto_start)
        form.addRow("", self._autostart_cb)

        # DeepSeek API key override (masked)
        key_row = QHBoxLayout()
        key_row.setSpacing(6)
        self._key_edit = QLineEdit(self)
        self._key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._key_edit.setPlaceholderText("Optional override (uses env / ~/.dsh if blank)")
        self._key_edit.setText(self._config.deepseek_api_key)
        key_row.addWidget(self._key_edit, 1)

        self._peek_btn = QPushButton("Show", self)
        self._peek_btn.setCheckable(True)
        self._peek_btn.setFixedWidth(54)
        self._peek_btn.toggled.connect(self._on_toggle_peek)
        key_row.addWidget(self._peek_btn)
        form.addRow("DeepSeek API key", key_row)

        root.addLayout(form)

        # Dialog buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self._cancel_btn = QPushButton("Cancel", self)
        self._cancel_btn.clicked.connect(self.reject)
        self._save_btn = QPushButton("Save", self)
        self._save_btn.setDefault(True)
        self._save_btn.clicked.connect(self._on_save)
        btn_row.addWidget(self._cancel_btn)
        btn_row.addWidget(self._save_btn)
        root.addLayout(btn_row)

        self.set_theme(palette)

    def set_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self._subtitle_lbl.setStyleSheet(f"color: {palette.text_muted}; font-size: 11px;")
        self.setStyleSheet(
            f"""
            QDialog {{
                background-color: {palette.popover_bg};
                color: {palette.text_primary};
                font-family: {FONT_FAMILY};
                font-size: 12px;
            }}
            QLabel {{
                color: {palette.text_primary};
            }}
            QCheckBox {{
                color: {palette.text_primary};
            }}
            QComboBox, QSpinBox, QLineEdit {{
                background-color: {palette.input_bg};
                color: {palette.text_primary};
                border: 1px solid {palette.input_border};
                border-radius: 6px;
                padding: 4px 8px;
                min-height: 24px;
            }}
            QPushButton {{
                background-color: {palette.button_bg};
                color: {palette.text_primary};
                border: 1px solid {palette.button_border};
                border-radius: 6px;
                padding: 5px 14px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                background-color: {palette.button_hover_bg};
            }}
            QPushButton:default {{
                background-color: {palette.accent_primary};
                color: #ffffff;
                border-color: {palette.accent_primary};
            }}
            """
        )

    def get_config(self) -> HudConfig:
        """Return a normalized ``HudConfig`` reflecting the current form values."""
        return HudConfig(
            dock_position=str(self._dock_combo.currentData()),
            x_offset=int(self._offset_spin.value()),
            theme=str(self._theme_combo.currentData()),
            refresh_interval_s=int(self._interval_spin.value()),
            show_compact_badge=bool(self._compact_cb.isChecked()),
            auto_start=bool(self._autostart_cb.isChecked()),
            deepseek_api_key=self._key_edit.text().strip(),
        ).normalized()

    def _on_toggle_peek(self, checked: bool) -> None:
        self._key_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        )
        self._peek_btn.setText("Hide" if checked else "Show")

    def _on_save(self) -> None:
        self._config = self.get_config()
        self.config_saved.emit(self._config)
        self.accept()
