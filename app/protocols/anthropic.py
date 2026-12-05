"""Anthropic Messages API ↔ internal OpenAI format translation.

Pure functions + one pure async stream transformer. The caller-visible
limitations are listed in integrations/claude-code.md; the load-bearing
mapping decisions are:

- `thinking` (request param and history blocks) is DROPPED with a log
  warning, never rejected — Claude Code sends it whenever extended
  thinking is on, and a 400 would make the whole client unusable.
- `tool_result` blocks in a user message split into separate OpenAI
  `role: "tool"` messages (emitted first, matching OpenAI's requirement
  that tool results directly follow the assistant tool_calls turn).
- Anthropic has no 422: invalid requests are 400 `invalid_request_error`.
- Streaming relies on the engine's auto-injected
  `stream_options.include_usage`: the usage-bearing frame arrives AFTER
  the finish_reason frame, so `message_delta` (stop_reason + usage) is
  emitted at end-of-stream from recorded state.
- Streamed tool-call fragments are buffered per tool-call index and
  flushed as complete `tool_use` blocks — as soon as the model moves on
  to text again, or at end-of-stream: OpenAI-format streams may
  interleave fragments of concurrent tool calls, while Anthropic content
  blocks are strictly sequential, and the client must still see text and
  tool calls in the order the model produced them.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator, AsyncIterable

import anyio
import structlog
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.protocols import clamp_stop_sequences, require_text
from app.protocols.sse import finish_quietly

logger = structlog.get_logger()


# ── Request schema ─────────────────────────────────────────────────────

class AnthropicMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: str | list[dict]


class AnthropicMessagesRequest(BaseModel):
    """Wire schema for POST /v1/messages. Extra fields tolerated (the real
    API grows fields regularly; unknown ones are ignored, not rejected)."""

    model_config = ConfigDict(extra="allow")

    model: str
    messages: list[AnthropicMessage] = Field(min_length=1)
    # The real API rejects max_tokens < 1 with a 400. Enforce it here or
    # the upstream's own BadRequest comes back through the engine as a
    # retryable 500 api_error, which SDKs back off and retry forever for
    # a request that can never succeed.
    max_tokens: int = Field(gt=0)
    system: str | list[dict] | None = None
    tools: list[dict] | None = None
    tool_choice: dict | None = None
    # Ranges are the Anthropic API's own. Out-of-range values would be
    # rejected by the upstream as a BadRequest, which the engine reports
    # as a retryable 500 api_error — so bound them here, where the failure
    # is still an honest 400 invalid_request_error.
    temperature: float | None = Field(default=None, ge=0.0, le=1.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    top_k: int | None = Field(default=None, ge=0)
    stop_sequences: list[str] | None = None
    stream: bool = False
    metadata: dict | None = None
    thinking: dict | None = None
    cache_control: dict | None = None


# ── Request translation (Anthropic → OpenAI) ───────────────────────────

def _invalid(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail=message)


def _with_cache_control(translated: dict, original: dict) -> dict:
    control = original.get("cache_control")
    if control is not None:
        if not isinstance(control, dict):
            raise _invalid("cache_control must be an object")
        translated["cache_control"] = dict(control)
    return translated


def _system_content(system: str | list[dict]) -> str | list[dict]:
    """The `system` param is text-only per the Anthropic API (string or
    text blocks). Anything else — an image block a client tucked into a
    role:"system" message inside messages[], which this surface tolerates
    — has no OpenAI system-message equivalent, so it is dropped with a
    log rather than silently vanishing."""
    if isinstance(system, str):
        return system
    parts: list[dict] = []
    dropped = 0
    for b in system:
        if isinstance(b, dict) and b.get("type") == "text":
            text = require_text(b.get("text"), field="system[].text")
            if text:
                parts.append(_with_cache_control({"type": "text", "text": text}, b))
        else:
            dropped += 1
    if dropped:
        logger.warning("anthropic_non_text_system_block_dropped", count=dropped)
    if any("cache_control" in part for part in parts):
        return parts
    return "\n\n".join(part["text"] for part in parts)


def _image_part(block: dict) -> dict:
    source = block.get("source") or {}
    stype = source.get("type")
    if stype == "base64":
        media = source.get("media_type", "application/octet-stream")
        return _with_cache_control({
            "type": "image_url",
            "image_url": {"url": f"data:{media};base64,{source.get('data', '')}"},
        }, block)
    if stype == "url":
        return _with_cache_control(
            {"type": "image_url", "image_url": {"url": source.get("url", "")}}, block,
        )
    raise _invalid(f"Unsupported image source type: {stype!r}")


def _split_tool_result_content(content, *, preserve_blocks: bool = False) -> tuple[str | list[dict], list[dict]]:
    """Split tool_result.content into (text, image parts).

    Unmarked results retain the existing text flattening/image handoff to
    the following user message. Marked results use LiteLLM's multipart
    tool-message representation to keep their cache breakpoint in place.
    """
    if content is None:
        return "", []
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        return str(content), []
    texts: list[str] = []
    parts: list[dict] = []
    images: list[dict] = []
    for b in content:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            text = require_text(b.get("text"), field="tool_result.content[].text")
            if text:
                texts.append(text)
                parts.append(_with_cache_control({"type": "text", "text": text}, b))
        elif b.get("type") == "image":
            image = _image_part(b)
            images.append(image)
            parts.append(image)
    if preserve_blocks:
        # LiteLLM supports multipart tool messages. Keep a marked result's
        # boundaries and images inside that result, so its breakpoint still
        # ends at the content the caller selected.
        return parts, []
    return "\n\n".join(texts), images


_DROPPED_BLOCK_TYPES = {"thinking", "redacted_thinking"}


def _translate_assistant_message(blocks: list[dict]) -> dict:
    parts: list[dict] = []
    tool_calls: list[dict] = []
    for block in blocks:
        btype = block.get("type")
        if btype == "text":
            text = require_text(block.get("text"), field="messages[].content[].text")
            parts.append(_with_cache_control({"type": "text", "text": text}, block))
        elif btype == "tool_use":
            name = block.get("name")
            if not isinstance(name, str) or not name:
                # The upstream rejects an empty function name with a 400
                # the engine would report as a retryable 503 — fail here.
                raise _invalid("tool_use block requires a non-empty string 'name'")
            tool_calls.append(_with_cache_control({
                "id": block.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(block.get("input") or {}),
                },
            }, block))
        elif btype in _DROPPED_BLOCK_TYPES:
            continue
        else:
            raise _invalid(f"Unsupported content block type in assistant message: {btype!r}")
    content = parts if any("cache_control" in part for part in parts) else "".join(p["text"] for p in parts)
    out: dict = {"role": "assistant", "content": content or None}
    if tool_calls:
        out["tool_calls"] = tool_calls
    if out["content"] is None and not tool_calls:
        # Every block was dropped (thinking-only turn — Claude Code sends
        # these on extended-thinking/compacted histories). The engine's
        # `exclude_none` dump would strip the None and upstreams reject a
        # bare {"role": "assistant"}; keep the turn with empty content
        # rather than leaking dropped thinking text or losing the turn.
        out["content"] = ""
    return out


def _translate_user_message(blocks: list[dict]) -> list[dict]:
    """One Anthropic user message may carry tool_result blocks plus regular
    content. OpenAI needs the tool results as their own `role: "tool"`
    messages (first), then the remaining content as a user message.
    Unmarked tool images retain the existing handoff to that user message;
    marked results stay multipart until LiteLLM's provider conversion."""
    tool_messages: list[dict] = []
    parts: list[dict] = []
    for block in blocks:
        btype = block.get("type")
        if btype == "tool_result":
            tool_use_id = block.get("tool_use_id")
            if not isinstance(tool_use_id, str) or not tool_use_id:
                # Same rule as tool definitions: an empty/missing id reaches
                # the upstream as a malformed tool message and comes back
                # as a retryable 503 for a request that can never succeed.
                raise _invalid("tool_result block requires a non-empty string 'tool_use_id'")
            content = block.get("content")
            marked = block.get("cache_control") is not None or (
                isinstance(content, list) and any(
                    isinstance(part, dict) and part.get("cache_control") is not None for part in content
                )
            )
            text, images = _split_tool_result_content(content, preserve_blocks=marked)
            tool_messages.append(_with_cache_control({
                "role": "tool",
                "tool_call_id": tool_use_id,
                "content": text,
            }, block))
            parts.extend(images)
        elif btype == "text":
            text = require_text(block.get("text"), field="messages[].content[].text")
            if text:
                # An empty text block carries nothing. Keeping it would emit
                # `{"role": "user", "content": ""}`, which upstreams reject
                # as a BadRequest — reported back as a retryable 5xx for a
                # request that can never succeed. A turn left with no
                # content at all is rejected below, as `content: []` is.
                parts.append(_with_cache_control({"type": "text", "text": text}, block))
        elif btype == "image":
            parts.append(_image_part(block))
        elif btype in _DROPPED_BLOCK_TYPES:
            continue
        elif btype == "document":
            raise _invalid("'document' content blocks are not supported by this endpoint")
        else:
            raise _invalid(f"Unsupported content block type: {btype!r}")

    out = tool_messages
    if parts:
        if len(parts) == 1 and parts[0]["type"] == "text" and "cache_control" not in parts[0]:
            out.append({"role": "user", "content": parts[0]["text"]})
        else:
            out.append({"role": "user", "content": parts})
    if not out:
        # `content: []`, or a turn whose every block was dropped metadata.
        # Returning [] would delete the turn from the conversation sent
        # upstream — the model would answer a history the caller never
        # sent, with no signal. The real API rejects empty content, so
        # this is a 400 rather than a synthesized empty turn (which
        # Anthropic upstreams reject in turn, as a retryable 5xx).
        raise _invalid("user message content produced no content; 'content' must be non-empty")
    return out


