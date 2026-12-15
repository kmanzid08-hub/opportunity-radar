"""Opt-in, budget-aware GroqCloud / NVIDIA NIM API backup.

Both endpoints use OpenAI-compatible chat completions and the application's
unchanged Pydantic schemas. No free API is silently enabled: account owners
must supply a separate key and enable each provider. No secret/prompt is logged.
"""
from __future__ import annotations

from collections import deque
from contextvars import ContextVar
from contextlib import contextmanager
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import ceil
from threading import Lock
import json
import logging
import os
import time
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError
from sqlalchemy import select, text

logger = logging.getLogger(__name__)
ResponseModel = TypeVar("ResponseModel", bound=BaseModel)
_minute_deferral: ContextVar[bool] = ContextVar("ai_minute_deferral", default=False)
_budget_denial: ContextVar[tuple[str, float] | None] = ContextVar("ai_budget_denial", default=None)


def _note_budget_denial(reason: str, wait_seconds: float = 0.0):
    _budget_denial.set((reason, wait_seconds))
    if reason in {"local_minute", "shared_minute"}:
        _minute_deferral.set(True)


@dataclass
class PrimaryQuotaPacer:
    """Bounded, per-scan wait allowance; never changes a provider quota."""

    deadline: float
    max_wait_seconds: float
    clock: Callable[[], float]
    sleep: Callable[[float], None]
    waited_seconds: float = 0.0
    pauses: int = 0
    recovered: int = 0

    def wait_until(self, ready_at: float, provider: str, reason: str) -> bool:
        delay = max(0.0, ready_at - self.clock())
        # Leave time for another bounded provider request. Only preflight
        # minute-window denials are eligible for a pacing wait.
        if (self.clock() + delay + 45 > self.deadline
                or self.waited_seconds + delay > self.max_wait_seconds):
            logger.info("AI quota pacing stopped provider=%s reason=scan_wait_budget", provider)
            return False
        if delay:
            logger.info("AI quota pacing provider=%s reason=%s wait_seconds=%.1f", provider, reason, delay)
            self.sleep(delay)
            self.waited_seconds += delay
            self.pauses += 1
        return True


_primary_pacer: ContextVar[PrimaryQuotaPacer | None] = ContextVar("ai_primary_pacer", default=None)


@contextmanager
def pace_primary_requests(*, deadline, max_wait_seconds=300, clock=None, sleep=None):
    """Enable pacing only during a background primary queue drain."""
    pacer = PrimaryQuotaPacer(deadline, max_wait_seconds,
                             clock or time.monotonic, sleep or time.sleep)
    token = _primary_pacer.set(pacer)
    try:
        yield pacer
    finally:
        _primary_pacer.reset(token)


def primary_pacing_enabled():
    return _primary_pacer.get() is not None


_secondary_work: ContextVar[bool] = ContextVar("ai_secondary_work", default=False)


def secondary_work_enabled():
    return _secondary_work.get() or os.getenv("AI_SECONDARY_BUDGET", "").strip().lower() in {"true", "1", "yes", "on"}


@contextmanager
def secondary_work():
    """Mark recovery/audit work without affecting concurrent primary requests."""
    token = _secondary_work.set(True)
    try:
        yield
    finally:
        _secondary_work.reset(token)


def reset_minute_deferral():
    _minute_deferral.set(False)


def minute_deferral_seen():
    return _minute_deferral.get()

# Conservative defaults below the published Groq Free caps (30 RPM,
# 8k TPM, 1k RPD, 200k TPD for GPT-OSS 120B as of Nov 2026).
# NVIDIA values are SAFETY SETTINGS, not a claim about an account's quota.
PROVIDERS = {
    "groq": {
        "base_url": "https://api.groq.com/openai/v1",
        "model": "openai/gpt-oss-120b",
        "rpm": 25, "tpm": 7000, "rpd": 900, "tpd": 180000,
    },
    "nvidia": {
        "base_url": "https://integrate.api.nvidia.com/v1",
        "model": "nvidia/nemotron-3.5-lightning-30b-a3b",
        "rpm": 32, "tpm": 40000, "rpd": 3000, "tpd": 3000000,
    },
}


class FreeAPIError(RuntimeError):
    """Safe error indicating no usable, schema-valid free backup response."""

    def __init__(self, message, *, retry_reason=None):
        super().__init__(message)
        self.retry_reason = retry_reason


