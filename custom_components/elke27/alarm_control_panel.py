"""Alarm control panel platform for Elke27 areas."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from elke27_lib import AreaState, ArmMode, PanelSnapshot, ZoneState
from elke27_lib.errors import Elke27PinRequiredError

from homeassistant.components.alarm_control_panel import AlarmControlPanelEntity
from homeassistant.components.alarm_control_panel.const import (
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
    CodeFormat,
)
from homeassistant.const import Platform
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .arming import ZoneBypassFailedError, area_faulted_zones, is_definitive_refusal
from .coordinator import Elke27DataUpdateCoordinator
from .entity import (
    area_device_info,
    async_track_inventory,
    build_unique_id,
    raise_if_not_sent,
    unique_base,
)
from .errors import (
    PinAction,
    code_all_zero_error,
    code_not_numeric_error,
    code_rejected_error,
    pin_required_error,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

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
    """Set up Elke27 area alarm control panels from a config entry."""
    data = entry.runtime_data
    coordinator = data.coordinator
    known_ids: set[int] = set()

    def _async_add_areas(listed: frozenset[int] | None) -> None:
        snapshot = coordinator.data
        entities: list[Elke27AreaAlarmControlPanel] = []
        if not snapshot.areas:
            _LOGGER.debug("No areas available for entity creation")
            return
        for area_id, area in snapshot.areas.items():
            if area_id in known_ids or (listed is not None and area_id not in listed):
                continue
            known_ids.add(area_id)
            entities.append(
                Elke27AreaAlarmControlPanel(coordinator, entry, area_id, area)
            )
        if entities:
            _LOGGER.debug("Adding %s area entities", len(entities))
            async_add_entities(entities)

    async_track_inventory(
        hass, entry, Platform.ALARM_CONTROL_PANEL, known_ids, _async_add_areas
    )


class Elke27AreaAlarmControlPanel(
    CoordinatorEntity[Elke27DataUpdateCoordinator], AlarmControlPanelEntity
):
    """Representation of an Elke27 area."""

    _attr_has_entity_name = True
    _attr_code_format = CodeFormat.NUMBER
    _attr_code_arm_required = True
    _base_supported_features = (
        AlarmControlPanelEntityFeature.ARM_AWAY
        | AlarmControlPanelEntityFeature.ARM_HOME
        | AlarmControlPanelEntityFeature.ARM_CUSTOM_BYPASS
    )

    def __init__(
        self,
        coordinator: Elke27DataUpdateCoordinator,
        entry: Elke27ConfigEntry,
        area_id: int,
        area: AreaState,
    ) -> None:
        """Initialize the area entity."""
        super().__init__(coordinator)
        self._entry = entry
        self._area_id = area_id
        # E2: the area device carries the name; this is its main entity.
        self._attr_name = None
        self._attr_unique_id = build_unique_id(
            unique_base(coordinator, entry),
            area_id,
        )
        self._attr_device_info = area_device_info(coordinator, entry, area_id, area)
        self._missing_logged = False

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        """Return the current alarm state."""
        area = _get_area(self.coordinator.data, self._area_id)
        if area is None:
            self._log_missing()
            return None
        return _area_state_to_ha(area)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        area = _get_area(self.coordinator.data, self._area_id)
        if area is None:
            return {
                "ready": None,
                "ready_status": None,
                "faulted_zone_ids": None,
                "faulted_zones": None,
            }
        faulted_zones = area_faulted_zones(self.coordinator.data, self._area_id)
        definitions = self.coordinator.data.zone_definitions
        return {
            "ready": area.ready,
            "ready_status": area.ready_status,
            "faulted_zone_ids": [zone.zone_id for zone in faulted_zones],
            "faulted_zones": [
                _zone_display_name(zone, definitions) for zone in faulted_zones
            ],
        }

    @property
    def available(self) -> bool:
        """Return if the entity is available."""
        return super().available and self.coordinator.is_ready

    async def async_alarm_arm_away(self, code: str | None = None) -> None:
        """Arm the area in away mode."""
        async with self.coordinator.area_arm_lock(self._area_id):
            await self._async_arm(ArmMode.ARMED_AWAY, code)

    async def async_alarm_arm_home(self, code: str | None = None) -> None:
        """Arm the area in home mode."""
        async with self.coordinator.area_arm_lock(self._area_id):
            await self._async_arm(ArmMode.ARMED_STAY, code)

    async def async_alarm_arm_night(self, code: str | None = None) -> None:
        """Arm the area in night mode (panel Stay Instant)."""
        async with self.coordinator.area_arm_lock(self._area_id):
            await self._async_arm(ArmMode.ARMED_NIGHT, code)

    @property
    def supported_features(self) -> AlarmControlPanelEntityFeature:
        """Return arm features advertised for this area."""
        features = self._base_supported_features
        area = _get_area(self.coordinator.data, self._area_id)
        if area is not None and area.night_arm_supported:
            features |= AlarmControlPanelEntityFeature.ARM_NIGHT
        return features

    async def async_alarm_arm_custom_bypass(self, code: str | None = None) -> None:
        """Arm the area with a custom bypass."""
        code = _normalize_code(code)
        # Same per-area lock as alarm_arm_automatic and zone_bypass.
        async with self.coordinator.area_arm_lock(self._area_id):
            snapshot = self.coordinator.get_snapshot() or self.coordinator.data
            try:
                bypassed = await self.coordinator.async_bypass_faulted_zones(
                    self._area_id, snapshot, code
                )
            except ZoneBypassFailedError as err:
                if not err.pin_required:
                    raise
                action: PinAction = "arm"
                raise pin_required_error(action) from err
            try:
                await self._async_arm(ArmMode.ARMED_AWAY, code)
            except HomeAssistantError as err:
                rejected = code_rejected_error(err)
                if rejected is None:
                    raise
                # A rejected code is a user error: undo, then re-raise it as is.
                await self.coordinator.async_raise_code_rejected(
                    rejected, bypassed, code
                )

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        """Disarm the area."""
        # Validate the code first: an invalid or missing code changes nothing
        # and never touches automatic arming.
        code = _normalize_code(code)
        if code is None:
            action: PinAction = "disarm"
            raise pin_required_error(action)
        # Disarm wins without waiting on the area lock. While the disarm is
        # pending, automatic arming of this area pauses before its next
        # command, so it cannot send an arm (or bypass) that lands after the
        # disarm. Once a disarm has been sent, automatic arming is cancelled on
        # any outcome except a definitive refusal (e.g. wrong code): after a
        # timeout or transport error the panel may have disarmed, and resuming
        # could re-arm with someone inside. A disarm that was never sent (no
        # connection, missing code) or was definitively refused lets it resume.
        coordinator = self.coordinator
        coordinator.begin_disarm(self._area_id)
        try:
            try:
                accepted = await coordinator.async_disarm_area(self._area_id, code)
            except Elke27PinRequiredError as err:
                pin_action: PinAction = "disarm"
                raise pin_required_error(pin_action) from err
            except asyncio.CancelledError:
                coordinator.cancel_arm_automatic(self._area_id)
                raise
            except Exception as err:
                if not is_definitive_refusal(err):
                    coordinator.cancel_arm_automatic(self._area_id)
                raise
            # False: never sent (no connection), so arming may resume.
            raise_if_not_sent(sent=accepted, coordinator=coordinator)
            coordinator.cancel_arm_automatic(self._area_id)
        finally:
            coordinator.end_disarm(self._area_id)

    async def _async_arm(self, mode: ArmMode, code: str | None) -> None:
        """Arm the area; the caller holds the area lock."""
        code = _normalize_code(code)
        try:
            sent = await self.coordinator.async_arm_area(self._area_id, mode, code)
            raise_if_not_sent(sent=sent, coordinator=self.coordinator)
        except Elke27PinRequiredError as err:
            action: PinAction = "arm"
            raise pin_required_error(action) from err

    def _log_missing(self) -> None:
        """Log when the area snapshot is missing."""
        if self._missing_logged:
            return
        self._missing_logged = True
        _LOGGER.debug("Area %s missing from snapshot", self._area_id)


def _get_area(snapshot: PanelSnapshot, area_id: int) -> AreaState | None:
    return snapshot.areas.get(area_id)


def _area_state_to_ha(area: AreaState) -> AlarmControlPanelState | None:
    """
    Map an area snapshot to an HA alarm state.

    An unknown arm mode (``None``) returns None so HA shows ``unknown``; it is never
    reported as disarmed (https://github.com/mitchmitchell/Elk-E27/issues/145).
    """
    if area.alarm_active:
        return AlarmControlPanelState.TRIGGERED
    if area.entry_delay:
        return AlarmControlPanelState.PENDING
    if area.arming:
        return AlarmControlPanelState.ARMING
    if area.arm_mode is None:
        return None
    if area.arm_mode is ArmMode.DISARMED:
        return AlarmControlPanelState.DISARMED
    if area.arm_mode is ArmMode.ARMED_VACATION:
        return AlarmControlPanelState.ARMED_VACATION
    if area.arm_mode is ArmMode.ARMED_STAY:
        return AlarmControlPanelState.ARMED_HOME
    if area.arm_mode is ArmMode.ARMED_NIGHT:
        return AlarmControlPanelState.ARMED_NIGHT
    if area.arm_mode is ArmMode.ARMED_AWAY:
        return AlarmControlPanelState.ARMED_AWAY
    return None


def _zone_display_name(zone: ZoneState, definitions: Mapping[int, Any]) -> str:
    definition = definitions.get(zone.zone_id)
    if definition is not None and definition.name:
        return definition.name or f"Zone {zone.zone_id}"
    return zone.name or f"Zone {zone.zone_id}"


def _normalize_code(code: str | None) -> str | None:
    if code is None:
        return None
    normalized = code.strip()
    # ASCII digits only: str.isdigit() also accepts e.g. "²" or full-width digits.
    if not (normalized.isascii() and normalized.isdigit()):
        raise code_not_numeric_error()
    if not normalized.strip("0"):
        # The panel never accepts an all-zero code; elke27 refuses it before
        # sending. Report it as input error (HTTP 400), not a server error (#90).
        raise code_all_zero_error()
    return normalized
