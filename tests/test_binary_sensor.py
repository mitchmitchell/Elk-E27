# ruff: noqa: S101, TC001, TC002
"""
Zone device classes through the binary_sensor platform (#101, #102).

The tests run on a loaded entry against an in-process SimulatedPanel (zones_panel
or a panel built by _definition_panel) and assert on Home Assistant state and the
entity registry. The entry stores the discovery MAC so unique ids keep the panel
MAC key, because SimulatedPanel reports no MAC.
test_device_class_stays_fixed_mid_session
and test_zone_turning_undefined_stays_until_reload stay hand-built because
SimulatedPanel in elke27 0.8.0 has no way to change a zone's definition while a
client is connected, and the coordinator does not re-read definitions on a zone
status report. The simulator reports no zone_type, so the misleading zone types
in ZONES are not sent to the panel; names are still misleading.
"""

from __future__ import annotations

from contextlib import ExitStack
import dataclasses
import json
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING
from unittest.mock import patch

from elke27_lib import ZoneDefinition, ZoneState
from elke27_lib.events import (
    UNSET_AT,
    UNSET_CLASSIFICATION,
    UNSET_ROUTE,
    UNSET_SEQ,
    UNSET_SESSION_ID,
    ZoneStatusUpdated,
)
from elke27_lib.testing import SimulatedArea, SimulatedPanel, SimulatedZone
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    snapshot_platform,
)
from pytest_homeassistant_custom_component.syrupy import HomeAssistantSnapshotExtension
from syrupy.assertion import SnapshotAssertion

from custom_components.elke27.const import CONF_PANEL_MAC
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from tests.conftest import (
    PANEL_MAC,
    ClientHarness,
    settle_panel,
    simulated_panel_client,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

# (name, definition, zone_type). The class comes from the definition only;
# names and zone types are deliberately misleading to prove they are ignored.
ZONES = {
    1: ("Front Door", "BURG EE DELAY", None),
    2: ("Kitchen Window", "BURG PERIM INST", None),
    3: ("Interior", "BURG INTERIOR", None),
    4: ("Hall Motion", "BURG INTERIOR", None),
    5: ("Basement Door", "BURG INTERIOR", "Door"),
    6: ("Motion", "BURG PERIM INST", "Motion"),
    7: ("Garage Window", "BURG EE DELAY", "Window"),
    8: ("Smoke", "FIRE", None),
    9: ("Hall Motion PIR", "FIRE", "Motion"),
    10: ("Living Room PIR", "BURG 24HR", None),
    11: ("Front Door", "WATER", "Door"),
    12: ("Lid", "BURG BOX TAMPER", None),
    13: ("CO", "CARBON MONOXIDE", None),
    14: ("Panic", "PANIC", None),
    15: ("Lights", "AUTOMATION", None),
    16: ("Odd", "SOMETHING NEW", None),
}

# Expected original device class per zone (None = generic binary sensor).
EXPECTED = {
    1: "opening",
    2: "opening",
    3: "motion",
    4: "motion",
    5: "motion",
    6: "opening",
    7: "opening",
    8: "smoke",
    9: "smoke",
    10: None,
    11: "moisture",
    12: None,
    13: "carbon_monoxide",
    14: None,
    15: None,
    16: None,
}


@pytest.fixture
def zones_panel() -> Iterator[SimulatedPanel]:
    """Yield a SimulatedPanel with the ZONES table, all zones closed."""
    panel = SimulatedPanel(
        areas={1: SimulatedArea(name="House")},
        zones={
            zid: SimulatedZone(name=name, definition=definition)
            for zid, (name, definition, _) in ZONES.items()
        },
    )
    with simulated_panel_client(panel):
        yield panel


def _definition_panel(
    definitions: Mapping[int, str | None], *, open_zones: tuple[int, ...] = ()
) -> SimulatedPanel:
    """Return a panel whose zones Z<n> carry the given definitions."""
    return SimulatedPanel(
        areas={1: SimulatedArea(name="House")},
        zones={
            zid: SimulatedZone(
                name=f"Z{zid}", definition=definition, open=zid in open_zones
            )
            for zid, definition in definitions.items()
        },
    )


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    with patch("custom_components.elke27.PLATFORMS", [Platform.BINARY_SENSOR]):
        entry.add_to_hass(hass)
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_PANEL_MAC: PANEL_MAC.replace(":", "")}
        )
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


