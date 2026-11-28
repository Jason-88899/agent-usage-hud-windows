"""Read-only telemetry adapters for local coding agents."""

from .aggregator import HudAggregator
from .antigravity_adapter import AntigravityAdapter, classify_model_family
from .base import BaseAgentAdapter, FileCache
from .codex_adapter import CodexAdapter
from .deepseek_adapter import DeepSeekAdapter

__all__ = [
    "AntigravityAdapter",
    "BaseAgentAdapter",
    "CodexAdapter",
    "DeepSeekAdapter",
    "FileCache",
    "HudAggregator",
    "classify_model_family",
]
