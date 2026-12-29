# ruff: noqa: S101 -- asserts are the contract under test
"""
Climate service tests on a loaded entry.

Commands reach the mocked client through the real coordinator (Tester
feature-map coverage pass, 2026-10-17).
"""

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


@pytest.fixture
async def tstat_loaded(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: ClientHarness
) -> ClientHarness:
    """Load the entry with one thermostat and clear the setup calls."""
    mock_client.snapshot = snapshot_with(
        mock_client.snapshot,
        thermostats={
            1: ThermostatState(
                tstat_id=1,
                name="Hall",
                temperature=70,
                heat_setpoint=68,
                cool_setpoint=76,
                mode="HEAT",
                fan_mode="AUTO",
            )
        },
    )
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    mock_client.client.async_execute.reset_mock()
    mock_client.client.async_execute.return_value = Result.success({})
    return mock_client


@pytest.mark.parametrize(
    ("hvac", "sent"),
    [("off", "OFF"), ("heat", "HEAT"), ("cool", "COOL"), ("heat_cool", "AUTO")],
)
async def test_hvac_mode_service_maps_to_panel(
    hass: HomeAssistant, tstat_loaded: ClientHarness, hvac: str, sent: str
) -> None:
    """set_hvac_mode sends the matching panel thermostat mode."""
    (entity,) = entity_ids(hass, "climate")
    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": entity, "hvac_mode": hvac},
        blocking=True,
    )
    tstat_loaded.client.async_execute.assert_awaited_once_with(
        "tstat_set_status", tstat_id=1, mode=sent
    )


@pytest.mark.parametrize(("fan", "sent"), [("auto", "AUTO"), ("on", "ON")])
async def test_fan_mode_service_maps_to_panel(
    hass: HomeAssistant, tstat_loaded: ClientHarness, fan: str, sent: str
) -> None:
    """set_fan_mode sends the matching panel fan mode."""
    (entity,) = entity_ids(hass, "climate")
    await hass.services.async_call(
        "climate", "set_fan_mode", {"entity_id": entity, "fan_mode": fan}, blocking=True
    )
    tstat_loaded.client.async_execute.assert_awaited_once_with(
        "tstat_set_status", tstat_id=1, fan_mode=sent
    )


@pytest.mark.usefixtures("tstat_loaded")
async def test_climate_state_reports_mode_and_fan(hass: HomeAssistant) -> None:
    """The climate entity reports the thermostat mode and fan mode."""
    (entity,) = entity_ids(hass, "climate")
    state = hass.states.get(entity)
    assert state.state == "heat"
    assert state.attributes["fan_mode"] == "auto"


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
    tstat_loaded: ClientHarness,
    units: UnitSystem,
    requested: tuple[float, float],
    sent: tuple[float, float],
) -> None:
    """Setpoints entered in the Home Assistant unit reach the panel in Fahrenheit."""
    hass.config.units = units
    (entity,) = entity_ids(hass, "climate")
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {
            "entity_id": entity,
            "target_temp_low": requested[0],
            "target_temp_high": requested[1],
        },
        blocking=True,
    )
    tstat_loaded.client.async_execute.assert_awaited_once_with(
        "tstat_set_status",
        tstat_id=1,
        heat_setpoint=pytest.approx(sent[0]),
        cool_setpoint=pytest.approx(sent[1]),
    )
