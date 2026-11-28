"""Base adapter interface, shared time/process/JSON utilities, and mtime/size file cache."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import ssl
import subprocess
import time
from typing import Any, Callable, Generic, TypeVar
import urllib.error
import urllib.request

from ..models import AgentSnapshot, TokenBreakdown

T = TypeVar("T")

_WINDOWS_CREATE_NO_WINDOW = 0x08000000


class FileCache(Generic[T]):
    """In-memory mtime/size-keyed cache for incremental polling."""

    def __init__(self, max_entries: int = 2048) -> None:
        self._entries: dict[str, tuple[int, int, T]] = {}
        self._max_entries = max_entries

    def get_or_load(self, path: Path, loader: Callable[[Path], T]) -> T | None:
        """Return cached value if (mtime_ns, size) match, else invoke loader."""
        try:
            st = path.stat()
        except OSError:
            return None
        key = str(path)
        sig = (st.st_mtime_ns, st.st_size)
        cached = self._entries.get(key)
        if cached is not None and cached[0] == sig[0] and cached[1] == sig[1]:
            return cached[2]
        try:
            value = loader(path)
        except OSError:
            return cached[2] if cached is not None else None
        if len(self._entries) >= self._max_entries:
            # Drop oldest inserted entry to keep memory bounded.
            first_key = next(iter(self._entries))
            del self._entries[first_key]
        self._entries[key] = (sig[0], sig[1], value)
        return value

    def prune_missing(self, active_paths: set[str]) -> None:
        """Remove entries that no longer exist in the current scan."""
        stale = [k for k in self._entries if k not in active_paths]
        for k in stale:
            del self._entries[k]


def parse_timestamp_sec(raw: Any) -> float | None:
    """Parse an ISO-8601 string or epoch int/float (sec or ms) into Unix seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            return None
        # Heuristic: values >= 1e11 are milliseconds (e.g. 1700000000000).
        if val >= 1e11:
            val /= 1000.0
        return val
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            val = float(s)
            if math.isfinite(val) and val > 0:
                return val / 1000.0 if val >= 1e11 else val
            return None
        except ValueError:
            pass
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
            return ts if math.isfinite(ts) else None
        except (ValueError, OverflowError):
            return None
    return None


def local_midnight_epoch(now: float | None = None) -> float:
    """Return Unix timestamp of today's local midnight."""
    ts = now if now is not None else time.time()
    local_dt = datetime.fromtimestamp(ts).astimezone()
    midnight = local_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.timestamp()


def format_reset_countdown(resets_at_epoch: float | None, now: float | None = None) -> tuple[str | None, str | None]:
    """Return (iso_utc_or_local_str, short_countdown_text) for a reset epoch."""
    if resets_at_epoch is None or resets_at_epoch <= 0:
        return None, None
    cur = now if now is not None else time.time()
    iso = datetime.fromtimestamp(resets_at_epoch, tz=timezone.utc).isoformat()
    delta = int(resets_at_epoch - cur)
    if delta <= 0:
        return iso, "now"
    days, rem = divmod(delta, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return iso, f"{days}d {hours}h"
    if hours > 0:
        return iso, f"{hours}h {mins}m"
    return iso, f"{max(1, mins)}m"


def safe_int(value: Any) -> int:
    """Convert numeric value to non-negative int safely."""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    try:
        n = int(value)
        return n if n > 0 else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def decode_jwt_email(jwt_token: str | None) -> str | None:
    """Extract only the non-secret 'email' claim from a JWT payload without verification or logging."""
    if not jwt_token or not isinstance(jwt_token, str):
        return None
    parts = jwt_token.split(".")
    if len(parts) < 2:
        return None
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + padding)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        email = data.get("email")
        if isinstance(email, str) and email.strip():
            return email.strip()
    except Exception:
        return None
    return None


def _configure_kernel32_pid_apis(kernel32: Any) -> None:
    """Configure explicit Win32 argtypes/restype to prevent 64-bit HANDLE truncation."""
    if getattr(kernel32, "_win_agent_hud_pid_configured", False):
        return
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32._win_agent_hud_pid_configured = True


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP redirects so credentials/tokens are never forwarded elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Redirect blocked ({code}) to prevent credential forwarding",
            headers,
            fp,
        )


