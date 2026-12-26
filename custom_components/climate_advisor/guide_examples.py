"""Example automations for the assistant's feature guides (Issue #2052).

Some features only publish a signal or a setting and leave the rest to the home's own automations (a ventilator's
bypass, dampers, a heat pump's water temperature). For those, ``explain_setting`` returns a working example next to the
steps, so nobody depends on what an AI model makes up.

**One source.** Every example is also printed in ``docs/configuration-options.md``, in the section named by ``doc``;
``tests/test_example_automations_2052.py`` compares the two word for word, and fails when a section with an example
automation, or a guide that points at people's own automations, has none here.

**Placeholders.** ``[[...]]`` is filled in for the zone by :func:`render`:

* ``[[<platform>.<key>]]``: the zone's own entity id (``strings.json`` ``entity``), else ``<platform>.your_zone_<key>``;
* ``[[room.room_comfort_demand]]``: the comfort demand sensor of the zone's first room;
* ``[[entry_id]]``: the zone's id, for actions that ask for one;
* ``[[temp:71]]``: a temperature written in °F, in the zone's unit.

The person's own devices are entity ids that start with ``your_``, each explained in ``yours``.

An automation moves real equipment, so the owner reviews every change to this file.
English text: AI input.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from .temperature import CELSIUS, from_fahrenheit

ENTRY_ID: Final = "entry_id"
ROOM_DEMAND: Final = "room.room_comfort_demand"
_TEMP_PREFIX: Final = "temp:"
_TOKEN: Final = re.compile(r"\[\[([\w.:]+)\]\]")


@dataclass(frozen=True)
class GuideExample:
    """One example: what it does, its YAML with ``[[...]]`` placeholders, the documentation section that prints it, the
    person's own entities it uses (id to what it is) and what to know before using it."""

    does: str
    doc: str
    yaml: str
    yours: Mapping[str, str]
    note: str = ""

    @property
    def zone_values(self) -> tuple[str, ...]:
        """The placeholders a zone fills in: its entities and its id, not the temperatures."""
        return tuple(dict.fromkeys(t for t in _TOKEN.findall(self.yaml) if not t.startswith(_TEMP_PREFIX)))


