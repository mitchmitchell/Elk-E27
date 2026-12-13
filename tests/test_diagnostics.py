# ruff: noqa: S101, TC001, TC002, ARG001, PLR2004
"""Tests for Elke27 diagnostics."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from importlib.metadata import PackageNotFoundError, version as package_version
import json
from pathlib import Path
from unittest.mock import patch

from elke27_lib import ArmMode, CommandResult, PanelInfo
from elke27_lib.client import Result
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.elke27.const import (
    CONF_INTEGRATION_ID,
    CONF_LINK_KEYS_JSON,
    CONF_PANEL_MAC,
    CONF_PANEL_MAC_FILLED,
)
from custom_components.elke27.coordinator import (
    STALE_CHECK_INTERVAL,
    STALE_REFRESH_AFTER,
)
from custom_components.elke27.diagnostics import async_get_config_entry_diagnostics
from homeassistant.components.diagnostics import REDACTED
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from tests.conftest import ClientHarness, connection_event, link_event

_REPO_ROOT = Path(__file__).resolve().parents[1]
_MANIFEST_PATH = _REPO_ROOT / "custom_components" / "elke27" / "manifest.json"
_INTEGRATION_VERSION = json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))["version"]


async def test_diagnostics_without_secrets(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: ClientHarness
) -> None:
    """Diagnostics describe the entry and snapshot, without link keys."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    result = await async_get_config_entry_diagnostics(hass, mock_config_entry)
    assert result["entry_id"] == mock_config_entry.entry_id
    assert result["link_keys_present"] is True
    assert "1" in result["snapshot"]["areas"]
    assert CONF_LINK_KEYS_JSON not in result
    assert "linkkey" not in repr(result).lower()


