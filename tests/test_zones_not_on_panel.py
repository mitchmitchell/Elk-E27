"""
Zones the panel no longer reports are retired from its complete inventory (#316).

The entry runs against real elke27 clients on in-process SimulatedPanels. Each
reconnect can reach a different panel, so a later session's inventory can leave
a zone out, as the panel does for a zone that is no longer used.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import asynccontextmanager
import dataclasses
from datetime import timedelta
import logging
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from elke27_lib.errors import Elke27ConnectionError
from elke27_lib.testing import SimulatedArea, SimulatedPanel, SimulatedZone
import pytest
from pytest_homeassistant.common import async_fire_time_changed
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry

from custom_components.elke27.const import DOMAIN
from custom_components.elke27.entity import (
    async_reconcile_inventory,
    not_on_panel_issue_id,
)
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.const import STATE_UNAVAILABLE, Platform
from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from tests.conftest import PANEL_MAC, settle, settle_panel, store_panel_mac

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterable, Iterator

    from elke27_lib import ClientConfig, PanelSnapshot
    from elke27_lib.client import Elke27Client
    from pytest_homeassistant.common import MockConfigEntry
    from pytest_homeassistant.typing import ClientSessionGenerator

    from homeassistant.components.repairs import RepairsFlowManager
    from homeassistant.core import HomeAssistant

ZONE = 40
FRONT_DOOR = "binary_sensor.house_front_door"
SPARE = "binary_sensor.house_spare"
BASE = dr.format_mac(PANEL_MAC)
UNIQUE_ID = f"{BASE}:{ZONE}"
OTHER_BASE = dr.format_mac("00:00:5e:00:53:99")


def _panel(*zone_ids: int) -> SimulatedPanel:
    names = {1: "Front Door", ZONE: "Spare", 41: "Garage"}
    return SimulatedPanel(
        areas={1: SimulatedArea(name="House")},
        zones={zone_id: SimulatedZone(name=names[zone_id]) for zone_id in zone_ids},
    )


class PanelRouter:
    """Send every client the hub creates to the current panel, or fail to connect."""

    def __init__(self, panel: SimulatedPanel) -> None:
        """Start on panel."""
        self.panel: SimulatedPanel | None = panel

    def make_client(self, config: ClientConfig | None = None) -> Elke27Client:
        """Return a client on the current panel; raise while there is none."""
        if self.panel is None:
            msg = "panel unreachable"
            raise Elke27ConnectionError(msg)
        return self.panel.make_client(config)


@pytest.fixture
def router() -> Iterator[PanelRouter]:
    """Route the hub's clients; the first session sees zones 1 and 40."""
    panels = PanelRouter(_panel(1, ZONE))
    with patch(
        "custom_components.elke27.coordinator.Elke27Client",
        side_effect=panels.make_client,
    ):
        yield panels