GUIDE_EXAMPLES: Final[dict[str, tuple[GuideExample, ...]]] = {
    "ventilator": (
        GuideExample(
            does="Turns the ventilator's bypass on while Climate Advisor recommends outdoor air, and off when it stops "
            "helping.",
            doc="outdoor-air-ventilation-recommended",
            yaml="""\
automation:
  - alias: Ventilator bypass from Climate Advisor
    triggers:
      - trigger: state
        entity_id: [[binary_sensor.ventilation_recommended]]
        to: ["on", "off"]
    actions:
      - action: "switch.turn_{{ trigger.to_state.state }}"
        target:
          entity_id: switch.your_erv_bypass
""",
            yours={"switch.your_erv_bypass": "the switch of the ventilator's bypass or fresh-air mode"},
            note="The zone has this sensor once Ventilator Outdoor-Air Mode is chosen and the zone is reloaded. It "
            "stays off until Climate Advisor has learned what the bypass does. No bypass switch: raise the "
            "ventilator's speed instead. Add your own conditions, such as quiet hours.",
        ),
    ),
    "room_steering": (
        GuideExample(
            does="Closes the damper of the rooms that don't steer while the steering rooms need heat, and opens it "
            "again afterwards.",
            doc="dampers-and-smart-vents",
            yaml="""\
automation:
  - alias: Upstairs damper follows room steering
    triggers:
      - trigger: state
        entity_id:
          - [[binary_sensor.steering_active]]
          - [[sensor.steering_priority]]
    actions:
      - choose:
          - conditions:
              - condition: state
                entity_id: [[binary_sensor.steering_active]]
                state: "on"
              - condition: state
                entity_id: [[sensor.steering_priority]]
                state: heating
            sequence:
              - action: cover.close_cover
                target:
                  entity_id: cover.your_upstairs_damper
        default:
          - action: cover.open_cover
            target:
              entity_id: cover.your_upstairs_damper
""",
            yours={"cover.your_upstairs_damper": "the damper of the rooms that don't steer"},
            note="The zone has these sensors once a room steers and the zone is reloaded.",
        ),
        GuideExample(
            does="Opens a smart vent while its room needs the air, and mostly closes it once the room is comfortable, "
            "so the other rooms get more.",
            doc="dampers-and-smart-vents",
            yaml="""\
automation:
  - alias: Smart vent follows its room
    triggers:
      - trigger: state
        entity_id: [[room.room_comfort_demand]]
        to: ["heat_needed", "cool_needed", "satisfied"]
      - trigger: state
        entity_id: [[room.room_comfort_demand]]
        attribute: zone_hvac_action
        to: ["heating", "cooling"]
    variables:
      demand: "{{ states('[[room.room_comfort_demand]]') }}"
      running: "{{ state_attr('[[room.room_comfort_demand]]', 'zone_hvac_action') }}"
    conditions:
      - condition: template
        value_template: >-
          {{ running in ['heating', 'cooling'] and demand in ['heat_needed', 'cool_needed', 'satisfied'] }}
    actions:
      - action: cover.set_cover_position
        target:
          entity_id: cover.your_smart_vent
        data:
          position: "{{ 100 if (running, demand) in [('heating', 'heat_needed'), ('cooling', 'cool_needed')] else 30 }}"
""",
            yours={"cover.your_smart_vent": "the smart vent in that room"},
            note="Use the comfort demand sensor of the vent's own room, and make one automation per vent. Do this for "
            "one or two rooms only, and never close vents all the way: too many closed vents strain the blower.",
        ),
    ),
    "two_thermostats": (
        GuideExample(
            does="Heats with the second thermostat (for example a heat pump) while electricity is cheap, else with the "
            "main one.",
            doc="two-thermostats-in-one-zone-the-heat-source-selector-issue-1546",
            yaml="""\
automation:
  - alias: Heat with the heat pump when electricity is cheap
    triggers:
      - trigger: state
        entity_id: sensor.your_electricity_price
    actions:
      - action: select.select_option
        target:
          entity_id: [[select.heat_source]]
        data:
          option: "{{ 'second' if states('sensor.your_electricity_price') | float(1) < 0.20 else 'main' }}"
""",
            yours={"sensor.your_electricity_price": "a sensor with the current price per kWh"},
            note="Replace 0.20 with your own price limit. The documentation has two more: by who is home and by "
            "outdoor temperature.",
        ),
    ),
    "linked_zones": (
        GuideExample(
            does="Lets the main zone heat the whole house while electricity is cheap, else each zone by its own order.",
            doc="house-heating",
            yaml="""\
automation:
  - alias: Main zone heats the house when electricity is cheap
    triggers:
      - trigger: state
        entity_id: sensor.your_electricity_price
    actions:
      - action: select.select_option
        target:
          entity_id: [[select.linked_house_heating]]
        data:
          option: "{{ 'main_zone' if states('sensor.your_electricity_price') | float(1) < 0.20 else 'each_zone' }}"
""",
            yours={"sensor.your_electricity_price": "a sensor with the current price per kWh"},
            note="Replace 0.20 with your own price limit. The House Heating selector is on the main zone's device. The "
            "third choice is rooms (rooms heat themselves).",
        ),
    ),
    "heating_feedback": (
        GuideExample(
            does="A thermostat entity that passes mode and temperature on to the real one and says when it heats or "
            "cools, from the compressor frequency; and a sensor with the compressor's output from 0 to 100 %.",
            doc="thermostat-that-does-not-report-heating",
            yaml="""\
template:
  - climate:
      - name: Reporting heat pump
        unique_id: reporting_heat_pump
        availability: "{{ has_value('climate.your_heat_pump') }}"
        hvac_modes: "{{ state_attr('climate.your_heat_pump', 'hvac_modes') | map('lower') | list }}"
        hvac_mode: "{{ states('climate.your_heat_pump') }}"
        hvac_action: >
          {% set mode = states('climate.your_heat_pump') %}
          {% set frequency = states('sensor.your_compressor_frequency') %}
          {% if mode == 'off' %}
            off
          {% elif not is_number(frequency) %}
            {{ none }}
          {% elif frequency | float <= 0 %}
            idle
          {% else %}
            {{ {'heat': 'heating', 'cool': 'cooling', 'dry': 'drying'}.get(mode) }}
          {% endif %}
        current_temperature: "{{ state_attr('climate.your_heat_pump', 'current_temperature') }}"
        target_temperature: "{{ state_attr('climate.your_heat_pump', 'temperature') }}"
        min_temperature: [[temp:61]]
        max_temperature: [[temp:86]]
        set_hvac_mode:
          - action: climate.set_hvac_mode
            target:
              entity_id: climate.your_heat_pump
            data:
              hvac_mode: "{{ hvac_mode }}"
        set_temperature:
          - action: climate.set_temperature
            target:
              entity_id: climate.your_heat_pump
            data:
              temperature: "{{ temperature }}"
  - sensor:
      - name: Compressor output
        unique_id: compressor_output
        unit_of_measurement: "%"
        state_class: measurement
        availability: "{{ is_number(states('sensor.your_compressor_frequency')) }}"
        state: >
          {% set maximum_hz = 100 %}
          {% set frequency = states('sensor.your_compressor_frequency') | float %}
          {{ [0, [frequency / maximum_hz * 100, 100] | min] | max | round(0) }}
""",
            yours={
                "climate.your_heat_pump": "the heat pump's own thermostat, which reports only its mode",
                "sensor.your_compressor_frequency": "the sensor with the compressor frequency in Hz, 0 when it stands "
                "still",
            },
            note="Needs Home Assistant 2026.10 or newer. Set maximum_hz to the highest frequency the unit reaches, and "
            "min_temperature and max_temperature to the real thermostat's min_temp and max_temp, in Home Assistant's "
            "own unit. Then choose climate.reporting_heat_pump as the zone's Thermostat and sensor.compressor_output "
            "as Heating Output. Only for an outdoor unit with one indoor unit: with several, the compressor may be "
            "running for another room. A defrost looks like heating unless the unit reports it.",
        ),
    ),
    "heating_demand": (
        GuideExample(
            does="Sets the heating's water temperature from the heating demand, between a lowest and a highest value.",
            doc="heating-demand-issue-1987",
            yaml="""\
automation:
  - alias: "Water temperature follows the heating demand"
    triggers:
      - trigger: state
        entity_id: [[sensor.heating_demand]]
        for: "00:05:00"
    conditions:
      - condition: template
        value_template: "{{ is_number(states('[[sensor.heating_demand]]')) }}"
    actions:
      - variables:
          lowest: 30
          highest: 50
          demand: "{{ states('[[sensor.heating_demand]]') | float }}"
      - action: number.set_value
        target:
          entity_id: number.your_heat_pump_water_temperature
        data:
          value: "{{ (lowest + (highest - lowest) * demand / 100) | round(0) }}"
""",
            yours={
                "number.your_heat_pump_water_temperature": "the water temperature setting of the heat pump or boiler"
            },
            note="30 and 50 are Celsius (86 and 122 Fahrenheit): use your device's own lowest useful and highest "
            "allowed water temperature, in its unit, and never remove the device's own limits. While the sensor is "
            "empty (still learning) nothing changes.",
        ),
    ),
    "temperatures": (
        GuideExample(
            does="Keeps the house warmer while a schedule (here a child's naps) is on, and puts the comfort "
            "temperature back afterwards.",
            doc="comfort-away-sleep-and-vacation-temperatures-as-entities-issue-1915",
            yaml="""\
automation:
  - alias: Warmer during naps
    triggers:
      - trigger: state
        entity_id: schedule.your_nap_time
    actions:
      - action: number.set_value
        target:
          entity_id: [[number.comfort_heat]]
        data:
          value: "{{ [[temp:71]] if is_state('schedule.your_nap_time', 'on') else [[temp:68]] }}"
""",
            yours={"schedule.your_nap_time": "a Schedule helper that is on when it should be warmer"},
            note="The two temperatures are examples in the zone's unit; the last one is your normal comfortable "
            "heating temperature. For temperatures that change by the clock, Comfort Periods do this without an "
            "automation.",
        ),
    ),
    "cost_estimate": (
        GuideExample(
            does="The cost of heating and cooling today and this month, for equipment that runs on electricity at "
            "one price.",
            doc="runtime-today-and-your-own-cost-figures-issue-2066",
            yaml="""\
template:
  - sensor:
      - name: Heating and cooling cost today
        unique_id: heating_and_cooling_cost_today
        device_class: monetary
        unit_of_measurement: USD
        availability: >
          {{ has_value('[[sensor.heating_runtime_today]]')
             and has_value('[[sensor.cooling_runtime_today]]') }}
        state: >
          {% set price_per_kwh = 0.30 %}
          {% set heating_kw = 3.5 %}
          {% set cooling_kw = 3.0 %}
          {% set heating = states('[[sensor.heating_runtime_today]]') | float * heating_kw %}
          {% set cooling = states('[[sensor.cooling_runtime_today]]') | float * cooling_kw %}
          {{ ((heating + cooling) * price_per_kwh) | round(2) }}

utility_meter:
  heating_and_cooling_cost_this_month:
    source: sensor.heating_and_cooling_cost_today
    cycle: monthly
""",
            yours={},
            note="Change the price per kWh, the kilowatts the heating and the cooling draw while they run (from "
            "the nameplate or a power meter) and the currency.",
        ),
        GuideExample(
            does="The cost of heating today and this month for a gas furnace or boiler.",
            doc="runtime-today-and-your-own-cost-figures-issue-2066",
            yaml="""\
template:
  - sensor:
      - name: Gas heating cost today
        unique_id: gas_heating_cost_today
        device_class: monetary
        unit_of_measurement: USD
        availability: "{{ has_value('[[sensor.heating_runtime_today]]') }}"
        state: >
          {% set price_per_therm = 1.50 %}
          {% set therms_per_hour = 0.8 %}
          {{ (states('[[sensor.heating_runtime_today]]') | float * therms_per_hour * price_per_therm) | round(2) }}

utility_meter:
  gas_heating_cost_this_month:
    source: sensor.gas_heating_cost_today
    cycle: monthly
""",
            yours={},
            note="Change the price, the currency and the gas used per hour: the BTU per hour input on the "
            "nameplate divided by 100,000 is therms per hour. With a price per CCF, put the CCF per hour "
            "(about therms divided by 1.04) and the price per CCF in the same two places. Equipment that "
            "burns at more than one level uses less than this on its low level.",
        ),
        GuideExample(
            does="The cost of heating and cooling with an electricity price that changes through the day, today "
            "and this month.",
            doc="runtime-today-and-your-own-cost-figures-issue-2066",
            yaml="""\
template:
  - sensor:
      - name: Heating and cooling cost per hour
        unique_id: heating_and_cooling_cost_per_hour
        unit_of_measurement: USD/h
        state_class: measurement
        availability: "{{ has_value('climate.your_thermostat') and has_value('sensor.your_electricity_price') }}"
        state: >
          {% set kw = {'heating': 3.5, 'cooling': 3.0} %}
          {% set action = state_attr('climate.your_thermostat', 'hvac_action') %}
          {{ (kw.get(action, 0) * states('sensor.your_electricity_price') | float) | round(4) }}

sensor:
  - platform: integration
    name: Heating and cooling cost total
    unique_id: heating_and_cooling_cost_total
    source: sensor.heating_and_cooling_cost_per_hour
    method: left
    max_sub_interval:
      minutes: 5

utility_meter:
  variable_heating_and_cooling_cost_today:
    source: sensor.heating_and_cooling_cost_total
    cycle: daily
  variable_heating_and_cooling_cost_this_month:
    source: sensor.heating_and_cooling_cost_total
    cycle: monthly
""",
            yours={
                "climate.your_thermostat": "the zone's thermostat",
                "sensor.your_electricity_price": "the sensor with the current price per kWh",
            },
            note="Change the kilowatts and the currency. Each minute is counted at the price of that moment, so it"
            " uses the thermostat itself and not the hours per day.",
        ),
    ),
    "time_of_use": (
        GuideExample(
            does="A helper that is on only from June to September, so a time-of-use schedule applies only in those "
            "months.",
            doc="only-in-certain-months-issue-2085",
            yaml="""\
template:
  - binary_sensor:
      - name: Summer TOU months
        unique_id: summer_tou_months
        state: "{{ now().month in [6, 7, 8, 9] }}"
""",
            yours={},
            note="No YAML needed: the same can be made in Settings > Devices & services > Helpers > Create helper > "
            "Template > Binary sensor, with the text between the quotes as the state template. Change the month "
            "numbers (1 is January). Then pick the helper as Only while this is on in the TOU schedule; one helper "
            "can serve several schedules and zones.",
        ),
    ),
    "high_cost_hours": (
        GuideExample(
            does="Lists every period today and tomorrow in which the Nord Pool price is above a limit you set.",
            doc="nord-pool",
            yaml="""\
template:
  - triggers:
      - trigger: time_pattern
        minutes: "/15"
      - trigger: homeassistant
        event: start
    actions:
      - action: nordpool.get_prices_for_date
        data:
          config_entry: YOUR_NORD_POOL_ENTRY
          date: "{{ now().date() }}"
        response_variable: today
      - action: nordpool.get_prices_for_date
        data:
          config_entry: YOUR_NORD_POOL_ENTRY
          date: "{{ now().date() + timedelta(days=1) }}"
        response_variable: tomorrow
    sensor:
      - name: High-cost periods
        unique_id: high_cost_periods
        state: "{{ now().date() }}"
        attributes:
          periods: >
            {% set limit = 0.25 %}
            {% set ns = namespace(found=[]) %}
            {% for p in today.values() | first + tomorrow.values() | first if p.price / 1000 > limit %}
              {% set ns.found = ns.found + [{'start': p.start, 'end': p.end}] %}
            {% endfor %}
            {{ ns.found }}
""",
            yours={},
            note="Change 0.25 to your own limit, in your currency per kWh, before taxes and fees. Replace "
            "YOUR_NORD_POOL_ENTRY: in Settings > Tools > Actions choose Nord Pool: Get prices for "
            "date, pick your Nord Pool entry, and read it in the YAML view. Uses Home Assistant's own"
            " Nord Pool integration, first price area. Then pick sensor.high_cost_periods as High-"
            "cost hours from in the TOU schedule. ",
        ),
        GuideExample(
            does="Lists every period today and tomorrow in which the Tibber price is above a limit you set.",
            doc="tibber",
            yaml="""\
template:
  - triggers:
      - trigger: time_pattern
        minutes: "/15"
      - trigger: homeassistant
        event: start
    actions:
      - action: tibber.get_prices
        data:
          start: "{{ today_at('00:00') }}"
          end: "{{ today_at('00:00') + timedelta(days=2) }}"
        response_variable: answer
    sensor:
      - name: High-cost periods
        unique_id: high_cost_periods
        state: "{{ now().date() }}"
        attributes:
          periods: >
            {% set limit = 0.25 %}
            {% set prices = answer.prices.values() | first %}
            {% set ns = namespace(found=[]) %}
            {% for p in prices %}
              {% set start = p.start_time | as_datetime %}
              {% set next = prices[loop.index].start_time | as_datetime if not loop.last else none %}
              {% set end = next or start + timedelta(minutes=15) %}
              {% if p.price > limit %}
                {% set ns.found = ns.found + [{'start': start.isoformat(), 'end': end.isoformat()}] %}
              {% endif %}
            {% endfor %}
            {{ ns.found }}
""",
            yours={},
            note="Change 0.25 to your own limit, in your currency per kWh. It uses the first Tibber home. "
            "Then pick sensor.high_cost_periods as High-cost hours from in the TOU schedule. ",
        ),
        GuideExample(
            does="Lists every period ahead in which EMHASS expects electricity to cost more than a limit you set.",
            doc="emhass",
            yaml="""\
template:
  - sensor:
      - name: High-cost periods
        unique_id: high_cost_periods
        state: "{{ now().date() }}"
        attributes:
          periods: >
            {% set limit = 0.25 %}
            {% set prices = state_attr('sensor.your_unit_load_cost', 'unit_load_cost_forecasts') %}
            {% set ns = namespace(found=[]) %}
            {% for p in prices %}
              {% set start = p.date | as_datetime %}
              {% set next = prices[loop.index].date | as_datetime if not loop.last else none %}
              {% set end = next or start + timedelta(minutes=30) %}
              {% if (p.values() | list)[1] | float > limit %}
                {% set ns.found = ns.found + [{'start': start.isoformat(), 'end': end.isoformat()}] %}
              {% endif %}
            {% endfor %}
            {{ ns.found }}
""",
            yours={"sensor.your_unit_load_cost": "EMHASS's unit load cost sensor, normally sensor.unit_load_cost"},
            note="Change 0.25 to your own limit, in your currency per kWh. EMHASS must publish its "
            "forecast lists (its setting publish_horizon_attributes on, the default). Use EMHASS only"
            " for the hours: if it also plans the heating, two systems decide when to heat. Then pick"
            " sensor.high_cost_periods as High-cost hours from in the TOU schedule. ",
        ),
        GuideExample(
            does="Fetches your PG&E plan's peak hours from California's public rate service every 6 hours,"
            " holidays included. It needs no account or key.",
            doc="pge",
            yaml="""\
rest_command:
  california_rate:
    url: "https://midasapi.energy.ca.gov/api/valuedata?id={{ rate_id }}&querytype=alldata"
    timeout: 60

template:
  - triggers:
      - trigger: time_pattern
        hours: "/6"
        minutes: 17
      - trigger: homeassistant
        event: start
      - trigger: event
        event_type: event_template_reloaded
    actions:
      - action: rest_command.california_rate
        data:
          rate_id: USCA-PGPG-0200-0000
        response_variable: answer
        continue_on_error: true
    sensor:
      - name: High-cost periods
        unique_id: high_cost_periods
        state: "{{ now().date() }}"
        attributes:
          periods: >
            {% set rows = answer.content.ValueInformation if answer is defined and answer.status == 200 else [] %}
            {% set today = now().date() | string %}
            {% if rows and rows[-1].DateEnd > today %}
              {% set ns = namespace(days={}, usual=[], found=[]) %}
              {% for r in rows if r.ValueName | lower is search('peak')
                   and not r.ValueName | lower is search('off|part') %}
                {% set t = as_local(as_datetime(r.DateStart ~ 'T' ~ r.TimeStart ~ '+00:00')) %}
                {% set day = t.date() | string %}
                {% set ns.days = dict(ns.days, **{day: ns.days.get(day, []) + [t.hour]}) %}
              {% endfor %}
              {% for day, hours in ns.days.items() %}
                {# PG&E's hours can be an hour off from a clock change to the month's end: keep the ones before #}
                {% set clock = as_local(as_datetime(day ~ 'T12:00:00')).utcoffset() %}
                {% set sure = clock == as_local(as_datetime(day[:8] ~ '01T00:00:00')).utcoffset() %}
                {% set ns.usual = hours if sure or not ns.usual else ns.usual %}
                {% for hour in ns.usual if day >= today %}
                  {% set start = as_local(as_datetime('%sT%02d:00:00' | format(day, hour))) %}
                  {% set end = start + timedelta(hours=1) %}
                  {% set ns.found = ns.found + [{'start': start.isoformat(), 'end': end.isoformat()}] %}
                {% endfor %}
              {% endfor %}
              {{ ns.found }}
            {% else %}
              {% set last = this.attributes.get('periods') or [] %}
              {{ last if last and as_datetime(last[-1].end) > now() else none }}
            {% endif %}
""",
            yours={},
            note="The rate ID is E-TOU-D's. For another plan use USCA-PGPG-0100-0000 (E-TOU-C), USCA-"
            "PGPG-0400-0000 (EV2-A) or USCA-PGPG-0500-0000 (E-ELEC). Partial-peak hours are left out;"
            " to count them, change 'off|part' to 'off'. If the service can't be reached, the last "
            "hours stay until none are ahead, then the typed hours apply. Home Assistant's time zone "
            "must be Pacific. Then pick sensor.high_cost_periods as High-cost hours from in the TOU "
            "schedule.",
        ),
        GuideExample(
            does="Uses the events of a calendar as the high-cost periods, for example a local calendar "
            "with one event per expensive period.",
            doc="a-calendar",
            yaml="""\
template:
  - triggers:
      - trigger: time_pattern
        minutes: "/15"
      - trigger: homeassistant
        event: start
    actions:
      - action: calendar.get_events
        target:
          entity_id: calendar.your_high_cost_calendar
        data:
          duration:
            hours: 48
        response_variable: agenda
    sensor:
      - name: High-cost periods
        unique_id: high_cost_periods
        state: "{{ now().date() }}"
        attributes:
          periods: >
            {% set ns = namespace(found=[]) %}
            {% for event in agenda['calendar.your_high_cost_calendar'].events %}
              {% set ns.found = ns.found + [{'start': event.start, 'end': event.end}] %}
            {% endfor %}
            {{ ns.found }}
""",
            yours={"calendar.your_high_cost_calendar": "a calendar that has an event for each expensive period"},
            note="Every event counts, so use a calendar only for this. A day without events is all low-"
            "cost. Then pick sensor.high_cost_periods as High-cost hours from in the TOU schedule. ",
        ),
    ),
    "schedule": (
        GuideExample(
            does="Every evening, sets tomorrow's wake-up time: earlier before a workday, later otherwise.",
            doc="wake-up-time-and-bedtime-as-entities-issue-890",
            yaml="""\
automation:
  - alias: Set tomorrow's wake-up time
    triggers:
      - trigger: time
        at: "18:00:00"
    actions:
      - action: time.set_value
        target:
          entity_id: [[time.wake_time]]
        data:
          time: >-
            {{ '06:30:00' if is_state('binary_sensor.your_workday_sensor', 'on') else '08:30:00' }}
""",
            yours={
                "binary_sensor.your_workday_sensor": "a Workday sensor with an offset of 1 day, so it says whether "
                "tomorrow is a workday"
            },
            note="Bedtime works the same way with the Bedtime entity. While an Awake schedule is chosen, both times "
            "come from it and cannot be set.",
        ),
    ),
    "occupancy": (
        GuideExample(
            does='A script for an "I\'m heading home" button: the empty house is comfortable when you arrive.',
            doc="arrival-window",
            yaml="""\
script:
  heading_home:
    alias: I'm heading home
    mode: restart
    sequence:
      - variables:
          # 45 minutes when the travel time is not known
          minutes: "{{ states('sensor.your_travel_time_home') | float(45) }}"
      - action: climate_advisor.set_arrival_window
        data:
          entry_id: [[entry_id]]
          earliest: "{{ now() + timedelta(minutes=minutes) }}"
          latest: "{{ now() + timedelta(minutes=minutes + 60) }}"
""",
            yours={
                "sensor.your_travel_time_home": "a travel-time sensor in minutes, such as Waze or Google (optional)"
            },
        ),
    ),
    "whole_house_fan": (
        GuideExample(
            does="Runs a fan Climate Advisor cannot switch while it recommends the whole-house fan.",
            doc="whole-house-fan-recommended-issue-1940",
            yaml="""\
automation:
  - alias: "Run the attic fan when Climate Advisor recommends it"
    triggers:
      - trigger: state
        entity_id: [[binary_sensor.whole_house_fan_recommended]]
    actions:
      - action: "switch.turn_{{ 'on' if trigger.to_state.state == 'on' else 'off' }}"
        target:
          entity_id: switch.your_attic_fan
""",
            yours={"switch.your_attic_fan": "the switch of the fan"},
            note="Only for a fan that is not the zone's Fan Entity: Climate Advisor runs that one itself. Keep heating "
            "and cooling off while this fan runs.",
        ),
    ),
    "learning": (
        GuideExample(
            does="Pauses thermal learning while a stove burns, so its heat is not learned as your heating's.",
            doc="thermal-learning-switch-issue-1545",
            yaml="""\
automation:
  - alias: Pause thermal learning while the stove burns
    triggers:
      - trigger: numeric_state
        entity_id: sensor.your_stove_pipe_temperature
        above: [[temp:150]]
    actions:
      - action: switch.turn_off
        target:
          entity_id: [[switch.thermal_learning]]
  - alias: Resume thermal learning when the stove is cold
    triggers:
      - trigger: numeric_state
        entity_id: sensor.your_stove_pipe_temperature
        below: [[temp:80]]
    actions:
      - action: switch.turn_on
        target:
          entity_id: [[switch.thermal_learning]]
""",
            yours={"sensor.your_stove_pipe_temperature": "a temperature sensor on the stove or its pipe"},
            note="Set the two limits to what your sensor reads when the stove burns and when it is cold. A fireplace "
            "or stove chosen as the fireplace signal already pauses learning by itself.",
        ),
    ),
}

