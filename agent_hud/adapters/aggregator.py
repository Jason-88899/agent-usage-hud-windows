"""Incremental aggregator combining all read-only agent adapters into HudSnapshot."""

from __future__ import annotations

from pathlib import Path
import time

from ..models import AgentSnapshot, AgentStatus, HudSnapshot
from .antigravity_adapter import AntigravityAdapter
from .base import get_running_process_names
from .codex_adapter import CodexAdapter
from .deepseek_adapter import DeepSeekAdapter


class HudAggregator:
    """Coordinates read-only telemetry polling across Codex, Antigravity, and DeepSeek."""

    def __init__(
        self,
        codex_home: Path | None = None,
        antigravity_home: Path | None = None,
        dsh_home: Path | None = None,
        deepseek_api_key: str | None = None,
        codex_adapter: CodexAdapter | None = None,
        antigravity_adapter: AntigravityAdapter | None = None,
        deepseek_adapter: DeepSeekAdapter | None = None,
    ) -> None:
        self.codex = codex_adapter or CodexAdapter(codex_home=codex_home)
        self.antigravity = antigravity_adapter or AntigravityAdapter(antigravity_home=antigravity_home)
        self.deepseek = deepseek_adapter or DeepSeekAdapter(dsh_home=dsh_home, api_key=deepseek_api_key)

    def set_deepseek_api_key(self, api_key: str | None) -> None:
        """Update optional DeepSeek API key override in place."""
        self.deepseek.set_api_key(api_key)

    def collect(self, now: float | None = None) -> HudSnapshot:
        """Collect snapshots for all 3 agents cleanly without raising on individual errors."""
        cur_now = now if now is not None else time.time()
        # Prime the short-TTL process snapshot once per poll cycle.
        get_running_process_names()

        agents: dict[str, AgentSnapshot] = {}
        for adapter in (self.codex, self.antigravity, self.deepseek):
            try:
                snap = adapter.collect(now=cur_now)
            except Exception as exc:
                snap = AgentSnapshot(
                    agent_id=adapter.agent_id,
                    display_name=adapter.display_name,
                    status=AgentStatus.WARNING,
                    is_running=False,
                    notice=f"Adapter error ({type(exc).__name__})",
                    last_updated=cur_now,
                )
            agents[adapter.agent_id] = snap

        return HudSnapshot(agents=agents, updated_at=cur_now)
