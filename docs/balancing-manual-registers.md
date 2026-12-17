# Balancing manual registers with the room sensors

If your vents or registers are opened and closed by hand, some rooms end up colder than the rest of the house in
winter and warmer in summer. Climate Advisor's room sensors can show you which ones, and by how much, so you know
which register to adjust.

**Radiators and underfloor heating.** This guide is about hand-set registers and vents (forced air). If the zone's
**Heating system** setting (Configure → Core Settings) is radiators or underfloor, there is no register to open: the
same offsets mean the room's radiator or floor-loop valve should be turned up or down a little, and the dashboard's
Rooms panel says so for the heating season ("Turn this room's radiator or floor-loop valve up a little"). The zone's own
setting decides this; Climate Advisor never guesses it. Cooling advice keeps the register wording (such homes rarely
have ducted cooling). The thresholds, the 6-hour minimum and the rule of changing one or two at a time are the same. To have smart radiator valves or floor-loop actuators follow the room sensors automatically, see [Smart radiator valves and floor-loop actuators](room-radiator-valves.md); each demand sensor's `heating_system` attribute (`forced_air`, `radiators` or `underfloor`) says which kind of zone it is.

**Climate Advisor never moves a register, vent or damper.** Everything here is advice you read and act on yourself.
The pieces below are standard Home Assistant helpers, templates and cards; none of them change how Climate Advisor
controls the house.

You need at least one room added under **Configure → Rooms** (see [rooms-spec.md](rooms-spec.md) for what a room is
and how it is checked). The room sensors appear after you reload the zone when Home Assistant asks you to (the
"reload needed" repair notice). Each zone has its own room list; repeat this for each zone.

If you would rather not build these yourself, the **Rooms** panel on the Climate Advisor dashboard's Analysis tab shows the same offsets (room minus main sensor, only while the system heats or cools, over the last 7 days) and the hours observed. Since 1.0.56 its hints use a different measure: how far each room sits from its own target between heating and cooling runs over the last 7 days (0.5 °F or 0.3 °C or more below: open the register more; above: close it a bit; 6 hours needed). A room that drifts between runs needs a register change even when its offset while the system runs looks fine. The panel also warns when the change could overheat or overcool the room while the system runs (its offset while heating or cooling is already 1.5 °F or 0.8 °C the other way). It appears for any zone with rooms, needs no templates or helpers, and is advice only: Climate Advisor never moves a register or a valve.

## What the room sensors tell you

Each room gets a **comfort demand** sensor and a **comfort delta** sensor (the delta sensor is disabled by default).

Comfort demand shows "Heat needed", "Cool needed" or "Satisfied" in the interface (the underlying values, which
automations and templates see, are `heat_needed`, `cool_needed` and `satisfied`). It says whether the room is outside
the comfort band Climate Advisor holds the zone to right now, with some hysteresis so it does not flip back and forth.

Comfort delta is how far outside the band the room is (0 inside it). The demand sensor carries the same number as its
`delta` attribute, so you can leave the delta sensor disabled.

The demand sensor's `offset_from_main` attribute is the room's temperature minus the zone's main indoor sensor, in your
zone's unit. A room that reads 2 °F below the main sensor shows `-2.0`. It is empty when either reading is missing,
when the main reading looks implausible (outside 40 to 110 °F) or when the main sensor has been silent for 12 hours.

Its `heating_system` attribute is the zone's own Heating system setting (`forced_air`, `radiators` or `underfloor`; a zone from before the setting reads `forced_air`).

Its `zone_hvac_action` attribute is what the thermostat reports it is doing: `heating`, `cooling`, `idle` and so on.

Demand says whether a room is uncomfortable right now. For balancing you want how a room compares with the main
sensor while the system runs, averaged over several days; the steps below build that from `offset_from_main` and
`zone_hvac_action`.

Entity ids follow the zone and room names: a room "Office" in a zone "Living Room" gives
`sensor.living_room_office_comfort_demand`. Check the real id under **Settings → Devices & services → Entities**
(search for "comfort demand") and use that wherever the examples below show one.

## How to read the offset

During heating, the zone's main indoor sensor (your configured indoor sensor, or the thermostat's own reading) is the reference. If the main sensor is in the hallway
and the office averages 2 °F cooler than the hallway while the furnace runs, the office is not getting enough
warm air.

| While heating, the room is on average | What it means | What to do |
|---|---|---|
| 1.5 °F (0.8 °C) or more **below** the main sensor | Getting less heat than the rest of the house | Open its register a bit more |
| 1.5 °F (0.8 °C) or more **above** the main sensor | Getting more heat than it needs | Close its register a little |
| Within 1.5 °F (0.8 °C) | Balanced | Leave it |

Cooling is the same idea with the advice reversed: a room that runs **warmer** than the main sensor while the system
cools needs more air (open the register), and one that runs **cooler** is getting more than its share (close it a
bit).

A few habits that keep this from backfiring:

