"""Thermostats for the Elke27 integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from elke27_lib.errors import Elke27PinRequiredError

from homeassistant.components.climate import ClimateEntity
from homeassistant.components.climate.const import (
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    FAN_AUTO,
    FAN_ON,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import Elke27DataUpdateCoordinator
from .entity import (
    build_unique_id,
    device_info_for_entry,
    raise_if_not_sent,
    unique_base,
)
from .errors import PinAction, homeassistant_error, pin_required_error
from .temperature import normalize_temperature

if TYPE_CHECKING:
    from elke27_lib import PanelSnapshot, ThermostatState

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .models import Elke27ConfigEntry

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

_HVAC_TO_TSTAT_MODE: dict[HVACMode, str] = {
    HVACMode.OFF: "OFF",
    HVACMode.HEAT: "HEAT",
    HVACMode.COOL: "COOL",
    HVACMode.HEAT_COOL: "AUTO",
}
_TSTAT_TO_HVAC_MODE: dict[str, HVACMode] = {
    "OFF": HVACMode.OFF,
    "HEAT": HVACMode.HEAT,
    "COOL": HVACMode.COOL,
    "AUTO": HVACMode.HEAT_COOL,
}
_FAN_TO_TSTAT_MODE: dict[str, str] = {
    FAN_AUTO: "AUTO",
    FAN_ON: "ON",
}
_TSTAT_TO_FAN_MODE: dict[str, str] = {
    "AUTO": FAN_AUTO,
    "ON": FAN_ON,
}


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: Elke27ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Elke27 thermostats from a config entry."""
    data = entry.runtime_data
    coordinator = data.coordinator
    known_ids: set[int] = set()

    def _async_add_tstats() -> None:
        snapshot = coordinator.data
        entities: list[Elke27Thermostat] = []
        if not snapshot.thermostats:
            _LOGGER.debug("No thermostats available for entity creation")
            return
        for tstat_id, tstat in snapshot.thermostats.items():
            if tstat_id in known_ids:
                continue
            known_ids.add(tstat_id)
            entities.append(Elke27Thermostat(coordinator, entry, tstat_id, tstat))
        if entities:
            async_add_entities(entities)

    _async_add_tstats()
    entry.async_on_unload(coordinator.async_add_listener(_async_add_tstats))


