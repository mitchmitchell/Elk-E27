"""
Every inventory platform follows the zone contract from #316 (#317).

The entry runs against real elke27 clients on in-process SimulatedPanels. A
router sends each reconnect to the next session, so a later session's
inventory can leave an id out. SimulatedPanel scripts areas and zones only, so
outputs, lights, locks and thermostats are added to each snapshot the client
returns, and to its inventory once the client stamps one.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
import logging
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from elke27_lib import LightState, LockState, OutputState, ThermostatState
from elke27_lib.errors import Elke27ConnectionError
from elke27_lib.testing import SimulatedArea, SimulatedPanel, SimulatedZone
import pytest

from custom_components.elke27.const import DOMAIN
from custom_components.elke27.entity import (
    not_on_panel_by_platform,
    not_on_panel_issue_id,
)
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, Platform
from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.setup import async_setup_component
from tests.conftest import PANEL_MAC, settle, settle_panel, store_panel_mac

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from elke27_lib import ClientConfig, PanelSnapshot
    from elke27_lib.client import Elke27Client
    from pytest_homeassistant.common import MockConfigEntry

    from homeassistant.core import HomeAssistant

BASE = dr.format_mac(PANEL_MAC)
FRONT_DOOR = "binary_sensor.house_front_door"
ID = 3
OTHER_ID = 4
NEW_ID = 5

_STATES: dict[str, Callable[[int], Any]] = {
    "outputs": lambda n: OutputState(output_id=n, name=f"Output {n}"),
    "lights": lambda n: LightState(light_id=n, name=f"Light {n}"),
    "locks": lambda n: LockState(lock_id=n, name=f"Lock {n}"),
    "thermostats": lambda n: ThermostatState(tstat_id=n, name=f"Thermostat {n}"),
}


@dataclass(frozen=True)
class Spec:
    """One inventory platform under test."""

    platform: Platform
    field: str
    label: str


SPECS = [
    Spec(Platform.ALARM_CONTROL_PANEL, "areas", "Areas"),
    Spec(Platform.BINARY_SENSOR, "zones", "Zones"),
    Spec(Platform.SWITCH, "outputs", "Outputs"),
    Spec(Platform.LIGHT, "lights", "Lights"),
    Spec(Platform.LOCK, "locks", "Locks"),
    Spec(Platform.CLIMATE, "thermostats", "Thermostats"),
]
OPTIONAL = [spec for spec in SPECS if spec.field in ("lights", "locks", "thermostats")]


@dataclass
class Session:
    """A panel, plus the extra domain objects and inventory ids it reports."""

    panel: SimulatedPanel
    states: dict[str, frozenset[int]] = field(default_factory=dict)
    listed: dict[str, frozenset[int] | None] = field(default_factory=dict)

    def apply(self, snapshot: PanelSnapshot) -> PanelSnapshot:
        """Return snapshot with this session's extra objects and inventory ids."""
        objects: dict[str, Any] = {
            name: MappingProxyType({n: _STATES[name](n) for n in ids})
            for name, ids in self.states.items()
        }
        inventory = snapshot.inventory
        listed: dict[str, Any] = {
            name: self.listed.get(name, ids) for name, ids in self.states.items()
        }
        return replace(
            snapshot,
            inventory=None if inventory is None else replace(inventory, **listed),
            **objects,
        )


def _session(spec: Spec, ids: frozenset[int]) -> Session:
    areas = {1: SimulatedArea(name="House")}
    zones = {1: SimulatedZone(name="Front Door")}
    if spec.field == "areas":
        areas |= {n: SimulatedArea(name=f"Area {n}") for n in ids}
        return Session(SimulatedPanel(areas=areas, zones=zones))
    if spec.field == "zones":
        zones |= {n: SimulatedZone(name=f"Zone {n}") for n in ids}
        return Session(SimulatedPanel(areas=areas, zones=zones))
    return Session(SimulatedPanel(areas=areas, zones=zones), states={spec.field: ids})


