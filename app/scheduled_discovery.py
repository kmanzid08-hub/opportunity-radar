from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from app.search_budget import SearchPaused

from sqlalchemy import select

from app.core.config import (
    FALSE_VALUES,
    TRUE_VALUES,
    SettingsError,
)
from app.database import SessionLocal
from app.models import (
    AutomationJobState,
    OpportunityPreference,
    Organization,
)
from app.source_discovery import (
    run_source_discovery,
)


JOB_NAME = "website_discovery"

# Website discovery runs at most once per day unless
# FORCE_WEBSITE_DISCOVERY=true.
INTERVAL = timedelta(
    days=1
)

FORCE_SETTING = (
    "FORCE_WEBSITE_DISCOVERY"
)

DEFAULT_DISCOVERY_COUNTRY = (
    "Rwanda"
)


def _force_discovery_enabled() -> bool:
    """
    Return whether the scheduled discovery job
    should ignore its normal daily interval.
    """

    value = os.getenv(
        FORCE_SETTING,
        "false",
    )

    normalised = (
        value
        .strip()
        .lower()
    )

    if normalised in TRUE_VALUES:
        return True

    if normalised in FALSE_VALUES:
        return False

    accepted = ", ".join(
        sorted(
            TRUE_VALUES
            | FALSE_VALUES
        )
    )

    raise SettingsError(
        f"{FORCE_SETTING} must be one of: "
        f"{accepted}; "
        f"received {value!r}."
    )


def _utc_now() -> datetime:
    return datetime.now(
        timezone.utc
    )


def _clean_country(
    value: object,
) -> str:
    """
    Normalize one configured country name.
    """

    if value is None:
        return ""

    return (
        " ".join(
            str(
                value
            ).split()
        )
        .strip()
    )


def _deduplicate_countries(
    values: list[object],
) -> list[str]:
    """
    Remove duplicate country names while
    preserving their configured order.
    """

    countries: list[str] = []
    seen: set[str] = set()

    for value in values:
        country = _clean_country(
            value
        )

        if not country:
            continue

        key = (
            country.casefold()
        )

        if key in seen:
            continue

        seen.add(
            key
        )

        countries.append(
            country
        )

    return countries


def _discovery_countries() -> list[str]:
    """Search the union of markets requested by ALL active business profiles.

    A first-company-only lookup silently excluded markets of other active
    companies. Prefer each company's configured target countries, falling back
    to its registered country. Rwanda remains the fallback for an empty workspace.
    Keep the search bounded to avoid unapproved API spending across many markets.
    """
    with SessionLocal() as db:
        rows = db.execute(
            select(Organization, OpportunityPreference)
            .outerjoin(
                OpportunityPreference,
                OpportunityPreference.organization_id == Organization.id,
            )
            .where(Organization.is_active.is_(True))
            .order_by(Organization.created_at.asc(), Organization.id.asc())
        ).all()

    requested: list[object] = []
    for organization, preference in rows:
        preferred = list(preference.countries or []) if preference else []
        if preferred:
            requested.extend(preferred)
        elif organization.country:
            requested.append(organization.country)

    countries = _deduplicate_countries(requested)
    if not countries:
        return [DEFAULT_DISCOVERY_COUNTRY]

    # A single discovery invocation should not fan out without bounds.
    maximum = 8
    if len(countries) > maximum:
        print(
            "Discovery market limit reached; using first "
            f"{maximum} of {len(countries)} configured countries."
        )
    return countries[:maximum]


def _last_success() -> datetime | None:
    """
    Return the most recent successful Website
    Discovery run.
    """

    with SessionLocal() as db:
        state = db.get(
            AutomationJobState,
            JOB_NAME,
        )
        value = (
            state.last_success_at
            if state is not None
            else None
        )

    if value is None:
        return None

    #
    # SQLite may return timestamps as strings
    # depending on driver configuration.
    #
    if isinstance(
        value,
        str,
    ):
        try:
            value = (
                datetime.fromisoformat(
                    value
                )
            )

        except ValueError:
            return None

    if value.tzinfo is None:
        value = (
            value.replace(
                tzinfo=timezone.utc
            )
        )

    return value.astimezone(
        timezone.utc
    )


def _record_success(
    completed_at: datetime,
) -> None:
    """
    Record successful completion of the complete
    multi-country discovery run.
    """

    with SessionLocal() as db:
        state = db.get(
            AutomationJobState,
            JOB_NAME,
        )

        if state is None:
            state = AutomationJobState(
                job_name=JOB_NAME,
                last_success_at=completed_at,
            )
            db.add(state)
        else:
            state.last_success_at = completed_at

        db.commit()


def _empty_summary() -> dict[
    str,
    int | float,
]:
    """
    Return aggregate counters for a multi-country
    discovery run.
    """

    return {
        "countries_processed": 0,
        "queries_executed": 0,
        "total_results": 0,
        "candidate_results": 0,
        "added_sources": 0,
        "accepted_sources": 0,
        "existing_sources": 0,
        "rejected_results": 0,
        "review_results": 0,
        "ai_failures": 0,
        "content_fetch_failures": 0,
        "failed_queries": 0,
        "configured_delay_seconds": 0.0,
        "total_runtime_seconds": 0.0,
    }