def _translate_message(m: AnthropicMessage) -> list[dict]:
    if m.role == "system":
        # Spec-wise `system` is a top-level param, but real clients (Claude
        # Code 2.x internal requests) also put role:"system" entries inside
        # messages[]. OpenAI's format allows system messages there, so
        # translate instead of rejecting — a 400 here breaks Claude Code.
        text = _system_content(m.content)
        return [{"role": "system", "content": text}]
    if m.role not in ("user", "assistant"):
        raise _invalid(f"Unsupported message role: {m.role!r}")
    if isinstance(m.content, str):
        if m.role == "user" and not m.content:
            # Same rule as the block form below: the real API rejects empty
            # user content, and forwarding it earns a retryable 5xx from the
            # upstream. (An empty ASSISTANT turn is deliberately kept — see
            # _translate_assistant_message.)
            raise _invalid("user message 'content' must be non-empty")
        return [{"role": m.role, "content": m.content}]
    if m.role == "assistant":
        return [_translate_assistant_message(m.content)]
    return _translate_user_message(m.content)


_SERVER_TOOL_HINT = (
    "server-side tools (web search, computer use, ...) are not supported "
    "by this endpoint; only custom function tools are"
)


def _translate_tool(tool: dict) -> dict:
    """The wire schema types `tools` as list[dict] with no inner validation,
    so the field types are checked here: a numeric name or a string
    input_schema would pass every layer, reach the upstream verbatim and
    come back as a BadRequest the engine reports as a retryable 503 — which
    SDKs back off and retry for a request that can never succeed."""
    ttype = tool.get("type")
    if ttype not in (None, "custom"):
        raise _invalid(f"Unsupported tool type {ttype!r}: {_SERVER_TOOL_HINT}")
    name = tool.get("name")
    if not isinstance(name, str) or not name:
        raise _invalid("Tool definition requires a non-empty string 'name'")
    schema = tool.get("input_schema")
    if schema is not None and not isinstance(schema, dict):
        raise _invalid(f"Tool '{name}' has a non-object input_schema")
    description = tool.get("description")
    if description is not None and not isinstance(description, str):
        raise _invalid(f"Tool '{name}' has a non-string description")
    fn: dict = {
        "name": name,
        "parameters": schema or {"type": "object", "properties": {}},
    }
    if description:
        fn["description"] = description
    return _with_cache_control({"type": "function", "function": fn}, tool)


