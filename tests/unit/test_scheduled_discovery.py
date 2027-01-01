from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import scheduled_discovery
from app.core.config import SettingsError


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _prepare_job(
    monkeypatch: pytest.MonkeyPatch,
    *,
    now: datetime,
    last_success: datetime | None,
) -> tuple[Mock, Mock]:
    run_discovery = Mock(return_value={
        "added_sources": 1,
        "queries_executed": 1,
        "failed_queries": 0,
    })
    record_success = Mock()
    clock = Mock(
        side_effect=(now, now + timedelta(minutes=1))
    )

    monkeypatch.setattr(
        scheduled_discovery,
        "_last_success",
        Mock(return_value=last_success),
    )
    monkeypatch.setattr(
        scheduled_discovery,
        "_utc_now",
        clock,
    )
    monkeypatch.setattr(
        scheduled_discovery,
        "run_source_discovery",
        run_discovery,
    )
    monkeypatch.setattr(
        scheduled_discovery,
        "_discovery_countries",
        lambda: ["Rwanda"],
    )
    monkeypatch.setattr(
        scheduled_discovery,
        "_record_success",
        record_success,
    )

    return run_discovery, record_success


def test_scheduled_not_forced_and_not_due_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 8, 5, 8, tzinfo=timezone.utc)
    monkeypatch.delenv(
        scheduled_discovery.FORCE_SETTING,
        raising=False,
    )
    run_discovery, record_success = _prepare_job(
        monkeypatch,
        now=now,
        last_success=now - timedelta(hours=5),
    )

    assert scheduled_discovery.main() == 0
    run_discovery.assert_not_called()
    record_success.assert_not_called()


def test_scheduled_not_forced_and_due_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 8, 5, 8, tzinfo=timezone.utc)
    monkeypatch.setenv(
        scheduled_discovery.FORCE_SETTING,
        "false",
    )
    run_discovery, record_success = _prepare_job(
        monkeypatch,
        now=now,
        last_success=now - timedelta(days=6),
    )

    assert scheduled_discovery.main() == 0
    run_discovery.assert_called_once_with(country="Rwanda")
    record_success.assert_called_once_with(
        now + timedelta(minutes=1)
    )


def test_manual_forced_and_not_due_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 8, 5, 8, tzinfo=timezone.utc)
    monkeypatch.setenv(
        scheduled_discovery.FORCE_SETTING,
        " YeS ",
    )
    run_discovery, _ = _prepare_job(
        monkeypatch,
        now=now,
        last_success=now - timedelta(minutes=5),
    )

    assert scheduled_discovery.main() == 0
    run_discovery.assert_called_once_with(country="Rwanda")


def test_forced_success_updates_last_run_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 8, 5, 8, tzinfo=timezone.utc)
    completed_at = now + timedelta(minutes=1)
    monkeypatch.setenv(
        scheduled_discovery.FORCE_SETTING,
        "on",
    )
    _, record_success = _prepare_job(
        monkeypatch,
        now=now,
        last_success=now,
    )

    assert scheduled_discovery.main() == 0
    record_success.assert_called_once_with(completed_at)


