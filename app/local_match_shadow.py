"""Offline, non-authoritative semantic matching.

Model weights are downloaded in a separate credential-free step. Inference
runs on CPU with cached weights; no company text, prompts, or vectors leave
the runner. Shadow results never create, overwrite or qualify a production
CompanyOpportunityMatch. Similarity is not a bid score or eligibility proof.
"""
from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import logging
from math import sqrt, isfinite
import os

from sqlalchemy import DateTime, Float, Integer, String, select, or_, inspect
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base, SessionLocal, engine
from app.intelligence.eligibility import individual_only_conflict
from app.intelligence.match_store import match_is_current
from app.intelligence.matching_engine import build_match_fingerprint, load_active_company_profiles, _match_from_record
from app.intelligence.opportunity_pipeline import load_canonical_analyses, opportunity_quality_status, OpportunityProcessingStatus
from app.models import CompanyOpportunityMatch, Opportunity

log = logging.getLogger(__name__)
MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
VERSION = "local-semantic-shadow-v1"


class LocalMatchShadow(Base):
    __tablename__ = "company_match_shadow"
    organization_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    opportunity_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    match_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    model_version: Mapped[str] = mapped_column(String(100), nullable=False)
    similarity: Mapped[float | None] = mapped_column(Float)
    assessment: Mapped[str] = mapped_column(String(32), nullable=False)
    comparison: Mapped[str] = mapped_column(String(32), nullable=False)
    assessed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


def model_cache_dir():
    return os.getenv("LOCAL_MATCH_MODEL_CACHE", ".cache/local-matching-model")


def load_model(*, offline):
    from fastembed import TextEmbedding
    return TextEmbedding(model_name=MODEL, cache_dir=model_cache_dir(),
                         threads=2, local_files_only=offline,
                         providers=["CPUExecutionProvider"])


def warm_model():
    # Public synthetic text only. Do not import or query production records.
    model = load_model(offline=False)
    vectors = list(model.embed(["Independent financial audit", "External assurance engagement"]))
    if len(vectors) != 2 or not len(vectors[0]):
        raise RuntimeError("Local embedding smoke test failed")
    log.info("Local model weights ready model=%s dimensions=%s", MODEL, len(vectors[0]))


def text_units(values):
    """Split long fields into bounded fragments rather than silently truncate."""
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple)):
        return []
    result = []
    for value in values:
        if not isinstance(value, str):
            continue
        words = value.split()
        # Model's sentence context is small. Preserve order and overlap.
        start = 0
        while start < len(words):
            unit = " ".join(words[start:start+80])
            if unit and unit not in result:
                result.append(unit)
            if start + 80 >= len(words):
                break
            start += 65
    return result


def profile_units(profile):
    # Preferences are not evidence. Use stated capabilities/experience only;
    # never confuse buyer names or preferred geography with proven services.
    groups = [profile.get("description"), profile.get("services"),
              profile.get("capabilities"), profile.get("areas_of_expertise")]
    experience = profile.get("experience")
    if isinstance(experience, dict):
        groups.extend(experience.get(k) for k in
                      ("assignment_types", "relevant_experience", "track_record"))
    return list(dict.fromkeys(unit for group in groups for unit in text_units(group)))


def notice_units(analysis):
    groups = [analysis.scope, analysis.services_required, analysis.deliverables]
    units = list(dict.fromkeys(unit for group in groups for unit in text_units(group)))
    # Summary is a fallback, not an additional repeated vote.
    return units or text_units(analysis.summary)


def cosine(left, right):
    a = sqrt(sum(float(x)*float(x) for x in left))
    b = sqrt(sum(float(x)*float(x) for x in right))
    if not a or not b or len(left) != len(right):
        return 0.0
    return max(-1.0, min(1.0, sum(float(x)*float(y) for x,y in zip(left,right))/(a*b)))


