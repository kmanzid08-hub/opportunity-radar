from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from contextvars import ContextVar
import logging
import os
import random
import time
from typing import Any, TypeVar

from google import genai
from google.genai import types
from pydantic import BaseModel, ValidationError

from app.intelligence.gemini_diagnostics import (
    GeminiDiagnostic,
    classify_gemini_error,
    safe_model_name,
)
from app.intelligence.gemini_schema import sanitize_gemini_schema
from app.intelligence.gemini_circuit import BACKUP_CATEGORIES, PROVIDER_CIRCUIT


logger = logging.getLogger(__name__)


DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_TIMEOUT_SECONDS = 60.0
_matching_model_preference = ContextVar("matching_model_preference", default=None)
# Only known, explicitly configured Gemini Flash variants; no new provider.
MATCH_RETRY_MODELS = frozenset({"gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash"})

StructuredResponse = TypeVar(
    "StructuredResponse",
    bound=BaseModel,
)
ClientFactory = Callable[..., Any]


class GeminiError(RuntimeError):
    """Base error raised by the Opportunity Radar Gemini boundary."""

    def __init__(self, message: str, *, diagnostic: GeminiDiagnostic | None = None, retry_reason: str | None = None):
        super().__init__(message)
        self.diagnostic = diagnostic
        self.retry_reason = retry_reason


class GeminiConfigurationError(GeminiError):
    """Raised when Gemini is invoked without valid configuration."""


class GeminiAPIError(GeminiError):
    """Raised when the Gemini SDK cannot complete a generation request."""


class GeminiResponseError(GeminiError):
    """Raised when Gemini returns missing or invalid structured output."""

    def __init__(
        self,
        message: str,
        *,
        diagnostic: GeminiDiagnostic | None = None,
        validation_details: list[dict[str, str]] | None = None,
        retry_reason: str | None = None,
    ):
        super().__init__(message, diagnostic=diagnostic, retry_reason=retry_reason)
        self.validation_details = validation_details or []


class GeminiRequestBudgetError(GeminiAPIError):
    """Local request budget refusal, not a provider outage."""


@dataclass(frozen=True, slots=True)
class GeminiConfig:
    api_key: str | None = field(default=None, repr=False)
    model: str = DEFAULT_GEMINI_MODEL
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)


def load_gemini_config(
    environ: Mapping[str, str] | None = None,
) -> GeminiConfig:
    """Load Gemini configuration without constructing an SDK client."""
    source = os.environ if environ is None else environ
    api_key = source.get("GEMINI_API_KEY", "").strip() or None
    model = (
        source.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    )
    return GeminiConfig(api_key=api_key, model=model)


