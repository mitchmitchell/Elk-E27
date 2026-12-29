"""Binary sensors for Elke27 zones."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.binary_sensor.const import BinarySensorDeviceClass
from homeassistant.const import Platform
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import Elke27DataUpdateCoordinator
from .entity import (
    area_has_device,
    async_reconcile_inventory,
    build_unique_id,
    device_info_for_zone,
    snapshot_is_full,
    unique_base,
    zone_entity_name,
)

if TYPE_CHECKING:
    from elke27_lib import PanelSnapshot, ZoneDefinition, ZoneState

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .models import Elke27ConfigEntry

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

_ZONE_ICON_BY_DEFINITION = {
    "UNDEFINED": "mdi:help-circle-outline",
    "BURG EE DELAY": "mdi:door-closed-lock",
    "BURG PERIM INST": "mdi:window-closed",
    "BURG INTERIOR": "mdi:motion-sensor",
    "BURG 24HR": "mdi:shield-alert",
    "BURG BOX TAMPER": "mdi:shield-off-outline",
    "FIRE": "mdi:fire",
    "CARBON MONOXIDE": "mdi:molecule-co",
    "PANIC": "mdi:alert-octagon",
    "MEDICAL": "mdi:medical-bag",
    "AUTOMATION": "mdi:home-automation",
    "POWER SUPERVISION": "mdi:power",
    "WATER": "mdi:water",
    "HILO TEMP": "mdi:thermometer",
}
_ZONE_OPEN_ICON_BY_DEFINITION = {
    "BURG EE DELAY": "mdi:door-open",
    "BURG PERIM INST": "mdi:window-open",
    "BURG INTERIOR": "mdi:motion-sensor",
    "BURG 24HR": "mdi:shield-alert",
    "BURG BOX TAMPER": "mdi:shield-off-outline",
    "FIRE": "mdi:fire-alert",
    "CARBON MONOXIDE": "mdi:molecule-co",
    "PANIC": "mdi:alert-octagon",
    "MEDICAL": "mdi:medical-bag",
    "AUTOMATION": "mdi:home-automation",
    "POWER SUPERVISION": "mdi:power-alert",
    "WATER": "mdi:water-alert",
    "HILO TEMP": "mdi:thermometer-alert",
}

# Device class by Zone Definition, per Elk guidance: the panel records each
# zone's logical definition, not the physical sensor, so the definition alone
# decides the class. Zone names and zone types never affect it. Definitions not
# listed here get no device class (a generic binary sensor).
_DEVICE_CLASS_BY_DEFINITION: dict[str, BinarySensorDeviceClass] = {
    "BURG INTERIOR": BinarySensorDeviceClass.MOTION,
    "BURG PERIM INST": BinarySensorDeviceClass.OPENING,
    "BURG EE DELAY": BinarySensorDeviceClass.OPENING,
    "FIRE": BinarySensorDeviceClass.SMOKE,
    "CARBON MONOXIDE": BinarySensorDeviceClass.CO,
    "WATER": BinarySensorDeviceClass.MOISTURE,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: Elke27ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Elke27 zone binary sensors from a config entry."""
    data = entry.runtime_data
    coordinator = data.coordinator
    known_ids: set[int] = set()
    skipped_zone_ids: set[int] = set()

    def _async_add_zones() -> None:
        snapshot = coordinator.data
        entities: list[Elke27ZoneBinarySensor] = []
        if not snapshot.zones:
            _LOGGER.debug("No zones available for entity creation")
            return
        added = 0
        skipped = 0
        deferred = 0
        for zone_id, zone in snapshot.zones.items():
            zone_definition = snapshot.zone_definitions.get(zone_id)
            definition = _zone_definition_value(zone_definition)
            if definition == "UNDEFINED":
                if zone_id not in skipped_zone_ids:
                    _LOGGER.debug(
                        "Skipping zone entity %s (%s): definition=UNDEFINED",
                        zone_id,
                        zone.name,
                    )
                    skipped_zone_ids.add(zone_id)
                skipped += 1
                continue
            skipped_zone_ids.discard(zone_id)
            if zone_id in known_ids:
                continue
            # The device is fixed at creation. A zone whose area is not in this
            # snapshot waits until the area appears or the snapshot is full;
            # otherwise it would stay on the panel device until a reload.
            if (
                zone.area_id
                and not area_has_device(snapshot, zone.area_id)
                and not snapshot_is_full(snapshot)
            ):
                deferred += 1
                continue
            known_ids.add(zone_id)
            entities.append(
                Elke27ZoneBinarySensor(
                    coordinator, entry, zone_id, zone, zone_definition
                )
            )
            added += 1
        _LOGGER.debug(
            "Adding %s zone entities (skipped %s UNDEFINED, deferred %s)",
            added,
            skipped,
            deferred,
        )
        if entities:
            async_add_entities(entities)

    reconciled: frozenset[int] | None = None
    previous: frozenset[int] | None = None

    def _async_forget_deleted(zones: frozenset[int]) -> None:
        """Forget listed zones the last inventory left out whose entity is gone."""
        if previous is None:
            return
        registry = er.async_get(hass)
        base = unique_base(coordinator, entry)
        for zone_id in [z for z in known_ids if z in zones and z not in previous]:
            unique_id = build_unique_id(base, zone_id)
            if (
                registry.async_get_entity_id(Platform.BINARY_SENSOR, DOMAIN, unique_id)
                is None
            ):
                known_ids.discard(zone_id)

    def _async_update() -> None:
        """
        Add zones, and reconcile each session's inventory once.

        The last reconciled zone set is cleared while a snapshot has no
        inventory, so every new session reconciles once. The previous set is
        kept across that gap to find zones deleted while they were retired.
        """
        nonlocal reconciled, previous
        snapshot = coordinator.data
        inventory = snapshot.inventory
        zones = None if inventory is None else inventory.zones
        if zones is None or zones == reconciled:
            reconciled = zones
            _async_add_zones()
            return
        _async_forget_deleted(zones)
        _async_add_zones()
        async_reconcile_inventory(hass, entry, snapshot, Platform.BINARY_SENSOR, zones)
        reconciled = previous = zones

    _async_update()
    entry.async_on_unload(coordinator.async_add_listener(_async_update))


