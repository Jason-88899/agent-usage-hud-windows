"""Read-only adapter for Antigravity local transcripts, summaries DB, and quota RPC."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import ssl
import time
from typing import Any, Callable
import urllib.request

from ..models import (
    AgentSnapshot,
    AgentStatus,
    ModelFamilyUsage,
    QuotaWindow,
    TaskItem,
    TokenBreakdown,
)
from .base import (
    BaseAgentAdapter,
    FileCache,
    build_no_redirect_opener,
    check_running_processes,
    format_reset_countdown,
    is_pid_alive,
    local_midnight_epoch,
    open_sqlite_readonly,
    parse_timestamp_sec,
    safe_int,
    sanitize_title,
)

ANTIGRAVITY_PROCESS_NAMES = {
    "Antigravity.exe",
    "antigravity.exe",
    "agy.exe",
    "language_server.exe",
    "language_server_windows_x64.exe",
}

# Placeholder model IDs seen in Antigravity clientModelConfigs (from meter-core.js)
_PLACEHOLDER_MODEL_HINTS: dict[str, str] = {
    "m400": "claude-opus-5.5-low",
    "m401": "claude-opus-5.5-medium",
    "m402": "claude-opus-5.5-high",
    "m403": "claude-sonnet-5.5-low",
    "m404": "claude-sonnet-5.5-medium",
    "m405": "claude-sonnet-5.5-high",
    "m525": "gemini-4-hydrogen-high",
    "m526": "gemini-4-hydrogen-medium",
    "m527": "gemini-4-hydrogen-low",
    "m528": "gemini-4-hydrogen-xhigh",
    "m530": "gemini-4-hydrogen-high",
    "m531": "gemini-4-hydrogen-xhigh",
    "m532": "gemini-4-neon-high",
    "m533": "gemini-4-neon-medium",
    "m534": "gemini-4-neon-low",
    "m535": "gemini-4-neon-xhigh",
    "m537": "gemini-orchestrator-neon",
    "m578": "gemini-4-hydrogen",
    "m667": "gemini-orchestrator-carbon",
    "m668": "gemini-orchestrator-argon",
    "m669": "gemini-4-hydrogen-orchestrator",
    "m670": "gemini-4-carbon",
    "m681": "gemini-orchestrator-argon",
    "m417": "gemini-4-argon-high",
    "m418": "gemini-4-argon-medium",
    "m419": "gemini-4-argon-low",
    "m427": "gemini-4-carbon-high",
    "m437": "gemini-4-carbon-medium",
    "m438": "gemini-4-carbon-low",
    "m318": "gemini-3.8-flash-high",
    "m319": "gemini-3.8-flash-medium",
    "m320": "gemini-3.8-flash-low",
    "m322": "gemini-3.8-flash",
    "m198": "gemini-3.5-flash-lite",
    "m50": "gemini-3.1-flash-lite",
    "m18": "gemini-3-flash",
}

_GEMINI_RE = re.compile(r"(?:^|[/_\-\s.])(?:gemini|gemma)", re.IGNORECASE)
_GPT_RE = re.compile(
    r"(?:^|[/_\-\s.])(?:gpt|o1|o3|o4|chatgpt|codex)(?:$|[/_\-\s.0-9])",
    re.IGNORECASE,
)
_CLAUDE_RE = re.compile(r"(?:^|[/_\-\s.])(?:claude|sonnet|opus|haiku)", re.IGNORECASE)

REQUIRED_FAMILIES = ("Gemini", "GPT", "Claude Code")


def classify_model_family(model_name: str | None) -> str:
    """Classify a model identifier into 'Gemini', 'GPT', 'Claude Code', or 'Other'."""
    if not model_name or not isinstance(model_name, str):
        return "Other"
    raw = model_name.strip().lower()
    if not raw:
        return "Other"

    # Expand placeholder codes such as MODEL_PLACEHOLDER_M402 -> claude-opus-5.5-high
    ph = re.search(r"(?:model_placeholder_|placeholder[-_])?(m\d+)$", raw)
    normalized = _PLACEHOLDER_MODEL_HINTS.get(ph.group(1), raw) if ph else raw

    if _CLAUDE_RE.search(normalized):
        return "Claude Code"
    if _GEMINI_RE.search(normalized):
        return "Gemini"
    if _GPT_RE.search(normalized):
        return "GPT"
    return "Other"


@dataclass
class _AgTokenEvent:
    ts: float
    model: str
    tokens: TokenBreakdown


@dataclass
class _AgTranscriptSummary:
    session_id: str
    updated_at: float
    last_model: str | None
    last_status: str
    events: list[_AgTokenEvent] = field(default_factory=list)


def _parse_transcript_file(path: Path) -> _AgTranscriptSummary:
    # path is .../brain/<session_id>/.system_generated/logs/transcript.jsonl
    session_id = path.parent.parent.parent.name or path.stem
    updated_at = 0.0
    last_model: str | None = None
    last_status = ""
    events: list[_AgTokenEvent] = []

    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []

    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue

        ts = parse_timestamp_sec(obj.get("created_at") or obj.get("timestamp"))
        if ts is not None and ts > updated_at:
            updated_at = ts

        model_raw = obj.get("model") or obj.get("model_name") or obj.get("model_id")
        if isinstance(model_raw, str) and model_raw.strip():
            last_model = model_raw.strip()

        ev_type = obj.get("type")
        if isinstance(obj.get("status"), str):
            last_status = obj["status"]

        if ev_type != "PLANNER_RESPONSE":
            continue

        raw_in = safe_int(obj.get("input_tokens"))
        cached = safe_int(obj.get("cache_read_tokens"))
        raw_out = safe_int(obj.get("output_tokens"))
        raw_think = safe_int(obj.get("thinking_tokens"))

        if raw_in == 0 and cached == 0 and raw_out == 0 and raw_think == 0:
            continue

        # Antigravity transcript logs uncached input_tokens separately from cache_read_tokens.
        # Combine into input_tokens so TokenBreakdown.total_tokens stays accurate without
        # double-counting cached_tokens.
        total_in = raw_in + cached
        reasoning = min(raw_think, raw_out) if raw_think <= raw_out else raw_think
        out = max(0, raw_out - reasoning) if raw_think <= raw_out else raw_out

        ev_model = (
            model_raw.strip()
            if isinstance(model_raw, str) and model_raw.strip()
            else (last_model or "unknown")
        )
        events.append(
            _AgTokenEvent(
                ts=ts or updated_at,
                model=ev_model,
                tokens=TokenBreakdown(
                    input_tokens=total_in,
                    cached_tokens=cached,
                    output_tokens=out,
                    reasoning_tokens=reasoning,
                ),
            )
        )

    if updated_at == 0.0:
        try:
            updated_at = path.stat().st_mtime
        except OSError:
            updated_at = 0.0

    return _AgTranscriptSummary(
        session_id=session_id,
        updated_at=updated_at,
        last_model=last_model,
        last_status=last_status,
        events=events,
    )


def _default_rpc_call(origin: str, csrf_token: str, method: str, timeout: float = 1.5) -> dict[str, Any] | None:
    url = f"{origin}/exa.language_server_pb.LanguageServerService/{method}"
    req = urllib.request.Request(
        url,
        data=b"{}",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-codeium-csrf-token": csrf_token,
        },
        method="POST",
    )
    ctx = ssl._create_unverified_context() if origin.startswith("https://") else None
    opener = build_no_redirect_opener(ssl_context=ctx, disable_proxies=True)
    try:
        with opener.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def _parse_quotas_from_rpc(
    user_status: dict[str, Any] | None,
    quota_summary: dict[str, Any] | None,
    now: float,
) -> tuple[list[QuotaWindow], str | None]:
    quotas: list[QuotaWindow] = []
    account_label: str | None = None

    if isinstance(user_status, dict):
        us = user_status.get("userStatus") if isinstance(user_status.get("userStatus"), dict) else user_status
        email = us.get("email") if isinstance(us.get("email"), str) else ""
        user_tier = us.get("userTier")
        plan_status = us.get("planStatus")
        plan_info = plan_status.get("planInfo") if isinstance(plan_status, dict) else None
        raw_tier = (
            (user_tier.get("name") if isinstance(user_tier, dict) else None)
            or (plan_info.get("planName") if isinstance(plan_info, dict) else None)
            or ""
        )
        email = email.strip()
        tier = raw_tier.strip() if isinstance(raw_tier, str) else ""
        if email and tier:
            account_label = f"{email} ({tier})"
        elif email:
            account_label = email
        elif tier:
            account_label = tier

    # Prefer RetrieveUserQuotaSummary when present
    if isinstance(quota_summary, dict):
        resp = quota_summary.get("response") if isinstance(quota_summary.get("response"), dict) else quota_summary
        groups = resp.get("groups") if isinstance(resp, dict) else None
        if isinstance(groups, list):
            for group in groups:
                if not isinstance(group, dict):
                    continue
                gname = str(group.get("displayName") or group.get("name") or "")
                lower_g = gname.lower()
                if "gemini" in lower_g:
                    short_group = "Gemini"
                elif "claude" in lower_g or "gpt" in lower_g:
                    short_group = "Claude/GPT"
                else:
                    short_group = gname or "Quota"

                buckets = group.get("buckets")
                if not isinstance(buckets, list):
                    continue
                for bucket in buckets:
                    if not isinstance(bucket, dict):
                        continue
                    frac = bucket.get("remainingFraction")
                    if frac is None:
                        frac = bucket.get("remaining_fraction")
                    if frac is None or isinstance(frac, bool):
                        continue
                    try:
                        rem_frac = max(0.0, min(1.0, float(frac)))
                    except (TypeError, ValueError):
                        continue
                    rem_pct = round(rem_frac * 100.0, 1)
                    used_pct = round(100.0 - rem_pct, 1)
                    win = str(bucket.get("window") or "")
                    period = "7d" if win == "weekly" else ("5h" if win == "5h" else str(bucket.get("displayName") or win))
                    reset_epoch = parse_timestamp_sec(bucket.get("resetTime") or bucket.get("reset_time"))
                    resets_iso, reset_text = format_reset_countdown(reset_epoch, now)
                    quotas.append(
                        QuotaWindow(
                            label=f"{short_group} {period}".strip(),
                            used_percent=used_pct,
                            remaining_percent=rem_pct,
                            resets_at=resets_iso,
                            reset_in_text=reset_text,
                        )
                    )

    # Fallback to GetUserStatus clientModelConfigs if RetrieveUserQuotaSummary yielded nothing
    if not quotas and isinstance(user_status, dict):
        us = user_status.get("userStatus") if isinstance(user_status.get("userStatus"), dict) else user_status
        cascade_cfg = us.get("cascadeModelConfigData")
        configs = cascade_cfg.get("clientModelConfigs") if isinstance(cascade_cfg, dict) else None
        if not isinstance(configs, list):
            configs = []
        pools: dict[str, tuple[float, float | None]] = {}
        for cfg in configs:
            if not isinstance(cfg, dict):
                continue
            qi = cfg.get("quotaInfo")
            if not isinstance(qi, dict):
                continue
            frac = qi.get("remainingFraction")
            if frac is None or isinstance(frac, bool):
                continue
            try:
                rem_frac = max(0.0, min(1.0, float(frac)))
            except (TypeError, ValueError):
                continue
            moa = cfg.get("modelOrAlias")
            model_id = str((moa.get("model") if isinstance(moa, dict) else None) or "")
            label = str(cfg.get("label") or model_id)
            fam = classify_model_family(f"{model_id} {label}")
            pool_key = "Gemini" if fam == "Gemini" else ("Claude/GPT" if fam in ("Claude Code", "GPT") else label)
            used_pct = (1.0 - rem_frac) * 100.0
            reset_ep = parse_timestamp_sec(qi.get("resetTime"))
            if pool_key not in pools or used_pct > pools[pool_key][0]:
                pools[pool_key] = (used_pct, reset_ep)

        for pool_key, (used_pct, reset_ep) in pools.items():
            resets_iso, reset_text = format_reset_countdown(reset_ep, now)
            quotas.append(
                QuotaWindow(
                    label=pool_key,
                    used_percent=round(used_pct, 1),
                    remaining_percent=round(100.0 - used_pct, 1),
                    resets_at=resets_iso,
                    reset_in_text=reset_text,
                )
            )

    # Sort deterministically: 5h windows first, then 7d windows (Gemini before Claude/GPT),
    # preserving any extra buckets cleanly after.
    _quota_priority = {
        "Gemini 5h": 0,
        "Claude/GPT 5h": 1,
        "Gemini 7d": 2,
        "Claude/GPT 7d": 3,
    }
    quotas.sort(key=lambda q: _quota_priority.get(q.label, 4))

    return quotas, account_label


class AntigravityAdapter(BaseAgentAdapter):
    """Read-only adapter for Antigravity local sessions, DB, and language-server quota."""

    agent_id = "antigravity"
    display_name = "Antigravity"

    def __init__(
        self,
        antigravity_home: Path | None = None,
        local_rpc_fetcher: Callable[[], tuple[dict[str, Any] | None, dict[str, Any] | None]] | None = None,
        rpc_cache_ttl: float = 15.0,
    ) -> None:
        self._home = antigravity_home or (Path.home() / ".gemini" / "antigravity")
        self._file_cache: FileCache[_AgTranscriptSummary] = FileCache(max_entries=1024)
        self._local_rpc_fetcher = local_rpc_fetcher
        self._rpc_cache_ttl = rpc_cache_ttl
        self._rpc_cache: tuple[float, tuple[dict[str, Any] | None, dict[str, Any] | None]] | None = None

    def _fetch_local_rpc(self) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        if self._local_rpc_fetcher is not None:
            return self._local_rpc_fetcher()

        now_mono = time.monotonic()
        if self._rpc_cache is not None and (now_mono - self._rpc_cache[0]) < self._rpc_cache_ttl:
            return self._rpc_cache[1]

        daemon_dir = self._home / "daemon"
        if not daemon_dir.exists():
            return None, None

        hubs: list[tuple[float, dict[str, Any]]] = []
        try:
            for p in daemon_dir.glob("hub_*.json"):
                try:
                    st = p.stat()
                    obj = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                    if not isinstance(obj, dict):
                        continue
                    pid = obj.get("pid")
                    csrf = obj.get("csrfToken")
                    if not isinstance(pid, int) or not isinstance(csrf, str) or not csrf.strip():
                        continue
                    if not is_pid_alive(pid):
                        continue
                    hubs.append((st.st_mtime, obj))
                except Exception:
                    continue
        except OSError:
            return None, None

        hubs.sort(key=lambda x: x[0], reverse=True)
        for _, hub in hubs:
            csrf = str(hub["csrfToken"]).strip()
            origins: list[str] = []
            https_port = hub.get("httpsPort")
            http_port = hub.get("httpPort")
            if isinstance(https_port, int) and 1 <= https_port <= 65535:
                origins.append(f"https://127.0.0.1:{https_port}")
            if isinstance(http_port, int) and 1 <= http_port <= 65535:
                origins.append(f"http://127.0.0.1:{http_port}")

            for origin in origins:
                us = _default_rpc_call(origin, csrf, "GetUserStatus")
                if us is not None:
                    qs = _default_rpc_call(origin, csrf, "RetrieveUserQuotaSummary")
                    result = (us, qs)
                    self._rpc_cache = (now_mono, result)
                    return result

        return None, None

    def _discover_transcripts(self) -> list[Path]:
        brain_dir = self._home / "brain"
        if not brain_dir.exists():
            return []
        found: list[Path] = []
        try:
            for conv_dir in brain_dir.iterdir():
                if not conv_dir.is_dir():
                    continue
                logs_dir = conv_dir / ".system_generated" / "logs"
                primary = logs_dir / "transcript.jsonl"
                fallback = logs_dir / "transcript_full.jsonl"
                if primary.is_file():
                    found.append(primary)
                elif fallback.is_file():
                    found.append(fallback)
        except OSError:
            pass
        return found

    def _read_conversation_summaries(self) -> dict[str, dict[str, Any]]:
        db_path = self._home / "conversation_summaries.db"
        con = open_sqlite_readonly(db_path)
        out: dict[str, dict[str, Any]] = {}
        if con is None:
            return out
        try:
            rows = con.execute(
                "SELECT conversation_id, title, last_modified_time, status, not_fully_idle, killed, step_count "
                "FROM conversation_summaries ORDER BY last_modified_time DESC LIMIT 64"
            ).fetchall()
            for cid, title, lmt, st, not_idle, killed, step_count in rows:
                if isinstance(cid, str) and cid:
                    out[cid] = {
                        "title": sanitize_title(title) if isinstance(title, str) else "",
                        "updated_at": parse_timestamp_sec(lmt) or 0.0,
                        "status": str(st or ""),
                        "not_fully_idle": bool(not_idle),
                        "killed": bool(killed),
                        "step_count": safe_int(step_count),
                    }
        except Exception:
            pass
        finally:
            con.close()
        return out

    def _has_active_presence_lock(self, now: float) -> bool:
        presence_dir = self._home / "presence"
        if not presence_dir.exists():
            return False
        try:
            for p in presence_dir.glob("*.lock"):
                try:
                    # On Windows an active lock file fails open() with PermissionError (WinError 32).
                    with p.open("rb"):
                        pass
                except PermissionError:
                    return True
                except OSError:
                    return True
                try:
                    if (now - p.stat().st_mtime) < 120.0:
                        return True
                except OSError:
                    pass
        except OSError:
            pass
        return False

    def collect(self, now: float | None = None) -> AgentSnapshot:
        cur_now = now if now is not None else time.time()
        is_running = check_running_processes(ANTIGRAVITY_PROCESS_NAMES)

        if not self._home.exists():
            return AgentSnapshot(
                agent_id=self.agent_id,
                display_name=self.display_name,
                status=AgentStatus.IDLE if is_running else AgentStatus.OFFLINE,
                is_running=is_running,
                model_families=[ModelFamilyUsage(family=f) for f in REQUIRED_FAMILIES],
                notice="Antigravity local directory (~/.gemini/antigravity) not found.",
                last_updated=cur_now,
            )

        transcripts = self._discover_transcripts()
        self._file_cache.prune_missing({str(p) for p in transcripts})

        summaries: list[_AgTranscriptSummary] = []
        for path in transcripts:
            parsed = self._file_cache.get_or_load(path, _parse_transcript_file)
            if parsed is not None:
                summaries.append(parsed)

        db_meta = self._read_conversation_summaries()
        midnight = local_midnight_epoch(cur_now)
        cutoff_24h = cur_now - 86400.0
        cutoff_7d = cur_now - 7 * 86400.0

        tokens_today = TokenBreakdown()
        tokens_24h = TokenBreakdown()
        tokens_7d = TokenBreakdown()
        tokens_total = TokenBreakdown()

        family_totals: dict[str, TokenBreakdown] = {f: TokenBreakdown() for f in REQUIRED_FAMILIES}
        family_models: dict[str, dict[str, TokenBreakdown]] = {f: {} for f in REQUIRED_FAMILIES}

        tasks: list[TaskItem] = []
        any_working = False
        any_done_recent = False

        for s in summaries:
            conv_tokens = TokenBreakdown()
            for ev in s.events:
                conv_tokens.add_in_place(ev.tokens)
                tokens_total.add_in_place(ev.tokens)
                if ev.ts >= midnight:
                    tokens_today.add_in_place(ev.tokens)
                if ev.ts >= cutoff_24h:
                    tokens_24h.add_in_place(ev.tokens)
                if ev.ts >= cutoff_7d:
                    tokens_7d.add_in_place(ev.tokens)

                fam = classify_model_family(ev.model)
                if fam not in family_totals:
                    family_totals[fam] = TokenBreakdown()
                    family_models[fam] = {}
                family_totals[fam].add_in_place(ev.tokens)
                m_dict = family_models[fam]
                if ev.model not in m_dict:
                    m_dict[ev.model] = TokenBreakdown()
                m_dict[ev.model].add_in_place(ev.tokens)

            meta = db_meta.get(s.session_id, {})
            title = meta.get("title") or f"Conversation {s.session_id[:8]}"
            updated_at = max(s.updated_at, float(meta.get("updated_at") or 0.0))
            not_idle = bool(meta.get("not_fully_idle"))
            killed = bool(meta.get("killed"))

            if not_idle and not killed and is_running and (cur_now - updated_at) <= 180.0:
                t_status = AgentStatus.WORKING
                any_working = True
            elif s.last_status == "ERROR":
                t_status = AgentStatus.WARNING
            elif s.last_status == "DONE":
                t_status = AgentStatus.DONE
                if (cur_now - updated_at) <= 300.0:
                    any_done_recent = True
            else:
                t_status = AgentStatus.IDLE

            tasks.append(
                TaskItem(
                    session_id=s.session_id,
                    title=title,
                    status=t_status,
                    model=s.last_model,
                    updated_at=updated_at,
                    detail=f"{conv_tokens.total_tokens:,} tok" if conv_tokens.total_tokens else "",
                )
            )

        # Include conversations present in DB without a brain transcript yet
        seen_ids = {t.session_id for t in tasks}
        for cid, meta in db_meta.items():
            if cid in seen_ids:
                continue
            db_updated = float(meta.get("updated_at") or 0.0)
            is_live = (
                bool(meta.get("not_fully_idle"))
                and not bool(meta.get("killed"))
                and is_running
                and (cur_now - db_updated) <= 180.0
            )
            t_status = AgentStatus.WORKING if is_live else AgentStatus.IDLE
            if t_status == AgentStatus.WORKING:
                any_working = True
            tasks.append(
                TaskItem(
                    session_id=cid,
                    title=meta.get("title") or f"Conversation {cid[:8]}",
                    status=t_status,
                    model=None,
                    updated_at=db_updated,
                    detail=f"{meta.get('step_count', 0)} steps" if meta.get("step_count") else "",
                )
            )

        tasks.sort(key=lambda t: t.updated_at, reverse=True)
        tasks = tasks[:8]

        # Always emit Gemini, GPT, Claude Code; include Other only when nonzero.
        model_families = [
            ModelFamilyUsage(
                family=fam,
                tokens=family_totals[fam],
                models=family_models[fam],
            )
            for fam in REQUIRED_FAMILIES
        ]
        if "Other" in family_totals and (
            family_totals["Other"].total_tokens > 0 or family_models.get("Other")
        ):
            model_families.append(
                ModelFamilyUsage(
                    family="Other",
                    tokens=family_totals["Other"],
                    models=family_models["Other"],
                )
            )

        user_status_rpc, quota_summary_rpc = self._fetch_local_rpc()
        quotas, account_label = _parse_quotas_from_rpc(user_status_rpc, quota_summary_rpc, cur_now)

        if not any_working and is_running and self._has_active_presence_lock(cur_now):
            # Presence lock held + recent transcript write suggests active work.
            if any((cur_now - s.updated_at) <= 60.0 for s in summaries):
                any_working = True

        high_quota = any(q.used_percent >= 90.0 for q in quotas)
        if any_working:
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
        if not quotas:
            notice = (
                "Antigravity local quota RPC unavailable (open Antigravity to refresh quota)."
                if not is_running
                else "Antigravity running; local language-server quota endpoint did not respond."
            )

        return AgentSnapshot(
            agent_id=self.agent_id,
            display_name=self.display_name,
            status=status,
            is_running=is_running,
            tokens_today=tokens_today,
            tokens_24h=tokens_24h,
            tokens_7d=tokens_7d,
            tokens_total=tokens_total,
            model_families=model_families,
            quotas=quotas,
            balances=[],
            tasks=tasks,
            account_label=account_label,
            notice=notice,
            last_updated=cur_now,
        )
