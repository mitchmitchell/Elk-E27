"""Real zone_bypass service tests for pre-validation, rollback, and locking."""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import json
import logging
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from custom_components.elke27.coordinator import Elke27DataUpdateCoordinator
    from homeassistant.core import HomeAssistant
from unittest.mock import AsyncMock, MagicMock, patch

from elke27_lib import AreaState, ArmMode, PanelSnapshot, ZoneState
from elke27_lib.client import Result
from elke27_lib.errors import (
    E27Error,
    E27Timeout,
    Elke27AuthError,
    Elke27CommandOutcomeUnknownError,
    Elke27ConnectionError,
    Elke27DisconnectedError,
    Elke27InvalidArgument,
    Elke27PanelError,
    Elke27PinRequiredError,
    Elke27TimeoutError,
)
from elke27_lib.events import (
    UNSET_AT,
    UNSET_CLASSIFICATION,
    UNSET_ROUTE,
    UNSET_SEQ,
    UNSET_SESSION_ID,
    CsmSnapshotUpdated,
    DomainCsmChanged,
    ZonesStatusBulkUpdated,
    ZoneStatusUpdated,
)
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.elke27.const import (
    CONF_INTEGRATION_ID,
    CONF_LINK_KEYS_JSON,
    DOMAIN,
    ISSUE_ZONES_STILL_BYPASSED,
    ISSUE_ZONES_STILL_UNBYPASSED,
)
from custom_components.elke27.errors import (
    code_rejected_error,
    command_error,
    is_outcome_unknown_failure,
)
from custom_components.elke27.zone_notifications import (
    async_reconcile_still_changed_issues,
    notify_still_changed_zones_by_panel,
    zones_still_bypassed_issue_id,
    zones_still_unbypassed_issue_id,
)
from homeassistant.const import ATTR_CODE, CONF_HOST, CONF_PORT
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from tests.conftest import (
    HOST_2,
    LINK_KEYS_JSON,
    PANEL_MAC,
    PANEL_SERIAL_2,
    PORT,
    ClientHarness,
    FakeClient,
    Setup,
    command_result,
    connection_event,
    entity_ids,
    panel_snapshot,
    snapshot_with,
)

CODE = "1234"
KEY = PANEL_MAC
_ALARM_FOR_CUSTOM_BYPASS = "alarm_control_panel.house"
_REJECTED_PANEL_CODES = (11004, 11008, 11037)
_CUSTOM_BYPASS_REJECT = object()
PANEL_ERROR_CODE = 11033
PANEL_ERROR_MESSAGE = (
    "The panel couldn't complete the command. Try again. If it keeps happening,"
    " check the panel"
)


def _panel_refusal(message: str, *, code: int = PANEL_ERROR_CODE) -> Elke27PanelError:
    return Elke27PanelError(code, message)


def _patch_bypass(mock_client: ClientHarness, side_effect: Any) -> None:
    mock_client.client.async_set_zone_bypass = AsyncMock(side_effect=side_effect)


def _assert_mapped_panel_refusal(
    err: HomeAssistantError,
    library_error: Elke27PanelError,
    *,
    service_key: str,
) -> None:
    assert err.translation_key == service_key
    cause = err.__cause__
    assert isinstance(cause, HomeAssistantError)
    assert cause.translation_key == "panel_error"
    assert cause.__cause__ is library_error
    ph = err.translation_placeholders or {}
    assert ph.get("reason") == PANEL_ERROR_MESSAGE


def _three_zone_snapshot(*, zone2_bypassed: bool = False) -> PanelSnapshot:
    return dataclasses.replace(
        panel_snapshot(),
        areas=MappingProxyType(
            {
                1: AreaState(
                    area_id=1, name="House", ready=True, arm_mode=ArmMode.DISARMED
                )
            }
        ),
        zones=MappingProxyType(
            {
                1: ZoneState(
                    zone_id=1, name="Zone A", area_id=1, open=False, bypassed=False
                ),
                2: ZoneState(
                    zone_id=2,
                    name="Zone B",
                    area_id=1,
                    open=False,
                    bypassed=zone2_bypassed,
                ),
                3: ZoneState(
                    zone_id=3, name="Zone C", area_id=1, open=False, bypassed=False
                ),
            }
        ),
    )


def _all_bypassed_snapshot() -> PanelSnapshot:
    base = _three_zone_snapshot()
    return dataclasses.replace(
        base,
        zones=MappingProxyType(
            {
                zone_id: dataclasses.replace(zone, bypassed=True)
                for zone_id, zone in base.zones.items()
            }
        ),
    )


def _two_area_snapshot() -> PanelSnapshot:
    return dataclasses.replace(
        panel_snapshot(),
        areas=MappingProxyType(
            {
                1: AreaState(
                    area_id=1, name="House", ready=False, arm_mode=ArmMode.DISARMED
                ),
                2: AreaState(
                    area_id=2, name="Garage", ready=True, arm_mode=ArmMode.DISARMED
                ),
            }
        ),
        zones=MappingProxyType(
            {
                1: ZoneState(zone_id=1, name="Front Door", area_id=1, open=True),
                4: ZoneState(zone_id=4, name="Garage Door", area_id=2, open=False),
            }
        ),
    )


def _status_event(*zone_ids: int) -> ZonesStatusBulkUpdated:
    return ZonesStatusBulkUpdated(
        kind=ZonesStatusBulkUpdated.KIND,
        at=UNSET_AT,
        seq=UNSET_SEQ,
        classification=UNSET_CLASSIFICATION,
        route=UNSET_ROUTE,
        session_id=UNSET_SESSION_ID,
        updated_count=len(zone_ids),
        updated_ids=zone_ids,
    )


def _zone_status_event(zone_id: int, *, confirmed: bool = True) -> ZoneStatusUpdated:
    return ZoneStatusUpdated(
        kind=ZoneStatusUpdated.KIND,
        at=UNSET_AT,
        seq=UNSET_SEQ,
        classification=UNSET_CLASSIFICATION,
        route=UNSET_ROUTE,
        session_id=UNSET_SESSION_ID,
        zone_id=zone_id,
        changed_fields=(),
        status_confirmed=confirmed,
    )


class ThreeZoneClient(FakeClient):
    harness: ClientHarness

    def __init__(
        self,
        *,
        snapshot: PanelSnapshot | None = None,
        harness: ClientHarness | None = None,
    ) -> None:
        super().__init__(command_result(refresh=True))
        self.snapshot = snapshot or _three_zone_snapshot()
        if harness is not None:
            self.harness = harness

    async def _execute(self, command_key: str, **params: Any) -> Any:
        """Report every zone's status as the library does after a good read."""
        result = await super()._execute(command_key, **params)
        if command_key == "zone_get_all_zones_status" and result.ok:
            self.harness.emit(_status_event(*self.snapshot.zones))
        return result

    async def async_set_zone_bypass(self, zone_id: int, **params: Any) -> Any:
        """Apply the write to the snapshot, as the panel would."""
        result = await super().async_set_zone_bypass(zone_id, **params)
        self.snapshot = _zone_bypassed_snapshot(
            self.snapshot, zone_id, bypassed=params["bypassed"]
        )
        return result


class TwoAreaClient(FakeClient):
    def __init__(self) -> None:
        super().__init__(command_result(refresh=True))
        self.snapshot = _two_area_snapshot()


def _four_zone_two_area_snapshot() -> PanelSnapshot:
    return dataclasses.replace(
        panel_snapshot(),
        areas=MappingProxyType(
            {
                1: AreaState(
                    area_id=1, name="House", ready=True, arm_mode=ArmMode.DISARMED
                ),
                2: AreaState(
                    area_id=2, name="Garage", ready=True, arm_mode=ArmMode.DISARMED
                ),
            }
        ),
        zones=MappingProxyType(
            {
                1: ZoneState(zone_id=1, name="Aaa One", area_id=1, open=False),
                2: ZoneState(zone_id=2, name="Ccc Two", area_id=2, open=False),
                3: ZoneState(zone_id=3, name="Bbb Three", area_id=2, open=False),
                4: ZoneState(zone_id=4, name="Ddd Four", area_id=1, open=False),
            }
        ),
    )


class FourZoneClient(FakeClient):
    def __init__(self) -> None:
        super().__init__(command_result(refresh=True))
        self.snapshot = _four_zone_two_area_snapshot()


class _CustomBypassScriptedClient(FakeClient):
    def __init__(
        self,
        outcomes: list[BaseException | object | None],
        rejected_code: int,
    ) -> None:
        super().__init__(command_result(refresh=True))
        self.rejected_code = rejected_code
        self.outcomes = list(outcomes)
        self.snapshot = snapshot_with(
            panel_snapshot(),
            areas={1: AreaState(area_id=1, name="House", ready=False)},
            zones={
                1: ZoneState(zone_id=1, name="Front Door", area_id=1, open=True),
                2: ZoneState(zone_id=2, name="Back Door", area_id=1, open=True),
            },
        )

    async def _write(self, kind: str, **params: Any) -> Any:
        self.calls.append((kind, params))
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if outcome is _CUSTOM_BYPASS_REJECT:
            raise Elke27PanelError(self.rejected_code, "not authorized")
        if outcome is not None:
            raise outcome
        return self.write_result


def _bypass_calls(client: FakeClient) -> list[tuple[int, bool]]:
    return [
        (params["zone_id"], params["bypassed"])
        for kind, params in client.calls
        if kind == "bypass"
    ]


def _panel_bypass_calls(mock_client: ClientHarness) -> list[tuple[int, bool]]:
    out: list[tuple[int, bool]] = []
    mock = mock_client.client.async_set_zone_bypass
    for call in mock.await_args_list:
        zone_id = call.args[0]
        bypassed = call.kwargs["bypassed"]
        out.append((zone_id, bypassed))
    return out


def _panel_b_snapshot() -> PanelSnapshot:
    return dataclasses.replace(
        _three_zone_snapshot(),
        panel=dataclasses.replace(
            panel_snapshot().panel,
            mac=None,
            serial=PANEL_SERIAL_2,
            panel_name="Panel B",
        ),
    )


def _zone_entity_for_serial(
    hass: HomeAssistant, panel_serial: str, zone_id: int
) -> str:
    for entity_id in entity_ids(hass, "binary_sensor"):
        entry = er.async_get(hass).async_get(entity_id)
        if entry is not None and entry.unique_id == f"{panel_serial}:{zone_id}":
            return entity_id
    msg = f"zone {zone_id} on {panel_serial}"
    raise AssertionError(msg)


async def _setup_second_panel(
    hass: HomeAssistant, mock_client: ClientHarness, snapshot: PanelSnapshot
) -> ClientHarness:
    client_b = ThreeZoneClient(snapshot=snapshot)
    harness_b = ClientHarness()
    client_b.install(harness_b.client)
    harness_b.snapshot = snapshot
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
    with patch(
        "custom_components.elke27.coordinator.Elke27Client",
        return_value=harness_b.client,
    ):
        assert await hass.config_entries.async_setup(entry_b.entry_id)
        await hass.async_block_till_done()
    return harness_b


def _client_bypass_calls(harness: ClientHarness) -> list[tuple[int, bool]]:
    out: list[tuple[int, bool]] = []
    mock = harness.client.async_set_zone_bypass
    for call in mock.await_args_list:
        zone_id = call.args[0]
        bypassed = call.kwargs["bypassed"]
        out.append((zone_id, bypassed))
    return out


def _snapshot_with_crosslock_zones(snapshot: PanelSnapshot) -> PanelSnapshot:
    zones = dict(snapshot.zones)
    zones[91] = ZoneState(
        zone_id=91, name="Cross A", area_id=1, open=False, bypassed=False
    )
    zones[92] = ZoneState(
        zone_id=92, name="Cross B", area_id=1, open=False, bypassed=False
    )
    return dataclasses.replace(snapshot, zones=MappingProxyType(zones))


def _assert_entity_on_entry(hass: HomeAssistant, entity_id: str, entry_id: str) -> None:
    reg_entry = er.async_get(hass).async_get(entity_id)
    assert reg_entry is not None
    assert reg_entry.config_entry_id == entry_id


def _rename_zone_entity(hass: HomeAssistant, entity_id: str, object_id: str) -> str:
    new_id = f"binary_sensor.{object_id}"
    er.async_get(hass).async_update_entity(entity_id, new_entity_id=new_id)
    return new_id


def _crosslock_zone_entities(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    panel_serial: str,
    *,
    slug_91: str,
    slug_92: str,
) -> tuple[str, str]:
    entity_91 = _rename_zone_entity(
        hass, _zone_entity_for_serial(hass, panel_serial, 91), slug_91
    )
    entity_92 = _rename_zone_entity(
        hass, _zone_entity_for_serial(hass, panel_serial, 92), slug_92
    )
    _assert_entity_on_entry(hass, entity_91, entry.entry_id)
    _assert_entity_on_entry(hass, entity_92, entry.entry_id)
    return entity_91, entity_92


def _zone_entities(hass: HomeAssistant) -> dict[int, str]:
    mapping: dict[int, str] = {}
    for entity_id in entity_ids(hass, "binary_sensor"):
        entry = er.async_get(hass).async_get(entity_id)
        assert entry is not None
        zone_id = int(entry.unique_id.rsplit(":", 1)[-1])
        mapping[zone_id] = entity_id
    return mapping


@pytest.fixture(autouse=True)
def _panel_reports_status(
    mock_client: ClientHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ThreeZoneClient, "harness", mock_client, raising=False)


async def _call_zone_bypass(
    hass: HomeAssistant, entity_ids: list[str], *, bypass: bool = True
) -> None:
    try:
        await hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": entity_ids, "code": CODE, "bypass": bypass},
            blocking=True,
        )
    finally:
        await hass.async_block_till_done()


def _zone_bypassed_snapshot(
    snapshot: PanelSnapshot, zone_id: int, *, bypassed: bool
) -> PanelSnapshot:
    zones = dict(snapshot.zones)
    zones[zone_id] = dataclasses.replace(zones[zone_id], bypassed=bypassed)
    return dataclasses.replace(snapshot, zones=MappingProxyType(zones))


@pytest.fixture
async def three_zones(
    hass: HomeAssistant, setup: Setup, mock_client: ClientHarness
) -> tuple[FakeClient, ClientHarness]:
    client = ThreeZoneClient()
    await setup(client)
    assert len(_zone_entities(hass)) == 3
    return client, mock_client


@pytest.fixture
async def two_areas(
    hass: HomeAssistant, setup: Setup, mock_client: ClientHarness
) -> tuple[FakeClient, ClientHarness]:
    client = TwoAreaClient()
    await setup(client)
    assert len(entity_ids(hass, "alarm_control_panel")) == 2
    return client, mock_client


