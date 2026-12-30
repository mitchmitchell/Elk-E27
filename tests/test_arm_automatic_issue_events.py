"""
A panel status report is what clears an automatic-arming Repairs issue.

The trim, clear, report-order, two-area and Repairs-text tests run on a loaded
entry against an in-process SimulatedPanel, so the zone and area reports come
through the real elke27 client (#249). The unconfirmed-report tests stay
hand-built because SimulatedPanel in elke27 0.8.0 always sends a confirmed status
report with each write, so it cannot send an ack-only reply alone (G6). The
stale and missing-zone tests stay hand-built because it cannot produce a stale
snapshot or drop a zone while connected. The failed Arm automatic tests stay
hand-built because it cannot inject panel errors, PIN refusals or timeouts (G5,
G6). The reconcile and issue-text tests use no client.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
from pathlib import Path
import re
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from elke27_lib import AreaState, ArmMode, PanelSnapshot, ZoneState
from elke27_lib.errors import (
    Elke27ConnectionError,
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
    AreaStatusUpdated,
    ZonesStatusBulkUpdated,
    ZoneStatusUpdated,
)
from elke27_lib.testing import SimulatedArea, SimulatedPanel, SimulatedZone
import pytest
from pytest_homeassistant.common import async_capture_events

from custom_components.elke27 import async_remove_entry
from custom_components.elke27.arm_automatic_errors import (
    ARM_NOT_SENT_REASON,
    arm_automatic_cancelled_error,
    arm_automatic_not_armed_error,
    arm_automatic_uncertain_error,
)
from custom_components.elke27.const import DOMAIN
from custom_components.elke27.zone_notifications import (
    arm_automatic_issue_id,
    async_reconcile_arm_automatic_issues,
    notify_arm_automatic_failure,
    notify_still_changed_zones_by_panel,
    zones_still_bypassed_issue_id,
)
from homeassistant.const import ATTR_CODE
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from tests.conftest import (
    FakeClient,
    command_result,
    panel_snapshot,
    settle_panel,
    setup_entry,
    snapshot_with,
)

if TYPE_CHECKING:
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.elke27.coordinator import Elke27DataUpdateCoordinator
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import issue_registry as ir
    from tests.conftest import ClientHarness, Setup, UsePanel


def _three_zone_snapshot() -> PanelSnapshot:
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
                zone_id: ZoneState(
                    zone_id=zone_id,
                    name=f"Zone {name}",
                    area_id=1,
                    open=False,
                    bypassed=False,
                )
                for zone_id, name in ((1, "A"), (2, "B"), (3, "C"))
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


def _zone_bypassed_snapshot(
    snapshot: PanelSnapshot, zone_id: int, *, bypassed: bool
) -> PanelSnapshot:
    zones = dict(snapshot.zones)
    zones[zone_id] = dataclasses.replace(zones[zone_id], bypassed=bypassed)
    return dataclasses.replace(snapshot, zones=MappingProxyType(zones))


class ThreeZoneClient(FakeClient):
    """A fake panel with three zones in one area."""

    def __init__(self, *, snapshot: PanelSnapshot | None = None) -> None:
        """Start from the given snapshot, or three clear zones."""
        super().__init__(command_result(refresh=True))
        self.snapshot = snapshot or _three_zone_snapshot()


def _entry_id(hass: HomeAssistant) -> str:
    return hass.config_entries.async_entries(DOMAIN)[0].entry_id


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


_SLOT = re.compile(r"\{(\w+)\}")


def _area_event(area_id: int, *, confirmed: bool = True) -> AreaStatusUpdated:
    return AreaStatusUpdated(
        kind=AreaStatusUpdated.KIND,
        at=UNSET_AT,
        seq=UNSET_SEQ,
        classification=UNSET_CLASSIFICATION,
        route=UNSET_ROUTE,
        session_id=UNSET_SESSION_ID,
        area_id=area_id,
        changed_fields=(),
        status_confirmed=confirmed,
    )


def _raise_issue(
    hass: HomeAssistant,
    coordinator: Elke27DataUpdateCoordinator,
    entry_id: str,
    leftover: list[int],
    *,
    mode: ArmMode = ArmMode.ARMED_AWAY,
) -> str:
    suffix = "one" if len(leftover) == 1 else "other"
    notify_arm_automatic_failure(
        hass,
        config_entry_id=entry_id,
        area_id=1,
        translation_key=(
            f"arm_automatic_not_armed_disconnected_still_bypassed_named_{suffix}"
        ),
        translation_placeholders={
            "area_name": "House",
            "area_number": "1",
            "still_bypassed_zones": ", ".join(str(zone_id) for zone_id in leftover),
        },
        leftover_zones=[coordinator.data.zones[zone_id] for zone_id in leftover],
        requested_mode=mode.value,
    )
    coordinator.note_arm_automatic_issue(1, leftover)
    return arm_automatic_issue_id(entry_id, 1)


def _leftover(issue_registry: ir.IssueRegistry, issue_id: str) -> str | None:
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    if issue is None:
        return None
    return str((issue.data or {})["leftover_zone_ids"])


def _armed(snapshot: PanelSnapshot, mode: ArmMode) -> PanelSnapshot:
    return dataclasses.replace(
        snapshot,
        areas=MappingProxyType(
            {
                1: AreaState(area_id=1, name="House", ready=True, arm_mode=mode),
            }
        ),
    )


def _three_zone_panel(
    *, bypassed: bool, arm_state: str = "DISARMED", areas: int = 1
) -> SimulatedPanel:
    others = {
        area_id: SimulatedArea(name=f"Area {area_id}")
        for area_id in range(2, areas + 1)
    }
    return SimulatedPanel(
        areas={1: SimulatedArea(name="House", arm_state=arm_state), **others},
        zones={
            zone_id: SimulatedZone(name=f"Zone {name}", bypassed=bypassed)
            for zone_id, name in ((1, "A"), (2, "B"), (3, "C"))
        },
    )


def _alarm_state(hass: HomeAssistant) -> str:
    state = hass.states.get("alarm_control_panel.house")
    assert state is not None
    return state.state


async def _load(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    use_panel: UsePanel,
    panel: SimulatedPanel,
) -> Elke27DataUpdateCoordinator:
    use_panel(panel)
    await setup_entry(hass, entry)
    return entry.runtime_data.coordinator


def _report(panel: SimulatedPanel, kind: str) -> None:
    if kind == "zone":
        panel.set_zone(2, bypassed=False)
    else:
        panel.set_area(1, arm_state="ARMED_AWAY")


async def test_issue_trims_as_the_panel_reports_each_leftover_zone(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    use_panel: UsePanel,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Each leftover zone leaves the issue as the panel reports it."""
    panel = _three_zone_panel(bypassed=True)
    coordinator = await _load(hass, mock_config_entry, use_panel, panel)
    issue_id = _raise_issue(hass, coordinator, mock_config_entry.entry_id, [2, 3])
    assert _leftover(issue_registry, issue_id) == "2, 3"
    panel.set_zone(2, bypassed=False)
    await settle_panel(hass, panel)
    assert _leftover(issue_registry, issue_id) == "3"
    panel.set_zone(3, bypassed=False)
    await settle_panel(hass, panel)
    assert _leftover(issue_registry, issue_id) is None