def local_assessment(profile, analysis, embed):
    if individual_only_conflict(analysis):
        return None, "APPLICANT_CONFLICT"
    left, right = profile_units(profile), notice_units(analysis)
    if not left or not right:
        return None, "INSUFFICIENT_EVIDENCE"
    # Bound inference cost. Overlong profiles/notices require human or full
    # semantic review instead of using a partial score as a decision.
    if len(left) > 96 or len(right) > 48:
        return None, "REVIEW_REQUIRED"
    company_vectors, notice_vectors = embed(tuple(left)), embed(tuple(right))
    if len(company_vectors) != len(left) or len(notice_vectors) != len(right):
        raise RuntimeError("Local model did not return complete vectors")
    values = [max(cosine(n, c) for c in company_vectors) for n in notice_vectors]
    if not all(isfinite(value) for value in values):
        return None, "REVIEW_REQUIRED"
    return round(sum(values)/len(values), 6), "UNVERIFIED"


def comparison_auc(rows):
    """Compare ranking against current verified decisions only; not calibration."""
    positives = [score for score, label in rows if label == "VERIFIED_POSITIVE" and score is not None]
    negatives = [score for score, label in rows if label == "VERIFIED_NEGATIVE" and score is not None]
    if not positives or not negatives:
        return None
    return round(sum((p > n) + 0.5*(p == n) for p in positives for n in negatives)
                 /(len(positives)*len(negatives)), 4)


def ranking_metrics(rows):
    """Diagnostic agreement with verified decisions, not independent accuracy.

    Evaluate every labeled comparison in the selected population. Do not
    fit or promote a threshold from these observations.
    """
    labeled = [(score,label) for score,label in rows
               if label in {"VERIFIED_POSITIVE","VERIFIED_NEGATIVE"}]
    available = [(score,label) for score,label in labeled if score is not None]
    positives = sum(label == "VERIFIED_POSITIVE" for _,label in labeled)
    k = positives
    ranked = sorted(available,key=lambda pair:pair[0],reverse=True)
    # Ties at the boundary receive fractional credit; ordering by DB id
    # must not artificially inflate ranking quality.
    if k and ranked:
        size = min(k,len(ranked))
        cutoff = ranked[size-1][0]
        above = [(score,label) for score,label in ranked if score > cutoff]
        tied = [(score,label) for score,label in ranked if score == cutoff]
        hits = (sum(label == "VERIFIED_POSITIVE" for _,label in above)
                + (size-len(above))*sum(label == "VERIFIED_POSITIVE" for _,label in tied)/len(tied))
        precision = round(hits/size,4)
        recall = round(hits/k,4)
    else:
        precision = recall = None
    return {"labeled":len(labeled), "scored":len(available),
            "positives":positives, "auc":comparison_auc(available),
            "precision_at_positive_count":precision, "recall_at_positive_count":recall}


def current_rankings(db, profiles, analyses):
    """Use only same-company, exact current-fingerprint provisional results."""
    if not profiles or not analyses or not inspect(db.get_bind()).has_table(LocalMatchShadow.__tablename__):
        return {}
    company = {p.company_id:p for p in profiles}
    rows = db.scalars(select(LocalMatchShadow).where(
        LocalMatchShadow.organization_id.in_(company),
        LocalMatchShadow.opportunity_id.in_(analyses),
        LocalMatchShadow.model_version == VERSION,
        LocalMatchShadow.assessment == "UNVERIFIED",
        LocalMatchShadow.similarity.is_not(None),
    ))
    result = {}
    for row in rows:
        p = company[row.organization_id]
        analysis = analyses.get(row.opportunity_id)
        if analysis is None or not isfinite(row.similarity):
            continue
        if row.match_fingerprint == build_match_fingerprint(
            company_profile=p.profile, opportunity=analysis, minimum_score=p.minimum_score):
            result[(row.organization_id,row.opportunity_id)] = row.similarity
    return result


