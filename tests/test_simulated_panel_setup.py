"""
Smoke tests for the panel_simulator fixture (#249 Phase 1b).

The entry loads against a real elke27 client connected to an in-process
SimulatedPanel, so these tests assert on Home Assistant entity state only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from homeassistant.config_entries import ConfigEntryState
from tests.conftest import setup_entry

if TYPE_CHECKING:
    from elke27_lib.testing import SimulatedPanel
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from homeassistant.core import HomeAssistant

ALARM = "alarm_control_panel.house"
FRONT_DOOR = "binary_sensor.house_front_door"


async def test_entry_loads_with_scripted_state_visible_in_hass(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    panel_simulator: SimulatedPanel,
) -> None:
    """The scripted area and zone state shows up as Home Assistant states."""
    panel_simulator.set_area(1, arm_state="ARMED_AWAY")
    panel_simulator.set_zone(1, open=True)

    await setup_entry(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get(ALARM).state == "armed_away"
    assert hass.states.get(FRONT_DOOR).state == "on"


async def test_pushed_zone_change_reaches_hass(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    panel_simulator: SimulatedPanel,
) -> None:
    """A zone status report pushed by the panel updates the zone entity."""
    await setup_entry(hass, mock_config_entry)
    assert hass.states.get(FRONT_DOOR).state == "off"

    panel_simulator.set_zone(1, open=True)
    await panel_simulator.settled()
    await hass.async_block_till_done()
    assert hass.states.get(FRONT_DOOR).state == "on"

    panel_simulator.set_zone(1, open=False)
    await panel_simulator.settled()
    await hass.async_block_till_done()
    assert hass.states.get(FRONT_DOOR).state == "off"


@pytest.mark.usefixtures("panel_simulator")
async def test_unload_is_clean(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Unloading the entry succeeds and leaves its entities unavailable."""
    await setup_entry(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.LOADED

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.NOT_LOADED
    assert hass.states.get(ALARM).state == "unavailable"


@pytest.mark.timeout(1, func_only=True)
@pytest.mark.usefixtures("panel_simulator")
async def test_setup_finishes_within_budget(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Setup against the simulator finishes within 1 s, under the request timeout."""
    await setup_entry(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.LOADED
