# ruff: noqa: S101 -- asserts are the contract under test
"""Climate thermostat temperatures in Home Assistant state and service calls."""

from __future__ import annotations

from typing import TYPE_CHECKING

from elke27_lib import ThermostatState
from elke27_lib.client import Result
import pytest

from homeassistant.util.unit_system import (
    METRIC_SYSTEM,
    US_CUSTOMARY_SYSTEM,
    UnitSystem,
)
from tests.conftest import ClientHarness, entity_ids, snapshot_with

if TYPE_CHECKING:
    from pytest_homeassistant.common import MockConfigEntry

    from homeassistant.core import HomeAssistant

_PANEL_CURRENT_F = 70
_PANEL_HEAT_SETPOINT_F = 68
_PANEL_COOL_SETPOINT_F = 76
_METRIC_CURRENT_C = 21.1
_METRIC_HEAT_SETPOINT_C = 20.0
_METRIC_COOL_SETPOINT_C = 24.4
_METRIC_MIN_TEMP_C = 4.4
_METRIC_MAX_TEMP_C = 37.2
_PANEL_MIN_TEMP_F = 40
_PANEL_MAX_TEMP_F = 99

_HALL_TSTAT = ThermostatState(
    tstat_id=1,
    name="Hall",
    temperature=_PANEL_CURRENT_F,
    heat_setpoint=_PANEL_HEAT_SETPOINT_F,
    cool_setpoint=_PANEL_COOL_SETPOINT_F,
    mode="HEAT",
    fan_mode="AUTO",
)


async def _load_climate(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
) -> None:
    mock_client.snapshot = snapshot_with(
        mock_client.snapshot,
        thermostats={1: _HALL_TSTAT},
    )
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()


def _climate_temperature_attributes(hass: HomeAssistant) -> dict[str, float]:
    (entity_id,) = entity_ids(hass, "climate")
    state = hass.states.get(entity_id)
    assert state is not None
    return {
        "current_temperature": state.attributes["current_temperature"],
        "target_temp_low": state.attributes["target_temp_low"],
        "target_temp_high": state.attributes["target_temp_high"],
    }


async def test_climate_state_converts_panel_fahrenheit_to_celsius(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
) -> None:
    """Metric Home Assistant shows panel Fahrenheit setpoints converted to Celsius."""
    hass.config.units = METRIC_SYSTEM
    await _load_climate(hass, mock_config_entry, mock_client)
    temperatures = _climate_temperature_attributes(hass)
    assert temperatures == {
        "current_temperature": _METRIC_CURRENT_C,
        "target_temp_low": _METRIC_HEAT_SETPOINT_C,
        "target_temp_high": _METRIC_COOL_SETPOINT_C,
    }


async def test_climate_state_keeps_panel_fahrenheit_for_us_customary(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
) -> None:
    """US customary Home Assistant keeps panel Fahrenheit on the climate entity."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    await _load_climate(hass, mock_config_entry, mock_client)
    temperatures = _climate_temperature_attributes(hass)
    assert temperatures == {
        "current_temperature": float(_PANEL_CURRENT_F),
        "target_temp_low": float(_PANEL_HEAT_SETPOINT_F),
        "target_temp_high": float(_PANEL_COOL_SETPOINT_F),
    }


@pytest.mark.parametrize(
    ("units", "expected"),
    [
        (
            METRIC_SYSTEM,
            {"min_temp": _METRIC_MIN_TEMP_C, "max_temp": _METRIC_MAX_TEMP_C},
        ),
        (
            US_CUSTOMARY_SYSTEM,
            {
                "min_temp": float(_PANEL_MIN_TEMP_F),
                "max_temp": float(_PANEL_MAX_TEMP_F),
            },
        ),
    ],
    ids=["metric", "us_customary"],
)
async def test_climate_state_reports_setpoint_limits_in_display_unit(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
    units: UnitSystem,
    expected: dict[str, float],
) -> None:
    """The panel Fahrenheit setpoint limits show in the Home Assistant unit."""
    hass.config.units = units
    await _load_climate(hass, mock_config_entry, mock_client)
    (entity_id,) = entity_ids(hass, "climate")
    state = hass.states.get(entity_id)
    assert state is not None
    assert {
        "min_temp": state.attributes["min_temp"],
        "max_temp": state.attributes["max_temp"],
    } == expected


@pytest.mark.parametrize(
    ("units", "requested", "sent"),
    [
        (METRIC_SYSTEM, (20.0, 25.0), (68.0, 77.0)),
        (US_CUSTOMARY_SYSTEM, (68.0, 77.0), (68.0, 77.0)),
    ],
    ids=["metric", "us_customary"],
)
async def test_set_temperature_sends_panel_fahrenheit(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
    units: UnitSystem,
    requested: tuple[float, float],
    sent: tuple[float, float],
) -> None:
    """Setpoints entered in the Home Assistant unit reach the panel in Fahrenheit."""
    hass.config.units = units
    await _load_climate(hass, mock_config_entry, mock_client)
    mock_client.client.async_execute.reset_mock()
    mock_client.client.async_execute.return_value = Result.success({})
    (entity_id,) = entity_ids(hass, "climate")
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {
            "entity_id": entity_id,
            "target_temp_low": requested[0],
            "target_temp_high": requested[1],
        },
        blocking=True,
    )
    mock_client.client.async_execute.assert_awaited_once_with(
        "tstat_set_status",
        tstat_id=1,
        heat_setpoint=pytest.approx(sent[0]),
        cool_setpoint=pytest.approx(sent[1]),
    )