class Router:
    """Send every client the hub creates to the current session."""

    def __init__(self) -> None:
        """Start with no session; set one before setup."""
        self.session: Session | None = None
        self.raw: PanelSnapshot | None = None

    def make_client(self, config: ClientConfig | None = None) -> Elke27Client:
        """Return a client on the current session; raise while there is none."""
        session = self.session
        if session is None:
            msg = "panel unreachable"
            raise Elke27ConnectionError(msg)
        client = session.panel.make_client(config)
        real = client.get_snapshot

        def _get_snapshot() -> PanelSnapshot | None:
            snapshot = real()
            self.raw = snapshot
            return None if snapshot is None else session.apply(snapshot)

        vars(client)["get_snapshot"] = _get_snapshot
        return client


@pytest.fixture
def router() -> Iterator[Router]:
    """Route the hub's clients to the router's current session."""
    sessions = Router()
    with patch(
        "custom_components.elke27.coordinator.Elke27Client",
        side_effect=sessions.make_client,
    ):
        yield sessions


@pytest.fixture
async def entry(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> MockConfigEntry:
    """Return the entry with its discovery MAC stored, so unique IDs use BASE."""
    mock_config_entry.add_to_hass(hass)
    store_panel_mac(hass, mock_config_entry)
    return mock_config_entry


def _listed(snapshot: PanelSnapshot | None) -> bool:
    inventory = None if snapshot is None else snapshot.inventory
    return inventory is not None and None not in (
        inventory.lights,
        inventory.barriers,
        inventory.locks,
        inventory.thermostats,
    )


async def _settled(hass: HomeAssistant, entry: MockConfigEntry, router: Router) -> None:
    assert router.session is not None
    await settle_panel(hass, router.session.panel)
    async with asyncio.timeout(10):
        while not _listed(router.raw):
            await settle()
    coordinator = entry.runtime_data.coordinator
    coordinator.async_set_updated_data(coordinator.get_snapshot())
    await hass.async_block_till_done()


async def _load(hass: HomeAssistant, entry: MockConfigEntry, router: Router) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _settled(hass, entry, router)


async def _reconnect(
    hass: HomeAssistant, entry: MockConfigEntry, router: Router, session: Session
) -> None:
    previous = router.session
    assert previous is not None
    router.session = session
    back = asyncio.Event()

    @callback
    def _front_door(event: Event[EventStateChangedData]) -> None:
        old_state = event.data["old_state"]
        new_state = event.data["new_state"]
        if (
            event.data["entity_id"] == FRONT_DOOR
            and old_state is not None
            and new_state is not None
            and old_state.state == STATE_UNAVAILABLE
            and new_state.state != STATE_UNAVAILABLE
        ):
            back.set()

    unsub = hass.bus.async_listen("state_changed", _front_door)
    previous.panel.drop_link()
    async with asyncio.timeout(10):
        await back.wait()
    unsub()
    await _settled(hass, entry, router)


def _entity(hass: HomeAssistant, spec: Spec, numeric_id: int) -> er.RegistryEntry:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        spec.platform, DOMAIN, f"{BASE}:{numeric_id}"
    )
    assert entity_id is not None
    entity = registry.async_get(entity_id)
    assert entity is not None
    return entity


def _orphan(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    spec: Spec,
    numeric_id: int,
    disabled_by: er.RegistryEntryDisabler | None = None,
) -> er.RegistryEntry:
    return er.async_get(hass).async_get_or_create(
        spec.platform,
        DOMAIN,
        f"{BASE}:{numeric_id}",
        config_entry=entry,
        disabled_by=disabled_by,
        suggested_object_id=f"{spec.field}_{numeric_id}",
    )


def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, not_on_panel_issue_id(entry.entry_id)
    )


def _not_on_panel(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, list[int]]:
    return {
        platform: [numeric_id for numeric_id, _reg in entries]
        for platform, entries in not_on_panel_by_platform(hass, entry).items()
    }


def _entity_id(hass: HomeAssistant, spec: Spec, numeric_id: int) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        spec.platform, DOMAIN, f"{BASE}:{numeric_id}"
    )


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
        and record.name == "custom_components.elke27.entity"
    ]


