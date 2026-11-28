"""Unit tests for Win Agent HUD read-only adapters and data contract."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time

import pytest
import zstandard as zstd

from agent_hud.adapters import (
    AntigravityAdapter,
    CodexAdapter,
    DeepSeekAdapter,
    FileCache,
    HudAggregator,
    classify_model_family,
)
from agent_hud.adapters.deepseek_adapter import parse_deepseek_balance_payload
from agent_hud.models import AgentSnapshot, AgentStatus, BalanceInfo, TokenBreakdown


def _iso_from_epoch(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _write_zst_lines(path: Path, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = ("\n".join(json.dumps(x) for x in lines) + "\n").encode("utf-8")
    cctx = zstd.ZstdCompressor()
    path.write_bytes(cctx.compress(payload))


def test_token_breakdown_no_double_count_cached() -> None:
    tb = TokenBreakdown(
        input_tokens=1000,
        cached_tokens=600,
        output_tokens=200,
        reasoning_tokens=50,
    )
    assert tb.total_tokens == 1250
    tb2 = TokenBreakdown(input_tokens=500, cached_tokens=100, output_tokens=100, reasoning_tokens=25)
    combined = tb + tb2
    assert combined.input_tokens == 1500
    assert combined.cached_tokens == 700
    assert combined.output_tokens == 300
    assert combined.reasoning_tokens == 75
    assert combined.total_tokens == 1875


def test_file_cache_hits_and_invalidates(tmp_path: Path) -> None:
    f = tmp_path / "sample.txt"
    f.write_text("v1", encoding="utf-8")
    calls = 0

    def loader(p: Path) -> str:
        nonlocal calls
        calls += 1
        return p.read_text(encoding="utf-8")

    cache: FileCache[str] = FileCache()
    assert cache.get_or_load(f, loader) == "v1"
    assert cache.get_or_load(f, loader) == "v1"
    assert calls == 1

    # Change file size and mtime
    f.write_text("v2-updated", encoding="utf-8")
    assert cache.get_or_load(f, loader) == "v2-updated"
    assert calls == 2


def test_codex_adapter_parses_jsonl_zst_dedup_and_rate_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_hud.adapters.codex_adapter.check_running_processes", lambda _: True)
    codex_home = tmp_path / ".codex"
    now = time.time()
    t_recent = now - 300.0
    t_old = now - (3 * 86400.0)

    # Non-secret auth.json JWT payload with email only (fake unsigned JWT)
    import base64

    hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    pay = base64.urlsafe_b64encode(b'{"email":"dev@example.com"}').decode().rstrip("=")
    (codex_home).mkdir(parents=True)
    secret_sentinel = "sk-SUPERSECRET-TOKEN-DO-NOT-EXPOSE"
    (codex_home / "auth.json").write_text(
        json.dumps(
            {
                "OPENAI_API_KEY": secret_sentinel,
                "tokens": {"access_token": secret_sentinel, "id_token": f"{hdr}.{pay}.sig"},
            }
        ),
        encoding="utf-8",
    )

    # Live .jsonl session with two token_count events and rate_limits
    live_rollout = codex_home / "sessions" / "2026" / "11" / "27" / "rollout-2026-11-27-abc.jsonl"
    live_rollout.parent.mkdir(parents=True)
    live_lines = [
        {
            "timestamp": _iso_from_epoch(t_recent - 60),
            "type": "session_meta",
            "payload": {"id": "sess-live-1", "cwd": "D:/work/my-repo", "model_provider": "openai"},
        },
        {
            "timestamp": _iso_from_epoch(t_recent - 50),
            "type": "turn_context",
            "payload": {"model": "gpt-5.3-codex"},
        },
        {
            "timestamp": _iso_from_epoch(t_recent - 40),
            "type": "event_msg",
            "payload": {"type": "task_started", "turn_id": "t1"},
        },
        {
            "timestamp": _iso_from_epoch(t_recent - 10),
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_usage_includes_reasoning": True,
                    "total_token_usage": {
                        "input_tokens": 1000,
                        "cached_input_tokens": 400,
                        "output_tokens": 200,
                        "reasoning_output_tokens": 50,
                    },
                    "last_token_usage": {
                        "input_tokens": 1000,
                        "cached_input_tokens": 400,
                        "output_tokens": 200,
                        "reasoning_output_tokens": 50,
                    },
                },
                "rate_limits": {
                    "limit_id": "codex",
                    "plan_type": "plus",
                    "primary": {"used_percent": 12.5, "window_minutes": 300, "resets_at": now + 3600},
                    "secondary": {"used_percent": 30.0, "window_minutes": 10080, "resets_at": now + 86400},
                    "credits": {"has_credits": True, "unlimited": False, "balance": "14.50"},
                },
            },
        },
        {
            "timestamp": _iso_from_epoch(t_recent),
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_usage_includes_reasoning": True,
                    "total_token_usage": {
                        "input_tokens": 1500,
                        "cached_input_tokens": 700,
                        "output_tokens": 300,
                        "reasoning_output_tokens": 80,
                    },
                },
            },
        },
        {
            "timestamp": _iso_from_epoch(t_recent + 1),
            "type": "event_msg",
            "payload": {"type": "task_complete", "turn_id": "t1"},
        },
    ]
    live_rollout.write_text("\n".join(json.dumps(x) for x in live_lines) + "\n", encoding="utf-8")

    # Duplicate copy in archived_sessions (.jsonl.zst) with same segment name -> MUST be deduplicated
    dup_archive = codex_home / "archived_sessions" / "rollout-2026-11-27-abc.jsonl.zst"
    _write_zst_lines(dup_archive, live_lines)

    # Distinct archived .jsonl.zst session from 3 days ago
    old_archive = codex_home / "archived_sessions" / "rollout-2026-11-24-old.jsonl.zst"
    _write_zst_lines(
        old_archive,
        [
            {"timestamp": _iso_from_epoch(t_old), "type": "session_meta", "payload": {"id": "sess-old-2", "cwd": "D:/old"}},
            {"timestamp": _iso_from_epoch(t_old), "type": "turn_context", "payload": {"model": "o3"}},
            {
                "timestamp": _iso_from_epoch(t_old),
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 500,
                            "cached_input_tokens": 0,
                            "output_tokens": 100,
                            "reasoning_output_tokens": 20,
                        }
                    },
                },
            },
        ],
    )

    adapter = CodexAdapter(codex_home=codex_home)
    snap = adapter.collect(now=now)

    assert snap.agent_id == "openai"
    assert snap.is_running is True
    assert snap.account_label == "dev@example.com (Plus)"
    # Live session: 1500 in, 700 cached, (300-80)=220 out, 80 reasoning -> 1800 total
    assert snap.tokens_24h.input_tokens == 1500
    assert snap.tokens_24h.cached_tokens == 700
    assert snap.tokens_24h.output_tokens == 220
    assert snap.tokens_24h.reasoning_tokens == 80
    assert snap.tokens_24h.total_tokens == 1800

    # 7d includes old archived session (+500 in, +80 out, +20 reas = +600)
    assert snap.tokens_7d.input_tokens == 2000
    assert snap.tokens_7d.total_tokens == 2400
    assert snap.tokens_total.total_tokens == 2400

    assert len(snap.quotas) == 2
    assert snap.quotas[0].label == "5h"
    assert snap.quotas[0].used_percent == 12.5
    assert snap.quotas[0].remaining_percent == 87.5
    assert snap.quotas[1].label == "7d"
    assert snap.quotas[1].used_percent == 30.0

    assert len(snap.balances) == 1
    assert snap.balances[0].amount == 14.5

    assert secret_sentinel not in repr(snap)


def test_antigravity_model_family_classification() -> None:
    assert classify_model_family("gemini-4-hydrogen-high") == "Gemini"
    assert classify_model_family("gemini-3.8-flash") == "Gemini"
    assert classify_model_family("MODEL_PLACEHOLDER_M532") == "Gemini"
    assert classify_model_family("gpt-4o") == "GPT"
    assert classify_model_family("gpt-oss-120b") == "GPT"
    assert classify_model_family("MODEL_OPENAI_GPT_OSS_120B_MEDIUM") == "GPT"
    assert classify_model_family("o1-preview") == "GPT"
    assert classify_model_family("o3-mini") == "GPT"
    assert classify_model_family("o4-mini") == "GPT"
    assert classify_model_family("chatgpt-4o-latest") == "GPT"
    assert classify_model_family("codex-mini") == "GPT"
    assert classify_model_family("claude-sonnet-5.5-high") == "Claude Code"
    assert classify_model_family("sonnet-4.5") == "Claude Code"
    assert classify_model_family("opus-4") == "Claude Code"
    assert classify_model_family("haiku-3.5") == "Claude Code"
    assert classify_model_family("MODEL_PLACEHOLDER_M402") == "Claude Code"
    assert classify_model_family("llama-3.3-70b") == "Other"


def test_antigravity_adapter_mixed_models_and_required_families(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_hud.adapters.antigravity_adapter.check_running_processes", lambda _: True)
    ag_home = tmp_path / ".gemini" / "antigravity"
    now = time.time()

    # Conversation summaries DB
    ag_home.mkdir(parents=True)
    con = sqlite3.connect(ag_home / "conversation_summaries.db")
    con.execute(
        "CREATE TABLE conversation_summaries ("
        "conversation_id TEXT, title TEXT, last_modified_time REAL, "
        "status TEXT, not_fully_idle INTEGER, killed INTEGER, step_count INTEGER)"
    )
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("conv-1", "Multi-model HUD session", now - 30, "DONE", 0, 0, 4),
    )
    con.commit()
    con.close()

    # Transcript with Gemini, GPT, Claude Code, and Other
    t_path = ag_home / "brain" / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
    t_path.parent.mkdir(parents=True)
    events = [
        {
            "type": "PLANNER_RESPONSE",
            "created_at": _iso_from_epoch(now - 60),
            "model": "gemini-4-hydrogen-high",
            "input_tokens": 300,
            "cache_read_tokens": 700,
            "output_tokens": 100,
            "thinking_tokens": 25,
            "status": "DONE",
        },
        {
            "type": "PLANNER_RESPONSE",
            "created_at": _iso_from_epoch(now - 50),
            "model": "gpt-oss-120b",
            "input_tokens": 200,
            "cache_read_tokens": 0,
            "output_tokens": 50,
            "status": "DONE",
        },
        {
            "type": "PLANNER_RESPONSE",
            "created_at": _iso_from_epoch(now - 40),
            "model": "claude-sonnet-5.5-high",
            "input_tokens": 400,
            "cache_read_tokens": 100,
            "output_tokens": 80,
            "thinking_tokens": 20,
            "status": "DONE",
        },
        {
            "type": "PLANNER_RESPONSE",
            "created_at": _iso_from_epoch(now - 30),
            "model": "custom-local-model",
            "input_tokens": 50,
            "cache_read_tokens": 0,
            "output_tokens": 10,
            "status": "DONE",
        },
        # Corrupted line should be skipped gracefully
        "{bad json",
    ]
    t_path.write_text(
        "\n".join(e if isinstance(e, str) else json.dumps(e) for e in events) + "\n",
        encoding="utf-8",
    )

    fake_user_status = {
        "userStatus": {
            "email": "user@example.com",
            "userTier": {"name": "Google AI Pro"},
        }
    }
    fake_quota_summary = {
        "response": {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {
                            "bucketId": "gemini-5h",
                            "window": "5h",
                            "remainingFraction": 0.85,
                            "resetTime": _iso_from_epoch(now + 7200),
                        }
                    ],
                },
                {
                    "displayName": "Claude and GPT models",
                    "buckets": [
                        {
                            "bucketId": "3p-5h",
                            "window": "5h",
                            "remainingFraction": 0.60,
                            "resetTime": _iso_from_epoch(now + 3600),
                        }
                    ],
                },
            ]
        }
    }

    adapter = AntigravityAdapter(
        antigravity_home=ag_home,
        local_rpc_fetcher=lambda: (fake_user_status, fake_quota_summary),
    )
    snap = adapter.collect(now=now)

    assert snap.agent_id == "antigravity"
    assert snap.account_label == "user@example.com (Google AI Pro)"
    fam_map = {f.family: f for f in snap.model_families}
    assert list(fam_map.keys()) == ["Gemini", "GPT", "Claude Code", "Other"]

    # Gemini: (300+700)=1000 in, 700 cached, 75 out, 25 reasoning -> 1100 total
    assert fam_map["Gemini"].tokens.total_tokens == 1100
    assert fam_map["Gemini"].models["gemini-4-hydrogen-high"].total_tokens == 1100
    # GPT: 200 in + 50 out = 250
    assert fam_map["GPT"].tokens.total_tokens == 250
    assert fam_map["GPT"].models["gpt-oss-120b"].total_tokens == 250
    # Claude Code: (400+100)=500 in + 60 out + 20 reas = 580
    assert fam_map["Claude Code"].tokens.total_tokens == 580
    assert fam_map["Claude Code"].models["claude-sonnet-5.5-high"].total_tokens == 580
    # Other: 50 in + 10 out = 60
    assert fam_map["Other"].tokens.total_tokens == 60

    assert snap.tokens_total.total_tokens == 1100 + 250 + 580 + 60
    assert len(snap.quotas) == 2
    assert snap.quotas[0].label == "Gemini 5h"
    assert snap.quotas[0].used_percent == 15.0
    assert snap.quotas[1].label == "Claude/GPT 5h"
    assert snap.quotas[1].used_percent == 40.0


def test_antigravity_quotas_sorted_5h_before_7d_and_extra_preserved() -> None:
    """_parse_quotas_from_rpc sorts 5h before 7d (Gemini, Claude/GPT) and keeps extras after."""
    from agent_hud.adapters.antigravity_adapter import _parse_quotas_from_rpc

    now = time.time()
    fake_quota_summary = {
        "response": {
            "groups": [
                {
                    "displayName": "Claude and GPT models",
                    "buckets": [
                        {"window": "weekly", "remainingFraction": 1.0},
                        {"window": "5h", "remainingFraction": 1.0},
                    ],
                },
                {
                    "displayName": "Experimental",
                    "buckets": [
                        {"displayName": "30d", "remainingFraction": 0.5},
                    ],
                },
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"window": "weekly", "remainingFraction": 0.91, "resetTime": _iso_from_epoch(now + 500000)},
                        {"window": "5h", "remainingFraction": 0.78, "resetTime": _iso_from_epoch(now + 11700)},
                    ],
                },
            ]
        }
    }
    quotas, _ = _parse_quotas_from_rpc(None, fake_quota_summary, now)
    assert [q.label for q in quotas] == [
        "Gemini 5h",
        "Claude/GPT 5h",
        "Gemini 7d",
        "Claude/GPT 7d",
        "Experimental 30d",
    ]
    assert quotas[1].remaining_percent == 100.0
    assert quotas[1].used_percent == 0.0
    assert quotas[3].remaining_percent == 100.0
    assert quotas[3].used_percent == 0.0


def test_antigravity_always_includes_three_families_even_when_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_hud.adapters.antigravity_adapter.check_running_processes", lambda _: False)
    ag_home = tmp_path / ".gemini" / "antigravity"
    t_path = ag_home / "brain" / "conv-only-gem" / ".system_generated" / "logs" / "transcript_full.jsonl"
    t_path.parent.mkdir(parents=True)
    now = time.time()
    t_path.write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "created_at": _iso_from_epoch(now - 10),
                "model": "gemini-4-neon-medium",
                "input_tokens": 100,
                "output_tokens": 20,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    adapter = AntigravityAdapter(antigravity_home=ag_home, local_rpc_fetcher=lambda: (None, None))
    snap = adapter.collect(now=now)
    assert [f.family for f in snap.model_families] == ["Gemini", "GPT", "Claude Code"]
    assert snap.model_families[0].tokens.total_tokens == 120
    assert snap.model_families[1].tokens.total_tokens == 0
    assert snap.model_families[2].tokens.total_tokens == 0


def test_deepseek_adapter_v4_zstd_partial_frame_and_balance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_hud.adapters.deepseek_adapter.check_running_processes", lambda _: False)
    dsh_home = tmp_path / ".dsh"
    sess_path = dsh_home / "sessions" / "proj-a" / "session-123" / "session.v4.jsonl.zstd"
    now = time.time()
    ms = int(now * 1000)

    lines = [
        {"type": "session", "version": 4, "id": "session-123", "cwd": "D:/work/app", "createdAt": ms - 5000, "isSeeded": True},
        {"type": "session/end-seed", "seq": 10, "time": ms - 4000, "data": {"inherited": True}},
        {"type": "session/title", "seq": 11, "time": ms - 3500, "data": {"title": "Optimize DeepSeek parser"}},
        {
            "type": "request/header",
            "seq": 12,
            "time": ms - 3000,
            "data": {"header": {"config": {"model": "deepseek-reasoner", "provider": "deepseek-official"}}},
        },
        # Inherited seq < 10 must be ignored
        {
            "type": "assistant/message",
            "seq": 5,
            "time": ms - 4500,
            "data": {"turn": 0, "step": 1, "usage": {"inputTokens": 9999, "outputTokens": 999}},
        },
        {"type": "turn/start", "seq": 13, "time": ms - 2000, "data": {"turn": 1}},
        # Chunk followed by final message for same (turn=1, step=1) -> deduplicated!
        {
            "type": "assistant/chunk",
            "seq": 14,
            "time": ms - 1500,
            "data": {"turn": 1, "step": 1, "usage": {"inputTokens": 400, "outputTokens": 50}},
        },
        {
            "type": "assistant/message",
            "seq": 15,
            "time": ms - 1000,
            "data": {
                "turn": 1,
                "step": 1,
                "usage": {
                    "inputTokens": 800,
                    "cacheReadTokens": 300,
                    "outputTokens": 200,
                    "reasoningTokens": 60,
                },
            },
        },
        {"type": "turn/end", "seq": 16, "time": ms - 500, "data": {"turn": 1, "reason": {"kind": "completed"}}},
    ]
    _write_zst_lines(sess_path, lines)

    # Append trailing truncated bytes to simulate an active/unterminated frame
    sess_path.write_bytes(sess_path.read_bytes() + b"\x28\xb5\x2f\xfd\x00\x01\x02")

    balances, notice = parse_deepseek_balance_payload(
        {
            "is_available": True,
            "balance_infos": [
                {
                    "currency": "CNY",
                    "total_balance": "42.50",
                    "granted_balance": "10.00",
                    "topped_up_balance": "32.50",
                }
            ],
        }
    )
    assert notice is None
    assert len(balances) == 1
    assert balances[0].currency == "CNY"
    assert balances[0].amount == 42.50

    secret_key = "sk-ds-SECRETKEY123"
    adapter = DeepSeekAdapter(
        dsh_home=dsh_home,
        api_key=secret_key,
        balance_fetcher=lambda key: parse_deepseek_balance_payload(
            {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "42.50"}],
            }
        ),
    )
    snap = adapter.collect(now=now)

    assert snap.agent_id == "deepseek"
    assert snap.tokens_total.input_tokens == 800
    assert snap.tokens_total.cached_tokens == 300
    assert snap.tokens_total.output_tokens == 140
    assert snap.tokens_total.reasoning_tokens == 60
    assert snap.tokens_total.total_tokens == 1000
    assert snap.balances[0].amount == 42.50
    assert snap.tasks[0].title == "Optimize DeepSeek parser"
    assert secret_key not in repr(snap)

    # Without API key, honest notice is set and no crash occurs
    adapter_no_key = DeepSeekAdapter(dsh_home=dsh_home, api_key=None)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    snap_nokey = adapter_no_key.collect(now=now)
    assert snap_nokey.balances == []
    assert snap_nokey.notice and "API key" in snap_nokey.notice


def test_aggregator_handles_missing_dirs_and_adapter_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_hud.adapters.antigravity_adapter.check_running_processes", lambda _: False)
    monkeypatch.setattr("agent_hud.adapters.deepseek_adapter.check_running_processes", lambda _: False)

    class BrokenCodex(CodexAdapter):
        def collect(self, now: float | None = None) -> AgentSnapshot:
            raise RuntimeError("boom")

    agg = HudAggregator(
        codex_adapter=BrokenCodex(codex_home=tmp_path / "missing1"),
        antigravity_adapter=AntigravityAdapter(antigravity_home=tmp_path / "missing2", local_rpc_fetcher=lambda: (None, None)),
        deepseek_adapter=DeepSeekAdapter(dsh_home=tmp_path / "missing3"),
    )
    hud = agg.collect(now=time.time())
    assert set(hud.agents.keys()) == {"openai", "antigravity", "deepseek"}
    assert hud.agents["openai"].status == AgentStatus.WARNING
    assert hud.agents["antigravity"].status == AgentStatus.OFFLINE
    assert [f.family for f in hud.agents["antigravity"].model_families] == ["Gemini", "GPT", "Claude Code"]
    assert hud.agents["deepseek"].status == AgentStatus.OFFLINE


def test_no_redirect_opener_blocks_redirects() -> None:
    import http.server
    import threading
    import urllib.error
    import urllib.request
    from agent_hud.adapters.base import build_no_redirect_opener

    class RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "https://evil.example.invalid/steal")
            self.end_headers()

        def log_message(self, format, *args):
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), RedirectHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        opener = build_no_redirect_opener()
        req = urllib.request.Request(f"http://127.0.0.1:{port}/test", headers={"Authorization": "Bearer secret"})
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            opener.open(req, timeout=2.0)
        assert exc_info.value.code == 302
    finally:
        server.shutdown()
        server.server_close()


def test_antigravity_null_plan_info_and_stale_db_only_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_hud.adapters.antigravity_adapter.check_running_processes", lambda _: True)
    ag_home = tmp_path / ".gemini" / "antigravity"
    ag_home.mkdir(parents=True)
    now = time.time()

    con = sqlite3.connect(ag_home / "conversation_summaries.db")
    con.execute(
        "CREATE TABLE conversation_summaries ("
        "conversation_id TEXT, title TEXT, last_modified_time REAL, "
        "status TEXT, not_fully_idle INTEGER, killed INTEGER, step_count INTEGER)"
    )
    # Stale (old) and killed DB-only rows must NOT mark status WORKING
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("conv-stale", "Old stuck chat", now - 600.0, "RUNNING", 1, 0, 2),
    )
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("conv-killed", "Killed recent chat", now - 10.0, "RUNNING", 1, 1, 2),
    )
    con.commit()
    con.close()

    user_status_null_plan = {
        "userStatus": {
            "email": "a@example.com",
            "userTier": None,
            "planStatus": {"planInfo": None},
            "cascadeModelConfigData": None,
        }
    }
    adapter = AntigravityAdapter(
        antigravity_home=ag_home,
        local_rpc_fetcher=lambda: (user_status_null_plan, None),
    )
    snap = adapter.collect(now=now)
    assert snap.account_label == "a@example.com"
    assert snap.status == AgentStatus.IDLE
    assert all(t.status == AgentStatus.IDLE for t in snap.tasks)


def test_codex_snake_case_rate_limits_and_segment_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_hud.adapters.codex_adapter.check_running_processes", lambda _: True)
    codex_home = tmp_path / ".codex"
    codex_home.mkdir(parents=True)
    now = time.time()

    # Older segment with active turn, newer segment completed (same session_id)
    seg_old = codex_home / "sessions" / "2026" / "11" / "27" / "rollout-2026-11-27-01-s1.jsonl"
    seg_new = codex_home / "sessions" / "2026" / "11" / "27" / "rollout-2026-11-27-02-s1.jsonl"
    seg_old.parent.mkdir(parents=True)

    seg_old.write_text(
        "\n".join(
            [
                json.dumps({"timestamp": _iso_from_epoch(now - 50), "type": "session_meta", "payload": {"id": "s1"}}),
                json.dumps({"timestamp": _iso_from_epoch(now - 45), "type": "turn_context", "payload": {"model": "gpt-5-old"}}),
                json.dumps({"timestamp": _iso_from_epoch(now - 40), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    seg_new.write_text(
        "\n".join(
            [
                json.dumps({"timestamp": _iso_from_epoch(now - 20), "type": "session_meta", "payload": {"id": "s1"}}),
                json.dumps({"timestamp": _iso_from_epoch(now - 15), "type": "turn_context", "payload": {"model": "gpt-5.3-codex"}}),
                json.dumps(
                    {
                        "timestamp": _iso_from_epoch(now - 10),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {"total_token_usage": {"input_tokens": 100, "output_tokens": 50}},
                            "rate_limits": {
                                "rate_limits_by_limit_id": {
                                    "codex": {
                                        "plan_type": "pro",
                                        "primary": {"used_percent": 25.0, "window_minutes": 300, "resets_at": now + 1800},
                                    }
                                }
                            },
                        },
                    }
                ),
                json.dumps({"timestamp": _iso_from_epoch(now - 5), "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t2"}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # DB updated_at higher than both segments so db_info[2] ties them if not separated
    con = sqlite3.connect(codex_home / "state_5.sqlite")
    con.execute("CREATE TABLE threads (id TEXT, title TEXT, model TEXT, updated_at REAL)")
    con.execute("INSERT INTO threads VALUES (?, ?, ?, ?)", ("s1", "Multi-segment session", "gpt-5.3-codex", now))
    con.commit()
    con.close()

    adapter = CodexAdapter(codex_home=codex_home)
    snap = adapter.collect(now=now)
    assert len(snap.quotas) == 1
    assert snap.quotas[0].used_percent == 25.0
    assert snap.status == AgentStatus.DONE
    assert snap.tasks[0].status == AgentStatus.DONE
    assert snap.tasks[0].model == "gpt-5.3-codex"


def test_deepseek_interleaved_turns_and_dual_file_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_hud.adapters.deepseek_adapter.check_running_processes", lambda _: False)
    dsh_home = tmp_path / ".dsh"
    sess_dir = dsh_home / "sessions" / "proj" / "sess-interleave"
    sess_dir.mkdir(parents=True)
    now = time.time()
    ms = int(now * 1000)

    lines = [
        {"type": "session", "version": 4, "id": "sess-interleave", "createdAt": ms - 5000},
        # Interleaved chunks for turn 1 & turn 2
        {"type": "assistant/chunk", "seq": 1, "time": ms - 4000, "data": {"turn": 1, "step": 1, "usage": {"inputTokens": 100, "outputTokens": 10}}},
        {"type": "assistant/chunk", "seq": 2, "time": ms - 3000, "data": {"turn": 2, "step": 1, "usage": {"inputTokens": 200, "outputTokens": 20}}},
        {"type": "assistant/message", "seq": 3, "time": ms - 2000, "data": {"turn": 1, "step": 1, "usage": {"inputTokens": 300, "outputTokens": 30}}},
        {"type": "assistant/message", "seq": 4, "time": ms - 1000, "data": {"turn": 2, "step": 1, "usage": {"inputTokens": 400, "outputTokens": 40}}},
    ]
    zstd_path = sess_dir / "session.v4.jsonl.zstd"
    jsonl_path = sess_dir / "session.v4.jsonl"
    _write_zst_lines(zstd_path, lines)
    jsonl_path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    adapter = DeepSeekAdapter(dsh_home=dsh_home)
    snap = adapter.collect(now=now)
    # Must NOT double-count dual files or interleaved (1,1) vs (2,1): 300+30 + 400+40 = 770
    assert snap.tokens_total.input_tokens == 700
    assert snap.tokens_total.output_tokens == 70
    assert snap.tokens_total.total_tokens == 770


def test_base_edge_cases_nonfinite_proxy_and_non_dict_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import http.server
    import threading
    import urllib.request
    from agent_hud.adapters.base import build_no_redirect_opener, parse_timestamp_sec, safe_int

    assert parse_timestamp_sec(float("inf")) is None
    assert parse_timestamp_sec(float("nan")) is None
    assert parse_timestamp_sec("1e309") is None
    assert safe_int(float("inf")) == 0
    assert safe_int(1e309) == 0

    class OkHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format, *args):
            return

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    server = http.server.HTTPServer(("127.0.0.1", 0), OkHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        opener = build_no_redirect_opener(disable_proxies=True)
        with opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/ok"), timeout=2.0) as resp:
            assert resp.status == 200
    finally:
        server.shutdown()
        server.server_close()

    monkeypatch.setattr("agent_hud.adapters.deepseek_adapter.check_running_processes", lambda _: False)
    dsh_home = tmp_path / ".dsh"
    sess_dir = dsh_home / "sessions" / "proj" / "sess-badhdr"
    sess_dir.mkdir(parents=True)
    now = time.time()
    ms = int(now * 1000)
    lines = [
        {"type": "session", "version": 4, "id": "sess-badhdr", "createdAt": ms - 2000},
        {"type": "request/header", "seq": 1, "time": ms - 1500, "data": {"header": "unexpected-string"}},
        {"type": "assistant/message", "seq": 2, "time": ms - 1000, "data": {"turn": 1, "step": 1, "usage": {"inputTokens": 50, "outputTokens": 10}}},
    ]
    _write_zst_lines(sess_dir / "session.v4.jsonl.zstd", lines)

    snap = DeepSeekAdapter(dsh_home=dsh_home).collect(now=now)
    assert snap.tokens_total.total_tokens == 60
