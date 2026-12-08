# ruff: noqa: S101, PT027, SLF001
"""Tests for Elke27 hub use of the elke27 0.3.8 client API."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime
import importlib.util
from pathlib import Path
import sys
from typing import Any
import unittest
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

_HAS_DEPS = all(
    importlib.util.find_spec(name) is not None
    for name in ("homeassistant", "elke27_lib")
)

if _HAS_DEPS:
    sys.path.insert(0, str(Path(__file__).parents[1]))

    from elke27_lib import (
        ArmMode,
        Elke27Event,
        EventType,
        LinkKeys,
        PanelInfo,
        PanelSnapshot,
    )
    from elke27_lib.client import Elke27Client, Result
    from elke27_lib.errors import (
        Elke27AuthError,
        Elke27PinRequiredError,
        Elke27ProtocolError,
    )
    from elke27_lib.generators.registry import COMMANDS

    from custom_components.elke27 import coordinator as hub_module
    from custom_components.elke27.coordinator import _connection_state
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
    from tests.conftest import make_coordinator


def _hub(client: Any, panel_name: str | None = None) -> Any:
    hass = MagicMock()
    background: list[Any] = []

    def _background(coro: Any, _name: str) -> None:
        background.append(coro)

    hass.async_create_background_task.side_effect = _background
    hub = make_coordinator(hass, panel_name=panel_name)
    hub._client = client
    hub.background_tasks = background
    return hub


def _client() -> Any:
    return create_autospec(Elke27Client, instance=True)


def _executing_client(sent: list[tuple[str, dict[str, Any]]]) -> Any:
    """Return a client whose async_execute runs the real command generators."""
    client = _client()

    async def _execute(command_key: str, /, **params: Any) -> Any:
        spec = COMMANDS[command_key]
        payload, _route = spec.generator(**params)
        sent.append((command_key, payload))
        return Result.success({})

    client.async_execute.side_effect = _execute
    return client


def _event(event_type: Any, data: dict[str, Any]) -> Any:
    return Elke27Event(
        event_type=event_type, data=data, seq=1, timestamp=datetime.now(UTC)
    )


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class HubConnectTest(unittest.IsolatedAsyncioTestCase):
    """Test the hub connection lifecycle against the client API."""

    async def test_connect_sets_identity_and_skips_discovery(self) -> None:
        """Connect uses set_client_identity and never runs UDP discovery."""
        client = _client()
        client.wait_ready.return_value = True
        link_keys = LinkKeys(tempkey_hex="00", linkkey_hex="11", linkhmac_hex="22")
        hass = MagicMock()
        # Run background work as plain loop tasks, as HA would.
        hass.async_create_background_task.side_effect = lambda coro, _name: (
            asyncio.get_running_loop().create_task(coro)
        )
        hub = make_coordinator(hass, link_keys_json=link_keys.to_json())
        # The panel MAC check is stubbed (autospec; its behaviour is covered in
        # test_panel_mac.py), so this test only checks that connect starts it.
        with (
            patch.object(hub_module, "Elke27Client", return_value=client),
            patch.object(hub_module, "async_verify_panel_mac", autospec=True) as verify,
        ):
            await hub.async_connect()
            await asyncio.sleep(0)
        verify.assert_awaited_once_with(hass, hub.config_entry)

        client.set_client_identity.assert_called_once_with(
            {"mn": "222", "sn": "123456789012"}
        )
        client.async_connect.assert_awaited_once()
        client.async_discover.assert_not_called()
        assert hub.client is client


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class HubPanelNameTest(unittest.TestCase):
    """Test where the hub gets the panel name from."""

    def test_panel_name_prefers_snapshot(self) -> None:
        """The panel-reported name in the snapshot wins."""
        client = _client()
        client.get_snapshot.return_value = dataclasses.replace(
            PanelSnapshot.empty(), panel=PanelInfo(panel_name="Main Panel")
        )
        assert _hub(client, panel_name="Configured").panel_name == "Main Panel"

    def test_panel_name_falls_back_to_configured(self) -> None:
        """Without a snapshot name, the configured name is used."""
        client = _client()
        client.get_snapshot.return_value = PanelSnapshot.empty()
        assert _hub(client, panel_name="Configured").panel_name == "Configured"
        assert _hub(None, panel_name="Configured").panel_name == "Configured"

    def test_get_snapshot_uses_public_api(self) -> None:
        """get_snapshot calls the public client method."""
        client = _client()
        snapshot = PanelSnapshot.empty()
        client.get_snapshot.return_value = snapshot
        assert _hub(client).get_snapshot() is snapshot
        assert _hub(None).get_snapshot() is None


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class HubZoneBypassTest(unittest.IsolatedAsyncioTestCase):
    """Test zone bypass through the client API."""

    async def test_bypass_uses_library_api_with_string_pin(self) -> None:
        """The hub passes the digit string; elke27 sends it as a JSON integer."""
        client = _client()
        hub = _hub(client)
        assert await hub.async_set_zone_bypass(5, bypassed=True, pin="0123")
        client.async_set_zone_bypass.assert_awaited_once_with(
            5,
            bypassed=True,
            pin="0123",
            return_result=True,
        )
        client.async_execute.assert_not_called()

    async def test_bypass_requires_numeric_pin(self) -> None:
        """Missing or non-numeric PINs never reach the panel."""
        client = _client()
        hub = _hub(client)
        with self.assertRaises(Elke27PinRequiredError):
            await hub.async_set_zone_bypass(5, bypassed=True, pin=None)
        with self.assertRaises(HomeAssistantError):
            await hub.async_set_zone_bypass(5, bypassed=True, pin="12a4")
        client.async_set_zone_bypass.assert_not_called()

    async def test_bypass_library_error_becomes_ha_error(self) -> None:
        """Library failures surface as HomeAssistantError."""
        client = _client()
        client.async_set_zone_bypass.side_effect = Elke27AuthError("Not allowed.")
        with self.assertRaises(HomeAssistantError):
            await _hub(client).async_set_zone_bypass(5, bypassed=True, pin="1234")

    async def test_bypass_rejected_code_is_validation_error(self) -> None:
        """A panel 11008 code rejection is a translated user error, not a 500."""
        message = "Panel rejected the request: not authorized (error 11008)."
        err = Elke27ProtocolError(message)
        err.panel_error_code = 11008  # type: ignore[attr-defined]
        client = _client()
        client.async_set_zone_bypass.side_effect = err
        with (
            self.assertLogs(
                "custom_components.elke27.coordinator", level="WARNING"
            ) as logs,
            self.assertRaises(ServiceValidationError) as ctx,
        ):
            await _hub(client).async_set_zone_bypass(17, bypassed=True, pin="1234")
        assert ctx.exception.translation_domain == "elke27"
        assert ctx.exception.translation_key == "code_rejected"
        assert "1234" not in str(ctx.exception)
        assert ctx.exception.__cause__ is err
        assert "11008" in logs.output[0]
        assert all("1234" not in line for line in logs.output)

    async def test_arm_and_disarm_rejected_code_is_validation_error(self) -> None:
        """Arm and disarm map a panel 11008 code rejection the same way."""
        err = Elke27ProtocolError("not authorized (error 11008).")
        err.panel_error_code = 11008  # type: ignore[attr-defined]
        client = _client()
        client.async_arm_area.side_effect = err
        client.async_disarm_area.side_effect = err
        hub = _hub(client)
        for call in (
            lambda: hub.async_arm_area(1, ArmMode.ARMED_AWAY, "4321"),
            lambda: hub.async_disarm_area(1, "4321"),
        ):
            with (
                self.assertLogs(
                    "custom_components.elke27.coordinator", level="WARNING"
                ) as logs,
                self.assertRaises(ServiceValidationError) as ctx,
            ):
                await call()
            assert ctx.exception.translation_key == "code_rejected"
            assert "4321" not in str(ctx.exception)
            assert all("4321" not in line for line in logs.output)
        client.async_arm_area.assert_awaited_once()
        client.async_disarm_area.assert_awaited_once()

    async def test_other_panel_error_stays_ha_error(self) -> None:
        """A panel refusal with an unmapped code keeps the library reason."""
        message = "Panel rejected the request: invalid area (error 11033)."
        err = Elke27ProtocolError(message)
        err.panel_error_code = 11033  # type: ignore[attr-defined]
        client = _client()
        client.async_set_zone_bypass.side_effect = err
        with self.assertRaises(HomeAssistantError) as ctx:
            await _hub(client).async_set_zone_bypass(17, bypassed=True, pin="1234")
        assert not isinstance(ctx.exception, ServiceValidationError)
        assert ctx.exception.translation_key == "panel_error"

    async def test_bypass_pin_required_error_propagates(self) -> None:
        """A PIN-required error from the library is re-raised unchanged."""
        client = _client()
        client.async_set_zone_bypass.side_effect = Elke27PinRequiredError("PIN.")
        with self.assertRaises(Elke27PinRequiredError):
            await _hub(client).async_set_zone_bypass(5, bypassed=True, pin="1234")

    async def test_bypass_without_client_returns_false(self) -> None:
        """Without a client the bypass is reported as not done."""
        assert not await _hub(None).async_set_zone_bypass(5, bypassed=True, pin="1")


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class HubCommandTest(unittest.IsolatedAsyncioTestCase):
    """Test output/light/lock/thermostat commands against real generators."""

    async def test_output_uses_library_api(self) -> None:
        """Outputs use async_set_output(on=...)."""
        client = _client()
        assert await _hub(client).async_set_output(4, state=True)
        client.async_set_output.assert_awaited_once_with(4, on=True)

    async def test_light_payloads(self) -> None:
        """Light commands produce valid light_set_status payloads."""
        sent: list[tuple[str, dict[str, Any]]] = []
        hub = _hub(_executing_client(sent))
        await hub.async_set_light(2, state=True)
        await hub.async_set_light(2, state=True, level=50)
        await hub.async_set_light(2, state=False, level=80)
        sets = [item for item in sent if item[0] == "light_set_status"]
        assert sets == [
            ("light_set_status", {"light_id": 2, "status": "ON", "level": 100}),
            ("light_set_status", {"light_id": 2, "status": "ON", "level": 50}),
            ("light_set_status", {"light_id": 2, "status": "OFF", "level": 0}),
        ]
        for task in hub.background_tasks:
            task.close()

    async def test_light_set_requests_status_only_after_a_delay(self) -> None:
        """A light change is followed by one delayed light_get_status only (#89)."""
        sent: list[tuple[str, dict[str, Any]]] = []
        hub = _hub(_executing_client(sent))
        with patch.object(hub_module, "LIGHT_REFRESH_DELAY", 0):
            assert await hub.async_set_light(3, state=True, level=50)
            assert sent == [
                ("light_set_status", {"light_id": 3, "status": "ON", "level": 50}),
            ]
            assert len(hub.background_tasks) == 1
            await hub.background_tasks[0]
        assert sent == [
            ("light_set_status", {"light_id": 3, "status": "ON", "level": 50}),
            ("light_get_status", {"light_id": 3}),
        ]

    async def test_light_set_waits_before_rereading(self) -> None:
        """The turn-on re-read waits LIGHT_REFRESH_DELAY, so no early level-0 reply."""
        sent: list[tuple[str, dict[str, Any]]] = []
        hub = _hub(_executing_client(sent))
        with patch.object(hub_module, "LIGHT_REFRESH_DELAY", 30):
            assert await hub.async_set_light(3, state=True, level=10)
            task = asyncio.ensure_future(hub.background_tasks[0])
            for _ in range(5):
                await asyncio.sleep(0)
            assert not task.done()
            assert sent == [
                ("light_set_status", {"light_id": 3, "status": "ON", "level": 10}),
            ]
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_light_turn_off_rereads_now_and_later(self) -> None:
        """A turn-off is read back at once and again after the delay."""
        sent: list[tuple[str, dict[str, Any]]] = []
        hub = _hub(_executing_client(sent))
        with patch.object(hub_module, "LIGHT_REFRESH_DELAY", 0):
            assert await hub.async_set_light(3, state=False)
            assert sent == [
                ("light_set_status", {"light_id": 3, "status": "OFF", "level": 0}),
                ("light_get_status", {"light_id": 3}),
            ]
            assert len(hub.background_tasks) == 1
            await hub.background_tasks[0]
        assert [c for c, _ in sent] == [
            "light_set_status",
            "light_get_status",
            "light_get_status",
        ]

    async def test_light_status_refresh_failure_is_ignored(self) -> None:
        """A failing status refresh doesn't fail the light command."""
        calls: list[str] = []
        client = _client()

        async def _execute(command_key: str, /, **_params: Any) -> Any:
            calls.append(command_key)
            if command_key == "light_get_status":
                return Result.failure(Elke27AuthError("Denied."))
            return Result.success({})

        client.async_execute.side_effect = _execute
        hub = _hub(client)
        with patch.object(hub_module, "LIGHT_REFRESH_DELAY", 0):
            assert await hub.async_set_light(3, state=False)
            assert calls == ["light_set_status", "light_get_status"]
            await hub.background_tasks[0]
        assert calls == ["light_set_status", "light_get_status", "light_get_status"]

    async def test_light_reread_skipped_after_shutdown(self) -> None:
        """No delayed re-read once the hub has shut its client down."""
        sent: list[tuple[str, dict[str, Any]]] = []
        hub = _hub(_executing_client(sent))
        with patch.object(hub_module, "LIGHT_REFRESH_DELAY", 0):
            assert await hub.async_set_light(3, state=True, level=50)
            await hub.async_shutdown_client()
            await hub.background_tasks[0]
        assert [c for c, _ in sent] == ["light_set_status"]

    async def test_light_reread_skipped_while_shutdown_in_progress(self) -> None:
        """No delayed re-read while shutdown runs with the client still attached."""
        sent: list[tuple[str, dict[str, Any]]] = []
        client = _executing_client(sent)
        hub = _hub(client)
        stopping = asyncio.Event()
        release = asyncio.Event()

        async def _stop_held() -> None:
            stopping.set()
            await release.wait()

        with (
            patch.object(hub_module, "LIGHT_REFRESH_DELAY", 0),
            patch.object(hub.reconnect, "async_stop", _stop_held),
        ):
            assert await hub.async_set_light(3, state=True, level=50)
            shutdown = asyncio.ensure_future(hub.async_shutdown_client())
            await stopping.wait()
            assert hub._client is client
            await hub.background_tasks[0]
            release.set()
            await shutdown
        assert [c for c, _ in sent] == ["light_set_status"]

    async def test_failed_light_set_does_not_refresh(self) -> None:
        """No status refresh when the set command fails."""
        client = _client()
        client.async_execute = AsyncMock(return_value=Result.failure(None))
        hub = _hub(client)
        with self.assertRaises(HomeAssistantError) as err:
            await hub.async_set_light(3, state=True)
        assert err.exception.translation_key == "not_accepted"
        client.async_execute.assert_awaited_once()
        assert hub.background_tasks == []

    async def test_all_zero_code_is_validation_error_and_sends_nothing(self) -> None:
        """Arm, disarm and bypass refuse an all-zero code before the client (#90)."""
        client = _client()
        hub = _hub(client)
        calls = [
            lambda: hub.async_disarm_area(1, "0000"),
            lambda: hub.async_arm_area(1, "away", "0000"),
            lambda: hub.async_set_zone_bypass(2, bypassed=True, pin="0"),
        ]
        with self.assertNoLogs("custom_components.elke27", level="ERROR"):
            for call in calls:
                with self.assertRaises(ServiceValidationError) as err:
                    await call()
                assert err.exception.translation_key == "code_all_zero"
        assert client.method_calls == []

    async def test_non_ascii_or_huge_zero_code_sends_nothing(self) -> None:
        """Arm, disarm and bypass refuse non-ASCII digits and 5,000 zeros cleanly."""
        client = _client()
        hub = _hub(client)
        cases = [
            ("\u00b2", "code_not_numeric"),
            ("\uff11\uff12\uff13\uff14", "code_not_numeric"),
        ]
        cases.append(("0" * 5000, "code_all_zero"))
        with self.assertNoLogs("custom_components.elke27", level="ERROR"):
            for code, key in cases:
                for call in (
                    lambda c=code: hub.async_disarm_area(1, c),
                    lambda c=code: hub.async_arm_area(1, "away", c),
                    lambda c=code: hub.async_set_zone_bypass(2, bypassed=True, pin=c),
                ):
                    with self.assertRaises(ServiceValidationError) as err:
                        await call()
                    assert err.exception.translation_key == key
        assert client.method_calls == []

    async def test_lock_payloads(self) -> None:
        """Lock is status ON, unlock is status OFF."""
        sent: list[tuple[str, dict[str, Any]]] = []
        hub = _hub(_executing_client(sent))
        await hub.async_set_lock(1, locked=True)
        await hub.async_set_lock(1, locked=False)
        assert sent == [
            ("lock_set_status", {"lock_id": 1, "status": "ON"}),
            ("lock_set_status", {"lock_id": 1, "status": "OFF"}),
        ]

    async def test_tstat_payload_whole_degrees(self) -> None:
        """Setpoints are sent as whole degrees by elke27 0.3.8."""
        sent: list[tuple[str, dict[str, Any]]] = []
        hub = _hub(_executing_client(sent))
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

    async def test_tstat_without_changes_sends_nothing(self) -> None:
        """No fields means no command."""
        client = _client()
        assert await _hub(client).async_set_tstat_status(1)
        client.async_execute.assert_not_called()

    async def test_command_error_is_raised(self) -> None:
        """A failed command raises HomeAssistantError, chained to the lib error."""
        client = _client()
        error = Elke27AuthError("Denied.")
        client.async_execute = AsyncMock(return_value=Result.failure(error))
        with self.assertRaises(HomeAssistantError) as ctx:
            await _hub(client).async_set_lock(1, locked=True)
        assert ctx.exception.__cause__ is error
        client.async_execute.assert_awaited_once()

    async def test_command_pin_required_is_not_wrapped(self) -> None:
        """A missing PIN stays Elke27PinRequiredError so entities can explain it."""
        client = _client()
        error = Elke27PinRequiredError("PIN required.")
        client.async_execute = AsyncMock(return_value=Result.failure(error))
        with self.assertRaises(Elke27PinRequiredError):
            await _hub(client).async_set_lock(1, locked=True)

    async def test_commands_without_client_return_false(self) -> None:
        """Without a client nothing is sent."""
        hub = _hub(None)
        assert not await hub.async_set_output(1, state=True)
        assert not await hub.async_set_light(1, state=True)
        assert not await hub.async_set_lock(1, locked=True)
        assert not await hub.async_set_tstat_status(1, mode="OFF")


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class ConnectionStateTest(unittest.TestCase):
    """Test mapping of client connection events."""

    def test_connection_state(self) -> None:
        """READY/DISCONNECTED/CONNECTION events map to True/False."""
        assert _connection_state(_event(EventType.READY, {"connected": True}))
        assert _connection_state(_event(EventType.DISCONNECTED, {})) is False
        assert (
            _connection_state(_event(EventType.CONNECTION, {"connected": False}))
            is False
        )
        assert _connection_state(_event(EventType.CONNECTION, {"connected": True}))
        assert _connection_state(_event(EventType.AREA, {})) is None


if __name__ == "__main__":
    unittest.main()
