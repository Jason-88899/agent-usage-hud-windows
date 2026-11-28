"""Read-only adapter for DeepSeek Harness (.v4.jsonl.zstd sessions & /user/balance)."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from ..models import (
    AgentSnapshot,
    AgentStatus,
    BalanceInfo,
    ModelFamilyUsage,
    TaskItem,
    TokenBreakdown,
)
from .base import (
    BaseAgentAdapter,
    FileCache,
    build_no_redirect_opener,
    check_running_processes,
    local_midnight_epoch,
    parse_timestamp_sec,
    read_zstd_lines,
    safe_int,
    sanitize_title,
)

DEEPSEEK_PROCESS_NAMES = {
    "DeepSeek.exe",
    "DeepSeek Harness.exe",
    "dsh.exe",
    "dsh-desktop.exe",
}

OFFICIAL_BALANCE_URL = "https://api.deepseek.com/user/balance"


@dataclass
class _DshTokenEvent:
    ts: float
    model: str
    tokens: TokenBreakdown


@dataclass
class _DshSessionSummary:
    session_id: str
    title: str
    model: str | None
    updated_at: float
    is_active_turn: bool
    last_outcome: str | None
    events: list[_DshTokenEvent] = field(default_factory=list)


def _extract_usage_dict(data: dict[str, Any]) -> dict[str, Any] | None:
    u = data.get("usage")
    if isinstance(u, dict):
        return u
    stream = data.get("stream")
    if isinstance(stream, list):
        for item in reversed(stream):
            if not isinstance(item, dict):
                continue
            chunk = item.get("chunk")
            if isinstance(chunk, dict) and chunk.get("type") == "usage" and isinstance(chunk.get("usage"), dict):
                return chunk["usage"]
    chunk = data.get("chunk")
    if isinstance(chunk, dict) and chunk.get("type") == "usage" and isinstance(chunk.get("usage"), dict):
        return chunk["usage"]
    return None


def _parse_dsh_session_file(path: Path) -> _DshSessionSummary:
    if path.name.endswith((".zst", ".zstd")):
        lines = read_zstd_lines(path)
    else:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []

    session_id = path.parent.name or path.stem
    title = ""
    current_model: str | None = None
    updated_at = 0.0
    created_at_ms: float | None = None
    seed_length = 0
    seed_marker: int | None = None
    format_version = 0
    observed_session = False

    active_turns: set[str] = set()
    last_outcome: str | None = None

    # Deduplicate chunk/message updates per (turn, step) so interleaved turns don't double-count
    deduped_events: dict[str, _DshTokenEvent] = {}
    active_step_keys: dict[tuple[Any, Any], str] = {}
    attempt_counter = 0

    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue

        kind = obj.get("type")
        if kind == "session":
            version = obj.get("version")
            if version not in (0, 2, 3, 4):
                continue
            observed_session = True
            format_version = int(version)
            sid = obj.get("id")
            if isinstance(sid, str) and sid.strip():
                session_id = sid.strip()
            cwd = obj.get("cwd")
            if isinstance(cwd, str) and cwd.strip() and not title:
                title = Path(cwd.strip()).name or cwd.strip()
            if "seedLength" in obj and isinstance(obj["seedLength"], int):
                seed_length = max(0, obj["seedLength"])
            elif format_version >= 2 and obj.get("isSeeded") is True:
                seed_length = 2**63 - 1
            else:
                seed_length = 0
            c_ts = parse_timestamp_sec(obj.get("createdAt"))
            if c_ts is not None:
                created_at_ms = c_ts
                if c_ts > updated_at:
                    updated_at = c_ts
            continue

        if not observed_session:
            # Allow synthetic test logs that omit header if they have valid events,
            # but normally session header comes first.
            pass

        data = obj.get("data")
        if not isinstance(data, dict):
            data = {}

        if kind in ("request/header", "request/context"):
            if kind == "request/header":
                hdr = data.get("header")
                cfg = hdr.get("config") if isinstance(hdr, dict) else None
            else:
                cfg = data
            if isinstance(cfg, dict):
                m = cfg.get("model")
                if isinstance(m, str) and m.strip():
                    current_model = m.strip()
            continue

        if kind in ("text-chunks", "reasoning-chunks", "tool-call-chunks"):
            t0 = obj.get("time0")
            dts = data.get("dt")
            seq0 = safe_int(obj.get("seq0"))
            if isinstance(t0, (int, float)) and isinstance(dts, list) and seq0 + len(dts) >= seed_length:
                total_ms = float(t0) + sum(float(x) for x in dts if isinstance(x, (int, float)))
                ts_sec = total_ms / 1000.0 if total_ms >= 1e11 else total_ms
                if ts_sec > updated_at:
                    updated_at = ts_sec
            continue

        ev_ts = parse_timestamp_sec(obj.get("time") or obj.get("timestamp"))
        if ev_ts is None:
            continue

        seq = safe_int(obj.get("seq"))
        if kind == "session/end-seed" and seq < seed_length and data.get("inherited") is True:
            seed_marker = seq
            if created_at_ms is None or ev_ts >= created_at_ms:
                seed_length = seq
        elif seed_length >= (2**62) and format_version >= 4 and seed_marker is not None:
            if created_at_ms is None or ev_ts >= created_at_ms:
                seed_length = seed_marker

        if seq < seed_length:
            continue

        if kind not in ("session/title", "session/end-seed") and ev_ts > updated_at:
            updated_at = ev_ts

        if kind == "session/title":
            t = data.get("title")
            if isinstance(t, str) and t.strip():
                title = t.strip()
            continue

        if kind == "turn/start":
            turn = data.get("turn")
            if turn is not None:
                active_turns.add(str(turn))
                last_outcome = None
            continue

        if kind == "turn/end":
            turn = data.get("turn")
            if turn is not None:
                active_turns.discard(str(turn))
            reason = data.get("reason")
            if isinstance(reason, dict):
                rkind = reason.get("kind")
                if rkind == "completed":
                    last_outcome = "completed"
                elif rkind == "error":
                    last_outcome = "failed"
            continue

        if kind == "llm/retry-started":
            turn_val = data.get("turn")
            step_val = data.get("step")
            if turn_val is not None and step_val is not None:
                active_step_keys.pop((turn_val, step_val), None)
            continue

        if kind not in ("assistant/chunk", "assistant/message", "assistant/attempt"):
            continue

        # Also check model inside assistant/message metadata if present
        msg_obj = data.get("message")
        if isinstance(msg_obj, dict):
            src = msg_obj.get("source")
            if isinstance(src, dict) and isinstance(src.get("model"), str) and src["model"].strip():
                current_model = src["model"].strip()

        usage = _extract_usage_dict(data)
        if not usage:
            continue
        if "inputTokens" not in usage or "outputTokens" not in usage:
            continue

        turn_val = data.get("turn")
        step_val = data.get("step")
        if turn_val is None or step_val is None:
            key = f"anon-{len(deduped_events)}"
        else:
            ts_pair = (turn_val, step_val)
            if kind != "assistant/attempt" and ts_pair in active_step_keys:
                key = active_step_keys[ts_pair]
            else:
                attempt_counter += 1
                key = f"a{attempt_counter}"
            if kind == "assistant/attempt":
                active_step_keys.pop(ts_pair, None)
            else:
                active_step_keys[ts_pair] = key

        raw_in = safe_int(usage.get("inputTokens"))
        cached = safe_int(usage.get("cacheReadTokens"))
        raw_out = safe_int(usage.get("outputTokens"))
        raw_reas = safe_int(usage.get("reasoningTokens"))
        reas = min(raw_reas, raw_out)
        out = raw_out - reas

        # If provider logged uncached inputTokens < cached, fold cached into input_tokens
        total_in = raw_in if (raw_in >= cached or raw_in > 0 and cached == 0) else (raw_in + cached)

        deduped_events[key] = _DshTokenEvent(
            ts=ev_ts,
            model=current_model or "deepseek-chat",
            tokens=TokenBreakdown(
                input_tokens=total_in,
                cached_tokens=cached,
                output_tokens=out,
                reasoning_tokens=reas,
            ),
        )

    if updated_at == 0.0:
        try:
            updated_at = path.stat().st_mtime
        except OSError:
            updated_at = 0.0

    return _DshSessionSummary(
        session_id=session_id,
        title=sanitize_title(title) or f"Session {session_id[:12]}",
        model=current_model,
        updated_at=updated_at,
        is_active_turn=bool(active_turns),
        last_outcome=last_outcome,
        events=list(deduped_events.values()),
    )


def _read_yaml_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        import yaml  # type: ignore

        raw = path.read_text(encoding="utf-8", errors="replace")
        parsed = yaml.safe_load(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _default_fetch_balance(api_key: str, timeout: float = 3.0) -> tuple[list[BalanceInfo], str | None]:
    """Query DeepSeek's free read-only /user/balance endpoint."""
    if not api_key or any(c in api_key for c in ("\r", "\n", "\x00")):
        return [], "DeepSeek API key has an invalid format."
    req = urllib.request.Request(
        OFFICIAL_BALANCE_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
        method="GET",
    )
    opener = build_no_redirect_opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return [], "DeepSeek API key rejected (401/403)."
        return [], f"DeepSeek balance request failed (HTTP {exc.code})."
    except Exception:
        return [], "DeepSeek balance endpoint unreachable."

    return parse_deepseek_balance_payload(body)


