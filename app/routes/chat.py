"""POST /v1/chat/completions — the proxy endpoint, slimmed for lite.

Supports both blocking and streaming. The streaming path returns an SSE
response in OpenAI's `text/event-stream` format with a terminal
`data: [DONE]` sentinel, exactly matching what the OpenAI SDK expects.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterable, Callable
from copy import deepcopy

import anyio
import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app import desktop_routing, prompt_cache, route_notes, router_cache
from app.agent_model_fallback import backup_models as agent_backup_models
from app.agent_model_fallback import fallback_preferences, is_agent_key
from app.auto_routing import (
    _VERSION_SUFFIX_RE,
    canonical_model_base,
    choose_auto_model,
    estimate_prompt_tokens,
    required_capabilities,
)
from app.config import get_settings
from app.deps import get_db, get_key_context
from app.protocols.sse import AdapterError
from app.quality_scores import resolve_model_metrics
from app.schemas import ChatCompletionRequest
from packages.auth.types import KeyContext
from packages.db.models.request_log import RequestLog
from packages.desktop import hosted_state, local_models, prefs
from packages.desktop.agents import CODEX_AUTO_MODEL
from packages.litellm_adapter.catalog import CATALOG, CATALOG_BY_ID
from packages.litellm_adapter.hosted_catalog import is_free_hosted
from packages.litellm_adapter.hosted_fallback import (
    HOSTED_PROVIDER,
    adapter_cost_metadata,
    hidden_params_of,
    hosted_bypass_of_local,
    match_served_deployment,
)
from packages.litellm_adapter.types import UpstreamProviderError

logger = structlog.get_logger()
# Model names an agent was connected with that mean model="auto".
AUTO_ALIASES = frozenset({CODEX_AUTO_MODEL})

router = APIRouter(prefix="/v1", tags=["Chat Completions"])

# Relays the engine's translated error type (rate_limit_error,
# model_not_found, ...) on engine-raised HTTPExceptions so the
# native-protocol routes can re-render the failure in their own
# status/error taxonomy.
ERROR_TYPE_HEADER = "x-orca-error-type"
FALLBACK_HEADER = "x-orca-fallback"

# Delays (seconds) between successive attempts to commit a streaming
# RequestLog row; attempts = len + 1. That row is the only record of a
# stream's tokens and cost, so a commit that fails outright is retried on
# a fresh session before the row is given up on — bounded, because the
# retries hold the (already [DONE]) stream open. Tests shrink this.
_LOG_COMMIT_BACKOFF_S: tuple[float, ...] = (0.1, 0.4)


def _chunk_to_dict(chunk) -> dict:
    """Normalize a litellm chunk (Pydantic model or dict) into a plain dict.

    Returns an empty dict for None chunks — some LiteLLM stream wrappers
    yield None as a heartbeat/keepalive signal, and crashing on those
    would kill the stream for a non-event. Other unexpected types fall
    through to dict() which will raise TypeError if the object is not
    iterable, surfacing the bug rather than silently swallowing it.
    """
    if chunk is None:
        return {}
    if isinstance(chunk, dict):
        return chunk
    if hasattr(chunk, "model_dump"):
        return chunk.model_dump(exclude_none=True)
    return dict(chunk)


def _served_same_group_as_requested(
    *, requested_group: str, served_model: str | None, client
) -> bool:
    """Return True iff the response's served model is in the same model_group
    (model_name in our deployment taxonomy) as the requested primary.

    LiteLLM frequently rewrites or expands model names in the response:
      - prefixed form: requested "gpt-4o-mini", response.model = "openai/gpt-4o-mini"
      - dated alias:   requested "gpt-4o", response.model = "gpt-4o-2024-08-06"
      - bare provider model: requested "claude-3-5-sonnet-latest",
                             response.model = "claude-3-5-sonnet-20241022"

    Strict string equality would treat these as different models and disable
    the prompt cache for almost all real traffic. Canonicalize via four
    progressively-stricter passes:

    1. Exact / prefix-stripped equality — handles "openai/gpt-4o-mini" vs "gpt-4o-mini".
    2. Version-suffix variant — served = requested + "-" + (date | build | vN).
       Catches OpenAI's "gpt-4o-2024-08-06" for "gpt-4o" without falsely
       matching "gpt-4o-mini" for "gpt-4o" (mini is not a date pattern).
    3. Deployment lookup — authoritative for the configured Router. If the
       served name maps to a different deployment's model_name, real cascade.
    4. Catalog lookup — if the bare name is a known distinct catalog entry,
       treat as cascade. Otherwise (unknown rendering), permit caching.
    """
    if not served_model:
        return True
    if served_model == requested_group:
        return True
    bare = served_model.split("/", 1)[-1] if "/" in served_model else served_model
    if bare == requested_group:
        return True

    # Pass 2: version-suffix variant (must run BEFORE deployment/catalog
    # lookups, because dated variants like "gpt-4o-2024-08-06" are also
    # in CATALOG_BY_ID as their own entries — those passes would falsely
    # flag them as a different group).
    if bare.startswith(requested_group + "-"):
        suffix = bare[len(requested_group) + 1:]
        if _VERSION_SUFFIX_RE.match(suffix):
            return True

    # Pass 3: deployment lookup. Authoritative — these are the model_groups
    # we actually configured for this Router.
    deployments = getattr(client, "_deployments", []) or []
    for d in deployments:
        if served_model in (d.litellm_model, d.model_name) or bare == d.model_name:
            return d.model_name == requested_group

    # Pass 4: catalog lookup. If the bare name is itself a recognized
    # catalog model distinct from the requested group, treat as cascade.
    # Imported lazily so the catalog isn't a hard dependency for this fn.
    from packages.litellm_adapter.catalog import CATALOG_BY_ID
    if bare in CATALOG_BY_ID and bare != requested_group:
        return False

    # Bare name doesn't resemble any known model — likely a provider-side
    # normalization we don't recognize. Permit caching to avoid disabling
    # the cache wholesale for unfamiliar response shapes.
    return True


def _orca_response_headers(
    *,
    resolved_model: str,
    requested_model: str,
    strategy: str,
    cache_status: str | None = None,
    fallback: bool = False,
) -> dict[str, str]:
    """Shared x-orca-* headers. `x-orca-fallback: true` is set only when
    hosted served a model that also has a local BYOK deployment — the
    silent 429-cooldown bypass from issue #140.
    """
    headers = {
        "x-orca-resolved-model": resolved_model,
        "x-orca-requested-model": requested_model,
        "x-orca-routing-strategy": strategy,
    }
    if cache_status is not None:
        headers["x-orca-cache"] = cache_status
    if fallback:
        headers[FALLBACK_HEADER] = "true"
    return headers


def _rescued(served_by: str | None, asked: str | None, status_code: int) -> bool:
    """A request another provider answered after the one asked first failed
    (an overloaded Anthropic key rescued through OrcaRouter, say): what the
    panel counts as a failure avoided."""
    return (
        status_code < 400
        and bool(asked)
        and served_by not in (None, "unknown", "cache", asked)
    )


def _provider_of(ctx, model: str | None) -> str | None:
    """The provider that serves `model` first: an own key or local model
    before OrcaRouter, as the router reaches them."""
    providers = [d.provider for d in ctx.deployments if d.model_name == model]
    own = [p for p in providers if p != desktop_routing.HOSTED_PROVIDER]
    return (own or providers or [None])[0]


def _upstream_failure(exc: UpstreamProviderError, *, desktop: bool) -> HTTPException:
    """The HTTP error for a request no provider could serve.

    OrcaRouter running out of credit is recorded here (H4): for the next ten
    minutes auto and agent fallback keep to own keys. In the desktop app the
    message then says what to do about it in plain words.
    """
    summary = getattr(exc, "attempts_summary", None)
    # Several models failed: say what each said, not only the first one's
    # error (often just "cooling down") as LiteLLM reports it.
    detail = f"Upstream provider error: {summary or exc}"
    if exc.error_type == desktop_routing.FREE_UNAVAILABLE_TYPE:
        hosted_state.mark_free_unavailable(str(exc))
        if desktop:
            detail = desktop_routing.free_unavailable_detail(str(exc))
    if exc.error_type == desktop_routing.LOCAL_RUNTIME_UNAVAILABLE_TYPE:
        local_models.expire()
        if desktop and exc.deployment_id:
            runtime = exc.deployment_id.split("::", 1)[-1].split("/", 1)[0]
            detail = desktop_routing.local_unavailable_detail(runtime)
    if exc.error_type == route_notes.OUT_OF_CREDIT:
        hosted_state.mark_out_of_credit()
        if desktop:
            detail = desktop_routing.out_of_credit_detail(get_settings().orcarouter_billing_url)
    if summary and desktop and exc.error_type in (
        desktop_routing.FREE_UNAVAILABLE_TYPE, route_notes.OUT_OF_CREDIT, desktop_routing.LOCAL_RUNTIME_UNAVAILABLE_TYPE,
    ):
        detail = f"{detail} {summary}"
    # The type travels in a header: the generic HTTP status alone loses it
    # (model_not_found is 422 here but 404 on the Anthropic/Gemini surfaces),
    # and the native routes map it to their own status/error taxonomy.
    return HTTPException(status_code=exc.http_status, detail=detail, headers={ERROR_TYPE_HEADER: exc.error_type})


def _note_hosted_success(provider: str | None, model: str | None) -> None:
    """A paid answer from OrcaRouter means it has credit again (H4). Free
    models answer without credit, so they prove nothing."""
    if provider == desktop_routing.HOSTED_PROVIDER and not (model and is_free_hosted(model)):
        hosted_state.note_success()


def _meta_hosted_fallback(response: dict | None) -> bool:
    if not isinstance(response, dict):
        return False
    return bool((response.get("_orca_meta") or {}).get("fallback"))


def _stream_hosted_fallback(stream_obj: object, client: object, requested_model: str) -> bool:
    """Best-effort: LiteLLM stream wrappers sometimes expose `_hidden_params`
    before the first chunk. Headers flush at StreamingResponse construction,
    so this is the last chance to tell the client about a hosted bypass.
    """
    deployments = getattr(client, "_deployments", []) or []
    served = match_served_deployment(
        deployments,
        hidden=hidden_params_of(stream_obj),
        served_model=requested_model,
    )
    return hosted_bypass_of_local(
        deployments, served, requested_model=requested_model,
    )


def _agent_backups(body, kc, ctx, strategy: str) -> list[str]:
    """Same-vendor backups for an agent's pinned model that can take this
    request (tools, images, JSON mode, context), closest model first."""
    pool = desktop_routing.auto_deployable(ctx) - set(ctx.local_names)
    if kc.model_allowlist is not None:
        pool &= set(kc.model_allowlist)
    by_id = {m.id: m for m in desktop_routing.candidates(ctx)}
    body_dict = body.model_dump(exclude_none=True)
    needs = required_capabilities(body_dict)
    prompt_tokens = estimate_prompt_tokens(body_dict)
    limits = desktop_routing.context_limits(ctx)

    def can_serve(name: str) -> bool:
        entry = by_id.get(name)
        if entry is None:
            return False
        if "tools" in needs and not entry.supports_tools:
            return False
        if "vision" in needs and not entry.supports_vision:
            return False
        if "json_mode" in needs and not entry.supports_json_mode:
            return False
        return not (name in limits and prompt_tokens > limits[name])

    return agent_backup_models(
        body.model, {m for m in pool if can_serve(m)}, catalog=by_id.values(),
        background=desktop_routing.is_background_model,
    )


def _backup_intent(backups: list[str], asked: str, *served: str | None) -> str | None:
    """A backup that answered instead of the agent's model is a substitution.
    `served` are the names the response gives for what answered (the model
    group and the response's own model field, which can disagree)."""
    if not backups:
        return None
    for name in served:
        bare = (name or "").rsplit("/", 1)[-1]
        if bare and bare != asked and bare in backups:
            return route_notes.SUBSTITUTED
    return None


async def _build_log_row(
    *,
    body: ChatCompletionRequest,
    kc: KeyContext,
    response: dict,
    status_code: int,
    error_type: str | None,
    started_perf: float,
    strategy: str,
    requested_model: str,
    actual_resolved: str | None = None,
    route_note: str | None = None,
    price_model: str | None = None,
    default_provider: str | None = None,
) -> RequestLog:
    """Persist what the client asked for vs. what actually served the request.

    `requested_model` is the value the client sent (e.g. "auto" or a pinned
    model name) — captured before any auto-resolution so the log preserves
    user intent. `actual_resolved` is the model that ultimately served the
    response, which may differ from the auto-resolved primary if LiteLLM
    Router cascaded to a fallback after a 404 / cooldown.

    `price_model` (the model the engine asked LiteLLM for) prices the row
    when the served name isn't in the catalog; it beats `requested_model`,
    which for an agent's swapped model names a model that never ran.
    `default_provider` attributes a failed request, which has no response
    to say who failed, to the provider that was asked. Requests served on
    this computer or by a free OrcaRouter model cost nothing, whatever the
    token count.
    """
    latency_ms = int((time.perf_counter() - started_perf) * 1000)
    meta = response.get("_orca_meta", {}) or {}
    usage = response.get("usage", {}) or {}
    resolved = actual_resolved or response.get("model") or requested_model
    provider = meta.get("provider") or default_provider or "unknown"
    input_t = usage.get("prompt_tokens", 0) or 0
    output_t = usage.get("completion_tokens", 0) or 0
    upstream_cost = _positive_cost_usd(usage.get("cost_usd"))
    if route_notes.served_at_no_cost(provider, meta.get("model_group") or resolved) or _billed_free(
        provider, meta, upstream_cost,
    ):
        cost = 0
    else:
        cost = _compute_cost_microcents(
            litellm_cost_usd=upstream_cost or _positive_cost_usd(meta.get("cost_usd")),
            model_id=resolved,
            input_tokens=input_t,
            output_tokens=output_t,
            fallback_model=price_model or requested_model,
            usage=usage,
            provider=provider,
        )
    return RequestLog(
        workspace_id=str(kc.workspace_id),
        api_key_id=str(kc.key_id),
        trace_id=str(uuid.uuid4()),
        model_requested=requested_model,
        model_resolved=resolved,
        provider=provider,
        routing_strategy=strategy,
        fallback_level=1 if meta.get("fallback") or _rescued(provider, default_provider, status_code) else 0,
        input_tokens=input_t,
        output_tokens=output_t,
        cost_microcents=cost,
        latency_ms=meta.get("latency_ms", latency_ms),
        status_code=status_code,
        error_type=error_type,
        is_streaming=body.stream,
        route_note=route_note,
    )


def _billed_free(provider: str, meta: dict, positive_body_cost: float | None) -> bool:
    """A zero bill counts only with verified provenance.

    usage.cost_usd == 0 alone may be a placeholder from a compatible
    upstream that did not price the call, and _orca_meta.cost_usd is an
    estimate. Only OrcaRouter's exact response-header bill, which the
    adapter attaches as hosted_cost_usd after matching the call to an
    OrcaRouter deployment, can establish a free request. A positive body
    cost keeps precedence.
    """
    return (
        positive_body_cost is None
        and provider == HOSTED_PROVIDER
        and _reported_cost_usd(meta.get("hosted_cost_usd")) == 0
    )


def _reported_cost_usd(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _positive_cost_usd(value) -> float | None:
    cost = _reported_cost_usd(value)
    return cost if cost is not None and cost > 0 else None


def _usage_field(usage: object, name: str):
    return usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)


def _usage_cost_counters(usage: object) -> tuple[int, int, int | None, int | None] | None:
    """Evidence for associating a recovered bill, preserving unknown cache counts."""
    prompt = _usage_field(usage, "prompt_tokens")
    completion = _usage_field(usage, "completion_tokens")
    if any(type(value) is not int or value < 0 for value in (prompt, completion)):
        return None
    details = _usage_field(usage, "prompt_tokens_details")
    cache_counts = []
    for aliases in (
        (_usage_field(details, "cached_tokens"), _usage_field(usage, "cache_read_input_tokens")),
        (_usage_field(details, "cache_write_tokens"), _usage_field(details, "cache_creation_tokens"),
         _usage_field(details, "cache_creation_input_tokens"), _usage_field(usage, "cache_creation_input_tokens")),
    ):
        values = [value for value in aliases if value is not None]
        if any(type(value) is not int or not 0 <= value <= prompt for value in values):
            return None
        if values and any(value != values[0] for value in values):
            return None
        cache_counts.append(values[0] if values else None)
    if sum(value or 0 for value in cache_counts) > prompt:
        return None
    return prompt, completion, *cache_counts


def _matching_upstream_cost_usd(cost_usage: object, final_usage: dict) -> float | None:
    cost = _reported_cost_usd(_usage_field(cost_usage, "cost_usd"))
    previous = _usage_cost_counters(cost_usage)
    final = _usage_cost_counters(final_usage)
    if cost is None or previous is None or final is None or previous[:2] != final[:2]:
        return None
    if any(left is not None and right is not None and left != right
           for left, right in zip(previous[2:], final[2:], strict=True)):
        return None
    return cost


def _retained_history(stream_obj: object) -> list | tuple | None:
    chunks = getattr(stream_obj, "chunks", None)
    return chunks if isinstance(chunks, (list, tuple)) else None


def _retained_upstream_cost_usd(
    stream_obj: object, final_usage: dict, *, observed_usage: dict | None = None,
    initial_history: list | tuple | None = None, prefilled: int = 0, seen: int = 0,
) -> float | None:
    """Recover the latest reported cost when a terminal usage frame omits it.

    LiteLLM appends raw chunks before yielding. In a live history, the length
    at the last observed bill (`seen`) separates newer raw frames from older
    ones. Frames buffered before iteration, or from a replacement history,
    have no reliable order relative to the observed bill.
    """
    observed = _matching_upstream_cost_usd(observed_usage, final_usage) if observed_usage is not None else None
    chunks = _retained_history(stream_obj)
    if chunks is None:
        return observed
    ordered = chunks is initial_history and prefilled <= seen <= len(chunks)
    for index in range(len(chunks) - 1, -1, -1):
        usage = _usage_field(chunks[index], "usage")
        if _usage_field(usage, "cost_usd") is None:
            continue
        # Stop at the newest raw bill, even when its value or counters are invalid.
        if observed_usage is None or (ordered and index >= seen):
            return _matching_upstream_cost_usd(usage, final_usage)
        if ordered and index >= prefilled:
            return observed
        return observed if _matching_upstream_cost_usd(usage, final_usage) == observed else None
    return observed


def _cache_read_tokens(usage: dict, input_tokens: int) -> int:
    """Reads are a subset of inclusive input, never additive to it.

    A missing or malformed counter cannot justify a discounted estimate.
    Top-level Anthropic aliases and normalized details must agree.
    """
    details = usage.get("prompt_tokens_details")
    details = details if isinstance(details, dict) else {}
    counts = []
    for candidates in (
        (details.get("cached_tokens"), usage.get("cache_read_input_tokens")),
        (details.get("cache_write_tokens"), details.get("cache_creation_tokens"),
         details.get("cache_creation_input_tokens"), usage.get("cache_creation_input_tokens")),
    ):
        values = [value for value in candidates if value is not None]
        if any(type(value) is not int or not 0 <= value <= input_tokens for value in values):
            return 0
        if values and any(value != values[0] for value in values):
            return 0
        counts.append(values[0] if values else 0)
    return counts[0] if sum(counts) <= input_tokens else 0


def _compute_cost_microcents(
    *,
    litellm_cost_usd: float | None,
    model_id: str | None,
    input_tokens: int,
    output_tokens: int,
    fallback_model: str | None = None,
    usage: dict | None = None,
    provider: str | None = None,
) -> int:
    """Cost in microcents (1 USD = 1,000,000).

    Two-tier strategy:

      Tier 1 — positive upstream usage.cost_usd (a verified zero bill is handled by the caller), then the adapter's estimate
      from _orca_meta. The latter is LiteLLM's `_hidden_params.response_cost`,
      computed when Router knew which provider it actually called. Its
      estimate can account for more than our catalog fallback:
        - Anthropic cache read/write pricing
        - OpenAI o1/o3 reasoning tokens (priced separately from output)
        - Audio input/output token pricing
        - Provider-specific aliasing — no name-matching guesswork needed
      We do NOT call `litellm.completion_cost(response)` here: that helper
      tries to re-derive the provider from the response dict and fails on
      Anthropic/Gemini bare names ("Provider NOT provided" or
      "model isn't mapped"), so reverse-lookup is unreliable.

      Tier 2 — catalog fallback with a cache-read rate when explicitly known.
      Cache reads are a subset of prompt_tokens. Writes remain at the base
      input rate here: this estimate does not cover TTL-dependent write
      premiums, modalities, tiered pricing, or provider invoice adjustments.
      Used when LiteLLM didn't attach a cost (exception
      paths where `_orca_meta` is absent, custom upstreams). Walks four
      catalog id shapes: as-is, prefix-stripped, version-suffix-stripped,
      then the original requested model id.

    Returns 0 when neither tier can price, or usage is zero/invalid.
    Negative tokens return 0; nonpositive/nonfinite costs use the fallback.
    """
    if input_tokens < 0 or output_tokens < 0:
        return 0

    # Tier 1: the selected positive reported cost.
    if _positive_cost_usd(litellm_cost_usd) is not None:
        return max(0, int(litellm_cost_usd * 1_000_000))

    # Tier 2: catalog × tokens fallback.
    m = _lookup_priced_model(model_id) or _lookup_priced_model(fallback_model)
    if m is None:
        return 0
    cached = 0
    # Only exact or provider-prefix aliases establish a cache rate. Keep
    # the historical base-price fallback for guessed versions/rebrands,
    # without borrowing a discount from a different requested model.
    exact = CATALOG_BY_ID.get(model_id) if model_id else None
    if exact is None and model_id and "/" in model_id:
        exact = CATALOG_BY_ID.get(model_id.split("/", 1)[1])
    read_rate = exact.cache_read_input_token_cost if exact is not None else None
    if read_rate is not None and provider in (None, "unknown", m.provider):
        cached = _cache_read_tokens(usage or {}, input_tokens)
    cost_usd = (
        (input_tokens - cached) * m.input_cost_per_token
        + cached * (read_rate if read_rate is not None else 0)
        + output_tokens * m.output_cost_per_token
    )
    return max(0, int(cost_usd * 1_000_000))


def _lookup_priced_model(model_id: str | None):
    """Try four id-shape variants, return the first catalog hit or None.

    Order:
      1. as-is
      2. provider-prefix stripped ("openai/gpt-4o" -> "gpt-4o")
      3. version-suffix stripped (handles "claude-3-5-sonnet-20241022" ->
         "claude-3-5-sonnet" when the response was a dated alias and only
         the base form is in our catalog)
    """
    if not model_id:
        return None
    m = CATALOG_BY_ID.get(model_id)
    if m is not None:
        return m
    bare = model_id.split("/", 1)[-1] if "/" in model_id else model_id
    if bare != model_id:
        m = CATALOG_BY_ID.get(bare)
        if m is not None:
            return m
    base = canonical_model_base(bare)
    if base != bare:
        return CATALOG_BY_ID.get(base)
    return None


@router.post("/chat/completions")
async def chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    kc: KeyContext = Depends(get_key_context),
    db: AsyncSession = Depends(get_db),
):
    return await execute_chat(body, kc, db)


