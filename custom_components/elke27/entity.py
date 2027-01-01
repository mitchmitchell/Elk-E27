"""Shared entity helpers for the Elke27 integration."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import re
from typing import TYPE_CHECKING

from homeassistant.const import Platform
from homeassistant.core import callback
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.device_registry import (
    CONNECTION_NETWORK_MAC,
    ChildDeviceInfo,
    DeviceInfo,
    format_mac,
)
from homeassistant.helpers.typing import Undefined

from .const import CONF_PANEL_MAC, CONF_PANEL_MAC_FILLED, DOMAIN, ISSUE_NOT_ON_PANEL
from .errors import (
    NOT_ACCEPTED_TRANSLATION_KEY,
    NOT_CONNECTED_TRANSLATION_KEY,
    homeassistant_error,
)
from .identity import panel_serial_from_info

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from elke27_lib import (
        AreaState,
        PanelInfo,
        PanelInventory,
        PanelSnapshot,
        ZoneState,
    )

    from homeassistant.core import Event, HomeAssistant

    from .coordinator import Elke27DataUpdateCoordinator
    from .models import Elke27ConfigEntry

_LOGGER = logging.getLogger(__name__)

_NAME_SAFE_RE = re.compile(r"[^A-Za-z0-9 _-]")


def sanitize_name(name: str | None) -> str | None:
    """Normalize entity names to Home Assistant-safe characters."""
    if name is None:
        return None
    return name


_PANEL_FIELDS: dict[str, Callable[[PanelInfo], str | None]] = {
    "name": lambda panel: panel.panel_name,
    "mac": lambda panel: panel.mac,
    "serial": lambda panel: panel.serial,
    "model": lambda panel: panel.model,
    "firmware": lambda panel: panel.firmware,
}


def get_panel_field(
    snapshot: PanelSnapshot | None, panel_name: str | None, field: str
) -> str | None:
    """Return a field from the current panel snapshot."""
    if field == "name" and panel_name:
        return sanitize_name(panel_name)
    if snapshot is None:
        return None
    value = _PANEL_FIELDS[field](snapshot.panel)
    return sanitize_name(value) if field == "name" else value


def stored_panel_mac(entry: Elke27ConfigEntry) -> str | None:
    """Return the stored discovery MAC (12 uppercase hex) or None."""
    value = entry.data.get(CONF_PANEL_MAC)
    return value if isinstance(value, str) and value else None


def _set_or_undefined(value: str | None) -> str | Undefined:
    """Return value, or Undefined so a missing field leaves the registry alone."""
    return Undefined if value is None else value


def device_info_for_entry(
    coordinator: Elke27DataUpdateCoordinator,
    entry: Elke27ConfigEntry,
) -> DeviceInfo:
    """Build the panel device info, for its registration and its entities."""
    snapshot = coordinator.data
    panel_name = (
        get_panel_field(snapshot, coordinator.panel_name, "name") or entry.title
    )
    mac = get_panel_field(snapshot, coordinator.panel_name, "mac")
    if not mac and (stored_mac := stored_panel_mac(entry)):
        mac = format_mac(stored_mac)
    return DeviceInfo(
        connections={(CONNECTION_NETWORK_MAC, mac)} if mac else Undefined,
        identifiers={(DOMAIN, entry_identity_key(coordinator, entry))},
        name=panel_name,
        model=_set_or_undefined(
            get_panel_field(snapshot, coordinator.panel_name, "model")
        ),
        sw_version=_set_or_undefined(
            get_panel_field(snapshot, coordinator.panel_name, "firmware")
        ),
        serial_number=_set_or_undefined(
            get_panel_field(snapshot, coordinator.panel_name, "serial")
        ),
    )


AREA_DEVICE_MODEL = "Area"


def area_device_identifier(key: str, area_id: int) -> str:
    """Return the area device identifier, same shape as the area unique_id."""
    return f"{key}:area:{area_id}"


def area_id_from_device_identifier(key: str, identifier: str) -> int | None:
    """Return N for an identifier `<key>:area:<N>` of this entry, else None."""
    prefix = f"{key}:area:"
    if not identifier.startswith(prefix):
        return None
    suffix = identifier[len(prefix) :]
    if not suffix.isascii() or not suffix.isdecimal():
        return None
    return int(suffix)


def area_has_device(snapshot: PanelSnapshot | None, area_id: int | None) -> bool:
    """
    Return True when this area gets its own device.

    E2 Q2 (#263): every area the library reports in snapshot.areas gets a
    device, with no zone-count filter. Change this one function to filter
    areas differently.
    """
    if snapshot is None or area_id is None or area_id == 0:
        return False
    return area_id in snapshot.areas


def area_device_name(area_id: int, area: AreaState | None) -> str:
    """Return the area device name: the panel's area name or "Area N"."""
    name = sanitize_name(area.name) if area is not None else None
    return name or f"Area {area_id}"


def registry_is_child_area_device(
    hass: HomeAssistant, config_entry_id: str, identifier: str
) -> bool:
    """
    Return True when 0.2.0 registered this area device as a child device.

    0.2.0 on HA 2026.10 created area devices as child devices, and the same
    identifiers can't be registered again as a regular device. Checked from
    the registry each time, so areas the panel reports after setup get the
    right layout too.
    """
    return (
        dr.async_get(hass).async_get_child_device_by_identifier(
            (DOMAIN, identifier), config_entry_id
        )
        is not None
    )


def zone_entity_name(zone_name: str, area_name: str | None) -> str:
    """
    Return the zone entity name shown under its device.

    E2 Q3 (#263): keep the panel's zone name verbatim; a leading area name is
    not stripped ("Garage Garage door"). Change this one function to strip it.
    """
    del area_name
    return zone_name


def area_device_info(
    coordinator: Elke27DataUpdateCoordinator,
    entry: Elke27ConfigEntry,
    area_id: int,
    area: AreaState | None,
) -> DeviceInfo | ChildDeviceInfo:
    """
    Build device info for an area device; entity registration creates it.

    The panel device is registered once in async_setup_entry and its id kept on
    the coordinator; the area device links to it with via_device_id. Areas that
    0.2.0 already registered as child devices keep a ChildDeviceInfo.
    """
    key = entry_identity_key(coordinator, entry)
    identifier = area_device_identifier(key, area_id)
    identifiers = {(DOMAIN, identifier)}
    name = area_device_name(area_id, area)
    panel_device_id = coordinator.panel_device_id
    if registry_is_child_area_device(coordinator.hass, entry.entry_id, identifier):
        # Only areas 0.2.0 already created stay child devices, so their device
        # and entity IDs are kept; every other area uses via_device_id below.
        return ChildDeviceInfo(
            identifiers=identifiers, name=name, parent_device_id=panel_device_id
        )
    # via_device_id, not ChildDeviceInfo: entity IDs must stay stable
    # (alarm_control_panel.<area>, binary_sensor.<area>_<zone>). A child device
    # would prefix every entity ID with the panel name.
    return DeviceInfo(
        identifiers=identifiers,
        name=name,
        model=AREA_DEVICE_MODEL,
        via_device_id=panel_device_id,
    )


def device_info_for_zone(
    coordinator: Elke27DataUpdateCoordinator,
    entry: Elke27ConfigEntry,
    zone: ZoneState,
) -> DeviceInfo | ChildDeviceInfo:
    """Return the zone's area device, or the panel device when it has none."""
    snapshot = coordinator.data
    area_id = zone.area_id
    if (
        snapshot is not None
        and area_id is not None
        and area_has_device(snapshot, area_id)
    ):
        return area_device_info(
            coordinator, entry, area_id, snapshot.areas.get(area_id)
        )
    return device_info_for_entry(coordinator, entry)


def entry_identity_key(
    coordinator: Elke27DataUpdateCoordinator,
    entry: Elke27ConfigEntry,
) -> str:
    """
    Return identity: formatted MAC, panel serial, or entry id if both absent.

    Tier 1 is the discovery MAC stored at entry creation (CONF_PANEL_MAC). A MAC
    filled in later (CONF_PANEL_MAC_FILLED) is ignored here so an existing
    entry's entity and device identity never changes in place.
    """
    stored_mac = stored_panel_mac(entry)
    if stored_mac and not entry.data.get(CONF_PANEL_MAC_FILLED):
        return format_mac(stored_mac)
    snapshot = coordinator.data
    mac = get_panel_field(snapshot, None, "mac")
    if mac:
        return format_mac(str(mac))
    serial = get_panel_field(snapshot, None, "serial")
    if serial is not None:
        panel_serial = panel_serial_from_info({"serial": serial})
        if panel_serial:
            return panel_serial
    return entry.entry_id


def unique_base(
    coordinator: Elke27DataUpdateCoordinator,
    entry: Elke27ConfigEntry,
) -> str:
    """Return the stable unique ID base for this config entry."""
    return entry_identity_key(coordinator, entry)


def build_unique_id(base: str, numeric_id: int | str) -> str:
    """
    Build a stable unique ID in <base>:<id> format (0.2.0, ADR-0126 decision).

    No platform segment: HA scopes unique IDs per entity platform, and each
    platform here has one kind of entity. Device identifiers keep their own
    `<key>:area:<N>` shape.
    """
    return f"{base}:{numeric_id}"


def numeric_id_from_unique_id(base: str, unique_id: str) -> int | None:
    """Return N for a unique ID `<base>:<N>` of this entry, else None."""
    prefix = f"{base}:"
    if not unique_id.startswith(prefix):
        return None
    suffix = unique_id[len(prefix) :]
    if not suffix.isascii() or not suffix.isdecimal():
        return None
    return int(suffix)


@dataclass(frozen=True, slots=True)
class InventoryDomain:
    """One inventory domain: its label, its diagnostics key and its id set."""

    label: str
    key: str
    ids: Callable[[PanelInventory], frozenset[int] | None]


INVENTORY_DOMAINS: dict[str, InventoryDomain] = {
    Platform.ALARM_CONTROL_PANEL: InventoryDomain(
        "Areas", "areas", lambda inventory: inventory.areas
    ),
    Platform.BINARY_SENSOR: InventoryDomain(
        "Zones", "zones", lambda inventory: inventory.zones
    ),
    Platform.SWITCH: InventoryDomain(
        "Outputs", "outputs", lambda inventory: inventory.outputs
    ),
    Platform.LIGHT: InventoryDomain(
        "Lights", "lights", lambda inventory: inventory.lights
    ),
    Platform.LOCK: InventoryDomain("Locks", "locks", lambda inventory: inventory.locks),
    Platform.CLIMATE: InventoryDomain(
        "Thermostats", "thermostats", lambda inventory: inventory.thermostats
    ),
}


def not_on_panel_issue_id(entry_id: str) -> str:
    """Return the Repairs issue id for this entry's entities not on the panel."""
    return f"{ISSUE_NOT_ON_PANEL}_{entry_id}"


def _platform_entries(
    hass: HomeAssistant, entry: Elke27ConfigEntry, platform: str
) -> list[tuple[int, er.RegistryEntry]]:
    """Return (id, registry entry) for this entry's `<base>:<id>` entities."""
    base = unique_base(entry.runtime_data.coordinator, entry)
    return sorted(
        (
            (numeric_id, reg)
            for reg in er.async_entries_for_config_entry(
                er.async_get(hass), entry.entry_id
            )
            if reg.domain == platform
            and (numeric_id := numeric_id_from_unique_id(base, reg.unique_id))
            is not None
        ),
        key=lambda item: item[0],
    )


def not_on_panel_entries(
    hass: HomeAssistant, entry: Elke27ConfigEntry, platform: str
) -> list[tuple[int, er.RegistryEntry]]:
    """
    Return the entities the integration disabled as not on the panel.

    Only the integration disables these entities, so disabled_by=INTEGRATION
    marks the ids a complete inventory left out. Sorted by id.
    """
    return [
        (numeric_id, reg)
        for numeric_id, reg in _platform_entries(hass, entry, platform)
        if reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    ]


def not_on_panel_by_platform(
    hass: HomeAssistant, entry: Elke27ConfigEntry
) -> dict[str, list[tuple[int, er.RegistryEntry]]]:
    """Return each platform's entities not on the panel, for platforms with any."""
    return {
        platform: entries
        for platform in INVENTORY_DOMAINS
        if (entries := not_on_panel_entries(hass, entry, platform))
    }


@callback
def async_refresh_not_on_panel_issue(
    hass: HomeAssistant, entry: Elke27ConfigEntry
) -> None:
    """Raise or update the entry's issue of ids not on the panel, or clear it."""
    issue_id = not_on_panel_issue_id(entry.entry_id)
    if not not_on_panel_by_platform(hass, entry):
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        data={"entry_id": entry.entry_id, "flow": ISSUE_NOT_ON_PANEL},
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_NOT_ON_PANEL,
    )


