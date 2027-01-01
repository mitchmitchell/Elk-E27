"""Locks for the Elke27 integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from elke27_lib.errors import Elke27PinRequiredError

from homeassistant.components.lock import LockEntity
from homeassistant.const import Platform
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import Elke27DataUpdateCoordinator
from .entity import (
    async_track_inventory,
    build_unique_id,
    device_info_for_entry,
    raise_if_not_sent,
    unique_base,
)
from .errors import PinAction, pin_required_error

if TYPE_CHECKING:
    from collections.abc import Mapping

    from elke27_lib import LockState, PanelSnapshot

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .models import Elke27ConfigEntry

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: Elke27ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Elke27 locks from a config entry."""
    data = entry.runtime_data
    coordinator = data.coordinator
    known_ids: set[int] = set()

    def _async_add_locks(locks: Mapping[int, LockState]) -> None:
        entities: list[Elke27Lock] = []
        if not locks:
            _LOGGER.debug("No locks available for entity creation")
            return
        for lock_id, lock in locks.items():
            if lock_id in known_ids:
                continue
            known_ids.add(lock_id)
            entities.append(Elke27Lock(coordinator, entry, lock_id, lock))
        if entities:
            async_add_entities(entities)

    async_track_inventory(
        hass,
        entry,
        Platform.LOCK,
        known_ids,
        lambda snapshot: snapshot.locks,
        _async_add_locks,
    )


class Elke27Lock(CoordinatorEntity[Elke27DataUpdateCoordinator], LockEntity):
    """Representation of an Elke27 lock."""

    _attr_has_entity_name = True
    _attr_translation_key = "lock"

    def __init__(
        self,
        coordinator: Elke27DataUpdateCoordinator,
        entry: Elke27ConfigEntry,
        lock_id: int,
        lock: LockState,
    ) -> None:
        """Initialize the lock entity."""
        super().__init__(coordinator)
        self._lock_id = lock_id
        self._attr_name = lock.name or f"Lock {lock_id}"
        self._attr_unique_id = build_unique_id(
            unique_base(coordinator, entry),
            lock_id,
        )
        self._attr_device_info = device_info_for_entry(coordinator, entry)
        self._missing_logged = False

    @property
    def is_locked(self) -> bool | None:
        """Return if the lock is locked."""
        lock = _get_lock(self.coordinator.data, self._lock_id)
        if lock is None:
            self._log_missing()
            return None
        if lock.locked is not None:
            return bool(lock.locked)
        status = lock.status
        if isinstance(status, str):
            normalized = status.strip().upper()
            if normalized in {"ON", "LOCKED"}:
                return True
            if normalized in {"OFF", "UNLOCKED"}:
                return False
        return None

    @property
    def available(self) -> bool:
        """Return if the entity is available."""
        return super().available and self.coordinator.is_ready

    async def async_lock(self, **_kwargs: Any) -> None:
        """Lock if supported by the client."""
        try:
            sent = await self.coordinator.async_set_lock(self._lock_id, locked=True)
            raise_if_not_sent(sent=sent, coordinator=self.coordinator)
        except Elke27PinRequiredError as err:
            action: PinAction = "lock"
            raise pin_required_error(action) from err

    async def async_unlock(self, **_kwargs: Any) -> None:
        """Unlock if supported by the client."""
        try:
            sent = await self.coordinator.async_set_lock(self._lock_id, locked=False)
            raise_if_not_sent(sent=sent, coordinator=self.coordinator)
        except Elke27PinRequiredError as err:
            action: PinAction = "unlock"
            raise pin_required_error(action) from err

    def _log_missing(self) -> None:
        """Log when the lock snapshot is missing."""
        if self._missing_logged:
            return
        self._missing_logged = True
        _LOGGER.debug("Lock %s missing from snapshot", self._lock_id)


def _get_lock(snapshot: PanelSnapshot, lock_id: int) -> LockState | None:
    return snapshot.locks.get(lock_id)
