"""Context compression and budget enforcement for /v1/chat/completions.

Provides:
  * A trigger check that fires when the prompt exceeds (usable_context - headroom).
  * A staged compression pipeline: session-dedup → tool-output-compress →
    turn-condense (preserving system prompt + last N turns verbatim).
  * A hard context-budget gate (default off): reject or compress when over cap.
  * Metrics recording (tokens before/after, techniques applied).

All behaviour is default-off so existing routing is unchanged.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.config import Settings

from app.auto_routing import estimate_prompt_tokens


# ── Enums & data classes ────────────────────────────────────────────────


class BudgetAction(str, Enum):
    """What to do when a request exceeds the hard context budget."""
    REJECT = "reject"
    COMPRESS = "compress"


class CompressionTechnique(str, Enum):
    """Individual techniques in the compression pipeline."""
    SESSION_DEDUP = "session_dedup"
    TOOL_OUTPUT_COMPRESS = "tool_output_compress"
    TURN_CONDENSE = "turn_condense"


@dataclass
class CompressionMetrics:
    """Record what happened during compression for analytics."""
    tokens_before: int = 0
    tokens_after: int = 0
    techniques_applied: list[str] = field(default_factory=list)
    technique_savings: dict[str, int] = field(default_factory=dict)
    triggered: bool = False
    budget_exceeded: bool = False
    budget_action: str | None = None

    @property
    def savings(self) -> int:
        return max(0, self.tokens_before - self.tokens_after)

    @property
    def savings_pct(self) -> float:
        if self.tokens_before == 0:
            return 0.0
        return round(self.savings / self.tokens_before * 100, 2)


@dataclass
class ContextBudgetSettings:
    """Hard context budget configuration."""
    enabled: bool = False
    mode: str = "off"  # "off" = disabled, "reject" or "compress"
    cap_tokens: int = 0  # 0 means no cap (same as disabled)
    action: str = "reject"  # "reject" or "compress"

    def _active(self) -> bool:
        """Whether the budget actually bites: enabled and non-default mode."""
        return self.enabled and self.mode != "off" and self.cap_tokens > 0


@dataclass
class CompressionSettings:
    """Per-request compression configuration."""
    enabled: bool = False
    auto_trigger_enabled: bool = True
    auto_trigger_threshold_pct: float = 85.0  # trigger at 85% of usable context
    reserve_headroom_tokens: int = 1024  # always leave this many tokens free
    # Per-stage toggles — all default on when compression is enabled
    stage_session_dedup: bool = True
    stage_tool_output_compress: bool = True
    stage_turn_condense: bool = True
    # Turn condensation preserves these
    preserve_system_prompt: bool = True
    preserve_last_n_turns: int = 4  # most recent user+assistant pairs
    # Tool output compression
    tool_output_max_chars: int = 2000  # truncate long tool outputs to this
    tool_output_min_chars: int = 50  # don't bother compressing tiny outputs
    # Session deduplication
    dedup_window_size: int = 10  # look back this many turns for duplicates
    dedup_min_repeats: int = 3  # only dedup content appearing this many times


def settings_from_config(cfg: "Settings") -> CompressionSettings:
    """Build compression settings from the engine's Settings object."""
    return CompressionSettings(
        enabled=cfg.context_compression_enabled,
        auto_trigger_enabled=cfg.context_compression_auto_trigger_threshold_pct < 100,
        auto_trigger_threshold_pct=cfg.context_compression_auto_trigger_threshold_pct,
        reserve_headroom_tokens=cfg.context_compression_reserve_headroom_tokens,
        stage_session_dedup=cfg.context_compression_stage_session_dedup,
        stage_tool_output_compress=cfg.context_compression_stage_tool_output_compress,
        stage_turn_condense=cfg.context_compression_stage_turn_condense,
        preserve_system_prompt=cfg.context_compression_preserve_system_prompt,
        preserve_last_n_turns=cfg.context_compression_preserve_last_n_turns,
        tool_output_max_chars=cfg.context_compression_tool_output_max_chars,
        tool_output_min_chars=cfg.context_compression_tool_output_min_chars,
        dedup_window_size=cfg.context_compression_dedup_window_size,
        dedup_min_repeats=cfg.context_compression_dedup_min_repeats,
    )