def _translate_tool_choice(tc: dict) -> str | dict:
    tctype = tc.get("type")
    if tctype == "auto":
        return "auto"
    if tctype == "any":
        return "required"
    if tctype == "none":
        return "none"
    if tctype == "tool":
        name = tc.get("name")
        if not isinstance(name, str) or not name:
            raise _invalid("tool_choice of type 'tool' requires a non-empty string 'name'")
        return {"type": "function", "function": {"name": name}}
    raise _invalid(f"Unsupported tool_choice type: {tctype!r}")


def _apply_automatic_cache_control(out: dict, policy: dict | None) -> None:
    """Lower automatic policy to its documented last-cacheable-block marker.

    https://platform.claude.com/docs/en/build-with-claude/prompt-caching#automatic-caching
    Block markers are portable through LiteLLM; a raw Anthropic-only top-level
    extra would also reach unrelated providers selected by the shared router.
    """
    if policy is None:
        return
    candidates = list(out.get("tools") or [])
    for message in out["messages"]:
        if message["role"] == "tool":
            candidates.append(message)
            continue
        content = message.get("content")
        if isinstance(content, str) and content:
            content = [{"type": "text", "text": content}]
            message["content"] = content
        if isinstance(content, list):
            candidates.extend(
                b for b in content if b.get("type") in {"text", "image_url"}
                and (b.get("type") != "text" or b.get("text"))
            )
        # LiteLLM renders assistant text before its tool_calls, matching the
        # established translation. Select the last rendered block, not the
        # last native block before that grouping.
        candidates.extend(message.get("tool_calls") or [])
    if not candidates:
        return
    last = candidates[-1]
    existing = last.get("cache_control")
    if existing is not None:
        if not isinstance(existing, dict):
            raise _invalid("cache_control must be an object")
        if existing.get("ttl", "5m") != policy.get("ttl", "5m"):
            raise _invalid("automatic cache_control conflicts with the last block's TTL")
        return
    cache_blocks = list(candidates)
    for block in candidates:
        if block.get("role") == "tool" and isinstance(block.get("content"), list):
            cache_blocks.extend(block["content"])
    if sum(b.get("cache_control") is not None for b in cache_blocks) >= 4:
        raise _invalid("automatic cache_control requires a free cache breakpoint slot")
    last["cache_control"] = dict(policy)


