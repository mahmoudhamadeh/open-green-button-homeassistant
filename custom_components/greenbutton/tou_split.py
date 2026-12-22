"""Time-of-use split: Off-Peak, Mid-Peak and On-Peak series beside the usage and cost totals.

The Energy dashboard can only color a day by time-of-use period when each period is its own grid
source, so for utilities on Ontario's schedule this writes six more statistics per electricity
meter — usage and cost for each period.

They are **derived, never fetched**: each is recomputed from the hourly rows already stored for the
meter's usage and cost totals. So the whole history is covered on the first run without asking the
utility for anything, the three periods always add up to the total, and an hour the utility later
corrects is corrected here on the next pass.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import CoreState, callback
from homeassistant.helpers.start import async_at_started

from .const import CONF_UTILITY_ID, DOMAIN, TOU_SPLIT_UTILITIES
from .statistics import _async_statistic_ids_for_entry, async_flush_recorder
from .tou import MID_PEAK, OFF_PEAK, ON_PEAK, ontario_tou_bucket

if TYPE_CHECKING:
    from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

_LOCKS = f"{DOMAIN}_tou_split_locks"

_LABELS = {OFF_PEAK: "Off-Peak", MID_PEAK: "Mid-Peak", ON_PEAK: "On-Peak"}

_FORWARD = "_forward"
_COST = "_cost"

# Stored sums closer than this are the same value; only float noise separates them.
_SUM_TOLERANCE = 1e-6


def split_by_bucket(sums: dict[float, float]) -> dict[str, dict[float, float]]:
    """Split one cumulative hourly series into a cumulative series per time-of-use period.

    [sums] maps an hour's start (epoch seconds) to the running total at its end. Every period gets
    a row for every hour, flat across hours that belong to another period, so all three cover the
    same span and add up to the total at any moment.
    """
    running = dict.fromkeys(_LABELS, 0.0)
    split: dict[str, dict[float, float]] = {bucket: {} for bucket in _LABELS}
    previous = 0.0
    for start in sorted(sums):
        running[ontario_tou_bucket(datetime.fromtimestamp(start, tz=UTC))] += sums[start] - previous
        previous = sums[start]
        for bucket, total in running.items():
            split[bucket][start] = total
    return split


def async_schedule_tou_split(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Bring [entry]'s time-of-use series up to date in the background.

    Waits for Home Assistant to finish starting, because the recorder can't be read back before
    then (see the deadlock guard in [statistics.import_usage_statistics]). Never raises into the
    caller: a problem here must not fail a poll whose usage was stored correctly.
    """
    if entry.data.get(CONF_UTILITY_ID) not in TOU_SPLIT_UTILITIES:
        return

    async def _run() -> None:
        try:
            await async_update_tou_split(hass, entry)
        except Exception:
            _LOGGER.exception("Entry %s: updating the time-of-use split failed", entry.entry_id)

    @callback
    def _start(_hass: HomeAssistant) -> None:
        entry.async_create_background_task(
            hass, _run(), name=f"{DOMAIN} time-of-use split {entry.entry_id}"
        )

    if hass.state is CoreState.running:
        _start(hass)
    else:
        entry.async_on_unload(async_at_started(hass, _start))


async def async_update_tou_split(hass: HomeAssistant, entry: ConfigEntry) -> int:
    """Recompute [entry]'s time-of-use series and store what changed; return the rows written.

    Runs one at a time per entry, and only once Home Assistant has started.
    """
    locks: dict[str, asyncio.Lock] = hass.data.setdefault(_LOCKS, {})
    async with locks.setdefault(entry.entry_id, asyncio.Lock()):
        await async_flush_recorder(hass)
        owned = await _async_statistic_ids_for_entry(hass, entry.entry_id)
        metadata = await get_instance(hass).async_add_executor_job(
            lambda: get_metadata(hass, statistic_ids=set(owned))
        )
        written = 0
        for usage_id in owned:
            # Gas and water have forward series too, but no time-of-use price.
            if (
                not usage_id.endswith(_FORWARD)
                or usage_id not in metadata
                or metadata[usage_id][1]["unit_of_measurement"] != UnitOfEnergy.KILO_WATT_HOUR
                or usage_id.endswith("_gas_forward")
            ):
                continue
            base = usage_id.removesuffix(_FORWARD)
            written += await _async_split_one(hass, metadata[usage_id][1], base, "")
            cost_id = f"{base}{_COST}"
            if cost_id in metadata:
                written += await _async_split_one(hass, metadata[cost_id][1], base, _COST)
        if written:
            _LOGGER.info("Entry %s: wrote %d time-of-use statistic rows", entry.entry_id, written)
        return written


async def _async_split_one(
    hass: HomeAssistant, source: StatisticMetaData, base: str, suffix: str
) -> int:
    """Split one stored total into its three period series; return the rows written.

    [suffix] is "" for usage and "_cost" for cost. Cost keeps the ``_cost`` ending every other
    cost statistic has, which is how the rest of the integration tells the two apart.
    """
    source_id = source["statistic_id"]
    targets = {bucket: f"{base}_{bucket}{suffix}" for bucket in _LABELS}
    stored = await _async_hourly_sums(hass, {source_id, *targets.values()})
    split = split_by_bucket(stored.get(source_id, {}))

    # Rows for hours the total no longer has can't be deleted one at a time, so start over.
    stale = [
        statistic_id
        for bucket, statistic_id in targets.items()
        if stored.get(statistic_id, {}).keys() - split[bucket].keys()
    ]
    if stale:
        get_instance(hass).async_clear_statistics(stale)
        await async_flush_recorder(hass)
        for statistic_id in stale:
            stored.pop(statistic_id)

    written = 0
    for bucket, statistic_id in targets.items():
        current = stored.get(statistic_id, {})
        rows: list[StatisticData] = [
            {"start": datetime.fromtimestamp(start, tz=UTC), "state": total, "sum": total}
            for start, total in split[bucket].items()
            if start not in current or abs(current[start] - total) > _SUM_TOLERANCE
        ]
        if not rows:
            continue
        metadata: StatisticMetaData = {
            **source,
            "statistic_id": statistic_id,
            "name": _name(source["name"], bucket),
        }
        async_add_external_statistics(hass, metadata, rows)
        written += len(rows)
    return written


async def _async_hourly_sums(
    hass: HomeAssistant, statistic_ids: set[str]
) -> dict[str, dict[float, float]]:
    """Every stored hourly running total of [statistic_ids], keyed by the hour's epoch start."""
    by_id = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime.fromtimestamp(0, tz=UTC),
        None,
        statistic_ids,
        "hour",
        None,
        {"sum"},
    )
    return {
        statistic_id: {row["start"]: row["sum"] for row in rows if row.get("sum") is not None}
        for statistic_id, rows in by_id.items()
    }


def _name(source_name: str | None, bucket: str) -> str:
    """The period's display name: "… Electricity Forward (…)" → "… Electricity Off-Peak (…)"."""
    label = _LABELS[bucket]
    name = source_name or "Electricity"
    if " Forward" in name:
        return name.replace(" Forward", f" {label}", 1)
    if " Cost" in name:
        return name.replace(" Cost", f" {label} Cost", 1)
    return f"{name} {label}"
