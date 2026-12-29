"""Long-term-statistics backfill for cumulative kWh channels.

The EAC portal publishes meter readings with a lag of 2-3 days. Home
Assistant's `state_class=total_increasing` contract assumes the live state
moves more or less in real time, and the recorder writes its own auto-stats
based on that assumption. Pushing backfilled hourly rows through
`async_import_statistics` against the same `entity_id` collides with that
auto-record (see issue #1) and produces a `sum` cliff at the boundary
between the API's data window and the HA-restart point.

Solution: use `async_add_external_statistics` with our own
`eac_cyprus:<sp>_<channel>` statistic IDs. External statistics are an
independent source as far as the recorder is concerned, with no auto-record
behind them, so the historical view stays consistent regardless of when
HA was started.

Energy Dashboard then sees `EAC ... <channel>` as separate entries in the
'Add consumption' dropdown. The sensor entities themselves keep being
'latest known value' displays and are not the right thing to put into
Energy Dashboard for a delayed-data provider.

v1 scope (this module): cumulative kWh channels only. Interval channels
(30-min load profile) have no cumulative reading on the API side, so the
running sum has to be synthesised. Tracked separately.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta, tzinfo

from homeassistant.components.recorder.models.statistics import (
    StatisticData,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

try:  # Home Assistant 2025.4+
    from homeassistant.components.recorder.models import StatisticMeanType
except ImportError:  # older cores only know the boolean `has_mean`
    StatisticMeanType = None  # type: ignore[assignment,misc]

from eac_dso_portal import Reading

from .const import DOMAIN, PORTAL_TIME_ZONE

_LOGGER = logging.getLogger(__name__)


def external_statistic_id(sp_id: str, channel_id: str) -> str:
    """Stable identifier for the channel's external statistic.

    Stays the same across upgrades and restarts so the recorder keeps
    appending to the same series instead of orphaning it on every release.
    """
    return f"{DOMAIN}:{sp_id}_{channel_id}"


def _metadata_compat() -> dict[str, object]:
    """Version-dependent part of the statistics metadata.

    The recorder replaced the boolean `has_mean` with `mean_type` and later
    added a mandatory `unit_class`; current cores reject metadata that lacks
    either one, while older cores do not know the new keys. Send exactly
    what the running core's `StatisticMetaData` declares.
    """
    known = StatisticMetaData.__annotations__
    extra: dict[str, object] = {}
    if StatisticMeanType is not None and "mean_type" in known:
        extra["mean_type"] = StatisticMeanType.NONE
    else:
        extra["has_mean"] = False
    if "unit_class" in known:
        # Matches EnergyConverter.UNIT_CLASS; kWh is one of its valid units.
        extra["unit_class"] = "energy"
    return extra


def statistic_start(reading_dt: datetime, portal_tz: tzinfo) -> datetime:
    """Hour bucket (UTC) that a cumulative reading taken at ``reading_dt`` closes.

    The recorder reads ``sum`` as the running total at the END of the hour
    that begins at ``start``. A register value read at 00:00 is the total at
    the end of the previous day, so it belongs to the 23:00 bucket of that
    day. Filing it under 00:00 would show each day's consumption on the
    following day.

    Naive timestamps are in the portal's local time, not UTC.
    """
    if reading_dt.tzinfo is None:
        reading_dt = reading_dt.replace(tzinfo=portal_tz)
    reading_utc = reading_dt.astimezone(UTC)
    on_the_hour = reading_utc.replace(minute=0, second=0, microsecond=0)
    if on_the_hour == reading_utc:
        return on_the_hour - timedelta(hours=1)
    return on_the_hour


def import_cumulative_history(
    hass: HomeAssistant,
    sp_id: str,
    channel_id: str,
    display_name: str,
    readings: tuple[Reading, ...],
) -> None:
    """Push readings for one cumulative kWh channel as hourly external stats.

    ``display_name`` is what the Energy Dashboard shows; we name it from the
    meter serial + channel label so it reads e.g. "1281890 Energy total (24h)"
    instead of a transliterated address. The ``statistic_id`` stays derived
    from (service point, channel) so it is stable across renames and restarts.
    """
    points = [r for r in readings if r.reading is not None]
    if not points:
        _LOGGER.info(
            "Skipping stats import for sp=%s mc=%s: %d readings, none cumulative",
            sp_id,
            channel_id,
            len(readings),
        )
        return

    statistic_id = external_statistic_id(sp_id, channel_id)

    metadata: StatisticMetaData = {  # type: ignore[typeddict-item]
        "has_sum": True,
        "name": display_name,
        "source": DOMAIN,
        "statistic_id": statistic_id,
        "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
        **_metadata_compat(),
    }

    portal_tz = dt_util.get_time_zone(PORTAL_TIME_ZONE) or UTC
    stats: list[StatisticData] = [
        {"start": statistic_start(r.dt, portal_tz), "sum": r.reading} for r in points
    ]

    try:
        async_add_external_statistics(hass, metadata, stats)
    except Exception:  # noqa: BLE001 - recorder exceptions are interesting
        _LOGGER.exception(
            "async_add_external_statistics raised for %s (rows=%d, first=%s, last=%s)",
            statistic_id,
            len(stats),
            stats[0]["start"].isoformat(),
            stats[-1]["start"].isoformat(),
        )
    else:
        _LOGGER.info(
            "Imported %d statistics rows for %s (range %s to %s)",
            len(stats),
            statistic_id,
            stats[0]["start"].isoformat(),
            stats[-1]["start"].isoformat(),
        )
