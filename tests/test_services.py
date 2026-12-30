# ruff: noqa: S101 -- asserts are the contract under test
"""
Tests for the Elke27 integration actions.

The successful zone_bypass and alarm_arm_automatic flows that elke27 0.8.0
SimulatedPanel can drive run on a loaded entry against it (#249). The rest stay
hand-built: refusal, rollback, PIN and timeout tests need per-route panel errors
(G5); stale, lagging and interleaved status tests need control over report
ordering (G4); unacknowledged, unsent and mid-command disconnect tests need
ack-only replies or dropped replies (G6); and the exit-delay tests need
ee_timer and arm_cmd_state values that the simulator cannot set.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import importlib.util
import json
from pathlib import Path
import sys
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

_HAS_DEPS = all(
    importlib.util.find_spec(name) is not None
    for name in ("homeassistant", "elke27_lib")
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from tests.conftest import UsePanel


_COMPONENT = Path(__file__).parents[1] / "custom_components" / "elke27"

if _HAS_DEPS:
    sys.path.insert(0, str(Path(__file__).parents[1]))
    sys.path.insert(0, str(Path(__file__).parent))

    from elke27_lib import AreaState, ArmMode, CommandResult, ZoneState
    from elke27_lib.client import Elke27Client
    from elke27_lib.errors import (
        Elke27ConnectionError,
        Elke27PanelError,
        Elke27PinRequiredError,
        Elke27TimeoutError,
    )
    from elke27_lib.testing import SimulatedArea, SimulatedPanel, SimulatedZone
    from elke27_lib.types import DelayStateExit, DelayStateNone
    from pytest_homeassistant.common import MockConfigEntry, async_capture_events
    from test_commands import _attach_client, _hub, _snapshot, _two_area_snapshot
    from test_entities import _area_entity

    from custom_components import elke27 as elke27_component
    from custom_components.elke27 import (
        arm_automatic_errors,
        coordinator as elke27_hub,
        services as integration,
    )
    from custom_components.elke27.arming import ZoneBypassFailedError, area_is_armed
    from custom_components.elke27.const import DOMAIN
    from custom_components.elke27.services import EVENT_ARM_AUTOMATIC_FAILED
    from homeassistant.components.alarm_control_panel import AlarmControlPanelState
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
    from homeassistant.helpers import entity_registry as er
    from tests.conftest import settle_panel, setup_entry

    # What the panel client's writes return with return_result=True
    # (elke27 0.3.14 and later).
    _WRITE_OK = CommandResult(route="test", status_refresh_ok=True)


# Entities for the service call running in the current task. A context variable
# rather than per-call patches: overlapping calls would restore the patches out
# of order and leave them installed for later tests.
_ENTITIES: contextvars.ContextVar[dict[str, tuple[Any, Any]]] = contextvars.ContextVar(
    "_ENTITIES"
)


def _render_error_message(err: HomeAssistantError) -> str:
    """Return the catalog text of a translated service error, placeholders filled."""
    catalog = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "custom_components/elke27/strings.json"
        ).read_text(encoding="utf-8")
    )
    key = err.translation_key or ""
    return catalog["exceptions"][key]["message"].format(
        **(err.translation_placeholders or {})
    )


def _render_arm_issue(notify_mock: Any) -> tuple[str, dict[str, Any], str]:
    """Return issue id parts and the rendered Repairs description."""
    kwargs = notify_mock.call_args.kwargs
    key = kwargs["translation_key"]
    placeholders = dict(kwargs["translation_placeholders"])
    catalog = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "custom_components/elke27/strings.json"
        ).read_text(encoding="utf-8")
    )
    text = catalog["issues"][key]["description"].format(**placeholders)
    return key, kwargs, text


def _assert_issue_matches_error(notify_mock: Any, err: HomeAssistantError) -> None:
    """Assert the Repairs issue uses the raised error's key and placeholders."""
    kwargs = notify_mock.call_args.kwargs
    assert kwargs["translation_key"] == err.translation_key
    assert kwargs["translation_placeholders"] == err.translation_placeholders


def _patch_entity_lookup(test: unittest.TestCase) -> None:
    """Patch the entity lookups for the whole test, reading _ENTITIES."""
    for name, mock in (
        (
            "_entity_ids_from_service_call",
            MagicMock(side_effect=lambda *_args: sorted(_ENTITIES.get())),
        ),
        (
            "_entity_runtime_data",
            MagicMock(
                side_effect=lambda _hass, entity_id, _platform: (
                    *_ENTITIES.get()[entity_id],
                    "test-entry-id",
                )
            ),
        ),
    ):
        patcher = patch.object(integration, name, mock)
        patcher.start()
        test.addCleanup(patcher.stop)


@contextlib.contextmanager
def _fast_arm_status_poll() -> Any:
    """Shorten arm-status polling in tests."""
    with (
        patch.object(elke27_hub, "ARM_STATUS_POLL_INTERVAL", 0.01),
        patch.object(elke27_hub, "ARM_STATUS_POLL_TIMEOUT", 0.05),
    ):
        yield


def _area_status_client(
    snapshot: Any,
    *,
    arm_state: Any = "DISARMED",
    area_status_extra: Any = None,
) -> Any:
    """Build a mock elke27 client driven by area_get_status replies."""

    def _status_payload() -> dict[str, Any]:
        state = arm_state() if callable(arm_state) else arm_state
        payload: dict[str, Any] = {"area_id": 1, "arm_state": state}
        if area_status_extra is not None:
            extra = (
                area_status_extra()
                if callable(area_status_extra)
                else area_status_extra
            )
            if isinstance(extra, dict):
                payload.update(extra)
        return payload

    client = MagicMock()

    async def _execute(command_key: str, **_params: Any) -> Any:
        if command_key == "area_get_status":
            payload = _status_payload()
        elif command_key == "zone_get_all_zones_status":
            payload = {"status": "99"}
        else:
            payload = {}
        return MagicMock(ok=True, data=payload, error=None)

    client.async_execute = AsyncMock(side_effect=_execute)
    if callable(snapshot):
        client.get_snapshot = MagicMock(side_effect=snapshot)
    else:
        client.get_snapshot = MagicMock(return_value=snapshot)
    client.async_arm_area = AsyncMock(return_value=_WRITE_OK)
    client.async_disarm_area = AsyncMock(return_value=_WRITE_OK)
    client.async_disconnect = AsyncMock(return_value=None)
    return client


def _runtime_for_hub(hub: Any) -> Any:
    runtime = MagicMock()
    runtime.coordinator = hub
    return runtime


class _ServiceHost:
    """Inject the Home Assistant fixture into a unittest-style test class."""

    hass: HomeAssistant
    failures: list[Any]

    @pytest.fixture(autouse=True)
    def _inject_hass(self, hass: HomeAssistant) -> None:
        """Store the Home Assistant fixture and capture automatic-arm failures."""
        self.hass = hass
        self.failures = async_capture_events(hass, EVENT_ARM_AUTOMATIC_FAILED)


async def _public_call(
    hass: HomeAssistant,
    service: str,
    data: dict[str, Any],
    entities: dict[str, tuple[Any, Any]],
) -> None:
    """Register the integration's actions on Home Assistant and call one."""
    await elke27_component.async_setup(hass, {})
    if hass.config_entries.async_get_entry("test-entry-id") is None:
        MockConfigEntry(domain=DOMAIN, entry_id="test-entry-id").add_to_hass(hass)
    await hass.services.async_call(
        DOMAIN, service, {"entity_id": sorted(entities), **data}, blocking=True
    )


def _zone_bypass_snapshot(*zone_ids: int) -> Any:
    zones = {
        zone_id: ZoneState(
            zone_id=zone_id,
            name=f"Zone {zone_id}",
            area_id=1,
            open=False,
            bypassed=False,
        )
        for zone_id in zone_ids
    }
    return _snapshot(zones=zones)


def _runtime(*, acknowledged: bool = True) -> Any:
    runtime = MagicMock()
    hub = runtime.coordinator
    hub.async_set_zone_bypass = AsyncMock(return_value=acknowledged)
    hub.async_rollback_bypasses = AsyncMock(return_value=([], []))
    hub.get_snapshot = MagicMock(return_value=_zone_bypass_snapshot(3))
    hub.area_arm_lock = MagicMock(return_value=contextlib.nullcontext())
    return runtime


def _entry(
    unique_id: str,
    *,
    config_entry_id: str = "config-entry-1",
    name: str | None = None,
) -> Any:
    entry = MagicMock()
    entry.unique_id = unique_id
    entry.config_entry_id = config_entry_id
    entry.name = name
    entry.original_name = name
    return entry


def _entity_registry(
    entities: dict[str, tuple[Any, Any]],
) -> Any:
    registry = MagicMock()

    def _get(entity_id: str) -> Any:
        pair = entities.get(entity_id)
        return pair[0] if pair is not None else None

    registry.async_get = _get
    return registry


def _armed_after_first_call(before: Any) -> Any:
    """Area 1 armed away with zones 1 and 2 bypassed."""
    return dataclasses.replace(
        before,
        areas=MappingProxyType(
            {
                **before.areas,
                1: dataclasses.replace(before.areas[1], arm_mode=ArmMode.ARMED_AWAY),
            }
        ),
        zones=MappingProxyType(
            {
                **before.zones,
                1: dataclasses.replace(before.zones[1], bypassed=True),
                2: dataclasses.replace(before.zones[2], bypassed=True),
            }
        ),
    )


def _alarm_runtime(snapshot: Any) -> Any:
    hub = _hub()
    hub.async_set_zone_bypass = AsyncMock(return_value=True)
    hub.async_arm_area = AsyncMock(return_value=True)
    hub.async_disarm_area = AsyncMock(return_value=True)
    runtime = MagicMock()
    runtime.coordinator = hub
    # The live client snapshot is what arm automatic reads inside the lock; the
    # coordinator copy is deliberately stale here to prove it is not used.
    hub.get_snapshot = MagicMock(return_value=snapshot)

    async def _arm_reply(_area_id: int, **_kwargs: Any) -> tuple[Any, bool | None]:
        snap = hub.get_snapshot()
        if snap is None:
            return None, None
        return snap, area_is_armed(snap, _area_id)

    async def _refresh(_area_id: int) -> tuple[Any, bool | None]:
        return await _arm_reply(_area_id)

    hub.async_refresh_area_state = AsyncMock(side_effect=_refresh)

    async def _poll(area_id: int, *, gate: Any = None) -> tuple[Any, bool]:
        if gate is not None:
            await gate()
        snap, armed = await _arm_reply(area_id)
        return snap, armed is True

    hub.async_poll_until_area_armed = AsyncMock(side_effect=_poll)
    hub.async_refresh_area_arm_status = AsyncMock(side_effect=_arm_reply)
    return runtime


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class ZoneBypassServiceTest(_ServiceHost, unittest.IsolatedAsyncioTestCase):
    """Test the elke27.zone_bypass action."""

    def setUp(self) -> None:
        """Route entity lookups to the entities of the running call."""
        _patch_entity_lookup(self)

    async def _run(
        self, data: dict[str, Any], entities: dict[str, tuple[Any, Any]]
    ) -> None:
        _ENTITIES.set(entities)
        await _public_call(self.hass, "zone_bypass", data, entities)

    async def test_unacknowledged_bypass_raises(self) -> None:
        """No client (not acknowledged) is reported as an error."""
        entities = {
            "binary_sensor.front": (
                _entry("aa:bb:cc:dd:ee:ff:3"),
                _runtime(acknowledged=False),
            )
        }
        with pytest.raises(HomeAssistantError) as ctx:
            await self._run({"code": "1234", "bypass": True}, entities)
        assert ctx.value.translation_key == "zone_bypass_not_acknowledged"

    async def test_no_target_raises(self) -> None:
        """A call without targets is rejected."""
        with pytest.raises(ServiceValidationError, match="no_zone_target"):
            await self._run({"code": "1234", "bypass": True}, {})

    def test_schema_requires_code(self) -> None:
        """The code is required."""
        with pytest.raises(integration.probatio.Invalid):
            integration.SERVICE_ZONE_BYPASS_SCHEMA({"entity_id": ["binary_sensor.x"]})

    def test_schema_rejects_all_zero_code(self) -> None:
        """An all-zero code is refused by the schema (400), never sent (#90)."""
        for code in ("0", "0000"):
            with pytest.raises(integration.probatio.Invalid):
                integration.SERVICE_ZONE_BYPASS_SCHEMA(
                    {"entity_id": ["binary_sensor.x"], "code": code}
                )

    def test_schema_rejects_non_ascii_and_huge_zero_codes(self) -> None:
        """Non-ASCII digits and a 5,000-zero code are refused cleanly (#94 review)."""
        for code in ["\u00b2", "\uff11\uff12\uff13\uff14", "0" * 5000]:
            with pytest.raises(integration.probatio.Invalid):
                integration.SERVICE_ZONE_BYPASS_SCHEMA(
                    {"entity_id": ["binary_sensor.x"], "code": code}
                )

    def test_schema_rejects_non_numeric_code(self) -> None:
        """The code must be numeric."""
        with pytest.raises(integration.probatio.Invalid):
            integration.SERVICE_ZONE_BYPASS_SCHEMA(
                {"entity_id": ["binary_sensor.x"], "code": "12ab"}
            )


