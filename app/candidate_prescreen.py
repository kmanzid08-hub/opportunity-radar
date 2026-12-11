"""Conservative pre-screen for unequivocal employment advertisements.

Only explicit employment evidence can trigger screening. A title alone,
generic job-board navigation, or missing procurement language is insufficient.
All screened payloads are retained for audit and possible reprocessing.
"""
from __future__ import annotations

import re

from app.schemas import RawOpportunity


_BUSINESS = re.compile(
    r"\b(?:tenders?|rfp|rfq|eoi|request for proposals?|request for quotations?|"
    r"expression of interest|invitation to bid|invitation to tender|"
    r"consultanc\w*|consulting|technical proposal|financial proposal|"
    r"bidders?|supplier|service provider|firm|framework agreement|"
    r"call for proposals|prequalification|contract for services|"
    r"recruitment services|appels? d.offres|termes de référence)\b", re.I
)
_EMPLOYMENT_TITLE = re.compile(
    r"\b(?:job vacancy|job advertisement|vacancy|employment opportunity|"
    r"officer|manager|assistant|driver|clerk|receptionist|internship|"
    r"engineer|accountant|cashier|administrator|sales representative|"
    r"coordinator|technician|nurse|teacher|specialist|analyst|director)\b", re.I
)
_EMPLOYMENT_EVIDENCE = (
    re.compile(r"\b(?:employment contract|permanent employment|full.time employment|part.time employment|employment type)\b", re.I),
    re.compile(r"\b(?:salary|gross monthly salary|salary scale|remuneration package)\b", re.I),
    re.compile(r"\b(?:job responsibilities|job description|job purpose|job title|position title)\b", re.I),
    re.compile(r"\b(?:cover letter and (?:a )?(?:cv|resume)|submit (?:your|a) (?:cv|resume)|interested candidates|shortlisted candidates)\b", re.I),
    re.compile(r"\b(?:reporting to|reports to|line manager|duty station|probation period)\b", re.I),
)


def clear_employment_reason(raw: RawOpportunity) -> str | None:
    title = raw.title or ""
    body = raw.description or ""
    # Protect ambiguous consultancy, recruitment-services and procurement notices.
    if _BUSINESS.search(title) or _BUSINESS.search(body):
        return None
    if not _EMPLOYMENT_TITLE.search(title):
        return None
    if sum(bool(pattern.search(body)) for pattern in _EMPLOYMENT_EVIDENCE) < 2:
        return None
    return "explicit_employment_advertisement"


def business_source_order(sources, limit):
    """Reserve half of due-source slots for procurement-specific monitors.
    The remaining slots preserve the original least-recently-scanned order.
    Never disable career or general publishers; they may carry tenders.
    """
    from urllib.parse import urlparse
    focused = []
    for source in sources:
        path = urlparse(source.monitor_url or "").path.casefold()
        source_type = (source.source_type or "").casefold()
        if source_type == "procurement portal" or re.search(
            r"(?:tender|procurement|consultanc|bidding|supplier|rfp|rfq|expression.of.interest|appel.d.offres|/bids?\b)", path
        ):
            focused.append(source)
    reserved = focused[:limit // 2]
    selected_ids = {source.id for source in reserved}
    remaining = [source for source in sources if source.id not in selected_ids]
    return reserved + remaining[:max(0, limit - len(reserved))]