def to_openai_request(req: AnthropicMessagesRequest) -> dict:
    """Translate a validated Anthropic Messages request into the internal
    OpenAI chat.completions dict consumed by the chat engine."""
    messages: list[dict] = []
    if req.system is not None:
        text = _system_content(req.system)
        if text:
            messages.append({"role": "system", "content": text})
    for m in req.messages:
        messages.extend(_translate_message(m))

    out: dict = {
        "model": req.model,
        "messages": messages,
        "max_tokens": req.max_tokens,
        "stream": req.stream,
    }
    if req.temperature is not None:
        out["temperature"] = req.temperature
    if req.top_p is not None:
        out["top_p"] = req.top_p
    if req.stop_sequences:
        out["stop"] = clamp_stop_sequences(
            req.stop_sequences, event="anthropic_stop_sequences_truncated"
        )
    if req.metadata and isinstance(req.metadata.get("user_id"), str):
        out["user"] = req.metadata["user_id"]
    if req.tools is not None:
        out["tools"] = [_translate_tool(t) for t in req.tools]
    if req.tool_choice is not None:
        out["tool_choice"] = _translate_tool_choice(req.tool_choice)
    if req.thinking is not None:
        # Claude Code sends this whenever extended thinking is on. There is
        # no internal-schema equivalent yet — drop it so the request still
        # works (documented limitation), never 400.
        logger.warning("anthropic_thinking_param_dropped")
    if req.top_k is not None:
        logger.info("anthropic_top_k_dropped")
    _apply_automatic_cache_control(out, req.cache_control)
    return out


