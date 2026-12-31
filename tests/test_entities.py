# ruff: noqa: S101 -- asserts are the contract under test
"""
Tests for Elke27 entities.

The area and zone tests named in #249 Phase 1d (ready_status,
area-scoped attributes, zone definition) run on a loaded entry against the
in-process SimulatedPanel (entities_panel) and assert on Home Assistant state.

Arm-state mapping, including an unknown arm mode (unknown arm_state strings)
and triggered, is covered through Home Assistant in tests/test_alarm_services.py.
The missing-field tests (test_missing_area,
test_missing_area_attributes, test_unknown_open_state, test_no_zone_definition)
stay hand-built because SimulatedPanel always reports every configured area and
zone with a known open state and a definition. The delay tests stay hand-built
until the simulator can script ee_timer and a lagging arm_cmd_state (#249).
test_definition_name_wins_over_zone_name and
test_faulted_zone_definition_name_wins_over_zone_name stay hand-built because
SimulatedPanel gives each zone definition the zone's own name, so the names
cannot differ there.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib.util
from pathlib import Path
import sys
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
import unittest
from unittest.mock import AsyncMock, MagicMock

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
        LightState,
        PanelInfo,
        PanelSnapshot,
        ThermostatState,
        ZoneDefinition,
        ZoneState,
    )
    from elke27_lib.testing import SimulatedArea, SimulatedPanel, SimulatedZone
    from elke27_lib.types import DelayStateEntry, DelayStateExit, DelayStateNone

    from custom_components.elke27.alarm_control_panel import (
        Elke27AreaAlarmControlPanel,
        _area_state_to_ha,
    )
    from custom_components.elke27.arming import (
        ZoneBypassFailedError,
        area_faulted_zones,
    )
    from custom_components.elke27.binary_sensor import Elke27ZoneBinarySensor
    from custom_components.elke27.climate import Elke27Thermostat
    from custom_components.elke27.entity import (
        device_info_for_entry,
        get_panel_field,
        panel_display_name,
    )
    from custom_components.elke27.light import Elke27Light
    from homeassistant.components.alarm_control_panel import (
        AlarmControlPanelEntity,
        AlarmControlPanelEntityFeature,
        AlarmControlPanelState,
    )
    from homeassistant.components.binary_sensor import BinarySensorDeviceClass
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, format_mac
    from tests.conftest import (
        PANEL_MAC,
        settle_panel,
        setup_entry,
        simulated_panel_client,
    )

    if TYPE_CHECKING:
        from collections.abc import Iterator

        from pytest_homeassistant.common import MockConfigEntry

        from homeassistant.core import HomeAssistant


def _snapshot(**kwargs: Any) -> Any:
    values = {
        key: MappingProxyType(value) if isinstance(value, dict) else value
        for key, value in kwargs.items()
    }
    values.setdefault("panel", PanelInfo(mac=PANEL_MAC))
    return dataclasses.replace(PanelSnapshot.empty(), **values)


def _coordinator(snapshot: Any) -> Any:
    coordinator = MagicMock()
    coordinator.data = snapshot
    return coordinator


def _hub() -> Any:
    hub = MagicMock()
    hub.panel_name = None
    hub.is_ready = True
    hub.async_set_zone_bypass = AsyncMock(return_value=True)
    hub.async_arm_area = AsyncMock(return_value=True)
    # No live client snapshot: the entity falls back to the coordinator copy.
    hub.get_snapshot = MagicMock(return_value=None)
    locks: dict[int, asyncio.Lock] = {}
    hub.area_arm_lock = MagicMock(
        side_effect=lambda area_id: locks.setdefault(area_id, asyncio.Lock())
    )

    async def _bypass_faulted(area_id: int, snapshot: Any, pin: str | None) -> None:
        for zone in area_faulted_zones(snapshot, area_id):
            bypassed = await hub.async_set_zone_bypass(
                zone.zone_id, bypassed=True, pin=pin
            )
            if not bypassed:
                raise ZoneBypassFailedError(zone, "bypass was not acknowledged.")

    hub.async_bypass_faulted_zones = AsyncMock(side_effect=_bypass_faulted)
    return hub


def _bound(coordinator: Any, snapshot: Any) -> Any:
    """Give the coordinator (which now also sends commands) its data."""
    coordinator.data = snapshot
    return coordinator


def _entry() -> Any:
    entry = MagicMock()
    entry.data = {"host": "192.0.2.10"}
    entry.title = "Panel"
    entry.unique_id = None
    entry.entry_id = "entry-1"
    return entry


def _two_area_snapshot() -> Any:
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
        zone_definitions={
            2: ZoneDefinition(zone_id=2, name="Rear Door", definition="BURG EE DELAY"),
        },
    )


def _area_entity(snapshot: Any, hub: Any, area_id: int = 1) -> Any:
    return Elke27AreaAlarmControlPanel(
        _bound(hub, snapshot), _entry(), area_id, snapshot.areas[area_id]
    )


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class AlarmEntityTest(unittest.IsolatedAsyncioTestCase):
    """Test the area alarm control panel."""

    async def test_custom_bypass_only_bypasses_zones_in_area(self) -> None:
        """Only open, non-bypassed zones in this area are bypassed, then arm away."""
        hub = _hub()
        entity = _area_entity(_two_area_snapshot(), hub)
        await entity.async_alarm_arm_custom_bypass("0123")
        bypassed = [call.args[0] for call in hub.async_set_zone_bypass.await_args_list]
        assert bypassed == [1, 2]
        for call in hub.async_set_zone_bypass.await_args_list:
            assert call.kwargs == {"bypassed": True, "pin": "0123"}
        hub.async_arm_area.assert_awaited_once_with(1, ArmMode.ARMED_AWAY, "0123")

    async def test_custom_bypass_failure_stops_arming(self) -> None:
        """An unacknowledged bypass raises and the area is not armed."""
        hub = _hub()
        hub.async_set_zone_bypass.return_value = False
        entity = _area_entity(_two_area_snapshot(), hub)
        with pytest.raises(ZoneBypassFailedError):
            await entity.async_alarm_arm_custom_bypass("1234")
        assert hub.async_set_zone_bypass.await_count == 1
        hub.async_arm_area.assert_not_called()

    def test_arm_night_feature_flag(self) -> None:
        """ARM_NIGHT is advertised only when night_arm_supported is True."""
        for night_arm_supported, expects_night in ((True, True), (False, False)):
            base = _two_area_snapshot()
            area = dataclasses.replace(
                base.areas[1], night_arm_supported=night_arm_supported
            )
            snapshot = dataclasses.replace(
                base, areas=MappingProxyType({**base.areas, 1: area})
            )
            entity = _area_entity(snapshot, _hub())
            has_night = bool(
                entity.supported_features & AlarmControlPanelEntityFeature.ARM_NIGHT
            )
            assert has_night is expects_night
            assert entity.supported_features & AlarmControlPanelEntityFeature.ARM_AWAY
            assert entity.supported_features & AlarmControlPanelEntityFeature.ARM_HOME
            assert (
                entity.supported_features
                & AlarmControlPanelEntityFeature.ARM_CUSTOM_BYPASS
            )

    async def test_arm_night_sends_armed_night(self) -> None:
        """Arm night is implemented and calls the hub with ARMED_NIGHT."""
        hub = _hub()
        base = _two_area_snapshot()
        area = dataclasses.replace(base.areas[1], night_arm_supported=True)
        snapshot = dataclasses.replace(
            base, areas=MappingProxyType({**base.areas, 1: area})
        )
        entity = _area_entity(snapshot, hub)
        assert (
            type(entity).async_alarm_arm_night
            is not AlarmControlPanelEntity.async_alarm_arm_night
        )
        await entity.async_alarm_arm_night("1234")
        hub.async_arm_area.assert_awaited_once_with(1, ArmMode.ARMED_NIGHT, "1234")

    def test_missing_area_attributes(self) -> None:
        """A missing area reports every attribute as None."""
        snapshot = _two_area_snapshot()
        entity = _area_entity(snapshot, _hub())
        entity.coordinator.data = dataclasses.replace(
            snapshot, areas=MappingProxyType({})
        )
        assert entity.extra_state_attributes == {
            "ready": None,
            "ready_status": None,
            "faulted_zone_ids": None,
            "faulted_zones": None,
        }

    def test_exit_delay_shows_arming(self) -> None:
        """Exit delay (disarmed with pending arm) maps to ARMING."""
        area = AreaState(
            area_id=1,
            arm_mode=ArmMode.DISARMED,
            arm_cmd_mode=ArmMode.ARMED_AWAY,
            ee_timer=45,
            alarm_zone="",
            delay_state=DelayStateExit(seconds=45),
        )
        assert area.arming
        assert _area_state_to_ha(area) is AlarmControlPanelState.ARMING

    def test_entry_delay_shows_pending(self) -> None:
        """Entry delay while armed maps to PENDING."""
        area = AreaState(
            area_id=1,
            arm_mode=ArmMode.ARMED_AWAY,
            ee_timer=30,
            alarm_zone="001",
            delay_state=DelayStateEntry(seconds=30, zone="001"),
        )
        assert area.entry_delay
        assert _area_state_to_ha(area) is AlarmControlPanelState.PENDING

    def test_night_exit_delay_shows_arming(self) -> None:
        """Exit delay toward night arm maps to ARMING."""
        area = AreaState(
            area_id=1,
            arm_mode=ArmMode.DISARMED,
            arm_cmd_mode=ArmMode.ARMED_NIGHT,
            ee_timer=45,
            alarm_zone="",
            delay_state=DelayStateExit(seconds=45),
        )
        assert area.arming
        assert _area_state_to_ha(area) is AlarmControlPanelState.ARMING

    def test_arming_transitions_to_armed_away(self) -> None:
        """The entity leaves ARMING when the snapshot reports fully armed away."""
        base = _two_area_snapshot()
        arming = dataclasses.replace(
            base,
            areas=MappingProxyType(
                {
                    **base.areas,
                    1: AreaState(
                        area_id=1,
                        name="House",
                        arm_mode=ArmMode.DISARMED,
                        arm_cmd_mode=ArmMode.ARMED_AWAY,
                        ee_timer=12,
                        alarm_zone="",
                        delay_state=DelayStateExit(seconds=12),
                    ),
                }
            ),
        )
        entity = _area_entity(arming, _hub())
        assert entity.alarm_state is AlarmControlPanelState.ARMING
        armed = dataclasses.replace(
            arming,
            areas=MappingProxyType(
                {
                    **arming.areas,
                    1: dataclasses.replace(
                        arming.areas[1],
                        arm_mode=ArmMode.ARMED_AWAY,
                        arm_cmd_mode=None,
                        ee_timer=None,
                        alarm_zone=None,
                        delay_state=DelayStateNone(),
                    ),
                }
            ),
        )
        entity.coordinator.data = armed
        assert entity.alarm_state is AlarmControlPanelState.ARMED_AWAY

    def test_missing_area(self) -> None:
        """A missing area has no state; only the link decides availability."""
        snapshot = _two_area_snapshot()
        entity = _area_entity(snapshot, _hub())
        entity.coordinator.data = dataclasses.replace(
            snapshot, areas=MappingProxyType({})
        )
        assert entity.alarm_state is None
        assert entity.available


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class LightEntityTest(unittest.TestCase):
    """Test the light entity."""

    def _light(self, light: Any) -> Any:
        snapshot = _snapshot(lights={light.light_id: light})
        return Elke27Light(_bound(_hub(), snapshot), _entry(), light.light_id, light)

    def test_is_on_uses_state(self) -> None:
        """is_on follows LightState.state, even without a level."""
        assert self._light(LightState(light_id=1, state=True)).is_on is True
        assert self._light(LightState(light_id=1, state=False, level=50)).is_on is False

    def test_is_on_falls_back_to_level(self) -> None:
        """Without a state, a non-zero level means on."""
        assert self._light(LightState(light_id=1, level=30)).is_on is True
        assert self._light(LightState(light_id=1, level=0)).is_on is False
        assert self._light(LightState(light_id=1)).is_on is None

    def test_level_without_state(self) -> None:
        """Without a state, is_on and brightness follow the typed level alone."""
        cases = ((0, False, 0), (1, True, 3), (100, True, 255), (None, None, None))
        for level, is_on, brightness in cases:
            light = self._light(LightState(light_id=1, level=level))
            assert (light.is_on, light.brightness) == (is_on, brightness), level

    def test_brightness_from_panel_level(self) -> None:
        """Panel level 0-100 maps to HA brightness 0-255 (#91; read 100 is full)."""
        for level, brightness in ((100, 255), (50, 128), (10, 26), (1, 3), (0, 0)):
            light = self._light(LightState(light_id=1, state=True, level=level))
            assert light.brightness == brightness, level
        full = self._light(LightState(light_id=1, state=True, level=100))
        over = self._light(LightState(light_id=1, state=True, level=150))
        assert over.brightness == full.brightness

    def _sent_level(self, **kwargs: Any) -> int:
        """Turn the light on through the entity; return the level it sent."""
        hub = _hub()
        hub.async_set_light = AsyncMock(return_value=True)
        snapshot = _snapshot(lights={1: LightState(light_id=1, state=False, level=0)})
        light = Elke27Light(_bound(hub, snapshot), _entry(), 1, snapshot.lights[1])
        asyncio.run(light.async_turn_on(**kwargs))
        hub.async_set_light.assert_awaited_once()
        assert hub.async_set_light.await_args.kwargs["state"] is True
        return hub.async_set_light.await_args.kwargs["level"]

    def test_turn_on_sends_panel_level(self) -> None:
        """An explicit HA brightness maps to panel level 1-99; full sends 99 (#99)."""
        cases = ((255, 99), (128, 50), (26, 10), (1, 1))
        for brightness, level in cases:
            assert self._sent_level(brightness=brightness) == level, brightness

    def test_turn_on_without_brightness_restores_last_level(self) -> None:
        """On with no brightness sends 100: the panel restores the last level (#99)."""
        restore_last_level = 100
        assert self._sent_level() == restore_last_level

    def test_every_level_round_trips(self) -> None:
        """Panel level -> HA brightness -> turn_on sends the same level, for 1-99."""
        for level in range(1, 100):
            light = self._light(LightState(light_id=1, state=True, level=level))
            assert self._sent_level(brightness=light.brightness) == level, level


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class ClimateEntityTest(unittest.TestCase):
    """Test the climate entity."""

    def _climate(self, tstat: Any) -> Any:
        snapshot = _snapshot(thermostats={tstat.tstat_id: tstat})
        return Elke27Thermostat(
            _bound(_hub(), snapshot), _entry(), tstat.tstat_id, tstat
        )

    def test_current_humidity(self) -> None:
        """current_humidity comes from ThermostatState.humidity."""
        humidity = 45
        assert (
            self._climate(
                ThermostatState(tstat_id=1, humidity=humidity)
            ).current_humidity
            == humidity
        )
        fractional_humidity = 41.5
        assert (
            self._climate(
                ThermostatState(tstat_id=1, humidity=fractional_humidity)
            ).current_humidity
            == fractional_humidity
        )

    def test_current_humidity_missing(self) -> None:
        """No reading, or 0 (no sensor), is unknown."""
        assert self._climate(ThermostatState(tstat_id=1)).current_humidity is None
        assert (
            self._climate(ThermostatState(tstat_id=1, humidity=0)).current_humidity
            is None
        )


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class ZoneEntityTest(unittest.TestCase):
    """Test the zone binary sensor."""

    def test_definition_name_wins_over_zone_name(self) -> None:
        """The zone entity is named from its ZoneDefinition, not the raw zone name."""
        assert self._perimeter_zone(open_state=True).name == "Patio Door"

    def test_faulted_zone_definition_name_wins_over_zone_name(self) -> None:
        """Area faulted_zones list the ZoneDefinition name, not the raw zone name."""
        attrs = _area_entity(_two_area_snapshot(), _hub()).extra_state_attributes
        assert attrs["faulted_zones"] == ["Front Door", "Rear Door"]

    def _perimeter_zone(self, *, open_state: bool) -> Any:
        zone = ZoneState(zone_id=3, name="Patio", open=open_state)
        definition = ZoneDefinition(
            zone_id=3,
            name="Patio Door",
            definition="BURG PERIM INST",
            zone_type="Door",
        )
        snapshot = _snapshot(zones={3: zone}, zone_definitions={3: definition})
        return Elke27ZoneBinarySensor(
            _bound(_hub(), snapshot), _entry(), 3, zone, definition
        )

    def _registry_entry(self, device_class: str | None) -> Any:
        return MagicMock(spec=er.RegistryEntry, device_class=device_class)

    def test_show_as_device_class_leaves_icon_to_home_assistant(self) -> None:
        """A "Show as" device class drops our icon in favor of HA's state icons."""
        for open_state in (True, False):
            entity = self._perimeter_zone(open_state=open_state)
            entity.registry_entry = self._registry_entry(BinarySensorDeviceClass.DOOR)
            assert entity.icon is None

    def test_every_show_as_device_class_leaves_icon_to_home_assistant(self) -> None:
        """Any "Show as" choice, not only Door, drops our icon for open and closed."""
        for device_class in BinarySensorDeviceClass:
            for open_state in (True, False):
                with self.subTest(device_class=device_class, open_state=open_state):
                    entity = self._perimeter_zone(open_state=open_state)
                    entity.registry_entry = self._registry_entry(device_class)
                    assert entity.icon is None

    def test_without_show_as_keeps_definition_icons(self) -> None:
        """With no "Show as" choice the definition icons still follow state."""
        for registry_entry in (None, self._registry_entry(None)):
            for open_state, icon in (
                (True, "mdi:window-open"),
                (False, "mdi:window-closed"),
            ):
                entity = self._perimeter_zone(open_state=open_state)
                entity.registry_entry = registry_entry
                assert entity.icon == icon

    def test_unknown_open_state(self) -> None:
        """A zone with open=None stays unknown, not closed."""
        zone = ZoneState(zone_id=9, name="Garage", open=None)
        definition = ZoneDefinition(
            zone_id=9,
            name="Garage Door",
            definition="BURG EE DELAY",
            zone_type="Door",
        )
        snapshot = _snapshot(zones={9: zone}, zone_definitions={9: definition})
        entity = Elke27ZoneBinarySensor(
            _bound(_hub(), snapshot), _entry(), 9, zone, definition
        )
        assert entity.is_on is None
        assert entity.is_on is not False
        assert entity.icon is None

    def test_no_zone_definition(self) -> None:
        """Without a ZoneDefinition, fall back to the zone name and no device class."""
        zone = ZoneState(zone_id=8, name="Hall", open=False)
        snapshot = _snapshot(zones={8: zone})
        entity = Elke27ZoneBinarySensor(
            _bound(_hub(), snapshot), _entry(), 8, zone, None
        )
        assert entity.name == "Hall"
        assert entity.device_class is None
        assert entity.icon is None
        assert entity.is_on is False


@unittest.skipUnless(_HAS_DEPS, "homeassistant and elke27 are required")
class PanelEntityHelpersTest(unittest.TestCase):
    """Test panel helpers that read typed snapshot fields."""

    def test_panel_display_name_and_device_info(self) -> None:
        """Names and device info come from snapshot.panel and the coordinator."""
        snapshot = _snapshot(
            panel=PanelInfo(
                mac="aa:bb:cc:dd:ee:ff",
                serial="S1",
                model="E27",
                firmware="1.2",
                panel_name="Main",
            )
        )
        hub = _hub()
        hub.panel_name = "Override"
        entry = _entry()
        assert panel_display_name(snapshot, hub, entry) == "Override"
        hub.panel_name = None
        assert panel_display_name(snapshot, hub, entry) == "Main"
        info = device_info_for_entry(_bound(hub, snapshot), entry)
        assert info.serial_number == "S1"
        assert info.model == "E27"
        assert info.sw_version == "1.2"
        assert info.connections == {
            (CONNECTION_NETWORK_MAC, format_mac("aa:bb:cc:dd:ee:ff")),
        }


AREA = "alarm_control_panel.house"
GARAGE = "alarm_control_panel.garage"
FRONT_DOOR = "binary_sensor.house_front_door"
CLOSED = "binary_sensor.house_closed"


@pytest.fixture
def entities_panel() -> Iterator[SimulatedPanel]:
    """Two areas and zones mirroring _two_area_snapshot(), minus its unassigned zone."""
    panel = SimulatedPanel(
        areas={
            1: SimulatedArea(name="House", ready=False),
            2: SimulatedArea(name="Garage"),
        },
        zones={
            1: SimulatedZone(name="Front Door", open=True),
            2: SimulatedZone(name="Back Door", open=True, definition="BURG EE DELAY"),
            3: SimulatedZone(name="Bypassed", open=True, bypassed=True),
            4: SimulatedZone(name="Garage Door", area_id=2, open=True),
            6: SimulatedZone(name="Closed"),
        },
    )
    with simulated_panel_client(panel):
        yield panel


def _attrs(hass: HomeAssistant, entity_id: str) -> dict[str, Any]:
    state = hass.states.get(entity_id)
    assert state is not None
    return dict(state.attributes)


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


async def test_ready_status_attribute(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    entities_panel: SimulatedPanel,
) -> None:
    """Ready and ready_status follow the panel's area ready_status."""
    await setup_entry(hass, mock_config_entry)
    house = _attrs(hass, AREA)
    assert house["ready"] is False
    assert house["ready_status"] == "RDY_NOT"
    garage = _attrs(hass, GARAGE)
    assert garage["ready"] is True
    assert garage["ready_status"] == "RDY_AWAY"

    entities_panel.set_area(1, ready=True)
    await settle_panel(hass, entities_panel)
    house = _attrs(hass, AREA)
    assert house["ready"] is True
    assert house["ready_status"] == "RDY_AWAY"


async def test_attributes_are_area_scoped(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    entities_panel: SimulatedPanel,
) -> None:
    """Attributes list only this area's open, non-bypassed zones."""
    await setup_entry(hass, mock_config_entry)
    house = _attrs(hass, AREA)
    assert house["faulted_zone_ids"] == [1, 2]
    assert house["faulted_zones"] == ["Front Door", "Back Door"]
    garage = _attrs(hass, GARAGE)
    assert garage["faulted_zone_ids"] == [4]
    assert garage["faulted_zones"] == ["Garage Door"]

    entities_panel.set_zone(2, open=False)
    await settle_panel(hass, entities_panel)
    assert _attrs(hass, AREA)["faulted_zone_ids"] == [1]
    assert _attrs(hass, GARAGE)["faulted_zone_ids"] == [4]


async def test_definition_and_device_class_from_zone_definition(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    entities_panel: SimulatedPanel,
) -> None:
    """Definition, device class, icon and open state come from the panel's zone data."""
    await setup_entry(hass, mock_config_entry)
    front = _attrs(hass, FRONT_DOOR)
    assert _state(hass, FRONT_DOOR) == "on"
    assert front["definition"] == "BURG PERIM INST"
    assert front["device_class"] == "opening"
    assert front["icon"] == "mdi:window-open"
    assert front["bypassed"] is False
    assert front["trouble"] is None
    assert front["friendly_name"] == "House Front Door"

    back = _attrs(hass, "binary_sensor.house_back_door")
    assert back["definition"] == "BURG EE DELAY"
    assert back["icon"] == "mdi:door-open"

    closed = _attrs(hass, CLOSED)
    assert _state(hass, CLOSED) == "off"
    assert closed["icon"] == "mdi:window-closed"
    assert closed["trouble"] is False

    entities_panel.set_zone(6, open=True)
    await settle_panel(hass, entities_panel)
    assert _state(hass, CLOSED) == "on"

    entities_panel.set_zone(1, open=False)
    await settle_panel(hass, entities_panel)
    assert _state(hass, FRONT_DOOR) == "off"


_TYPED_PANEL = PanelInfo(
    mac="00:00:5e:00:53:00",
    model="E27",
    firmware="1.2.3",
    serial="1234567890",
    panel_name="Main Panel",
)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "Main Panel"),
        ("mac", "00:00:5e:00:53:00"),
        ("serial", "1234567890"),
        ("model", "E27"),
        ("firmware", "1.2.3"),
    ],
)
def test_get_panel_field_reads_typed_panel_info(field: str, value: str) -> None:
    """Each panel field comes from the matching PanelInfo attribute."""
    snapshot = _snapshot(panel=_TYPED_PANEL)
    assert get_panel_field(snapshot, None, field) == value


def test_get_panel_field_override_missing_snapshot_and_unknown_field() -> None:
    """A configured name wins, no snapshot gives None, an unknown field raises."""
    snapshot = _snapshot(panel=_TYPED_PANEL)
    assert get_panel_field(snapshot, "Configured", "name") == "Configured"
    assert get_panel_field(snapshot, "Configured", "mac") == "00:00:5e:00:53:00"
    assert get_panel_field(None, None, "serial") is None
    with pytest.raises(KeyError, match="color"):
        get_panel_field(snapshot, None, "color")


if __name__ == "__main__":
    unittest.main()
