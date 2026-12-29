# ruff: noqa: S101 -- asserts are the contract under test
"""
arm_automatic rejects bad targets before any panel command runs.

Mixed-target tests list a valid panel with an invalid entity. Invalid ids use a
``zzz_`` prefix so they sort after ``alarm_control_panel.house``; the handler
sorts entity ids before validating every target and arming.
"""

from __future__ import annotations

import dataclasses
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from elke27_lib import AreaState, PanelSnapshot, ZoneState
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.elke27.const import (
    CONF_INTEGRATION_ID,
    CONF_LINK_KEYS_JSON,
    DOMAIN,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_CODE, CONF_HOST, CONF_PORT
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from tests.conftest import (
    COMPOSITE_DEVICE_ID,
    HOST_2,
    LINK_KEYS_JSON,
    PANEL_MAC,
    PANEL_SERIAL_2,
    PORT,
    FakeClient,
    Setup,
    command_result,
    entity_ids,
    panel_snapshot,
    stage_composite_devices,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

ALARM = "alarm_control_panel.house"
CODE = "1234"
MISSING = "alarm_control_panel.zzz_does_not_exist"
AREA_COUNT = 2
NON_ELKE27 = "alarm_control_panel.zzz_demo_alarm"


def _no_bypass_or_arm(client: FakeClient) -> None:
    assert not any(kind in {"bypass", "arm"} for kind, _params in client.calls)


def _two_area_panel_snapshot() -> PanelSnapshot:
    """Open zones in both areas so automatic arming would bypass before arm."""
    return dataclasses.replace(
        panel_snapshot(),
        areas=MappingProxyType(
            {
                1: AreaState(area_id=1, name="House", ready=False),
                2: AreaState(area_id=2, name="Garage", ready=True),
            }
        ),
        zones=MappingProxyType(
            {
                1: ZoneState(zone_id=1, name="Front Door", area_id=1, open=True),
                2: ZoneState(zone_id=2, name="Back Door", area_id=1, open=True),
                4: ZoneState(zone_id=4, name="Garage Door", area_id=2, open=True),
            }
        ),
    )


class OpenZonesClient(FakeClient):
    """Two-area snapshot so automatic arming would bypass before arm."""

    def __init__(self) -> None:
        """Start with a command that succeeds and the two-area snapshot."""
        super().__init__(command_result(refresh=True))
        self.snapshot = _two_area_panel_snapshot()


@pytest.fixture
async def two_area_client(hass: HomeAssistant, setup: Setup) -> FakeClient:
    """Load a panel with two areas from the panel snapshot."""
    client = OpenZonesClient()
    await setup(client)
    assert len(entity_ids(hass, "alarm_control_panel")) == AREA_COUNT
    return client


async def test_rejects_missing_entity_with_valid_area(
    hass: HomeAssistant, two_area_client: FakeClient
) -> None:
    """A missing entity id fails validation before the valid area is touched."""
    two_area_client.calls.clear()
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "alarm_arm_automatic",
            {"entity_id": [ALARM, MISSING], "mode": "away", ATTR_CODE: CODE},
            blocking=True,
        )
    assert err.value.translation_key == "entity_invalid_area"
    assert (err.value.translation_placeholders or {})["entity_id"] == MISSING
    _no_bypass_or_arm(two_area_client)


async def test_rejects_non_elke27_entity_with_valid_area(
    hass: HomeAssistant, two_area_client: FakeClient
) -> None:
    """A non-Elke27 alarm entity fails validation before arming starts."""
    er.async_get(hass).async_get_or_create(
        "alarm_control_panel",
        "demo",
        "demo:test",
        suggested_object_id="zzz_demo_alarm",
    )
    two_area_client.calls.clear()
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "alarm_arm_automatic",
            {"entity_id": [ALARM, NON_ELKE27], "mode": "away", ATTR_CODE: CODE},
            blocking=True,
        )
    assert err.value.translation_key == "entity_invalid_area"
    assert (err.value.translation_placeholders or {})["entity_id"] == NON_ELKE27
    _no_bypass_or_arm(two_area_client)


