# ruff: noqa: S101 -- asserts are the contract under test
"""Tests for Elke27 hub area bypass helpers."""

from __future__ import annotations

import dataclasses
import importlib.util
from pathlib import Path
import sys
from types import MappingProxyType
from typing import Any
import unittest
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import pytest

_HAS_DEPS = all(
    importlib.util.find_spec(name) is not None
    for name in ("homeassistant", "elke27_lib")
)

if _HAS_DEPS:
    sys.path.insert(0, str(Path(__file__).parents[1]))

    from elke27_lib import (
        AreaState,
        ArmMode,
        CommandResult,
        PanelInfo,
        PanelSnapshot,
        ZoneState,
    )
    from elke27_lib.client import Elke27Client
    from elke27_lib.errors import Elke27PanelError, Elke27PinRequiredError
    from elke27_lib.types import DelayStateNone

    from custom_components.elke27 import coordinator as elke27_hub
    from custom_components.elke27.arming import (
        ZoneBypassFailedError,
        area_armed_from_status_reply,
        area_arming_from_status_reply,
        area_faulted_zones,
        area_is_armed,
        area_skip_automatic_arm_from_status_reply,
        zone_bypass_label,
    )
    from homeassistant.exceptions import HomeAssistantError
    from tests.conftest import make_coordinator


ZONE_2 = 2
ZONE_3 = 3
ZONE_COUNT = 3
STATUS_READS = 2
ARMED_ON_READ = 3
MIN_POLL_READS = 2


def _snapshot(**kwargs: Any) -> PanelSnapshot:
    values = {
        key: MappingProxyType(value) if isinstance(value, dict) else value
        for key, value in kwargs.items()
    }
    values.setdefault("panel", PanelInfo(mac="00:11:22:33:44:55"))
    return dataclasses.replace(PanelSnapshot.empty(), **values)


def _two_area_snapshot() -> PanelSnapshot:
    return _snapshot(
        areas={
            1: AreaState(area_id=1, name="House", ready=False),
            2: AreaState(area_id=2, name="Garage", ready=True),
        },
        zones={
            1: ZoneState(zone_id=1, name="Front Door", area_id=1, open=True),
            2: ZoneState(zone_id=2, name="Back Door", area_id=1, open=True),
            3: ZoneState(
                zone_id=3, name="Bypassed", area_id=1, open=True, bypassed=True
            ),
            4: ZoneState(zone_id=4, name="Garage Door", area_id=2, open=True),
            5: ZoneState(zone_id=5, name="No Area", area_id=None, open=True),
            6: ZoneState(zone_id=6, name="Closed", area_id=1, open=False),
        },
    )


_ZONE_STATUS_BYPASSED = frozenset("DEF")
_ZONE_STATUS_VIOLATED = frozenset("9AB")
_ZONE_STATUS_KNOWN = frozenset("0123456789ABCDEF")


def _snapshot_with_zone_status(snapshot: PanelSnapshot, status: str) -> PanelSnapshot:
    zones = dict(snapshot.zones)
    for index, ch in enumerate("".join(status.split()).upper()):
        zone = zones.get(index + 1)
        if zone is None or ch not in _ZONE_STATUS_KNOWN:
            continue
        if ch in _ZONE_STATUS_BYPASSED:
            zones[index + 1] = dataclasses.replace(zone, bypassed=True, open=False)
        else:
            zones[index + 1] = dataclasses.replace(
                zone,
                bypassed=False,
                open=ch in _ZONE_STATUS_VIOLATED,
            )
    return dataclasses.replace(snapshot, zones=MappingProxyType(zones))


def _snapshot_with_area_arm_state(
    snapshot: PanelSnapshot, arm_state: str
) -> PanelSnapshot:
    mode = Elke27Client.arm_mode_from_panel_string(arm_state)
    area = dataclasses.replace(snapshot.areas[1], arm_mode=mode)
    return dataclasses.replace(
        snapshot,
        areas=MappingProxyType({**snapshot.areas, 1: area}),
    )


def _hub() -> Any:
    hass = MagicMock()
    return make_coordinator(hass)


