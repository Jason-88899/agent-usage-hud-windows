"""Shared data contract for Win Agent HUD adapters and UI."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class AgentStatus(str, Enum):
    """Operational state of an agent or individual task/session."""

    WORKING = "working"
    IDLE = "idle"
    DONE = "done"
    WARNING = "warning"
    OFFLINE = "offline"


@dataclass
class TokenBreakdown:
    """Token usage breakdown across prompt, cache, completion, and reasoning.

    Notes on ``total_tokens``:
        ``cached_tokens`` is tracked separately for visibility into prompt cache
        hits, and is NOT added again in ``total_tokens`` because providers
        (OpenAI/Codex, Gemini, DeepSeek) already include cached input tokens in
        ``input_tokens`` (or report ``cached_tokens`` as a subset of
        ``input_tokens``). Therefore:
        ``total_tokens = input_tokens + output_tokens + reasoning_tokens``.
    """

    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        """Total non-double-counted tokens (input + output + reasoning)."""
        return self.input_tokens + self.output_tokens + self.reasoning_tokens

    def __add__(self, other: TokenBreakdown) -> TokenBreakdown:
        if not isinstance(other, TokenBreakdown):
            return NotImplemented
        return TokenBreakdown(
            input_tokens=self.input_tokens + other.input_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
        )

    def add_in_place(self, other: TokenBreakdown) -> None:
        """Accumulate counts from ``other`` into this instance."""
        self.input_tokens += other.input_tokens
        self.cached_tokens += other.cached_tokens
        self.output_tokens += other.output_tokens
        self.reasoning_tokens += other.reasoning_tokens


@dataclass
class ModelFamilyUsage:
    """Aggregated token usage for a model family and its individual models."""

    family: str  # "Gemini", "GPT", "Claude Code", "Other"
    tokens: TokenBreakdown = field(default_factory=TokenBreakdown)
    models: dict[str, TokenBreakdown] = field(default_factory=dict)


@dataclass
class QuotaWindow:
    """Rate-limit or quota utilization window."""

    label: str
    used_percent: float
    remaining_percent: float
    resets_at: str | None = None
    reset_in_text: str | None = None


@dataclass
class BalanceInfo:
    """Monetary or credit balance associated with an agent account."""

    currency: str
    amount: float
    available: bool = True
    label: str = ""


@dataclass
class TaskItem:
    """Summary of a recent or active session/task (never holds raw chat secrets)."""

    session_id: str
    title: str
    status: AgentStatus
    model: str | None = None
    updated_at: float = 0.0
    detail: str = ""


@dataclass
class AgentSnapshot:
    """Point-in-time read-only telemetry snapshot for a single agent."""

    agent_id: str  # "openai" | "antigravity" | "deepseek"
    display_name: str  # "ChatGPT / Codex" | "Antigravity" | "DeepSeek Harness"
    status: AgentStatus = AgentStatus.OFFLINE
    is_running: bool = False
    tokens_today: TokenBreakdown = field(default_factory=TokenBreakdown)
    tokens_24h: TokenBreakdown = field(default_factory=TokenBreakdown)
    tokens_7d: TokenBreakdown = field(default_factory=TokenBreakdown)
    tokens_total: TokenBreakdown = field(default_factory=TokenBreakdown)
    model_families: list[ModelFamilyUsage] = field(default_factory=list)
    quotas: list[QuotaWindow] = field(default_factory=list)
    balances: list[BalanceInfo] = field(default_factory=list)
    tasks: list[TaskItem] = field(default_factory=list)
    account_label: str | None = None
    notice: str | None = None
    last_updated: float = 0.0


@dataclass
class HudSnapshot:
    """Combined read-only telemetry snapshot across all monitored agents."""

    agents: dict[str, AgentSnapshot] = field(default_factory=dict)
    updated_at: float = 0.0
