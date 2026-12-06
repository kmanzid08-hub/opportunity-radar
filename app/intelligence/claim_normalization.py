"""Conservative normalization of AI output before strict schema validation.

Never invent eligibility evidence, applicant types, or delivery locations.
Only discard self-contradictory claims which the strict Pydantic schema rejects.
"""
from __future__ import annotations

from typing import Any
import logging

logger = logging.getLogger(__name__)


def normalize_opportunity_claims(data: Any, schema_name: str) -> Any:
    if schema_name != "OpportunityAnalysis" or not isinstance(data, dict):
        return data
    data = dict(data)
    eligibility = data.get("bidder_eligibility")
    if isinstance(eligibility, dict):
        eligibility = dict(eligibility)
        status = eligibility.get("status", "UNSPECIFIED")
        if status == "UNSPECIFIED":
            if eligibility.get("allowed_applicant_types") or eligibility.get("evidence"):
                eligibility["allowed_applicant_types"] = []
                eligibility["evidence"] = []
                eligibility["evidence_strength"] = "AMBIGUOUS"
                logger.info("AI claim normalized field=bidder_eligibility reason=unspecified_claims_discarded")
        elif status == "UNRESTRICTED" and eligibility.get("allowed_applicant_types"):
            eligibility["allowed_applicant_types"] = []
            logger.info("AI claim normalized field=bidder_eligibility reason=unrestricted_types_discarded")
        # RESTRICTED without supported evidence must still fail closed in schema validation.
        data["bidder_eligibility"] = eligibility

    if data.get("geographic_scope") in {"SINGLE_COUNTRY", "MULTI_COUNTRY"}:
        if not data.get("delivery_countries"):
            data["geographic_scope"] = "UNKNOWN"
            # Legacy country is not evidence of delivery; do not fill it in.
            data["country"] = None
            logger.info("AI claim normalized field=geographic_scope reason=delivery_not_proven")
    return data
