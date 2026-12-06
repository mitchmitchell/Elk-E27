"""Guards the shared trim builder keeps area slots and unsuffixed keys."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING

from elke27_lib import AreaState, ArmMode, PanelSnapshot, ZoneState

from custom_components.elke27.const import DOMAIN
from custom_components.elke27.zone_notifications import (
    arm_automatic_issue_id,
    async_reconcile_arm_automatic_issues,
    notify_arm_automatic_failure,
    notify_still_changed_zones_by_panel,
    zones_still_bypassed_issue_id,
)
from homeassistant.helpers import issue_registry as ir

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def _front_and_hall() -> tuple[ZoneState, ZoneState]:
    return (
        ZoneState(zone_id=16, name="Front door", area_id=1, open=False, bypassed=True),
        ZoneState(zone_id=17, name="Hall", area_id=1, open=False, bypassed=True),
    )


def _snapshot_hall_still_bypassed() -> PanelSnapshot:
    front, hall = _front_and_hall()
    return dataclasses.replace(
        PanelSnapshot.empty(),
        areas={
            1: AreaState(area_id=1, name="House", ready=True, arm_mode=ArmMode.DISARMED)
        },
        zones={
            16: dataclasses.replace(front, bypassed=False),
            17: hall,
        },
    )


def _trim_one_leftover(
    hass: HomeAssistant,
    *,
    translation_key: str,
    translation_placeholders: dict[str, str],
) -> ir.IssueEntry:
    entry_id = "entry-trim-placeholders"
    front, hall = _front_and_hall()
    notify_arm_automatic_failure(
        hass,
        config_entry_id=entry_id,
        area_id=1,
        translation_key=translation_key,
        translation_placeholders=translation_placeholders,
        leftover_zones=[front, hall],
        requested_mode=ArmMode.ARMED_AWAY.value,
    )
    async_reconcile_arm_automatic_issues(
        hass, entry_id, _snapshot_hall_still_bypassed(), {16}, set()
    )
    leftover = ir.async_get(hass).async_get_issue(
        DOMAIN, arm_automatic_issue_id(entry_id, 1)
    )
    assert leftover is not None
    return leftover


async def test_trimmed_issue_keeps_area_name_and_number(
    hass: HomeAssistant,
) -> None:
    """A per-zone trim must keep the area name and number on the Repairs card."""
    leftover = _trim_one_leftover(
        hass,
        translation_key="arm_automatic_not_armed_disconnected_still_bypassed_named_other",
        translation_placeholders={
            "area_name": "House",
            "area_number": "1",
            "still_bypassed_zones": "Front door (16), Hall (17)",
        },
    )
    placeholders = leftover.translation_placeholders or {}
    assert placeholders.get("area_name") == "House"
    assert placeholders.get("area_number") == "1"
    assert placeholders.get("still_bypassed_zones") == "Hall (17)"


async def test_trim_does_not_suffix_a_key_without_one_or_other(
    hass: HomeAssistant,
) -> None:
    """A key with no _one/_other suffix stays unsuffixed after a two-to-one trim."""
    leftover = _trim_one_leftover(
        hass,
        translation_key="arm_automatic_not_armed_pin_required_named",
        translation_placeholders={"area_name": "House", "area_number": "1"},
    )
    assert leftover.translation_key == "arm_automatic_not_armed_pin_required_named"
    placeholders = leftover.translation_placeholders or {}
    assert placeholders.get("area_name") == "House"
    assert placeholders.get("still_bypassed_zones") == "Hall (17)"


async def test_reconcile_does_not_raise_on_a_still_changed_issue(
    hass: HomeAssistant,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Reconcile must not raise, or rewrite, a still-changed issue in the domain."""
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
    raised: str | None = None
    try:
        async_reconcile_arm_automatic_issues(
            hass, entry_id, PanelSnapshot.empty(), {2}, set()
        )
    except KeyError as err:
        raised = f"KeyError: {err}"
    assert raised is None, raised
    after = issue_registry.async_get_issue(DOMAIN, other)
    assert after is not None
    assert after.data == before.data
    assert after.translation_key == before.translation_key
