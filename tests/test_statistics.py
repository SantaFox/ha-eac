"""Tests for the long-term-statistics backfill module."""
from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo
from enum import IntEnum
from unittest.mock import patch

from eac_dso_portal import Reading
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.eac_cyprus.const import (
    CONF_EMAIL,
    CONF_PASSWORD,
    DOMAIN,
    channel_label,
)
from custom_components.eac_cyprus import statistics as stats_module
from custom_components.eac_cyprus.statistics import (
    _metadata_compat,
    statistic_start,
    external_statistic_id,
    import_cumulative_history,
)


def _entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test@example.com",
        data={CONF_EMAIL: "test@example.com", CONF_PASSWORD: "x"},
        title="Test User",
    )
    entry.add_to_hass(hass)
    return entry


def _readings(*pairs: tuple[str, float | None, float]) -> tuple[Reading, ...]:
    """Build Readings from (iso_dt, reading|None, value) triples."""
    return tuple(
        Reading(dt=datetime.fromisoformat(dt), reading=r, value=v) for dt, r, v in pairs
    )


def test_external_statistic_id_format() -> None:
    """The ID must contain a colon and start with the integration domain.
    HA's recorder rejects external statistic_ids that do not follow that
    pattern."""
    sid = external_statistic_id("863224497404", "129343890428")
    assert sid == "eac_cyprus:863224497404_129343890428"
    assert ":" in sid


def test_channel_labels() -> None:
    """Known channel types get a friendly label, unknown ones keep the raw code."""
    assert channel_label("S-KWH-24H") == "Energy total (24h)"
    assert channel_label("S-KWH-NET-IMP-MMTR") == "Energy imported (net metering)"
    assert channel_label("S-KWH-NET-EXP-MMTR") == "Energy exported (net metering)"
    assert channel_label("S-SOMETHING-NEW") == "S-SOMETHING-NEW"


async def test_no_op_when_no_cumulative_readings(hass: HomeAssistant) -> None:
    """Interval channels (reading=None) produce no statistics."""
    interval_only = _readings(
        ("2026-05-01T01:00:00", None, 0.5),
        ("2026-05-01T01:30:00", None, 0.6),
    )
    with patch(
        "custom_components.eac_cyprus.statistics.async_add_external_statistics"
    ) as mock_add:
        import_cumulative_history(
            hass, "111", "mc-30min", "KWH-30MIN-LP-IMP", interval_only
        )
    mock_add.assert_not_called()


async def test_imports_cumulative_kwh_with_correct_metadata(
    hass: HomeAssistant,
) -> None:
    """Verify the metadata and StatisticData rows we hand to the recorder."""
    rdgs = _readings(
        ("2026-05-01T00:00:00", 2900.0, 23.0),
        ("2026-05-02T00:00:00", 2924.0, 24.0),
        ("2026-05-03T00:00:00", 2950.0, 26.0),
    )

    with patch(
        "custom_components.eac_cyprus.statistics.async_add_external_statistics"
    ) as mock_add:
        import_cumulative_history(
            hass, "863224497404", "mc-total", "1281890 Energy total (24h)", rdgs
        )

    mock_add.assert_called_once()
    _, metadata, stats = mock_add.call_args.args
    assert metadata["statistic_id"] == "eac_cyprus:863224497404_mc-total"
    assert metadata["source"] == DOMAIN
    assert metadata["has_sum"] is True
    # Mean/unit-class keys depend on the core version, see _metadata_compat.
    for key, value in _metadata_compat().items():
        assert metadata[key] == value
    assert metadata["unit_of_measurement"] == UnitOfEnergy.KILO_WATT_HOUR
    # Display name is passed through verbatim (meter serial + channel label).
    assert metadata["name"] == "1281890 Energy total (24h)"

    assert len(stats) == 3
    # Midnight readings in Cyprus summer time (UTC+3) close the 23:00 local
    # bucket of the previous day, which is 20:00 UTC.
    expected_starts = [
        datetime(2026, 4, 30, 20, tzinfo=UTC),
        datetime(2026, 5, 1, 20, tzinfo=UTC),
        datetime(2026, 5, 2, 20, tzinfo=UTC),
    ]
    for s, start, reading in zip(
        stats, expected_starts, [2900.0, 2924.0, 2950.0], strict=True
    ):
        assert s["start"] == start
        assert s["start"].tzinfo is UTC
        assert s["sum"] == reading
        # External statistics do not carry `state`; we only push `sum`.
        assert "state" not in s


