"""Regression tests for source-address extraction, private recovery and scheduling."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
import json

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import candidate_queue as q, local_match_shadow as local, workflow_recovery as scheduler
from app.intelligence import free_api_fallback as f, notice_sections as ns
from app.intelligence import gemini_client as gc, matching_engine as matching
from app.intelligence.eligibility import apply_match_eligibility
from app.intelligence.gap_evidence import normalize_match_gaps
from app.intelligence.schemas import CompanyMatch, OpportunityAnalysis
from app.models import CompanyOpportunityMatch
from app.schemas import RawOpportunity


def notice(**kw):
    return OpportunityAnalysis.model_validate(dict(
        decision="ACCEPT",confidence=90,reason="Evidence",opportunity_type="TENDER",
        status="ACTIVE",scope="Independent financial audit",
    ) | kw)


def setup_providers(monkeypatch, bodies):
    cfgs=[f.ProviderConfig(name=n,model="test",base_url=f"https://{n}.example.org",
                            api_key="fake",rpm=32,tpm=40000,rpd=100,tpd=1000000)
          for n in ("nvidia","groq")]
    monkeypatch.setenv("SECTIONAL_NOTICE_ANALYSIS","true")
    monkeypatch.delenv("AI_SECONDARY_BUDGET",raising=False)
    monkeypatch.setattr(f,"any_enabled",lambda:True)
    monkeypatch.setattr(f,"enabled_configs",lambda:cfgs)
    monkeypatch.setattr(f,"_structured_route",lambda *args:cfgs)
    monkeypatch.setattr(f,"_get_budget",lambda c:f.RequestBudget(c))
    monkeypatch.setattr(f,"_reserve_shared_budget",lambda *args:True)
    monkeypatch.setattr("app.beta_security.reserve_ai_attempt",lambda:None)
    calls=[]
    def sdk(**kw):
        def create(**args):
            provider=kw["base_url"].split("//")[1].split(".")[0]
            calls.append(provider)
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop",
                message=SimpleNamespace(content=json.dumps(bodies[provider])))],usage=None)
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr("openai.OpenAI",sdk)
    return calls


def test_indexed_provider_fallback_rejects_out_of_bounds_before_acceptance(monkeypatch):
    monkeypatch.setenv("SOURCE_INDEXED_EXTRACTION","true")
    calls=setup_providers(monkeypatch,{"nvidia":{"span_ids":[999]},"groq":{"span_ids":[1]}})
    source="Original eligibility: only registered firms. Deadline: 31 December 2026."
    cache={}
    client=gc.GeminiClient(gc.GeminiConfig(api_key="fake"))
    result=ns.section_packet(source,client,read=cache.get,write=cache.__setitem__)
    assert result==source and calls==["nvidia","groq"]
    assert list(cache.values())==[[source]]


def test_legacy_quote_validation_occurs_before_provider_acceptance(monkeypatch):
    monkeypatch.delenv("SOURCE_INDEXED_EXTRACTION",raising=False)
    calls=setup_providers(monkeypatch,{"nvidia":{"quotes":["Invented qualification"]},
                                      "groq":{"quotes":["Firms only."]}})
    source="Firms only. Deadline 31 December."
    cache={}
    client=gc.GeminiClient(gc.GeminiConfig(api_key="fake"))
    result=ns.section_packet(source,client,read=cache.get,write=cache.__setitem__)
    assert result=="Firms only." and calls==["nvidia","groq"]


def test_selection_is_strict_and_reuses_verified_legacy_cache(monkeypatch):
    monkeypatch.setenv("SECTIONAL_NOTICE_ANALYSIS","true")
    monkeypatch.setenv("SOURCE_INDEXED_EXTRACTION","true")
    token=ns._selection_size.set(2)
    try:
        assert ns.NoticeSectionSelection(span_ids=[2,1,2]).span_ids==[1,2]
        with pytest.raises(ValidationError):
            ns.NoticeSectionSelection(span_ids=["1"])
        with pytest.raises(ValidationError):
            ns.NoticeSectionSelection(span_ids=[0])
        with pytest.raises(ValidationError):
            ns.NoticeSectionSelection(span_ids=[3])
    finally:
        ns._selection_size.reset(token)
    source="Notice. Firms only. Deadline 31 December."
    cache={ns.section_key(source):["Firms only."]}
    client=SimpleNamespace(generate_structured=lambda *a,**kw:pytest.fail("Cached evidence already valid"))
    assert ns.section_packet(source,client,read=cache.get,write=cache.__setitem__)=="Firms only."


def test_invalid_legacy_cache_is_recovered_from_original_spans(monkeypatch):
    monkeypatch.setenv("SECTIONAL_NOTICE_ANALYSIS","true")
    monkeypatch.setenv("SOURCE_INDEXED_EXTRACTION","true")
    source="Notice. Firms only. Deadline 31 December."
    cache={ns.section_key(source):["Invented evidence"]}
    def select_spans(prompt,schema,**kw):
        assert schema is ns.NoticeSectionSelection
        return schema(span_ids=[1])
    result=ns.section_packet(source,SimpleNamespace(generate_structured=select_spans),
                             read=cache.get,write=cache.__setitem__)
    assert result==source and cache[ns.section_key(source,ns.INDEXED_VERSION)]==[source]
    assert cache[ns.section_key(source)]==["Invented evidence"]


def test_numbered_spans_cover_source_without_new_text():
    source=" ".join(f"Requirement {i}: all restrictions and exceptions apply." for i in range(120))
    spans=ns.source_spans(source)
    assert len(spans)>1
    assert all(span in source for span in spans)
    assert spans[0].startswith("Requirement 0:")
    assert spans[-1].endswith("exceptions apply.")
    assert all(a[-100:]==b[:100] for a,b in zip(spans,spans[1:]))
    assert all(len(span)<=640 for span in spans)
    assert f._completion_budget(f.ProviderConfig("nvidia","test","https://example.org","fake",32,40000,100,100000),
                                ns.NoticeSectionSelection,"public","","")==400


@pytest.mark.parametrize("category", ["unsupported_quote", "document_oversize"])
def test_one_time_indexed_retry_preserves_attempts_and_other_categories(monkeypatch, category):
    db_engine=create_engine("sqlite://")
    q.CandidateQueue.__table__.create(db_engine)
    q.ScanCheckpoint.__table__.create(db_engine)
    sessions=sessionmaker(bind=db_engine)
    monkeypatch.setattr(q,"SessionLocal",sessions)
    stamp=datetime(2026,12,15,20,tzinfo=timezone.utc)
    monkeypatch.setattr(q,"now",lambda:stamp)
    for i in range(3):
        q.enqueue(RawOpportunity("Issuer","Audit RFP","Source",f"https://example.org/{i}","Tender"))
    with sessions() as db:
        rows=list(db.scalars(select(q.CandidateQueue).order_by(q.CandidateQueue.key)))
        for i,row in enumerate(rows):
            row.next_attempt_at=stamp+timedelta(hours=3)
            row.last_error=category if i<2 else "quota_daily"
            row.attempts=5
        db.commit()
    assert q.recover_indexed_deferrals()==2
    assert q.recover_indexed_deferrals()==0
    assert q.pending_diagnostics()["ready"]==2
    with sessions() as db:
        assert all(row.attempts==5 for row in db.scalars(select(q.CandidateQueue)))


def test_identical_input_recovery_does_not_reuse_changed_evidence(monkeypatch):
    db_engine=create_engine("sqlite://")
    CompanyOpportunityMatch.__table__.create(db_engine)
    sessions=sessionmaker(bind=db_engine)
    monkeypatch.setattr(matching,"SessionLocal",sessions)
    p=matching.CompanyProfileInput(1,{"services":["audit"]},70)
    analysis=notice()
    match=CompanyMatch(company_id=1,score=90,match_strength="STRONG",
                       explanation="Technical fit",recommendation="Verify requirements")
    match=normalize_match_gaps(apply_match_eligibility(match,analysis),p.profile)
    fp=matching.build_match_fingerprint(company_profile=p.profile,opportunity=analysis,minimum_score=70)
    assert matching._persist_match(opportunity_id=1,profile=p,fingerprint=fp,match=match)
    assert not matching._persist_match(opportunity_id=1,profile=p,fingerprint="changed",
              match=None,error_reason="Company matching deferred: MODEL_UNAVAILABLE")
    changed=notice(scope="Road construction")
    new_fp=matching.build_match_fingerprint(company_profile=p.profile,opportunity=changed,minimum_score=70)
    assert matching.recover_unchanged_match(profile=p,opportunity_id=1,opportunity=changed,fingerprint=new_fp) is None
    recovered=matching.recover_unchanged_match(profile=p,opportunity_id=1,opportunity=analysis,fingerprint=fp)
    assert recovered==(match,True)
    with sessions() as db:
        row=db.scalar(select(CompanyOpportunityMatch))
        assert row.error_reason is None and row.match_fingerprint==fp


def test_identical_input_recovery_preserves_authoritative_feed_veto(monkeypatch):
    db_engine = create_engine("sqlite://")
    CompanyOpportunityMatch.__table__.create(db_engine)
    sessions = sessionmaker(bind=db_engine)
    monkeypatch.setattr(matching, "SessionLocal", sessions)
    profile = matching.CompanyProfileInput(1, {"services": ["audit"]}, 70)
    analysis = notice()
    match = CompanyMatch(company_id=1, score=90, match_strength="STRONG",
                         explanation="Technical fit", recommendation="Verify requirements")
    match = normalize_match_gaps(apply_match_eligibility(match, analysis), profile.profile)
    fingerprint = matching.build_match_fingerprint(
        company_profile=profile.profile, opportunity=analysis, minimum_score=70)
    assert matching._persist_match(opportunity_id=1, profile=profile,
                                   fingerprint=fingerprint, match=match)
    with sessions() as db:
        row = db.scalar(select(CompanyOpportunityMatch))
        row.qualifies_for_feed = False
        db.commit()
    assert not matching._persist_match(
        opportunity_id=1, profile=profile, fingerprint=fingerprint,
        match=None, error_reason="Company matching deferred: MODEL_UNAVAILABLE")
    assert matching.recover_unchanged_match(
        profile=profile, opportunity_id=1, opportunity=analysis,
        fingerprint=fingerprint) == (match, False)
    with sessions() as db:
        row = db.scalar(select(CompanyOpportunityMatch))
        assert row.score == 90 and not row.qualifies_for_feed
        assert row.error_reason is None


def test_local_priority_uses_current_company_input_and_not_old_scores(monkeypatch):
    db_engine=create_engine("sqlite://")
    local.LocalMatchShadow.__table__.create(db_engine)
    sessions=sessionmaker(bind=db_engine)
    p=matching.CompanyProfileInput(1,{"services":["audit"]},70)
    analysis=notice()
    fp=matching.build_match_fingerprint(company_profile=p.profile,opportunity=analysis,minimum_score=70)
    with sessions() as db:
        for company, fingerprint, score in [(1,fp,0.8),(2,fp,0.99)]:
            db.add(local.LocalMatchShadow(organization_id=company,opportunity_id=1,
                match_fingerprint=fingerprint,model_version=local.VERSION,similarity=score,
                assessment="UNVERIFIED",comparison="NEEDS_VERIFICATION",assessed_at=datetime.now(timezone.utc)))
        db.commit()
        assert local.current_rankings(db,[p],{1:analysis})=={(1,1):0.8}
        assert local.current_rankings(db,[p],{1:notice(scope="Different scope")})=={}


def test_full_population_ranking_metrics_handle_ties_and_unknowns():
    result=local.ranking_metrics([(0.7,"VERIFIED_POSITIVE"),(0.7,"VERIFIED_NEGATIVE"),
        (None,"VERIFIED_POSITIVE"),(0.1,"VERIFIED_NEGATIVE"),(0.99,"NEEDS_VERIFICATION")])
    assert result["labeled"]==4 and result["scored"]==3 and result["positives"]==2
    assert result["precision_at_positive_count"]==0.5
    assert result["recall_at_positive_count"]==0.5
    assert result["auc"]==0.75


NOW=datetime(2026,12,15,20,45,tzinfo=timezone.utc)


def fetch_state(scan_runs, discovery_runs=(), steps=None):
    steps=steps or {}
    def fetch(path):
        if path.startswith("/workflows/"):
            return {"workflow_runs":list(scan_runs if scheduler.SCAN in path else discovery_runs)}
        run_id=int(path.split("/")[2])
        return {"jobs":steps.get(run_id,[])}
    return fetch


def run(i,status="completed",updated=NOW):
    return {"id":i,"status":status,"updated_at":updated.isoformat()}


def actual_job(workflow,when=NOW,conclusion="failure"):
    name,step=scheduler.STEPS[workflow]
    return {"name":name,"steps":[{"name":step,"started_at":when.isoformat(),
                                    "conclusion":conclusion}]}


def test_scheduler_does_not_confuse_gate_success_with_ingestion():
    assert scheduler.decide(NOW,fetch_state([run(1)]))[0]==scheduler.SCAN
    assert scheduler.decide(NOW,fetch_state([run(1,"queued")]))[0] is None
    assert scheduler.decide(NOW,fetch_state([run(1)],steps={1:[actual_job(scheduler.SCAN)]}))[0]==scheduler.DISCOVERY
    assert scheduler.decide(NOW,fetch_state([run(1)],[run(2)],{
        1:[actual_job(scheduler.SCAN)],2:[actual_job(scheduler.DISCOVERY)]}))[0] is None


def test_scheduler_skips_active_discovery_and_recovers_missed_slot():
    recent={1:[actual_job(scheduler.SCAN)]}
    assert scheduler.decide(NOW,fetch_state([run(1)],[run(2,"in_progress")],recent))[0] is None
    old=NOW-timedelta(hours=3)
    assert scheduler.decide(NOW,fetch_state([run(1)],[run(2)],recent|{
        2:[actual_job(scheduler.DISCOVERY,when=old)]}))[0]==scheduler.DISCOVERY
    assert scheduler.decide(NOW,fetch_state([run(1)],steps={1:[actual_job(scheduler.SCAN,conclusion="skipped")]}))[0]==scheduler.SCAN


def test_oversized_indexed_packet_resumes_literal_pass(monkeypatch):
    monkeypatch.setenv("SECTIONAL_NOTICE_ANALYSIS","true")
    monkeypatch.setenv("SOURCE_INDEXED_EXTRACTION","true")
    monkeypatch.delenv("CANDIDATE_QUOTA_PACING",raising=False)
    monkeypatch.setattr(ns,"MAX_PACKET_CHARS",30)
    source="Firms only. " + "conditions " * 40
    cache={}
    calls=[]
    def generate(prompt,schema,**kwargs):
        calls.append(schema)
        if schema is ns.NoticeSectionSelection:
            return schema(span_ids=[1])
        return schema(quotes=["Firms only."])
    client=SimpleNamespace(generate_structured=generate)
    def run():
        return ns.section_packet(source,client,max_new=1,read=cache.get,write=cache.__setitem__)
    with pytest.raises(gc.GeminiResponseError) as failure:
        run()
    assert failure.value.retry_reason=="document_incomplete"
    assert run()==run()=="Firms only."
    assert calls==[ns.NoticeSectionSelection,ns.NoticeSectionEvidence]


def test_timeout_on_preferred_alternate_returns_to_primary(monkeypatch):
    from app.intelligence.gemini_diagnostics import GeminiDiagnostic
    primary, alternate="gemini-3.5-flash-lite","gemini-3.8-flash"
    monkeypatch.setenv("GEMINI_MATCH_RETRY_MODEL",alternate)
    monkeypatch.setattr(gc,"PROVIDER_CIRCUIT",type(gc.PROVIDER_CIRCUIT)())
    monkeypatch.setattr(gc,"classify_gemini_error",lambda exc:GeminiDiagnostic("TIMEOUT",504,True))
    monkeypatch.setattr("app.beta_security.reserve_ai_attempt",lambda:None)
    calls=[]
    def generate(**kw):
        calls.append(kw["model"])
        if kw["model"]==alternate:
            raise TimeoutError()
        return SimpleNamespace(usage_metadata=None)
    token=gc._matching_model_preference.set((primary,alternate,float("inf")))
    try:
        client=gc.GeminiClient(gc.GeminiConfig(api_key="test",model=primary),
            max_attempts=2,sleep=lambda _:None,
            client_factory=lambda **kw:SimpleNamespace(models=SimpleNamespace(generate_content=generate)))
        for _ in range(2):
            client._generate("example",config=None,operation="matching")
        assert calls==[alternate,primary,primary]
    finally:
        gc._matching_model_preference.reset(token)


@pytest.mark.parametrize("paced", ["true", "false"])
def test_refinement_recovers_invalid_prose_using_original_addresses(monkeypatch, paced):
    monkeypatch.setenv("CANDIDATE_QUOTA_PACING",paced)
    source="Only firms may apply. " + "public text "*70
    cache={}
    monkeypatch.setattr(ns,"MAX_PACKET_CHARS",300)
    def generate(prompt,schema,**kwargs):
        if schema is ns.NoticeSectionEvidence:
            assert paced=="false"
            raise gc.GeminiResponseError("invalid",retry_reason="structured_output")
        return schema(span_ids=[1])
    result=ns._collect([source],SimpleNamespace(generate_structured=generate),
                       True,4,cache.get,cache.__setitem__)
    assert result.startswith("Only firms may apply.") and result in source
    assert len(result)<=220
    assert ns._collect([source],None,True,0,cache.get,cache.__setitem__)==result


@pytest.mark.parametrize("category,status", [("TIMEOUT",504),("MODEL_UNAVAILABLE",503)])
def test_three_distinct_attempts_with_two_timeouts(monkeypatch,category,status):
    monkeypatch.setattr(f,"any_enabled",lambda:True)
    from app.intelligence.gemini_diagnostics import GeminiDiagnostic
    monkeypatch.setenv("MATCH_PRIMARY_FIRST","true")
    monkeypatch.setenv("GEMINI_MATCH_RETRY_MODEL","gemini-3.8-flash")
    monkeypatch.setattr(gc,"PROVIDER_CIRCUIT",type(gc.PROVIDER_CIRCUIT)())
    monkeypatch.setattr(gc,"classify_gemini_error",lambda exc:GeminiDiagnostic(category,status,True))
    monkeypatch.setattr("app.beta_security.reserve_ai_attempt",lambda:None)
    calls=[]
    def generate(**kw):
        calls.append(kw["model"])
        if len(calls)<3:
            raise TimeoutError()
        return SimpleNamespace(usage_metadata=None)
    client=gc.GeminiClient(gc.GeminiConfig(api_key="test",model="gemini-3.5-flash-lite"),
        max_attempts=3,sleep=lambda _:None,
        client_factory=lambda **kw:SimpleNamespace(models=SimpleNamespace(generate_content=generate)))
    client._generate("example",config=None,operation="matching")
    assert len(calls)==3 and set(calls)==gc.MATCH_RETRY_MODELS


def test_completed_large_packet_preserves_source_and_limit(monkeypatch):
    monkeypatch.setenv("CANDIDATE_QUOTA_PACING","true")
    for count in (6,15):
        source="".join(str(i).zfill(9)+" " for i in range(count*500))
        chunks=ns.sections(source)
        cache={ns.section_key(c):ns.source_spans(c) for c in chunks}
        def run():
            return ns._collect(chunks,None,False,0,cache.get,cache.__setitem__,refining=True)
        if count==6:
            assert run()==source
        else:
            with pytest.raises(gc.GeminiResponseError) as err:
                run()
            assert err.value.retry_reason=="document_oversize"