class Elke27ZoneBinarySensor(
    CoordinatorEntity[Elke27DataUpdateCoordinator], BinarySensorEntity
):
    """Representation of an Elke27 zone."""

    _attr_has_entity_name = True
    _attr_translation_key = "zone"

    def __init__(
        self,
        coordinator: Elke27DataUpdateCoordinator,
        entry: Elke27ConfigEntry,
        zone_id: int,
        zone: ZoneState,
        zone_definition: ZoneDefinition | None,
    ) -> None:
        """Initialize the zone entity."""
        super().__init__(coordinator)
        self._entry = entry
        self._zone_id = zone_id
        snapshot = coordinator.data
        area = (
            snapshot.areas.get(zone.area_id)
            if snapshot is not None and zone.area_id is not None
            else None
        )
        self._attr_name = zone_entity_name(
            _zone_name(zone, zone_definition) or f"Zone {zone_id}",
            area.name if area is not None else None,
        )
        self._attr_unique_id = build_unique_id(
            unique_base(coordinator, entry),
            zone_id,
        )
        self._attr_device_info = device_info_for_zone(coordinator, entry, zone)
        self._attr_device_class = _zone_device_class(zone_definition)

    @property
    def is_on(self) -> bool | None:
        """Return if the zone is open."""
        zone = _get_zone(self.coordinator.data, self._zone_id)
        if zone is None:
            return None
        open_state = zone.open
        if open_state is None:
            return None
        return bool(open_state)

    @property
    def icon(self) -> str | None:
        """Return the zone icon, or None when the user picked a device class."""
        entry = self.registry_entry
        if entry is not None and entry.device_class:
            return None
        zone = _get_zone(self.coordinator.data, self._zone_id)
        if zone is None:
            return None
        definition = _zone_definition_value(
            _zone_definition_entry(self.coordinator.data, self._zone_id)
        )
        if not definition:
            return None
        open_state = zone.open
        if open_state is None:
            return None
        if open_state:
            return _ZONE_OPEN_ICON_BY_DEFINITION.get(
                definition
            ) or _ZONE_ICON_BY_DEFINITION.get(definition)
        return _ZONE_ICON_BY_DEFINITION.get(definition)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        zone = _get_zone(self.coordinator.data, self._zone_id)
        if zone is None:
            return {}
        return {
            "definition": _zone_definition_text(
                _zone_definition_entry(self.coordinator.data, self._zone_id)
            ),
            "bypassed": zone.bypassed,
            "trouble": zone.trouble,
        }

    @property
    def available(self) -> bool:
        """Return if the entity is available."""
        return super().available and self.coordinator.is_ready


def _get_zone(snapshot: PanelSnapshot, zone_id: int) -> ZoneState | None:
    return snapshot.zones.get(zone_id)


def _zone_definition_entry(
    snapshot: PanelSnapshot, zone_id: int
) -> ZoneDefinition | None:
    return snapshot.zone_definitions.get(zone_id)


def _zone_definition_text(zone_definition: ZoneDefinition | None) -> str | None:
    """
    Return the Zone Definition exactly as the panel reports it.

    This is the only reader of ``ZoneDefinition.definition``.
    """
    if zone_definition is None or not zone_definition.definition:
        return None
    return zone_definition.definition


def _zone_definition_value(zone_definition: ZoneDefinition | None) -> str | None:
    """Return the Zone Definition stripped and upper-cased, or None when blank."""
    text = _zone_definition_text(zone_definition)
    if text is None:
        return None
    return text.strip().upper() or None


def _zone_name(zone: ZoneState, zone_definition: ZoneDefinition | None) -> str | None:
    if zone_definition is not None and zone_definition.name:
        return str(zone_definition.name)
    if zone.name:
        return str(zone.name)
    return None


def _zone_device_class(
    zone_definition: ZoneDefinition | None,
) -> BinarySensorDeviceClass | None:
    definition = _zone_definition_value(zone_definition)
    if definition is None:
        return None
    return _DEVICE_CLASS_BY_DEFINITION.get(definition)
