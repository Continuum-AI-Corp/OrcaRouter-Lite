"""Settings — env-driven configuration for orcarouter-lite.

Single-workspace edition: ~15 fields versus ~40 in the SaaS settings.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Providers we accept from env vars. Must stay in sync with:
#   - the matching `<provider>_api_key` fields on Settings below
#   - `PROVIDERS_KNOWN` in design/app.js (dashboard quick-add chips)
#   - `_PROVIDER_BY_LITELLM_KEY` in packages/litellm_adapter/catalog.py
#     (which decides the runtime provider id for catalog entries)
#
# xAI / DeepSeek were missing here pre-2026-05, leaving their catalog
# models silently un-routable: the catalog had grok-4 + deepseek-v3 etc,
# but Settings didn't read XAI_API_KEY / DEEPSEEK_API_KEY, and the
# dashboard had no chip for them. Operators couldn't configure without
# raw curl PUT (or hit the wrong provider — famously: "grok" PUT'd into
# "groq", which is a different company).
_PROVIDERS_FROM_ENV = (
    "openai",
    "anthropic",
    "google",
    "groq",
    "together",
    "fireworks",
    "xai",          # Grok 2/3/4 series. NOTE: NOT the same as `groq`.
    "deepseek",     # deepseek-chat / -reasoner / -v3 / -v3.2.
    "mistral",
    "cohere",
    "moonshot",     # Kimi. MOONSHOT_API_KEY.
    "qwen",         # Alibaba DashScope. DASHSCOPE_API_KEY (field alias below).
    "minimax",
    "zai",          # Z.ai GLM. ZAI_API_KEY.
    "openrouter",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Database ──────────────────────────────────────
    database_url: str = "sqlite+aiosqlite:///./orca.db"

    # ── Redis (optional) ──────────────────────────────
    redis_url: str | None = None

    # ── Server ────────────────────────────────────────
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "info"

    # ── Encryption ──
    # NOTE: credential_encryption_key is NOT auto-generated. If empty, the
    # app seals provider keys with a publicly-known dev key (with a loud
    # warning), and packages.db.guards refuses to boot once real
    # credentials are at stake. Generate one: `openssl rand -hex 32`.
    credential_encryption_key: str = ""
    # Prior CREDENTIAL_ENCRYPTION_KEY, used only during rotation. Startup
    # re-encrypts stored provider keys that still open with this value.
    # Leave empty (and unset the env var) after a successful migrate.
    credential_encryption_previous_key: str = ""
    api_key_pepper: str = ""
    # Explicit opt-out from the startup guard that refuses to run with the
    # publicly-known dev encryption key when real credentials are at stake.
    allow_insecure_dev_key: bool = False

    # ── Provider keys via env (alternative to UI-stored keys) ──
    # Keep in sync with `_PROVIDERS_FROM_ENV` above. Pydantic-settings reads
    # case-insensitively (config: `case_sensitive=False`), so XAI_API_KEY,
    # xai_api_key, etc all hit the same field.
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    google_api_key: str | None = None
    groq_api_key: str | None = None
    together_api_key: str | None = None
    fireworks_api_key: str | None = None
    xai_api_key: str | None = None
    deepseek_api_key: str | None = None
    mistral_api_key: str | None = None
    cohere_api_key: str | None = None
    moonshot_api_key: str | None = None
    # The provider id is "qwen" (what users recognise), but DashScope's own
    # docs and LiteLLM call the variable DASHSCOPE_API_KEY. Accept both.
    qwen_api_key: str | None = Field(
        default=None, validation_alias=AliasChoices("dashscope_api_key", "qwen_api_key"),
    )
    minimax_api_key: str | None = None
    zai_api_key: str | None = None
    openrouter_api_key: str | None = None

    # ── Hosted-as-upstream (standard fallback) ──
    # When configured (env or via dashboard), every catalog model gets an extra
    # deployment routed through hosted — so requests for a model the user has
    # no local key for still succeed. OrcaRouter offers free models to start;
    # the signup URL is surfaced in the Lite dashboard's OrcaRouter card.
    orcarouter_api_key: str | None = None
    orcarouter_base_url: str = "https://api.orcarouter.ai/v1"
    orcarouter_signup_url: str = "https://www.orcarouter.ai/register"
    # Where an account holder actually copies their sk-orca-* key — the
    # target of the dashboard's "Get your key" button. /register above is
    # only for users without an account yet (the token console bounces
    # them through sign-up/login on its own).
    orcarouter_token_url: str = "https://www.orcarouter.ai/console/token"
    # Where the desktop app sends people to see their OrcaRouter spend and to
    # add credit (the out-of-credit message names the billing page).
    orcarouter_console_url: str = "https://www.orcarouter.ai/console"
    orcarouter_billing_url: str = "https://www.orcarouter.ai/console/topup"
    # Source of truth for the "Models you can't reach" tile's curated
    # top list. Fetched lazily, cached in-process for ~1h, with a static
    # fallback if the remote is unreachable.
    orcarouter_models_url: str = "https://www.orcarouter.ai/models"


    # ── Desktop app (Orca app / `orca up`) ──
    # Mounts /v1/app/*, which reads and edits coding-agent config files in
    # the home directory of the user running the engine. Only `orca up` (and
    # the desktop app, which runs it) turns this on, and it binds the server
    # to 127.0.0.1. Never enable it on a shared or network-facing server.
    orca_desktop_mode: bool = False
    # Where the desktop engine keeps its database, secrets and agent backups.
    # Empty means ~/.orcarouter-lite.
    orca_home: str = ""
    # The URL agents are told to use. Empty means http://127.0.0.1:<port>.
    orca_public_base_url: str = ""
    # Per-launch secret `orca up` generates and also writes to engine.json
    # (0600). The app and CLI challenge /health/identity with it before they
    # send the app key, so another program squatting the port gets nothing.
    orca_instance_secret: str = ""

    # ── Quality scoring (Artificial Analysis) ──
    # API key from https://artificialanalysis.ai (free tier: 1000 req/day).
    # When set, model="auto" with strategy="quality" picks the model with
    # the highest Intelligence Index from AA's benchmark aggregator instead
    # of the most expensive (the legacy proxy that broke when Anthropic /
    # OpenAI started pricing newer flagships LOWER than older ones).
    # Empty string disables AA scoring; quality strategy degrades to the
    # cost-based fallback. Attribution to AA is displayed in the dashboard
    # whenever scores are in use, per their free-tier terms.
    artificial_analysis_api_key: str = ""
    artificial_analysis_models_url: str = (
        "https://artificialanalysis.ai/api/v2/data/llms/models"
    )

    # ── Router behavior (LiteLLM Router cooldown + cascade) ──
    # How long a deployment stays cooled-down after a failure. LiteLLM's
    # own default is 1 second (effectively no cooldown — a dead model
    # gets re-picked on the very next request).
    #
    # Our default is 60s — a developer-friendly middle ground:
    #   - long enough that a genuinely dead model isn't hammered every
    #     request while you debug
    #   - short enough that fixing your API key + waiting a minute beats
    #     restarting the process to clear in-memory cooldowns
    # Production deployments under sustained traffic should set this to
    # 600-3600 in `.env` to avoid burning quota on a known-dead model.
    # Tests should set 0 to disable cooldown entirely.
    router_cooldown_seconds: int = 60
    # Global default for failures-before-cooldown across all error types,
    # used by LiteLLM Router as the fallback when AllowedFailsPolicy returns
    # a falsy value. We set 0 so the policy's "fail fast on hard errors"
    # values (also 0) actually take effect — LiteLLM's internal
    # `allowed_fails = policy_value or router.allowed_fails` short-circuits
    # any 0 in the policy back to this default. Per-error-type leniency for
    # transients (429 / 5xx / timeouts) still applies via non-zero policy
    # values, set in client.py:_build_allowed_fails_policy().
    router_allowed_fails: int = 0
    # When True, LiteLLM filters deployments whose context window can't fit
    # the request before dispatching. Cheap pre-flight that prevents wasted
    # round-trips on prompts that would 422 anyway.
    router_pre_call_checks: bool = True
    # In-deployment retry count. The default applies to explicitly-pinned
    # model requests (where the user said "use this exact model, retry it").
    # The auto value is used when the request was model="auto" so cascade
    # to the next fallback candidate happens immediately instead of after
    # 2x in-deployment retries (which would add ~30-90s of perceived latency).
    router_num_retries_default: int = 2
    router_num_retries_auto: int = 0

    # ── Context compression (default off — opt-in) ─────────────────────
    # Global switch for prompt compression on /v1/chat/completions.
    # When disabled, requests pass through unchanged regardless of size.
    context_compression_enabled: bool = False
    # Auto-trigger threshold: trigger compression when prompt exceeds this
    # percentage of the model's usable context window (context_window -
    # reserve_headroom). Default 85% matches OmniRoute's autoTriggerTokens
    # heuristic. Set to 100 to disable auto-trigger and rely only on the
    # hard budget gate.
    context_compression_auto_trigger_threshold_pct: float = 85.0
    # Tokens always reserved as headroom below the model's context window.
    # Compression triggers at (window - headroom) * threshold_pct.
    context_compression_reserve_headroom_tokens: int = 1024
    # Per-stage toggles — all default on when compression is enabled.
    context_compression_stage_session_dedup: bool = True
    context_compression_stage_tool_output_compress: bool = True
    context_compression_stage_turn_condense: bool = True
    # Turn condensation preserves these.
    context_compression_preserve_system_prompt: bool = True
    context_compression_preserve_last_n_turns: int = 4
    # Tool output compression thresholds.
    context_compression_tool_output_max_chars: int = 2000
    context_compression_tool_output_min_chars: int = 50
    # Session deduplication parameters.
    context_compression_dedup_window_size: int = 10
    context_compression_dedup_min_repeats: int = 3

    # ── Hard context budget (default off) ─────────────────────────────
    # When enabled, requests exceeding the cap are either rejected or
    # compressed down to the cap. This is the knob for operators with a
    # fixed provider context limit (e.g. 256K).
    context_budget_enabled: bool = False
    context_budget_mode: str = "off"  # "off", "reject", "compress"
    context_budget_cap_tokens: int = 0  # 0 means no cap
    context_budget_action: str = "reject"  # "reject" or "compress"
    # Per-model context window overrides. A JSON object mapping a model id
    # (or its catalog spelling) to an integer context window in tokens, used
    # when the catalog's advertised window doesn't match the deployment
    # (e.g. a provider serving a 256K-capped variant). Empty by default.
    # Example: ORCA_CONTEXT_WINDOW_OVERRIDES='{"gpt-4o": 128000}'
    context_window_overrides: dict[str, int] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _desktop_ignores_env_orcarouter_key(self) -> Settings:
        # The desktop app connects OrcaRouter through Setup (stored, shown in
        # the panel, revocable there). An ORCAROUTER_API_KEY that happens to
        # be in the user's shell (SDK work, CI) must not silently make the
        # engine spend on that account before Setup.
        if self.orca_desktop_mode:
            self.orcarouter_api_key = None
        return self

    def env_provider_keys(self) -> dict[str, str]:
        """Return the configured ENV-sourced provider keys as {provider: key}."""
        out: dict[str, str] = {}
        for prov in _PROVIDERS_FROM_ENV:
            val = getattr(self, f"{prov}_api_key", None)
            if val:
                out[prov] = val
        return out


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