# ── Response translation (OpenAI → Anthropic) ──────────────────────────

_STOP_REASON_MAP = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "refusal",
}


def _parse_json_object(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def flatten_openai_content(content) -> str:
    """An OpenAI response message's `content` is normally a string, but the
    wire format also permits the multi-part list form. Both native response
    formats need a plain string here (Anthropic text blocks and Gemini text
    parts are strings), so a list is flattened to its text; emitting the
    list verbatim would put an array where the SDKs require a string."""
    if content is None or isinstance(content, str):
        return content or ""
    if isinstance(content, list):
        return "".join(
            p.get("text", "") for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        )
    return str(content)


def _message_id(raw: str | None) -> str:
    if raw and raw.startswith("msg_"):
        return raw
    return f"msg_{raw or uuid.uuid4().hex}"


def to_anthropic_response(resp: dict) -> dict:
    choices = resp.get("choices") or [{}]
    choice = choices[0] if choices else {}
    msg = choice.get("message") or {}

    content: list[dict] = []
    text = flatten_openai_content(msg.get("content"))
    if text:
        content.append({"type": "text", "text": text})
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        content.append({
            "type": "tool_use",
            "id": tc.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
            "name": fn.get("name", ""),
            "input": _parse_json_object(fn.get("arguments")),
        })

    usage = resp.get("usage") or {}
    return {
        "id": _message_id(resp.get("id")),
        "type": "message",
        "role": "assistant",
        "model": resp.get("model", ""),
        "content": content,
        "stop_reason": _STOP_REASON_MAP.get(choice.get("finish_reason"), "end_turn"),
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0) or 0,
            "output_tokens": usage.get("completion_tokens", 0) or 0,
        },
    }


# ── Stream translation (OpenAI chunk frames → Anthropic SSE events) ────