@callback
def async_track_not_on_panel_removals(
    hass: HomeAssistant, entry: Elke27ConfigEntry
) -> None:
    """Refresh the not-on-panel issue when an entity is removed from the registry."""
    issue_id = not_on_panel_issue_id(entry.entry_id)

    @callback
    def _async_entity_removed(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        if (
            event.data["action"] == "remove"
            and ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
        ):
            async_refresh_not_on_panel_issue(hass, entry)

    entry.async_on_unload(
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _async_entity_removed)
    )


@callback
def async_reconcile_inventory(
    hass: HomeAssistant,
    entry: Elke27ConfigEntry,
    snapshot: PanelSnapshot,
    platform: str,
    ids: frozenset[int],
) -> None:
    """
    Match this platform's registry entries to the panel's complete inventory.

    Nothing happens unless the snapshot carries an inventory. An entity whose
    id is missing from ids is disabled by the integration, and one Repairs
    issue per entry lists those ids by platform; nothing is deleted. An id that
    is back is re-enabled only if the integration disabled it. Any other
    disabled_by, such as the user's own, is never changed.
    """
    if snapshot.inventory is None:
        return
    registry = er.async_get(hass)
    retired: list[int] = []
    for numeric_id, reg in _platform_entries(hass, entry, platform):
        if numeric_id in ids:
            if reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION:
                registry.async_update_entity(reg.entity_id, disabled_by=None)
        elif reg.disabled_by is None:
            registry.async_update_entity(
                reg.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
            )
            retired.append(numeric_id)
    if retired:
        _LOGGER.warning(
            "%s no longer on the panel, their entities are disabled: %s; "
            "see Settings > System > Repairs",
            INVENTORY_DOMAINS[platform].label,
            _id_list(retired),
        )
    async_refresh_not_on_panel_issue(hass, entry)