def _attach_client(hub: Any, client: Any) -> None:
    hub._client = client  # noqa: SLF001


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class AreaFaultedZonesTest(unittest.TestCase):
    """Test filtering faulted zones by area."""

    def test_area_faulted_zones_only_includes_target_area(self) -> None:
        """Open, non-bypassed zones in other areas are excluded."""
        snapshot = _two_area_snapshot()
        assert [zone.zone_id for zone in area_faulted_zones(snapshot, 1)] == [1, 2]
        assert [zone.zone_id for zone in area_faulted_zones(snapshot, 2)] == [4]
        assert area_faulted_zones(None, 1) == []

    def test_zone_bypass_label(self) -> None:
        """Zones are labeled by name and zone number."""
        zone = ZoneState(zone_id=9, name="  Porch  ", area_id=1, open=True)
        assert zone_bypass_label(zone) == "Porch (9)"
        unnamed = ZoneState(zone_id=9, name="", area_id=1, open=True)
        assert zone_bypass_label(unnamed) == "9"


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class AsyncBypassFaultedZonesTest(unittest.IsolatedAsyncioTestCase):
    """Test bypassing faulted zones through the hub."""

    async def test_bypasses_each_faulted_zone_in_area(self) -> None:
        """Each open zone in the area is bypassed with the code."""
        hub = _hub()
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        bypassed = await hub.async_bypass_faulted_zones(1, _two_area_snapshot(), "1234")
        assert [zone.zone_id for zone in bypassed] == [1, 2]
        assert hub.async_set_zone_bypass.await_args_list == [
            unittest.mock.call(1, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=True, pin="1234"),
        ]

    async def test_other_areas_are_not_bypassed(self) -> None:
        """Only zones assigned to the requested area are bypassed."""
        hub = _hub()
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        await hub.async_bypass_faulted_zones(2, _two_area_snapshot(), "1234")
        hub.async_set_zone_bypass.assert_awaited_once_with(4, bypassed=True, pin="1234")

    async def test_panel_error_names_zone_and_keeps_reason(self) -> None:
        """A panel rejection becomes a zone-specific HomeAssistantError."""
        hub = _hub()
        hub.async_set_zone_bypass = AsyncMock(
            side_effect=HomeAssistantError("not authorized (error 11008)")
        )
        with pytest.raises(ZoneBypassFailedError) as ctx:
            await hub.async_bypass_faulted_zones(1, _two_area_snapshot(), "1234")
        assert ctx.value.zone.zone_id == 1
        assert ctx.value.reason == "not authorized (error 11008)"
        assert str(ctx.value) == "Front Door (1): not authorized (error 11008)"
        assert ctx.value.bypassed_zones == ()

    async def test_partial_failure_names_zones_already_bypassed(self) -> None:
        """Zone A bypasses, zone B fails: A is reported; the hub does not retry."""
        hub = _hub()
        refusal = "zone cannot be bypassed (error 11023)"

        async def _bypass(zone_id: int, **_kwargs: Any) -> bool:
            if zone_id == ZONE_2:
                raise HomeAssistantError(refusal)
            return True

        hub.async_set_zone_bypass = AsyncMock(side_effect=_bypass)
        with pytest.raises(ZoneBypassFailedError) as ctx:
            await hub.async_bypass_faulted_zones(1, _two_area_snapshot(), "1234")
        assert ctx.value.zone.zone_id == ZONE_2
        assert [zone.zone_id for zone in ctx.value.bypassed_zones] == [1]
        assert str(ctx.value) == (
            "Back Door (2): zone cannot be bypassed (error 11023)"
            " (already bypassed: Front Door (1))"
        )
        # One call per zone: no retry of the refusal (rollback is the caller's job).
        assert hub.async_set_zone_bypass.await_args_list == [
            unittest.mock.call(1, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=True, pin="1234"),
        ]

    async def test_client_panel_refusal_names_zone_with_mapped_reason(self) -> None:
        """A client 11008 refusal reaches the caller naming the zone and reason."""
        hub = _hub()
        client = create_autospec(Elke27Client, instance=True)
        client.async_set_zone_bypass.side_effect = Elke27PanelError(
            11008, "not authorized"
        )
        _attach_client(hub, client)
        with pytest.raises(ZoneBypassFailedError) as ctx:
            await hub.async_bypass_faulted_zones(
                1, _two_area_snapshot(), "1234", raise_code_rejected=False
            )
        assert ctx.value.zone.zone_id == 1
        assert ctx.value.reason == "code_rejected"
        assert ctx.value.bypassed_zones == ()
        assert "1234" not in str(ctx.value)

    async def test_client_partial_failure_names_zones_already_bypassed(self) -> None:
        """Zone 2 refused by the client with 11023: zone 1 is named as bypassed."""
        hub = _hub()
        client = create_autospec(Elke27Client, instance=True)

        async def _bypass(zone_id: int, **_kwargs: Any) -> Any:
            if zone_id == ZONE_2:
                raise Elke27PanelError(11023, "zone cannot be bypassed")
            return MagicMock(ok=True)

        client.async_set_zone_bypass.side_effect = _bypass
        _attach_client(hub, client)
        with pytest.raises(ZoneBypassFailedError) as ctx:
            await hub.async_bypass_faulted_zones(
                1, _two_area_snapshot(), "1234", raise_code_rejected=False
            )
        assert ctx.value.zone.zone_id == ZONE_2
        assert ctx.value.reason == "not_bypassable"
        assert [zone.zone_id for zone in ctx.value.bypassed_zones] == [1]
        assert str(ctx.value) == (
            "Back Door (2): not_bypassable (already bypassed: Front Door (1))"
        )
        assert [c.args[0] for c in client.async_set_zone_bypass.await_args_list] == [
            1,
            2,
        ]

    async def test_pin_required_is_a_bypass_failure(self) -> None:
        """A missing code is reported like any other bypass failure."""
        hub = _hub()
        hub.async_set_zone_bypass = AsyncMock(side_effect=Elke27PinRequiredError("x"))
        with pytest.raises(ZoneBypassFailedError) as ctx:
            await hub.async_bypass_faulted_zones(1, _two_area_snapshot(), None)
        assert ctx.value.pin_required is True
        assert ctx.value.reason == "a user code is required"
        assert hub.async_set_zone_bypass.await_count == 1

    async def test_unacknowledged_bypass_raises(self) -> None:
        """A bypass that is not acknowledged stops before later zones."""
        hub = _hub()
        hub.async_set_zone_bypass = AsyncMock(return_value=False)
        with pytest.raises(ZoneBypassFailedError) as ctx:
            await hub.async_bypass_faulted_zones(1, _two_area_snapshot(), "1234")
        assert ctx.value.zone.zone_id == 1
        assert hub.async_set_zone_bypass.await_count == 1


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class AsyncRollbackBypassesTest(unittest.IsolatedAsyncioTestCase):
    """Test undoing bypasses through the hub."""

    def _zones(self) -> list[ZoneState]:
        return [
            ZoneState(zone_id=zone_id, name="Perimeter", area_id=1, open=True)
            for zone_id in (1, 2, 3)
        ]

    async def test_rollback_all_ok_reverse_order_once_each(self) -> None:
        """Each zone is un-bypassed once, last bypassed first."""
        hub = _hub()
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        rolled_back, still = await hub.async_rollback_bypasses(self._zones(), "1234")
        assert [zone.zone_id for zone in rolled_back] == [3, 2, 1]
        assert still == []
        assert hub.async_set_zone_bypass.await_args_list == [
            unittest.mock.call(3, bypassed=False, pin="1234"),
            unittest.mock.call(2, bypassed=False, pin="1234"),
            unittest.mock.call(1, bypassed=False, pin="1234"),
        ]

    async def test_rollback_re_bypass_after_unbypass(self) -> None:
        """Undoing an un-bypass writes bypassed=True on each zone."""
        hub = _hub()
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        rolled_back, still = await hub.async_rollback_bypasses(
            self._zones(), "1234", bypassed=True
        )
        assert [zone.zone_id for zone in rolled_back] == [3, 2, 1]
        assert still == []
        assert hub.async_set_zone_bypass.await_args_list == [
            unittest.mock.call(3, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=True, pin="1234"),
            unittest.mock.call(1, bypassed=True, pin="1234"),
        ]

    async def test_rollback_failures_are_not_retried(self) -> None:
        """A refused or unacknowledged un-bypass is reported, never retried."""
        hub = _hub()

        async def _unbypass(zone_id: int, **_kwargs: Any) -> bool:
            if zone_id == ZONE_2:
                refusal = "not authorized (error 11008)"
                raise HomeAssistantError(refusal)
            return zone_id != ZONE_3

        hub.async_set_zone_bypass = AsyncMock(side_effect=_unbypass)
        rolled_back, still = await hub.async_rollback_bypasses(self._zones(), "1234")
        assert [zone.zone_id for zone in rolled_back] == [1]
        assert [zone.zone_id for zone in still] == [3, 2]
        assert hub.async_set_zone_bypass.await_count == ZONE_COUNT


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class DefinitiveRefusalTest(unittest.TestCase):
    """Classify arm failures as definitive refusals or uncertain results."""

    def test_classification(self) -> None:
        """Panel codes, PIN and argument errors are definitive; transport is not."""
        from elke27_lib.errors import (  # noqa: PLC0415
            Elke27AuthError,
            Elke27ConnectionError,
            Elke27DisconnectedError,
            Elke27InvalidArgument,
            Elke27LinkRequiredError,
            Elke27PanelError,
            Elke27PermissionError,
            Elke27PinRequiredError,
            Elke27ProtocolError,
            Elke27TimeoutError,
        )

        from custom_components.elke27.arming import (  # noqa: PLC0415
            is_already_armed_refusal,
            is_definitive_refusal,
        )

        def _wrapped(cause: BaseException) -> HomeAssistantError:
            err = HomeAssistantError(str(cause))
            err.__cause__ = cause
            return err

        assert is_definitive_refusal(_wrapped(Elke27PanelError(11008, "denied")))
        assert is_definitive_refusal(Elke27PinRequiredError("pin"))
        assert is_definitive_refusal(_wrapped(Elke27InvalidArgument("bad")))
        assert is_definitive_refusal(HomeAssistantError("Code must be numeric."))
        assert not is_definitive_refusal(_wrapped(Elke27TimeoutError("timeout")))
        assert not is_definitive_refusal(_wrapped(Elke27DisconnectedError("drop")))
        assert not is_definitive_refusal(_wrapped(RuntimeError("unknown")))
        # Raised by elke27 only before the arm is sent.
        assert is_definitive_refusal(_wrapped(Elke27PermissionError("denied")))
        assert is_definitive_refusal(_wrapped(Elke27AuthError("auth")))
        # Can come from the receive path, or is unreachable: kept uncertain.
        assert not is_definitive_refusal(_wrapped(Elke27ConnectionError("not ready")))
        assert not is_definitive_refusal(_wrapped(Elke27LinkRequiredError("link")))
        assert not is_definitive_refusal(
            _wrapped(Elke27ProtocolError("Failed to arm area."))
        )
        # 11028 is a panel code, but callers must not roll back on it.
        already = _wrapped(Elke27PanelError(11028, "not allowed when armed"))
        assert is_already_armed_refusal(already)
        assert not is_already_armed_refusal(
            _wrapped(Elke27PanelError(11015, "not ready"))
        )


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class RefreshAreaStateTest(unittest.IsolatedAsyncioTestCase):
    """Test the status refresh before automatic arming."""

    def _client(
        self,
        *,
        area: Any,
        zones: Any,
        before: PanelSnapshot | None = None,
        after: PanelSnapshot | None = None,
    ) -> Any:
        from tests.status_snapshot_fake import make_status_read_client  # noqa: PLC0415

        stale = before if before is not None else _two_area_snapshot()
        if isinstance(area, Exception) or isinstance(zones, Exception):
            client = MagicMock()

            async def _execute(command_key: str, **_params: Any) -> Any:
                payload = area if command_key == "area_get_status" else zones
                if isinstance(payload, Exception):
                    raise payload
                return MagicMock(ok=True, data=payload, error=None)

            client.async_execute = AsyncMock(side_effect=_execute)
            client.get_snapshot = MagicMock(return_value=stale)
            return client

        post = after if after is not None else stale
        if after is None:
            post = stale
            if isinstance(area, dict) and isinstance(area.get("arm_state"), str):
                post = _snapshot_with_area_arm_state(post, area["arm_state"])
            if isinstance(zones, dict) and isinstance(zones.get("status"), str):
                post = _snapshot_with_zone_status(post, zones["status"])

        return make_status_read_client(
            before=stale,
            after=post,
            area=area,
            zones=zones,
            mode="full",
        )

    async def test_state_comes_from_client_snapshot(self) -> None:
        """Area and zone status come from get_snapshot after status reads."""
        hub = _hub()
        # Zones 1-2 bypassed (D), 3 normal, 4 violated (9).
        client = self._client(
            area={"area_id": 1, "arm_state": "ARMED_AWAY"},
            zones={"status": "DD19"},
        )
        _attach_client(hub, client)
        fresh, armed_reply = await hub.async_refresh_area_state(1)
        assert client.async_execute.await_args_list == [
            unittest.mock.call("area_get_status", area_id=1),
            unittest.mock.call("zone_get_all_zones_status"),
        ]
        assert armed_reply is True
        assert area_is_armed(fresh, 1)
        assert fresh.zones[1].bypassed is True
        assert fresh.zones[2].bypassed is True
        assert fresh.zones[3].bypassed is False
        assert fresh.zones[3].open is False
        assert fresh.zones[4].open is True
        assert area_faulted_zones(fresh, 1) == []

    async def test_disarmed_reply_keeps_area_disarmed(self) -> None:
        """A DISARMED reply is not armed; open zones stay faulted."""
        hub = _hub()
        _attach_client(
            hub,
            self._client(
                area={"area_id": 1, "arm_state": "DISARMED"}, zones={"status": "99"}
            ),
        )
        fresh, armed_reply = await hub.async_refresh_area_state(1)
        assert armed_reply is False
        assert not area_is_armed(fresh, 1)
        assert [zone.zone_id for zone in area_faulted_zones(fresh, 1)] == [1, 2]

    async def test_disarmed_reply_clears_stale_exit_delay_on_snapshot(self) -> None:
        """Client snapshot after refresh has no stale exit-delay arm pending fields."""
        hub = _hub()
        before = _two_area_snapshot()
        cleared = dataclasses.replace(
            before,
            areas=MappingProxyType(
                {
                    **before.areas,
                    1: dataclasses.replace(
                        before.areas[1],
                        arm_cmd_mode=None,
                        ee_timer=None,
                        alarm_zone=None,
                        delay_state=DelayStateNone(),
                    ),
                }
            ),
        )
        client = self._client(
            area={"area_id": 1, "arm_state": "DISARMED"},
            zones={"status": "99"},
            before=before,
            after=cleared,
        )
        _attach_client(hub, client)
        fresh, skip = await hub.async_refresh_area_state(1)
        assert skip is False
        area = fresh.areas[1]
        assert area.arm_cmd_mode is None
        assert area.ee_timer is None
        assert area.alarm_zone is None
        assert not area.arming

    async def test_failed_refresh_falls_back_to_snapshot(self) -> None:
        """A failed status request is not retried; that part uses the snapshot."""
        from elke27_lib.errors import Elke27TimeoutError  # noqa: PLC0415

        hub = _hub()
        client = self._client(
            area=Elke27TimeoutError("timeout"), zones=Elke27TimeoutError("timeout")
        )
        _attach_client(hub, client)
        fresh, armed_reply = await hub.async_refresh_area_state(1)
        assert armed_reply is None
        assert fresh == _two_area_snapshot()
        assert client.async_execute.await_count == STATUS_READS

    async def test_no_client_returns_none(self) -> None:
        """Without a client there is nothing to refresh."""
        assert await _hub().async_refresh_area_state(1) == (None, None)

    async def test_poll_until_area_armed_waits_for_lagging_status(self) -> None:
        """Polling keeps reading area_get_status until the panel reports armed."""
        hub = _hub()
        reads = {"count": 0}

        async def _execute(command_key: str, **_params: Any) -> Any:
            if command_key != "area_get_status":
                msg = command_key
                raise AssertionError(msg)
            reads["count"] += 1
            arm_state = "DISARMED" if reads["count"] < ARMED_ON_READ else "ARMED_AWAY"
            return MagicMock(
                ok=True, data={"area_id": 1, "arm_state": arm_state}, error=None
            )

        client = MagicMock()
        client.async_execute = AsyncMock(side_effect=_execute)

        def _get_snapshot() -> PanelSnapshot:
            base = _two_area_snapshot()
            if reads["count"] < ARMED_ON_READ:
                return base
            return _snapshot_with_area_arm_state(base, "ARMED_AWAY")

        client.get_snapshot = MagicMock(side_effect=_get_snapshot)
        _attach_client(hub, client)
        with (
            patch.object(elke27_hub, "ARM_STATUS_POLL_INTERVAL", 0.01),
            patch.object(elke27_hub, "ARM_STATUS_POLL_TIMEOUT", 1.0),
        ):
            fresh, armed = await hub.async_poll_until_area_armed(1)
        assert armed
        assert area_is_armed(fresh, 1)
        assert reads["count"] == ARMED_ON_READ

    async def test_area_refresh_reads_snapshot_after_status_requests(self) -> None:
        """Main area refresh must not call get_snapshot before status reads (M06)."""
        from tests.status_snapshot_fake import make_status_read_client  # noqa: PLC0415

        hub = _hub()
        before = _two_area_snapshot()
        after = _snapshot_with_area_arm_state(before, "ARMED_AWAY")
        client = make_status_read_client(
            before=before,
            after=after,
            area={"area_id": 1, "arm_state": "ARMED_AWAY"},
            zones={"status": "99"},
            strict_snapshot_order=True,
        )
        _attach_client(hub, client)
        fresh, armed_reply = await hub.async_refresh_area_state(1)
        assert armed_reply is True
        assert area_is_armed(fresh, 1)

    async def test_zone_fallback_reads_snapshot_after_zone_status(self) -> None:
        """Zone-only bypass fallback must publish snapshot after zone status (M07)."""
        from tests.status_snapshot_fake import make_status_read_client  # noqa: PLC0415

        hub = _hub()
        before = _two_area_snapshot()
        assert before.zones[1].bypassed is not True
        after = dataclasses.replace(
            before,
            zones=MappingProxyType(
                {
                    **before.zones,
                    1: dataclasses.replace(before.zones[1], bypassed=True, open=False),
                }
            ),
        )
        client = make_status_read_client(
            before=before,
            after=after,
            area={},
            zones={"status": "ignored"},
            mode="zone_only",
        )
        client.async_set_zone_bypass = AsyncMock(
            return_value=CommandResult(route="test", status_refresh_ok=False)
        )
        _attach_client(hub, client)
        assert await hub.async_set_zone_bypass(5, bypassed=True, pin="1234")
        assert hub.data.zones[1].bypassed is True
        assert client.async_execute.await_args_list == [
            unittest.mock.call("zone_get_all_zones_status"),
        ]

    async def test_failed_area_status_reply_is_not_armed_from_cache(self) -> None:
        """Polling does not treat a failed area_get_status as armed from the cache."""
        hub = _hub()
        before = _two_area_snapshot()
        snapshot = dataclasses.replace(
            before,
            areas=MappingProxyType(
                {
                    **before.areas,
                    1: dataclasses.replace(
                        before.areas[1], arm_mode=ArmMode.ARMED_AWAY
                    ),
                }
            ),
        )
        client = MagicMock()
        client.get_snapshot = MagicMock(return_value=snapshot)
        client.async_execute = AsyncMock(
            side_effect=TimeoutError("no reply"),
        )
        _attach_client(hub, client)
        assert area_armed_from_status_reply(None) is None
        with (
            patch.object(elke27_hub, "ARM_STATUS_POLL_INTERVAL", 0.01),
            patch.object(elke27_hub, "ARM_STATUS_POLL_TIMEOUT", 0.03),
        ):
            _fresh, armed = await hub.async_poll_until_area_armed(1)
        assert not armed
        assert client.async_execute.await_count >= MIN_POLL_READS


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class AreaStatusReplyTest(unittest.TestCase):
    """Test area_get_status skip logic for automatic arming."""

    def test_exit_delay_reply_counts_as_arming(self) -> None:
        """Disarmed with pending arm and ee_timer is exit-delay arming."""
        payload = {
            "arm_state": "DISARMED",
            "arm_cmd_state": "ARMED_AWAY",
            "ee_timer": 30,
            "alarm_zone": "",
        }
        assert area_arming_from_status_reply(payload)
        assert area_skip_automatic_arm_from_status_reply(payload)

    def test_missing_alarm_zone_is_not_arming(self) -> None:
        """alarm_zone must be present and empty to skip."""
        payload = {
            "arm_state": "DISARMED",
            "arm_cmd_state": "ARMED_AWAY",
            "ee_timer": 30,
        }
        assert not area_arming_from_status_reply(payload)
        assert not area_skip_automatic_arm_from_status_reply(payload)

    def test_ee_timer_zero_is_not_arming(self) -> None:
        """ee_timer must be greater than zero to skip."""
        payload = {
            "arm_state": "DISARMED",
            "arm_cmd_state": "ARMED_AWAY",
            "ee_timer": 0,
            "alarm_zone": "",
        }
        assert not area_arming_from_status_reply(payload)

    def test_armed_reply_still_skips(self) -> None:
        """Fully armed areas skip without exit-delay fields."""
        assert area_skip_automatic_arm_from_status_reply({"arm_state": "ARMED_AWAY"})

    def test_bool_ee_timer_is_not_arming(self) -> None:
        """A bool ee_timer must not count as exit-delay arming (bool is not int)."""
        payload = {
            "arm_state": "DISARMED",
            "arm_cmd_state": "ARMED_AWAY",
            "ee_timer": True,
            "alarm_zone": "",
        }
        assert not area_arming_from_status_reply(payload)
        assert not area_skip_automatic_arm_from_status_reply(payload)