@pytest.mark.parametrize(
    ("bad_entity", "call_order"),
    [
        ("binary_sensor.aaa_demo_not_elke27", "first"),
        ("binary_sensor.house_zone_b_blocker", "middle"),
        ("binary_sensor.zzz_demo_not_elke27", "last"),
    ],
    ids=["invalid_first", "invalid_middle", "invalid_last"],
)
async def test_invalid_target_sends_nothing(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    bad_entity: str,
    call_order: str,
) -> None:
    client, _mock = three_zones
    zones = _zone_entities(hass)
    object_id = bad_entity.split(".", 1)[1]
    er.async_get(hass).async_get_or_create(
        "binary_sensor",
        "demo",
        f"demo:{object_id}",
        suggested_object_id=object_id,
    )
    order = [zones[1], zones[2], zones[3]]
    if call_order == "first":
        order = [bad_entity, *order]
    elif call_order == "middle":
        order = [zones[1], bad_entity, zones[2], zones[3]]
    else:
        order = [*order, bad_entity]
    client.calls.clear()
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": order, "code": CODE, "bypass": True},
            blocking=True,
        )
    assert err.value.translation_key == "entity_invalid_zone"
    assert _bypass_calls(client) == []


async def test_unknown_zone_in_list_sends_nothing(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, _mock = three_zones
    missing = (
        er.async_get(hass)
        .async_get_or_create(
            "binary_sensor",
            DOMAIN,
            f"{KEY}:99",
            config_entry=mock_config_entry,
            suggested_object_id="house_zone_b_missing",
        )
        .entity_id
    )
    zones = _zone_entities(hass)
    call_order = sorted([zones[3], missing, zones[1]])
    assert call_order == [zones[1], missing, zones[3]]
    client.calls.clear()
    with pytest.raises(ServiceValidationError) as err:
        await _call_zone_bypass(hass, call_order)
    assert err.value.translation_key == "zone_not_found"
    assert _bypass_calls(client) == []


async def test_panel_refusal_rolls_back_prior_zones(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    base = client.async_set_zone_bypass
    refusal = _panel_refusal("panel refused zone 2")

    async def _bypass(zone_id: int, **params: Any) -> Any:
        if zone_id == 2 and params.get("bypassed") is True:
            raise refusal
        return await base(zone_id, **params)

    client.calls.clear()
    _patch_bypass(mock_client, _bypass)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": [zones[1], zones[2], zones[3]], "code": CODE, "bypass": True},
            blocking=True,
        )
    _assert_mapped_panel_refusal(
        err.value, refusal, service_key="zone_bypass_failed_rolled_back_one"
    )
    ph = err.value.translation_placeholders or {}
    assert "1" in (ph.get("restored_zones") or "")
    assert "still_bypassed_zones" not in ph
    assert _panel_bypass_calls(mock_client) == [(1, True), (2, True), (1, False)]


async def test_failed_rollback_reports_still_bypassed(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    base = client.async_set_zone_bypass
    refusal = _panel_refusal("panel refused zone 2")

    async def _bypass(zone_id: int, **params: Any) -> Any:
        if zone_id == 2 and params.get("bypassed"):
            raise refusal
        if zone_id == 1 and params.get("bypassed") is False:
            raise _panel_refusal("rollback refused zone 1")
        return await base(zone_id, **params)

    client.calls.clear()
    _patch_bypass(mock_client, _bypass)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": [zones[1], zones[2], zones[3]], "code": CODE, "bypass": True},
            blocking=True,
        )
    _assert_mapped_panel_refusal(
        err.value,
        refusal,
        service_key="zone_bypass_failed_still_bypassed_no_restore_one",
    )
    ph = err.value.translation_placeholders or {}
    assert "1" in (ph.get("still_bypassed_zones") or "")
    assert "restored_zones" not in ph
    assert _panel_bypass_calls(mock_client) == [(1, True), (2, True), (1, False)]


async def test_already_bypassed_zone_is_skipped(
    hass: HomeAssistant,
    setup: Setup,
) -> None:
    client = ThreeZoneClient(snapshot=_three_zone_snapshot(zone2_bypassed=True))
    await setup(client)
    zones = _zone_entities(hass)
    client.calls.clear()
    await hass.services.async_call(
        DOMAIN,
        "zone_bypass",
        {"entity_id": [zones[1], zones[2], zones[3]], "code": CODE, "bypass": True},
        blocking=True,
    )
    assert _bypass_calls(client) == [(1, True), (3, True)]


async def test_duplicate_targets_send_once(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, _mock = three_zones
    zones = _zone_entities(hass)
    client.calls.clear()
    await hass.services.async_call(
        DOMAIN,
        "zone_bypass",
        {"entity_id": [zones[1], zones[1]], "code": CODE, "bypass": True},
        blocking=True,
    )
    assert _bypass_calls(client) == [(1, True)]


async def test_two_prior_zones_roll_back_in_reverse(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    refusal = _panel_refusal("panel refused zone 3")
    base = client.async_set_zone_bypass
    calls: list[tuple[int, bool]] = []

    async def _bypass(zone_id: int, **params: Any) -> Any:
        bypassed = params.get("bypassed")
        calls.append((zone_id, bypassed))
        if zone_id == 3 and bypassed:
            raise refusal
        return await base(zone_id, **params)

    client.calls.clear()
    _patch_bypass(mock_client, _bypass)
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2], zones[3]])
    _assert_mapped_panel_refusal(
        err.value, refusal, service_key="zone_bypass_failed_rolled_back_other"
    )
    assert calls == [(1, True), (2, True), (3, True), (2, False), (1, False)]
    ph = err.value.translation_placeholders or {}
    assert "1" in ph["restored_zones"]
    assert "2" in ph["restored_zones"]


async def test_pin_required_mid_list_rolls_back(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    pin_msg = "pin required"
    library_error = Elke27PinRequiredError(pin_msg)
    base = client.async_set_zone_bypass
    calls: list[tuple[int, bool]] = []

    async def _bypass(zone_id: int, **params: Any) -> Any:
        bypassed = params.get("bypassed")
        calls.append((zone_id, bypassed))
        if zone_id == 2 and bypassed:
            raise library_error
        return await base(zone_id, **params)

    client.calls.clear()
    _patch_bypass(mock_client, _bypass)
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert err.value.translation_key == "pin_required_bypass"
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_placeholders in (None, {})
    assert err.value.__cause__ is library_error
    assert calls == [(1, True), (2, True), (1, False)]


async def test_unacknowledged_mid_list_with_failed_rollback(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    _client, _mock = three_zones
    zones = _zone_entities(hass)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    coordinator = entry.runtime_data.coordinator
    original_bypass = coordinator.async_set_zone_bypass
    calls: list[tuple[int, bool]] = []

    async def _stub(zone_id: int, *, bypassed: bool, pin: str | None = None) -> bool:
        calls.append((zone_id, bypassed))
        if zone_id == 2 and bypassed:
            return False
        if zone_id == 1 and not bypassed:
            raise HomeAssistantError("rollback refused zone 1")
        return await original_bypass(zone_id, bypassed=bypassed, pin=pin)

    coordinator.async_set_zone_bypass = _stub
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert (
        err.value.translation_key
        == "zone_bypass_failed_not_acknowledged_still_bypassed_no_restore_one"
    )
    ph = err.value.translation_placeholders or {}
    assert "1" in (ph.get("still_bypassed_zones") or "")
    assert calls == [(1, True), (2, True), (1, False)]


async def test_unacknowledged_lists_rolled_back_zones(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    _client, _mock = three_zones
    zones = _zone_entities(hass)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    coordinator = entry.runtime_data.coordinator
    original_bypass = coordinator.async_set_zone_bypass

    async def _stub(zone_id: int, *, bypassed: bool, pin: str | None = None) -> bool:
        if zone_id == 2 and bypassed:
            return False
        return await original_bypass(zone_id, bypassed=bypassed, pin=pin)

    coordinator.async_set_zone_bypass = _stub
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert (
        err.value.translation_key
        == "zone_bypass_failed_not_acknowledged_rolled_back_one"
    )
    ph = err.value.translation_placeholders or {}
    assert "1" in (ph.get("restored_zones") or "")


async def test_code_rejected_mid_list_rolls_back_and_raises(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    base = client.async_set_zone_bypass

    panel_rejected = ServiceValidationError(
        translation_domain=DOMAIN, translation_key="code_rejected"
    )

    async def _bypass(zone_id: int, **params: Any) -> Any:
        if zone_id == 2 and params.get("bypassed") is True:
            raise panel_rejected
        return await base(zone_id, **params)

    client.calls.clear()
    _patch_bypass(mock_client, _bypass)
    with pytest.raises(ServiceValidationError) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert err.value.translation_key == "code_rejected"
    assert err.value.translation_domain == DOMAIN
    assert err.value is panel_rejected
    assert code_rejected_error(err.value) is err.value
    assert err.value.__cause__ is None
    assert _panel_bypass_calls(mock_client) == [(1, True), (2, True), (1, False)]


async def test_duplicate_targets_preserve_order_under_sorted_entity_ids(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    base = client.async_set_zone_bypass
    calls: list[tuple[int, bool]] = []

    async def _ok(zone_id: int, **params: Any) -> Any:
        calls.append((zone_id, params.get("bypassed")))
        return await base(zone_id, **params)

    client.calls.clear()
    _patch_bypass(mock_client, _ok)
    await _call_zone_bypass(hass, [zones[1], zones[1], zones[2], zones[1]])
    assert calls == [(1, True), (2, True)]


async def test_area_less_zone_skips_lock_and_still_bypasses(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
) -> None:
    base = _three_zone_snapshot()
    zones_map = dict(base.zones)
    zones_map[5] = ZoneState(
        zone_id=5, name="No area", area_id=None, open=False, bypassed=False
    )
    client = ThreeZoneClient(
        snapshot=dataclasses.replace(base, zones=MappingProxyType(zones_map))
    )
    await setup(client)
    zones = _zone_entities(hass)
    assert 5 in zones
    client.calls.clear()
    await _call_zone_bypass(hass, [zones[1], zones[5]])
    assert _panel_bypass_calls(mock_client) == [(1, True), (5, True)]


async def test_zone_already_bypassed_under_lock_is_not_sent_again(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    base = client.async_set_zone_bypass

    async def _bypass(zone_id: int, **params: Any) -> Any:
        result = await base(zone_id, **params)
        if zone_id == 1 and params.get("bypassed"):
            snap = _zone_bypassed_snapshot(client.snapshot, 1, bypassed=True)
            client.snapshot = _zone_bypassed_snapshot(snap, 2, bypassed=True)
        return result

    client.calls.clear()
    _patch_bypass(mock_client, _bypass)
    await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert _panel_bypass_calls(mock_client) == [(1, True)]


async def test_snapshot_missing_under_lock_rolls_back_and_reports(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    base = client.async_set_zone_bypass
    empty_snapshot = PanelSnapshot.empty()

    async def _bypass(zone_id: int, **params: Any) -> Any:
        result = await base(zone_id, **params)
        if zone_id == 1 and params.get("bypassed"):
            client.snapshot = empty_snapshot
        return result

    client.calls.clear()
    _patch_bypass(mock_client, _bypass)
    with pytest.raises(HomeAssistantError):
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert _panel_bypass_calls(mock_client) == [(1, True), (1, False)]


async def test_still_changed_after_rollback_logs_warning(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _mock = three_zones
    zones = _zone_entities(hass)
    base = client.async_set_zone_bypass
    caplog.set_level(logging.WARNING)

    refusal = _panel_refusal("panel refused zone 2")

    async def _bypass(zone_id: int, **params: Any) -> Any:
        if zone_id == 2 and params.get("bypassed"):
            raise refusal
        if zone_id == 1 and params.get("bypassed") is False:
            raise _panel_refusal("rollback refused zone 1")
        return await base(zone_id, **params)

    _patch_bypass(_mock, _bypass)
    with pytest.raises(HomeAssistantError):
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert any(
        "zones still changed after rollback" in record.message
        for record in caplog.records
    )


async def test_unconfirmed_zones_are_logged_by_number(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    client.read_ok = False
    _script_bypass(
        client,
        mock_client,
        {(2, True): TIMEOUT_APPLIED, (2, False): TIMEOUT_NOT_APPLIED},
    )
    caplog.set_level(logging.WARNING)
    with pytest.raises(HomeAssistantError):
        await _call_zone_bypass(hass, [zones[2]])
    assert "zones not confirmed after rollback: 2" in caplog.text


async def test_single_zone_unacknowledged_has_no_restore_clause(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    _client, _mock_client = three_zones
    zones = _zone_entities(hass)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    coordinator = entry.runtime_data.coordinator

    async def _never_ack(
        _zone_id: int, *, bypassed: bool, pin: str | None = None
    ) -> bool:
        return False

    coordinator.async_set_zone_bypass = _never_ack
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": [zones[1]], "code": CODE, "bypass": True},
            blocking=True,
        )
    assert err.value.translation_key == "zone_bypass_not_acknowledged"
    assert "restored_zones" not in (err.value.translation_placeholders or {})


async def test_two_panels_dedupe_same_zone_number(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
) -> None:
    client_a = ThreeZoneClient()
    await setup(client_a)
    harness_b = await _setup_second_panel(hass, mock_client, _panel_b_snapshot())
    zone_a1 = _zone_entity_for_serial(hass, PANEL_MAC, 1)
    zone_b1 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 1)
    await hass.services.async_call(
        DOMAIN,
        "zone_bypass",
        {"entity_id": [zone_a1, zone_b1], "code": CODE, "bypass": True},
        blocking=True,
    )
    assert _panel_bypass_calls(mock_client) == [(1, True)]
    assert _client_bypass_calls(harness_b) == [(1, True)]


async def test_two_panels_roll_back_all_prior_zones(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
) -> None:
    client_a = ThreeZoneClient()
    await setup(client_a)
    harness_b = await _setup_second_panel(hass, mock_client, _panel_b_snapshot())
    zone_a1 = _zone_entity_for_serial(hass, PANEL_MAC, 1)
    zone_a2 = _zone_entity_for_serial(hass, PANEL_MAC, 2)
    zone_b1 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 1)
    zone_b2 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 2)
    zone_b3 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 3)
    client_b = ThreeZoneClient(snapshot=_panel_b_snapshot(), harness=harness_b)
    client_b.install(harness_b.client)
    base_b = client_b.async_set_zone_bypass
    panel_b_attempts: list[tuple[int, bool]] = []
    refusal_b3 = _panel_refusal("panel B refused zone 3")

    async def _fail_b3(zone_id: int, **params: Any) -> Any:
        bypassed = params.get("bypassed")
        panel_b_attempts.append((zone_id, bypassed))
        if zone_id == 3 and bypassed is True:
            raise refusal_b3
        return await base_b(zone_id, **params)

    harness_b.client.async_set_zone_bypass = AsyncMock(side_effect=_fail_b3)
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(
            hass,
            [zone_a1, zone_a2, zone_b1, zone_b2, zone_b3],
        )
    _assert_mapped_panel_refusal(
        err.value, refusal_b3, service_key="zone_bypass_failed_rolled_back_other"
    )
    assert _panel_bypass_calls(mock_client) == [
        (1, True),
        (2, True),
        (2, False),
        (1, False),
    ]
    assert panel_b_attempts == [
        (1, True),
        (2, True),
        (3, True),
        (2, False),
        (1, False),
    ]
    ph = err.value.translation_placeholders or {}
    rolled = ph["restored_zones"]
    assert rolled.count("(1)") == 2
    assert rolled.count("(2)") == 2


async def test_two_panels_both_locks_held_during_send(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
) -> None:
    client_a = ThreeZoneClient()
    await setup(client_a)
    await _setup_second_panel(hass, mock_client, _panel_b_snapshot())
    zone_a1 = _zone_entity_for_serial(hass, PANEL_MAC, 1)
    zone_b1 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 1)
    entry_a = hass.config_entries.async_entries(DOMAIN)[0]
    entry_b = next(
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.unique_id == PANEL_SERIAL_2
    )
    coord_a = entry_a.runtime_data.coordinator
    coord_b = entry_b.runtime_data.coordinator
    holds: list[str] = []
    started = asyncio.Event()
    hold = asyncio.Event()
    base_a = client_a.async_set_zone_bypass

    def _wrap_lock(coordinator: Elke27DataUpdateCoordinator, label: str) -> None:
        base = coordinator.area_arm_lock

        def _lock(area_id: int) -> Any:
            lock = base(area_id)

            class Tracked:
                async def __aenter__(self) -> None:
                    holds.append(label)
                    await lock.acquire()

                async def __aexit__(self, *exc: object) -> None:
                    holds.remove(label)
                    lock.release()

            return Tracked()

        coordinator.area_arm_lock = _lock

    _wrap_lock(coord_a, "panel_a")
    _wrap_lock(coord_b, "panel_b")

    async def _slow_a(zone_id: int, **params: Any) -> Any:
        if zone_id == 1 and params.get("bypassed") is True:
            started.set()
            assert "panel_a" in holds
            assert "panel_b" in holds
            await hold.wait()
        return await base_a(zone_id, **params)

    _patch_bypass(mock_client, _slow_a)
    task = asyncio.create_task(_call_zone_bypass(hass, [zone_a1, zone_b1]))
    await started.wait()
    hold.set()
    await task


async def test_two_panels_first_panel_send_holds_second(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
) -> None:
    client_a = ThreeZoneClient()
    await setup(client_a)
    harness_b = await _setup_second_panel(hass, mock_client, _panel_b_snapshot())
    zone_a1 = _zone_entity_for_serial(hass, PANEL_MAC, 1)
    zone_a2 = _zone_entity_for_serial(hass, PANEL_MAC, 2)
    zone_b1 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 1)
    client_b = ThreeZoneClient(snapshot=_panel_b_snapshot(), harness=harness_b)
    client_b.install(harness_b.client)
    started_a = asyncio.Event()
    hold_a = asyncio.Event()
    base_a = client_a.async_set_zone_bypass
    base_b = client_b.async_set_zone_bypass
    b_calls: list[tuple[int, bool]] = []

    async def _slow_a(zone_id: int, **params: Any) -> Any:
        if zone_id == 1 and params.get("bypassed") is True:
            started_a.set()
            await hold_a.wait()
        return await base_a(zone_id, **params)

    async def _track_b(zone_id: int, **params: Any) -> Any:
        b_calls.append((zone_id, params.get("bypassed")))
        return await base_b(zone_id, **params)

    _patch_bypass(mock_client, _slow_a)
    harness_b.client.async_set_zone_bypass = AsyncMock(side_effect=_track_b)
    task = asyncio.create_task(_call_zone_bypass(hass, [zone_a1, zone_a2, zone_b1]))
    await started_a.wait()
    for _ in range(20):
        await asyncio.sleep(0)
    assert b_calls == []
    hold_a.set()
    await task
    assert _panel_bypass_calls(mock_client) == [(1, True), (2, True)]
    assert b_calls == [(1, True)]


async def test_two_panels_rollback_stays_on_originating_coordinator(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
) -> None:
    client_a = ThreeZoneClient()
    await setup(client_a)
    harness_b = await _setup_second_panel(hass, mock_client, _panel_b_snapshot())
    zone_a1 = _zone_entity_for_serial(hass, PANEL_MAC, 1)
    zone_b1 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 1)
    client_b = ThreeZoneClient(snapshot=_panel_b_snapshot(), harness=harness_b)
    client_b.install(harness_b.client)
    base_b = client_b.async_set_zone_bypass
    panel_b_attempts: list[tuple[int, bool]] = []

    refusal_b1 = _panel_refusal("panel B refused zone 1")

    async def _fail_b1(zone_id: int, **params: Any) -> Any:
        bypassed = params.get("bypassed")
        panel_b_attempts.append((zone_id, bypassed))
        if zone_id == 1 and bypassed is True:
            raise refusal_b1
        return await base_b(zone_id, **params)

    harness_b.client.async_set_zone_bypass = AsyncMock(side_effect=_fail_b1)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": [zone_a1, zone_b1], "code": CODE, "bypass": True},
            blocking=True,
        )
    assert _panel_bypass_calls(mock_client) == [(1, True), (1, False)]
    assert panel_b_attempts == [(1, True)]


async def test_unbypass_waits_for_lock_and_does_not_return_on_stale_pre_lock_state(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    base = client.async_set_zone_bypass
    hold_bypass = asyncio.Event()
    bypass_started = asyncio.Event()

    async def _slow_bypass(zone_id: int, **params: Any) -> Any:
        if zone_id == 1 and params.get("bypassed") is True:
            bypass_started.set()
            await hold_bypass.wait()
        result = await base(zone_id, **params)
        if zone_id == 1 and params.get("bypassed") is True:
            client.snapshot = _zone_bypassed_snapshot(
                client.snapshot, zone_id=1, bypassed=True
            )
        return result

    client.calls.clear()
    _patch_bypass(mock_client, _slow_bypass)
    bypass_task = asyncio.create_task(
        hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": [zones[1]], "code": CODE, "bypass": True},
            blocking=True,
        )
    )
    await bypass_started.wait()
    unbypass_task = asyncio.create_task(
        hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": [zones[1]], "code": CODE, "bypass": False},
            blocking=True,
        )
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert not unbypass_task.done()
    hold_bypass.set()
    await bypass_task
    await unbypass_task
    assert _panel_bypass_calls(mock_client) == [(1, True), (1, False)]


async def test_single_zone_pin_required_not_map_to_not_acknowledged(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    library_error = Elke27PinRequiredError("pin required")

    async def _pin(_zone_id: int, **_params: Any) -> Any:
        raise library_error

    client.calls.clear()
    _patch_bypass(mock_client, _pin)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": [zones[1]], "code": CODE, "bypass": True},
            blocking=True,
        )
    assert err.value.translation_key == "pin_required_bypass"
    assert err.value.__cause__ is library_error


async def test_single_zone_panel_error_keeps_original_cause_chain(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    inner = OSError("inner")
    library_error = _panel_refusal("panel refused")

    async def _fail(_zone_id: int, **_params: Any) -> Any:
        raise library_error from inner

    client.calls.clear()
    _patch_bypass(mock_client, _fail)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": [zones[1]], "code": CODE, "bypass": True},
            blocking=True,
        )
    assert err.value.translation_key == "panel_error"
    assert err.value.__cause__ is library_error
    assert library_error.__cause__ is inner


async def test_zone_vanished_under_lock_rolls_back_prior_changes(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    base = client.async_set_zone_bypass

    async def _bypass(zone_id: int, **params: Any) -> Any:
        result = await base(zone_id, **params)
        if zone_id == 1 and params.get("bypassed") is True:
            snap = _zone_bypassed_snapshot(client.snapshot, zone_id=1, bypassed=True)
            client.snapshot = dataclasses.replace(
                snap, zones=MappingProxyType({1: snap.zones[1]})
            )
        return result

    client.calls.clear()
    _patch_bypass(mock_client, _bypass)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": [zones[1], zones[2]], "code": CODE, "bypass": True},
            blocking=True,
        )
    assert err.value.translation_key == "zone_bypass_failed_rolled_back_one"
    ph = err.value.translation_placeholders or {}
    assert "isn't on the panel" in ph["reason"]
    assert "2" in ph["reason"]
    assert zones[2] not in ph["reason"]
    assert isinstance(err.value.__cause__, HomeAssistantError)
    assert err.value.__cause__.translation_key == "zone_not_found"
    assert _panel_bypass_calls(mock_client) == [(1, True), (1, False)]


_cross_role: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_cross_role", default=None
)