async def test_issue_stays_while_the_panel_reports_the_zone_still_bypassed(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    use_panel: UsePanel,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A report that still shows the zone bypassed keeps it on the issue."""
    panel = _three_zone_panel(bypassed=True)
    coordinator = await _load(hass, mock_config_entry, use_panel, panel)
    issue_id = _raise_issue(hass, coordinator, mock_config_entry.entry_id, [1, 2])
    panel.set_zone(1, bypassed=False)
    panel.set_zone(2, bypassed=True)
    panel.set_zone(3, bypassed=True)
    await settle_panel(hass, panel)
    assert _leftover(issue_registry, issue_id) == "2"


async def test_pushed_snapshot_without_a_status_report_never_clears_the_issue(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Only a confirmed panel status report clears a zone from the issue."""
    client = ThreeZoneClient(snapshot=_all_bypassed_snapshot())
    coordinator = await setup(client)
    issue_id = _raise_issue(hass, coordinator, _entry_id(hass), [2])
    client.snapshot = _zone_bypassed_snapshot(client.snapshot, 2, bypassed=False)
    mock_client.emit(_zone_status_event(2, confirmed=False))
    mock_client.emit(_status_event(1, 3))
    await hass.async_block_till_done()
    assert _leftover(issue_registry, issue_id) == "2"
    mock_client.emit(_zone_status_event(2))
    await hass.async_block_till_done()
    assert _leftover(issue_registry, issue_id) is None


@pytest.mark.parametrize("kind", ["zone", "area"])
async def test_a_report_from_before_the_issue_does_not_clear_it(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    use_panel: UsePanel,
    issue_registry: ir.IssueRegistry,
    kind: str,
) -> None:
    """A status report that arrived before the issue was raised proves nothing."""
    panel = _three_zone_panel(bypassed=True, arm_state="ARMED_AWAY")
    coordinator = await _load(hass, mock_config_entry, use_panel, panel)
    _report(panel, kind)
    await settle_panel(hass, panel)
    issue_id = _raise_issue(hass, coordinator, mock_config_entry.entry_id, [2])
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    _report(panel, kind)
    await settle_panel(hass, panel)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_issue_clears_only_when_the_area_is_reported_armed_as_requested(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    use_panel: UsePanel,
    issue_registry: ir.IssueRegistry,
) -> None:
    """The area must be reported in the requested mode; another area does not count."""
    panel = _three_zone_panel(bypassed=False, arm_state="ARMED_STAY", areas=2)
    coordinator = await _load(hass, mock_config_entry, use_panel, panel)
    issue_id = _raise_issue(
        hass, coordinator, mock_config_entry.entry_id, [2], mode=ArmMode.ARMED_STAY
    )
    panel.set_area(2, arm_state="ARMED_STAY")
    await settle_panel(hass, panel)
    assert _alarm_state(hass) == "armed_home"
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    panel.set_area(1, arm_state="ARMED_AWAY")
    await settle_panel(hass, panel)
    assert _alarm_state(hass) == "armed_away"
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    panel.set_area(1, arm_state="ARMED_STAY")
    await settle_panel(hass, panel)
    assert _alarm_state(hass) == "armed_home"
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_an_unconfirmed_area_report_does_not_clear_the_issue(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
) -> None:
    """An area report the panel did not confirm leaves the issue open."""
    client = ThreeZoneClient()
    coordinator = await setup(client)
    issue_id = _raise_issue(
        hass, coordinator, _entry_id(hass), [2], mode=ArmMode.ARMED_STAY
    )
    client.snapshot = _armed(client.snapshot, ArmMode.ARMED_STAY)
    mock_client.emit(_area_event(1, confirmed=False))
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    mock_client.emit(_area_event(1))
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_two_areas_keep_separate_issues_and_removal_deletes_all(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    use_panel: UsePanel,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Each area has its own issue and removing the entry deletes them all."""
    panel = _three_zone_panel(bypassed=True, areas=2)
    coordinator = await _load(hass, mock_config_entry, use_panel, panel)
    entry_id = mock_config_entry.entry_id
    for area_id in (1, 2):
        notify_arm_automatic_failure(
            hass,
            config_entry_id=entry_id,
            area_id=area_id,
            translation_key=(
                "arm_automatic_not_armed_disconnected_still_bypassed_named_one"
            ),
            translation_placeholders={
                "area_name": f"Area {area_id}",
                "area_number": str(area_id),
                "still_bypassed_zones": str(area_id),
            },
            leftover_zones=[coordinator.data.zones[area_id]],
            requested_mode=ArmMode.ARMED_AWAY.value,
        )
    ids = [arm_automatic_issue_id(entry_id, area_id) for area_id in (1, 2)]
    assert ids[0] != ids[1]
    assert all(issue_registry.async_get_issue(DOMAIN, i) for i in ids)
    await async_remove_entry(hass, coordinator.config_entry)
    assert [issue_registry.async_get_issue(DOMAIN, i) for i in ids] == [None, None]


async def test_stale_or_missing_zone_report_does_not_clear_the_issue(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A leftover stays when the reported zone is stale or missing from the snapshot."""
    client = ThreeZoneClient(snapshot=_all_bypassed_snapshot())
    coordinator = await setup(client)
    issue_id = _raise_issue(hass, coordinator, _entry_id(hass), [2])
    unbypassed = _zone_bypassed_snapshot(client.snapshot, 2, bypassed=False)
    client.snapshot = dataclasses.replace(unbypassed, stale_zone_ids=frozenset({2}))
    mock_client.emit(_zone_status_event(2))
    await hass.async_block_till_done()
    assert _leftover(issue_registry, issue_id) == "2"
    zones = dict(unbypassed.zones)
    del zones[2]
    client.snapshot = dataclasses.replace(unbypassed, zones=MappingProxyType(zones))
    mock_client.emit(_zone_status_event(2))
    await hass.async_block_till_done()
    assert _leftover(issue_registry, issue_id) == "2"


async def test_stale_area_or_wrong_mode_does_not_clear_the_issue(
    hass: HomeAssistant,
    setup: Setup,
    mock_client: ClientHarness,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A leftover stays until a fresh report shows the requested mode."""
    client = ThreeZoneClient()
    coordinator = await setup(client)
    issue_id = _raise_issue(
        hass, coordinator, _entry_id(hass), [2], mode=ArmMode.ARMED_STAY
    )
    armed = _armed(client.snapshot, ArmMode.ARMED_STAY)
    client.snapshot = dataclasses.replace(armed, stale_area_ids=frozenset({1}))
    mock_client.emit(_area_event(1))
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    client.snapshot = _armed(client.snapshot, ArmMode.ARMED_AWAY)
    mock_client.emit(_area_event(1))
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None


async def test_trimmed_issue_keeps_area_mode_and_updates_the_zone_list(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    use_panel: UsePanel,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A partial leftover report keeps the area, mode, and remaining zones."""
    leftover = await _trim_leftovers_via_status_report(
        hass,
        mock_config_entry,
        use_panel,
        issue_registry,
        zones={
            16: SimulatedZone(name="Front door", bypassed=True),
            17: SimulatedZone(name="Hall", bypassed=True),
        },
        translation_key="arm_automatic_not_armed_disconnected_still_bypassed_named_other",
        translation_placeholders={
            "area_name": "House",
            "area_number": "1",
            "still_bypassed_zones": "Front door (16), Hall (17)",
        },
        leftover_ids=[16, 17],
        clear_zone_id=16,
    )
    data = leftover.data or {}
    assert data.get("leftover_zone_ids") == "17"
    assert data.get("area_id") == 1
    assert data.get("requested_mode") == ArmMode.ARMED_AWAY.value
    assert (
        leftover.translation_key
        == "arm_automatic_not_armed_disconnected_still_bypassed_named_one"
    )
    placeholders = leftover.translation_placeholders or {}
    assert placeholders.get("still_bypassed_zones") == "Hall (17)"


async def test_reconcile_does_not_touch_a_still_changed_issue(
    hass: HomeAssistant,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Automatic-arming reconcile leaves a still-changed issue alone."""
    entry_id = "entry-other"
    notify_still_changed_zones_by_panel(
        hass,
        zones_by_config_entry={
            entry_id: [
                ZoneState(
                    zone_id=2, name="Zone B", area_id=1, open=False, bypassed=True
                )
            ]
        },
        bypass=True,
    )
    other = zones_still_bypassed_issue_id(entry_id)
    before = issue_registry.async_get_issue(DOMAIN, other)
    assert before is not None
    async_reconcile_arm_automatic_issues(
        hass, entry_id, PanelSnapshot.empty(), {2}, set()
    )
    after = issue_registry.async_get_issue(DOMAIN, other)
    assert after is not None
    assert after.data == before.data
    assert after.translation_key == before.translation_key


def _issue_arming_errors() -> list[HomeAssistantError]:
    """Every automatic-arming error that can reach a Repairs issue, named and not."""
    errors: list[HomeAssistantError] = []
    for area_name in ("House", ""):
        snapshot = dataclasses.replace(
            _three_zone_snapshot(),
            areas=MappingProxyType(
                {1: AreaState(area_id=1, name=area_name, ready=True)}
            ),
        )
        zone_a, zone_b, zone_c = (snapshot.zones[n] for n in (1, 2, 3))
        entity = "House" if area_name else None
        lists = ([], [zone_a], [zone_a, zone_b])
        for reason, zone, pin, rolled, still in itertools.product(
            ("nope", ARM_NOT_SENT_REASON, "bypass was not acknowledged."),
            (None, zone_c),
            (True, False),
            lists,
            lists,
        ):
            if not still:
                continue
            errors.append(
                arm_automatic_not_armed_error(
                    1,
                    snapshot,
                    entity_name=entity,
                    reason=reason,
                    zone=zone,
                    rolled_back_zones=rolled,
                    still_bypassed_zones=still,
                    pin_required=pin,
                ).error
            )
        for bypassed in lists[1:]:
            errors.append(
                arm_automatic_uncertain_error(
                    1, snapshot, entity_name=entity, bypassed_zones=bypassed
                ).error
            )
            errors.extend(
                arm_automatic_cancelled_error(
                    1,
                    snapshot,
                    entity_name=entity,
                    bypassed_zones=bypassed,
                    arm_sent=sent,
                ).error
                for sent in (True, False)
            )
    return errors


def test_every_automatic_arming_issue_key_has_text_with_matching_slots() -> None:
    """Each key the code can raise has issue text using exactly its slots."""
    root = Path(__file__).resolve().parents[1] / "custom_components" / "elke27"
    strings = json.loads((root / "strings.json").read_text(encoding="utf-8"))
    en = json.loads((root / "translations" / "en.json").read_text(encoding="utf-8"))
    assert strings == en
    keys = {err.translation_key for err in _issue_arming_errors()}
    assert "arm_automatic_not_armed_pin_required_still_bypassed_named_one" in keys
    assert "arm_automatic_not_armed_pin_required_still_bypassed_unnamed_one" in keys
    problems = []
    for err in _issue_arming_errors():
        key = err.translation_key or ""
        entry = strings["issues"].get(key)
        if entry is None or not entry.get("title") or not entry.get("description"):
            problems.append(f"{key}: missing issue text")
            continue
        used = set(_SLOT.findall(entry["title"] + entry["description"]))
        given = set(err.translation_placeholders or {})
        if given != used:
            problems.append(f"{key}: passes {sorted(given)}, uses {sorted(used)}")
    assert sorted(set(problems)) == []


class _StuckBypassClient(FakeClient):
    """One open zone: its bypass is accepted, then every other write fails."""

    def __init__(self, error: BaseException) -> None:
        """Fail every write after the bypass with ``error``."""
        super().__init__(command_result(refresh=True))
        self.error = error
        self.snapshot = snapshot_with(
            self.snapshot,
            areas={1: AreaState(area_id=1, name="House", ready=False)},
            zones={1: ZoneState(zone_id=1, name="Front Door", area_id=1, open=True)},
        )

    async def _write(self, kind: str, **params: Any) -> Any:
        self.calls.append((kind, params))
        if kind == "bypass" and params.get("bypassed") is True:
            return self.write_result
        raise self.error


def _arm_automatic_issues(issue_registry: ir.IssueRegistry) -> list[ir.IssueEntry]:
    return [
        issue
        for (domain, issue_id), issue in issue_registry.issues.items()
        if domain == DOMAIN and issue_id.startswith("elke27_arm_automatic_")
    ]


async def _call_arm_automatic(hass: HomeAssistant, mode: str = "away") -> None:
    try:
        await hass.services.async_call(
            "elke27",
            "alarm_arm_automatic",
            {"entity_id": "alarm_control_panel.house", "mode": mode, ATTR_CODE: "1234"},
            blocking=True,
        )
    finally:
        await hass.async_block_till_done()


async def test_home_mode_failure_records_requested_mode_stay(
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A failed Arm automatic in home mode records Stay as the requested mode."""
    await setup(_StuckBypassClient(Elke27ConnectionError("the panel isn't connected")))
    with pytest.raises(HomeAssistantError) as err:
        await _call_arm_automatic(hass, "home")
    assert (
        err.value.translation_key == "arm_automatic_uncertain_with_bypasses_named_one"
    )
    issues = _arm_automatic_issues(issue_registry)
    assert len(issues) == 1
    assert issues[0].data["requested_mode"] == ArmMode.ARMED_STAY.value
    assert issues[0].data["leftover_zone_ids"] == "1"


async def test_pin_required_with_nothing_changed_leaves_no_issue(
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A missing user code with nothing bypassed raises the error and the event."""
    await setup(FakeClient(Elke27PinRequiredError("PIN required to arm areas.")))
    events = async_capture_events(hass, "elke27_arm_automatic_failed")
    with pytest.raises(ServiceValidationError) as err:
        await _call_arm_automatic(hass)
    assert (err.value.translation_key or "").startswith("pin_required")
    assert _arm_automatic_issues(issue_registry) == []
    assert len(events) == 1
    assert events[0].data["still_bypassed_zone_ids"] == []


async def test_pin_required_with_a_still_bypassed_zone_uses_the_still_bypassed_key(
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A missing user code that leaves a zone bypassed raises the issue for it."""
    await setup(_StuckBypassClient(Elke27PinRequiredError("PIN required.")))
    with pytest.raises(ServiceValidationError) as err:
        await _call_arm_automatic(hass)
    assert (
        err.value.translation_key
        == "arm_automatic_not_armed_pin_required_still_bypassed_named_one"
    )
    issues = _arm_automatic_issues(issue_registry)
    assert len(issues) == 1
    assert (
        issues[0].translation_key
        == "arm_automatic_not_armed_pin_required_still_bypassed_named_one"
    )


async def test_refusal_with_nothing_changed_fires_the_event_and_leaves_no_issue(
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A pre-arm refusal that changed nothing raises and fires, with no issue."""
    await setup(FakeClient(Elke27PanelError(11015, "area not ready")))
    events = async_capture_events(hass, "elke27_arm_automatic_failed")
    with pytest.raises(ServiceValidationError) as err:
        await _call_arm_automatic(hass)
    assert err.value.translation_key == "not_ready"
    assert _arm_automatic_issues(issue_registry) == []
    assert len(events) == 1
    assert events[0].data["outcome"] == "not_armed"
    assert events[0].data["bypassed_zone_ids"] == []


async def test_uncertain_arm_with_nothing_bypassed_leaves_no_issue(
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    """An unknown arm result with no bypasses still raises and fires, with no issue."""
    await setup(FakeClient(Elke27TimeoutError()))
    events = async_capture_events(hass, "elke27_arm_automatic_failed")
    with pytest.raises(HomeAssistantError) as err:
        await _call_arm_automatic(hass)
    assert err.value.translation_key == "arm_automatic_uncertain_named"
    assert _arm_automatic_issues(issue_registry) == []
    assert len(events) == 1
    assert events[0].data["outcome"] == "unknown"


async def test_a_later_failure_with_no_leftover_keeps_the_existing_issue(
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A failure that changed nothing neither deletes nor rewrites an open issue."""
    client = _StuckBypassClient(Elke27ConnectionError("the panel isn't connected"))
    await setup(client)
    with pytest.raises(HomeAssistantError) as err:
        await _call_arm_automatic(hass)
    assert (
        err.value.translation_key == "arm_automatic_uncertain_with_bypasses_named_one"
    )
    before = _arm_automatic_issues(issue_registry)
    assert len(before) == 1
    client.snapshot = snapshot_with(
        client.snapshot,
        areas={1: AreaState(area_id=1, name="House", ready=True)},
        zones={1: ZoneState(zone_id=1, name="Front Door", area_id=1, open=False)},
    )
    with pytest.raises(HomeAssistantError) as err:
        await _call_arm_automatic(hass)
    assert err.value.translation_key == "arm_automatic_uncertain_named"
    after = _arm_automatic_issues(issue_registry)
    assert len(after) == 1
    assert after[0].data == before[0].data
    assert after[0].translation_key == before[0].translation_key


async def test_an_issue_with_no_leftover_zones_clears_on_the_next_snapshot_push(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    panel_simulator: SimulatedPanel,
    issue_registry: ir.IssueRegistry,
) -> None:
    """An issue 0.5.1 left with no zones listed is deleted on the next push."""
    await setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator
    issue_id = _raise_issue(hass, coordinator, mock_config_entry.entry_id, [])
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    panel_simulator.set_area(1, ready=False)
    await settle_panel(hass, panel_simulator)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


def test_every_automatic_arming_issue_text_can_be_reached() -> None:
    """Each arm_automatic issue text is the key of an error that can open an issue."""
    root = Path(__file__).resolve().parents[1] / "custom_components" / "elke27"
    strings = json.loads((root / "strings.json").read_text(encoding="utf-8"))
    texts = {key for key in strings["issues"] if key.startswith("arm_automatic_")}
    reachable = {err.translation_key for err in _issue_arming_errors()}
    assert texts == reachable


class _UncertainArmClient(FakeClient):
    """Both bypasses are accepted, then the arm times out."""

    def __init__(self) -> None:
        super().__init__(command_result(refresh=True))
        self.snapshot = snapshot_with(
            self.snapshot,
            areas={1: AreaState(area_id=1, name="House", ready=False)},
            zones={
                1: ZoneState(zone_id=1, name="Front Door", area_id=1, open=True),
                2: ZoneState(zone_id=2, name="Back Door", area_id=1, open=True),
            },
        )

    async def _write(self, kind: str, **params: Any) -> Any:
        self.calls.append((kind, params))
        if kind == "arm":
            raise Elke27TimeoutError
        return self.write_result


async def test_uncertain_arm_issue_lists_the_bypassed_leftover_zones(
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: ir.IssueRegistry,
) -> None:
    """An arm with an unknown result leaves the bypassed zones on the issue."""
    await setup(_UncertainArmClient())
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "elke27",
            "alarm_arm_automatic",
            {
                "entity_id": "alarm_control_panel.house",
                "mode": "away",
                ATTR_CODE: "1234",
            },
            blocking=True,
        )
    await hass.async_block_till_done()
    issues = [
        issue
        for (domain, issue_id), issue in issue_registry.issues.items()
        if domain == DOMAIN and issue_id.startswith("elke27_arm_automatic_")
    ]
    assert len(issues) == 1
    assert (issues[0].data or {}).get("leftover_zone_ids") == "1, 2"
    assert (issues[0].translation_key or "").startswith(
        "arm_automatic_uncertain_with_bypasses"
    )


async def _trim_leftovers_via_status_report(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    use_panel: UsePanel,
    issue_registry: ir.IssueRegistry,
    *,
    zones: dict[int, SimulatedZone],
    translation_key: str,
    translation_placeholders: dict[str, str],
    leftover_ids: list[int],
    clear_zone_id: int,
    area_name: str = "House",
) -> ir.IssueEntry:
    panel = SimulatedPanel(areas={1: SimulatedArea(name=area_name)}, zones=zones)
    coordinator = await _load(hass, entry, use_panel, panel)
    notify_arm_automatic_failure(
        hass,
        config_entry_id=entry.entry_id,
        area_id=1,
        translation_key=translation_key,
        translation_placeholders=translation_placeholders,
        leftover_zones=[coordinator.data.zones[zone_id] for zone_id in leftover_ids],
        requested_mode=ArmMode.ARMED_AWAY.value,
    )
    coordinator.note_arm_automatic_issue(1, leftover_ids)
    panel.set_zone(clear_zone_id, bypassed=False)
    await settle_panel(hass, panel)
    leftover = issue_registry.async_get_issue(
        DOMAIN, arm_automatic_issue_id(entry.entry_id, 1)
    )
    assert leftover is not None
    return leftover


async def test_trimmed_issue_description_drops_cleared_zones(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    use_panel: UsePanel,
    issue_registry: ir.IssueRegistry,
) -> None:
    """The Repairs text must not keep listing a leftover the panel already cleared."""
    leftover = await _trim_leftovers_via_status_report(
        hass,
        mock_config_entry,
        use_panel,
        issue_registry,
        zones={
            16: SimulatedZone(name="Front door", bypassed=True),
            17: SimulatedZone(name="Hall", bypassed=True),
        },
        translation_key="arm_automatic_not_armed_disconnected_still_bypassed_named_other",
        translation_placeholders={
            "area_name": "House",
            "area_number": "1",
            "still_bypassed_zones": "Front door (16), Hall (17)",
        },
        leftover_ids=[16, 17],
        clear_zone_id=16,
    )
    placeholders = leftover.translation_placeholders or {}
    assert "Front door (16)" not in placeholders.get("still_bypassed_zones", "")
    assert "Hall (17)" in placeholders.get("still_bypassed_zones", "")


async def test_trimmed_issue_description_drops_unnamed_cleared_zones(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    use_panel: UsePanel,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A leftover listed only by number is dropped from the Repairs text too."""
    leftover = await _trim_leftovers_via_status_report(
        hass,
        mock_config_entry,
        use_panel,
        issue_registry,
        zones={
            16: SimulatedZone(name="", bypassed=True),
            17: SimulatedZone(name="", bypassed=True),
        },
        translation_key="arm_automatic_not_armed_disconnected_still_bypassed_unnamed_other",
        translation_placeholders={
            "area_number": "1",
            "still_bypassed_zones": "16, 17",
        },
        leftover_ids=[16, 17],
        clear_zone_id=16,
        area_name="",
    )
    placeholders = leftover.translation_placeholders or {}
    assert placeholders.get("still_bypassed_zones") == "17"
    assert leftover.translation_key.endswith("_one")


async def test_trimmed_issue_keeps_a_zone_name_with_a_comma_and_digits(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    use_panel: UsePanel,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A remaining leftover keeps its name when that name has a comma and digits."""
    leftover = await _trim_leftovers_via_status_report(
        hass,
        mock_config_entry,
        use_panel,
        issue_registry,
        zones={
            16: SimulatedZone(name="Floor 1, kitchen", bypassed=True),
            17: SimulatedZone(name="Hall", bypassed=True),
        },
        translation_key="arm_automatic_not_armed_disconnected_still_bypassed_named_other",
        translation_placeholders={
            "area_name": "House",
            "area_number": "1",
            "still_bypassed_zones": "Floor 1, kitchen (16), Hall (17)",
        },
        leftover_ids=[16, 17],
        clear_zone_id=17,
    )
    placeholders = leftover.translation_placeholders or {}
    assert placeholders.get("still_bypassed_zones") == "Floor 1, kitchen (16)"
    assert leftover.translation_key.endswith("_one")
