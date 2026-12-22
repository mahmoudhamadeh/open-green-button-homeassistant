"""The time-of-use split: derived from stored rows, complete, and self-correcting."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import async_add_external_statistics, get_metadata
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.greenbutton.api import (
    CustomerResponse,
    MeterReadingSeries,
    NormalizedReadingType,
    UsagePoint,
    UsageReading,
    UsageResponse,
)
from custom_components.greenbutton.const import (
    CONF_ENCRYPTED_REFRESH_BLOB,
    CONF_IMPORT_LOGIC_REVISION,
    CONF_LAST_FETCHED_AT,
    CONF_PROXY_TOKEN,
    CONF_UTILITY_ID,
    CONF_UTILITY_NAME,
    DOMAIN,
    IMPORT_LOGIC_REVISION,
)
from custom_components.greenbutton.statistics import (
    async_clear_statistics_for_entry,
    async_flush_recorder,
    statistic_id_for_cost,
    statistic_id_for_series,
)
from custom_components.greenbutton.tou_split import (
    _async_hourly_sums,
    async_schedule_tou_split,
    async_update_tou_split,
    split_by_bucket,
)

TORONTO = ZoneInfo("America/Toronto")
ENTRY = "01MAE67H2XNBEQ8N1909R8456T"
METER = "8b71d35d-82b2-5c6e"
USAGE = statistic_id_for_series(ENTRY, METER, "FORWARD")
COST = statistic_id_for_cost(ENTRY, METER)
BASE = USAGE.removesuffix("_forward")


def _entry(hass: HomeAssistant, utility: str = "innpower") -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, entry_id=ENTRY, data={CONF_UTILITY_ID: utility})
    entry.add_to_hass(hass)
    return entry


def _store(
    hass: HomeAssistant, statistic_id: str, first: datetime, hourly: list[float], unit: str = "kWh"
) -> None:
    """Store [hourly] amounts as the cumulative rows the integration writes."""
    kind = "Cost" if unit == "CAD" else "Forward"
    metadata = {
        "has_mean": False,
        "has_sum": True,
        "mean_type": 0,
        "name": f"InnPower, Ontario · Electricity {kind} (8b71d35d)",
        "source": DOMAIN,
        "statistic_id": statistic_id,
        "unit_of_measurement": unit,
        "unit_class": None if unit == "CAD" else "energy",
    }
    running, rows = 0.0, []
    for i, amount in enumerate(hourly):
        running += amount
        start = first.astimezone(UTC) + timedelta(hours=i)
        rows.append({"start": start, "state": running, "sum": running})
    async_add_external_statistics(hass, metadata, rows)


async def _totals(hass: HomeAssistant, suffix: str = "") -> dict[str, float]:
    ids = {bucket: f"{BASE}_{bucket}{suffix}" for bucket in ("off_peak", "mid_peak", "on_peak")}
    await async_flush_recorder(hass)
    sums = await _async_hourly_sums(hass, set(ids.values()))
    return {b: round(max(sums[i].values()), 6) for b, i in ids.items() if sums.get(i)}


@pytest.mark.parametrize(
    ("day", "off", "mid", "on"),
    [
        (datetime(2026, 12, 14), 12, 6, 6),  # winter weekday
        (datetime(2026, 7, 15), 12, 6, 6),  # summer weekday
        (datetime(2026, 12, 19), 24, 0, 0),  # Saturday
        (datetime(2026, 12, 25), 24, 0, 0),  # Christmas, a Friday
        (datetime(2026, 12, 28), 24, 0, 0),  # Boxing Day observed on the Monday
        (datetime(2026, 11, 1), 25, 0, 0),  # Sunday the clocks go back: 25 hours
        (datetime(2026, 3, 8), 23, 0, 0),  # Sunday the clocks go forward: 23 hours
    ],
)
def test_one_kwh_an_hour_lands_in_the_right_periods(
    day: datetime, off: int, mid: int, on: int
) -> None:
    start = day.replace(tzinfo=TORONTO).timestamp()
    end = (day + timedelta(days=1)).replace(tzinfo=TORONTO).timestamp()
    hours = int((end - start) / 3600)
    split = split_by_bucket({start + 3600 * i: float(i + 1) for i in range(hours)})
    last = {bucket: max(rows.values()) for bucket, rows in split.items()}
    assert last == {"off_peak": off, "mid_peak": mid, "on_peak": on}


def test_seasons_swap_mid_and_on_peak() -> None:
    def at(day: datetime) -> str:
        split = split_by_bucket({day.replace(tzinfo=TORONTO).timestamp(): 1.0})
        return next(bucket for bucket, rows in split.items() if max(rows.values()) == 1.0)

    assert at(datetime(2026, 4, 30, 8)) == "on_peak"
    assert at(datetime(2026, 5, 1, 8)) == "mid_peak"
    assert at(datetime(2026, 10, 30, 12)) == "on_peak"
    assert at(datetime(2026, 11, 2, 12)) == "mid_peak"


async def test_splits_usage_and_cost_and_names_them(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    first = datetime(2026, 12, 14, tzinfo=TORONTO)
    _store(hass, USAGE, first, [1.0] * 24)
    _store(hass, COST, first, [0.1] * 24, "CAD")

    assert await async_update_tou_split(hass, entry) == 6 * 24

    assert await _totals(hass) == {"off_peak": 12, "mid_peak": 6, "on_peak": 6}
    assert await _totals(hass, "_cost") == {"off_peak": 1.2, "mid_peak": 0.6, "on_peak": 0.6}
    metadata = await get_instance(hass).async_add_executor_job(
        lambda: get_metadata(hass, statistic_ids={f"{BASE}_on_peak", f"{BASE}_on_peak_cost"})
    )
    usage, cost = metadata[f"{BASE}_on_peak"][1], metadata[f"{BASE}_on_peak_cost"][1]
    assert usage["name"] == "InnPower, Ontario · Electricity On-Peak (8b71d35d)"
    assert (usage["unit_of_measurement"], usage["unit_class"]) == ("kWh", "energy")
    assert cost["name"] == "InnPower, Ontario · Electricity On-Peak Cost (8b71d35d)"
    assert cost["unit_of_measurement"] == "CAD"


async def test_only_writes_what_changed(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    first = datetime(2026, 12, 14, tzinfo=TORONTO)
    _store(hass, USAGE, first, [1.0] * 24)
    await async_update_tou_split(hass, entry)
    assert await async_update_tou_split(hass, entry) == 0

    # One more hour: one row per period.
    _store(hass, USAGE, first, [1.0] * 25)
    assert await async_update_tou_split(hass, entry) == 3

    # The utility corrects 08:00 (on-peak) from 1 to 3 kWh.
    _store(hass, USAGE, first, [1.0] * 8 + [3.0] + [1.0] * 16)
    assert await async_update_tou_split(hass, entry) == 17
    assert await _totals(hass) == {"off_peak": 13, "mid_peak": 6, "on_peak": 8}


async def test_hours_that_vanish_from_the_total_vanish_from_the_split(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    first = datetime(2026, 12, 14, tzinfo=TORONTO)
    _store(hass, USAGE, first, [1.0] * 24)
    await async_update_tou_split(hass, entry)

    get_instance(hass).async_clear_statistics([USAGE])
    _store(hass, USAGE, first, [1.0] * 12)
    await async_update_tou_split(hass, entry)
    assert await _totals(hass) == {"off_peak": 7, "mid_peak": 1, "on_peak": 4}


async def test_leaves_gas_and_other_utilities_alone(hass: HomeAssistant) -> None:
    entry = _entry(hass, "some_other_utility")
    _store(hass, USAGE, datetime(2026, 12, 14, tzinfo=TORONTO), [1.0] * 24)
    async_schedule_tou_split(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await _totals(hass) == {}

    get_instance(hass).async_clear_statistics([USAGE])
    gas = statistic_id_for_series(ENTRY, METER, "FORWARD", "gas")
    _store(hass, gas, datetime(2026, 12, 14, tzinfo=TORONTO), [1.0] * 24)
    assert await async_update_tou_split(hass, entry) == 0


async def test_scheduled_run_and_removal(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    _store(hass, USAGE, datetime(2026, 12, 14, tzinfo=TORONTO), [1.0] * 24)
    async_schedule_tou_split(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await _totals(hass) == {"off_peak": 12, "mid_peak": 6, "on_peak": 6}

    # Removing the account purges the split along with everything else it owns.
    assert len(await async_clear_statistics_for_entry(hass, ENTRY)) == 4
    assert await _totals(hass) == {}


def _response(hours: int) -> UsageResponse:
    """[hours] of 1 kWh costing $0.10, from midnight on a winter Monday."""
    reading_type = NormalizedReadingType(
        commodity="ELECTRICITY_SECONDARY_METERED",
        flow_direction="FORWARD",
        accumulation_behaviour="DELTA_DATA",
        interval_length_seconds=3600,
        unit_of_measure="WATT_HOURS",
        unit_of_measure_symbol="Wh",
        power_of_ten_multiplier=0,
        currency_numeric_code=124,
    )
    first = datetime(2026, 12, 14, tzinfo=TORONTO).astimezone(UTC)
    readings = [
        UsageReading(first + timedelta(hours=i), 3600, 1000.0, cost=0.1) for i in range(hours)
    ]
    series = MeterReadingSeries("mr1", reading_type, readings)
    up = UsagePoint(usage_point_id=METER, service_kind="electricity", series=[series])
    return UsageResponse(updated=None, usage_points=[up], new_credentials=None)


def _account(**extra: object) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        entry_id=ENTRY,
        data={
            CONF_UTILITY_ID: "innpower",
            CONF_UTILITY_NAME: "InnPower, Ontario",
            CONF_ENCRYPTED_REFRESH_BLOB: "blob",
            CONF_PROXY_TOKEN: "token",
            CONF_IMPORT_LOGIC_REVISION: IMPORT_LOGIC_REVISION,
            **extra,
        },
    )


async def test_setup_poll_and_rebuild_all_update_the_split(hass: HomeAssistant) -> None:
    entry = _account()
    entry.add_to_hass(hass)
    fetch = AsyncMock(return_value=_response(12))
    customer = AsyncMock(return_value=CustomerResponse(customer=None, new_credentials=None))
    with (
        patch("custom_components.greenbutton.OpenGbApi.fetch_usage", new=fetch),
        patch("custom_components.greenbutton.OpenGbApi.fetch_customer", new=customer),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert await _totals(hass) == {"off_peak": 7, "mid_peak": 1, "on_peak": 4}

        coordinator = hass.data[DOMAIN][ENTRY]
        fetch.return_value = _response(24)
        await coordinator.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert await _totals(hass) == {"off_peak": 12, "mid_peak": 6, "on_peak": 6}
        assert await _totals(hass, "_cost") == {"off_peak": 1.2, "mid_peak": 0.6, "on_peak": 0.6}

        await coordinator.async_rebuild_statistics()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert await _totals(hass) == {"off_peak": 12, "mid_peak": 6, "on_peak": 6}


async def test_restart_splits_existing_history_without_a_fetch(hass: HomeAssistant) -> None:
    """The restart that installs this usually skips the fetch, and must not block on startup."""
    _store(hass, USAGE, datetime(2026, 12, 14, tzinfo=TORONTO), [1.0] * 24)
    await async_flush_recorder(hass)
    hass.set_state(CoreState.starting)
    entry = _account(**{CONF_LAST_FETCHED_AT: dt_util.utcnow().isoformat()})
    entry.add_to_hass(hass)
    fetch = AsyncMock()
    with patch("custom_components.greenbutton.OpenGbApi.fetch_usage", new=fetch):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert await _totals(hass) == {}

        await hass.async_start()
        await hass.async_block_till_done(wait_background_tasks=True)
    fetch.assert_not_awaited()
    assert await _totals(hass) == {"off_peak": 12, "mid_peak": 6, "on_peak": 6}
