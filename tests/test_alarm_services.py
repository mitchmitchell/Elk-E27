# ruff: noqa: S101 -- asserts are the contract under test
"""
Alarm panel service and state tests on a loaded entry.

Most tests drive a real elke27 client connected to the in-process
SimulatedPanel (panel_simulator) and assert on Home Assistant state.

From Tester's feature-map coverage pass (2026-10-17). The all-zero code test
pins #90 (fixed by #94).

The arming, pending and triggered cases of test_alarm_state_published_to_hass
and test_alarm_memory_not_exposed stay on hand-built state until
elke27_lib/testing.py can script ee_timer, arm_cmd_state, alarms, alrm_snd and
alarm_mem (#249).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from elke27_lib import AreaState, ArmMode
from elke27_lib.testing import SimulatedArea, SimulatedPanel, SimulatedZone
from elke27_lib.types import DelayStateEntry, DelayStateExit
import pytest

from homeassistant.const import ATTR_CODE, EVENT_STATE_CHANGED, STATE_UNAVAILABLE
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from tests.conftest import (
    FakeClient,
    Setup,
    command_result,
    settle_panel,
    setup_entry,
    simulated_panel_client,
    snapshot_with,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pytest_homeassistant_custom_component.common import MockConfigEntry

ALARM = "alarm_control_panel.house"
FRONT_DOOR = "binary_sensor.house_front_door"
HALL = "binary_sensor.house_hall"
CODE = "1234"


def _area(**kw: Any) -> AreaState:
    return AreaState(area_id=1, name="House", ready=kw.pop("ready", True), **kw)


def _state(hass: HomeAssistant, entity_id: str = ALARM) -> str:
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


def _bypassed(hass: HomeAssistant, entity_id: str) -> bool | None:
    state = hass.states.get(entity_id)
    assert state is not None
    return state.attributes.get("bypassed")


async def _call(hass: HomeAssistant, service: str, code: str | None = CODE) -> None:
    data: dict[str, Any] = {"entity_id": ALARM}
    if code is not None:
        data[ATTR_CODE] = code
    await hass.services.async_call("alarm_control_panel", service, data, blocking=True)


# --- Alarm state ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("area_kw", "expected"),
    [
        (
            {
                "arm_mode": ArmMode.DISARMED,
                "arm_cmd_mode": ArmMode.ARMED_AWAY,
                "ee_timer": 12,
                "alarm_zone": "",
                "delay_state": DelayStateExit(seconds=12),
            },
            "arming",
        ),
        (
            {
                "arm_mode": ArmMode.ARMED_AWAY,
                "ee_timer": 20,
                "alarm_zone": "005",
                "delay_state": DelayStateEntry(seconds=20, zone="005"),
            },
            "pending",
        ),
        ({"arm_mode": ArmMode.ARMED_AWAY, "alarm_active": True}, "triggered"),
        ({"arm_mode": ArmMode.DISARMED, "alarm_active": True}, "triggered"),
    ],
)
async def test_alarm_state_published_to_hass(
    hass: HomeAssistant, setup: Setup, area_kw: dict, expected: str
) -> None:
    """Area alarm flags and arm state map to the HA alarm state."""
    client = FakeClient(command_result(refresh=True))
    coordinator = await setup(client)
    snap = snapshot_with(client.snapshot, areas={1: _area(**area_kw)})
    client.snapshot = snap
    coordinator.async_set_updated_data(snap)
    await hass.async_block_till_done()
    assert _state(hass) == expected


@pytest.mark.parametrize(
    ("arm_state", "expected"),
    [
        ("DISARMED", "disarmed"),
        ("ARMED_AWAY", "armed_away"),
        ("ARMED_STAY", "armed_home"),
        ("ARMED_STAY_INST", "armed_night"),
        ("ARMED_NIGHT", "armed_night"),
        ("ARMED_VACATION", "armed_vacation"),
        ("ALARM_MEM", "unknown"),
        ("ARMED_SOMETHING_NEW", "unknown"),
    ],
)
async def test_alarm_state_from_panel_published_to_hass(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    panel_simulator: SimulatedPanel,
    arm_state: str,
    expected: str,
) -> None:
    """Plain arm states reported by the panel show up as the HA alarm state."""
    panel_simulator.set_area(1, arm_state=arm_state)
    await setup_entry(hass, mock_config_entry)
    assert _state(hass) == expected


@pytest.mark.parametrize(
    ("arm_state", "expected"),
    [
        ("DISARMED", "disarmed"),
        ("ARMED_STAY", "armed_home"),
        ("ARMED_AWAY", "armed_away"),
        ("ARMED_STAY_INST", "armed_night"),
        ("ARMED_NIGHT", "armed_night"),
        ("ARMED_VACATION", "armed_vacation"),
        ("ALARM_MEM", "unknown"),
        ("ARMED_SOMETHING_NEW", "unknown"),
    ],
)
async def test_every_doc_arm_state_string_reaches_hass(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    panel_simulator: SimulatedPanel,
    arm_state: str,
    expected: str,
) -> None:
    """Each documented area_get_status arm_state, mapped by the real library."""
    await setup_entry(hass, mock_config_entry)
    panel_simulator.set_area(1, arm_state=arm_state)
    await settle_panel(hass, panel_simulator)
    assert _state(hass) == expected


@pytest.mark.parametrize("alarm_memory", [True, False, None])
async def test_alarm_memory_not_exposed(
    hass: HomeAssistant, setup: Setup, *, alarm_memory: bool | None
) -> None:
    """alarm_memory from the area state is not published as an attribute."""
    client = FakeClient(command_result(refresh=True))
    coordinator = await setup(client)
    snap = snapshot_with(
        client.snapshot,
        areas={1: _area(arm_mode=ArmMode.DISARMED, alarm_memory=alarm_memory)},
    )
    client.snapshot = snap
    coordinator.async_set_updated_data(snap)
    await hass.async_block_till_done()
    state = hass.states.get(ALARM)
    assert state is not None
    assert "alarm_memory" not in state.attributes


# --- Arm custom bypass (not verified) ----------------------------------------


@pytest.fixture
def open_zone_panel() -> Iterator[SimulatedPanel]:
    """Area 1 "House" not ready, zone 1 "Front Door" open, zone 2 "Hall" closed."""
    panel = SimulatedPanel(
        areas={1: SimulatedArea(name="House", ready=False)},
        zones={
            1: SimulatedZone(name="Front Door", open=True),
            2: SimulatedZone(name="Hall"),
        },
    )
    with simulated_panel_client(panel):
        yield panel


async def test_custom_bypass_service_bypasses_open_zone_then_arms(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    open_zone_panel: SimulatedPanel,
) -> None:
    """alarm_arm_custom_bypass bypasses the open zone before the area arms."""
    await setup_entry(hass, mock_config_entry)
    assert _state(hass) == "disarmed"
    assert _state(hass, FRONT_DOOR) == "on"
    assert _bypassed(hass, FRONT_DOOR) is False
    assert _bypassed(hass, HALL) is False

    changes: list[tuple[str, str | None, bool | None]] = []

    @callback
    def _changed(event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        if new_state is None:
            return
        changes.append(
            (
                event.data["entity_id"],
                new_state.state,
                new_state.attributes.get("bypassed"),
            )
        )

    unsub = hass.bus.async_listen(EVENT_STATE_CHANGED, _changed)
    await _call(hass, "alarm_arm_custom_bypass")
    await settle_panel(hass, open_zone_panel)
    unsub()

    bypassed_at = next(
        i
        for i, (entity_id, _state_, bypassed) in enumerate(changes)
        if entity_id == FRONT_DOOR and bypassed is True
    )
    armed_at = next(
        i
        for i, (entity_id, state, _bypassed_) in enumerate(changes)
        if entity_id == ALARM and state == "armed_away"
    )
    assert bypassed_at < armed_at

    assert _bypassed(hass, FRONT_DOOR) is True
    assert _bypassed(hass, HALL) is False
    assert _state(hass) == "armed_away"


async def test_custom_bypass_rejects_non_numeric_code_before_send(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    panel_simulator: SimulatedPanel,
) -> None:
    """alarm_arm_custom_bypass rejects a non-numeric code."""
    await setup_entry(hass, mock_config_entry)
    with pytest.raises(ServiceValidationError):
        await _call(hass, "alarm_arm_custom_bypass", "12ab")
    await settle_panel(hass, panel_simulator)
    assert _state(hass) == "disarmed"
    assert _bypassed(hass, FRONT_DOOR) is False


# --- Disarm clears bypasses (not verified) -----------------------------------


async def test_disarm_of_bypassed_armed_area_follows_panel_state(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    panel_simulator: SimulatedPanel,
) -> None:
    """Disarming an armed area with a bypassed zone leaves it disarmed."""
    panel_simulator.set_area(1, arm_state="ARMED_AWAY")
    panel_simulator.set_zone(1, bypassed=True)
    await setup_entry(hass, mock_config_entry)
    assert _state(hass) == "armed_away"
    assert _bypassed(hass, FRONT_DOOR) is True

    await _call(hass, "alarm_disarm")
    await settle_panel(hass, panel_simulator)

    assert _state(hass) == "disarmed"


# --- Code validation (#90) ---------------------------------------------------


@pytest.mark.parametrize("code", ["0000", "000000"])
async def test_all_zero_code_rejected_before_send(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    panel_simulator: SimulatedPanel,
    code: str,
) -> None:
    """An all-zero code is rejected and the armed area stays armed (#90)."""
    await setup_entry(hass, mock_config_entry)
    await _call(hass, "alarm_arm_away")
    await settle_panel(hass, panel_simulator)
    assert _state(hass) == "armed_away"

    with pytest.raises(ServiceValidationError):
        await _call(hass, "alarm_disarm", code)
    await settle_panel(hass, panel_simulator)
    assert _state(hass) == "armed_away"


async def test_padded_numeric_code_is_stripped(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    panel_simulator: SimulatedPanel,
) -> None:
    """A numeric code padded with spaces is accepted for disarm."""
    await setup_entry(hass, mock_config_entry)
    await _call(hass, "alarm_arm_away")
    await settle_panel(hass, panel_simulator)
    assert _state(hass) == "armed_away"

    await _call(hass, "alarm_disarm", " 1234 ")
    await settle_panel(hass, panel_simulator)
    assert _state(hass) == "disarmed"


# --- Disarm while the link is down (#80: HA skips unavailable entities) ---------


async def test_disarm_after_link_drop_sends_nothing(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    panel_simulator: SimulatedPanel,
) -> None:
    """Disarm sent while the link is down does not reach the panel (#80)."""
    panel = panel_simulator
    await setup_entry(hass, mock_config_entry)
    await _call(hass, "alarm_arm_away")
    await settle_panel(hass, panel)
    assert _state(hass) == "armed_away"

    unavailable = asyncio.Event()
    reconnected = asyncio.Event()

    @callback
    def _changed(event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        if event.data["entity_id"] != ALARM or new_state is None:
            return
        if new_state.state == STATE_UNAVAILABLE:
            unavailable.set()
        elif unavailable.is_set():
            reconnected.set()

    unsub = hass.bus.async_listen(EVENT_STATE_CHANGED, _changed)
    panel.drop_link()
    await unavailable.wait()
    assert _state(hass) == STATE_UNAVAILABLE

    await _call(hass, "alarm_disarm")
    assert _state(hass) == STATE_UNAVAILABLE

    await reconnected.wait()
    await settle_panel(hass, panel)
    unsub()
    assert _state(hass) == "armed_away"
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