def _entity_id_by_zone(
    entity_registry: er.EntityRegistry, entry: MockConfigEntry
) -> dict[int, str]:
    return {
        int(ent.unique_id.rsplit(":", 1)[1]): ent.entity_id
        for ent in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
        if ent.domain == "binary_sensor"
    }


@pytest.mark.usefixtures("zones_panel")
async def test_zone_device_classes(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Pin each zone's device class, name and state."""
    await _setup(hass, mock_config_entry)
    await snapshot_platform(
        hass,
        entity_registry,
        snapshot.use_extension(HomeAssistantSnapshotExtension),
        mock_config_entry.entry_id,
    )


@pytest.mark.usefixtures("zones_panel")
async def test_device_class_follows_definition_only(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Each definition maps to its class; names and zone types never matter."""
    await _setup(hass, mock_config_entry)
    ids = _entity_id_by_zone(entity_registry, mock_config_entry)
    assert set(ids) == set(EXPECTED)
    for zid, expected in EXPECTED.items():
        ent = entity_registry.async_get(ids[zid])
        assert ent is not None
        assert ent.original_device_class == expected, zid
        assert ent.device_class is None, zid
        state = hass.states.get(ids[zid])
        assert state is not None
        assert state.attributes.get("device_class") == expected, zid


@pytest.mark.usefixtures("zones_panel")
async def test_name_does_not_change_device_class(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The same definition gets the same class whatever the zone is called."""
    await _setup(hass, mock_config_entry)
    ids = _entity_id_by_zone(entity_registry, mock_config_entry)

    def cls(zid: int) -> str | None:
        ent = entity_registry.async_get(ids[zid])
        assert ent is not None
        return ent.original_device_class

    # "Interior" / "Hall Motion" / "Basement Door" are all BURG INTERIOR.
    assert cls(3) == cls(4) == cls(5) == "motion"
    # A perimeter zone named "Motion" is still an opening.
    assert cls(6) == "opening"
    # A non-burglary zone named like a motion detector stays generic.
    assert cls(10) is None
    # A water zone named "Front Door" with zone_type Door is moisture.
    assert cls(11) == "moisture"


@pytest.mark.usefixtures("zones_panel")
async def test_user_device_class_override_survives_reload(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Motion is only the default: a 'Show as' override survives a reload."""
    await _setup(hass, mock_config_entry)
    entity_id = _entity_id_by_zone(entity_registry, mock_config_entry)[3]
    entity_registry.async_update_entity(entity_id, device_class="window")
    await hass.async_block_till_done()

    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    ent = entity_registry.async_get(entity_id)
    assert ent is not None
    assert ent.device_class == "window"
    assert ent.original_device_class == "motion"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes.get("device_class") == "window"


def _zone_status_event(zone_id: int) -> ZoneStatusUpdated:
    return ZoneStatusUpdated(
        kind=ZoneStatusUpdated.KIND,
        at=UNSET_AT,
        seq=UNSET_SEQ,
        classification=UNSET_CLASSIFICATION,
        route=UNSET_ROUTE,
        session_id=UNSET_SESSION_ID,
        zone_id=zone_id,
        changed_fields=("open",),
        status_confirmed=True,
    )


async def _panel_reports_open(
    hass: HomeAssistant, mock_client: ClientHarness, *zone_ids: int
) -> None:
    """Open the zones on the fake panel and report each one, as the panel does."""
    zones = dict(mock_client.snapshot.zones)
    for zone_id in zone_ids:
        zones[zone_id] = dataclasses.replace(zones[zone_id], open=True)
    mock_client.snapshot = dataclasses.replace(
        mock_client.snapshot, zones=MappingProxyType(zones)
    )
    for zone_id in zone_ids:
        mock_client.emit(_zone_status_event(zone_id))
    await hass.async_block_till_done()


@pytest.fixture
def use_panel() -> Iterator[Callable[[SimulatedPanel], SimulatedPanel]]:
    """Return a function that connects the hub to a panel for this test."""
    with ExitStack() as stack:

        def use(panel: SimulatedPanel) -> SimulatedPanel:
            stack.enter_context(simulated_panel_client(panel))
            return panel

        yield use


async def _panel_opens(
    hass: HomeAssistant, panel: SimulatedPanel, *zone_ids: int
) -> None:
    """Open the zones on the simulated panel and let the reports reach hass."""
    for zone_id in zone_ids:
        panel.set_zone(zone_id, open=True)
    await settle_panel(hass, panel)


async def _reload_on(
    hass: HomeAssistant, entry: MockConfigEntry, panel: SimulatedPanel
) -> None:
    """Reload the entry against `panel`, as after the panel was reprogrammed."""
    with simulated_panel_client(panel):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()


def _attributes(hass: HomeAssistant, entity_id: str) -> dict:
    state = hass.states.get(entity_id)
    assert state is not None
    return dict(state.attributes)


async def test_show_as_device_class_uses_home_assistant_state_icons(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    zones_panel: SimulatedPanel,
) -> None:
    """After 'Show as' Door the state carries no icon, so HA's door icons show."""
    await _setup(hass, mock_config_entry)
    ids = _entity_id_by_zone(entity_registry, mock_config_entry)
    door, window = ids[1], ids[2]

    assert _attributes(hass, door)["icon"] == "mdi:door-closed-lock"
    entity_registry.async_update_entity(door, device_class="door")
    await hass.async_block_till_done()
    assert "icon" not in _attributes(hass, door)
    assert _attributes(hass, door)["device_class"] == "door"

    await _panel_opens(hass, zones_panel, 1, 2)
    assert hass.states.get(door).state == "on"
    assert "icon" not in _attributes(hass, door)
    assert hass.states.get(window).state == "on"
    assert _attributes(hass, window)["icon"] == "mdi:window-open"
    assert _attributes(hass, window)["device_class"] == "opening"


@pytest.mark.parametrize(
    "device_class", [device_class.value for device_class in BinarySensorDeviceClass]
)
async def test_every_show_as_device_class_drops_the_zone_icon(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    zones_panel: SimulatedPanel,
    device_class: str,
) -> None:
    """Every 'Show as' choice clears the icon, closed and open, not only Door."""
    await _setup(hass, mock_config_entry)
    door = _entity_id_by_zone(entity_registry, mock_config_entry)[1]
    entity_registry.async_update_entity(door, device_class=device_class)
    await hass.async_block_till_done()
    assert hass.states.get(door).state == "off"
    assert "icon" not in _attributes(hass, door)
    assert _attributes(hass, door)["device_class"] == device_class

    await _panel_opens(hass, zones_panel, 1)
    assert hass.states.get(door).state == "on"
    assert "icon" not in _attributes(hass, door)
    assert _attributes(hass, door)["device_class"] == device_class


@pytest.mark.parametrize(
    ("zone_id", "closed_icon", "open_icon"),
    [
        pytest.param(8, "mdi:fire", "mdi:fire-alert", id="fire"),
        pytest.param(11, "mdi:water", "mdi:water-alert", id="water"),
        pytest.param(14, "mdi:alert-octagon", "mdi:alert-octagon", id="panic"),
    ],
)
async def test_definition_icon_follows_zone_state(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    zones_panel: SimulatedPanel,
    zone_id: int,
    closed_icon: str,
    open_icon: str,
) -> None:
    """Fire, Water and Panic zones show their own icon for clear and tripped."""
    await _setup(hass, mock_config_entry)
    entity_id = _entity_id_by_zone(entity_registry, mock_config_entry)[zone_id]
    assert hass.states.get(entity_id).state == "off"
    assert _attributes(hass, entity_id)["icon"] == closed_icon

    await _panel_opens(hass, zones_panel, zone_id)
    assert hass.states.get(entity_id).state == "on"
    assert _attributes(hass, entity_id)["icon"] == open_icon


FIRE_FORMS = ["FIRE", " fire ", "Fire", "FIRE\t", " FIRE", "fire\n", "\u00a0Fire"]
EE_FORMS = ["BURG EE DELAY", " burg ee delay ", "Burg EE Delay", "  BURG EE DELAY"]


def _apply_definitions(
    mock_client: ClientHarness, definitions: dict[int, str | None]
) -> None:
    mock_client.snapshot = dataclasses.replace(
        mock_client.snapshot,
        zones=MappingProxyType(
            {
                zid: ZoneState(zone_id=zid, name=f"Z{zid}", area_id=1, open=False)
                for zid in definitions
            }
        ),
        zone_definitions=MappingProxyType(
            {
                zid: ZoneDefinition(zone_id=zid, name=f"Z{zid}", definition=definition)
                for zid, definition in definitions.items()
            }
        ),
    )


def _redefine(mock_client: ClientHarness, zone_id: int, definition: str) -> None:
    definitions = dict(mock_client.snapshot.zone_definitions)
    definitions[zone_id] = dataclasses.replace(
        definitions[zone_id], definition=definition
    )
    mock_client.snapshot = dataclasses.replace(
        mock_client.snapshot, zone_definitions=MappingProxyType(definitions)
    )


@pytest.mark.parametrize("raw", FIRE_FORMS)
async def test_padded_or_lower_case_fire_matches_canonical(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    use_panel: Callable[[SimulatedPanel], SimulatedPanel],
    raw: str,
) -> None:
    """Each spelling of FIRE gets the smoke class and the fire icons."""
    panel = use_panel(_definition_panel({1: raw}))
    await _setup(hass, mock_config_entry)
    entity_id = _entity_id_by_zone(entity_registry, mock_config_entry)[1]
    assert entity_registry.async_get(entity_id).original_device_class == "smoke"
    assert _attributes(hass, entity_id)["device_class"] == "smoke"
    assert _attributes(hass, entity_id)["icon"] == "mdi:fire"
    await _panel_opens(hass, panel, 1)
    assert _attributes(hass, entity_id)["icon"] == "mdi:fire-alert"


@pytest.mark.parametrize("raw", EE_FORMS)
async def test_padded_or_lower_case_entry_delay_matches_canonical(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    use_panel: Callable[[SimulatedPanel], SimulatedPanel],
    raw: str,
) -> None:
    """A multi-word definition gets the same class and both icons in any spelling."""
    panel = use_panel(_definition_panel({1: raw}))
    await _setup(hass, mock_config_entry)
    entity_id = _entity_id_by_zone(entity_registry, mock_config_entry)[1]
    assert entity_registry.async_get(entity_id).original_device_class == "opening"
    assert _attributes(hass, entity_id)["device_class"] == "opening"
    assert _attributes(hass, entity_id)["icon"] == "mdi:door-closed-lock"
    await _panel_opens(hass, panel, 1)
    assert _attributes(hass, entity_id)["icon"] == "mdi:door-open"


@pytest.mark.parametrize(
    "raw", [" Burg EE Delay ", "fire", "BURG PERIM INST", "   ", "\t"]
)
async def test_definition_attribute_keeps_panel_text(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    use_panel: Callable[[SimulatedPanel], SimulatedPanel],
    raw: str,
) -> None:
    """The definition attribute is the panel's own text, not the lookup key."""
    use_panel(_definition_panel({1: raw}))
    await _setup(hass, mock_config_entry)
    entity_id = _entity_id_by_zone(entity_registry, mock_config_entry)[1]
    assert _attributes(hass, entity_id)["definition"] == raw


@pytest.mark.parametrize("raw", ["SOMETHING NEW", " something new ", "Burg  EE Delay"])
async def test_unknown_definition_stays_generic(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    use_panel: Callable[[SimulatedPanel], SimulatedPanel],
    raw: str,
) -> None:
    """An unknown definition has no class and no icon, closed or open."""
    panel = use_panel(_definition_panel({1: raw}))
    await _setup(hass, mock_config_entry)
    entity_id = _entity_id_by_zone(entity_registry, mock_config_entry)[1]
    assert entity_registry.async_get(entity_id).original_device_class is None
    assert "device_class" not in _attributes(hass, entity_id)
    assert "icon" not in _attributes(hass, entity_id)
    await _panel_opens(hass, panel, 1)
    assert hass.states.get(entity_id).state == "on"
    assert "icon" not in _attributes(hass, entity_id)


@pytest.mark.parametrize(
    "raw", ["UNDEFINED", " undefined ", "Undefined", "UNDEFINED\n"]
)
async def test_undefined_in_any_spelling_is_skipped(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    use_panel: Callable[[SimulatedPanel], SimulatedPanel],
    raw: str,
) -> None:
    """UNDEFINED in any case or padding creates no entity; other zones still do."""
    use_panel(_definition_panel({1: raw, 2: "FIRE"}))
    await _setup(hass, mock_config_entry)
    assert set(_entity_id_by_zone(entity_registry, mock_config_entry)) == {2}


@pytest.mark.parametrize("raw", [None, "", "   ", "\t"])
async def test_blank_definition_is_generic_and_not_skipped(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    use_panel: Callable[[SimulatedPanel], SimulatedPanel],
    raw: str | None,
) -> None:
    """A missing or blank definition gives a generic entity with no icon."""
    use_panel(_definition_panel({1: raw}))
    await _setup(hass, mock_config_entry)
    entity_id = _entity_id_by_zone(entity_registry, mock_config_entry)[1]
    assert entity_registry.async_get(entity_id).original_device_class is None
    assert "icon" not in _attributes(hass, entity_id)
    assert "device_class" not in _attributes(hass, entity_id)


async def test_show_as_on_padded_definition_uses_home_assistant_state_icons(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    use_panel: Callable[[SimulatedPanel], SimulatedPanel],
) -> None:
    """#235 holds for a padded definition: Show as Door drops both icons."""
    panel = use_panel(_definition_panel({1: " burg ee delay ", 2: "Burg Perim Inst"}))
    await _setup(hass, mock_config_entry)
    ids = _entity_id_by_zone(entity_registry, mock_config_entry)
    door, window = ids[1], ids[2]
    assert _attributes(hass, door)["icon"] == "mdi:door-closed-lock"
    entity_registry.async_update_entity(door, device_class="door")
    await hass.async_block_till_done()
    assert "icon" not in _attributes(hass, door)
    assert _attributes(hass, door)["device_class"] == "door"
    assert entity_registry.async_get(door).original_device_class == "opening"
    await _panel_opens(hass, panel, 1, 2)
    assert "icon" not in _attributes(hass, door)
    assert _attributes(hass, window)["icon"] == "mdi:window-open"
    assert _attributes(hass, window)["device_class"] == "opening"


@pytest.mark.parametrize(
    ("raw", "icon"),
    [("BURG 24HR", "mdi:shield-alert"), (" panic ", "mdi:alert-octagon")],
)
async def test_show_as_on_zone_without_default_class_drops_icon(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    use_panel: Callable[[SimulatedPanel], SimulatedPanel],
    raw: str,
    icon: str,
) -> None:
    """Show as on a zone with no default class still hands the icon to HA."""
    panel = use_panel(_definition_panel({1: raw}))
    await _setup(hass, mock_config_entry)
    zone = _entity_id_by_zone(entity_registry, mock_config_entry)[1]
    assert entity_registry.async_get(zone).original_device_class is None
    assert _attributes(hass, zone)["icon"] == icon
    entity_registry.async_update_entity(zone, device_class="safety")
    await hass.async_block_till_done()
    assert "icon" not in _attributes(hass, zone)
    await _panel_opens(hass, panel, 1)
    assert "icon" not in _attributes(hass, zone)


async def test_clearing_show_as_restores_definition_icon(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    use_panel: Callable[[SimulatedPanel], SimulatedPanel],
) -> None:
    """Clearing Show as brings back the definition icon for a padded definition."""
    use_panel(_definition_panel({1: " burg ee delay "}))
    await _setup(hass, mock_config_entry)
    door = _entity_id_by_zone(entity_registry, mock_config_entry)[1]
    entity_registry.async_update_entity(door, device_class="door")
    await hass.async_block_till_done()
    entity_registry.async_update_entity(door, device_class=None)
    await hass.async_block_till_done()
    assert _attributes(hass, door)["icon"] == "mdi:door-closed-lock"
    assert _attributes(hass, door)["device_class"] == "opening"


async def test_padded_definition_and_show_as_survive_reload(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    use_panel: Callable[[SimulatedPanel], SimulatedPanel],
) -> None:
    """After a reload the same entities keep their class, icons and Show as."""
    use_panel(_definition_panel({1: " burg ee delay ", 2: "fire "}))
    await _setup(hass, mock_config_entry)
    before = _entity_id_by_zone(entity_registry, mock_config_entry)
    entity_registry.async_update_entity(before[1], device_class="door")
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert _entity_id_by_zone(entity_registry, mock_config_entry) == before
    assert "icon" not in _attributes(hass, before[1])
    assert _attributes(hass, before[1])["device_class"] == "door"
    assert entity_registry.async_get(before[1]).original_device_class == "opening"
    assert _attributes(hass, before[2])["icon"] == "mdi:fire"
    assert _attributes(hass, before[2])["device_class"] == "smoke"
    assert _attributes(hass, before[2])["definition"] == "fire "


async def test_zone_has_no_icon_translation_while_show_as_relies_on_icon_none(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    use_panel: Callable[[SimulatedPanel], SimulatedPanel],
) -> None:
    """
    icons.json must not give the zone translation key an icon (#260 item 7).

    The frontend prefers a translation_key icon over device-class icons, so such an
    entry would hide HA's state icons after Show as even though the backend still
    reports no icon. The key comes from the entity set up through the integration.
    """
    use_panel(_definition_panel({1: "FIRE"}))
    await _setup(hass, mock_config_entry)
    entity_id = _entity_id_by_zone(entity_registry, mock_config_entry)[1]
    key = entity_registry.async_get(entity_id).translation_key
    assert key is not None
    assert isinstance(key, str)
    assert key
    icons = json.loads(
        (Path(__file__).parents[1] / "custom_components/elke27/icons.json").read_text()
    )
    assert key not in icons.get("entity", {}).get("binary_sensor", {})


async def test_device_class_stays_fixed_mid_session(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
) -> None:
    """A mid-session definition change is seen but the device class stays put."""
    _apply_definitions(mock_client, {1: "BURG EE DELAY"})
    await _setup(hass, mock_config_entry)
    zone = _entity_id_by_zone(entity_registry, mock_config_entry)[1]
    _redefine(mock_client, 1, " water ")
    await _panel_reports_open(hass, mock_client, 1)
    assert _attributes(hass, zone)["definition"] == " water "
    assert _attributes(hass, zone)["device_class"] == "opening"
    assert entity_registry.async_get(zone).original_device_class == "opening"


async def test_reload_takes_new_definition_without_duplicate(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    use_panel: Callable[[SimulatedPanel], SimulatedPanel],
) -> None:
    """After a reload the class follows the new definition on the same entity."""
    panel = use_panel(_definition_panel({1: "BURG EE DELAY"}))
    await _setup(hass, mock_config_entry)
    before = _entity_id_by_zone(entity_registry, mock_config_entry)
    await _panel_opens(hass, panel, 1)
    await _reload_on(
        hass, mock_config_entry, _definition_panel({1: " water "}, open_zones=(1,))
    )
    assert _entity_id_by_zone(entity_registry, mock_config_entry) == before
    zone = before[1]
    assert entity_registry.async_get(zone).original_device_class == "moisture"
    assert _attributes(hass, zone)["device_class"] == "moisture"


async def test_zone_turning_undefined_stays_until_reload(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    mock_client: ClientHarness,
) -> None:
    """A zone reprogrammed to UNDEFINED keeps its entity until a reload skips it."""
    _apply_definitions(mock_client, {1: "FIRE", 2: "WATER"})
    await _setup(hass, mock_config_entry)
    ids = _entity_id_by_zone(entity_registry, mock_config_entry)
    _redefine(mock_client, 1, " undefined ")
    await _panel_reports_open(hass, mock_client, 1)
    assert hass.states.get(ids[1]).state == "on"
    assert _attributes(hass, ids[1])["definition"] == " undefined "
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(ids[1]).state == "unavailable"
    assert _attributes(hass, ids[1]).get("restored") is True
    assert hass.states.get(ids[2]).state == "off"
    assert "restored" not in _attributes(hass, ids[2])