class _CrossBarrier:
    def __init__(self) -> None:
        self._first: dict[str, str | None] = {"x": None, "y": None}
        self.peer_blocked = asyncio.Event()
        self._mu = asyncio.Lock()

    async def after_first(self, role: str, panel: str) -> None:
        wait_peer = False
        async with self._mu:
            self._first[role] = panel
            other = "y" if role == "x" else "x"
            other_panel = self._first[other]
            if other_panel is not None and other_panel != panel:
                return
            wait_peer = other_panel is None
        if wait_peer:
            await self.peer_blocked.wait()
            self.peer_blocked.clear()


def _install_crosslock_barrier(
    coord_a: Elke27DataUpdateCoordinator,
    coord_b: Elke27DataUpdateCoordinator,
    *,
    entry_a_id: str,
    entry_b_id: str,
    barrier: _CrossBarrier,
) -> None:
    lock_counts: dict[int, int] = {}

    def _panel(entry_id: str) -> str:
        return "a" if entry_id == entry_a_id else "b"

    def _wrap(coordinator: Elke27DataUpdateCoordinator, entry_id: str) -> None:
        base = coordinator.area_arm_lock

        def _factory(area_id: int) -> Any:
            lock = base(area_id)

            class _Tracked:
                async def __aenter__(self) -> None:
                    role = _cross_role.get()
                    if role in ("x", "y") and lock.locked():
                        barrier.peer_blocked.set()
                    await lock.acquire()
                    if role not in ("x", "y"):
                        return
                    tid = id(asyncio.current_task())
                    lock_counts[tid] = lock_counts.get(tid, 0) + 1
                    if lock_counts[tid] == 1:
                        await barrier.after_first(role, _panel(entry_id))

                async def __aexit__(self, *exc: object) -> None:
                    lock.release()

            return _Tracked()

        coordinator.area_arm_lock = _factory

    _wrap(coord_a, entry_a_id)
    _wrap(coord_b, entry_b_id)


async def _zone_bypass_with_role(
    hass: HomeAssistant, entity_ids: list[str], role: str
) -> None:
    token = _cross_role.set(role)
    try:
        await hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": entity_ids, "code": CODE, "bypass": True},
            blocking=True,
        )
    finally:
        _cross_role.reset(token)


async def test_two_panels_crossing_lock_order_completes_with_sorted_entry_locks(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
) -> None:
    snap_a = _snapshot_with_crosslock_zones(_three_zone_snapshot())
    client_a = ThreeZoneClient(snapshot=snap_a)
    await setup(client_a)
    harness_b = await _setup_second_panel(
        hass,
        mock_client,
        _snapshot_with_crosslock_zones(_panel_b_snapshot()),
    )
    entry_a = hass.config_entries.async_entries(DOMAIN)[0]
    entry_b = next(
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.unique_id == PANEL_SERIAL_2
    )
    xa91, xa92 = _crosslock_zone_entities(
        hass,
        entry_a,
        PANEL_MAC,
        slug_91="aaa_panel_a_zone",
        slug_92="zzz_panel_a_zone",
    )
    xb91, xb92 = _crosslock_zone_entities(
        hass,
        entry_b,
        PANEL_SERIAL_2,
        slug_91="zzz_panel_b_zone",
        slug_92="aaa_panel_b_zone",
    )
    x_a, x_b = xa91, xb91
    y_b, y_a = xb92, xa92
    assert x_a < x_b
    assert y_b < y_a
    coord_a = entry_a.runtime_data.coordinator
    coord_b = entry_b.runtime_data.coordinator
    barrier = _CrossBarrier()
    _install_crosslock_barrier(
        coord_a,
        coord_b,
        entry_a_id=entry_a.entry_id,
        entry_b_id=entry_b.entry_id,
        barrier=barrier,
    )
    send_log: list[tuple[str, int, bool]] = []
    base_a = client_a.async_set_zone_bypass
    base_b = harness_b.client.async_set_zone_bypass

    async def _panel_a_send(zone_id: int, **params: Any) -> Any:
        bypassed = params.get("bypassed") is True
        send_log.append(("a", zone_id, bypassed))
        return await base_a(zone_id, **params)

    async def _panel_b_send(zone_id: int, **params: Any) -> Any:
        bypassed = params.get("bypassed") is True
        send_log.append(("b", zone_id, bypassed))
        return await base_b(zone_id, **params)

    client_a.calls.clear()
    _patch_bypass(mock_client, _panel_a_send)
    harness_b.client.async_set_zone_bypass = AsyncMock(side_effect=_panel_b_send)
    call_y = asyncio.create_task(_zone_bypass_with_role(hass, [y_b, y_a], "y"))
    call_x = asyncio.create_task(_zone_bypass_with_role(hass, [x_a, x_b], "x"))
    await asyncio.wait_for(asyncio.gather(call_x, call_y), timeout=10.0)
    panel_a = [
        (zone_id, bypassed) for panel, zone_id, bypassed in send_log if panel == "a"
    ]
    panel_b = [
        (zone_id, bypassed) for panel, zone_id, bypassed in send_log if panel == "b"
    ]
    assert sorted(panel_a) == [(91, True), (92, True)]
    assert sorted(panel_b) == [(91, True), (92, True)]
    assert sorted(_panel_bypass_calls(mock_client)) == [(91, True), (92, True)]
    assert sorted(_client_bypass_calls(harness_b)) == [(91, True), (92, True)]


