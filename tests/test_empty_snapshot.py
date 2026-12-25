# ruff: noqa: S101 -- asserts are the contract under test
"""Tests that every platform tolerates an empty panel snapshot."""

from __future__ import annotations

from typing import TYPE_CHECKING

from elke27_lib import PanelSnapshot
import pytest

from tests.conftest import ClientHarness, connection_event

if TYPE_CHECKING:
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from homeassistant.core import HomeAssistant


async def test_setup_with_empty_snapshot_creates_only_panel_sensors(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: ClientHarness
) -> None:
    """An empty CSM still loads the integration and panel diagnostic sensors."""
    mock_client.snapshot = PanelSnapshot.empty()
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = mock_config_entry.runtime_data.coordinator
    assert coordinator.data is not None
    assert coordinator.data.areas == {}
    assert coordinator.data.zones == {}

    assert hass.states.get("alarm_control_panel.house") is None
    assert hass.states.get("binary_sensor.house_front_door") is None
    assert hass.states.get("light.test_panel") is None
    assert hass.states.get("climate.test_panel") is None
    assert hass.states.get("lock.test_panel") is None
    assert hass.states.get("switch.test_panel") is None
    assert hass.states.get("sensor.test_panel_panel_name") is not None
    assert hass.states.get("sensor.test_panel_panel_ready") is not None


async def test_empty_snapshot_platforms_have_no_domain_entities(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: ClientHarness
) -> None:
    """Each platform leaves no entity states when its snapshot section is empty."""
    mock_client.snapshot = PanelSnapshot.empty()
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    by_domain: dict[str, list[str]] = {}
    for state in hass.states.async_all():
        domain = state.entity_id.split(".", 1)[0]
        by_domain.setdefault(domain, []).append(state.entity_id)

    assert "alarm_control_panel" not in by_domain
    assert "binary_sensor" not in by_domain
    assert "light" not in by_domain
    assert "climate" not in by_domain
    assert "lock" not in by_domain
    assert "switch" not in by_domain
    assert "sensor" in by_domain


@pytest.mark.usefixtures("mock_client")
async def test_coordinator_data_never_none_after_init(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Coordinator data uses PanelSnapshot.empty() before the first refresh."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.runtime_data.coordinator.data is not None


async def test_disconnect_uses_empty_snapshot_when_client_has_none(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: ClientHarness
) -> None:
    """When the hub has no client snapshot, coordinator data becomes empty."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = mock_config_entry.runtime_data.coordinator
    mock_client.client.is_ready = False
    mock_client.snapshot = PanelSnapshot.empty()
    mock_client.emit(connection_event(connected=False))
    await hass.async_block_till_done()
    assert coordinator.data.areas == {}
    assert coordinator.data.zones == {}
