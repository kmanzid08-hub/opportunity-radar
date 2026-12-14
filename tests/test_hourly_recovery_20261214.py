"""Regression cases for source-verified recovery and backoff."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from bs4 import BeautifulSoup
import pytest
from app.intelligence.notice_evidence import explicit_submission_date, flat_lot_submission_dates
from app import quality_recovery as recovery
from app.schemas import RawOpportunity

BK = "Bid submissions with a cover letter addressed to the Head of Procurement and Administration of Bank of Kigali Plc must be submitted not later than the 15th December 2026 at 5:30PM Kigali time"
AFR = "Proposal closing date for submission of proposals Wednesday December 16, 2026, 17:00 HRS CAT."
LOTS = """No. Tender description Tender Number Bid security Deadline for submission Date and time of bid opening
1 Supply of fittings for pipe connection and repair under framework contract 11.07.053/2447/G/NCB/26-27/DWPDSN-PSCM-MD/MMM/pn 7,800,000Frw 23/11/2026 10:30am 23/11/2026 10:30am
2 Supply of leak repair, screwed clamps and mechanical joints 11.07.053/2446/G/NCB/26-27/DWPDSN-PSCM-MD/MMM/pn 7,000,000Frw 24/11/2026 10:30am 24/11/2026 10:30am
1. WASAC Utility Ltd invites eligible bidders to submit bids for the above tenders."""
INDEX = """<main><h1>Procurement</h1>
<h3>Request for Proposals Development of the APAD Strategic Plan</h3>
<h3>Request for Quotations Construction services</h3>
<h3>Call for consultants Enterprise review</h3></main>"""

@pytest.mark.parametrize("body,expected", [(BK, date(2026,12,15)), (AFR, date(2026,12,16))])
def test_actual_submission_clause(body,expected):
    assert explicit_submission_date(body) == expected

def test_conflicting_deadlines_not_guessed():
    assert explicit_submission_date(BK + ". " + AFR) is None
    assert explicit_submission_date("Clarifications due Wednesday December 16, 2026") is None

def test_flattened_lot_dates_override_headline():
    assert flat_lot_submission_dates("Deadline 15 December 2026. " + LOTS) == (date(2026,11,23),date(2026,11,24))
    assert flat_lot_submission_dates(LOTS.replace("2 Supply", "3 Supply")) == ()
    assert flat_lot_submission_dates(LOTS + " Deadline extended.") == ()
    assert flat_lot_submission_dates(LOTS.replace("24/11/2026 10:30am", "TBA", 1)) == ()

def test_verified_procurement_index_is_not_a_notice(monkeypatch):
    soup = BeautifulSoup(INDEX, "html.parser")
    assert recovery.is_procurement_index(soup,"https://www.awf.org/about/procurement")
    assert not recovery.is_procurement_index(soup,"https://www.awf.org/about/procurement/individual-tender")
    assert not recovery.is_procurement_index(BeautifulSoup("<h1>Procurement</h1>","html.parser"),"https://www.awf.org/about/procurement")
    raw = RawOpportunity(None,"Procurement","AWF","https://www.awf.org/about/procurement")
    fetcher = SimpleNamespace(permitted=lambda url: True, web=SimpleNamespace(fetch=lambda *args: INDEX))
    marks=[]
    monkeypatch.setattr(recovery.q,"record_checkpoint",marks.append)
    assert recovery.run_quality_recovery(candidates=[("positive:164",raw)],fetcher=fetcher,
        analyze=lambda *a,**k: pytest.fail("Index must not use AI"),save=lambda *a: pytest.fail("Index must not be saved")) == (0,0)
    assert "quality-index:positive:164" in marks

def test_flattened_expired_lots_are_resolved_without_ai(monkeypatch):
    raw = RawOpportunity(None,"Invitation for bids","WASAC","https://example.org/jobs/1")
    fetcher=SimpleNamespace(permitted=lambda url: True,web=SimpleNamespace(fetch=lambda *a:"<main>"+LOTS+"</main>"))
    marks=[]
    monkeypatch.setattr(recovery.q,"record_checkpoint",marks.append)
    monkeypatch.setattr(recovery.q,"now",lambda:datetime(2026,12,14,tzinfo=timezone.utc))
    assert recovery.run_quality_recovery(candidates=[("wasac",raw)],fetcher=fetcher,
        analyze=lambda *a,**k:pytest.fail("Expired lots must not use AI"),save=lambda *a:pytest.fail("Expired lots must not be saved")) == (0,0)
    assert "quality-resolved:wasac" in marks

def test_backoff_distinguishes_missing_evidence_network_and_terminal_results():
    now=datetime(2026,12,14,8,tzinfo=timezone.utc)
    markers={}
    db=SimpleNamespace(get=lambda table,name: SimpleNamespace(completed_at=markers[name]) if name in markers else None)
    key="test"
    assert recovery.recovery_due(db,key,now)
    markers["quality-hold:"+key]=now-timedelta(hours=4)
    assert not recovery.recovery_due(db,key,now)
    assert recovery.recovery_due(db,key,now+timedelta(hours=20))
    markers.clear()
    markers["quality-network:"+key]=now-timedelta(hours=1)
    assert not recovery.recovery_due(db,key,now)
    assert recovery.recovery_due(db,key,now+timedelta(hours=2))
    markers.clear()
    markers["quality-index:"+key]=now-timedelta(days=20)
    assert not recovery.recovery_due(db,key,now,positive=True)
    markers.clear()
    markers["quality-resolved:"+key]=now-timedelta(days=1)
    assert not recovery.recovery_due(db,key,now,positive=True)
    assert recovery.recovery_due(db,key,now+timedelta(days=7),positive=True)
    assert not recovery.recovery_due(db,key,now+timedelta(days=7))

def test_ambiguous_deadline_gets_durable_hold(monkeypatch):
    raw=RawOpportunity(None,"Consultancy","Example","https://example.org/a","An actual consultancy assignment has no unique submission deadline. "+("Terms and conditions. "*6))
    marks=[]
    monkeypatch.setattr(recovery,"fresh_notice",lambda old,fetcher:raw)
    monkeypatch.setattr(recovery.q,"record_checkpoint",marks.append)
    assert recovery.run_quality_recovery(candidates=[("test",raw)],fetcher=object(),analyze=lambda *a,**kw:pytest.fail("Do not spend AI on ambiguity")) == (0,1)
    assert "quality-hold:test" in marks
    assert "quality-recovered:test" not in marks
