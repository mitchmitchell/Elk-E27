"""Repairs issues for zones a failed bypass call left changed or unconfirmed."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN, ISSUE_ZONES_STILL_BYPASSED, ISSUE_ZONES_STILL_UNBYPASSED

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    from elke27_lib import PanelSnapshot, ZoneState

    from homeassistant.core import HomeAssistant


def _parse_zone_ids_placeholder(value: str | None) -> set[int]:
    if not value:
        return set()
    return {int(part.strip()) for part in value.split(",") if part.strip()}


def _zone_ids_placeholder(zone_ids: set[int]) -> str:
    return ", ".join(str(zone_id) for zone_id in sorted(zone_ids))


def _create_issue(
    hass: HomeAssistant, issue_id: str, translation_key: str, zone_ids: set[int]
) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=translation_key,
        translation_placeholders={"zone_ids": _zone_ids_placeholder(zone_ids)},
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
    placeholders = issue.translation_placeholders or {}
    current = _parse_zone_ids_placeholder(placeholders.get("zone_ids"))
    remaining = {zone_id for zone_id in current if not drop(zone_id)}
    if remaining == current:
        return
    if not remaining:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    _create_issue(hass, issue_id, translation_key, remaining)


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
        async_clear_restored_zones_from_still_changed_issue(
            hass, config_entry_id, sorted(new_ids), service_bypass=bypass
        )
        existing = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
        if existing is not None:
            placeholders = existing.translation_placeholders or {}
            new_ids |= _parse_zone_ids_placeholder(placeholders.get("zone_ids"))
        _create_issue(hass, issue_id, translation_key, new_ids)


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
