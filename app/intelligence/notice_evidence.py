"""Literal notice evidence: scheduling dates, explicit bid invitations, and excerpts.

These rules identify conflicts requiring review. They never accept a tender or
assert a company's eligibility merely from keywords.
"""
from datetime import date, datetime
import re

_DATE = r"(?:\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4}|\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[./-]\d{1,2}[./-]\d{4})"
_SUBMISSION = re.compile(
    r"\b(?:submission deadline|(?:bid|proposal|application) (?:submission )?deadline|"
    r"deadline for (?:the )?submission(?: of (?:technical and financial proposals|proposals|bids|applications|quotations|tenders))?|"
    r"(?:bids|proposals|applications|quotations|tenders) (?:must|shall) be (?:received|submitted) (?:by|no later than)|"
    r"closing date for (?:submission of )?(?:bids|proposals|applications|tenders))"
    r"\s*[:\-]?\s*(?:is\s+|will be\s+|on\s+|by\s+|no later than\s+)?"
    r"(?P<date>" + _DATE + r")\b", re.I
)
_CLOSURE = re.compile(
    r"\b(?:this |the )?(?:tender|procurement|solicitation|call for proposals|invitation)"
    r" (?:has been|is hereby|was) (?:cancelled|canceled|closed|withdrawn)\b"
    r"|\b(?:applications|bids|submissions) (?:are now closed|are closed|have closed)\b"
    r"|\b(?:the )?submission deadline has passed\b", re.I
)
_FIRM = re.compile(
    r"\b(?:invites?\s+(?:(?:qualified|registered|eligible|interested|independent|licensed|experienced|authori[sz]ed)[,\s]+|and\s+)*"
    r"(?:(?:external|independent|audit|auditing|consulting|consultancy|accounting|engineering)\s+)*firms?\s+to\s+(?:submit|bid|apply)"
    r"|(?:(?:eligible|interested|qualified|registered|licensed|independent|experienced)[,\s]+|and\s+)+"
    r"(?:(?:external|independent|audit|auditing|consulting|consultancy|accounting|engineering)\s+)*firms?\s+(?:are invited to|may|can)\s+(?:submit|bid|apply))\b",
    re.I
)
_SERVICE_TITLE = re.compile(
    r"\b(?:request for proposals?|rfp|request for quotations?|rfq|expression of interest|eoi|"
    r"terms of reference|invitation to bid|invitation to tender|tender notice|"
    r"external audit services|external (?:independent )?audit firm)\b", re.I
)


def parse_date(value):
    value = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", value, flags=re.I)
    for fmt in ("%d %B %Y", "%d %b %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    m = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", value)
    if m:
        d, month, year = map(int, m.groups())
        # Do not resolve an ambiguous numeric date without publisher context.
        if d > 12 or d == month:
            try:
                return date(year, month, d)
            except ValueError:
                pass
    return None


def explicit_submission_date(text):
    """Return only a unique, explicitly labelled bid-submission date."""
    flat = " ".join((text or "").split())
    dates = {parse_date(m.group("date")) for m in _SUBMISSION.finditer(flat)}
    return dates.pop() if len(dates) == 1 and None not in dates else None


def explicit_closure(text):
    return bool(_CLOSURE.search(" ".join((text or "").split())))


def firm_notice_conflict(title, text, today):
    """Positive procurement evidence which makes a negative result questionable."""
    deadline = explicit_submission_date(text)
    return bool(deadline and deadline >= today and _SERVICE_TITLE.search(title or "")
                and _FIRM.search(" ".join((text or "").split())) and not explicit_closure(text))


def has_firm_invitation(text):
    return bool(_FIRM.search(" ".join((text or "").split())))


def guard_analysis(analysis, title, text, today):
    """Use exact notice evidence to prevent contradictory negative decisions.

    The guard never promotes a notice. A conflicting rejection remains REVIEW
    until independently verified. An explicitly closed/past notice cannot pass.
    """
    from app.intelligence.schemas import AnalysisDecision, OpportunityStatus, OpportunityType
    deadline = explicit_submission_date(text)
    if explicit_closure(text):
        return analysis.model_copy(update={
            "decision": AnalysisDecision.REJECT, "status": OpportunityStatus.CLOSED,
            "reason": "The notice explicitly states that submissions or the tender are closed.",
        })
    if deadline is not None and deadline < today:
        return analysis.model_copy(update={
            "decision": AnalysisDecision.REJECT, "status": OpportunityStatus.EXPIRED,
            "deadline": deadline,
            "reason": "The explicitly stated submission deadline has passed.",
        })
    negative = (
        analysis.decision is AnalysisDecision.REJECT
        or analysis.opportunity_type in {
            OpportunityType.JOB_VACANCY, OpportunityType.ARTICLE, OpportunityType.NEWS,
            OpportunityType.TRAINING, OpportunityType.EVENT, OpportunityType.DIRECTORY,
            OpportunityType.MARKETING, OpportunityType.AWARD_NOTICE,
            OpportunityType.CLOSED_OPPORTUNITY, OpportunityType.INFORMATION_PAGE,
        }
        or analysis.status in {OpportunityStatus.CLOSED, OpportunityStatus.EXPIRED}
    )
    if negative and firm_notice_conflict(title, text, today):
        return analysis.model_copy(update={
            "decision": AnalysisDecision.REVIEW, "opportunity_type": OpportunityType.UNKNOWN,
            "status": OpportunityStatus.UNKNOWN, "deadline": deadline,
            "reason": "Conflicting assessment: the notice explicitly invites firms and has a current submission deadline. Independent verification required.",
        })
    if deadline is not None and analysis.deadline != deadline:
        return analysis.model_copy(update={"deadline": deadline})
    return analysis