_NICOSIA = ZoneInfo("Asia/Nicosia")


def test_statistic_start_midnight_winter() -> None:
    """00:00 EET (UTC+2) is the end of the previous day's 23:00 bucket."""
    assert statistic_start(datetime(2026, 12, 24), _NICOSIA) == datetime(
        2026, 12, 23, 21, tzinfo=UTC
    )


def test_statistic_start_midnight_summer() -> None:
    """Same reading time in EEST (UTC+3) lands one UTC hour earlier."""
    assert statistic_start(datetime(2026, 7, 10), _NICOSIA) == datetime(
        2026, 7, 9, 20, tzinfo=UTC
    )


def test_statistic_start_mid_hour() -> None:
    """A reading inside an hour belongs to that hour's bucket."""
    assert statistic_start(datetime(2026, 12, 24, 10, 30), _NICOSIA) == datetime(
        2026, 12, 24, 8, tzinfo=UTC
    )


def test_statistic_start_keeps_aware_timestamps() -> None:
    """An explicit offset wins over the portal time zone."""
    assert statistic_start(
        datetime(2026, 12, 24, 0, 0, tzinfo=UTC), _NICOSIA
    ) == datetime(2026, 12, 23, 23, tzinfo=UTC)


class _FakeMeanType(IntEnum):
    NONE = 0
    ARITHMETIC = 1


class _LegacyMeta:
    __annotations__ = {"has_mean": bool, "has_sum": bool}


class _MeanTypeMeta:
    __annotations__ = {"mean_type": _FakeMeanType, "has_sum": bool}


class _CurrentMeta:
    __annotations__ = {
        "mean_type": _FakeMeanType,
        "has_sum": bool,
        "unit_class": str,
    }


def test_metadata_compat_legacy_core(monkeypatch) -> None:
    """Cores without mean_type still get the boolean has_mean."""
    monkeypatch.setattr(stats_module, "StatisticMeanType", None)
    monkeypatch.setattr(stats_module, "StatisticMetaData", _LegacyMeta)
    assert _metadata_compat() == {"has_mean": False}


def test_metadata_compat_mean_type_without_unit_class(monkeypatch) -> None:
    """Cores that have mean_type but no unit_class must not be sent the latter."""
    monkeypatch.setattr(stats_module, "StatisticMeanType", _FakeMeanType)
    monkeypatch.setattr(stats_module, "StatisticMetaData", _MeanTypeMeta)
    assert _metadata_compat() == {"mean_type": _FakeMeanType.NONE}


def test_metadata_compat_current_core(monkeypatch) -> None:
    """Current cores require both mean_type and unit_class, and no has_mean."""
    monkeypatch.setattr(stats_module, "StatisticMeanType", _FakeMeanType)
    monkeypatch.setattr(stats_module, "StatisticMetaData", _CurrentMeta)
    assert _metadata_compat() == {
        "mean_type": _FakeMeanType.NONE,
        "unit_class": "energy",
    }


async def test_coordinator_pushes_stats_for_cumulative_channel_only(
    hass: HomeAssistant, mock_client
) -> None:
    """Integration check: cumulative channel triggers import, 30-min channel does not."""
    from custom_components.eac_cyprus.coordinator import EacCoordinator

    entry = _entry(hass)
    coord = EacCoordinator(hass, mock_client, entry)
    with patch(
        "custom_components.eac_cyprus.coordinator.import_cumulative_history"
    ) as mock_import:
        await coord._async_update_data()

    called_channels = [
        c.kwargs.get("channel_id") or c.args[2] for c in mock_import.call_args_list
    ]
    assert "mc-total-24h" in called_channels
    assert "mc-30min-imp" not in called_channels
