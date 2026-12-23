"""
Optional response data of elke27.alarm_arm_automatic (#299).

Loaded entry with a mocked elke27 client; response data is read through
``hass.services.async_call(..., return_response=True)``.
"""

from __future__ import annotations

import dataclasses
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from elke27_lib.errors import Elke27PanelError
import pytest
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.elke27 import services as integration
from custom_components.elke27.const import DOMAIN
from homeassistant.const import ATTR_CODE
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from tests.conftest import FakeClient, Setup, command_result, entity_ids, panel_snapshot

if TYPE_CHECKING:
    from elke27_lib import PanelSnapshot

    from homeassistant.core import HomeAssistant

ALARM = "alarm_control_panel.house"
CODE = "1234"
AREA_COUNT = 2


def _two_area_snapshot() -> PanelSnapshot:
    """Two areas, each with open zones; area 1 has one zone already bypassed."""
    base = panel_snapshot()
    area = base.areas[1]
    zone = base.zones[1]
    return dataclasses.replace(
        base,
        areas=MappingProxyType(
            {
                1: dataclasses.replace(area, ready=False),
                2: dataclasses.replace(area, area_id=2, name="Garage", ready=False),
            }
        ),
        zones=MappingProxyType(
            {
                1: dataclasses.replace(zone, open=True),
                2: dataclasses.replace(zone, zone_id=2, name="Back Door", open=False),
                3: dataclasses.replace(
                    zone, zone_id=3, name="Side Door", open=False, bypassed=True
                ),
                4: dataclasses.replace(
                    zone, zone_id=4, name="Garage Door", area_id=2, open=True
                ),
                5: dataclasses.replace(
                    zone, zone_id=5, name=None, area_id=2, open=True
                ),
            }
        ),
    )


def _one_area_open_snapshot() -> PanelSnapshot:
    """One area with one open zone and one closed zone."""
    base = panel_snapshot()
    zone = base.zones[1]
    return dataclasses.replace(
        base,
        areas=MappingProxyType({1: dataclasses.replace(base.areas[1], ready=False)}),
        zones=MappingProxyType(
            {
                1: dataclasses.replace(zone, open=True),
                2: dataclasses.replace(zone, zone_id=2, name="Back Door", open=False),
            }
        ),
    )


class ResponseClient(FakeClient):
    """Scripted writes; status replies report the area disarmed unless armed."""

    def __init__(
        self,
        snapshot: PanelSnapshot,
        *,
        status: dict[str, str] | None = None,
        status_after_refusal: str | None = None,
        refuse: dict[tuple[str, int], int] | None = None,
    ) -> None:
        """Start with a snapshot and optional per-write panel refusals."""
        super().__init__(command_result(refresh=True))
        self.snapshot = snapshot
        self.status = status or {"arm_state": "DISARMED"}
        self.status_after_refusal = status_after_refusal
        self.refuse = dict(refuse or {})
        self.refused = False

    async def _write(self, kind: str, **params: Any) -> Any:
        self.calls.append((kind, params))
        target = params.get("zone_id") if kind == "bypass" else params.get("area_id")
        code = self.refuse.get((kind, target))
        if code is not None:
            self.refused = True
            raise Elke27PanelError(code, "refused")
        return self.write_result

    async def _execute(self, command_key: str, **params: Any) -> Any:
        result = await super()._execute(command_key, **params)
        if command_key == "area_get_status":
            payload = dict(self.status)
            if self.refused and self.status_after_refusal is not None:
                payload = {"arm_state": self.status_after_refusal}
            return type(result).success(payload)
        return result


async def _call(
    hass: HomeAssistant,
    targets: list[str],
    *,
    mode: str = "away",
    return_response: bool = True,
) -> Any:
    """Call elke27.alarm_arm_automatic and return its response data."""
    return await hass.services.async_call(
        DOMAIN,
        "alarm_arm_automatic",
        {"entity_id": targets, "mode": mode, ATTR_CODE: CODE},
        blocking=True,
        return_response=return_response,
    )


