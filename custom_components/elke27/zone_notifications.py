"""Repairs issues for zones a failed bypass call left changed or unconfirmed."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, cast

from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir

from .arming import zone_bypass_label, zone_display_label
from .const import DOMAIN, ISSUE_ZONES_STILL_BYPASSED, ISSUE_ZONES_STILL_UNBYPASSED

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    from elke27_lib import PanelSnapshot, ZoneState

    from homeassistant.core import HomeAssistant


def _parse_zone_ids_placeholder(value: str | None) -> set[int]:
    if not value:
        return set()
    return {int(part.strip()) for part in value.split(",") if part.strip()}


def _issue_zone_ids(issue: ir.IssueEntry) -> set[int]:
    data = issue.data or {}
    if "zone_ids" in data and data["zone_ids"] is not None:
        return _parse_zone_ids_placeholder(str(data["zone_ids"]))
    placeholders = issue.translation_placeholders or {}
    return _parse_zone_ids_placeholder(placeholders.get("zone_ids"))


def _issue_zone_labels(issue: ir.IssueEntry) -> dict[str, str]:
    data = issue.data or {}
    raw = data.get("zone_labels")
    if not raw:
        return {}
    parsed = json.loads(str(raw))
    return {str(zone_id): str(label) for zone_id, label in parsed.items()}


def _zones_placeholder(zone_ids: set[int], labels: dict[str, str]) -> str:
    return ", ".join(
        labels.get(str(zone_id), zone_display_label(zone_id=zone_id, name=None))
        for zone_id in sorted(zone_ids)
    )


_ZONE_LIST_ITEM = re.compile(
    r"(?:^|, )(?:(?P<label>.*?) \((?P<named_id>\d+)\)|(?P<bare_id>\d+))(?=, |$)"
)


def _zone_list_labels(value: str) -> dict[str, str]:
    labels: dict[str, str] = {}
    for match in _ZONE_LIST_ITEM.finditer(value):
        named_id = match.group("named_id")
        if named_id is not None:
            labels[named_id] = f"{match.group('label')} ({named_id})"
        else:
            bare_id = match.group("bare_id")
            labels[bare_id] = bare_id
    return labels


def _translation_key_for_remaining(
    translation_key: str, remaining: Collection[int]
) -> str:
    suffix = "_one" if len(remaining) == 1 else "_other"
    if translation_key.endswith(("_one", "_other")):
        return f"{translation_key[: translation_key.rfind('_')]}{suffix}"
    if translation_key in (ISSUE_ZONES_STILL_BYPASSED, ISSUE_ZONES_STILL_UNBYPASSED):
        return f"{translation_key}{suffix}"
    return translation_key


def _create_remaining_zones_issue(
    hass: HomeAssistant,
    issue_id: str,
    *,
    translation_key: str,
    remaining: set[int],
    labels: Mapping[str, str],
    placeholders: Mapping[str, str],
    data: Mapping[str, str | int | float | None],
    list_placeholder: str,
    ids_data_key: str,
) -> None:
    resolved = {
        str(zone_id): labels.get(
            str(zone_id), zone_display_label(zone_id=zone_id, name=None)
        )
        for zone_id in sorted(remaining)
    }
    payload: dict[str, str | int | float | None] = dict(data)
    payload[ids_data_key] = ", ".join(str(zone_id) for zone_id in sorted(remaining))
    if ids_data_key == "zone_ids":
        payload["zone_labels"] = json.dumps(resolved, separators=(",", ":"))
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=_translation_key_for_remaining(translation_key, remaining),
        translation_placeholders={
            **dict(placeholders),
            list_placeholder: _zones_placeholder(remaining, resolved),
        },
        data=payload,
    )


def _create_issue(
    hass: HomeAssistant,
    issue_id: str,
    translation_key: str,
    zone_ids: set[int],
    labels: dict[str, str],
) -> None:
    _create_remaining_zones_issue(
        hass,
        issue_id,
        translation_key=translation_key,
        remaining=zone_ids,
        labels=labels,
        placeholders={},
        data={},
        list_placeholder="zones",
        ids_data_key="zone_ids",
    )


def _trim_issue(
    hass: HomeAssistant,
    issue_id: str,
    translation_key: str,
    drop: Callable[[int], bool],
) -> None:
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    if issue is None:
        return
    current = _issue_zone_ids(issue)
    remaining = {zone_id for zone_id in current if not drop(zone_id)}
    if remaining == current:
        return
    if not remaining:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    labels = {
        key: value
        for key, value in _issue_zone_labels(issue).items()
        if int(key) in remaining
    }
    _create_issue(hass, issue_id, translation_key, remaining, labels)


def zones_still_bypassed_issue_id(config_entry_id: str) -> str:
    """Return the Repairs issue id when bypassed zones could not be restored."""
    return f"{ISSUE_ZONES_STILL_BYPASSED}_{config_entry_id}"


def zones_still_unbypassed_issue_id(config_entry_id: str) -> str:
    """Return the Repairs issue id when un-bypassed zones could not be restored."""
    return f"{ISSUE_ZONES_STILL_UNBYPASSED}_{config_entry_id}"


def notify_still_changed_zones_by_panel(
    hass: HomeAssistant,
    *,
    zones_by_config_entry: Mapping[str, Sequence[ZoneState]],
    bypass: bool,
) -> None:
    """Raise a repair issue once per config entry; zone numbers only, never the code."""
    for config_entry_id, zones in zones_by_config_entry.items():
        if not zones:
            continue
        if bypass:
            issue_id = zones_still_bypassed_issue_id(config_entry_id)
            translation_key = ISSUE_ZONES_STILL_BYPASSED
        else:
            issue_id = zones_still_unbypassed_issue_id(config_entry_id)
            translation_key = ISSUE_ZONES_STILL_UNBYPASSED
        new_ids = {zone.zone_id for zone in zones}
        labels = {str(zone.zone_id): zone_bypass_label(zone) for zone in zones}
        async_clear_restored_zones_from_still_changed_issue(
            hass, config_entry_id, sorted(new_ids), service_bypass=bypass
        )
        existing = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
        if existing is not None:
            new_ids |= _issue_zone_ids(existing)
            labels = {**_issue_zone_labels(existing), **labels}
        _create_issue(hass, issue_id, translation_key, new_ids, labels)


@callback
def async_clear_restored_zones_from_still_changed_issue(
    hass: HomeAssistant,
    config_entry_id: str,
    restored_zone_ids: Sequence[int],
    *,
    service_bypass: bool,
) -> None:
    """Trim or delete the opposite-direction issue for zones now set explicitly."""
    chosen = set(restored_zone_ids)
    if service_bypass:
        issue_id = zones_still_unbypassed_issue_id(config_entry_id)
        translation_key = ISSUE_ZONES_STILL_UNBYPASSED
    else:
        issue_id = zones_still_bypassed_issue_id(config_entry_id)
        translation_key = ISSUE_ZONES_STILL_BYPASSED
    _trim_issue(hass, issue_id, translation_key, chosen.__contains__)


@callback
def async_clear_zones_from_still_changed_issues(
    hass: HomeAssistant, config_entry_id: str, zone_ids: Sequence[int]
) -> None:
    """Drop zones from both still-changed issues after a call set them explicitly."""
    chosen = set(zone_ids)
    _trim_issue(
        hass,
        zones_still_bypassed_issue_id(config_entry_id),
        ISSUE_ZONES_STILL_BYPASSED,
        chosen.__contains__,
    )
    _trim_issue(
        hass,
        zones_still_unbypassed_issue_id(config_entry_id),
        ISSUE_ZONES_STILL_UNBYPASSED,
        chosen.__contains__,
    )


@callback
def zones_have_still_changed_issue(hass: HomeAssistant, config_entry_id: str) -> bool:
    """Return True when either still-changed issue is open for this entry."""
    registry = ir.async_get(hass)
    return any(
        registry.async_get_issue(DOMAIN, issue_id) is not None
        for issue_id in (
            zones_still_bypassed_issue_id(config_entry_id),
            zones_still_unbypassed_issue_id(config_entry_id),
        )
    )


@callback
def async_reconcile_still_changed_issues(
    hass: HomeAssistant,
    config_entry_id: str,
    snapshot: PanelSnapshot,
    reported_zone_ids: Collection[int],
) -> None:
    """
    Trim both issues for reported zones the snapshot shows at their intended state.

    Only a zone the panel just reported on can leave an issue. A snapshot pushed
    for any other reason proves nothing: after a timeout the library still holds
    the state from before the call. A zone with no entry in the snapshot, or one
    the library marks stale, is never cleared either.
    """
    reported = set(reported_zone_ids)

    def _shows(*, bypassed: bool) -> Callable[[int], bool]:
        def _restored(zone_id: int) -> bool:
            zone = snapshot.zones.get(zone_id)
            return (
                zone_id in reported
                and zone is not None
                and zone_id not in snapshot.stale_zone_ids
                and zone.bypassed is bypassed
            )

        return _restored

    _trim_issue(
        hass,
        zones_still_bypassed_issue_id(config_entry_id),
        ISSUE_ZONES_STILL_BYPASSED,
        _shows(bypassed=False),
    )
    _trim_issue(
        hass,
        zones_still_unbypassed_issue_id(config_entry_id),
        ISSUE_ZONES_STILL_UNBYPASSED,
        _shows(bypassed=True),
    )


def _arm_automatic_issue_prefix(config_entry_id: str) -> str:
    return f"elke27_arm_automatic_{config_entry_id}_"


def arm_automatic_issue_id(config_entry_id: str, area_id: int) -> str:
    """Return the stable Repairs issue id for an automatic arming failure."""
    return f"{_arm_automatic_issue_prefix(config_entry_id)}{area_id}"


@callback
def async_delete_arm_automatic_issues(
    hass: HomeAssistant, config_entry_id: str
) -> None:
    """Remove every automatic-arming Repairs issue for one config entry."""
    prefix = _arm_automatic_issue_prefix(config_entry_id)
    registry = ir.async_get(hass)
    for domain, issue_id in list(registry.issues):
        if domain == DOMAIN and issue_id.startswith(prefix):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


@callback
def notify_arm_automatic_failure(
    hass: HomeAssistant,
    *,
    config_entry_id: str,
    area_id: int,
    translation_key: str,
    translation_placeholders: Mapping[str, str],
    leftover_zone_ids: Sequence[int],
    requested_mode: str,
) -> None:
    """Raise a persistent, unfixable warning when automatic arming fails."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        arm_automatic_issue_id(config_entry_id, area_id),
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=translation_key,
        translation_placeholders=dict(translation_placeholders),
        data={
            "area_id": area_id,
            "leftover_zone_ids": ", ".join(
                str(int(zone_id)) for zone_id in leftover_zone_ids
            ),
            "requested_mode": requested_mode,
        },
    )


