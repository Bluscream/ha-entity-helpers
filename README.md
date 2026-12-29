<p align="center">
  <img src="docs/banner.png" alt="Entity Helpers: entities made from other entities" width="100%">
</p>

<p align="center">
  <a href="https://hacs.xyz/docs/faq/custom_repositories/"><img src="https://img.shields.io/badge/Marketplace-custom%20repository-41BDF5?logo=homeassistantcommunitystore&logoColor=white" alt="Marketplace custom repository"></a>
  <a href="https://github.com/Bluscream/ha-entity-helpers/releases"><img src="https://img.shields.io/github/v/release/Bluscream/ha-entity-helpers?include_prereleases&sort=semver" alt="Release"></a>
  <img src="https://img.shields.io/badge/Home%20Assistant-2026.12%2B-18BCF2?logo=homeassistant&logoColor=white" alt="Home Assistant 2026.12 or newer">
  <img src="https://img.shields.io/badge/python-3.14-3776AB?logo=python&logoColor=white" alt="Python 3.14">
  <a href="LICENSE"><img src="https://img.shields.io/github/license/Bluscream/ha-entity-helpers" alt="License MIT"></a>
  <br>
  <img src="https://img.shields.io/badge/type-helper-c2410c" alt="Helper">
  <img src="https://img.shields.io/badge/IoT%20class-calculated-2ea44f" alt="Calculated">
  <a href="https://docs.astral.sh/ruff/"><img src="https://img.shields.io/badge/lint-ruff%20ALL-D7FF64?logo=ruff&logoColor=black" alt="ruff"></a>
  <img src="https://img.shields.io/badge/types-mypy%20strict-2A6DB2" alt="mypy strict">
</p>

# <img src="custom_components/entity_helpers/brand/icon.png" alt="" width="40" align="top"> Entity Helpers

Home Assistant helpers that make **entities out of other entities**, set up in the UI without
templates:

