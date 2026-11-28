"""Windows 11 taskbar docking, UIA Start button discovery, DPI, theme, and startup helpers."""

from __future__ import annotations

import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

# Win32 constants
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
WS_EX_NOACTIVATE = 0x08000000
WS_EX_APPWINDOW = 0x00040000

HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

SM_CXSCREEN = 0
SM_CYSCREEN = 1
MONITOR_DEFAULTTONEAREST = 2

# SHQueryUserNotificationState values
QUNS_NOT_PRESENT = 1
QUNS_BUSY = 2
QUNS_RUNNING_D3D_FULL_SCREEN = 3
QUNS_PRESENTATION_MODE = 4
QUNS_ACCEPTS_NOTIFICATIONS = 5
QUNS_APP = 6

# UIA constants
UIA_CONTROL_TYPE_BUTTON = 50000
UIA_AUTOMATION_ID_PROPERTY_ID = 30011
UIA_NAME_PROPERTY_ID = 30005
UIA_CONTROL_TYPE_PROPERTY_ID = 30003
TREESCOPE_DESCENDANTS = 4

STARTUP_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_VALUE_NAME = "WinAgentHUD"
PERSONALIZE_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
EXPLORER_ADV_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced"

_SHELL_IGNORE_CLASSES = frozenset({
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "Progman",
    "WorkerW",
    "Windows.UI.Core.CoreWindow",
})


@dataclass(frozen=True)
class Rect:
    """Simple integer rectangle in screen pixel coordinates."""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)


@dataclass(frozen=True)
class DockRect:
    """Computed taskbar strip position in physical and logical pixels."""

    x: int
    y: int
    width: int
    height: int
    logical_x: int
    logical_y: int
    logical_width: int
    logical_height: int
    dpi_scale: float
    strategy: str  # "start_left" | "tray_notify_left" | "custom" | "fallback"
    tray_rect: Rect | None = None


_WIN32_LIBS = None


def _get_win32_libs():
    """Return lazily initialized WinDLL wrappers with explicit 64-bit safe prototypes."""
    global _WIN32_LIBS
    if _WIN32_LIBS is not None:
        return _WIN32_LIBS
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    gdi32 = ctypes.WinDLL("gdi32")
    shell32 = ctypes.WinDLL("shell32")

    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowExW.restype = wintypes.HWND
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wintypes.LONG
    user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
    user32.SetWindowLongW.restype = wintypes.LONG
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    if hasattr(user32, "GetDpiForWindow"):
        user32.GetDpiForWindow.argtypes = [wintypes.HWND]
        user32.GetDpiForWindow.restype = wintypes.UINT
    if hasattr(user32, "SetProcessDpiAwarenessContext"):
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL

    gdi32.GetDeviceCaps.argtypes = [wintypes.HDC, ctypes.c_int]
    gdi32.GetDeviceCaps.restype = ctypes.c_int

    shell32.SHQueryUserNotificationState.argtypes = [ctypes.POINTER(ctypes.c_int)]
    shell32.SHQueryUserNotificationState.restype = ctypes.c_long

    _WIN32_LIBS = (user32, gdi32, shell32)
    return _WIN32_LIBS


def enable_per_monitor_dpi_awareness() -> None:
    """Enable Per-Monitor V2 DPI awareness on Windows when available."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        user32, _, _ = _get_win32_libs()
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            return
        shcore = getattr(ctypes.windll, "shcore", None)
        if shcore is not None and hasattr(shcore, "SetProcessDpiAwareness"):
            shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        pass


def _read_hkcu_dword(subkey: str, value_name: str, default: int) -> int:
    if sys.platform != "win32":
        return default
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
            val, reg_type = winreg.QueryValueEx(key, value_name)
            if isinstance(val, int):
                return val
    except OSError:
        pass
    except Exception:
        pass
    return default


def read_system_uses_light_theme(default: bool = True) -> bool:
    """Read Windows 11 taskbar light theme preference from HKCU Personalize."""
    val = _read_hkcu_dword(PERSONALIZE_REG_PATH, "SystemUsesLightTheme", 1 if default else 0)
    return bool(val)


def read_apps_use_light_theme(default: bool = True) -> bool:
    """Read Windows 11 apps light theme preference from HKCU Personalize."""
    val = _read_hkcu_dword(PERSONALIZE_REG_PATH, "AppsUseLightTheme", 1 if default else 0)
    return bool(val)


def read_taskbar_alignment(default: int = 1) -> int:
    """Read Windows 11 TaskbarAl setting (0 = left-aligned, 1 = centered)."""
    return _read_hkcu_dword(EXPLORER_ADV_REG_PATH, "TaskbarAl", default)


def is_autostart_enabled(value_name: str = STARTUP_VALUE_NAME) -> bool:
    """Return True if the HUD startup entry exists in HKCU Run."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            return bool(str(val).strip())
    except OSError:
        return False


