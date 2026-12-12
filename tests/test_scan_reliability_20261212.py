"""Regression cases from the Dec 12 production failures."""
from datetime import date, datetime, timezone
from types import SimpleNamespace
from bs4 import BeautifulSoup
import pytest
from pydantic import ValidationError

from app.intelligence.notice_evidence import explicit_submission_date, table_submission_dates
from app.intelligence.notice_sections import compact_excerpts, NoticeSectionEvidence
from app.intelligence.claim_normalization import normalize_opportunity_claims
from app.intelligence.schemas import OpportunityAnalysis
from app.intelligence import free_api_fallback as fallback
from app import quality_recovery as recovery
from app.schemas import RawOpportunity

TODAY = date(2026, 12, 12)
LOT_TABLE = """
<table><tr><th>Tender description</th><th>Tender Number</th><th>Bid security</th>
<th>Deadline for submission</th><th>Date and time of bid opening</th></tr>
<tr><td>Pipe fittings</td><td>A</td><td>7,800,000 Frw</td><td>23/11/2026 10:30am</td><td>23/11/2026 11am</td></tr>
<tr><td>Flow meters</td><td>B</td><td>2,700,000 Frw</td><td>24/11/2026 10:30am</td><td>24/11/2026 11am</td></tr></table>
"""

@pytest.mark.parametrize("body,expected", [
    ("Submission deadline December 16,2026, at 11:00AM Opening date time December 16,2026, at 11:30AM", date(2026,12,16)),
    ("Bids shall be submitted in hard copy to DUHAMIC-ADRI Head Office, located in Niboye Sector, Kicukiro District, no later than 16 December 2026 at 11:00 AM.", date(2026,12,16)),
    ("Interested bidders shall submit their bids not later than 18th December 2026 at rwanda.bid@example.org", date(2026,12,18)),
])
def test_live_submission_formats(body, expected):
    assert explicit_submission_date(body) == expected

def test_prose_conflicting_dates_are_not_resolved():
    assert explicit_submission_date("Submission deadline December 16,2026. Interested bidders shall submit their bids not later than 18th December 2026.") is None
    assert explicit_submission_date("Bid opening: 16 December 2026. Clarifications by 15 December 2026.") is None

def test_lot_deadlines_ignore_headline_and_opening_dates():
    soup = BeautifulSoup("<h1>Deadline 15-12-2026</h1>" + LOT_TABLE, "html.parser")
    assert table_submission_dates(soup) == (date(2026,11,23), date(2026,11,24))
    assert max(table_submission_dates(soup)) < TODAY
    broken = BeautifulSoup(LOT_TABLE.replace("24/11/2026 10:30am", "To be announced"), "html.parser")
    assert table_submission_dates(broken) == ()

def test_lot_recovery_does_not_promote_expired_schedule(monkeypatch):
    old = RawOpportunity(None,"Invitation for Bids","example.org","https://example.org/tender", "old headline")
    fetcher = SimpleNamespace(permitted=lambda url: True, web=SimpleNamespace(fetch=lambda *args: LOT_TABLE))
    monkeypatch.setattr(recovery.q,"now",lambda: datetime(2026,12,12,tzinfo=timezone.utc))
    marks = []
    monkeypatch.setattr(recovery.q,"record_checkpoint",marks.append)
    assert recovery.run_quality_recovery(candidates=[("old",old)],fetcher=fetcher,
        analyze=lambda *args, **kw: pytest.fail("Expired lots must not be analyzed"),
        save=lambda *args: pytest.fail("Expired lots must not be saved")) == (0,0)
    assert "quality-resolved:old" in marks

def base():
    return dict(decision="REVIEW", confidence=60, reason="Needs review", opportunity_type="UNKNOWN", status="UNKNOWN")

def test_known_misplaced_fields_recovered_only_when_nonconflicting():
    raw = base() | {"bidder_eligibility":{"experience_requirements":["Five years"],"submission_method":"Hard copy"}}
    model = OpportunityAnalysis.model_validate(normalize_opportunity_claims(raw,"OpportunityAnalysis"))
    assert model.experience_requirements == ["Five years"]
    assert model.submission_method == "Hard copy"
    assert model.bidder_eligibility.status.value == "UNSPECIFIED"
    raw["submission_method"] = "Email"
    with pytest.raises(ValidationError):
        OpportunityAnalysis.model_validate(normalize_opportunity_claims(raw,"OpportunityAnalysis"))

def test_excerpt_compaction_preserves_unique_requirements():
    quotes = ["Licensed firms only", "Licensed firms only. Five years required.", "Deadline: 15 December 2026", "Licensed firms only"]
    packet = compact_excerpts(quotes)
    assert packet == "Licensed firms only. Five years required.\n---\nDeadline: 15 December 2026"

def test_completion_budget_adapts_without_trimming_source():
    cfg = fallback.ProviderConfig(name="groq", model="test", base_url="https://example.org", api_key="test", rpm=25, tpm=7000, rpd=900, tpd=180000)
    # Input reservation 5300: a 2000-token output allowance would not fit.
    p = "x" * 15900
    allowance = fallback._completion_budget(cfg, OpportunityAnalysis, p, "", "")
    assert allowance == 1700
    assert fallback._reserve_usage(p,"","",allowance) == cfg.tpm
    assert fallback._completion_budget(cfg, NoticeSectionEvidence, "public", "", "") == 1500

def test_positive_recheck_selection_deduplicates_and_excludes_expired(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.models import Opportunity, CompanyOpportunityMatch, AIOpportunityAnalysis
    from app import candidate_queue as q
    engine = create_engine("sqlite://")
    for table in (Opportunity.__table__, CompanyOpportunityMatch.__table__, AIOpportunityAnalysis.__table__, q.ScanCheckpoint.__table__):
        table.create(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(q, "SessionLocal", sessions)
    stamp = datetime(2026,12,12,tzinfo=timezone.utc)
    monkeypatch.setattr(q,"now",lambda: stamp)
    with sessions() as db:
        for i,d in ((1,date(2026,12,15)),(2,date(2026,11,30)),(3,date(2026,12,16)),(4,date(2026,12,17))):
            db.add(Opportunity(id=i,title=f"Tender {i}",category="TENDER",source_name="Example",
                source_url=f"https://example.org/{i}",deadline=d,is_expired=False))
            for company in (1,2):
                db.add(CompanyOpportunityMatch(organization_id=company,opportunity_id=i,
                    minimum_score=70,qualifies_for_feed=True,match_fingerprint="x",matched_at=stamp))
        valid = OpportunityAnalysis(decision="ACCEPT", confidence=90, reason="Evidence", title="Tender 3", summary="Audit", opportunity_type="TENDER",status="ACTIVE")
        db.add(AIOpportunityAnalysis(source_url="https://example.org/3",opportunity_id=3,raw_title="Tender 3",source_name="Example",content_fingerprint="x",analysis_data=valid.model_dump(mode="json"),analyzed_at=stamp))
        db.add(q.ScanCheckpoint(name="quality-retry:positive:4",completed_at=stamp))
        db.commit()
    rows = recovery.pending_positive_rechecks([1,2],limit=5)
    assert [key for key, _ in rows] == ["positive:1"]
