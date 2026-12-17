"""Unit tests for app.context_compression — the staged compression pipeline,
trigger boundary, hard budget gate, and metrics.

Each stage is tested in isolation, then the pipeline as a whole, then the
trigger/budget decision functions. The system prompt and recent turns must
survive every stage verbatim.
"""

from __future__ import annotations

# ── helpers ─────────────────────────────────────────────────────────────


def _settings(**overrides):
    from app.context_compression import CompressionSettings

    return CompressionSettings(enabled=True, **overrides)


def _metrics():
    from app.context_compression import CompressionMetrics

    return CompressionMetrics()


def _long_conversation(n_turns: int = 20, chars_per_turn: int = 400) -> list[dict]:
    """System prompt + n alternating user/assistant turns of filler text."""
    msgs: list[dict] = [{"role": "system", "content": "You are a helpful assistant."}]
    for i in range(n_turns):
        role = "user" if i % 2 == 0 else "assistant"
        msgs.append({"role": role, "content": f"Turn {i}: " + "x" * chars_per_turn})
    return msgs


# ── token counting ──────────────────────────────────────────────────────


def test_count_message_tokens_counts_text():
    from app.context_compression import count_message_tokens

    msgs = [{"role": "user", "content": "a" * 400}]
    # 400 chars / 4 = 100 tokens
    assert count_message_tokens(msgs) == 100


def test_count_message_tokens_empty():
    from app.context_compression import count_message_tokens

    assert count_message_tokens([]) == 0


# ── stage 1: session dedup ──────────────────────────────────────────────


def test_session_dedup_removes_repeated_content():
    from app.context_compression import _deduplicate_sessions

    msgs = [
        {"role": "user", "content": "same message"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "same message"},  # exact repeat
    ]
    cleaned, saved = _deduplicate_sessions(msgs)
    assert len(cleaned) == 2
    assert saved > 0


def test_session_dedup_keeps_distinct_content():
    from app.context_compression import _deduplicate_sessions

    msgs = [
        {"role": "user", "content": "first question"},
        {"role": "user", "content": "second question"},
    ]
    cleaned, saved = _deduplicate_sessions(msgs)
    assert len(cleaned) == 2
    assert saved == 0


# ── stage 2: tool output compression ────────────────────────────────────


def test_tool_output_compress_truncates_long_outputs():
    from app.context_compression import _compress_tool_outputs

    long = "y" * 10000
    msgs = [{"role": "tool", "tool_call_id": "t1", "content": long}]
    modified, saved = _compress_tool_outputs(msgs, max_chars=2000, min_chars=50)
    assert len(modified[0]["content"]) < len(long)
    assert "[truncated]" in modified[0]["content"]
    assert saved > 0


def test_tool_output_compress_keeps_short_outputs():
    from app.context_compression import _compress_tool_outputs

    msgs = [{"role": "tool", "tool_call_id": "t1", "content": "short result"}]
    modified, saved = _compress_tool_outputs(msgs, max_chars=2000, min_chars=50)
    assert modified[0]["content"] == "short result"
    assert saved == 0


# ── stage 3: turn condensation ──────────────────────────────────────────


def test_turn_condense_preserves_system_prompt_verbatim():
    from app.context_compression import _condense_turns

    system = "You are a helpful assistant with IMPORTANT rules."
    msgs = [
        {"role": "system", "content": system},
        {"role": "user", "content": "a" * 1000},
        {"role": "assistant", "content": "b" * 1000},
        {"role": "user", "content": "recent question"},
    ]
    condensed, _saved = _condense_turns(msgs, preserve_system=True, preserve_last_n=1)
    assert condensed[0]["content"] == system


def test_turn_condense_preserves_recent_turns_verbatim():
    from app.context_compression import _condense_turns

    msgs = _long_conversation(n_turns=10)
    recent_user = msgs[-1]
    condensed, _saved = _condense_turns(msgs, preserve_system=True, preserve_last_n=4)
    # Last turn kept verbatim
    assert condensed[-1] == recent_user
    # Old turns condensed to placeholders
    assert "condensed" in condensed[1]["content"]