def build_default_startup_command(project_root: Path | None = None) -> str:
    """Build a silent wscript startup command targeting start_hud.vbs."""
    root = project_root or Path(__file__).resolve().parent.parent
    vbs_path = root / "start_hud.vbs"
    if vbs_path.exists():
        return f'wscript.exe "{vbs_path}"'
    pyw = root / ".venv" / "Scripts" / "pythonw.exe"
    exe = str(pyw) if pyw.exists() else sys.executable
    main_py = root / "main.py"
    return f'"{exe}" "{main_py}"'


def set_autostart(
    enabled: bool,
    command: str | None = None,
    value_name: str = STARTUP_VALUE_NAME,
) -> bool:
    """Add or remove the HKCU Run startup entry. Returns True on success."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            STARTUP_REG_PATH,
            0,
            winreg.KEY_SET_VALUE | winreg.KEY_READ,
        ) as key:
            if enabled:
                cmd = command or build_default_startup_command()
                winreg.SetValueEx(key, value_name, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, value_name)
                except FileNotFoundError:
                    pass
        return True
    except OSError as exc:
        logger.warning("Failed to update autostart registry entry: %s", exc)
        return False


def compute_dock_rect(
    *,
    strip_width: int,
    strip_height: int,
    tray_rect: Rect | None,
    start_rect: Rect | None,
    notify_rect: Rect | None,
    taskbar_al: int = 1,
    user_offset_x: int = 0,
    dock_mode: str = "auto",
    dpi_scale: float = 1.0,
    fallback_screen_size: tuple[int, int] = (1920, 1080),
) -> DockRect:
    """Compute the ideal taskbar strip rectangle from Win32/UIA metrics.

    Pure geometry function (safe in headless tests on any platform).

    Args:
        strip_width: Logical width of the strip in DIPs.
        strip_height: Logical height of the strip in DIPs.
        tray_rect: Physical pixel rectangle of ``Shell_TrayWnd``, or None if absent.
        start_rect: Physical pixel rectangle of the Start button, or None.
        notify_rect: Physical pixel rectangle of ``TrayNotifyWnd``, or None.
        taskbar_al: Windows 11 ``TaskbarAl`` registry value (0=left, 1=center).
        user_offset_x: User horizontal offset in logical DIPs (from Shift+Drag/settings).
        dock_mode: ``"auto"``, ``"tray_left"``, or ``"custom"``.
        dpi_scale: DPI scale factor of the taskbar monitor (e.g. 1.0, 1.25, 1.5).
        fallback_screen_size: ``(width, height)`` in physical pixels if ``tray_rect`` is None.
    """
    scale = max(0.5, float(dpi_scale or 1.0))
    phys_w = max(1, round(strip_width * scale))
    phys_h = max(1, round(strip_height * scale))
    offset_px = round(user_offset_x * scale)
    gap_start_px = round(8 * scale)
    gap_notify_px = round(10 * scale)
    min_left_room_px = phys_w + round(24 * scale)

    if tray_rect is None or tray_rect.width <= 0 or tray_rect.height <= 0:
        screen_w, screen_h = fallback_screen_size
        screen_w = max(640, int(screen_w))
        screen_h = max(480, int(screen_h))
        fallback_tray_h = round(48 * scale)
        x = (screen_w // 2) - phys_w - round(56 * scale) + offset_px
        x = max(4, min(x, screen_w - phys_w - 4))
        y = screen_h - fallback_tray_h + max(0, (fallback_tray_h - phys_h) // 2)
        return DockRect(
            x=x,
            y=y,
            width=phys_w,
            height=phys_h,
            logical_x=round(x / scale),
            logical_y=round(y / scale),
            logical_width=strip_width,
            logical_height=strip_height,
            dpi_scale=scale,
            strategy="fallback",
            tray_rect=None,
        )

    y = tray_rect.top + (tray_rect.height - phys_h) // 2
    min_x = tray_rect.left + round(4 * scale)
    max_x = max(min_x, tray_rect.right - phys_w - round(4 * scale))

    mode_raw = (dock_mode or "auto").strip().lower()
    mode_aliases = {
        "auto": "auto",
        "auto_start": "auto",
        "tray_left": "tray_left",
        "left_of_tray": "tray_left",
        "custom": "custom",
        "custom_x": "custom",
    }
    mode = mode_aliases.get(mode_raw, "auto")

    # 1. Explicit custom X mode (offset from taskbar left or centered baseline)
    if mode == "custom":
        base_x = tray_rect.left + round(16 * scale) + offset_px
        x = max(min_x, min(base_x, max_x))
        return DockRect(
            x=x,
            y=y,
            width=phys_w,
            height=phys_h,
            logical_x=round(x / scale),
            logical_y=round(y / scale),
            logical_width=strip_width,
            logical_height=strip_height,
            dpi_scale=scale,
            strategy="custom",
            tray_rect=tray_rect,
        )

    # 2. Primary Win11 centered taskbar target: immediately left of StartButton
    if (
        mode == "auto"
        and taskbar_al != 0
        and start_rect is not None
        and start_rect.width > 0
        and (start_rect.left - tray_rect.left) >= min_left_room_px
    ):
        raw_x = start_rect.left - phys_w - gap_start_px + offset_px
        x = max(min_x, min(raw_x, max_x))
        return DockRect(
            x=x,
            y=y,
            width=phys_w,
            height=phys_h,
            logical_x=round(x / scale),
            logical_y=round(y / scale),
            logical_width=strip_width,
            logical_height=strip_height,
            dpi_scale=scale,
            strategy="start_left",
            tray_rect=tray_rect,
        )

    # 3. Fallback: dock left of TrayNotifyWnd
    if notify_rect is not None and notify_rect.width > 0:
        raw_x = notify_rect.left - phys_w - gap_notify_px + offset_px
        x = max(min_x, min(raw_x, max_x))
        return DockRect(
            x=x,
            y=y,
            width=phys_w,
            height=phys_h,
            logical_x=round(x / scale),
            logical_y=round(y / scale),
            logical_width=strip_width,
            logical_height=strip_height,
            dpi_scale=scale,
            strategy="tray_notify_left",
            tray_rect=tray_rect,
        )

    # 4. Final tray-bound fallback when neither Start nor TrayNotify rect is available
    raw_x = tray_rect.right - phys_w - round(220 * scale) + offset_px
    x = max(min_x, min(raw_x, max_x))
    return DockRect(
        x=x,
        y=y,
        width=phys_w,
        height=phys_h,
        logical_x=round(x / scale),
        logical_y=round(y / scale),
        logical_width=strip_width,
        logical_height=strip_height,
        dpi_scale=scale,
        strategy="fallback",
        tray_rect=tray_rect,
    )


class Win32TaskbarLocator:
    """Inspects Windows 11 taskbar geometry via Win32 and UI Automation."""

    def __init__(self, uia_cache_ttl_s: float = 1.5) -> None:
        self._uia = None
        self._uia_mod = None
        self._uia_failed = False
        self._uia_cache_ttl_s = max(0.0, float(uia_cache_ttl_s))
        self._cached_tray_key: tuple[int, Rect] | None = None
        self._cached_start_rect: Rect | None = None
        self._cached_start_at: float = 0.0

    def _get_rect_for_hwnd(self, hwnd: int) -> Rect | None:
        if sys.platform != "win32" or not hwnd:
            return None
        try:
            import ctypes
            from ctypes import wintypes

            user32, _, _ = _get_win32_libs()
            rect = wintypes.RECT()
            if user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
                return Rect(rect.left, rect.top, rect.right, rect.bottom)
        except Exception:
            pass
        return None

    def get_dpi_scale_for_hwnd(self, hwnd: int) -> float:
        """Return DPI scale factor (e.g., 1.0, 1.25, 1.5) for the given window."""
        if sys.platform != "win32":
            return 1.0
        try:
            from ctypes import wintypes

            user32, gdi32, _ = _get_win32_libs()
            if hwnd and hasattr(user32, "GetDpiForWindow"):
                dpi = user32.GetDpiForWindow(wintypes.HWND(hwnd))
                if dpi > 0:
                    return dpi / 96.0
            hdc = user32.GetDC(None)
            if hdc:
                try:
                    dpi = gdi32.GetDeviceCaps(hdc, 88)  # LOGPIXELSX
                    if dpi > 0:
                        return dpi / 96.0
                finally:
                    user32.ReleaseDC(None, hdc)
        except Exception:
            pass
        return 1.0

    def _ensure_uia(self):
        if self._uia is not None:
            return self._uia
        if self._uia_failed or sys.platform != "win32":
            return None
        try:
            import comtypes
            import comtypes.client

            try:
                comtypes.CoInitialize()
            except Exception:
                pass
            mod = comtypes.client.GetModule("UIAutomationCore.dll")
            uia = comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=mod.IUIAutomation,
            )
            self._uia_mod = mod
            self._uia = uia
            return uia
        except Exception as exc:
            logger.debug("IUIAutomation initialization unavailable: %s", exc)
            self._uia_failed = True
            return None

    def find_start_button_rect(self, tray_hwnd: int) -> Rect | None:
        """Query the Start button bounding rectangle inside Shell_TrayWnd using UIA."""
        if sys.platform != "win32" or not tray_hwnd:
            return None
        uia = self._ensure_uia()
        if not uia:
            return None

        try:
            root = uia.ElementFromHandle(tray_hwnd)
            if not root:
                return None

            # Primary: AutomationId == "StartButton"
            cond_id = uia.CreatePropertyCondition(UIA_AUTOMATION_ID_PROPERTY_ID, "StartButton")
            elem = root.FindFirst(TREESCOPE_DESCENDANTS, cond_id)

            # Fallback: Button with Name in ("Start", "开始")
            # Note: comtypes returns a false-valued NULL COM pointer (bool(elem) == False, elem is not None)
            if not elem:
                cond_btn = uia.CreatePropertyCondition(
                    UIA_CONTROL_TYPE_PROPERTY_ID, UIA_CONTROL_TYPE_BUTTON
                )
                cond_en = uia.CreatePropertyCondition(UIA_NAME_PROPERTY_ID, "Start")
                cond_zh = uia.CreatePropertyCondition(UIA_NAME_PROPERTY_ID, "开始")
                cond_names = uia.CreateOrCondition(cond_en, cond_zh)
                cond_fallback = uia.CreateAndCondition(cond_btn, cond_names)
                elem = root.FindFirst(TREESCOPE_DESCENDANTS, cond_fallback)

            if not elem:
                return None

            br = elem.CurrentBoundingRectangle
            rect = Rect(int(br.left), int(br.top), int(br.right), int(br.bottom))
            if rect.width <= 0 or rect.height <= 0:
                return None
            return rect
        except Exception as exc:
            logger.debug("UIA StartButton lookup failed: %s", exc)
            return None

    def get_primary_screen_size(self) -> tuple[int, int]:
        if sys.platform != "win32":
            return (1920, 1080)
        try:
            user32, _, _ = _get_win32_libs()
            w = int(user32.GetSystemMetrics(SM_CXSCREEN))
            h = int(user32.GetSystemMetrics(SM_CYSCREEN))
            if w > 0 and h > 0:
                return (w, h)
        except Exception:
            pass
        return (1920, 1080)

    def get_dock_rect(
        self,
        strip_width: int,
        strip_height: int,
        *,
        user_offset_x: int = 0,
        dock_mode: str = "auto",
    ) -> DockRect:
        """Discover current Windows 11 taskbar layout and compute strip DockRect."""
        if sys.platform != "win32":
            return compute_dock_rect(
                strip_width=strip_width,
                strip_height=strip_height,
                tray_rect=None,
                start_rect=None,
                notify_rect=None,
                user_offset_x=user_offset_x,
                dock_mode=dock_mode,
            )

        from ctypes import wintypes

        user32, _, _ = _get_win32_libs()
        tray_hwnd = int(user32.FindWindowW("Shell_TrayWnd", None) or 0)
        tray_rect = self._get_rect_for_hwnd(tray_hwnd)
        if tray_rect is None:
            return compute_dock_rect(
                strip_width=strip_width,
                strip_height=strip_height,
                tray_rect=None,
                start_rect=None,
                notify_rect=None,
                user_offset_x=user_offset_x,
                dock_mode=dock_mode,
                fallback_screen_size=self.get_primary_screen_size(),
            )

        dpi_scale = self.get_dpi_scale_for_hwnd(tray_hwnd)
        taskbar_al = read_taskbar_alignment(1)

        start_rect: Rect | None = None
        mode_norm = (dock_mode or "auto").strip().lower()
        if mode_norm in ("auto", "auto_start") and taskbar_al != 0:
            now = time.monotonic()
            tray_key = (tray_hwnd, tray_rect)
            if (
                self._cached_tray_key == tray_key
                and (now - self._cached_start_at) < self._uia_cache_ttl_s
            ):
                start_rect = self._cached_start_rect
            else:
                start_rect = self.find_start_button_rect(tray_hwnd)
                self._cached_tray_key = tray_key
                self._cached_start_rect = start_rect
                self._cached_start_at = now

        notify_hwnd = int(
            user32.FindWindowExW(wintypes.HWND(tray_hwnd), None, "TrayNotifyWnd", None) or 0
        )
        notify_rect = self._get_rect_for_hwnd(notify_hwnd)

        return compute_dock_rect(
            strip_width=strip_width,
            strip_height=strip_height,
            tray_rect=tray_rect,
            start_rect=start_rect,
            notify_rect=notify_rect,
            taskbar_al=taskbar_al,
            user_offset_x=user_offset_x,
            dock_mode=dock_mode,
            dpi_scale=dpi_scale,
            fallback_screen_size=self.get_primary_screen_size(),
        )


def apply_taskbar_window_styles(hwnd: int) -> None:
    """Apply WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST without activating."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        from ctypes import wintypes

        user32, _, _ = _get_win32_libs()
        h_wnd = wintypes.HWND(hwnd)
        ex_style = int(user32.GetWindowLongW(h_wnd, GWL_EXSTYLE))
        new_style = (ex_style | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST) & ~WS_EX_APPWINDOW
        if new_style != ex_style:
            user32.SetWindowLongW(h_wnd, GWL_EXSTYLE, new_style)
        user32.SetWindowPos(
            h_wnd,
            wintypes.HWND(HWND_TOPMOST),
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
    except Exception as exc:
        logger.debug("apply_taskbar_window_styles failed: %s", exc)


def position_taskbar_window(hwnd: int, dock_rect: DockRect, *, show: bool = False) -> None:
    """Move/resize an existing window to ``dock_rect`` and keep HWND_TOPMOST gently."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        from ctypes import wintypes

        user32, _, _ = _get_win32_libs()
        flags = SWP_NOACTIVATE
        if show:
            flags |= SWP_SHOWWINDOW
        user32.SetWindowPos(
            wintypes.HWND(hwnd),
            wintypes.HWND(HWND_TOPMOST),
            int(dock_rect.x),
            int(dock_rect.y),
            int(dock_rect.width),
            int(dock_rect.height),
            flags,
        )
    except Exception as exc:
        logger.debug("position_taskbar_window failed: %s", exc)


def reassert_topmost(hwnd: int) -> None:
    """Gently re-assert HWND_TOPMOST without moving, resizing, or activating."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        from ctypes import wintypes

        user32, _, _ = _get_win32_libs()
        user32.SetWindowPos(
            wintypes.HWND(hwnd),
            wintypes.HWND(HWND_TOPMOST),
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
        )
    except Exception:
        pass


def is_fullscreen_active(ignore_hwnds: set[int] | None = None) -> bool:
    """Return True if a fullscreen app or presentation mode is currently active."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32, _, shell32 = _get_win32_libs()
        tray_hwnd = int(user32.FindWindowW("Shell_TrayWnd", None) or 0)
        fg = int(user32.GetForegroundWindow() or 0)
        if not tray_hwnd and not fg:
            return False

        state = ctypes.c_int(0)
        hr = shell32.SHQueryUserNotificationState(ctypes.byref(state))
        if hr == 0 and state.value in (
            QUNS_BUSY,
            QUNS_RUNNING_D3D_FULL_SCREEN,
            QUNS_PRESENTATION_MODE,
        ):
            return True

        if not fg or (ignore_hwnds and fg in ignore_hwnds):
            return False

        h_fg = wintypes.HWND(fg)
        if user32.IsIconic(h_fg) or not user32.IsWindowVisible(h_fg):
            return False

        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(h_fg, cls_buf, 128)
        if cls_buf.value in _SHELL_IGNORE_CLASSES:
            return False

        fg_rect = wintypes.RECT()
        if not user32.GetWindowRect(h_fg, ctypes.byref(fg_rect)):
            return False

        hmon = user32.MonitorFromWindow(h_fg, MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return False

        class MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return False

        mon = mi.rcMonitor
        return (
            fg_rect.left <= mon.left
            and fg_rect.top <= mon.top
            and fg_rect.right >= mon.right
            and fg_rect.bottom >= mon.bottom
        )
    except Exception:
        return False