| Helper | What it makes |
| :--- | :--- |
| [Failover entity](#failover-entity) | One light, switch or thermostat in front of several ways to reach the same device, tried in order. |
| [Combined sensor](#combined-sensor) | One value over several sensors (mean, median, min, max, range, sum, latest), leaving out stale and outlying readings. |
| [Slow PWM fan](#slow-pwm-fan) | A fan with a speed, made from a plain socket: on for the speed's share of each cycle. |
| [Running sensor](#running-sensor) | Whether an appliance is running, from its power or current, and how long its latest run took. |
| [Difference sensor](#difference-sensor) | One sensor minus another, such as room minus outdoor temperature. |
| [Attribute sensor](#attribute-sensor) | One attribute of an entity as a sensor of its own, such as a thermostat's current temperature. |

> [!NOTE]
> This integration was called **Entity Failover** up to version 0.4. See
> [Moving from Entity Failover](#moving-from-entity-failover).

## Failover entity

Puts **one entity in front of several ways to reach the same device**, tried in order. Your
dashboards and automations use the one entity; when the first route fails, the next one is
used, and you see which one is active.

```mermaid
flowchart LR
    A["Dashboard or automation"] --> F["Desk Lamp"]
    F -->|1| W["Wi-Fi light"]
    F -. "2: Wi-Fi fails" .-> B["Bluetooth light"]
    F -. "3: both fail, on/off only" .-> S["Socket it is plugged into"]
```

### What it is for

| Failover entity | Sources, in order |
| :--- | :--- |
| A Wi-Fi bulb that can also be reached over Bluetooth ([TP-Link Bluetooth](https://github.com/Bluscream/ha-tplink-ble)) | `light.desk_lamp_wifi` → `light.desk_lamp_bluetooth` |
| A device in a local and a cloud integration (localtuya and Tuya, say) | `light.ceiling_light_local` → `light.ceiling_light_cloud` |
| A lamp, with the socket it is plugged into as the last resort | `light.lamp` → `switch.lamp_socket` |
| A smart bulb behind a relay | `light.ceiling_light_local` → `light.ceiling_light_cloud`, power switch `switch.ceiling_relay` |
| A TV or radio, falling back to cutting or restoring its power | `media_player.tv` → `switch.tv_socket` |
| A thermostat in a local and a cloud integration | `climate.office_lan` → `climate.office_cloud` |

### How it works

**State.** The entity shows the first source that is not unavailable or unknown. The
`active_entity_id` attribute names it; `sources` lists them all in order.

**Commands.** Each command goes to the first source that can carry it out. A source is
passed over when it

- raises an error,
- does not answer within the **command timeout** (45 s by default, enough for a Bluetooth
  connection), or
- with a **confirmation timeout** set, does not show the new on/off state in time; this
  catches devices that accept a command and do nothing.

The last failover and its reason are in the `last_failover` attribute and the log. When
every source fails, the error lists each source and why.

**After a failure.** A source that just failed a command is passed over for 5 minutes, or
until its state changes: the entity shows the source that did the work, and the next command
goes there first instead of waiting out the same timeout again. If a source timed out but
may still act late (some integrations cannot cancel a command already sent), the entity puts
the commanded on/off state back once if the device flips away from it within twice the
command timeout. When several on/off commands queue up behind a slow one, only the newest is
carried out.

**On and off.** Lights, switches and the like are on when their state is `on`; media players
when they are on, playing, paused, idle or buffering. A device that goes `unavailable` when
switched off (many TVs) counts as off. Sources whose state is `unknown`, such as optimistic
switches after a restart, still take commands.

**Limits.** The confirmation check cannot tell a stale state from a fresh one: a source that
already shows the target state counts as confirmed. When the command falls back to an on/off
source, brightness and colour are dropped (logged).

**Types.** The first source decides the type: a light, a thermostat, or a switch for
anything else that turns on and off. A light or switch can use any on/off entity (switch,
light, input boolean, fan, media player, siren, humidifier) as a later source; through
those, only on and off get through, without brightness or colour.

**Controls.** A light offers the colour modes and colour temperature range all its light
sources share; a thermostat the modes, target range and step all its thermostats share, with
each thermostat's step converted to Home Assistant's unit. When a source starts reporting or
changes what it supports, the shared controls are worked out again and the entity reloads.

**Power switch.** A device behind a relay or socket gets that as its optional power switch.
While none of its sources is reachable and the power switch is off, the entity shows the
device as **off** rather than unavailable. Turning it on switches the power on, waits (30 s
by default) for a source to come up and then sends the full command there, with brightness
and colour; if none comes up in time, the device stays on without them. The power switch is
also the last resort for turning off. Its settings can be changed while the device is off.

**Device.** Each failover entity is its own device, named after it and placed in the first
source's area when it is created. It shares its sources' and its power switch's hardware connections (MAC and
Bluetooth addresses) and device identifiers, so their devices are listed under **Linked devices**
on its page.

**Loops.** A source that leads back to the failover entity itself, such as a group or
template containing it, fails at once with an explanation instead of waiting for the
timeout, and the next source is tried.

> [!TIP]
> For thermostats we recommend [Better Thermostat](https://better-thermostat.org/). It
> controls one or more thermostats of a room together with an external temperature sensor
> and window sensors, and calibrates them. Failover thermostats still work here; the setup
> points to Better Thermostat before creating one.

Sources of the entity's own type (the lights of a failover light, say) must be available
during setup, so their shared controls can be read; on/off sources may be offline.

### Options

| Option | Default | What it does |
| :--- | :--- | :--- |
| Sources, in order | as set up | The entities tried for each command, first to last. Drag to reorder. |
| Power switch | none | A relay or socket in front of the device, see above. |
| Power-on wait | 30 s | How long a device gets to boot after its power switch is switched on. |
| Command timeout | 45 s | How long a source gets to accept a command before the next one is tried. |
| Confirmation timeout | 0 (off) | After turning a source on or off, wait this long for it to show the new state, otherwise try the next source. |

**Configure** on the integration entry changes the sources, their order and the timeouts.
**Reconfigure** in the entry's menu changes only the sources.

## Combined sensor

Combines **several sensors into one value**, like Home Assistant's
[combine](https://www.home-assistant.io/integrations/min_max/) and sensor group helpers, with
what those lack for getting a reliable reading out of several sensors:

| | Combine helper | Sensor group | Combined sensor |
| :--- | :---: | :---: | :---: |
| Mean, median, min, max, range, sum, latest | ✅ | ✅ | ✅ |
| Rounding | ✅ | display only | ✅ |
| Hide the members | ❌ | ✅ | ✅ |
| Convert units (°F and °C members) | ❌ | ❌ | ✅ |
| Leave out sensors that stopped reporting | ❌ | ❌ | ✅ |
| Leave out readings far from the others | ❌ | ❌ | ✅ |
| Weight per sensor (mean and median) | ❌ | ❌ | ✅ |
| Offset per sensor | ❌ | ❌ | ✅ |
| Minimum number of usable sensors | ❌ | all or one | ✅ any |
| Shows which sensors were used and why others were not | ❌ | ❌ | ✅ |

- **Units.** The result is in the first usable sensor's unit; others are converted into it,
  and sensors whose units cannot be converted are refused during setup. *Range* over
  temperatures is a temperature difference (`temperature_delta`).
- **Left out:** sensors that are unavailable or not a number; with **Leave out after no report
  for** set, sensors that have not reported for that long, even if they still show a value;
  with **Leave out when this far from the median** set and three or more readings, readings
  further than that from their median. The `used` and `excluded` attributes list them, with
  the reason (`unavailable`, `stale`, `outlier`, `unit`).
- **Minimum sensors.** While fewer sensors can be used, the combined sensor is unavailable.
- **Weights and offsets.** Tick *Set a weight and offset per sensor* to set them on a second
  page. A weight says how much a sensor counts in the mean and median (2 counts twice, 0 not
  at all); an offset is added to its value, to correct one that reads high or low.
- **Hide the sensors** hides the members the way a group does; they are shown again when the
  option is turned off or the combined sensor is deleted.

With two sensors the median equals the mean; the median only leaves out an odd reading from
three sensors on.

## Slow PWM fan

Turns a **plain socket or switch into a fan with a speed**. Each cycle, the switch is on for
the speed's share of it: at 25 % of a 60-minute cycle, 15 minutes on and 45 off. Useful for
a fan, a dehumidifier or a pump that should only run part of the time.

- **100 %** keeps the switch on, **off** (or 0 %) keeps it off; turning on again resumes the
  last speed.
- **Speed changes** take effect in the running cycle: a higher speed lengthens the current on
  phase rather than starting over. Coming from 100 %, a new cycle starts.
- **Restarts.** The phase and when it started are restored, so the cycle continues where it
  was; after a long downtime a fresh cycle starts.
- **Shortest on or off time.** Phases shorter than this are skipped to spare the relay: at
  very low speeds the switch stays off, at very high speeds on.
- **Longest run and shortest pause.** For a device that must cool down, e.g. 10 minutes on and
  5 off: they hold at any speed, even at 100 %. Where a run would be too long, the whole cycle
  gets shorter, so 50 % still means half the time. Turning the fan off and on doesn't skip the
  pause. Off by default.
- **Stop after.** The fan turns itself off for good this long after it was turned on, instead
  of starting the next cycle. Off by default.
- **Switched directly.** The fan stands for the device: switching the socket itself off or on,
  by its button or by an automation, turns the fan off or on too, about 10 seconds later.
- **Unreliable switch.** A command the switch doesn't follow is repeated. When it comes back
  from being unavailable, it is put into the current phase, or switched off if the fan was
  turned off meanwhile.
- **Hide the switch** so only the fan shows (on by default). It is shown again when the option
  is turned off or the fan is deleted.
- The `phase`, `next_change`, `on_minutes`, `off_minutes` and `stop_at` attributes show what it
  does.

This replaces the usual template fan + input number + looping script combination.

## Running sensor

A **binary sensor that tells whether an appliance is running**, from a sensor of its power or
current. It only shows the state; it does not switch anything.

It is running once the reading has been above one limit for a while, and no longer running once
it has been below a second, lower limit for a while. In between, the state stays as it is. The
attributes `started`, `finished` and `duration` (in seconds) describe the latest run; it starts
and ends when the reading crosses the limit, not when the delay is over.

**Without a reading** the last state is kept for a few minutes, then the sensor is unavailable.
A dropout never ends a run; a sensor stuck on an old value cannot be noticed. The very first
reading decides at once, and between the limits it leaves the state unknown. State and run survive a restart of Home Assistant. If the appliance
finished during a long outage, the run ends when the reading is back.

| Option | Default | What it does |
| :--- | :--- | :--- |
| Power or current sensor | | The sensor to watch. |
| Running above / Not running below | | The two limits, in the sensor's unit. |
| Running after | 0 s | How long the reading must stay above its limit. |
| Not running after | 30 s | How long it must stay below its limit; longer than the longest pause within a run. |
| Keep the state without a reading for | 5 min | After that the sensor is unavailable. |

Values that worked with real appliances (yours will differ):

| Appliance | Running above | Not running below | Not running after |
| :--- | :--- | :--- | :--- |
| TV | 60 W | 30 W | 30 s |
| Washing machine | 15 W | 5 W | 3 min |
| Dishwasher | 5 W | 2 W | 30 s |
| Microwave, socket reporting every 32 s | 500 W | 100 W | 90 s |

For a "finished" message, trigger on a change from `on` to `off`.

## Difference sensor

Shows the **first sensor minus the second**, for example how much warmer a room is than the
spot by its door, or indoor than outdoor.

- **Units.** The result is in the first sensor's unit. When the second uses another unit of
  the same kind (°F against °C, W against kW), it is converted first; units that cannot be
  converted are refused during setup.
- **Device class.** The first sensor's, except that two temperatures give a
  *temperature difference* (`temperature_delta`), which converts correctly between °C and °F.
  The state class is *measurement*, so the sensor gets statistics and graphs.
- **Unavailable sources.** While either sensor is unavailable, unknown or not a number, the
  difference is unavailable too, instead of counting the missing one as 0.
- **Options.** *Always positive* shows the size of the difference without its sign;
  *decimal places* rounds it.

Sensors, numbers and input numbers can be used. The sensor appears on the first sensor's
device. **Configure** changes both sensors and the options.

## Attribute sensor

Shows **one attribute of an entity as a sensor of its own**, so it can be graphed, used in a
[combine](https://www.home-assistant.io/integrations/min_max/) or group helper, or compared in
a difference sensor. Setup first asks for the entity, then lists its attributes.

- **Unit, device class and state class** can be set. Leave all three empty and they are filled
  in for well-known attributes: a thermostat's or weather entity's temperatures, humidity,
  battery level, pressure, wind speed.
- **Numbers and text.** With a unit, device class or state class set, the sensor is numeric and
  values that are not numbers show as unknown. Without them, any value is shown as text (lists
  joined with commas, cut at 255 characters).
- **Unavailable sources.** While the entity is unavailable or lacks the attribute, the sensor is
  unavailable.

The sensor appears on the entity's device. **Configure** changes the attribute and how it is
shown.

## Installation

Requires **Home Assistant 2026.12.0** or newer.

1. Add this repository as a custom repository in the Marketplace (category: integration),
   install **Entity Helpers** and restart Home Assistant.
2. Go to **Settings → Devices & services → Add integration → Entity Helpers** and choose the
   helper to create.

## Moving from Entity Failover

Version 0.5 renamed the integration from Entity Failover (`entity_failover`) to Entity Helpers
(`entity_helpers`). Home Assistant treats a renamed integration as a new one, so the failover
entities have to be moved once:

1. Install Entity Helpers next to Entity Failover and restart Home Assistant.
2. **Add integration → Entity Helpers → Move the entities made with Entity Failover.** Each
   failover entity is recreated here and the old one removed. It keeps its entity ID, name,
   icon, area, aliases and labels, and its device keeps its area, name and labels, so
   automations, scripts and dashboards keep working. Sources, power switch and timeouts carry
   over.
3. Uninstall Entity Failover and restart.

Entity history recorded under the old integration stays with the entity ID.

## Development

Tests start a real Home Assistant instance, so they check the installed release rather than
the one the pytest-homeassistant-custom-component harness pins.

```bash
python -m pip install homeassistant==2026.12.0 pytest pytest-asyncio ruff mypy
ruff format --check . && ruff check . && mypy custom_components
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -p asyncio
```

The icon, logos and banner are drawn as SVG in `docs/`; Home Assistant reads the PNGs from
`custom_components/entity_helpers/brand/`. Re-render them with `resvg` on the PATH:

```bash
python scripts/render_brand.py
```

## Credits

Started as a fork of [Entity Proxy](https://github.com/meshaabi/ha-entity-proxy) by
meshaabi, which pairs one preferred and one fallback entity of the same type.

## License

MIT.
