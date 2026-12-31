"""Switches for Elke27 outputs."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from elke27_lib.errors import Elke27PinRequiredError

from homeassistant.components.switch import SwitchEntity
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
    from elke27_lib import OutputState, PanelSnapshot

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
    """Set up Elke27 switches from a config entry."""
    data = entry.runtime_data
    coordinator = data.coordinator
    known_output_ids: set[int] = set()

    def _async_add_outputs(listed: frozenset[int] | None) -> None:
        snapshot = coordinator.data
        entities: list[Elke27OutputSwitch] = []
        if not snapshot.outputs:
            _LOGGER.debug("No outputs available for entity creation")
            return
        for output_id, output in snapshot.outputs.items():
            if output_id in known_output_ids or (
                listed is not None and output_id not in listed
            ):
                continue
            known_output_ids.add(output_id)
            entities.append(Elke27OutputSwitch(coordinator, entry, output_id, output))
        if entities:
            async_add_entities(entities)

    async_track_inventory(
        hass, entry, Platform.SWITCH, known_output_ids, _async_add_outputs
    )


class Elke27OutputSwitch(CoordinatorEntity[Elke27DataUpdateCoordinator], SwitchEntity):
    """Representation of an Elke27 output."""

    _attr_has_entity_name = True
    _attr_translation_key = "output"

    def __init__(
        self,
        coordinator: Elke27DataUpdateCoordinator,
        entry: Elke27ConfigEntry,
        output_id: int,
        output: OutputState,
    ) -> None:
        """Initialize the output entity."""
        super().__init__(coordinator)
        self._output_id = output_id
        self._attr_name = output.name or f"Output {output_id}"
        self._attr_unique_id = build_unique_id(
            unique_base(coordinator, entry),
            output_id,
        )
        self._attr_device_info = device_info_for_entry(coordinator, entry)
        self._missing_logged = False

    @property
    def is_on(self) -> bool | None:
        """Return if the output is on."""
        output = _get_output(self.coordinator.data, self._output_id)
        if output is None:
            self._log_missing()
            return None
        state = output.state
        if state is None:
            return None
        return bool(state)

    @property
    def available(self) -> bool:
        """Return if the entity is available."""
        return super().available and self.coordinator.is_ready

    async def async_turn_on(self, **_kwargs: Any) -> None:
        """Turn the output on if supported by the client."""
        try:
            sent = await self.coordinator.async_set_output(self._output_id, state=True)
            raise_if_not_sent(sent=sent, coordinator=self.coordinator)
        except Elke27PinRequiredError as err:
            action: PinAction = "control"
            raise pin_required_error(action) from err

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Turn the output off if supported by the client."""
        try:
            sent = await self.coordinator.async_set_output(self._output_id, state=False)
            raise_if_not_sent(sent=sent, coordinator=self.coordinator)
        except Elke27PinRequiredError as err:
            action: PinAction = "control"
            raise pin_required_error(action) from err

    def _log_missing(self) -> None:
        """Log when the output snapshot is missing."""
        if self._missing_logged:
            return
        self._missing_logged = True
        _LOGGER.debug("Output %s missing from snapshot", self._output_id)


def _get_output(snapshot: PanelSnapshot, output_id: int) -> OutputState | None:
    return snapshot.outputs.get(output_id)