class Elke27Thermostat(
    CoordinatorEntity[Elke27DataUpdateCoordinator],
    ClimateEntity,
):
    """Representation of an Elke27 thermostat."""

    _attr_has_entity_name = True
    _attr_translation_key = "thermostat"
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE_RANGE | ClimateEntityFeature.FAN_MODE
    )
    _attr_hvac_modes = [  # noqa: RUF012 -- class level HVAC modes list
        HVACMode.OFF,
        HVACMode.HEAT,
        HVACMode.COOL,
        HVACMode.HEAT_COOL,
    ]
    _attr_fan_modes = [FAN_AUTO, FAN_ON]  # noqa: RUF012 -- class level fan modes list
    _attr_native_temperature_unit = UnitOfTemperature.FAHRENHEIT
    _attr_min_temp = 40
    _attr_max_temp = 99

    def __init__(
        self,
        coordinator: Elke27DataUpdateCoordinator,
        entry: Elke27ConfigEntry,
        tstat_id: int,
        tstat: ThermostatState,
    ) -> None:
        """Initialize the thermostat entity."""
        super().__init__(coordinator)
        self._tstat_id = tstat_id
        self._attr_name = tstat.name or f"Thermostat {tstat_id}"
        self._attr_unique_id = build_unique_id(
            unique_base(coordinator, entry),
            tstat_id,
        )
        self._attr_device_info = device_info_for_entry(coordinator, entry)
        self._missing_logged = False

    @property
    def available(self) -> bool:
        """Return if the entity is available."""
        return (
            super().available
            and self.coordinator.is_ready
            and _get_tstat(self.coordinator.data, self._tstat_id) is not None
        )

    @property
    def hvac_mode(self) -> HVACMode:
        """Return the current HVAC mode."""
        tstat = _get_tstat(self.coordinator.data, self._tstat_id)
        if tstat is None:
            self._log_missing()
            return HVACMode.OFF
        mode = tstat.mode
        # Temporary until elke27_lib ships py.typed (strict mypy treats fields as Any).
        if isinstance(mode, str):
            normalized = mode.strip().upper()
            return _TSTAT_TO_HVAC_MODE.get(normalized, HVACMode.OFF)
        return HVACMode.OFF

    @property
    def hvac_action(self) -> HVACAction | None:
        """Return the current running HVAC action."""
        mode = self.hvac_mode
        if mode is HVACMode.HEAT:
            return HVACAction.HEATING
        if mode is HVACMode.COOL:
            return HVACAction.COOLING
        if mode is HVACMode.OFF:
            return HVACAction.OFF
        return None

    @property
    def native_current_temperature(self) -> float | None:
        """Return the current temperature in the native unit."""
        tstat = _get_tstat(self.coordinator.data, self._tstat_id)
        if tstat is None:
            return None
        return normalize_temperature(tstat.temperature)

    @property
    def current_humidity(self) -> float | None:
        """Return the current relative humidity."""
        tstat = _get_tstat(self.coordinator.data, self._tstat_id)
        if tstat is None or tstat.humidity is None:
            return None
        # A thermostat without a humidity sensor reports 0.
        if tstat.humidity <= 0:
            return None
        return float(tstat.humidity)

    @property
    def native_target_temperature_low(self) -> float | None:
        """Return the current low setpoint in the native unit."""
        tstat = _get_tstat(self.coordinator.data, self._tstat_id)
        if tstat is None:
            return None
        return normalize_temperature(tstat.heat_setpoint)

    @property
    def native_target_temperature_high(self) -> float | None:
        """Return the current high setpoint in the native unit."""
        tstat = _get_tstat(self.coordinator.data, self._tstat_id)
        if tstat is None:
            return None
        return normalize_temperature(tstat.cool_setpoint)

    @property
    def fan_mode(self) -> str | None:
        """Return the current fan mode."""
        tstat = _get_tstat(self.coordinator.data, self._tstat_id)
        if tstat is None:
            return None
        fan_mode = tstat.fan_mode
        # Temporary until elke27_lib ships py.typed (strict mypy treats fields as Any).
        if isinstance(fan_mode, str):
            return _TSTAT_TO_FAN_MODE.get(fan_mode.strip().upper())
        return None

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set a new HVAC mode."""
        mode = _HVAC_TO_TSTAT_MODE.get(hvac_mode)
        if mode is None:
            raise homeassistant_error(translation_key="hvac_mode_not_supported")
        try:
            sent = await self.coordinator.async_set_tstat_status(
                self._tstat_id, mode=mode
            )
            raise_if_not_sent(sent=sent, coordinator=self.coordinator)
        except Elke27PinRequiredError as err:
            action: PinAction = "control"
            raise pin_required_error(action) from err

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Set a new fan mode."""
        value = _FAN_TO_TSTAT_MODE.get(fan_mode)
        if value is None:
            raise homeassistant_error(translation_key="fan_mode_not_supported")
        try:
            sent = await self.coordinator.async_set_tstat_status(
                self._tstat_id, fan_mode=value
            )
            raise_if_not_sent(sent=sent, coordinator=self.coordinator)
        except Elke27PinRequiredError as err:
            action: PinAction = "control"
            raise pin_required_error(action) from err

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set target temperatures."""
        # The E27 API takes whole degrees; elke27 rounds fractional values.
        heat_setpoint: float | None = None
        cool_setpoint: float | None = None

        if ATTR_TARGET_TEMP_LOW in kwargs:
            low = kwargs[ATTR_TARGET_TEMP_LOW]
            if isinstance(low, int | float):
                heat_setpoint = float(low)
        if ATTR_TARGET_TEMP_HIGH in kwargs:
            high = kwargs[ATTR_TARGET_TEMP_HIGH]
            if isinstance(high, int | float):
                cool_setpoint = float(high)

        if heat_setpoint is None and cool_setpoint is None:
            raise homeassistant_error(translation_key="temperature_required")

        try:
            sent = await self.coordinator.async_set_tstat_status(
                self._tstat_id,
                heat_setpoint=heat_setpoint,
                cool_setpoint=cool_setpoint,
            )
            raise_if_not_sent(sent=sent, coordinator=self.coordinator)
        except Elke27PinRequiredError as err:
            action: PinAction = "control"
            raise pin_required_error(action) from err

    def _log_missing(self) -> None:
        """Log when the thermostat snapshot is missing."""
        if self._missing_logged:
            return
        self._missing_logged = True
        _LOGGER.debug("Thermostat %s missing from snapshot", self._tstat_id)


def _get_tstat(snapshot: PanelSnapshot, tstat_id: int) -> ThermostatState | None:
    return snapshot.thermostats.get(tstat_id)
