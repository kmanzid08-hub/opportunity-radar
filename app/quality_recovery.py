"""Bounded, fresh-source recovery of previously disputed public notices.

Do not restore from an audit score or an old queue payload. Fetch the current
notice, reclassify without cache, and save only a verified, unexpired result.
"""
from datetime import timedelta, timezone
import logging
import re
from types import SimpleNamespace
from urllib.parse import urlsplit
from bs4 import BeautifulSoup
from sqlalchemy import or_, select

from app import candidate_queue as q
from app.controlled_network import display_url
from app.direct_tender_discovery import DirectFetcher
from app.intelligence.notice_evidence import explicit_closure, explicit_submission_date, firm_notice_conflict, table_submission_dates, flat_lot_submission_dates
from app.intelligence.opportunity_pipeline import (
    OpportunityProcessingStatus, process_opportunity_candidate, load_canonical_analyses,
    opportunity_quality_status,
)
from app.scanners.job_in_rwanda import JobInRwandaScanner

log = logging.getLogger(__name__)


class ExpiredLotSchedule(ValueError):
    """All deadlines in the actual retrieved lot schedule are past."""


class RecoveryProviderUnavailable(ValueError):
    """The assessment could not finish; this is not a semantic rejection."""


class ProcurementIndex(ValueError):
    """A verified general directory, not a single procurement notice."""


def is_procurement_index(soup, url):
    path = urlsplit(url).path.rstrip("/").casefold()
    if path not in {"/procurement", "/about/procurement", "/tenders", "/opportunities",
                    "/procurement-opportunities", "/about/tenders"}:
        return False
    links = {
        link.get("href", "").split("#", 1)[0].rstrip("/")
        for link in soup.find_all("a", href=True)
        if re.search(r"\b(?:request for (?:proposals?|quotations?)|call for (?:proposals?|consultants?)|invitation to tender|tender notice|rfp|rfq)\b",
                     " ".join(link.get_text(" ", strip=True).split()), re.I)
    }
    # Some directory cards put the heading next to a Learn more anchor.
    headings = [h.get_text(" ", strip=True) for h in soup.find_all(["h2", "h3", "h4", "h5"])]
    notice_headings = {h for h in headings if re.search(r"\b(?:request for (?:proposals?|quotations?)|call for (?:proposals?|consultants?)|invitation to tender|tender notice|rfp|rfq)\b", h, re.I)}
    return len(links) >= 3 or len(notice_headings) >= 3


def _age(db, marker, stamp):
    row = db.get(q.ScanCheckpoint, marker)
    if row is None:
        return None
    recorded = row.completed_at
    if recorded.tzinfo is None:
        recorded = recorded.replace(tzinfo=timezone.utc)
    return stamp - recorded


FAILURE_BASE_HOURS = {"provider": 1, "network": 3, "review": 12, "hold": 24}
FAILURE_MAX_HOURS = {"provider": 6, "network": 24, "review": 48, "hold": 72}


def record_recovery_failure(key, kind):
    # One durable streak marker per hour per candidate, shared by all workers.
    # Every marker fits the existing 100-character checkpoint key. Count only
    # recent failures after the latest successful recovery.
    stamp = q.now()
    q.record_checkpoint("quality-" + kind + ":" + key)
    q.record_checkpoint("quality-failed:" + key)
    q.record_checkpoint("quality-failure:" + stamp.strftime("%Y%m%d%H") + ":" + key)


def progressive_delay(db, key, stamp):
    if _age(db, "quality-failed:" + key, stamp) is None:
        return timedelta(0)
    last_success = _age(db, "quality-recovered:" + key, stamp)
    cutoff = stamp - timedelta(days=7)
    if last_success is not None:
        cutoff = max(cutoff, stamp - last_success)
    failures = list(db.scalars(select(q.ScanCheckpoint.completed_at).where(
        q.ScanCheckpoint.name.like("quality-failure:%:" + key),
        q.ScanCheckpoint.completed_at > cutoff,
    ).order_by(q.ScanCheckpoint.completed_at.desc()).limit(4)))
    if not failures:
        return timedelta(0)
    kinds = [(age, kind) for kind in FAILURE_BASE_HOURS
             if (age := _age(db, "quality-" + kind + ":" + key, stamp)) is not None]
    if not kinds:
        return timedelta(0)
    age, kind = min(kinds)
    delay = timedelta(hours=min(FAILURE_MAX_HOURS[kind],
                                FAILURE_BASE_HOURS[kind] * (2 ** (len(failures) - 1))))
    return max(timedelta(0), delay - age)