async def test_successful_zone_bypass_clears_matching_still_unbypassed_issue(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    _client, _mock_client = three_zones
    zones = _zone_entities(hass)
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    notify_still_changed_zones_by_panel(
        hass,
        zones_by_config_entry={
            entry_id: [
                ZoneState(
                    zone_id=1, name="Zone A", area_id=1, open=False, bypassed=False
                )
            ]
        },
        bypass=False,
    )
    issue_id = zones_still_unbypassed_issue_id(entry_id)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    await _call_zone_bypass(hass, [zones[1]])
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_successful_bypass_keeps_remainder_on_still_unbypassed_issue(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    _client, _mock_client = three_zones
    zones = _zone_entities(hass)
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    notify_still_changed_zones_by_panel(
        hass,
        zones_by_config_entry={
            entry_id: [
                ZoneState(
                    zone_id=1, name="Zone A", area_id=1, open=False, bypassed=False
                ),
                ZoneState(
                    zone_id=2, name="Zone B", area_id=1, open=False, bypassed=False
                ),
            ]
        },
        bypass=False,
    )
    issue_id = zones_still_unbypassed_issue_id(entry_id)
    await _call_zone_bypass(hass, [zones[1]])
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert "2" in ((issue.translation_placeholders or {}).get("zones") or "")
    assert (issue.data or {}).get("zone_ids") == "2"


async def test_successful_unbypass_deletes_last_bypassed_still_changed_issue(
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    client = ThreeZoneClient(snapshot=_three_zone_snapshot(zone2_bypassed=True))
    await setup(client)
    zones = _zone_entities(hass)
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    notify_still_changed_zones_by_panel(
        hass,
        zones_by_config_entry={
            entry_id: [
                ZoneState(
                    zone_id=2, name="Zone B", area_id=1, open=False, bypassed=True
                ),
            ]
        },
        bypass=True,
    )
    issue_id = zones_still_bypassed_issue_id(entry_id)
    await _call_zone_bypass(hass, [zones[2]], bypass=False)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_successful_bypass_keeps_a_zone_the_panel_still_shows_bypassed(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, _mock_client = three_zones
    client.snapshot = _zone_bypassed_snapshot(client.snapshot, 1, bypassed=True)
    zones = _zone_entities(hass)
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    notify_still_changed_zones_by_panel(
        hass,
        zones_by_config_entry={
            entry_id: [
                ZoneState(
                    zone_id=1, name="Zone A", area_id=1, open=False, bypassed=True
                ),
            ]
        },
        bypass=True,
    )
    issue_id = zones_still_bypassed_issue_id(entry_id)
    await _call_zone_bypass(hass, [zones[2]])
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert "1" in ((issue.translation_placeholders or {}).get("zones") or "")
    assert (issue.data or {}).get("zone_ids") == "1"


async def test_unbypass_skipped_already_unbypassed_clears_still_bypassed_issue(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    _client, _mock_client = three_zones
    zones = _zone_entities(hass)
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    notify_still_changed_zones_by_panel(
        hass,
        zones_by_config_entry={
            entry_id: [
                ZoneState(
                    zone_id=1, name="Zone A", area_id=1, open=False, bypassed=True
                ),
            ]
        },
        bypass=True,
    )
    issue_id = zones_still_bypassed_issue_id(entry_id)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    await _call_zone_bypass(hass, [zones[1]], bypass=False)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_skipped_at_target_trims_coordinator_observed_zone_from_issue(
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    client = ThreeZoneClient(snapshot=_three_zone_snapshot(zone2_bypassed=True))
    await setup(client)
    zones = _zone_entities(hass)
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    notify_still_changed_zones_by_panel(
        hass,
        zones_by_config_entry={
            entry_id: [
                ZoneState(
                    zone_id=1, name="Zone A", area_id=1, open=False, bypassed=True
                ),
                ZoneState(
                    zone_id=2, name="Zone B", area_id=1, open=False, bypassed=True
                ),
            ]
        },
        bypass=True,
    )
    issue_id = zones_still_bypassed_issue_id(entry_id)
    await _call_zone_bypass(hass, [zones[1]], bypass=False)
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert "2" in ((issue.translation_placeholders or {}).get("zones") or "")
    assert (issue.data or {}).get("zone_ids") == "2"


@pytest.mark.parametrize("service_bypass", [True, False], ids=["bypass", "unbypass"])
async def test_trimmed_still_changed_issue_keeps_its_kind(
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
    service_bypass: bool,
) -> None:
    await setup(
        ThreeZoneClient(
            snapshot=_three_zone_snapshot(zone2_bypassed=not service_bypass)
        )
    )
    zones = _zone_entities(hass)
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    issue_bypassed = not service_bypass
    notify_still_changed_zones_by_panel(
        hass,
        zones_by_config_entry={
            entry_id: [
                ZoneState(
                    zone_id=1,
                    name="Zone A",
                    area_id=1,
                    open=False,
                    bypassed=issue_bypassed,
                ),
                ZoneState(
                    zone_id=3,
                    name="Zone C",
                    area_id=1,
                    open=False,
                    bypassed=issue_bypassed,
                ),
            ]
        },
        bypass=issue_bypassed,
    )
    await _call_zone_bypass(hass, [zones[1]], bypass=service_bypass)
    issue_id = (
        zones_still_bypassed_issue_id(entry_id)
        if issue_bypassed
        else zones_still_unbypassed_issue_id(entry_id)
    )
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert "3" in ((issue.translation_placeholders or {}).get("zones") or "")
    assert (issue.data or {}).get("zone_ids") == "3"
    base = (
        ISSUE_ZONES_STILL_BYPASSED if issue_bypassed else ISSUE_ZONES_STILL_UNBYPASSED
    )
    assert issue.translation_key == f"{base}_one"
    assert issue.is_fixable is False
    assert issue.severity == ir.IssueSeverity.WARNING


async def test_bypass_of_every_listed_zone_deletes_still_unbypassed_issue(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    _client, _mock_client = three_zones
    zones = _zone_entities(hass)
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    notify_still_changed_zones_by_panel(
        hass,
        zones_by_config_entry={
            entry_id: [
                ZoneState(
                    zone_id=1, name="Zone A", area_id=1, open=False, bypassed=False
                ),
                ZoneState(
                    zone_id=3, name="Zone C", area_id=1, open=False, bypassed=False
                ),
            ]
        },
        bypass=False,
    )
    issue_id = zones_still_unbypassed_issue_id(entry_id)
    await _call_zone_bypass(hass, [zones[1], zones[3]])
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_successful_unbypass_leaves_unrelated_still_unbypassed_issue(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    _client, _mock_client = three_zones
    zones = _zone_entities(hass)
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    notify_still_changed_zones_by_panel(
        hass,
        zones_by_config_entry={
            entry_id: [
                ZoneState(
                    zone_id=1, name="Zone A", area_id=1, open=False, bypassed=False
                ),
            ]
        },
        bypass=False,
    )
    issue_id = zones_still_unbypassed_issue_id(entry_id)
    await _call_zone_bypass(hass, [zones[2]])
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert "1" in ((issue.translation_placeholders or {}).get("zones") or "")
    assert (issue.data or {}).get("zone_ids") == "1"


async def test_code_rejected_after_partial_rollback_shows_notification(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    base = client.async_set_zone_bypass

    async def _bypass(zone_id: int, **params: Any) -> Any:
        if zone_id == 2 and params.get("bypassed") is True:
            raise ServiceValidationError(translation_key="code_rejected")
        if zone_id == 1 and params.get("bypassed") is False:
            raise _panel_refusal("rollback refused zone 1")
        return await base(zone_id, **params)

    client.calls.clear()
    _patch_bypass(mock_client, _bypass)

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": [zones[1], zones[2]], "code": CODE, "bypass": True},
            blocking=True,
        )
    assert err.value.translation_key == "code_rejected"
    assert err.value.__cause__ is None
    issue = issue_registry.async_get_issue(
        DOMAIN, zones_still_bypassed_issue_id(entry_id)
    )
    assert issue is not None
    assert issue.translation_key == f"{ISSUE_ZONES_STILL_BYPASSED}_one"
    assert issue.is_fixable is False
    assert "1" in ((issue.translation_placeholders or {}).get("zones") or "")


async def test_pin_required_after_partial_rollback_shows_notification(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    base = client.async_set_zone_bypass
    library_error = Elke27PinRequiredError("pin required")

    async def _bypass(zone_id: int, **params: Any) -> Any:
        bypassed = params.get("bypassed")
        if zone_id == 2 and bypassed:
            raise library_error
        if zone_id == 1 and not bypassed:
            raise _panel_refusal("rollback refused")
        return await base(zone_id, **params)

    client.calls.clear()
    _patch_bypass(mock_client, _bypass)

    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert err.value.translation_key == "pin_required_bypass"
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_placeholders in (None, {})
    assert err.value.__cause__ is library_error
    issue = issue_registry.async_get_issue(
        DOMAIN, zones_still_bypassed_issue_id(entry_id)
    )
    assert issue is not None
    assert "1" in ((issue.translation_placeholders or {}).get("zones") or "")


async def test_two_panels_still_changed_notifications_per_entry(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
) -> None:
    client_a = ThreeZoneClient()
    await setup(client_a)
    harness_b = await _setup_second_panel(hass, mock_client, _panel_b_snapshot())
    entry_a = hass.config_entries.async_entries(DOMAIN)[0]
    entry_b = next(
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.unique_id == PANEL_SERIAL_2
    )
    zone_a1 = _zone_entity_for_serial(hass, PANEL_MAC, 1)
    zone_a2 = _zone_entity_for_serial(hass, PANEL_MAC, 2)
    zone_b1 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 1)
    base_a = client_a.async_set_zone_bypass
    base_b = harness_b.client.async_set_zone_bypass
    rollback_refused = _panel_refusal("rollback refused")

    async def _a(zone_id: int, **params: Any) -> Any:
        if zone_id == 1 and params.get("bypassed") is False:
            raise rollback_refused
        return await base_a(zone_id, **params)

    async def _b(zone_id: int, **params: Any) -> Any:
        if zone_id == 1 and params.get("bypassed") is False:
            raise rollback_refused
        return await base_b(zone_id, **params)

    client_a.calls.clear()
    harness_b.client.async_set_zone_bypass = AsyncMock(side_effect=_b)
    panel_rejected = ServiceValidationError(
        translation_domain=DOMAIN, translation_key="code_rejected"
    )

    async def _fail_a2(zone_id: int, **params: Any) -> Any:
        if zone_id == 2 and params.get("bypassed") is True:
            raise panel_rejected
        return await _a(zone_id, **params)

    _patch_bypass(mock_client, _fail_a2)

    with pytest.raises(ServiceValidationError) as err:
        await _call_zone_bypass(hass, [zone_a1, zone_b1, zone_a2])
    assert err.value is panel_rejected
    issue_a = issue_registry.async_get_issue(
        DOMAIN, zones_still_bypassed_issue_id(entry_a.entry_id)
    )
    issue_b = issue_registry.async_get_issue(
        DOMAIN, zones_still_bypassed_issue_id(entry_b.entry_id)
    )
    assert issue_a is not None
    assert issue_b is not None
    assert "1" in ((issue_a.translation_placeholders or {}).get("zones") or "")
    assert "1" in ((issue_b.translation_placeholders or {}).get("zones") or "")


async def test_unbypass_failed_rebypass_rollback_reports_still_unbypassed(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
) -> None:
    client = ThreeZoneClient(snapshot=_all_bypassed_snapshot())
    await setup(client)
    zones = _zone_entities(hass)
    base = client.async_set_zone_bypass
    refusal = _panel_refusal("panel refused zone 2 un-bypass")

    async def _bypass(zone_id: int, **params: Any) -> Any:
        if zone_id == 2 and params.get("bypassed") is False:
            raise refusal
        if zone_id == 1 and params.get("bypassed") is True:
            raise _panel_refusal("rollback refused zone 1 re-bypass")
        return await base(zone_id, **params)

    client.calls.clear()
    _patch_bypass(mock_client, _bypass)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {
                "entity_id": [zones[1], zones[2], zones[3]],
                "code": CODE,
                "bypass": False,
            },
            blocking=True,
        )
    _assert_mapped_panel_refusal(
        err.value,
        refusal,
        service_key="zone_bypass_failed_still_unbypassed_no_restore_one",
    )
    ph = err.value.translation_placeholders or {}
    assert "1" in (ph.get("no_longer_bypassed_zones") or "")
    assert "restored_zones" not in ph


async def test_unbypass_refusal_re_bypasses_prior_zones(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
) -> None:
    client = ThreeZoneClient(snapshot=_all_bypassed_snapshot())
    await setup(client)
    zones = _zone_entities(hass)
    base = client.async_set_zone_bypass
    refusal = _panel_refusal("panel refused zone 2 un-bypass")

    async def _bypass(zone_id: int, **params: Any) -> Any:
        if zone_id == 2 and params.get("bypassed") is False:
            raise refusal
        return await base(zone_id, **params)

    client.calls.clear()
    _patch_bypass(mock_client, _bypass)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {
                "entity_id": [zones[1], zones[2], zones[3]],
                "code": CODE,
                "bypass": False,
            },
            blocking=True,
        )
    _assert_mapped_panel_refusal(
        err.value, refusal, service_key="zone_bypass_failed_rolled_back_one"
    )
    assert _panel_bypass_calls(mock_client) == [(1, False), (2, False), (1, True)]


async def test_rollback_keeps_area_lock_while_unbypass_blocked(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    coordinator = entry.runtime_data.coordinator
    original_bypass = coordinator.async_set_zone_bypass
    panel_calls: list[tuple[int, bool]] = []
    rollback_reached = asyncio.Event()
    hold_rollback = asyncio.Event()
    send_index = 0

    async def _coordinator_bypass(
        zone_id: int, *, bypassed: bool, pin: str | None = None
    ) -> bool:
        nonlocal send_index
        if zone_id == 3 and send_index >= 2:
            return await original_bypass(zone_id, bypassed=bypassed, pin=pin)
        send_index += 1
        if send_index == 1:
            panel_calls.append((zone_id, bypassed))
            return await original_bypass(zone_id, bypassed=bypassed, pin=pin)
        if send_index == 2:
            panel_calls.append((zone_id, bypassed))
            raise HomeAssistantError("panel refused zone 2")
        assert send_index == 3
        rollback_reached.set()
        await hold_rollback.wait()
        ok = await original_bypass(zone_id, bypassed=bypassed, pin=pin)
        panel_calls.append((zone_id, bypassed))
        return ok

    coordinator.async_set_zone_bypass = _coordinator_bypass
    client.calls.clear()

    first = asyncio.create_task(
        hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": [zones[1], zones[2], zones[3]], "code": CODE, "bypass": True},
            blocking=True,
        )
    )
    await rollback_reached.wait()
    second = asyncio.create_task(
        hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": [zones[3]], "code": CODE, "bypass": True},
            blocking=True,
        )
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert panel_calls == [(1, True), (2, True)]
    assert _panel_bypass_calls(mock_client) == [(1, True)]
    assert not second.done()
    hold_rollback.set()
    with pytest.raises(HomeAssistantError):
        await first
    await second
    assert _panel_bypass_calls(mock_client) == [
        (1, True),
        (1, False),
        (3, True),
    ]


async def test_two_area_locks_block_arm_automatic_until_done(
    hass: HomeAssistant,
    two_areas: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = two_areas
    zones = _zone_entities(hass)
    alarms = sorted(entity_ids(hass, "alarm_control_panel"))
    first_bypass = asyncio.Event()
    hold = asyncio.Event()
    base = client.async_set_zone_bypass

    async def _bypass(zone_id: int, **params: Any) -> Any:
        if zone_id == 1 and params.get("bypassed"):
            first_bypass.set()
            await hold.wait()
        return await base(zone_id, **params)

    client.calls.clear()
    _patch_bypass(mock_client, _bypass)

    bypass_task = asyncio.create_task(
        hass.services.async_call(
            DOMAIN,
            "zone_bypass",
            {"entity_id": [zones[1], zones[4]], "code": CODE, "bypass": True},
            blocking=True,
        )
    )
    await first_bypass.wait()
    arm_task = asyncio.create_task(
        hass.services.async_call(
            DOMAIN,
            "alarm_arm_automatic",
            {"entity_id": alarms[1], "mode": "away", ATTR_CODE: CODE},
            blocking=True,
        )
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert not arm_task.done()
    assert not any(kind == "arm" for kind, _ in client.calls)
    hold.set()
    await bypass_task
    await arm_task
    assert any(kind == "bypass" for kind, _ in client.calls)
    assert any(kind == "arm" for kind, _ in client.calls)


async def test_same_panel_crossing_area_lock_order_completes(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
) -> None:
    client = FourZoneClient()
    await setup(client)
    raw = _zone_entities(hass)
    zones = {
        1: _rename_zone_entity(hass, raw[1], "aaa_z"),
        2: _rename_zone_entity(hass, raw[2], "ccc_z"),
        3: _rename_zone_entity(hass, raw[3], "bbb_z"),
        4: _rename_zone_entity(hass, raw[4], "ddd_z"),
    }
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    coordinator = entry.runtime_data.coordinator
    barrier = _CrossBarrier()
    counts: dict[int, int] = {}
    base = coordinator.area_arm_lock

    def _factory(area_id: int) -> Any:
        lock = base(area_id)

        class _Tracked:
            async def __aenter__(self) -> None:
                role = _cross_role.get()
                if role in ("x", "y") and lock.locked():
                    barrier.peer_blocked.set()
                await lock.acquire()
                if role not in ("x", "y"):
                    return
                tid = id(asyncio.current_task())
                counts[tid] = counts.get(tid, 0) + 1
                if counts[tid] == 1:
                    await barrier.after_first(role, f"area{area_id}")

            async def __aexit__(self, *exc: object) -> None:
                lock.release()

        return _Tracked()

    coordinator.area_arm_lock = _factory
    call_y = asyncio.create_task(
        _zone_bypass_with_role(hass, [zones[3], zones[4]], "y")
    )
    call_x = asyncio.create_task(
        _zone_bypass_with_role(hass, [zones[1], zones[2]], "x")
    )
    await asyncio.wait_for(asyncio.gather(call_x, call_y), timeout=15.0)
    assert sorted(_panel_bypass_calls(mock_client)) == [
        (1, True),
        (2, True),
        (3, True),
        (4, True),
    ]


async def test_same_area_two_zones_do_not_self_deadlock(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    _client, mock_client = three_zones
    zones = _zone_entities(hass)
    await asyncio.wait_for(_call_zone_bypass(hass, [zones[1], zones[2]]), timeout=10.0)
    assert _panel_bypass_calls(mock_client) == [(1, True), (2, True)]


async def _mixed_bypass_failure(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    *,
    bypass: bool,
    ack_false: bool,
) -> HomeAssistantError:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data.coordinator
    if not bypass:
        client.snapshot = _all_bypassed_snapshot()
        coordinator.async_set_updated_data(client.snapshot)
    if ack_false:
        original_bypass = coordinator.async_set_zone_bypass

        async def _never_forward(
            zone_id: int, *, bypassed: bool, pin: str | None = None
        ) -> bool:
            forward = bypassed is bypass
            if zone_id == 3 and forward:
                return False
            if zone_id == 1 and not forward:
                raise HomeAssistantError("rollback refused one")
            return await original_bypass(zone_id, bypassed=bypassed, pin=pin)

        coordinator.async_set_zone_bypass = _never_forward
    else:
        base = client.async_set_zone_bypass
        refusal = _panel_refusal("panel refused three")

        async def _send(zone_id: int, **params: Any) -> Any:
            bypassed = params.get("bypassed")
            forward = bypassed is bypass
            if zone_id == 3 and forward:
                raise refusal
            if zone_id == 1 and not forward:
                raise _panel_refusal("rollback refused one")
            return await base(zone_id, **params)

        client.calls.clear()
        _patch_bypass(mock_client, _send)
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2], zones[3]], bypass=bypass)
    return err.value


@pytest.mark.parametrize(
    ("bypass", "ack_false", "key"),
    [
        (True, False, "zone_bypass_failed_still_bypassed_one_one"),
        (False, False, "zone_bypass_failed_still_unbypassed_one_one"),
        (True, True, "zone_bypass_failed_not_acknowledged_still_bypassed_one_one"),
        (False, True, "zone_bypass_failed_not_acknowledged_still_unbypassed_one_one"),
    ],
)
async def test_mixed_rollback_still_and_unacknowledged_keys(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    bypass: bool,
    ack_false: bool,
    key: str,
) -> None:
    err = await _mixed_bypass_failure(
        hass, three_zones, bypass=bypass, ack_false=ack_false
    )
    assert err.translation_key == key
    ph = err.translation_placeholders or {}
    assert "2" in (ph["restored_zones"] or "")
    if bypass:
        assert "1" in (ph["still_bypassed_zones"] or "")
    else:
        assert "1" in (ph["no_longer_bypassed_zones"] or "")
    if ack_false:
        assert err.__cause__ is None
    else:
        library_error = err.__cause__.__cause__
        assert isinstance(library_error, Elke27PanelError)
        _assert_mapped_panel_refusal(err, library_error, service_key=key)


async def test_rollback_failed_keeps_service_failure_reason(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    base = client.async_set_zone_bypass
    refusal = _panel_refusal("panel refused two")

    async def _send(zone_id: int, **params: Any) -> Any:
        if zone_id == 2 and params.get("bypassed"):
            raise refusal
        if zone_id == 1 and params.get("bypassed") is False:
            raise _panel_refusal("rollback refused one")
        return await base(zone_id, **params)

    _patch_bypass(mock_client, _send)
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    _assert_mapped_panel_refusal(
        err.value,
        refusal,
        service_key="zone_bypass_failed_still_bypassed_no_restore_one",
    )


async def test_partial_rollback_lists_every_still_bypassed_zone_on_one_panel(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    base = client.async_set_zone_bypass
    rejected = ServiceValidationError(
        translation_domain=DOMAIN, translation_key="code_rejected"
    )

    async def _send(zone_id: int, **params: Any) -> Any:
        if zone_id == 3 and params.get("bypassed"):
            raise rejected
        if zone_id in (1, 2) and params.get("bypassed") is False:
            raise _panel_refusal("rollback refused")
        return await base(zone_id, **params)

    _patch_bypass(mock_client, _send)

    with pytest.raises(ServiceValidationError):
        await _call_zone_bypass(hass, [zones[1], zones[2], zones[3]])
    issue = issue_registry.async_get_issue(
        DOMAIN, zones_still_bypassed_issue_id(entry_id)
    )
    assert issue is not None
    assert "1" in ((issue.translation_placeholders or {}).get("zones") or "")
    assert "2" in ((issue.translation_placeholders or {}).get("zones") or "")
    assert (issue.data or {}).get("zone_ids") == "1, 2"


async def test_two_panels_still_changed_lists_both_panels_in_error_and_log(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client_a = ThreeZoneClient()
    await setup(client_a)
    harness_b = await _setup_second_panel(hass, mock_client, _panel_b_snapshot())
    za1 = _zone_entity_for_serial(hass, PANEL_MAC, 1)
    za2 = _zone_entity_for_serial(hass, PANEL_MAC, 2)
    zb1 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 1)
    base_a = client_a.async_set_zone_bypass
    base_b = harness_b.client.async_set_zone_bypass

    refusal_a2 = _panel_refusal("panel refused a2")

    async def _a(zone_id: int, **params: Any) -> Any:
        if zone_id == 2 and params.get("bypassed"):
            raise refusal_a2
        if zone_id == 1 and params.get("bypassed") is False:
            raise _panel_refusal("rb refused a1")
        return await base_a(zone_id, **params)

    async def _b(zone_id: int, **params: Any) -> Any:
        if zone_id == 1 and params.get("bypassed") is False:
            raise _panel_refusal("rb refused b1")
        return await base_b(zone_id, **params)

    _patch_bypass(mock_client, _a)
    harness_b.client.async_set_zone_bypass = AsyncMock(side_effect=_b)
    caplog.set_level(logging.WARNING)
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [za1, zb1, za2])
    ph = err.value.translation_placeholders or {}
    assert "1" in (ph["still_bypassed_zones"] or "")
    assert "1" in (ph["still_bypassed_zones"] or "")
    assert "zones still changed after rollback: 1, 1" in caplog.text


@pytest.mark.parametrize(
    "rejected_code",
    _REJECTED_PANEL_CODES,
    ids=lambda code: f"panel_{code}",
)
async def test_coordinator_code_rejected_bypass_notice_text_and_id(
    rejected_code: int,
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    client = _CustomBypassScriptedClient(
        [None, None, _CUSTOM_BYPASS_REJECT, _CUSTOM_BYPASS_REJECT, None],
        rejected_code,
    )
    await setup(client)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_custom_bypass",
            {
                "entity_id": _ALARM_FOR_CUSTOM_BYPASS,
                ATTR_CODE: CODE,
            },
            blocking=True,
        )
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    issue = issue_registry.async_get_issue(
        DOMAIN, zones_still_bypassed_issue_id(entry.entry_id)
    )
    assert issue is not None
    assert issue.translation_key == f"{ISSUE_ZONES_STILL_BYPASSED}_one"
    assert issue.is_fixable is False
    assert "2" in ((issue.translation_placeholders or {}).get("zones") or "")


@pytest.mark.parametrize("ack_false", [True, False], ids=["unacknowledged", "raised"])
async def test_mid_list_failure_error_names_the_failing_zone(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    ack_false: bool,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    if ack_false:
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        coordinator = entry.runtime_data.coordinator
        original_bypass = coordinator.async_set_zone_bypass

        async def _unack(
            zone_id: int, *, bypassed: bool, pin: str | None = None
        ) -> bool:
            if zone_id == 2 and bypassed:
                return False
            return await original_bypass(zone_id, bypassed=bypassed, pin=pin)

        coordinator.async_set_zone_bypass = _unack
    else:
        base = client.async_set_zone_bypass

        refusal = _panel_refusal("panel refused zone 2")

        async def _refuse(zone_id: int, **params: Any) -> Any:
            if zone_id == 2 and params.get("bypassed"):
                raise refusal
            return await base(zone_id, **params)

        client.calls.clear()
        _patch_bypass(mock_client, _refuse)
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    ph = err.value.translation_placeholders or {}
    assert "Zone B" in ph["zone"]
    assert "Zone A" not in ph["zone"]
    if not ack_false:
        cause = err.value.__cause__
        assert isinstance(cause, HomeAssistantError)
        assert cause.translation_key == "panel_error"
        assert isinstance(cause.__cause__, Elke27PanelError)


type _Step = tuple[BaseException | None, bool]
_CODE_REJECTED = 11004


def _script_bypass(
    client: FakeClient,
    mock_client: ClientHarness,
    script: dict[tuple[int, bool], _Step],
) -> None:
    base = client.async_set_zone_bypass

    async def _bypass(zone_id: int, **params: Any) -> Any:
        step = script.get((zone_id, params["bypassed"]))
        if step is None:
            return await base(zone_id, **params)
        failure, applied = step
        if applied:
            await base(zone_id, **params)
        if failure is None:
            return command_result(refresh=True)
        raise failure

    _patch_bypass(mock_client, _bypass)


def _entry_id(hass: HomeAssistant) -> str:
    return hass.config_entries.async_entries(DOMAIN)[0].entry_id


def _issue_ids(
    issue_registry: ir.IssueRegistry, entry_id: str, *, bypass: bool
) -> str | None:
    issue_id = (
        zones_still_bypassed_issue_id(entry_id)
        if bypass
        else zones_still_unbypassed_issue_id(entry_id)
    )
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    if issue is None:
        return None
    assert issue.is_persistent is True
    assert issue.is_fixable is False
    data = issue.data or {}
    if data.get("zone_ids") is not None:
        return str(data["zone_ids"])
    return (issue.translation_placeholders or {}).get("zones")


def _status_reads(client: FakeClient) -> list[str]:
    return client.keys({"zone_get_all_zones_status"})


def _seed_issue(
    hass: HomeAssistant, entry_id: str, zone_ids: list[int], *, bypass: bool
) -> None:
    notify_still_changed_zones_by_panel(
        hass,
        zones_by_config_entry={
            entry_id: [
                ZoneState(zone_id=zone_id, name=f"Z{zone_id}", area_id=1, open=False)
                for zone_id in zone_ids
            ]
        },
        bypass=bypass,
    )


TIMEOUT_APPLIED: _Step = (Elke27TimeoutError(), True)
TIMEOUT_NOT_APPLIED: _Step = (Elke27TimeoutError(), False)
ACKED_NOT_APPLIED: _Step = (None, False)


async def test_repro_zones_1_to_3_timeout_after_apply_is_rolled_back(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    _script_bypass(client, mock_client, {(2, True): TIMEOUT_APPLIED})
    client.calls.clear()
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2], zones[3]])
    assert err.value.translation_key == "zone_bypass_failed_rolled_back_other"
    ph = err.value.translation_placeholders or {}
    assert "2" in (ph.get("restored_zones") or "")
    assert "1" in (ph.get("restored_zones") or "")
    assert "still_bypassed_zones" not in ph
    assert _panel_bypass_calls(mock_client) == [
        (1, True),
        (2, True),
        (2, False),
        (1, False),
    ]
    assert _issue_ids(issue_registry, _entry_id(hass), bypass=True) is None


async def test_single_zone_timeout_after_apply_is_listed_when_not_restored(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    _script_bypass(
        client,
        mock_client,
        {(2, True): TIMEOUT_APPLIED, (2, False): TIMEOUT_NOT_APPLIED},
    )
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[2]])
    assert (
        err.value.translation_key == "zone_bypass_failed_still_bypassed_no_restore_one"
    )
    ph = err.value.translation_placeholders or {}
    assert "2" in (ph.get("still_bypassed_zones") or "")
    assert _panel_bypass_calls(mock_client) == [(2, True), (2, False)]
    assert _issue_ids(issue_registry, _entry_id(hass), bypass=True) == "2"


async def test_zone_the_panel_shows_restored_is_in_no_still_changed_list(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    _script_bypass(
        client,
        mock_client,
        {(2, True): TIMEOUT_APPLIED, (2, False): (Elke27TimeoutError(), True)},
    )
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[2]])
    assert err.value.translation_key == "zone_bypass_failed_rolled_back_one"
    ph = err.value.translation_placeholders or {}
    assert "2" in (ph.get("restored_zones") or "")
    assert _issue_ids(issue_registry, _entry_id(hass), bypass=True) is None


async def test_panel_status_wins_over_an_acknowledged_rollback_write(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    _script_bypass(
        client,
        mock_client,
        {(2, True): TIMEOUT_APPLIED, (2, False): ACKED_NOT_APPLIED},
    )
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert err.value.translation_key == "zone_bypass_failed_still_bypassed_one_one"
    ph = err.value.translation_placeholders or {}
    assert "1" in (ph.get("restored_zones") or "")
    assert "2" in (ph.get("still_bypassed_zones") or "")
    assert _issue_ids(issue_registry, _entry_id(hass), bypass=True) == "2"


async def test_failed_status_read_falls_back_to_the_write_acknowledgement(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    client.read_ok = False
    _script_bypass(
        client,
        mock_client,
        {(2, True): TIMEOUT_APPLIED, (2, False): TIMEOUT_NOT_APPLIED},
    )
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert (
        err.value.translation_key == "zone_bypass_failed_restored_unconfirmed_one_one"
    )
    ph = err.value.translation_placeholders or {}
    assert "1" in (ph.get("restored_zones") or "")
    assert "2" in (ph.get("unconfirmed_zones") or "")
    assert "still_zone_numbers" not in ph
    assert _status_reads(client) == ["zone_get_all_zones_status"]
    assert _issue_ids(issue_registry, _entry_id(hass), bypass=True) == "2"


@pytest.mark.parametrize(
    ("failure", "raised", "key"),
    [
        (_panel_refusal("not bypassable", code=11023), HomeAssistantError, None),
        (
            _panel_refusal("code", code=_CODE_REJECTED),
            ServiceValidationError,
            "code_rejected",
        ),
        (Elke27PinRequiredError(), ServiceValidationError, "pin_required_bypass"),
        (Elke27AuthError(), HomeAssistantError, None),
        (Elke27InvalidArgument("bad zone"), HomeAssistantError, None),
    ],
    ids=["not_bypassable", "code_rejected", "pin_required", "auth", "bad_argument"],
)
async def test_confirmed_rejected_zone_is_never_written_back(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    failure: BaseException,
    raised: type[Exception],
    key: str | None,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    _script_bypass(client, mock_client, {(2, True): (failure, False)})
    client.calls.clear()
    with pytest.raises(raised) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2], zones[3]])
    if key is not None:
        assert err.value.translation_key == key
    assert _panel_bypass_calls(mock_client) == [(1, True), (2, True), (1, False)]
    assert _status_reads(client) == ["zone_get_all_zones_status"]


async def test_no_status_read_when_nothing_was_changed(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    _script_bypass(
        client, mock_client, {(1, True): (_panel_refusal("not bypassable"), False)}
    )
    client.calls.clear()
    with pytest.raises(HomeAssistantError):
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert _panel_bypass_calls(mock_client) == [(1, True)]
    assert _status_reads(client) == []
    assert _issue_ids(issue_registry, _entry_id(hass), bypass=True) is None


@pytest.mark.parametrize(
    "failure",
    [
        Elke27CommandOutcomeUnknownError(("zone", "bypass")),
        Elke27TimeoutError(),
        E27Timeout(),
        Elke27ConnectionError(),
        Elke27DisconnectedError(),
        TimeoutError(),
    ],
    ids=[
        "outcome_unknown",
        "timeout",
        "e27_timeout",
        "connection",
        "disconnected",
        "builtin_timeout",
    ],
)
async def test_every_unknown_outcome_class_puts_the_zone_in_the_rollback(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    failure: BaseException,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    _script_bypass(client, mock_client, {(2, True): (failure, True)})
    with pytest.raises(HomeAssistantError):
        await _call_zone_bypass(hass, [zones[2]])
    assert _panel_bypass_calls(mock_client) == [(2, True), (2, False)]


async def test_wrapped_unknown_outcome_error_is_found_through_its_cause(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    coordinator = _entry(hass).runtime_data.coordinator
    original = coordinator.async_set_zone_bypass

    async def _wrapped(zone_id: int, *, bypassed: bool, pin: str | None = None) -> bool:
        if bypassed:
            await original(zone_id, bypassed=bypassed, pin=pin)
            raise HomeAssistantError("write unconfirmed") from E27Timeout()
        return await original(zone_id, bypassed=bypassed, pin=pin)

    coordinator.async_set_zone_bypass = _wrapped
    with pytest.raises(HomeAssistantError):
        await _call_zone_bypass(hass, [zones[2]])
    assert _panel_bypass_calls(mock_client) == [(2, True), (2, False)]
    assert client.snapshot.zones[2].bypassed is False


def _entry(hass: HomeAssistant) -> Any:
    return hass.config_entries.async_entries(DOMAIN)[0]


async def test_zones_never_written_or_skipped_are_not_in_the_rollback(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
) -> None:
    client = ThreeZoneClient(snapshot=_three_zone_snapshot(zone2_bypassed=True))
    await setup(client)
    zones = _zone_entities(hass)
    _script_bypass(client, mock_client, {(3, True): TIMEOUT_APPLIED})
    with pytest.raises(HomeAssistantError):
        await _call_zone_bypass(hass, [zones[1], zones[2], zones[3]])
    assert _panel_bypass_calls(mock_client) == [
        (1, True),
        (3, True),
        (3, False),
        (1, False),
    ]
    assert client.snapshot.zones[2].bypassed is True


async def test_two_panels_are_written_back_and_read_independently(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
) -> None:
    client_a = ThreeZoneClient()
    await setup(client_a)
    harness_b = await _setup_second_panel(hass, mock_client, _panel_b_snapshot())
    zone_a1 = _zone_entity_for_serial(hass, PANEL_MAC, 1)
    zone_b1 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 1)
    zone_b2 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 2)
    client_b = ThreeZoneClient(snapshot=_panel_b_snapshot(), harness=harness_b)
    client_b.install(harness_b.client)
    client_b.read_ok = False
    _script_bypass(
        client_b,
        harness_b,
        {(2, True): TIMEOUT_APPLIED, (2, False): TIMEOUT_NOT_APPLIED},
    )
    entry_a = next(
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.unique_id != PANEL_SERIAL_2
    )
    entry_b = next(
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.unique_id == PANEL_SERIAL_2
    )
    client_a.calls.clear()
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zone_a1, zone_b1, zone_b2])
    assert (
        err.value.translation_key == "zone_bypass_failed_restored_unconfirmed_other_one"
    )
    ph = err.value.translation_placeholders or {}
    assert "2" in (ph.get("unconfirmed_zones") or "")
    assert "1" in (ph.get("restored_zones") or "")
    assert _panel_bypass_calls(mock_client) == [(1, True), (1, False)]
    assert _status_reads(client_a) == ["zone_get_all_zones_status"]
    assert _status_reads(client_b) == ["zone_get_all_zones_status"]
    assert _issue_ids(issue_registry, entry_a.entry_id, bypass=True) is None
    assert _issue_ids(issue_registry, entry_b.entry_id, bypass=True) == "2"


async def test_a_status_read_error_on_one_panel_still_rolls_back_the_other(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
) -> None:
    client_a = ThreeZoneClient()
    await setup(client_a)
    harness_b = await _setup_second_panel(hass, mock_client, _panel_b_snapshot())
    zone_a1 = _zone_entity_for_serial(hass, PANEL_MAC, 1)
    zone_b1 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 1)
    zone_b2 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 2)
    client_b = ThreeZoneClient(snapshot=_panel_b_snapshot(), harness=harness_b)
    client_b.install(harness_b.client)
    _script_bypass(client_b, harness_b, {(2, True): TIMEOUT_APPLIED})
    client_a.read_errors = [ValueError("panel A read broke")]
    entry_a = next(
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.unique_id != PANEL_SERIAL_2
    )
    entry_b = next(
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.unique_id == PANEL_SERIAL_2
    )
    with pytest.raises(ValueError, match="panel A read broke"):
        await _call_zone_bypass(hass, [zone_a1, zone_b1, zone_b2])
    assert _panel_bypass_calls(mock_client) == [(1, True), (1, False)]
    assert _status_reads(client_a) == ["zone_get_all_zones_status"]
    assert _status_reads(client_b) == ["zone_get_all_zones_status"]
    assert _issue_ids(issue_registry, entry_a.entry_id, bypass=True) == "1"
    assert _issue_ids(issue_registry, entry_b.entry_id, bypass=True) is None


async def test_both_panels_status_read_errors_are_reported_and_the_first_is_raised(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
) -> None:
    client_a = ThreeZoneClient()
    await setup(client_a)
    harness_b = await _setup_second_panel(hass, mock_client, _panel_b_snapshot())
    zone_a1 = _zone_entity_for_serial(hass, PANEL_MAC, 1)
    zone_b1 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 1)
    zone_b2 = _zone_entity_for_serial(hass, PANEL_SERIAL_2, 2)
    client_b = ThreeZoneClient(snapshot=_panel_b_snapshot(), harness=harness_b)
    client_b.install(harness_b.client)
    _script_bypass(client_b, harness_b, {(2, True): TIMEOUT_APPLIED})
    client_a.read_errors = [ValueError("panel A read broke")]
    client_b.read_errors = [ValueError("panel B read broke")]
    entry_a = next(
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.unique_id != PANEL_SERIAL_2
    )
    entry_b = next(
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.unique_id == PANEL_SERIAL_2
    )
    with pytest.raises(ValueError, match=r"^panel A read broke$"):
        await _call_zone_bypass(hass, [zone_a1, zone_b1, zone_b2])
    assert _status_reads(client_a) == ["zone_get_all_zones_status"]
    assert _status_reads(client_b) == ["zone_get_all_zones_status"]
    assert _issue_ids(issue_registry, entry_a.entry_id, bypass=True) == "1"
    assert _issue_ids(issue_registry, entry_b.entry_id, bypass=True) == "1, 2"


