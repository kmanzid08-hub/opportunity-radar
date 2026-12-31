"""Scheduled discovery and bounded processing, independently recoverable."""
from __future__ import annotations

import os
import logging
import time
from collections import Counter, defaultdict
from contextvars import ContextVar
from datetime import datetime, timezone, timedelta
from dataclasses import replace
from zoneinfo import ZoneInfo

from app import candidate_queue as q
from app.candidate_prescreen import clear_employment_reason
from app.intelligence.notice_evidence import firm_notice_conflict, explicit_submission_date
from app.scanners.company_websites import CompanyWebsiteScanner
from app.scanners.job_in_rwanda import JobInRwandaScanner
from app.intelligence.opportunity_pipeline import (
    OpportunityProcessingStatus, process_opportunity_candidate,
    link_analysis_to_saved_opportunity,
)
from app.intelligence.matching_engine import load_active_company_profiles

log = logging.getLogger(__name__)
_retry_reason = ContextVar("candidate_retry_reason", default="classification_unavailable")


def enabled(name):
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def discovery_allowance(pending, *, heartbeat_due=False, forced=False):
    """Return (new candidate target, publisher count, direct query count).
    Targets apply at complete source boundaries; never drop a fetched notice.
    A small periodic catch-up prevents an overloaded queue starving discovery.
    """
    if forced or pending < 18:
        return (24, 16, 3)
    if pending < 36:
        return (12, 6, 1)
    if heartbeat_due:
        return (4, 1, 0)
    return (0, 0, 0)


def discovery_heartbeat_due(stamp=None):
    stamp = stamp or q.now()
    with q.SessionLocal() as db:
        row = db.get(q.ScanCheckpoint, "backlog-discovery-heartbeat")
        if row is None:
            return True
        last = row.completed_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return stamp - last >= timedelta(hours=4)


def discover(profiles):
    from app.scanner import approve_existing_sources, mark_expired_opportunities
    approve_existing_sources()
    mark_expired_opportunities()
    found = added = errors = 0
    limited = enabled("BACKLOG_DISCOVERY_CONTROL")
    allowance = max_sources = direct_limit = None
    heartbeat = False
    if limited:
        pending = q.counts().get("PENDING", 0)
        heartbeat = discovery_heartbeat_due()
        forced = enabled("FORCE_JOB_BOARD_SCAN") or enabled("FORCE_FULL_JOB_BOARD_SCAN")
        allowance, max_sources, direct_limit = discovery_allowance(
            pending, heartbeat_due=heartbeat, forced=forced)
        log.info("Discovery intake pending=%s target=%s source_limit=%s direct_limit=%s",
                 pending, allowance, max_sources, direct_limit)
    local = datetime.now(timezone.utc).astimezone(ZoneInfo("Africa/Kigali"))
    if not enabled("SOURCE_SCAN_RECOVERY_ONLY") and (
        not enabled("HOURLY_SCAN_MODE") or enabled("FORCE_JOB_BOARD_SCAN") or q.job_board_due()
    ):
        try:
            # Keep full tender and consultancy coverage. A shorter general
            # listing scan most days avoids excessive employment traffic.
            # Sunday and explicit full-scan requests restore broad coverage.
            broad = local.weekday() == 6 or enabled("FORCE_FULL_JOB_BOARD_SCAN")
            pages = 2 if enabled("BUSINESS_PRESCREEN") and not broad else None
            scanner = JobInRwandaScanner(strict_sections=True, general_pages=pages)
            for raw in scanner.iter_opportunities():
                found += 1
                added += q.enqueue(raw, profiles)
            q.complete_job_board()
        except Exception:
            errors += 1
            log.exception("Job-board discovery interrupted; queued notices retained")
    if (enabled("DIRECT_TENDER_DISCOVERY") and not enabled("SOURCE_SCAN_RECOVERY_ONLY")
        and (not limited or (direct_limit and added < allowance))):
        from app.direct_tender_discovery import discover as discover_direct
        try:
            direct_found, direct_added, direct_errors = (discover_direct(profiles, limit=direct_limit) if limited else discover_direct(profiles))
            found += direct_found
            added += direct_added
            errors += direct_errors
        except Exception:
            errors += 1
            log.exception("Direct tender discovery interrupted; existing queue retained")
    if limited and (not max_sources or added >= allowance):
        log.info("Discretionary publisher discovery postponed pending intake target=%s added=%s", allowance, added)
        return found, added, errors
    if limited and max_sources == 16 and not enabled("SOURCE_SCAN_RECOVERY_ONLY"):
        from app.search_budget import blocked_keys, key_for
        if key_for("brave") in blocked_keys():
            max_sources = 24
            log.warning("Search cooldown: expanding saved publisher coverage to %s due sites", max_sources)
    scanner = CompanyWebsiteScanner()
    publisher_completed = 0
    try:
        batches = scanner.iter_source_batches(max_sources=max_sources) if limited else scanner.iter_source_batches()
        for batch in batches:
            if not batch.crawl_succeeded:
                errors += 1
                continue
            try:
                for raw in batch.listings:
                    found += 1
                    added += q.enqueue(raw, profiles)
                # Checkpoint only AFTER every candidate has been committed.
                scanner.acknowledge_source(batch)
                publisher_completed += 1
                if limited and added >= allowance:
                    # Complete and acknowledge the current source; later
                    # sources remain due. Do not discard partial batches.
                    break
            except Exception:
                errors += 1
                log.exception("Candidate persistence interrupted; source not acknowledged")
    except Exception:
        errors += 1
        log.exception("Publisher discovery interrupted")
    if limited and publisher_completed:
        q.record_checkpoint("backlog-discovery-heartbeat")
    return found, added, errors