def exhaustion_reason(reasons):
    """Identify a retryable route without confusing an outage with a quota."""
    for reason in ("quota_minute", "structured_output", "provider_unavailable",
                   "quota_daily", "request_oversize"):
        if reason in reasons:
            return reason
    return "classification_unavailable"


def reservation_retry_reason(reason):
    if reason in {"local_minute", "shared_minute"}:
        return "quota_minute"
    if reason in {"local_daily", "shared_daily", "secondary_daily"}:
        return "quota_daily"
    if reason == "request_too_large":
        return "request_oversize"
    return "provider_unavailable"


class FreeAPIBudgetDeferred(FreeAPIError):
    """A reservation was denied before any provider request was sent."""

    def __init__(self, message, *, reason, wait_seconds=0.0):
        super().__init__(message, retry_reason=reservation_retry_reason(reason))
        self.reason = reason
        self.wait_seconds = wait_seconds


def _budget_error(message, fallback):
    reason, wait = _budget_denial.get() or (fallback, 0.0)
    return FreeAPIBudgetDeferred(message, reason=reason, wait_seconds=wait)


def _enabled(prefix: str, environ: Mapping[str, str] | None = None) -> bool:
    source = os.environ if environ is None else environ
    return (
        source.get(f"{prefix.upper()}_FALLBACK_ENABLED", "").strip().lower()
        in {"true", "1", "yes", "on"}
        and bool(source.get(f"{prefix.upper()}_API_KEY", "").strip())
    )


def any_enabled(environ: Mapping[str, str] | None = None) -> bool:
    return any(_enabled(provider, environ) for provider in PROVIDERS)


def _setting(source: Mapping[str, str], name: str, fallback: int) -> int:
    try:
        value = int(source.get(name, "") or fallback)
    except (ValueError, TypeError):
        return fallback
    return min(10000000, max(1, value))


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    model: str
    base_url: str
    api_key: str
    rpm: int
    tpm: int
    rpd: int
    tpd: int


def enabled_configs(environ: Mapping[str, str] | None = None) -> list[ProviderConfig]:
    source = os.environ if environ is None else environ
    configs = []
    for name, default in PROVIDERS.items():
        if not _enabled(name, source):
            continue
        prefix = name.upper()
        model = source.get(f"{prefix}_FALLBACK_MODEL", "").strip() or str(default["model"])
        # Older NVIDIA model choices have returned HTTP 410 in production.
        # Ignore stale overrides rather than repeatedly retrying retired endpoints.
        if name == "nvidia" and model in {"openai/gpt-oss-20b", "meta/muse-glimmer-30b", "meta/llama-3.3-70b-instruct"}:
            logger.warning("Deprecated NVIDIA model override ignored; using supported default")
            model = str(default["model"])
        configs.append(ProviderConfig(
            name=name,
            model=model,
            base_url=str(default["base_url"]),  # fixed allowlist, never user-provided
            api_key=source[f"{prefix}_API_KEY"].strip(),
            rpm=_setting(source, f"{prefix}_FALLBACK_RPM", int(default["rpm"])),
            tpm=_setting(source, f"{prefix}_FALLBACK_TPM", int(default["tpm"])),
            rpd=_setting(source, f"{prefix}_FALLBACK_RPD", int(default["rpd"])),
            tpd=_setting(source, f"{prefix}_FALLBACK_TPD", int(default["tpd"])),
        ))
    return configs