- Change one or two registers at a time, then wait a week before judging the result.
- Don't close registers all the way; too many closed ones raise duct pressure and strain the blower.
- If every room reads below the main sensor, the main sensor's room is probably the warm one. Compare rooms with each
  other, not with the main sensor alone.
- The offset only means something with enough data. The examples below wait for 6 hours of heating (or cooling) in the
  last 7 days before they give any advice.

## Step 1: a per-room offset sensor that only counts while the system runs

`offset_from_main` is always there, including when the heating is off, and a room's offset with the furnace idle says
nothing about register balance. This template sensor passes the offset through only while the thermostat is heating,
and is `unknown` otherwise, so the statistics in the next step only see samples taken during heating. (It must not use
an `availability` template: a statistics sensor goes unavailable whenever its source is unavailable, which would blank
the 7-day mean every time the furnace stops.)

Add it to `configuration.yaml` (or to your `template:` file if you already have one). Replace the entity id with your
room's demand sensor, and `°F` with `°C` if your zone uses Celsius. Make one copy per room.

```yaml
template:
  - sensor:
      - name: "Office heating offset"
        unique_id: office_heating_offset
        device_class: temperature_delta
        unit_of_measurement: "°F"
        state_class: measurement
        state: >-
          {% set offset = state_attr('sensor.living_room_office_comfort_demand', 'offset_from_main') %}
          {{ offset if is_state_attr('sensor.living_room_office_comfort_demand', 'zone_hvac_action', 'heating')
             and is_number(offset) else none }}
```

For cooling, add a second sensor per room that only counts while the thermostat is cooling:

```yaml
template:
  - sensor:
      - name: "Office cooling offset"
        unique_id: office_cooling_offset
        device_class: temperature_delta
        unit_of_measurement: "°F"
        state_class: measurement
        state: >-
          {% set offset = state_attr('sensor.living_room_office_comfort_demand', 'offset_from_main') %}
          {{ offset if is_state_attr('sensor.living_room_office_comfort_demand', 'zone_hvac_action', 'cooling')
             and is_number(offset) else none }}
```

These assume your thermostat reports `hvac_action` (most do). If the attribute is missing, the sensors stay
`unknown` and you will see no data at all; check the thermostat's attributes under Developer tools → States.

The device class is `temperature_delta` on purpose: it is a difference between two temperatures, so Home Assistant
converts it between °F and °C by scale only. A plain `temperature` class would add the 32-degree offset.

## Step 2: a 7-day average

A `statistics` sensor averages the offset over the last 7 days. It skips the times the offset sensor is
`unknown`, which is exactly the heating-only filter from step 1. Add one per offset sensor:

```yaml
sensor:
  - platform: statistics
    name: "Office heating offset 7d mean"
    unique_id: office_heating_offset_7d_mean
    entity_id: sensor.office_heating_offset
    state_characteristic: mean
    max_age:
      days: 7
    sampling_size: 2000
```

`max_age` limits the window to 7 days and `sampling_size` caps how many readings are kept in memory (the statistics
sensor needs at least one of the two). You can create the same thing in the UI under **Settings → Devices &
services → Helpers → Create helper → Statistics** (pick the offset sensor, "Arithmetic mean", maximum age 7 days).
The sensor shows `unknown` until it has data.

Repeat with `sensor.office_cooling_offset` for the cooling average.

The statistics mean averages the readings Home Assistant recorded, and a reading is recorded each time the offset
changes. That is accurate enough to rank rooms; it is not a time-weighted figure.

## Step 3: how many hours of heating the data covers

An average over twenty minutes of heating is noise. This pair gives you the hours the thermostat spent heating in the
last 7 days, one for the whole zone (all rooms share it):

```yaml
template:
  - binary_sensor:
      - name: "Living room heating"
        unique_id: living_room_heating
        state: "{{ is_state_attr('climate.living_room', 'hvac_action', 'heating') }}"

sensor:
  - platform: history_stats
    name: "Living room heating hours 7d"
    unique_id: living_room_heating_hours_7d
    entity_id: binary_sensor.living_room_heating
    state: "on"
    type: time
    end: "{{ now() }}"
    duration:
      days: 7
```

Use your own thermostat's entity id. If you already merged the `template:` and `sensor:` blocks above into one file,
put these into the same two lists. The cooling version swaps `'heating'` for `'cooling'` and the names to match.

## Step 4: a dashboard card that ranks the rooms

A Markdown card runs the template below on the server. It waits until the zone has 6 hours of heating in the last
7 days, then lists the rooms from "needs the most heat" to "gets the most", with a hint. Edit the room list at the top
(a name and its 7-day mean sensor for each room), and set `limit` to 0.8 if your zone uses °C. The unit shown comes from the sensors.