def test_turn_condense_short_conversation_untouched():
    from app.context_compression import _condense_turns

    msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    condensed, saved = _condense_turns(msgs, preserve_system=True, preserve_last_n=4)
    assert condensed == msgs
    assert saved == 0


# ── full pipeline ───────────────────────────────────────────────────────


def test_compress_messages_pipeline_runs_all_stages():
    from app.context_compression import compress_messages

    msgs = _long_conversation(n_turns=30)
    msgs[5]["content"] = "z" * 10000  # long tool-like output to truncate
    s = _settings()
    m = _metrics()
    out = compress_messages(msgs, s, m)
    assert m.tokens_before > 0
    assert m.tokens_after < m.tokens_before
    assert m.techniques_applied  # at least one technique ran
    # System prompt survived
    assert out[0]["role"] == "system"
    assert out[0]["content"] == "You are a helpful assistant."
    # Last turn survived verbatim
    assert out[-1] == msgs[-1]


def test_compress_messages_disabled_is_noop():
    from app.context_compression import CompressionSettings, compress_messages

    msgs = _long_conversation()
    s = CompressionSettings(enabled=False)
    m = _metrics()
    out = compress_messages(msgs, s, m)
    assert out == msgs
    assert not m.triggered


def test_compress_messages_does_not_mutate_original():
    from app.context_compression import compress_messages

    msgs = _long_conversation(n_turns=30)
    original_copy = [dict(m) for m in msgs]
    s = _settings()
    m = _metrics()
    compress_messages(msgs, s, m)
    assert msgs == original_copy


def test_compress_messages_respects_stage_toggles():
    from app.context_compression import compress_messages

    msgs = _long_conversation(n_turns=30)
    # Only turn condense on; the other stages must not add techniques.
    s = _settings(
        stage_session_dedup=False,
        stage_tool_output_compress=False,
        stage_turn_condense=True,
    )
    m = _metrics()
    compress_messages(msgs, s, m)
    assert "turn_condense" in m.techniques_applied
    assert "session_dedup" not in m.techniques_applied
    assert "tool_output_compress" not in m.techniques_applied


# ── trigger boundary ────────────────────────────────────────────────────


def test_should_compress_triggers_over_threshold():
    from app.context_compression import should_compress

    s = _settings(auto_trigger_threshold_pct=85.0, reserve_headroom_tokens=1000)
    # usable = 100000 - 1000 = 99000; threshold = 99000 * 0.85 = 84150
    assert should_compress(prompt_tokens=85000, model_context_window=100000, settings=s)


def test_should_compress_no_trigger_under_threshold():
    from app.context_compression import should_compress

    s = _settings(auto_trigger_threshold_pct=85.0, reserve_headroom_tokens=1000)
    assert not should_compress(prompt_tokens=80000, model_context_window=100000, settings=s)


def test_should_compress_disabled_never_triggers():
    from app.context_compression import CompressionSettings, should_compress

    s = CompressionSettings(enabled=False)
    assert not should_compress(prompt_tokens=999999, model_context_window=100000, settings=s)


def test_should_compress_zero_window_never_triggers():
    from app.context_compression import should_compress

    s = _settings()
    assert not should_compress(prompt_tokens=1000, model_context_window=0, settings=s)


# ── context budget ──────────────────────────────────────────────────────


def test_budget_disabled_is_noop():
    from app.context_compression import ContextBudgetSettings, CompressionSettings, enforce_context_budget

    budget = ContextBudgetSettings(enabled=False, mode="reject", cap_tokens=100)
    comp = CompressionSettings(enabled=False)
    wants, m = enforce_context_budget(
        prompt_tokens=999999, model_context_window=128000, budget=budget, compression_settings=comp,
    )
    assert not wants
    assert not m.budget_exceeded