class RequestBudget:
    """Fail closed instead of making API requests that exceed a free allowance.

    Reservations are conservative: input and maximum output tokens are counted
    up front. Real provider usage is logged separately after success.
    """

    def __init__(self, config: ProviderConfig, clock: Callable[[], float] | None = None):
        self.config = config
        self.clock = clock or time.monotonic
        self._lock = Lock()
        self._last_minute: deque[tuple[float, int]] = deque()
        self._last_day: deque[tuple[float, int]] = deque()
        self._disabled_until = 0.0
        self._timeout_streak = 0

    def reserve(self, estimated_tokens: int) -> bool:
        with self._lock:
            now = self.clock()
            if now < self._disabled_until:
                _note_budget_denial("local_outage")
                return False
            while self._last_minute and now - self._last_minute[0][0] >= 60:
                self._last_minute.popleft()
            while self._last_day and now - self._last_day[0][0] >= 86400:
                self._last_day.popleft()
            if estimated_tokens > min(self.config.tpm, self.config.tpd):
                _note_budget_denial("request_too_large")
                return False
            if (len(self._last_day) >= self.config.rpd
                or sum(t for _, t in self._last_day) + estimated_tokens > self.config.tpd):
                _note_budget_denial("local_daily")
                return False
            count = len(self._last_minute)
            tokens = sum(t for _, t in self._last_minute)
            if count >= self.config.rpm or tokens + estimated_tokens > self.config.tpm:
                # The oldest reservations expire individually in a rolling window.
                # Wait only until BOTH the requested tokens and one request fit.
                for stamp, reserved in self._last_minute:
                    count -= 1
                    tokens -= reserved
                    if count < self.config.rpm and tokens + estimated_tokens <= self.config.tpm:
                        _note_budget_denial("local_minute", max(0.0, stamp + 60 - now) + 0.5)
                        break
                return False
            item = (now, estimated_tokens)
            self._last_minute.append(item)
            self._last_day.append(item)
            return True

    def refund_unsent(self, estimated_tokens: int) -> None:
        """Release a local reservation if the shared quota refused the call.

        No external request was made. Avoid artificially exhausting the local
        minute/day counters because another process consumed central capacity.
        """
        with self._lock:
            matching = next(
                (item for item in reversed(self._last_minute)
                 if item[1] == estimated_tokens), None
            )
            if matching is not None:
                self._last_minute.remove(matching)
                try:
                    self._last_day.remove(matching)
                except ValueError:
                    pass

    def pause(self, seconds: float) -> None:
        with self._lock:
            self._disabled_until = max(self._disabled_until, self.clock() + seconds)

    def record_timeout(self) -> bool:
        """Open a temporary circuit after repeated network timeouts."""
        with self._lock:
            self._timeout_streak += 1
            if self._timeout_streak >= 2:
                self._disabled_until = max(self._disabled_until, self.clock() + 900)
                return True
            return False

    def record_success(self) -> None:
        with self._lock:
            self._timeout_streak = 0


_budgets: dict[str, RequestBudget] = {}
_budgets_lock = Lock()
_route_lock = Lock()
_route_sequence = 0


def _ordered_configs(configs: list[ProviderConfig]) -> list[ProviderConfig]:
    """Rotate the first-choice provider on each request across both quotas."""
    global _route_sequence
    if len(configs) < 2:
        return configs
    with _route_lock:
        start = _route_sequence % len(configs)
        _route_sequence += 1
    return configs[start:] + configs[:start]


def _shared_budget_enabled() -> bool:
    """PostgreSQL shared counters survive GitHub Actions process restarts."""
    value = os.getenv("AI_SHARED_PROVIDER_BUDGETS", "auto").strip().lower()
    if value in {"0", "false", "no", "off"}:
        return False
    if value in {"1", "true", "yes", "on"}:
        return True
    from app.database import DATABASE_URL
    return DATABASE_URL.startswith(("postgresql", "postgres:"))


def _outage_key(config: ProviderConfig) -> str:
    # Key by provider AND model: replacing a retired model must recover
    # immediately without waiting for an older model's circuit to expire.
    return f"ai-provider-outage:{config.name}:{config.model}"


def _record_permanent_model_failure(config: ProviderConfig, seconds: int) -> None:
    """Persist unsupported-model failures across hourly GitHub Actions jobs."""
    if not _shared_budget_enabled():
        return
    from app.beta_models import BetaUsage
    from app.database import SessionLocal

    try:
        with SessionLocal() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:lock_name))"),
                    {"lock_name": _outage_key(config)},
                )
            row = db.get(BetaUsage, _outage_key(config))
            expiry = datetime.now(timezone.utc) + timedelta(seconds=seconds)
            if row is None:
                db.add(BetaUsage(key=_outage_key(config), count=1, expires_at=expiry))
            else:
                row.count += 1
                row.expires_at = expiry
            db.commit()
    except Exception as exc:
        # Local circuit still blocks retries even if shared DB is unavailable.
        logger.warning(
            "Could not persist retired model quarantine provider=%s error_type=%s",
            config.name, type(exc).__name__,
        )


