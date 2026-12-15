"""Conservative normalization of AI output before strict schema validation.

Never invent eligibility evidence, applicant types, or delivery locations.
Only discard self-contradictory claims which the strict Pydantic schema rejects.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any
import logging

logger = logging.getLogger(__name__)


def normalize_opportunity_claims(data: Any, schema_name: str) -> Any:
    if schema_name != "OpportunityAnalysis" or not isinstance(data, dict):
        return data
    data = dict(data)
    # JSON dialect metadata is not an opportunity claim. Strip only known
    # schema URI values, not arbitrary extra keys or nested substantive fields.
    dialects = {
        "https://json-schema.org/draft/2020-12/schema",
        "https://json-schema.org/draft/2019-09/schema",
        "http://json-schema.org/draft-07/schema#",
        "https://json-schema.org/draft-07/schema#",
        "http://json-schema.org/draft-04/schema#",
    }
    if isinstance(data.get("$schema"), str) and data["$schema"] in dialects:
        data.pop("$schema")
        logger.info("AI response normalized field=$schema reason=json_dialect_metadata")
    # Observed NVIDIA outputs occasionally put opportunity fields inside
    # bidder_eligibility. Move only the known fields, and only when the
    # top-level value is absent or exactly equal. Conflicting claims and
    # unknown properties still fail the unchanged strict schema.
    nested = data.get("bidder_eligibility")
    if isinstance(nested, dict):
        nested = dict(nested)
        for field in (
            "experience_requirements", "qualification_requirements",
            "deliverables", "submission_method", "submission_address",
            "eligibility_countries", "eligibility_requirements", "required_documents",
        ):
            if field not in nested:
                continue
            if field not in data or data[field] == nested[field]:
                data[field] = nested.pop(field)
                logger.info("AI claim normalized field=%s reason=misplaced_known_field", field)
        data["bidder_eligibility"] = nested
    # Normalize representation only. Never split or infer substantive claims.
    # The documented decision field remains authoritative.
    if "decision" in data and "decision_verb" in data:
        if data["decision_verb"] == data["decision"]:
            data.pop("decision_verb")
    for field in (
        "delivery_countries", "eligibility_countries", "services_required",
        "eligibility_requirements", "experience_requirements",
        "qualification_requirements", "required_documents", "deliverables",
        "contact_information", "evidence",
    ):
        value = data.get(field)
        if isinstance(value, str) and value.strip():
            data[field] = [value.strip()]
        elif field in data and (value is None or value == ""):
            data[field] = []
    for field in ("publication_date", "deadline"):
        value = data.get(field)
        if isinstance(value, str) and len(value) > 10 and value[10] in ("T", " "):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                continue
            # Retain the calendar date actually written; do not convert time zones.
            data[field] = parsed.date().isoformat()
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

    # Country validation previously rejected a declared scope if all labels
    # were cities or regions. Preserve recognized country names; otherwise
    # leave geography UNKNOWN rather than inferring it from the buyer.
    from app.intelligence.countries import normalize_countries
    for field in ("delivery_countries", "eligibility_countries"):
        values = data.get(field)
        if isinstance(values, list) and all(isinstance(value, str) for value in values):
            data[field] = normalize_countries(values, field=field)

    if data.get("geographic_scope") in {"SINGLE_COUNTRY", "MULTI_COUNTRY"}:
        if not data.get("delivery_countries"):
            data["geographic_scope"] = "UNKNOWN"
            # Legacy country is not evidence of delivery; do not fill it in.
            data["country"] = None
            logger.info("AI claim normalized field=geographic_scope reason=delivery_not_proven")
    return data
