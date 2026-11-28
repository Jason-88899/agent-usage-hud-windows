"""Read-only adapter for ChatGPT Desktop / Codex CLI local sessions and rate limits."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time
from typing import Any, TextIO

from ..models import (
    AgentSnapshot,
    AgentStatus,
    BalanceInfo,
    ModelFamilyUsage,
    QuotaWindow,
    TaskItem,
    TokenBreakdown,
)
from .base import (
    BaseAgentAdapter,
    FileCache,
    check_running_processes,
    decode_jwt_email,
    format_reset_countdown,
    local_midnight_epoch,
    open_sqlite_readonly,
    parse_timestamp_sec,
    read_zstd_lines,
    safe_int,
    sanitize_title,
)

CODEX_PROCESS_NAMES = {
    "ChatGPT.exe",
    "codex.exe",
    "codex-code-mode-host.exe",
}


# Limit account requests independently of the HUD repaint interval.
LIVE_QUOTA_REFRESH_SECONDS = 60.0
LOCAL_QUOTA_MAX_AGE_SECONDS = 15 * 60.0


def _codex_executables() -> list[str]:
    """Find the CLI on PATH and the bundled Windows Codex desktop CLI."""
    cli = shutil.which("codex.exe" if os.name == "nt" else "codex")
    candidates = [cli] if cli else []
    program_files = os.environ.get("ProgramFiles")
    if os.name == "nt" and program_files:
        folder = Path(program_files) / "WindowsApps"
        try:
            packages = sorted(
                folder.glob("OpenAI.Codex_*"),
                key=lambda path: tuple(int(part) for part in path.name.split("_")[1].split(".")),
                reverse=True,
            )
            candidates.extend(
                str(package / "app" / "resources" / "codex.exe") for package in packages
            )
        except (OSError, ValueError):
            pass
    return candidates


def _fetch_live_rate_limits(codex_home: Path) -> dict[str, Any] | None:
    """Read account quota over Codex App Server stdio without starting a turn."""
    for executable in _codex_executables():
        try:
            process = subprocess.Popen(
                [executable, "app-server"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "CODEX_HOME": str(codex_home)},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            continue

        responses: queue.Queue[dict[str, Any] | None] = queue.Queue()

        def read_responses(stream: TextIO) -> None:
            try:
                for line in stream:
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(message, dict) and message.get("id") in (1, 2):
                        responses.put(message)
            except OSError:
                pass
            finally:
                responses.put(None)

        def send(message: dict[str, Any]) -> None:
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()

        reader = None
        try:
            if process.stdin is None or process.stdout is None:
                continue
            reader = threading.Thread(target=read_responses, args=(process.stdout,), daemon=True)
            reader.start()
            send({
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "win-agent-hud", "version": "1.0.0"}},
            })
            initialized = responses.get(timeout=4)
            if not initialized or initialized.get("id") != 1 or "result" not in initialized:
                continue
            send({"method": "initialized"})
            send({"id": 2, "method": "account/rateLimits/read"})
            response = responses.get(timeout=8)
            result = response.get("result") if response and response.get("id") == 2 else None
            if isinstance(result, dict):
                limits = result.get("rateLimits")
                by_id = result.get("rateLimitsByLimitId")
                if isinstance(limits, dict):
                    limits = dict(limits)
                    if isinstance(by_id, dict) and by_id:
                        limits["rateLimitsByLimitId"] = by_id
                    return limits
                if isinstance(by_id, dict) and by_id:
                    return {"rateLimitsByLimitId": by_id}
        except (OSError, queue.Empty):
            pass
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            if reader is not None:
                reader.join()
            if process.stdin is not None:
                process.stdin.close()
            if process.stdout is not None:
                process.stdout.close()
    return None


@dataclass
class _CodexTokenEvent:
    ts: float
    model: str
    tokens: TokenBreakdown


@dataclass
class _CodexRolloutSummary:
    session_id: str
    segment_name: str
    title: str
    model: str | None
    updated_at: float
    is_active_turn: bool
    last_outcome: str | None
    events: list[_CodexTokenEvent] = field(default_factory=list)
    latest_rate_limits: tuple[float, dict[str, Any]] | None = None


def _rollout_segment_name(path: Path) -> str:
    """Return canonical rollout filename without .zst/.zstd for deduplication."""
    name = path.name
    for suffix in (".zstd", ".zst"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name


def _read_lines(path: Path) -> list[str]:
    if path.name.endswith((".zst", ".zstd")):
        return read_zstd_lines(path)
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _parse_rollout_file(path: Path) -> _CodexRolloutSummary:
    lines = _read_lines(path)
    segment = _rollout_segment_name(path)
    session_id = segment
    title = ""
    current_model: str | None = None
    updated_at = 0.0
    is_active_turn = False
    last_outcome: str | None = None
    events: list[_CodexTokenEvent] = []
    latest_rate_limits: tuple[float, dict[str, Any]] | None = None

    inherited_through: int | None = None
    prev_total: tuple[int, int, int, int] | None = None

    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue

        ts = parse_timestamp_sec(obj.get("timestamp"))
        if ts is not None and ts > updated_at:
            updated_at = ts

        kind = obj.get("type")
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            payload = {}

        if kind == "session_meta":
            sid = payload.get("id")
            if isinstance(sid, str) and sid.strip():
                session_id = sid.strip()
            cwd = payload.get("cwd")
            if isinstance(cwd, str) and cwd.strip() and not title:
                title = Path(cwd.strip()).name or cwd.strip()
            inh = payload.get("subagent_history_start_ordinal")
            if isinstance(inh, int) and inh >= 0:
                inherited_through = inh
            continue

        # Skip inherited fork history lines when ordinal is present.
        ordinal = obj.get("ordinal")
        if inherited_through is not None and isinstance(ordinal, int) and ordinal < inherited_through:
            continue

        if kind == "turn_context":
            model = payload.get("model")
            if isinstance(model, str) and model.strip():
                current_model = model.strip()
            continue

        if kind != "event_msg":
            continue

        ev_type = payload.get("type")
        if ev_type == "task_started":
            is_active_turn = True
            last_outcome = None
        elif ev_type == "task_complete":
            is_active_turn = False
            err = payload.get("error")
            last_outcome = "failed" if (err is not None and err != "") else "completed"
        elif ev_type == "turn_aborted":
            is_active_turn = False
            last_outcome = "interrupted"
        elif ev_type == "token_count":
            ev_ts = ts or updated_at
            rl = payload.get("rate_limits")
            if isinstance(rl, dict) and (
                isinstance(rl.get("primary"), dict)
                or isinstance(rl.get("secondary"), dict)
                or isinstance(rl.get("rateLimitsByLimitId"), dict)
                or isinstance(rl.get("rate_limits_by_limit_id"), dict)
            ):
                if latest_rate_limits is None or ev_ts >= latest_rate_limits[0]:
                    latest_rate_limits = (ev_ts, rl)

            info = payload.get("info")
            if not isinstance(info, dict):
                continue
            total = info.get("total_token_usage")
            last = info.get("last_token_usage")

            raw_in = raw_cached = raw_out = raw_reas = 0
            if isinstance(total, dict) and "input_tokens" in total and "output_tokens" in total:
                cur = (
                    safe_int(total.get("input_tokens")),
                    safe_int(total.get("cached_input_tokens")),
                    safe_int(total.get("output_tokens")),
                    safe_int(total.get("reasoning_output_tokens")),
                )
                reset = prev_total is not None and (
                    cur[0] < prev_total[0] or cur[2] < prev_total[2] or cur[1] < prev_total[1]
                )
                if prev_total is not None and not reset:
                    raw_in = max(0, cur[0] - prev_total[0])
                    raw_cached = max(0, cur[1] - prev_total[1])
                    raw_out = max(0, cur[2] - prev_total[2])
                    raw_reas = max(0, cur[3] - prev_total[3])
                elif isinstance(last, dict):
                    raw_in = safe_int(last.get("input_tokens"))
                    raw_cached = safe_int(last.get("cached_input_tokens"))
                    raw_out = safe_int(last.get("output_tokens"))
                    raw_reas = safe_int(last.get("reasoning_output_tokens"))
                else:
                    raw_in, raw_cached, raw_out, raw_reas = cur
                prev_total = cur
            elif isinstance(last, dict):
                raw_in = safe_int(last.get("input_tokens"))
                raw_cached = safe_int(last.get("cached_input_tokens"))
                raw_out = safe_int(last.get("output_tokens"))
                raw_reas = safe_int(last.get("reasoning_output_tokens"))
            else:
                continue

            if raw_in == 0 and raw_out == 0 and raw_cached == 0 and raw_reas == 0:
                continue

            # Codex output_tokens includes reasoning_output_tokens by default.
            includes_reasoning = info.get("last_usage_includes_reasoning", True)
            if includes_reasoning:
                reas = min(raw_reas, raw_out)
                out = raw_out - reas
            else:
                reas = raw_reas
                out = raw_out

            events.append(
                _CodexTokenEvent(
                    ts=ev_ts,
                    model=current_model or "codex",
                    tokens=TokenBreakdown(
                        input_tokens=raw_in,
                        cached_tokens=raw_cached,
                        output_tokens=out,
                        reasoning_tokens=reas,
                    ),
                )
            )

    if updated_at == 0.0:
        try:
            updated_at = path.stat().st_mtime
        except OSError:
            updated_at = 0.0

    return _CodexRolloutSummary(
        session_id=session_id,
        segment_name=segment,
        title=sanitize_title(title) or f"Session {session_id[:8]}",
        model=current_model,
        updated_at=updated_at,
        is_active_turn=is_active_turn,
        last_outcome=last_outcome,
        events=events,
        latest_rate_limits=latest_rate_limits,
    )


def _format_window_label(limit_name: str | None, window_minutes: Any, slot: str) -> str:
    mins = safe_int(window_minutes)
    if mins == 300:
        period = "5h"
    elif mins == 10080:
        period = "7d"
    elif mins >= 1440 and mins % 1440 == 0:
        period = f"{mins // 1440}d"
    elif mins >= 60 and mins % 60 == 0:
        period = f"{mins // 60}h"
    elif mins > 0:
        period = f"{mins}m"
    else:
        period = "Primary" if slot == "primary" else "Secondary"

    if limit_name and limit_name.lower() != "codex":
        return f"{limit_name} {period}"
    return period


def _parse_rate_limits(
    rl: dict[str, Any], now: float
) -> tuple[list[QuotaWindow], list[BalanceInfo], str | None]:
    quotas: list[QuotaWindow] = []
    balances: list[BalanceInfo] = []
    plan_type: str | None = None

    buckets: list[tuple[str, dict[str, Any]]] = []
    by_id = rl.get("rateLimitsByLimitId") or rl.get("rate_limits_by_limit_id")
    if isinstance(by_id, dict) and by_id:
        for k in sorted(by_id.keys(), key=lambda x: (x != "codex", x)):
            if isinstance(by_id[k], dict):
                buckets.append((k, by_id[k]))
    else:
        lid = str(rl.get("limit_id") or rl.get("limitId") or "codex")
        buckets.append((lid, rl))

    for bucket_id, bucket in buckets:
        if not plan_type:
            pt = bucket.get("plan_type") or bucket.get("planType")
            if isinstance(pt, str) and pt.strip():
                plan_type = pt.strip()

        limit_name = bucket.get("limit_name") or bucket.get("limitName")
        if not isinstance(limit_name, str) or not limit_name.strip():
            limit_name = None if bucket_id == "codex" else bucket_id

        for slot in ("primary", "secondary"):
            win = bucket.get(slot)
            if not isinstance(win, dict):
                continue
            raw_used = win.get("used_percent")
            if raw_used is None:
                raw_used = win.get("usedPercent")
            if raw_used is None or isinstance(raw_used, bool):
                continue
            try:
                used = float(raw_used)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(used):
                continue
            used = max(0.0, min(100.0, used))
            remaining = 100.0 - used
            resets_epoch = parse_timestamp_sec(win.get("resets_at") or win.get("resetsAt"))
            if resets_epoch is not None and resets_epoch <= now:
                continue
            resets_iso, reset_text = format_reset_countdown(resets_epoch, now)
            win_mins = win.get("window_minutes")
            if win_mins is None:
                win_mins = win.get("windowDurationMins")
            quotas.append(
                QuotaWindow(
                    label=_format_window_label(limit_name, win_mins, slot),
                    used_percent=round(used, 1),
                    remaining_percent=round(remaining, 1),
                    resets_at=resets_iso,
                    reset_in_text=reset_text,
                )
            )

    credits = rl.get("credits")
    if isinstance(credits, dict):
        has_credits = bool(credits.get("has_credits") or credits.get("hasCredits"))
        unlimited = bool(credits.get("unlimited"))
        raw_bal = credits.get("balance")
        amount = 0.0
        try:
            if raw_bal is not None:
                amount = float(raw_bal)
        except (TypeError, ValueError):
            amount = 0.0
        if has_credits or unlimited or amount > 0:
            balances.append(
                BalanceInfo(
                    currency="USD",
                    amount=amount,
                    available=True,
                    label="Codex Credits (Unlimited)" if unlimited else "Codex Credits",
                )
            )

    return quotas, balances, plan_type


class CodexAdapter(BaseAgentAdapter):
    """Read-only adapter for ChatGPT Desktop and Codex CLI local telemetry."""

    agent_id = "openai"
    display_name = "ChatGPT / Codex"

    def __init__(self, codex_home: Path | None = None) -> None:
        self._codex_home = codex_home or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        self._file_cache: FileCache[_CodexRolloutSummary] = FileCache(max_entries=2048)
        self._next_quota_check = float("-inf")
        self._live_rate_limits: dict[str, Any] | None = None

    def _read_account_email(self) -> str | None:
        auth_path = self._codex_home / "auth.json"
        if not auth_path.exists():
            return None
        try:
            data = json.loads(auth_path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        tokens = data.get("tokens")
        if isinstance(tokens, dict):
            return decode_jwt_email(tokens.get("id_token"))
        return None

    def _read_sqlite_titles(self) -> dict[str, tuple[str, str | None, float]]:
        """Read non-secret thread titles/models from state_5.sqlite (mode=ro)."""
        out: dict[str, tuple[str, str | None, float]] = {}
        db_path = self._codex_home / "state_5.sqlite"
        con = open_sqlite_readonly(db_path)
        if con is None:
            return out
        try:
            rows = con.execute(
                "SELECT id, title, model, updated_at FROM threads ORDER BY updated_at DESC LIMIT 64"
            ).fetchall()
            for sid, title, model, updated_at in rows:
                if isinstance(sid, str) and sid:
                    t_str = sanitize_title(title) if isinstance(title, str) else ""
                    m_str = model.strip() if isinstance(model, str) and model.strip() else None
                    u_ts = parse_timestamp_sec(updated_at) or 0.0
                    out[sid] = (t_str, m_str, u_ts)
        except Exception:
            pass
        finally:
            con.close()
        return out

    def _read_global_state_ok(self) -> bool:
        """Probe .codex-global-state.sqlite in read-only mode if present."""
        db_path = self._codex_home / ".codex-global-state.sqlite"
        con = open_sqlite_readonly(db_path)
        if con is None:
            return False
        try:
            con.execute("SELECT 1 FROM settings LIMIT 1").fetchone()
            return True
        except Exception:
            return False
        finally:
            con.close()

    def _discover_rollout_files(self) -> list[Path]:
        """Find rollout files under sessions/ and archived_sessions/, deduplicated by segment."""
        by_segment: dict[str, Path] = {}
        sessions_dir = self._codex_home / "sessions"
        if sessions_dir.exists():
            for pat in ("*.jsonl", "*.jsonl.zst", "*.jsonl.zstd"):
                try:
                    for p in sessions_dir.rglob(pat):
                        if p.is_file():
                            seg = _rollout_segment_name(p)
                            # Prefer uncompressed .jsonl over .zst if both exist
                            existing = by_segment.get(seg)
                            if existing is None or (existing.name.endswith((".zst", ".zstd")) and p.name.endswith(".jsonl")):
                                by_segment[seg] = p
                except OSError:
                    pass

        archived_dir = self._codex_home / "archived_sessions"
        if archived_dir.exists():
            for pat in ("*.jsonl", "*.jsonl.zst", "*.jsonl.zstd"):
                try:
                    for p in archived_dir.glob(pat):
                        if p.is_file():
                            seg = _rollout_segment_name(p)
                            if seg not in by_segment:
                                by_segment[seg] = p
                except OSError:
                    pass

        return list(by_segment.values())

    def collect(self, now: float | None = None) -> AgentSnapshot:
        cur_now = now if now is not None else time.time()
        is_running = check_running_processes(CODEX_PROCESS_NAMES)

        if not self._codex_home.exists():
            return AgentSnapshot(
                agent_id=self.agent_id,
                display_name=self.display_name,
                status=AgentStatus.IDLE if is_running else AgentStatus.OFFLINE,
                is_running=is_running,
                notice="Codex local directory (~/.codex) not found.",
                last_updated=cur_now,
            )

        files = self._discover_rollout_files()
        active_keys = {str(p) for p in files}
        self._file_cache.prune_missing(active_keys)

        summaries: list[_CodexRolloutSummary] = []
        for path in files:
            parsed = self._file_cache.get_or_load(path, _parse_rollout_file)
            if parsed is not None:
                summaries.append(parsed)

        sqlite_meta = self._read_sqlite_titles()
        _ = self._read_global_state_ok()

        midnight = local_midnight_epoch(cur_now)
        cutoff_24h = cur_now - 86400.0
        cutoff_7d = cur_now - 7 * 86400.0

        tokens_today = TokenBreakdown()
        tokens_24h = TokenBreakdown()
        tokens_7d = TokenBreakdown()
        tokens_total = TokenBreakdown()
        per_model_total: dict[str, TokenBreakdown] = {}

        latest_rl: tuple[float, dict[str, Any]] | None = None
        any_active_recent = False
        any_done_recent = False

        # Merge events across segments sharing the same session_id for TaskItem list.
        # Compare segment timestamps directly so db_info[2] tie-breaking never lets an
        # older segment overwrite a newer segment's status/model.
        session_tasks: dict[str, tuple[float, int, TaskItem]] = {}

        for s in summaries:
            if s.latest_rate_limits is not None:
                if latest_rl is None or s.latest_rate_limits[0] >= latest_rl[0]:
                    latest_rl = s.latest_rate_limits

            seg_tokens = 0
            for ev in s.events:
                seg_tokens += ev.tokens.total_tokens
                tokens_total.add_in_place(ev.tokens)
                if ev.ts >= midnight:
                    tokens_today.add_in_place(ev.tokens)
                if ev.ts >= cutoff_24h:
                    tokens_24h.add_in_place(ev.tokens)
                if ev.ts >= cutoff_7d:
                    tokens_7d.add_in_place(ev.tokens)

                m_bucket = per_model_total.get(ev.model)
                if m_bucket is None:
                    m_bucket = TokenBreakdown()
                    per_model_total[ev.model] = m_bucket
                m_bucket.add_in_place(ev.tokens)

            db_info = sqlite_meta.get(s.session_id)
            task_title = (db_info[0] if db_info and db_info[0] else s.title) or f"Session {s.session_id[:8]}"
            task_model = s.model or (db_info[1] if db_info else None)
            task_updated = max(s.updated_at, db_info[2] if db_info else 0.0)

            if s.is_active_turn and (cur_now - s.updated_at) <= 180.0 and is_running:
                t_status = AgentStatus.WORKING
            elif s.last_outcome == "failed":
                t_status = AgentStatus.WARNING
            elif s.last_outcome == "completed":
                t_status = AgentStatus.DONE
            else:
                t_status = AgentStatus.IDLE

            prev = session_tasks.get(s.session_id)
            if prev is None:
                session_tasks[s.session_id] = (
                    s.updated_at,
                    seg_tokens,
                    TaskItem(
                        session_id=s.session_id,
                        title=task_title,
                        status=t_status,
                        model=task_model,
                        updated_at=task_updated,
                        detail=f"{seg_tokens:,} tok" if seg_tokens else "",
                    ),
                )
            else:
                prev_seg_ts, prev_toks, prev_item = prev
                combined_toks = prev_toks + seg_tokens
                if s.updated_at >= prev_seg_ts:
                    newer_item = TaskItem(
                        session_id=s.session_id,
                        title=task_title,
                        status=t_status,
                        model=task_model or prev_item.model,
                        updated_at=max(task_updated, prev_item.updated_at),
                        detail=f"{combined_toks:,} tok" if combined_toks else "",
                    )
                    session_tasks[s.session_id] = (s.updated_at, combined_toks, newer_item)
                else:
                    prev_item.updated_at = max(prev_item.updated_at, task_updated)
                    prev_item.detail = f"{combined_toks:,} tok" if combined_toks else ""
                    session_tasks[s.session_id] = (prev_seg_ts, combined_toks, prev_item)

        quotas: list[QuotaWindow] = []
        balances: list[BalanceInfo] = []
        plan_type: str | None = None
        if cur_now >= self._next_quota_check:
            self._next_quota_check = cur_now + LIVE_QUOTA_REFRESH_SECONDS
            self._live_rate_limits = _fetch_live_rate_limits(self._codex_home)
        if self._live_rate_limits is not None:
            quotas, balances, plan_type = _parse_rate_limits(self._live_rate_limits, cur_now)

        using_local_quota = False
        if not quotas and latest_rl is not None:
            logged_quotas, logged_balances, logged_plan = _parse_rate_limits(latest_rl[1], cur_now)
            plan_type = plan_type or logged_plan
            if 0 <= cur_now - latest_rl[0] <= LOCAL_QUOTA_MAX_AGE_SECONDS:
                quotas = [q for q in logged_quotas if q.resets_at is not None]
                balances = balances or logged_balances
                using_local_quota = bool(quotas)

        email = self._read_account_email()
        if email and plan_type:
            account_label = f"{email} ({plan_type.title()})"
        elif email:
            account_label = email
        elif plan_type:
            account_label = f"Codex ({plan_type.title()})"
        else:
            account_label = None

        gpt_family = ModelFamilyUsage(
            family="GPT",
            tokens=TokenBreakdown(
                input_tokens=tokens_total.input_tokens,
                cached_tokens=tokens_total.cached_tokens,
                output_tokens=tokens_total.output_tokens,
                reasoning_tokens=tokens_total.reasoning_tokens,
            ),
            models=per_model_total,
        )

        any_active_recent = any(item.status == AgentStatus.WORKING for _, _, item in session_tasks.values())
        any_done_recent = any(
            item.status == AgentStatus.DONE and (cur_now - seg_ts) <= 300.0
            for seg_ts, _, item in session_tasks.values()
        )

        sorted_tasks = sorted(
            (item for _, _, item in session_tasks.values()),
            key=lambda t: t.updated_at,
            reverse=True,
        )[:8]

        high_quota = any(q.used_percent >= 90.0 for q in quotas)
        if any_active_recent:
            status = AgentStatus.WORKING
        elif high_quota:
            status = AgentStatus.WARNING
        elif any_done_recent and is_running:
            status = AgentStatus.DONE
        elif is_running:
            status = AgentStatus.IDLE
        else:
            status = AgentStatus.OFFLINE

        notice = None
        if using_local_quota:
            notice = "Live quota unavailable. Showing the latest local session snapshot."
        elif not quotas:
            notice = "Current Codex quota unavailable. Waiting for a fresh account or session reading."

        return AgentSnapshot(
            agent_id=self.agent_id,
            display_name=self.display_name,
            status=status,
            is_running=is_running,
            tokens_today=tokens_today,
            tokens_24h=tokens_24h,
            tokens_7d=tokens_7d,
            tokens_total=tokens_total,
            model_families=[gpt_family] if tokens_total.total_tokens > 0 or per_model_total else [],
            quotas=quotas,
            balances=balances,
            tasks=sorted_tasks,
            account_label=account_label,
            notice=notice,
            last_updated=cur_now,
        )