async def test_status_is_read_once_after_the_last_rollback_write(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    _script_bypass(client, mock_client, {(3, True): TIMEOUT_APPLIED})
    client.calls.clear()
    with pytest.raises(HomeAssistantError):
        await _call_zone_bypass(hass, [zones[1], zones[2], zones[3]])
    kinds = [kind for kind, _params in client.calls]
    assert kinds == ["bypass"] * 6 + ["zone_get_all_zones_status"]


@pytest.mark.parametrize("bypass", [True, False], ids=["bypass", "unbypass"])
async def test_messages_and_issues_carry_zone_numbers_only(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
    caplog: pytest.LogCaptureFixture,
    bypass: bool,
) -> None:
    start = _all_bypassed_snapshot() if not bypass else _three_zone_snapshot()
    client = ThreeZoneClient(snapshot=start)
    await setup(client)
    zones = _zone_entities(hass)
    _script_bypass(
        client,
        mock_client,
        {
            (2, bypass): TIMEOUT_APPLIED,
            (2, not bypass): ACKED_NOT_APPLIED,
            (1, not bypass): TIMEOUT_NOT_APPLIED,
        },
    )
    client.read_ok = True
    caplog.set_level(logging.DEBUG)
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2]], bypass=bypass)
    suffix = "bypassed" if bypass else "unbypassed"
    assert (
        err.value.translation_key
        == f"zone_bypass_failed_still_{suffix}_no_restore_other"
    )
    ph = err.value.translation_placeholders or {}
    assert "2" in (
        ph.get(
            "still_bypassed_zones"
            if suffix == "bypassed"
            else "no_longer_bypassed_zones"
        )
        or ""
    )
    assert _issue_ids(issue_registry, _entry_id(hass), bypass=bypass) == "1, 2"
    assert _issue_ids(issue_registry, _entry_id(hass), bypass=not bypass) is None
    assert CODE not in str(err.value)
    assert CODE not in repr(ph)
    assert CODE not in caplog.text