def recovery_due(db, key, stamp, *, positive=False):
    if db.get(q.ScanCheckpoint, "quality-index:" + key) is not None:
        return False
    resolved = _age(db, "quality-resolved:" + key, stamp)
    if resolved is not None and (not positive or resolved < timedelta(days=7)):
        return False
    if not positive and db.get(q.ScanCheckpoint, "quality-recovered:" + key):
        return False
    if progressive_delay(db, key, stamp) > timedelta(0):
        return False
    hold = _age(db, "quality-hold:" + key, stamp)
    if hold is not None and hold < timedelta(hours=24):
        return False
    network = _age(db, "quality-network:" + key, stamp)
    if network is not None and network < timedelta(hours=3):
        return False
    retry = _age(db, "quality-retry:" + key, stamp)
    return retry is None or retry >= timedelta(minutes=45 if not positive else 180)


def fresh_notice(old, fetcher):
    parts = urlsplit(old.source_url)
    if (parts.hostname or "").casefold() in {"jobinrwanda.com", "www.jobinrwanda.com", "d3k8njc8rb1lq5.cloudfront.net"}:
        if not parts.path.startswith("/job/") or not fetcher.permitted(old.source_url):
            return None
        soup = BeautifulSoup(fetcher.web.fetch(old.source_url, "PAGE"), "html.parser")
        return JobInRwandaScanner().build_from_detail(soup, old.source_url)
    if not parts.path.casefold().endswith(".pdf") and fetcher.permitted(old.source_url):
        soup = BeautifulSoup(fetcher.web.fetch(old.source_url, "PAGE"), "html.parser")
        if is_procurement_index(soup, old.source_url):
            raise ProcurementIndex("Confirmed procurement index")
        # Use the actual notice body for flattened schedules, not a heading or
        # recommendation sidebar. The table parser still handles real tables.
        body = fetcher.parser._extract_description(soup) if hasattr(fetcher, "parser") else soup.get_text(" ", strip=True)
        lot_dates = table_submission_dates(soup) or flat_lot_submission_dates(body)
        # Addenda or extensions require a fresh human/AI review, not expiry by
        # an older table. Restrict this check to the notice body.
        changed = re.search(r"\b(?:extension|extended|amendment|addendum|corrigendum|postponed)\b", body, re.I)
        if lot_dates and max(lot_dates) < q.now().date() and not changed:
            raise ExpiredLotSchedule("All explicitly listed lot deadlines are past")
        if len(set(lot_dates)) > 1:
            raise ValueError("Multiple lot deadlines require separate lot assessment")
    return fetcher.fetch(SimpleNamespace(url=old.source_url, title=old.title))


def pending_recovery(limit):
    stamp = q.now()
    selected = []
    seen = set()
    with q.SessionLocal() as db:
        markers = list(db.scalars(select(q.ScanCheckpoint).where(
            or_(q.ScanCheckpoint.name.like("quality-miss:%"),
                q.ScanCheckpoint.name.like("quality-conflict:%"))
        ).order_by(q.ScanCheckpoint.completed_at.asc()).limit(500)))
        for marker in markers:
            key = marker.name.split(":", 1)[1]
            if key in seen or not recovery_due(db, key, stamp):
                continue
            candidate = db.get(q.CandidateQueue, key)
            if candidate is None or candidate.state not in {"DONE", "SCREENED"}:
                continue
            raw = q.unpack(candidate.payload)
            seen.add(key)
            selected.append((key, raw))
    # Prefer current, urgent deadlines from the literal notice rather than an
    # unreliable listing-preview date. Duplicates are handled by the pipeline.
    selected.sort(key=lambda item: (
        not firm_notice_conflict(item[1].title, item[1].description or "", stamp.date()),
        explicit_submission_date(item[1].description or "") or stamp.date() + timedelta(days=365),
    ))
    return selected[:limit]


