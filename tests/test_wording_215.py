"""Guards for #215 wording polish (R1-R4, R6) and named mutants M1-M8."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from elke27_lib import AreaState, ArmMode, PanelSnapshot, ZoneState
from elke27_lib.errors import Elke27ConnectionError
import pytest

from custom_components.elke27.arm_automatic_errors import (
    ARM_NOT_SENT_REASON,
    arm_automatic_not_armed_error,
)
from custom_components.elke27.arming import zone_bypass_label, zone_display_label
from custom_components.elke27.const import DOMAIN, ISSUE_ZONES_STILL_BYPASSED
from custom_components.elke27.zone_notifications import (
    arm_automatic_issue_id,
    async_clear_zones_from_still_changed_issues,
    async_reconcile_arm_automatic_issues,
    notify_arm_automatic_failure,
    notify_still_changed_zones_by_panel,
    zones_still_bypassed_issue_id,
)
from homeassistant.const import ATTR_CODE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from tests.conftest import FakeClient, Setup, command_result

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.issue_registry import IssueRegistry

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "elke27"
STRINGS = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
EN = json.loads((COMPONENT / "translations" / "en.json").read_text(encoding="utf-8"))

BANNED = (
    "still un-bypassed",
    "un-bypassed",
    "re-bypassed",
    "un-bypass",
    "zone bypass service",
    "(zone ",
)


def _touched(key: str) -> bool:
    return (
        key.startswith(("arm_automatic", "zone_bypass", "zones_still"))
        or key == "zone_not_found"
    )


def _catalog_texts() -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for section in ("exceptions", "issues"):
        for key, value in STRINGS[section].items():
            if not _touched(key):
                continue
            if isinstance(value, dict):
                text = " ".join(str(part) for part in value.values())
            else:
                text = str(value)
            rows.append((section, key, text))
    return rows


def test_m1_touched_catalog_has_no_banned_phrases() -> None:
    """M1: banned phrases stay out of the keys this work retouches."""
    hits = [
        f"{section}.{key}: {phrase}"
        for section, key, text in _catalog_texts()
        for phrase in BANNED
        if phrase in text
    ]
    assert hits == []


def test_m2_one_restored_zone_uses_was_restored() -> None:
    """M2: a single restored zone says 'was restored', not 'were restored'."""
    named = ZoneState(zone_id=16, name="Front door", area_id=1, open=True)
    snap = PanelSnapshot.empty()
    err_one = arm_automatic_not_armed_error(
        1,
        snap,
        entity_name=None,
        reason=ARM_NOT_SENT_REASON,
        zone=None,
        rolled_back_zones=[named],
        still_bypassed_zones=[],
        pin_required=False,
    )
    assert err_one.translation_key.endswith("_one")
    message = STRINGS["exceptions"][err_one.translation_key]["message"]
    rendered = message.format(**(err_one.translation_placeholders or {}))
    assert "was restored" in rendered
    assert "were restored" not in rendered

    second = ZoneState(zone_id=17, name="Back door", area_id=1, open=True)
    err_two = arm_automatic_not_armed_error(
        1,
        snap,
        entity_name=None,
        reason=ARM_NOT_SENT_REASON,
        zone=None,
        rolled_back_zones=[named, second],
        still_bypassed_zones=[],
        pin_required=False,
    )
    assert err_two.translation_key.endswith("_other")
    message_two = STRINGS["exceptions"][err_two.translation_key]["message"]
    rendered_two = message_two.format(**(err_two.translation_placeholders or {}))
    assert "were restored" in rendered_two
    assert "was restored" not in rendered_two


def test_m3_zone_labels_use_name_and_number_fallback() -> None:
    """M3: named zones are 'Front door (16)'; unnamed zones are '16'."""
    named = ZoneState(zone_id=16, name="Front door", area_id=1, open=True)
    unnamed = ZoneState(zone_id=16, name="", area_id=1, open=True)
    spaced = ZoneState(zone_id=16, name="  Front door  ", area_id=1, open=True)
    assert zone_bypass_label(named) == "Front door (16)"
    assert zone_bypass_label(unnamed) == "16"
    assert zone_bypass_label(spaced) == "Front door (16)"
    assert "zone 16" not in zone_bypass_label(named)
    assert zone_display_label(zone_id=16, name=None) == "16"


def test_m4_zone_not_found_uses_display_label_not_entity_id() -> None:
    """M4: zone_not_found interpolates {zone}, never {entity_id}."""
    message = STRINGS["exceptions"]["zone_not_found"]["message"]
    assert "{zone}" in message
    assert "{entity_id}" not in message
    assert "entity_id" not in message


def test_m5_and_m8_strings_and_en_stay_in_sync_and_hold_issue_keys() -> None:
    """M5/M8: strings.json matches en.json, and issue keys exist in both."""
    assert STRINGS == EN
    for key in (
        "zones_still_bypassed_one",
        "zones_still_bypassed_other",
        "zones_still_unbypassed_one",
        "zones_still_unbypassed_other",
        "arm_automatic_not_armed_disconnected_still_bypassed_named_one",
        "arm_automatic_cancelled_bypasses_named_one",
        "arm_automatic_uncertain_with_bypasses_named_one",
    ):
        assert key in STRINGS["issues"]
        assert key in EN["issues"]
        assert STRINGS["issues"][key]["title"]
        assert STRINGS["issues"][key]["description"]


def test_m6_rollback_summary_is_in_the_translated_issue_description() -> None:
    """M6: rolled-back and still-bypassed lists appear in the Repairs text."""
    restored = ZoneState(zone_id=1, name="Front door", area_id=1, open=True)
    still = ZoneState(zone_id=2, name="Back door", area_id=1, open=True)
    area = AreaState(area_id=1, name="House", ready=True)
    snap = dataclasses.replace(PanelSnapshot.empty(), areas={1: area})
    err = arm_automatic_not_armed_error(
        1,
        snap,
        entity_name="House",
        reason="the panel didn't accept the command",
        zone=None,
        rolled_back_zones=[restored],
        still_bypassed_zones=[still],
        pin_required=False,
    )
    assert "restored_zones" in (err.translation_placeholders or {})
    assert "still_bypassed_zones" in (err.translation_placeholders or {})
    description = STRINGS["issues"][err.translation_key]["description"]
    rendered = description.format(**(err.translation_placeholders or {}))
    assert "Front door (1)" in rendered
    assert "was restored" in rendered
    assert "Back door (2)" in rendered
    assert "still bypassed" in rendered
    assert "Bypass zone action" in rendered


def test_m7_comma_in_a_zone_name_does_not_break_trimming(
    hass: HomeAssistant,
    issue_registry: IssueRegistry,
) -> None:
    """M7: 'Floor 1, kitchen' is not split on commas when trimming issues."""
    entry_id = "entry-comma"
    kitchen = ZoneState(
        zone_id=16, name="Floor 1, kitchen", area_id=1, open=False, bypassed=True
    )
    other = ZoneState(zone_id=17, name="Hall", area_id=1, open=False, bypassed=True)
    notify_still_changed_zones_by_panel(
        hass,
        zones_by_config_entry={entry_id: (kitchen, other)},
        bypass=True,
    )
    issue_id = zones_still_bypassed_issue_id(entry_id)
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == f"{ISSUE_ZONES_STILL_BYPASSED}_other"
    assert "Floor 1, kitchen (16)" in (issue.translation_placeholders or {})["zones"]
    assert "Hall (17)" in (issue.translation_placeholders or {})["zones"]
    async_clear_zones_from_still_changed_issues(hass, entry_id, [16])
    leftover = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert leftover is not None
    assert leftover.translation_placeholders == {"zones": "Hall (17)"}
    assert (leftover.data or {}).get("zone_ids") == "17"

    old_id = zones_still_bypassed_issue_id("entry-legacy")
    ir.async_create_issue(
        hass,
        DOMAIN,
        old_id,
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_ZONES_STILL_BYPASSED,
        translation_placeholders={"zone_ids": "16, 17"},
    )
    async_clear_zones_from_still_changed_issues(hass, "entry-legacy", [16])
    legacy = issue_registry.async_get_issue(DOMAIN, old_id)
    assert legacy is not None
    assert (legacy.data or {}).get("zone_ids") == "17"
    assert legacy.translation_placeholders == {"zones": "17"}


async def test_m5_automatic_arming_does_not_create_a_persistent_notification(
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: IssueRegistry,
) -> None:
    """M5: a failed automatic arm creates no notification, and no issue if nothing changed."""
    client = FakeClient(Elke27ConnectionError("the panel isn't connected"))
    await setup(client)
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
    assert issues == []
    assert not hass.data.get("persistent_notification")


def test_arm_automatic_issue_clears_when_leftover_zones_are_reported(
    hass: HomeAssistant,
    issue_registry: IssueRegistry,
) -> None:
    """A leftover bypass clears only after a panel-reported unbypassed status."""
    entry_id = "entry-arm"
    notify_arm_automatic_failure(
        hass,
        config_entry_id=entry_id,
        area_id=1,
        translation_key="arm_automatic_not_armed_disconnected_still_bypassed_named_one",
        translation_placeholders={
            "area_name": "House",
            "area_number": "1",
            "still_bypassed_zones": "Front door (16)",
        },
        leftover_zones=[
            ZoneState(
                zone_id=16, name="Front door", area_id=1, open=False, bypassed=True
            )
        ],
        requested_mode=ArmMode.ARMED_AWAY.value,
    )
    issue_id = arm_automatic_issue_id(entry_id, 1)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    zone = ZoneState(
        zone_id=16, name="Front door", area_id=1, open=False, bypassed=False
    )
    area = AreaState(area_id=1, name="House", ready=True, arm_mode=ArmMode.DISARMED)
    snapshot = dataclasses.replace(
        PanelSnapshot.empty(), areas={1: area}, zones={16: zone}
    )
    async_reconcile_arm_automatic_issues(hass, entry_id, snapshot, set(), set())
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    async_reconcile_arm_automatic_issues(hass, entry_id, snapshot, {16}, set())
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


def test_arm_automatic_issue_clears_when_area_is_reported_armed(
    hass: HomeAssistant,
    issue_registry: IssueRegistry,
) -> None:
    """A leftover issue clears when the area is reported armed as requested."""
    entry_id = "entry-arm"
    notify_arm_automatic_failure(
        hass,
        config_entry_id=entry_id,
        area_id=1,
        translation_key="arm_automatic_not_armed_disconnected_still_bypassed_named_one",
        translation_placeholders={
            "area_name": "House",
            "area_number": "1",
            "still_bypassed_zones": "Front door (16)",
        },
        leftover_zones=[
            ZoneState(
                zone_id=16, name="Front door", area_id=1, open=False, bypassed=True
            )
        ],
        requested_mode=ArmMode.ARMED_STAY.value,
    )
    issue_id = arm_automatic_issue_id(entry_id, 1)
    area = AreaState(area_id=1, name="House", ready=True, arm_mode=ArmMode.ARMED_STAY)
    snapshot = dataclasses.replace(PanelSnapshot.empty(), areas={1: area})
    async_reconcile_arm_automatic_issues(hass, entry_id, snapshot, set(), set())
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    async_reconcile_arm_automatic_issues(hass, entry_id, snapshot, set(), {1})
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


def test_arm_automatic_issue_with_no_leftover_zones_is_deleted_on_the_next_push(
    hass: HomeAssistant,
    issue_registry: IssueRegistry,
) -> None:
    """An issue 0.5.1 left with no zones listed clears on the next snapshot push."""
    entry_id = "entry-orphan"
    notify_arm_automatic_failure(
        hass,
        config_entry_id=entry_id,
        area_id=1,
        translation_key="arm_automatic_not_armed_disconnected_named",
        translation_placeholders={"area_name": "House", "area_number": "1"},
        leftover_zones=(),
        requested_mode=ArmMode.ARMED_STAY.value,
    )
    issue_id = arm_automatic_issue_id(entry_id, 1)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    async_reconcile_arm_automatic_issues(
        hass, entry_id, PanelSnapshot.empty(), set(), set()
    )
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


def test_arm_automatic_issue_trims_leftover_zones_reported_one_at_a_time(
    hass: HomeAssistant,
    issue_registry: IssueRegistry,
) -> None:
    """Two leftover zones clear when the panel reports them in separate updates."""
    entry_id = "entry-arm-two"
    notify_arm_automatic_failure(
        hass,
        config_entry_id=entry_id,
        area_id=1,
        translation_key="arm_automatic_not_armed_disconnected_still_bypassed_named_other",
        translation_placeholders={
            "area_name": "House",
            "area_number": "1",
            "still_bypassed_zones": "Front door (16), Hall (17)",
        },
        leftover_zones=[
            ZoneState(
                zone_id=16, name="Front door", area_id=1, open=False, bypassed=True
            ),
            ZoneState(zone_id=17, name="Hall", area_id=1, open=False, bypassed=True),
        ],
        requested_mode=ArmMode.ARMED_AWAY.value,
    )
    issue_id = arm_automatic_issue_id(entry_id, 1)
    zones = {
        16: ZoneState(
            zone_id=16, name="Front door", area_id=1, open=False, bypassed=False
        ),
        17: ZoneState(zone_id=17, name="Hall", area_id=1, open=False, bypassed=False),
    }
    area = AreaState(area_id=1, name="House", ready=True, arm_mode=ArmMode.DISARMED)
    snapshot = dataclasses.replace(PanelSnapshot.empty(), areas={1: area}, zones=zones)
    async_reconcile_arm_automatic_issues(hass, entry_id, snapshot, {16}, set())
    leftover = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert leftover is not None
    assert (leftover.data or {}).get("leftover_zone_ids") == "17"
    async_reconcile_arm_automatic_issues(hass, entry_id, snapshot, {17}, set())
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_cancelled_automatic_arming_with_no_leftover_does_not_create_an_issue(
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: IssueRegistry,
) -> None:
    """A cancelled call with no leftover bypasses does not raise a Repairs issue."""
    started = asyncio.Event()
    release = asyncio.Event()

    class HeldClient(FakeClient):
        async def async_arm_area(self, area_id: int, **params: Any) -> Any:
            started.set()
            await release.wait()
            return await super().async_arm_area(area_id, **params)

    client = HeldClient(command_result(refresh=True))
    await setup(client)
    task = asyncio.create_task(
        hass.services.async_call(
            "elke27",
            "alarm_arm_automatic",
            {
                "entity_id": "alarm_control_panel.house",
                "mode": "away",
                ATTR_CODE: "1234",
            },
            blocking=True,
        )
    )
    await started.wait()
    await hass.services.async_call(
        "alarm_control_panel",
        "alarm_disarm",
        {"entity_id": "alarm_control_panel.house", ATTR_CODE: "1234"},
        blocking=True,
    )
    release.set()
    with pytest.raises(HomeAssistantError) as err:
        await task
    assert err.value.translation_key == "arm_automatic_cancelled_named"
    issues = [
        issue
        for (domain, issue_id), issue in issue_registry.issues.items()
        if domain == DOMAIN and issue_id.startswith("elke27_arm_automatic_")
    ]
    assert issues == []


async def test_legacy_still_changed_issue_still_translates_after_setup(
    hass: HomeAssistant,
    setup: Setup,
    issue_registry: IssueRegistry,
) -> None:
    """An already-open 0.5.0 still-changed issue still translates after setup."""
    issue_id = "zones_still_bypassed_entry-legacy"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="zones_still_bypassed",
        translation_placeholders={"zone_ids": "16, 17"},
    )
    await setup(FakeClient(command_result(refresh=True)))
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == "zones_still_bypassed"
    assert (issue.translation_placeholders or {})["zone_ids"] == "16, 17"
    for key in ("zones_still_bypassed", "zones_still_unbypassed"):
        assert key in STRINGS["issues"]
        assert key in EN["issues"]
        assert STRINGS["issues"][key] == EN["issues"][key]
        assert "{zone_ids}" in STRINGS["issues"][key]["description"]
    rendered = STRINGS["issues"]["zones_still_bypassed"]["description"].format(
        **(issue.translation_placeholders or {})
    )
    assert "16, 17" in rendered