def save_verified_outcome(raw, result):
    from app.scanner import save_opportunity, refresh_duplicate_opportunity
    if result.status is not OpportunityProcessingStatus.VERIFIED:
        raise ValueError("Only verified outcomes may be saved")
    if result.duplicate_opportunity_id is not None:
        deadline = result.analysis.deadline if result.analysis is not None else None
        explicit = explicit_submission_date(raw.description or "")
        refresh_duplicate_opportunity(
            result.duplicate_opportunity_id, replace(raw, deadline=deadline),
            verified_deadline=explicit if explicit == deadline else None,
        )
        return "existing"
    if result.filtered_opportunity is None:
        raise RuntimeError("Verified notice missing persistence payload")
    created = save_opportunity(result.filtered_opportunity)
    if link_analysis_to_saved_opportunity(result.filtered_opportunity.source_url) is None:
        raise RuntimeError("Opportunity analysis link not committed")
    return "new" if created else "existing"


def process_one(raw):
    result = process_opportunity_candidate(raw, country_context=raw.country_context)
    if result.status is OpportunityProcessingStatus.ERROR:
        _retry_reason.set(getattr(result, "retry_reason", None) or "classification_unavailable")
        return "retry"
    if result.status in {OpportunityProcessingStatus.REVIEW, OpportunityProcessingStatus.REJECTED}:
        return "review" if result.status is OpportunityProcessingStatus.REVIEW else "rejected"
    return save_verified_outcome(raw, result)


def drain():
    if not enabled("CANDIDATE_QUOTA_PACING"):
        return _drain()
    from app.intelligence.free_api_fallback import pace_primary_requests
    # Preserve the existing ten-minute processing envelope, with at most
    # five minutes of actual waiting. The context never reaches matching,
    # interactive requests, secondary recovery, or the separate audit step.
    with pace_primary_requests(deadline=time.monotonic() + 600, max_wait_seconds=300) as pacer:
        try:
            return _drain()
        finally:
            log.info("Primary quota pacing pauses=%s waited_seconds=%.1f recovered_requests=%s",
                     pacer.pauses, pacer.waited_seconds, pacer.recovered)