def _disablers(
    hass: HomeAssistant, entry: MockConfigEntry
) -> dict[str, er.RegistryEntryDisabler | None]:
    return {
        reg.entity_id: reg.disabled_by
        for reg in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }


@pytest.mark.parametrize("spec", SPECS, ids=lambda spec: spec.field)
@pytest.mark.usefixtures("fast_backoff")
async def test_b1_id_left_out_after_reconnect_is_retired(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: Router,
    caplog: pytest.LogCaptureFixture,
    spec: Spec,
) -> None:
    """An id the next session leaves out is disabled with one issue and one WARNING."""
    router.session = _session(spec, frozenset({ID}))
    await _load(hass, entry, router)
    live = _entity(hass, spec, ID)
    assert live.disabled_by is None
    assert hass.states.get(live.entity_id).state != STATE_UNAVAILABLE
    assert _issue(hass, entry) is None

    await _reconnect(hass, entry, router, _session(spec, frozenset()))

    retired = _entity(hass, spec, ID)
    assert retired.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(retired.entity_id) is None
    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.translation_placeholders is None
    assert _not_on_panel(hass, entry) == {spec.platform: [ID]}
    assert _warnings(caplog) == [
        (
            f"{spec.label} no longer on the panel, their entities are disabled: "
            f"{ID}; see Settings > System > Repairs"
        )
    ]


@pytest.mark.parametrize("spec", SPECS, ids=lambda spec: spec.field)
@pytest.mark.usefixtures("fast_backoff")
async def test_b3_id_back_on_the_panel_is_enabled_and_issue_cleared(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: Router,
    caplog: pytest.LogCaptureFixture,
    spec: Spec,
) -> None:
    """A later session listing the id again re-enables it and clears the issue."""
    router.session = _session(spec, frozenset({ID}))
    await _load(hass, entry, router)
    await _reconnect(hass, entry, router, _session(spec, frozenset()))
    assert _entity(hass, spec, ID).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert _issue(hass, entry) is not None

    await _reconnect(hass, entry, router, _session(spec, frozenset({ID})))

    assert _entity(hass, spec, ID).disabled_by is None
    assert _issue(hass, entry) is None
    assert len(_warnings(caplog)) == 1


