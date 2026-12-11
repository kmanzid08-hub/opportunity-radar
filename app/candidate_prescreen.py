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
