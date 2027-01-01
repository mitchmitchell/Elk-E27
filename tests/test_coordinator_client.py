# ruff: noqa: S101 -- asserts are the contract under test
"""Tests for Elke27 hub use of the elke27 0.3.8 client API."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

from elke27_lib import ArmMode, DiscoveredPanel, Elke27Event, EventType, PanelInfo
from elke27_lib.client import Result
from elke27_lib.errors import (
    Elke27AuthError,
    Elke27ConnectionError,
    Elke27PanelError,
    Elke27PinRequiredError,
)
from elke27_lib.generators.registry import COMMANDS
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.elke27 import coordinator as hub_module
from custom_components.elke27.const import CONF_PANEL, DOMAIN
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from tests.conftest import (
    HOST,
    INTEGRATION_ID,
    PANEL_MAC,
    connection_link_event,
    disconnect_link,
    link_event,
    script_connect,
    settle,
    setup_entry,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from custom_components.elke27.coordinator import Elke27DataUpdateCoordinator
    from homeassistant.core import HomeAssistant
    from tests.conftest import ClientHarness

ALARM = "alarm_control_panel.house"
HUB_LOGGER = "custom_components.elke27.coordinator"


@pytest.fixture
async def hub(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: ClientHarness
) -> Elke27DataUpdateCoordinator:
    """Return the coordinator of a loaded entry whose client calls are reset."""
    await setup_entry(hass, mock_config_entry)
    mock_client.client.reset_mock()
    return mock_config_entry.runtime_data.coordinator


@pytest.fixture
async def lost_link_hub(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: ClientHarness
) -> AsyncIterator[Elke27DataUpdateCoordinator]:
    """Return the coordinator after the link dropped and the reconnect is waiting."""
    await setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator
    script_connect(mock_client, [Elke27ConnectionError("Link down.")])
    await disconnect_link(mock_client)
    assert coordinator.client is None
    yield coordinator
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)


async def _hub_named(
    hass: HomeAssistant, entry: MockConfigEntry, panel_name: str
) -> tuple[MockConfigEntry, Elke27DataUpdateCoordinator]:
    named = MockConfigEntry(
        domain=DOMAIN,
        title=entry.title,
        unique_id=PANEL_MAC,
        data={**entry.data, CONF_PANEL: {"panel_name": panel_name}},
    )
    await setup_entry(hass, named)
    return named, named.runtime_data.coordinator


def _run_real_generators(client: Any, sent: list[tuple[str, dict[str, Any]]]) -> None:
    async def _execute(command_key: str, /, **params: Any) -> Any:
        spec = COMMANDS[command_key]
        payload, _route = spec.generator(**params)
        sent.append((command_key, payload))
        return Result.success({})

    client.async_execute.side_effect = _execute


def _event(event_type: Any, data: dict[str, Any]) -> Any:
    return Elke27Event(
        event_type=event_type, data=data, seq=1, timestamp=datetime.now(UTC)
    )


def _hub_log_lines(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.elke27")
        and record.levelno >= level
    ]


class TestHubConnect:
    """Test the hub connection lifecycle against the client API."""

    async def test_connect_sets_identity_and_skips_discovery(
        self,
        hass: HomeAssistant,
        mock_config_entry: MockConfigEntry,
        mock_client: ClientHarness,
        mock_discover_host: AsyncMock,
    ) -> None:
        """Connect uses set_client_identity, checks the MAC, and skips UDP discovery."""
        await setup_entry(hass, mock_config_entry)
        client = mock_client.client
        client.set_client_identity.assert_called_once_with(
            {"mn": "222", "sn": INTEGRATION_ID}
        )
        client.async_connect.assert_awaited_once()
        client.async_discover.assert_not_called()
        assert mock_config_entry.runtime_data.coordinator.client is client
        mock_discover_host.assert_awaited_once()
        assert mock_discover_host.await_args.args[0] == HOST


class TestHubPanelName:
    """Test where the hub gets the panel name from."""

    async def test_panel_name_prefers_snapshot(
        self,
        hass: HomeAssistant,
        mock_config_entry: MockConfigEntry,
        mock_client: ClientHarness,
    ) -> None:
        """The panel-reported name in the snapshot wins."""
        mock_client.snapshot = dataclasses.replace(
            mock_client.snapshot, panel=PanelInfo(panel_name="Main Panel")
        )
        _entry, coordinator = await _hub_named(hass, mock_config_entry, "Configured")
        assert coordinator.panel_name == "Main Panel"

    @pytest.mark.parametrize("reported", [None, ""])
    async def test_panel_name_falls_back_to_configured(
        self,
        hass: HomeAssistant,
        mock_config_entry: MockConfigEntry,
        mock_client: ClientHarness,
        reported: str | None,
    ) -> None:
        """Without a snapshot name, the configured name is used."""
        mock_client.snapshot = dataclasses.replace(
            mock_client.snapshot,
            panel=PanelInfo(mac=PANEL_MAC, panel_name=reported),
        )
        entry, coordinator = await _hub_named(hass, mock_config_entry, "Configured")
        assert coordinator.panel_name == "Configured"
        script_connect(mock_client, [Elke27ConnectionError("Link down.")])
        await disconnect_link(mock_client)
        assert coordinator.client is None
        assert coordinator.panel_name == "Configured"
        assert await hass.config_entries.async_unload(entry.entry_id)

    async def test_panel_name_falls_back_to_stored_discovered_panel(
        self,
        hass: HomeAssistant,
        mock_config_entry: MockConfigEntry,
        mock_client: ClientHarness,
    ) -> None:
        """A panel stored as a DiscoveredPanel dict gives the configured name."""
        mock_client.snapshot = dataclasses.replace(
            mock_client.snapshot, panel=PanelInfo(mac=PANEL_MAC)
        )
        entry = MockConfigEntry(
            domain=DOMAIN,
            title=mock_config_entry.title,
            unique_id=PANEL_MAC,
            data={
                **mock_config_entry.data,
                CONF_PANEL: dataclasses.asdict(
                    DiscoveredPanel(host="192.0.2.20", port=2101, panel_name="Kitchen")
                ),
            },
        )
        await setup_entry(hass, entry)
        assert entry.runtime_data.coordinator.panel_name == "Kitchen"
        assert await hass.config_entries.async_unload(entry.entry_id)

    async def test_get_snapshot_uses_public_api(
        self,
        hass: HomeAssistant,
        mock_config_entry: MockConfigEntry,
        mock_client: ClientHarness,
    ) -> None:
        """get_snapshot calls the public client method; a lost link leaves none."""
        await setup_entry(hass, mock_config_entry)
        coordinator = mock_config_entry.runtime_data.coordinator
        assert coordinator.get_snapshot() is mock_client.snapshot
        script_connect(mock_client, [Elke27ConnectionError("Link down.")])
        await disconnect_link(mock_client)
        assert coordinator.get_snapshot() is None
        assert await hass.config_entries.async_unload(mock_config_entry.entry_id)


class TestHubZoneBypass:
    """Test zone bypass through the client API."""

    async def test_bypass_uses_library_api_with_string_pin(
        self, hub: Elke27DataUpdateCoordinator, mock_client: ClientHarness
    ) -> None:
        """The hub passes the digit string; elke27 sends it as a JSON integer."""
        client = mock_client.client
        assert await hub.async_set_zone_bypass(5, bypassed=True, pin="0123")
        client.async_set_zone_bypass.assert_awaited_once_with(
            5,
            bypassed=True,
            pin="0123",
            return_result=True,
        )
        client.async_execute.assert_not_called()

    async def test_bypass_requires_numeric_pin(
        self, hub: Elke27DataUpdateCoordinator, mock_client: ClientHarness
    ) -> None:
        """Missing or non-numeric PINs never reach the panel."""
        with pytest.raises(Elke27PinRequiredError):
            await hub.async_set_zone_bypass(5, bypassed=True, pin=None)
        with pytest.raises(HomeAssistantError) as err:
            await hub.async_set_zone_bypass(5, bypassed=True, pin="12a4")
        assert err.value.translation_key == "code_not_numeric"
        mock_client.client.async_set_zone_bypass.assert_not_called()

    async def test_bypass_library_error_becomes_ha_error(
        self, hub: Elke27DataUpdateCoordinator, mock_client: ClientHarness
    ) -> None:
        """Library failures surface as HomeAssistantError."""
        mock_client.client.async_set_zone_bypass.side_effect = Elke27AuthError(
            "Not allowed."
        )
        with pytest.raises(HomeAssistantError) as err:
            await hub.async_set_zone_bypass(5, bypassed=True, pin="1234")
        assert err.value.translation_key == "panel_error"

    async def test_bypass_rejected_code_is_validation_error(
        self,
        hub: Elke27DataUpdateCoordinator,
        mock_client: ClientHarness,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A panel 11008 code rejection is a translated user error, not a 500."""
        message = "Panel rejected the request: not authorized (error 11008)."
        err = Elke27PanelError(11008, "not authorized", message=message)
        mock_client.client.async_set_zone_bypass.side_effect = err
        caplog.set_level(logging.WARNING, logger=HUB_LOGGER)
        with pytest.raises(ServiceValidationError) as raised:
            await hub.async_set_zone_bypass(17, bypassed=True, pin="1234")
        assert raised.value.translation_domain == "elke27"
        assert raised.value.translation_key == "code_rejected"
        assert "1234" not in str(raised.value)
        assert raised.value.__cause__ is err
        lines = _hub_log_lines(caplog, logging.WARNING)
        assert "11008" in lines[0]
        assert all("1234" not in line for line in lines)

    async def test_arm_and_disarm_rejected_code_is_validation_error(
        self,
        hub: Elke27DataUpdateCoordinator,
        mock_client: ClientHarness,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Arm and disarm map a panel 11008 code rejection the same way."""
        err = Elke27PanelError(
            11008, "not authorized", message="not authorized (error 11008)."
        )
        client = mock_client.client
        client.async_arm_area.side_effect = err
        client.async_disarm_area.side_effect = err
        caplog.set_level(logging.WARNING, logger=HUB_LOGGER)
        for call in (
            lambda: hub.async_arm_area(1, ArmMode.ARMED_AWAY, "4321"),
            lambda: hub.async_disarm_area(1, "4321"),
        ):
            caplog.clear()
            with pytest.raises(ServiceValidationError) as raised:
                await call()
            assert raised.value.translation_key == "code_rejected"
            assert "4321" not in str(raised.value)
            lines = _hub_log_lines(caplog, logging.WARNING)
            assert lines
            assert all("4321" not in line for line in lines)
        client.async_arm_area.assert_awaited_once()
        client.async_disarm_area.assert_awaited_once()

    async def test_other_panel_error_stays_ha_error(
        self, hub: Elke27DataUpdateCoordinator, mock_client: ClientHarness
    ) -> None:
        """A panel refusal with an unmapped code keeps the library reason."""
        message = "Panel rejected the request: invalid area (error 11033)."
        err = Elke27PanelError(11033, "invalid area", message=message)
        mock_client.client.async_set_zone_bypass.side_effect = err
        with pytest.raises(HomeAssistantError) as raised:
            await hub.async_set_zone_bypass(17, bypassed=True, pin="1234")
        assert not isinstance(raised.value, ServiceValidationError)
        assert raised.value.translation_key == "panel_error"

    async def test_bypass_pin_required_error_propagates(
        self, hub: Elke27DataUpdateCoordinator, mock_client: ClientHarness
    ) -> None:
        """A PIN-required error from the library is re-raised unchanged."""
        mock_client.client.async_set_zone_bypass.side_effect = Elke27PinRequiredError(
            "PIN."
        )
        with pytest.raises(Elke27PinRequiredError):
            await hub.async_set_zone_bypass(5, bypassed=True, pin="1234")

    async def test_bypass_without_client_returns_false(
        self, lost_link_hub: Elke27DataUpdateCoordinator
    ) -> None:
        """With the link lost the bypass is reported as not done."""
        assert not await lost_link_hub.async_set_zone_bypass(5, bypassed=True, pin="1")


class TestHubCommand:
    """Test output/light/lock/thermostat commands against real generators."""

    async def test_output_uses_library_api(
        self, hub: Elke27DataUpdateCoordinator, mock_client: ClientHarness
    ) -> None:
        """Outputs use async_set_output(on=...)."""
        assert await hub.async_set_output(4, state=True)
        mock_client.client.async_set_output.assert_awaited_once_with(4, on=True)

    async def test_light_payloads(
        self,
        hass: HomeAssistant,
        hub: Elke27DataUpdateCoordinator,
        mock_client: ClientHarness,
    ) -> None:
        """Light commands produce valid light_set_status payloads."""
        sent: list[tuple[str, dict[str, Any]]] = []
        _run_real_generators(mock_client.client, sent)
        with patch.object(hub_module, "LIGHT_REFRESH_DELAY", 0):
            await hub.async_set_light(2, state=True)
            await hub.async_set_light(2, state=True, level=50)
            await hub.async_set_light(2, state=False, level=80)
            await hass.async_block_till_done(wait_background_tasks=True)
        sets = [item for item in sent if item[0] == "light_set_status"]
        assert sets == [
            ("light_set_status", {"light_id": 2, "status": "ON", "level": 100}),
            ("light_set_status", {"light_id": 2, "status": "ON", "level": 50}),
            ("light_set_status", {"light_id": 2, "status": "OFF", "level": 0}),
        ]

    async def test_light_set_requests_status_only_after_a_delay(
        self,
        hass: HomeAssistant,
        hub: Elke27DataUpdateCoordinator,
        mock_client: ClientHarness,
    ) -> None:
        """A light change is followed by one delayed light_get_status only (#89)."""
        sent: list[tuple[str, dict[str, Any]]] = []
        _run_real_generators(mock_client.client, sent)
        with patch.object(hub_module, "LIGHT_REFRESH_DELAY", 0):
            assert await hub.async_set_light(3, state=True, level=50)
            assert sent == [
                ("light_set_status", {"light_id": 3, "status": "ON", "level": 50}),
            ]
            await hass.async_block_till_done(wait_background_tasks=True)
        assert sent == [
            ("light_set_status", {"light_id": 3, "status": "ON", "level": 50}),
            ("light_get_status", {"light_id": 3}),
        ]

    async def test_light_set_waits_before_rereading(
        self,
        hass: HomeAssistant,
        hub: Elke27DataUpdateCoordinator,
        mock_client: ClientHarness,
        mock_config_entry: MockConfigEntry,
    ) -> None:
        """The turn-on re-read waits LIGHT_REFRESH_DELAY, so no early level-0 reply."""
        sent: list[tuple[str, dict[str, Any]]] = []
        _run_real_generators(mock_client.client, sent)
        with patch.object(hub_module, "LIGHT_REFRESH_DELAY", 30):
            assert await hub.async_set_light(3, state=True, level=10)
            await hass.async_block_till_done()
            assert sent == [
                ("light_set_status", {"light_id": 3, "status": "ON", "level": 10}),
            ]
            assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
        assert [command for command, _ in sent] == ["light_set_status"]

    async def test_light_turn_off_rereads_now_and_later(
        self,
        hass: HomeAssistant,
        hub: Elke27DataUpdateCoordinator,
        mock_client: ClientHarness,
    ) -> None:
        """A turn-off is read back at once and again after the delay."""
        sent: list[tuple[str, dict[str, Any]]] = []
        _run_real_generators(mock_client.client, sent)
        with patch.object(hub_module, "LIGHT_REFRESH_DELAY", 0):
            assert await hub.async_set_light(3, state=False)
            assert sent == [
                ("light_set_status", {"light_id": 3, "status": "OFF", "level": 0}),
                ("light_get_status", {"light_id": 3}),
            ]
            await hass.async_block_till_done(wait_background_tasks=True)
        assert [command for command, _ in sent] == [
            "light_set_status",
            "light_get_status",
            "light_get_status",
        ]

    async def test_light_status_refresh_failure_is_ignored(
        self,
        hass: HomeAssistant,
        hub: Elke27DataUpdateCoordinator,
        mock_client: ClientHarness,
    ) -> None:
        """A failing status refresh doesn't fail the light command."""
        calls: list[str] = []

        async def _execute(command_key: str, /, **_params: Any) -> Any:
            calls.append(command_key)
            if command_key == "light_get_status":
                return Result.failure(Elke27AuthError("Denied."))
            return Result.success({})

        mock_client.client.async_execute.side_effect = _execute
        with patch.object(hub_module, "LIGHT_REFRESH_DELAY", 0):
            assert await hub.async_set_light(3, state=False)
            assert calls == ["light_set_status", "light_get_status"]
            await hass.async_block_till_done(wait_background_tasks=True)
        assert calls == ["light_set_status", "light_get_status", "light_get_status"]

    async def test_light_reread_skipped_after_shutdown(
        self,
        hass: HomeAssistant,
        hub: Elke27DataUpdateCoordinator,
        mock_client: ClientHarness,
    ) -> None:
        """No delayed re-read once the hub has shut its client down."""
        sent: list[tuple[str, dict[str, Any]]] = []
        _run_real_generators(mock_client.client, sent)
        with patch.object(hub_module, "LIGHT_REFRESH_DELAY", 0):
            assert await hub.async_set_light(3, state=True, level=50)
            await hub.async_shutdown_client()
            await hass.async_block_till_done(wait_background_tasks=True)
        assert [command for command, _ in sent] == ["light_set_status"]

    async def test_light_reread_skipped_while_shutdown_in_progress(
        self,
        hass: HomeAssistant,
        hub: Elke27DataUpdateCoordinator,
        mock_client: ClientHarness,
    ) -> None:
        """No delayed re-read while shutdown runs with the client still attached."""
        sent: list[tuple[str, dict[str, Any]]] = []
        _run_real_generators(mock_client.client, sent)
        stopping = asyncio.Event()
        release = asyncio.Event()

        async def _stop_held() -> None:
            stopping.set()
            await release.wait()

        with (
            patch.object(hub_module, "LIGHT_REFRESH_DELAY", 0),
            patch.object(hub.reconnect, "async_stop", _stop_held),
        ):
            shutdown = asyncio.create_task(hub.async_shutdown_client())
            await stopping.wait()
            assert hub.client is mock_client.client
            assert await hub.async_set_light(3, state=True, level=50)
            await hass.async_block_till_done(wait_background_tasks=True)
            release.set()
            await shutdown
        assert [command for command, _ in sent] == ["light_set_status"]

    async def test_failed_light_set_does_not_refresh(
        self,
        hass: HomeAssistant,
        hub: Elke27DataUpdateCoordinator,
        mock_client: ClientHarness,
    ) -> None:
        """No status refresh when the set command fails."""
        client = mock_client.client
        client.async_execute.return_value = Result.failure(None)
        with pytest.raises(HomeAssistantError) as err:
            await hub.async_set_light(3, state=True)
        assert err.value.translation_key == "not_accepted"
        await hass.async_block_till_done(wait_background_tasks=True)
        client.async_execute.assert_awaited_once()

    async def test_all_zero_code_is_validation_error_and_sends_nothing(
        self,
        hub: Elke27DataUpdateCoordinator,
        mock_client: ClientHarness,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Arm, disarm and bypass refuse an all-zero code before the client (#90)."""
        calls = [
            lambda: hub.async_disarm_area(1, "0000"),
            lambda: hub.async_arm_area(1, "away", "0000"),
            lambda: hub.async_set_zone_bypass(2, bypassed=True, pin="0"),
        ]
        caplog.set_level(logging.DEBUG)
        for call in calls:
            with pytest.raises(ServiceValidationError) as err:
                await call()
            assert err.value.translation_key == "code_all_zero"
        assert _hub_log_lines(caplog, logging.ERROR) == []
        assert mock_client.client.method_calls == []

    async def test_non_ascii_or_huge_zero_code_sends_nothing(
        self,
        hub: Elke27DataUpdateCoordinator,
        mock_client: ClientHarness,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Arm, disarm and bypass refuse non-ASCII digits and 5,000 zeros cleanly."""
        cases = [
            ("\u00b2", "code_not_numeric"),
            ("\uff11\uff12\uff13\uff14", "code_not_numeric"),
            ("0" * 5000, "code_all_zero"),
        ]
        caplog.set_level(logging.DEBUG)
        for code, key in cases:
            for call in (
                lambda c=code: hub.async_disarm_area(1, c),
                lambda c=code: hub.async_arm_area(1, "away", c),
                lambda c=code: hub.async_set_zone_bypass(2, bypassed=True, pin=c),
            ):
                with pytest.raises(ServiceValidationError) as err:
                    await call()
                assert err.value.translation_key == key
        assert _hub_log_lines(caplog, logging.ERROR) == []
        assert mock_client.client.method_calls == []

    async def test_lock_payloads(
        self, hub: Elke27DataUpdateCoordinator, mock_client: ClientHarness
    ) -> None:
        """Lock is status ON, unlock is status OFF."""
        sent: list[tuple[str, dict[str, Any]]] = []
        _run_real_generators(mock_client.client, sent)
        await hub.async_set_lock(1, locked=True)
        await hub.async_set_lock(1, locked=False)
        assert sent == [
            ("lock_set_status", {"lock_id": 1, "status": "ON"}),
            ("lock_set_status", {"lock_id": 1, "status": "OFF"}),
        ]

    async def test_tstat_payload_whole_degrees(
        self, hub: Elke27DataUpdateCoordinator, mock_client: ClientHarness
    ) -> None:
        """Setpoints are sent as whole degrees by elke27 0.3.8."""
        sent: list[tuple[str, dict[str, Any]]] = []
        _run_real_generators(mock_client.client, sent)
        await hub.async_set_tstat_status(
            1, mode="HEAT", heat_setpoint=68.0, cool_setpoint=75.5
        )
        assert sent == [
            (
                "tstat_set_status",
                {
                    "tstat_id": 1,
                    "mode": "HEAT",
                    "cool_setpoint": 76,
                    "heat_setpoint": 68,
                },
            )
        ]

    async def test_tstat_without_changes_sends_nothing(
        self, hub: Elke27DataUpdateCoordinator, mock_client: ClientHarness
    ) -> None:
        """No fields means no command."""
        assert await hub.async_set_tstat_status(1)
        mock_client.client.async_execute.assert_not_called()

    async def test_command_error_is_raised(
        self, hub: Elke27DataUpdateCoordinator, mock_client: ClientHarness
    ) -> None:
        """A failed command raises HomeAssistantError, chained to the lib error."""
        error = Elke27AuthError("Denied.")
        client = mock_client.client
        client.async_execute.return_value = Result.failure(error)
        with pytest.raises(HomeAssistantError) as ctx:
            await hub.async_set_lock(1, locked=True)
        assert ctx.value.__cause__ is error
        client.async_execute.assert_awaited_once()

    async def test_command_pin_required_is_not_wrapped(
        self, hub: Elke27DataUpdateCoordinator, mock_client: ClientHarness
    ) -> None:
        """A missing PIN stays Elke27PinRequiredError so entities can explain it."""
        error = Elke27PinRequiredError("PIN required.")
        mock_client.client.async_execute.return_value = Result.failure(error)
        with pytest.raises(Elke27PinRequiredError):
            await hub.async_set_lock(1, locked=True)

    async def test_commands_without_client_return_false(
        self, lost_link_hub: Elke27DataUpdateCoordinator
    ) -> None:
        """With the link lost nothing is sent."""
        assert not await lost_link_hub.async_set_output(1, state=True)
        assert not await lost_link_hub.async_set_light(1, state=True)
        assert not await lost_link_hub.async_set_lock(1, locked=True)
        assert not await lost_link_hub.async_set_tstat_status(1, mode="OFF")


class TestConnectionEvents:
    """Test which client connection events drop the link and which restore it."""

    @pytest.mark.parametrize(
        ("dropped_by", "state"),
        [
            (link_event(connected=False), STATE_UNAVAILABLE),
            (connection_link_event(connected=False), STATE_UNAVAILABLE),
            (_event(EventType.CONNECTION, {"connected": "no"}), "disarmed"),
        ],
        ids=["disconnected", "connection_false", "connection_not_a_bool"],
    )
    async def test_connection_events(
        self,
        hass: HomeAssistant,
        mock_config_entry: MockConfigEntry,
        mock_client: ClientHarness,
        dropped_by: Elke27Event,
        state: str,
    ) -> None:
        """A disconnect makes the panel unavailable and the reconnect keeps it so."""
        await setup_entry(hass, mock_config_entry)
        script_connect(mock_client, [Elke27ConnectionError("Link down.")])
        mock_client.client.is_ready = False
        mock_client.emit_link(dropped_by)
        await settle()
        assert hass.states.get(ALARM).state == state
        assert await hass.config_entries.async_unload(mock_config_entry.entry_id)

    async def test_unrelated_event_does_not_restore_the_panel(
        self,
        hass: HomeAssistant,
        mock_config_entry: MockConfigEntry,
        mock_client: ClientHarness,
    ) -> None:
        """An event that is not a connection event leaves the panel unavailable."""
        await setup_entry(hass, mock_config_entry)
        with patch("custom_components.elke27.reconnect.ReconnectSupervisor.start"):
            mock_client.client.is_ready = False
            mock_client.emit_link(link_event(connected=False))
            await settle()
            mock_client.client.is_ready = True
            mock_client.emit_link(_event(EventType.AREA, {}))
            await settle()
        assert hass.states.get(ALARM).state == STATE_UNAVAILABLE
        assert await hass.config_entries.async_unload(mock_config_entry.entry_id)

    @pytest.mark.parametrize(
        "ready",
        [link_event(connected=True), connection_link_event(connected=True)],
        ids=["ready", "connection_true"],
    )
    async def test_ready_event_restores_the_panel(
        self,
        hass: HomeAssistant,
        mock_config_entry: MockConfigEntry,
        mock_client: ClientHarness,
        ready: Elke27Event,
    ) -> None:
        """A ready event before the reconnect starts brings the panel back."""
        await setup_entry(hass, mock_config_entry)
        with patch("custom_components.elke27.reconnect.ReconnectSupervisor.start"):
            mock_client.client.is_ready = False
            mock_client.emit_link(link_event(connected=False))
            await settle()
            assert hass.states.get(ALARM).state == STATE_UNAVAILABLE
            mock_client.client.is_ready = True
            mock_client.emit_link(ready)
            await settle()
        assert hass.states.get(ALARM).state == "disarmed"
        assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