```yaml
type: markdown
title: Register balance (heating, last 7 days)
content: |-
  {% set hours = states('sensor.living_room_heating_hours_7d') | float(0) %}
  {% set limit = 1.5 %}
  {% set rooms = [
    ('Office', 'sensor.office_heating_offset_7d_mean'),
    ('Bedroom', 'sensor.bedroom_heating_offset_7d_mean'),
    ('Den', 'sensor.den_heating_offset_7d_mean'),
  ] %}
  {% if hours < 6 %}
  Still learning: {{ hours | round(1) }} h of heating in the last 7 days, 6 h needed.
  {% else %}
  {% set ns = namespace(rows=[]) %}
  {% for name, entity in rooms %}
  {% if is_number(states(entity)) %}
  {% set ns.rows = ns.rows + [(states(entity) | float, name, state_attr(entity, 'unit_of_measurement') or '')] %}
  {% endif %}
  {% endfor %}
  {% for offset, name, unit in ns.rows | sort -%}
  - **{{ name }}**, {{ '%+.1f' | format(offset) }} {{ unit }} from the main sensor: {% if offset <= -limit %}open the register more{% elif offset >= limit %}close the register a bit{% else %}balanced{% endif %}
  {% endfor %}
  {% endif %}

  Advice only. Climate Advisor does not move registers.
```

Rooms are sorted by offset, so the coldest room (open its register first) is at the top and the warmest (close it a
bit) at the bottom. A room with no data yet is left out.

For cooling, use the cooling hours and cooling means, and swap the two hints, because a warm room now needs more air. The warmest room is listed first:

```yaml
type: markdown
title: Register balance (cooling, last 7 days)
content: |-
  {% set hours = states('sensor.living_room_cooling_hours_7d') | float(0) %}
  {% set limit = 1.5 %}
  {% set rooms = [
    ('Office', 'sensor.office_cooling_offset_7d_mean'),
    ('Bedroom', 'sensor.bedroom_cooling_offset_7d_mean'),
  ] %}
  {% if hours < 6 %}
  Still learning: {{ hours | round(1) }} h of cooling in the last 7 days, 6 h needed.
  {% else %}
  {% set ns = namespace(rows=[]) %}
  {% for name, entity in rooms %}
  {% if is_number(states(entity)) %}
  {% set ns.rows = ns.rows + [(states(entity) | float, name, state_attr(entity, 'unit_of_measurement') or '')] %}
  {% endif %}
  {% endfor %}
  {% for offset, name, unit in ns.rows | sort(reverse=true) -%}
  - **{{ name }}**, {{ '%+.1f' | format(offset) }} {{ unit }} from the main sensor: {% if offset >= limit %}open the register more{% elif offset <= -limit %}close the register a bit{% else %}balanced{% endif %}
  {% endfor %}
  {% endif %}

  Advice only. Climate Advisor does not move registers.
```

## Step 5 (optional): a weekly digest

This sends the same list once a week. It only sends something when there is advice, so a balanced house stays quiet.
Put the `rooms` list and `limit` from the card in the `variables` step; the notify service is yours to choose.

```yaml
automation:
  - alias: "Weekly register balance"
    triggers:
      - trigger: time
        at: "09:00:00"
    conditions:
      - condition: time
        weekday:
          - sun
    actions:
      - variables:
          limit: 1.5
          rooms:
            - name: Office
              entity: sensor.office_heating_offset_7d_mean
            - name: Bedroom
              entity: sensor.bedroom_heating_offset_7d_mean
          lines: >-
            {%- set ns = namespace(lines=[]) %}
            {% for room in rooms %}
            {% if is_number(states(room.entity)) %}
            {% set offset = states(room.entity) | float %}
            {% if offset <= -limit %}
            {% set ns.lines = ns.lines + [room.name ~ ': open the register more (' ~ '%+.1f' | format(offset) ~ ')'] %}
            {% elif offset >= limit %}
            {% set ns.lines = ns.lines + [room.name ~ ': close the register a bit (' ~ '%+.1f' | format(offset) ~ ')'] %}
            {% endif %}
            {% endif %}
            {% endfor %}
            {{ ns.lines | join('\n') | trim }}
      - if:
          - condition: template
            value_template: "{{ states('sensor.living_room_heating_hours_7d') | float(0) >= 6 and lines | trim != '' }}"
        then:
          - action: notify.mobile_app_my_phone
            data:
              title: "Register balance"
              message: "{{ lines }}"
```

For a cooling digest, copy it, point it at the cooling hours and means, and swap the two comparisons the same way
the cooling card does.

## Troubleshooting

### The offset sensor is always unknown

Check the thermostat's `hvac_action` attribute (Developer tools → States); the template only counts `heating` or
`cooling`. Also check that the demand sensor's `offset_from_main` is a number: it is empty while the main sensor or the
room sensor is unavailable.

### The 7-day mean says unknown

It has no samples yet, because the system has not run since you set it up or the window has no heating in it.

### The numbers look like the wrong unit

The offset is in your zone's unit. Set the template sensors' `unit_of_measurement` to match, and `limit` to 1.5 for °F
or 0.8 for °C.