def build_no_redirect_opener(
    ssl_context: ssl.SSLContext | None = None,
    disable_proxies: bool = False,
) -> urllib.request.OpenerDirector:
    """Build a urllib opener that refuses all HTTP redirects (and optionally bypasses proxies)."""
    handlers: list[urllib.request.BaseHandler] = [_NoRedirectHandler()]
    if disable_proxies:
        handlers.append(urllib.request.ProxyHandler({}))
    if ssl_context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ssl_context))
    return urllib.request.build_opener(*handlers)


def is_pid_alive(pid: int) -> bool:
    """Check whether a local OS process PID is alive without modifying it."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        _configure_kernel32_pid_apis(kernel32)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


_PROCESS_CACHE: tuple[float, set[str]] = (0.0, set())


def get_running_process_names(ttl_sec: float = 1.5) -> set[str]:
    """Return lowercased names of running OS processes, cached briefly per poll cycle."""
    global _PROCESS_CACHE
    now = time.monotonic()
    cached_at, cached_names = _PROCESS_CACHE
    if cached_names and (now - cached_at) < ttl_sec:
        return cached_names

    names: set[str] = set()
    used_psutil = False
    try:
        import psutil  # type: ignore

        for proc in psutil.process_iter(attrs=["name"]):
            pname = (proc.info.get("name") or "").lower()
            if pname:
                names.add(pname)
        used_psutil = True
    except Exception:
        used_psutil = False

    if not used_psutil and os.name == "nt":
        try:
            out = subprocess.check_output(
                ["tasklist", "/FO", "CSV", "/NH"],
                text=True,
                timeout=2.0,
                creationflags=_WINDOWS_CREATE_NO_WINDOW,
                stderr=subprocess.DEVNULL,
            )
            for line in out.splitlines():
                if not line.strip():
                    continue
                first_col = line.split(",", 1)[0].strip().strip('"').lower()
                if first_col:
                    names.add(first_col)
        except Exception:
            pass

    _PROCESS_CACHE = (now, names)
    return names


def check_running_processes(target_names: set[str]) -> bool:
    """Check if any process executable name (case-insensitive) is currently running."""
    wanted = {name.lower() for name in target_names}
    if not wanted:
        return False
    running = get_running_process_names()
    return bool(running & wanted)


def open_sqlite_readonly(db_path: Path) -> sqlite3.Connection | None:
    """Open a SQLite database strictly in read-only URI mode."""
    if not db_path.exists():
        return None
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        return sqlite3.connect(uri, uri=True, timeout=0.5)
    except Exception:
        return None


def make_zstd_decompressor():
    """Return a zstandard.ZstdDecompressor if installed, else None."""
    try:
        import zstandard  # type: ignore

        return zstandard.ZstdDecompressor()
    except Exception:
        return None


def read_zstd_lines(path: Path) -> list[str]:
    """Decompress a .zst/.zstd file safely to EOF, salvaging partial/unterminated frames."""
    dctx = make_zstd_decompressor()
    if dctx is None:
        return []
    lines: list[str] = []
    carry = b""
    try:
        with path.open("rb") as fh:
            with dctx.stream_reader(fh, closefd=False) as reader:
                while True:
                    try:
                        block = reader.read(65536)
                    except Exception:
                        # Salvage partial/unterminated frames cleanly.
                        break
                    if not block:
                        break
                    buf = carry + block
                    parts = buf.split(b"\n")
                    carry = parts.pop()
                    for raw_line in parts:
                        lines.append(raw_line.rstrip(b"\r").decode("utf-8", errors="replace"))
    except Exception:
        pass
    if carry:
        lines.append(carry.rstrip(b"\r").decode("utf-8", errors="replace"))
    return lines


def sanitize_title(raw: str | None, max_len: int = 64) -> str:
    """Compact whitespace and truncate task titles safely."""
    if not raw or not isinstance(raw, str):
        return ""
    compact = " ".join(raw.split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1].rstrip() + "…"


class BaseAgentAdapter:
    """Abstract base class for read-only agent telemetry adapters."""

    agent_id: str = ""
    display_name: str = ""

    def collect(self, now: float | None = None) -> AgentSnapshot:
        """Collect current read-only snapshot for this agent."""
        raise NotImplementedError
