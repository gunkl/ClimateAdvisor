# Configuration options

Every setting Climate Advisor asks for, in one place: what it does for the house, its default, the values it accepts, and when you might change it.

**Where they are.** The setup wizard asks for the basics when you add a zone. Everything is editable afterwards in **Settings → Devices & Services → Climate Advisor → Configure**. Configure opens a menu; each section below matches one entry in that menu, in the same order. Each zone (thermostat) has its own settings, except AI settings, which apply to every zone.

**Units.** Temperatures are shown and entered in the unit you choose (°F or °C). Defaults are given in °F with the °C value in brackets. A "degrees" value marked *difference* is a gap between two temperatures, not a reading (5°F of difference is about 2.8°C).

**Reading the tables.** *Setting* is the label you see in the form, with its internal name in `code` (the name in logs, diagnostics and the REST API). *Default* is what a new zone starts with. "Blank" means the field is empty and the feature is off or automatic, as the row says.

Submitting a zone's settings without changing any values leaves **Repairs** as it was. If an earlier change still needs a reload, its notice stays visible.

## Setup wizard

The wizard asks for these, in order. Each setting is explained in the Configure section named in brackets.

1. **Core:** Weather Service, Thermostat, Heating system, Notification Service ([Core Settings](#core-settings)).
2. **Unit:** Temperature Unit ([Core Settings](#core-settings)).
3. **Setpoints:** comfort, away and sleep temperatures ([Temperature Setpoints](#temperature-setpoints)). The vacation temperatures are only in Configure.
4. **Temperature sources:** indoor and outdoor source. If you pick a sensor or an input helper, the next screen asks which entity ([Temperature Sources](#temperature-sources)).
5. **Doors/windows and fan:** sensors, polarity, fan mode, fan entity ([Sensors & Fan](#sensors--fan)). Timing and fan-feedback settings are only in Configure.
6. **Linked zones:** only when you already have a zone: whether this one is a room of it ([Linked Zones](#linked-zones)). If the room uses that zone's home/away, the next step is skipped.
7. **Occupancy:** home/away, vacation and guest toggles ([Occupancy](#occupancy)).
8. **Schedule:** Zone Name, wake-up time, bedtime, briefing time and Daily Briefing Notifications ([Schedule](#schedule), [Notifications](#notifications)).

**Change zone setup** (**⋮ → Reconfigure** on the zone) changes only the Weather Service, Thermostat and Notification Service. The zone keeps its learning and settings, including its Heating system (change that in Core Settings).

**Repairs asking for a new token.** If GitHub refuses the token, a Repairs card asks you for a new one (a GitHub Personal Access Token, see [GitHub Integration](#github-integration)). The new token is tested before it is saved. (Until 0.9.101 the same happened for the built-in Claude API key; built-in Claude is gone.)

## Core Settings

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Zone Name** `zone_name` | The zone's name in Settings and in the dashboard's zone selector. | Your thermostat's name | Text, up to 50 characters |
| **Weather Service** `weather_entity` | The weather entity whose forecast drives the day type and the plan. Change it if you switch weather integrations. A daily forecast is used when the service has one; otherwise its twice-daily forecast (the National Weather Service), otherwise its hourly forecast. A service with none of these gets a warning here and a Repairs notice, and each day is then planned from the current outdoor temperature. The notice's fix step shows this setting so you can choose another service and save it there. | None (required) | A `weather` entity with a daily, twice-daily or hourly forecast |
| **Thermostat** `climate_entity` | The thermostat this zone controls. Each thermostat can belong to only one zone. | None (required) | A `climate` entity |
| **Temperature Unit** `temp_unit` | The unit for every temperature you see and type in Climate Advisor. Changing it needs a reload; Climate Advisor prompts you. Your settings are kept and shown in the new unit. | Fahrenheit | Fahrenheit (°F), Celsius (°C) |
| **Heating system** `heating_system` | What heats your home (asked on the first setup screen, and shown under Equipment in the dashboard Settings panel and under Core in the integration's Configure dialog; the same setting): forced air, radiators, underfloor heating, or a single room heater ([one heater without ducts](#one-heater-without-ducts-issue-2009)). For all but forced air, Climate Advisor learns a model of your system in the background and shows how it compares in the Debug tab, and the Radiator / underfloor model becomes available as the prediction engine (see Prediction engine below). Nothing switches to it automatically: the zone keeps using the Standard model (v4) until you choose it. | Forced air | Forced air, Radiators, Underfloor, Single room heater |
| **Heating Output, alpha** `heating_output_entity` | Early test feature (Issue #1987), for a boiler or heat pump that adjusts its power: a number from 0 to 100 that says how hard the heating works. Or the power sensor of an electric heater's smart plug (Issue #2149). See [Heating output](#heating-output-alpha-issue-1987). | Blank: heating counts as full power | A `number`, `input_number` or `sensor` |
| **Notification Service** `notify_service` | Where push notifications go, for example `notify.mobile_app_yourphone`. | `notify.notify` | A notify service, written `notify.<name>` |
| **Extra thermostat** `second_climate_entity` | A second thermostat that heats or cools the same space, for example a heat-pump split next to a boiler with radiators (Issue #1546). Climate Advisor then adds a **Heat source** selector to the zone. Clearing it removes the selector. Adding or removing it asks for a reload. A thermostat can belong to only one zone, as either thermostat. | None | A `climate` entity, other than the Thermostat |
| **Extra heating system** `second_heating_system` | What the extra thermostat heats with. Shown once an extra thermostat is saved. The Heating system above stays the main thermostat's. | Forced air | Forced air, Radiators, Underfloor, Single room heater |
| **Heat source** `heat_source` | Which thermostat heats and cools: the main one, the extra one, or both. Shown once an extra thermostat is saved; the same value as the Heat source entity (see below). A change here applies at once, with no reload. | Main | Main thermostat, Second thermostat, Both |
| **Backup takeover delay** `backup_takeover_delay_seconds` | How long the thermostat in use must stay unresponsive before the other one takes over (Issue #1983), also after a restart, so a short Wi-Fi drop changes nothing. Shown once an extra thermostat is saved and removed with it. A change applies at once: a wait already running uses the new delay minus the time already waited. | 2 minutes | 1 to 60 minutes |
| **Backup takeover** `backup_takeover` | What happens once that wait is over and the thermostat in use is still not responding (Issue #1983). **Right away**: the other one takes over. **Only if too cold or hot**: it stays off unless the room goes past the heating or cooling temperature in force (the Heat / Cool Threshold sensors' numbers) by the margin below; then it takes over. **Never, just notify**: it stays off unless the room passes the lowest or highest safe temperature (blank: the vacation temperatures in force). With every choice it takes over past those safe temperatures. You get one notification when it is held, one when it takes over (with the room temperature), and, with the last two choices, one when the thermostat in use is back. Once it has taken over it keeps the job until then, even if the room recovers. While the job is off (an open door or window, the whole-house fan, an Off day) it is not started, as on a zone whose thermostat works. Shown once an extra thermostat is saved and removed with it; applies at once (a change to Right away after the wait lets the other one take over now; a stricter choice never stops one that already took over). | Right away | Right away, Only if too cold or hot, Never, just notify |
| **Backup takeover margin** `backup_takeover_margin_f` | Used with **Only if too cold or hot**: how far past the heating or cooling temperature in force the room may go before the other thermostat takes over (Issue #1983). It never waits past the lowest or highest safe temperature. Shown in your unit, stored in °F. Applies at once. | 4°F (2.2°C) | 1–10°F (0.6–5.6°C) |
| **Wait before switching back** `switch_back_delay_seconds` | Once the other thermostat has taken over: how long the first one must respond without a break before it gets its job back (Issue #1983), so flaky Wi-Fi does not start and stop the backup. If it drops out again, the wait starts over. 0 switches back at once. Shown once an extra thermostat is saved and removed with it. A change applies at once: a wait already running keeps the time already waited. | 10 minutes | 0 to 60 minutes |

### One heater without ducts (Issue #2009)

Choose **Single room heater** as the Heating system when one heater without ducts warms the zone: a gas wall heater, a pellet stove with a thermostat, or an electric heater. It warms its own room first, and the other rooms get their share through open doors.

- **Cooler rooms are treated as normal.** While heating, the Rooms card says a room away from the heater is normally cooler, and one near it warmer, instead of suggesting a register or valve you do not have. Set each room's **Target offset** (for example 3 °F lower in the bedrooms) so it is judged against what you expect. The measured gaps stay on the card.
- **No blower features.** Blower balancing and the fireplace's blower option are left out, as with radiators.
- **Cooling works as before.** An air conditioner in the same zone keeps its register advice.
- **Learning.** Climate Advisor learns how the heater's warmth builds up and fades, in the background. The zone keeps using the Standard model (v4) until you choose the Radiator / underfloor model as its Prediction engine. In simulated homes that model was a little closer for pellet and other heavy stoves (about 0.1 °F over the next hour) and no better for quick electric heaters.
- **Changing from Radiators** keeps everything learned and your chosen prediction engine.

**What it needs:** a thermostat entity that turns the heater on and off. For a heater on a smart plug, create one with Home Assistant's **Generic thermostat** helper; use only a plug rated for the heater, and a heater its maker allows to be switched that way. To count the far rooms too, use an average of several rooms as the [indoor temperature](#main-sensor-location-issue-1838).

**What it can't do:** light a stove you feed or light by hand, or heat one far room on its own.

### Heating output, alpha (Issue #1987)

A modulating boiler or an inverter heat pump can run for hours at a third of its power. The thermostat only says
"heating", so Climate Advisor counts that as full power and learns a heater that is far too weak. If your equipment
reports how hard it works (often called modulation level, compressor load or relative power), choose that entity as
**Heating Output**. It must read 0 to 100, where 100 is the most the equipment can give; if yours reports a frequency,
make a template sensor that turns it into a percentage ([example](#thermostat-that-does-not-report-heating)).
Leave the setting blank for heating that is simply on or off. For an electric heater with more than one setting, choose
its power sensor: see [the next section](#electric-heater-with-a-power-sensor-alpha-issue-2149).

What changes with a value from 0 to 100:

- The Standard model (v4) and the Radiator / underfloor model count heating time by the real output in their nightly
  learning. In simulated modulating homes this cut the error in the heating the house is thought to need from about 40
  percentage points to under 5 in most cases.
- While the entity cannot be read, heating time is left out of the learning. It is never counted as full power.
- Heating recorded before you chose the entity is left out too, so the model relearns your heating over the next week or
  so. Until a new model is usable, the one in use is kept.
- The [Heating demand](#heating-demand-issue-1987) sensor can then learn a modulating home. Without the real output it
  stays empty there.
- It applies to the main thermostat. An extra thermostat's heating still counts as full power.
- Climate Advisor only reads the entity. No heating or cooling control changes.

Why it is an early test feature:

- Forecasts still picture the heating as fully on or off. The average heat is right, but the forecast line swings more
  than a steadily running device does, and run lengths are counted as minutes at full power.
- The older v3 rates are not scaled. They measure how fast the room warmed as the heating really ran, so they describe
  its usual output, not its full power.
- A forced-air home held at one temperature day and night gives little to learn from: the output and the room hardly
  move. The learned house can then be well off. A night setback helps a lot.

### Electric heater with a power sensor, alpha (Issue #2149)

A room heater on a smart plug often has a medium and a high setting. The thermostat only says "heating" for both. If the
plug measures power, choose its power sensor (in W or kW) as **Heating Output**. Climate Advisor recognises it by its unit.

- You enter no wattage. Climate Advisor finds the heater's usual power in its own recorded heating, whatever the heater's
  size, and again every night. A changed setting or another heater needs nothing from you.
- Heating is learned per watt, so days on medium and days on high teach the same house.
- Forecasts, pre-heating and the heating rates use the setting the heater runs at now, or ran at last. A new setting
  counts within about 15 minutes; a short spike does not count. The planned overnight strategy follows at its
  next refresh.
- While the sensor cannot be read, heating time is left out of the learning, never counted as full power. While the
  thermostat heats but the heater draws next to nothing (its own thermostat cut out), that time counts as no heat.
- Heating recorded before you chose the sensor has no watts and is left out, so allow about a week of heating. Until then
  the rates learned before stay in use.
- The [Heating demand](#heating-demand-issue-1987) sensor is a share of the highest setting you really use.
- The older v3 rates are not scaled. They describe the heater as it usually ran.
- It applies to the main thermostat. An extra thermostat's heating counts as the usual power. Costs do not use the sensor.

**To see whether it works**, open the Debug page: *Heater power, what it learned* (Issue #2184) is there once a power sensor is
chosen. It lists:

- the hours of heating it learned from, and the hours left out because the sensor could not be read;
- each setting it found, for how long it saw it, and how fast your home warms at that setting;
- the setting the forecast and pre-heating count on, and the one that stands for 100% of Heating demand.

Before the first nightly refit it shows how much heating it has recorded instead. The plug's own sensor in Home Assistant
shows the power at this moment.

Good for heaters that turn all their electricity into heat: an electric radiator, a panel, fan, oil-filled or infrared
heater, electric floor heating. **Not for** a heat pump or air conditioner, whose heat per watt changes with the weather,
and not for a gas, oil or pellet heater, whose fan or pump uses about the same power however hard it burns. For those use a
value from 0 to 100 as above, or leave the setting blank.

The sensor must measure only this heater. A heater that always runs at one setting gains little from it, except when you
replace it. In simulated homes with a heater turned from medium to high that day, the forecast one hour ahead was wrong by
0.1 °F instead of 1.6 °F (0.07 °C instead of 0.9 °C).

### Thermostat that does not report heating

Climate Advisor counts heating and cooling only when the thermostat itself says so, in its `hvac_action` attribute
(`heating` or `cooling`). Some heat pumps, for example a Daikin connected through Faikin and MQTT, report only the mode
they are set to. The house is still kept comfortable, but there is no runtime and nothing is learned about how fast
the house heats and cools. Climate Advisor never guesses this from the mode, the fan or the temperature.

If the heat pump has a sensor for its **compressor frequency**, Home Assistant can add what is missing. The example below
makes two things: a thermostat entity that passes everything on to the real one and reports `hvac_action`, and a sensor
with the compressor's output in percent for [Heating output](#heating-output-alpha-issue-1987).

**You need Home Assistant 2026.10 or newer**, the first version with template thermostats. On an older version, update
Home Assistant first.

```yaml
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
        min_temperature: 61
        max_temperature: 86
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
```

**Setting it up**

1. Copy the example into `configuration.yaml`. If you already have a `template:` section, add the two parts to it: a
   second `template:` line would replace the first.
2. Replace `climate.your_heat_pump` and `sensor.your_compressor_frequency` with your own entities.
3. Set `min_temperature` and `max_temperature` to the `min_temp` and `max_temp` your real thermostat shows in
   **Settings > Tools > States**, in the unit Home Assistant uses (the example is in °F). If it also shows a
   `target_temp_step`, add `target_temperature_step:` with that number.
4. Set `maximum_hz` to the highest frequency your unit reaches. Look in its data sheet, or at the sensor's history on a
   very cold day. 100 is only an example.
5. Restart Home Assistant and check that the new thermostat shows heating while the compressor runs.
6. Choose the new thermostat as the zone's **Thermostat** in Core Settings, and `sensor.compressor_output` as **Heating
   Output**.

**What it reports**

| Heat pump | Compressor | `hvac_action` |
|---|---|---|
| Off | Any | `off` |
| Heat, Cool or Dry | Running | `heating`, `cooling` or `drying` |
| Any other mode, such as Auto | Running | Nothing: the mode does not say which of the two it is doing |
| On, any mode | Stopped (0 Hz) | `idle` |
| On, any mode | Sensor unavailable | Nothing, never `idle`. That time is not counted as heating, and you can still control the heat pump |
| Unavailable | Any | The new thermostat is unavailable too, also after a restart until the heat pump is back |

**Good to know**

- **One outdoor unit, one indoor unit.** With several indoor units on one outdoor unit, the compressor may be running for
  another room, and this example would then report heating in a room that gets none. Use a sensor that belongs to the
  indoor unit instead, if there is one.
- **Defrost.** While a heat pump melts ice off its outdoor unit, the compressor runs but the room gets no heat. That looks
  like heating here. If your unit reports defrosting, add these two lines before the `{% elif not is_number` line, with
  your own sensor; that time is then not counted as heating:

  ```jinja
  {% elif is_state('binary_sensor.your_defrost_sensor', 'on') %}
    defrosting
  ```

- **Control it from one place.** Use the new thermostat in dashboards, automations and voice assistants. Do not choose the
  real one in another zone or as the Extra thermostat, and turn off schedules in the maker's app and automations that set
  it: two controllers would undo each other. A change with the remote still shows on the new thermostat, and Climate
  Advisor treats it as a change by hand.
- **Heating Output applies only to a zone's main thermostat.** An extra thermostat's heating counts as full power, so a
  heat pump whose output should count needs to be the main thermostat of its own zone.
- **Fan speed, swing and presets** stay on the real thermostat; the example passes on only mode and temperature.

### Two thermostats in one zone: the Heat source selector (Issue #1546)

When a zone has an extra thermostat, its device gets a **Heat source** entity (`select`, in the device's Configuration section) with **Main**, **Second** and **Both**. It starts at **Main**, so nothing changes until you pick. It is the same value as the Heat source setting: a change in either place shows in the other, and it is kept across restarts. Climate Advisor never picks a source by itself; your own automations do, for example by electricity price or when you leave.

What happens:

- **Heating** runs on the selected thermostat if it can heat; otherwise on the other one. **Cooling** works the same way. What each thermostat can do comes from the modes it offers, so a heat-only boiler thermostat never gets a cooling command, and the zone can cool as long as either thermostat can.
- **Both** runs every thermostat that can do the current job.
- The thermostat not in use is turned **off once** when it stops being needed (when you switch, or when the job changes between heating, cooling and off). On a cooling day, heating is off on both.
- **Changing the selection** turns the thermostat you leave off and gives the new one the current mode and setpoint at once.
- **Changing a thermostat by hand** gets the same grace as today (Manual override grace period). During the grace Climate Advisor leaves that thermostat alone, also with **Both** (it gets neither the mode nor the setpoint). When the grace ends, Climate Advisor takes it back: a thermostat that should be off is turned off, and with **Both** it gets the current mode and setpoint again. An open door or window, the whole-house fan or an Off day count, so the thermostat follows them.
- **After a restart or a reload** (for example after saving the Heat source together with another setting), the selection applies again: the selected thermostat takes over the current job and a thermostat that should be off is turned off once.
- If the thermostat in use **stops responding**, the other one takes over only after it has stayed unresponsive for the whole **Backup takeover delay** (2 minutes unless you change it, Issue #1983), also when Home Assistant starts while it is offline. During that wait the other thermostat stays off, whatever Climate Advisor would command meanwhile: commands keep going to the thermostat in use, which ignores them while it is offline, exactly as a zone with one thermostat would. So a short Wi-Fi drop changes nothing and sends no notification. The wait is the same even if the room gets cold meanwhile (at most 60 minutes). When the wait is over, what happens next is the **Backup takeover** setting: with **Right away** (the default) the other thermostat takes the job with the current target, and you get a notification (entity health notifications); with **Only if too cold or hot** or **Never, just notify** it stays off, you get a notification saying at what room temperature it would start, and it takes over (with another notification) only once the room passes that temperature. The Status card says which, and with Right away the Next Automation card shows when the other thermostat takes over. If no room temperature can be read (for example the indoor reading is the silent thermostat's own and the other one reports none), it stays off and Status says so. When the thermostat is back after the other one took over, the other one keeps the job until the first has responded without a break for **Wait before switching back** (10 minutes unless you change it); a thermostat that comes back already running is turned off meanwhile, so only one runs. Then Climate Advisor returns to the selected one, turns the other off and sends one notification that it is back. Dropping out again during the wait starts it over and sends nothing new. The Next Automation card shows when it switches back. There is no wait when you pick another choice with the Heat source selector, when the other thermostat stops responding too, when only the first one can do the job (for example cooling), or when the other one never took over. The wait does not survive a restart or a reload of the zone: Climate Advisor then switches back at once. If the other thermostat was already heating or cooling when Home Assistant started, it keeps running. An explicit choice is never held back: picking the other thermostat (or Both) with the Heat source selector makes it run at once.
- A main sensor away from the thermostats steers the thermostat in use, and with **Both** each running one, on its own setting ([Main sensor location](#main-sensor-location-issue-1838)).
- **The thermostat's fan** (Fan mode "HVAC fan" or "Both") runs on a forced-air thermostat: the one in use when it is forced air, else the one whose Heating system or Extra heating system is Forced air, whichever thermostat heats or cools. With neither set to Forced air, it runs on the thermostat in use. Climate Advisor turns the fan off on the same thermostat it turned it on, also after the job or the selection changed.
- **Learning (Issue #1546, part 2).** Each thermostat learns how fast it heats and cools your house from the time it runs on its own; what the house itself does (how fast it loses heat, the sun, the wind) is learned once and shared. The time both run together teaches Climate Advisor how the two work as a team. Radiators and underfloor heating keep warming the room for a while after they stop, and that warmth counts toward them, also right after you switch to the other thermostat. A thermostat you switch on by hand teaches itself, whatever the selection. A thermostat that reports `auto` instead of heating or idle counts as running while the last mode it got (from Climate Advisor or from you) was Heat or Cool. The main thermostat keeps everything it learned so far; the extra thermostat starts learning when you add it, and starts afresh if you pick a different extra thermostat. Time Climate Advisor did not see (Home Assistant stopped, an older version running, or the extra thermostat removed for a while) is left out of the extra thermostat's learning.
- **Planning (Issue #1546, part 2).** Pre-heating, the early turn-down before bedtime, time-of-use pre-heating, the chart's forecast and the briefing use what was learned for the thermostat in use. Changing the Heat source re-plans at once, the same way a new wake-up time or bedtime does. If the turn-down before bedtime has already started on radiators or underfloor heating and you switch to a thermostat that stores less heat, the turn-down ends and the room is held at the daytime temperature until bedtime. While a thermostat is still learning a mode, Climate Advisor plans that mode with its starting values, as in a new zone; the other mode keeps using what was learned. During that time the chart draws that mode with the main thermostat's response.
- **Both (Issue #1546, part 2).** Climate Advisor plans from the slower of the two thermostats, so pre-heating starts in time. Once both have run together at least 5 times (each time at least 30 minutes) and for at least 5 hours in all, it plans from how fast they warmed or cooled the house together. Five runs is the amount Climate Advisor already asks for before it trusts a newly learned heating response; the 5 hours spread the runs over different weather.

The entity id below is what a zone titled "Living Room" gets; check yours under Settings, Devices, Climate Advisor.

By electricity price (a sensor with your current price per kWh):

```yaml
automation:
  - alias: Heat with the heat pump when electricity is cheap
    triggers:
      - trigger: state
        entity_id: sensor.your_electricity_price
    actions:
      - action: select.select_option
        target:
          entity_id: select.living_room_heat_source
        data:
          option: "{{ 'second' if states('sensor.your_electricity_price') | float(1) < 0.20 else 'main' }}"
```

By away mode (the heat pump keeps the house warm while you are out):

```yaml
automation:
  - alias: Heat source follows home and away
    triggers:
      - trigger: state
        entity_id: group.family
    actions:
      - action: select.select_option
        target:
          entity_id: select.living_room_heat_source
        data:
          option: "{{ 'main' if is_state('group.family', 'home') else 'second' }}"
```

By outdoor temperature (both run on the coldest days). The numbers are in your sensor's unit: `0` and `2` for °C, or `32` and `36` for °F:

```yaml
automation:
  - alias: Both heat sources below freezing
    triggers:
      - trigger: numeric_state
        entity_id: sensor.outdoor_temperature
        below: 0  # 32 for °F
        id: cold
      - trigger: numeric_state
        entity_id: sensor.outdoor_temperature
        above: 2  # 36 for °F
        id: mild
    actions:
      - action: select.select_option
        target:
          entity_id: select.living_room_heat_source
        data:
          option: "{{ 'both' if trigger.id == 'cold' else 'main' }}"
```

On a dashboard, a tile card with the three choices in a dropdown:

```yaml
type: tile
entity: select.living_room_heat_source
features:
  - type: select-options
```

Or a button that moves to the next choice on each press (Main, Second, Both, then Main again):

```yaml
type: button
entity: select.living_room_heat_source
show_state: true
tap_action:
  action: perform-action
  perform_action: select.select_next
  target:
    entity_id: select.living_room_heat_source
  data:
    cycle: true
```

## Temperature Setpoints

All setpoints accept 40–95°F (4–35°C), in steps of 1°F (0.5°C). If a combination would make the heat and AC fight, or settle somewhere odd, a warning appears next to the field. Press Submit again to keep it.

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Comfortable Heating Temperature** `comfort_heat` | The house is heated up to this while someone is home and awake. | 68°F (20°C) | 40–95°F |
| **Comfortable Cooling Temperature** `comfort_cool` | The house is cooled down to this while someone is home and awake. | 74°F (23.5°C) | 40–95°F |
| **Away Heating Temperature** `setback_heat` | The lower heating target while nobody is home. Lower saves more but takes longer to recover. | 63°F (17°C) | 40–95°F |
| **Away Cooling Temperature** `setback_cool` | The higher cooling target while nobody is home. | 79°F (26°C) | 40–95°F |
| **Sleep Heating Temperature** `sleep_heat` | The heating target from bedtime to wake-up, when someone is home. | 64°F (18°C) | 40–95°F |
| **Sleep Cooling Temperature** `sleep_cool` | The cooling target from bedtime to wake-up, when someone is home. | 72°F (22°C) | 40–95°F |
| **Vacation Heating Temperature** `vacation_heat` | The heating target while the vacation toggle is on. Set it for a deeper setback on long trips. Configure only. | Blank: away heating minus 3°F (about 1.5°C) | 40–95°F, or blank |
| **Vacation Cooling Temperature** `vacation_cool` | The cooling target while the vacation toggle is on. Configure only. | Blank: away cooling plus 3°F (about 1.5°C) | 40–95°F, or blank |
| **Lowest Safe Temperature** `safety_heat` | Issue #1983: the coldest the house may get. When set, no heating temperature Climate Advisor uses goes below it: comfort, away, sleep, vacation, a time-of-use pre-cool or widening and the fireplace hold are all raised to it (the Heat Threshold sensor's `at_safety_limit` attribute shows when it sets the heating edge). Must be below every cooling temperature on the page (the form refuses it otherwise); a warning appears when it overrides a heating temperature on the page or is below 45°F (7°C). Applies at once, no reload; no number entity. Configure only. With an extra thermostat, the backup takes over below it whatever the **Backup takeover** choice, **Never** included (after the takeover delay). | Blank: no limit; where a limit is needed (a backup thermostat's safety limit), the vacation heating temperature in force is used | 40–95°F, or blank |
| **Highest Safe Temperature** `safety_cool` | Issue #1983: the warmest the house may get. When set, no cooling temperature Climate Advisor uses goes above it, and a time-of-use pre-heat stops at it (the Cool Threshold sensor's `at_safety_limit` attribute shows when it sets the cooling edge). Must be above every heating temperature on the page; a warning appears when it overrides a cooling temperature on the page. Applies at once, no reload; no number entity. Configure only. With an extra thermostat, the backup takes over above it whatever the **Backup takeover** choice, **Never** included (after the takeover delay). | Blank: no limit; where a limit is needed, the vacation cooling temperature in force is used | 40–95°F, or blank |
| **No cooling below outdoor** `cool_lockout_outdoor_temp` | Issue #1699: no cooling once the outdoor temperature has been below this for an hour (Issue #2170: so an outdoor sensor that reads wrong for a while changes nothing); cooling is allowed again as soon as it is 2°C (3.6°F) above it. A house hotter than the ceiling by more than the day's overshoot tolerance still gets cooling. A missing outdoor reading keeps the last state; none since startup means no lockout. Configure only. | Blank (no lockout) | −20–110°F (−30–45°C), or blank |
| **No heating above outdoor** `heat_lockout_outdoor_temp` | Issue #1699: no heating once the outdoor temperature has been above this for an hour (Issue #2170: so an outdoor sensor that reads wrong for a while, such as one whose battery is changed indoors, cannot turn the heating off); heating is allowed again as soon as it is 2°C (3.6°F) below it. A house colder than the floor by more than the day's overshoot tolerance still gets heating. Must be at least 2°C (3.6°F) above the cooling lockout, so both can never be engaged at once (the form rejects a closer pair). Configure only. | Blank (no lockout) | −20–110°F (−30–45°C), or blank |
| **Heating and cooling allowed** `hvac_season` | Issue #1699 (wording #1715): which the thermostat may use. The choice stays until the occupant changes it; it does not follow the calendar. Heating only: never switches to cooling (warm days get window/blind advice); Cooling only is the reverse. A house far past its comfort range still gets the blocked side until it is back in range. Configure only. | Heating and cooling (as needed) | Heating and cooling (as needed), Heating only, Cooling only |

## Temperature Sources

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Outdoor Temperature Source** `outdoor_temp_source` | Where the outside temperature comes from. Pick a sensor if you have one outside: it is usually closer to your house than the weather service. | Weather service | Weather service, Dedicated sensor, Input helper |
| **Outdoor Temperature Entity** `outdoor_temp_entity` | The outdoor sensor or input helper, when the source above is not the weather service. Picking one here also switches the source to match. | Blank | A temperature `sensor` or `input_number` |
| **Outdoor Humidity Sensor** `outdoor_humidity_entity` | Shown on the Status chart, with how warm or cold it feels outside. Chart only: no heating or cooling decision uses it. | Blank: found automatically | A humidity `sensor` |
| **Sunlight Forecast Sensor** `sunlight_forecast_entity` | A sensor that lists the sunlight expected in the coming hours, so the indoor forecast can tell a bright day from a grey one. Used only where it makes the forecast more accurate. See [the sun in the indoor forecast](#sun-in-the-indoor-forecast). | Blank: the sun's height alone | A `sensor` |
| **Indoor Temperature Source** `indoor_temp_source` | Where the indoor temperature comes from. The thermostat's own sensor is fine for most homes; pick a room sensor if the thermostat sits somewhere unrepresentative. | Climate entity | Climate entity, Dedicated sensor, Input helper |
| **Indoor Temperature Entity** `indoor_temp_entity` | The indoor sensor or input helper, when the source above is not the thermostat. | Blank | A temperature `sensor` or `input_number` |
| **Main Sensor Location** `main_sensor_location` | Where the main indoor sensor is. At the thermostat: the thermostat holds the comfort temperature at its own sensor. Away from the thermostat: the main sensor is a separate sensor or an averaging helper elsewhere in the room, and Climate Advisor adjusts the thermostat all day so that sensor reaches the comfort range. See [Main sensor location](#main-sensor-location-issue-1838). Shown only when the indoor source is a dedicated sensor or input helper. | At the thermostat | At the thermostat, Away from the thermostat |
| **Extra Thermostat Sensor Location** `second_main_sensor_location` | Main Sensor Location for the extra thermostat (Issue #1546): whether the main indoor sensor is the extra thermostat's own sensor or away from it. Shown when the indoor source is a dedicated sensor or input helper and an extra thermostat is saved. | At the thermostat | At the thermostat, Away from the thermostat |
| **Indoor Humidity Sensor** `indoor_humidity_entity` | Shown on the Status chart, with how warm the room feels. Chart only. | Blank: found automatically | A humidity `sensor` |
| **Sleep Indoor Temp Sensor** `sleep_indoor_temp_entity` | A bedroom sensor used while the sleep schedule is active and someone is home (not while you are Away or on Vacation: then the thermostat's own reading is used), so the bedroom (not the hallway) stays on target. Climate Advisor nudges the thermostat up to 4°F (2°C) past your sleep temperature to get there. If the sensor goes missing, the main sensor is used. | Blank: off | A temperature `sensor` |
| **Sleep Humidity Sensor** `sleep_indoor_humidity_entity` | The bedroom humidity, shown on the Status chart at night. Chart only. | Blank: found automatically | A humidity `sensor` |
| **Thermostat Finer Sensor** `thermostat_companion_sensor` | Many thermostats show whole degrees but have a finer sensor on the same device. Auto uses it once it proves to be the same reading (68.54°F instead of 69°F) and falls back to the thermostat if it goes missing or disagrees. Applies only when the indoor source is the thermostat. Choose Off if the finer reading looks wrong. | Auto | Auto, Off |
| **Recalibration Guard** `thermostat_recalibration_guard` | Some thermostats read several degrees too high for up to about 40 minutes after the furnace shuts itself off (its high-limit safety trips) while the room is still below the setpoint. On: Climate Advisor spots the jump, logs a warning, shows a Repairs notice (removed after 7 days without a trip so the next trip shows again; its Fix step offers "It's been fixed", "Ignore until it stops and comes back" and "Ignore forever"), keeps those readings out of thermal learning, and reads the room from the sleep sensor or a dedicated indoor sensor until the thermostat settles. Applies only when the indoor source is the thermostat. Off ignores the jump. | On | On, Off |

### Sun in the indoor forecast

Issue #2134. The sun warms a house, more through some windows than others, and for longer in June than in December. The indoor forecast learns how much your home warms from it.

**Without any setting:** Climate Advisor works out the real sun for your home's location and date (**Settings > System > General** in Home Assistant). Every night it learns your home twice, once with the real sun and once with a fixed 8 AM to 6 PM one, and keeps the one that describes your home better. Nothing is sent anywhere for this. Without a location it uses the fixed sun.

**With clouds (optional):** choose a **Sunlight Forecast Sensor**. After about a week of recorded values, Climate Advisor also learns your home with the expected sunlight and uses it only if it does better than the sun's height alone. This helps most in homes with a lot of sunny glass; many homes gain nothing, and then it isn't used. Each zone learns separately, so choose the sensor in every zone that should try it.

**Analysis > Your house** shows today's sunrise and sunset, how sunny the rest of the day should be, and which sun the forecast uses.

What to expect: a more accurate indoor forecast line. It hardly changes when the heating or cooling runs.

#### A sunlight sensor from Open-Meteo

[Open-Meteo](https://open-meteo.com) is a free weather service (for private use) that needs no account. Add this to `configuration.yaml`, put in your own coordinates, and restart Home Assistant. **Your coordinates are sent to that service**; one decimal place is close enough.

```yaml
sensor:
  - platform: rest
    name: Sunlight forecast
    unique_id: sunlight_forecast
    resource: https://api.open-meteo.com/v1/forecast
    params:
      latitude: "52.5"
      longitude: "13.4"
      hourly: shortwave_radiation
      forecast_days: "7"
      timeformat: unixtime
    scan_interval: 3600
    timeout: 30
    value_template: "{{ value_json.hourly.shortwave_radiation | max }}"
    unit_of_measurement: W/m²
    json_attributes_path: "$.hourly"
    json_attributes:
      - time
      - shortwave_radiation
```

Then choose `sensor.sunlight_forecast` as the **Sunlight Forecast Sensor**.

#### Your own source

Any sensor works if its attributes list the coming hours in W/m² on level ground, in one of these two ways:

| Attributes | Each value is |
|---|---|
| `forecast`: a list of `{"start": <time>, "value": <W/m²>}` | the average from `start` on, for up to an hour |
| `time` and `shortwave_radiation`: two lists of the same length | the average of the hour before its time |

A time is an ISO text or seconds since 1970; without a time zone it is your household's clock. A solar panel production forecast (in W or kWh) is not sunlight in W/m² and won't work directly. If the sensor stops giving values, the forecast goes on with your home's usual share of sunshine, and after two days it goes back to the sun's height alone at the next nightly learning.

### Main sensor location (Issue #1838)

Choose **Away from the thermostat** when the thermostat sits in a warm or cold spot and your main indoor sensor is somewhere else, for example a thermostat by the kitchen and an averaging helper that includes the cold end of the room. The thermostat stops heating when its own sensor reaches the comfort temperature, even though the room is still cold. With this setting, Climate Advisor raises the heat setpoint (or lowers the cool setpoint) in 2°F (1°C) steps, up to 4°F (2°C) past the comfort temperature and never past the other edge of the comfort range, until the main sensor reaches the range, then eases back. It works all day, for heating and cooling.

- During the sleep window a configured **Sleep Indoor Temp Sensor** leads, as before. At bedtime the thermostat starts from the bedtime temperature and follows the bedroom; at wake-up it starts from the morning temperature and follows the main sensor again.
- Climate Advisor holds off while you change the thermostat yourself or a manual override is active, while you are Away or on Vacation, while a door or window is open, during natural ventilation or a whole-house fan run, and while automation is off (observe-only).
- If a main sensor (a `sensor` entity) has not reported for 2 hours, the thermostat goes back to the plain comfort temperature until the sensor reports again. An `input_number` helper only changes when it is set, so it never counts as silent.
- In the sleep window, a bedroom sensor that has not reported for 2 hours does the same: the thermostat holds the plain sleep temperature, and the main sensor does not take over. The main sensor leads again only once the bedroom sensor has been silent for 12 hours or is unavailable.
- When Climate Advisor switches between heating and cooling, the thermostat gets the plain comfort temperature first and the adjustment starts again from there.
- In a zone with an extra thermostat, the adjustment goes to the thermostat in use. Each thermostat has its own setting (**Extra Thermostat Sensor Location** for the extra one). When the zone hands the job to the other thermostat, that thermostat starts from the plain comfort temperature. With **Both**, each running thermostat gets its own adjustment.
- The Status page shows the adjustment on the HVAC card (for example "Room 68°F target - thermostat set 72°F (4° above the target, raising)"), and the chart draws the thermostat setting as its own dashed line.
- The setting is shown only when the indoor source is a dedicated sensor or input helper; with the thermostat's own sensor as the source it does not apply.
- Keep **At the thermostat** when the main sensor is the thermostat's own sensor (or a sensor on the thermostat itself): the thermostat already controls the room.

How it works: [Remote-sensor outer loop](08-COMPUTATION-REFERENCE.md#remote-sensor-outer-loop-on-the-thermostat-setpoint-issue-1194-increment-a).

## Rooms

Up to 10 extra temperature sensors for this zone, one per room ("Office", "Kids' room"). Each room gets two sensors on the zone's device (since 0.9.129): `<room> comfort demand` (`heat needed` / `cool needed` / `satisfied` against the room's own target, `unavailable` when the sensor is missing, unavailable or silent for more than 120 minutes; attributes include the room temperature, the band it is judged against, the delta, whether the zone is observe-only, the zone's `heating_system` (`forced_air`, `radiators` or `underfloor`) and, since 1.0.42, `target` and `minutes_outside_target`, below) and `<room> comfort delta` (the signed distance outside the band in your unit; disabled by default). A sensor that drops out for 15 minutes or less does not make a room forget its state. The delta sensor is a temperature difference (device class `temperature_delta`), so changing its unit in the entity settings converts by scale only. Saving rooms raises the usual "reload needed" notice; new or renamed rooms appear after the reload it asks for, and a deleted room's sensors disappear at once. A room left on "Advice only" changes nothing in how the zone is controlled or learned; a room set to steer adjusts the thermostat (see below). Climate Advisor never controls dampers itself. Design: [rooms-spec.md](rooms-spec.md).

**Each room's own target (Issue #1587, since 1.0.42).** A room is judged against the zone's comfort range in force now (schedule, sleep, time-of-use) moved by its **Target offset**. While its **In use signal** is off it is judged with the zone's **Empty Room Margin** on both sides, so an empty guest room is not chased but never gets too cold or too hot; a signal that cannot be read counts as in use. While the zone is Away or on Vacation rooms are ignored for comfort: each room is judged against the zone's setback range itself, with no offset and no margin. The comfort demand sensor shows:

- `target`: the room's own range, `{low, high}` in your unit (the zone's range plus the offset, not widened by the margin); empty while Away or on Vacation;
- `target_low` / `target_high`: the range it is judged against now (the target, widened by the margin while the room is not in use, or the setback while away);
- `minutes_outside_target`: the room's comfort score, the minutes today its reading was outside the range it is judged against (since 1.0.56 only the time it was really outside; before, a room that had just come back inside still counted until it was well inside). It starts again at midnight, is kept across a restart (the time Home Assistant was down does not count), and does not count while Away or on Vacation. The dashboard's Rooms panel shows it too.

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Manage room** `room_manage` | Pick a room to edit, add a new one, or open **Room settings** (below) for all of the zone's rooms. Rooms are listed as "name — sensor name". Add is not offered once the zone has 10 rooms; the screen says so. | None | One of your rooms, Add a room, or Room settings |
| **Room name** `room_name` | A short name for the room, shown with its outputs. Surrounding spaces are removed. | Blank (required) | Up to 40 characters, one line, no invisible or control characters, different from the zone's other rooms (ignoring case) |
| **Temperature sensor** `room_sensor` | The temperature sensor in this room. It cannot be the zone's main indoor sensor, its outdoor sensor or one of the thermostat's own sensors (the zone already reads those). A sensor with no device class is accepted when it reports a number in °F, °C or K, and each sensor can belong to one room only. The bedroom sensor (Sleep Indoor Temp Sensor) can also be a room. | None (required) | A temperature `sensor` |
| **Target offset** `room_target_offset` | How far this room's target is from the zone's comfort range, in your unit: for example -2 for a bedroom kept 2 degrees cooler. It follows the zone's schedule, sleep, away and time-of-use changes. Any value is allowed; from 4 °F (2 °C) on the form warns once that one thermostat serves every room, so other rooms can end up too warm or too cold, and submitting again keeps it. The room's comfort demand and its steering use it (Issue #1587). | 0 | Any number (a temperature difference) |
| **Priority** `room_priority` | When rooms in use disagree, the higher priority wins; rooms of the same priority are averaged. Used by steering rooms (below). | Normal | High, Normal, Low |
| **In use signal** `room_in_use` | The room's one "in use" on/off entity: motion, presence or a helper your own automations set. Empty means always in use. The room's comfort demand uses it (an empty room gets the Empty Room Margin), and so does steering: a room set to steer "while in use" steers while it is on, and a steering room that is not in use counts only once it is past the margin. A signal that cannot be read counts as in use (since 1.0.42; before, "while in use" did not steer then). A room that already steered "while in use" before 1.0.40 shows its occupancy sensor here. | Blank: always in use | A `binary_sensor`, `input_boolean` or `switch` |
| **Balance this room** `room_balance` | Include this room when Climate Advisor evens out the rooms. Since 1.0.41 the blower learning measures only these rooms; running the blower to balance them comes in a later release (Issue #1587). | On | On, Off |
| **Balance signal** `room_balance_entity` | Optional on/off entity: the room balances only while this setting and the entity are both on. An entity that cannot be read counts as on. Since 1.0.41 the blower learning measures only these rooms; running the blower to balance them comes in a later release (Issue #1587). | Blank: not used | A `binary_sensor`, `input_boolean` or `switch` |
| **Steers the thermostat** `room_drives` | Advice only, or let this room steer heating, cooling or both. See [Rooms that steer the thermostat](#rooms-that-steer-the-thermostat-issue-1353). | Advice only | Advice only, Heating, Cooling, Heating and cooling |
| **When it steers** `room_when` | When a steering room counts. Empty means always. "While in use" needs the room's **In use signal**. A room set to steer heating and cooling during sleep is the zone's bedroom sensor. | Always | Always, On a schedule, During sleep, While in use |
| **Schedule start** `room_schedule_start` | For "On a schedule": the local time steering starts. | Blank | A time |
| **Schedule end** `room_schedule_end` | For "On a schedule": the local time steering stops. It can be after midnight, and must differ from the start. | Blank | A time |
| **Has the fireplace** `room_fireplace` | Turn on for the room your fireplace or wood stove is in. While the fire burns, and until this room is back within about 1 °F of the main sensor (at most 6 hours after the fire goes out), the room does not steer the thermostat and does not count for blower balancing or its register advice, so the other rooms keep the home comfortable. See [The fireplace room](#the-fireplace-room-issue-1920). Give this room its own temperature sensor placed away from the fireplace, out of its direct heat. With no room set, the room whose temperature sensor is the **Fireplace Room Sensor** counts as the fireplace room. Only one room can have it. | Off | On, Off |
| **Delete this room** `delete_room` | Turn on and submit to delete the room you are editing. Shown only when editing. | Off | On, Off |

### Room settings (Issue #1587)

**Room settings**, the last choice in the Rooms list, holds the settings for all of the zone's rooms. The blower settings are used since 1.0.41 (blower learning, below) and the Empty Room Margin since 1.0.42. Temperatures are shown in your unit and saved in °F. The blower settings appear only for a zone with forced-air heating or cooling whose thermostat can run its fan on its own (it lists fan modes); the Settings tab shows the room settings only for a zone with rooms. Design: [Release 5 in rooms-spec.md](rooms-spec.md#release-5-1587-rooms-with-their-own-targets-priority-in-use-and-blower-balancing).

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Empty Room Margin** `room_idle_margin_f` | How far past its own target a room that is not in use may drift before it counts, so an empty guest room is not chased but never gets too cold or too hot. | 2 °F (1.1 °C) | 0.5 to 10 °F (about 0.3 to 5.6 °C) |
| **Blower Balancing Learning** `blower_balance_learning` | Learn whether running the furnace blower on its own brings the rooms closer to their targets, with short test runs while the home is away, and publish the result for your own automations. | On | On, Off |
| **Blower Balancing Runs** `blower_balance_runs` | Let Climate Advisor run the furnace blower when the rooms drift apart and its learning says the blower helps. Off keeps only the learning, for your own automations. | On | On, Off |
| **Blower Balancing Start** `blower_balance_start_spread_f` | How far the rooms must be from their targets, on average, before a blower balancing run starts. | 2 °F (1.1 °C) | 0.5 to 10 °F (about 0.3 to 5.6 °C) |
| **Blower Tests While Home** `blower_trials_when_home` | Also allow the blower test runs while people are home, for homes that are rarely empty. Turn it on if someone is usually home, to learn faster; the Rooms card says so while this season's learning is unfinished. Off: tests run only while the home is away. | Off | On, Off |

**Blower learning (from 1.0.41).** With **Blower Balancing Learning** on, Climate Advisor learns whether running the furnace blower on its own (no heating or cooling) evens out the rooms. It learns from every time the blower runs on its own, such as the thermostat's own fan after a heating or cooling run, Fan Minimum Runtime or your own automations, and subtracts how much the rooms would have evened out anyway. It also runs **blower tests**: about 10 minutes after the home empties, while heating and cooling are idle, it turns the blower on for 15 minutes, then back to auto (at most one an hour and 6 a day, only when the rooms are at least 1 °F apart). With **Blower Tests While Home** on, tests also run while people are home (at most 3 a day, only when the rooms are at least 2 °F apart, never during the sleep schedule). A test never runs in observe-only, while the fireplace burns, or when the Humid-Air Guard, Outdoor Air Not Suitable or HVAC Fan Restriction would keep the blower off, and it stops early when heating or cooling starts, a fire is lit or someone comes home. If you change the blower during a test, Climate Advisor leaves it as you set it. If you turn the fan on within a few minutes after a test or run ended, it may be turned off once: turn it on again and it stays on. Test minutes count toward Fan Minimum Runtime. The results, per situation (heating or cooling season, a door or window open, and how long since heating or cooling ran), show on the dashboard's Rooms card and in the `blower_balance` attribute of the zone's Fan Status sensor: "helps" after 5 runs that evened the rooms by 0.5 °F or more on average, "doesn't help" after 5 runs that did not, "not known yet" before that. Details: [rooms-spec](rooms-spec.md#step-4-blower-learning-as-built-in-1041).

**Blower balancing runs (from 1.0.43).** With **Blower Balancing Runs** and **Blower Balancing Learning** on, while someone is home, Climate Advisor runs the furnace blower on its own when the rooms are at least **Blower Balancing Start** away from their targets and the learning says the blower helps in the current situation. The blower runs until the rooms are within 1 °F (or half the start, if that is smaller), for at most 30 minutes, then Climate Advisor waits at least 30 minutes before another run. It needs heating and cooling idle (and the thermostat's own after-run fan finished), and never runs in observe-only, while away, while the fireplace burns, or when the Humid-Air Guard, Outdoor Air Not Suitable, HVAC Fan Restriction or your fan override keeps the blower off. Runs can happen during the sleep schedule. It stops early when heating or cooling starts, a fire is lit or everyone leaves. If you change the blower during a run, Climate Advisor leaves it as you set it. Run minutes count toward Fan Minimum Runtime and feed the learning. The entity **Blower would help balance** (`binary_sensor.<zone>_blower_would_help_balance`) is on whenever Climate Advisor would run the blower for this, even with Blower Balancing Runs off, so you can use it in your own automations; it is off while heating or cooling runs, and unavailable while Blower Balancing Learning is off. Details: [rooms-spec](rooms-spec.md#step-5-blower-balancing-runs-as-built-in-1043).

### Rooms that steer the thermostat (Issue #1353)

A room set to steer makes Climate Advisor adjust the thermostat for that room, the same way the bedroom sensor works at night: the thermostat setpoint goes up (heating) or down (cooling) a little at a time, at most 4 °F (2 °C), until the room is in the comfort range, then steps back.

- **The main sensor still decides.** Whether to heat or cool, the comfort range and every pause (a door or window open, away, a manual change, the fireplace, the fan) come from the zone's main sensor and settings, exactly as before. The rooms only decide how far the thermostat is pushed.
- **Groups.** The rooms that steer heating and count right now form the heating group, the rooms that steer cooling form the cooling group, and each group uses the average of its rooms.
- **Own targets and priority (Issue #1587, since 1.0.42).** Each room steers for its own target: its reading less its **Target offset** (a bedroom kept 2 °F cooler that is 2 °F below the rest counts as on target). A room whose **In use signal** is off counts only once it is further than the **Empty Room Margin** from the target, on the side being heated or cooled. When the rooms that count disagree, the highest **Priority** among them wins; rooms of the same priority are averaged. While Climate Advisor heats, the heating group steers; while it cools, the cooling group steers. On a spring day with upstairs hot and downstairs cold, the direction the main sensor chose wins and the other group waits.
- **With a main sensor away from the thermostat** ([Main Sensor Location](#main-sensor-location-issue-1838)): heating steers on the colder of the main sensor and the heating group, cooling on the warmer of the main sensor and the cooling group.
- **At night** a bedroom sensor that reads keeps the sleep window, exactly as before, and the rooms wait.
- A room sensor that stops reporting is left out; with no room left, the thermostat goes back to the plain comfort temperature.
- **The fireplace room is left out while the fire burns** (since 1.0.54), so the other rooms steer. See [The fireplace room](#the-fireplace-room-issue-1920).

#### The fireplace room (Issue #1920)

A fire warms its own room far more than the rest of the house. If that room kept steering, its high reading would hold the thermostat back and the other rooms would cool. So while the fireplace signal is on, the fireplace room is left out:

- it does not steer heating or cooling, and does not count for priority or the group's average: the other rooms steer;
- if it is the only steering room that would count, room steering stands down and the thermostat follows its normal comfort target, as when no room has a reading. The Rooms card says "the fireplace room is left out while the fire burns";
- it is left out of blower balancing too: the rooms' spread is worked out without it, blower runs are measured on the other rooms, and its register advice ignores the time the fire burned. The blower that spreads the fire's heat (**Blower Spreads Fire Heat**) works as before.

The room comes back once it is within about 1 °F of the main sensor after the fire goes out, or 6 hours after at most. If its sensor gives no reading, it comes back 4 hours after the fire goes out. This is the same after-heat time that keeps the fire out of thermal learning.

The fireplace room is the room with **Has the fireplace** turned on; with none, the room whose sensor is the **Fireplace Room Sensor**. For the best result give that room a temperature sensor of its own placed away from the fireplace, out of its direct heat, so its reading shows how warm the room feels rather than how hot the fire is.

With **Fire Holds Heating at Away** on, room steering stands down entirely while the fire burns, as before.

**The bedroom sensor is a room.** The zone's Sleep Indoor Temp Sensor is shown in the Rooms list as a room that steers heating and cooling during sleep (a room you had already set to steer with that sensor keeps its own settings). Editing that room, or setting another room that way, changes the Sleep Indoor Temp Sensor too, and the other way round. Only one room can be the bedroom sensor.

#### Dampers and smart vents

A zone with at least one steering room (not counting the bedroom room) gets five entities, after the reload Home Assistant asks for:

| Entity | What it shows |
|---|---|
| **Heating group demand** (`binary_sensor`) | On while the heating group's average is below the comfort range (on at 0.5 °F past the edge, off 0.5 °F back inside, held at least 10 minutes). Attributes: the group's temperature (each counted room's reading less its target offset, since 1.0.42) and target, its active rooms and those whose readings are used. |
| **Cooling group demand** (`binary_sensor`) | The same for the cooling group, above the range. |
| **Steering priority** (`sensor`) | `none`, `heating` or `cooling`: the group the thermostat is being steered for now. |
| **Normal comfort target** (`sensor`) | What the thermostat would hold without the room adjustment. |
| **Room steering active** (`binary_sensor`) | On while Climate Advisor is steering on the rooms. Off whenever it is not: observe only, no room counting or reading, a pause, the bedroom's night, or just after a restart. Off is your signal to put the dampers back to normal. |

**On the dashboard (since 1.0.44).** The Rooms card on the Analysis tab has a Steering section for such a zone: whether steering is on and, if not, why; the group steering and the rooms that count now, with each one's priority, in-use state and target offset; the group's combined reading against its target; the thermostat setting against the normal comfort target; and a 24-hour line of the rooms' push (only the rooms' own steering, since 1.0.46) next to the thermostat setting. Details: [rooms-spec](rooms-spec.md#rooms-card-steering-section-issue-1903).

After a restart or with the room sensors unavailable these read off and `none`, never unavailable. Turning steering off for every room removes them at the next reload. Climate Advisor never moves a damper itself; an automation like this one does:

```yaml
automation:
  - alias: Upstairs damper follows room steering
    triggers:
      - trigger: state
        entity_id:
          - binary_sensor.living_room_room_steering_active
          - sensor.living_room_steering_priority
    actions:
      - choose:
          - conditions:
              - condition: state
                entity_id: binary_sensor.living_room_room_steering_active
                state: "on"
              - condition: state
                entity_id: sensor.living_room_steering_priority
                state: heating
            sequence:
              - action: cover.close_cover
                target:
                  entity_id: cover.your_upstairs_damper
        default:
          - action: cover.open_cover
            target:
              entity_id: cover.your_upstairs_damper
```

It closes the damper of the rooms that don't steer (here upstairs) while the steering rooms need heat, and opens it again afterwards.

**Smart vents.** A smart vent can follow its own room. Every room has a comfort demand sensor, also one that doesn't steer. This automation opens the vent fully while the room needs the air and mostly closes it once the room is comfortable, so the other rooms get more:

```yaml
automation:
  - alias: Smart vent follows its room
    triggers:
      - trigger: state
        entity_id: sensor.living_room_office_comfort_demand
        to: ["heat_needed", "cool_needed", "satisfied"]
      - trigger: state
        entity_id: sensor.living_room_office_comfort_demand
        attribute: zone_hvac_action
        to: ["heating", "cooling"]
    variables:
      demand: "{{ states('sensor.living_room_office_comfort_demand') }}"
      running: "{{ state_attr('sensor.living_room_office_comfort_demand', 'zone_hvac_action') }}"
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
```

Make one automation per vent. Do this for one or two rooms only, and never close vents all the way: too many closed vents strain the blower.

The entity ids above are what a zone titled "Living Room" with a room "Office" gets; check yours under Settings, Devices, Climate Advisor. Replace the ids that start with `your_` with your own devices.

Going back to an older version keeps the bedroom sensor working and ignores the steering settings; the five entities stop updating (Home Assistant shows them as unavailable; you can delete them), and automations that use them stop working.

## Sensors & Fan

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Door/Window Sensors** `door_window_sensors` | The doors and windows to watch. When one stays open, heating and cooling pause so you do not heat or cool the outdoors. A binary sensor group counts as one sensor. A whole-house fan needs at least one. | None | `binary_sensor` entities (several allowed) |
| **Invert Sensor Polarity** `sensor_polarity_inverted` | Turn on if your sensors report "on" when closed. Most sensors report "on" when open. | Off | On, Off |
| **Sensor Debounce Delay** `sensor_debounce_seconds` | How long a door or window must stay open (or closed) before Climate Advisor reacts: pausing or resuming the heat/AC, or starting or stopping fan ventilation. A shorter delay stops the heat/AC sooner when a door or window is left open; a longer one ignores brief openings but keeps the heat/AC running into an open door or window for longer. Configure only. | 10 minutes | 0–60 minutes |
| **Manual Change Pause** `manual_grace_seconds` | After you change the thermostat yourself, Climate Advisor leaves it alone this long before taking over again. Configure only. | 30 minutes | 0–240 minutes |
| **Automated Change Cooldown** `automation_grace_seconds` | After Climate Advisor changes the thermostat, the minimum wait before it makes another change. Prevents rapid back-and-forth. Configure only. | 5 minutes | 0–240 minutes |
| **Override Confirmation Delay** `override_confirm_seconds` | How long a change that did not come from Climate Advisor must last before it counts as your manual override. Short blips (a thermostat restart, a fan cycle) inside this window are ignored. 0 confirms at once. Configure only. | 10 minutes | 0–60 minutes |
| **Fan Control Mode** `fan_mode` | Which fan Climate Advisor may use to bring in outside air or move air around. | Disabled | Disabled, Whole house fan, HVAC fan |
| **HVAC Fan Restriction** `hvac_fan_restrict_mode` | With the HVAC fan mode: when the thermostat's blower may run on its own. Heat only skips it during cooling and, while the house is humid (indoor dew point 55 °F or more, when Climate Advisor can read it), for 2 hours after, so a wet AC coil does not blow humidity back into the house; a dry house gets its blower straight away (Issue #1693). Cool only skips it during heating and for 2 hours after (humidity does not matter). Configure only. | Both (no restriction) | Heat only, Cool only, Both |
| **Fan Entity** `fan_entity` | The whole-house fan to switch on and off. Needed only for the whole-house fan mode. An on/off helper (`input_boolean`) works too: Climate Advisor turns the helper on and off, and your own automation runs your fan from it (see [Whole-house fan recommended](#whole-house-fan-recommended-issue-1940)). | Blank | A `fan`, `switch` or `input_boolean` |
| **Fan State Entity** `fan_state_entity` | A separate entity that reports whether the fan is really running, for fans controlled by one entity and read by another. Configure only. | Blank: the Fan Entity is read | A `fan`, `binary_sensor`, `input_boolean` or `switch` |
| **Fan State Feedback Reliable** `fan_state_feedback` | Turn on if the fan entity (or the state entity) reports the motor's real state, not just the last command. Left off, Climate Advisor cannot see the fan and re-sends the wanted state every cycle. Configure only. | Off (on when a Fan State Entity is set) | On, Off |
| **Fan RF Remote Event Entity** `fan_remote_entity` | The event entity that fires when the fan's wall remote is pressed (QuietCool RF, with the `gunkl/quietcool-house-fan` firmware). A timer press of 1, 2, 4, 8 or 12 hours keeps Climate Advisor's hands off the fan for that long. Configure only. | Blank: off | An `event` entity |
| **Fan Minimum Runtime Per Hour** `fan_min_runtime_per_hour` | Runs the fan at least this many minutes each hour, for air circulation. 0 is off, 60 is always on. The hour is counted from when Home Assistant started, not from the clock. Configure only. | 0 (off) | 0–60 minutes |
| **Nat-Vent Soft-Start** `nat_vent_soft_start_enabled` | Lets the whole-house fan start when outside is about as warm as inside, once today's outdoor peak has passed and it is cooling down. This moves air and purges a hot attic early. Turn off to run the fan only when outside is clearly cooler. On humid nights the Humid-Air Guard keeps it from starting. Configure only. | On | On, Off |
| **Humid-Air Guard** `humid_air_guard_enabled` | Keeps humid outdoor air out (Issue #1691): while the outdoor dew point is at or above the ceiling below, or is 55 °F or more and at least 2 °F above the house's, the whole-house fan, the blower and the window-cooling economizer do not start their fan. A session already running is not stopped; a house with no fan is unaffected. Without an outdoor humidity reading (sensor or weather service) nothing changes. Configure only. | On | On, Off |
| **Humid-Air Dew Point Ceiling** `humid_air_guard_ceiling_f` | The outdoor dew point at or above which the Humid-Air Guard always blocks, even when the house is wetter. Lower blocks more nights. The guard lets go 1 °F below it. Shown and entered in your temperature unit, stored in °F. Configure only. | 65 °F (18.3 °C) | 55–70 °F (12.8–21.1 °C) |
| **Outdoor Air Not Suitable** `outdoor_air_block_entity` | Something in Home Assistant that is on while the outdoor air is not suitable: poor air quality, high pollen, smoke. While it is on, Climate Advisor does not suggest opening windows and does not start window cooling, the whole-house fan or the blower for outdoor air, and stops a fan or window-cooling session it started. A fan you started yourself is left alone. If it cannot be read (unavailable or unknown), the outdoor air counts as suitable. See [Outdoor air not suitable](#outdoor-air-not-suitable-issue-1867). Configure only. | Blank: not used | A `binary_sensor`, `input_boolean` or `switch` |
| **Ventilator Running** `ventilation_entity` | Something in Home Assistant that is on while your ERV or HRV runs through its heat-recovery core. See [Mechanical ventilation (ERV/HRV)](#mechanical-ventilation-ervhrv-issue-1914). Configure only. | Blank: no ventilator | A `binary_sensor`, `switch`, `input_boolean` or `fan` |
| **Ventilator Outdoor-Air Mode** `ventilation_outdoor_air_entity` | Something that is on while outdoor air comes in without heat recovery and the windows shut: ERV/HRV bypass, a fresh-air damper or a supply fan. It counts even without a Ventilator Running entity. Configure only. | Blank: not used | A `binary_sensor`, `switch`, `input_boolean` or `fan` |
| **Ventilator Level** `ventilation_level_entity` | For a multi-speed ventilator: a number from 0 to 100 (speed or percent). Both modes are scaled by it. Not set or unreadable: a running ventilator counts as full. Configure only. | Blank: full | A `number`, `input_number` or `sensor` |
| **Fireplace On Signal** `fireplace_entity` | Something in Home Assistant that is on while your fireplace or wood stove burns. See [Fireplace or wood stove](#fireplace-or-wood-stove-issue-1545). | Blank: no fireplace | A `switch`, `input_boolean` or `binary_sensor` |
| **Fireplace Room Sensor** `fireplace_room_sensor` | A temperature sensor in the fireplace room. With it, the furnace blower spreads the fire's heat and the heat notices read that room; without it the blower is left alone. | Blank | A `sensor` with the temperature device class |
| **Turn Fireplace Off When Away** `fireplace_off_when_away` | When everyone leaves, turn the fireplace off and tell you. Works when the signal is a switch or a helper toggle. | On | On, Off |
| **Blower Spreads Fire Heat** `fireplace_blower_circulation` | Run the furnace blower to spread the fire's heat while the fireplace room is well above the main sensor. Needs a Fireplace Room Sensor and forced-air heating (the Settings tab hides it otherwise). Turn it off if the blower makes the fire room feel cooler or pulls the heat into cold ducts: the blower is then never started for the fire, and everything else stays (the whole-house fan stays off, the heating hold if you turned it on, the heat notices read the fire room). Applies at once, no reload (Issue #1882). | On | On, Off |
| **Fire Holds Heating at Away** `fireplace_heat_hold` | While the fire burns and someone is home, keep heating at the Away temperature and let the fire warm the house. Off: heating follows your comfort range during the fire, so rooms the fire does not reach stay warm. Either way the house is not cooled while the fire burns, and everything else about the fire stays. Applies at once, no reload; switched during a fire, heating changes straight away (Issue #1892). | **Off** (also for zones set up before the option) | On, Off |


### Whole-house fan recommended (Issue #1940)

A zone with the whole-house fan mode gets `binary_sensor.<zone>_whole_house_fan_recommended`. It is on while Climate
Advisor's own fan decision says the whole-house fan should run now to cool the house with outdoor air: the same rules
it uses to run its own fan (a window open, outdoor air cooler than inside, the house above your comfort floor, no fire,
no humid or unsuitable outdoor air, no heating or cooling change of yours on the thermostat). It answers the same
whether the Automation switch is on or off and whoever runs the fan; your fan override and fan-off hold, Climate
Advisor's own pauses after a change and Fan Minimum Runtime runs do not change it.

Attributes: `reason` (on: `free_cooling`, `soft_start`, `window_cooling`; off: `fireplace`, `windows_closed`,
`window_settling`, `temperature_unknown`, `occupant_thermostat`, `outdoor_air`, `humid_air`, `outdoor_not_cooler`,
`house_cool_enough`, `too_warm_for_fan`), `detail` (the code of the rule that decided, for troubleshooting) and
`fan_running`.

Use it for a fan Climate Advisor cannot switch itself. Either set an on/off helper (`input_boolean`) as the **Fan
Entity** and run your fan from the helper (Climate Advisor then also turns heating and cooling off while the fan runs),
or run your fan straight from the signal and keep heating and cooling off while it runs. With a helper, do not let your
automation change the helper itself (Climate Advisor reads that as you using the fan), and leave **Fan State Feedback
Reliable** off unless the helper reports the real fan.

```yaml
automation:
  - alias: "Run the attic fan when Climate Advisor recommends it"
    triggers:
      - trigger: state
        entity_id: binary_sensor.living_room_whole_house_fan_recommended
    actions:
      - action: "switch.turn_{{ 'on' if trigger.to_state.state == 'on' else 'off' }}"
        target:
          entity_id: switch.your_attic_fan
```

### Outdoor air not suitable (Issue #1867)

Climate Advisor does not read air quality or pollen itself: every service uses its own scale, and what counts as "poor"
is your choice. Instead, choose one on/off entity that is on while you want the windows shut.

While it is on:

- the window advice says to keep the windows closed (or to close them, if they are open) because the outdoor air isn't
  suitable, and the **Windows recommended** sensor is off with the reason "Outdoor air not suitable";
- window cooling, the whole-house fan and the blower are not started to bring outdoor air in;
- a fan or window-cooling session Climate Advisor started is stopped. A fan you turned on yourself is left alone.

When it turns off, the window advice comes back with the next plan update.

The easiest way is a template binary sensor: Settings > Devices & services > Helpers > Create helper > Template >
Template a binary sensor. These templates are examples: the entity names differ in every install, so use the names
of your own sensors.

AirNow air quality index above 100 (unhealthy for sensitive groups):

```
{{ states('sensor.airnow_aqi') | float(0) > 100 }}
```

AccuWeather tree or grass pollen "High" or worse:

```
{{ states('sensor.home_tree_pollen_day_0') in ['high', 'very_high', 'extreme']
   or states('sensor.home_grass_pollen_day_0') in ['high', 'very_high', 'extreme'] }}
```

Tomorrow.io pollen index 4 or more (0-5 scale):

```
{{ states('sensor.tomorrow_io_home_tree_pollen_index') | int(0) >= 4 }}
```

A helper toggle (`input_boolean`) you switch yourself, for example on a smoky day, works too.

### Mechanical ventilation (ERV/HRV) (Issue #1914)

A heat-recovery or energy-recovery ventilator (ERV, HRV) brings outdoor air into a closed house. Climate Advisor
cannot see it on the thermostat, so without these settings it reads those hours as the house itself leaking: the
learned house looks leakier than it is, and the forecast loses heat too fast on nights the ventilator is off.

Climate Advisor never turns the ventilator on or off: your own automations stay in charge. Name up to three entities:

- **Ventilator Running**: on while the ventilator runs through its core (heat recovery).
- **Ventilator Outdoor-Air Mode**: on while outdoor air comes in without recovery (bypass, a fresh-air damper, a supply
  fan), with the windows shut. While it is on, the hour counts as outdoor-air mode even if the ventilator entity is on.
- **Ventilator Level** (optional): 0 to 100 for a multi-speed unit; both modes are scaled by it.

What changes:

- The hours the ventilator runs, and the hour after it stops while the house settles, are kept out of the closed-house
  rate.
- Climate Advisor learns two rates of its own from those hours (windows closed, heating and cooling idle): one for heat
  recovery and one for outdoor-air mode. Until one is learned, the forecast uses the closed-house rate for those hours.
- The forecast uses them: heat recovery in the hours the ventilator usually runs (its pattern over the last 14 days,
  by hour of day; the hour now follows what it is doing now), and outdoor-air mode while it is on now and during the
  periods Outdoor-air ventilation recommended plans (below).
- Entities that are unavailable or unknown count as off. Changing these settings needs a reload, as Climate Advisor
  asks.

#### Setting it up

Pick whatever already tells Home Assistant what your ventilator is doing:

- **A ventilator with its own integration** (a `fan` or `switch`): use it as **Ventilator Running**. If it has a separate
  bypass, boost-with-bypass or fresh-air switch, use that as **Ventilator Outdoor-Air Mode**, and its speed or
  percentage sensor as **Ventilator Level**.
- **A ventilator on a smart plug** with power monitoring: make a template binary sensor that is on while the plug draws
  power (for example above 10 W), and use it as **Ventilator Running**.
- **A ventilator controlled by your own automation**: use the `input_boolean` or switch that automation turns on.
- **A ventilator Home Assistant can't see**: leave the settings blank. Climate Advisor works as before.

Tips:

- **Outdoor-air mode only:** if your unit has no heat-recovery core (a plain supply fan or fresh-air damper), set only
  **Ventilator Outdoor-Air Mode**.
- **Give it time:** Climate Advisor needs the ventilator to run, with the windows shut and heating and cooling idle,
  for a while before it trusts what it learned. Until then, those hours are left out of learning and nothing else
  changes.
- **Keep it accurate:** an entity that is on when the ventilator is actually off (or the other way round) teaches
  Climate Advisor the wrong rate. Use the most direct signal you have.

#### Outdoor-air ventilation recommended

In a zone with an outdoor-air ventilation entity (your ERV's bypass, a fresh-air damper or a supply fan: outdoor air
coming in with the house closed), Climate Advisor adds **Outdoor-air ventilation recommended**
(`binary_sensor.<zone>_outdoor_air_ventilation_recommended`). It is on while bringing outdoor air in that way would save
heating or cooling now. Climate Advisor never turns your ventilator on or off: use the sensor in your own automation,
next to your own rules.

How it decides: the same way as the window advice. Climate Advisor plans the next two days with and without the outdoor
air, using what it learned your bypass does in your house, and recommends a period only when it saves at least 10
minutes of heating or cooling (or keeps the house noticeably more comfortable). Unlike windows, the house stays closed,
so your thermostat keeps working as usual, and a period can run at night or while you are away. Once the bypass is
running, the sensor stays on until outdoor air stops helping.

It is off, with the reason, when:

- **Still learning what outdoor-air mode does**: Climate Advisor has not seen the bypass run often enough yet, or its
  effect is too small to tell apart from the house itself;
- **Too humid outside**: the Humid-Air Guard keeps outdoor air out;
- **Outdoor air not suitable**: your [Outdoor air not suitable](#outdoor-air-not-suitable-issue-1867) entity is on;
- **Warmer outside than inside** or **Too cool outside**: right now the outdoor air would move the house the wrong way;
- **Would not save heating or cooling now**: no period is planned for this moment.

Attributes: `reason`, `next_start` and `next_stop` (the next planned start, and the end of the current or next period),
and `heating_minutes_saved` / `cooling_minutes_saved` (what the current period, or else the next one, is expected to
save). The forecast counts these periods as outdoor-air ventilation hours, assuming your automation follows the sensor.
If you remove the outdoor-air ventilation entity from the zone, the sensor is removed too.

**Using it in an automation.** The sensor only recommends; your automation decides. A simple version turns the bypass on
when the sensor turns on and off when it turns off:

```yaml
automation:
  - alias: Ventilator bypass from Climate Advisor
    triggers:
      - trigger: state
        entity_id: binary_sensor.living_room_outdoor_air_ventilation_recommended
        to: ["on", "off"]
    actions:
      - action: "switch.turn_{{ trigger.to_state.state }}"
        target:
          entity_id: switch.your_erv_bypass
```

The entity id above is what a zone titled "Living Room" gets; check yours under Settings, Devices, Climate Advisor.
Use your own bypass entity in place of `switch.your_erv_bypass`, and add your own conditions (quiet hours, filter alarms)
next to it. If your ventilator has no bypass switch but can run at a higher speed, you can raise the speed instead.
Following the sensor closely keeps the forecast right, because the forecast assumes the bypass runs when the sensor
says so.


### Fireplace or wood stove (Issue #1545)

Tell Climate Advisor when your fireplace or wood stove burns, and it works with the fire instead of against it.

**The signal.** Choose anything that is on while the fire burns:

- the fireplace's own smart switch (`switch`);
- a helper toggle you turn on and off yourself (`input_boolean`);
- a `binary_sensor`, for example a template binary sensor built from what you can measure.

For a fireplace on a smart plug, or a stove with a pipe thermometer, make a template binary sensor and choose it as the signal.

In the Home Assistant UI: Settings > Devices & services > Helpers > Create helper > Template > Template a binary sensor. Name it (for example "Fireplace burning") and enter this state template, using your plug's power sensor:

```
{{ states('sensor.fireplace_plug_power') | float(0) > 50 }}
```

Or in `configuration.yaml`, which also lets you add `delay_off` so a short dip in power does not end the fire:

```yaml
template:
  - binary_sensor:
      - name: Fireplace burning
        state: "{{ states('sensor.fireplace_plug_power') | float(0) > 50 }}"
        delay_off: "00:05:00"
```

A stove pipe thermometer works the same way (`sensor.stove_pipe_temperature` above `150`).

**A temperature sensor near the fire.** No switch or plug? A temperature sensor in the fire's room can tell when the
fire burns: the room warms well above your main sensor while the furnace is not heating, and falls fast when the fire
goes out. Make two helpers (Settings > Devices & services > Helpers > Create helper):

1. **Derivative sensor** on the room sensor: time window 30 minutes, time unit hours, max sub-interval 5 minutes. It
   shows how fast the room warms or cools.
2. **Template > Binary sensor** "Fireplace burning", with Delay on 15 minutes (under the advanced options) and this
   state template, using your own sensor and thermostat names:

```
{% set fire = states('sensor.fireplace_room_temperature') | float(none) %}
{% set main = states('sensor.main_temperature') | float(none) %}
{% set rate = states('sensor.fireplace_room_temperature_rate') | float(0) %}
{% set action = state_attr('climate.my_thermostat', 'hvac_action') %}
{% if fire is none or main is none %}{{ this.state == 'on' }}
{% elif this.state == 'on' %}{{ action == 'fan' or (fire - main >= 0.5 and not (rate <= -4 and fire - main >= 2)) }}
{% else %}{{ fire - main >= 2 and rate >= 1 and action != 'heating' }}{% endif %}
```

It turns on once the room has been at least 2 °F above the main sensor and still warming for 15 minutes while the
furnace is not heating, so a furnace warm-up does not count. It turns off when the room drops about 2 °F within half an
hour, or is back near the main sensor. While the blower runs it stays on, so Climate Advisor's own circulation does not
end the fire. For °C sensors use 1.1 instead of 2, 0.3 instead of 0.5, 0.5 instead of 1 and -2.2 instead of -4. Choose
the fire's room sensor as the **Fireplace Room Sensor** too. Place the sensor out of the sun and away from the kitchen:
a sunny window or a hot oven can look like a fire, and a room that normally runs warmer than your main sensor needs a
bigger gap than 2 °F.

Checked against seven real evening fires in one house: each was recognised 41-65 minutes after lighting and released
1-10 minutes after it went out, with no false starts from furnace warm-ups.

**The room sensor.** The picker lists sensors with the temperature device class. If yours is missing, open the sensor's settings in Home Assistant and set "Show as" to Temperature.

**While the signal is on:**

- heating follows your comfort range as usual. With **Fire Holds Heating at Away** on (off by default), heating holds at your Away temperature instead, so the furnace lets the fire do the work, and Status, Next Action, the briefing and the chart say so (the hold ends when everyone leaves: the usual away settings apply). Turn it on when the fire heats most of the house; leave it off when the fire warms one room and the rest should stay comfortable (Issue #1892);
- the house is not cooled, and Climate Advisor starts no fan;
- the whole-house fan stays off, for safety: Climate Advisor turns it off when the fire is lit and every time it is turned on during the fire, including by you, and tells you each time;
- with a **Fireplace Room Sensor** and forced-air heating, the furnace blower runs while the fire room is 3 °F or more above the main sensor and stops when it is within 1 °F, to spread the fire's heat; if you change the blower yourself during the fire, Climate Advisor leaves it to you until the fire ends. Without a Fireplace Room Sensor, or with **Blower Spreads Fire Heat** off, the blower is not run for the fire. Turning that setting off during a fire stops the blower Climate Advisor started for it (one you started yourself is left alone); turning it on lets the blower start within a few minutes when the room is warm enough (Issue #1882);
- thermal learning pauses for the fire and its after-heat (until the fire room is back within about 1 °F of the main sensor, at most 6 hours, or 4 hours when the room has no sensor or its sensor gives no reading). Since 1.0.54 the fire room is the room with **Has the fireplace** turned on, read on that room's own sensor; with none, the **Fireplace Room Sensor**;
- the fireplace room is left out of room steering and blower balancing for the same time, so the rest of the home keeps steering and stays at temperature ([The fireplace room](#the-fireplace-room-issue-1920)). Tip: in Rooms, turn on **Has the fireplace** for that room and give it a temperature sensor placed away from the fireplace, out of its direct heat;
- you get a notice when the room reaches the top of your comfort range, again 3 °F (1.5 °C) above it, then at most hourly while it keeps rising. At 85 °F (29.5 °C) you get one "very hot" alert per fire, and another only if the room gets 5 °F (3 °C) hotter (Issue #1897). These heat alerts read the fire room sensor when set, else the main sensor. To stop only them, turn off **Push: Fireplace Heat Alerts** and **Email: Fireplace Heat Alerts**.

**A sensor on the stove itself.** You can use a sensor on the stove or its pipe as the **Fireplace Room Sensor** to run the blower. Once it reads 120 °F (49 °C), Climate Advisor knows it is not measuring the room, tells you once, and reads another sensor for the heat alerts: the fireplace room's own sensor in Rooms, else the main sensor (Issue #1897).

**Turning the fireplace off.** Climate Advisor never turns a fireplace on and never adjusts it. It turns it off in two cases, and tells you each time:

- a helper toggle (`input_boolean`) still on after 6 hours is turned off (turn it on again if the fire still burns);
- when everyone leaves, a switch or helper toggle is turned off (**Turn Fireplace Off When Away**, on by default).

If the signal stops reporting, Climate Advisor keeps treating the fire as burning and tells you after 5 minutes (at most once an hour if it keeps dropping out).

The fireplace signal must be its own switch, helper or sensor. Settings refuses one that is already a fan, a fan remote or fan state sensor, a home, vacation or guest toggle, or a thermostat of this zone or another one, because Climate Advisor turns the fireplace signal off.

Status, the Activity list, the chart and the AI Investigator show the fireplace hold in the same words.

**Using the fireplace signal for another heat source.** The signal can also stand for heat that reaches a zone from
somewhere else, such as a sunroom with its own heater that the house warms through an open door (Issue #1698). Make a
template binary sensor that is on while the door is open and the house is at or above this zone's heating target, with a
few minutes' delay on both edges so a brief open or close does not flip it, and pick it as this zone's fireplace signal.
Then:

- turn on **Fire Holds Heating at Away** for this zone. Without it the signal only pauses learning, and the zone's own
  heater keeps following the comfort range;
- expect learning to stay paused for up to 4 hours after the door closes when no Fireplace Room Sensor is set, so the
  first hours of each closed-door stretch are not learned;
- Status and the Activity list call it a fire, and you may get the warm-room notices if the zone gets warm;
- use a template binary sensor, not an `input_boolean`: Climate Advisor turns helper toggles off after 6 hours and when
  everyone leaves.

## Occupancy

All toggles are optional. Leave one blank if you do not use that feature.

A change to a toggle takes effect after it has held for about a minute, so a switch shared with HomeKit or another system that flickers or drops out for a moment does not end a vacation or send "Welcome home". A toggle that shows `unavailable` or `unknown` keeps its last on or off value.

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Home/Away Toggle** `home_toggle_entity` | Tells Climate Advisor whether anyone is home. On means home: comfort temperatures. Off means away: away temperatures. | Blank (always treated as home) | An `input_boolean`, `binary_sensor` or `switch` |
| **Invert Home Toggle** `home_toggle_invert` | Turn on if your toggle is on when you are away. | Off | On, Off |
| **Vacation Mode Toggle** `vacation_toggle_entity` | While on, the vacation temperatures apply: a deeper setback for longer trips. | Blank | An `input_boolean`, `binary_sensor` or `switch` |
| **Invert Vacation Toggle** `vacation_toggle_invert` | Turn on if your toggle is on when you are not on vacation. | Off | On, Off |
| **Guest Mode Toggle** `guest_toggle_entity` | While on, comfort temperatures are kept even when the house is marked away or on vacation. | Blank | An `input_boolean`, `binary_sensor` or `switch` |
| **Invert Guest Toggle** `guest_toggle_invert` | Turn on if your toggle is on when there are no guests. | Off | On, Off |
| **Welcome Home Quiet Period** `welcome_home_debounce_seconds` | The shortest time between two "welcome home" notifications. Coming back within this window sends none. 0 always notifies. Configure only. | 60 minutes | 0–480 minutes, in steps of 5 |
| **Main thermostat when away** `away_strategy_main` | What the main thermostat does while nobody is home (Issue #1985). **Away temperatures**: as before. **Off on vacation** / **Off when away or on vacation**: the thermostat is turned off, once the **Delay After Leaving** is over (at once for Vacation). If no other thermostat can heat (or cool) right now, it is kept at your lowest (or highest) safe temperature instead of truly off, so the house stays protected even if Wi-Fi or Home Assistant goes down. An open door or window still turns heating off, even below the lowest safe temperature. The safe temperatures are set under Temperature Setpoints; left blank, the Vacation heating (cooling) temperature is used instead and the form warns (saved on a second submit). **Off …, restarts past a safe temperature**: really off, and started again only when the room passes a safe temperature, which needs Home Assistant running. **Completely off on vacation** / **Completely off when away or on vacation**: never started while nobody is home, with no protection; see [below](#off-while-nobody-is-home-held-at-the-safe-temperatures-issue-1985). Applies at once. | Away temperatures | Away temperatures, Off on vacation, Off when away or on vacation, Off on vacation, restarts past a safe temperature, Off when away or on vacation, restarts past a safe temperature, Completely off on vacation, Completely off when away or on vacation |
| **Extra thermostat when away** `away_strategy_second` | The same for the extra thermostat (only with an extra thermostat). Example: the boiler Off and the heat pump keeping the Away temperatures; if the heat pump stops responding, the boiler starts only below the lowest safe temperature and stops once the room is back above it. | Away temperatures | Away temperatures, Off on vacation, Off when away or on vacation, Off on vacation, restarts past a safe temperature, Off when away or on vacation, restarts past a safe temperature, Completely off on vacation, Completely off when away or on vacation |
| **Delay After Leaving** `away_delay_minutes` | How long to wait after everyone leaves before the Away temperatures, or Off, start. Coming back sooner changes nothing, so a short errand or a phone that drops off Wi-Fi doesn't turn the heating down or the cooling up. Vacation starts at once. While it waits, **Next Automation** on the Status tab and Home Assistant's assistant say when it ends and what starts then. A new value counts from the next time everyone leaves. | 15 minutes | 1–120 minutes |
| **Arrival Window Grace** `arrival_grace_minutes` | How long the house stays comfortable after an [arrival window](#arrival-window) ends with nobody home. Then the Away or Vacation temperatures come back. Applies at once. | 15 minutes | 0–120 minutes, in steps of 5 |

### Off while nobody is home, held at the safe temperatures (Issue #1985)

- **One thermostat**: set to Off, it cannot be truly off (nothing else heats), so its band becomes the safe temperatures: heating only below the lowest safe temperature, cooling only above the highest. Status reads "Heating held at the lowest safe temperature, … while nobody is home".
- **Two thermostats**: the one set to Off is turned off while the other can do the job, and the other keeps the Away (or Vacation) temperatures. If the other stops responding, the one set to Off starts only once the room passes a safe temperature, whatever the Backup takeover choice, and is released again when the other is back. A notification says so.
- **Off, restarts past a safe temperature (needs Home Assistant running)** is really off, so a heat pump doesn't keep starting and stopping to hold a low temperature. Climate Advisor starts it again only when the room passes a safe temperature, for one real run, and then it is off again. The choice comes for vacation only, or for away and vacation.
  - **A good choice for a heat pump or AC that keeps starting and stopping while you're away.** Plain **Off** leaves the unit on at your lowest or highest safe temperature, and some units then run in short bursts, which wastes energy and can wear the compressor. The drawback is below: it needs Home Assistant running.
  - Below the lowest safe temperature it only heats; above the highest it only cools.
  - While it is off, the Status chart shows dashed lines, **Restarts below** and **Restarts above**, at the temperatures that start it again. The comfort band is hidden because no temperature is being held. The room is still measured.
  - A run ends once the room is 3.6°F (2°C) back inside the safe temperature. The thermostat is set 1.8°F (1°C) further, so the room really gets there. With a lowest safe temperature of 55°F it is set to about 60°F and turned off at about 59°F. In steady cold that gives a few runs a day with hours off in between. Status shows both temperatures.
  - It is never set above your Away (or Vacation) temperature when heating, or below it when cooling, so a run is shorter when that is close to the safe temperature. A run always has at least 2.7°F (1.5°C) to go: with a blank safe temperature, or one within 2.7°F of the Away or Vacation temperature, it goes a little past that temperature.
  - A run also ends when the thermostat stops heating by itself with the room back inside the safe temperature, but never sooner than the shortest time between heating and cooling changes (10 minutes unless you changed it).
  - If the room temperature can't be read for two minutes, the thermostat is started and holds your safe temperatures by itself until the reading is back.
  - After a restart of Home Assistant, the room temperature at that moment decides.
  - With two thermostats, it stays off while the other one can do the job.
  - **If Home Assistant or Wi-Fi is down, nothing restarts it, so nothing protects the home from freezing or overheating.** Saving it asks you to confirm.
  - An open door or window still keeps heating off, and high-cost hours never pre-heat with it.
  - Status says whether it is off or was restarted, and why. A warning triangle on the thermostat's card on the Status tab, and beside the choice on the Settings tab, says what isn't protected. **Completely off** shows one too.
  - Older versions of Climate Advisor do not know this choice and use the Away temperatures.
- **Completely off (no protection)** is a separate choice, never the default. Climate Advisor turns that thermostat off and never starts it while nobody is home: not past a safe temperature, not as a backup, not before high-cost hours, and not for its own blower. **Pipes can freeze in winter, and the house can overheat in summer.** Saving it asks you to confirm, and Status says what is left without protection.
  - It ends when someone is home (or has guests), or when an arrival window begins to get the house ready.
  - The other thermostat, if you have one, carries on as you set it. If it stops responding, nothing takes over; a notification says so.
  - With one thermostat, or both completely off, nothing heats or cools at all. A whole-house fan is separate equipment and carries on as usual.
  - If you turn the thermostat on yourself, that is respected like any manual change, then it is turned off again.
  - Older versions of Climate Advisor do not know this choice and use the Away temperatures.
- **Both set to Off**: both are held at the safe temperatures (the main thermostat heats and cools).
- **Open door or window**: heating still turns off, even below the lowest safe temperature (as today).
- **Time-of-use savings windows** never pre-heat or pre-cool a thermostat set to Off.
- The safe temperatures are the lowest / highest safe temperatures you set. A blank one uses the Vacation heating (cooling) temperature in force, so the house is still protected; the Occupancy and Temperature Setpoints pages warn about it (submit again to keep it), because a lower (higher) safe temperature saves more.
- A household promise for this ("the house never sits far below the safety minimum while nobody is home") is deferred by the owner until the related decisions settle.

### Arrival window

Tell Climate Advisor when somebody is expected home, and the empty house is comfortable by then. A button, an automation, a script or the assistant sets it with the action `climate_advisor.set_arrival_window`. There is nothing to turn on, and no new entity.

```yaml
action: climate_advisor.set_arrival_window
data:
  entry_id: YOUR_ZONE   # pick the zone in the action editor
  earliest: "{{ now() + timedelta(minutes=45) }}"
  latest: "{{ now() + timedelta(hours=2) }}"
```

| When | What the house does |
|---|---|
| Before the earliest time | Starts heating or cooling ahead, at most 4 hours, to be comfortable at the earliest time. |
| Between the earliest and latest time | Holds your comfort temperatures (sleep temperatures at night). |
| Somebody comes home, early or late | The window is over; normal Home operation. |
| Nobody has come after the latest time plus **Arrival Window Grace** | Goes back to Away or Vacation, and sends one notification. |

**Good to know:**

- **The window can be at most 12 hours wide.** It can be up to 360 days ahead. Anything wider or later is refused with a message. Status shows the window on the Occupancy card.
- **Set while somebody is home,** it is kept, and used once the house is empty.
- **One window per zone.** A new one replaces the old one. `climate_advisor.clear_arrival_window` removes it.
- **It survives a restart.**
- **A thermostat set to Off while away** comes back on for the arrival.
- **It waits, like any heating or cooling,** for an open door or window and for a thermostat change made by hand while nobody is home.
- **High-cost periods:** if the window opens during a period set to **Lower** or **Off**, the house is made comfortable before the period starts, and then follows that period's own setting while it is empty.
- **How far ahead** it starts comes from the same calculation as [Start early](#start-early), between 30 minutes and 4 hours.
- **Until your home is learned well enough,** the times are estimates, and Status and the action's answer (`home_learned_well_enough: false`) say so. Climate Advisor then starts earlier the more degrees there are to make up:

  | Heating or cooling | Starts ahead by | 5 °F (2.8 °C) to make up | 8 °F (4.4 °C) to make up |
  |---|---|---|---|
  | Forced air | 15 minutes per °F (27 per °C), at least 45 minutes | 1 h 15 min | 2 h |
  | Radiators, single room heater | 1 hour plus 20 minutes per °F (36 per °C), at least 2 hours | 2 h 40 min | 3 h 40 min |
  | Underfloor | 2 hours plus 20 minutes per °F (36 per °C), at least 3 hours | 3 h 40 min | 4 h |
  | Cooling, any home | 18 minutes per °F (32 per °C), at least 45 minutes | 1 h 30 min | 2 h 24 min |

  In simulated homes with 8 °F to make up, about nine in ten were comfortable in time. Many were ready about an hour early, and small heating, poor insulation or a very cold day can still be late. From a much colder safe temperature, 4 hours is often not enough.

**An "I'm heading home" button.** Put this script on a dashboard button, or run it from an automation or a voice assistant. It works with any travel-time sensor in minutes, such as Waze or Google:

```yaml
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
          entry_id: YOUR_ZONE
          earliest: "{{ now() + timedelta(minutes=minutes) }}"
          latest: "{{ now() + timedelta(minutes=minutes + 60) }}"
```

- **Run it again when the travel time changes:** the window moves and the heating or cooling goes on without a pause. It rests again only when the new arrival is more than an hour later and there is time to start again.
- **Pressed late,** it starts at once. Status, and the action's answer (`comfortable_at`), say when the house will really be comfortable.
- **Pressed before leaving, or during the Delay After Leaving,** it is kept and used once the house counts as empty.

## Schedule

Your wake-up time and bedtime come from **one** place, and you choose it first (**Wake-up and bedtime from**):

- **Same times every day:** the Wake-up Time and Bedtime you set here.
- **A Home Assistant schedule:** each day can have its own times. Climate Advisor's own Wake-up Time and Bedtime are then turned off ([details](#different-times-per-day-with-a-schedule-issue-2008)).

The next page shows only what belongs to your choice. Nothing is saved before the last page. Comfort Periods and the TOU Scheduler don't set wake-up or bedtime.

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Wake-up and bedtime from** `wake_bed_from` | Where your wake-up time and bedtime come from. **Same times every day**: one Wake-up Time and one Bedtime. **A Home Assistant schedule**: each day can have its own times, and the two times below are turned off (kept for when you switch back). Comfort Periods and the TOU Scheduler don't set wake-up or bedtime. Configure only. | Same times every day | Same times every day, A Home Assistant schedule |
| **Wake-up Time** `wake_time` | When the household gets up. The comfort temperatures apply from this time. To have the house comfortable when you get up, turn on **Start Early for Wake-up**. Also a `Wake-up time` entity that automations can set (see below); set a new time at least 2 hours before the bedtime that is currently set. | 06:30 | A time of day |
| **Bedtime** `sleep_time` | When the household goes to bed. The sleep temperatures apply from here until wake-up. Also a `Bedtime` entity that automations can set (see below); set a new time at least 2 hours before the bedtime that is currently set. | 22:30 | A time of day |
| **Awake Schedule** `awake_schedule_entity` | The Home Assistant schedule with the hours your household is awake. While one is chosen it replaces the Wake-up Time and Bedtime ([how to draw it, with examples](#different-times-per-day-with-a-schedule-issue-2008)). | Blank (the same times every day) | A Schedule helper |
| **Start Early for Wake-up** `awake_start_early` | On: heating or cooling starts ahead, so the house is at your comfort temperature at the wake-up time ([details](#start-early)). Works with the Wake-up Time and with an Awake Schedule. | Off (starts at the wake-up time) | On, Off |
| **Daily Briefing Time** `briefing_time` | When the daily briefing (today's forecast, the plan and what to do with windows) is built and sent. | 06:00 | A time of day |

### Different times per day with a schedule (Issue #2008)

For later weekends, shift work or any week where days differ, a Home Assistant schedule can set your wake-up time and bedtime.

**The one rule: draw the hours you are awake.** One block per day, from getting up to going to bed.

- **Everything you leave empty is night**, and your sleep temperatures apply then. You don't draw the night, and you don't need a second schedule for it.
- **The schedule sets only the times.** The temperatures stay in [Temperature Setpoints](#temperature-setpoints): comfort while you are awake, sleep at night.
- **Climate Advisor's own Wake-up Time and Bedtime are turned off** while a schedule is chosen. They are kept, and used only if the schedule can't be read or misses a day.

**Setting it up**

1. In **Settings → Devices & Services → Helpers**, create a **Schedule** and draw the hours you are awake. The Schedule page shows what to draw to match your current times.
2. In **Configure → Schedule**, choose **A Home Assistant schedule**, then pick it as **Awake Schedule**.
3. The last page reads your week back in plain words, for example "Monday–Thursday: up 6:30 AM, bed 9:30 PM", with a warning if something looks wrong. Submit saves it. It applies at once, no reload.

| Day | Draw (awake) | Left empty (night, sleep temperatures) |
|---|---|---|
| Monday to Thursday | 6:30 to 21:30 | 21:30 to 6:30 |
| Friday | 6:30 to 21:45 | 21:45 to 7:15 |
| Saturday | 7:15 to 21:45 | 21:45 to 7:15 |
| Sunday | 7:15 to 21:30 | 21:30 to 6:30 |

To go back, choose **Same times every day**: your own times are still there. To change your own times while a schedule is chosen, choose **Same times every day**, save, and switch back.

#### To bed after midnight

Home Assistant can't draw across midnight. Draw to the end of the day (24:00) and go on from 0:00 on the **next** day; Climate Advisor joins the two. Up at 6:15 on Friday and to bed at 0:30:

| Day | Draw (awake) | Night that follows |
|---|---|---|
| Friday | 6:15 to 24:00 | None yet: you are still up at midnight |
| Saturday | 0:00 to 0:30 **and** 8:00 to 23:00 | 0:30 to 8:00, then 23:00 to Sunday's wake-up |

Without the piece on Saturday from 0:00, Friday's bedtime is midnight.

#### You work nights and sleep by day

The same rule: draw the hours you are **awake**, also when that is at night. Your awake time crosses midnight, so most days have two pieces. The end of the day (24:00) and 0:00 on the next day are joined into one awake block.

**Night shift every day, asleep 8:00 to 16:00:**

| Day | Draw (awake) | Leave empty (sleep temperatures) |
|---|---|---|
| Every day | 0:00 to 8:00 **and** 16:00 to 24:00 | 8:00 to 16:00 |

Climate Advisor reads this back as "Every day: up 4:00 PM, bed 8:00 AM the next day".

**Night shift Monday to Thursday, normal weekend:**

| Day | Draw (awake) | Sleep that follows |
|---|---|---|
| Monday | 8:00 to 24:00 | None: up through the night at work |
| Tuesday, Wednesday, Thursday | 0:00 to 8:00 **and** 16:00 to 24:00 | 8:00 to 16:00 |
| Friday | 0:00 to 8:00 **and** 14:00 to 23:00 | 8:00 to 14:00, then 23:00 to 8:00 |
| Saturday, Sunday | 8:00 to 23:00 | 23:00 to 8:00 |

If nobody is home during the shift, the Away temperatures apply as usual. The schedule says only when you would be awake.

#### Common mistakes

| What was drawn | What happens | Draw instead |
|---|---|---|
| The hours you **sleep** (20:30 to 24:00 and 0:00 to 6:15) | Day and night are swapped: comfort temperatures all night, sleep temperatures all day | 6:15 to 20:30 |
| By day asleep, and 8:00 to 16:00 drawn | The same swap: those are the hours you sleep | 0:00 to 8:00 and 16:00 to 24:00 |
| By day asleep, and only 16:00 to 24:00 drawn | Bedtime is midnight, and the sleep lasts 16 hours | Add 0:00 to 8:00 on every day |
| Only the hours you are home (6:15 to 8:00 and 17:00 to 20:30) | The hours between count as a second night | The whole awake day, 6:15 to 20:30. Being out is what Away is for |
| Nothing on Saturday | Saturday runs on your own, turned-off times | A block on every day |

#### What the warnings mean

Climate Advisor checks the week before you save it and again whenever the schedule changes. A mistake shows as a warning triangle on the dashboard and as a notice under **Settings → Repairs**. It never stops the schedule from working. If your week really is like that, choose **Ignore** on the notice: the warning goes away until the schedule or your own times change.

| Warning | Why |
|---|---|
| A day has no wake-up time | That day runs on your own Wake-up Time and Bedtime |
| More than one sleep in a day | More than seven sleeps in the week, or you are awake for less than 8 hours between two sleeps |
| A sleep longer than 12 hours | Often the hours of sleep were drawn instead of the hours awake |
| Bedtime at midnight | You drew to the end of the day but did not go on from 0:00 on the next day |
| No time left for sleep | No empty gap is 3 hours or longer, so the sleep temperatures never apply |

The check can't know when you sleep. If you drew sleep hours of 12 hours or more by mistake, it finds nothing wrong, so do read your week back on the last page.

#### Good to know

- **Gaps under 3 hours are ignored.** A longer gap is a night, also by day.
- **A day without a block of its own** uses your own Wake-up Time and Bedtime. A late evening that ends the next morning, before your own wake-up time, does not count as that day's block.
- **The comfort temperatures start at the wake-up time.** To have the house comfortable by then, turn on **Start Early for Wake-up** ([Start early](#start-early)).
- **The Wake-up time and Bedtime entities** show the coming times while a schedule is in use, or unknown when the schedule leaves no time for sleep. Setting them is refused with a message; change the schedule instead.
- **Editing the schedule** never repeats or skips a wake-up or bedtime: a change that would put the house to sleep or wake it right now applies from the next wake-up or bedtime, also across a restart.
- **If the schedule can't be read** for 5 minutes (deleted, disabled), your own times apply every day until it can, and a notice says so. Start Early for Wake-up then goes on with your own Wake-up Time. You can still open the Schedule pages and change the briefing time.
- **Only a newly picked schedule can be refused:** one that is empty or can't be read.

Climate Advisor only reads the schedule; it never changes it.

### Wake-up time and Bedtime as entities (Issue #890)

Each zone's device has a **Wake-up time** and a **Bedtime** entity (type `time`, in the device's Configuration section). They show the two Settings values and can be set from an automation, a dashboard or a voice assistant, for a Workday sensor, a school calendar or shift work. They are not new settings: the entity and the Settings page are the same two values, so a change in either shows in the other and it is kept across restarts. Times are your local clock time.

- **What follows a change.** Climate Advisor plans from the new time from its next planning step: the wake-up and bedtime timers move (the old time stops firing and the new one fires once), the early turn-down before bedtime, the overnight pre-cool, the briefing and the chart's sleep band all use it.
- **Set new times at least 2 hours before the bedtime that is currently set** (20:30 for the default 22:30; earlier is always fine). On a radiator or underfloor home the early turn-down can start up to 90 minutes before bedtime, and it works from the bedtime that is set at that moment. The overnight pre-cool follows a change made before it starts. The daily briefing (06:00 by default) describes today's times, so set those the evening before.
- **A late change is allowed at any time.** What a step has already decided stays decided (an early turn-down that has started, a pre-cool that has started), and the log says so. A wake-up time moved to a time already passed today applies from tomorrow. A change that would put the house back to sleep or wake it right now (a wake-up time moved later today, before bedtime, while you are up, a bedtime moved to a time that already passed today) waits: the entity and Settings show it at once, and it applies after the next bedtime or wake-up. A waiting change is saved, so if Climate Advisor restarts or reloads meanwhile it keeps waiting and applies at the same bedtime or wake-up. If that bedtime or wake-up came while Home Assistant was down, the new time applies as soon as Climate Advisor starts; if you set the time again while it was down, the latest time applies as soon as it starts. A restart with no change waiting behaves as it always did. Saving only the Wake-up time and/or Bedtime in Settings applies at once and does not ask for a reload; changing any other Schedule setting (such as the briefing time) still does.

Example: use the Workday integration (`binary_sensor.your_workday_sensor` with an offset of 1 day, so it says whether tomorrow is a workday) to wake at 06:30 before a workday and 08:30 otherwise. A calendar entity works the same way: use its state (`on` while an event is running) as the condition.

```yaml
automation:
  - alias: Set tomorrow's wake-up time
    triggers:
      - trigger: time
        at: "18:00:00"
    actions:
      - action: time.set_value
        target:
          entity_id: time.living_room_wake_up_time
        data:
          time: >-
            {{ '06:30:00' if is_state('binary_sensor.your_workday_sensor', 'on') else '08:30:00' }}
```

Set it in the early evening (here 18:00, well before a 22:30 bedtime). The entity id above is what a zone titled "Living Room" gets; check yours under Settings, Devices, Climate Advisor.

### Comfort, away, sleep and vacation temperatures as entities (Issue #1915)

Each zone's device has eight temperature entities (type `number`, in the device's Configuration section): **Comfortable heating temperature**, **Comfortable cooling temperature**, **Away heating temperature**, **Away cooling temperature**, **Sleep heating temperature**, **Sleep cooling temperature**, **Vacation heating temperature** and **Vacation cooling temperature**. They are the eight temperatures on Configure > Temperature Setpoints, shown in the zone's unit, and can be set from an automation, a dashboard or a voice assistant, for a nap, a warmer hour before bed or a work-from-home day. They are not new settings: a change in either the entity or Configure shows in the other and is kept across restarts.

- **A change applies from the moment it is made, without a reload.** Climate Advisor saves it, re-runs its plan at once and sends the new temperature to the thermostat if it is the one in force now (for example a new comfort temperature while you are home and awake). Climate Advisor sending that temperature is not counted as a manual change. A manual change you made at the thermostat keeps its grace period. A planned overnight pre-cool is re-planned with the new sleep temperatures. Saving only these temperatures in Configure also applies at once and does not ask for a reload.
- **No pre-heating toward a future value.** Climate Advisor only knows a temperature once it is set, so set it when you want it to start, or a little earlier.
- **The morning briefing keeps the values it was written with**; the dashboard, Next Action and the thermostat follow the new ones.
- **Vacation temperatures left blank** use the Away temperatures 3 °F further out (1.7 °C). The vacation entities show that value; setting one saves it as your vacation temperature (to make it blank again, clear it in Configure).
- **Values that are refused** (the automation gets an error and nothing changes): a temperature outside 40-95 °F (about 4.5-35 °C), or a heating temperature at or above the cooling temperature of the same pair. Other combinations that Configure warns about (a narrow gap, a temperature outside the thermostat's range, Away warmer than home) are saved, and the log names the warning.

Example: a schedule helper (`schedule.your_nap_time`, on during the child's naps) raises the comfortable heating temperature during naps and puts it back afterwards.

```yaml
automation:
  - alias: Warmer during naps
    triggers:
      - trigger: state
        entity_id: schedule.your_nap_time
    actions:
      - action: number.set_value
        target:
          entity_id: number.living_room_comfortable_heating_temperature
        data:
          value: "{{ 71 if is_state('schedule.your_nap_time', 'on') else 68 }}"
```

The entity id above is what a zone titled "Living Room" gets; check yours under Settings, Devices, Climate Advisor. The values are in the zone's unit (°F here).

#### Different temperatures through the day

[Comfort Periods](#comfort-periods) do this without an automation: a schedule and its own two temperatures, up to 5 of them, and the plan shows them ahead of time. Use the recipe below instead when you need more than 5 sets of temperatures, or want to work them out in a template.

For several time slots while you are home, different on each weekday if you like, use one Home Assistant [Schedule helper](https://www.home-assistant.io/integrations/schedule/) and one automation:

1. Under Settings, Devices & services, Helpers, create a **Schedule** helper, here `schedule.day_temperatures`. Draw a block for each time slot on the 7-day view, as many a day as you need.
2. Open each block and, under its additional data, enter that slot's temperatures, for example `heat: 70` and `cool: 75`.
3. Add this automation. `68` and `76` are your normal comfortable heating and cooling temperatures, used outside the blocks and for a value a block leaves out.

```yaml
automation:
  - alias: Different temperatures through the day
    triggers:
      - trigger: state
        entity_id: schedule.day_temperatures
      - trigger: homeassistant
        event: start
    conditions:
      - condition: state
        entity_id: schedule.day_temperatures
        state: ["on", "off"]
    actions:
      - action: number.set_value
        target:
          entity_id: number.living_room_comfortable_heating_temperature
        data:
          value: "{{ state_attr('schedule.day_temperatures', 'heat') | default(68, true) }}"
      - action: number.set_value
        target:
          entity_id: number.living_room_comfortable_cooling_temperature
        data:
          value: "{{ state_attr('schedule.day_temperatures', 'cool') | default(76, true) }}"
```

- Keep every slot's `heat` below every slot's `cool`, and below your normal cooling temperature. The two are set one after the other, and a heating temperature at or above the cooling one in force is refused.
- Slots change the temperature while you are home and awake. From bedtime to wake-up the sleep temperatures apply, and while you are out the Away or Vacation ones.
- Each slot's temperature applies from its start time. To have the house warm by 6:00, start the slot a little earlier.
- Turn off the thermostat's own schedule (for example in the ecobee app). Otherwise it changes the temperature too, and Climate Advisor takes that for a manual change.

## TOU Scheduler

Time-of-use schedules mark when electricity is expensive. Before a high-cost period, Climate Advisor pre-cools or pre-heats within your comfort range, so the heat or AC runs less while power costs more. Each schedule can limit how far it pre-heats or pre-cools (blank: up to the edge of your comfort range). You can have up to 5 schedules.

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Manage schedule** `manage` | Pick a schedule to edit, or add a new one. | None | One of your schedules, or Add new |
| **Name** `name` | A short name for the schedule, such as "Summer Peak". | Blank | Text |
| **Days** `days` | The days the schedule applies to. | None (pick at least one) | Mon–Sun, several allowed |
| **Starts** `start` | When the high-cost period starts. Pre-conditioning begins before this. | 16:00 | A time of day |
| **Ends** `end` | When the high-cost period ends. Must differ from the start. | 21:00 | A time of day |
| **High-cost hours from** `hours_entity` | Take the days and times from Home Assistant instead: a schedule helper that is on while power is expensive, or a sensor with a list of periods ([details and examples](#high-cost-hours-from-home-assistant-issue-891)). While it can't be read, the typed days and times apply. | Blank (the typed days and times) | A `schedule` or `sensor` |
| **TOU changes this setpoint** `applies_to` | Which setpoint the schedule may move: cooling on cooling days, heating on heating days. Choose Cooling only if your heating is not electric (a gas furnace), so heating is never changed. | Cooling and heating | Cooling and heating, Cooling only, Heating only |
| **Only while this is on** `condition_entity` | The schedule applies only while this entity is on, for example a helper that is on [only in certain months](#only-in-certain-months-issue-2085). If the entity is missing or unavailable, the schedule still applies. | Blank (always applies) | A `binary_sensor`, `input_boolean` or `switch` |
| **Pre-heat no higher than** `preheat_max` | On heating days, the pre-heat before this period stops at this temperature instead of the top of your comfort range. At or below your Comfort heating temperature there is no pre-heat (the form warns; submit again to keep it). While away it limits the pre-heat above the Away or Vacation heating temperature the same way. | Blank (no limit) | A temperature in the zone's unit |
| **Pre-cool no lower than** `precool_min` | On cooling days, the pre-cool before this period stops at this temperature instead of the bottom of your comfort range. At or above your Comfort cooling temperature there is no pre-cool (the form warns; submit again to keep it). While away it limits the pre-cool below the Away or Vacation cooling temperature the same way. | Blank (no limit) | A temperature in the zone's unit |
| **During the period** `during_period` | What happens during this high-cost period. Normal: your comfort range as usual. Lower: at home, heating is set lower (cooling higher) by "Lower by" for the whole period, never past your lowest (highest) safe temperature; the normal range comes back when the period ends. Off: heating stays off down to your lowest safe temperature on a heating day (cooling up to your highest on a cooling day; when they are not set, the Vacation temperatures): the thermostat is set to heat (cool) there, so it guards that temperature itself even if Wi-Fi or Home Assistant is down. Off also applies while you are away, only when the safe temperature is further out than the Away or Vacation temperature. The normal range comes back on time when the period ends. | Normal | Normal, Lower, Off |
| **Lower by** `lower_by_f` | Used only when During the period is Lower: how much lower heating is set (or higher cooling) during this period. | 2.2 °C (4 °F) | 0.6–5.6 °C (1–10 °F) |
| **If someone comes home** `on_arrival` | Shown when During the period is Lower or Off. What happens when Away or Vacation ends during this period, however short the absence was. Stay with the plan: Lower or Off continues until the period ends. Go to comfort: your usual temperatures come back right away (the sleep temperatures at night) until the period ends, and Status says why. If everyone leaves again, the Away or Vacation temperatures and Lower or Off apply again. Coming home before the period starts changes nothing. | Stay with the plan | Stay with the plan, Go to comfort |
| **Delete this schedule** `delete_schedule` | Turn on and submit to delete the schedule you are editing. Shown only when editing. | Off | On, Off |

### Only in certain months (Issue #2085)

Many rates have high-cost hours only part of the year. Make a helper that is on in those months, and choose it as **Only while this is on** in the schedule:

1. Go to Settings, Devices & services, Helpers, and choose Create helper, Template, Binary sensor.
2. Name it, for example "Summer TOU months", and paste this as the state template. The numbers are the months: 6 is June, 9 is September.

   ```jinja
   {{ now().month in [6, 7, 8, 9] }}
   ```

3. In Climate Advisor, open Configure, TOU Scheduler and your schedule, and choose the helper under **Only while this is on**.

Outside those months the schedule does nothing. One helper can serve several schedules and zones. For winter months, list them the same way: `[11, 12, 1, 2, 3]`.

If you prefer `configuration.yaml`, this makes the same helper:

```yaml
template:
  - binary_sensor:
      - name: Summer TOU months
        unique_id: summer_tou_months
        state: "{{ now().month in [6, 7, 8, 9] }}"
```

### High-cost hours from Home Assistant (Issue #891)

A schedule can take its days and hours from an entity instead of the typed ones. Pick it as **High-cost hours from**:

| Source | Good for |
|---|---|
| A **Schedule helper** that is on while power is expensive | Fixed weekly hours, with several periods a day in one schedule |
| A **sensor with a list of periods** | Hours that change: prices, a tariff, a calendar |

Don't pick a comfort schedule here: that one is on when you want comfort, this one when power is expensive.

Pre-heating, pre-cooling, Lower, Off, the limits and **Only while this is on** work as they do for typed hours. If the entity can't be read, the typed days and times apply and Climate Advisor tells you.

**Public holidays with fixed hours** need no list. Add Home Assistant's [Workday](https://www.home-assistant.io/integrations/workday/) integration and pick its sensor as **Only while this is on**. Check its holidays against your contract; you can add or remove some in its options. It changes at midnight, so a high-cost period in the first hours of a holiday can still be prepared for the evening before.

**The list** is an attribute named `periods`:

```json
[
  {"start": "2026-12-28T10:00:00+01:00", "end": "2026-12-28T14:00:00+01:00"},
  {"start": "2026-12-28T18:00:00+01:00", "end": "2026-12-28T22:00:00+01:00"}
]
```

- An empty list means no expensive hours are coming.
- A time without a time zone is your Home Assistant's local time.
- Periods up to 30 minutes apart are joined, and one still shorter than 30 minutes is skipped, so a jumpy price doesn't keep starting and stopping your heating.
- Keep a period in the list until it has ended.
- One entry without a readable start and end makes the whole list unreadable.
- No prices go in: your template decides what is expensive.

The examples below make a sensor called `sensor.high_cost_periods`. Paste one in `configuration.yaml` and restart Home Assistant. Their limit is a price: change `0.25` to yours. To use the 6 most expensive entries instead, replace the limit line in the Tibber example with `{% set limit = (answer.prices.values() | first | map(attribute='price') | sort(reverse=true) | list)[6] %}`.

#### Nord Pool

Lists every period today and tomorrow in which the Nord Pool price is above a limit you set.

```yaml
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
```

Change 0.25 to your own limit, in your currency per kWh, before taxes and fees. Replace `YOUR_NORD_POOL_ENTRY`: in Settings → Tools → Actions choose Nord Pool: Get prices for date, pick your Nord Pool entry, and read it in the YAML view. Uses Home Assistant's own Nord Pool integration, first price area.

#### Tibber

Lists every period today and tomorrow in which the Tibber price is above a limit you set.

```yaml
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
```

Change 0.25 to your own limit, in your currency per kWh. It uses the first Tibber home.

#### EMHASS

Lists every period ahead in which EMHASS expects electricity to cost more than a limit you set.

```yaml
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
```

Change 0.25 to your own limit, in your currency per kWh. EMHASS must publish its forecast lists (its setting `publish_horizon_attributes` on, the default). Use EMHASS only for the hours: if it also plans the heating, two systems decide when to heat.

#### PG&E

Fetches your PG&E plan's peak hours from California's public rate service every 6 hours, holidays included. It needs no account or key.

```yaml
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
```

The rate ID is E-TOU-D's. For another plan use `USCA-PGPG-0100-0000` (E-TOU-C), `USCA-PGPG-0400-0000` (EV2-A) or `USCA-PGPG-0500-0000` (E-ELEC). Partial-peak hours are left out; to count them, change `'off|part'` to `'off'`. If the service can't be reached, the last hours stay until none are ahead, then the typed hours apply. Home Assistant's time zone must be Pacific.

#### A calendar

Uses the events of a calendar as the high-cost periods, for example a local calendar with one event per expensive period.

```yaml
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
```

Every event counts, so use a calendar only for this. A day without events is all low-cost.

## Comfort Periods

Other comfort temperatures at set times, for example a warmer morning or a day working from home (Issue #2004). The times stay in Home Assistant: create a [Schedule helper](https://www.home-assistant.io/integrations/schedule/) (Settings, Devices & services, Helpers), then add it here with its two temperatures. You can have up to 5 periods. With none, nothing changes.

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Manage period** `period_manage` | Pick a period to edit, or add a new one. | None | One of your periods, or Add new |
| **Name** `period_name` | A short name, such as "Morning". The plan and Next Automation use it. | Blank | Text |
| **Schedule or on/off entity** `period_entity` | The period applies while this is on. A schedule helper also lets the plan show the periods ahead; any other on/off entity has no times to show. | None | A `schedule`, `binary_sensor`, `input_boolean` or `switch` |
| **Heating temperature** `period_heat` | Replaces your comfortable heating temperature during the period. Must be below the cooling temperature. | Your comfortable heating temperature | A temperature in the zone's unit |
| **Cooling temperature** `period_cool` | Replaces your comfortable cooling temperature during the period. | Your comfortable cooling temperature | A temperature in the zone's unit |
| **Start early** `period_start_early` | On: heating or cooling starts ahead, so the house is at these temperatures when the period starts ([details](#start-early)). Needs a schedule helper. | Off (starts with the period) | On, Off |
| **Place in the list** `period_position` | When two periods are on at once, the first in the list applies. | Last | 1 up to the number of periods |
| **Delete this period** `delete_period` | Turn on and submit to delete the period you are editing. Shown only when editing. | Off | On, Off |

- **See the week.** On the dashboard's Status tab, the **Next 24 hours** card becomes **What's coming**, with **Day** and **Week** views next to the 24-hour list, when a period uses a schedule helper or the zone has an Awake Schedule: when each period applies, its temperatures, and each night. Hover, tap or tab to a block for the details, including what comes first when two overlap. It is read-only, with a link to Home Assistant's helpers, where the times are edited. A period on a plain on/off entity has no times to draw, so it is named below the calendar. The same calendar is a card for any dashboard: [Schedule card](../README.md#schedule-card-for-any-dashboard).
- **When it applies.** While somebody is home (or Guest mode is on) and the house is awake. Away, Vacation and the hours between bedtime and wake-up come first.
- **On time.** A period starts and ends when its schedule does. To have the house warm by then, turn on **Start early** for that period.
- **Your change at the thermostat stays.** When a period starts or ends during a manual change, the change keeps its grace period, as at bedtime and wake-up. Afterwards the temperatures in force by then apply.
- **If the schedule can't be read** (deleted, renamed or unavailable), your normal comfort temperatures apply and Climate Advisor tells you which entity is missing.
- **Your settings are not touched.** The comfortable heating and cooling temperature entities and the Temperature Setpoints page keep showing your normal temperatures. A change to those applies outside the periods.
- **Everything else works from the period's temperatures while it is on:** Prefer savings, time-of-use pre-heating and pre-cooling, room offsets, window cooling, the fireplace hold and the lowest and highest safe temperatures. The daily briefing's summary shows your normal temperatures and, below them, each period left today with its own temperatures and times.

### Start early

Heating or cooling normally starts at the time you set. With **Start early** on, it starts ahead, so the house is ready at that time. It is off by default and chosen separately for the wake-up (your Wake-up Time, or each day's own from an Awake Schedule) and for each comfort period that uses a schedule helper. A comfort period on an on/off entity shows no times ahead, so it can't start early.

**How far ahead.** Climate Advisor works it out from the room temperature, the forecast and what it has learned about your home, between 30 minutes and 4 hours. If you change the wake-up time, it aims at the new time from the morning that time first applies. A small change it expects to happen by itself gets no early start.

**Until your home is learned well enough**, heating uses a fixed time, and Settings and Status say so:

| Heating | Fixed time | What to expect until then |
|---|---|---|
| Forced air | 45 minutes | Usually ready on time |
| Radiators | 2 hours | Usually ready, often almost an hour early |
| A single room heater | 2 hours | Often ready; a slow stove or a small heater can still be late |
| Underfloor | 3 hours | Often an hour early; a very slow floor or a cold morning can still be late |

Cooling uses 45 minutes in every home. These figures come from simulated homes, not measurements.

**When it does not start early:**

- **Away or Vacation:** nothing is planned or started.
- **You changed the thermostat, a door or window is open, a fan is cooling with outdoor air, or the fireplace holds heating:** it waits. If that ends before the set time, it starts then.
- **A high-cost period set to Lower or Off:** it waits for the end of that period. If the set time is inside the period, the house goes to the period's own temperature.
- **A night with an overnight pre-cool:** the pre-cool keeps the night, and the comfort temperatures start at the wake-up time.
- **Heating or cooling is locked out** (outdoor temperature, season or equipment).

Until it starts, your sleep temperatures hold. Once started, it stays on until the set time. Next Automation, the plan, the chart and the step list in the briefing show when it will start; Status says so while it runs.

## Linked Zones

For a room with its own heating or cooling, such as a bedroom with a mini-split, inside a home that another zone also heats or cools (Issue #1986). Give the room its own zone, then link that zone to the main one. Shown when there is another zone to link to. With no link, nothing changes.

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Main Zone** `linked_main_zone` | The zone that also heats or cools this room. Leave it blank for an ordinary zone. | Blank | One of your other zones |
| **Follow Home and Away** `linked_follow_occupancy` | This room uses the main zone's Home/Away, Vacation and Guest toggles, so you set them up once. | On | On, Off |
| **Follow High-Cost Hours** `linked_follow_high_cost` | This room uses the main zone's TOU schedules. | On | On, Off |
| **Heating Order** `linked_heating_order` | Who heats first when this room and the main zone both need heat. The one that waits stays about 1 °F (0.6 °C) cooler than its target. | Together | Together, This room first, Main zone first |
| **Cooling Order** `linked_cooling_order` | The same for cooling: the one that waits stays about 1 °F (0.6 °C) warmer. | Together | Together, This room first, Main zone first |
| **Test Each Heater While Home** `linked_turns_when_home` | Lets the separate tests below also run while you are home and awake. It may take a very long time to learn this way, and it only helps in some homes. | Off | On, Off |
| **House Heating** `linked_house_heating` | On the main zone: what heats the whole house. | Each zone by its own order | Each zone by its own order, Main zone heats the house, Rooms heat themselves |

- **Set it on the room, not on the main zone.** A main zone can have up to 5 rooms. A room can't be a main zone, and a main zone can't be a room.
- **Each zone stays its own zone.** The room keeps its own temperatures, wake-up time and bedtime, comfort periods and learning. A zone with the bedroom's device can heat at night while the main zone rests.
- **It learns its own device.** The room records what the main zone does, so its forecast can tell its own heating from the warmth that comes from the rest of the house. This needs a few weeks with the link on.
- **They never heat and cool against each other.** When one linked zone needs heat and another needs cooling, the one furthest from its target goes first and the other waits. A zone never waits past its lowest or highest safe temperature.
- **"First" means the other one waits a little off its target.** It stays about 1 °F (0.6 °C) cooler (heating) or warmer (cooling), and joins in if it is still off target after an hour. Nobody waits for a zone that can't heat or cool right now: its thermostat is not responding, its Automation switch is off, you changed the thermostat yourself, or a door or window is open.
- **The choices apply at once and are also entities.** The room's device has the *Heating order* and *Cooling order* selectors, each only when both the room's device and the main one can do that job. The main zone's device has *House heating* while it has linked rooms. Your automations can set them.

### Testing each heater on its own

When the main zone and a room always heat together, Climate Advisor can't easily tell what each device does. So it sometimes tests one heater (or cooler) on its own for about an hour, or an hour and a half with radiators or underfloor heating, while the other zone waits.

**Learning this way may take a very long time, and it only helps in specific situations.** This is what simulated homes showed, 12 of each type over four weeks of heating:

| | Tests | What they helped | The cost |
|---|---|---|---|
| **Only while nobody is home** (the default) | Usually none on ordinary days, because an empty house rarely needs heat before you are back. Up to about one a day during a week away in cold weather. | Nothing measurable | None measured |
| **Also while you are home** (the switch) | About 1 to 2 a day | Mostly heat pump homes in mild weather: at 48 °F (9 °C) outside, forecasts for the room 3 hours ahead were off by 0.95 °F (0.5 °C) instead of 1.14 °F (0.6 °C). Homes with ducts gained a little. Homes with a boiler gained nothing measurable. | The main zone was more than 1 °F (0.6 °C) too cool slightly more often, by 0.5 to 4 percentage points of the time you are home |

Cooling was not simulated. Without any tests, linked zones still learn from watching each other, which takes a few weeks.

- **Only when heat or cooling is needed anyway.** A test starts when a zone needs to run and the others are close to their targets. It ends early when a waiting zone gets more than 1 °F (0.6 °C) off its target while you are home, or 1.5 °F (0.8 °C) while nobody is. A waiting zone never goes past its lowest or highest safe temperature.
- **Never when something else matters more.** No tests during sleep hours at home, high-cost hours, pre-heating or pre-cooling, a comfort period, an early start, or while the house gets ready for an arrival. A zone with an open window, a change you made yourself, or a thermostat that is completely off takes no part. There are no heating tests while *House Heating* lets only one side heat.
- **At most 4 a day while you are home,** and 6 while nobody is.
- **Only the device that still needs it.** Each one is done after 10 hours of running on its own in the last 60 days, separately for heating and cooling. Hours it happened to run alone count too.
- **The Analysis tab says so** under *Your house* on heating days, while the room is not learned, the switch is off, and the home has no radiators or underfloor heating.

### Following the main zone

- **An [arrival window](#arrival-window) set on the main zone** applies to its rooms too, while they follow its Home and Away. Each room works out its own start time.
- **What it follows changes with the main zone.** Change the main zone's toggles or schedules and reload that zone; its rooms take them over. Your room's own toggles and schedules are kept, and come back when you turn a choice off or unlink the room. If the main zone has no toggles, or no schedules, the room's own stay in use.
- **If the main zone is deleted,** its rooms become ordinary zones with their own settings, and a Repairs notice says so. While it is disabled, its rooms use their own settings too.

## House Heating

A main zone with linked rooms has its own page, **House Heating**. It decides for heating only; cooling always follows each room's Cooling Order.

- **Each zone by its own order:** every zone heats for itself, and each room's Heating Order applies.
- **Main zone heats the house:** the rooms' own heaters stay off.
- **Rooms heat themselves:** each room heats to its own target on its own schedule, and the main equipment stays off. **Spaces without their own heater get cooler.** In our simulated homes at 34 °F (1 °C) outside they were on average about 3 °F (2 °C) below target with doors open and 7 °F (4 °C) with doors shut.

The main zone's device has the same choice as a **House Heating** selector, so an automation can switch it. For example, by electricity price (use your own price sensor and limit; the selector's id is what a main zone titled "Living Room" gets):

```yaml
automation:
  - alias: Main zone heats the house when electricity is cheap
    triggers:
      - trigger: state
        entity_id: sensor.your_electricity_price
    actions:
      - action: select.select_option
        target:
          entity_id: select.living_room_house_heating
        data:
          option: "{{ 'main_zone' if states('sensor.your_electricity_price') | float(1) < 0.20 else 'each_zone' }}"
```

The three values are `each_zone`, `main_zone` and `rooms`.

While the main zone or the rooms heat the house, each room's Heating Order is kept but not used. Whatever you choose, every zone still heats at its lowest safe temperature. The one exception is a thermostat you set to **Completely off (no protection)** while nobody is home: no House Heating choice and no missing room heater starts it, and the rooms heat themselves instead of waiting for it. One set to **Off, restarts past a safe temperature** is treated the same until the room passes a safe temperature.

**When the chosen equipment stops responding,** the other takes over, using the [Backup takeover](#two-thermostats-in-one-zone-the-heat-source-selector-issue-1546) settings on the same page: how long to wait, whether to take over right away, only when it gets too cold, or never, and how long to wait before switching back. One room's device that is offline is enough: the main zone then heats the whole house. You get a notice, and Status says which zone is not responding.

## Notifications

Push notifications go to the Notification Service. Emails go through Home Assistant's `send_email` service.

**Notifications need the zone's Automation switch on.** While it is off (observe-only), Climate Advisor sends none of the notifications below, whatever their switches say. The daily briefing is still written and shown on the dashboard, but not pushed or emailed. Two kinds are still sent, because they are about something you may need to act on yourself: the fireplace notices, and the whole-house fan safety notices (the fan running on a sealed house, or with the heat or AC).

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Daily Briefing Notifications** `briefing_notifications_enabled` | Whether this zone sends its scheduled daily briefing at all (push and email). Only the first zone starts with it on, so a home with several zones does not get one copy per zone. | On for the first zone, off for others | On, Off |
| **Push: Daily Briefing** `push_briefing` | A short briefing summary on your phone each morning. | On | On, Off |
| **Push: HVAC Paused** `push_door_window_pause` | A push when heating or cooling pauses because a door or window has been open too long. | On | On, Off |
| **Push: Welcome Home** `push_occupancy_home` | A push when someone arrives home and comfort temperature is restored. | On | On, Off |
| **Push: Manual Grace Expired** `manual_grace_notify` | A push when the pause after your own thermostat change ends and Climate Advisor takes over again. | Off | On, Off |
| **Push: Automation Grace Expired** `automation_grace_notify` | A push when the cooldown after Climate Advisor's own change ends. | On | On, Off |
| **Push: Entity Not Found** `push_entity_health` | A push when an entity you picked (thermostat, weather, a sensor, the fan, a toggle or the notification service) is removed or stops responding. | On | On, Off |
| **Email: Daily Briefing** `email_briefing` | The full daily briefing by email, with the complete forecast and plan. | On | On, Off |
| **Email: HVAC Paused** `email_door_window_pause` | An email when heating or cooling pauses for an open door or window. | On | On, Off |
| **Email: Grace Expired** `email_grace_expired` | An email when a pause or cooldown ends and normal door/window handling resumes. | On | On, Off |
| **Email: HVAC Re-paused** `email_grace_repause` | An email when heating or cooling pauses again because a door or window is still open after the pause ended. | On | On, Off |
| **Email: Welcome Home** `email_occupancy_home` | An email when someone arrives home. | On | On, Off |
| **Email: Entity Not Found** `email_entity_health` | An email when an entity you picked is removed or stops responding. | On | On, Off |
| **Push: Grace Expired** `push_grace_expired` | A push when a pause after a thermostat change ends. The Manual and Automation Grace Expired settings choose which pauses notify at all; this one turns the push off for both (Issue #1881). | On | On, Off |
| **Push: HVAC Re-paused** `push_grace_repause` | A push when heating or cooling pauses again because a door or window is still open after the pause ended (Issue #1881). | On | On, Off |
| **Push: Fireplace** `push_fireplace` | A push for every fireplace notice: the room near or above the top of your comfort range, rising, very hot, the fire signal lost, the 6-hour auto-off, and the turn-off when everyone left (Issue #1881). | On | On, Off |
| **Email: Fireplace** `email_fireplace` | An email for the same fireplace notices. | On | On, Off |
| **Push: Fireplace Heat Alerts** `push_fireplace_heat` | A push when the room gets too warm or very hot while the fire burns. Turn it off to stop only these and keep the other fireplace notices. Needs **Push: Fireplace** on (Issue #1897). | On | On, Off |
| **Email: Fireplace Heat Alerts** `email_fireplace_heat` | An email for the same heat alerts. Needs **Email: Fireplace** on. | On | On, Off |
| **Push: House Off Target** `push_hvac_output_stall` | A push when the house has been outside your comfort range for hours and heating or cooling has not run, or after half an hour when the thermostat refuses Climate Advisor's commands (Issue #2170). Never emailed, so it has no email switch (Issue #1881). | On | On, Off |
| **Push: Brief Change Ignored** `push_override_self_resolved` | A push when a thermostat change went back by itself within the confirmation time, so it was not treated as your change (Issue #1881). | On | On, Off |
| **Email: Brief Change Ignored** `email_override_self_resolved` | An email for the same notice. | On | On, Off |
| **Push: Fan Without Indoor Reading** `push_indoor_blind_fan` | A push when the fan runs with no indoor temperature reading, when Climate Advisor stops it for that, and when the reading returns (Issue #1881). | On | On, Off |
| **Email: Fan Without Indoor Reading** `email_indoor_blind_fan` | An email for the same notices. | On | On, Off |

All of these start **on**, so upgrading changes nothing; a zone saved before a switch existed reads it as on.

### Every notice and its switch (Issue #1881)

Every notice Climate Advisor sends has a push and/or email switch above, except the safety notices, which are always sent by push and email (Settings says so under Briefing & notifications). The list lives in `const.py` (`NOTIFICATION_SWITCHES`, `NOTIFICATION_ALWAYS_ON`); `tests/test_notification_switches_1881.py` fails when the code sends a notice type that is in neither.

| Notice type | What it is about | Push switch | Email switch |
|---|---|---|---|
| `briefing` | The daily briefing (also gated by Daily Briefing Notifications) | `push_briefing` | `email_briefing` |
| `door_window_pause` | Heating or cooling paused for an open door or window | `push_door_window_pause` | `email_door_window_pause` |
| `grace_expired` | A pause after a thermostat change ended (also gated by `manual_grace_notify` / `automation_grace_notify`) | `push_grace_expired` | `email_grace_expired` |
| `grace_repause` | Paused again because a door or window is still open | `push_grace_repause` | `email_grace_repause` |
| `occupancy_home` | Someone arrived home and comfort was restored | `push_occupancy_home` | `email_occupancy_home` |
| `entity_health` | An entity you picked is missing or not responding, or the other thermostat took over | `push_entity_health` | `email_entity_health` |
| `fireplace` | Every fireplace notice: the ones below, the fire signal lost, the turn-offs and a sensor found on the stove | `push_fireplace` | `email_fireplace` |
| `fireplace_heat` | Only the heat alerts: too warm, still rising, very hot (Issue #1897); sent while the `fireplace` switch is on too | `push_fireplace_heat` | `email_fireplace_heat` |
| `hvac_output_stall` | The house is off target and heating or cooling has not run | `push_hvac_output_stall` | none (never emailed) |
| `override_self_resolved` | A brief thermostat change went back by itself | `push_override_self_resolved` | `email_override_self_resolved` |
| `indoor_blind_fan` | The fan runs with no indoor reading, was stopped for it, or the reading returned | `push_indoor_blind_fan` | `email_indoor_blind_fan` |
| `invariant_violation` | Safety: for example the whole-house fan with the heat or AC, or the sealed-house fan | always on | always on |

## Learning & Behavior

Learning only ever gives advice: suggestions never change your settings on their own.

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Prediction engine** `primary_engine` | The engine that predicts the indoor temperature. It times pre-heating and pre-cooling and sets the plan and the chart. While it is still learning, Climate Advisor uses its default plan. See [prediction engines](prediction-engines-spec.md). | Standard model (v4) | Standard model (v4), v3; Radiator / underfloor model when the heating system is radiators, underfloor or a single room heater |
| **Comparison engine** `shadow_engine` | An optional second engine, drawn as a comparison line on the chart only. It must differ from the prediction engine. | None | None, v3, Standard model (v4); Radiator / underfloor model when the heating system is radiators, underfloor or a single room heater |
| **Enable Learning & Suggestions** `learning_enabled` | Learns from your manual adjustments and suggests improvements over time, and learns how your house heats and cools (every thermal model: v3, the standard model v4, the heating and cooling cycle model and the radiator model). Off stops all of that: the models keep the values they have and keep predicting, and no refit runs (since 1.0.9 this includes the standard model v4 and the radiator model, which used to keep refitting every night). Weather Forecast Bias Correction below needs it. To pause only the thermal learning for a while, use the Thermal learning switch below. | On | On, Off |
| **Weather Forecast Bias Correction** `weather_bias_enabled` | Corrects tomorrow's forecast for your location, from how far off past forecasts were. | On | On, Off |
| **TOU Pre-conditioning Lead Time** `default_tou_lead_minutes` | How long before a high-cost period pre-conditioning starts, until your house's real heating and cooling rate is known. | 45 minutes | 30–240 minutes, in steps of 5 |
| **Heat/Cool Switch Interval** `comfort_mode_switch_min_interval_s` | The shortest wait between routine switches from heating to cooling or back. A real breach (the room actually past a comfort edge) switches at once. | 600 seconds (10 minutes) | 60–1800 seconds, in steps of 30 |
| **Prefer savings over comfort** `aggressive_savings` | Favors saving energy: wider temperature swings are allowed before heating or cooling runs. | Off | On, Off |
| **Humid Overcool** `humid_overcool_enabled` | On a muggy day, lets the AC run a little longer to dry the air (Issue #1694). While the thermostat reports cooling and the house's dew point is 60 °F (15.6 °C) or more, the thermostat is set 1 °F below your cool temperature, 2 °F after 30 minutes if it is still at 60 °F or more, for at most 60 lowered minutes per humid spell (back-to-back runs share them, renewed once the dew point has fallen to 58 °F); it lets go when the dew point falls to 58 °F, the run ends (the lowered value is kept through the 45-minute coast after the run) or the 60 minutes are up; switching automation off puts your setting back at once. Your comfort temperatures and the chart's band do not change; the room ends about 1 °F cooler, inside your comfort range, and never within 4 °F of the floor of the comfort range in force. Never in the sleep window, with a window open, away, paused, during a fan session, a time-of-use bank, a pre-cool or your own change. A thermostat that never reports when it is cooling cannot use it (the Status page says so). The trigger, depth and limit are fixed, not settings. While it is off, a house that ran the AC for 4 h or more with the dew point at 60 °F or more in the last two weeks gets a learning suggestion to turn it on (Issue #1695); the suggestion is advice and never turns it on. | Off | On, Off |
| **Radiant overshoot control, alpha** `emitter_overshoot_control` | Early test feature for radiator, underfloor and single room heater zones (Issue #1956). When the heat stored in the radiators or floor would carry the room more than 0.5 °F (0.3 °C) past your temperature, the thermostat is set 1 °F (0.6 °C) lower (never more than 1 °F under the comfort floor) so the heating stops sooner; your setting returns once the room has peaked, has fallen 0.5 °F under it, or after 4 hours. The heating must have run 10 minutes (underfloor 15). With it on, the bedtime early stop also runs on a zone whose main engine is not the radiator model. Never in the sleep window, with a window open, away, paused or during your own change. Target Temperature, Heat Threshold and the heating group demand show the lowered value while it acts (attribute `coast_adjusted`), also with automation off, so your own automations can follow it. Needs Heating system radiators, underfloor or single room heater. | Off | On, Off |
| **Hot Day Overshoot Tolerance** `comfort_deadband_hot_f` | On a hot day, right after cooling ran: how far below the comfort band the house may drift before heating is switched on. Cooling is never delayed. A *difference*. | 5°F (about 2.8°C) | 2–8°F (1.1–4.5°C) |
| **Warm Day Overshoot Tolerance** `comfort_deadband_warm_f` | The same for a warm day: how far below the band before heating is switched on after cooling ran. | 2°F (about 1.1°C) | 1–5°F (0.5–2.8°C) |
| **Mild Day Overshoot Tolerance** `comfort_deadband_mild_f` | On a mild day, in both directions: how far past either edge before the opposite mode is switched on after the other one ran. | 2°F (about 1.1°C) | 1–5°F (0.5–2.8°C) |
| **Cool Day Overshoot Tolerance** `comfort_deadband_cool_f` | On a cool day, right after heating ran: how far above the band before cooling is switched on. Heating is never delayed. | 2°F (about 1.1°C) | 1–5°F (0.5–2.8°C) |
| **Cold Day Overshoot Tolerance** `comfort_deadband_cold_f` | The same for a cold day: how far above the band before cooling is switched on after heating ran. | 5°F (about 2.8°C) | 2–8°F (1.1–4.5°C) |
| **Recent Run Window** `comfort_family_recency_window_min` | How long heating or cooling counts as having "recently run" for the tolerances above, and for the predicted-overshoot guard, which waits instead of acting during this window. | 120 minutes | 15–360 minutes, in steps of 15 |
| **Energy Rate** `energy_rate` | What one kilowatt-hour costs you, in your currency. With the two power settings it lets the dashboard estimate each day's cost. Leave all three blank to show no cost. | Blank | 0.0001–10 per kWh |
| **Heating Power** `heat_power_kw` | The average electrical power your heating draws while it runs (nameplate or a smart plug). For the cost estimate only. | Blank | 0.1–50 kW |
| **Cooling Power** `cool_power_kw` | The average electrical power your cooling draws while it runs. For the cost estimate only. | Blank | 0.1–50 kW |

### Heating demand (Issue #1987)

For heating that can be turned up and down, not only on and off: a heat pump or boiler with an adjustable water
temperature, a positional valve, a staged heater. `sensor.<zone>_heating_demand` says how much of its full output the
heating should give right now, from 0 to 100 %, to hold the temperature in force (the Heat Threshold: pre-heat, setback,
time-of-use, Away and the safe temperatures included). It is information only: Climate Advisor never sends it to a
device. A zone that can only cool does not have it.

The number is what your house loses at that temperature with today's outdoor temperature and the usual sun, as a share of
what your heating can give, plus 20 points for each °F (36 for each °C) the room is below the target, and less when it is
above.

It calibrates itself. Climate Advisor relearns the house every night and then checks the last heating days: how much
output the house needed against how much the heating gave. The sensor is empty (unknown) until that check passes.
Attributes:

| Attribute | Meaning |
|---|---|
| `learning` | true while the sensor is empty because it is still learning |
| `reason` | `learned`, or why there is no new number: see below |
| `recent_error` | The usual error of a whole day in the last heating days, in points; above 6 the sensor stays empty |

| Reason | What it means |
|---|---|
| `house_not_learned` | No usable model of your house yet |
| `standard_model_off` | Forced air only: the Standard model is neither the prediction engine nor the comparison engine |
| `few_heating_days` | Fewer than 3 whole days with heating (doors and windows shut) in the last 30. Also each autumn until it is cold again |
| `output_not_learned` | Climate Advisor cannot tell what your heating's full output is, often because it modulates and only reports "heating". If it reports its real output, choose that as [Heating Output](#heating-output-alpha-issue-1987); a night setback helps too |
| `error_too_large` | The check of the last heating days was off by more than 6 points |
| `temperature_unknown` | No indoor or outdoor temperature right now |
| `heating_off` | The season setting or an outdoor lockout keeps heating off: the sensor shows 0 |
| `held_window_open`, `held_fireplace` | A door or window is open, or a fire burns: the last number is kept (empty after a restart) |

**Example: a water temperature from the demand.** The two numbers are your device's own: here 86 °F (30 °C) is the lowest
useful water temperature and 122 °F (50 °C) the highest the floor or radiators may get. Never remove the device's own
limits. While the sensor is empty the automation does nothing, so the device keeps its last setting or its own curve.

```yaml
automation:
  - alias: "Water temperature follows the heating demand"
    triggers:
      - trigger: state
        entity_id: sensor.living_room_heating_demand
        for: "00:05:00"
    conditions:
      - condition: template
        value_template: "{{ is_number(states('sensor.living_room_heating_demand')) }}"
    actions:
      - variables:
          lowest: 30
          highest: 50
          demand: "{{ states('sensor.living_room_heating_demand') | float }}"
      - action: number.set_value
        target:
          entity_id: number.your_heat_pump_water_temperature
        data:
          value: "{{ (lowest + (highest - lowest) * demand / 100) | round(0) }}"
```

If your device turns itself off below a certain output, let your automation turn it off at a low demand (for example
under 10 %) instead of holding the lowest temperature.

### Runtime today and your own cost figures (Issue #2066)

Climate Advisor doesn't calculate costs for you. It shares how long your equipment ran, and Home Assistant turns that into money with your own prices. Each zone has three entities, in hours:

| Entity | What it counts |
|---|---|
| **Heating runtime today** `sensor.<zone>_heating_runtime_today` | The time your thermostat reported heating |
| **Cooling runtime today** `sensor.<zone>_cooling_runtime_today` | The time your thermostat reported cooling |
| **Fan runtime today** `sensor.<zone>_fan_runtime_today` | The whole-house fan's time. Without one, the time the thermostat's blower ran without heating or cooling |

- They start again from zero every night, at 23:59, and keep their value when Home Assistant restarts. Home Assistant keeps their history and long-term statistics.
- Heating and cooling are unknown until your thermostat has reported a heating or cooling run for the first time. A thermostat that never reports what it is doing can't be counted.
- Time while Home Assistant is off isn't counted.
- Leave their unit at hours: the examples below multiply by hours.
- Ask Home Assistant's assistant "How long did the heating run today?" and it answers with these hours.

The examples go in `configuration.yaml`. If you already have a `template:`, `sensor:` or `utility_meter:` section, add the parts to it, then restart Home Assistant. Change the prices, the usage and the currency to yours. You can also ask Home Assistant's assistant "What does heating cost me per day?" and it gives you these with your own zone's entities filled in.

**Electricity at one price.** The kilowatts are what your heating and cooling draw while they run, from the nameplate or a power meter. If you have an energy sensor on that circuit, use it in Home Assistant's Energy dashboard instead: it is more exact.

```yaml
template:
  - sensor:
      - name: Heating and cooling cost today
        unique_id: heating_and_cooling_cost_today
        device_class: monetary
        unit_of_measurement: USD
        availability: >
          {{ has_value('sensor.living_room_heating_runtime_today')
             and has_value('sensor.living_room_cooling_runtime_today') }}
        state: >
          {% set price_per_kwh = 0.30 %}
          {% set heating_kw = 3.5 %}
          {% set cooling_kw = 3.0 %}
          {% set heating = states('sensor.living_room_heating_runtime_today') | float * heating_kw %}
          {% set cooling = states('sensor.living_room_cooling_runtime_today') | float * cooling_kw %}
          {{ ((heating + cooling) * price_per_kwh) | round(2) }}

utility_meter:
  heating_and_cooling_cost_this_month:
    source: sensor.heating_and_cooling_cost_today
    cycle: monthly
```

**Gas.** The BTU per hour input on the nameplate, divided by 100,000, is the therms per hour: an 80,000 BTU furnace burns 0.8. If you pay per CCF, put the CCF per hour (about the therms divided by 1.04) and your price per CCF in the same two places. Equipment that burns at more than one level uses less than this on its low level, so the figure is then on the high side.

```yaml
template:
  - sensor:
      - name: Gas heating cost today
        unique_id: gas_heating_cost_today
        device_class: monetary
        unit_of_measurement: USD
        availability: "{{ has_value('sensor.living_room_heating_runtime_today') }}"
        state: >
          {% set price_per_therm = 1.50 %}
          {% set therms_per_hour = 0.8 %}
          {{ (states('sensor.living_room_heating_runtime_today') | float * therms_per_hour * price_per_therm) | round(2) }}

utility_meter:
  gas_heating_cost_this_month:
    source: sensor.gas_heating_cost_today
    cycle: monthly
```

**A price that changes through the day.** This one uses the thermostat and your price sensor directly, so every minute counts at the price of that moment.

```yaml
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
```

### Thermal learning switch (Issue #1545)

Each zone's device has a **Thermal learning** switch (on by default; it is an entity, not an option, so there is no new setting). Turn it off while another heat source warms the house (a heat pump, a wood stove, a fireplace) so its heat is not learned as your furnace's.

- **While it is off** nothing thermal is learned: no observation, swing or coast sample, no heating or cooling cycle is trusted for the cycle model, and no refit runs (the standard model v4's nightly, retry and display refits and its night replay, the radiator model, the cycle refits and the v3 fits). The chart rows written meanwhile are marked `learn_excl`, so a later refit skips them. The stored models keep predicting and Climate Advisor keeps heating and cooling as before.
- **After you turn it back on** learning stays excluded for one more hour (the other source's heat still lingers in the house). The pause and that hour survive a Home Assistant restart.
- **Off for more than 7 days** raises a Repairs notice (not fixable; it clears when you turn the switch on).
- The Status tab, the diagnostics and the AI Investigator context show whether learning is paused and why. The Activity list records the pause, the resume and the end of the hour.

The `Enable Learning & Suggestions` setting above is the long-term master switch; the Thermal learning switch is the temporary one. Either one excludes learning.

Automation example (pause while the stove's temperature sensor reads hot):

```yaml
automation:
  - alias: Pause thermal learning while the stove burns
    triggers:
      - trigger: numeric_state
        entity_id: sensor.your_stove_pipe_temperature
        above: 150
    actions:
      - action: switch.turn_off
        target:
          entity_id: switch.living_room_thermal_learning
  - alias: Resume thermal learning when the stove is cold
    triggers:
      - trigger: numeric_state
        entity_id: sensor.your_stove_pipe_temperature
        below: 80
    actions:
      - action: switch.turn_on
        target:
          entity_id: switch.living_room_thermal_learning
```

## Day-Type Thresholds

Each day is classified by its forecast high. The thresholds must go up from Cool to Hot. See [Day types](../README.md#day-types).

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Hot day threshold** `threshold_hot` | A forecast high at or above this is a Hot day: the AC runs and pre-cools when it helps. | 85°F (29°C) | 75–110°F (23.5–43.5°C) |
| **Warm day threshold** `threshold_warm` | At or above this (and below Hot) is a Warm day: windows are recommended, no AC planned. | 75°F (24°C) | 60–95°F (15–35°C) |
| **Mild day threshold** `threshold_mild` | At or above this (and below Warm) is a Mild day: comfortable, windows open. | 60°F (16°C) | 45–80°F (7–27°C) |
| **Cool day threshold** `threshold_cool` | At or above this (and below Mild) is a Cool day with light heating. Below it is a Cold day with full heating. | 45°F (7°C) | 30–65°F (−2–18.5°C) |

## AI settings

These apply to every zone: saving them in one zone sets them in all. See [AI Investigator](../README.md#ai-investigator) for setting up a provider. The model, reasoning, response length and creativity are the AI Task's own options in its integration; Climate Advisor no longer has fields for them (or for an API key or a monthly budget, which went with built-in Claude in 0.9.101).

| Setting | What it does | Default | Values |
|---|---|---|---|
| **Enable AI Features** `ai_enabled` | The master switch for AI features. Off, Climate Advisor uses only its own built-in rules. | Off | On, Off |
| **AI Task Entity** `ai_task_entity` | The AI Task entity to use. | Blank: Home Assistant's preferred AI Task entity | An `ai_task` entity |
| **Auto Requests Per Day** `ai_auto_requests_per_day` | The most AI requests Climate Advisor makes on its own per day. Resets at midnight. | 5 | 1–50 |
| **Manual Requests Per Day** `ai_manual_requests_per_day` | The most AI requests you can start per day. Resets at midnight. | 20 | 1–100 |
| **Enable Investigative Agent** `ai_investigator_enabled` | Turns on the AI Investigator, which reads what Climate Advisor did and why and writes a report. Needs AI features on. | Off | On, Off |
| **Investigator Requests Per Day** `ai_investigator_requests_per_day` | The most Investigator reports per day. Resets at midnight. | 3 | 1–20 |

## GitHub Integration

Lets you submit an Investigator report as a GitHub issue. Both are optional.

| Setting | What it does | Default | Values |
|---|---|---|---|
| **GitHub Personal Access Token** `github_token` | A token with `issues:write` access to the repository. Leave blank to keep the saved token. | Blank | Text (hidden) |
| **GitHub Repository** `github_repo` | The repository to submit issues to. | Blank | `owner/repo`, for example `gunkl/ClimateAdvisor`: letters, digits, `-` for the owner; letters, digits, `-`, `_`, `.` for the name; no `..` |
