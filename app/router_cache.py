"""Router cache — single-workspace, single-router edition.

Replaces the SaaS edition's per-workspace LRU + Redis pub/sub invalidation with
a single cached `OrcaLiteLLMClient`. Rebuilt on demand when provider keys
change (callers invoke `invalidate_router()`).

`build_deployments()` is split out as pure-Python so it can be tested without
instantiating litellm.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from packages.auth.encryption import decrypt_credential
from packages.litellm_adapter.catalog import models_for_provider
from packages.litellm_adapter.hosted_catalog import (
    FREE_HOSTED_MODELS,
    HOSTED_MODEL_ALIASES,
    HOSTED_MODELS,
)
from packages.litellm_adapter.types import ProviderDeployment

logger = logging.getLogger("orca.router")

if TYPE_CHECKING:
    from app.config import Settings
    from packages.db.models.provider_key import ProviderKey


HOSTED_PROVIDER_NAME = "orcarouter"


def build_deployments(
    *,
    env_keys: dict[str, str],
    db_keys: list["ProviderKey"],
    settings: "Settings",
    hosted_models: str = "all",
) -> list[ProviderDeployment]:
    """Assemble the deployment list from env vars + DB rows + hosted upstream.

    Precedence:
      1. DB provider keys (UI-edited, authoritative; encrypted at rest)
      2. Env vars for providers not present in DB
      3. Hosted-as-upstream (one entry per catalog model) — DB key > env key

    `hosted_models="free"` (the desktop app's default) deploys only
    OrcaRouter's free models: a paid hosted model that isn't deployed can't
    be picked by auto, by a fallback chain or as LiteLLM's peer of an
    own-key deployment, so nothing paid is ever used by surprise.
    """
    deployments: list[ProviderDeployment] = []
    db_provider_keys: dict[str, str] = {}

    for row in db_keys:
        if not row.is_enabled or row.is_deleted:
            continue
        plaintext = _decrypt_stored_key(row, log_failures=True)
        if plaintext is None:
            continue
        db_provider_keys[row.provider] = plaintext

    # Step 1+2: provider keys (DB > env). The hosted "orcarouter" provider
    # has no rows in `models_for_provider`, so it's silently skipped here and
    # picked up in step 3.
    for provider, models in (
        (p, models_for_provider(p)) for p in {*db_provider_keys, *env_keys}
    ):
        api_key = db_provider_keys.get(provider) or env_keys.get(provider)
        if not api_key:
            continue
        api_base = settings.iteracompute_base_url if provider == "iteracompute" else None
        custom_llm_provider = "openai" if provider == "iteracompute" else None
        for model in models:
            deployments.append(
                ProviderDeployment(
                    model_name=model.id,
                    litellm_model=f"{model.litellm_prefix}{model.id}",
                    api_key=api_key,
                    api_base=api_base,
                    provider=provider,
                    custom_llm_provider=custom_llm_provider,
                    # A stable id: LiteLLM reports it back as the deployment
                    # that answered, and per-request weights name it (own
                    # keys before OrcaRouter, see app/routes/chat.py).
                    deployment_id=f"{provider}::{model.id}",
                )
            )

    # Step 3: hosted-as-upstream. DB-stored "orcarouter" key (set via the
    # dashboard's Hosted fallback CTA) overrides the env key, mirroring step
    # 1+2 precedence. Either source enables every catalog model as a hosted
    # deployment so the long tail of providers never errors with "no key."
    hosted_key = db_provider_keys.get(HOSTED_PROVIDER_NAME) or settings.orcarouter_api_key
    if hosted_key:
        for provider, bare_id in HOSTED_MODELS:
            wire_id = f"{provider}/{bare_id}"
            if hosted_models == "free" and wire_id not in FREE_HOSTED_MODELS:
                continue
            model_groups = [bare_id]
            if wire_id in HOSTED_MODEL_ALIASES:
                model_groups.append(wire_id)
            # LiteLLM strips a leading `<custom_llm_provider>/` (here "openai/")
            # before sending, so OpenAI's own models need it twice to reach
            # OrcaRouter as `openai/gpt-5.5` rather than an unserved bare id.
            litellm_model = f"openai/{wire_id}" if provider == "openai" else wire_id
            for model_group in model_groups:
                deployments.append(
                    ProviderDeployment(
                        model_name=model_group,
                        litellm_model=litellm_model,
                        api_key=hosted_key,
                        api_base=settings.orcarouter_base_url,
                        provider=HOSTED_PROVIDER_NAME,
                        custom_llm_provider="openai",
                        extra_headers={"X-OrcaRouter-beta-usd": "response"},
                        # Both spellings are ONE upstream. LiteLLM derives a
                        # deployment id per entry, so without pinning it the
                        # two names carry independent cooldown/allowed-fails
                        # state: a dead upstream would be probed (and paid
                        # for) once per alias before each cooled down.
                        deployment_id=f"hosted::{wire_id}",
                    )
                )

    return deployments


def hosted_key_source(
    *, env_key: str | None, db_keys: list["ProviderKey"]
) -> str | None:
    """Return where the hosted upstream key came from, or None if unconfigured.

    Mirrors the precedence used by `build_deployments`: a DB row beats env,
    BUT only if the row's encrypted_key actually decrypts. A row whose
    ciphertext is corrupt (post-rotation, DB tampering) is silently dropped
    by `build_deployments`, so reporting it as "configured" here would tell
    the dashboard "Active" while requests still 503 on hosted models.
    """
    if HOSTED_PROVIDER_NAME in usable_providers_from_db(db_keys):
        return "dashboard"
    if env_key:
        return "env"
    return None


def usable_providers_from_db(db_keys: list["ProviderKey"]) -> set[str]:
    """Set of provider names whose DB-stored key actually decrypts.

    Single source of truth for "is this provider deployable from a DB row?"
    Used by `hosted_key_source` and `/v1/analytics/unreachable` so the
    dashboard's "configured providers" view stays in lockstep with what
    `build_deployments` will actually wire up. Without this, an
    undecryptable row (after `CREDENTIAL_ENCRYPTION_KEY` rotation) would
    falsely suppress models from the unreachable list while the router
    can't reach them either.
    """
    out: set[str] = set()
    for row in db_keys:
        if not row.is_enabled or row.is_deleted:
            continue
        if _decrypt_stored_key(row, log_failures=False) is None:
            continue
        out.add(row.provider)
    return out


def _decrypt_stored_key(row: "ProviderKey", *, log_failures: bool) -> str | None:
    """Decrypt a DB row. Returns None when the current key cannot open it.

    `build_deployments` still skips the row (env fallback stays available)
    but logs so a CREDENTIAL_ENCRYPTION_KEY rotation is not silent.
    Listing/unreachable helpers pass `log_failures=False` to avoid
    repeating the same warning on every dashboard poll.
    """
    try:
        return decrypt_credential(row.encrypted_key)
    except Exception as exc:
        if log_failures:
            logger.warning(
                "undecryptable_provider_key: stored key for %s cannot be "
                "decrypted with the current CREDENTIAL_ENCRYPTION_KEY (%s). "
                "The row is skipped so env fallback can still serve traffic. "
                "Re-save the key in the dashboard, or set "
                "CREDENTIAL_ENCRYPTION_PREVIOUS_KEY to the prior value "
                "and restart to re-encrypt.",
                row.provider,
                type(exc).__name__,
            )
        return None


# ── Cached router instance ────────────────────────────────────────────────

_cached_client: object | None = None
_cached_inputs: tuple | None = None
_cache_lock = asyncio.Lock()


@dataclass(frozen=True)
class RouterInputs:
    """What the router is built from besides provider keys and routing config.

    In desktop mode these come from the app's stored settings and from the
    models found running on this computer, which change without a restart:
    the cached router is rebuilt whenever they differ from what it was built
    with. Environment variables win over stored router knobs, so a server's
    `.env` keeps meaning what it says.
    """

    num_retries: int
    cooldown_seconds: float
    hosted_models: str = "all"
    local: tuple = ()


async def router_inputs(session, settings) -> RouterInputs:
    num_retries = settings.router_num_retries_default
    hosted_models = "all"
    cooldown = float(settings.router_cooldown_seconds)
    local: tuple = ()
    if settings.orca_desktop_mode:
        from app.seed import DEFAULT_WORKSPACE_ID
        from packages.desktop import local_models, prefs

        p = await prefs.load(session, DEFAULT_WORKSPACE_ID)
        hosted_models = p.hosted_models
        explicit = settings.model_fields_set
        if p.router_num_retries is not None and "router_num_retries_default" not in explicit:
            num_retries = p.router_num_retries
        if p.router_cooldown_seconds is not None and "router_cooldown_seconds" not in explicit:
            cooldown = float(p.router_cooldown_seconds)
        if not local_models.disabled():
            found = [m for r in await local_models.current() for m in r.models]
            local = tuple(local_models.enabled(found, p.local_models))
    return RouterInputs(
        num_retries=num_retries, cooldown_seconds=cooldown, hosted_models=hosted_models, local=local,
    )


async def get_router(session) -> object:
    """Return the cached OrcaLiteLLMClient, building it on first call and
    rebuilding it when its `RouterInputs` changed.

    Imports `OrcaLiteLLMClient` lazily so unit tests of `build_deployments`
    don't drag in litellm.
    """
    global _cached_client, _cached_inputs
    from app.config import get_settings

    settings = get_settings()
    inputs = await router_inputs(session, settings)
    if _cached_client is not None and _cached_inputs == inputs:
        return _cached_client
    async with _cache_lock:
        if _cached_client is not None and _cached_inputs == inputs:
            return _cached_client

        from sqlalchemy import select

        from app.auto_routing import litellm_routing_strategy
        from app.seed import DEFAULT_WORKSPACE_ID
        from packages.db.models.provider_key import ProviderKey
        from packages.db.models.routing_config import RoutingConfig
        from packages.litellm_adapter import client as client_mod

        rows = (
            await session.execute(
                select(ProviderKey).where(ProviderKey.is_deleted == 0)
            )
        ).scalars().all()
        deployments = build_deployments(
            env_keys=settings.env_provider_keys(),
            db_keys=list(rows),
            settings=settings,
            hosted_models=inputs.hosted_models,
        )
        if inputs.local:
            from packages.desktop import local_models

            deployments += local_models.deployments(list(inputs.local))

        routing_row = (
            await session.execute(
                select(RoutingConfig).where(
                    RoutingConfig.workspace_id == DEFAULT_WORKSPACE_ID,
                    RoutingConfig.is_deleted == 0,
                )
            )
        ).scalar_one_or_none()
        strategy = routing_row.strategy if routing_row else "balanced"
        preferred_models = (
            list(routing_row.preferred_models or []) if routing_row else []
        )

        _cached_client = client_mod.OrcaLiteLLMClient(
            deployments=deployments,
            strategy=strategy,
            preferred_models=preferred_models,
            litellm_routing_strategy=litellm_routing_strategy(strategy),
            # Wire LiteLLM Router built-ins from settings so a deployment
            # that 404s once stays cooled down (no immediate re-pick), and
            # the cascade engine has policy for which errors fail fast.
            cooldown_time=inputs.cooldown_seconds,
            allowed_fails=settings.router_allowed_fails,
            enable_pre_call_checks=settings.router_pre_call_checks,
            num_retries=inputs.num_retries,
        )
        if settings.orca_desktop_mode:
            _watch_free_refusals()
        _cached_inputs = inputs
        return _cached_client


def invalidate_router() -> None:
    """Drop the cached router so the next request rebuilds it."""
    global _cached_client, _cached_inputs
    _cached_client = None
    _cached_inputs = None


_free_watcher = None


def _watch_free_refusals() -> None:
    """Register (once) the LiteLLM callback that notes OrcaRouter refusing its
    free models for this account, including on an attempt a later model in
    the same request rescued, so auto stops trying them for a while."""
    global _free_watcher
    if _free_watcher is not None:
        return
    import litellm

    from packages.desktop import hosted_state
    from packages.litellm_adapter.client import free_refusal_watcher

    _free_watcher = free_refusal_watcher(hosted_state.mark_free_unavailable)
    litellm.callbacks = [*(litellm.callbacks or []), _free_watcher]