def _zone(
    zone_id: int,
    name: str | None,
    label: str,
    entity_id: str | None,
    area_id: int,
    area_entity_id: str,
) -> dict[str, Any]:
    """Return the expected response entry for one bypassed zone."""
    return {
        "zone_id": zone_id,
        "name": name,
        "label": label,
        "entity_id": entity_id,
        "area_id": area_id,
        "area_entity_id": area_entity_id,
    }


def _zone_entity(hass: HomeAssistant, zone_id: int, entry_id: str) -> str | None:
    """Return the binary_sensor entity id registered for a zone."""
    registry = er.async_get(hass)
    for entry in registry.entities.values():
        if (
            entry.domain == "binary_sensor"
            and entry.platform == DOMAIN
            and entry.config_entry_id == entry_id
            and entry.unique_id.endswith(f":{zone_id}")
        ):
            return entry.entity_id
    return None


async def test_service_supports_optional_response(
    hass: HomeAssistant, setup: Setup
) -> None:
    """The service is registered with optional response support."""
    await setup(ResponseClient(panel_snapshot()))
    assert (
        hass.services.supports_response(DOMAIN, "alarm_arm_automatic")
        is SupportsResponse.OPTIONAL
    )


async def test_without_response_request_returns_none(
    hass: HomeAssistant, setup: Setup
) -> None:
    """A call that does not ask for a response gets None."""
    client = ResponseClient(_one_area_open_snapshot())
    await setup(client)
    assert await _call(hass, [ALARM], return_response=False) is None
    assert client.keys({"bypass", "arm"}) == ["bypass", "arm"]


async def test_single_area_armed_with_bypassed_zone(
    hass: HomeAssistant, setup: Setup, mock_config_entry: Any
) -> None:
    """An armed area reports the zone this call bypassed."""
    client = ResponseClient(_one_area_open_snapshot())
    await setup(client)
    front = _zone_entity(hass, 1, mock_config_entry.entry_id)
    assert front is not None
    zone = _zone(1, "Front Door", "Front Door (1)", front, 1, ALARM)
    response = await _call(hass, [ALARM])
    assert response == {
        "mode": "away",
        "any_bypassed": True,
        "bypassed_zone_labels": ["Front Door (1)"],
        "bypassed_zones": [zone],
        "areas": [
            {
                "entity_id": ALARM,
                "area_id": 1,
                "name": "House",
                "result": "armed",
                "bypassed_zones": [zone],
            }
        ],
    }


async def test_single_area_armed_without_bypassed_zones(
    hass: HomeAssistant, setup: Setup
) -> None:
    """An armed area with nothing to bypass reports empty lists."""
    client = ResponseClient(panel_snapshot())
    await setup(client)
    response = await _call(hass, [ALARM], mode="home")
    assert client.keys({"bypass", "arm"}) == ["arm"]
    assert response == {
        "mode": "home",
        "any_bypassed": False,
        "bypassed_zone_labels": [],
        "bypassed_zones": [],
        "areas": [
            {
                "entity_id": ALARM,
                "area_id": 1,
                "name": "House",
                "result": "armed",
                "bypassed_zones": [],
            }
        ],
    }


async def test_already_armed_area_is_skipped_with_empty_zones(
    hass: HomeAssistant, setup: Setup
) -> None:
    """A skipped armed area reports already_armed and no zones."""
    client = ResponseClient(
        _one_area_open_snapshot(), status={"arm_state": "ARMED_AWAY"}
    )
    await setup(client)
    response = await _call(hass, [ALARM])
    assert client.keys({"bypass", "arm"}) == []
    assert response["areas"][0]["result"] == "already_armed"
    assert response["areas"][0]["bypassed_zones"] == []
    assert response["any_bypassed"] is False


async def test_exit_delay_area_is_skipped_as_already_armed(
    hass: HomeAssistant, setup: Setup
) -> None:
    """An area in exit delay is skipped and reports already_armed."""
    client = ResponseClient(
        _one_area_open_snapshot(),
        status={
            "arm_state": "DISARMED",
            "arm_cmd_state": "ARMED_AWAY",
            "ee_timer": 30,
            "alarm_zone": "",
        },
    )
    await setup(client)
    response = await _call(hass, [ALARM])
    assert client.keys({"bypass", "arm"}) == []
    assert response["areas"][0]["result"] == "already_armed"