# Guides that mention people's own automations and need no example, with the reason.
EXAMPLE_EXCLUDED_GUIDES: Final[dict[str, str]] = {
    "prediction_engines": "an automation that already follows the zone's Target Temperature or Heat Threshold gets the "
    "lowered value by itself; there is nothing to add for Radiant overshoot control",
}
# Sections of docs/configuration-options.md whose example automation no guide returns, with the reason.
EXAMPLE_EXCLUDED_SECTIONS: Final[dict[str, str]] = {
    "different-temperatures-through-the-day": "the comfort_periods guide does this with settings, without an "
    "automation; the recipe is for more than 5 sets of temperatures",
}

_HOW_TO_USE: Final = (
    "Give the person this YAML unchanged, in a code block, and say which entity ids they must replace with their own. "
    "It is written for configuration.yaml. In Home Assistant's own editor (Settings > Automations & scenes, Edit in "
    "YAML) use one automation or script at a time, without its first line and the list dash or script name. An example "
    "that starts with template: only works in configuration.yaml: add its parts to the template:, sensor: and "
    "utility_meter: sections already there, then restart Home Assistant."
)


def _fallback(value: str) -> str:
    """What stands in for a zone's value it does not have yet."""
    if value == ENTRY_ID:
        return "YOUR_ZONE"
    if value == ROOM_DEMAND:
        return "sensor.your_zone_your_room_comfort_demand"
    platform, _, key = value.partition(".")
    return f"{platform}.your_zone_{key}"