def test_budget_reject_mode_flags_exceeded():
    from app.context_compression import ContextBudgetSettings, CompressionSettings, enforce_context_budget

    budget = ContextBudgetSettings(enabled=True, mode="reject", action="reject", cap_tokens=1000)
    comp = CompressionSettings(enabled=False)
    wants, m = enforce_context_budget(
        prompt_tokens=2000, model_context_window=128000, budget=budget, compression_settings=comp,
    )
    assert wants
    assert m.budget_exceeded
    assert m.budget_action == "reject"


def test_budget_compress_mode_flags_exceeded():
    from app.context_compression import ContextBudgetSettings, CompressionSettings, enforce_context_budget

    budget = ContextBudgetSettings(enabled=True, mode="compress", action="compress", cap_tokens=1000)
    comp = CompressionSettings(enabled=False)
    wants, m = enforce_context_budget(
        prompt_tokens=2000, model_context_window=128000, budget=budget, compression_settings=comp,
    )
    assert wants
    assert m.budget_exceeded
    assert m.budget_action == "compress"


def test_budget_under_cap_is_noop():
    from app.context_compression import ContextBudgetSettings, CompressionSettings, enforce_context_budget

    budget = ContextBudgetSettings(enabled=True, mode="reject", action="reject", cap_tokens=100000)
    comp = CompressionSettings(enabled=False)
    wants, m = enforce_context_budget(
        prompt_tokens=50000, model_context_window=128000, budget=budget, compression_settings=comp,
    )
    assert not wants
    assert not m.budget_exceeded


def test_budget_zero_cap_is_noop():
    from app.context_compression import ContextBudgetSettings, CompressionSettings, enforce_context_budget

    budget = ContextBudgetSettings(enabled=True, mode="reject", action="reject", cap_tokens=0)
    comp = CompressionSettings(enabled=False)
    wants, m = enforce_context_budget(
        prompt_tokens=999999, model_context_window=128000, budget=budget, compression_settings=comp,
    )
    assert not wants


# ── overflow routing helper ─────────────────────────────────────────────


def test_find_larger_window_model_prefers_smallest_fitting():
    from app.context_compression import find_larger_window_model

    limits = {"small": 8000, "medium": 32000, "large": 200000}
    picked = find_larger_window_model(["small", "medium", "large"], limits, prompt_tokens=10000)
    assert picked == "medium"


def test_find_larger_window_model_none_fit():
    from app.context_compression import find_larger_window_model

    limits = {"small": 8000}
    assert find_larger_window_model(["small"], limits, prompt_tokens=10000) is None


# ── metrics ─────────────────────────────────────────────────────────────


def test_metrics_savings_calculation():
    from app.context_compression import CompressionMetrics

    m = CompressionMetrics(tokens_before=1000, tokens_after=700)
    assert m.savings == 300
    assert m.savings_pct == 30.0


def test_build_compression_header_only_when_triggered():
    from app.context_compression import CompressionMetrics, build_compression_header

    assert build_compression_header(CompressionMetrics()) == {}
    m = CompressionMetrics(tokens_before=100, tokens_after=50, triggered=True)
    headers = build_compression_header(m)
    assert headers["x-orca-context-compressed"] == "true"
    assert headers["x-orca-context-tokens-before"] == "100"
    assert headers["x-orca-context-tokens-after"] == "50"


# ── settings mapping ────────────────────────────────────────────────────


def test_settings_from_config_defaults_off(isolated_env):
    from app.config import Settings
    from app.context_compression import settings_from_config

    s = Settings(_env_file=None)
    cs = settings_from_config(s)
    assert cs.enabled is False


def test_budget_from_config_defaults_off(isolated_env):
    from app.config import Settings
    from app.context_compression import budget_from_config

    s = Settings(_env_file=None)
    bs = budget_from_config(s)
    assert bs.enabled is False
    assert bs.mode == "off"
    assert bs.cap_tokens == 0