def _reserve_shared_budget(config: ProviderConfig, estimate: int) -> bool:
    """Atomically enforce minute AND daily limits across app + GitHub jobs.

    Reuse the existing beta_usage quota table. PostgreSQL advisory lock protects
    all four counters for this provider within one short DB transaction.
    No schema migration, no secret or prompt persistence.
    """
    if not _shared_budget_enabled():
        return True
    from app.beta_models import BetaUsage
    from app.database import SessionLocal

    now = datetime.now(timezone.utc)
    minute_start = now.replace(second=0, microsecond=0)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    minute = minute_start.strftime("%Y%m%d%H%M")
    day = day_start.strftime("%Y%m%d")
    prefix = f"ai-provider-budget:{config.name}:"
    requirements = [
        (f"{prefix}m:{minute}:r", 1, config.rpm, minute_start + timedelta(minutes=3)),
        (f"{prefix}m:{minute}:t", estimate, config.tpm, minute_start + timedelta(minutes=3)),
        (f"{prefix}d:{day}:r", 1, config.rpd, day_start + timedelta(days=3)),
        (f"{prefix}d:{day}:t", estimate, config.tpd, day_start + timedelta(days=3)),
    ]
    if secondary_work_enabled():
        # Across ALL secondary jobs, cap combined reserved daily tokens and
        # requests at one quarter of the existing provider allowance. The
        # original total and minute counters are still enforced atomically.
        requirements.extend([
            (f"{prefix}s:{day}:r", 1, config.rpd // 4, day_start + timedelta(days=3)),
            (f"{prefix}s:{day}:t", estimate, config.tpd // 4, day_start + timedelta(days=3)),
        ])
    keys = [item[0] for item in requirements]
    try:
        with SessionLocal() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:lock_name))"),
                    {"lock_name": prefix},
                )
            outage = db.get(BetaUsage, _outage_key(config))
            if outage is not None:
                expiry = outage.expires_at
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                if expiry > now:
                    _note_budget_denial("shared_outage")
                    return False
            present = {
                row.key: row
                for row in db.scalars(select(BetaUsage).where(BetaUsage.key.in_(keys)))
            }
            blocked = [
                key for key, amount, ceiling, _ in requirements
                if (present[key].count if key in present else 0) + amount > ceiling
            ]
            if blocked:
                if any(key.startswith(f"{prefix}s:") for key in blocked):
                    logger.info("Secondary daily AI allowance exhausted provider=%s", config.name)
                    _note_budget_denial("secondary_daily")
                elif any(key.startswith(f"{prefix}d:") for key in blocked):
                    _note_budget_denial("shared_daily")
                elif all(key.startswith(f"{prefix}m:") for key in blocked):
                    _note_budget_denial("shared_minute", (minute_start + timedelta(minutes=1) - now).total_seconds() + 0.5)
                return False
            for key, amount, _ceiling, expiry in requirements:
                row = present.get(key)
                if row is None:
                    db.add(BetaUsage(key=key, count=amount, expires_at=expiry))
                else:
                    row.count += amount
            db.commit()
        return True
    except Exception as exc:
        # Do not make an unmetered free-tier call when central quota storage
        # is unavailable. The caller may use a different verified provider.
        _note_budget_denial("shared_storage")
        logger.warning(
            "Shared AI provider budget unavailable provider=%s type=%s",
            config.name, type(exc).__name__,
        )
        return False


def _get_budget(config: ProviderConfig) -> RequestBudget:
    # Config may change in tests / reconfiguration without leaking old counters.
    key = config.name
    with _budgets_lock:
        budget = _budgets.get(key)
        if budget is None or budget.config != config:
            budget = RequestBudget(config)
            _budgets[key] = budget
        return budget


def _reserve_usage(prompt: str, system: str, schema_text: str, max_tokens: int) -> int:
    # Intentionally cautious: ~3 characters/token, including instructions,
    # structured response schema and all available completion tokens.
    return ceil((len(prompt) + len(system) + len(schema_text)) / 3) + max_tokens