@pytest.mark.parametrize(
    "value",
    ["1", "true", "yes", "on", " TRUE ", "\tOn\n"],
)
def test_force_true_values_are_supported(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    monkeypatch.setenv(
        scheduled_discovery.FORCE_SETTING,
        value,
    )

    assert scheduled_discovery._force_discovery_enabled() is True


@pytest.mark.parametrize(
    "value",
    ["0", "false", "no", "off", " FALSE ", "\tOff\n"],
)
def test_force_false_values_are_supported(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    monkeypatch.setenv(
        scheduled_discovery.FORCE_SETTING,
        value,
    )

    assert scheduled_discovery._force_discovery_enabled() is False


def test_invalid_force_value_fails_before_database_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        scheduled_discovery.FORCE_SETTING,
        "sometimes",
    )
    last_success = Mock()
    monkeypatch.setattr(
        scheduled_discovery,
        "_last_success",
        last_success,
    )

    with pytest.raises(
        SettingsError,
        match="FORCE_WEBSITE_DISCOVERY must be one of",
    ):
        scheduled_discovery.main()

    last_success.assert_not_called()


def test_workflow_discovers_daily_and_can_be_forced_explicitly() -> None:
    workflow = (
        PROJECT_ROOT
        / ".github"
        / "workflows"
        / "website-discovery.yml"
    ).read_text(encoding="utf-8")

    assert 'cron: "41 */2 * * *"' in workflow
    assert 'DISCOVERY_SHARDED:' in workflow
    assert "workflow_dispatch:" in workflow
    assert "FORCE_WEBSITE_DISCOVERY:" in workflow
    assert "github.event_name == 'workflow_dispatch'" in workflow
    assert "[run-discovery]" in workflow


def test_countries_include_markets_from_both_active_companies(
    monkeypatch: pytest.MonkeyPatch, isolated_session_factory
) -> None:
    from app.models import Organization, OpportunityPreference

    monkeypatch.setattr(scheduled_discovery, "SessionLocal", isolated_session_factory)
    with isolated_session_factory() as db:
        audit = Organization(name="UT CPA LTD", country="Rwanda", is_active=True)
        consulting = Organization(name="UT CONSULTING LTD", country="Rwanda", is_active=True)
        dormant = Organization(name="Dormant Company", country="Kenya", is_active=False)
        db.add_all([audit, consulting, dormant])
        db.flush()
        db.add_all([
            OpportunityPreference(organization_id=audit.id, countries=["Rwanda", "Uganda"]),
            OpportunityPreference(organization_id=consulting.id, countries=["Rwanda", "Tanzania"]),
        ])
        db.commit()
    assert scheduled_discovery._discovery_countries() == [
        "Rwanda", "Uganda", "Tanzania"
    ]


def test_previous_kigali_day_runs_even_if_less_than_24_hours_ago(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 06:00 Kigali after a 07:00 Kigali scan on the PREVIOUS day.
    now = datetime(2026, 11, 14, 4, tzinfo=timezone.utc)
    previously = datetime(2026, 11, 13, 5, tzinfo=timezone.utc)
    monkeypatch.delenv(scheduled_discovery.FORCE_SETTING, raising=False)
    run_discovery, _ = _prepare_job(
        monkeypatch, now=now, last_success=previously
    )
    assert scheduled_discovery.main() == 0
    run_discovery.assert_called_once_with(country="Rwanda")


def test_same_kigali_day_does_not_run_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 11, 14, 4, tzinfo=timezone.utc)
    previously = datetime(2026, 11, 14, 1, tzinfo=timezone.utc)
    monkeypatch.delenv(scheduled_discovery.FORCE_SETTING, raising=False)
    run_discovery, _ = _prepare_job(
        monkeypatch, now=now, last_success=previously
    )
    assert scheduled_discovery.main() == 0
    run_discovery.assert_not_called()


def test_all_failed_brave_queries_do_not_advance_success_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(scheduled_discovery.FORCE_SETTING, "true")
    run_discovery, record_success = _prepare_job(
        monkeypatch,
        now=datetime(2026, 11, 14, 4, tzinfo=timezone.utc),
        last_success=None,
    )
    run_discovery.return_value = {
        "queries_executed": 4,
        "failed_queries": 4,
        "added_sources": 0,
    }
    with pytest.raises(RuntimeError, match="no search query completed"):
        scheduled_discovery.main()
    record_success.assert_not_called()


def test_three_hour_rotation_is_idempotent_and_preserves_daily_budget(
    monkeypatch: pytest.MonkeyPatch, isolated_session_factory
) -> None:
    from app.models import AutomationJobState

    monkeypatch.setenv("DISCOVERY_SHARDED", "true")
    monkeypatch.setenv("FORCE_WEBSITE_DISCOVERY", "false")
    monkeypatch.setattr(
        scheduled_discovery, "SessionLocal", isolated_session_factory
    )
    when = datetime(2026, 11, 18, 9, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(scheduled_discovery, "_utc_now", lambda: when)
    monkeypatch.setattr(scheduled_discovery, "_discovery_countries", lambda: ["Rwanda"])
    from unittest.mock import Mock
    run = Mock(return_value={"queries_executed": 1, "failed_queries": 0})
    monkeypatch.setattr(scheduled_discovery, "_run_country_discovery", run)
    assert scheduled_discovery.main() == 0
    assert scheduled_discovery.main() == 0
    # Slot 3 receives three requests, then a duplicate invocation does no work.
    assert run.call_count == 3
    with isolated_session_factory() as db:
        names = [row.job_name for row in db.query(AutomationJobState).all()]
        assert "website_discovery_v2_2026-11-18_3" in names
        assert sum(name.startswith("website_query:") for name in names) == 3
    from datetime import timedelta
    when += timedelta(hours=3)
    assert scheduled_discovery.main() == 0
    assert run.call_count == 5


def test_failed_queries_are_retained_in_rotation(
    monkeypatch: pytest.MonkeyPatch, isolated_session_factory
) -> None:
    from app.models import AutomationJobState

    monkeypatch.setenv("DISCOVERY_SHARDED", "true")
    monkeypatch.setenv("FORCE_WEBSITE_DISCOVERY", "false")
    monkeypatch.setattr(
        scheduled_discovery, "SessionLocal", isolated_session_factory
    )
    monkeypatch.setattr(
        scheduled_discovery, "_utc_now",
        lambda: datetime(2026, 11, 18, 9, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(scheduled_discovery, "_discovery_countries", lambda: ["Rwanda"])
    monkeypatch.setattr(
        scheduled_discovery, "_run_country_discovery",
        lambda _countries: {"queries_executed": 1, "failed_queries": 1},
    )
    with pytest.raises(RuntimeError, match="retained in rotation"):
        scheduled_discovery.main()
    with isolated_session_factory() as db:
        names = [row.job_name for row in db.query(AutomationJobState).all()]
        assert sum(name.startswith("website_query:") for name in names) == 3
        assert "website_discovery_v2_2026-11-18_3" in names