@callback
def async_reconcile_arm_automatic_issues(
    hass: HomeAssistant,
    config_entry_id: str,
    snapshot: PanelSnapshot,
    reported_zone_ids: Collection[int],
    reported_area_ids: Collection[int],
) -> None:
    """
    Clear automatic-arming issues once the panel reports a resolved leftover.

    Reported leftover bypasses are dropped from the issue one at a time, the
    same way still-changed issues are trimmed. The issue is deleted when that
    set is empty or when the area is reported as armed as requested. A
    snapshot pushed for any other reason never clears an issue.
    """
    prefix = _arm_automatic_issue_prefix(config_entry_id)
    registry = ir.async_get(hass)
    reported_zones = set(reported_zone_ids)
    reported_areas = set(reported_area_ids)
    for (domain, issue_id), issue in list(registry.issues.items()):
        if domain != DOMAIN or not issue_id.startswith(prefix):
            continue
        data = issue.data or {}
        leftover = _parse_zone_ids_placeholder(str(data["leftover_zone_ids"]))
        area_id = cast("int", data["area_id"])
        requested = data["requested_mode"]
        remaining = {
            zone_id
            for zone_id in leftover
            if not (
                zone_id in reported_zones
                and (zone := snapshot.zones.get(zone_id)) is not None
                and zone_id not in snapshot.stale_zone_ids
                and zone.bypassed is False
            )
        }
        area_armed = (
            area_id in reported_areas
            and area_id not in snapshot.stale_area_ids
            and (area := snapshot.areas.get(area_id)) is not None
            and area.arm_mode is not None
            and area.arm_mode == requested
        )
        if area_armed or (leftover and not remaining):
            ir.async_delete_issue(hass, DOMAIN, issue_id)
        elif remaining != leftover:
            placeholders = dict(
                cast("dict[str, str]", issue.translation_placeholders or {})
            )
            _create_remaining_zones_issue(
                hass,
                issue_id,
                translation_key=cast("str", issue.translation_key),
                remaining=remaining,
                labels=_zone_list_labels(placeholders.get("still_bypassed_zones", "")),
                placeholders=placeholders,
                data={"area_id": area_id, "requested_mode": requested},
                list_placeholder="still_bypassed_zones",
                ids_data_key="leftover_zone_ids",
            )
