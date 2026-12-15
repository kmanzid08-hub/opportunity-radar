"""Content-free retry categories. All decisions remain subject to evidence gates."""
from __future__ import annotations

# Only fixed labels can reach queue persistence or diagnostics.
DELAYS = {
    "quota_minute": (5, 30),
    "quota_daily": (120, 720),
    "provider_unavailable": (20, 180),
    "structured_output": (30, 360),
    "document_incomplete": (10, 60),
    "unsupported_quote": (30, 360),
    "document_unavailable": (180, 1440),
    "document_oversize": (360, 1440),
    "request_oversize": (180, 1440),
    "classification_unavailable": (15, 1440),
    "processing_exception": (15, 1440),
}


def classify_retry(exc):
    reason = getattr(exc, "retry_reason", None)
    if reason in DELAYS:
        return reason
    category = getattr(getattr(exc, "diagnostic", None), "category", None)
    if category == "QUOTA_EXCEEDED":
        return "quota_daily"
    if category in {"MODEL_UNAVAILABLE", "MODEL_NOT_FOUND", "NETWORK_ERROR",
                    "TIMEOUT", "RATE_LIMIT", "AUTHENTICATION_ERROR", "PERMISSION_ERROR"}:
        return "provider_unavailable"
    if category == "STRUCTURED_OUTPUT_ERROR":
        return "structured_output"
    return "classification_unavailable"


def retry_minutes(reason, attempts, *, progress=False):
    # A document that made real progress gets another short opportunity to
    # finish. Daily exhaustion and hard envelope limits still take precedence.
    if progress and reason not in {"quota_daily", "document_oversize", "request_oversize"}:
        return 10 if reason == "document_incomplete" else 15
    base, ceiling = DELAYS.get(reason, DELAYS["classification_unavailable"])
    return min(ceiling, base * 2 ** min(max(0, attempts - 1), 7))
