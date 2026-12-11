"""Read-only recent publisher quality statistics from stored public analyses."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from sqlalchemy import select
from app.database import SessionLocal
from app.models import AIOpportunityAnalysis, CompanyOpportunityMatch
from app.intelligence.opportunity_pipeline import opportunity_quality_status, OpportunityProcessingStatus
from app.intelligence.schemas import OpportunityAnalysis


def domain_of(url):
    host = (urlsplit(url or "").hostname or "").casefold()
    return host.removeprefix("www.")


def quality_score(*, samples, verified, relevant, authority, freshness, reliability):
    # Shrink small samples toward a neutral prior. Avoid suppressing new sites.
    yield_rate = (verified + 2) / (samples + 4)
    relevance_rate = (relevant + 2) / (samples + 4)
    return round(100 * (0.30 * yield_rate + 0.30 * relevance_rate +
                        0.15 * authority + 0.15 * freshness + 0.10 * reliability), 2)


def recent_yield():
    cutoff = datetime.now(timezone.utc) - timedelta(days=30)
    counts = defaultdict(lambda: dict(samples=0, verified=0, relevant=0, fresh=0))
    with SessionLocal() as db:
        records = list(db.scalars(select(AIOpportunityAnalysis).where(
            AIOpportunityAnalysis.workspace_id.is_(None),
            AIOpportunityAnalysis.analyzed_at >= cutoff,
            AIOpportunityAnalysis.analysis_data.is_not(None),
        ).order_by(AIOpportunityAnalysis.analyzed_at.desc()).limit(2000)))
        ids = {row.opportunity_id for row in records if row.opportunity_id}
        # Only use aggregate qualifying signals, never client text or feedback.
        qualified = set(db.scalars(select(CompanyOpportunityMatch.opportunity_id).where(
            CompanyOpportunityMatch.opportunity_id.in_(ids),
            CompanyOpportunityMatch.qualifies_for_feed.is_(True),
            CompanyOpportunityMatch.error_reason.is_(None),
            CompanyOpportunityMatch.matched_at >= cutoff,
        ))) if ids else set()
        today = datetime.now(timezone.utc).date()
        seen = set()
        for row in records:
            domain = domain_of(row.source_url)
            key = (domain, row.opportunity_id or row.content_fingerprint)
            if not domain or key in seen:
                continue
            seen.add(key)
            try:
                analysis = OpportunityAnalysis.model_validate(row.analysis_data)
            except (TypeError, ValueError):
                continue
            stats = counts[domain]
            stats["samples"] += 1
            if opportunity_quality_status(analysis) is OpportunityProcessingStatus.VERIFIED:
                stats["verified"] += 1
                stats["relevant"] += int(row.opportunity_id in qualified)
                stats["fresh"] += int(bool(analysis.deadline and analysis.deadline >= today))
    return counts


def rank_sources(sources, limit, stats):
    # Preserve half of the original fair-rotation slots. Reserve the other
    # half for measured quality, with procurement hints for unseen publishers.
    from app.candidate_prescreen import business_source_order
    base = business_source_order(sources, limit)
    if not stats:
        return base
    def score(source):
        entry = stats.get(domain_of(source.monitor_url), {})
        n = entry.get("samples", 0)
        authority = 1.0 if source.source_role == "AUTHORITATIVE" else 0.5
        freshness = (entry.get("fresh", 0) + 2) / (n + 4)
        reliability = max(0, 1 - (source.consecutive_failures or 0) / 7)
        return quality_score(samples=n, verified=entry.get("verified", 0),
                             relevant=entry.get("relevant", 0), authority=authority,
                             freshness=freshness, reliability=reliability)
    chosen = sorted(sources, key=score, reverse=True)[:limit//2]
    selected = {s.id for s in chosen}
    chosen.extend(s for s in sources if s.id not in selected)
    return chosen[:limit]