@callback
def async_track_inventory[T](
    hass: HomeAssistant,
    entry: Elke27ConfigEntry,
    platform: str,
    known_ids: set[int],
    objects: Callable[[PanelSnapshot], Mapping[int, T]],
    add_entities: Callable[[Mapping[int, T]], None],
) -> None:
    """
    Add this platform's entities, and reconcile each session's inventory once.

    add_entities gets the domain's snapshot objects. Once the domain's
    inventory is set, it gets only the ids the inventory lists, so the others
    get no entity. A domain whose inventory field is None gets no reconcile. The last
    reconciled id set is cleared while there is none, so every new session
    reconciles once. The previous set is kept across that gap to find ids
    whose entity was deleted while they were retired, so they are added again.
    """
    coordinator = entry.runtime_data.coordinator
    domain = INVENTORY_DOMAINS[platform]
    reconciled: frozenset[int] | None = None
    previous: frozenset[int] | None = None

    def _forget_deleted(ids: frozenset[int]) -> None:
        if previous is None:
            return
        registry = er.async_get(hass)
        base = unique_base(coordinator, entry)
        for numeric_id in [n for n in known_ids if n in ids and n not in previous]:
            unique_id = build_unique_id(base, numeric_id)
            if registry.async_get_entity_id(platform, DOMAIN, unique_id) is None:
                known_ids.discard(numeric_id)

    @callback
    def _listed(snapshot: PanelSnapshot, ids: frozenset[int] | None) -> Mapping[int, T]:
        found = objects(snapshot)
        if ids is None:
            return found
        return {n: obj for n, obj in found.items() if n in ids}

    @callback
    def _async_update() -> None:
        nonlocal reconciled, previous
        snapshot = coordinator.data
        inventory = snapshot.inventory
        ids = None if inventory is None else domain.ids(inventory)
        if ids is None or ids == reconciled:
            reconciled = ids
            add_entities(_listed(snapshot, ids))
            return
        _forget_deleted(ids)
        add_entities(_listed(snapshot, ids))
        async_reconcile_inventory(hass, entry, snapshot, platform, ids)
        reconciled = previous = ids

    _async_update()
    entry.async_on_unload(coordinator.async_add_listener(_async_update))


def _id_list(ids: list[int]) -> str:
    return ", ".join(str(numeric_id) for numeric_id in ids)


def panel_display_name(
    snapshot: PanelSnapshot,
    coordinator: Elke27DataUpdateCoordinator,
    entry: Elke27ConfigEntry,
) -> str | None:
    """Return the panel name from the coordinator, snapshot, or entry title."""
    return get_panel_field(snapshot, coordinator.panel_name, "name") or entry.title


def raise_if_not_sent(*, sent: bool, coordinator: Elke27DataUpdateCoordinator) -> None:
    """
    Raise when the coordinator reports a command did not go through.

    "Not connected" only when there is no client; otherwise the panel answered
    without accepting it.
    """
    if sent:
        return
    if coordinator.client is None:
        raise homeassistant_error(translation_key=NOT_CONNECTED_TRANSLATION_KEY)
    raise homeassistant_error(translation_key=NOT_ACCEPTED_TRANSLATION_KEY)