def parse_deepseek_balance_payload(body: dict[str, Any]) -> tuple[list[BalanceInfo], str | None]:
    """Parse https://api.deepseek.com/user/balance JSON response into BalanceInfo list."""
    if not isinstance(body, dict) or "is_available" not in body or not isinstance(body.get("balance_infos"), list):
        return [], "DeepSeek balance response has an unexpected format."
    available = bool(body.get("is_available"))
    balances: list[BalanceInfo] = []
    for row in body["balance_infos"]:
        if not isinstance(row, dict):
            continue
        currency = str(row.get("currency") or "").strip().upper()
        if not currency:
            continue
        try:
            amount = float(row.get("total_balance", 0.0))
        except (TypeError, ValueError):
            continue
        balances.append(
            BalanceInfo(
                currency=currency,
                amount=amount,
                available=available,
                label="API Balance",
            )
        )
    notice = None if available else "DeepSeek reports balance unavailable for API calls."
    return balances, notice


class DeepSeekAdapter(BaseAgentAdapter):
    """Read-only adapter for DeepSeek Harness local sessions and /user/balance."""

    agent_id = "deepseek"
    display_name = "DeepSeek Harness"

    def __init__(
        self,
        dsh_home: Path | None = None,
        api_key: str | None = None,
        balance_fetcher: Callable[[str], tuple[list[BalanceInfo], str | None]] | None = None,
        balance_cache_ttl: float = 60.0,
    ) -> None:
        env_home = os.environ.get("DSH_HOME", "").strip()
        self._home = dsh_home or (Path(env_home).expanduser() if env_home else (Path.home() / ".dsh"))
        self._override_api_key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else None
        self._balance_fetcher = balance_fetcher
        self._balance_cache_ttl = balance_cache_ttl
        self._balance_cache: tuple[float, str, list[BalanceInfo], str | None] | None = None
        self._file_cache: FileCache[_DshSessionSummary] = FileCache(max_entries=1024)

    def set_api_key(self, api_key: str | None) -> None:
        """Update optional API key override from settings without logging it."""
        cleaned = api_key.strip() if isinstance(api_key, str) and api_key.strip() else None
        if cleaned != self._override_api_key:
            self._override_api_key = cleaned
            self._balance_cache = None

    def _discover_api_config(self) -> tuple[str | None, str]:
        """Discover (api_key, base_url) from override, settings.yaml, env, or .credentials.yaml."""
        if self._override_api_key:
            return self._override_api_key, "https://api.deepseek.com"

        settings = _read_yaml_safe(self._home / "settings.yaml") or {}
        llm_cfg = settings.get("llm-deepseek") if isinstance(settings.get("llm-deepseek"), dict) else {}
        key_env = str(llm_cfg.get("apiKeyEnv") or "DEEPSEEK_API_KEY")
        base_url = str(
            llm_cfg.get("baseURL")
            or os.environ.get("DEEPSEEK_BASE_URL")
            or "https://api.deepseek.com"
        ).strip()

        env_key = os.environ.get(key_env, "").strip()
        if env_key:
            return env_key, base_url

        creds = _read_yaml_safe(self._home / ".credentials.yaml")
        if isinstance(creds, dict) and isinstance(creds.get("refs"), dict):
            ref_val = creds["refs"].get(key_env)
            if isinstance(ref_val, str) and ref_val.strip():
                return ref_val.strip(), base_url

        return None, base_url

    def _read_local_cached_balance(self) -> BalanceInfo | None:
        """Read lastBalance from local .dshw-usage.json if available (fallback only)."""
        usage_path = self._home / ".dshw-usage.json"
        if not usage_path.is_file():
            return None
        try:
            obj = json.loads(usage_path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            return None
        if not isinstance(obj, dict):
            return None
        bal = obj.get("lastBalance")
        if bal is None or isinstance(bal, bool):
            return None
        try:
            amount = float(bal)
        except (TypeError, ValueError):
            return None
        currency = "CNY"
        active = ((obj.get("accounting") or {}).get("active")) if isinstance(obj.get("accounting"), dict) else None
        if isinstance(active, str) and "-" in active:
            suffix = active.rsplit("-", 1)[-1].upper()
            if suffix in ("CNY", "USD"):
                currency = suffix
        return BalanceInfo(currency=currency, amount=round(amount, 4), available=True, label="Local cached")

    def _get_balance(self) -> tuple[list[BalanceInfo], str | None]:
        api_key, base_url = self._discover_api_config()
        if not api_key:
            local_bal = self._read_local_cached_balance()
            if local_bal is not None:
                return [local_bal], "No DeepSeek API key configured; showing last local cached balance."
            return [], "No DeepSeek API key configured; set key in Settings or ~/.dsh to fetch balance."

        parsed = urllib.parse.urlparse(base_url)
        if parsed.scheme != "https" or parsed.hostname != "api.deepseek.com":
            return [], "Official DeepSeek balance is unavailable for custom API endpoints."

        now_mono = time.monotonic()
        if (
            self._balance_cache is not None
            and self._balance_cache[1] == api_key
            and (now_mono - self._balance_cache[0]) < self._balance_cache_ttl
        ):
            return self._balance_cache[2], self._balance_cache[3]

        fetcher = self._balance_fetcher or _default_fetch_balance
        balances, notice = fetcher(api_key)
        self._balance_cache = (now_mono, api_key, balances, notice)
        return balances, notice

    def _discover_session_files(self) -> list[Path]:
        sessions_dir = self._home / "sessions"
        if not sessions_dir.exists():
            return []

        def _norm_key(p: Path) -> tuple[Path, str]:
            name = p.name
            for suf in (".zstd", ".zst"):
                if name.endswith(suf):
                    name = name[: -len(suf)]
                    break
            return (p.parent, name)

        # Priority order: uncompressed .jsonl > .jsonl.zstd > .jsonl.zst
        by_key: dict[tuple[Path, str], tuple[int, Path]] = {}
        patterns = [
            ("*.jsonl", 0),
            ("session.v4.jsonl.zstd", 1),
            ("*.jsonl.zstd", 2),
            ("*.jsonl.zst", 3),
        ]
        for pat, prio in patterns:
            try:
                for p in sessions_dir.rglob(pat):
                    if not p.is_file():
                        continue
                    k = _norm_key(p)
                    existing = by_key.get(k)
                    if existing is None or prio < existing[0]:
                        by_key[k] = (prio, p)
            except OSError:
                pass
        return [pair[1] for pair in by_key.values()]

    def collect(self, now: float | None = None) -> AgentSnapshot:
        cur_now = now if now is not None else time.time()
        is_running = check_running_processes(DEEPSEEK_PROCESS_NAMES)

        if not self._home.exists():
            balances, notice = self._get_balance()
            return AgentSnapshot(
                agent_id=self.agent_id,
                display_name=self.display_name,
                status=AgentStatus.IDLE if is_running else AgentStatus.OFFLINE,
                is_running=is_running,
                balances=balances,
                notice=notice or "DeepSeek Harness directory (~/.dsh) not found.",
                last_updated=cur_now,
            )

        files = self._discover_session_files()
        self._file_cache.prune_missing({str(p) for p in files})

        summaries: list[_DshSessionSummary] = []
        for path in files:
            parsed = self._file_cache.get_or_load(path, _parse_dsh_session_file)
            if parsed is not None:
                summaries.append(parsed)

        midnight = local_midnight_epoch(cur_now)
        cutoff_24h = cur_now - 86400.0
        cutoff_7d = cur_now - 7 * 86400.0

        tokens_today = TokenBreakdown()
        tokens_24h = TokenBreakdown()
        tokens_7d = TokenBreakdown()
        tokens_total = TokenBreakdown()
        per_model: dict[str, TokenBreakdown] = {}

        tasks: list[TaskItem] = []
        any_working = False
        any_done_recent = False

        for s in summaries:
            sess_tokens = TokenBreakdown()
            for ev in s.events:
                sess_tokens.add_in_place(ev.tokens)
                tokens_total.add_in_place(ev.tokens)
                if ev.ts >= midnight:
                    tokens_today.add_in_place(ev.tokens)
                if ev.ts >= cutoff_24h:
                    tokens_24h.add_in_place(ev.tokens)
                if ev.ts >= cutoff_7d:
                    tokens_7d.add_in_place(ev.tokens)

                if ev.model not in per_model:
                    per_model[ev.model] = TokenBreakdown()
                per_model[ev.model].add_in_place(ev.tokens)

            if s.is_active_turn and (cur_now - s.updated_at) <= 180.0 and is_running:
                t_status = AgentStatus.WORKING
                any_working = True
            elif s.last_outcome == "failed":
                t_status = AgentStatus.WARNING
            elif s.last_outcome == "completed":
                t_status = AgentStatus.DONE
                if (cur_now - s.updated_at) <= 300.0:
                    any_done_recent = True
            else:
                t_status = AgentStatus.IDLE

            tasks.append(
                TaskItem(
                    session_id=s.session_id,
                    title=s.title,
                    status=t_status,
                    model=s.model,
                    updated_at=s.updated_at,
                    detail=f"{sess_tokens.total_tokens:,} tok" if sess_tokens.total_tokens else "",
                )
            )

        tasks.sort(key=lambda t: t.updated_at, reverse=True)
        tasks = tasks[:8]

        balances, balance_notice = self._get_balance()

        if any_working:
            status = AgentStatus.WORKING
        elif any_done_recent and is_running:
            status = AgentStatus.DONE
        elif is_running:
            status = AgentStatus.IDLE
        else:
            status = AgentStatus.OFFLINE

        model_families = (
            [
                ModelFamilyUsage(
                    family="Other",
                    tokens=TokenBreakdown(
                        input_tokens=tokens_total.input_tokens,
                        cached_tokens=tokens_total.cached_tokens,
                        output_tokens=tokens_total.output_tokens,
                        reasoning_tokens=tokens_total.reasoning_tokens,
                    ),
                    models=per_model,
                )
            ]
            if tokens_total.total_tokens > 0 or per_model
            else []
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
            quotas=[],
            balances=balances,
            tasks=tasks,
            account_label="DeepSeek Platform" if balances else None,
            notice=balance_notice,
            last_updated=cur_now,
        )
