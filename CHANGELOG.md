# Changelog

All notable changes to the Elk E27 Alarm Engine Integration. Full release notes are on the
[Releases page](https://github.com/ElkProducts/Elk-E27/releases).

## [Unreleased]

### Changed
- Areas, outputs, lights, locks and thermostats now follow the same rule as zones: an entity the panel no longer reports is disabled, never deleted on its own, and re-enabled if the panel reports it again, unless you disabled it yourself. Each kind is checked only once the panel has sent its complete list. Before then, entities of that kind are still created from the current panel data, but none are disabled or re-enabled. One Repairs issue per panel, now titled *Elk E27 entities no longer on the panel*, doesn't list the entities itself; only the confirmation screen of its fix flow lists them, and **Submit** there deletes the listed entities. The numbers by kind are also in diagnostics under `not_on_panel` and in the `WARNING` log. Loaded entities are `unavailable` while the panel link is down or the integration isn't ready. An existing entity whose zone changed to `UNDEFINED` also shows as `unavailable` after the integration reloads, because the integration doesn't load that zone. An area device can be deleted only once the panel's complete list of areas leaves it out. See [Zones no longer on the panel](README.md#zones-no-longer-on-the-panel) ([#317](https://github.com/mitchmitchell/Elk-E27/issues/317)).
- A thermostat the panel hasn't sent data for yet in the current connection, for example just after a reconnect, and a thermostat whose mode is missing or not recognized, now show `unknown` instead of `off`. An item the panel reports but leaves out of its complete list gets no entity. If you delete, from its entity settings, an entity that the integration disabled because the panel no longer reports it, that entity is removed from the *Elk E27 entities no longer on the panel* issue at once, and the issue closes when none are left.
- **Diagnostics changed for scripts:** diagnostics no longer include `zones_not_on_panel`, which in 0.8.0 was a list of zone numbers. It is replaced by `not_on_panel`, an object with a list for each of `areas`, `zones`, `outputs`, `lights`, `locks` and `thermostats` ([#335](https://github.com/mitchmitchell/Elk-E27/pull/335)). Update any scripts that read diagnostics to use `not_on_panel.zones` for the former zone list.

### Docs
- Clarified where to find the entities the panel no longer reports, documented the thermostat's `unknown` mode, and documented the fallback response of `elke27.alarm_arm_automatic` when every area is armed but the normal response can't be built.
- Clarification for 0.8.0 ([#257](https://github.com/mitchmitchell/Elk-E27/issues/257), landed in [#318](https://github.com/mitchmitchell/Elk-E27/pull/318)): `elke27.alarm_arm_automatic` and `elke27.zone_bypass` refuse the whole call when any `device_id` target names the Elk E27 panel device, even if the call includes other valid targets. This includes an older composite device ID that Home Assistant split into several devices, one of which is the panel device. Entities, area devices, Home Assistant areas, floors and labels still work as before. Two cases keep their previous behavior: a label on the panel device of an install with the 0.2.0 child-device layout can still reach those child areas, and targeting the panel device of an integration entry that isn't loaded sends nothing to that panel. In that second case, if the panel device still reaches entities for the action (zones with no panel area for `elke27.zone_bypass`, or child areas on a 0.2.0 install), the whole call fails with the integration-not-loaded error and nothing is sent; otherwise valid targets on another loaded panel in the same call still act. See [Panel device targets](README.md#panel-device-targets).
- Clarification for 0.8.0 ([#320](https://github.com/mitchmitchell/Elk-E27/pull/320)): if the panel doesn't report its model, firmware or serial number at startup or when the integration reloads, the values already in the device registry are kept.
- Clarified and corrected the README: removed and `UNDEFINED` zone entities, where a removed zone's entity can be deleted, failed discovery scans, and the `elke27.alarm_arm_automatic` response. The 0.8.0 compatibility row now records its hardware test.
- Corrected the 0.7.0 release notes, which said the case of an area already armed before the call was covered only by unit tests; it was also verified on hardware.

## [0.8.0] - 2026-12-30

### Breaking changes

- **The minimum Home Assistant version is now 2026.12** (was 2026.10.0). If you are on an older version of Home Assistant, the Marketplace or HACS won't offer this update. Update Home Assistant first, or stay on 0.7.0 ([#315](https://github.com/mitchmitchell/Elk-E27/issues/315), landed in [#319](https://github.com/mitchmitchell/Elk-E27/pull/319)).
- **`elke27.alarm_arm_automatic` and `elke27.zone_bypass` now reject the Elk E27 panel device as a target.** Automations and scripts that target the panel device fail with a validation error, and nothing is armed or bypassed. Change them before updating: for `elke27.alarm_arm_automatic`, target the alarm control panel entities (`alarm_control_panel.*`) or the area devices of the areas you want to arm, listing each one if you want to arm several areas. For `elke27.zone_bypass`, target the zone entities (`binary_sensor.*`) of the zones you want to bypass; this includes every zone with no panel area. An area device also works for `elke27.zone_bypass` and applies to the zones in that area ([#257](https://github.com/mitchmitchell/Elk-E27/issues/257)).

### Upgrade

Update in the Marketplace or HACS and restart Home Assistant. No re-link, no delete and
re-add. Entity IDs, registry IDs, areas, automations, dashboards and history are kept.
Minimum Home Assistant is now 2026.12. Edit any automation or script that targets the panel
device as described in Breaking changes.

This release uses [`elke27` 0.8.1](https://pypi.org/project/elke27/0.8.1/) (was 0.8.0),
which the Marketplace or HACS installs with the update.

- **Garage doors:** the `cover` (garage door) platform is still intentionally left out of
  this release until opening and closing a real garage door has been verified on hardware.
  See [Garage doors](README.md#garage-doors).

### Changed

- The Elk E27 panel device keeps the same device ID after the upgrade, and no duplicate device is created; if the panel doesn't report its model, firmware or serial number at startup, the values already in the device registry are kept instead of being cleared ([#320](https://github.com/mitchmitchell/Elk-E27/pull/320)).
- Thermostats use Home Assistant's own temperature conversion only. The fallback kept for Home Assistant 2026.10 is removed; thermostat readings and setpoints are unchanged ([#166](https://github.com/mitchmitchell/Elk-E27/issues/166), landed in [#319](https://github.com/mitchmitchell/Elk-E27/pull/319)).
- With [`elke27` 0.8.1](https://pypi.org/project/elke27/0.8.1/), a zone the panel no longer reports has its entity disabled and gets a Repairs issue; the integration never deletes it on its own. If the panel reports the zone again, its entity is re-enabled only if the integration disabled it, and the zone is removed from the Repairs issue, which clears once no such zones remain; a zone you disabled yourself is never changed. See [Zones no longer on the panel](README.md#zones-no-longer-on-the-panel) ([#329](https://github.com/mitchmitchell/Elk-E27/pull/329)).

### Fixed

- If the network scan fails during **Discover panels**, setup now opens manual setup instead of showing an unexpected-error screen ([#326](https://github.com/mitchmitchell/Elk-E27/pull/326)).
- With [`elke27` 0.8.1](https://pypi.org/project/elke27/0.8.1/), a panel that lists its zones in more than one block is treated as connected only once every block has arrived, so zones in a later block are always added and a partial zone list never disables zones ([#316](https://github.com/mitchmitchell/Elk-E27/issues/316)).

## [0.7.0] - 2026-12-24

### Upgrade
- **Update in the Marketplace or HACS and restart Home Assistant.** No re-link, no delete
  and re-add. Entity IDs, registry IDs, areas, automations, dashboards and history are
  kept. Minimum Home Assistant is unchanged (2026.10.0).
- Uses `elke27` 0.8.0 (was 0.7.0), which the Marketplace or HACS installs with the update.
- **Garage doors:** the `cover` (garage door) platform is still intentionally left out of
  this release until opening and closing a real garage door has been verified on hardware.
  See [Garage doors](README.md#garage-doors).

### Added
- `elke27.alarm_arm_automatic` can return optional response data listing the zones it
  bypassed, so an automation can pass them to a notification. Set a response variable on
  the action to receive it; automations that don't are unaffected. The response gives the
  requested mode, whether any zone was bypassed, the bypassed zone labels, the bypassed
  zones, and a per-area result (`armed` or `already_armed`). If any area fails, the action
  still raises an error and returns no response data. See
  [Response data](README.md#response-data-zones-bypassed-while-arming).
  ([#299](https://github.com/mitchmitchell/Elk-E27/issues/299))

### Changed
- Requires [`elke27` 0.8.0](https://github.com/mitchmitchell/elke27/releases/tag/v0.8.0)
  (was 0.7.0), which HACS installs with the update. The library's panel state refresh now
  returns as soon as the panel has answered, instead of waiting up to 5 seconds when no
  panel table changed, so setup and refreshes finish sooner. Part of
  [#249](https://github.com/mitchmitchell/Elk-E27/issues/249).

### Docs
- The `elke27.alarm_arm_automatic` push-notification example now sends a notification only
  when this call bypassed a zone, using an `if`/`then` step and a `title`, and keeps the
  generic `notify.my_phone` placeholder. The UI Automation Editor note now covers the
  **If-then** option and reminds readers that `!secret` works only in YAML. See
  [Response data](README.md#response-data-zones-bypassed-while-arming).

## [0.6.0] - 2026-12-18

### Upgrade
- **Update in the Marketplace or HACS and restart Home Assistant.** No re-link, no delete
  and re-add. Entity IDs, registry IDs, areas, automations, dashboards and history are
  kept, except for garage door covers (see Removed). Minimum Home Assistant is unchanged
  (2026.10.0).
- Uses `elke27` 0.7.0 (was 0.6.0), which the Marketplace or HACS installs with the update.
- **Garage doors:** the `cover` (garage door) platform is intentionally left out of this
  release until opening and closing a real garage door has been verified on hardware. See
  [Garage doors](README.md#garage-doors).

### Changed
- Requires [`elke27` 0.7.0](https://github.com/mitchmitchell/elke27/releases/tag/v0.7.0)
  (was 0.6.0), which HACS installs with the update. A single late keepalive reply no longer
  drops the panel link: the library now sends a second probe and disconnects only after two
  misses in a row. If the panel never answers the link while you set up or re-authenticate,
  the form now says "Unable to connect to the panel" instead of "Unable to authenticate with
  the panel". A link timeout during startup now retries setup instead of opening a
  re-authenticate flow. Part of
  [#172](https://github.com/mitchmitchell/Elk-E27/issues/172).
- The "Panel connection lost" warning now says why the link dropped. It ends with the
  reason `elke27` reports, for example `Panel connection lost: Keepalive timed out`, and
  keeps the old wording when the library gives no reason. It is still one warning per drop
  ([#177](https://github.com/mitchmitchell/Elk-E27/issues/177)).

### Fixed
- `elke27.alarm_arm_automatic` no longer leaves a Repairs issue that never clears after a
  wrong code or a refusal that changed nothing. A Repairs issue now opens only while zones
  the call bypassed may still be bypassed; the error and the
  `elke27_arm_automatic_failed` event are unchanged on every failure. Issues that 0.5.1
  already left behind with no zones listed clear after the upgrade
  ([#231](https://github.com/mitchmitchell/Elk-E27/issues/231)).
- Diagnostics downloaded during a panel link drop now say when the drop began: the new
  `link_down_since` field gives its start time (UTC), or `null` while the link is up.
  `client_ready` is unchanged
  ([#258](https://github.com/mitchmitchell/Elk-E27/issues/258)).
- Setting up with several discovered panels: **Rescan for panels** no longer asks for the
  access code and passphrase. The select shows only the panel list, and the credentials
  form ("Link credentials") appears after you pick a panel. A panel that already has an
  entry stops the setup before the credentials form. A failed manual link now keeps the
  host you typed along with the access code (never the passphrase)
  ([#261](https://github.com/mitchmitchell/Elk-E27/issues/261)).
- Zone Definitions are now read once and treated the same everywhere: a definition with
  extra spaces or different capitalisation (for example `" fire "`) now gets its icon as
  well as its device class, and an `UNDEFINED` zone is skipped whatever its spelling.
  If your panel really reports such a spelling for an `UNDEFINED` zone, that zone's
  existing entity becomes unavailable until you delete it. The `definition` attribute
  still shows the panel's text unchanged
  ([#260](https://github.com/mitchmitchell/Elk-E27/issues/260)).

### Removed
- Garage door covers: the `cover` platform is left out of this release until opening and
  closing a real garage door has been verified on hardware. No garage door cover entities
  are created. If you upgraded from 0.2.1 through 0.5.3, existing garage door cover
  entities are no longer provided and show as unavailable; remove them if you no
  longer want them. See [Garage doors](README.md#garage-doors).
- Diagnostics field `last_update_success`; use `client_ready` and the new
  `link_down_since`. Update scripts that parse diagnostics
  ([#258](https://github.com/mitchmitchell/Elk-E27/issues/258)).

### Docs
- `elke27.zone_bypass` has no per-Home Assistant-user limit; the alarm user code is the
  access control, as with Home Assistant's built-in alarm panels. The `!secret` note now
  says to keep the code in a package or a separately included automation file, not the
  UI-managed `automations.yaml`
  ([#220](https://github.com/mitchmitchell/Elk-E27/issues/220)).

## [0.5.3] - 2026-12-06

### Upgrade
- **Update in the Marketplace or HACS and restart Home Assistant.** No re-link, no delete
  and re-add. Entity IDs, registry IDs, areas, automations, dashboards and history are
  kept. Minimum Home Assistant is unchanged (2026.10.0).
- Still uses `elke27` 0.6.0 (unchanged from 0.5.0).
- **Garage doors:** still not tested on real hardware. See
  [Garage doors](README.md#garage-doors).

### Fixed
- If you set a zone's "Show as" type in its entity settings, such as Door, Window or
  Garage door, the zone now shows Home Assistant's own icon for that type, and the icon
  changes when the zone opens or closes. To set it, go to **Settings → Devices & services →
  Entities**, open the zone, select the gear icon, and pick a type under **Show as**.
  Before, the integration's icon always won, so the icon didn't match your choice. Zones
  without a "Show as" type, including Fire, Water and Panic zones, keep their own icons. If
  you picked your own icon for the zone, that icon still wins. Clear it in the same
  settings dialog to get the open/closed icon
  ([#235](https://github.com/mitchmitchell/Elk-E27/pull/235)).

## [0.5.2] - 2026-12-05

### Upgrade
- **Update in the Marketplace or HACS and restart Home Assistant.** No re-link, no delete
  and re-add. Entity IDs, registry IDs, areas, automations, dashboards and history are
  kept. Minimum Home Assistant is unchanged (2026.10.0).
- Still uses `elke27` 0.6.0 (unchanged from 0.5.0). Docs only; no behavior change.
- **Garage doors:** still not tested on real hardware. See
  [Garage doors](README.md#garage-doors).

### Docs
- Links now point at the renamed repositories:
  [ElkProducts/Elk-E27](https://github.com/ElkProducts/Elk-E27) for issues and
  documentation, and [mitchmitchell/Elk-E27](https://github.com/mitchmitchell/Elk-E27) for
  development ([#232](https://github.com/mitchmitchell/Elk-E27/pull/232)).
- Removed the README section and FAQ entry about a possible built-in version of this
  integration, and reworded the related lines in the README and contributing guide
  ([#233](https://github.com/mitchmitchell/Elk-E27/pull/233)).

## [0.5.1] - 2026-12-04

### Upgrade
- **Update in the Marketplace or HACS and restart Home Assistant.** No re-link, no delete
  and re-add. Entity IDs, registry IDs, areas, automations, dashboards and history are
  kept. Minimum Home Assistant is unchanged (2026.10.0).
- Still uses `elke27` 0.6.0 (unchanged from 0.5.0).
- **Garage doors:** added in 0.2.1 but not yet tested on hardware; see
  [Garage doors](README.md#garage-doors). Garage hardware testing remains waived (not a
  pass).

### Fixed
- When a multi-zone bypass write fails, including a timeout after the panel already applied
  the change, the integration rolls back the acknowledged and unknown-outcome zones and
  reports the result. Previously a timeout after apply left that zone changed, with no
  rollback and no Repairs issue. On every exit, those zones are written back, their status
  is read, and a persistent Repairs issue is raised for zones that are still changed or
  unconfirmed. The error lists which zones were restored, still changed, or unconfirmed,
  except after a refusal or a missing PIN; those zones are on the Repairs issue. The
  panel's current status wins over a write acknowledgement. If you cancel the action,
  rollback still runs. The same unknown-outcome case is also fixed for Arm automatic
  ([#222](https://github.com/mitchmitchell/Elk-E27/pull/222),
  [#216](https://github.com/mitchmitchell/Elk-E27/issues/216),
  [#217](https://github.com/mitchmitchell/Elk-E27/issues/217)).

### Changed
- Zone messages now use the zone's name with its number in parentheses, or just the number
  when the zone has no name. Wording is singular or plural to match the number of zones.
  Confusing "un-bypassed" phrasing is gone. If a zone isn't on the panel, the message names
  the zone instead of the entity ID. Automatic arming failures, including the rollback
  summary, are now shown as translated Repairs issues instead of persistent notifications.
  An issue clears when leftover bypasses are reported as no longer bypassed (including one
  at a time) or when the area is later armed as requested, and is removed if you delete the
  integration entry. A cancelled call that left no leftover bypasses does not raise an
  issue ([#215](https://github.com/mitchmitchell/Elk-E27/issues/215)).
- README now shows the brand logo and Marketplace install steps (Home Assistant 2026.11),
  including the comments that leave those steps out of the Marketplace listing page.
  Marketplace install uses **Add from link** and **Install**, with no restart on a
  first install; updates and uninstalls still need a restart. Upgrade and removal
  sections cover both the Marketplace and HACS.
- Bugs and feature requests now go to the official
  [ElkProducts/Elk-E27](https://github.com/ElkProducts/Elk-E27/issues)
  issue tracker. The integration documentation link points at the same repository.
  Development work and pull requests stay on
  [mitchmitchell/Elk-E27](https://github.com/mitchmitchell/Elk-E27).

## [0.5.0] - 2026-12-03

### Upgrade
- **Update in HACS and restart Home Assistant.** No re-link, no delete and re-add. Entity
  IDs, registry IDs, areas, automations, dashboards and history are kept. Minimum Home
  Assistant is unchanged (2026.10.0).
- Still uses `elke27` 0.6.0 (unchanged from 0.4.0).
- **Garage doors:** added in 0.2.1 but not yet tested on hardware; see
  [Garage doors](README.md#garage-doors). Garage hardware testing remains waived (not a
  pass).

### Added
- The integration now ships its own icon and logo
  ([#213](https://github.com/mitchmitchell/Elk-E27/pull/213)).
- After a refused zone bypass (a rejected or missing code, or a condition such as the zone
  not being ready or not bypassable), Home Assistant raises a Repairs issue for any zone
  that could not be restored; the action error does not list those zones, so check
  Repairs. This replaces the old persistent notification. A timeout, unacknowledged write
  or other panel error is reported in the error only
  ([#187](https://github.com/mitchmitchell/Elk-E27/pull/187)).

### Changed
- When the panel may or may not have received an arm command (away, stay or night), the
  error now reads "Arming may or may not have reached the panel. Check the area on the keypad
  before trying again." Before, away and stay showed a generic panel error, and night had
  its own message ([#174](https://github.com/mitchmitchell/Elk-E27/issues/174),
  [#176](https://github.com/mitchmitchell/Elk-E27/pull/176)).

### Fixed
- Bypassing several zones at once now checks each target first (entity, zone and code
  format only). If a later command fails, it rolls back the changes it confirmed, and any
  zone it could not restore is normally listed in the error. After a refused command,
  unrestored zones are listed on the Repairs issue, not in the error. A zone whose write
  timed out after the panel applied it is not rolled back or listed, and an unexpected
  error while rolling back can stop the loop without listing zones; those cases are
  fixed in [0.5.1]
  ([#222](https://github.com/mitchmitchell/Elk-E27/pull/222),
  [#216](https://github.com/mitchmitchell/Elk-E27/issues/216),
  [#217](https://github.com/mitchmitchell/Elk-E27/issues/217),
  [#180](https://github.com/mitchmitchell/Elk-E27/pull/180),
  [#186](https://github.com/mitchmitchell/Elk-E27/pull/186)).
- A zone listed on the still-bypassed or still-unbypassed Repairs issue is removed from the
  opposite issue, so a zone is never listed on both
  ([#190](https://github.com/mitchmitchell/Elk-E27/issues/190),
  [#207](https://github.com/mitchmitchell/Elk-E27/pull/207)).

## [0.4.0] - 2026-11-17

### Upgrade
- **Update in HACS and restart Home Assistant.** No re-link, no delete and re-add. Entity
  IDs, registry IDs, areas, automations, dashboards and history are kept. Minimum Home
  Assistant is unchanged (2026.10.0).
- Requires `elke27` 0.6.0, which HACS installs with the update.
- **Arm night is the panel's Stay Instant mode.** An area armed in Stay Instant (from Home
  Assistant, a keypad or the Elk app) now shows `armed_night` instead of `armed_home`. Stay
  still shows `armed_home`. Update automations or dashboards that treated Stay Instant as
  `armed_home`.
- **Arm night needs panel application firmware 0.0.5.37 or later.** On older firmware, or
  when the version is unknown, Arm night is not shown. If it is attempted anyway, the error
  depends on the case:
  - Firmware older than 0.0.5.37: "Arm night needs panel application firmware 0.0.5.37 or
    later."
  - Firmware version unknown: "Arm night isn't available because the panel application
    firmware version is unknown."
  - Stay Instant off for the area: "Arm night needs Stay Instant enabled for this area in
    panel settings."
- **Garage doors:** added in 0.2.1 but not yet tested on hardware; see
  [Garage doors](README.md#garage-doors). Garage hardware testing remains waived (not a
  pass).

### Added
- **Arm night** (*Stay Instant*) on the alarm control panel when the panel reports night arm
  support for the area ([#169](https://github.com/mitchmitchell/Elk-E27/issues/169)).
- Entry delay now reports `pending` on the alarm control panel (simulator-only; not verified
  on hardware).

### Changed
- Requires [`elke27` 0.6.0](https://github.com/mitchmitchell/elke27/releases/tag/v0.6.0)
  (was 0.5.1) ([#171](https://github.com/mitchmitchell/Elk-E27/pull/171)).

## [0.3.2] - 2026-11-13

### Upgrade
- **Update in HACS and restart Home Assistant.** No re-link, no delete and re-add. Entity
  IDs, registry IDs, areas, automations, dashboards and history are kept. Minimum Home
  Assistant is unchanged (2026.10.0).
- Requires `elke27` 0.5.1, which HACS installs with the update.
- **Garage doors:** added in 0.2.1 but not yet tested on hardware; see
  [Garage doors](README.md#garage-doors). Garage hardware testing remains waived (not a
  pass).

### Added
- Translated exception messages for panel commands and services (`exceptions` in
  `strings.json`) ([#118](https://github.com/mitchmitchell/Elk-E27/pull/118)).

### Changed
- Install instructions, the HACS button, the FAQ and release links now point at the official
  ElkProducts/Elk-E27 repository; issues stay on the development repository
  ([#167](https://github.com/mitchmitchell/Elk-E27/pull/167)).
- Uses [`elke27` 0.5.1](https://github.com/mitchmitchell/elke27/releases/tag/v0.5.1) (was
  0.5.0) ([#168](https://github.com/mitchmitchell/Elk-E27/pull/168)).

### Fixed
- Thermostat climate entities use Home Assistant's native temperature attributes
  (`native_temperature_unit`, `native_current_temperature`, and native setpoints) so
  import is clean on Home Assistant 2026.11 and later (deprecated API removal 2027.11).
  A Home Assistant 2026.10 compatibility shim remains until minimum and test pins move
  to 2026.11 ([#165](https://github.com/mitchmitchell/Elk-E27/pull/165),
  [#166](https://github.com/mitchmitchell/Elk-E27/issues/166)).
- Diagnostics no longer call `importlib.metadata` on the Home Assistant event loop
  ([#163](https://github.com/mitchmitchell/Elk-E27/pull/163),
  [#162](https://github.com/mitchmitchell/Elk-E27/issues/162)).

## [0.3.1] - 2026-11-12

### Upgrade
- **Update in HACS and restart Home Assistant.** No re-link, no delete and re-add. Entity
  IDs, registry IDs, areas, automations, dashboards and history are kept. Minimum Home
  Assistant is unchanged (2026.10.0).
- Requires `elke27` 0.5.0, which HACS installs with the update.
- **Garage doors:** added in 0.2.1 but not yet tested on hardware; see
  [Garage doors](README.md#garage-doors). For this release the garage hardware test was
  waived (not a pass).

### Changed
- Uses [`elke27` 0.5.0](https://github.com/mitchmitchell/elke27/releases/tag/v0.5.0) (was
  0.4.0) ([#157](https://github.com/mitchmitchell/Elk-E27/pull/157)).
- Downloaded diagnostics redact more sensitive fields. DEBUG logs no longer show
  identity values or session wire-log bytes.
- If you set debug logging on a library sub-logger by name (for example
  `elke27_lib.session`), use the new module names (`elke27_lib.session_thread`, and so
  on). `elke27_lib: debug` still covers all library loggers.

### Fixed
- Session close no longer blocks the library event loop, and a stale close cannot clear
  a newer connection after reconnect.

### Development
- Lint now runs a vendored loopcheck on `custom_components/elke27`
  ([#153](https://github.com/mitchmitchell/Elk-E27/pull/153)). The lint steps are
  documented in CONTRIBUTING
  ([#155](https://github.com/mitchmitchell/Elk-E27/pull/155)).
- Product `# noqa` comments now include a reason
  ([#153](https://github.com/mitchmitchell/Elk-E27/pull/153)).
- Development tools: ruff 0.17.4, mypy ≥2.4.1, pip ≥26.3
  ([#141](https://github.com/mitchmitchell/Elk-E27/pull/141),
  [#143](https://github.com/mitchmitchell/Elk-E27/pull/143),
  [#152](https://github.com/mitchmitchell/Elk-E27/pull/152),
  [#156](https://github.com/mitchmitchell/Elk-E27/pull/156)).

## [0.3.0] - 2026-11-04

### Upgrade
- **Update in HACS and restart Home Assistant.** No re-link, no delete and re-add. Entity
  IDs, registry IDs, areas, automations, dashboards and history are kept. Minimum Home
  Assistant is unchanged (2026.10.0).
- Requires `elke27` 0.4.0, which HACS installs with the update.
- **Check automations that test for `disarmed`.** An area can now show `unknown` (the panel
  didn't report an arm mode) or `armed_vacation` (armed in Vacation mode at the panel) where
  0.2.1 showed `disarmed`. See [Alarm control panel (areas)](README.md#alarm-control-panel-areas).

### Changed
- Uses [`elke27` 0.4.0](https://github.com/mitchmitchell/elke27/releases/tag/v0.4.0) (was 0.3.15). Arm mode `None` shows as Home Assistant `unknown` rather than `disarmed`; `ARMED_VACATION` maps to `armed_vacation` ([#145](https://github.com/mitchmitchell/Elk-E27/issues/145), [#146](https://github.com/mitchmitchell/Elk-E27/pull/146)).
- The relink dialog now uses the same verb as the button that opens it: "Reconfigure panel"
  instead of "Relink panel", and the related messages say "Select Reconfigure" ([#134](https://github.com/mitchmitchell/Elk-E27/issues/134)).

### Fixed
- Failed link or relink logs one WARNING with a clear reason (for example credentials
  rejected, timed out, or connection error) without host, port, access code, or passphrase;
  the re-shown form keeps the access code for retry ([#139](https://github.com/mitchmitchell/Elk-E27/pull/139)).

### Development
- Test against Home Assistant 2026.10.4 (pytest-homeassistant-custom-component 0.13.375).

## [0.2.1] - 2026-10-30

### Upgrade
- **Upgrade in place, one re-link, from any 0.1.x.** No delete and re-add. After updating,
  enter the access code and passphrase once on the Relink panel card. Entity IDs, registry
  IDs, icons, areas, labels, disabled/hidden state, automations, dashboards and history are
  kept. Config entry VERSION is now 2, so 0.1.x refuses to load an upgraded entry (restore a
  backup to go back).
- The migration runs in two steps: version 1 to 2 offline (plan only, no panel contact), then
  after the re-link and before any entity loads it rewrites unique IDs to the 0.2.x form
  (`<key>:<N>`, panel sensors `<key>:panel_name` / `<key>:panel_ready`) and moves the panel
  device identifier, keeping the device, its area and labels. All or nothing: a conflict
  writes nothing, raises the "Elk E27 upgrade blocked" Repairs issue and keeps the entry
  waiting. Older duplicate entities raise a "Duplicate Elk E27 entities" Repairs issue and
  are left for you to delete.
- Alarm panels and zones that inherited the panel device's area keep it (pinned on the
  entity) when they move to the per-area devices.
- A 0.2.0 install that was deleted and re-added is unchanged (version bump only).
- Entries whose unique ID came from the old client serial are cleared so the re-link can
  match the panel by host and identity, then get the panel MAC as the unique ID.
- Diagnostics: new `legacy_registry_migration` field (state, plan, with the old unique ID
  bases redacted).
- `scripts/restore_entity_names.py`: optional, renames entities back to saved names. Dry run
  by default; `--apply --map` writes and saves an undo map, `--undo` reverses it.
- The 0.2.0 "delete and re-add" advice is replaced by the above. Displayed names follow the
  0.2.x area-style names; entity IDs do not change.

### Added
- **Garage doors (#68):** each garage door set up on the panel appears as a garage door
  cover on the panel device, named from the panel or "Garage door <number>". Open, close and
  open/closed state only (no stop, position or opening/closing states). Each command is sent
  once and never retried; if the outcome is unknown the integration reads the door's status
  once and asks you to check the door. A panel refusal says the configured user may lack
  automation authority. Link or sign-in errors on a garage command start the re-link flow.
  See [Garage doors](README.md#garage-doors).

### Changed
- **Minimum Home Assistant is now 2026.10.0** (was 2026.1.0). HACS won't offer this
  release on older Home Assistant; update Home Assistant first or stay on 0.2.0.
- **Uses `elke27` 0.3.15.**
- **Area devices:** new installs link area devices to the panel device by device ID, so
  entity IDs follow the documented form (`alarm_control_panel.<area>`,
  `binary_sensor.<area>_<zone>`). Upgrading from 0.2.0 on Home Assistant 2026.10 keeps
  your existing area devices, device IDs and entity IDs as they are; on those installs
  area entity IDs keep the panel name prefix 0.2.0 gave them (for example
  `alarm_control_panel.<panel>_<area>`).
- Setup forms and service checks use Home Assistant's current validation library, so
  invalid input shows the usual form error.
- Development: CI, lint and type checks run on Python 3.14 against Home Assistant 2026.10.2.
- Zone sensors take their device class only from the panel's Zone Definition: `BURG INTERIOR`
  is motion, perimeter and entry/exit are opening, `FIRE` smoke, `CARBON MONOXIDE` carbon
  monoxide, `WATER` moisture, everything else generic. Zones the panel typed as Door/Window
  now show as opening; undefined or unlisted zones change from opening to generic. "Show as"
  overrides are kept across reloads and upgrades. (#110, supersedes #102; fixes #101)
- Entities go unavailable as soon as the panel connection drops, not on the next update.
  (#98, fixes #97)
- "Panel connection lost" is logged once per drop at WARNING (was INFO). (#83, fixes #80)
- Reconnect backoff is capped at 60 s (about 72 s with jitter), down from 5 minutes. (#82, fixes #79)
- Lights: full brightness is sent as level 99 (the panel reports 100). A plain turn-on restores
  the last level, and the reported level is scaled correctly. (#92, #100; fixes #91, #99)

### Fixed
- **Empty panel discovery opens manual host setup.** When discovery finds no panels, setup
  continues on the manual IP/host form (with the existing “no panels found” message) instead
  of staying on Discover with access code and passphrase fields and no panel to link.
- **Arming an area that is not ready now shows a clear message.** When the panel refused
   an arm or bypass because the area was not ready (a zone open), was in alarm, was
   already armed, or the zone can not be bypassed, Home Assistant returned a server error
   and logged an ERROR. It now shows a plain message saying why and logs nothing at ERROR
   level. Bypasses made by the same call are undone, except when the area turned out to be
   armed already, where they are kept as before. A duress code is treated as a rejected
   code.
- No brief false "off" after turning on or dimming a light; the immediate re-read is gone.
  (#93, fixes #89)
- An all-zero user code is a validation error, not a server error. (#94, fixes #90)
- A code the panel rejects (not authorized) is a user error (`code_rejected`) on arm, disarm,
  bypass and auto-arm. The code is never shown or logged. (#108, fixes #109)
- Every other way the panel rejects a code (including an invalid user code) is also a user
  error on disarm, arm, custom bypass and its rollback, automatic arm and zone bypass: the
  same "The panel rejected the code" message, event and notification, nothing at ERROR
  level. (#114)
- Upgrade Repairs issues for unreadable upgrade notes, leftover
  entities/devices/items, interrupted or failed saves, and duplicates (with guided
  delete-and-retry). Strict reads of the upgrade record: setup fails cleanly on a damaged one.
  Old identifiers are kept out of logs.

### Docs
- README accuracy fixes. (#95)

### Internal
- Integration ID read directly; typed library calls instead of getattr. (#88, #103)

## [0.2.0] - 2026-10-16

### Breaking
1. **No in-place upgrade from 0.1.x in 0.2.0; go straight to 0.2.1**, which upgrades in
   place with one re-link (see above). Each install gets its own client ID, a random
   12-digit number sent to the panel, and the device layout changed. 0.2.0 itself leaves a
   0.1.x entry failing setup with
   "This entry was created before the client ID existed, or its client ID is invalid."
   Don't delete it; update to 0.2.1.
2. **Entity IDs and names change.** Unique IDs have a new format, and each area the panel
   reports gets a device named after it; its alarm panel is named after the area and its
   zones sit under it. Zones with no area and panel-wide entities stay on the panel device.
   After the re-add, Home Assistant creates new entity IDs from the new names, for example
   `alarm_control_panel.<panel>_<area>` → `alarm_control_panel.<area>` and
   `binary_sensor.<panel>_<zone>` → `binary_sensor.<area>_<zone>`. Identical names get `_2`
   IDs. Update automations, dashboards and scripts. Zone names are used as the panel reports
   them, so "Garage Garage door" can appear.
3. **New client ID per install:** the panel's Network Devices list shows a new 12-digit
   entry. <!-- PENDING MITCH: tell users to remove the old 0.1.x entry -->
4. **Diagnostics changed:** new connection, reconnect, out-of-date-status, version and area
   device fields; `integration_serial` removed. Host, panel MAC, unique ID and client ID are
   redacted; link keys are never included.
5. **Setup errors** are reported through Home Assistant's first refresh: the same retry or
   re-link outcome, different log text. Reconnect log lines move from logger `elke27.hub`
   to `elke27.coordinator`; update log filters.
6. **Availability:** on connection loss all entities go unavailable together and recover
   together on reconnect.
7. **Out-of-date status** is shown in diagnostics only; status out of date for more than
   60 s while connected is read again once automatically (never a command).
8. **Internal:** `custom_components.elke27.hub` is removed; scripts or tests importing it break.
9. **Requires elke27 0.3.14** (was 0.3.13).

### Added
- Diagnostics: `client_present`, `client_ready`, `last_update_success`, `reconnect_attempts`,
  `repairs_issue_active`, `reauth_requested`, `snapshot_stale`, `stale_area_ids`,
  `stale_zone_ids`, `fallback_refresh_count`, `last_fallback_at`, `stale_auto_refresh_count`
  (soak counter), `elke27_version`, `integration_version`,
  `area_device_count`.
- Area devices the panel no longer reports can be deleted from the device page; setup doesn't remove them.

### Changed
- Unique IDs change from `<key>:<type>:<N>` to `<key>:<N>` on every platform; panel sensors become `<key>:panel_name` and `<key>:panel_ready`. Area device identifiers stay `<key>:area:<N>`. Entity IDs change after the re-add.
- Diagnostics redact host, panel MAC, unique ID and client ID.
- After arm, disarm or bypass the integration uses the library's refreshed status and reads once more only if that failed; each command is sent once.
- Reconnect handling moved into its own component; backoff, Repairs and re-link behave as in 0.1.x. A Repairs issue appears only after 3 consecutive non-network failures; a plain network outage raises none.

### Removed
- Diagnostics field `integration_serial`. `custom_components.elke27.hub`.

## [0.1.9] - 2026-10-15

### Changed
- Requires [elke27 0.3.13](https://pypi.org/project/elke27/0.3.13/), same as 0.1.8.1 (#50).
- The integration always starts from an empty panel snapshot, never `None` (#50).
- A zone with no reported open/closed state shows unknown with the default icon (#50).
- The panel name sensor falls back to the entry title (#50).
- A link-key decryption failure during setup shows invalid authentication (#50).
- Strict mypy runs in CI. Unused snapshot helpers were removed; link-check probing still
  uses `request_link_check` when the client supports it (#50).

### Removed
- Diagnostics field `snapshot_available` (a snapshot is always present). Update scripts that
  parse diagnostics (#50).

### Breaking
- No config, identity or entity ID changes compared with 0.1.8.1 (checked at #50 ef6ad2f).
  Upgrading from 0.1.8 or 0.1.8.1: update and restart, no re-add. Upgrading from 0.1.7?
  Follow the 0.1.8 delete-and-re-add steps.

## [0.1.8.1] - 2026-10-13

### Added
- Panel identity from the discovery MAC: the MAC is stored on the entry and used as its unique ID; 0.1.8 entries are filled in place on connect with no re-add, except that entries keyed by a real panel serial keep that unique ID, so an address change for them still means delete and re-add (#60).
- Repairs issue "Different panel at this address" when the panel's MAC doesn't match the stored one (#60).
- Diagnostics include `panel_mac`, `panel_mac_filled` and the entry unique ID (#60).

### Changed
- Requires [elke27 0.3.13](https://pypi.org/project/elke27/0.3.13/) (#60).
- README address-change steps match the shipped identity behaviour (#59).

See [release notes](docs/release-notes/v0.1.8.1.md).

## [0.1.8] - 2026-10-13

0.1.8 bundles **#48** (merged `2e589767`), **#53** (reconnect policy, merged `bac4c1ac`), and **#54**
(exit-delay / `elke27` 0.3.12, merged `e0dbdc11`). **Batch C (#50)** is planned for **0.1.9**.

### Fixed
- No duplicate arm when two `elke27.alarm_arm_automatic` calls for the same area overlap:
  only a call queued behind another call on that area polls for armed or exit-delay arming.
  There is no remembered-arm marker; a call made after the first has finished does one live
  status read (#49, fixes #43).
- Alarm control panel shows **ARMING** during the exit delay; automatic arm skips on a fresh
  status read when the area is fully armed or exit-delay arming (#54).

### Changed
- Requires [elke27 0.3.12](https://pypi.org/project/elke27/0.3.12/) ([release notes](https://github.com/mitchmitchell/elke27/releases/tag/v0.3.12)) (#54).
- Setup: bad credentials or an invalid link show a re-link prompt. Temporary errors retry
  setup (#48).
- A re-link prompt starts when the link is rejected while reconnecting, refreshing or running
  a command (#48).
- The re-link flow uses the standard `reauth_confirm` step and refuses a different panel
  (matched by MAC or panel hardware serial) (#48).
- New entries store the panel MAC in Home Assistant's standard format when reported (#48).
- Non-numeric codes are rejected with a validation error (#48).
- Refreshes are serialized and deduped; error handling is narrowed (#48).
- After disconnect, reconnect retries transport, protocol and unknown errors with exponential
  backoff and jitter (about 300 s cap before jitter). Auth refusals start re-link once instead
  of retrying (#53). Non-transport failures log WARNING once per streak (until the next
  successful connect), then DEBUG; transport at DEBUG (#53).

### Breaking
- **All 0.1.7 users must delete the integration entry and add it again when upgrading** (no
  migration). Expect entity IDs to change, so automations, scripts and dashboards may need
  updating. Steps: note the entity IDs you use, delete the entry, upgrade in HACS and restart,
  add the integration, then rename the new entities or update references (#48).
- Entity unique IDs and device identifiers: panel MAC (standard format), else panel hardware
  serial, else config entry ID (#48). In 0.1.7, device identifiers were always
  `<manufacturer number>-<integration serial>` (config entry ID fallback), never MAC-first;
  entity unique IDs used MAC, then integration serial, then the config entry unique ID (#48).
- Config entry unique ID: was the MAC as reported or the integration serial. Now the MAC in
  standard format, else the panel hardware serial, else unset (#48).
- Duplicate detection: by unique ID when the panel reports a MAC or serial (host and port are
  then updated in place); otherwise by host:port only. Without a MAC or serial, an IP change
  counts as a new panel: re-link can't change the address (stored host and port), so delete
  and re-add at the new address (#48).
- Upgrading from 0.1.7 requires delete and re-add; re-linking or keeping a 0.1.7 entry is not supported (#48).
- Rolling back to 0.1.7 also requires delete and re-add after redownloading in HACS.
- `elke27.alarm_arm_automatic` and `elke27.zone_bypass` reject a non-numeric `code`. Use
  digits only (#48).
- Re-link step id changed from `relink` to `reauth_confirm`. Reopen any re-link prompt that
  was open during the upgrade (#48).
- Auth or link failures at setup now give a setup error plus a re-link prompt (#48).
- Rejected link keys or credentials during **automatic reconnect** stop retrying and start
  re-link once (#53).
- After **three non-transport** reconnect failures **since the last successful connect**
  (transport failures in between do not reset the count), Repairs shows **`reconnect_failed`**
  for the entry (cleared on connect, unload, or entry removal); entities stay unavailable
  while disconnected (#53).

## [0.1.7]
See the [v0.1.7 release](https://github.com/mitchmitchell/Elk-E27/releases/tag/v0.1.7).

## [0.1.6]
See the [v0.1.6 release](https://github.com/mitchmitchell/Elk-E27/releases/tag/v0.1.6).