def _ev(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def _args_complete(args: str) -> bool:
    """True when a buffered tool call's argument fragments form whole,
    non-empty JSON — i.e. the call is safe to flush mid-stream. Empty is
    NOT complete: the standard first fragment carries only id + name with
    `arguments: ""`, and flushing on it would emit an empty tool_use block
    and then a second, nameless one for the arguments that follow."""
    if not args:
        return False
    try:
        json.loads(args)
    except json.JSONDecodeError:
        return False
    return True


# Engine error types (packages/litellm_adapter/client.py _translate_error,
# reported on SSE error frames and via the x-orca-error-type header) → the
# HTTP status this surface reports them as. The Anthropic error *type* is
# then derived from the status through _STATUS_TO_ERROR_TYPE below, so the
# streaming and blocking paths cannot drift apart.
#
# Retryability is the load-bearing part. Anthropic SDKs back off and retry
# 429/500/529 but not 4xx, so a failure that can never succeed on retry
# has to land on a 4xx: a context overflow or a missing model must not
# read as a transient api_error. The operator-side conditions —
# upstream_auth_error (OUR provider credential rejected),
# no_providers_configured (no key set at all) and no_capable_provider
# (keys set, but no deployable model has the capability the request
# needs) — are permanent until the operator acts, so they map to 403
# permission_error, matching the Gemini surface. Deliberately NOT 401
# authentication_error: the caller's own key is fine.
_ENGINE_ERROR_STATUS = {
    "rate_limit_error": 429,
    "overloaded_error": 529,
    "context_length_exceeded": 400,
    "model_not_found": 404,
    "upstream_auth_error": 403,
    "no_providers_configured": 403,
    "no_capable_provider": 403,
    # The desktop app's refusals: only a paid model could serve the request
    # (the user has to allow paid models), or OrcaRouter is out of credit.
    # Neither succeeds on retry.
    "needs_paid_model": 403,
    # OrcaRouter refused its free models for this account: no retry helps.
    "free_unavailable": 403,
    "out_of_credit": 402,  # billing_error
    # A provider's own 402 (no balance left on the user's key).
    "payment_required": 402,
    # A provider timeout is transient by definition. The Anthropic taxonomy
    # has no 503, and the generic 5xx collapse below would render it as a
    # 500 api_error indistinguishable from a fault in THIS server — so it
    # takes the taxonomy's own "busy, come back" status, which SDKs retry.
    # `upstream_error` deliberately stays generic (500 api_error): it is the
    # bucket for failures we could not classify at all.
    "upstream_timeout": 529,
    # Ollama / LM Studio / llama.cpp isn't running. A 5xx would have the
    # agent back off and retry for minutes; nothing changes until the user
    # starts it, so it's a plain bad request on this surface.
    "local_runtime_unavailable": 400,
}


def _anthropic_error_type(engine_type: str | None) -> str:
    status = _ENGINE_ERROR_STATUS.get(engine_type or "", 500)
    return _STATUS_TO_ERROR_TYPE.get(status, "api_error")


async def stream_events(
    frames: AsyncIterable[dict], *, input_tokens: int = 0,
) -> AsyncGenerator[str, None]:
    """Transform the engine's OpenAI chunk-dict stream into Anthropic SSE
    events. Stateful: tracks the open text block, the mapped stop_reason
    (arrives before usage), and the usage frame (arrives last). Tool-call
    fragments are buffered per index and flushed as complete tool_use
    blocks — OpenAI-format streams may interleave fragments of concurrent
    calls, Anthropic blocks are strictly sequential, so per-fragment
    emission would scatter one call's JSON across several nameless
    blocks. The flush happens the moment a text delta follows the
    fragments (the model finished its calls and moved on) or at
    end-of-stream, so blocks reach the client in the order the model
    produced them: text the model wrote AFTER a tool call must not be
    delivered before it.

    `input_tokens` is the caller's prompt-size estimate, reported in
    message_start where the protocol puts it (SDKs read the input count
    from there). The engine only knows the true count at end-of-stream —
    its usage frame arrives after the last content — so the exact value
    additionally goes out in message_delta.usage, which SDKs that merge
    both events pick up."""
    started = False
    text_open = False
    block_index = -1
    tool_buf: dict[int, dict] = {}  # tool_calls[].index → {id, name, args}
    flushed_names: dict[int, str] = {}  # index → name, for already-closed blocks
    stop_reason: str | None = None
    usage: dict = {}
    failed = False

    def _start_event(frame: dict) -> str:
        return _ev("message_start", {
            "type": "message_start",
            "message": {
                "id": _message_id(frame.get("id")),
                "type": "message",
                "role": "assistant",
                "model": frame.get("model", ""),
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": input_tokens, "output_tokens": 0},
            },
        })

    def _block_stop() -> str:
        return _ev("content_block_stop", {"type": "content_block_stop", "index": block_index})

    def _tool_block_events(*, only_complete: bool = False) -> list[str]:
        """Buffered tool calls as complete tool_use blocks (start → one
        input_json_delta → stop), in index order, removed from the buffer.

        `only_complete` (the mid-stream flush) keeps back any call whose
        arguments are not yet whole JSON: a text delta landing BETWEEN two
        argument fragments of one call must not split that call across two
        blocks — it stays buffered to end-of-stream instead."""
        nonlocal block_index
        out: list[str] = []
        for idx, slot in sorted(tool_buf.items()):
            if only_complete and not _args_complete(slot["args"]):
                continue
            del tool_buf[idx]
            if only_complete:
                flushed_names[idx] = slot["name"]
            block_index += 1
            out.append(_ev("content_block_start", {
                "type": "content_block_start",
                "index": block_index,
                "content_block": {
                    "type": "tool_use",
                    "id": slot["id"] or f"toolu_{uuid.uuid4().hex[:24]}",
                    "name": slot["name"],
                    "input": {},
                },
            }))
            if slot["args"]:
                out.append(_ev("content_block_delta", {
                    "type": "content_block_delta",
                    "index": block_index,
                    "delta": {"type": "input_json_delta", "partial_json": slot["args"]},
                }))
            out.append(_block_stop())
        return out

    try:
        async for frame in frames:
            if "error" in frame and "choices" not in frame:
                err = frame.get("error") or {}
                etype = err.get("type")
                # Read on to the [DONE] the engine sends right after its
                # error frame BEFORE handing the error event to the client.
                # With the sentinel consumed, `finish()` in the finally
                # below DRAINS the engine to a normal completion whether we
                # are resumed after the yield or closed at it (client gone
                # while the event was in flight), and the engine logs
                # 503 + the real error type either way. Yielding first
                # would leave that classification hanging on our being
                # resumed before the client disconnects: a close at the
                # yield would forward as aclose() into the engine instead.
                async for _ in frames:
                    pass
                yield _ev("error", {
                    "type": "error",
                    "error": {
                        "type": _anthropic_error_type(etype),
                        "message": err.get("message", "Upstream provider error"),
                    },
                })
                return

            if not started:
                started = True
                yield _start_event(frame)

            choices = frame.get("choices") or []
            choice = choices[0] if choices else {}
            delta = choice.get("delta") or {}

            text = delta.get("content")
            if text:
                # Text after tool-call fragments: the model finished those
                # calls and moved on, so flush them now. Holding them to
                # end-of-stream would hand the client this text BEFORE the
                # tool call it followed, and SDKs process blocks in order.
                if tool_buf:
                    for ev in _tool_block_events(only_complete=True):
                        yield ev
                if not text_open:
                    text_open = True
                    block_index += 1
                    yield _ev("content_block_start", {
                        "type": "content_block_start",
                        "index": block_index,
                        "content_block": {"type": "text", "text": ""},
                    })
                yield _ev("content_block_delta", {
                    "type": "content_block_delta",
                    "index": block_index,
                    "delta": {"type": "text_delta", "text": text},
                })

            tool_deltas = delta.get("tool_calls") or []
            if tool_deltas and text_open:
                # The text that preceded this call is complete: close its
                # block so the tool_use block keeps the model's order.
                yield _block_stop()
                text_open = False
            for tcd in tool_deltas:
                idx = tcd.get("index", 0)
                if idx not in tool_buf and idx in flushed_names:
                    # More fragments for a call we already flushed (its
                    # arguments happened to parse at that point and text
                    # followed). We cannot reopen a closed block, so the
                    # remainder becomes its own block — carry the name over
                    # so it is at least identifiable, and say so in the log.
                    logger.warning(
                        "anthropic_tool_fragments_after_flush",
                        index=idx, name=flushed_names[idx],
                    )
                slot = tool_buf.setdefault(
                    idx, {"id": "", "name": flushed_names.get(idx, ""), "args": ""}
                )
                if tcd.get("id"):
                    slot["id"] = tcd["id"]
                fn = tcd.get("function") or {}
                if fn.get("name"):
                    slot["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["args"] += fn["arguments"]

            if choice.get("finish_reason"):
                stop_reason = _STOP_REASON_MAP.get(choice["finish_reason"], "end_turn")
                if text_open:
                    yield _block_stop()
                    text_open = False

            if frame.get("usage"):
                usage = frame["usage"]

        # Normal end of stream ([DONE] consumed by the frame source).
        if not started:
            yield _start_event({})
        if text_open:
            yield _block_stop()
        for ev in _tool_block_events():
            yield ev
        delta_usage: dict = {"output_tokens": usage.get("completion_tokens", 0) or 0}
        if usage.get("prompt_tokens"):
            delta_usage["input_tokens"] = usage["prompt_tokens"]
        yield _ev("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason or "end_turn", "stop_sequence": None},
            "usage": delta_usage,
        })
        yield _ev("message_stop", {"type": "message_stop"})
    except Exception:
        # Our own fault, not the client's: mark it so the cleanup below
        # aborts the engine (503/adapter_error) instead of closing it,
        # which the engine cannot tell apart from a client disconnect.
        failed = True
        raise
    finally:
        # Last, deliberately: this drains the engine to completion (or
        # forwards a close), which runs its RequestLog commit. Doing it
        # here rather than mid-transform keeps that DB write behind the
        # terminal events above, so the client always has message_stop
        # before the writeback happens. See OpenAIFrameStream.
        #
        # Shielded: this generator IS the response body, so a client
        # disconnect lands here as Starlette's task-group cancellation.
        # Unshielded, the first await would re-raise it and the forwarding
        # would never reach the engine — its upstream aclose() and 499
        # writeback would wait for GC finalization (or never run). Same
        # reason the engine shields its own cleanup.
        with anyio.CancelScope(shield=True):
            await finish_quietly(frames, failed=failed)


def stream_error_event(message: str) -> str:
    """The in-stream error event for a failure inside the adapter itself
    (after headers went out a non-200 is impossible); api_error, since the
    fault is ours, not the caller's."""
    return _ev("error", {"type": "error", "error": {"type": "api_error", "message": message}})


# ── Error envelope ──────────────────────────────────────────────────────

_STATUS_TO_ERROR_TYPE = {
    400: "invalid_request_error",
    401: "authentication_error",
    402: "billing_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    500: "api_error",
    529: "overloaded_error",
}


def native_status(status: int, error_type: str | None) -> int:
    """Correct the engine's generic HTTP status using its translated
    error_type (relayed via the x-orca-error-type header) where the plain
    status would misrepresent the failure on this surface — e.g. the
    engine uses 422 for model_not_found but Anthropic's contract is 404
    not_found_error. Reads _ENGINE_ERROR_STATUS, the same table the
    streaming path derives its error type from, so the two cannot drift."""
    return _ENGINE_ERROR_STATUS.get(error_type or "", status)


def _envelope_status(status: int) -> int:
    """The status the Anthropic envelope can actually carry: the API has no
    422 (bad requests are 400) and generic 5xx upstream failures collapse
    to 500."""
    if status == 422:
        return 400
    if status >= 500 and status != 529:
        return 500
    return status


def delivered_status(status: int, error_type: str | None) -> int:
    """The status this surface really puts on the wire for an engine
    failure: native_status's remapping followed by the envelope's own
    collapsing. Handed to `execute_chat(log_status=...)` so the RequestLog
    row records what the client received — for the mapped types (404/403/
    429/400) native_status alone suffices, but an unmapped generic 5xx is
    delivered as 500 while the engine calls it 503."""
    return _envelope_status(native_status(status, error_type))


def error_response(status: int, message: str) -> JSONResponse:
    """Render an error in the Anthropic envelope. The API has no 422 (bad
    requests are 400) and we collapse 5xx upstream failures to 500."""
    status = _envelope_status(status)
    return JSONResponse(
        status_code=status,
        content={
            "type": "error",
            "error": {
                "type": _STATUS_TO_ERROR_TYPE.get(status, "api_error"),
                "message": message,
            },
        },
    )
