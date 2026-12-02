"""One undo-and-report path for a zone bypass call, whatever way it ended."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING

from .zone_notifications import notify_still_changed_zones_by_panel

if TYPE_CHECKING:
    from collections.abc import Coroutine, Sequence

    from elke27_lib import PanelSnapshot, ZoneState

    from homeassistant.core import HomeAssistant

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
    hass: HomeAssistant,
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
    """
    by_entry: dict[str, list[ZoneState]] = {}
    coordinators = {}
    for zone, runtime_data, entry_id, _entity_id in pending:
        by_entry.setdefault(entry_id, []).append(zone)
        coordinators[entry_id] = runtime_data.coordinator
    restored: list[ZoneState] = []
    still_changed: list[ZoneState] = []
    unconfirmed: list[ZoneState] = []
    left_by_entry: dict[str, list[ZoneState]] = {}
    for entry_id, zones in by_entry.items():
        coordinator = coordinators[entry_id]
        acknowledged, _failed = await coordinator.async_rollback_bypasses(
            tuple(zones), code, bypassed=not bypass
        )
        read_ok = await coordinator.async_refresh_zone_status()
        snapshot = coordinator.get_snapshot() if read_ok else None
        acknowledged_ids = {zone.zone_id for zone in acknowledged}
        for zone in reversed(zones):
            verdict = _restored_or_not(zone, snapshot, acknowledged_ids, bypass=bypass)
            if verdict is True:
                restored.append(zone)
                continue
            (unconfirmed if verdict is None else still_changed).append(zone)
            left_by_entry.setdefault(entry_id, []).append(zone)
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
    if left_by_entry:
        notify_still_changed_zones_by_panel(
            hass, zones_by_config_entry=left_by_entry, bypass=bypass
        )
    return ZoneBypassOutcome(
        restored=tuple(restored),
        still_changed=tuple(still_changed),
        unconfirmed=tuple(unconfirmed),
    )


async def async_complete_despite_cancel[T](work: Coroutine[None, None, T]) -> T:
    """
    Run ``work`` to the end even when the caller is cancelled meanwhile.

    The work runs in its own task. A cancellation of the caller is held back
    until the work has finished and is then raised, so an undo that has started
    is never abandoned. Cancelling the caller more than once does not change that.
    """
    task = asyncio.ensure_future(work)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result
