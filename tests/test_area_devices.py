# ruff: noqa: S101, TC002, PLR2004, ARG001
"""
Tests for E2 per-area devices.

The area device placement, full-snapshot, removal and service-target tests run on
a loaded entry against an in-process SimulatedPanel (panel_simulator or a panel
built by _zones_panel) and assert on the device and entity registries. The entry
stores the discovery MAC so device identifiers keep the panel MAC key, because
SimulatedPanel reports no MAC. test_new_area_after_setup_creates_device stays
hand-built until the simulator can change its inventory at runtime (G8, #249).
test_zone_waits_for_its_area_device stays hand-built because SimulatedPanel always
reports a fresh snapshot, so it cannot produce the stale snapshot that makes a
zone wait for its area. The area_device_info and device_info_for_zone unit tests
stay hand-built because they pass snapshots straight to those helpers, including
the MAC and entry-id identity tiers and a missing coordinator snapshot.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack
import dataclasses
from types import MappingProxyType
from unittest.mock import MagicMock

from elke27_lib import AreaState, ZoneState
from elke27_lib.testing import SimulatedArea, SimulatedPanel, SimulatedZone
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.elke27 import async_remove_config_entry_device
from custom_components.elke27.const import CONF_PANEL_MAC, DOMAIN
from custom_components.elke27.entity import (
    area_device_identifier,
    area_device_info,
    area_has_device,
    area_id_from_device_identifier,
    device_info_for_zone,
    entry_identity_key,
    zone_entity_name,
)
from custom_components.elke27.services import _entity_ids_from_service_call
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import device_registry as dr, entity_registry as er
from tests.conftest import (
    PANEL_MAC,
    ClientHarness,
    panel_snapshot,
    simulated_panel_client,
)

KEY = "00:11:22:33:44:55"


def _store_panel_mac(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Store the discovery MAC, since SimulatedPanel reports no MAC."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PANEL_MAC: PANEL_MAC.replace(":", "")}
    )


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    _store_panel_mac(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _device(hass: HomeAssistant, identifier: str) -> dr.DeviceEntry | None:
    devices = dr.async_get(hass).async_get_devices(identifiers={(DOMAIN, identifier)})
    return devices[0] if devices else None


type UsePanel = Callable[[SimulatedPanel], SimulatedPanel]


@pytest.fixture
def use_panel() -> Iterator[UsePanel]:
    """Return a function that connects the hub to a panel for this test."""
    with ExitStack() as stack:

        def use(panel: SimulatedPanel) -> SimulatedPanel:
            stack.enter_context(simulated_panel_client(panel))
            return panel

        yield use


def _zones_panel(zones: dict[int, SimulatedZone]) -> SimulatedPanel:
    """Return a SimulatedPanel with area 1 "House" and the given zones."""
    return SimulatedPanel(areas={1: SimulatedArea(name="House")}, zones=zones)


def _with_areas(
    snapshot: object, areas: dict[int, AreaState], **kwargs: object
) -> object:
    return dataclasses.replace(snapshot, areas=MappingProxyType(areas), **kwargs)  # type: ignore[type-var]


async def test_area_device_and_entity_placement(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    use_panel: UsePanel,
) -> None:
    """Area panel and its zones sit on the area device; the rest on the panel."""
    use_panel(
        _zones_panel(
            {
                1: SimulatedZone(name="Front Door"),
                2: SimulatedZone(name="Shed", area_id=None),
                3: SimulatedZone(name="Gate", area_id=7),
            }
        )
    )
    await _setup(hass, mock_config_entry)

    panel = _device(hass, KEY)
    area = _device(hass, f"{KEY}:area:1")
    assert panel is not None
    assert area is not None
    assert area.name == "House"
    assert area.model == "Area"
    assert area.via_device_id == panel.id
    assert area.connections == set()

    registry = er.async_get(hass)
    alarm = registry.async_get("alarm_control_panel.house")
    assert alarm is not None
    assert alarm.unique_id == f"{KEY}:1"
    assert alarm.device_id == area.id
    state = hass.states.get("alarm_control_panel.house")
    assert state is not None
    assert state.name == "House"

    front = registry.async_get("binary_sensor.house_front_door")
    assert front is not None
    assert front.unique_id == f"{KEY}:1"
    assert front.device_id == area.id
    for unique_id in (f"{KEY}:2", f"{KEY}:3"):
        entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, unique_id)
        assert entity_id is not None
        entity = registry.async_get(entity_id)
        assert entity is not None
        assert entity.device_id == panel.id

    others = [
        entity
        for entity in er.async_entries_for_config_entry(
            registry, mock_config_entry.entry_id
        )
        if entity.domain not in ("alarm_control_panel", "binary_sensor")
    ]
    assert others
    assert all(entity.device_id == panel.id for entity in others)


async def test_zone_waits_for_its_area_device(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: ClientHarness
) -> None:
    """A zone whose area is missing from a stale snapshot waits for the area."""
    garage = ZoneState(zone_id=4, name="Garage Door", area_id=2, open=False)
    mock_client.snapshot = dataclasses.replace(
        panel_snapshot(),
        stale=True,
        zones=MappingProxyType({4: garage}),
    )
    await _setup(hass, mock_config_entry)
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("binary_sensor", DOMAIN, f"{KEY}:4") is None

    coordinator = mock_config_entry.runtime_data.coordinator
    snapshot = _with_areas(
        coordinator.data,
        {
            **coordinator.data.areas,
            2: AreaState(area_id=2, name="Garage"),
        },
        stale=False,
    )
    coordinator.async_set_updated_data(snapshot)
    await hass.async_block_till_done()

    entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, f"{KEY}:4")
    assert entity_id is not None
    entity = registry.async_get(entity_id)
    assert entity is not None
    area = _device(hass, f"{KEY}:area:2")
    assert area is not None
    assert entity.device_id == area.id


async def test_zone_on_panel_device_when_snapshot_full(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    use_panel: UsePanel,
) -> None:
    """A full snapshot without the zone's area puts the zone on the panel device."""
    use_panel(_zones_panel({3: SimulatedZone(name="Gate", area_id=7)}))
    await _setup(hass, mock_config_entry)
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, f"{KEY}:3")
    assert entity_id is not None
    entity = registry.async_get(entity_id)
    assert entity is not None
    panel = _device(hass, KEY)
    assert panel is not None
    assert entity.device_id == panel.id