def _merge_result(
    summary: dict[
        str,
        int | float,
    ],
    result: dict[
        str,
        int | float,
    ],
) -> None:
    """
    Add one country's discovery metrics
    into the complete run summary.
    """

    integer_metrics = (
        "queries_executed",
        "total_results",
        "candidate_results",
        "added_sources",
        "accepted_sources",
        "existing_sources",
        "rejected_results",
        "review_results",
        "ai_failures",
        "content_fetch_failures",
        "failed_queries",
    )

    float_metrics = (
        "configured_delay_seconds",
        "total_runtime_seconds",
    )

    for metric in integer_metrics:
        summary[
            metric
        ] = (
            int(
                summary.get(
                    metric,
                    0,
                )
            )
            + int(
                result.get(
                    metric,
                    0,
                )
            )
        )

    for metric in float_metrics:
        summary[
            metric
        ] = (
            float(
                summary.get(
                    metric,
                    0.0,
                )
            )
            + float(
                result.get(
                    metric,
                    0.0,
                )
            )
        )


def _run_country_discovery(
    countries: list[str],
) -> dict[
    str,
    int | float,
]:
    """
    Run Website Discovery once for every configured
    country and return combined metrics.
    """

    summary = (
        _empty_summary()
    )

    total_countries = len(
        countries
    )

    print(
        "=" * 70
    )

    print(
        "Opportunity Radar - "
        "Business Profile Website Discovery"
    )

    print(
        "=" * 70
    )

    print(
        "Countries configured: "
        + ", ".join(
            countries
        )
    )

    print(
        "Total countries: "
        f"{total_countries}"
    )

    print(
        "=" * 70
    )

    for index, country in enumerate(
        countries,
        start=1,
    ):
        print()

        print(
            "#" * 70
        )

        print(
            f"Country "
            f"{index}/"
            f"{total_countries}: "
            f"{country}"
        )

        print(
            "#" * 70
        )

        result = (
            run_source_discovery(
                country=country
            )
        )

        _merge_result(
            summary,
            result,
        )

        summary[
            "countries_processed"
        ] = (
            int(
                summary[
                    "countries_processed"
                ]
            )
            + 1
        )

        print()

        print(
            f"Completed discovery "
            f"for {country}."
        )

        print(
            "Queries: "
            f"{result.get('queries_executed', 0)}"
        )

        print(
            "New sources: "
            f"{result.get('added_sources', 0)}"
        )

        print(
            "Existing sources: "
            f"{result.get('existing_sources', 0)}"
        )

        print(
            "Failed queries: "
            f"{result.get('failed_queries', 0)}"
        )

    queries_executed = int(
        summary[
            "queries_executed"
        ]
    )

    total_runtime = float(
        summary[
            "total_runtime_seconds"
        ]
    )

    summary[
        "average_runtime_seconds"
    ] = (
        total_runtime
        / queries_executed
        if queries_executed
        else 0.0
    )

    print()

    print(
        "=" * 70
    )

    print(
        "Multi-country discovery summary"
    )

    print(
        "=" * 70
    )

    print(
        "Countries processed:          "
        f"{summary['countries_processed']}"
    )

    print(
        "Queries executed:             "
        f"{summary['queries_executed']}"
    )

    print(
        "Search results:               "
        f"{summary['total_results']}"
    )

    print(
        "Qualified candidates:         "
        f"{summary['candidate_results']}"
    )

    print(
        "New sources:                  "
        f"{summary['added_sources']}"
    )

    print(
        "Existing sources:             "
        f"{summary['existing_sources']}"
    )

    print(
        "Rejected results:             "
        f"{summary['rejected_results']}"
    )

    print(
        "Failed queries:               "
        f"{summary['failed_queries']}"
    )

    print(
        "Discovery runtime:            "
        f"{float(summary['total_runtime_seconds']):.3f} "
        "seconds"
    )

    print(
        "=" * 70
    )

    return summary