async def test_rejects_unloaded_entry_with_valid_area(
    hass: HomeAssistant,
    two_area_client: FakeClient,
) -> None:
    """An entity on an unloaded config entry is rejected before bypass or arm."""
    entry_b = MockConfigEntry(
        domain=DOMAIN,
        title="Panel B",
        unique_id=PANEL_SERIAL_2,
        data={
            CONF_HOST: HOST_2,
            CONF_PORT: PORT,
            CONF_LINK_KEYS_JSON: LINK_KEYS_JSON,
            CONF_INTEGRATION_ID: "987654321098",
        },
    )
    entry_b.add_to_hass(hass)
    unloaded_panel = (
        er.async_get(hass)
        .async_get_or_create(
            "alarm_control_panel",
            DOMAIN,
            f"{PANEL_SERIAL_2}:1",
            suggested_object_id="panel_b_house",
            config_entry=entry_b,
        )
        .entity_id
    )
    two_area_client.calls.clear()
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "alarm_arm_automatic",
            {
                "entity_id": [ALARM, unloaded_panel],
                "mode": "away",
                ATTR_CODE: CODE,
            },
            blocking=True,
        )
    assert err.value.translation_key == "config_entry_not_loaded"
    assert (err.value.translation_placeholders or {})["entity_id"] == unloaded_panel
    _no_bypass_or_arm(two_area_client)


ARM = "alarm_arm_automatic"
BYPASS = "zone_bypass"
SERVICES = [ARM, BYPASS]
FRONT_DOOR = "binary_sensor.house_front_door"


def _panel_device_id(entry: MockConfigEntry) -> str:
    return entry.runtime_data.coordinator.panel_device_id


def _area_device_id(hass: HomeAssistant, area_id: int) -> str:
    (device,) = dr.async_get(hass).async_get_devices(
        identifiers={(DOMAIN, f"{PANEL_MAC}:area:{area_id}")}
    )
    return device.id


def _service_data(service: str, target: dict[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = {**target, ATTR_CODE: CODE}
    if service == ARM:
        data["mode"] = "away"
    return data


async def _rejected(
    hass: HomeAssistant, service: str, target: dict[str, Any]
) -> ServiceValidationError:
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, service, _service_data(service, target), blocking=True
        )
    return err.value


def _assert_panel_device_target(err: ServiceValidationError, service: str) -> None:
    assert err.translation_domain == DOMAIN
    assert err.translation_key == "panel_device_target"
    assert err.translation_placeholders == {"service": service}


def _second_panel_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Panel B",
        unique_id=PANEL_SERIAL_2,
        data={
            CONF_HOST: HOST_2,
            CONF_PORT: PORT,
            CONF_LINK_KEYS_JSON: LINK_KEYS_JSON,
            CONF_INTEGRATION_ID: "987654321098",
        },
    )


@pytest.mark.parametrize("service", SERVICES)
@pytest.mark.parametrize("shape", ["list", "string"])
async def test_panel_device_target_is_rejected_before_any_command(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    two_area_client: FakeClient,
    service: str,
    shape: str,
) -> None:
    """A panel device_id fails with panel_device_target before any panel call."""
    panel = _panel_device_id(mock_config_entry)
    two_area_client.calls.clear()
    target: dict[str, Any] = {"device_id": [panel] if shape == "list" else panel}
    _assert_panel_device_target(await _rejected(hass, service, target), service)
    assert two_area_client.calls == []


async def test_unbypass_panel_device_target_is_rejected(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    two_area_client: FakeClient,
) -> None:
    """bypass: false on the panel device is rejected the same way."""
    two_area_client.calls.clear()
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            BYPASS,
            {
                "device_id": [_panel_device_id(mock_config_entry)],
                ATTR_CODE: CODE,
                "bypass": False,
            },
            blocking=True,
        )
    _assert_panel_device_target(err.value, BYPASS)
    assert two_area_client.calls == []


@pytest.mark.parametrize("service", SERVICES)
@pytest.mark.parametrize("extra", ["area_device", "entity"])
async def test_mixed_panel_and_valid_target_is_rejected_whole(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    two_area_client: FakeClient,
    service: str,
    extra: str,
) -> None:
    """A panel device next to a valid target rejects the whole call."""
    panel = _panel_device_id(mock_config_entry)
    if extra == "area_device":
        target: dict[str, Any] = {"device_id": [_area_device_id(hass, 1), panel]}
    else:
        entity = ALARM if service == ARM else FRONT_DOOR
        target = {"device_id": [panel], "entity_id": [entity]}
    two_area_client.calls.clear()
    _assert_panel_device_target(await _rejected(hass, service, target), service)
    assert two_area_client.calls == []