_TIMED_OUT = "timed out"
BACK_DOOR_ZONE_ID = 2


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class AlarmArmAutomaticServiceTest(_ServiceHost, unittest.IsolatedAsyncioTestCase):
    """Test the elke27.alarm_arm_automatic action."""

    def setUp(self) -> None:
        """Route entity lookups to the entities of the running call."""
        _patch_entity_lookup(self)

    async def _run(
        self,
        hass: Any,
        data: dict[str, Any],
        entities: dict[str, tuple[Any, Any]],
    ) -> None:
        _ENTITIES.set(entities)
        await _public_call(hass, "alarm_arm_automatic", data, entities)

    async def test_partial_bypass_failure_names_bypassed_zones(self) -> None:
        """Zone A bypasses, zone B fails: no arm, A is rolled back once."""
        hass = self.hass
        runtime = _alarm_runtime(_two_area_snapshot())
        panel_reason = "not authorized (error 11008)"

        async def _bypass(zone_id: int, **kwargs: Any) -> bool:
            if zone_id == BACK_DOOR_ZONE_ID and kwargs["bypassed"]:
                raise HomeAssistantError(panel_reason)
            return True

        runtime.coordinator.async_set_zone_bypass = AsyncMock(side_effect=_bypass)
        entities = {
            "alarm_control_panel.house": (
                _entry("aa:bb:cc:dd:ee:ff:1", config_entry_id="entry-abc"),
                runtime,
            )
        }
        with (
            patch.object(
                integration, "notify_arm_automatic_failure"
            ) as create_notification,
            pytest.raises(HomeAssistantError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert (
            ctx.value.translation_key
            == "arm_automatic_not_armed_zone_rolled_back_named_one"
        )
        ph = ctx.value.translation_placeholders or {}
        assert ph.get("zone") == "Back Door (2)"
        assert "Front Door (1)" in (ph.get("restored_zones") or "")
        assert isinstance(ctx.value.__cause__, ZoneBypassFailedError)
        # No retry of the refusal; zone 1 is un-bypassed exactly once.
        assert runtime.coordinator.async_set_zone_bypass.await_args_list == [
            unittest.mock.call(1, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=True, pin="1234"),
            unittest.mock.call(1, bypassed=False, pin="1234"),
        ]
        runtime.coordinator.async_arm_area.assert_not_called()
        create_notification.assert_not_called()
        message = _render_error_message(ctx.value)
        assert "House (area 1) wasn't armed" in message
        assert "Back Door (2) couldn't be bypassed" in message
        assert "Front Door (1) was restored" in message
        assert ".." not in message
        assert "until the area is disarmed" not in message
        assert "1234" not in message
        assert [(event.event_type, event.data) for event in self.failures] == [
            (
                integration.EVENT_ARM_AUTOMATIC_FAILED,
                {
                    "entity_id": "alarm_control_panel.house",
                    "area_id": 1,
                    "stage": "bypass",
                    "outcome": "not_armed",
                    "zone_id": 2,
                    "reason": panel_reason,
                    "bypassed_zone_ids": [1],
                    "rolled_back_zone_ids": [1],
                    "still_bypassed_zone_ids": [],
                },
            )
        ]

    async def test_first_bypass_failure_reports_no_bypassed_zones(self) -> None:
        """A failure on the first zone reports an empty bypassed list."""
        hass = self.hass
        runtime = _alarm_runtime(_two_area_snapshot())
        runtime.coordinator.async_set_zone_bypass = AsyncMock(return_value=False)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure"),
            pytest.raises(HomeAssistantError),
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        runtime.coordinator.async_set_zone_bypass.assert_awaited_once()
        runtime.coordinator.async_arm_area.assert_not_called()
        data = self.failures[-1].data
        assert data["zone_id"] == 1
        assert data["bypassed_zone_ids"] == []

    async def test_timeout_after_apply_writes_the_failing_zone_back_too(self) -> None:
        """Zone B times out after the panel applied it: B is rolled back with A."""
        hass = self.hass
        runtime = _alarm_runtime(_two_area_snapshot())

        async def _bypass(zone_id: int, **kwargs: Any) -> bool:
            if zone_id == BACK_DOOR_ZONE_ID and kwargs["bypassed"]:
                raise HomeAssistantError(_TIMED_OUT) from Elke27TimeoutError("quiet")
            return True

        runtime.coordinator.async_set_zone_bypass = AsyncMock(side_effect=_bypass)
        entities = {
            "alarm_control_panel.house": (
                _entry("aa:bb:cc:dd:ee:ff:1", config_entry_id="entry-abc"),
                runtime,
            )
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure"),
            pytest.raises(HomeAssistantError),
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert runtime.coordinator.async_set_zone_bypass.await_args_list == [
            unittest.mock.call(1, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=False, pin="1234"),
            unittest.mock.call(1, bypassed=False, pin="1234"),
        ]
        data = self.failures[-1].data
        assert data["rolled_back_zone_ids"] == [2, 1]
        assert data["still_bypassed_zone_ids"] == []
        runtime.coordinator.async_arm_area.assert_not_called()

    async def test_first_zone_timeout_after_apply_is_written_back(self) -> None:
        """A timeout on the first zone leaves nothing behind: that zone is undone."""
        hass = self.hass
        runtime = _alarm_runtime(_two_area_snapshot())

        async def _bypass(zone_id: int, **kwargs: Any) -> bool:
            if zone_id == 1 and kwargs["bypassed"]:
                raise HomeAssistantError(_TIMED_OUT) from Elke27TimeoutError("quiet")
            return True

        runtime.coordinator.async_set_zone_bypass = AsyncMock(side_effect=_bypass)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure"),
            pytest.raises(HomeAssistantError),
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert runtime.coordinator.async_set_zone_bypass.await_args_list == [
            unittest.mock.call(1, bypassed=True, pin="1234"),
            unittest.mock.call(1, bypassed=False, pin="1234"),
        ]
        data = self.failures[-1].data
        assert data["rolled_back_zone_ids"] == [1]

    async def test_area_one_arms_area_two_fails(self) -> None:
        """Areas are independent: area 1 stays armed, area 2's failure is reported."""
        hass = self.hass
        snapshot = _two_area_snapshot()
        house = _alarm_runtime(snapshot)
        garage = _alarm_runtime(snapshot)
        arm_reason = "Panel rejected the request: area not ready (error 11015)."
        garage.coordinator.async_arm_area = AsyncMock(
            side_effect=HomeAssistantError(arm_reason)
        )
        entities = {
            "alarm_control_panel.a_house": (
                _entry("aa:bb:cc:dd:ee:ff:1", config_entry_id="entry-abc"),
                house,
            ),
            "alarm_control_panel.b_garage": (
                _entry("aa:bb:cc:dd:ee:ff:2", config_entry_id="entry-abc"),
                garage,
            ),
        }
        with (
            patch.object(
                integration, "notify_arm_automatic_failure"
            ) as create_notification,
            pytest.raises(HomeAssistantError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert (
            ctx.value.translation_key
            == "arm_automatic_not_armed_refused_rolled_back_named_one"
        )
        assert "11015" not in str(ctx.value)
        house.coordinator.async_arm_area.assert_awaited_once()
        # Tried once, not retried.
        garage.coordinator.async_arm_area.assert_awaited_once()
        create_notification.assert_not_called()
        message = _render_error_message(ctx.value)
        assert "Garage (area 2)" in message or "Area 2" in message
        assert "1234" not in message
        assert [(event.event_type, event.data) for event in self.failures] == [
            (
                integration.EVENT_ARM_AUTOMATIC_FAILED,
                {
                    "entity_id": "alarm_control_panel.b_garage",
                    "area_id": 2,
                    "stage": "arm",
                    "outcome": "not_armed",
                    "zone_id": None,
                    "reason": arm_reason,
                    "bypassed_zone_ids": [4],
                    "rolled_back_zone_ids": [4],
                    "still_bypassed_zone_ids": [],
                },
            )
        ]

    async def test_failure_in_first_area_does_not_stop_later_areas(self) -> None:
        """A failed first area is reported; later areas are still armed."""
        hass = self.hass
        snapshot = _two_area_snapshot()
        house = _alarm_runtime(snapshot)
        garage = _alarm_runtime(snapshot)
        house.coordinator.async_arm_area = AsyncMock(
            side_effect=HomeAssistantError("busy")
        )
        garage.coordinator.async_arm_area = AsyncMock(
            side_effect=HomeAssistantError("nope")
        )
        entities = {
            "alarm_control_panel.a_house": (_entry("aa:bb:cc:dd:ee:ff:1"), house),
            "alarm_control_panel.b_garage": (_entry("aa:bb:cc:dd:ee:ff:2"), garage),
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure") as notes,
            patch.object(
                integration.er,
                "async_get",
                return_value=_entity_registry(entities),
            ),
            pytest.raises(HomeAssistantError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert ctx.value.translation_key == "arm_automatic_multi_failed"
        first_failure = ctx.value.__cause__
        assert isinstance(first_failure, HomeAssistantError)
        assert "House" in (first_failure.translation_placeholders or {}).values()
        assert str(first_failure.__cause__) == "busy"
        ph = ctx.value.translation_placeholders or {}
        assert ph.get("failed_count") == "2"
        assert ph.get("total_count") == "2"
        names = ph.get("failed_area_names", "")
        assert "House" in names
        assert "Garage" in names
        catalog_keys = set(
            json.loads((_COMPONENT / "strings.json").read_text(encoding="utf-8"))[
                "exceptions"
            ]
        )
        for key in catalog_keys:
            assert key not in names
        assert "alarm_control_panel" not in names
        notes.assert_not_called()
        assert len(self.failures) == len(_two_area_snapshot().areas)

    def _rejected(self) -> Any:
        return integration.code_rejected_error(Elke27PanelError(11008, "denied"))

    async def test_every_area_rejected_raises_code_rejected(self) -> None:
        """The same rejected code in every area is raised as code_rejected."""
        hass = self.hass
        snapshot = _two_area_snapshot()
        house = _alarm_runtime(snapshot)
        garage = _alarm_runtime(snapshot)
        house.coordinator.async_arm_area = AsyncMock(side_effect=self._rejected())
        garage.coordinator.async_arm_area = AsyncMock(side_effect=self._rejected())
        entities = {
            "alarm_control_panel.a_house": (_entry("aa:bb:cc:dd:ee:ff:1"), house),
            "alarm_control_panel.b_garage": (_entry("aa:bb:cc:dd:ee:ff:2"), garage),
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure"),
            pytest.raises(ServiceValidationError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert ctx.value.translation_key == "code_rejected"
        assert len(self.failures) == len(_two_area_snapshot().areas)

    async def test_mixed_area_failures_raise_combined_error(self) -> None:
        """A rejected code in one area and another failure give the combined error."""
        hass = self.hass
        snapshot = _two_area_snapshot()
        house = _alarm_runtime(snapshot)
        garage = _alarm_runtime(snapshot)
        house.coordinator.async_arm_area = AsyncMock(side_effect=self._rejected())
        garage.coordinator.async_arm_area = AsyncMock(
            side_effect=HomeAssistantError("nope")
        )
        entities = {
            "alarm_control_panel.a_house": (_entry("aa:bb:cc:dd:ee:ff:1"), house),
            "alarm_control_panel.b_garage": (_entry("aa:bb:cc:dd:ee:ff:2"), garage),
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure") as notes,
            patch.object(
                integration.er,
                "async_get",
                return_value=_entity_registry(entities),
            ),
            pytest.raises(HomeAssistantError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert type(ctx.value) is HomeAssistantError
        assert ctx.value.translation_key == "arm_automatic_multi_failed"
        ph = ctx.value.translation_placeholders or {}
        assert ph.get("failed_count") == "2"
        names = ph.get("failed_area_names", "")
        assert "House" in names
        assert "Garage" in names
        assert "code_rejected" not in names
        notes.assert_not_called()

    async def test_multi_failure_unnamed_areas_use_translated_labels(self) -> None:
        """Unnamed areas in the multi-failure summary use the catalog, not Python."""
        hass = self.hass
        hass.config.language = "en"
        snapshot = _snapshot(
            areas={
                1: AreaState(area_id=1, name="", ready=False),
                2: AreaState(area_id=2, name="", ready=True),
            },
            zones=_two_area_snapshot().zones,
        )
        house = _alarm_runtime(snapshot)
        garage = _alarm_runtime(snapshot)
        house.coordinator.async_arm_area = AsyncMock(
            side_effect=HomeAssistantError("busy")
        )
        garage.coordinator.async_arm_area = AsyncMock(
            side_effect=HomeAssistantError("nope")
        )
        entities = {
            "alarm_control_panel.a_house": (_entry("aa:bb:cc:dd:ee:ff:1"), house),
            "alarm_control_panel.b_garage": (_entry("aa:bb:cc:dd:ee:ff:2"), garage),
        }
        localize = (
            "component.elke27.exceptions."
            "arm_automatic_multi_failed_area_unnamed.message"
        )

        async def _translations(*_args: Any, **_kwargs: Any) -> dict[str, str]:
            return {localize: "Sector {area_number}"}

        with (
            patch.object(
                arm_automatic_errors.translation,
                "async_get_translations",
                _translations,
            ),
            patch.object(integration, "notify_arm_automatic_failure"),
            patch.object(
                integration.er,
                "async_get",
                return_value=_entity_registry(entities),
            ),
            pytest.raises(HomeAssistantError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        names = (ctx.value.translation_placeholders or {}).get("failed_area_names", "")
        assert names == "Sector 1, Sector 2"

    async def test_multi_failure_uses_registry_name_for_unnamed_snapshot_area(
        self,
    ) -> None:
        """Unnamed snapshot areas use the entity registry name in the summary."""
        hass = self.hass
        hass.config.language = "en"
        snapshot = _snapshot(
            areas={
                1: AreaState(area_id=1, name="", ready=False),
                2: AreaState(area_id=2, name="", ready=True),
            },
            zones=_two_area_snapshot().zones,
        )
        house = _alarm_runtime(snapshot)
        garage = _alarm_runtime(snapshot)
        house.coordinator.async_arm_area = AsyncMock(
            side_effect=HomeAssistantError("busy")
        )
        garage.coordinator.async_arm_area = AsyncMock(
            side_effect=HomeAssistantError("nope")
        )
        entities = {
            "alarm_control_panel.a_house": (
                _entry("aa:bb:cc:dd:ee:ff:1", name="Wing North"),
                house,
            ),
            "alarm_control_panel.b_garage": (
                _entry("aa:bb:cc:dd:ee:ff:2", name="Wing South"),
                garage,
            ),
        }
        localize = (
            "component.elke27.exceptions."
            "arm_automatic_multi_failed_area_unnamed.message"
        )

        async def _translations(*_args: Any, **_kwargs: Any) -> dict[str, str]:
            return {localize: "Area {area_number}"}

        with (
            patch.object(
                arm_automatic_errors.translation,
                "async_get_translations",
                _translations,
            ),
            patch.object(integration, "notify_arm_automatic_failure"),
            patch.object(
                integration.er,
                "async_get",
                return_value=_entity_registry(entities),
            ),
            pytest.raises(HomeAssistantError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        names = (ctx.value.translation_placeholders or {}).get("failed_area_names", "")
        assert names == "Wing North, Wing South"
        assert "Area 1" not in names
        assert "Area 2" not in names

    def _refusal(self, panel_code: int) -> Any:
        return integration.code_rejected_error(Elke27PanelError(panel_code, "no"))

    async def _run_two_areas(
        self, hass: Any, house_code: int, garage_code: int
    ) -> tuple[Any, Any, Any]:
        snapshot = _two_area_snapshot()
        house = _alarm_runtime(snapshot)
        garage = _alarm_runtime(snapshot)
        house.coordinator.async_arm_area = AsyncMock(
            side_effect=self._refusal(house_code)
        )
        garage.coordinator.async_arm_area = AsyncMock(
            side_effect=self._refusal(garage_code)
        )
        entities = {
            "alarm_control_panel.a_house": (_entry("aa:bb:cc:dd:ee:ff:1"), house),
            "alarm_control_panel.b_garage": (_entry("aa:bb:cc:dd:ee:ff:2"), garage),
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure"),
            pytest.raises(HomeAssistantError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        return ctx.value, house, garage

    async def test_same_user_refusal_in_every_area_is_raised_as_is(self) -> None:
        """Not ready in every area raises the single not_ready error."""
        hass = self.hass
        err, _house, _garage = await self._run_two_areas(hass, 11015, 11015)
        assert isinstance(err, ServiceValidationError)
        assert err.translation_key == "not_ready"
        assert len(self.failures) == len(_two_area_snapshot().areas)
        for event in self.failures:
            data = event.data
            assert data["outcome"] == "not_armed"
            assert data["still_bypassed_zone_ids"] == []

    async def test_rollback_partial_failure_names_still_bypassed(self) -> None:
        """An un-bypass that fails is named, with how to clear it, and not retried."""
        hass = self.hass
        runtime = _alarm_runtime(_two_area_snapshot())
        runtime.coordinator.async_arm_area = AsyncMock(
            side_effect=HomeAssistantError("area not ready (error 11015).")
        )

        async def _bypass(zone_id: int, **kwargs: Any) -> bool:
            if zone_id == BACK_DOOR_ZONE_ID and not kwargs["bypassed"]:
                refusal = "not authorized (error 11008)"
                raise HomeAssistantError(refusal)
            return True

        runtime.coordinator.async_set_zone_bypass = AsyncMock(side_effect=_bypass)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(
                integration, "notify_arm_automatic_failure"
            ) as create_notification,
            pytest.raises(HomeAssistantError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert runtime.coordinator.async_set_zone_bypass.await_args_list == [
            unittest.mock.call(1, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=False, pin="1234"),
            unittest.mock.call(1, bypassed=False, pin="1234"),
        ]
        runtime.coordinator.async_arm_area.assert_awaited_once()
        assert (
            ctx.value.translation_key
            == "arm_automatic_not_armed_refused_partial_rollback_named_one_one"
        )
        ph = ctx.value.translation_placeholders or {}
        assert "2" in (ph.get("still_bypassed_zones") or "")
        assert "Front Door (1)" in (ph.get("restored_zones") or "")
        _key, _kwargs, note_text = _render_arm_issue(create_notification)
        _assert_issue_matches_error(create_notification, ctx.value)
        assert "Back Door (2)" in note_text
        assert "still bypassed" in note_text
        assert "Front Door (1)" in note_text
        assert "was restored" in note_text
        assert ".." not in note_text
        assert "1234" not in note_text
        data = self.failures[-1].data
        assert data["stage"] == "arm"
        assert data["bypassed_zone_ids"] == [1, 2]
        assert data["rolled_back_zone_ids"] == [1]
        assert data["still_bypassed_zone_ids"] == [2]

    async def test_arm_failure_rolls_back_each_zone_once(self) -> None:
        """Arm refused after bypasses: every bypass is undone once, in reverse."""
        hass = self.hass
        runtime = _alarm_runtime(_two_area_snapshot())
        runtime.coordinator.async_arm_area = AsyncMock(
            side_effect=HomeAssistantError("area not ready (error 11015)")
        )
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure"),
            pytest.raises(HomeAssistantError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert runtime.coordinator.async_set_zone_bypass.await_args_list == [
            unittest.mock.call(1, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=False, pin="1234"),
            unittest.mock.call(1, bypassed=False, pin="1234"),
        ]
        runtime.coordinator.async_arm_area.assert_awaited_once()
        assert (
            ctx.value.translation_key
            == "arm_automatic_not_armed_refused_rolled_back_named_other"
        )
        ph = ctx.value.translation_placeholders or {}
        assert "2" in (ph.get("restored_zones") or "")
        assert "1" in (ph.get("restored_zones") or "")
        assert ph.get("area_name") == "House"
        assert ph.get("area_number") == "1"
        data = self.failures[-1].data
        assert data["rolled_back_zone_ids"] == [2, 1]
        assert data["still_bypassed_zone_ids"] == []

    async def test_arm_not_sent_is_a_failure_with_rollback(self) -> None:
        """async_arm_area returning False is reported as a failure and rolled back."""
        hass = self.hass
        runtime = _alarm_runtime(_two_area_snapshot())
        runtime.coordinator.async_arm_area = AsyncMock(return_value=False)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure") as note,
            pytest.raises(HomeAssistantError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert (
            ctx.value.translation_key
            == "arm_automatic_not_armed_disconnected_rolled_back_named_other"
        )
        ph = ctx.value.translation_placeholders or {}
        assert "2" in (ph.get("restored_zones") or "")
        assert "1" in (ph.get("restored_zones") or "")
        assert runtime.coordinator.async_set_zone_bypass.await_args_list[2:] == [
            unittest.mock.call(2, bypassed=False, pin="1234"),
            unittest.mock.call(1, bypassed=False, pin="1234"),
        ]
        runtime.coordinator.async_arm_area.assert_awaited_once()
        note.assert_not_called()
        data = self.failures[-1].data
        assert data["stage"] == "arm"
        assert data["outcome"] == "not_armed"
        assert data["rolled_back_zone_ids"] == [2, 1]

    async def test_arm_not_sent_lists_still_bypassed_zones(self) -> None:
        """Disconnect after bypass leaves still-bypassed zones in the service error."""
        hass = self.hass
        snapshot = _two_area_snapshot()
        runtime = _alarm_runtime(snapshot)
        zone = snapshot.zones[2]
        runtime.coordinator.async_arm_area = AsyncMock(return_value=False)
        runtime.coordinator.async_rollback_bypasses = AsyncMock(
            return_value=([], [zone])
        )
        entities = {
            "alarm_control_panel.house": (
                _entry("aa:bb:cc:dd:ee:ff:1", name="House"),
                runtime,
            )
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure"),
            pytest.raises(HomeAssistantError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert (
            ctx.value.translation_key
            == "arm_automatic_not_armed_disconnected_still_bypassed_named_one"
        )
        ph = ctx.value.translation_placeholders or {}
        assert "2" in (ph.get("still_bypassed_zones") or "")
        assert "restored_zones" not in ph

    async def test_pin_required_lists_still_bypassed_zones(self) -> None:
        """PIN required after bypass keeps still-bypassed zones in the service error."""
        hass = self.hass
        snapshot = _two_area_snapshot()
        runtime = _alarm_runtime(snapshot)
        zone = snapshot.zones[2]
        runtime.coordinator.async_arm_area = AsyncMock(
            side_effect=Elke27PinRequiredError("PIN required to arm areas.")
        )
        runtime.coordinator.async_rollback_bypasses = AsyncMock(
            return_value=([], [zone])
        )
        entities = {
            "alarm_control_panel.house": (
                _entry("aa:bb:cc:dd:ee:ff:1", name="House"),
                runtime,
            )
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure"),
            pytest.raises(ServiceValidationError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert (
            ctx.value.translation_key
            == "arm_automatic_not_armed_pin_required_still_bypassed_named_one"
        )
        ph = ctx.value.translation_placeholders or {}
        assert "2" in (ph.get("still_bypassed_zones") or "")

    async def test_arm_timeout_is_uncertain_and_not_rolled_back(self) -> None:
        """A transport timeout on arm leaves the bypasses and reports unknown."""
        hass = self.hass
        runtime = _alarm_runtime(_two_area_snapshot())
        timeout = HomeAssistantError("Timed out waiting for the panel")
        timeout.__cause__ = Elke27TimeoutError("timeout")
        runtime.coordinator.async_arm_area = AsyncMock(side_effect=timeout)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure") as note,
            pytest.raises(HomeAssistantError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        # Only the two bypasses: no un-bypass, no retry of the arm.
        assert runtime.coordinator.async_set_zone_bypass.await_args_list == [
            unittest.mock.call(1, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=True, pin="1234"),
        ]
        runtime.coordinator.async_arm_area.assert_awaited_once()
        assert (
            ctx.value.translation_key
            == "arm_automatic_uncertain_with_bypasses_named_other"
        )
        ph = ctx.value.translation_placeholders or {}
        assert "1" in (ph.get("still_bypassed_zones") or "")
        assert "2" in (ph.get("still_bypassed_zones") or "")
        _key, _kwargs, note_text = _render_arm_issue(note)
        _assert_issue_matches_error(note, ctx.value)
        assert "may or may not be armed" in note_text
        assert "1234" not in note_text
        data = self.failures[-1].data
        assert data["stage"] == "arm_uncertain"
        assert data["outcome"] == "unknown"
        assert data["bypassed_zone_ids"] == [1, 2]
        assert data["rolled_back_zone_ids"] == []
        assert data["still_bypassed_zone_ids"] == [1, 2]

    async def test_arm_panel_refusal_is_rolled_back(self) -> None:
        """A panel refusal (Elke27PanelError cause) on arm rolls the bypasses back."""
        hass = self.hass
        runtime = _alarm_runtime(_two_area_snapshot())
        refusal = HomeAssistantError("area not ready (error 11015)")
        refusal.__cause__ = Elke27PanelError(11015, "area not ready")
        runtime.coordinator.async_arm_area = AsyncMock(side_effect=refusal)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure"),
            pytest.raises(HomeAssistantError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert isinstance(ctx.value, ServiceValidationError)
        assert ctx.value.translation_key == "not_ready"
        data = self.failures[-1].data
        assert data["stage"] == "arm"
        assert data["outcome"] == "not_armed"
        assert data["rolled_back_zone_ids"] == [2, 1]
        assert data["still_bypassed_zone_ids"] == []

    async def test_concurrent_calls_on_same_area_run_one_after_another(
        self,
    ) -> None:
        """A queued second call waits, then sees the first call's live state."""
        hass = self.hass
        before = _two_area_snapshot()
        live = {"snapshot": before}
        runtime = _alarm_runtime(before)
        runtime.coordinator.get_snapshot = MagicMock(
            side_effect=lambda: live["snapshot"]
        )
        order: list[str] = []
        first_arm_started = asyncio.Event()
        release_first_arm = asyncio.Event()

        async def _bypass(zone_id: int, **kwargs: Any) -> bool:
            order.append(f"bypass{zone_id}:{kwargs['bypassed']}")
            return True

        async def _arm(*_args: Any, **_kwargs: Any) -> bool:
            order.append("arm")
            first_arm_started.set()
            await release_first_arm.wait()
            # The panel is now armed with zones 1 and 2 bypassed.
            live["snapshot"] = _armed_after_first_call(before)
            return True

        runtime.coordinator.async_set_zone_bypass = AsyncMock(side_effect=_bypass)
        runtime.coordinator.async_arm_area = AsyncMock(side_effect=_arm)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with patch.object(integration, "notify_arm_automatic_failure"):
            first = asyncio.create_task(
                self._run(hass, {"mode": "away", "code": "1234"}, entities)
            )
            await first_arm_started.wait()
            second = asyncio.create_task(
                self._run(hass, {"mode": "away", "code": "1234"}, entities)
            )
            for _ in range(5):
                await asyncio.sleep(0)
            # The second call waits on the area lock: nothing new has run.
            assert order == ["bypass1:True", "bypass2:True", "arm"]
            release_first_arm.set()
            await asyncio.gather(first, second)
        # The second call saw the area armed: no bypass, arm or rollback.
        assert order == ["bypass1:True", "bypass2:True", "arm"]
        assert self.failures == []

    async def test_concurrent_second_call_skips_during_exit_delay(
        self,
    ) -> None:
        """Queued call skips when the first arm is in exit delay (#43 follow-up)."""
        hass = self.hass
        before = _two_area_snapshot()
        in_exit_delay = {"value": False}

        def _arm_state() -> str:
            return "DISARMED"

        def _exit_delay_fields() -> dict[str, Any]:
            if not in_exit_delay["value"]:
                return {}
            return {
                "arm_cmd_state": "ARMED_AWAY",
                "ee_timer": 45,
                "alarm_zone": "",
            }

        hub = _hub()
        client = _area_status_client(
            before,
            arm_state=_arm_state,
            area_status_extra=_exit_delay_fields,
        )
        order: list[str] = []
        first_arm_started = asyncio.Event()
        release_first_arm = asyncio.Event()

        async def _panel_arm(_area_id: int, **_kwargs: Any) -> CommandResult:
            order.append("arm")
            first_arm_started.set()
            await release_first_arm.wait()
            in_exit_delay["value"] = True
            return _WRITE_OK

        client.async_arm_area = AsyncMock(side_effect=_panel_arm)
        _attach_client(hub, client)
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        runtime = _runtime_for_hub(hub)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            _fast_arm_status_poll(),
            patch.object(integration, "notify_arm_automatic_failure"),
        ):
            first = asyncio.create_task(
                self._run(hass, {"mode": "away", "code": "1234"}, entities)
            )
            await first_arm_started.wait()
            in_exit_delay["value"] = True
            second = asyncio.create_task(
                self._run(hass, {"mode": "away", "code": "1234"}, entities)
            )
            for _ in range(5):
                await asyncio.sleep(0)
            assert order == ["arm"]
            release_first_arm.set()
            await asyncio.gather(first, second)
        assert order == ["arm"]
        assert client.async_arm_area.await_count == 1
        assert hub.async_set_zone_bypass.await_args_list == [
            unittest.mock.call(1, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=True, pin="1234"),
        ]
        assert self.failures == []

    async def test_exit_delay_missing_alarm_zone_still_arms_second_call(
        self,
    ) -> None:
        """Incomplete exit-delay fields do not skip automatic arming."""
        hass = self.hass
        before = _two_area_snapshot()
        hub = _hub()
        client = _area_status_client(
            before,
            arm_state="DISARMED",
            area_status_extra={
                "arm_cmd_state": "ARMED_AWAY",
                "ee_timer": 45,
            },
        )
        _attach_client(hub, client)
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        runtime = _runtime_for_hub(hub)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        lock = hub.area_arm_lock(1)
        await lock.acquire()
        try:
            with (
                _fast_arm_status_poll(),
                patch.object(integration, "notify_arm_automatic_failure"),
            ):
                second = asyncio.create_task(
                    self._run(hass, {"mode": "away", "code": "1234"}, entities)
                )
                for _ in range(5):
                    await asyncio.sleep(0)
                lock.release()
                await second
        finally:
            if lock.locked():
                lock.release()
        client.async_arm_area.assert_awaited_once()

    async def _first_arm_into_exit_delay(
        self, hass: Any, entities: dict[str, Any], in_exit_delay: dict[str, bool]
    ) -> Any:
        """Run one automatic arm and leave the panel reporting exit delay."""
        before = _two_area_snapshot()

        def _exit_delay_fields() -> dict[str, Any]:
            if not in_exit_delay["value"]:
                return {}
            return {
                "arm_cmd_state": "ARMED_AWAY",
                "ee_timer": 45,
                "alarm_zone": "",
            }

        hub = _hub()
        client = _area_status_client(
            before,
            arm_state="DISARMED",
            area_status_extra=_exit_delay_fields,
        )

        async def _panel_arm(_area_id: int, **_kwargs: Any) -> CommandResult:
            in_exit_delay["value"] = True
            return _WRITE_OK

        client.async_arm_area = AsyncMock(side_effect=_panel_arm)
        _attach_client(hub, client)
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        runtime = _runtime_for_hub(hub)
        entities.clear()
        entities["alarm_control_panel.house"] = (
            _entry("aa:bb:cc:dd:ee:ff:1"),
            runtime,
        )
        with patch.object(integration, "notify_arm_automatic_failure"):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        return client

    async def test_second_automatic_call_after_195s_during_exit_delay_skips(
        self,
    ) -> None:
        """Hardware replay: +1.95 s after the first arm, the second call skips."""
        hass = self.hass
        entities: dict[str, Any] = {}
        in_exit_delay = {"value": False}
        client = await self._first_arm_into_exit_delay(hass, entities, in_exit_delay)
        assert in_exit_delay["value"]
        await asyncio.sleep(1.95)
        with patch.object(integration, "notify_arm_automatic_failure"):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert client.async_arm_area.await_count == 1
        assert self.failures == []

    async def test_second_automatic_call_after_200s_during_exit_delay_skips(
        self,
    ) -> None:
        """Hardware replay: +2.0 s after the first arm, the second call skips."""
        hass = self.hass
        entities: dict[str, Any] = {}
        in_exit_delay = {"value": False}
        client = await self._first_arm_into_exit_delay(hass, entities, in_exit_delay)
        assert in_exit_delay["value"]
        await asyncio.sleep(2.0)
        with patch.object(integration, "notify_arm_automatic_failure"):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert client.async_arm_area.await_count == 1

    async def test_disarm_during_exit_delay_clears_entity_and_next_arm_arms(
        self,
    ) -> None:
        """After disarm, a plain DISARMED reply clears ARMING and arming resumes."""
        hass = self.hass
        before = _two_area_snapshot()
        panel = {"exit_delay": True}
        arming = dataclasses.replace(
            before,
            areas=MappingProxyType(
                {
                    **before.areas,
                    1: dataclasses.replace(
                        before.areas[1],
                        arm_mode=ArmMode.DISARMED,
                        arm_cmd_mode=ArmMode.ARMED_AWAY,
                        ee_timer=20,
                        alarm_zone="",
                        delay_state=DelayStateExit(seconds=20),
                    ),
                }
            ),
        )
        disarmed = dataclasses.replace(
            before,
            areas=MappingProxyType(
                {
                    **before.areas,
                    1: dataclasses.replace(
                        before.areas[1],
                        arm_mode=ArmMode.DISARMED,
                        arm_cmd_mode=None,
                        ee_timer=None,
                        alarm_zone=None,
                        delay_state=DelayStateNone(),
                    ),
                }
            ),
        )

        def _exit_delay_fields() -> dict[str, Any]:
            if not panel["exit_delay"]:
                return {}
            return {
                "arm_cmd_state": "ARMED_AWAY",
                "ee_timer": 20,
                "alarm_zone": "",
            }

        def _snapshot() -> Any:
            return arming if panel["exit_delay"] else disarmed

        hub = _hub()
        client = _area_status_client(
            _snapshot,
            arm_state="DISARMED",
            area_status_extra=_exit_delay_fields,
        )
        _attach_client(hub, client)
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        hub.async_disarm_area = AsyncMock(return_value=True)
        runtime = _runtime_for_hub(hub)
        coordinator = runtime.coordinator
        fresh, _ = await hub.async_refresh_area_state(1)
        coordinator.data = fresh
        entity = _area_entity(fresh, hub)
        entity.coordinator = coordinator
        assert entity.alarm_state is AlarmControlPanelState.ARMING

        panel["exit_delay"] = False
        await entity.async_alarm_disarm("1234")
        fresh, _ = await hub.async_refresh_area_state(1)
        coordinator.data = fresh
        assert entity.alarm_state is AlarmControlPanelState.DISARMED

        entities = {
            "alarm_control_panel.house": (
                _entry("aa:bb:cc:dd:ee:ff:1"),
                runtime,
            )
        }
        with patch.object(integration, "notify_arm_automatic_failure"):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert client.async_arm_area.await_count == 1

    async def test_failed_status_read_during_exit_delay_does_not_skip(
        self,
    ) -> None:
        """A failed area_get_status must not skip even if the cache looks arming."""
        hass = self.hass
        before = _two_area_snapshot()
        stale = dataclasses.replace(
            before,
            areas=MappingProxyType(
                {
                    **before.areas,
                    1: AreaState(
                        area_id=1,
                        name="House",
                        arm_mode=ArmMode.DISARMED,
                        arm_cmd_mode=ArmMode.ARMED_AWAY,
                        ee_timer=30,
                        alarm_zone="",
                        delay_state=DelayStateExit(seconds=30),
                    ),
                }
            ),
        )
        hub = _hub()
        client = MagicMock()
        client.get_snapshot = MagicMock(return_value=stale)
        client.async_arm_area = AsyncMock(return_value=_WRITE_OK)

        def _execute(command_key: str, **_params: Any) -> Any:
            if command_key == "area_get_status":
                quiet = TimeoutError("no reply")
                raise quiet
            if command_key == "zone_get_all_zones_status":
                return MagicMock(ok=True, data={"status": "99"}, error=None)
            return MagicMock(ok=True, data={}, error=None)

        client.async_execute = AsyncMock(side_effect=_execute)
        _attach_client(hub, client)
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        runtime = _runtime_for_hub(hub)
        entities = {
            "alarm_control_panel.house": (
                _entry("aa:bb:cc:dd:ee:ff:1"),
                runtime,
            )
        }
        with patch.object(integration, "notify_arm_automatic_failure"):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        client.async_arm_area.assert_awaited_once()

    async def test_concurrent_second_call_no_ops_when_status_refresh_lags(
        self,
    ) -> None:
        """Queued call polls until area_get_status shows armed (#43)."""
        hass = self.hass
        before = _two_area_snapshot()
        panel_armed = {"value": False}

        def _arm_state() -> str:
            return "ARMED_AWAY" if panel_armed["value"] else "DISARMED"

        hub = _hub()
        client = _area_status_client(before, arm_state=_arm_state)
        order: list[str] = []
        first_arm_started = asyncio.Event()
        release_first_arm = asyncio.Event()

        async def _panel_arm(_area_id: int, **_kwargs: Any) -> CommandResult:
            order.append("arm")
            first_arm_started.set()
            await release_first_arm.wait()
            panel_armed["value"] = True
            return _WRITE_OK

        client.async_arm_area = AsyncMock(side_effect=_panel_arm)
        _attach_client(hub, client)
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        runtime = _runtime_for_hub(hub)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            _fast_arm_status_poll(),
            patch.object(integration, "notify_arm_automatic_failure"),
        ):
            first = asyncio.create_task(
                self._run(hass, {"mode": "away", "code": "1234"}, entities)
            )
            await first_arm_started.wait()
            second = asyncio.create_task(
                self._run(hass, {"mode": "away", "code": "1234"}, entities)
            )
            for _ in range(5):
                await asyncio.sleep(0)
            assert order == ["arm"]
            release_first_arm.set()
            await asyncio.gather(first, second)
        assert order == ["arm"]
        assert client.async_arm_area.await_count == 1
        assert hub.async_set_zone_bypass.await_args_list == [
            unittest.mock.call(1, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=True, pin="1234"),
        ]
        assert self.failures == []

    async def test_second_call_skips_zones_already_bypassed(self) -> None:
        """Live zones already bypassed are not re-bypassed or rolled back."""
        hass = self.hass
        before = _two_area_snapshot()
        snapshot = dataclasses.replace(
            before,
            zones=MappingProxyType(
                {
                    **before.zones,
                    1: dataclasses.replace(before.zones[1], bypassed=True),
                    2: dataclasses.replace(before.zones[2], bypassed=True),
                }
            ),
        )
        runtime = _alarm_runtime(snapshot)
        runtime.coordinator.async_arm_area = AsyncMock(
            side_effect=HomeAssistantError("area not ready (error 11015)")
        )
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure"),
            pytest.raises(HomeAssistantError),
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        # Nothing was bypassed by this call, so nothing is un-bypassed either.
        runtime.coordinator.async_set_zone_bypass.assert_not_called()
        data = self.failures[-1].data
        assert data["bypassed_zone_ids"] == []
        assert data["rolled_back_zone_ids"] == []

    async def test_already_armed_refusal_is_not_rolled_back(self) -> None:
        """Panel error 11028 (not allowed when armed) keeps the bypasses."""
        hass = self.hass
        runtime = _alarm_runtime(_two_area_snapshot())
        refusal = HomeAssistantError("not allowed when armed (error 11028)")
        refusal.__cause__ = Elke27PanelError(11028, "not allowed when armed")
        runtime.coordinator.async_arm_area = AsyncMock(side_effect=refusal)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure"),
            pytest.raises(HomeAssistantError),
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert runtime.coordinator.async_set_zone_bypass.await_args_list == [
            unittest.mock.call(1, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=True, pin="1234"),
        ]
        data = self.failures[-1].data
        assert data["stage"] == "arm_uncertain"
        assert data["rolled_back_zone_ids"] == []
        assert data["still_bypassed_zone_ids"] == [1, 2]

    async def test_no_live_snapshot_is_not_sent(self) -> None:
        """Without a client snapshot nothing is bypassed and the failure is reported."""
        hass = self.hass
        runtime = _alarm_runtime(None)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure"),
            pytest.raises(HomeAssistantError),
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        runtime.coordinator.async_set_zone_bypass.assert_not_called()
        runtime.coordinator.async_arm_area.assert_not_called()
        assert self.failures[-1].data["outcome"] == "not_armed"

    async def test_disarm_mid_bypass_cancels_automatic_arming(self) -> None:
        """A disarm during the bypasses cancels the call and is sent at once."""
        hass = self.hass
        snapshot = _two_area_snapshot()
        runtime = _alarm_runtime(snapshot)
        hub = runtime.coordinator
        order: list[str] = []
        first_bypass_sent = asyncio.Event()
        never = asyncio.Event()

        async def _bypass(zone_id: int, **kwargs: Any) -> bool:
            order.append(f"bypass{zone_id}:{kwargs['bypassed']}")
            first_bypass_sent.set()
            await never.wait()  # the panel has not answered yet
            return True

        async def _disarm(area_id: int, _pin: str | None, **_kw: Any) -> bool:
            order.append(f"disarm{area_id}")
            return True

        hub.async_set_zone_bypass = AsyncMock(side_effect=_bypass)
        hub.async_disarm_area = AsyncMock(side_effect=_disarm)
        entity = _area_entity(snapshot, hub)
        entities = {
            "alarm_control_panel.house": (
                _entry("aa:bb:cc:dd:ee:ff:1", config_entry_id="entry-abc"),
                runtime,
            )
        }
        with patch.object(
            integration, "notify_arm_automatic_failure"
        ) as create_notification:
            automatic = asyncio.create_task(
                self._run(hass, {"mode": "away", "code": "1234"}, entities)
            )
            await first_bypass_sent.wait()
            # The automatic call holds the area lock; disarm must not wait on it.
            assert hub.area_arm_lock(1).locked()
            await asyncio.wait_for(entity.async_alarm_disarm("1234"), timeout=1)
            assert order == ["bypass1:True", "disarm1"]
            with pytest.raises(HomeAssistantError) as ctx:
                await automatic
        # No further bypass, no arm, no rollback after the cancel.
        assert order == ["bypass1:True", "disarm1"]
        hub.async_arm_area.assert_not_called()
        assert ctx.value.translation_key == "arm_automatic_cancelled_bypasses_named_one"
        ph = ctx.value.translation_placeholders or {}
        assert "1" in (ph.get("still_bypassed_zones") or "")
        assert not hub.area_arm_lock(1).locked()
        _key, _kwargs, message = _render_arm_issue(create_notification)
        _assert_issue_matches_error(create_notification, ctx.value)
        assert "disarmed" in message.lower()
        assert "Bypass zone action" in message
        assert "1234" not in message
        assert [(event.event_type, event.data) for event in self.failures] == [
            (
                integration.EVENT_ARM_AUTOMATIC_FAILED,
                {
                    "entity_id": "alarm_control_panel.house",
                    "area_id": 1,
                    "stage": "cancelled",
                    "outcome": "not_armed",
                    "zone_id": None,
                    "reason": "cancelled by a disarm of this area",
                    "bypassed_zone_ids": [1],
                    "rolled_back_zone_ids": [],
                    "still_bypassed_zone_ids": [],
                },
            )
        ]

    async def test_disarm_cancels_a_queued_automatic_call(self) -> None:
        """A call still waiting for the area lock is cancelled before it sends."""
        hass = self.hass
        snapshot = _two_area_snapshot()
        runtime = _alarm_runtime(snapshot)
        hub = runtime.coordinator
        entity = _area_entity(snapshot, hub)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        lock = hub.area_arm_lock(1)
        await lock.acquire()  # e.g. a manual arm in progress
        with patch.object(integration, "notify_arm_automatic_failure"):
            automatic = asyncio.create_task(
                self._run(hass, {"mode": "away", "code": "1234"}, entities)
            )
            for _ in range(5):
                await asyncio.sleep(0)
            await entity.async_alarm_disarm("1234")
            lock.release()
            with pytest.raises(HomeAssistantError):
                await automatic
        hub.async_set_zone_bypass.assert_not_called()
        hub.async_arm_area.assert_not_called()
        hub.async_disarm_area.assert_awaited_once_with(1, "1234")
        data = self.failures[-1].data
        assert data["stage"] == "cancelled"
        assert data["bypassed_zone_ids"] == []

    async def test_disarm_of_other_area_does_not_cancel(self) -> None:
        """Only the disarmed area's automatic call is cancelled."""
        hub = _alarm_runtime(_two_area_snapshot()).coordinator
        task = asyncio.create_task(asyncio.sleep(10))
        hub.register_arm_automatic(1, task)
        assert hub.cancel_arm_automatic(2) == 0
        assert not task.cancelled()
        assert hub.cancel_arm_automatic(1) == 1
        with pytest.raises(asyncio.CancelledError):
            await task
        hub.unregister_arm_automatic(1, task)

    async def test_stale_snapshot_bypass_11028_when_armed_is_a_no_op(self) -> None:
        """Stale snapshot, bypass refused with 11028, area actually armed: no-op."""
        hass = self.hass
        stale = _two_area_snapshot()
        fresh = _armed_after_first_call(stale)
        runtime = _alarm_runtime(stale)
        hub = runtime.coordinator
        # The refresh before acting still returns the stale state; the re-read
        # after the 11028 shows the area armed.
        hub.async_refresh_area_state = AsyncMock(return_value=(stale, False))
        hub.async_poll_until_area_armed = AsyncMock(return_value=(fresh, True))
        refusal = HomeAssistantError("not allowed when armed (error 11028)")
        refusal.__cause__ = Elke27PanelError(11028, "not allowed when armed")
        hub.async_set_zone_bypass = AsyncMock(side_effect=refusal)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure") as note,
            self.assertLogs("custom_components.elke27", "INFO") as logs,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        hub.async_set_zone_bypass.assert_awaited_once_with(
            1, bypassed=True, pin="1234"
        )  # no rollback, no retry
        hub.async_arm_area.assert_not_called()
        note.assert_not_called()
        assert self.failures == []
        assert any("already armed" in line for line in logs.output)
        hub.async_poll_until_area_armed.assert_awaited_once()

    async def test_bypass_11028_when_not_armed_is_uncertain(self) -> None:
        """11028 at the bypass stage with the area not armed: uncertain, no rollback."""
        hass = self.hass
        runtime = _alarm_runtime(_two_area_snapshot())
        hub = runtime.coordinator

        async def _bypass(zone_id: int, **_kwargs: Any) -> bool:
            if zone_id == BACK_DOOR_ZONE_ID:
                refusal = HomeAssistantError("not allowed when armed (error 11028)")
                refusal.__cause__ = Elke27PanelError(11028, "not allowed when armed")
                raise refusal
            return True

        hub.async_set_zone_bypass = AsyncMock(side_effect=_bypass)
        stale = _two_area_snapshot()
        hub.async_poll_until_area_armed = AsyncMock(return_value=(stale, False))
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure"),
            pytest.raises(HomeAssistantError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert (
            ctx.value.translation_key
            == "arm_automatic_uncertain_with_bypasses_named_one"
        )
        hub.async_poll_until_area_armed.assert_awaited_once()
        assert hub.async_set_zone_bypass.await_args_list == [
            unittest.mock.call(1, bypassed=True, pin="1234"),
            unittest.mock.call(2, bypassed=True, pin="1234"),
        ]
        data = self.failures[-1].data
        assert data["stage"] == "arm_uncertain"
        assert data["rolled_back_zone_ids"] == []

    async def test_disarm_with_bad_code_does_not_cancel(self) -> None:
        """An invalid or missing code is rejected before anything is cancelled."""
        snapshot = _two_area_snapshot()
        runtime = _alarm_runtime(snapshot)
        hub = runtime.coordinator
        task = asyncio.create_task(asyncio.sleep(10))
        hub.register_arm_automatic(1, task)
        entity = _area_entity(snapshot, hub)
        for bad in ("12a4", None):
            with pytest.raises(HomeAssistantError):
                await entity.async_alarm_disarm(bad)
        hub.async_disarm_area.assert_not_called()
        assert not task.cancelled()
        await hub.async_wait_disarm_clear(1)  # no disarm left pending
        task.cancel()
        hub.unregister_arm_automatic(1, task)

    async def test_disarm_refused_by_panel_lets_automatic_continue(self) -> None:
        """A refused disarm (wrong code) cancels nothing; arming carries on."""
        hass = self.hass
        snapshot = _two_area_snapshot()
        runtime = _alarm_runtime(snapshot)
        hub = runtime.coordinator
        order: list[str] = []
        first_bypass_sent = asyncio.Event()
        release = asyncio.Event()

        async def _bypass(zone_id: int, **_kwargs: Any) -> bool:
            order.append(f"bypass{zone_id}")
            first_bypass_sent.set()
            await release.wait()
            return True

        async def _disarm(*_args: Any, **_kwargs: Any) -> bool:
            order.append("disarm")
            release.set()  # the bypass reply arrives while the disarm is out
            for _ in range(5):
                await asyncio.sleep(0)
            # Paused: no further automatic command while the disarm is pending.
            assert order == ["bypass1", "disarm"]
            refusal = "Panel rejected the request: invalid user code (error 11004)."
            raise HomeAssistantError(refusal)

        hub.async_set_zone_bypass = AsyncMock(side_effect=_bypass)
        hub.async_disarm_area = AsyncMock(side_effect=_disarm)
        entity = _area_entity(snapshot, hub)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        automatic = asyncio.create_task(
            self._run(hass, {"mode": "away", "code": "1234"}, entities)
        )
        await first_bypass_sent.wait()
        with pytest.raises(HomeAssistantError):
            await entity.async_alarm_disarm("9999")
        await automatic  # not cancelled: it finishes and arms
        assert order == ["bypass1", "disarm", "bypass2"]
        hub.async_arm_area.assert_awaited_once()
        assert self.failures == []

    async def _disarm_outcome(self, disarm: Any) -> tuple[bool, BaseException | None]:
        """Run a disarm with a pending automatic call; return (cancelled, error)."""
        snapshot = _two_area_snapshot()
        runtime = _alarm_runtime(snapshot)
        hub = runtime.coordinator
        hub.async_disarm_area = disarm
        task = asyncio.create_task(asyncio.sleep(10))
        hub.register_arm_automatic(1, task)
        entity = _area_entity(snapshot, hub)
        error: BaseException | None = None
        try:
            await entity.async_alarm_disarm("1234")
        except HomeAssistantError as err:
            error = err
        await asyncio.sleep(0)
        cancelled = task.cancelled()
        await hub.async_wait_disarm_clear(1)
        task.cancel()
        hub.unregister_arm_automatic(1, task)
        return cancelled, error

    async def test_disarm_timeout_cancels_automatic(self) -> None:
        """A disarm that timed out may have been accepted, so arming is cancelled."""
        timeout = Elke27TimeoutError("Timed out waiting for the reply.")
        disarm = AsyncMock(side_effect=_wrapped(timeout))
        cancelled, error = await self._disarm_outcome(disarm)
        assert cancelled
        assert error is not None

    async def test_disarm_transport_error_cancels_automatic(self) -> None:
        """A transport error after sending also cancels automatic arming."""
        disarm = AsyncMock(side_effect=_wrapped(Elke27ConnectionError("dropped")))
        cancelled, error = await self._disarm_outcome(disarm)
        assert cancelled
        assert error is not None

    async def test_disarm_wrong_code_lets_automatic_resume(self) -> None:
        """A definitive refusal (panel error code) does not cancel arming."""
        refusal = Elke27PanelError(11004, "invalid user code")
        disarm = AsyncMock(side_effect=_wrapped(refusal))
        cancelled, error = await self._disarm_outcome(disarm)
        assert not cancelled
        assert error is not None

    async def test_disarm_while_disconnected_raises_and_resumes(self) -> None:
        """A disarm that was never sent raises and leaves arming running."""
        cancelled, error = await self._disarm_outcome(AsyncMock(return_value=False))
        assert not cancelled
        assert error is not None
        assert error.translation_key == "not_connected"

    async def test_disarm_while_arm_in_flight_ends_disarmed(self) -> None:
        """Arm already sent: the disarm goes after it, and nothing re-arms."""
        hass = self.hass
        snapshot = _two_area_snapshot()
        runtime = _alarm_runtime(snapshot)
        hub = runtime.coordinator
        panel: list[str] = []  # commands in the order the panel receives them
        arm_sent = asyncio.Event()
        arm_reply = asyncio.Event()

        async def _bypass(zone_id: int, **kwargs: Any) -> bool:
            panel.append(f"bypass{zone_id}:{kwargs['bypassed']}")
            return True

        async def _arm(*_args: Any, **_kwargs: Any) -> bool:
            panel.append("arm")
            arm_sent.set()
            await arm_reply.wait()
            return True

        async def _disarm(*_args: Any, **_kwargs: Any) -> bool:
            panel.append("disarm")
            arm_reply.set()
            return True

        hub.async_set_zone_bypass = AsyncMock(side_effect=_bypass)
        hub.async_arm_area = AsyncMock(side_effect=_arm)
        hub.async_disarm_area = AsyncMock(side_effect=_disarm)
        entity = _area_entity(snapshot, hub)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with patch.object(integration, "notify_arm_automatic_failure"):
            automatic = asyncio.create_task(
                self._run(hass, {"mode": "away", "code": "1234"}, entities)
            )
            await arm_sent.wait()
            await asyncio.wait_for(entity.async_alarm_disarm("1234"), timeout=1)
            with pytest.raises(HomeAssistantError):
                await automatic
        # The disarm is the last command: no re-arm, no rollback after it.
        assert panel == ["bypass1:True", "bypass2:True", "arm", "disarm"]
        data = self.failures[-1].data
        assert data["stage"] == "cancelled"
        assert data["rolled_back_zone_ids"] == []

    async def test_pin_required_during_bypass_is_reported(self) -> None:
        """Elke27PinRequiredError from a bypass goes through failure reporting."""
        hass = self.hass
        runtime = _alarm_runtime(_two_area_snapshot())
        runtime.coordinator.async_set_zone_bypass = AsyncMock(
            side_effect=Elke27PinRequiredError("PIN required to bypass zones.")
        )
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(
                integration, "notify_arm_automatic_failure"
            ) as create_notification,
            pytest.raises(ServiceValidationError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert ctx.value.translation_key == "pin_required_arm"
        runtime.coordinator.async_arm_area.assert_not_called()
        create_notification.assert_not_called()
        data = self.failures[-1].data
        assert data["stage"] == "bypass"
        assert data["zone_id"] == 1
        assert data["reason"] == "a user code is required"

    async def test_pin_required_during_arm_is_reported(self) -> None:
        """Elke27PinRequiredError from arming goes through failure reporting."""
        hass = self.hass
        snapshot = _snapshot(
            areas={1: AreaState(area_id=1, name="House", ready=True)},
            zones={1: ZoneState(zone_id=1, name="Front Door", area_id=1, open=False)},
        )
        runtime = _alarm_runtime(snapshot)
        runtime.coordinator.async_arm_area = AsyncMock(
            side_effect=Elke27PinRequiredError("PIN required to arm areas.")
        )
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(
                integration, "notify_arm_automatic_failure"
            ) as create_notification,
            pytest.raises(ServiceValidationError) as ctx,
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        assert ctx.value.translation_key == "pin_required_arm"
        create_notification.assert_not_called()
        assert [(event.event_type, event.data) for event in self.failures] == [
            (
                integration.EVENT_ARM_AUTOMATIC_FAILED,
                {
                    "entity_id": "alarm_control_panel.house",
                    "area_id": 1,
                    "stage": "arm",
                    "outcome": "not_armed",
                    "zone_id": None,
                    "reason": "a user code is required",
                    "bypassed_zone_ids": [],
                    "rolled_back_zone_ids": [],
                    "still_bypassed_zone_ids": [],
                },
            )
        ]

    def test_schema_rejects_non_numeric_code(self) -> None:
        """The code must be numeric."""
        bad_call = {
            "entity_id": ["alarm_control_panel.house"],
            "mode": "away",
            "code": "x",
        }
        with pytest.raises(integration.probatio.Invalid):
            integration.SERVICE_ALARM_ARM_AUTOMATIC_SCHEMA(bad_call)

    async def test_no_stale_arm_state_after_same_hub_reconnect(self) -> None:
        """Same hub after disconnect uses live status, not a stale cached arm."""
        hass = self.hass
        before = _two_area_snapshot()
        armed_cache = _armed_after_first_call(before)
        hub = _hub()
        armed_client = _area_status_client(armed_cache, arm_state="ARMED_AWAY")
        armed_client.get_snapshot = MagicMock(return_value=armed_cache)
        _attach_client(hub, armed_client)
        await hub.async_arm_area(1, ArmMode.ARMED_AWAY, "1234")
        await hub._async_disconnect()  # noqa: SLF001 -- the test disconnects the hub without stopping it for unload
        disarmed_client = _area_status_client(before, arm_state="DISARMED")
        disarmed_client.get_snapshot = MagicMock(return_value=armed_cache)
        _attach_client(hub, disarmed_client)
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        runtime = _runtime_for_hub(hub)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            _fast_arm_status_poll(),
            patch.object(integration, "notify_arm_automatic_failure"),
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        disarmed_client.async_arm_area.assert_awaited_once()

    async def test_failed_area_status_ignores_cached_armed_skip(self) -> None:
        """Failed area_get_status with an armed cache still sends the arm."""
        hass = self.hass
        armed_cache = _armed_after_first_call(_two_area_snapshot())
        hub = _hub()
        client = MagicMock()
        client.get_snapshot = MagicMock(return_value=armed_cache)
        client.async_arm_area = AsyncMock(return_value=_WRITE_OK)

        async def _execute(command_key: str, **_params: Any) -> Any:
            if command_key == "area_get_status":
                err = TimeoutError("panel quiet")
                raise err
            if command_key == "zone_get_all_zones_status":
                return MagicMock(ok=True, data={"status": "99"}, error=None)
            return MagicMock(ok=True, data={}, error=None)

        client.async_execute = AsyncMock(side_effect=_execute)
        _attach_client(hub, client)
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        runtime = _runtime_for_hub(hub)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            _fast_arm_status_poll(),
            patch.object(integration, "notify_arm_automatic_failure"),
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        client.async_arm_area.assert_awaited_once()
        assert self.failures == []

    async def test_follow_up_refresh_armed_after_poll_timeout_skips(self) -> None:
        """After poll timeout, a follow-up status read that says armed is a no-op."""
        hass = self.hass
        stale = _two_area_snapshot()
        armed = _armed_after_first_call(stale)
        hub = _hub()
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        hub.async_arm_area = AsyncMock(return_value=True)
        runtime = _runtime_for_hub(hub)
        hub.async_poll_until_area_armed = AsyncMock(return_value=(stale, False))
        hub.async_refresh_area_state = AsyncMock(return_value=(armed, True))
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        area_lock = hub.area_arm_lock(1)
        with (
            patch.object(area_lock, "locked", return_value=True),
            patch.object(integration, "notify_arm_automatic_failure"),
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        hub.async_poll_until_area_armed.assert_awaited_once()
        hub.async_refresh_area_state.assert_awaited_once()
        hub.async_set_zone_bypass.assert_not_called()
        hub.async_arm_area.assert_not_called()
        assert self.failures == []

    async def test_11028_path_polls_even_when_lock_uncontended(self) -> None:
        """The 11028 already-armed path always polls, even without lock contention."""
        hass = self.hass
        runtime = _alarm_runtime(_two_area_snapshot())
        hub = runtime.coordinator
        refusal = HomeAssistantError("not allowed when armed (error 11028)")
        refusal.__cause__ = Elke27PanelError(11028, "not allowed when armed")
        hub.async_set_zone_bypass = AsyncMock(side_effect=refusal)
        hub.async_poll_until_area_armed = AsyncMock(
            return_value=(_two_area_snapshot(), False)
        )
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            patch.object(integration, "notify_arm_automatic_failure"),
            pytest.raises(HomeAssistantError),
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        hub.async_poll_until_area_armed.assert_awaited_once()

    async def test_poll_timeout_while_disarmed_still_arms(self) -> None:
        """Poll timeout with a disarmed panel never skips automatic arming."""
        hass = self.hass
        before = _two_area_snapshot()
        hub = _hub()
        client = _area_status_client(before, arm_state="DISARMED")
        _attach_client(hub, client)
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        runtime = _runtime_for_hub(hub)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            _fast_arm_status_poll(),
            patch.object(integration, "notify_arm_automatic_failure"),
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        client.async_arm_area.assert_awaited_once()

    async def test_failed_ha_disarm_does_not_skip_automatic_arm(self) -> None:
        """A failed HA disarm must not make automatic arming skip a disarmed panel."""
        hass = self.hass
        before = _two_area_snapshot()
        panel = {"armed": True}
        hub = _hub()
        client = _area_status_client(
            before,
            arm_state=lambda: "ARMED_AWAY" if panel["armed"] else "DISARMED",
        )
        client.async_disarm_area = AsyncMock(
            side_effect=HomeAssistantError("panel rejected disarm")
        )
        _attach_client(hub, client)
        hub.async_set_zone_bypass = AsyncMock(return_value=True)
        await hub.async_arm_area(1, ArmMode.ARMED_AWAY, "1234")
        panel["armed"] = False
        with pytest.raises(HomeAssistantError):
            await hub.async_disarm_area(1, "1234")
        client.async_arm_area.reset_mock()
        runtime = _runtime_for_hub(hub)
        entities = {
            "alarm_control_panel.house": (_entry("aa:bb:cc:dd:ee:ff:1"), runtime)
        }
        with (
            _fast_arm_status_poll(),
            patch.object(integration, "notify_arm_automatic_failure"),
        ):
            await self._run(hass, {"mode": "away", "code": "1234"}, entities)
        client.async_arm_area.assert_awaited_once()


_PIN = 1234
_HOUSE = "alarm_control_panel.house"
_GARAGE = "alarm_control_panel.garage"


def _sim_panel(*, armed: bool = False) -> SimulatedPanel:
    return SimulatedPanel(
        areas={
            1: SimulatedArea(
                name="House",
                arm_state="ARMED_AWAY" if armed else "DISARMED",
                ready=False,
            ),
            2: SimulatedArea(name="Garage"),
        },
        zones={
            1: SimulatedZone(name="Front Door", open=True, bypassed=armed),
            2: SimulatedZone(name="Back Door", open=True, bypassed=armed),
            3: SimulatedZone(name="Bypassed", open=True, bypassed=True),
            4: SimulatedZone(name="Garage Door", area_id=2, open=True),
            5: SimulatedZone(name="No Area", area_id=0, open=True),
            6: SimulatedZone(name="Closed"),
        },
    )


@dataclasses.dataclass
class _Sim:
    """A loaded entry on a simulated panel, with the commands sent to it."""

    hass: HomeAssistant
    panel: SimulatedPanel
    entry_id: str
    commands: list[tuple[str, dict[str, Any]]] = dataclasses.field(default_factory=list)
    pause_on: str | None = None
    paused: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    resume: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)

    def zones(self) -> dict[int, str]:
        """Return the entity id of each zone, which must be all panel zones."""
        registry = er.async_get(self.hass)
        return {
            int(entry.unique_id.rsplit(":", 1)[-1]): entry.entity_id
            for entry in er.async_entries_for_config_entry(registry, self.entry_id)
            if entry.domain == "binary_sensor"
        }

    def zone_map(self) -> dict[int, bool]:
        """Return every zone's bypass flag read directly from Home Assistant."""
        return {
            zone_id: self.hass.states.get(entity_id).attributes["bypassed"]
            for zone_id, entity_id in self.zones().items()
        }

    def areas(self) -> tuple[str, str]:
        """Return the arm state of both areas."""
        return (
            self.hass.states.get(_HOUSE).state,
            self.hass.states.get(_GARAGE).state,
        )

    def writes(self) -> list[tuple[str, dict[str, Any]]]:
        """Return every write sent, without timeouts."""
        return [
            (
                command,
                {key: value for key, value in params.items() if key != "timeout_s"},
            )
            for command, params in self.commands
            if command in {"zone_set_status", "area_set_arm_state"}
        ]

    def clear(self) -> None:
        """Forget the commands recorded so far."""
        self.commands.clear()

    async def start_paused(
        self, service: str, targets: list[str], **data: Any
    ) -> asyncio.Task[Any]:
        """Start a public action and return once its first zone write is paused."""
        self.pause_on = "zone_set_status"
        task = asyncio.create_task(self.call(service, targets, **data))
        waiter = asyncio.create_task(self.paused.wait())
        try:
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()
        assert self.paused.is_set()
        return task

    async def finish(self, *tasks: asyncio.Task[Any]) -> None:
        """Release the paused write and require every started action to finish."""
        self.resume.set()
        _, pending = await asyncio.wait(tasks, timeout=5)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        assert not pending

    async def call(self, service: str, targets: list[str], **data: Any) -> Any:
        """Call a public action, settling the panel afterwards."""
        result = await self.hass.services.async_call(
            DOMAIN,
            service,
            {"entity_id": targets, "code": "1234", **data},
            blocking=True,
            return_response=service == "alarm_arm_automatic",
        )
        await settle_panel(self.hass, self.panel)
        return result


class _SimLoader(Protocol):
    async def __call__(self, panel: SimulatedPanel | None = None, /) -> _Sim: ...


@pytest.fixture
def sim_loader(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    use_panel: UsePanel,
    monkeypatch: pytest.MonkeyPatch,
) -> _SimLoader:
    """Load an entry against a simulated panel and record its client's commands."""

    async def _load(panel: SimulatedPanel | None = None, /) -> _Sim:
        used = use_panel(panel if panel is not None else _sim_panel())
        await setup_entry(hass, mock_config_entry)
        sim = _Sim(hass, used, mock_config_entry.entry_id)
        original = Elke27Client.async_execute

        async def _record(
            client: Elke27Client, command_key: str, /, **params: Any
        ) -> Any:
            sim.commands.append((command_key, params))
            if command_key == sim.pause_on:
                sim.pause_on = None
                sim.paused.set()
                await sim.resume.wait()
            return await original(client, command_key, **params)

        monkeypatch.setattr(Elke27Client, "async_execute", _record)
        return sim

    return _load


def _zb(zone_id: int, *, bypassed: bool = True) -> tuple[str, dict[str, Any]]:
    return ("zone_set_status", {"zone_id": zone_id, "pin": _PIN, "bypassed": bypassed})


def _arm_write(
    area_id: int = 1, state: str = "ARMED_AWAY"
) -> tuple[str, dict[str, Any]]:
    return (
        "area_set_arm_state",
        {
            "area_id": area_id,
            "arm_state": state,
            "pin": _PIN,
            "auto_stay_cancel": True,
            "exit_delay_cancel": True,
        },
    )


_INITIAL = {1: False, 2: False, 3: True, 4: False, 5: False, 6: False}


async def test_bypass_each_targeted_zone(sim_loader: _SimLoader) -> None:
    """Each targeted zone is bypassed with the given code."""
    sim = await sim_loader(
        SimulatedPanel(
            areas={1: SimulatedArea(name="House")},
            zones={
                3: SimulatedZone(name="Front"),
                6: SimulatedZone(name="Untargeted"),
                12: SimulatedZone(name="Rear"),
            },
        )
    )
    zones = sim.zone_map()
    assert zones == {3: False, 6: False, 12: False}
    entities = sim.zones()
    await sim.call("zone_bypass", [entities[3], entities[12]])
    assert sim.zone_map() == {3: True, 6: False, 12: True}
    assert sim.writes() == [_zb(3), _zb(12)]


async def test_bypass_takes_the_zone_area_lock(sim_loader: _SimLoader) -> None:
    """An arm of the same area waits for zone_bypass; another area does not."""
    with _fast_arm_status_poll():
        sim = await sim_loader()
        zones = sim.zones()
        bypass = await sim.start_paused("zone_bypass", [zones[4]])
        garage = asyncio.create_task(
            sim.call("alarm_arm_automatic", [_GARAGE], mode="home")
        )
        house = asyncio.create_task(sim.call("zone_bypass", [zones[6]]))
        try:
            async with asyncio.timeout(5):
                done, _ = await asyncio.wait(
                    {house, garage}, return_when=asyncio.FIRST_COMPLETED
                )
            await settle_panel(sim.hass, sim.panel)
            assert house in done
            await house
            assert not garage.done()
            assert [
                params["area_id"]
                for command, params in sim.commands
                if command == "area_get_status"
            ] == []
            assert sim.areas() == ("disarmed", "disarmed")
            assert sim.zone_map() == {**_INITIAL, 6: True}
        finally:
            await sim.finish(bypass, garage, house)
        await bypass
        assert garage.result()["areas"][0]["result"] == "armed"
        assert sim.areas() == ("disarmed", "armed_home")
        assert sim.zone_map() == {**_INITIAL, 4: True, 6: True}
        assert sim.writes()[-1] == _arm_write(2, "ARMED_STAY")

        sim.clear()
        async with asyncio.timeout(5):
            await sim.call("zone_bypass", [zones[4]], bypass=False)
        assert sim.writes() == [_zb(4, bypassed=False)]
        assert sim.zone_map() == {**_INITIAL, 6: True}


async def test_unbypass(sim_loader: _SimLoader) -> None:
    """bypass: false removes the bypass."""
    sim = await sim_loader()
    assert sim.zone_map() == _INITIAL
    await sim.call("zone_bypass", [sim.zones()[3]], bypass=False)
    assert sim.zone_map() == {**_INITIAL, 3: False}
    assert sim.writes() == [_zb(3, bypassed=False)]


async def test_geofence_arm_bypasses_faulted_zones_then_arms(
    sim_loader: _SimLoader,
) -> None:
    """Open zones in the targeted area are bypassed, then the area is armed."""
    sim = await sim_loader()
    result = await sim.call("alarm_arm_automatic", [_HOUSE], mode="away")
    assert sim.areas() == ("armed_away", "disarmed")
    assert sim.zone_map() == {**_INITIAL, 1: True, 2: True}
    assert result["areas"][0]["result"] == "armed"
    assert [zone["zone_id"] for zone in result["bypassed_zones"]] == [1, 2]
    assert sim.writes() == [_zb(1), _zb(2), _arm_write()]


async def test_other_areas_are_not_bypassed(sim_loader: _SimLoader) -> None:
    """Faulted zones outside the armed area are never bypassed."""
    sim = await sim_loader()
    result = await sim.call("alarm_arm_automatic", [_GARAGE], mode="home")
    assert sim.areas() == ("disarmed", "armed_home")
    assert sim.zone_map() == {**_INITIAL, 4: True}
    assert [zone["zone_id"] for zone in result["bypassed_zones"]] == [4]
    assert sim.writes() == [_zb(4), _arm_write(2, "ARMED_STAY")]


async def test_no_faulted_zones_arms_without_bypass(sim_loader: _SimLoader) -> None:
    """When every zone is ready, arming skips bypass calls."""
    sim = await sim_loader(
        SimulatedPanel(
            areas={
                1: SimulatedArea(name="House"),
                2: SimulatedArea(name="Garage"),
            },
            zones={1: SimulatedZone(name="Front Door")},
        )
    )
    result = await sim.call("alarm_arm_automatic", [_HOUSE], mode="away")
    assert sim.areas() == ("armed_away", "disarmed")
    assert sim.zone_map() == {1: False}
    assert result["bypassed_zones"] == []
    assert sim.writes() == [_arm_write()]


async def test_already_armed_area_is_a_no_op(sim_loader: _SimLoader) -> None:
    """An area the live snapshot shows armed is left alone and succeeds."""
    sim = await sim_loader(_sim_panel(armed=True))
    failures: list[Any] = async_capture_events(sim.hass, EVENT_ARM_AUTOMATIC_FAILED)
    sim.panel.set_zone(6, open=True)
    await settle_panel(sim.hass, sim.panel)
    sim.clear()
    result = await sim.call("alarm_arm_automatic", [_HOUSE], mode="home")
    assert sim.writes() == []
    assert sim.areas() == ("armed_away", "disarmed")
    assert sim.zone_map() == {**_INITIAL, 1: True, 2: True}
    assert result["areas"][0]["result"] == "already_armed"
    assert failures == []


async def test_refresh_is_awaited_before_acting(sim_loader: _SimLoader) -> None:
    """The area and zone status are refreshed from the panel inside the lock."""
    with _fast_arm_status_poll():
        sim = await sim_loader()
        zones = sim.zones()
        bypass = await sim.start_paused("zone_bypass", [zones[1]])
        arm = asyncio.create_task(
            sim.call("alarm_arm_automatic", [_HOUSE], mode="away")
        )
        other = asyncio.create_task(sim.call("zone_bypass", [zones[4]]))
        try:
            async with asyncio.timeout(5):
                done, _ = await asyncio.wait(
                    {other, arm}, return_when=asyncio.FIRST_COMPLETED
                )
            await settle_panel(sim.hass, sim.panel)
            assert other in done
            await other
            assert not any(
                command in {"area_get_status", "zone_get_all_zones_status"}
                for command, _ in sim.commands
            )
            sim.clear()
        finally:
            await sim.finish(bypass, arm, other)
        await bypass
        assert arm.result()["areas"][0]["result"] == "armed"
        commands = [command for command, _ in sim.commands]
        assert commands[0] == "zone_get_status"
        first_write = next(
            i for i, command in enumerate(commands) if command == "zone_set_status"
        )
        assert commands[1:first_write][-2:] == [
            "area_get_status",
            "zone_get_all_zones_status",
        ]
        assert sim.writes() == [_zb(2), _arm_write()]
        assert sim.areas() == ("armed_away", "disarmed")
        assert sim.zone_map() == {**_INITIAL, 1: True, 2: True, 4: True}


async def test_disarm_without_automatic_call_is_unchanged(
    sim_loader: _SimLoader,
) -> None:
    """With nothing in flight, disarm just disarms."""
    sim = await sim_loader(_sim_panel(armed=True))
    await sim.hass.services.async_call(
        "alarm_control_panel",
        "alarm_disarm",
        {"entity_id": _HOUSE, "code": "1234"},
        blocking=True,
    )
    await settle_panel(sim.hass, sim.panel)
    assert sim.areas() == ("disarmed", "disarmed")
    assert [
        (command, params["area_id"], params["arm_state"], params["pin"])
        for command, params in sim.writes()
    ] == [("area_set_arm_state", 1, "DISARMED", _PIN)]


async def test_uncontended_automatic_arm_does_not_poll_or_sleep(
    sim_loader: _SimLoader,
) -> None:
    """Uncontended automatic arming reads panel status once and does not wait."""
    sim = await sim_loader()

    async def _forbidden_sleep(*_args: Any, **_kwargs: Any) -> None:
        """Fail if automatic arming waits."""
        msg = "automatic arming must not sleep when the area lock was uncontended"
        raise AssertionError(msg)

    with patch.object(asyncio, "sleep", _forbidden_sleep):
        await sim.hass.services.async_call(
            DOMAIN,
            "alarm_arm_automatic",
            {"entity_id": _HOUSE, "mode": "away", "code": "1234"},
            blocking=True,
        )
    await settle_panel(sim.hass, sim.panel)
    commands = [command for command, _ in sim.commands]
    assert commands[: commands.index("area_set_arm_state")] == [
        "area_get_status",
        "zone_get_all_zones_status",
        "zone_set_status",
        "zone_get_status",
        "zone_set_status",
        "zone_get_status",
    ]
    assert sim.writes() == [_zb(1), _zb(2), _arm_write()]
    assert sim.areas() == ("armed_away", "disarmed")
    assert sim.zone_map() == {**_INITIAL, 1: True, 2: True}


async def test_keypad_disarm_after_ha_arm_then_automatic_arms(
    sim_loader: _SimLoader,
) -> None:
    """Keypad disarm after an HA arm is not mistaken for still armed."""
    sim = await sim_loader()
    sim.panel.set_zone(1, open=False)
    sim.panel.set_zone(2, open=False)
    await settle_panel(sim.hass, sim.panel)
    await sim.hass.services.async_call(
        "alarm_control_panel",
        "alarm_arm_away",
        {"entity_id": _HOUSE, "code": "1234"},
        blocking=True,
    )
    await settle_panel(sim.hass, sim.panel)
    assert sim.areas() == ("armed_away", "disarmed")
    sim.panel.set_area(1, arm_state="DISARMED")
    await settle_panel(sim.hass, sim.panel)
    sim.clear()
    result = await sim.call("alarm_arm_automatic", [_HOUSE], mode="away")
    assert result["areas"][0]["result"] == "armed"
    assert sim.writes() == [_arm_write()]
    assert sim.areas() == ("armed_away", "disarmed")
    assert sim.zone_map() == _INITIAL


async def test_panel_drops_arm_then_automatic_arms(sim_loader: _SimLoader) -> None:
    """When the panel drops an arm, automatic arming sends a new arm."""
    sim = await sim_loader(_sim_panel(armed=True))
    assert sim.areas() == ("armed_away", "disarmed")
    sim.panel.set_area(1, arm_state="DISARMED")
    await settle_panel(sim.hass, sim.panel)
    sim.clear()
    result = await sim.call("alarm_arm_automatic", [_HOUSE], mode="home")
    assert result["areas"][0]["result"] == "armed"
    assert sim.writes() == [_arm_write(1, "ARMED_STAY")]
    assert sim.areas() == ("armed_home", "disarmed")
    assert sim.zone_map() == {**_INITIAL, 1: True, 2: True}


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class ServiceDescriptionTest(unittest.TestCase):
    """Check the action descriptions."""

    def test_services_yaml_and_strings_match(self) -> None:
        """Both actions are declared, and arm automatic documents area bypass."""
        services = yaml.safe_load((_COMPONENT / "services.yaml").read_text())
        assert set(services) == {"alarm_arm_automatic", "zone_bypass"}
        assert services["zone_bypass"]["target"]["entity"]["domain"] == "binary_sensor"
        arm_description = services["alarm_arm_automatic"]["description"]
        assert "does not bypass zones" not in arm_description
        assert "bypassed before arming" in arm_description
        for name in ("strings.json", "translations/en.json"):
            strings = json.loads((_COMPONENT / name).read_text())["services"]
            assert set(strings) == {"alarm_arm_automatic", "zone_bypass"}
            description = strings["alarm_arm_automatic"]["description"]
            assert "does not bypass zones" not in description
            assert "bypassed before arming" in description
            assert set(strings["zone_bypass"]["fields"]) == {"code", "bypass"}


def _wrapped(err: Exception) -> HomeAssistantError:
    """Wrap a library error the way the hub does."""
    wrapped = HomeAssistantError(str(err))
    wrapped.__cause__ = err
    return wrapped
