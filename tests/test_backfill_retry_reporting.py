import logging
from types import SimpleNamespace

from app import backfill_matches


def test_failed_matches_are_reported_as_pending(monkeypatch, caplog):
    status = backfill_matches.CompanyMatchProcessingStatus
    outcomes = {
        1: [
            SimpleNamespace(status=status.ERROR, qualifies_for_feed=False),
            SimpleNamespace(status=status.ERROR, qualifies_for_feed=False),
        ],
        2: [SimpleNamespace(status=None, qualifies_for_feed=True)],
    }
    monkeypatch.setattr(
        backfill_matches, "match_verified_opportunity",
        lambda opportunity_id, **kwargs: outcomes[opportunity_id],
    )
    monkeypatch.setattr(backfill_matches, "triage_verified_opportunity", lambda *args, **kwargs: None)

    with caplog.at_level(logging.INFO, logger=backfill_matches.log.name):
        backfill_matches._process_batch([1, 2, 3], limit=2, profiles=[])

    assert "processed=1 qualifying_matches=1 errors=2 remaining=2 attempted=2 retry_needed=1" in caplog.text


def test_triage_exception_leaves_notice_pending(monkeypatch, caplog):
    monkeypatch.setattr(backfill_matches, "match_verified_opportunity", lambda *args, **kwargs: [])

    def fail_triage(*args, **kwargs):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(backfill_matches, "triage_verified_opportunity", fail_triage)

    with caplog.at_level(logging.INFO, logger=backfill_matches.log.name):
        backfill_matches._process_batch([1], limit=1, profiles=[])

    assert "processed=0 qualifying_matches=0 errors=1 remaining=1 attempted=1 retry_needed=1" in caplog.text