@pytest.mark.parametrize(
    ("service", "key"), [(ARM, "no_alarm_panel_target"), (BYPASS, "no_zone_target")]
)
async def test_other_integration_device_keeps_no_target_error(
    hass: HomeAssistant,
    two_area_client: FakeClient,
    service: str,
    key: str,
) -> None:
    """A device from another integration keeps the empty-target error."""
    other = MockConfigEntry(domain="demo")
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("demo", "hub")}
    )
    two_area_client.calls.clear()
    err = await _rejected(hass, service, {"device_id": [device.id]})
    assert err.translation_key == key
    assert two_area_client.calls == []


@pytest.mark.parametrize("service", SERVICES)
async def test_second_loaded_panel_device_is_rejected(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    two_area_client: FakeClient,
    service: str,
) -> None:
    """The panel device of every loaded entry is rejected, not only the first."""
    entry_b = _second_panel_entry()
    entry_b.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry_b.entry_id)
    await hass.async_block_till_done()
    assert entry_b.state is ConfigEntryState.LOADED
    panels = [_panel_device_id(entry_b), _panel_device_id(mock_config_entry)]
    assert panels[0] != panels[1]
    two_area_client.calls.clear()
    for panel in panels:
        err = await _rejected(hass, service, {"device_id": [panel]})
        _assert_panel_device_target(err, service)
    assert two_area_client.calls == []


@pytest.mark.parametrize(
    ("service", "domain", "object_id"),
    [
        (ARM, "alarm_control_panel", "panel_b_house"),
        (BYPASS, "binary_sensor", "panel_b_house_front_door"),
    ],
)
async def test_unloaded_entry_panel_device_target_sends_nothing(
    hass: HomeAssistant,
    two_area_client: FakeClient,
    service: str,
    domain: str,
    object_id: str,
) -> None:
    """
    An unloaded entry's 0.2.0 panel device reaches no loaded panel.

    HA expands the panel device to its child area device, whose entity belongs to
    an entry that isn't loaded, so the call fails and nothing is sent.
    """
    entry_b = _second_panel_entry()
    entry_b.add_to_hass(hass)
    devices = dr.async_get(hass)
    panel_b = devices.async_get_or_create(
        config_entry_id=entry_b.entry_id,
        identifiers={(DOMAIN, PANEL_SERIAL_2)},
        name="Panel B",
    )
    child = devices.async_get_or_create_child(
        config_entry_id=entry_b.entry_id,
        identifiers={(DOMAIN, f"{PANEL_SERIAL_2}:area:1")},
        name="House",
        parent_device_id=panel_b.id,
    )
    er.async_get(hass).async_get_or_create(
        domain,
        DOMAIN,
        f"{PANEL_SERIAL_2}:1",
        suggested_object_id=object_id,
        config_entry=entry_b,
        device_id=child.id,
    )
    two_area_client.calls.clear()
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            service,
            _service_data(service, {"device_id": [panel_b.id]}),
            blocking=True,
        )
    assert two_area_client.calls == []


@pytest.mark.parametrize("service", SERVICES)
async def test_composite_device_id_holding_the_panel_sends_nothing(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    setup: Setup,
    service: str,
) -> None:
    """A composite device id split into the panel device is rejected before any call."""
    router = MockConfigEntry(domain="demo")
    router.add_to_hass(hass)
    staged = stage_composite_devices(
        hass,
        {
            mock_config_entry.entry_id: {(DOMAIN, PANEL_MAC)},
            router.entry_id: {("demo", "router")},
        },
    )
    client = OpenZonesClient()
    await setup(client)
    assert _panel_device_id(mock_config_entry) == staged[mock_config_entry.entry_id]
    client.calls.clear()
    err = await _rejected(hass, service, {"device_id": [COMPOSITE_DEVICE_ID]})
    _assert_panel_device_target(err, service)
    assert client.calls == []