def _compact_schema(schema: type[BaseModel]) -> dict[str, Any]:
    """Remove descriptive JSON Schema annotations, not validation constraints.

    Property names, enum values, required fields, references, descriptions and
    additionalProperties remain unchanged. Defaults are applied by Pydantic.
    """
    def visit(node):
        if not isinstance(node, dict):
            return node
        result = {}
        for key, value in node.items():
            if key in {"title", "default", "examples", "$comment"}:
                continue
            if key in {"properties", "$defs", "patternProperties"} and isinstance(value, dict):
                result[key] = {name: visit(child) for name, child in value.items()}
            elif key in {"items", "additionalProperties", "not", "if", "then", "else", "contains", "propertyNames"} and isinstance(value, dict):
                result[key] = visit(value)
            elif key in {"anyOf", "oneOf", "allOf", "prefixItems"} and isinstance(value, list):
                result[key] = [visit(child) for child in value]
            else:
                result[key] = value
        return result
    return visit(schema.model_json_schema())


def _schema_response_format(schema: type[BaseModel]) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": schema.__name__,
            "strict": False,
            "schema": _compact_schema(schema),
        },
    }


def _instance_contract(schema):
    """A compact field/type contract, not a schema object for the model to echo.

    Pydantic still validates the full original contract, including every enum
    and the nested evidence rules. No arbitrary fields are silently ignored.
    """
    root = schema.model_json_schema()
    defs = root.get("$defs", {})

    def describe(node):
        if "$ref" in node:
            return describe(defs[node["$ref"].rsplit("/", 1)[-1]])
        if "enum" in node:
            return "|".join(str(item) for item in node["enum"])
        if "anyOf" in node:
            return " or ".join(describe(item) for item in node["anyOf"])
        if node.get("type") == "array":
            return "list of " + describe(node.get("items", {}))
        if "properties" in node:
            return "object(" + fields(node) + ")"
        kind = node.get("type", "value")
        if node.get("format") == "date":
            return "YYYY-MM-DD"
        if "minimum" in node and "maximum" in node:
            return f"{kind} {node['minimum']}..{node['maximum']}"
        return kind

    def fields(node):
        required = set(node.get("required", []))
        return "; ".join(
            f"{key}{' (required)' if key in required else ''}: {describe(value)}"
            for key, value in node.get("properties", {}).items()
        )

    return (
        "Return exactly one JSON data object. These are the allowed keys and value types. "
        "Only keys marked required must be present; omit unknown optional fields. "
        "No schema definitions, wrappers, or extra keys. "
        "Put eligibility_countries and all qualifications at the TOP LEVEL, "
        "not inside bidder_eligibility. Applicant evidence must be verbatim.\n"
        + fields(root)
    )


def _completion_budget(config, response_schema, prompt, system, schema_text):
    if response_schema is None:
        return 1200
    if response_schema.__name__ == "NoticeSectionSelection":
        # Integer source addresses are much smaller than reproduced quotations.
        return 400
    if response_schema.__name__ == "NoticeSectionEvidence":
        # Short verbatim quote extraction has a smaller output contract than
        # a full opportunity. A truncated answer is still rejected below.
        return 1800 if config.name == "nvidia" else 1500
    maximum = 3000 if config.name == "nvidia" else 2000
    if config.name == "groq" and response_schema.__name__ == "OpportunityAnalysis":
        # When the exact input nearly fits, reserve a smaller output
        # allowance instead of rejecting it automatically. Never below 1500.
        # This neither trims evidence nor increases provider limits.
        available = min(config.tpm, config.tpd) - _reserve_usage(prompt, system, schema_text, 0)
        if 1500 <= available < maximum:
            return available
    return maximum


def _groq_contract_note(config, response_schema):
    if config.name == "groq" and response_schema is not None and response_schema.__name__ == "OpportunityAnalysis":
        return ("\nUse exactly the keys defined by the response schema. "
                "No aliases, wrappers, extra fields, or schema metadata. "
                "Put eligibility_countries and document/qualification requirements at the top level.")
    return ""


def _request_plan(config, prompt, system_instruction, response_schema):
    system_instruction += _groq_contract_note(config, response_schema)
    schema_text = (
        json.dumps(_compact_schema(response_schema), ensure_ascii=False, separators=(",", ":"))
        if response_schema is not None else ""
    )
    compact_instance = (
        config.name == "nvidia" and response_schema is not None
        and response_schema.__name__ == "OpportunityAnalysis"
    )
    if compact_instance:
        schema_text = _instance_contract(response_schema)
    # A moderately larger NVIDIA allowance avoids truncating detailed tenders.
    # Groq remains conservative to respect the smaller free-tier TPM budget.
    completion_allowance = _completion_budget(config, response_schema, prompt, system_instruction, schema_text)
    estimated_tokens = _reserve_usage(
        prompt, system_instruction, schema_text, completion_allowance
    )
    return schema_text, compact_instance, completion_allowance, estimated_tokens