async def test_unbypass_zone_the_panel_shows_changed_uses_the_unbypassed_issue(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
) -> None:
    client = ThreeZoneClient(snapshot=_all_bypassed_snapshot())
    await setup(client)
    zones = _zone_entities(hass)
    _script_bypass(
        client,
        mock_client,
        {(2, False): TIMEOUT_APPLIED, (2, True): ACKED_NOT_APPLIED},
    )
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[2]], bypass=False)
    assert (
        err.value.translation_key
        == "zone_bypass_failed_still_unbypassed_no_restore_one"
    )
    assert _issue_ids(issue_registry, _entry_id(hass), bypass=False) == "2"
    assert _issue_ids(issue_registry, _entry_id(hass), bypass=True) is None


@pytest.mark.parametrize(
    ("failure", "logged_class"),
    [
        (ValueError("bad value"), "ValueError"),
        (OSError("link"), "HomeAssistantError"),
        (Elke27InvalidArgument("bad"), "HomeAssistantError"),
        (E27Error("boom"), "HomeAssistantError"),
        (HomeAssistantError("plain"), "HomeAssistantError"),
    ],
    ids=["value_error", "os_error", "invalid_argument", "e27_error", "ha_error"],
)
async def test_any_error_mid_rollback_leaves_the_other_zones_to_be_undone(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
    caplog: pytest.LogCaptureFixture,
    failure: BaseException,
    logged_class: str,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    _script_bypass(
        client,
        mock_client,
        {
            (3, True): (_panel_refusal("code", code=_CODE_REJECTED), False),
            (2, False): (failure, False),
        },
    )
    caplog.set_level(logging.WARNING)
    with pytest.raises(ServiceValidationError) as err:
        await _call_zone_bypass(hass, [zones[1], zones[2], zones[3]])
    assert err.value.translation_key == "code_rejected"
    assert _panel_bypass_calls(mock_client) == [
        (1, True),
        (2, True),
        (3, True),
        (2, False),
        (1, False),
    ]
    assert f"Could not undo bypass of zone 2: {logged_class}" in caplog.text
    assert _issue_ids(issue_registry, _entry_id(hass), bypass=True) == "2"


async def test_a_failed_first_rollback_write_does_not_stop_the_rest(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    _script_bypass(
        client,
        mock_client,
        {
            (3, True): (_panel_refusal("not bypassable"), False),
            (2, False): (ValueError("bad"), False),
        },
    )
    with pytest.raises(HomeAssistantError):
        await _call_zone_bypass(hass, [zones[1], zones[2], zones[3]])
    assert client.snapshot.zones[1].bypassed is False
    assert client.snapshot.zones[2].bypassed is True


def _start_call(hass: HomeAssistant, entity_ids: list[str]) -> asyncio.Task[None]:
    return hass.async_create_task(_call_zone_bypass(hass, entity_ids))


def _gated_bypass(
    client: FakeClient,
    mock_client: ClientHarness,
    *,
    zone_id: int,
    bypassed: bool,
) -> tuple[asyncio.Event, asyncio.Event]:
    base = client.async_set_zone_bypass
    started = asyncio.Event()
    release = asyncio.Event()

    async def _bypass(target: int, **params: Any) -> Any:
        if target == zone_id and params["bypassed"] is bypassed:
            started.set()
            await release.wait()
        return await base(target, **params)

    _patch_bypass(mock_client, _bypass)
    return started, release


async def test_cancel_mid_list_writes_back_the_in_flight_zone_and_the_rest(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    started, release = _gated_bypass(client, mock_client, zone_id=2, bypassed=True)
    task = _start_call(hass, [zones[1], zones[2], zones[3]])
    await started.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert _panel_bypass_calls(mock_client) == [
        (1, True),
        (2, True),
        (2, False),
        (1, False),
    ]


async def test_cancel_during_the_undo_does_not_abandon_it(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    coordinator = _entry(hass).runtime_data.coordinator
    base = client.async_set_zone_bypass
    started = asyncio.Event()
    undo_started = asyncio.Event()
    release = asyncio.Event()
    undo_release = asyncio.Event()

    async def _bypass(zone_id: int, **params: Any) -> Any:
        if zone_id == 2 and params["bypassed"]:
            started.set()
            await release.wait()
        if zone_id == 2 and not params["bypassed"]:
            undo_started.set()
            await undo_release.wait()
        if zone_id == 1 and not params["bypassed"]:
            raise _panel_refusal("rollback refused one")
        return await base(zone_id, **params)

    _patch_bypass(mock_client, _bypass)
    task = _start_call(hass, [zones[1], zones[2], zones[3]])
    await started.wait()
    task.cancel()
    release.set()
    await undo_started.wait()
    assert coordinator.area_arm_lock(1).locked()
    task.cancel()
    undo_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not coordinator.area_arm_lock(1).locked()
    assert _panel_bypass_calls(mock_client) == [
        (1, True),
        (2, True),
        (2, False),
        (1, False),
    ]
    assert _status_reads(client) == ["zone_get_all_zones_status"]
    assert _issue_ids(issue_registry, _entry_id(hass), bypass=True) == "1"


async def test_a_failing_undo_never_replaces_the_cancellation(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    started, release = _gated_bypass(client, mock_client, zone_id=1, bypassed=True)
    client.read_errors = [ValueError("undo broke")]
    caplog.set_level(logging.WARNING)
    task = _start_call(hass, [zones[1]])
    await started.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert any(
        "undo failed for zones 1" in record.getMessage()
        and "ValueError" in record.getMessage()
        for record in caplog.records
    )
    assert CODE not in caplog.text


async def test_a_failing_undo_never_replaces_a_second_cancellation(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    base = client.async_set_zone_bypass
    started = asyncio.Event()
    release = asyncio.Event()
    undo_started = asyncio.Event()
    undo_release = asyncio.Event()

    async def _bypass(zone_id: int, **params: Any) -> Any:
        if params["bypassed"]:
            started.set()
            await release.wait()
        else:
            undo_started.set()
            await undo_release.wait()
        return await base(zone_id, **params)

    _patch_bypass(mock_client, _bypass)
    client.read_errors = [ValueError("undo broke")]
    caplog.set_level(logging.WARNING)
    task = _start_call(hass, [zones[1]])
    await started.wait()
    task.cancel()
    release.set()
    await undo_started.wait()
    task.cancel()
    undo_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert any(
        "after the call was cancelled" in record.getMessage()
        and "ValueError" in record.getMessage()
        for record in caplog.records
    )


async def test_a_failing_undo_after_a_write_failure_never_replaces_a_cancellation(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    base = client.async_set_zone_bypass
    undo_started = asyncio.Event()
    undo_release = asyncio.Event()

    async def _bypass(zone_id: int, **params: Any) -> Any:
        if params["bypassed"]:
            await base(zone_id, **params)
            raise Elke27TimeoutError
        undo_started.set()
        await undo_release.wait()
        return await base(zone_id, **params)

    _patch_bypass(mock_client, _bypass)
    client.read_errors = [ValueError("undo broke")]
    task = _start_call(hass, [zones[1]])
    await undo_started.wait()
    task.cancel()
    undo_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()


async def test_a_failing_undo_is_raised_when_the_call_was_not_cancelled(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    _script_bypass(client, mock_client, {(2, True): TIMEOUT_APPLIED})
    client.read_errors = [ValueError("undo broke")]
    caplog.set_level(logging.WARNING)
    with pytest.raises(ValueError, match="undo broke"):
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert _issue_ids(issue_registry, _entry_id(hass), bypass=True) == "1, 2"
    assert "zones not confirmed after rollback: 2, 1" in caplog.text
    assert CODE not in caplog.text


async def test_a_failed_status_read_after_rollback_is_logged_by_zone_and_class(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    _script_bypass(client, mock_client, {(2, True): TIMEOUT_APPLIED})
    client.read_errors = [ValueError("undo broke")]
    caplog.set_level(logging.WARNING)
    with pytest.raises(ValueError, match="undo broke"):
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert (
        "Zone status read after rollback failed for zones 1, 2: ValueError"
        in caplog.text
    )
    assert CODE not in caplog.text


async def test_the_undo_runs_in_a_task_home_assistant_tracks(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    _script_bypass(client, mock_client, {(2, True): TIMEOUT_APPLIED})
    with (
        patch.object(hass, "async_create_task", wraps=hass.async_create_task) as spy,
        pytest.raises(HomeAssistantError) as err,
    ):
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert err.value.translation_key == "zone_bypass_failed_rolled_back_other"
    assert [call.args[1] for call in spy.call_args_list] == ["elke27 zone bypass undo"]


async def test_cancel_is_not_converted_into_a_home_assistant_error(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    started, release = _gated_bypass(client, mock_client, zone_id=1, bypassed=True)
    task = _start_call(hass, [zones[1]])
    await started.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()


async def test_cancel_before_any_write_changes_nothing(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    coordinator = _entry(hass).runtime_data.coordinator
    client.calls.clear()
    waiting = asyncio.Event()

    class _SignalLock(asyncio.Lock):
        async def acquire(self) -> Literal[True]:
            if self.locked():
                waiting.set()
            return await super().acquire()

    lock = _SignalLock()
    coordinator.area_arm_lock = lambda _area_id: lock
    async with lock:
        task = _start_call(hass, [zones[1], zones[2]])
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert _panel_bypass_calls(mock_client) == []
    assert client.calls == []
    assert _issue_ids(issue_registry, _entry_id(hass), bypass=True) is None


def _refusal_after_one(
    client: FakeClient,
    mock_client: ClientHarness,
    failure: BaseException,
    rollback_failure: BaseException | None = None,
) -> None:
    _script_bypass(
        client,
        mock_client,
        {
            (2, True): (failure, False),
            (1, False): (rollback_failure or _panel_refusal("stuck"), False),
        },
    )


@pytest.mark.parametrize(
    "scenario",
    [
        "user_refusal",
        "pin_required",
        "not_acknowledged",
        "timeout",
        "panel_error",
        "zone_vanished",
        "non_ha_rollback_error",
        "cancelled",
    ],
)
async def test_every_exit_that_leaves_a_zone_raises_the_issue(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
    scenario: str,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    coordinator = _entry(hass).runtime_data.coordinator
    expected = "1"
    outcome: BaseException | None = None
    if scenario == "user_refusal":
        _refusal_after_one(
            client, mock_client, _panel_refusal("c", code=_CODE_REJECTED)
        )
    elif scenario == "pin_required":
        _refusal_after_one(client, mock_client, Elke27PinRequiredError())
    elif scenario == "panel_error":
        _refusal_after_one(client, mock_client, _panel_refusal("generic"))
    elif scenario == "non_ha_rollback_error":
        _refusal_after_one(
            client, mock_client, _panel_refusal("generic"), ValueError("stuck")
        )
    elif scenario == "timeout":
        _script_bypass(
            client,
            mock_client,
            {(2, True): TIMEOUT_APPLIED, (2, False): TIMEOUT_NOT_APPLIED},
        )
        expected = "2"
    elif scenario == "not_acknowledged":
        original = coordinator.async_set_zone_bypass

        async def _no_ack(
            zone_id: int, *, bypassed: bool, pin: str | None = None
        ) -> bool:
            if zone_id == 2 and bypassed:
                return False
            if zone_id == 1 and not bypassed:
                raise HomeAssistantError("stuck")
            return await original(zone_id, bypassed=bypassed, pin=pin)

        coordinator.async_set_zone_bypass = _no_ack
    elif scenario == "zone_vanished":
        base = client.async_set_zone_bypass

        async def _vanish(zone_id: int, **params: Any) -> Any:
            if zone_id == 1 and not params["bypassed"]:
                raise ValueError("stuck")
            result = await base(zone_id, **params)
            if zone_id == 1 and params["bypassed"]:
                snap = client.snapshot
                client.snapshot = dataclasses.replace(
                    snap,
                    zones=MappingProxyType(
                        {k: v for k, v in snap.zones.items() if k != 2}
                    ),
                )
            return result

        _patch_bypass(mock_client, _vanish)
    else:
        started, release = _gated_bypass(client, mock_client, zone_id=2, bypassed=True)
        base = mock_client.client.async_set_zone_bypass.side_effect

        async def _stuck_rollback(zone_id: int, **params: Any) -> Any:
            if zone_id == 1 and not params["bypassed"]:
                raise ValueError("stuck")
            return await base(zone_id, **params)

        mock_client.client.async_set_zone_bypass = AsyncMock(
            side_effect=_stuck_rollback
        )
        task = _start_call(hass, [zones[1], zones[2], zones[3]])
        await started.wait()
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    if scenario != "cancelled":
        with pytest.raises(HomeAssistantError) as err:
            await _call_zone_bypass(hass, [zones[1], zones[2], zones[3]])
        outcome = err.value
        assert outcome is not None
    issue = issue_registry.async_get_issue(
        DOMAIN, zones_still_bypassed_issue_id(_entry_id(hass))
    )
    assert issue is not None
    assert (issue.data or {}).get("zone_ids") == expected
    assert issue.is_persistent is True
    assert (
        issue_registry.async_get_issue(
            DOMAIN, zones_still_unbypassed_issue_id(_entry_id(hass))
        )
        is None
    )


async def test_full_restore_raises_nothing_and_trims_an_older_issue(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    entry_id = _entry_id(hass)
    _seed_issue(hass, entry_id, [1], bypass=True)
    _script_bypass(
        client, mock_client, {(2, True): (_panel_refusal("not bypassable"), False)}
    )
    with pytest.raises(HomeAssistantError):
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert _issue_ids(issue_registry, entry_id, bypass=True) is None


async def test_a_zone_never_sits_on_both_issues(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    entry_id = _entry_id(hass)
    client.read_ok = False
    _seed_issue(hass, entry_id, [1, 3], bypass=False)
    _script_bypass(
        client,
        mock_client,
        {(1, True): TIMEOUT_APPLIED, (1, False): TIMEOUT_NOT_APPLIED},
    )
    with pytest.raises(HomeAssistantError):
        await _call_zone_bypass(hass, [zones[1]])
    assert _issue_ids(issue_registry, entry_id, bypass=True) == "1"
    assert _issue_ids(issue_registry, entry_id, bypass=False) == "3"


async def test_a_second_failure_merges_into_the_existing_issue(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, mock_client = three_zones
    zones = _zone_entities(hass)
    entry_id = _entry_id(hass)
    _script_bypass(
        client,
        mock_client,
        {
            (2, True): (_panel_refusal("not bypassable"), False),
            (1, False): TIMEOUT_NOT_APPLIED,
            (3, True): (_panel_refusal("not bypassable"), False),
        },
    )
    with pytest.raises(HomeAssistantError):
        await _call_zone_bypass(hass, [zones[1], zones[2]])
    assert _issue_ids(issue_registry, entry_id, bypass=True) == "1"
    _script_bypass(
        client,
        mock_client,
        {
            (3, True): (_panel_refusal("not bypassable"), False),
            (2, False): TIMEOUT_NOT_APPLIED,
        },
    )
    with pytest.raises(HomeAssistantError):
        await _call_zone_bypass(hass, [zones[2], zones[3]])
    assert _issue_ids(issue_registry, entry_id, bypass=True) == "1, 2"


@pytest.mark.parametrize(
    "bypass", [True, False], ids=["still_bypassed", "still_unbypassed"]
)
async def test_issue_trims_as_the_panel_reports_zones_restored(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
    bypass: bool,
) -> None:
    start = _all_bypassed_snapshot() if bypass else _three_zone_snapshot()
    client = ThreeZoneClient(snapshot=start)
    await setup(client)
    entry_id = _entry_id(hass)
    _seed_issue(hass, entry_id, [2, 3], bypass=bypass)
    assert _issue_ids(issue_registry, entry_id, bypass=bypass) == "2, 3"
    restored = not bypass
    client.snapshot = _zone_bypassed_snapshot(client.snapshot, 2, bypassed=restored)
    mock_client.emit(_zone_status_event(2))
    await hass.async_block_till_done()
    assert _issue_ids(issue_registry, entry_id, bypass=bypass) == "3"
    client.snapshot = _zone_bypassed_snapshot(client.snapshot, 3, bypassed=restored)
    mock_client.emit(_status_event(3))
    await hass.async_block_till_done()
    assert _issue_ids(issue_registry, entry_id, bypass=bypass) is None


async def test_issue_stays_while_the_panel_still_reports_the_zone_changed(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
) -> None:
    client = ThreeZoneClient(snapshot=_all_bypassed_snapshot())
    await setup(client)
    entry_id = _entry_id(hass)
    _seed_issue(hass, entry_id, [2], bypass=True)
    client.snapshot = _zone_bypassed_snapshot(client.snapshot, 1, bypassed=False)
    mock_client.emit(_status_event(1, 2, 3))
    await hass.async_block_till_done()
    assert _issue_ids(issue_registry, entry_id, bypass=True) == "2"


async def test_a_zone_the_panel_did_not_report_never_leaves_an_issue(
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    client = ThreeZoneClient(snapshot=_all_bypassed_snapshot())
    await setup(client)
    entry_id = _entry_id(hass)
    _seed_issue(hass, entry_id, [2], bypass=True)
    unbypassed = _zone_bypassed_snapshot(client.snapshot, 2, bypassed=False)
    for snapshot, reported in (
        (unbypassed, ()),
        (unbypassed, (1, 3)),
        (PanelSnapshot.empty(), (2,)),
        (
            dataclasses.replace(
                unbypassed,
                zones=MappingProxyType(
                    {k: v for k, v in unbypassed.zones.items() if k != 2}
                ),
            ),
            (2,),
        ),
        (dataclasses.replace(unbypassed, stale_zone_ids=frozenset({2})), (2,)),
    ):
        async_reconcile_still_changed_issues(hass, entry_id, snapshot, reported)
        assert _issue_ids(issue_registry, entry_id, bypass=True) == "2"
    async_reconcile_still_changed_issues(hass, entry_id, unbypassed, (2,))
    assert _issue_ids(issue_registry, entry_id, bypass=True) is None


async def _unconfirmed_after_timeout(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    *,
    bypass: bool,
) -> tuple[ThreeZoneClient, Elke27DataUpdateCoordinator]:
    client = ThreeZoneClient(
        snapshot=_three_zone_snapshot() if bypass else _all_bypassed_snapshot()
    )
    coordinator = await setup(client)
    zones = _zone_entities(hass)
    client.read_ok = False
    _script_bypass(
        client,
        mock_client,
        {(2, bypass): TIMEOUT_NOT_APPLIED, (2, not bypass): TIMEOUT_NOT_APPLIED},
    )
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(hass, [zones[2]], bypass=bypass)
    assert err.value.translation_key == "zone_bypass_failed_unconfirmed_one"
    return client, coordinator


async def _push_cached_snapshot(
    kind: str, coordinator: Elke27DataUpdateCoordinator, mock_client: ClientHarness
) -> None:
    if kind == "reconnected":
        coordinator.reconnect.start()
    elif kind == "link_dropped":
        mock_client.client.is_ready = False
        mock_client.emit(connection_event(connected=False))
    elif kind == "refresh_now":
        await coordinator.async_refresh_now()
    elif kind == "domain_csm_empty":
        mock_client.emit(
            DomainCsmChanged(
                kind=DomainCsmChanged.KIND,
                at=UNSET_AT,
                seq=UNSET_SEQ,
                classification=UNSET_CLASSIFICATION,
                route=UNSET_ROUTE,
                session_id=UNSET_SESSION_ID,
                csm_domain="",
            )
        )
    elif kind == "csm_snapshot":
        mock_client.emit(
            CsmSnapshotUpdated(
                kind=CsmSnapshotUpdated.KIND,
                at=UNSET_AT,
                seq=UNSET_SEQ,
                classification=UNSET_CLASSIFICATION,
                route=UNSET_ROUTE,
                session_id=UNSET_SESSION_ID,
                snapshot=MagicMock(),
            )
        )
    elif kind == "status_not_confirmed":
        mock_client.emit(_zone_status_event(2, confirmed=False))
    elif kind == "other_zone_status":
        mock_client.emit(_zone_status_event(1))
        mock_client.emit(_status_event(1, 3))
    else:
        pytest.fail(kind)


@pytest.mark.parametrize("bypass", [True, False], ids=["bypassing", "unbypassing"])
@pytest.mark.parametrize(
    "push",
    [
        "reconnected",
        "link_dropped",
        "refresh_now",
        "domain_csm_empty",
        "csm_snapshot",
        "status_not_confirmed",
        "other_zone_status",
    ],
)
async def test_cached_push_does_not_clear_unconfirmed_issue(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
    push: str,
    bypass: bool,
) -> None:
    _client, coordinator = await _unconfirmed_after_timeout(
        hass, setup, mock_client, bypass=bypass
    )
    entry_id = _entry_id(hass)
    assert _issue_ids(issue_registry, entry_id, bypass=bypass) == "2"
    await _push_cached_snapshot(push, coordinator, mock_client)
    await hass.async_block_till_done()
    assert _issue_ids(issue_registry, entry_id, bypass=bypass) == "2"


@pytest.mark.parametrize("bypass", [True, False], ids=["bypassing", "unbypassing"])
async def test_a_status_report_after_listing_clears_an_unconfirmed_zone(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
    bypass: bool,
) -> None:
    _client, _coordinator = await _unconfirmed_after_timeout(
        hass, setup, mock_client, bypass=bypass
    )
    entry_id = _entry_id(hass)
    mock_client.emit(_zone_status_event(2))
    await hass.async_block_till_done()
    assert _issue_ids(issue_registry, entry_id, bypass=bypass) is None


@pytest.mark.parametrize("bypass", [True, False], ids=["bypassing", "unbypassing"])
async def test_a_status_report_from_before_the_listing_does_not_clear_the_zone(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
    bypass: bool,
) -> None:
    client = ThreeZoneClient(
        snapshot=_three_zone_snapshot() if bypass else _all_bypassed_snapshot()
    )
    coordinator = await setup(client)
    entry_id = _entry_id(hass)
    mock_client.emit(_status_event(2))
    coordinator.async_report_still_changed_zones(
        [client.snapshot.zones[2]], bypass=bypass
    )
    await hass.async_block_till_done()
    assert _issue_ids(issue_registry, entry_id, bypass=bypass) == "2"
    mock_client.emit(_status_event(2))
    await hass.async_block_till_done()
    assert _issue_ids(issue_registry, entry_id, bypass=bypass) is None


async def test_persisted_issue_is_checked_by_the_setup_status_read(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    entry_id = mock_config_entry.entry_id
    _seed_issue(hass, entry_id, [2, 3], bypass=True)
    snapshot = _zone_bypassed_snapshot(_three_zone_snapshot(), 3, bypassed=True)
    reads: list[str] = []

    async def _read(command_key: str, **_params: Any) -> Any:
        reads.append(command_key)
        mock_client.emit(_status_event(1, 2, 3))
        return Result.success({"zones": []})

    mock_client.client.async_execute.side_effect = _read
    await setup(ThreeZoneClient(snapshot=snapshot))
    assert reads == ["zone_get_all_zones_status"]
    assert _issue_ids(issue_registry, entry_id, bypass=True) == "3"


async def test_setup_reads_zone_status_only_when_an_issue_is_open(
    setup: Setup,
    mock_client: ClientHarness,
) -> None:
    reads: list[str] = []

    async def _read(command_key: str, **_params: Any) -> Any:
        reads.append(command_key)
        return Result.success({"zones": []})

    mock_client.client.async_execute.side_effect = _read
    await setup(ThreeZoneClient())
    assert "zone_get_all_zones_status" not in reads


async def test_a_later_successful_call_clears_the_zone_from_both_issues(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    client, _mock = three_zones
    client.snapshot = _all_bypassed_snapshot()
    zones = _zone_entities(hass)
    entry_id = _entry_id(hass)
    _seed_issue(hass, entry_id, [2, 3], bypass=True)
    _seed_issue(hass, entry_id, [2], bypass=False)
    await _call_zone_bypass(hass, [zones[2]])
    assert _issue_ids(issue_registry, entry_id, bypass=True) == "3"
    assert _issue_ids(issue_registry, entry_id, bypass=False) is None


async def test_removing_the_entry_deletes_both_issues(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
    issue_registry: ir.IssueRegistry,
) -> None:
    entry_id = _entry_id(hass)
    _seed_issue(hass, entry_id, [2], bypass=True)
    _seed_issue(hass, entry_id, [3], bypass=False)
    assert await hass.config_entries.async_remove(entry_id) is not None
    assert _issue_ids(issue_registry, entry_id, bypass=True) is None
    assert _issue_ids(issue_registry, entry_id, bypass=False) is None


def test_issue_descriptions_are_neutral_about_why_zones_are_left() -> None:
    root = Path(__file__).parents[1] / "custom_components" / "elke27"
    for name in ("strings.json", "translations/en.json"):
        issues = json.loads((root / name).read_text(encoding="utf-8"))["issues"]
        for base in (ISSUE_ZONES_STILL_BYPASSED, ISSUE_ZONES_STILL_UNBYPASSED):
            for key in (f"{base}_one", f"{base}_other"):
                text = issues[key]["description"]
                assert "{zones}" in text
                assert "refused" not in text.lower()
                assert "un-bypass" not in text.lower()
                assert (
                    text.format(zones="Floor 1, kitchen (16)").count(
                        "Floor 1, kitchen (16)"
                    )
                    == 1
                )


def _chained(outer: BaseException, cause: BaseException) -> BaseException:
    outer.__cause__ = cause
    return outer


@pytest.mark.parametrize(
    ("failure", "unknown"),
    [
        (Elke27CommandOutcomeUnknownError(("zone", "bypass")), True),
        (Elke27TimeoutError(), True),
        (E27Timeout(), True),
        (Elke27ConnectionError(), True),
        (Elke27DisconnectedError(), True),
        (TimeoutError(), True),
        (OSError("link down"), True),
        (_chained(command_error(Elke27TimeoutError()), Elke27TimeoutError()), True),
        (
            _chained(
                command_error(Elke27DisconnectedError()), Elke27DisconnectedError()
            ),
            True,
        ),
        (_chained(HomeAssistantError(), E27Timeout()), True),
        (_panel_refusal("refused"), False),
        (_chained(command_error(_panel_refusal("x")), _panel_refusal("x")), False),
        (_chained(_panel_refusal("refused"), OSError("inner")), False),
        (Elke27PinRequiredError(), False),
        (Elke27AuthError(), False),
        (Elke27InvalidArgument("bad"), False),
        (HomeAssistantError("plain"), False),
        (ValueError("bad"), False),
        (None, False),
    ],
    ids=[
        "outcome_unknown",
        "timeout",
        "e27_timeout",
        "connection",
        "disconnected",
        "builtin_timeout",
        "os_error",
        "mapped_timeout",
        "mapped_disconnected",
        "chained_e27_timeout",
        "panel_refusal",
        "mapped_refusal",
        "refusal_over_os_error",
        "pin_required",
        "auth",
        "invalid_argument",
        "plain_home_assistant_error",
        "value_error",
        "none",
    ],
)
def test_outcome_unknown_classification(
    failure: BaseException | None, unknown: bool
) -> None:
    assert is_outcome_unknown_failure(failure) is unknown


@pytest.mark.parametrize("bypass", [True, False], ids=["bypassing", "unbypassing"])
@pytest.mark.parametrize(
    ("targets", "restored"),
    [((1, 2, 3), "2"), ((1, 3), None)],
    ids=["restored_changed_unconfirmed", "changed_unconfirmed"],
)
async def test_error_lists_restored_changed_and_unconfirmed_zones_separately(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
    targets: tuple[int, ...],
    restored: str | None,
    bypass: bool,
) -> None:
    start = _three_zone_snapshot() if bypass else _all_bypassed_snapshot()
    client = ThreeZoneClient(snapshot=start)
    await setup(client)
    zones = _zone_entities(hass)
    _script_bypass(
        client,
        mock_client,
        {
            (3, bypass): TIMEOUT_APPLIED,
            (3, not bypass): ACKED_NOT_APPLIED,
            (1, not bypass): (Elke27TimeoutError(), True),
        },
    )
    base = mock_client.client.async_set_zone_bypass.side_effect

    async def _mark_stale(zone_id: int, **params: Any) -> Any:
        if zone_id == 1 and params["bypassed"] is not bypass:
            client.snapshot = dataclasses.replace(
                client.snapshot, stale_zone_ids=frozenset({1})
            )
        return await base(zone_id, **params)

    mock_client.client.async_set_zone_bypass = AsyncMock(side_effect=_mark_stale)
    with pytest.raises(HomeAssistantError) as err:
        await _call_zone_bypass(
            hass, [zones[number] for number in targets], bypass=bypass
        )
    direction = "still_bypassed" if bypass else "still_unbypassed"
    prefix = "restored_" if restored else ""
    suffix = "_one_one_one" if restored else "_one_one"
    assert (
        err.value.translation_key
        == f"zone_bypass_failed_{prefix}{direction}_unconfirmed{suffix}"
    )
    ph = err.value.translation_placeholders or {}
    still_key = (
        "still_bypassed_zones"
        if direction == "still_bypassed"
        else "no_longer_bypassed_zones"
    )
    assert "3" in (ph.get(still_key) or "")
    assert "1" in (ph.get("unconfirmed_zones") or "")
    if restored is None:
        assert "restored_zones" not in ph
    else:
        assert restored in (ph.get("restored_zones") or "")
    other = "still_unbypassed" if bypass else "still_bypassed"
    assert (
        "still_bypassed_zones"
        if other == "still_bypassed"
        else "no_longer_bypassed_zones"
    ) not in ph
    assert "still_zone_numbers" not in ph
    entry_id = _entry_id(hass)
    assert _issue_ids(issue_registry, entry_id, bypass=bypass) == "1, 3"
    assert _issue_ids(issue_registry, entry_id, bypass=not bypass) is None


@pytest.mark.parametrize(
    "key",
    [
        "zone_bypass_failed_still_bypassed_unconfirmed_other_other",
        "zone_bypass_failed_restored_still_bypassed_unconfirmed_other_other_other",
        "zone_bypass_failed_still_unbypassed_unconfirmed_other_other",
        "zone_bypass_failed_restored_still_unbypassed_unconfirmed_other_other_other",
    ],
)
def test_unconfirmed_messages_say_what_the_zones_are_and_what_to_do(key: str) -> None:
    root = Path(__file__).parents[1] / "custom_components" / "elke27"
    bypassed = "unbypassed" not in key
    for name in ("strings.json", "translations/en.json"):
        messages = json.loads((root / name).read_text(encoding="utf-8"))["exceptions"]
        message = messages[key]["message"]
        assert ("still bypassed" in message) is bypassed
        assert ("no longer bypassed" in message) is not bypassed
        assert ("Clear them" in message) is bypassed
        assert ("Bypass them again" in message) is not bypassed
        assert "still changed" not in message
        assert "zone_bypass_failed_changed_unconfirmed" not in messages


async def test_status_read_without_a_client_reports_failure(
    hass: HomeAssistant,
    three_zones: tuple[FakeClient, ClientHarness],
) -> None:
    coordinator = _entry(hass).runtime_data.coordinator
    await coordinator.async_shutdown_client()
    assert await coordinator.async_refresh_zone_status() is False
