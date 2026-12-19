# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Timezone-aware cron arithmetic shared by server and job schedules.

Storage contract: every ``next_run_at`` / ``last_run_at`` column in this
codebase is a naive ``DateTime`` storing UTC. Computation happens in the
schedule's named IANA timezone from a timezone-aware base, and the result is
converted back to naive UTC for storage — so a 09:00 daily schedule in
``America/New_York`` stores 13:00/14:00 UTC depending on DST, never 09:00 UTC.
"""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MISFIRE_GRACE_SECONDS = 300
FAILURE_BACKOFF_BASE_SECONDS = 300
FAILURE_BACKOFF_MAX_SECONDS = 3600
MAX_MISSED_OCCURRENCES = 10_000


def resolve_timezone(timezone: str | None) -> ZoneInfo:
    """Return the IANA zone for ``timezone`` or raise ``ValueError``."""
    name = (timezone or "UTC").strip() or "UTC"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Invalid timezone: {name}") from exc


def validate_timezone(timezone: str | None) -> str:
    resolve_timezone(timezone)
    return (timezone or "UTC").strip() or "UTC"


def validate_cron(cron_expression: str, timezone: str = "UTC") -> None:
    """Validate a cron expression and its timezone."""
    resolve_timezone(timezone)
    try:
        from croniter import croniter

        croniter(cron_expression)
    except Exception as exc:
        raise ValueError(f"Invalid cron expression: {exc}") from exc


def to_utc_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def to_naive_utc(value: datetime) -> datetime:
    return to_utc_aware(value).replace(tzinfo=None)


def get_next_run(
    cron_expression: str,
    timezone: str = "UTC",
    base: datetime | None = None,
) -> datetime:
    """Next cron occurrence strictly after ``base``, as naive UTC.

    ``base`` may be naive (treated as UTC, matching the storage contract) or
    timezone-aware. The iteration runs on a local aware clock so DST
    transitions resolve in the schedule's own timezone.
    """
    from croniter import croniter

    zone = resolve_timezone(timezone)
    local_base = to_utc_aware(base or datetime.now(UTC)).astimezone(zone)
    next_local = croniter(cron_expression, local_base).get_next(datetime)
    return to_naive_utc(next_local)


def next_run_after(cron_expression: str, timezone: str, after: datetime) -> datetime:
    """First cron occurrence strictly after the naive-UTC instant ``after``."""
    return get_next_run(cron_expression, timezone, base=after)


def count_occurrences(
    cron_expression: str,
    timezone: str,
    start: datetime,
    end: datetime,
    *,
    start_inclusive: bool = True,
    end_inclusive: bool = True,
    cap: int = MAX_MISSED_OCCURRENCES,
) -> int:
    """Count cron occurrences in the window between two naive-UTC instants."""
    from croniter import croniter

    zone = resolve_timezone(timezone)
    start_utc = to_utc_aware(start)
    end_utc = to_utc_aware(end)
    if end_utc < start_utc:
        return 0
    # Step one second before the window so an occurrence exactly at ``start``
    # is produced by the first get_next call.
    probe = start_utc - timedelta(seconds=1)
    iterator = croniter(cron_expression, probe.astimezone(zone))
    count = 0
    while count < cap:
        occurrence_utc = to_utc_aware(iterator.get_next(datetime))
        if occurrence_utc > end_utc or (occurrence_utc == end_utc and not end_inclusive):
            break
        if occurrence_utc == start_utc and not start_inclusive:
            continue
        if occurrence_utc >= start_utc:
            count += 1
    return count


def is_misfire(scheduled_for: datetime, now: datetime) -> bool:
    """A due occurrence older than the grace window is skipped, not fired late."""
    return to_utc_aware(scheduled_for) <= to_utc_aware(now) - timedelta(
        seconds=MISFIRE_GRACE_SECONDS
    )


def failure_backoff_seconds(consecutive_failures: int) -> int:
    """Exponential backoff (5m doubling, capped at 1h) for failed firings."""
    exponent = max(0, int(consecutive_failures) - 1)
    return min(FAILURE_BACKOFF_MAX_SECONDS, FAILURE_BACKOFF_BASE_SECONDS * 2**exponent)


def next_run_after_failure(
    cron_expression: str,
    timezone: str,
    now: datetime,
    consecutive_failures: int,
) -> datetime:
    """Advance past a failure: never before the next cron occurrence or backoff."""
    backoff_until = to_naive_utc(now) + timedelta(
        seconds=failure_backoff_seconds(consecutive_failures)
    )
    return max(next_run_after(cron_expression, timezone, now), backoff_until)