@pytest.mark.parametrize("spec", SPECS, ids=lambda spec: spec.field)
async def test_b2_link_down_only_changes_nothing(
    hass: HomeAssistant, entry: MockConfigEntry, router: Router, spec: Spec
) -> None:
    """While the link is down the entity is unavailable; the registry is untouched."""
    router.session = _session(spec, frozenset({ID}))
    await _load(hass, entry, router)
    entity_id = _entity(hass, spec, ID).entity_id
    before = _disablers(hass, entry)
    previous = router.session
    router.session = None
    down = asyncio.Event()

    @callback
    def _down(event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        if (
            event.data["entity_id"] == entity_id
            and new_state is not None
            and new_state.state == STATE_UNAVAILABLE
        ):
            down.set()

    unsub = hass.bus.async_listen("state_changed", _down)
    previous.panel.drop_link()
    async with asyncio.timeout(10):
        await down.wait()
    unsub()
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE
    assert _disablers(hass, entry) == before
    assert _issue(hass, entry) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("spec", SPECS, ids=lambda spec: spec.field)
async def test_listed_id_missing_from_snapshot_stays_available(
    hass: HomeAssistant, entry: MockConfigEntry, router: Router, spec: Spec
) -> None:
    """An id the inventory lists stays available while a snapshot leaves it out."""
    router.session = _session(spec, frozenset({ID}))
    await _load(hass, entry, router)
    entity_id = _entity(hass, spec, ID).entity_id
    coordinator = entry.runtime_data.coordinator
    snapshot = coordinator.data
    objects: dict[str, Any] = {
        spec.field: MappingProxyType(
            {
                numeric_id: value
                for numeric_id, value in getattr(snapshot, spec.field).items()
                if numeric_id != ID
            }
        )
    }

    coordinator.async_set_updated_data(replace(snapshot, **objects))
    await hass.async_block_till_done()

    assert ID not in getattr(coordinator.data, spec.field)
    assert hass.states.get(entity_id).state == STATE_UNKNOWN
    assert _entity(hass, spec, ID).disabled_by is None


@pytest.mark.parametrize("spec", SPECS, ids=lambda spec: spec.field)
@pytest.mark.usefixtures("fast_backoff")
async def test_b4_user_disabled_entity_is_never_changed(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: Router,
    caplog: pytest.LogCaptureFixture,
    spec: Spec,
) -> None:
    """A user-disabled entity stays USER whether its id is absent or listed."""
    _orphan(hass, entry, spec, ID, er.RegistryEntryDisabler.USER)
    router.session = _session(spec, frozenset())
    await _load(hass, entry, router)
    assert _entity(hass, spec, ID).disabled_by is er.RegistryEntryDisabler.USER
    assert _issue(hass, entry) is None

    await _reconnect(hass, entry, router, _session(spec, frozenset({ID})))

    assert _entity(hass, spec, ID).disabled_by is er.RegistryEntryDisabler.USER
    assert _issue(hass, entry) is None
    assert _warnings(caplog) == []


@pytest.mark.parametrize("spec", OPTIONAL, ids=lambda spec: spec.field)
@pytest.mark.usefixtures("fast_backoff")
async def test_domain_without_inventory_gets_no_action(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: Router,
    caplog: pytest.LogCaptureFixture,
    spec: Spec,
) -> None:
    """A None field still adds entities but neither retires nor re-enables any."""
    _orphan(hass, entry, spec, ID, er.RegistryEntryDisabler.INTEGRATION)
    _orphan(hass, entry, spec, OTHER_ID)
    session = _session(spec, frozenset({ID, NEW_ID}))
    session.listed = {spec.field: None}
    router.session = session
    await _load(hass, entry, router)

    assert getattr(entry.runtime_data.coordinator.data.inventory, spec.field) is None
    assert ID in getattr(entry.runtime_data.coordinator.data, spec.field)
    assert _entity(hass, spec, ID).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert _entity(hass, spec, OTHER_ID).disabled_by is None
    added = _entity(hass, spec, NEW_ID)
    assert added.disabled_by is None
    assert hass.states.get(added.entity_id).state != STATE_UNAVAILABLE
    assert _warnings(caplog) == []
    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.translation_placeholders is None
    assert _not_on_panel(hass, entry) == {spec.platform: [ID]}

    await _reconnect(hass, entry, router, _session(spec, frozenset({ID})))

    assert _entity(hass, spec, ID).disabled_by is None
    assert (
        _entity(hass, spec, OTHER_ID).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )
    issue = _issue(hass, entry)
    assert issue is not None
    assert _not_on_panel(hass, entry) == {spec.platform: [OTHER_ID, NEW_ID]}


async def test_one_issue_lists_every_platform_and_fix_flow_deletes_all(
    hass: HomeAssistant, entry: MockConfigEntry, router: Router
) -> None:
    """Ids from several platforms share one issue; confirming deletes them all."""
    zones, outputs = SPECS[1], SPECS[2]
    zone = _orphan(hass, entry, zones, ID)
    output = _orphan(hass, entry, outputs, OTHER_ID)
    router.session = _session(outputs, frozenset())
    await _load(hass, entry, router)

    issue = _issue(hass, entry)
    assert issue is not None
    assert _not_on_panel(hass, entry) == {
        Platform.BINARY_SENSOR: [ID],
        Platform.SWITCH: [OTHER_ID],
    }
    assert await async_setup_component(hass, "repairs", {})
    manager = repairs_flow_manager(hass)
    assert manager is not None
    shown = await manager.async_init(
        DOMAIN, context={"issue_id": not_on_panel_issue_id(entry.entry_id)}
    )
    assert shown["type"] is FlowResultType.FORM
    placeholders = shown["description_placeholders"]
    assert placeholders is not None
    assert set(placeholders) == {"count", "entities"}
    assert placeholders["count"] == "2"
    assert placeholders["entities"] == f"\n- {zone.entity_id}\n- {output.entity_id}"

    done = await manager.async_configure(shown["flow_id"], {})

    assert done["type"] is FlowResultType.CREATE_ENTRY
    registry = er.async_get(hass)
    assert registry.async_get(zone.entity_id) is None
    assert registry.async_get(output.entity_id) is None
    assert _issue(hass, entry) is None


async def test_issue_drops_entities_deleted_outside_the_fix_flow(
    hass: HomeAssistant, entry: MockConfigEntry, router: Router
) -> None:
    """Deleting a retired entity in the registry updates the issue, then clears it."""
    zones, outputs = SPECS[1], SPECS[2]
    zone = _orphan(hass, entry, zones, ID)
    output = _orphan(hass, entry, outputs, OTHER_ID)
    router.session = _session(outputs, frozenset())
    await _load(hass, entry, router)
    registry = er.async_get(hass)
    issue = _issue(hass, entry)
    assert issue is not None
    assert _not_on_panel(hass, entry) == {
        Platform.BINARY_SENSOR: [ID],
        Platform.SWITCH: [OTHER_ID],
    }

    registry.async_remove(zone.entity_id)
    await hass.async_block_till_done()

    issue = _issue(hass, entry)
    assert issue is not None
    assert _not_on_panel(hass, entry) == {Platform.SWITCH: [OTHER_ID]}

    registry.async_remove(output.entity_id)
    await hass.async_block_till_done()

    assert _issue(hass, entry) is None


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(None, STATE_UNKNOWN), ("BOGUS", STATE_UNKNOWN), ("HEAT", "heat")],
)
async def test_thermostat_mode_it_does_not_know_is_unknown(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: Router,
    mode: str | None,
    expected: str,
) -> None:
    """A thermostat whose mode is None or unrecognized shows unknown, never off."""
    spec = SPECS[-1]
    router.session = _session(spec, frozenset({ID}))
    await _load(hass, entry, router)
    entity_id = _entity(hass, spec, ID).entity_id
    coordinator = entry.runtime_data.coordinator
    snapshot = coordinator.data
    tstat = replace(snapshot.thermostats[ID], mode=mode)

    coordinator.async_set_updated_data(
        replace(snapshot, thermostats=MappingProxyType({ID: tstat}))
    )
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == expected
    assert (state.attributes.get("hvac_action") is None) is (expected == STATE_UNKNOWN)