def _drain():
    totals = dict(attempted=0, new=0, existing=0, rejected=0, review=0, screened=0, deferred=0, errors=0)
    consecutive = 0
    by_source = defaultdict(Counter)
    retry_reasons = Counter()
    # Grow a successful batch in small increments, never past the hard cap.
    # Existing provider budgets still gate each external API call.
    hard_cap = q.limit()
    adaptive = enabled("CANDIDATE_ADAPTIVE_BATCH")
    pressure = enabled("BACKLOG_DISCOVERY_CONTROL")
    initial_target = 18 if pressure and q.counts().get("PENDING", 0) >= 36 else 12
    target = min(initial_target, hard_cap) if adaptive else hard_cap
    started = time.monotonic()
    healthy = 0
    quota_pauses = 0
    from app.intelligence.free_api_fallback import reset_minute_deferral, minute_deferral_seen, primary_pacing_enabled
    from app.intelligence.notice_sections import reset_section_progress, section_progress
    while totals["attempted"] < target:
        if adaptive and time.monotonic() - started >= 600:
            log.info("Queue reached ten-minute processing budget")
            break
        item = q.claim(oldest_first=totals["attempted"] % 8 == 7)
        if item is None:
            break
        key, token, raw, attempts = item
        totals["attempted"] += 1
        source_totals = by_source[raw.source_name]
        source_totals["attempted"] += 1
        reset_minute_deferral()
        reset_section_progress()
        _retry_reason.set("classification_unavailable")
        try:
            # Keep a deterministic audit sample in the ordinary AI path.
            # This is a business-only pipeline, not an employment service.
            reason = clear_employment_reason(raw) if enabled("BUSINESS_PRESCREEN") else None
            if reason and int(key[:8], 16) % 10 != 0:
                status = "screened"
            else:
                status = process_one(raw)
        except Exception:
            q.finish(key, token, error="processing_exception", attempts=attempts)
            totals["errors"] += 1
            source_totals["errors"] += 1
            consecutive += 1
            log.exception("Candidate processing exception key=%s", key[:12])
        else:
            if status == "retry":
                advanced = section_progress() > 0
                reason = _retry_reason.get()
                retry_reasons[reason] += 1
                q.finish(key, token, error=reason, attempts=attempts, progress=advanced)
                log.info("Candidate deferred key=%s reason=%s progress=%s", key[:12], reason, advanced)
                totals["deferred"] += 1
                source_totals["deferred"] += 1
                if advanced:
                    log.info("Candidate retained with new verified sections=%s", section_progress())
                    consecutive = 0
                elif reason in {"document_incomplete", "document_oversize", "document_unavailable", "unsupported_quote", "request_oversize"}:
                    # Evidence limitations on a single document do not imply a provider outage.
                    consecutive = 0
                else:
                    consecutive += 1
                # Wait only after an observed minute-window exhaustion, with
                # no quota increases and at most two pauses per scan.
                if (
                    not primary_pacing_enabled()
                    and enabled("CANDIDATE_QUOTA_RECOVERY") and minute_deferral_seen()
                    and quota_pauses < 2 and time.monotonic() - started < 530
                    and totals["attempted"] < hard_cap
                ):
                    quota_pauses += 1
                    log.info("Quota recovery pause=%s seconds=62; other queued work resumes", quota_pauses)
                    time.sleep(62)
                    consecutive = 0
                    if not pressure:
                        healthy = 0
                    target = min(hard_cap, max(target, totals["attempted"] + 3))
            else:
                if status in {"review", "rejected", "screened"} and firm_notice_conflict(raw.title, raw.description or "", q.now().date()):
                    q.record_checkpoint("quality-conflict:" + key)
                q.finish(key, token, screened=(status == "screened"))
                totals[status] += 1
                source_totals[status] += 1
                consecutive = 0
                healthy += 1
        if adaptive:
            if consecutive:
                # One isolated provider deferral must not erase a successful
                # batch's progress. Two consecutive failures still shrink
                # the target and the existing three-failure breaker remains.
                if not pressure or consecutive >= 2:
                    healthy = 0
                if consecutive >= 2:
                    target = min(target, totals["attempted"] + 3)
            elif healthy >= 6:
                target = min(hard_cap, target + 6)
                healthy = 0
        # Circuit breaker across candidates, even if providers disagree.
        if consecutive >= 3:
            log.warning("Queue paused after three consecutive processing failures; pending work retained")
            break
    log.info("Queue retry categories %s", dict(retry_reasons))
    for source_name, summary in sorted(by_source.items()):
        log.info("Queue source yield source=%s outcomes=%s", source_name, dict(summary))
    return totals


def run_queued_scan():
    q.ensure_queue()
    if enabled("TYPED_QUEUE_RECOVERY"):
        log.info("Legacy queue retry migration rescheduled=%s", q.recover_legacy_deferrals())
    if enabled("SOURCE_INDEXED_EXTRACTION"):
        log.info("Indexed evidence retry migration rescheduled=%s", q.recover_indexed_deferrals())
    profiles = load_active_company_profiles(None)
    if enabled("QUEUE_PROCESS_ONLY"):
        found, added, discovery_errors = 0, 0, 0
    else:
        found, added, discovery_errors = discover(profiles)
    log.info("Queue priorities refreshed=%s", q.reprioritize_pending(profiles))
    log.info("Queue discovery found=%s enqueued=%s errors=%s", found, added, discovery_errors)
    totals = drain()
    log.info("Queue processing %s", totals)
    outstanding = q.counts()
    log.info("Queue outstanding states=%s", outstanding)
    if enabled("TYPED_QUEUE_RECOVERY"):
        log.info("Queue pending diagnostics %s", q.pending_diagnostics())
    if enabled("QUALITY_RECOVERY"):
        from app.quality_recovery import run_quality_recovery, run_positive_rechecks
        from app.intelligence.free_api_fallback import secondary_work
        # Primary classification runs first. Still allow one high-priority
        # previously positive recheck and small generic review when capacity
        # permits. No secondary call can bypass the shared daily cap.
        with secondary_work():
            restored, deferred_positive = run_positive_rechecks([p.company_id for p in profiles], limit=1)
            log.info("Previously positive rechecks restored=%s deferred=%s", restored, deferred_positive)
            if outstanding.get("PENDING", 0) <= 12:
                recovered, deferred_recovery = run_quality_recovery(limit=1)
                log.info("Post-scan recovery recovered=%s deferred=%s", recovered, deferred_recovery)
            else:
                log.info("Generic recovery postponed: primary pending=%s", outstanding.get("PENDING", 0))
    # Matching is independently retried by the existing backfill workflow.
    # Deferred classifications remain explicit; never count them as successes.
    if discovery_errors or totals["errors"] or totals["deferred"]:
        raise RuntimeError("Queue scan incomplete: discovery_errors=%s processing=%s; candidates retained" % (discovery_errors, totals))