async def test_arm_11028_keeps_and_reports_bypassed_zones(
    hass: HomeAssistant, setup: Setup, mock_config_entry: Any
) -> None:
    """Panel 11028 on the arm keeps and reports this call's bypasses."""
    client = ResponseClient(
        _one_area_open_snapshot(),
        status_after_refusal="ARMED_AWAY",
        refuse={("arm", 1): 11028},
    )
    await setup(client)
    front = _zone_entity(hass, 1, mock_config_entry.entry_id)
    response = await _call(hass, [ALARM])
    assert client.keys({"bypass", "arm"}) == ["bypass", "arm"]
    area = response["areas"][0]
    assert area["result"] == "already_armed"
    assert [z["zone_id"] for z in area["bypassed_zones"]] == [1]
    assert area["bypassed_zones"][0]["entity_id"] == front
    assert response["bypassed_zone_labels"] == ["Front Door (1)"]
    assert response["any_bypassed"] is True


async def test_bypass_11028_reports_zones_bypassed_before_the_refusal(
    hass: HomeAssistant, setup: Setup
) -> None:
    """Panel 11028 on a bypass reports the zones bypassed before it."""
    snapshot = _one_area_open_snapshot()
    zones = dict(snapshot.zones)
    zones[2] = dataclasses.replace(zones[2], open=True)
    snapshot = dataclasses.replace(snapshot, zones=MappingProxyType(zones))
    client = ResponseClient(
        snapshot,
        status_after_refusal="ARMED_AWAY",
        refuse={("bypass", 2): 11028},
    )
    await setup(client)
    response = await _call(hass, [ALARM])
    assert client.keys({"bypass", "arm"}) == ["bypass", "bypass"]
    area = response["areas"][0]
    assert area["result"] == "already_armed"
    assert [z["zone_id"] for z in area["bypassed_zones"]] == [1]
    assert response["bypassed_zone_labels"] == ["Front Door (1)"]


async def test_multi_area_lists_zones_in_processing_order(
    hass: HomeAssistant, setup: Setup, mock_config_entry: Any
) -> None:
    """Several areas are listed in target processing order."""
    client = ResponseClient(_two_area_snapshot())
    await setup(client)
    panels = sorted(entity_ids(hass, "alarm_control_panel"))
    assert len(panels) == AREA_COUNT
    garage, house = panels
    assert garage.endswith(".garage")
    response = await _call(hass, panels)
    entry_id = mock_config_entry.entry_id
    z1 = _zone(
        1, "Front Door", "Front Door (1)", _zone_entity(hass, 1, entry_id), 1, house
    )
    z4 = _zone(
        4, "Garage Door", "Garage Door (4)", _zone_entity(hass, 4, entry_id), 2, garage
    )
    z5 = _zone(5, None, "5", _zone_entity(hass, 5, entry_id), 2, garage)
    assert response["bypassed_zones"] == [z4, z5, z1]
    assert response["bypassed_zone_labels"] == [
        "Garage Door (4)",
        "5",
        "Front Door (1)",
    ]
    assert response["any_bypassed"] is True
    assert [
        (a["entity_id"], a["area_id"], a["name"], a["result"])
        for a in response["areas"]
    ] == [
        (garage, 2, "Garage", "armed"),
        (house, 1, "House", "armed"),
    ]
    assert response["areas"][0]["bypassed_zones"] == [z4, z5]
    assert response["areas"][1]["bypassed_zones"] == [z1]
    bypassed_ids = [p["zone_id"] for k, p in client.calls if k == "bypass"]
    assert bypassed_ids == [4, 5, 1]


async def test_zone_without_binary_sensor_reports_null_entity_id(
    hass: HomeAssistant, setup: Setup, mock_config_entry: Any
) -> None:
    """A zone with no binary_sensor entity reports entity_id null."""
    client = ResponseClient(_one_area_open_snapshot())
    await setup(client)
    registry = er.async_get(hass)
    front = _zone_entity(hass, 1, mock_config_entry.entry_id)
    assert front is not None
    registry.async_remove(front)
    response = await _call(hass, [ALARM])
    assert response["bypassed_zones"][0]["entity_id"] is None
    assert response["bypassed_zones"][0]["label"] == "Front Door (1)"