def _structured_route(configs, prompt, system_instruction, response_schema):
    """Send small public requests to the smaller provider and large ones
    to the provider with headroom. No provider limits or privacy gates change.

    Reorder only; the second provider still gets a chance after failure.
    Keep the original rotation for other schemas and mid-sized requests.
    """
    ordered = _ordered_configs(configs)
    if response_schema.__name__ not in {"OpportunityAnalysis", "NoticeSectionEvidence", "NoticeSectionSelection"}:
        return ordered
    plans = {c.name: _request_plan(c, prompt, system_instruction, response_schema)[3] for c in ordered}
    def preference(c):
        estimate = plans[c.name]
        fits = estimate <= min(c.tpm, c.tpd)
        # Leave the small-token provider available for compact extractions
        # instead of spending most of a minute window on one long request.
        if c.name == "groq":
            efficient = estimate <= min(c.tpm, c.tpd) * 0.65
            priority = 0 if efficient else 2
        else:
            priority = 1
        return (not fits, priority)
    return sorted(ordered, key=preference)


def _attempt(
    config: ProviderConfig,
    *,
    prompt: str,
    system_instruction: str,
    response_schema: type[ResponseModel] | None,
    before_attempt: Callable[[], None] | None,
) -> ResponseModel | str:
    schema_text, compact_instance, completion_allowance, estimated_tokens = _request_plan(
        config, prompt, system_instruction, response_schema)
    budget = _get_budget(config)
    _budget_denial.set(None)
    if estimated_tokens > config.tpm or estimated_tokens > config.tpd:
        logger.info("AI provider deferred provider=%s reason=request_too_large estimated_tokens=%s", config.name, estimated_tokens)
        raise FreeAPIBudgetDeferred(f"{config.name} request exceeds provider budget", reason="request_too_large")
    if not budget.reserve(estimated_tokens):
        error = _budget_error(f"{config.name} local provider budget unavailable", "local_unknown")
        logger.info("AI provider deferred provider=%s reason=%s estimated_tokens=%s", config.name, error.reason, estimated_tokens)
        raise error
    _budget_denial.set(None)
    if not _reserve_shared_budget(config, estimated_tokens):
        budget.refund_unsent(estimated_tokens)
        error = _budget_error(f"{config.name} shared provider budget unavailable", "shared_unknown")
        logger.info("AI provider deferred provider=%s reason=%s estimated_tokens=%s", config.name, error.reason, estimated_tokens)
        raise error

    # Shared user/workspace interactive AI limits still apply, and are charged
    # only for calls actually sent to the external API.
    from app.beta_security import reserve_ai_attempt
    reserve_ai_attempt()
    if before_attempt is not None:
        before_attempt()

    try:
        from openai import OpenAI
        client = OpenAI(
            api_key=config.api_key,
            base_url=config.base_url,
            timeout=float(_setting(os.environ, f"{config.name.upper()}_TIMEOUT_SECONDS", 35 if config.name == "nvidia" else 45)),
            max_retries=0,
        )
        args: dict[str, Any] = {
            "model": config.model,
            "messages": [
                {"role": "system", "content": system_instruction + _groq_contract_note(config, response_schema)},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": completion_allowance,
            "stream": False,
        }
        if response_schema is not None:
            if config.name == "nvidia" and config.model == "nvidia/nemotron-3.5-lightning-30b-a3b":
                # NVIDIA documents disabling reasoning for JSON responses:
                # reasoning otherwise consumes max_tokens before final content.
                # This is model-specific; do not forward this parameter to Groq.
                args["extra_body"] = {
                    "chat_template_kwargs": {"enable_thinking": False}
                }
                args["response_format"] = {"type": "json_object"}
            if config.name == "groq":
                # The supported GPT-OSS 120B model offers best-effort JSON
                # schema mode. Strict mode is unsuitable for optional fields.
                args["response_format"] = _schema_response_format(response_schema)
            else:
                # Demand JSON that satisfies our unchanged Pydantic schema.
                # JSON mode constrains syntax, not the legal evidence checks.
                args["messages"][0]["content"] += (
                    "\n" + schema_text if compact_instance else
                    "\nReturn ONLY a valid JSON object, without code fences, "
                    "analysis, commentary, schema metadata, or extra fields. Follow this JSON schema:\n"
                    + schema_text
                )
                
        response = client.chat.completions.create(**args)
        usage = getattr(response, "usage", None)
        if not response.choices:
            logger.warning("AI response rejected provider=%s reason=no_choices", config.name)
            raise FreeAPIError("No provider choices.", retry_reason="structured_output")
        choice = response.choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        body = getattr(choice.message, "content", None)
        logger.info(
            "AI provider response provider=%s finish_reason=%s content_present=%s "
            "input_tokens=%s output_tokens=%s",
            config.name, finish_reason or "unknown",
            isinstance(body, str) and bool(body.strip()),
            getattr(usage, "prompt_tokens", "unknown"),
            getattr(usage, "completion_tokens", "unknown"),
        )
        if finish_reason == "length":
            logger.warning("AI response rejected provider=%s reason=truncated", config.name)
            raise FreeAPIError("Truncated provider response.", retry_reason="structured_output")
        if not isinstance(body, str) or not body.strip():
            logger.warning("AI response rejected provider=%s reason=empty_content", config.name)
            raise FreeAPIError("Empty provider response.", retry_reason="structured_output")
        if response_schema is not None:
            cleaned = body.strip()
            # Some OpenAI-compatible endpoints wrap otherwise valid JSON in a fence.
            if cleaned.startswith("```") and cleaned.endswith("```"):
                cleaned = cleaned.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
            try:
                if response_schema.__name__ == "OpportunityAnalysis":
                    from app.intelligence.claim_normalization import normalize_opportunity_claims
                    result = response_schema.model_validate(
                        normalize_opportunity_claims(json.loads(cleaned), response_schema.__name__)
                    )
                else:
                    result = response_schema.model_validate_json(cleaned)
            except json.JSONDecodeError:
                logger.warning("AI response rejected provider=%s reason=invalid_json", config.name)
                raise FreeAPIError("Invalid structured provider response.", retry_reason="structured_output") from None
            except ValidationError as exc:
                from app.intelligence.downstream_diagnostics import validation_details
                details = validation_details(exc, response_schema)
                # Counts and allowlisted shapes only; never log extra key names or values.
                extra_paths = [item["field"] for item in details if item["error"] == "extra_forbidden"]
                if extra_paths:
                    logger.info("Structured extras provider=%s schema=%s root_count=%s nested_count=%s",
                                config.name, response_schema.__name__,
                                sum(path == "<unknown>" for path in extra_paths),
                                sum(path != "<unknown>" for path in extra_paths))
                # Never log response content or proprietary input.
                logger.warning(
                    "AI response rejected provider=%s reason=schema_validation "
                    "fields=%s error_codes=%s",
                    config.name,
                    ",".join(item["field"] for item in details[:5]),
                    ",".join(item["error"] for item in details[:5]),
                )
                raise FreeAPIError("Invalid structured provider response.", retry_reason="structured_output") from None
        else:
            result = body.strip()
        usage = getattr(response, "usage", None)
        logger.info(
            "Community API usage provider=%s stage=%s input_tokens=%s "
            "output_tokens=%s total_tokens=%s",
            config.name,
            response_schema.__name__ if response_schema is not None else "TEXT",
            getattr(usage, "prompt_tokens", "unknown"),
            getattr(usage, "completion_tokens", "unknown"),
            getattr(usage, "total_tokens", "unknown"),
        )
        budget.record_success()
        return result
    except FreeAPIError:
        raise
    except Exception as exc:
        kind = type(exc).__name__
        status = getattr(exc, "status_code", None)
        # Back off rate-limited / unavailable free APIs, without repeated calls.
        if status == 429 or kind == "RateLimitError":
            budget.pause(900)
        elif status in {401, 403}:
            budget.pause(3600)
        elif status in {404, 410}:
            # Unsupported/retired model: retrying every notice and every
            # hourly job cannot help. Quarantine this exact model for 24 h.
            budget.pause(86_400)
            _record_permanent_model_failure(config, 86_400)
        elif status in {502, 503, 504}:
            budget.pause(300)
        elif "Timeout" in kind or isinstance(exc, TimeoutError):
            if budget.record_timeout():
                _record_permanent_model_failure(config, 900)
        logger.warning(
            "Community API unavailable provider=%s error_type=%s status=%s",
            config.name, kind, status if isinstance(status, int) else "unknown",
        )
        raise FreeAPIError(f"{config.name} did not produce a valid response", retry_reason="provider_unavailable") from None


def is_public_schema(response_schema):
    if response_schema.__name__ in {"SourceAnalysis", "OpportunityAnalysis"}:
        return True
    if response_schema.__name__ in {"NoticeSectionEvidence", "NoticeSectionSelection"}:
        from app.intelligence.notice_sections import enabled
        return enabled()
    return False


def generate_structured(
    prompt: str, response_schema: type[ResponseModel], *,
    system_instruction: str | None = None,
    before_attempt: Callable[[], None] | None = None,
) -> ResponseModel:
    if not prompt.strip():
        raise ValueError("Fallback prompt must not be blank.")
    # Public-source classification is the default allowed use. CompanyMatch,
    # TriageResult, and readiness prompts include proprietary workspace
    # capabilities, personnel or bid information; never send those to free
    # evaluation services without a second explicit privacy decision.
    if not is_public_schema(response_schema) and (
        os.getenv("COMMUNITY_API_ALLOW_COMPANY_DATA", "").strip().lower()
        not in {"true", "1", "yes", "on"}
    ):
        raise FreeAPIError(
            "Free evaluation APIs are disabled for company-private workflows."
        )
    instruction = system_instruction or "Extract only supported facts."
    configs = _structured_route(enabled_configs(), prompt, instruction, response_schema)
    pacer = _primary_pacer.get()
    if secondary_work_enabled() or not is_public_schema(response_schema):
        pacer = None
    pending = []
    reasons = []
    # Try every configured provider once without waiting. Only requests
    # denied before transmission on a minute window are eligible for a retry.
    def attempt(config):
        return _attempt(config, prompt=prompt, response_schema=response_schema,
                        system_instruction=instruction, before_attempt=before_attempt)

    def defer(config, error, retries):
        reasons.append(error.retry_reason)
        if (pacer is not None and error.reason in {"local_minute", "shared_minute"}
                and 0 < error.wait_seconds <= 61 and retries < 3):
            pending.append((pacer.clock() + error.wait_seconds, config, error.reason, retries))

    for config in configs:
        try:
            result = attempt(config)
            if isinstance(result, response_schema):
                return result
        except FreeAPIBudgetDeferred as exc:
            defer(config, exc, 0)
        except FreeAPIError as exc:
            reasons.append(exc.retry_reason or "provider_unavailable")
            continue
    while pending:
        pending.sort(key=lambda item: item[0])
        ready_at, config, reason, retries = pending.pop(0)
        if not pacer.wait_until(ready_at, config.name, reason):
            break
        try:
            result = attempt(config)
            if isinstance(result, response_schema):
                pacer.recovered += 1
                logger.info("AI quota pacing recovered provider=%s stage=%s", config.name, response_schema.__name__)
                return result
        except FreeAPIBudgetDeferred as exc:
            defer(config, exc, retries + 1)
        except FreeAPIError as exc:
            reasons.append(exc.retry_reason or "provider_unavailable")
            continue
    logger.warning("All enabled community providers exhausted; classification will be retried on a later run")
    raise FreeAPIError("No enabled community API could produce a validated result.", retry_reason=exhaustion_reason(reasons))


def generate_text(prompt: str, *, system_instruction: str | None = None) -> str:
    if not prompt.strip():
        raise ValueError("Fallback prompt must not be blank.")
    # Generic text requests have no schema identifying whether their
    # content is public. Fail closed to protect company and user data.
    if os.getenv("COMMUNITY_API_ALLOW_COMPANY_DATA", "").strip().lower() not in {
        "true", "1", "yes", "on",
    }:
        raise FreeAPIError(
            "Free evaluation APIs are disabled for unspecified/private text."
        )
    for config in _ordered_configs(enabled_configs()):
        try:
            result = _attempt(
                config, prompt=prompt, response_schema=None,
                system_instruction=system_instruction or "Answer using supplied evidence.",
                before_attempt=None,
            )
            if isinstance(result, str):
                return result
        except FreeAPIError:
            continue
    raise FreeAPIError("No enabled community API could generate text.")