def _run_sharded_discovery() -> int:
    """Recover missed two-hour discovery slots without overwhelming providers.

    A scheduled invocation performs the current slot and up to one previously
    missed slot (including yesterday), oldest first. Each successful slot has
    its own durable checkpoint; partially failed slots are retried.
    """
    now = _utc_now()
    kigali = ZoneInfo("Africa/Kigali")
    local = now.astimezone(kigali)
    current_date = local.date()
    current_slot = local.hour // 2
    candidates = []
    # Allow yesterday's unfinished slots to be recovered after downtime.
    for day in (current_date - timedelta(days=1), current_date):
        for slot in range(12):
            if day == current_date and slot > current_slot:
                continue
            candidates.append((day, slot))
    with SessionLocal() as db:
        completed = {
            state.job_name
            for state in db.scalars(
                select(AutomationJobState).where(
                    AutomationJobState.job_name.like("website_discovery_slot_%"),
                    AutomationJobState.last_success_at.is_not(None),
                )
            )
        }

    current = (current_date, current_slot)
    missed = [
        pair for pair in candidates
        if pair != current
        and f"website_discovery_slot_{pair[0].isoformat()}_{pair[1]}" not in completed
    ]
    # Prioritize current discovery, then the oldest missed slot. This bounds
    # API consumption to two slices per invocation.
    due = [
        pair for pair in [current, *missed]
        if f"website_discovery_slot_{pair[0].isoformat()}_{pair[1]}" not in completed
    ][:2]
    if not due:
        print("Website discovery: no outstanding slots", flush=True)
        return 0

    original = os.environ.get("DISCOVERY_SHARD_INDEX")
    failures = 0
    try:
        for day, slot in due:
            slot_name = f"website_discovery_slot_{day.isoformat()}_{slot}"
            print(f"Sharded website discovery: slot={slot}/12 date={day}", flush=True)
            os.environ["DISCOVERY_SHARD_INDEX"] = str(slot)
            try:
                summary = _run_country_discovery(_discovery_countries())
                attempted = int(summary.get("queries_executed", 0))
                failed = int(summary.get("failed_queries", 0))
                if attempted == 0 or failed > 0:
                    raise RuntimeError(
                        f"Discovery slot {slot} incomplete: {failed}/{attempted} queries failed"
                    )
            except SearchPaused:
                raise
            except Exception as exc:
                failures += 1
                print(
                    f"Discovery slot {slot} failed; checkpoint retained for retry: "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )
                continue

            with SessionLocal() as db:
                state = db.get(AutomationJobState, slot_name)
                if state is None:
                    db.add(
                        AutomationJobState(job_name=slot_name, last_success_at=_utc_now())
                    )
                else:
                    state.last_success_at = _utc_now()
                from sqlalchemy import delete
                cutoff = (current_date - timedelta(days=14)).isoformat()
                db.execute(
                    delete(AutomationJobState).where(
                        AutomationJobState.job_name.like("website_discovery_slot_%"),
                        AutomationJobState.job_name < f"website_discovery_slot_{cutoff}",
                    )
                )
                db.commit()
            print(f"Discovery slot {slot} completed", flush=True)
    finally:
        if original is None:
            os.environ.pop("DISCOVERY_SHARD_INDEX", None)
        else:
            os.environ["DISCOVERY_SHARD_INDEX"] = original
    if failures:
        raise RuntimeError(f"{failures} discovery slot(s) still require retry")
    return 0


def main() -> int:
    try:
        return run_due_discovery()
    except SearchPaused as exc:
        print(f"::warning::Website search deferred ({exc}). No slot acknowledged. Saved publishers remain active.")
        return 0


def run_due_discovery() -> int:
    """
    Execute Website Discovery when due.

    Manual GitHub workflow runs can bypass the daily
    interval using FORCE_WEBSITE_DISCOVERY=true.
    """

    force_discovery = (
        _force_discovery_enabled()
    )
    if os.getenv("DISCOVERY_SHARDED", "").strip().lower() in {
        "true", "1", "yes", "on"
    } and not force_discovery:
        return _run_sharded_discovery()

    now = (
        _utc_now()
    )

    last_success = (
        _last_success()
    )

    # Run once per local calendar day, rather than waiting for 24 exact
    # hours. Daily GitHub Actions can start at slightly different times.
    kigali = ZoneInfo("Africa/Kigali")
    if (
        not force_discovery
        and last_success is not None
        and now.astimezone(kigali).date()
        <= last_success.astimezone(kigali).date()
    ):
        print(
            "Website discovery already completed on "
            f"{last_success.astimezone(kigali).date().isoformat()} "
            "(Africa/Kigali)."
        )
        return 0

    if force_discovery:
        print(
            "Website discovery was manually forced. "
            "Starting discovery..."
        )

    else:
        print(
            "Website discovery is due. "
            "Starting discovery..."
        )

    countries = (
        _discovery_countries()
    )

    print(
        "Business Profile markets: "
        + ", ".join(
            countries
        )
    )

    result = (
        _run_country_discovery(
            countries
        )
    )

    #
    # A discovery run where every search query failed
    # must NOT advance the scheduler's success timestamp.
    #
    queries_executed = int(
        result.get(
            "queries_executed",
            0,
        )
    )

    failed_queries = int(
        result.get(
            "failed_queries",
            0,
        )
    )

    if (
        queries_executed == 0
        or failed_queries >= queries_executed
    ):
        raise RuntimeError(
            "Website discovery failed: "
            "no search query completed successfully."
        )

    _record_success(
        _utc_now()
    )

    print()

    print(
        "Website discovery completed successfully."
    )

    print(
        f"Final result: {result}"
    )

    return 0


if __name__ == "__main__":
    raise SystemExit(
        main()
    )