def run_quality_recovery(limit=3, *, fetcher=None, analyze=None, save=None, candidates=None):
    from app.queued_scanner import save_verified_outcome
    fetcher = fetcher or DirectFetcher(limit=limit)
    analyze = analyze or process_opportunity_candidate
    save = save or save_verified_outcome
    recovered = deferred = 0
    selected = pending_recovery(limit) if candidates is None else list(candidates)[:limit]
    for key, old in selected:
        q.record_checkpoint("quality-retry:" + key)
        try:
            raw = fresh_notice(old, fetcher)
            if raw is None or not raw.description or len(raw.description) < 80:
                raise ValueError("Current notice unavailable")
            today = q.now().date()
            deadline = explicit_submission_date(raw.description)
            if explicit_closure(raw.description) or (deadline is not None and deadline < today):
                q.record_checkpoint("quality-resolved:" + key)
                log.info("Quality recovery closed_or_expired url=%s", display_url(old.source_url))
                continue
            # Recovery is intentionally stricter than ordinary ingestion:
            # never reinstate a flagged tender with an unverified deadline.
            if deadline is None:
                raise ValueError("No unique explicit current submission deadline")
            raw.deadline = deadline
            result = analyze(raw, country_context=raw.country_context,
                             force_reanalysis=True, require_verified=True)
            if result.status is OpportunityProcessingStatus.ERROR:
                raise RecoveryProviderUnavailable("Provider could not complete fresh assessment")
            if (result.status is not OpportunityProcessingStatus.VERIFIED
                or result.analysis is None or result.analysis.deadline != deadline):
                raise ValueError("Independent fresh assessment not verified")
            disposition = save(raw, result)
            q.record_checkpoint("quality-recovered:" + key)
            recovered += 1
            log.info("Quality recovery verified result=%s deadline=%s url=%s",
                     disposition, deadline, display_url(raw.source_url))
        except ProcurementIndex:
            q.record_checkpoint("quality-index:" + key)
            q.record_checkpoint("quality-resolved:" + key)
            log.info("Quality recovery resolved_procurement_index url=%s", display_url(old.source_url))
        except ExpiredLotSchedule:
            q.record_checkpoint("quality-resolved:" + key)
            log.info("Quality recovery all_lots_expired url=%s", display_url(old.source_url))
        except Exception as exc:
            deferred += 1
            if isinstance(exc, RecoveryProviderUnavailable):
                kind = "provider"
            elif isinstance(exc, ValueError) and str(exc) in {
                "No unique explicit current submission deadline",
                "Multiple lot deadlines require separate lot assessment",
            }:
                kind = "hold"
            elif isinstance(exc, ValueError) and str(exc) == "Independent fresh assessment not verified":
                kind = "review"
            else:
                kind = "network"
            record_recovery_failure(key, kind)
            log.info("Quality recovery cooldown kind=%s key=%s", kind, key[:12])
            log.warning("Quality recovery deferred type=%s reason=%s url=%s",
                        type(exc).__name__,
                        str(exc) if type(exc) is ValueError and str(exc) in {
                            "Current notice unavailable", "No unique explicit current submission deadline",
                            "Independent fresh assessment not verified", "Multiple lot deadlines require separate lot assessment",
                        } else "fetch_or_analysis_failed",
                        display_url(old.source_url))
    return recovered, deferred


def pending_positive_rechecks(company_ids, limit=2):
    """Previously positive, still open public notices with nonverified analysis."""
    from app.models import Opportunity, CompanyOpportunityMatch
    from app.schemas import RawOpportunity

    if not company_ids:
        return []
    stamp = q.now()
    with q.SessionLocal() as db:
        notices = list(db.scalars(select(Opportunity).where(
            Opportunity.id.in_(select(CompanyOpportunityMatch.opportunity_id).where(
                CompanyOpportunityMatch.organization_id.in_(company_ids),
                CompanyOpportunityMatch.qualifies_for_feed.is_(True),
            )),
            Opportunity.workspace_id.is_(None), Opportunity.is_expired.is_(False),
            or_(Opportunity.deadline.is_(None), Opportunity.deadline >= stamp.date()),
        ).order_by(Opportunity.deadline.asc().nulls_last(), Opportunity.id.asc()).limit(100)))
        analyses = load_canonical_analyses(db, {n.id for n in notices})
        pending = []
        for notice in notices:
            analysis = analyses.get(notice.id)
            if analysis is not None and opportunity_quality_status(analysis) is OpportunityProcessingStatus.VERIFIED:
                continue
            key = "positive:" + str(notice.id)
            if not recovery_due(db, key, stamp, positive=True):
                continue
            log.info(
                "Positive-match recheck id=%s decision=%s status=%s role=%s url=%s",
                notice.id,
                analysis.decision.value if analysis else "MISSING",
                analysis.status.value if analysis else "UNKNOWN",
                analysis.source_role.value if analysis else "UNKNOWN",
                display_url(notice.source_url),
            )
            pending.append((key, RawOpportunity(
                notice.organisation_name, notice.title, notice.source_name,
                notice.source_url, deadline=notice.deadline,
            )))
            if len(pending) >= limit:
                break
        return pending


def run_positive_rechecks(company_ids, limit=2):
    """Reuse the strict recovery worker, without trusting stored positive scores."""
    return run_quality_recovery(limit=limit, candidates=pending_positive_rechecks(company_ids, limit))
