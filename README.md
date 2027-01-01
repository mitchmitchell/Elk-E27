<picture>
  <source media="(prefers-color-scheme: dark)" srcset="custom_components/elke27/brand/dark_logo.png 1x, custom_components/elke27/brand/dark_logo@2x.png 2x">
  <img src="custom_components/elke27/brand/logo.png" srcset="custom_components/elke27/brand/logo.png 1x, custom_components/elke27/brand/logo@2x.png 2x" alt="Elk E27 Alarm Engine Integration" width="256">
</picture>

# Elk E27 Alarm Engine Integration for Home Assistant

[![GitHub release](https://img.shields.io/github/v/release/ElkProducts/Elk-E27)](https://github.com/ElkProducts/Elk-E27/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

The **Elk E27 Alarm Engine Integration** is a Home Assistant custom integration for the **Elk Products E27 Alarm Engine**. It connects
directly to the panel on your local network, with no cloud service involved, and keeps Home
Assistant updated as the panel reports changes. Each area becomes an alarm control panel you
can arm and disarm. Each zone becomes a binary sensor. Panel-controlled lights, locks,
thermostats and outputs become light, lock, climate and switch entities. All communication goes
through the [`elke27`](https://github.com/mitchmitchell/elke27) Python library
([PyPI](https://pypi.org/project/elke27/)).

> **Official repository:** [ElkProducts/Elk-E27](https://github.com/ElkProducts/Elk-E27).
> Add only that repository in the Marketplace, not the development repository
> ([mitchmitchell/Elk-E27](https://github.com/mitchmitchell/Elk-E27)) as well.

## Quick start

<!-- ha-marketplace:exclude-start -->
Install the integration from the built-in Marketplace (**Settings → Marketplace**).
Details under [Installation](#installation).
<!-- ha-marketplace:exclude-end -->

1. Get the panel's **access code** and **passphrase** from your installer. These link Home
   Assistant to the panel. They are not your alarm code.
2. Go to **Settings → Devices & services → Add integration → Elk E27 Alarm Engine Integration**, choose
   **Discover panels** (or **Manual setup**), and enter the access code and passphrase.
3. Add an **Alarm panel** card for an area and arm or disarm it with your numeric alarm user
   code.

---

## Contents

- [Quick start](#quick-start)
- [Features](#features)
- [Requirements](#requirements)
<!-- ha-marketplace:exclude-start -->
- [Installation](#installation)
<!-- ha-marketplace:exclude-end -->
- [Configuration](#configuration)
- [Actions](#actions)
- [Examples](#examples)
- [How it works](#how-it-works)
- [Known limitations](#known-limitations)
- [Known issues](#known-issues)
- [Retries and errors](#retries-and-errors)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)
- [Glossary](#glossary)
- [Upgrading](#upgrading)
- [Removal](#removal)
- [Releases and changelog](#releases-and-changelog)
- [Support and contributing](#support-and-contributing)
- [License](#license)

---

## Features

The integration creates a **panel device**, showing the panel's name, model, firmware
version, serial number and MAC address, and (since 0.2.0) one **area device** per area, linked
to the panel device. If the panel doesn't report its model, firmware version or serial number
at startup or when the integration reloads, the panel device keeps the values already stored
in Home Assistant. Each area's alarm control panel and its zones belong to that area's
device. Zones with no area and panel-wide entities (outputs, lights, locks, thermostats, panel
status) belong to the panel device. Entities are named after the names programmed into the
panel. If an item has no name, a fallback such as `Area 1` or `Zone 12` is used.

| Platform | One entity per | What you can do |
|---|---|---|
| Alarm control panel | Area | Arm away, arm home, arm custom bypass and disarm, all with a numeric user code |
| Binary sensor | Zone (zones defined as `UNDEFINED` at setup are skipped) | See whether the zone is open/violated, bypassed or in trouble; bypass it with [`elke27.zone_bypass`](#elke27zone_bypass) |
| Light | Panel light | Turn on/off and set brightness |
| Lock | Panel lock | Lock and unlock |
| Climate | Thermostat | Set HVAC mode, fan mode and heat/cool setpoints; see current temperature and humidity |
| Switch | Output | Turn the output on/off |
| Sensor (diagnostic) | Panel (2 sensors) | Panel name, and panel connection state (`connected` / `disconnected`) |

### Alarm control panel (areas)

- **Arm away**, **arm home** (the panel's *Stay* mode) and **disarm**. Each one needs your
  numeric alarm user code, which is entered in the Home Assistant keypad.
- **Arm night** is offered from Home Assistant and sends the panel's *Stay Instant* mode when
  night arm is supported for that area. That requires application firmware **0.0.5.37** or
  later. An area armed in Stay Instant shows `armed_night`. Arm vacation is still not offered
  from Home Assistant; if the area is armed in Vacation from a keypad or the Elk app, it shows
  `armed_vacation`. If application firmware is older than **0.0.5.37**, or the version is
  unknown, Arm night is not shown. If firmware is new enough but Stay Instant is off for the
  area, Arm night is shown and the command fails with an error asking you to enable Stay
  Instant in panel settings.
- **Arm away may end up as armed home.** If no entry/exit zone opens before the exit delay
  ends, the panel's *auto-stay* switches the area to Stay and it shows `armed_home`. This is
  panel behavior. Check for both `armed_away` and `armed_home` in automations.
- **Arm custom bypass** bypasses only the zones *in this area* that are open (faulted) and not
  already bypassed, using the code you enter, then arms the area in **away** mode.
  - If the panel doesn't acknowledge a bypass, the area is **not** armed and an error is shown.
  - Like arm away, the area may then end up `armed_home` through auto-stay.
- **Disarming an armed area clears all zone bypasses** (panel behavior). Disarming an area that
  is already disarmed does not.
- When the panel rejects a request, the error shows the reason and the panel error code, for
  example *invalid parameter (check the user code) (error 11004)*. See
  [Panel error messages](#panel-error-messages). The reason and code are also logged as a
  warning.
- States reported: `disarmed`, `arming` (during the exit delay), `pending` (during entry
  delay; simulator-proven only, not verified on hardware), `armed_home`, `armed_away`,
  `armed_night`, `armed_vacation`, `triggered` (alarm active) and `unknown`.
- `unknown` means the panel didn't report the area's arm mode, so Home Assistant can't tell
  whether it is armed. It is never shown as `disarmed`. Check the keypad for the real state.
  Before 0.3.0 this case showed `disarmed`; automations that test for `disarmed` should
  allow for `unknown` and `armed_vacation`.
- Extra attributes:

  | Attribute | Meaning |
  |---|---|
  | `ready` | `true` when the area is ready to arm |
  | `ready_status` | The panel's ready status: `RDY_AWAY`, `RDY_STAY` or `RDY_NOT` |
  | `faulted_zone_ids` | IDs of zones in this area that are open and not bypassed |
  | `faulted_zones` | Names of those zones |

#### What each arming method does

| Method | Panel mode | Bypasses open zones? | Exit delay / auto-stay | Possible end state |
|---|---|---|---|---|
| Arm away | Away | No (open zones: error 11015) | Normal | `armed_away`, or `armed_home` via auto-stay |
| Arm home | Stay | No (open zones: error 11015) | Normal | `armed_home` |
| Arm night | Stay Instant | No (open zones: error 11015) | Normal | `armed_night` (application firmware **0.0.5.37** or later) |
| Arm custom bypass | Away | Yes, open zones in this area only | Normal | `armed_away`, or `armed_home` via auto-stay |
| `elke27.alarm_arm_automatic` | Away or Stay | Yes, open zones in this area only (0.1.7+) | Both cancelled | `armed_away` / `armed_home` |

#### User codes

- Codes must be numeric, using the digits 0–9 only (other numeral characters are rejected
  before anything is sent).
- An all-zero code (such as `0000`) is rejected.
- Leading zeros are dropped: `0123` is sent to the panel as `123`.

### Binary sensors (zones)

- The sensor is **on** when the zone is open/violated.
- The device class comes only from the zone's definition in the panel, following Elk
  guidance. The zone's name and wiring don't affect it.

  | Zone definition | Device class |
  |---|---|
  | `BURG INTERIOR` | Motion |
  | `BURG PERIM INST`, `BURG EE DELAY` | Opening |
  | `FIRE` | Smoke |
  | `CARBON MONOXIDE` | Carbon monoxide |
  | `WATER` | Moisture |
  | Anything else (24-hour, tamper, panic, medical, automation, power supervision, hi/lo temp, unknown) | None (generic) |

- These are only defaults. If a zone is really something else (for example an interior door
  contact on a `BURG INTERIOR` zone), change it under the entity's settings with **Show as**.
  Home Assistant keeps your choice across reloads, restarts and upgrades.
- Unless you set **Show as**, the icon follows the zone definition (burglary entry/exit,
  perimeter, interior, 24-hour, tamper, fire, CO, panic, medical, automation, power
  supervision, water, hi/lo temp) and changes when the zone opens. With **Show as** set,
  Home Assistant shows its own open/closed icon for that type. An icon you picked yourself
  always wins.
- Hi/lo temperature (HILO TEMP) zones are on/off binary sensors. They don't report a
  temperature.
- Attributes: `definition`, `bypassed`, `trouble`.
- To bypass a zone, use the [`elke27.zone_bypass`](#elke27zone_bypass) action.

### Lights

- On/off with brightness. The panel's 0–100 level is mapped to Home Assistant's 0–255
  brightness scale (for example 50 ↔ 128).
- Turning a light on without a brightness value turns it on at its last level (the panel's
  "restore last level" command, level 100).
- Setting a brightness sends a level from 1 to 99; full brightness (255 or 100%) is level
  99, which the panel reports back as 100 and Home Assistant shows as brightness 255.
  These level rules are confirmed by Elk.
- After a change, the integration asks the panel for the light's status again about
  3 seconds later, because some (Z-Wave) dimmers report their new state late. After turning
  a light off it also asks right away; after turning one on it waits, because an immediate
  read can briefly report the light as off while it ramps up.
  A short delay before the state updates is normal.

### Locks

- Lock and unlock. The state updates when the panel reports the change.

### Climate (thermostats)

- **HVAC modes:** Off, Heat, Cool and Heat/Cool (the panel's *Auto* mode).
- **Unknown mode:** the thermostat shows `unknown` when its data is missing from the
  current panel data, or when its mode is missing or unrecognized. It never shows a
  made-up `off`; `off` means the panel reported the thermostat as off.
- **Fan modes:** Auto, On.
- **Setpoints:** a heat (low) and cool (high) setpoint, shown as a temperature range.
- **Units and range:** the thermostat works in °F, 40–99 °F, whole degrees. On a Home Assistant
  system set to °C, Home Assistant converts temperatures for display. Setpoints are sent to
  the panel as whole °F, so a °C setpoint is rounded and may shift slightly.
- **Current humidity** is shown when the thermostat reports it (a reading of 0 is treated as
  "no humidity sensor").

### Switches (outputs)

- Turn each panel output on or off. The state updates when the panel reports the change.

### Diagnostic sensors

- **Panel name**: the name reported by the panel.
- **Panel ready**: `connected` while the integration has a ready session with the panel,
  otherwise `disconnected`.

---

## Requirements

- **Home Assistant 2026.12.0 or newer.** Starting with 0.8.0 the
  minimum is 2026.12.0 (it was 2026.10.0). Home Assistant 2026.10 and 2026.11 are no longer
  supported: on them, the Marketplace or HACS won't offer this update; update Home
  Assistant first, or stay on 0.7.0.
- An **Elk E27** panel on your local network that Home Assistant can reach over TCP. Manual
  setup connects on port **2101**.
  Tested on an E27 with firmware **2.6.1**, shown on the panel's device page in Home Assistant
  (the Elk app shows application 0.0.6.4, hardware 0.0.1.4, bootloader 0.0.2.24). Other
  versions may work but haven't been tested.
- The panel's **linking credentials**: an **access code** and a **passphrase**.
  - Your panel's installer sets these on the panel, so ask your installer for them.
  - They are used once, to link Home Assistant to the panel. They are **not** your alarm
    user code (PIN).
  - Your alarm user code is entered separately each time you arm or disarm.
- **Optional, for automatic discovery:** Home Assistant must be on the same network segment
  as the panel. Discovery uses a UDP broadcast on port **2362**. A Home Assistant container
  must use host networking for discovery to work. If discovery can't reach the panel, use
  manual setup.
<!-- ha-marketplace:exclude-start -->
- Install from the built-in **Marketplace** (**Settings → Marketplace**). Until the
  integration appears in the default catalog, use **Add from link** with
  `https://github.com/ElkProducts/Elk-E27`, select **Add**, then open the repository and
  select **Install**. A first install opens setup without a restart; later updates still
  need a restart. See [Installation](#installation).
<!-- ha-marketplace:exclude-end -->

### Compatibility

Version 0.8.0 and later versions need Home Assistant 2026.12.0 or newer and are tested in
CI against 2026.12.4. Home Assistant 2026.10 and 2026.11 are no longer supported; the rows
below show what each earlier release was tested with.

| Integration | `elke27` library | Home Assistant tested | Panel tested |
|---|---|---|---|
| 0.8.0 | [0.8.1](https://pypi.org/project/elke27/0.8.1/) | CI: 2026.12.4 (minimum 2026.12.0); hardware: RC PASS Dec 30 at `93123058` (Home Assistant 2026.12.4); Marketplace upgrade: pending | RC PASS Dec 30 at `93123058`: TEST E27 panel, model 260, firmware 2.6.1; Marketplace upgrade: pending (installed by a manual copy); garage door covers: pending (left out until verified on hardware) |
| 0.7.0 | [0.8.0](https://pypi.org/project/elke27/0.8.0/) | CI: 2026.10.4 (minimum 2026.10.0); hardware: RC PASS Dec 24 at `fb3d1c5` (TEST Home Assistant 2026.10.2) | `elke27.alarm_arm_automatic` without response data, with response data, and called again on an area that was already armed (`already_armed`, no zones listed) passed on TEST hardware Dec 24 at `fb3d1c5` with elke27 0.8.0, as did arming with 16 open zones bypassed and listed in the response; the already-armed case reported by panel error 11028 is unit-test-only; TEST E27 panel, model 260, firmware 2.6.1; garage door covers left out until verified on hardware |
| 0.6.0 | [0.7.0](https://pypi.org/project/elke27/0.7.0/) | CI: 2026.10.4 (minimum 2026.10.0); hardware: pending | pending (garage door covers left out until verified on hardware) |
| 0.5.3 | [0.6.0](https://pypi.org/project/elke27/0.6.0/) | CI: 2026.10.4 (minimum 2026.10.0); hardware: pending | pending (garage doors waived, not hardware-tested) |
| 0.5.2 | [0.6.0](https://pypi.org/project/elke27/0.6.0/) | CI: 2026.10.4 (minimum 2026.10.0); hardware: RC PASS Dec 5 at `c167ae9` (install and restart only) | Docs-only release: installed on TEST hardware Dec 5 at `c167ae9` with elke27 0.6.0, entities and registry unchanged; no arm or disarm run; garage doors waived (not hardware-tested) |
| 0.5.1 | [0.6.0](https://pypi.org/project/elke27/0.6.0/) | CI: 2026.10.4 (minimum 2026.10.0); hardware: RC PASS Dec 4 at `77a0125` (TEST Home Assistant 2026.10.2) | Arm Stay, Arm night (Stay Instant), `elke27.alarm_arm_automatic`, `elke27.zone_bypass`, reconnect and re-link passed on TEST hardware Dec 4 at `77a0125` with elke27 0.6.0; unknown arm outcome and partial bypass rollback simulator-only; garage doors waived (not hardware-tested) |
| 0.5.0 | [0.6.0](https://pypi.org/project/elke27/0.6.0/) | CI: 2026.10.4 (minimum 2026.10.0); hardware: RC PASS Dec 2 at `a16966e` | Arm night (Stay Instant) and Arm Stay passed on TEST hardware Dec 2 at `a16966e` with elke27 0.6.0; entry delay simulator-only; exit delay not hardware-proven; garage doors waived (not hardware-tested) |
| 0.4.0 | [0.6.0](https://pypi.org/project/elke27/0.6.0/) | CI: 2026.10.4 (minimum 2026.10.0); hardware: RC PASS Nov 18 at `79fd081` | Arm night (Stay Instant) and Arm Stay passed on TEST hardware Nov 18 at `79fd081` with elke27 0.6.0; entry delay simulator-only; exit delay not hardware-proven; garage doors waived (not hardware-tested) |
| 0.3.2 | [0.5.1](https://pypi.org/project/elke27/0.5.1/) | CI: 2026.10.4 (minimum 2026.10.0); hardware: pending | pending (garage doors waived, not hardware-tested) |
| 0.3.1 | [0.5.0](https://pypi.org/project/elke27/0.5.0/) | CI: 2026.10.4 (minimum 2026.10.0); hardware: pending | pending (garage doors waived, not hardware-tested) |
| 0.3.0 | [0.4.0](https://pypi.org/project/elke27/0.4.0/) | Hardware: TEST Home Assistant 2026.10.2; CI: 2026.10.4 (minimum 2026.10.0) | Release-candidate test at `48ee195`: TEST E27 panel, disarmed state verified on hardware; arm, vacation, night and triggered states verified in tests and simulator only; garage doors waived (not hardware-tested) |
| 0.2.1 | [0.3.15](https://pypi.org/project/elke27/0.3.15/) | Hardware: 2026.10.2; CI: 2026.10.2 (minimum 2026.10.0) | Tested: E27 panel, model 260, firmware 2.6.1; garage doors not hardware-tested |
| 0.2.0 | [0.3.14](https://pypi.org/project/elke27/0.3.14/) | CI: 2026.1.3 (minimum 2026.1.0); hardware: TBD | TBD |
| 0.1.9 | [0.3.13](https://pypi.org/project/elke27/0.3.13/) | CI: 2026.1.3 (minimum 2026.1.0); hardware: TBD | TBD |
| 0.1.8.1 | [0.3.13](https://pypi.org/project/elke27/0.3.13/) | Hardware: 2026.10.0; CI: 2026.1.3 (minimum 2026.1.0) | Tested: firmware 0.0.6.4, hardware 0.0.1.4, bootloader 0.0.2.24 |
| 0.1.8 | [0.3.12](https://pypi.org/project/elke27/0.3.12/) | Hardware: 2026.10.0; CI: 2026.1.3 (minimum 2026.1.0) | Tested: firmware 0.0.6.4, hardware 0.0.1.4, bootloader 0.0.2.24 |
| 0.1.7 | 0.3.11 | Hardware: 2026.10.0; CI: 2026.1.3 (minimum 2026.1.0) | Tested: firmware 0.0.6.4, hardware 0.0.1.4, bootloader 0.0.2.24 |
| 0.1.6 | 0.3.10 | 2026.1.3, 2026.10.0 (minimum 2026.1.0) | Tested: firmware 0.0.6.4, hardware 0.0.1.4, bootloader 0.0.2.24 |

---

<!-- ha-marketplace:exclude-start -->
## Installation

### Marketplace (recommended)

1. Go to **Settings → Marketplace**. The first time you open it, read the community
   notice and select **I understand the risks and agree**. You can browse before that;
   installing needs the notice accepted.
2. Until the integration appears in the default catalog, select **Add from link** in
   the upper-right corner, enter `https://github.com/ElkProducts/Elk-E27`, and
   select **Add**. Adding from a link needs a GitHub connection; the Marketplace
   walks you through GitHub's device sign-in if you don't have one yet.
3. Open the repository and select **Install**.
4. A first install of this integration loads right away and opens the setup flow.
   You do not need to restart. If you close setup, add the integration later under
   **Settings → Devices & services**.

Updates still need a restart. After an update, a repair under **Settings → System →
Repairs** can restart Home Assistant for you.

The button below opens the official repository in the Marketplace and offers to add it:

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=ElkProducts&repository=Elk-E27&category=integration)

Once added, you are notified when new releases come out.

### Manual

1. Download the latest release from the
   [Releases page](https://github.com/ElkProducts/Elk-E27/releases).
2. Copy the `custom_components/elke27` folder into your Home Assistant configuration
   directory, so that you end up with `<config>/custom_components/elke27/manifest.json`.
3. **Restart Home Assistant.**

Home Assistant installs the required `elke27` library automatically the first time the
integration loads.
<!-- ha-marketplace:exclude-end -->

---

## Configuration

Configuration happens entirely in the UI. There is no YAML.

[![Open your Home Assistant instance and start setting up the Elk E27 Alarm Engine Integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=elke27)

1. Go to **Settings → Devices & services → Add integration** and search for **Elk E27 Alarm Engine Integration**.
2. **Choose a setup method:**
   - **Discover panels**: searches your network for E27 panels.
   - **Manual setup**: enter the panel's address yourself.

#### Discover panels

- If **one** panel is found, you only need to enter the **access code** and **passphrase**.
- If **several** panels are found, pick one from the list. Each entry shows its name (or
  serial number), MAC and IP, and panels you have already added are marked *(already
  configured)*. Then enter the access code and passphrase on the next form. Picking a panel
  that is already configured stops the setup before that form.
- Choose **Rescan for panels** if your panel isn't listed. Rescan needs no access code or
  passphrase.
- If no panels are found, or the scan itself fails, the manual setup form opens with
  *"No panels were discovered…"*. Enter the panel's IP address there.

#### Manual setup

| Field | Description |
|---|---|
| Host | The panel's IP address or host name |
| Access code | Linking access code from your installer (**not** a PIN) |
| Passphrase | Linking passphrase from your installer |

Manual setup always uses port 2101. If linking fails, the form comes back with the host and
access code you typed; the passphrase is always cleared.

#### What happens next

The integration links to the panel, opens a session, waits up to 30 seconds for the panel to
report ready, and reads the panel information. It then creates the entry, using the panel's
name as the title or the host if the panel reports no name. Entities appear as soon as the
panel's areas, zones, lights, locks, thermostats and outputs have been read.

The access code and passphrase are **not stored**. Only the link keys the panel issues during
linking are saved.

### Options

There is no options flow. Nothing needs configuring after setup.

### Changing the panel's address

There is no reconfigure option, and the integration doesn't follow a panel to a new IP address
on its own: reconnects use the stored address. **Give the panel a DHCP reservation** so its
address never changes.

If the address does change, re-linking can't help: it reuses the stored host and port. What
to do depends on whether the integration knows the panel's MAC address. It learns the MAC from
network discovery, either during setup or, for 0.1.8 entries, on the first connect after
upgrading to 0.1.8.1.

Upgraded entries keyed by a real panel serial keep that unique ID after the MAC fill, so
changing their address means deleting and re-adding the entry (the steps below for an unknown MAC).

**The MAC is known** (and the entry is not keyed by a real panel serial):

1. Go to **Settings → Devices & services → Add integration → Elk E27 Alarm Engine
   Integration → Manual setup**.
2. Enter the **new** host, plus the access code and passphrase.
3. The integration asks the panel at the new address for its MAC. When it matches, the
   existing entry's address is updated in place, and setup ends with *"This panel is already
   configured."* Nothing is deleted, and your entities are kept.

**The MAC isn't known** (the panel never answered discovery), or the panel at the new address
doesn't answer discovery: the new address counts as a new panel.

> **Delete the old entry first.** Adding the panel at the new address without deleting it
> leaves two entries for the same panel.

1. Delete the integration entry (**Settings → Devices & services → Elk E27 Alarm Engine
   Integration → ⋮ → Delete**).
2. Add the integration again at the **new** host, with the access code and passphrase.
3. Entity IDs may change. Update automations, scripts and dashboards, or rename the new
   entities back to the old IDs.

### Re-linking (reauthentication)

If the stored link keys are missing or rejected when the integration **loads**, Home Assistant
shows a **reauthentication** notice in two places: a card under **Settings → Devices & services**
and an issue under **Settings → System → Repairs**. Open either one and enter the **access code** and **passphrase**
again (*Reconfigure panel*). The flow checks that you are linking the **same panel** by comparing
**MAC address or panel serial** (not the integration's client ID). The entry
reloads with new link keys. Your entities and their IDs stay the same. Re-linking only
refreshes the link keys for the stored address; to change the address, see
[Changing the panel's address](#changing-the-panels-address).

If the keys are rejected while **reconnecting**, the integration stops retrying and starts the
**reauthentication** flow once, so the notice appears. Entities stay unavailable until you
re-link (or reload the integration).

You can't start a re-link from Home Assistant. To re-link on purpose, remove Home Assistant's
link from the panel in the Elk Connect mobile app (this needs your installer code), then reload
the integration and open the notice. *(This procedure has not been hardware-tested yet.)*

---

## Actions

The standard Home Assistant actions for alarm panels (`alarm_control_panel.*`), lights,
locks, climate and switches work with this integration's entities. The integration also adds
two actions. Keep user codes in `secrets.yaml` rather than writing them into automations.

### `elke27.alarm_arm_automatic`

> **Changed in 0.1.7.** In 0.1.6 this action did not bypass zones, and an open zone made the arm
> fail with *area not ready (open or faulted zones) (error 11015)*.

Arms one or more Elk E27 areas from an automation or script. It is designed for unattended
arming when everyone has left, driven by geofencing (`person` / `device_tracker` entities
and zones) or occupancy sensors. Your Home Assistant automation decides **when** to arm.

| Field | Required | Description |
|---|---|---|
| `target` | yes | One or more Elk E27 alarm control panel entities, or an area device, Home Assistant area, floor or label that contains them. Not the Elk E27 panel device ([see details](#panel-device-targets)) |
| `mode` | yes | `away` or `home` |
| `code` | yes | Numeric alarm user code |

What it does, for each targeted area:

1. **Bypasses** every open (faulted), not-yet-bypassed zone **in that area** using your code.
   Zones in other areas are never changed.
2. **Arms immediately**, with the panel's exit delay and auto-stay both cancelled, so an away
   arm shows `armed_away` within about a second and stays away.

Disarming an **armed** area clears those bypasses (panel behavior).

**When something fails.** Panel refusals are never retried. The failure is reported straight
away, with the area, the zone and the panel's reason. What happens to the bypasses this call
made depends on whether the failure is definite:

- **A bypass fails** (for example zone A is bypassed, then the panel refuses zone B): the
  area is **not** armed, and zone A is un-bypassed again.
- **The panel refuses the arm** (a panel error code such as *area not ready*, a missing or
  invalid user code), or the arm command **was never sent** because the panel was not
  connected: the area is not armed, and the bypasses made for it are undone.
- **The arm result is unknown** (a timeout, a dropped connection, or another error where the
  panel may have acted): the bypasses are **left in place**, because the area may be armed
  and relying on them. The error, the Repairs issue and the event say the result is unknown
  and list the bypassed zones. If the call had bypassed nothing, there is no Repairs issue;
  the error and the event still report the unknown result. Check the area on the panel; if
  it is not armed, clear the bypasses with [`elke27.zone_bypass`](#elke27zone_bypass) and
  `bypass: false`.

The rollback sends one un-bypass per zone, in reverse order, and never retries it. This
matters because the panel only clears bypasses when an **armed** area is disarmed;
disarming an area that never armed leaves them in place. If an un-bypass fails, the error,
the Repairs issue and the event name those zones as still bypassed
(`still_bypassed_zone_ids`). Clear them with `elke27.zone_bypass` and `bypass: false`.
Zones are named with their name and number, for example *Front door (16)*, or just the
number if the zone has no name.

Calls for the **same area** run one at a time: a second call waits until the first has
finished bypassing, arming and any rollback. Before acting, each call asks the panel for
the area's arm state and the zones' bypass state and uses the panel's answers directly (one
request each, never retried; if one fails, that part uses the integration's latest copy). If the area is **already armed** (in any
mode), the call does nothing and succeeds: no bypass, no arm, no rollback. Zones that are
already bypassed are skipped, and only zones bypassed by this call are ever rolled back. If
the panel refuses a bypass or the arm because the area is already armed (error 11028), the
area status is read again: if it is armed, the call succeeds as a no-op (logged, no error,
Repairs issue or event); otherwise the result is reported as unknown. Nothing is rolled back
in either case. Arm away, arm home, arm custom bypass and `elke27.zone_bypass` (for zones with a
known area) share the same per-area lock, so a rollback can't race a manual change.

**A disarm always wins.** Disarming an area does not wait for the lock. The code is checked
first; a missing or non-numeric code is rejected and changes nothing. While the disarm is
being sent, any `elke27.alarm_arm_automatic` call for that area (running or still queued)
**pauses before its next command**, so it cannot send a bypass or an arm that lands after the
disarm. Once the disarm has actually been **sent**, the paused call is cancelled whatever the
outcome (the panel accepts it, it times out, or the connection drops), unless the panel
**definitively refuses** the disarm (for example a wrong code). A cancelled call sends nothing
more: no further bypasses, no arm and no rollback. It reports `stage: cancelled`
(`outcome: not_armed`) with the zones it had bypassed, or was bypassing. If the panel refuses
the disarm, or the disarm is never sent (a missing or invalid code, or the panel isn't
connected), nothing is cancelled and automatic arming carries on. A command the call had already sent before the disarm (a bypass, or the arm
itself) still reaches the panel first, so the disarm comes after it and the area ends
disarmed. Disarming an **armed** area clears its bypasses on the panel; if the area never
armed, the zones listed may still be bypassed, so clear any that are with
`elke27.zone_bypass` and `bypass: false`. Nothing is retried.

In each case Home Assistant raises an error and fires an
[`elke27_arm_automatic_failed`](#elke27_arm_automatic_failed-event) event, so you can alert
yourself. It also creates a Repairs issue for that area, but only while zones this call
bypassed may still be bypassed. A failure that changed nothing (a wrong code, or a refusal
before any bypass) or whose rollback restored every zone leaves no issue. The issue goes
away when the panel reports the leftover bypasses as no longer bypassed, or when the area
is later armed as requested. If you want to retry, do it in your automation.

**Several targets.** Each area is handled on its own, in entity ID order. A failure in one
area doesn't stop the others, and areas armed earlier in the same call **stay armed**. Each
failed area gets its own event, and its own Repairs issue only if it left zones bypassed.
The action reports an error if any area failed.

Use the standard `alarm_control_panel.alarm_arm_away` / `alarm_arm_home` actions when you
want the panel's normal exit delay and auto-stay behavior without automatic bypasses.

```yaml
action: elke27.alarm_arm_automatic
target:
  entity_id: alarm_control_panel.main_floor   # example entity ID
data:
  mode: away
  code: !secret elk_alarm_code
```

#### Response data: zones bypassed while arming

`elke27.alarm_arm_automatic` can return response data that lists the zones it bypassed,
so an automation can pass them to a notification. The response is optional: it is only
returned when the action sets a **response variable**. Automations that don't set one
work exactly as before.

The response is returned only when every targeted area succeeds (armed, or already
armed). If any area fails, the action raises an error as before, returns no response
data, and fires [`elke27_arm_automatic_failed`](#elke27_arm_automatic_failed-event) for
each failed area.

| Field | Description |
|---|---|
| `mode` | The requested mode, `away` or `home` |
| `any_bypassed` | `true` if this call bypassed any zone |
| `bypassed_zone_labels` | Labels of the zones this call bypassed, for example `Front door (16)`, or `16` when the zone has no name |
| `bypassed_zones` | The zones this call bypassed, across all targeted areas, in the order the areas were processed |
| `areas` | One entry per targeted area, always a list, in the order the areas were processed |

Each entry in `bypassed_zones` (and in `areas[].bypassed_zones`) has:

| Field | Description |
|---|---|
| `zone_id` | Elk zone number |
| `name` | Zone name, or `null` when the zone has no name |
| `label` | Zone label, for example `Front door (16)`, or `16` when unnamed |
| `entity_id` | The zone's `binary_sensor` entity, or `null` if it has none |
| `area_id` | Elk area number the zone belongs to |
| `area_entity_id` | Alarm control panel entity of that area |

Each entry in `areas` has:

| Field | Description |
|---|---|
| `entity_id` | Alarm control panel entity of the area |
| `area_id` | Elk area number |
| `name` | Area name from the panel. If the panel area has no name, the name of its alarm control panel entity (your custom name, or else its original name), or `null` if that entity has no name either |
| `result` | `armed` (this call armed the area) or `already_armed` (the area was already armed or arming and was left unchanged) |
| `bypassed_zones` | The zones this call bypassed in this area |

Only zones bypassed **by this call** are listed. Zones that were already bypassed before
the call are not. An area that was already armed or in its exit delay is reported as
`already_armed` with `bypassed_zones: []`. If the panel reports the area is already armed
(error 11028) while this call is bypassing or arming, the area is also reported as
`already_armed`, and any zones this call had already bypassed are still listed, because
they stay bypassed.

**Fallback response:** in the rare case that every targeted area succeeded but the
integration fails to build the normal response, the action still succeeds and logs an
error, *Automatic arming succeeded, but its response data could not be built*. The
fallback response contains the requested `mode`, and `any_bypassed` is still `true` if
this call bypassed any zone (`false` otherwise). `bypassed_zone_labels` contains the
labels of those zones, but may be incomplete or empty if creating the labels also fails.
Both `bypassed_zones` and `areas` are empty lists. Automations should check `any_bypassed`
rather than whether `bypassed_zones` or `areas` is empty.

Example: arm away when everyone leaves, then notify which zones were bypassed
(only if this call bypassed any).

```yaml
alias: Arm away when everyone leaves
triggers:
  - trigger: state
    entity_id: zone.home
    to: "0"
actions:
  - action: elke27.alarm_arm_automatic
    target:
      entity_id: alarm_control_panel.main_floor   # example entity ID
    data:
      mode: away
      code: !secret elk_alarm_code
    response_variable: arm_result
  - if:
      - condition: template
        value_template: "{{ arm_result.any_bypassed }}"
    then:
      - action: notify.send_message
        target:
          entity_id: notify.my_phone             # example notify entity
        data:
          title: "Elk E27 armed ({{ arm_result.mode }})"
          message: "Bypassed zones: {{ arm_result.bypassed_zone_labels | join(', ') }}."
```

In the UI Automation Editor, add the **Arm automatic** action, open its menu (⋮) and choose
**Response variable**, then enter `arm_result` as the variable name. Later actions can use
that variable in templates. To send a notification only when zones were bypassed, as in the
example above, add an **If-then** step with a template condition
`{{ arm_result.any_bypassed }}` and put the notify action in **Then**, using
`{{ arm_result.bypassed_zone_labels | join(', ') }}` in the message. If you want a
notification even when no zones were bypassed, add the notify action directly instead.

`!secret` works only in YAML files that the UI does not manage. In the UI editor, enter the
code directly, and keep any automation that uses `!secret` in a
[package](https://www.home-assistant.io/docs/configuration/packages/) or a separately
included automation file, not in the UI-managed `automations.yaml` (see the `!secret` note
under [Examples](#examples)).

If every targeted area was already armed before the call, each is reported as
`already_armed` with `bypassed_zones: []`, so `any_bypassed` is `false` and this **If-then**
example sends no notification. `any_bypassed` is still `true`, and the example sends a
notification, if another targeted area had zones bypassed by the same call, or if this call
had already bypassed zones before the panel reported an area as already armed (error 11028).

#### `elke27_arm_automatic_failed` event

Fired once for each area that `elke27.alarm_arm_automatic` could not arm (0.1.7+). The event
data includes:

| Key | Description |
|---|---|
| `entity_id` | Alarm control panel entity that was being armed |
| `area_id` | Elk area number |
| `stage` | `bypass` (a zone bypass failed, so the area was not armed), `arm` (the bypasses succeeded but the panel refused the arm, or it was never sent) or `arm_uncertain` (the arm result is unknown, for example a timeout) or `cancelled` (a disarm of the area cancelled the call; nothing more was sent) |
| `outcome` | `not_armed` (the area is known not to be armed; bypasses were rolled back, except when `stage` is `cancelled`) or `unknown` (check the panel; bypasses were left in place) |
| `zone_id` | Zone that could not be bypassed (`null` when `stage` is `arm`, `arm_uncertain` or `cancelled`) |
| `reason` | Panel or integration reason (the alarm code is never included) |
| `bypassed_zone_ids` | Zones in this area that this call bypassed before the failure |
| `rolled_back_zone_ids` | Of those, the zones whose bypass was undone after the failure |
| `still_bypassed_zone_ids` | Zones still bypassed: un-bypasses that failed, or, when `outcome` is `unknown`, every zone bypassed by the call. If the area is not armed, clear them with `elke27.zone_bypass` and `bypass: false` |

See [Retry automatic arming after a failure](#retry-automatic-arming-after-a-failure) for an
example.

### Panel device targets

Both `elke27.alarm_arm_automatic` and `elke27.zone_bypass` refuse a `device_id` target
that names the Elk E27 panel device. If the same call also names other, valid targets, the
whole call fails with the validation error before anything is sent, and none of the targets
is armed or bypassed. This also applies to an older composite device ID: Home Assistant split
a device that several integrations shared into one device per integration, and the old ID is
refused if one of those devices is the Elk E27 panel device.

Home Assistant areas, floors and labels still work as targets, as do individual entities and
area devices. Two cases keep their previous behavior:

- A label on the panel device isn't a direct panel device target. On an install upgraded from
  0.2.0 where the areas are still child devices of the panel device, targeting that label can
  reach those child areas: `elke27.alarm_arm_automatic` arms them and `elke27.zone_bypass`
  bypasses their zones. Targeting a label on the panel device, or a Home Assistant area or
  floor that contains it, can also make `elke27.zone_bypass` bypass the zones with no panel
  area, which sit on the panel device.
- If the panel's integration entry isn't loaded, targeting its panel device gives the
  previous error instead of the panel-device validation error: no alarm area or zone was
  selected, or an entity's panel integration isn't loaded. Nothing is sent to that panel.
  If the panel device still reaches entities for the action (zones with no panel area for
  `elke27.zone_bypass`, or child areas on a 0.2.0 install), the whole call fails with the
  integration-not-loaded error and nothing is sent; otherwise valid targets on another
  loaded panel in the same call still act.

### `elke27.zone_bypass`

Bypasses one or more zones so they are ignored while the area is armed, or removes the bypass.

| Field | Required | Description |
|---|---|---|
| `target` | yes | One or more Elk E27 zone binary sensors, or an area device, Home Assistant area, floor or label that contains them. Not the Elk E27 panel device: a zone with no panel area is targeted by its zone entity ([see details](#panel-device-targets)) |
| `code` | yes | Numeric alarm user code |
| `bypass` | no | `true` (default) to bypass, `false` to remove the bypass |

```yaml
action: elke27.zone_bypass
target:
  entity_id: binary_sensor.back_door   # example entity ID
data:
  code: !secret elk_alarm_code
  bypass: true
```

The zone's `bypassed` attribute shows the result. If the panel refuses, the action fails with
the panel's reason, for example *zone cannot be bypassed (error 11023)*.

With several zones, they're bypassed one at a time. Before sending, the action checks each
target (entity, zone and code format only). If a later command fails, including a timeout
after the panel already applied the change, the integration rolls back the acknowledged
and unknown-outcome zones and reports the result. On every exit, those zones are written
back, their status is read, and a persistent Repairs issue is raised for zones that are
still changed or unconfirmed. The error lists which zones were restored, still changed,
or unconfirmed, except after a refusal or a missing PIN; those zones are on the Repairs
issue. The panel's current status wins over a write acknowledgement. If you cancel the
action, rollback still runs. This replaces the old persistent notification.

Disarming an armed area clears all bypasses (panel behavior); disarming an area that is
already disarmed does not.

**Who can call it.** The action has no per-user limit in Home Assistant: any user or
automation that can call actions can call it. The alarm user code is the access control.
The panel refuses a wrong code or a user that may not bypass zones. This is the same model
as Home Assistant's built-in alarm panel integrations. To keep the code out of reach, store
it in `secrets.yaml` (see the `!secret` note under [Examples](#examples)) and limit who can
edit automations, scripts and dashboards.

---

## Examples

`!secret` only works in YAML files that the UI does not manage: a
[package](https://www.home-assistant.io/docs/configuration/packages/) or a separately
included automation file, for example `automation secret: !include automations-secret.yaml`
in `configuration.yaml` (see
[Automation YAML](https://www.home-assistant.io/docs/automation/yaml/)). Don't use it in
`automations.yaml` or `scripts.yaml`: Home Assistant then can't edit or view any of the YAML
automations or scripts in the UI, not just the one that uses `!secret` (see
[Secrets in automations and scripts](https://www.home-assistant.io/docs/configuration/secrets/#secrets-in-automations-and-scripts)).
Store the code in `secrets.yaml`, for example
`elk_alarm_code: "1234"` (see [Secrets](https://www.home-assistant.io/docs/configuration/secrets/)).

### Arm away when everyone leaves

Arms once nobody has been in the `home` zone for 5 minutes and the area is still disarmed.
`elke27.alarm_arm_automatic` bypasses any open zones in that area first (0.1.7+), so there's
nothing else to check.

```yaml
- alias: "Arm Elk E27 when everyone leaves"
  triggers:
    - trigger: numeric_state
      entity_id: zone.home
      below: 1
      for: "00:05:00"
  conditions:
    - condition: state
      entity_id: alarm_control_panel.main_floor   # example entity ID
      state: disarmed
  actions:
    - action: elke27.alarm_arm_automatic
      target:
        entity_id: alarm_control_panel.main_floor
      data:
        mode: away
        code: !secret elk_alarm_code
  mode: single
```

The same pattern works with occupancy sensors: trigger when they have shown no presence for a
while, and use `mode: home` to arm stay instead.

### Retry automatic arming after a failure

Notifies you whenever automatic arming fails. It retries **only** a definite failure, where
the area is known not to be armed: `stage` is `bypass` or `arm` **and** `outcome` is
`not_armed`. Every other failure is notified but never retried:

- **`cancelled`**: someone disarmed the area while it was arming. That disarm was deliberate,
  so the area must not be re-armed automatically.
- **`arm_uncertain`** (`outcome: unknown`): the panel may already be armed, with the bypasses
  still in place. A person needs to check the panel first.
- Any other or future `stage` value is also left alone, because the example only allows the
  two it knows are safe.

Before the delayed retry, it checks again that the area is **still disarmed** and that
**nobody is home** (`zone.home` is `0`). If someone came back or armed the area in the
meantime, it stops.

```yaml
- alias: "Retry Elk E27 automatic arm after a failure"
  triggers:
    - trigger: event
      event_type: elke27_arm_automatic_failed
  actions:
    - action: notify.notify
      data:
        title: "Elk E27 did not arm"
        message: >-
          Area {{ trigger.event.data.area_id }} not armed
          ({{ trigger.event.data.stage }}, {{ trigger.event.data.outcome }}):
          {{ trigger.event.data.reason }}.
          Still bypassed: {{ trigger.event.data.still_bypassed_zone_ids }}
    # Allowlist: only retry definite failures where the area is known not to be armed.
    - condition: template
      value_template: >-
        {{ trigger.event.data.stage in ['bypass', 'arm']
           and trigger.event.data.outcome == 'not_armed' }}
    - wait_template: "{{ state_attr(trigger.event.data.entity_id, 'ready') == true }}"
      timeout: "00:10:00"
      continue_on_timeout: false
    # Re-check right before retrying: still disarmed, and still nobody home.
    - condition: template
      value_template: "{{ is_state(trigger.event.data.entity_id, 'disarmed') }}"
    - condition: state
      entity_id: zone.home
      state: "0"
    - action: elke27.alarm_arm_automatic
      target:
        entity_id: "{{ trigger.event.data.entity_id }}"
      data:
        mode: away
        code: !secret elk_alarm_code
  mode: single
```

`mode: single` and a single retry keep it from looping if the panel keeps refusing.

### Alert when the alarm is triggered

```yaml
- alias: "Elk E27 alarm triggered"
  triggers:
    - trigger: state
      entity_id: alarm_control_panel.main_floor
      to: triggered
  actions:
    - action: notify.notify
      data:
        message: "ALARM: {{ state_attr('alarm_control_panel.main_floor', 'friendly_name') }} triggered"
```

### Treat "armed" as away or home

Because auto-stay can turn arm away into armed home, check for both:

```yaml
conditions:
  - condition: state
    entity_id: alarm_control_panel.main_floor
    state:
      - armed_away
      - armed_home
```

---

## How it works

- **Local push:** the integration holds a persistent, encrypted session with the panel and
  updates entities when the panel reports changes. It doesn't poll on a schedule.
- **Linking identity:** Home Assistant identifies itself to the panel with a client ID. Setup
  generates a random 12-digit client ID for each entry and sends it when linking. It is
  stored in the config entry, so it stays the same across restarts. It is the integration's
  own ID, not a panel serial number.
- **Reconnects:** if the connection drops, entities become unavailable and the integration
  keeps reconnecting with a delay that starts at 2 seconds and doubles up to 60 seconds (about 72 s with jitter) between
  attempts, with no limit on attempts (0.2.1 and later; 0.2.0 doubled up to 5 minutes). When the
  connection comes back, it refreshes everything from the panel. If the panel rejects the link
  keys, it stops retrying and shows a re-link (reauthentication) notice once (see
  [Re-linking](#re-linking-reauthentication)).
- **Detecting a dropped connection:** a dead connection is usually noticed within about
  35 seconds for an idle link (30 seconds without traffic, plus a 5-second probe). If a command
  is in flight, the integration first waits for that command's timeout, then probes. *"Panel connection lost"* is
  logged once at WARNING when it happens. Until it's noticed, commands fail with *"The panel did not
  respond in time; the command may not have been applied."* This disconnect handling may
  still change in later releases.
- **New items:** areas, zones, lights, locks, thermostats and outputs that show up after setup
  get entities automatically.

---

## Known limitations

These are by design or limits of the panel.

- **Arming**
  - A numeric user code is always required to arm or disarm. All-zero codes are rejected and
    leading zeros are dropped.
  - **Arm night** is offered when the panel reports night arm support; **arm vacation** is not
    offered from Home Assistant.
  - Arm away and custom bypass may end as `armed_home` through the panel's auto-stay.
  - **Custom bypass** always arms in away mode, and only bypasses open zones in that area.
  - Disarming an armed area clears all zone bypasses (panel behavior).
  - The area shows `arming` during the exit delay (#54).
- **No code prompt for other devices:** lights, locks, outputs and thermostats are controlled
  without a user code. If your panel demands a code for one of those commands, the action
  fails with *"PIN required to perform this action."*
- **Thermostats**
  - Native °F, whole degrees, 40–99 °F. On °C systems Home Assistant converts for display, and
    setpoints are rounded to whole °F.
  - Heat/cool setpoints are always shown as a range, whatever the mode.
  - HVAC *action* (heating/cooling/off) is inferred from the selected mode. It does not
    show whether the equipment is actually running.
  - Only Auto and On fan modes are supported.
- **Garage doors:** garage door covers are left out of this release until opening and closing a real door has been verified on hardware; see [Garage doors](#garage-doors).
- **Setup**
  - Manual setup always uses port 2101.
  - There is no options or reconfigure flow (see
    [Changing the panel's address](#changing-the-panels-address)).
  - Discovery only works on the same network segment as the panel.

---

## Known issues

These are problems that are tracked for a fix.

- **Zones changed to `UNDEFINED`:** if you change an existing zone to `UNDEFINED` and the
  panel still reports that zone, the integration doesn't disable its entity and raises no
  Repairs issue for it.
  After you reload the integration, the entity becomes `unavailable`. Delete it yourself in
  Home Assistant, or give the zone another definition on the panel and reload the integration
  to make it available again. A zone that is already `UNDEFINED` gets no new entity. If a
  zone the integration disabled comes back on the panel as `UNDEFINED`, its entity is
  re-enabled but shows as `unavailable`.
- **Address changes:** after the panel's IP address changes, reconnects keep using the old
  address. Use a DHCP reservation. If the integration knows the panel's MAC, run Manual setup
  at the new address to update the entry in place; otherwise delete the old entry first, then add it again (adding without deleting leaves
  two entries for the same panel; see [Changing the panel's address](#changing-the-panels-address)).
- **Occasional dropped connection during thermostat traffic.** The integration reconnects
  by itself. Entities may be briefly unavailable.

---

## Retries and errors

The integration handles connection problems and panel refusals differently.

**Connection drops are retried automatically.** If the connection to the panel drops, the
integration reconnects with a growing delay: it starts at 2 seconds and doubles after each
failed attempt, up to 60 seconds between attempts (about 72 s with jitter). There is no limit on the
number of attempts. It only stops if the panel requires re-linking (see
[Re-linking](#re-linking-reauthentication)). Entities are unavailable while it reconnects.

**Single commands are not retried.** An arm, disarm, bypass or device command is sent once.
If the panel doesn't reply in time (5 seconds after the command is sent; 15 seconds for a zone
bypass), the command fails with *"The panel did not respond in time; the command may not have
been applied."* Time spent waiting to be sent isn't counted, so the error can take longer to
appear. If the connection drops while it's being
sent, it fails with *"Lost connection to the panel; …"*. Check the device's state before
trying again.

**Panel refusals are never retried.** When the panel refuses a request, for example
*not authorized*, *zone cannot be bypassed* or *area not ready*, the integration reports it
immediately as a Home Assistant error with the reason and error code. See
[Panel error messages](#panel-error-messages).

If you want a failed command to be retried, do it in your automation or script. For
example, wait until the area is `ready` and call the action again.

**Rollback runs once.** When `elke27.alarm_arm_automatic` undoes its bypasses, each un-bypass
is sent once and never retried.

A failed `elke27.alarm_arm_automatic` fires the
[`elke27_arm_automatic_failed`](#elke27_arm_automatic_failed-event) event on every failure,
which you can use to retry (see [the example](#retry-automatic-arming-after-a-failure)).
It creates a Repairs issue only when zones it bypassed may still be bypassed. The issue
clears when leftover bypasses are reported as no longer bypassed, or when the area is later
armed as requested.

---

## Garage doors

Garage door covers are not included in this release. The `cover` (garage door) platform, added in 0.2.1, is intentionally left out until opening and closing a real garage door has been verified on hardware. No garage door cover entities are created, and Home Assistant can't open or close a garage door through this integration.

If you upgraded from a release that included garage door covers (0.2.1 through 0.5.3), their entities are no longer provided and show as unavailable. Remove them in Home Assistant if you no longer want them, and check any automations or dashboards that used them.

---

## Troubleshooting

### Diagnostics fields (0.2.0)

Use **Download diagnostics** on the entry. Useful fields:

| Field | What it tells you |
|---|---|
| `client_ready` | Whether the panel session is up and ready (the library's ready state). |
| `link_down_since` | When the current link drop began (UTC), or `null` while the link is ready. |
| `client_present` | Whether the integration holds a client object. It can be `true` while the link is down and the client waits to reconnect, so use `client_ready` for link state. |
| `reconnect_attempts`, `repairs_issue_active`, `reauth_requested` | Reconnect progress after a link drop; a Repairs issue appears only after 3 consecutive non-network failures (a plain network outage raises none), and re-auth when the panel rejects the link keys. |
| `snapshot_stale`, `stale_area_ids`, `stale_zone_ids` | Whether the library marks panel data stale; a snapshot stale for over 60 s while connected gets one automatic read. |
| `fallback_refresh_count`, `last_fallback_at`, `stale_auto_refresh_count` | Soak counters: post-command fallback reads and automatic stale reads since the entry loaded. |
| `elke27_version`, `integration_version` | Installed versions; include them when reporting an issue. |
| `area_device_count` | How many area devices the integration created. |
| `not_on_panel` | For each of `areas`, `zones`, `outputs`, `lights`, `locks` and `thermostats`, the numbers whose entities are disabled because the panel no longer reports them (see [Zones no longer on the panel](#zones-no-longer-on-the-panel)). |
| `entry_state` | The entry's state (for example `loaded` or `setup_error`). An entry that isn't loaded only has the entry fields (versions, link-keys presence, redacted identity), with no session or snapshot fields. |

Host, panel MAC, unique ID and client ID are redacted; link keys are never included.

### Setup errors

| Message | What to check |
|---|---|
| *Unable to connect to the panel…* | The host/IP is correct, the panel is online, and Home Assistant can reach it on TCP port 2101 (or the port the panel advertised during discovery). |
| *Unable to authenticate with the panel…* | The access code and passphrase are correct. These are the linking credentials set by your installer, not your alarm code. Confirm them with your installer if in doubt. |
| *The panel requires linking…* | Enter the access code and passphrase again. |
| *The panel has no room for another linked client…* | The panel keeps a list of linked clients, and it's full. This often happens after deleting and re-adding the integration several times, because each add links a new client ID and the old ones stay on the panel. Remove an unused linked client using the Elk Connect mobile app; this needs the installer code, so contact your installer if you don't have it. Then add the integration again. Your access code and passphrase are not the problem. |
| *No panels were discovered…* | The panel is online and on the same network segment, and UDP broadcast on port 2362 isn't blocked. This message also appears when the discovery scan itself fails, for example because of a network error; setup then opens manual setup and logs a warning. Enter the panel's details in **Manual setup**, or try **Discover panels** again. |
| *This panel is already configured.* | The panel already has an entry, matched by MAC address, or by the panel's serial number when it reports a real one, or, if neither is reported, by the same host and port. |
| *Elk E27 upgrade notes can't be read* (Repairs) | See [Upgrade problems shown in Repairs](#upgrade-problems-shown-in-repairs). |

### Upgrade problems shown in Repairs

If the upgrade from 0.1.x can't finish, Elk E27 stops before changing anything it can't
undo and puts an issue under Settings → System → Repairs. Open it and follow the steps.
Take a full Home Assistant backup first (Settings → System → Backups) if you haven't.

| Repairs issue | What to do |
|---|---|
| **Elk E27 upgrade notes can't be read** | Select **Submit** to rebuild the notes from your current entities and reload. Nothing is restored from a backup and no names or entity IDs change. If a panel item has more than one older entity and the choice depends on which you edited last, a second screen lists the entities it will keep and the ones it will leave unavailable. Submit if that's right; if not, close it and restore your pre-upgrade backup. |
| **Elk E27 upgrade blocked by leftover entities** | The issue lists every entity in the way (usually left over from a 0.2.0 trial). Select **Submit** to see the confirm screen, which lists exactly what will be deleted. Submitting it deletes only those Elk E27 entities, along with their history link, then retries the upgrade, so take a backup first. If some listed entities belong to another integration entry, the confirm screen names them and says how many it can't delete; remove those by hand under Settings → Devices & services → Entities. If none can be deleted for you, the screen lists them and only retries. To keep them, close the screen, delete or rename them yourself under Settings → Devices & services → Entities, then open the issue again and submit to retry. |
| **Elk E27 upgrade blocked by a leftover device** | Delete the listed leftover Elk E27 device by hand under Settings → Devices & services → Devices (open it, ⋮ → **Delete**), then open the issue and select **Submit** to retry. |
| **Elk E27 upgrade blocked by leftover items** | Both leftover entities and a leftover Elk E27 device are in the way. First delete the leftover device by hand under Settings → Devices & services → Devices (open it, ⋮ → **Delete**). Then open the issue and select **Submit**: the confirm screen lists exactly which entities will be deleted, and submitting it deletes only those, along with their history link, then retries the upgrade, so take a backup first. |
| **Elk E27 upgrade interrupted** / **Elk E27 upgrade couldn't save** | Select **Submit** to retry. After an interruption, entities already converted are kept and the upgrade picks up where it stopped; after a failed save, every change was undone and the upgrade starts over. If it keeps failing, restore your pre-upgrade backup and download diagnostics before reporting it. |
| **Duplicate Elk E27 entities from the older version** | Nothing is blocked; the upgrade kept one entity per panel item. Go to Settings → Devices & services → Entities, search for each listed entity ID, open it, select the gear icon, then **Delete**. Reload Elk E27 afterwards and the issue clears. |

### Panel error messages

When the panel rejects an arm, disarm or bypass, the error shows the panel's own reason and
error code (in 0.1.7, including 11004 and 11008). Codes not listed here are shown as a number.

| Code | Message | What to do |
|---|---|---|
| 11004 | invalid parameter (check the user code) | Check the user code. It must be numeric and not all zeros; leading zeros are dropped. |
| 11008 | not authorized | The user code isn't allowed to do this in that area. Check the user's permissions in the panel. |
| 11015 | area not ready (open or faulted zones) | Close the open zones (see the area's `faulted_zones` attribute), bypass them, or use arm custom bypass. |
| 11023 | zone cannot be bypassed | The zone's panel programming doesn't allow bypass. |
| 11027 | area is in alarm; disarm to clear it first | Disarm the area to clear the alarm first. |
| 11028 | not allowed while armed | The area is armed. `elke27.alarm_arm_automatic` treats this as already armed (success, no change). |
| 11037 | invalid user code | The code isn't a valid user code on the panel. |

### "PIN required to perform this action." / "Code must be numeric."

Enter your numeric alarm user code in the keypad dialog, or in the `code` field of an action.

### Thermostat shows a strange setpoint (for example 680°)

Versions before **0.1.5** sent thermostat setpoints to the panel multiplied by 10, so 68 °F
was stored as 680. Version 0.1.5 and later send whole degrees, and show any oversized stored
value correctly (680 is shown as 68.0).

To fix it, update and change the setpoint once. The panel then stores the correct value.

### Entities are unavailable

Check the **Panel ready** diagnostic sensor. If it says `disconnected`, the integration has
lost its session with the panel and is reconnecting. Make sure the panel is powered and
reachable on the network. Brief drops during thermostat changes are a
[known issue](#known-issues) and recover by themselves.

The integration reconnects automatically, with a delay that starts at 2 seconds and doubles up
to 60 seconds (about 72 s with jitter) between attempts. It refreshes everything from the panel, and
entities come back shortly after the panel reconnects.

While entities are unavailable, Home Assistant itself skips them when you call an entity
action (for example `light.turn_on`, `lock.unlock` or `alarm_control_panel.alarm_disarm`):
the call returns without an error, but nothing is sent to the panel. This is standard Home Assistant
behavior for every integration, not something this integration can change. In
automations, check the entity's state first (or use a condition on it) if you need to know
the action ran. The integration's own actions, `elke27.alarm_arm_automatic` and
`elke27.zone_bypass`, do report an error when the panel is not connected.

To trace a call that seemed to do nothing, look in the Home Assistant log. When the link
drops, the integration logs one `WARNING` line, `Panel connection lost`; that is the line to
look for. Home Assistant *may* also log "Referenced entities … are missing or not currently
available", but it does not always: in Home Assistant 2026.1.3, `entity_service_call`
silently skips entities that are registered but unavailable. A disarm or other entity
action sent during that window returns success (HTTP 200 from the REST API) without reaching
the panel.

If a command fails with *"The panel did not respond in time; the command may not have been
applied."* or *"Lost connection to the panel; the command may not have been applied."*, the
connection is being checked and will be re-established automatically. Check the device's
state before retrying.

### Zones still bypassed after a failed automatic arm

- **Rollback failed:** if an un-bypass fails, a Repairs issue and the event
  (`still_bypassed_zone_ids`) list the zones that are still bypassed. Rollback runs once and
  is not retried. Check the panel, then un-bypass them with `elke27.zone_bypass` and
  `bypass: false`.
- **Uncertain arm result** (`stage: arm_uncertain`, `outcome: unknown`): after a timeout or
  dropped connection, the bypasses are deliberately left in place, because the area may be
  armed. Check the panel. If the area is armed, there's nothing to do. If it isn't, un-bypass
  the listed zones. With nothing bypassed there is no Repairs issue, only the error and the
  event.
- **Cancelled by a disarm** (`stage: cancelled`): if the area never armed, the listed zones may
  still be bypassed. Clear any that are.

### Zones no longer on the panel

An entity loaded by the integration is `unavailable` only while the panel link is down or
the integration isn't ready. An existing entity whose zone changed to `UNDEFINED` also
shows as `unavailable` after the integration reloads, because the integration doesn't load
that zone (see [Known issues](#known-issues)). When the panel stops reporting a zone, for
example an unused zone your installer removed, Elk E27 notices the next time it connects
to the panel. The same applies to areas (alarm control panels), outputs (switches),
lights, locks and thermostats (climate). Elk E27 disables the entity, so it no longer
shows as `unavailable`, logs one `WARNING` per kind listing the numbers, for example
*Outputs no longer on the panel, their entities are disabled: 3*, and raises one issue
under **Settings → System → Repairs**, *Elk E27 entities no longer on the panel*. The
issue itself doesn't list the entities; they are listed only on the confirmation screen of
its fix flow. Diagnostics list the numbers by kind under `not_on_panel`, and the `WARNING`
log lists the numbers of the entities it just disabled. Nothing is deleted on its own.

Before the panel sends the complete list for a kind (areas, zones, outputs, lights, locks
or thermostats), entities of that kind are still created from the current panel data, but
no existing entity of that kind is disabled or enabled again. Once the panel has sent a
kind's complete list, an item whose number isn't in that list gets no new entity, even if
the panel reports the item itself, and the integration disables or re-enables existing
entities of that kind to match the list. An entity whose item the panel hasn't sent yet in
that connection, or a thermostat whose mode isn't known, shows `unknown`, never a made-up
state such as `off`.

- **To delete them:** open the issue to show its confirmation screen. Only this screen
  lists the entities that will be deleted. Select **Submit** to delete only those, along
  with their history link. You can also delete such an entity directly in Home Assistant,
  instead of through the Repairs issue. The confirmation screen then no longer lists it,
  and the issue closes once none are left.
- **To keep them:** close the issue's screen. The entities stay disabled, with any names,
  areas and settings you gave them.
- **If you enable one again** while the panel still leaves it out, Home Assistant reloads
  the integration about 30 seconds later, and the new session disables it again with
  another `WARNING`. This is expected. Add it back on the panel instead, or delete the
  entity through the issue.
- **If it comes back on the panel,** its entity is turned back on the next time the panel
  connects, but only if the integration disabled it. The Repairs issue no longer includes
  it on its confirmation screen, and clears once no such entities remain. Home Assistant
  reloads the integration shortly after to show it again.

An entity you disabled yourself is never changed, whether the panel reports it or not.
Nothing changes while the panel is disconnected or still loading, so a dropped link never
disables an entity. An area device can be deleted from its device page only after the panel
has connected and sent its complete list of areas, and only if that list leaves the area
out.

### Entities are stuck, missing or stay unavailable

**Reload the integration** (**Settings → Devices & services → Elk E27 Alarm Engine Integration → ⋮ → Reload**). This
reconnects and recreates the entities from the panel. If the link keys were rejected, the
reload also brings up the re-link prompt.

### Light state updates late

Normal for some dimmers: the state is re-read about 3 seconds after a change.

### Debug logging

To capture logs from both the integration and the library, add this to `configuration.yaml`
and restart:

```yaml
logger:
  default: warning
  logs:
    custom_components.elke27: debug
    elke27_lib: debug
```

The **Enable debug logging** button on the integration page only covers
`custom_components.elke27`. Use the YAML above if you also need the library's logs, which is
usually the case for connection problems.

> **Before sharing logs, check them for alarm user codes, IP addresses and other sensitive
> information.**

### Diagnostics

Go to **Settings → Devices & services → Elk E27 Alarm Engine Integration**, open the **⋮** menu on the entry and choose
**Download diagnostics**.

- The download contains the panel snapshot, with sensitive values redacted by the library.
- Host, panel MAC, unique ID and client ID are redacted; link keys are never included.

Attach it to bug reports.

---

## FAQ

**What's the difference between the access code, the passphrase and my user code?**
The access code and passphrase are linking credentials from your installer, used once at
setup. Your user code (PIN) is what you enter to arm, disarm or bypass.

**Why don't I see arm night?** Arm night sends Stay Instant and needs application firmware
**0.0.5.37** or later. If the version is older or unknown, the Arm night action is not shown.
If firmware is new enough but Stay Instant is off for the area, Arm night appears but the
command fails with an error asking you to enable Stay Instant in panel settings.

**I armed away, but it shows armed home.** That's the panel's auto-stay: no entry/exit zone
opened during the exit delay. `elke27.alarm_arm_automatic` cancels auto-stay.

**Does this need the cloud?** No. Everything is local.

**What happens if I disarm while an automatic arm is running?** The disarm wins. It's sent
right away, and once it's sent, the automatic arm stops, unless the panel definitively
refuses the disarm (for example a wrong code). A refused disarm, or one that's never sent
(missing code, panel not connected), lets the automatic arm continue. See
[`elke27.alarm_arm_automatic`](#elke27alarm_arm_automatic).

<!-- ha-marketplace:exclude-start -->
**Why can't I find it in the Marketplace?** It isn't in the default Marketplace
catalog yet. Open **Settings → Marketplace**, select **Add from link**, enter
`https://github.com/ElkProducts/Elk-E27`, and select **Add**. Then open the
repository and select **Install**. A first install opens setup without a restart. See
[Installation](#installation). Add only the official Elk Products repository,
not the development repository as well.
<!-- ha-marketplace:exclude-end -->

**Does it retry if something fails?** It keeps reconnecting after a dropped connection, but a
single command or a refused request is not retried. See [Retries and errors](#retries-and-errors).

**Can I bypass a zone?** Yes, one or more, with [`elke27.zone_bypass`](#elke27zone_bypass).
Disarming an armed area clears bypasses.

**Can I control a garage door?** Not in this release. Garage door covers are left out until opening and closing a real door has been verified on hardware; see
[Garage doors](#garage-doors).

**Does it support Celsius?** For display, yes: Home Assistant converts. The panel works in
whole °F, so setpoints you set in °C are rounded.

---

## Glossary

- **Area**: a partition of the panel, armed and disarmed on its own. One alarm panel entity each.
- **Away / Stay (Home)**: the E27's main arming modes. Stay leaves interior zones unarmed.
- **Stay Instant (Night)**: arm night (`armed_night`) from Home Assistant when application
  firmware is **0.0.5.37** or later and night arm is supported for the area.
- **Auto-stay**: the panel switches Away to Stay if no entry/exit zone opens during the exit delay.
- **Exit delay**: time to leave after arming before the area is fully armed.
- **Bypass**: tell the panel to ignore a zone until the area is disarmed.
- **Linking / link keys**: the one-time pairing of Home Assistant with the panel; the panel
  issues link keys that the integration stores.

---

## Upgrading

### To 0.8.0

This release requires Home Assistant 2026.12.0 or newer; on older versions the Marketplace or
HACS won't offer the update. Update in the Marketplace or HACS and restart Home Assistant. No
re-link, no delete and re-add. Entity IDs stay the same. Update any automation or script in
which `elke27.alarm_arm_automatic` or `elke27.zone_bypass` targets the Elk E27 panel device:
both actions now fail with a validation error for that target. For
[`elke27.alarm_arm_automatic`](#elke27alarm_arm_automatic), target the alarm control panel
entities or area devices of the areas you want to arm. For
[`elke27.zone_bypass`](#elke27zone_bypass), target the zone entities (`binary_sensor.*`) of
the zones you want to bypass. Home Assistant areas, floors and labels still work as targets
for both actions. If a call combines the panel device with other targets, or uses an older
composite device ID that includes the panel device, the whole call is refused. See
[Panel device targets](#panel-device-targets) for these rules and the two cases that keep
their previous behavior. This release uses `elke27` 0.8.1, which is installed with the
update. A zone the panel no longer reports is disabled and gets a Repairs issue, and is
re-enabled if the panel reports it again (unless you disabled it yourself); see
[Zones no longer on the panel](#zones-no-longer-on-the-panel). The `cover` (garage door)
platform is still left out until opening and closing a real garage door has been verified
on hardware. See [Garage doors](#garage-doors).

### To 0.7.0

Update in the Marketplace or HACS and restart Home Assistant. No re-link, no delete and
re-add. Entity IDs stay the same. Your automations and dashboards keep working. This release
uses `elke27` 0.8.0, which is installed with the update. `elke27.alarm_arm_automatic` can
now return optional response data listing the zones it bypassed; see
[Response data](#response-data-zones-bypassed-while-arming). The `cover` (garage door)
platform is still left out until opening and closing a real garage door has been verified
on hardware. See [Garage doors](#garage-doors).

### To 0.6.0

Update in the Marketplace or HACS and restart Home Assistant. No re-link, no delete and
re-add. Entity IDs stay the same, except for garage door covers. This release uses `elke27`
0.7.0, which is installed with the update. The `cover` (garage door) platform is left out
until opening and closing a real garage door has been verified on hardware. If you upgrade
from 0.2.1 through 0.5.3, existing garage door cover entities are no longer provided and
show as unavailable; remove them if you no longer want them, and check any automations or
dashboards that used them. See [Garage doors](#garage-doors).

### To 0.5.3

Update in the Marketplace or HACS and restart Home Assistant. No re-link, no delete and
re-add. Entity IDs stay the same. Your automations and dashboards keep working. This release
still uses `elke27` 0.6.0. If you set a zone's "Show as" type, the zone now shows Home
Assistant's own icon for that type, and the icon changes when the zone opens or closes. To
set it, go to **Settings → Devices & services → Entities**, open the zone, select the gear
icon, and pick a type under **Show as**. Zones without a "Show as" type keep their own icons.
If you picked your own icon for the zone, that icon still wins. Clear it in the same
settings dialog to get the open/closed icon.

### To 0.5.2

Update in the Marketplace or HACS and restart Home Assistant. No re-link, no delete and re-add. Entity IDs
stay the same. This release still uses `elke27` 0.6.0. It is a documentation-only update with
no behavior change: links point at the renamed ElkProducts/Elk-E27 and mitchmitchell/Elk-E27
repositories, and the README section about a possible built-in version was removed.

### To 0.5.1

Update in the Marketplace or HACS and restart Home Assistant. No re-link, no delete and re-add. Entity IDs
stay the same. This release still uses `elke27` 0.6.0. Multi-zone bypass now rolls back and
reports every exit, including a timeout after the panel already applied the change, and the
same unknown-outcome case is fixed for Arm automatic. Zone messages use the zone's name
and number, and automatic arming failures (including rollback summaries) are shown as
Repairs issues. Bugs and feature requests now go to the official ElkProducts issue tracker.
Development work and pull requests stay on mitchmitchell/Elk-E27.

### To 0.5.0

Update in the Marketplace or HACS and restart Home Assistant. No re-link, no delete and re-add. Entity IDs
stay the same. This release still uses `elke27` 0.6.0. If an arm command may or may not
have reached the panel, the error is now the same for away, stay and night. Bypassing
several zones at once now checks each target first (entity, zone and code format only).
If a later command fails, it rolls back the changes it confirmed, and any zone it could
not restore is normally listed in the error. After a refused bypass (a rejected or
missing code, or a condition such as the zone not being ready or not bypassable),
unrestored zones are listed on the Repairs issue, not in the error; check Repairs
rather than relying on the error to identify zones left changed. This replaces the old
persistent notification. A timeout, unacknowledged write or other panel error is
reported in the error only. A zone whose write timed out after the panel applied it is
not rolled back or listed, and an unexpected error while rolling back can
stop the loop without listing zones; those cases are fixed in 0.5.1. The integration
now ships its own icon and logo.

### To 0.4.0

Update in the Marketplace or HACS and restart Home Assistant. No re-link, no delete and re-add. Entity IDs
stay the same. This release installs `elke27` 0.6.0 automatically. An area in Stay Instant
now shows `armed_night` instead of `armed_home`, so check automations that relied on
`armed_home` for Stay Instant. Arm night needs panel application firmware 0.0.5.37 or
later.

### To 0.3.2

Update in the Marketplace or HACS and restart Home Assistant. No re-link, no delete and re-add. Entity IDs
stay the same. This release installs `elke27` 0.5.1 automatically.

### To 0.3.1

Update in the Marketplace or HACS and restart Home Assistant. No re-link, no delete and re-add. Entity IDs
stay the same. This release installs `elke27` 0.5.0 automatically.

If you set debug logging on a library sub-logger by name (for example
`elke27_lib.session`), use the new module names (`elke27_lib.session_thread`, and so
on). `elke27_lib: debug` still covers all library loggers.

### To 0.3.0

Update in the Marketplace or HACS and restart Home Assistant. No re-link, no delete and re-add. Entity IDs
stay the same. This release installs `elke27` 0.4.0 automatically.

Check automations that test for `disarmed`. An area can now show `unknown` (the panel
did not report an arm mode) or `armed_vacation` (armed in Vacation mode at the panel)
where 0.2.1 showed `disarmed`. See [Alarm control panel (areas)](#alarm-control-panel-areas).

Upgrading from 0.1.x still follows the 0.2.1 path first (one re-link). This release does
not change that path.

### To 0.2.1

> [!IMPORTANT]
> **Upgrade in place, one re-link.** From any 0.1.x, update to 0.2.1 in the Marketplace
> or in HACS, restart Home Assistant, then enter your access code and passphrase once on
> the **Reconfigure panel** card.
> Do **not** delete the integration. Your entity IDs, registry IDs, names you set, icons,
> areas, labels, disabled and hidden state, automations, dashboards and history are kept.

1. **Take a full Home Assistant backup first** (Settings → System → Backups, include the
   database) and keep a copy off the machine. **Restoring that backup is the only way to roll
   back to 0.1.x**: there is no downgrade, and 0.1.x refuses to load an upgraded entry.
2. Update in the Marketplace or HACS and restart Home Assistant. Home Assistant shows the re-link in two places:
   an attention-required card for the integration under Settings → Devices & services, and a
   "Reauthentication is needed" entry in Repairs. Open either one to get **Reconfigure panel**.
3. Enter the access code and passphrase. This links Home Assistant to the panel again with a
   new client ID; the panel's Network Devices list gets a new entry, and you can remove the
   old 0.1.x one there when you like.
4. Done. On that first start the integration rewrites its unique IDs and moves the panel
   device to the new identity before any entity loads. It is all or nothing: if anything
   conflicts (for example entities left over from a 0.2.0 trial), nothing is changed, a
   **Elk E27 upgrade blocked** Repairs issue lists the conflicts, and the entry waits. Open it
   to delete the listed leftovers (after a confirm screen) and retry; it then completes.
   Entities left over as duplicates from very old versions are listed in a Repairs issue and
   left untouched for you to delete. See
   [Upgrade problems shown in Repairs](#upgrade-problems-shown-in-repairs).

Action targets: `elke27.alarm_arm_automatic` and `elke27.zone_bypass` must target the area
device (or an alarm panel or zone entity), not the panel device. Since each area is now its own
device, an automation that targeted the panel device needs to target the area device instead.
A zone with no panel area stays on the panel device, so target it by its zone entity. A call
that names the panel device as a `device_id` fails with an error that says what to target,
and nothing is armed or bypassed.

What changes: each area the panel reports is now its own device, and its alarm panel and
zones sit under it, named after the area (for example "Main House Front Door"). Entity IDs
do not change, so only dashboard captions that show friendly names look different. Alarm
panels and zones that took their area from the panel device keep that area. If you want the
old displayed names back, `scripts/restore_entity_names.py` renames entities from a saved
list (dry run by default, with undo; see its `--help`). It reads an `entity_id,name` CSV, or
with `--from-markdown` the Markdown names table saved before the upgrade (one row per entity
with `entity_id` and `displayed name (friendly_name)` columns). A registry name replaces
the whole displayed name, so by default each entity gets its exact old displayed name (device
name plus zone name, e.g. "<device> Front Door"); `--original-name` uses the bare name
("Front Door") instead.
`--apply` saves an undo map listing every planned rename before the first write, refuses to
overwrite an existing map unless you pass `--force`, and never deletes the map, even if it
fails part way (for example when the connection drops). `--undo` sets each entity back to its
old name and skips any that already match, so it is safe to re-run; only a successful
`--undo --apply` removes the map.
`--to-csv names.csv` only converts the table, without connecting:

```bash
scripts/restore_entity_names.py --from-markdown names.md --to-csv names.csv
HA_TOKEN=... scripts/restore_entity_names.py --url ws://homeassistant.local:8123 names.csv
HA_TOKEN=... scripts/restore_entity_names.py --url ... names.csv --apply --map applied-map.json
HA_TOKEN=... scripts/restore_entity_names.py --url ... --undo applied-map.json --apply
```

Already on 0.2.0 (deleted and re-added)? Nothing changes for you. Went from 0.1.x to 0.2.0 by
mistake? Don't delete the entry: update to 0.2.1 and re-link. Requires elke27 0.3.15, which
Home Assistant installs for you.

### To 0.2.0

0.2.0 has no in-place upgrade from 0.1.x. **Go from 0.1.x straight to
[0.2.1](#to-021)**, which upgrades in place with one re-link. If you did install 0.2.0 over
0.1.x, the entry shows "This entry was created before the client ID existed, or its client ID
is invalid." Don't delete it: reinstall the 0.1.x you had (0.2.0 doesn't change the entry) or update to
0.2.1 and re-link.

Each area appears as its own device, with its zones under it; the area's alarm panel is
named after the area, and zones are named "<area> <zone>". Zones with no area and panel-wide
entities (outputs, lights, locks, thermostats, panel status) stay on the panel device. A new
0.2.0 install (not an upgrade) creates entity IDs from those names, for example
`alarm_control_panel.<area>`, and areas or zones with the same name get `_2`, `_3` IDs.
Requires elke27 0.3.14, which Home Assistant installs for you.
<!-- PENDING MITCH: Network Devices clean-up step -->
See the [0.2.0 release notes](docs/release-notes/v0.2.0.md).

### To 0.1.9

Update in the Marketplace or HACS and restart Home Assistant. No delete and re-add is needed from 0.1.8 or
0.1.8.1. Mostly internal cleanup (typed snapshots, strict typing). Config entry, device and
entity identity and entity names are unchanged compared with 0.1.8.1, and the legacy `pin`
cleanup on setup is the same as 0.1.8. One change may affect scripts: diagnostics no longer
include `snapshot_available`. Requires [elke27 0.3.13](https://pypi.org/project/elke27/0.3.13/).
Upgrading from **0.1.7** straight to 0.1.9: follow **To 0.1.8** below (delete and re-add;
config entry, device and entity identity change; installing over 0.1.7 without deleting
leaves duplicate `_2` entities). See the
[0.1.9 release notes](docs/release-notes/v0.1.9.md).

### To 0.1.8.1

**Upgrading from 0.1.7:** delete each Elk E27 entry first, then install 0.1.8.1 and add the
panel again (the 0.1.8 steps). Installing over 0.1.7 without deleting leaves duplicate
entities with a `_2` suffix.

Update in the Marketplace or HACS and restart Home Assistant. No delete and re-add is needed from 0.1.8: on the
first connect, the panel MAC from network discovery is stored and becomes the entry's unique
ID, unless the entry is keyed by a real panel serial, which it keeps (changing the address of
such an entry means deleting and re-adding it). Entity and device IDs stay on the config entry ID. See the
[0.1.8.1 release notes](docs/release-notes/v0.1.8.1.md).

### To 0.1.8

> **Upgrading from 0.1.7:** Delete each Elk E27 integration entry and add it again. There is
> no in-place migration. **Entity and device IDs may change**, so review and update
> **automations, scripts, and dashboards** that reference Elk E27 entities.

**Breaking changes — all 0.1.7 users must delete and re-add the integration.**

Remove each Elk E27 config entry under **Settings → Devices & services**, then add the panel
again with the same linking credentials.

- Entity unique IDs and device identifiers follow the panel **MAC address** when the panel
  reports one, otherwise the panel **hardware serial**, otherwise the **config entry ID**.
  **Panels today:** the panel's own messages carry no MAC, and current firmware reports a
  placeholder serial, which is ignored. The MAC seen during network discovery is not used for
  identity in 0.1.8 (0.1.8.1 adds it). Without a MAC or real serial, the config entry
  **`unique_id` stays unset**, setup dedupes
  on **host:port**, and devices and entities are keyed on the **config entry ID**. An IP change
  counts as a new panel: **re-link can't change the address** (it reuses stored host and port),
  so delete the entry and add it again at the new address.
- The integration's client ID used for E27 linking identifies Home Assistant, not the panel, and
  is never used as config or entity identity.
- **Entity unique IDs and entity IDs may change**; review dashboards, automations, and scripts
  after re-adding.
- **Requires** [elke27 0.3.12](https://pypi.org/project/elke27/0.3.12/) ([release notes](https://github.com/mitchmitchell/elke27/releases/tag/v0.3.12)) (#54). Reconnect policy (#53): auth failures
  during automatic reconnect start re-link once; three non-transport failures since the last
  successful connect (transport failures in between do not reset the count) can raise a
  **`reconnect_failed`** Repairs issue while retry continues.

### To 0.1.7

No identity or config breaking changes (unique IDs, entity IDs, settings kept). Behavior changes that may affect automations:

- **`elke27.alarm_arm_automatic` now arms with open zones.** It bypasses the open (faulted)
  zones in its area and arms immediately. In 0.1.6 it refused with *area not ready (error 11015)*.
  Automations that relied on that refusal **will now arm**. Add your own condition (for
  example the area's `ready` attribute) if you want the old behavior.
- **Disarming during an automatic arm can leave zones bypassed.** If you disarm before the
  area has armed, the call stops (`stage: cancelled`) and zones it already bypassed **stay
  bypassed**. Clear them with `elke27.zone_bypass` and `bypass: false`. Disarming an area that
  did arm clears its bypasses.
- **Commands while disconnected now fail.** Commands sent while the panel isn't connected
  **fail with an error** instead of appearing to succeed. Entities go unavailable during a
  disconnect and recover after the automatic reconnect.

Other changes:

- **Requires `elke27` 0.3.11** (installed automatically).
- Failed bypasses or arms are **rolled back** (once), except when the result is uncertain.
  Failures create a persistent notification and fire `elke27_arm_automatic_failed`.
- **Disarm always wins** over an automatic arm in progress.
- Panel error messages show the panel's real reason; codes must use the digits 0–9.

### To 0.1.6

Upgrading from 0.1.5 keeps your entities and their unique IDs. Check your automations for
these changes:

- **Requires `elke27` 0.3.10** (installed automatically).
- **Arm night removed.** The E27 has no night mode.
- **Area attributes:** `ready_status_display` and `trouble` were removed. `ready` and
  `ready_status` now report real values. Faulted-zone attributes cover only zones in that area.
- **Custom bypass** now bypasses only open zones in the target area, and won't arm if a bypass
  isn't acknowledged.
- **`elke27.alarm_arm_automatic`** doesn't bypass open zones in 0.1.6; an open zone makes it
  fail with error 11015. Bypassing (in the targeted area only) arrived in 0.1.7.
- **New:** `elke27.zone_bypass` action, panel error reasons and codes in error messages,
  thermostat current humidity, faster light state updates.

---

## Removal

1. Go to **Settings → Devices & services → Elk E27 Alarm Engine Integration**, open the **⋮** menu on the entry and
   choose **Delete**.
2. If you installed from the Marketplace, open **Settings → Marketplace**, open the
   repository, and choose **Uninstall** from the **⋮** menu. If you installed through
   HACS, open **HACS**, find **Elk E27 Alarm Engine Integration**, and choose **Remove**.
   Then restart Home Assistant. After a Marketplace uninstall, a repair can restart Home Assistant
   for you if the integration is still running.
3. If you installed manually, delete `<config>/custom_components/elke27` and restart.

---

## Releases and changelog

Release notes for each version are on the
[Releases page](https://github.com/ElkProducts/Elk-E27/releases). Library changes
are tracked in the [`elke27` repository](https://github.com/mitchmitchell/elke27).

---

## Support and contributing

- **Bugs and feature requests:**
  [open an issue](https://github.com/ElkProducts/Elk-E27/issues). Please include:
  - Home Assistant version, integration version and `elke27` library version
  - Panel firmware version
  - A diagnostics file and debug logs (check them for codes first)
  - The exact error text, including the error code
- Development work and pull requests stay on
  [mitchmitchell/Elk-E27](https://github.com/mitchmitchell/Elk-E27).
- **Library:** [mitchmitchell/elke27](https://github.com/mitchmitchell/elke27).
- **Contributing:** see [CONTRIBUTING.md](CONTRIBUTING.md).
  - The repo includes a VS Code dev container.
  - `scripts/setup` installs the development requirements.
  - `scripts/develop` starts a local Home Assistant with the integration loaded.
  - `scripts/lint` runs Ruff.

This is a community integration. It is not an official Home Assistant integration.

---

## License

MIT. See [LICENSE](LICENSE).