@pytest.fixture
async def entry(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> MockConfigEntry:
    """Return the entry with its discovery MAC stored, so unique IDs use BASE."""
    mock_config_entry.add_to_hass(hass)
    store_panel_mac(hass, mock_config_entry)
    return mock_config_entry


async def _load(
    hass: HomeAssistant, entry: MockConfigEntry, router: PanelRouter
) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert router.panel is not None
    await settle_panel(hass, router.panel)
    coordinator = entry.runtime_data.coordinator
    async with asyncio.timeout(10):
        while not _every_domain_listed(coordinator.get_snapshot()):
            await settle()
    coordinator.async_set_updated_data(coordinator.get_snapshot())
    await hass.async_block_till_done()


def _every_domain_listed(snapshot: PanelSnapshot | None) -> bool:
    """Return True once the inventory lists every domain, so no restamp follows."""
    inventory = None if snapshot is None else snapshot.inventory
    return inventory is not None and None not in (
        inventory.lights,
        inventory.barriers,
        inventory.locks,
        inventory.thermostats,
    )


@asynccontextmanager
async def _states_seen(
    hass: HomeAssistant, entity_id: str
) -> AsyncIterator[list[str | None]]:
    seen: list[str | None] = []

    @callback
    def _changed(event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"] == entity_id:
            new_state = event.data["new_state"]
            seen.append(None if new_state is None else new_state.state)

    unsub = hass.bus.async_listen("state_changed", _changed)
    try:
        yield seen
    finally:
        unsub()


async def _reconnect(
    hass: HomeAssistant, router: PanelRouter, panel: SimulatedPanel
) -> list[str | None]:
    """Drop the link and reconnect to panel; return the zone 40 states seen."""
    previous = router.panel
    assert previous is not None
    router.panel = panel
    back = asyncio.Event()

    @callback
    def _front_door(event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        old_state = event.data["old_state"]
        if (
            event.data["entity_id"] == FRONT_DOOR
            and new_state is not None
            and old_state is not None
            and old_state.state == STATE_UNAVAILABLE
            and new_state.state != STATE_UNAVAILABLE
        ):
            back.set()

    unsub = hass.bus.async_listen("state_changed", _front_door)
    async with _states_seen(hass, SPARE) as seen:
        previous.drop_link()
        async with asyncio.timeout(10):
            await back.wait()
        await settle_panel(hass, panel)
    unsub()
    return seen


def _zone_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and str(ZONE) in record.getMessage()
    ]


def _entity_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING
        and record.name == "custom_components.elke27.entity"
    ]


def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, not_on_panel_issue_id(entry.entry_id)
    )


def _zone_entry(
    hass: HomeAssistant, unique_id: str = UNIQUE_ID
) -> er.RegistryEntry | None:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(Platform.BINARY_SENSOR, DOMAIN, unique_id)
    return None if entity_id is None else registry.async_get(entity_id)


def _orphan(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    unique_id: str = UNIQUE_ID,
    *,
    domain: str = Platform.BINARY_SENSOR,
    disabled_by: er.RegistryEntryDisabler | None = None,
) -> er.RegistryEntry:
    return er.async_get(hass).async_get_or_create(
        domain,
        DOMAIN,
        unique_id,
        config_entry=entry,
        disabled_by=disabled_by,
        suggested_object_id=f"house_{unique_id.rsplit(':', 1)[1]}",
    )


async def _flow_manager(hass: HomeAssistant) -> RepairsFlowManager:
    assert await async_setup_component(hass, "repairs", {})
    return repairs_flow_manager(hass)