def budget_from_config(cfg: "Settings") -> ContextBudgetSettings:
    """Build budget settings from the engine's Settings object."""
    return ContextBudgetSettings(
        enabled=cfg.context_budget_enabled or cfg.context_budget_mode != "off",
        mode=cfg.context_budget_mode,
        cap_tokens=cfg.context_budget_cap_tokens,
        action=cfg.context_budget_action,
    )


# ── Token estimation helpers ────────────────────────────────────────────


def count_message_tokens(messages: list[dict]) -> int:
    """Estimate token count for a list of message dicts.

    Uses the same heuristic as estimate_prompt_tokens but scoped to messages
    only. Roughly 4 characters per token, plus overhead for tool definitions
    and calls embedded in messages.
    """
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    text = part.get("text", "")
                    if isinstance(text, str):
                        total += len(text)
                    url = part.get("image_url", {})
                    if isinstance(url, dict) and url.get("url"):
                        # Images are counted as ~256 tokens each (rough avg)
                        total += 256
        # Tool calls in messages
        for call in msg.get("tool_calls") or []:
            func = (call or {}).get("function", {}) or {}
            args = func.get("arguments", "")
            if isinstance(args, str):
                total += len(args)
    return total // 4


def count_messages_tokens(messages: list[dict]) -> int:
    """Alias for count_message_tokens — kept for compatibility with callers
    that may reference the old name."""
    return count_message_tokens(messages)


# ── Compression stages ──────────────────────────────────────────────────


def _deduplicate_sessions(messages: list[dict], window: int = 10) -> tuple[list[dict], int]:
    """Remove repeated consecutive turns within a sliding window.

    Returns (cleaned_messages, tokens_saved).
    """
    if not messages:
        return messages, 0

    cleaned: list[dict] = []
    seen_texts: list[str] = []
    total_saved = 0

    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            text_key = f"text:{content[:100]}"
        elif isinstance(content, list):
            texts = [p.get("text", "") for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)]
            text_key = f"parts:{'|'.join(texts[:3])}"
        else:
            text_key = ""

        if text_key and text_key in seen_texts[-window:] if seen_texts else False:
            # Count approximate tokens saved
            char_count = len(content) if isinstance(content, str) else sum(
                len(p.get("text", "")) for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)
            )
            total_saved += char_count // 4
            continue

        cleaned.append(msg)
        if text_key:
            seen_texts.append(text_key)

    return cleaned, total_saved