async def test_new_area_after_setup_creates_device(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: ClientHarness
) -> None:
    """An area that appears after setup gets its own device via the listener."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator
    snapshot = _with_areas(
        mock_client.snapshot,
        {1: AreaState(area_id=1, name="House"), 2: AreaState(area_id=2, name=None)},
    )
    coordinator.async_set_updated_data(snapshot)
    await hass.async_block_till_done()
    area = _device(hass, f"{KEY}:area:2")
    assert area is not None
    assert area.name == "Area 2"
    assert hass.states.get("alarm_control_panel.area_2") is not None


@pytest.mark.usefixtures("panel_simulator")
async def test_remove_config_entry_device(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """Only an area device the panel no longer reports can be deleted."""
    await _setup(hass, mock_config_entry)
    registry = dr.async_get(hass)
    gone = registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, f"{KEY}:area:5")},
    )
    live = _device(hass, f"{KEY}:area:1")
    panel = _device(hass, KEY)
    assert live is not None
    assert panel is not None
    assert await async_remove_config_entry_device(hass, mock_config_entry, gone)
    assert not await async_remove_config_entry_device(hass, mock_config_entry, live)
    assert not await async_remove_config_entry_device(hass, mock_config_entry, panel)

    coordinator = mock_config_entry.runtime_data.coordinator
    coordinator.data = _with_areas(coordinator.data, {})
    assert not await async_remove_config_entry_device(hass, mock_config_entry, gone)


@pytest.mark.usefixtures("panel_simulator")
async def test_setup_keeps_unlisted_area_device(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """Setup never detaches area devices; the user removes stale ones."""
    mock_config_entry.add_to_hass(hass)
    _store_panel_mac(hass, mock_config_entry)
    registry = dr.async_get(hass)
    stale = registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, f"{KEY}:area:9")},
    )
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(stale.id) is not None
    assert await async_remove_config_entry_device(hass, mock_config_entry, stale)


def _coordinator(hass: HomeAssistant, snapshot: object) -> MagicMock:
    coordinator = MagicMock()
    coordinator.hass = hass
    coordinator.data = snapshot
    coordinator.panel_name = None
    return coordinator


def _bare_entry(entry_id: str = "entry-1") -> MagicMock:
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.title = "Panel"
    entry.data = {}
    return entry


async def test_area_device_info_entry_id_tier(hass: HomeAssistant) -> None:
    """With no MAC or serial, area devices hang off the entry id identity."""
    snapshot = dataclasses.replace(
        panel_snapshot(), panel=dataclasses.replace(panel_snapshot().panel, mac=None)
    )
    coordinator = _coordinator(hass, snapshot)
    entry = _bare_entry()
    assert entry_identity_key(coordinator, entry) == "entry-1"
    info = area_device_info(coordinator, entry, 3, AreaState(area_id=3, name=None))
    assert info["identifiers"] == {(DOMAIN, "entry-1:area:3")}
    assert info["via_device_id"] == coordinator.panel_device_id
    assert info["name"] == "Area 3"


async def test_area_device_info_mac_tier(hass: HomeAssistant) -> None:
    """MAC tier key for the identifier; linked by panel device id."""
    coordinator = _coordinator(hass, panel_snapshot())
    info = area_device_info(
        coordinator, _bare_entry(), 1, AreaState(area_id=1, name="House")
    )
    assert info["identifiers"] == {(DOMAIN, f"{KEY}:area:1")}
    assert info["via_device_id"] == coordinator.panel_device_id
    assert info["name"] == "House"


async def test_zone_device_fallbacks(hass: HomeAssistant) -> None:
    """Zones without a known area use the panel device."""
    coordinator = _coordinator(hass, panel_snapshot())
    entry = _bare_entry()
    for area_id in (None, 0, 42):
        zone = ZoneState(zone_id=1, name="Z", area_id=area_id)
        info = device_info_for_zone(coordinator, entry, zone)
        assert info["identifiers"] == {(DOMAIN, KEY)}
    coordinator.data = None
    info = device_info_for_zone(coordinator, entry, ZoneState(zone_id=1, area_id=1))
    assert info["identifiers"] == {(DOMAIN, "entry-1")}


def test_q2_every_reported_area_has_device() -> None:
    """Q2 default: every area in snapshot.areas gets a device, no others."""
    snapshot = panel_snapshot()
    assert area_has_device(snapshot, 1)
    assert not area_has_device(snapshot, 2)
    assert not area_has_device(snapshot, 0)
    assert not area_has_device(snapshot, None)
    assert not area_has_device(None, 1)


def test_q3_zone_name_kept_verbatim() -> None:
    """Q3 default: a leading area name is not stripped from the zone name."""
    assert zone_entity_name("Garage Garage door", "Garage") == "Garage Garage door"
    assert zone_entity_name("Garage", "Garage") == "Garage"


def test_area_identifier_round_trip() -> None:
    """Identifiers parse back to the area only for this entry's key."""
    identifier = area_device_identifier(KEY, 4)
    assert identifier == f"{KEY}:area:4"
    assert area_id_from_device_identifier(KEY, identifier) == 4
    assert area_id_from_device_identifier(KEY, KEY) is None
    assert area_id_from_device_identifier(KEY, f"{KEY}:zone:4") is None
    assert area_id_from_device_identifier(KEY, f"{KEY}:area:x") is None
    assert area_id_from_device_identifier(KEY, f"{KEY}:area:\u00b2") is None
    assert area_id_from_device_identifier("other", identifier) is None