class GeminiClient:
    """Lazy, testable wrapper around Google's official Gemini SDK."""

    def __init__(
        self,
        config: GeminiConfig,
        *,
        client_factory: ClientFactory | None = None,
        max_attempts: int = 3,
        sleep: Callable[[float], None] | None = None,
        jitter: Callable[[], float] | None = None,
    ) -> None:
        if type(max_attempts) is not int or not 1 <= max_attempts <= 3:
            raise ValueError("Gemini max_attempts must be between 1 and 3")
        self.config = config
        self._client_factory = client_factory or genai.Client
        self._client: Any | None = None
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._jitter = jitter

    @property
    def max_attempts(self) -> int:
        return self._max_attempts

    @staticmethod
    def _stage(operation: str) -> str:
        return {
            "source analysis": "SOURCE",
            "opportunity analysis": "OPPORTUNITY",
            "matching": "MATCH",
            "triage": "TRIAGE",
            "readiness": "READINESS",
            "requirement extraction": "READINESS",
            "connection diagnostic": "DIAGNOSTIC",
        }.get(operation, "GENERATION")

    def _log_attempt_failure(
        self, diagnostic: GeminiDiagnostic, operation: str, attempt: int, retrying: bool, model: str | None = None
    ) -> None:
        logger.warning(
            "Gemini %s attempt %s/%s failed category=%s http_status=%s model=%s retryable=%s retrying=%s",
            self._stage(operation),
            attempt,
            self.max_attempts,
            diagnostic.category,
            diagnostic.http_status if diagnostic.http_status is not None else "unknown",
            safe_model_name(model or self.config.model, self.config.api_key),
            str(diagnostic.retryable).lower(),
            str(retrying).lower(),
        )

    def _log_failure(self, diagnostic: GeminiDiagnostic, operation: str) -> None:
        logger.warning(
            "Gemini %s failed category=%s http_status=%s model=%s retryable=%s",
            operation,
            diagnostic.category,
            diagnostic.http_status if diagnostic.http_status is not None else "unknown",
            safe_model_name(self.config.model, self.config.api_key),
            str(diagnostic.retryable).lower(),
        )

    @classmethod
    def from_environment(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        client_factory: ClientFactory | None = None,
        max_attempts: int = 3,
    ) -> GeminiClient:
        return cls(
            load_gemini_config(environ),
            client_factory=client_factory,
            max_attempts=max_attempts,
        )

    def _get_client(self) -> Any:
        if not self.config.api_key:
            raise GeminiConfigurationError(
                "GEMINI_API_KEY is required to use Gemini intelligence.",
                diagnostic=GeminiDiagnostic("AUTHENTICATION_ERROR"),
            )

        if self._client is None:
            try:
                self._client = self._client_factory(
                    api_key=self.config.api_key,
                    http_options=types.HttpOptions(
                        timeout=int(self.config.timeout_seconds * 1000),
                        retry_options=types.HttpRetryOptions(attempts=1),
                    ),
                )
            except Exception as exc:
                raise GeminiConfigurationError(
                    "Gemini client initialization failed.",
                    diagnostic=classify_gemini_error(exc),
                ) from None

        return self._client

    def _generate(
        self,
        prompt: str,
        *,
        config: types.GenerateContentConfig,
        operation: str = "generation",
        before_attempt: Callable[[], None] | None = None,
    ) -> Any:
        if not prompt.strip():
            raise ValueError("Gemini prompt must not be blank.")

        # A persistent outage or exhausted quota should not be retried on
        # every notice. The circuit applies only when the paid backup is
        # explicitly configured, so offline/normal Gemini behavior remains
        # unchanged. The callback still runs on the actual backup request.
        from app.intelligence import openai_fallback, free_api_fallback
        backup_available = (
            openai_fallback.fallback_enabled() or free_api_fallback.any_enabled()
        )
        if backup_available:
            unavailable = PROVIDER_CIRCUIT.unavailable()
            if unavailable is not None:
                raise GeminiAPIError(
                    "Gemini is temporarily unavailable; backup may be used.",
                    diagnostic=unavailable,
                )

        try:
            sdk = self._get_client()
        except GeminiError as exc:
            self._log_failure(
                exc.diagnostic or GeminiDiagnostic("UNKNOWN_PROVIDER_ERROR"), operation
            )
            raise
        request_model = self.config.model
        alternate = os.getenv("GEMINI_MATCH_RETRY_MODEL", "").strip() if operation == "matching" else ""
        if alternate not in MATCH_RETRY_MODELS or alternate == request_model:
            alternate = ""
        preference = _matching_model_preference.get()
        if alternate and preference and preference[:2] == (self.config.model, alternate) and preference[2] > time.monotonic():
            request_model = alternate
        tried_models = set()
        for attempt in range(1, self.max_attempts + 1):
            tried_models.add(request_model)
            from app.beta_security import reserve_ai_attempt

            reserve_ai_attempt()
            # Budget refusals are not provider failures and must never be retried.
            if before_attempt is not None:
                before_attempt()
            try:
                result = sdk.models.generate_content(
                    model=request_model,
                    contents=prompt,
                    config=config,
                )
            except GeminiError as exc:
                diagnostic = exc.diagnostic or GeminiDiagnostic(
                    "UNKNOWN_PROVIDER_ERROR"
                )
                self._log_attempt_failure(diagnostic, operation, attempt, False)
                raise
            except Exception as exc:
                diagnostic = classify_gemini_error(exc)
                # A single transient 503 should not put the whole scan on
                # fallback for five minutes. Retry it once within the existing
                # attempt budget; quota errors still fail over immediately.
                use_backup = backup_available and diagnostic.category in BACKUP_CATEGORIES
                # A preferred alternate can itself time out. Rotate back to
                # the configured primary and forget the failing preference.
                rotate = bool(alternate and diagnostic.category in {"TIMEOUT", "MODEL_UNAVAILABLE"})
                if rotate:
                    _matching_model_preference.set(None)
                retry_initial_unavailable = (
                    diagnostic.category == "MODEL_UNAVAILABLE" and attempt == 1
                )
                retrying = (
                    diagnostic.retryable
                    and attempt < self.max_attempts
                    and (not use_backup or retry_initial_unavailable or (rotate and len(tried_models) == 1)
                         or (rotate and os.getenv("MATCH_PRIMARY_FIRST") == "true"
                             and self.config.model in MATCH_RETRY_MODELS
                             and bool(MATCH_RETRY_MODELS - tried_models)))
                )
                self._log_attempt_failure(diagnostic, operation, attempt, retrying, model=request_model)
                if retrying and rotate:
                    request_model = self.config.model if request_model == alternate else alternate
                    if (request_model in tried_models and os.getenv("MATCH_PRIMARY_FIRST") == "true"
                            and self.config.model in MATCH_RETRY_MODELS):
                        # Only use an unused allowed Flash model on an already budgeted retry.
                        request_model = next(iter(sorted(MATCH_RETRY_MODELS - tried_models)), request_model)
                    logger.info("Gemini matching retry using configured Flash model=%s", request_model)
                if use_backup and not retrying:
                    PROVIDER_CIRCUIT.record_failure(diagnostic)
                if not retrying:
                    raise GeminiAPIError(
                        "Gemini generation failed.", diagnostic=diagnostic
                    ) from None
                jitter = self._jitter() if self._jitter else random.uniform(0, 0.25)
                delay = min(2.0, 2 ** (attempt - 1)) + max(0.0, min(0.25, jitter))
                (self._sleep or time.sleep)(delay)
            else:
                if alternate and request_model == alternate:
                    _matching_model_preference.set((self.config.model, alternate, time.monotonic() + 300))
                if backup_available:
                    PROVIDER_CIRCUIT.record_success()
                usage = getattr(result, "usage_metadata", None)
                if usage is not None:
                    logger.info(
                        "Gemini usage stage=%s input_tokens=%s output_tokens=%s "
                        "total_tokens=%s",
                        self._stage(operation),
                        getattr(usage, "prompt_token_count", "unknown"),
                        getattr(usage, "candidates_token_count", "unknown"),
                        getattr(usage, "total_token_count", "unknown"),
                    )
                logger.info(
                    "Gemini %s attempt %s/%s succeeded",
                    self._stage(operation),
                    attempt,
                    self.max_attempts,
                )
                return result
        raise AssertionError("Gemini attempt limit exhausted")

    def generate_text(
        self,
        prompt: str,
        *,
        system_instruction: str | None = None,
    ) -> str:
        try:
            response = self._generate(
                prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=0,
                ),
            )
        except GeminiAPIError as exc:
            if exc.diagnostic is not None and exc.diagnostic.category in BACKUP_CATEGORIES:
                from app.intelligence import free_api_fallback, openai_fallback

                if free_api_fallback.any_enabled():
                    try:
                        return free_api_fallback.generate_text(
                            prompt, system_instruction=system_instruction
                        )
                    except free_api_fallback.FreeAPIError:
                        logger.info("Community API could not complete text request")
                if openai_fallback.fallback_enabled():
                    logger.warning(
                        "Gemini unavailable category=%s; trying configured OpenAI backup for text",
                        exc.diagnostic.category,
                    )
                    try:
                        return openai_fallback.generate_text(
                            prompt, system_instruction=system_instruction
                        )
                    except openai_fallback.OpenAIFallbackError:
                        raise GeminiAPIError(
                            "Both Gemini and OpenAI backup are unavailable.",
                            diagnostic=exc.diagnostic,
                        ) from None
            raise
        text = getattr(response, "text", None)
        if not isinstance(text, str) or not text.strip():
            diagnostic = GeminiDiagnostic("STRUCTURED_OUTPUT_ERROR")
            self._log_failure(diagnostic, "generation")
            raise GeminiResponseError(
                "Gemini returned an empty text response.", diagnostic=diagnostic
            )
        return text.strip()

    def generate_structured(
        self,
        prompt: str,
        response_schema: type[StructuredResponse],
        *,
        system_instruction: str | None = None,
        before_attempt: Callable[[], None] | None = None,
    ) -> StructuredResponse:
        # For public publisher/notice classification, distribute work across
        # both configured community providers BEFORE calling Gemini. A depleted
        # free-tier request falls through without network or data loss.
        from app.intelligence import free_api_fallback
        public_attempt_finished = None
        community_retry_reason = None
        if free_api_fallback.is_public_schema(response_schema):
            if free_api_fallback.any_enabled():
                try:
                    return free_api_fallback.generate_structured(
                        prompt, response_schema,
                        system_instruction=system_instruction,
                        before_attempt=before_attempt,
                    )
                except free_api_fallback.FreeAPIError as exc:
                    community_retry_reason = getattr(exc, "retry_reason", None)
                    # Gemini then handles unsupported/over-budget evidence;
                    # OpenAI remains the last resort on provider outages.
                    public_attempt_finished = time.monotonic()
        # Secondary public discovery/recovery/audit has its own capped free
        # budget. Exhaustion must not spill into Gemini/OpenAI capacity needed
        # by primary classification and private company matching.
        if free_api_fallback.is_public_schema(response_schema) and free_api_fallback.secondary_work_enabled():
            raise GeminiResponseError("Secondary public work deferred; community capacity or response unavailable.", retry_reason=community_retry_reason)
        operation = {
            "SourceAnalysis": "source analysis",
            "OpportunityAnalysis": "opportunity analysis",
            "NoticeSectionEvidence": "public notice section extraction",
            "NoticeSectionSelection": "public notice section extraction",
            "CompanyMatch": "matching",
            "TriageResult": "triage",
            "RequirementExtraction": "requirement extraction",
            "ReadinessAnalysis": "readiness",
            "ConnectionCheck": "connection diagnostic",
        }.get(response_schema.__name__, "structured generation")
        try:
            response = self._generate(
                prompt,
                operation=operation,
                before_attempt=before_attempt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=0,
                    response_mime_type="application/json",
                    response_schema=sanitize_gemini_schema(
                        response_schema.model_json_schema()
                    ),
                ),
            )
        except GeminiAPIError as exc:
            if exc.diagnostic is not None and exc.diagnostic.category in BACKUP_CATEGORIES:
                from app.intelligence import free_api_fallback, openai_fallback

                # Do not immediately repeat both community requests for
                # the identical input. A retry is useful once a quota window
                # has elapsed; private workflows keep the existing gate.
                if free_api_fallback.any_enabled() and (
                    public_attempt_finished is None
                    or time.monotonic() - public_attempt_finished >= 60
                ):
                    try:
                        return free_api_fallback.generate_structured(
                            prompt,
                            response_schema,
                            system_instruction=system_instruction,
                            before_attempt=before_attempt,
                        )
                    except free_api_fallback.FreeAPIError as fallback_error:
                        if free_api_fallback.is_public_schema(response_schema):
                            community_retry_reason = fallback_error.retry_reason or community_retry_reason
                        logger.info(
                            "Community API exhausted or unavailable for %s",
                            self._stage(operation),
                        )
                if openai_fallback.fallback_enabled():
                    logger.warning(
                        "Gemini unavailable category=%s; trying configured OpenAI backup for %s",
                        exc.diagnostic.category,
                        self._stage(operation),
                    )
                    try:
                        return openai_fallback.generate_structured(
                            prompt,
                            response_schema,
                            system_instruction=system_instruction,
                            before_attempt=before_attempt,
                        )
                    except openai_fallback.OpenAIFallbackError:
                        raise GeminiAPIError(
                            "Both Gemini and OpenAI backup are unavailable.",
                            diagnostic=exc.diagnostic, retry_reason=community_retry_reason,
                        ) from None
            if community_retry_reason:
                exc.retry_reason = community_retry_reason
            raise

        try:
            from app.intelligence.claim_normalization import normalize_opportunity_claims
            parsed = getattr(response, "parsed", None)
            if parsed is not None:
                # Normalize only narrow contradictory claims before STRICT validation.
                if isinstance(parsed, BaseModel):
                    parsed = parsed.model_dump(mode="json")
                return response_schema.model_validate(
                    normalize_opportunity_claims(parsed, response_schema.__name__)
                )

            text = getattr(response, "text", None)
            if not isinstance(text, str) or not text.strip():
                raise GeminiResponseError(
                    "Gemini returned an empty structured response."
                )

            if response_schema.__name__ == "OpportunityAnalysis":
                import json
                return response_schema.model_validate(
                    normalize_opportunity_claims(json.loads(text), response_schema.__name__)
                )
            return response_schema.model_validate_json(text)
        except (GeminiResponseError, TypeError, ValueError, ValidationError) as exc:
            from app.intelligence.downstream_diagnostics import validation_details

            details = validation_details(exc, response_schema)
            diagnostic = GeminiDiagnostic("STRUCTURED_OUTPUT_ERROR")
            self._log_failure(diagnostic, operation)
            for detail in details:
                logger.warning(
                    "stage=%s schema=%s field=%s error=%s reason=%s",
                    self._stage(operation),
                    response_schema.__name__,
                    detail["field"],
                    detail["error"],
                    detail["reason"],
                )
            # Schema errors need not discard a real tender. An explicitly
            # configured OpenAI backup can re-extract the same evidence using
            # our Pydantic contract; never relax validation or log input.
            from app.intelligence import openai_fallback
            if openai_fallback.fallback_enabled():
                try:
                    return openai_fallback.generate_structured(
                        prompt,
                        response_schema,
                        system_instruction=system_instruction,
                        before_attempt=before_attempt,
                    )
                except openai_fallback.OpenAIFallbackError:
                    logger.warning(
                        "Structured backup unavailable stage=%s schema=%s",
                        self._stage(operation), response_schema.__name__,
                    )
            raise GeminiResponseError(
                "Gemini returned an invalid structured response.",
                diagnostic=diagnostic,
                validation_details=details,
            ) from None