def _compress_tool_outputs(
    messages: list[dict],
    max_chars: int = 2000,
    min_chars: int = 50,
) -> tuple[list[dict], int]:
    """Truncate oversized tool output content, keeping first/last portions.

    Returns (modified_messages, tokens_saved).
    """
    if not messages:
        return messages, 0

    modified = list(messages)
    total_saved = 0

    for i, msg in enumerate(modified):
        content = msg.get("content")
        if isinstance(content, str) and len(content) > max_chars:
            truncated = content[:max_chars // 2] + "\n... [truncated] ...\n" + content[-max_chars // 2:]
            modified[i] = {**msg, "content": truncated}
            total_saved += (len(content) - max_chars) // 4
        elif isinstance(content, list):
            new_parts = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    text = part["text"]
                    if len(text) > max_chars and len(text) > min_chars:
                        truncated = text[:max_chars // 2] + "\n... [truncated] ...\n" + text[-max_chars // 2:]
                        new_parts.append({**part, "text": truncated})
                        total_saved += (len(text) - max_chars) // 4
                    else:
                        new_parts.append(part)
                else:
                    new_parts.append(part)
            if new_parts != content:
                modified[i] = {**msg, "content": new_parts}

    return modified, total_saved


def _condense_turns(
    messages: list[dict],
    preserve_system: bool = True,
    preserve_last_n: int = 4,
) -> tuple[list[dict], int]:
    """Condense older turns while preserving system prompt and recent conversation.

    Strategy:
      - Keep system message(s) verbatim
      - Keep the last `preserve_last_n` user+assistant pairs verbatim
      - For older turns, replace content with a summary placeholder

    Returns (condensed_messages, tokens_saved).
    """
    if not messages:
        return messages, 0

    # Separate system messages from conversation turns
    system_msgs = []
    conv_msgs = []
    for msg in messages:
        role = msg.get("role", "")
        if role == "system":
            system_msgs.append(msg)
        else:
            conv_msgs.append(msg)

    if not conv_msgs:
        return messages, 0

    # Determine how many recent turns to preserve (pairs of user+assistant)
    preserved_count = preserve_last_n * 2  # user + assistant pairs
    preserve_from = max(0, len(conv_msgs) - preserved_count)

    if preserve_from >= len(conv_msgs):
        # Nothing to condense
        return messages, 0

    condensed: list[dict] = list(system_msgs)
    total_saved = 0

    # Condense older turns
    for i in range(preserve_from):
        msg = conv_msgs[i]
        content = msg.get("content")
        if isinstance(content, str):
            char_count = len(content)
            condensed.append({
                **msg,
                "content": f"[{char_count // 4} tokens condensed to summary]",
            })
            total_saved += char_count // 4
        elif isinstance(content, list):
            char_count = sum(
                len(p.get("text", "")) for p in content
                if isinstance(p, dict) and isinstance(p.get("text"), str)
            )
            condensed.append({
                **msg,
                "content": f"[{char_count // 4} tokens condensed to summary]",
            })
            total_saved += char_count // 4
        else:
            condensed.append(msg)

    # Append preserved recent turns verbatim
    condensed.extend(conv_msgs[preserve_from:])

    return condensed, total_saved


# ── Main compression engine ─────────────────────────────────────────────


def compress_messages(
    messages: list[dict],
    settings: CompressionSettings,
    metrics: CompressionMetrics,
) -> list[dict]:
    """Run the full compression pipeline on messages.

    Pipeline order:
      1. Session dedup (if enabled)
      2. Tool output compression (if enabled)
      3. Turn condensation (if enabled)

    Each stage is individually toggleable via settings. The original messages
    are never mutated — a copy is made before the first stage.
    """
    if not settings.enabled:
        return messages

    # Deep copy to avoid mutating the original
    import copy
    working = copy.deepcopy(messages)

    metrics.tokens_before = count_message_tokens(working)

    # Stage 1: Session deduplication
    if settings.stage_session_dedup:
        deduped, saved = _deduplicate_sessions(
            working, window=settings.dedup_window_size
        )
        if saved > 0:
            working = deduped
            metrics.techniques_applied.append(CompressionTechnique.SESSION_DEDUP.value)
            metrics.technique_savings[CompressionTechnique.SESSION_DEDUP.value] = saved

    # Stage 2: Tool output compression
    if settings.stage_tool_output_compress:
        compressed, saved = _compress_tool_outputs(
            working,
            max_chars=settings.tool_output_max_chars,
            min_chars=settings.tool_output_min_chars,
        )
        if saved > 0:
            working = compressed
            metrics.techniques_applied.append(CompressionTechnique.TOOL_OUTPUT_COMPRESS.value)
            metrics.technique_savings[CompressionTechnique.TOOL_OUTPUT_COMPRESS.value] = saved

    # Stage 3: Turn condensation
    if settings.stage_turn_condense:
        condensed, saved = _condense_turns(
            working,
            preserve_system=settings.preserve_system_prompt,
            preserve_last_n=settings.preserve_last_n_turns,
        )
        if saved > 0:
            working = condensed
            metrics.techniques_applied.append(CompressionTechnique.TURN_CONDENSE.value)
            metrics.technique_savings[CompressionTechnique.TURN_CONDENSE.value] = saved

    metrics.tokens_after = count_message_tokens(working)
    return working


# ── Trigger logic ───────────────────────────────────────────────────────


def should_compress(
    *,
    prompt_tokens: int,
    model_context_window: int,
    settings: CompressionSettings,
    reserve_headroom: int = 0,
) -> bool:
    """Decide whether compression should be triggered.

    Trigger when: prompt_tokens > (context_window - headroom) * threshold_pct
    where headroom = reserve_headroom_tokens + any additional reserve passed in.
    """
    if not settings.enabled or not settings.auto_trigger_enabled:
        return False

    effective_headroom = reserve_headroom or settings.reserve_headroom_tokens
    usable = model_context_window - effective_headroom
    if usable <= 0:
        return False

    threshold = usable * (settings.auto_trigger_threshold_pct / 100.0)
    return prompt_tokens > threshold


# ── Context budget enforcement ──────────────────────────────────────────


def enforce_context_budget(
    *,
    prompt_tokens: int,
    model_context_window: int,
    budget: ContextBudgetSettings,
    compression_settings: CompressionSettings,
) -> tuple[bool, CompressionMetrics]:
    """Check if the request violates the hard context budget.

    Returns (should_compress_or_reject, metrics).

    When budget is disabled (mode="off" or cap_tokens=0), returns immediately
    with budget_exceeded=False.

    When enabled:
      - If prompt_tokens <= cap_tokens: no action needed
      - If prompt_tokens > cap_tokens:
          * mode="reject": set budget_action="reject"
          * mode="compress": set budget_action="compress" and enable compression
    """
    metrics = CompressionMetrics()
    metrics.tokens_before = prompt_tokens

    if not budget._active():
        return False, metrics

    if prompt_tokens <= budget.cap_tokens:
        return False, metrics

    metrics.budget_exceeded = True
    metrics.tokens_before = prompt_tokens

    if budget.action == "compress":
        # Enable compression to try to fit within budget
        compression_settings.enabled = True
        metrics.budget_action = "compress"
        metrics.techniques_applied.append("budget_forced_compression")
        return True, metrics
    else:
        # Reject mode
        metrics.budget_action = "reject"
        return True, metrics


# ── Overflow routing helper ─────────────────────────────────────────────


def find_larger_window_model(
    candidates: list[str],
    context_limits: dict[str, int] | None,
    prompt_tokens: int,
) -> str | None:
    """Find a candidate model whose context window can accommodate the prompt.

    Used when the primary arm's window is too small for the prompt.
    Returns the best-fit larger model, or None if no candidate fits.
    """
    if context_limits is None:
        return None

    # Filter to models that can actually hold the prompt
    fitting = [
        m for m in candidates
        if m in context_limits and context_limits[m] >= prompt_tokens
    ]
    if fitting:
        # Prefer the smallest model that fits (cost-efficient)
        fitting.sort(key=lambda m: context_limits[m])
        return fitting[0]
    return None


# ── Analytics integration helper ────────────────────────────────────────


def build_compression_header(metrics: CompressionMetrics) -> dict[str, str]:
    """Build x-orca-context-* headers for the response."""
    headers: dict[str, str] = {}
    if metrics.triggered:
        headers["x-orca-context-compressed"] = "true"
        headers["x-orca-context-tokens-before"] = str(metrics.tokens_before)
        headers["x-orca-context-tokens-after"] = str(metrics.tokens_after)
        headers["x-orca-context-savings-pct"] = str(metrics.savings_pct)
        headers["x-orca-context-techniques"] = ",".join(metrics.techniques_applied)
    if metrics.budget_exceeded:
        headers["x-orca-context-budget-exceeded"] = "true"
        headers["x-orca-context-budget-action"] = metrics.budget_action or "unknown"
    return headers


def record_compression_metrics_to_log(
    metrics: CompressionMetrics,
) -> dict[str, Any] | None:
    """Return a dict suitable for inclusion in the RequestLog extra fields.

    Returns None when no compression occurred.
    """
    if not metrics.triggered and not metrics.budget_exceeded:
        return None
    result: dict[str, Any] = {
        "context_compression_triggered": metrics.triggered,
        "context_tokens_before": metrics.tokens_before,
        "context_tokens_after": metrics.tokens_after,
        "context_savings_pct": metrics.savings_pct,
        "context_techniques": metrics.techniques_applied,
    }
    if metrics.budget_exceeded:
        result["context_budget_exceeded"] = True
        result["context_budget_action"] = metrics.budget_action
    return result