async def test_failure_raises_without_response_data(
    hass: HomeAssistant, setup: Setup
) -> None:
    """A failed area still raises and fires the failure event."""
    client = ResponseClient(_one_area_open_snapshot(), refuse={("arm", 1): 11008})
    await setup(client)
    failures = async_capture_events(hass, "elke27_arm_automatic_failed")
    with pytest.raises(HomeAssistantError):
        await _call(hass, [ALARM])
    await hass.async_block_till_done()
    assert len(failures) == 1


async def test_partial_failure_raises_without_response_data(
    hass: HomeAssistant, setup: Setup
) -> None:
    """One failed area fails the whole call, with no response."""
    client = ResponseClient(_two_area_snapshot(), refuse={("arm", 2): 11008})
    await setup(client)
    panels = sorted(entity_ids(hass, "alarm_control_panel"))
    failures = async_capture_events(hass, "elke27_arm_automatic_failed")
    with pytest.raises(HomeAssistantError):
        await _call(hass, panels)
    await hass.async_block_till_done()
    assert len(failures) == 1


async def test_response_build_error_never_fails_a_successful_arm(
    hass: HomeAssistant, setup: Setup
) -> None:
    """A response build error does not fail a successful arm."""
    client = ResponseClient(_one_area_open_snapshot())
    await setup(client)
    with patch.object(
        integration, "zone_bypass_label", side_effect=RuntimeError("boom")
    ):
        response = await _call(hass, [ALARM])
    assert client.keys({"bypass", "arm"}) == ["bypass", "arm"]
    assert response == {
        "mode": "away",
        "any_bypassed": True,
        "bypassed_zone_labels": [],
        "bypassed_zones": [],
        "areas": [],
    }


async def test_response_build_error_keeps_labels_when_they_can_be_built(
    hass: HomeAssistant, setup: Setup
) -> None:
    """A build error after the labels still reports the bypassed zone labels."""
    client = ResponseClient(_one_area_open_snapshot())
    await setup(client)
    with patch.object(
        er.EntityRegistry, "async_get_entity_id", side_effect=RuntimeError("boom")
    ):
        response = await _call(hass, [ALARM])
    assert client.keys({"bypass", "arm"}) == ["bypass", "arm"]
    assert response == {
        "mode": "away",
        "any_bypassed": True,
        "bypassed_zone_labels": ["Front Door (1)"],
        "bypassed_zones": [],
        "areas": [],
    }


async def test_alarm_registry_entry_removed_after_arming_keeps_response(
    hass: HomeAssistant, setup: Setup, mock_config_entry: Any
) -> None:
    """The response uses data captured while arming, not a later registry lookup."""
    client = ResponseClient(_one_area_open_snapshot())
    await setup(client)
    front = _zone_entity(hass, 1, mock_config_entry.entry_id)
    real_get = er.EntityRegistry.async_get

    def _get(self: er.EntityRegistry, entity_id: str) -> Any:
        if entity_id == ALARM and "arm" in client.keys({"arm"}):
            return None
        return real_get(self, entity_id)

    with patch.object(er.EntityRegistry, "async_get", _get):
        response = await _call(hass, [ALARM])
    zone = _zone(1, "Front Door", "Front Door (1)", front, 1, ALARM)
    assert response["areas"] == [
        {
            "entity_id": ALARM,
            "area_id": 1,
            "name": "House",
            "result": "armed",
            "bypassed_zones": [zone],
        }
    ]
    assert response["bypassed_zones"] == [zone]


async def test_unnamed_panel_area_without_entity_name_reports_null(
    hass: HomeAssistant, setup: Setup
) -> None:
    """An area with no panel name and no entity name reports name null."""
    snapshot = _one_area_open_snapshot()
    areas = {1: dataclasses.replace(snapshot.areas[1], name="")}
    client = ResponseClient(
        dataclasses.replace(snapshot, areas=MappingProxyType(areas))
    )
    await setup(client)
    panel = entity_ids(hass, "alarm_control_panel")[0]
    response = await _call(hass, [panel])
    assert response["areas"][0]["entity_id"] == panel
    assert response["areas"][0]["name"] is None
    assert response["areas"][0]["result"] == "armed"