@pytest.mark.parametrize("spec", SPECS[2:], ids=lambda spec: spec.field)
async def test_snapshot_id_the_inventory_leaves_out_gets_no_entity(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: Router,
    caplog: pytest.LogCaptureFixture,
    spec: Spec,
) -> None:
    """A snapshot id the domain's inventory doesn't list gets no entity or issue."""
    session = _session(spec, frozenset({ID, NEW_ID}))
    session.listed = {spec.field: frozenset({ID})}
    router.session = session
    await _load(hass, entry, router)

    assert NEW_ID in getattr(entry.runtime_data.coordinator.data, spec.field)
    assert _entity(hass, spec, ID).disabled_by is None
    assert _entity_id(hass, spec, NEW_ID) is None
    assert _warnings(caplog) == []
    assert _issue(hass, entry) is None


@pytest.mark.parametrize("spec", SPECS, ids=lambda spec: spec.field)
async def test_unlisted_id_appearing_later_gets_no_entity(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: Router,
    caplog: pytest.LogCaptureFixture,
    spec: Spec,
) -> None:
    """An id the inventory doesn't list that a later snapshot adds gets no entity."""
    router.session = _session(spec, frozenset({ID}))
    await _load(hass, entry, router)
    coordinator = entry.runtime_data.coordinator
    snapshot = coordinator.data
    objects = getattr(snapshot, spec.field)
    grown: dict[str, Any] = {
        spec.field: MappingProxyType({**objects, NEW_ID: objects[ID]})
    }

    coordinator.async_set_updated_data(replace(snapshot, **grown))
    await hass.async_block_till_done()

    assert NEW_ID in getattr(coordinator.data, spec.field)
    assert _entity_id(hass, spec, NEW_ID) is None
    assert _entity(hass, spec, ID).disabled_by is None
    assert _warnings(caplog) == []
    assert _issue(hass, entry) is None
