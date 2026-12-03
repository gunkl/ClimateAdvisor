# Balancing manual registers with the room sensors

If your vents or registers are opened and closed by hand, some rooms end up colder than the rest of the house in
winter and warmer in summer. Climate Advisor's room sensors can show you which ones, and by how much, so you adjust a
register once instead of guessing.

**Climate Advisor never moves a register, vent or damper.** Everything here is advice you read and act on yourself.
The pieces below are standard Home Assistant helpers, templates and cards; none of them change how Climate Advisor
controls the house.

You need at least one room added under **Configure → Rooms** (see [rooms-spec.md](rooms-spec.md) for what a room is
and how it is checked). Rooms are listed per zone, so do this once per zone.

## What the room sensors tell you

Each room gets a **comfort demand** sensor and a **comfort delta** sensor (the delta sensor is disabled by default).

- **Comfort demand** says `heat needed`, `cool needed` or `satisfied`: whether the room is outside the comfort band
  Climate Advisor holds the zone to right now. This is about comfort in that moment, with some hysteresis so it does
  not flip back and forth.
- **Comfort delta** is how far outside the band the room is (0 inside it). The same number is the `delta` attribute of
  the demand sensor, so you can leave the delta sensor disabled.
- **`offset_from_main`** (an attribute of the demand sensor) is the room's temperature minus the zone's main indoor
  sensor, in your zone's unit. A room that reads 2 °F below the main sensor shows `-2.0`. It is `None` when either
  reading is missing.
- **`zone_hvac_action`** (another attribute) is what the thermostat reports it is doing: `heating`, `cooling`, `idle`
  and so on.

Demand tells you whether a room is uncomfortable *now*. Balancing needs something different: how a room compares with
the rest of the house *while the system is running*, averaged over days. That is what `offset_from_main` and
`zone_hvac_action` are for, and the rest of this guide builds on them.

Entity ids follow the zone and room names: a room "Office" in a zone "Living Room" gives
`sensor.living_room_office_comfort_demand`. Check the real id under **Settings → Devices & services → Entities**
(search for "comfort demand") and use that wherever the examples below show one.

## How to read the offset

During heating, the room under the thermostat's main sensor is the reference. If the main sensor is in the hallway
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
- Don't close a register fully. A mostly-closed duct raises the pressure the blower works against.
- If every room reads below the main sensor, the main sensor's room is the warm one. Look at the spread between rooms,
  not at one number.
- The offset only means something with enough data. The examples below wait for 6 hours of heating (or cooling) in the
  last 7 days before they give any advice.

## Step 1: a per-room offset sensor that only counts while the system runs

`offset_from_main` is always there, including when the heating is off, and a room's offset with the furnace idle says
nothing about register balance. This template sensor passes the offset through only while the thermostat is heating,
and is **unavailable** otherwise, so the statistics in the next step only see samples taken during heating.

Add it to `configuration.yaml` (or to your `template:` file if you already have one). Replace the entity id with your
room's demand sensor, and `°F` with `°C` if your zone uses Celsius. Make one copy per room.

```yaml
template:
  - sensor:
      - name: "Office heating offset"
        unique_id: office_heating_offset
        unit_of_measurement: "°F"
        state_class: measurement
        state: "{{ state_attr('sensor.living_room_office_comfort_demand', 'offset_from_main') | float(none) }}"
        availability: >-
          {{ state_attr('sensor.living_room_office_comfort_demand', 'zone_hvac_action') == 'heating'
             and is_number(state_attr('sensor.living_room_office_comfort_demand', 'offset_from_main')) }}
```

For cooling, add a second sensor per room that only counts while the thermostat is cooling:

```yaml
template:
  - sensor:
      - name: "Office cooling offset"
        unique_id: office_cooling_offset
        unit_of_measurement: "°F"
        state_class: measurement
        state: "{{ state_attr('sensor.living_room_office_comfort_demand', 'offset_from_main') | float(none) }}"
        availability: >-
          {{ state_attr('sensor.living_room_office_comfort_demand', 'zone_hvac_action') == 'cooling'
             and is_number(state_attr('sensor.living_room_office_comfort_demand', 'offset_from_main')) }}
```

These assume your thermostat reports `hvac_action` (most do). If the attribute is missing, the sensors stay
unavailable and you will see no data at all; check the thermostat's attributes under Developer tools → States.

The sensors do not set a device class on purpose: a temperature class would make Home Assistant convert a
*difference* between units with the 32-degree offset.

## Step 2: a 7-day average

A `statistics` sensor averages the offset over the last 7 days. It ignores the times the offset sensor is
unavailable, which is exactly the heating-only filter from step 1. Add one per offset sensor:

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
(a name and its 7-day mean sensor for each room), and set `limit` to 0.8 if your zone uses °C.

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
  {% set ns.rows = ns.rows + [(states(entity) | float, name)] %}
  {% endif %}
  {% endfor %}
  {% for offset, name in ns.rows | sort -%}
  - **{{ name }}**, {{ '%+.1f' | format(offset) }} °F from the main sensor: {% if offset <= -limit %}open the register more{% elif offset >= limit %}close the register a bit{% else %}balanced{% endif %}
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
  {% set ns.rows = ns.rows + [(states(entity) | float, name)] %}
  {% endif %}
  {% endfor %}
  {% for offset, name in ns.rows | sort(reverse=true) -%}
  - **{{ name }}**, {{ '%+.1f' | format(offset) }} °F from the main sensor: {% if offset >= limit %}open the register more{% elif offset <= -limit %}close the register a bit{% else %}balanced{% endif %}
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
            {% set ns = namespace(lines=[]) %}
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
            {{ ns.lines | join('\n') }}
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

- **The offset sensor is always unavailable.** Check the thermostat's `hvac_action` attribute (Developer tools →
  States). The template only counts `heating` or `cooling`. Also check that the demand sensor's `offset_from_main` is
  a number: it is empty while the main sensor or the room sensor is unavailable.
- **The 7-day mean says `unknown`.** It has no samples yet, either because the system has not run since you set it up
  or the window has no heating in it.
- **Every room shows the same sign.** The main sensor's room is probably the odd one out. Compare rooms with each
  other, not with the main sensor alone.
- **The numbers look in the wrong unit.** The offset is shown in your zone's unit. Use the same unit on the template
  sensors and set `limit` accordingly (1.5 for °F, 0.8 for °C).