def main():
    logging.basicConfig(level=logging.INFO)
    profiles = load_active_company_profiles(None)
    if not profiles:
        log.info("Local matching shadow: no active profiles")
        return
    stamp = datetime.now(timezone.utc)
    LocalMatchShadow.__table__.create(bind=engine, checkfirst=True)
    with SessionLocal() as db:
        notices = list(db.scalars(select(Opportunity).where(
            Opportunity.workspace_id.is_(None), Opportunity.is_expired.is_(False),
            or_(Opportunity.deadline.is_(None), Opportunity.deadline >= stamp.date()),
        ).order_by(Opportunity.deadline.asc().nulls_last(), Opportunity.id.asc()).limit(500)))
        ids = {n.id for n in notices}
        analyses = load_canonical_analyses(db, ids)
        existing = {(r.organization_id,r.opportunity_id):r for r in db.scalars(
            select(CompanyOpportunityMatch).where(
                CompanyOpportunityMatch.opportunity_id.in_(ids),
                CompanyOpportunityMatch.organization_id.in_([p.company_id for p in profiles]),
            ))} if ids else {}
        stale, positive, negative = [], [], []
        for n in notices:
            analysis = analyses.get(n.id)
            if analysis is None or opportunity_quality_status(analysis) is not OpportunityProcessingStatus.VERIFIED:
                continue
            for p in profiles:
                record = existing.get((p.company_id, n.id))
                fingerprint = build_match_fingerprint(company_profile=p.profile, opportunity=analysis,
                                                      minimum_score=p.minimum_score)
                pair = (p, n.id, analysis, fingerprint)
                if record is None or not match_is_current(record, profile=p, analysis=analysis) or _match_from_record(record) is None:
                    stale.append(pair + ("NEEDS_VERIFICATION",))
                elif record.qualifies_for_feed:
                    positive.append(pair + ("VERIFIED_POSITIVE",))
                else:
                    negative.append(pair + ("VERIFIED_NEGATIVE",))
    # Evaluate the complete current labeled population for a small tenant set;
    # bounded for larger deployments. Report coverage, not sample accuracy.
    selected = stale[:64] + positive[:128] + negative[:256]
    if not selected:
        log.info("Local matching shadow: no verified notices")
        return
    model = load_model(offline=True)

    @lru_cache(maxsize=128)
    def embed(units):
        # No vectors or text are persisted, and no inference endpoint is used.
        return tuple(tuple(float(v) for v in vector) for vector in model.embed(list(units), batch_size=16))

    comparisons = []
    by_company = {}
    count = unavailable = 0
    with SessionLocal() as db:
        for profile, opportunity_id, analysis, fingerprint, comparison in selected:
            score, assessment = local_assessment(profile.profile, analysis, embed)
            row = db.get(LocalMatchShadow, (profile.company_id, opportunity_id))
            if row is None:
                row = LocalMatchShadow(organization_id=profile.company_id, opportunity_id=opportunity_id)
                db.add(row)
            row.match_fingerprint = fingerprint
            row.model_version = VERSION
            row.similarity = score
            row.assessment = assessment
            row.comparison = comparison
            row.assessed_at = stamp
            comparisons.append((score, comparison))
            by_company.setdefault(profile.company_id, []).append((score,comparison))
            count += 1
            unavailable += score is None
        db.commit()
    log.info("Local matching shadow evaluated=%s unresolved_sample=%s verified_positive_sample=%s "
             "verified_negative_sample=%s no_similarity=%s comparison_auc=%s; no feed decisions changed",
             count, min(64,len(stale)), min(128,len(positive)), min(256,len(negative)),
             unavailable, comparison_auc(comparisons))
    log.info("Local matching population unresolved=%s positive=%s negative=%s comparison=%s",
             len(stale),len(positive),len(negative),ranking_metrics(comparisons))
    for company_id, rows in sorted(by_company.items()):
        log.info("Local matching comparison company=%s metrics=%s",company_id,ranking_metrics(rows))


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO)
    if "--warm-model" in sys.argv:
        warm_model()
    else:
        main()