async def test_diagnostics_redact_identity(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: ClientHarness
) -> None:
    """MAC, serial-or-MAC unique_id, integration ID and host are redacted."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    hass.config_entries.async_update_entry(
        mock_config_entry,
        data={
            **mock_config_entry.data,
            CONF_PANEL_MAC: "00005E005300",
            CONF_PANEL_MAC_FILLED: True,
        },
        unique_id="00:00:5e:00:53:00",
    )

    result = await async_get_config_entry_diagnostics(hass, mock_config_entry)
    assert result[CONF_PANEL_MAC] == REDACTED
    assert result["unique_id"] == REDACTED
    assert result[CONF_INTEGRATION_ID] == REDACTED
    assert result[CONF_HOST] == REDACTED
    assert result["panel_mac_filled"] is True
    text = repr(result)
    for secret in (
        "00005E005300",
        "00:00:5e:00:53:00",
        mock_config_entry.data[CONF_INTEGRATION_ID],
        mock_config_entry.data[CONF_HOST],
    ):
        assert secret not in text
    assert "integration_serial" not in result
    assert "snapshot_available" not in result
    assert CONF_LINK_KEYS_JSON not in result


async def test_diagnostics_d5_fields_read_properties_only(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
    freezer: FrozenDateTimeFactory,
) -> None:
    """D5 fields come from coordinator/supervisor properties, no client calls."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = mock_config_entry.runtime_data.coordinator
    # Two commands whose library refresh failed: two post-command fallback reads.
    mock_client.client.async_arm_area.return_value = CommandResult(
        route="test", status_refresh_ok=False
    )
    mock_client.client.async_disarm_area.return_value = CommandResult(
        route="test", status_refresh_ok=False
    )
    mock_client.client.async_execute.return_value = Result.success(
        {"arm_state": "DISARMED"}
    )
    assert await coordinator.async_arm_area(1, ArmMode.ARMED_AWAY, "1234")
    assert await coordinator.async_disarm_area(1, "1234")
    # A snapshot that stays stale: the stale timer runs one automatic read.
    mock_client.snapshot = dataclasses.replace(mock_client.snapshot, stale=True)
    steps = int(STALE_REFRESH_AFTER / STALE_CHECK_INTERVAL.total_seconds()) + 1
    for _ in range(steps):
        freezer.tick(STALE_CHECK_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    mock_client.client.reset_mock()

    result = await async_get_config_entry_diagnostics(hass, mock_config_entry)

    called = [c for c in mock_client.client.mock_calls if not c[0].startswith("__")]
    assert called == []
    assert result["client_present"] is True
    assert result["client_ready"] is True
    assert result["link_down_since"] is None
    assert "last_update_success" not in result
    assert result["reconnect_attempts"] == 0
    assert result["repairs_issue_active"] is False
    assert result["reauth_requested"] is False
    assert result["snapshot_stale"] is True
    assert result["stale_area_ids"] == []
    assert result["stale_zone_ids"] == []
    assert result["fallback_refresh_count"] == 2
    assert result["last_fallback_at"] is not None
    assert result["stale_auto_refresh_count"] == 1
    assert result["integration_version"] == _INTEGRATION_VERSION
    assert result["elke27_version"] == package_version("elke27")
    assert result["area_device_count"] == len(mock_client.snapshot.areas)


async def test_diagnostics_link_down_with_client_present(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: ClientHarness
) -> None:
    """A client that is not ready reports client_ready False, client_present True."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    mock_client.client.is_ready = False

    result = await async_get_config_entry_diagnostics(hass, mock_config_entry)

    assert result["client_present"] is True
    assert result["client_ready"] is False


async def test_diagnostics_entry_not_loaded(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
) -> None:
    """A setup_error entry downloads redacted entry data, no runtime fields."""
    data = dict(mock_config_entry.data)
    data.pop(CONF_INTEGRATION_ID)
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_config_entry, data=data)
    assert await async_setup_component(hass, "diagnostics", {})
    assert not await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR

    result = await get_diagnostics_for_config_entry(
        hass, hass_client, mock_config_entry
    )
    assert result["entry_id"] == mock_config_entry.entry_id
    assert result["entry_state"] == ConfigEntryState.SETUP_ERROR.value
    assert result[CONF_HOST] == REDACTED
    assert result["unique_id"] == REDACTED
    assert result["link_keys_present"] is True
    assert "linkkey" not in repr(result).lower()
    for runtime_key in (
        "client_ready",
        "link_down_since",
        "snapshot",
        "reconnect_attempts",
    ):
        assert runtime_key not in result


async def test_diagnostics_elke27_version_none_when_not_installed(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A missing elke27 distribution reports elke27_version as None."""
    mock_config_entry.add_to_hass(hass)
    with patch(
        "custom_components.elke27.diagnostics.package_version",
        side_effect=PackageNotFoundError("elke27"),
    ) as lookup:
        result = await async_get_config_entry_diagnostics(hass, mock_config_entry)

    lookup.assert_called_once_with("elke27")
    assert result["elke27_version"] is None


_DROP_AT = datetime(2026, 12, 9, 18, 0, tzinfo=UTC)


async def _loaded(
    hass: HomeAssistant, entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    """Set up the added entry and diagnostics with the clock frozen at _DROP_AT."""
    freezer.move_to(_DROP_AT)
    assert await async_setup_component(hass, "diagnostics", {})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _typed_drop(hass: HomeAssistant, mock_client: ClientHarness) -> None:
    """Drop the link through the library ConnectionStateChanged event."""
    mock_client.client.is_ready = False
    mock_client.emit(connection_event(connected=False))
    await hass.async_block_till_done()


@pytest.mark.freeze_time(_DROP_AT)
async def test_diagnostics_healthy_link_has_no_drop_time(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
) -> None:
    """A ready link reports client_ready true, no drop time, no last_update_success."""
    mock_config_entry.add_to_hass(hass)
    await _loaded(hass, mock_config_entry, freezer)

    result = await get_diagnostics_for_config_entry(
        hass, hass_client, mock_config_entry
    )

    assert result["client_ready"] is True
    assert result["link_down_since"] is None
    assert "last_update_success" not in result


@pytest.mark.freeze_time(_DROP_AT)
async def test_diagnostics_link_drop_reports_when_it_began(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
) -> None:
    """A drop reports client_ready false and its UTC start as an ISO string."""
    mock_config_entry.add_to_hass(hass)
    await _loaded(hass, mock_config_entry, freezer)
    await _typed_drop(hass, mock_client)

    result = await get_diagnostics_for_config_entry(
        hass, hass_client, mock_config_entry
    )

    assert result["client_ready"] is False
    assert result["link_down_since"] == "2026-12-09T18:00:00+00:00"
    assert "last_update_success" not in result
    assert mock_config_entry.runtime_data.coordinator.last_update_success is True


@pytest.mark.freeze_time(_DROP_AT)
async def test_diagnostics_repeat_drop_event_keeps_drop_time(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
) -> None:
    """Further disconnect events in the same drop do not move link_down_since."""
    mock_config_entry.add_to_hass(hass)
    await _loaded(hass, mock_config_entry, freezer)
    await _typed_drop(hass, mock_client)
    freezer.tick(timedelta(seconds=30))
    mock_client.emit(connection_event(connected=False))
    await hass.async_block_till_done()

    result = await get_diagnostics_for_config_entry(
        hass, hass_client, mock_config_entry
    )

    assert result["link_down_since"] == "2026-12-09T18:00:00+00:00"


@pytest.mark.freeze_time(_DROP_AT)
async def test_diagnostics_disconnect_while_ready_sets_no_drop_time(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
) -> None:
    """A disconnect event that runs while the client is ready again is not a drop."""
    mock_config_entry.add_to_hass(hass)
    await _loaded(hass, mock_config_entry, freezer)
    mock_client.emit(connection_event(connected=False))
    await hass.async_block_till_done()

    result = await get_diagnostics_for_config_entry(
        hass, hass_client, mock_config_entry
    )

    assert result["client_ready"] is True
    assert result["link_down_since"] is None


@pytest.mark.freeze_time(_DROP_AT)
async def test_diagnostics_typed_reconnect_clears_drop_time(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
) -> None:
    """ConnectionStateChanged(connected=True) ends the drop; a new drop restamps."""
    mock_config_entry.add_to_hass(hass)
    await _loaded(hass, mock_config_entry, freezer)
    await _typed_drop(hass, mock_client)
    mock_client.client.is_ready = True
    mock_client.emit(connection_event(connected=True))
    await hass.async_block_till_done()

    recovered = await get_diagnostics_for_config_entry(
        hass, hass_client, mock_config_entry
    )
    freezer.tick(timedelta(minutes=5))
    await _typed_drop(hass, mock_client)
    dropped_again = await get_diagnostics_for_config_entry(
        hass, hass_client, mock_config_entry
    )

    assert recovered["client_ready"] is True
    assert recovered["link_down_since"] is None
    assert dropped_again["link_down_since"] == "2026-12-09T18:05:00+00:00"


@pytest.mark.freeze_time(_DROP_AT)
async def test_diagnostics_raw_ready_clears_drop_time(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
) -> None:
    """A raw READY on the current link ends the drop without a typed event."""
    mock_config_entry.add_to_hass(hass)
    await _loaded(hass, mock_config_entry, freezer)
    await _typed_drop(hass, mock_client)
    mock_client.client.is_ready = True
    mock_client.emit_link(link_event(connected=True))
    await hass.async_block_till_done()

    result = await get_diagnostics_for_config_entry(
        hass, hass_client, mock_config_entry
    )

    assert result["client_ready"] is True
    assert result["link_down_since"] is None


@pytest.mark.freeze_time(_DROP_AT)
async def test_diagnostics_supervisor_reconnect_clears_drop_time(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
) -> None:
    """A raw drop is stamped while the supervisor retries and cleared on reconnect."""
    mock_config_entry.add_to_hass(hass)
    await _loaded(hass, mock_config_entry, freezer)
    mock_client.client.async_connect.side_effect = OSError("panel unreachable")
    mock_client.client.is_ready = False
    mock_client.emit_link(link_event(connected=False))
    await hass.async_block_till_done()
    during = await get_diagnostics_for_config_entry(
        hass, hass_client, mock_config_entry
    )

    mock_client.client.async_connect.side_effect = None
    mock_client.client.is_ready = True
    freezer.tick(timedelta(minutes=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    after = await get_diagnostics_for_config_entry(hass, hass_client, mock_config_entry)

    assert during["client_ready"] is False
    assert during["link_down_since"] == "2026-12-09T18:00:00+00:00"
    assert during["reconnect_attempts"] >= 1
    assert after["client_ready"] is True
    assert after["reconnect_attempts"] == 0
    assert after["link_down_since"] is None


@pytest.mark.freeze_time(_DROP_AT)
async def test_diagnostics_drop_keeps_secrets_redacted(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
) -> None:
    """During a drop, codes, passphrases, serials and MACs stay out of diagnostics."""
    mock_client.snapshot = dataclasses.replace(
        mock_client.snapshot,
        panel=PanelInfo(
            mac="00:00:5E:00:53:AF", serial="E27SN-0042-PROBE", panel_name="Test Panel"
        ),
    )
    passphrase = "probe-passphrase-k7"
    access_code = "804731"
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry,
        data={
            **mock_config_entry.data,
            "passphrase": passphrase,
            "access_code": access_code,
        },
    )
    await _loaded(hass, mock_config_entry, freezer)
    mock_client.client.async_execute.return_value = Result.success(
        {"arm_state": "DISARMED"}
    )
    user_code = "918273"
    await hass.services.async_call(
        "alarm_control_panel",
        "alarm_disarm",
        {"entity_id": "alarm_control_panel.house", "code": user_code},
        blocking=True,
    )
    mock_client.client.async_disarm_area.assert_awaited_once()
    assert mock_client.client.async_disarm_area.await_args.kwargs["pin"] == user_code
    await _typed_drop(hass, mock_client)

    result = await get_diagnostics_for_config_entry(
        hass, hass_client, mock_config_entry
    )

    assert result["snapshot"]["panel"]["serial"] == REDACTED
    assert result["snapshot"]["panel"]["mac"] == REDACTED
    assert result["link_down_since"] == "2026-12-09T18:00:00+00:00"
    text = json.dumps(result)
    for secret in (
        "E27SN-0042-PROBE",
        "00:00:5E:00:53:AF",
        passphrase,
        access_code,
        user_code,
    ):
        assert secret not in text