def _temperature(value_f: str, unit: str) -> str:
    """A °F number in the zone's unit, to the half degree in °C."""
    value = from_fahrenheit(float(value_f), unit)
    return f"{round(value * 2) / 2 if unit == CELSIUS else value:g}"


def render(example: GuideExample, values: Mapping[str, str], unit: str) -> str:
    """The example's YAML for one zone: ``values`` maps a placeholder to the zone's entity id (or its id)."""

    def fill(match: re.Match[str]) -> str:
        token = match.group(1)
        if token.startswith(_TEMP_PREFIX):
            return _temperature(token.removeprefix(_TEMP_PREFIX), unit)
        return values.get(token) or _fallback(token)

    return _TOKEN.sub(fill, example.yaml)


def example_answers(
    guide_id: str, zones: Mapping[str, tuple[Mapping[str, str], str]], names: Mapping[str, str]
) -> dict[str, Any]:
    """The examples part of a guide's answer; empty when the guide has none. ``zones`` maps a zone's name to its values
    and unit, ``names`` an entity (``<platform>.<key>``) to its name. Each example is filled in for the first zone that
    has most of what it needs (a zone without the feature has none of its entities)."""
    examples = GUIDE_EXAMPLES.get(guide_id)
    if not examples:
        return {}
    rows: list[dict[str, Any]] = []
    for example in examples:
        wanted = example.zone_values
        row: dict[str, Any] = {"what_it_does": example.does}
        zone, (values, unit) = max(
            zones.items(), key=lambda item: sum(bool(item[1][0].get(v)) for v in wanted), default=("", ({}, ""))
        )
        missing = [v for v in wanted if not values.get(v)]
        if zone and len(missing) < len(wanted):
            row["filled_in_for_zone"] = zone
        row["yaml"] = render(example, values, unit)
        row["replace_with_your_own"] = dict(example.yours)
        if missing:
            row["not_in_this_zone_yet"] = {
                _fallback(v): f"the zone's {names.get(v, v)}; ask again once the steps above are done" for v in missing
            }
        if example.note:
            row["note"] = example.note
        rows.append(row)
    return {"example_automations": rows, "how_to_use_the_examples": _HOW_TO_USE}