@pytest.mark.usefixtures("panel_simulator")
async def test_area_device_service_target_filters_platform(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """An area-device target yields only the service's own platform."""
    await _setup(hass, mock_config_entry)
    area = _device(hass, f"{KEY}:area:1")
    assert area is not None
    call = ServiceCall(hass, DOMAIN, "zone_bypass", {"device_id": [area.id]})
    assert _entity_ids_from_service_call(hass, call, Platform.BINARY_SENSOR) == [
        "binary_sensor.house_front_door"
    ]
    assert _entity_ids_from_service_call(hass, call, Platform.ALARM_CONTROL_PANEL) == [
        "alarm_control_panel.house"
    ]
    named = ServiceCall(
        hass, DOMAIN, "zone_bypass", {"entity_id": ["alarm_control_panel.house"]}
    )
    assert _entity_ids_from_service_call(hass, named, Platform.BINARY_SENSOR) == [
        "alarm_control_panel.house"
    ]


@pytest.mark.usefixtures("panel_simulator")
async def test_cleanup_and_delete_route_through_area_has_device(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The delete check follows area_has_device (one Q2 switch)."""
    mock_config_entry.add_to_hass(hass)
    _store_panel_mac(hass, mock_config_entry)
    registry = dr.async_get(hass)
    unlisted = registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, f"{KEY}:area:9")},
    )
    answer = {"value": True}
    calls: list[int | None] = []

    def _fake(snapshot: object, area_id: int | None) -> bool:
        calls.append(area_id)
        return answer["value"]

    monkeypatch.setattr("custom_components.elke27.area_has_device", _fake)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(unlisted.id) is not None
    calls.clear()
    assert not await async_remove_config_entry_device(hass, mock_config_entry, unlisted)
    assert 9 in calls

    live = _device(hass, f"{KEY}:area:1")
    assert live is not None
    answer["value"] = False
    calls.clear()
    assert await async_remove_config_entry_device(hass, mock_config_entry, live)
    assert calls == [1]


async def test_area_device_info_links_by_panel_device_id(hass: HomeAssistant) -> None:
    """Area devices link by the panel device id."""
    coordinator = _coordinator(hass, panel_snapshot())
    coordinator.panel_device_id = "panel-device-id"
    info = area_device_info(
        coordinator, _bare_entry(), 1, AreaState(area_id=1, name="House")
    )
    assert info["via_device_id"] == "panel-device-id"
    assert "via_device" not in info