async def execute_chat(
    body: ChatCompletionRequest,
    kc: KeyContext,
    db: AsyncSession,
    *,
    log_status: Callable[[int, str | None], int] | None = None,
) -> JSONResponse | StreamingResponse:
    """Protocol-agnostic chat engine — the full pipeline behind
    POST /v1/chat/completions (allowlist → auto-resolution → prompt cache →
    LiteLLM Router → RequestLog writeback), reusable by native-protocol
    adapters (Anthropic /v1/messages, Gemini /v1beta) with a translated body.

    Returns OpenAI-wire-format results: JSONResponse for blocking requests,
    StreamingResponse emitting `data: {json}\\n\\n` frames with a terminal
    `data: [DONE]` for streaming. Raises HTTPException on pre-stream errors.

    `log_status(engine_status, error_type)` lets a native-protocol caller
    record in the RequestLog the status IT will deliver for an upstream
    failure (e.g. 404 for model_not_found where this engine says 422), on
    both the blocking and the streaming path, so the persisted outcome
    matches what went over the wire.
    """
    # Capture client intent before any mutation so the request log and the
    # `x-orca-requested-model` header always reflect what the user asked for,
    # not the post-resolution primary.
    if body.model in AUTO_ALIASES:
        # Codex is connected under a name it recognises (CODEX_AUTO_MODEL) so
        # it keeps its file-editing tools; that name means auto.
        body = body.model_copy(update={"model": "auto"})
    requested_model = body.model
    was_auto = body.model == "auto"

    # Allowlist enforcement is split: pinned requests check up front, auto
    # requests defer to after resolution (since "auto" itself is never in
    # an allowlist literal). Without this exemption, every key with an
    # allowlist would be locked out of `model="auto"`.
    #
    # `is not None` (not truthiness): an explicit empty list means "deny
    # everything" — the operator's intent is to lock the key down. Falsy
    # check would let an empty allowlist mean "no restriction", which
    # silently inverts the operator's security posture.
    if not was_auto and kc.model_allowlist is not None and body.model not in kc.model_allowlist:
        raise HTTPException(
            status_code=403,
            detail=f"Model '{body.model}' is not allowed for this API key",
        )

    client = await router_cache.get_router(db)
    raw_strategy = getattr(client, "strategy", None)
    strategy = raw_strategy if isinstance(raw_strategy, str) and raw_strategy else "balanced"
    raw_preferred = getattr(client, "preferred_models", None)
    preferred_models = raw_preferred if isinstance(raw_preferred, list) else []
    settings = get_settings()
    desktop = settings.orca_desktop_mode
    ctx = desktop_routing.build_context(
        desktop=desktop,
        prefs=await prefs.load(db, str(kc.workspace_id)) if desktop else prefs.DEFAULTS,
        deployments=getattr(client, "_deployments", []) or [],
    )
    started_perf = time.perf_counter()
    # What routing decided before the call, for the request log (see
    # app/route_notes.py); the served outcome may refine it.
    route_intent: str | None = None

    async def _refuse(status: int, error_type: str, detail: str, note: str | None) -> None:
        """Log a request the engine refuses before calling anyone, then raise.

        These refusals are events the desktop panel reports (a request that
        needed a paid model), so unlike plain validation errors they get a
        row, attributed like any other failed request."""
        row_status = log_status(status, error_type) if log_status is not None else status
        row = await _build_log_row(
            body=body, kc=kc, response={}, status_code=row_status, error_type=error_type,
            started_perf=started_perf, strategy=strategy, requested_model=requested_model,
            actual_resolved=body.model, route_note=note,
        )
        db.add(row)
        try:
            await db.commit()
        except Exception as commit_err:
            logger.warning("request_log_commit_failed", error=str(commit_err))
        raise HTTPException(status_code=status, detail=detail, headers={ERROR_TYPE_HEADER: error_type})

    async def _refuse_unavailable_mapping(target: str) -> None:
        """The agent's mapped model can't be served and auto isn't allowed.
        A paid OrcaRouter model in "free" mode says how to allow it."""
        if ctx.free_mode and ctx.hosted_configured and desktop_routing.is_paid_hosted(target):
            await _refuse(
                422, desktop_routing.NEEDS_PAID_TYPE,
                desktop_routing.needs_paid_detail(f"{target} is paid on OrcaRouter"),
                route_notes.NEEDS_PAID,
            )
        from packages.desktop.agents import AGENTS

        spec = AGENTS.get(agent_id or "")
        await _refuse(
            422, desktop_routing.MAPPED_UNAVAILABLE_TYPE,
            desktop_routing.mapped_unavailable_detail(spec.name if spec else agent_id or "this agent", target),
            route_notes.MAPPED,
        )

    # D2: the user's model map for this agent decides what serves it.
    agent_id = prefs.agent_of(kc.name)
    target = desktop_routing.mapped_model(ctx, agent_id, body.model)
    if target:
        route_intent = route_notes.MAPPED
        if target == "auto":
            body = body.model_copy(update={"model": "auto"})
            was_auto = True
        else:
            servable = target if target in ctx.deployable else desktop_routing.twin(target, ctx.deployable)
            if servable is None and not ctx.prefs.agent_models[agent_id].fallback_to_auto:
                await _refuse_unavailable_mapping(target)
            # Not servable but allowed: agent fallback below routes it as auto.
            body = body.model_copy(update={"model": servable or target})
            was_auto = False

    # A model on this computer, named the way its runtime names it
    # (qwen2.5:1.5b) or with its runtime prefix (ollama/...): send it there,
    # or say why it can't be, rather than let agent fallback below swap in a
    # cloud model of the same family, which can be a paid one.
    if not was_auto:
        local = desktop_routing.local_match(ctx, body.model)
        if local.serve_as:
            body = body.model_copy(update={"model": local.serve_as})
        elif local.refuse_type:
            status = 503 if local.refuse_type == desktop_routing.LOCAL_RUNTIME_UNAVAILABLE_TYPE else 422
            await _refuse(status, local.refuse_type, local.detail or "", None)

    # The same model under OrcaRouter's spelling (claude-sonnet-4.6 for
    # claude-sonnet-4-6) is the model that was asked for, not a substitute.
    # Desktop only: a server keeps the operator's pinned name as asked.
    # While OrcaRouter is out of credit, an agent isn't sent to a model only
    # OrcaRouter serves; agent fallback below finds it an own-key model.
    if desktop and not was_auto and body.model not in ctx.deployable:
        same = desktop_routing.twin(body.model, ctx.deployable)
        skip = (
            same is not None
            and is_agent_key(kc.name)
            and same not in desktop_routing.auto_deployable(ctx)
        )
        if same is not None and not skip:
            body = body.model_copy(update={"model": same})

    # H0: in "free" mode a paid hosted model isn't deployed. Asking for one
    # by name (outside an agent, which falls back below) says how to allow
    # paid models rather than failing as an unknown model.
    if (
        not was_auto
        and ctx.free_mode
        and ctx.hosted_configured
        and body.model not in ctx.deployable
        and not is_agent_key(kc.name)
        and desktop_routing.is_paid_hosted(body.model)
    ):
        await _refuse(
            422, desktop_routing.NEEDS_PAID_TYPE,
            desktop_routing.needs_paid_detail(f"{body.model} is paid on OrcaRouter"),
            route_notes.NEEDS_PAID,
        )

    # A desktop coding agent asking for a model no configured provider serves
    # (Claude Code's claude-* names with only an OpenAI key, say) is routed
    # as auto instead of failing, preferring the same vendor's models.
    # `requested_model` above keeps what the agent asked for.
    fallback = fallback_preferences(
        body.model,
        desktop_routing.auto_deployable(ctx),
        catalog=CATALOG,
        is_agent_key=is_agent_key(kc.name),
        desktop_mode=desktop,
    )
    if fallback is not None:
        logger.info("agent_model_fallback", requested=body.model, prefer=fallback[:5])
        body = body.model_copy(update={"model": "auto"})
        was_auto = True
        route_intent = route_intent or route_notes.SUBSTITUTED
        if fallback:
            preferred_models = fallback

    # Resolve `model="auto"` BEFORE building the request kwargs so the router
    # sees a real model. `candidates` is the top-N list from auto-routing;
    # candidates[0] becomes the primary and candidates[1:] are passed to
    # LiteLLM Router as fallbacks for automatic cascade on 404 / cooldown.
    resolved_model = body.model
    candidates: list[str] = []
    if was_auto:
        body_dict = body.model_dump(exclude_none=True)
        needs = required_capabilities(body_dict)
        prompt_tokens = estimate_prompt_tokens(body_dict) if desktop else 0
        deployable = desktop_routing.auto_deployable(ctx)
        if not deployable:
            raise HTTPException(
                status_code=422,
                detail=(
                    "model='auto' requires at least one provider with a "
                    "configured key. No deployable provider found."
                ),
                # Same operator-side, permanent condition the pinned-model
                # path reports as no_providers_configured. Without the
                # type the native surfaces would collapse this 422 to a
                # client-blaming 400 while the pinned path renders 403.
                headers={ERROR_TYPE_HEADER: "no_providers_configured"},
            )
        # `quality`, `balanced`, `fastest` all want AA-derived metrics.
        # `resolve_model_metrics` does the AA fetch + merges manual
        # overrides for the quality axis (TPS / TTFT have no override
        # concept) and is cached at the resolver layer for 60s, so the
        # default `balanced` strategy doesn't pay a DB hit per request.
        # Skipped for `cheapest` / None where the metrics aren't used.
        quality_scores: dict[str, float] | None = None
        tps_scores: dict[str, float] | None = None
        ttft_scores: dict[str, float] | None = None
        if strategy in ("quality", "balanced", "fastest"):
            metrics = await resolve_model_metrics(
                db=db, workspace_id=str(kc.workspace_id),
            )
            quality_scores = metrics.quality_scores
            tps_scores = metrics.tps_scores
            ttft_scores = metrics.ttft_scores

        # Pass the key's allowlist into the resolver so it filters BEFORE
        # the top-N truncation. Without this, an allowed model ranked at
        # position 6+ would be silently dropped by top_n=5 and the user
        # would see a false 403 even though they have a valid candidate.
        def _rank(pool: set[str]) -> tuple[list[str], dict]:
            return choose_auto_model(
                needs=needs,
                deployable=pool,
                candidates=desktop_routing.candidates(ctx),
                strategy=strategy,
                preferred_models=preferred_models,
                allowlist=kc.model_allowlist,
                quality_scores=quality_scores,
                tps_scores=tps_scores,
                ttft_scores=ttft_scores,
                # Free models first in the desktop app whatever the paid-models
                # setting; paid OrcaRouter models only after every own key.
                free_first=ctx.desktop,
                allow_free_hosted=ctx.desktop,
                hosted_last=desktop_routing.paid_hosted_only(ctx),
                context_limits=desktop_routing.context_limits(ctx),
                prompt_tokens=prompt_tokens,
            )

        candidates, _scoring = _rank(deployable)
        if not candidates and deployable != set(ctx.deployable):
            # OrcaRouter was left out for being out of credit, and nothing
            # else can take this request: try it anyway. It either answers
            # (credit was added, which clears the state) or says it's still
            # out of credit, instead of a misleading "no deployable model".
            deployable = set(ctx.deployable)
            candidates, _scoring = _rank(deployable)
        if not candidates:
            # Empty result has two distinct causes — distinguish them so the
            # operator can debug the right thing:
            #   - 422: no model in the catalog can satisfy the request at all
            #          (capability mismatch or no provider key configured)
            #   - 403: capable models exist but none are in this key's allowlist
            # Re-run the resolver without the allowlist to tell which case
            # applies. Cheap (in-memory list comprehension, no DB / network).
            # Use `is not None` to honor explicit empty allowlist (deny-all).
            if kc.model_allowlist is not None:
                any_capable, _ = choose_auto_model(
                    needs=needs,
                    deployable=deployable,
                    candidates=desktop_routing.candidates(ctx),
                    strategy=strategy,
                    preferred_models=preferred_models,
                    allowlist=None,
                    quality_scores=quality_scores,
                    tps_scores=tps_scores,
                    ttft_scores=ttft_scores,
                    top_n=1,
                    allow_free_hosted=ctx.desktop,
                    context_limits=desktop_routing.context_limits(ctx),
                    prompt_tokens=prompt_tokens,
                )
                if any_capable:
                    raise HTTPException(
                        status_code=403,
                        detail=(
                            f"No deployable model in this key's allowlist "
                            f"{kc.model_allowlist} satisfies the requested "
                            f"capabilities ({sorted(needs) or 'none'})."
                        ),
                    )
            if ctx.free_mode and ctx.hosted_configured:
                # Free models (and own keys) can't take it, but a paid
                # OrcaRouter model could: say so instead of sending it there.
                paid_could, _ = choose_auto_model(
                    needs=needs,
                    deployable=set(desktop_routing.PAID_HOSTED_NAMES),
                    candidates=CATALOG,
                    strategy="cheapest",
                    allowlist=kc.model_allowlist,
                    top_n=1,
                )
                if paid_could:
                    await _refuse(
                        422, desktop_routing.NEEDS_PAID_TYPE,
                        desktop_routing.needs_paid_detail(
                            desktop_routing.needs_paid_reason(needs, prompt_tokens)
                        ),
                        route_notes.NEEDS_PAID,
                    )
            raise HTTPException(
                status_code=422,
                detail=(
                    "No deployable model satisfies the requested capabilities "
                    f"({sorted(needs) or 'none'}). Configure a provider that "
                    "supports them or pin a specific model."
                ),
                # Operator-side and permanent like its sibling above:
                # providers ARE configured, but none of their deployable
                # models has a capability the request needs (vision, tools,
                # json_mode). The type lets the native surfaces render it
                # as 403 permission_error / PERMISSION_DENIED — the same
                # class as no_providers_configured — instead of collapsing
                # the bare 422 to a client-blaming 400.
                headers={ERROR_TYPE_HEADER: "no_capable_provider"},
            )

        resolved_model = candidates[0]
        body.model = candidates[0]  # mutate for downstream completion call

    started_perf = time.perf_counter()
    completion_kwargs = body.model_dump(exclude_none=True)

    # Build the LiteLLM fallbacks argument from the auto candidate list.
    # Format: [{primary_model_name: [fallback_1, fallback_2, ...]}]
    # LiteLLM's async_function_with_fallbacks reads this from kwargs and
    # cascades automatically when the primary deployment fails or is in
    # cooldown — no explicit retry loop needed in this handler.
    fallbacks_arg: list | None = None
    agent_backups: list[str] = []
    if was_auto and len(candidates) > 1:
        fallbacks_arg = [{candidates[0]: candidates[1:]}]
    elif not was_auto and desktop:
        # H2: a pinned model OrcaRouter also serves under its own spelling
        # gets that as its backup, so an overloaded own key is rescued.
        # Desktop only: a server's pinned request never cascades into
        # OrcaRouter spend the operator didn't ask for.
        backup = desktop_routing.twin(body.model, ctx.deployable)
        if backup is not None:
            fallbacks_arg = [{body.model: [backup]}]
        elif is_agent_key(kc.name) and body.model not in ctx.local_names and not (
            route_intent == route_notes.MAPPED
            and agent_id in ctx.prefs.agent_models
            and not ctx.prefs.agent_models[agent_id].fallback_to_auto
        ):
            # An agent's own model is deployed but may fail upstream (no
            # capacity, 503). Rather than fail the agent with "no fallback
            # was attempted", back it up with the same vendor's closest
            # models it can use (paid ones only where paid models are on).
            agent_backups = _agent_backups(body, kc, ctx, strategy)
            logger.info("agent_model_backups", requested=body.model, backups=agent_backups)
            if agent_backups:
                fallbacks_arg = [{body.model: agent_backups}]

    # On the auto path, set num_retries=0 so a dead primary cascades to the
    # next fallback immediately. Default num_retries (configured on Router)
    # would retry the primary 2x before cascading, adding 30-90s of latency
    # before the user sees a working response.
    settings = get_settings()
    per_call_kwargs: dict = {}
    if was_auto or agent_backups:
        per_call_kwargs["num_retries"] = settings.router_num_retries_auto
    # Who a failed request is attributed to when no response says so: the
    # provider that was asked first (own key before OrcaRouter).
    primary_provider = _provider_of(ctx, resolved_model)
    chain = [body.model, *((fallbacks_arg or [{}])[0].get(body.model, []))]
    weights = desktop_routing.own_first_weights(ctx, chain)
    if weights:
        per_call_kwargs["_router_weights"] = weights

    # ── Prompt cache (blocking deterministic requests only) ────────────
    cache_status = "BYPASS"
    cache_hit_response: dict | None = None
    cache_lookup_key: str | None = None
    if not body.stream and prompt_cache.is_cacheable(completion_kwargs):
        cache_lookup_key = prompt_cache.cache_key(
            model=body.model,
            messages=completion_kwargs["messages"],
            temperature=completion_kwargs.get("temperature"),
            tools=completion_kwargs.get("tools"),
            response_format=completion_kwargs.get("response_format"),
            seed=completion_kwargs.get("seed"),
            max_tokens=completion_kwargs.get("max_tokens"),
            max_completion_tokens=completion_kwargs.get("max_completion_tokens"),
            stop=completion_kwargs.get("stop"),
            tool_choice=completion_kwargs.get("tool_choice"),
            top_p=completion_kwargs.get("top_p"),
            n=completion_kwargs.get("n"),
            presence_penalty=completion_kwargs.get("presence_penalty"),
            frequency_penalty=completion_kwargs.get("frequency_penalty"),
            logit_bias=completion_kwargs.get("logit_bias"),
        )
        cached = await prompt_cache.get_backend().get(cache_lookup_key)
        if cached is not None:
            cache_status = "HIT"
            cache_hit_response = cached
        else:
            cache_status = "MISS"

    if cache_hit_response is not None:
        # Cache hit: served by us, no upstream call. Provider tagged "cache",
        # cost is zero so the savings dashboard stays accurate. We use the
        # resolved primary as the served model — cache lookup is keyed on
        # the same model so there's no cascade ambiguity here.
        cached_model = cache_hit_response.get("model", resolved_model)
        log = await _build_log_row(
            body=body, kc=kc,
            response={
                "model": cached_model,
                "usage": cache_hit_response.get("usage", {}),
                "_orca_meta": {"provider": "cache", "latency_ms": 0},
            },
            status_code=200, error_type=None, started_perf=started_perf,
            strategy=strategy,
            requested_model=requested_model,
            actual_resolved=cached_model,
        )
        log.cost_microcents = 0
        db.add(log)
        try:
            await db.commit()
        except Exception as commit_err:
            logger.warning("request_log_commit_failed", error=str(commit_err))
        return JSONResponse(
            content=cache_hit_response,
            headers=_orca_response_headers(
                resolved_model=cached_model,
                requested_model=requested_model,
                strategy=strategy,
                cache_status="HIT",
            ),
        )

    # ── Streaming path ─────────────────────────────────────────────────
    # NOTE: LiteLLM Router can fall back to a different model only BEFORE the
    # first chunk is emitted (or via MidStreamFallbackError, which only some
    # providers raise). Once any byte of the SSE stream is sent to the client,
    # mid-flight cascade is impossible — we have to surface the error and let
    # the client decide what to do.
    if body.stream:
        # Auto-inject `stream_options.include_usage=True` if the client
        # didn't set it. Without this, OpenAI/LiteLLM streaming responses
        # omit the `usage` field entirely — chunks have no token counts,
        # so our log row gets input=0, output=0 and the cost calculation
        # rounds to zero. Almost no client knows to opt-in to this flag,
        # which would silently zero out streaming spend in the dashboard.
        # It is forced on even when the client sends `include_usage=False`:
        # without usage the request is logged at $0 and never counts toward
        # the daily budget or an agent's cap. Such a client still gets the
        # stream it asked for: `usage` is stripped from what it receives.
        existing_so = completion_kwargs.get("stream_options") or {}
        client_hides_usage = existing_so.get("include_usage") is False
        completion_kwargs["stream_options"] = {**existing_so, "include_usage": True}

        async def _log_pre_stream_failure(status: int, err_type: str | None) -> None:
            """Persist a row for a stream that failed BEFORE its first chunk.

            The mid-stream path logs from `_finalize` and the blocking path
            from its `finally`, but this failure happens between them: the
            client is rendered a real 404/429/403/503 and nothing recorded
            it, so the same upstream failure was accounted for when
            stream=false and vanished when stream=true.
            """
            if log_status is not None and err_type is not None:
                status = log_status(status, err_type)
            log = await _build_log_row(
                body=body, kc=kc, response={},
                status_code=status, error_type=err_type,
                started_perf=started_perf,
                strategy=strategy,
                requested_model=requested_model,
                actual_resolved=resolved_model,
                route_note=route_notes.for_failure(err_type),
                price_model=resolved_model,
                default_provider=primary_provider,
            )
            db.add(log)
            try:
                await db.commit()
            except Exception as commit_err:
                # Roll back so the request-scoped session is not left in a
                # dirty state. Without this, the next DB operation on the
                # same session (e.g. the streaming _finalize or the
                # blocking path's own commit) fails with InvalidRequestError
                # because the pending INSERT is still attached.
                try:
                    await db.rollback()
                except Exception:
                    pass
                logger.warning("request_log_commit_failed", error=str(commit_err))

        try:
            stream_obj = await client.acompletion(
                **completion_kwargs,
                fallbacks=fallbacks_arg,
                **per_call_kwargs,
            )
        except HTTPException:
            raise
        except UpstreamProviderError as exc:
            logger.warning("chat_completion_upstream_error", error=str(exc))
            await _log_pre_stream_failure(exc.http_status, exc.error_type)
            raise _upstream_failure(exc, desktop=desktop) from exc
        except Exception as exc:
            logger.warning("chat_completion_upstream_error", error=str(exc))
            await _log_pre_stream_failure(503, type(exc).__name__)
            raise HTTPException(status_code=503, detail=f"Upstream provider error: {exc}") from exc

        async def sse() -> AsyncGenerator[str, None]:
            """Drain the chunk stream → emit SSE → write RequestLog when done."""
            agg_usage: dict = {}
            agg_provider = "unknown"
            agg_fallback = False
            agg_latency = 0
            agg_cost_usd: float | None = None
            agg_upstream_usage: dict | None = None
            agg_upstream_seen = 0
            # Entries already retained before consumption have no order
            # relative to the frames this stream yields.
            retained_history = _retained_history(stream_obj)
            retained_prefilled = len(retained_history or ())
            # The first chunk's `model` field tells us what LiteLLM actually
            # served (could be a cascaded fallback, not the resolved primary).
            agg_model: str | None = None
            status_code = 200
            error_type: str | None = None
            log_written = False

            async def _finalize() -> None:
                """Write the request log row exactly once.

                Called from two places: the cancel branch (so the row lands
                even if the [DONE] yield fails against a disconnected
                client), and the `finally` block (the normal path). The
                `log_written` guard makes the second call a no-op when the
                cancel path already ran.
                """
                nonlocal log_written, agg_provider, agg_fallback
                if log_written:
                    return
                # Real LiteLLM stream chunks don't carry _orca_meta (the
                # adapter only injects it on non-stream responses, since
                # wrapping every chunk would be wasteful). Look up provider
                # attribution from the served model name against the active
                # deployments — same lookup the non-stream adapter does.
                served_group: str | None = None
                hidden = hidden_params_of(stream_obj)
                deployments = getattr(client, "_deployments", []) or []
                served = match_served_deployment(deployments, hidden=hidden, served_model=agg_model)
                if agg_provider == "unknown" and agg_model:
                    if served is not None:
                        agg_provider = served.provider
                        served_group = served.model_name
                        if not agg_fallback:
                            agg_fallback = hosted_bypass_of_local(
                                deployments, served, requested_model=resolved_model,
                            )
                    else:
                        # Unambiguous name match only — when local + hosted
                        # share a model_name, guessing the first hit would
                        # hide the hosted bypass this header exists to
                        # surface. Fall back to the historical first-match
                        # so existing stream logs stay attributed.
                        bare_served = (
                            agg_model.split("/", 1)[-1] if "/" in agg_model else agg_model
                        )
                        for d in deployments:
                            if agg_model in (d.litellm_model, d.model_name) or bare_served == d.model_name:
                                agg_provider = d.provider
                                break
                usage_for_log = dict(agg_usage)
                # Explicit final billing (including zero or invalid data) is
                # never replaced by an earlier frame. Only a missing bill
                # can be recovered, and only for the same usage evidence.
                if agg_usage.get("cost_usd") is None:
                    upstream_cost = _retained_upstream_cost_usd(
                        stream_obj, agg_usage, observed_usage=agg_upstream_usage,
                        initial_history=retained_history, prefilled=retained_prefilled, seen=agg_upstream_seen,
                    )
                    if upstream_cost is not None:
                        usage_for_log["cost_usd"] = upstream_cost
                estimate = _positive_cost_usd(hidden.get("response_cost")) or agg_cost_usd
                synthetic = {
                    "model": agg_model or resolved_model,
                    "usage": usage_for_log,
                    "_orca_meta": {
                        "provider": agg_provider,
                        **adapter_cost_metadata(hidden, served, estimate),
                    },
                }
                if served_group:
                    synthetic["_orca_meta"]["model_group"] = served_group
                if agg_fallback:
                    synthetic["_orca_meta"]["fallback"] = True
                if agg_latency:
                    # Real LiteLLM chunks carry no _orca_meta, so this is
                    # normally absent — leaving the key out lets
                    # _build_log_row fall back to the measured wall-clock
                    # latency instead of persisting a constant 0.
                    synthetic["_orca_meta"]["latency_ms"] = agg_latency
                from sqlalchemy import select

                from packages.db import session as session_mod

                # The row's VALUES are computed exactly once — latency is
                # measured here, before any commit attempt, so retry
                # backoff never inflates it — and every attempt inserts a
                # fresh ORM object carrying the same id/trace_id. (Fresh,
                # because an object left over from a failed flush carries
                # session state that makes a second session treat it as
                # an UPDATE, not an INSERT.)
                # Same correction the blocking path applies: on a native
                # surface the delivered status differs from the engine's
                # generic one (the Gemini aggregate stream renders a real
                # 404/429/403 from the error chunk; the SSE surfaces report
                # the same class in their in-band error frame), so the row
                # must not say 503 for a response the client saw as 404.
                row_status = status_code
                if log_status is not None and error_type is not None:
                    row_status = log_status(status_code, error_type)
                if error_type is None:
                    note = route_notes.for_success(
                        intent=route_intent or _backup_intent(agent_backups, body.model, served_group, agg_model),
                        provider=agg_provider,
                        served_model=served_group or agg_model or resolved_model,
                    )
                    _note_hosted_success(agg_provider, served_group or agg_model or resolved_model)
                else:
                    note = route_notes.for_failure(error_type)
                template = await _build_log_row(
                    body=body, kc=kc, response=synthetic,
                    status_code=row_status, error_type=error_type,
                    started_perf=started_perf,
                    strategy=strategy,
                    requested_model=requested_model,
                    actual_resolved=agg_model,
                    route_note=note,
                    price_model=resolved_model,
                    default_provider=primary_provider,
                )
                row_values = {
                    c.key: getattr(template, c.key)
                    for c in RequestLog.__table__.columns
                    if getattr(template, c.key) is not None
                }
                row_values.setdefault("id", str(uuid.uuid4()))

                async def _already_persisted(s) -> bool:
                    return (await s.scalar(
                        select(RequestLog.id).where(RequestLog.trace_id == row_values["trace_id"])
                    )) is not None

                async def _commit_row(*, retry: bool) -> None:
                    """INSERT + COMMIT the row on a session of its own.

                    Only a failing `commit()` propagates; a failure while
                    closing the session AFTER the commit returned is
                    swallowed — the row is already in. A retry is
                    idempotent: it first looks the trace_id up, so a COMMIT
                    that landed but whose ack was lost on the wire
                    (PostgreSQL, connection dropped mid-ack) is not
                    inserted a second time — and the shared primary key
                    would reject a duplicate anyway.
                    """
                    log = RequestLog(**row_values)
                    if session_mod._session_factory is None:
                        # Test-only fallback (the app always installs a
                        # factory): the request-scoped session has to be
                        # rolled back before a retry can reuse it.
                        if retry and await _already_persisted(db):
                            return
                        db.add(log)
                        try:
                            await db.commit()
                        except Exception:
                            try:
                                await db.rollback()
                            except Exception:
                                pass
                            raise
                        return
                    s = session_mod._session_factory()
                    try:
                        if retry and await _already_persisted(s):
                            return
                        s.add(log)
                        await s.commit()
                    finally:
                        try:
                            await s.close()
                        except Exception as close_err:
                            logger.debug(
                                "request_log_session_close_failed", error=str(close_err),
                            )

                # At-most-once across the two call sites: mark BEFORE the
                # first attempt so the other _finalize never re-runs this
                # sequence. Retries live HERE, bounded by
                # _LOG_COMMIT_BACKOFF_S and only for a commit that failed
                # outright — this row is the only record of a stream's
                # tokens and cost, so a transient DB hiccup at request end
                # must not silently zero that spend. Durability against a
                # close/cancel landing mid-commit (e.g. a disconnect
                # delivered during the protocol adapters' post-[DONE]
                # drain) comes from running each attempt in its own task:
                # cancellation aimed at THIS task can't abort the INSERT.
                log_written = True
                attempts = len(_LOG_COMMIT_BACKOFF_S) + 1
                for attempt in range(1, attempts + 1):
                    commit_task = asyncio.ensure_future(_commit_row(retry=attempt > 1))
                    try:
                        await asyncio.shield(commit_task)
                        return
                    except Exception as commit_err:
                        if attempt < attempts:
                            logger.info(
                                "request_log_commit_retry",
                                error=str(commit_err), attempt=attempt,
                            )
                            try:
                                await asyncio.sleep(_LOG_COMMIT_BACKOFF_S[attempt - 1])
                            except BaseException:
                                # Cancelled during the backoff: nothing is
                                # in flight, the row is given up on — say
                                # so, then propagate like the arm below.
                                logger.warning(
                                    "request_log_commit_failed",
                                    error=str(commit_err), attempts=attempt,
                                )
                                raise
                            continue
                        logger.warning(
                            "request_log_commit_failed",
                            error=str(commit_err), attempts=attempt,
                        )
                    except BaseException:
                        # CancelledError aimed at us, not at the commit —
                        # wait the in-flight attempt out so a row about to
                        # land isn't dropped, then let the cancellation
                        # propagate (no further attempts: we are being torn
                        # down).
                        try:
                            await commit_task
                        except Exception as commit_err:
                            logger.warning(
                                "request_log_commit_failed",
                                error=str(commit_err), attempts=attempt,
                            )
                        except BaseException:
                            pass
                        raise

            last_d: dict = {}
            try:
                async for chunk in _aiter(stream_obj):
                    # Capture private cost before model_dump drops it.
                    chunk_cost = _positive_cost_usd(hidden_params_of(chunk).get("response_cost"))
                    if chunk_cost is not None:
                        agg_cost_usd = chunk_cost
                    d = _chunk_to_dict(chunk)
                    # Hoist orca-internal metadata onto the request log without
                    # leaking it into the SSE stream.
                    if "_orca_meta" in d:
                        meta = d.pop("_orca_meta") or {}
                        agg_provider = meta.get("provider", agg_provider)
                        agg_latency = meta.get("latency_ms", agg_latency)
                        meta_cost = _positive_cost_usd(meta.get("cost_usd"))
                        if meta_cost is not None:
                            agg_cost_usd = meta_cost
                        if meta.get("fallback"):
                            agg_fallback = True
                    if "usage" in d and d["usage"]:
                        agg_usage = d["usage"]
                        if agg_usage.get("cost_usd") is not None:
                            agg_upstream_usage = deepcopy(agg_usage)
                            agg_upstream_seen = len(_retained_history(stream_obj) or ())
                    if d.get("model"):
                        agg_model = d["model"]
                    last_d = d
                    if client_hides_usage and "usage" in d:
                        d = {k: v for k, v in d.items() if k != "usage"}
                        if not d.get("choices"):
                            continue  # the usage-only frame
                    yield f"data: {json.dumps(d, separators=(',', ':'))}\n\n"
                # A trailing frame that already carries `usage` is the usage
                # frame, whether or not `choices` is empty. LiteLLM's
                # include_usage chunk uses
                # `choices: [{"index": 0, "delta": {}}]` rather than `[]`,
                # and some providers attach usage to the finish_reason
                # chunk. Requiring empty choices synthesized a second copy
                # of that usage, and clients that sum `usage` across frames
                # double-counted tokens. Synthesize only when usage was
                # aggregated from an earlier chunk and the stream did not
                # end with it.
                last_had_usage = bool(last_d.get("usage"))
                if agg_usage and not last_had_usage and not client_hides_usage:
                    yield (
                        "data: "
                        + json.dumps(
                            {
                                "id": last_d.get("id", ""),
                                "object": last_d.get("object", "chat.completion.chunk"),
                                "created": last_d.get("created", int(time.time())),
                                "model": agg_model or resolved_model,
                                "choices": [],
                                "usage": agg_usage,
                            },
                            separators=(',', ':'),
                        )
                        + "\n\n"
                    )
                yield "data: [DONE]\n\n"
            except (asyncio.CancelledError, GeneratorExit):
                # Client closed the connection (Ctrl+C, tab closed, browser
                # navigated away, proxy timeout, ...). Two distinct signals
                # land here depending on which side noticed first:
                #   - CancelledError: asyncio task running the generator was
                #     cancelled (Starlette saw the disconnect first).
                #   - GeneratorExit: Starlette called aclose() on us during
                #     its own cleanup pass.
                # Either way the consumer is gone — no point yielding more
                # frames, and we MUST stop pulling chunks from upstream so
                # LiteLLM doesn't keep burning tokens on a response nobody
                # will read.
                error_type = "client_disconnect"
                # 499 Client Closed Request — nginx convention, widely
                # understood in analytics pipelines for "user bailed".
                status_code = 499
                logger.info(
                    "chat_completion_stream_client_disconnect",
                    served_model=agg_model,
                )
                # Cleanup MUST actually complete before we unwind, not just
                # be scheduled. `asyncio.shield()` here would NOT wait — the
                # outer await re-raises CancelledError immediately under
                # Starlette's anyio task group cancellation, leaving the
                # inner aclose/finalize racing FastAPI's request-scoped
                # session teardown.
                #
                # `anyio.CancelScope(shield=True)` is the right primitive:
                # awaits inside the shielded scope ignore outer cancellation
                # and run to completion. The scope exits normally and we
                # re-raise the original CancelledError below.
                aclose = getattr(stream_obj, "aclose", None)
                with anyio.CancelScope(shield=True):
                    if aclose is not None:
                        try:
                            await aclose()
                        except Exception:
                            pass
                    try:
                        await _finalize()
                    except Exception:
                        pass
                # Re-raise so asyncio/Starlette see proper cancel propagation.
                raise
            except AdapterError:
                # The protocol adapter downstream of us failed and threw
                # this in rather than closing us: our own fault, not the
                # caller's. Without this branch the close would be
                # indistinguishable from a disconnect and every adapter bug
                # would be filed as 499/client_disconnect.
                error_type = "adapter_error"
                status_code = 500
                logger.warning(
                    "chat_completion_stream_adapter_error", served_model=agg_model,
                )
                aclose = getattr(stream_obj, "aclose", None)
                with anyio.CancelScope(shield=True):
                    if aclose is not None:
                        try:
                            await aclose()
                        except Exception:
                            pass
                return
            except Exception as exc:
                # Translate the underlying LiteLLM exception so the request
                # log records the meaningful error_type (rate_limit_error,
                # model_not_found, ...) instead of just the raw class name.
                # The HTTP status is already 200 because headers were sent
                # before the first chunk; the SSE error frame carries the
                # type string for clients that parse it.
                from packages.litellm_adapter.client import _translate_error
                try:
                    translated = _translate_error(exc)
                except Exception:
                    translated = None
                if isinstance(translated, UpstreamProviderError):
                    error_type = translated.error_type
                    sse_error_type = translated.error_type
                else:
                    error_type = type(exc).__name__
                    sse_error_type = "upstream_error"
                # Mid-stream the response status is locked to 200 (headers
                # already flushed). Record 503 in the log to flag the
                # underlying upstream failure for analytics.
                status_code = 503
                logger.warning(
                    "chat_completion_stream_error",
                    error=str(exc), error_type=error_type,
                )
                err_body = {
                    "error": {
                        "message": f"Upstream provider error: {exc}",
                        "type": sse_error_type,
                    }
                }
                yield f"data: {json.dumps(err_body)}\n\n"
                # Not handling GeneratorExit here, so yielding the sentinel
                # is legal; clients reading until [DONE] still get it after
                # an upstream error.
                yield "data: [DONE]\n\n"
            finally:
                # Same shielding reason as the cancel branch: ensure the
                # log write actually completes before we unwind, even if
                # we're inside a cancelled scope. The cancel branch may
                # have already run _finalize and set log_written=True; the
                # `if log_written: return` guard inside makes this call a
                # cheap no-op in that case.
                with anyio.CancelScope(shield=True):
                    try:
                        await _finalize()
                    except Exception:
                        pass

        return StreamingResponse(
            sse(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                # Headers are sent before the first chunk, so we can only
                # promise the resolved primary here. The actual served model
                # ends up in each chunk's `model` field — clients reading the
                # stream get authoritative info from there.
                **_orca_response_headers(
                    resolved_model=resolved_model,
                    requested_model=requested_model,
                    strategy=strategy,
                    fallback=_stream_hosted_fallback(
                        stream_obj, client, resolved_model,
                    ),
                ),
            },
        )

    # ── Blocking path ──────────────────────────────────────────────────
    status_code = 200
    error_type: str | None = None
    response: dict = {}
    actual_resolved: str | None = None
    try:
        response = await client.acompletion(
            **completion_kwargs,
            fallbacks=fallbacks_arg,
            **per_call_kwargs,
        )
        # The response.model field is what LiteLLM ultimately served — could
        # be the resolved primary, or a cascaded fallback if the primary 404'd.
        if isinstance(response, dict):
            actual_resolved = response.get("model") or resolved_model
    except HTTPException as exc:
        # Defensive only: record the outcome so this arm can't leave the
        # handler-local status_code at its initial 200, which would make the
        # finally write a success-shaped row (cost ~0, no error_type) for a
        # failed request. Unreachable today: the adapter blanket-translates
        # every exception into UpstreamProviderError (packages/litellm_adapter/
        # client.py, acompletion), so nothing in this try raises HTTPException.
        # Kept because the sibling arms already record their status and this one
        # would silently mis-log the first time that stops holding.
        status_code = exc.status_code
        raise
    except UpstreamProviderError as exc:
        status_code = exc.http_status
        error_type = exc.error_type
        logger.warning("chat_completion_upstream_error", error=str(exc), error_type=exc.error_type)
        raise _upstream_failure(exc, desktop=desktop) from exc
    except Exception as exc:
        status_code = 503
        error_type = type(exc).__name__
        logger.warning("chat_completion_upstream_error", error=str(exc))
        raise HTTPException(status_code=503, detail=f"Upstream provider error: {exc}") from exc
    finally:
        if log_status is not None and error_type is not None:
            status_code = log_status(status_code, error_type)
        response_dict = response if isinstance(response, dict) else {}
        if error_type is None and status_code < 400:
            meta = response_dict.get("_orca_meta") or {}
            note = route_notes.for_success(
                intent=route_intent or _backup_intent(
                    agent_backups, body.model, meta.get("model_group"), actual_resolved),
                provider=meta.get("provider"),
                served_model=meta.get("model_group") or actual_resolved or resolved_model,
            )
            _note_hosted_success(
                meta.get("provider"), meta.get("model_group") or actual_resolved or resolved_model,
            )
        else:
            note = route_notes.for_failure(error_type)
        log = await _build_log_row(
            body=body, kc=kc, response=response_dict,
            status_code=status_code, error_type=error_type,
            started_perf=started_perf,
            strategy=strategy,
            requested_model=requested_model,
            # On failure actual_resolved is None — fall back to the resolved
            # primary so the log row records what we tried, not "auto" (which
            # _build_log_row would otherwise default to via requested_model).
            actual_resolved=actual_resolved or resolved_model,
            route_note=note,
            price_model=resolved_model,
            default_provider=primary_provider,
        )
        db.add(log)
        try:
            await db.commit()
        except Exception as commit_err:
            logger.warning("request_log_commit_failed", error=str(commit_err))

    hosted_fallback = _meta_hosted_fallback(response)
    if isinstance(response, dict) and "_orca_meta" in response:
        response = {k: v for k, v in response.items() if k != "_orca_meta"}

    # Write to cache on MISS only when the served model is in the same
    # model_group as the resolved primary. If LiteLLM Router cascaded to a
    # different group (fallback), the response is from a DIFFERENT model
    # than the cache key implies, and caching it would poison future
    # requests for the primary. Equivalent names within the same group
    # (prefix, dated alias) ARE safe to cache — see the helper for details.
    cache_safe_to_write = (
        cache_status == "MISS"
        and cache_lookup_key is not None
        and isinstance(response, dict)
        and _served_same_group_as_requested(
            requested_group=resolved_model,
            served_model=actual_resolved,
            client=client,
        )
    )
    if cache_safe_to_write:
        try:
            await prompt_cache.get_backend().set(cache_lookup_key, response, ttl=3600)
        except Exception as exc:
            logger.warning("prompt_cache_set_failed", error=str(exc))

    return JSONResponse(
        content=response,
        headers=_orca_response_headers(
            # actual_resolved reflects post-cascade truth (might differ from
            # the primary if Router fell back). Falls back to resolved_model
            # if the response shape is unexpected.
            resolved_model=actual_resolved or resolved_model,
            requested_model=requested_model,
            strategy=strategy,
            cache_status=cache_status,
            fallback=hosted_fallback,
        ),
    )


def _aiter(obj):
    """Coerce a thing into an async iterator.

    LiteLLM's `acompletion(stream=True)` returns a `CustomStreamWrapper`
    that's already async-iterable. Test mocks may return a plain async
    generator. Accept both.
    """
    if hasattr(obj, "__aiter__"):
        return obj.__aiter__()
    if isinstance(obj, AsyncIterable):
        return obj.__aiter__()
    raise TypeError(f"Streaming router returned non-iterable: {type(obj).__name__}")