def _assert_retired(
    hass: HomeAssistant, entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    zone = _zone_entry(hass)
    assert zone is not None
    assert zone.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(zone.entity_id) is None
    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.is_fixable
    assert issue.translation_key == "zones_not_on_panel"
    assert issue.translation_placeholders == {"zones": str(ZONE)}
    assert issue.severity is ir.IssueSeverity.WARNING
    warnings = _zone_warnings(caplog)
    assert len(warnings) == 1
    assert warnings[0].name == "custom_components.elke27.entity"
    assert _entity_warnings(caplog) == warnings


@pytest.mark.usefixtures("fast_backoff")
async def test_b1_zone_left_out_after_reconnect_is_retired(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: PanelRouter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A zone the next session leaves out is disabled with one issue and one WARNING."""
    await _load(hass, entry, router)
    assert hass.states.get(SPARE).state == "off"
    assert _issue(hass, entry) is None

    seen = await _reconnect(hass, router, _panel(1))

    assert STATE_UNAVAILABLE in seen
    assert seen[-1] is None
    _assert_retired(hass, entry, caplog)
    assert hass.states.get(FRONT_DOOR).state == "off"


async def test_b2_link_down_only_changes_nothing(
    hass: HomeAssistant, entry: MockConfigEntry, router: PanelRouter
) -> None:
    """While the link is down every zone is unavailable; the registry is untouched."""
    await _load(hass, entry, router)
    before = {
        reg.entity_id: reg.disabled_by
        for reg in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }
    previous = router.panel
    assert previous is not None
    router.panel = None
    down = asyncio.Event()

    @callback
    def _front_door(event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        if (
            event.data["entity_id"] == FRONT_DOOR
            and new_state is not None
            and new_state.state == STATE_UNAVAILABLE
        ):
            down.set()

    unsub = hass.bus.async_listen("state_changed", _front_door)
    previous.drop_link()
    async with asyncio.timeout(10):
        await down.wait()
    unsub()
    await hass.async_block_till_done()

    assert hass.states.get(FRONT_DOOR).state == STATE_UNAVAILABLE
    assert hass.states.get(SPARE).state == STATE_UNAVAILABLE
    after = {
        reg.entity_id: reg.disabled_by
        for reg in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }
    assert after == before
    assert _issue(hass, entry) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("fast_backoff")
async def test_b3_zone_back_on_the_panel_is_enabled_and_issue_cleared(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: PanelRouter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A later session listing the zone re-enables it; after the reload it reports."""
    await _load(hass, entry, router)
    await _reconnect(hass, router, _panel(1))
    _assert_retired(hass, entry, caplog)

    await _reconnect(hass, router, _panel(1, ZONE))

    zone = _zone_entry(hass)
    assert zone is not None
    assert zone.disabled_by is None
    assert _issue(hass, entry) is None
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()
    assert router.panel is not None
    await settle_panel(hass, router.panel)
    assert hass.states.get(SPARE).state == "off"
    assert len(_entity_warnings(caplog)) == 1


@pytest.mark.usefixtures("fast_backoff")
async def test_b4_user_disabled_zone_is_never_changed(
    hass: HomeAssistant, entry: MockConfigEntry, router: PanelRouter
) -> None:
    """A zone the user disabled stays USER whether the panel lists it or not."""
    _orphan(hass, entry, disabled_by=er.RegistryEntryDisabler.USER)
    router.panel = _panel(1)
    await _load(hass, entry, router)
    zone = _zone_entry(hass)
    assert zone is not None
    assert zone.disabled_by is er.RegistryEntryDisabler.USER
    assert _issue(hass, entry) is None

    await _reconnect(hass, router, _panel(1, ZONE))

    zone = _zone_entry(hass)
    assert zone is not None
    assert zone.disabled_by is er.RegistryEntryDisabler.USER
    assert hass.states.get(zone.entity_id) is None
    assert _issue(hass, entry) is None


async def test_b6_registry_orphan_on_first_setup_is_retired(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: PanelRouter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An orphan the first inventory leaves out is retired; others are left alone."""
    _orphan(hass, entry)
    other_base = _orphan(hass, entry, f"{OTHER_BASE}:{ZONE}")
    not_numeric = _orphan(hass, entry, f"{BASE}:spare")
    other_domain = _orphan(hass, entry, UNIQUE_ID, domain=Platform.SENSOR)
    router.panel = _panel(1)

    await _load(hass, entry, router)

    _assert_retired(hass, entry, caplog)
    registry = er.async_get(hass)
    for untouched in (other_base, not_numeric, other_domain):
        current = registry.async_get(untouched.entity_id)
        assert current is not None
        assert current.disabled_by is None
    front_door = registry.async_get(FRONT_DOOR)
    assert front_door is not None
    assert front_door.disabled_by is None


@pytest.mark.usefixtures("fast_backoff")
async def test_b7_same_inventory_on_two_reconnects_is_one_warning_one_issue(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: PanelRouter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two reconnects to the same inventory leave one WARNING and the same issue."""
    _orphan(hass, entry)
    router.panel = _panel(1)
    await _load(hass, entry, router)
    issue = _issue(hass, entry)

    await _reconnect(hass, router, _panel(1))
    await _reconnect(hass, router, _panel(1))

    _assert_retired(hass, entry, caplog)
    assert _issue(hass, entry) == issue


async def test_b8_ready_without_inventory_takes_no_action(
    hass: HomeAssistant, entry: MockConfigEntry, router: PanelRouter
) -> None:
    """A snapshot without an inventory changes nothing, even while the link is ready."""
    router.panel = _panel(1)
    await _load(hass, entry, router)
    coordinator = entry.runtime_data.coordinator
    orphan = _orphan(hass, entry)
    snapshot = coordinator.data
    inventory = snapshot.inventory
    assert inventory is not None
    assert coordinator.is_ready

    coordinator.async_set_updated_data(dataclasses.replace(snapshot, inventory=None))
    await hass.async_block_till_done()
    async_reconcile_inventory(
        hass,
        entry,
        dataclasses.replace(snapshot, inventory=None),
        Platform.BINARY_SENSOR,
        frozenset({1}),
    )
    await hass.async_block_till_done()

    current = er.async_get(hass).async_get(orphan.entity_id)
    assert current is not None
    assert current.disabled_by is None
    assert _issue(hass, entry) is None

    coordinator.async_set_updated_data(
        dataclasses.replace(snapshot, inventory=dataclasses.replace(inventory))
    )
    await hass.async_block_till_done()
    current = er.async_get(hass).async_get(orphan.entity_id)
    assert current is not None
    assert current.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert _issue(hass, entry) is not None


async def test_b9_diagnostics_list_zones_not_on_panel(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    entry: MockConfigEntry,
    router: PanelRouter,
) -> None:
    """Diagnostics list the zones disabled as not on the panel."""
    _orphan(hass, entry)
    router.panel = _panel(1)
    assert await async_setup_component(hass, "diagnostics", {})
    await _load(hass, entry, router)

    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert result["zones_not_on_panel"] == [ZONE]


async def test_zone_in_inventory_is_available_while_ready(
    hass: HomeAssistant, entry: MockConfigEntry, router: PanelRouter
) -> None:
    """Availability is the link only: a zone missing from a snapshot stays available."""
    router.panel = _panel(1)
    await _load(hass, entry, router)
    coordinator = entry.runtime_data.coordinator

    coordinator.async_set_updated_data(
        dataclasses.replace(coordinator.data, zones=MappingProxyType({}))
    )
    await hass.async_block_till_done()

    assert hass.states.get(FRONT_DOOR).state == "unknown"


async def test_unload_clears_issue_and_keeps_entities(
    hass: HomeAssistant, entry: MockConfigEntry, router: PanelRouter
) -> None:
    """Unloading removes the issue; the disabled entity stays in the registry."""
    _orphan(hass, entry)
    router.panel = _panel(1)
    await _load(hass, entry, router)
    assert _issue(hass, entry) is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert _issue(hass, entry) is None
    zone = _zone_entry(hass)
    assert zone is not None
    assert zone.disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def test_remove_entry_clears_issue(
    hass: HomeAssistant, entry: MockConfigEntry, router: PanelRouter
) -> None:
    """Removing the entry removes the issue."""
    _orphan(hass, entry)
    router.panel = _panel(1)
    await _load(hass, entry, router)
    assert _issue(hass, entry) is not None

    assert (await hass.config_entries.async_remove(entry.entry_id))[
        "require_restart"
    ] is False
    await hass.async_block_till_done()

    assert _issue(hass, entry) is None


async def _retired_setup(
    hass: HomeAssistant, entry: MockConfigEntry, router: PanelRouter
) -> tuple[RepairsFlowManager, er.RegistryEntry]:
    orphan = _orphan(hass, entry)
    router.panel = _panel(1)
    manager = await _flow_manager(hass)
    await _load(hass, entry, router)
    return manager, orphan


async def _start_flow(
    manager: RepairsFlowManager, entry: MockConfigEntry
) -> dict[str, Any]:
    result = await manager.async_init(
        DOMAIN, context={"issue_id": not_on_panel_issue_id(entry.entry_id)}
    )
    return dict(result)


async def test_b5_flow_deletes_only_on_confirm(
    hass: HomeAssistant, entry: MockConfigEntry, router: PanelRouter
) -> None:
    """The issue deletes nothing, closing the flow keeps it, submitting deletes it."""
    manager, orphan = await _retired_setup(hass, entry, router)
    registry = er.async_get(hass)
    assert registry.async_get(orphan.entity_id) is not None

    result = await _start_flow(manager, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["data_schema"].schema == {}
    placeholders = result["description_placeholders"]
    assert placeholders["zones"] == str(ZONE)
    assert placeholders["count"] == "1"
    assert placeholders["entities"] == f"\n- {orphan.entity_id}"
    manager.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert registry.async_get(orphan.entity_id) is not None
    assert _issue(hass, entry) is not None

    result = await _start_flow(manager, entry)
    done = await manager.async_configure(result["flow_id"], {})

    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert registry.async_get(orphan.entity_id) is None
    assert _issue(hass, entry) is None
    front_door = registry.async_get(FRONT_DOOR)
    assert front_door is not None
    assert front_door.disabled_by is None


async def test_flow_lists_again_what_it_did_not_show(
    hass: HomeAssistant, entry: MockConfigEntry, router: PanelRouter
) -> None:
    """An entity retired after the form was shown is kept and listed again."""
    manager, orphan = await _retired_setup(hass, entry, router)
    result = await _start_flow(manager, entry)
    later = _orphan(
        hass,
        entry,
        f"{BASE}:41",
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )

    again = await manager.async_configure(result["flow_id"], {})

    registry = er.async_get(hass)
    assert again["type"] is FlowResultType.FORM
    assert again["description_placeholders"]["zones"] == "41"
    assert again["description_placeholders"]["entities"] == f"\n- {later.entity_id}"
    assert registry.async_get(orphan.entity_id) is None
    assert registry.async_get(later.entity_id) is not None

    done = await manager.async_configure(result["flow_id"], {})
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert registry.async_get(later.entity_id) is None


async def test_flow_deletes_nothing_once_zone_is_enabled_again(
    hass: HomeAssistant, entry: MockConfigEntry, router: PanelRouter
) -> None:
    """A zone enabled again before submit is not deleted and the issue closes."""
    manager, orphan = await _retired_setup(hass, entry, router)
    result = await _start_flow(manager, entry)
    registry = er.async_get(hass)
    registry.async_update_entity(orphan.entity_id, disabled_by=None)

    done = await manager.async_configure(result["flow_id"], {})

    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert registry.async_get(orphan.entity_id) is not None
    assert _issue(hass, entry) is None


async def test_flow_aborts_when_entry_not_loaded(
    hass: HomeAssistant, entry: MockConfigEntry, router: PanelRouter
) -> None:
    """Submitting after the entry unloaded aborts and deletes nothing."""
    manager, orphan = await _retired_setup(hass, entry, router)
    result = await _start_flow(manager, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    done = await manager.async_configure(result["flow_id"], {})

    assert done["type"] is FlowResultType.ABORT
    assert done["reason"] == "entry_not_loaded"
    assert er.async_get(hass).async_get(orphan.entity_id) is not None


async def test_flow_aborts_when_entry_removed(
    hass: HomeAssistant, entry: MockConfigEntry, router: PanelRouter
) -> None:
    """Submitting after the entry was removed aborts."""
    manager, _orphan_entry = await _retired_setup(hass, entry, router)
    result = await _start_flow(manager, entry)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    done = await manager.async_configure(result["flow_id"], {})

    assert done["type"] is FlowResultType.ABORT
    assert done["reason"] == "entry_missing"


@pytest.mark.usefixtures("fast_backoff")
async def test_zone_deleted_by_fix_flow_comes_back_when_listed_again(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: PanelRouter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A live zone retired and deleted in the fix flow returns once listed again."""
    manager = await _flow_manager(hass)
    await _load(hass, entry, router)
    assert hass.states.get(SPARE).state == "off"
    await _reconnect(hass, router, _panel(1))
    _assert_retired(hass, entry, caplog)
    result = await _start_flow(manager, entry)
    done = await manager.async_configure(result["flow_id"], {})
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert _zone_entry(hass) is None

    await _reconnect(hass, router, _panel(1, ZONE))

    zone = _zone_entry(hass)
    assert zone is not None
    assert zone.disabled_by is None
    assert _issue(hass, entry) is None
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()
    assert router.panel is not None
    await settle_panel(hass, router.panel)
    assert hass.states.get(zone.entity_id).state == "off"
    assert _issue(hass, entry) is None


async def test_inventory_reconciles_once_per_session(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: PanelRouter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A re-enabled zone stays enabled until the reload starts a new session."""
    orphan = _orphan(hass, entry)
    panel = _panel(1)
    router.panel = panel
    await _load(hass, entry, router)
    registry = er.async_get(hass)
    retired = registry.async_get(orphan.entity_id)
    assert retired is not None
    assert retired.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    registry.async_update_entity(orphan.entity_id, disabled_by=None)

    with patch(
        "custom_components.elke27.binary_sensor.async_reconcile_inventory",
        wraps=async_reconcile_inventory,
    ) as reconcile:
        for opened in (True, False, True):
            panel.set_zone(1, open=opened)
            await settle_panel(hass, panel)

    assert hass.states.get(FRONT_DOOR).state == "on"
    assert reconcile.call_count == 0
    current = registry.async_get(orphan.entity_id)
    assert current is not None
    assert current.disabled_by is None
    before_reload = _entity_warnings(caplog)
    assert len(before_reload) == 1

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()
    await settle_panel(hass, panel)

    current = registry.async_get(orphan.entity_id)
    assert current is not None
    assert current.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert len(_entity_warnings(caplog)) == len(before_reload) + 1
    assert _issue(hass, entry) is not None


PAGE = 16
SECOND_BLOCK_ID = 2
LEFT_OUT = 5
FAILED_BLOCKS = 3
PAGED_ZONES = range(1, 21)
SECOND_BLOCK = range(PAGE + 1, 21)


def _paged_panel(zone_ids: Iterable[int]) -> SimulatedPanel:
    return SimulatedPanel(
        areas={1: SimulatedArea(name="House")},
        zones={
            zone_id: SimulatedZone(
                name="Front Door" if zone_id == 1 else f"Zone {zone_id}"
            )
            for zone_id in zone_ids
        },
        configured_page_size=PAGE,
    )


def _paged_zone_states(hass: HomeAssistant) -> dict[int, str | None]:
    states: dict[int, str | None] = {}
    for zone_id in PAGED_ZONES:
        zone = _zone_entry(hass, f"{BASE}:{zone_id}")
        assert zone is not None
        assert zone.disabled_by is None
        state = hass.states.get(zone.entity_id)
        states[zone_id] = None if state is None else state.state
    return states


def _second_zone_block(request: Mapping[str, Any]) -> bool:
    configured = request.get("zone", {}).get("get_configured")
    return (
        isinstance(configured, Mapping)
        and configured.get("block_id") == SECOND_BLOCK_ID
    )


def _drop_reply(_reply: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return []


def _error_reply(reply: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [
        {
            "seq": reply["seq"],
            "zone": {
                "get_configured": {"block_id": SECOND_BLOCK_ID, "error_code": 11001}
            },
        }
    ]


def _listless_reply(reply: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [
        {
            "seq": reply["seq"],
            "zone": {
                "get_configured": {
                    "block_id": SECOND_BLOCK_ID,
                    "block_count": SECOND_BLOCK_ID,
                    "error_code": 0,
                }
            },
        }
    ]


async def test_two_block_inventory_keeps_every_zone(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: PanelRouter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Zones listed in the second block are added and never retired."""
    router.panel = _paged_panel(PAGED_ZONES)
    await _load(hass, entry, router)

    inventory = entry.runtime_data.coordinator.data.inventory
    assert inventory is not None
    assert inventory.zones == frozenset(PAGED_ZONES)
    assert _paged_zone_states(hass) == dict.fromkeys(PAGED_ZONES, "off")
    assert _issue(hass, entry) is None
    assert _entity_warnings(caplog) == []


@pytest.mark.usefixtures("fast_backoff")
async def test_two_block_reconnect_retires_only_the_zone_left_out(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: PanelRouter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A zone left out of block one is retired; the zones in block two stay."""
    router.panel = _paged_panel(PAGED_ZONES)
    await _load(hass, entry, router)
    previous = router.panel
    router.panel = _paged_panel(
        zone_id for zone_id in PAGED_ZONES if zone_id != LEFT_OUT
    )
    back = asyncio.Event()

    @callback
    def _zone_20(event: Event[EventStateChangedData]) -> None:
        old_state = event.data["old_state"]
        new_state = event.data["new_state"]
        if (
            event.data["entity_id"] == "binary_sensor.house_zone_20"
            and old_state is not None
            and new_state is not None
            and old_state.state == STATE_UNAVAILABLE
            and new_state.state != STATE_UNAVAILABLE
        ):
            back.set()

    unsub = hass.bus.async_listen("state_changed", _zone_20)
    previous.drop_link()
    async with asyncio.timeout(10):
        await back.wait()
    unsub()
    await settle_panel(hass, router.panel)

    retired = _zone_entry(hass, f"{BASE}:{LEFT_OUT}")
    assert retired is not None
    assert retired.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    for zone_id in SECOND_BLOCK:
        zone = _zone_entry(hass, f"{BASE}:{zone_id}")
        assert zone is not None
        assert zone.disabled_by is None
        assert hass.states.get(zone.entity_id).state == "off"
    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.translation_placeholders == {"zones": str(LEFT_OUT)}
    assert len(_entity_warnings(caplog)) == 1


@pytest.mark.parametrize(
    "second_block_reply",
    [_drop_reply, _error_reply, _listless_reply],
    ids=["dropped", "error", "no_zones_list"],
)
@pytest.mark.usefixtures("fast_backoff")
async def test_partial_paged_inventory_retires_nothing(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    router: PanelRouter,
    caplog: pytest.LogCaptureFixture,
    second_block_reply: Callable[[Mapping[str, Any]], list[Mapping[str, Any]]],
) -> None:
    """A session whose second zone block never arrives retires and adds nothing."""
    router.panel = _paged_panel(PAGED_ZONES)
    await _load(hass, entry, router)
    previous = router.panel
    partial = _paged_panel(PAGED_ZONES)
    failed_blocks = 0
    failing = asyncio.Event()
    recovered = asyncio.Event()

    @callback
    def _zone_20(event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        if (
            event.data["entity_id"] == "binary_sensor.house_zone_20"
            and new_state is not None
            and new_state.state == "off"
        ):
            recovered.set()

    def _second_block_fails(
        request: Mapping[str, Any], reply: Mapping[str, Any]
    ) -> list[Mapping[str, Any]]:
        nonlocal failed_blocks
        if not _second_zone_block(request):
            return [reply]
        failed_blocks += 1
        if failed_blocks >= FAILED_BLOCKS:
            failing.set()
        return second_block_reply(reply)

    partial.set_reply_filter(_second_block_fails)
    router.panel = partial
    with patch("custom_components.elke27.coordinator.READY_TIMEOUT", 0.5):
        previous.drop_link()
        async with asyncio.timeout(20):
            await failing.wait()
        await settle_panel(hass, partial)

        assert _paged_zone_states(hass) == dict.fromkeys(PAGED_ZONES, STATE_UNAVAILABLE)
        assert _issue(hass, entry) is None
        assert _entity_warnings(caplog) == []

        unsub = hass.bus.async_listen("state_changed", _zone_20)
        partial.set_reply_filter(None)
        async with asyncio.timeout(20):
            await recovered.wait()
        unsub()
        await settle_panel(hass, partial)

    assert _paged_zone_states(hass) == dict.fromkeys(PAGED_ZONES, "off")
    assert _issue(hass, entry) is None
    assert _entity_warnings(caplog) == []
