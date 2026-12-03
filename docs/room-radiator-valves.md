# Smart radiator valves and floor-loop actuators

If your zone heats with radiators or an underfloor loop, the room sensors can drive the valve in each room, the same
way they can drive a damper in a ducted house. This page has examples for the three common cases: a smart radiator
valve with its own thermostat (a TRV), a plain valve or actuator you switch on and off, and a zone that mixes in
cooling.

**Climate Advisor never opens or closes a valve, a TRV or an actuator.** It publishes what each room needs; the
automations below are yours (HA Boundary Rule). Nothing here changes how Climate Advisor controls the house.

You need rooms added under **Configure → Rooms** (see [rooms-spec.md](rooms-spec.md)) and the zone reloaded, so that
each room has a **comfort demand** sensor. Replace the example entity ids (`sensor.living_room_office_comfort_demand`,
`climate.office_trv`, `switch.office_radiator_valve`) with yours; the real ids are under **Settings → Devices &
services → Entities**.

## Which heating system is this zone?

Each room's comfort demand sensor has a `heating_system` attribute: `forced_air`, `radiators` or `underfloor`. It is
the zone's own **Heating system** setting (Configure → Core Settings), copied as it is; Climate Advisor never works it
out for itself, and a zone from before the setting reads `forced_air`. One automation can use it to behave
differently for a radiator zone, an underfloor zone and a ducted zone:

```
{{ state_attr('sensor.living_room_office_comfort_demand', 'heating_system') }}
```

The examples below use it as a condition, so they do nothing in a zone that is not a radiator or underfloor zone.

## A TRV with its own thermostat

A smart radiator valve with a thermostat already knows how to open and close itself to hold a temperature. Do not
switch it on and off; give it a target and let it work. The target to give it is the edge of the comfort range
Climate Advisor holds the zone to right now, which changes through the day (comfort, sleep, away, and so on). The
zone's **Heat Threshold** sensor is that edge, so read it instead of typing a number:

```yaml
automation:
  - alias: "Climate Advisor: Office valve follows the comfort range"
    triggers:
      - trigger: state
        entity_id: sensor.living_room_heat_threshold
      - trigger: homeassistant
        event: start
    conditions:
      - condition: template
        value_template: "{{ is_number(states('sensor.living_room_heat_threshold')) }}"
      - condition: template
        value_template: >-
          {{ state_attr('sensor.living_room_office_comfort_demand', 'heating_system') in ['radiators', 'underfloor'] }}
    actions:
      - action: climate.set_temperature
        target:
          entity_id: climate.office_trv
        data:
          temperature: "{{ states('sensor.living_room_heat_threshold') | float | round(1) }}"
```

While the room sensor is unavailable its attributes are gone, so the `heating_system` condition fails and the valve stops following the range until the sensor is back. In a home where every zone is radiators you can drop that condition. Some TRVs only take 0.5° steps; if yours does, round to the half instead (`| float * 2 | round(0) / 2`).

The Heat Threshold sensor shows the same unit as the rest of your Home Assistant. If the valve reads warmer than the
room because it sits next to the radiator, use the valve's own temperature offset setting rather than changing the
target here.

## A plain valve switch or floor actuator

A valve you can only open or close (a switch, or a floor-loop actuator on a manifold) needs the on and off decisions
from you. Open it when the room has needed heat for a while, close it when the room has been satisfied for a while:

```yaml
automation:
  - alias: "Climate Advisor: Office valve open"
    triggers:
      - trigger: state
        entity_id: sensor.living_room_office_comfort_demand
        to: "heat_needed"
        for:
          minutes: >-
            {{ 20 if is_state_attr('sensor.living_room_office_comfort_demand', 'heating_system', 'underfloor') else 10 }}
    conditions:
      - condition: template
        value_template: >-
          {{ state_attr('sensor.living_room_office_comfort_demand', 'heating_system') in ['radiators', 'underfloor'] }}
    actions:
      - action: switch.turn_on
        target:
          entity_id: switch.office_radiator_valve

  - alias: "Climate Advisor: Office valve closed"
    triggers:
      - trigger: state
        entity_id: sensor.living_room_office_comfort_demand
        to:
          - "satisfied"
          - "cool_needed"
        for:
          minutes: 20
    conditions:
      - condition: template
        value_template: >-
          {{ state_attr('sensor.living_room_office_comfort_demand', 'heating_system') in ['radiators', 'underfloor'] }}
    actions:
      - action: switch.turn_off
        target:
          entity_id: switch.office_radiator_valve
```

The waits only stop the valve from moving too often. The demand sensor already has its own margin past the edge and a
10-minute minimum hold, so these are an extra guard for a valve you do not want clicking all day. A radiator or a
floor keeps giving heat for a while after its valve closes, so a long wait before closing keeps hot water going into
a room that is already warm and makes it overshoot. If the room goes past the range, shorten the close wait. A floor
that keeps giving heat is a reason not to hold its valve open long after "satisfied", which is why the close wait is
the same 20 minutes for both; underfloor keeps a longer open wait (20 minutes against 10) because a floor is slow to
warm. For an underfloor loop with a thermostat or a settable target, the TRV approach above is the gentler option:
give it the target and let it modulate. For the lags involved see the emitter model in
[predictor-emitter-spec.md](predictor-emitter-spec.md).

If the demand sensor becomes unavailable while the valve is open (the room sensor went silent), the valve stays open;
the zone thermostat still limits the heat.

## Keep one valve open while the boiler runs

If every valve in the house is closed while the boiler or heat pump is running, the water has nowhere to go. Many
systems have a bypass valve for this; if yours does not, keep at least one room's valve always open (the bathroom, or
the room that is slowest to heat) and do not put that room in these automations. Climate Advisor does not check this
for you.

## Cooling

Radiators and floor loops do not cool a room. In a radiator or underfloor zone, treat `cool_needed` as "the room is
warm enough, close the valve", as the examples above do, and do not try to use it to cool anything through the valve.
That is also why the examples check the `heating_system` attribute: a zone that does cool (a ducted system, or a
mixed house) keeps its own cooling handling. Cooling advice in the dashboard's Rooms panel keeps the register wording
for the same reason.

## Follow the comfort range in force, not a fixed schedule

The comfort range moves through the day. With the Radiator / underfloor model selected, Climate Advisor may also lower
the heating target up to 90 minutes before bedtime when the radiators or the floor will keep the room warm until
then. A room automation that follows the room's comfort demand or the Heat Threshold sensor keeps up with those
changes by itself. One with a fixed schedule ("valve off at 22:00") will not, and will fight the zone, so follow the
comfort range in force.

See also [Balancing manual registers](balancing-manual-registers.md) for hand-set registers and the room offset
sensors.
