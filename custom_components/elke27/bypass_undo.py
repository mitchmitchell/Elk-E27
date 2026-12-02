"""One undo-and-report path for a zone bypass call, whatever way it ended."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Coroutine, Sequence

    from elke27_lib import PanelSnapshot, ZoneState

    from homeassistant.core import HomeAssistant

    from .coordinator import Elke27DataUpdateCoordinator
    from .models import Elke27RuntimeData

_LOGGER = logging.getLogger(__package__)

type ZoneBypassTarget = tuple[ZoneState, Elke27RuntimeData, str, str]


@dataclass(frozen=True)
class ZoneBypassOutcome:
    """
    What the panel showed for every zone a bypass call may have changed.

    ``restored`` zones are back at their original state. ``still_changed`` zones
    show the changed state. ``unconfirmed`` zones could not be read back and
    their rollback write was not acknowledged.
    """

    restored: tuple[ZoneState, ...] = ()
    still_changed: tuple[ZoneState, ...] = ()
    unconfirmed: tuple[ZoneState, ...] = ()


def _restored_or_not(
    zone: ZoneState,
    snapshot: PanelSnapshot | None,
    acknowledged_ids: set[int],
    *,
    bypass: bool,
) -> bool | None:
    """
    Return True when restored, False when still changed, None when unconfirmed.

    The panel's own status wins over the acknowledgement of the rollback write.
    Without a usable status for the zone, an acknowledged write counts as
    restored and anything else is unconfirmed.
    """
    current = snapshot.zones.get(zone.zone_id) if snapshot is not None else None
    state = current.bypassed if current is not None else None
    if snapshot is not None and zone.zone_id in snapshot.stale_zone_ids:
        state = None
    if state is None:
        return True if zone.zone_id in acknowledged_ids else None
    return state is (not bypass)


async def async_undo_zone_bypass(
    pending: Sequence[ZoneBypassTarget],
    code: str,
    *,
    bypass: bool,
) -> ZoneBypassOutcome:
    """
    Write every pending zone back, read the panel once per entry, and report.

    ``pending`` holds the zones whose write was acknowledged and those whose
    outcome is unknown. Each entry is written back, then its zone status is
    read once, and every zone is classified from that read. Zones left changed
    or unconfirmed are logged by zone number and raised as a Repairs issue.
    A failed read that returns False still uses the rollback write's
    acknowledgement as the fallback. An unexpected exception does not: the
    coordinator may no longer be consistent, so those zones stay unconfirmed.
    An unexpected error from one entry does not skip the remaining entries;
    when several reads raise, the first error is raised after every entry has
    been written back and reported.
    """
    by_entry: dict[str, list[ZoneState]] = {}
    coordinators: dict[str, Elke27DataUpdateCoordinator] = {}
    for zone, runtime_data, entry_id, _entity_id in pending:
        by_entry.setdefault(entry_id, []).append(zone)
        coordinators[entry_id] = runtime_data.coordinator
    restored: list[ZoneState] = []
    still_changed: list[ZoneState] = []
    unconfirmed: list[ZoneState] = []
    first_error: Exception | None = None
    for entry_id, zones in by_entry.items():
        coordinator = coordinators[entry_id]
        acknowledged, _failed = await coordinator.async_rollback_bypasses(
            tuple(zones), code, bypassed=not bypass
        )
        try:
            read_ok = await coordinator.async_refresh_zone_status()
        except Exception as err:
            _LOGGER.warning(
                "Zone status read after rollback failed for zones %s: %s",
                ", ".join(str(zone.zone_id) for zone in zones),
                type(err).__name__,
                exc_info=True,
            )
            if first_error is None:
                first_error = err
            snapshot = None
            acknowledged_ids: set[int] = set()
        else:
            snapshot = coordinator.get_snapshot() if read_ok else None
            acknowledged_ids = {zone.zone_id for zone in acknowledged}
        left: list[ZoneState] = []
        for zone in reversed(zones):
            verdict = _restored_or_not(zone, snapshot, acknowledged_ids, bypass=bypass)
            if verdict is True:
                restored.append(zone)
                continue
            (unconfirmed if verdict is None else still_changed).append(zone)
            left.append(zone)
        if left:
            coordinator.async_report_still_changed_zones(left, bypass=bypass)
    if still_changed:
        _LOGGER.warning(
            "Zone bypass failed; zones still changed after rollback: %s",
            ", ".join(str(item.zone_id) for item in still_changed),
        )
    if unconfirmed:
        _LOGGER.warning(
            "Zone bypass failed; zones not confirmed after rollback: %s",
            ", ".join(str(item.zone_id) for item in unconfirmed),
        )
    if first_error is not None:
        raise first_error
    return ZoneBypassOutcome(
        restored=tuple(restored),
        still_changed=tuple(still_changed),
        unconfirmed=tuple(unconfirmed),
    )


async def async_complete_despite_cancel[T](
    hass: HomeAssistant, work: Coroutine[None, None, T]
) -> T:
    """
    Run ``work`` to the end even when the caller is cancelled meanwhile.

    The work runs in a task Home Assistant tracks, so shutdown waits for it. A
    cancellation of the caller is held back until the work has finished and is
    then raised, whether the work succeeded or failed. Cancelling the caller more
    than once does not change that.
    """
    task = hass.async_create_task(work, "elke27 zone bypass undo", eager_start=True)
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait((task,))
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        if not task.cancelled() and (err := task.exception()) is not None:
            _LOGGER.warning(
                "Zone bypass undo failed after the call was cancelled: %s",
                type(err).__name__,
            )
        raise asyncio.CancelledError
    return task.result()
