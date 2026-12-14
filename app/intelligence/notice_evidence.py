"""Literal notice evidence: scheduling dates, explicit bid invitations, and excerpts.

These rules identify conflicts requiring review. They never accept a tender or
assert a company's eligibility merely from keywords.
"""
from datetime import date, datetime
import re

_DATE = (
    r"(?:\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4}|"
    r"[A-Za-z]+\s+\d{1,2}(?:st|nd|rd|th)?(?:,\s*|\s+)\d{4}|"
    r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[./-]\d{1,2}[./-]\d{4})"
)
_SUBMISSION = re.compile(
    r"\b(?:submission deadline|(?:bid|proposal|application) (?:submission )?deadline|"
    r"deadline for (?:the )?submission(?: of (?:technical and financial proposals|proposals|bids|applications|quotations|tenders))?|"
    r"closing date for (?:submission of )?(?:bids|proposals|applications|tenders))"
    r"\s*[:\-]?\s*(?:is\s+|will be\s+|on\s+|by\s+|no later than\s+)?"
    r"(?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s*)?(?:the\s+)?"
    r"(?P<date>" + _DATE + r")\b", re.I
)
_SUBMIT_BY = re.compile(
    r"\b(?:(?:bid submissions?|bids|proposals|applications|quotations|tenders)"
    r"(?: with [^.!?;]{1,180}?)? (?:must|shall) be (?:received|submitted|delivered)"
    r"|(?:bidders|applicants|tenderers|consultants) (?:must|shall) submit (?:their )?(?:bids|proposals|applications|quotations|tenders))"
    r"(?:[^.!?;]{0,220}?)\b(?:by|no later than|not later than|before)\s*[:\-]?\s*"
    r"(?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s*)?(?:the\s+)?"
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
    value = " ".join(value.replace(",", " ").split())
    for fmt in ("%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y", "%Y-%m-%d"):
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
    dates = {parse_date(m.group("date")) for pattern in (_SUBMISSION, _SUBMIT_BY) for m in pattern.finditer(flat)}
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


def table_submission_dates(soup):
    """Return all lot dates from an explicitly labelled submission column.

    Fail closed on incomplete rows, mixed tables or ambiguous dates. A table
    with one key/value deadline row is not a multi-lot tender schedule.
    """
    schedules = []
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        for i, row in enumerate(rows[:3]):
            cells = row.find_all(["th", "td"], recursive=False)
            headers = [" ".join(c.get_text(" ", strip=True).casefold().split()) for c in cells]
            if not any(re.search(r"\btender (?:number|description|reference)\b|\blot (?:number|description|no)\b", h) for h in headers):
                continue
            indices = [j for j, h in enumerate(headers) if re.search(r"\b(?:deadline for submission|submission deadline|bid submission deadline|closing date)\b", h)]
            if len(indices) != 1 or len(headers) < 3:
                continue
            dates = []
            for data in rows[i + 1:]:
                columns = data.find_all(["td", "th"], recursive=False)
                if not columns:
                    continue
                if len(columns) != len(headers) or any(c.get("colspan", "1") != "1" or c.get("rowspan", "1") != "1" for c in columns):
                    return ()
                cell = columns[indices[0]].get_text(" ", strip=True)
                found = list(re.finditer(_DATE, cell))
                parsed = parse_date(found[0].group()) if len(found) == 1 else None
                if parsed is None:
                    return ()
                dates.append(parsed)
            if dates:
                schedules.extend(dates)
            break
    return tuple(schedules)


# Some publishers flatten a complete lot schedule into paragraphs instead
# of an HTML table. Recognize only this explicit column order with complete,
# sequentially numbered rows and two dated time columns. No headline dates.
_FLAT_LOT_HEADER = re.compile(
    r"\b(?:No\.?\s+)?Tender description\s+Tender Number\s+Bid security\s+"
    r"Deadline for submission\s+Date and time of bid opening\b", re.I
)
_CLOCK = r"\d{1,2}:\d{2}(?:\s*(?:am|pm))?"
_FLAT_LOT_ROW = re.compile(
    r"\s*(?P<n>\d+)\s+(?P<description>.+?)\s+"
    r"(?P<reference>[A-Za-z0-9][A-Za-z0-9./_-]{5,})\s+"
    r"(?P<security>[\d,.]+)\s*(?:Frw|RWF)\s+"
    r"(?P<deadline>" + _DATE + r")\s+" + _CLOCK + r"\s+"
    r"(?P<opening>" + _DATE + r")\s+" + _CLOCK + r"(?=\s|$)", re.I
)


def flat_lot_submission_dates(text):
    """Only accept a complete contiguous table followed by the numbered terms.

    If any row is ambiguous or an extension appears, keep the record for
    manual review rather than declaring it expired.
    """
    flat = " ".join((text or "").split())
    header = _FLAT_LOT_HEADER.search(flat)
    if header is None:
        return ()
    tail = flat[header.end():]
    end = re.search(r"\b1\.\s+[^.!?;]{0,180}\binvites?\s+(?:eligible |interested )?bidders\b", tail, re.I)
    if end is None:
        return ()
    block = tail[:end.start()]
    if re.search(r"\b(?:extend(?:ed|s|ing)?|extension|amend(?:ed|ment)?|addendum|corrigendum|postpone(?:d|ment)?)\b", flat, re.I):
        return ()
    dates = []
    position = 0
    for row in _FLAT_LOT_ROW.finditer(block):
        if block[position:row.start()].strip() or int(row.group("n")) != len(dates) + 1:
            return ()
        deadline = parse_date(row.group("deadline"))
        opening = parse_date(row.group("opening"))
        if deadline is None or opening is None or opening < deadline:
            return ()
        dates.append(deadline)
        position = row.end()
    return tuple(dates) if len(dates) >= 2 and not block[position:].strip() else ()
