# Climate Advisor for Home Assistant

Climate Advisor runs your thermostat from the weather forecast, your daily schedule, occupancy and your door and window sensors. It learns how your house heats and cools, and tells you when opening or closing the windows would help.

[![Latest Release](https://img.shields.io/github/v/release/gunkl/ClimateAdvisor?label=released&style=flat-square)](https://github.com/gunkl/ClimateAdvisor/releases/latest)
[![Development Version](https://img.shields.io/github/manifest-json/v/gunkl/ClimateAdvisor?filename=custom_components%2Fclimate_advisor%2Fmanifest.json&label=development&style=flat-square)](https://github.com/gunkl/ClimateAdvisor/blob/main/custom_components/climate_advisor/manifest.json)

[![Test coverage](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fgunkl%2FClimateAdvisor%2Fbadges%2Fcoverage.json&style=flat-square)](https://github.com/gunkl/ClimateAdvisor/actions/workflows/badges.yml)
[![Unit tests](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fgunkl%2FClimateAdvisor%2Fbadges%2Funit.json&style=flat-square)](https://github.com/gunkl/ClimateAdvisor/actions/workflows/badges.yml)
[![Real Home Assistant tests](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fgunkl%2FClimateAdvisor%2Fbadges%2Freal-ha.json&style=flat-square)](https://github.com/gunkl/ClimateAdvisor/actions/workflows/badges.yml)
[![Golden scenarios](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fgunkl%2FClimateAdvisor%2Fbadges%2Fgoldens.json&style=flat-square)](https://github.com/gunkl/ClimateAdvisor/actions/workflows/badges.yml)
[![Golden scenarios on real Home Assistant](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fgunkl%2FClimateAdvisor%2Fbadges%2Freal-ha-goldens.json&style=flat-square)](https://github.com/gunkl/ClimateAdvisor/actions/workflows/badges.yml)
[![Quality scale (self-assessed)](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fgunkl%2FClimateAdvisor%2Fbadges%2Fquality-scale.json&style=flat-square)](https://github.com/gunkl/ClimateAdvisor/issues/1637)
[![Strict typing](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fgunkl%2FClimateAdvisor%2Fbadges%2Fstrict-typing.json&style=flat-square)](https://github.com/gunkl/ClimateAdvisor/blob/main/.strict-typing)
[![Nightly generated days](https://img.shields.io/github/actions/workflow/status/gunkl/ClimateAdvisor/nightly.yml?branch=main&label=nightly&style=flat-square)](https://github.com/gunkl/ClimateAdvisor/actions/workflows/nightly.yml)

*Screenshots show a simulated example house.*

| Temperature forecast | Status |
|---|---|
| ![3-day temperature chart: the indoor reading, the prediction for the next 24 hours, the comfort band and target, outdoor temperature, and strips for heating, cooling and open windows](docs/screenshots/forecast_3d.png) | ![Status tab: what to do now, Climate Advisor's next step, the thermostat, outdoor, day type, doors and windows, occupancy and comfort score, and the temperature chart](docs/screenshots/status.png) |

| 24-hour view | Analysis |
|---|---|
| ![24-hour temperature chart with the comfort band, the target, the indoor reading and the prediction](docs/screenshots/forecast_24h.png) | ![Analysis tab: comfort score, window advice followed, HVAC runtime, a day-by-day table and what Climate Advisor has learned about the house](docs/screenshots/ai.png) |

## What it does

- Each morning it classifies the day from the forecast (hot, warm, mild, cool or cold) and sends a short briefing: what it will do, and what you can do, such as opening the windows in the morning.
- It keeps the house inside your comfort range by setting one heat or cool setpoint at the edge of the range, and changes it at wake-up, bedtime and when you leave or come home.
- If you change the thermostat yourself, it leaves your change alone for a while before going back to its plan.
- When a door or window has been open past its delay, it pauses heating and cooling (unless you turned them on yourself) and resumes when it closes. A sensor that stops reporting keeps the pause.
- When the outside air can do the job, it runs a whole-house fan or the thermostat's fan instead of the AC.
- Give it an on/off entity that is on while the outdoor air is poor (air quality, pollen, smoke) and it keeps the windows shut and its fan off for outdoor air while it is on. See [Outdoor air not suitable](docs/configuration-options.md#outdoor-air-not-suitable-issue-1867).
- It learns how fast your house heats, cools and loses heat, predicts the indoor temperature, and uses that to time pre-heating, pre-cooling and setbacks. After about two weeks it offers suggestions on the Analysis tab.
- It works with a fireplace or wood stove: while the fire burns it holds heating at your Away range, keeps cooling and its own fans off, and spreads the fire's heat with the furnace blower.
- A zone can have two thermostats, for example a boiler and a heat-pump split. You choose which one runs, or both.
- It warns you when the thermostat, weather source or a sensor stops responding.
- Turn its Automation switch off and it keeps planning and reporting without sending any commands (observe-only). It also stops sending notifications, apart from fireplace and safety notices.

Optional: away, vacation and guest modes, a bedroom sensor for the night, a main sensor away from the thermostat, per-room temperature sensors that can also steer the thermostat, time-of-use pre-conditioning, a daily energy cost estimate, and an AI Investigator that writes reports through the AI provider you already use in Home Assistant.

### Day types

| Day | Climate Advisor | You |
|---|---|---|
| Hot | Cools, and pre-cools overnight when that helps | Keep the house closed, close the blinds |
| Warm | Holds the comfort range; ventilates when outside air helps | Open windows in the morning, close them as it warms up |
| Mild | Holds the comfort range | Open windows when the briefing says so |
| Cool | Heats | Keep windows closed |
| Cold | Heats, and pre-heats ahead of colder days | Keep the house closed |

The temperature thresholds between day types can be changed under **Configure → Day-Type Thresholds**.

### Prediction engines

Under **Configure → Learning & Behavior** you choose the engine that plans for each zone:

- Standard model (v4), for forced-air and heat-pump homes. It refits a model of your house every night.
- Radiator / underfloor model, offered when the zone's heating system (under **Configure → Core Settings**) is set to radiators or underfloor heating.
- v3, the older engine.

You can also pick a second engine as a comparison line on the chart; it never controls anything. Until the chosen engine has learned enough about your house, Climate Advisor uses its default plan and says so on the chart. See [prediction-engines-spec](docs/prediction-engines-spec.md).

### Rooms

Under **Configure → Rooms** you can add up to 10 extra temperature sensors per zone, one per room. After you reload the zone (Home Assistant shows a "reload needed" notice), each room gets a **comfort demand** sensor (`heat_needed`, `cool_needed` or `satisfied`, against the room's own target: the comfort range in force now plus the room's target offset, wider while the room is not in use, and the setback range only while Away or on Vacation; its `target` and `minutes_outside_target` attributes show that target and today's minutes outside it) and a **comfort delta** sensor. Use them to see which rooms are off and to adjust registers by hand or in your own automations. Climate Advisor never moves a register or damper. A room can also be set to steer the thermostat for heating, cooling or both, always, on a schedule, during sleep or while it is in use; it steers for its own target, and when rooms disagree the highest priority wins. The zone then gets entities a damper automation can follow ([Rooms that steer the thermostat](docs/configuration-options.md#rooms-that-steer-the-thermostat-issue-1353)). Each comfort demand sensor also says which heating system the zone has (the `heating_system` attribute: `forced_air`, `radiators` or `underfloor`), so one automation can drive dampers, smart radiator valves or floor-loop actuators. See [rooms-spec](docs/rooms-spec.md), [Balancing manual registers](docs/balancing-manual-registers.md) and [Smart radiator valves and floor-loop actuators](docs/room-radiator-valves.md).

The **Rooms** card on the dashboard's Analysis tab does this comparison for you. For each room it shows the last 24 hours as a strip (below, inside or above the room's own target), the room's 24-hour average, how far it drifts from its own target between heating and cooling runs, and the hours it steered the thermostat. The hint to open a register more or close it a bit (for radiator and underfloor zones, to turn the radiator or floor-loop valve up or down a little) comes from that between-runs gap over the last 7 days: a room that sits below its target while the system rests needs more heat, one that sits above needs less. The hint carries a warning when the change could overheat or overcool the room while the system runs (its offset from the main sensor while heating or cooling is already large the other way). The card lists the one or two changes to make first, says who steers the thermostat right now, and says when a room's gap grows on long runs (the room is likely far from the air handler, or very close to it) or stays the same (check the register). The same data is available to your own automations and cards through the `climate_advisor.get_rooms` service.

**Blower tests while you are away, balancing runs at home.** In a zone with rooms and a forced-air furnace or air handler, Climate Advisor learns whether running the blower on its own evens out the rooms. To learn faster it runs short **blower tests**: about 10 minutes after everyone leaves, with heating and cooling idle, the blower runs on its own for 15 minutes and then goes back to auto (at most one an hour and 6 a day). Tests never run in observe-only, while the fireplace burns or when a fan rule (Humid-Air Guard, Outdoor Air Not Suitable, HVAC Fan Restriction) would keep the blower off. The results show on the Rooms card. When it has learned that the blower helps, it may also run the blower on its own while you are home to even out the rooms: until they are within 1 °F, for at most 30 minutes, then not again for at least 30 minutes. The **Blower would help balance** entity shows when it would. Turn **Blower Balancing Runs** off to keep only the learning and the entity, or **Blower Balancing Learning** off to stop the tests and runs too, under Configure → Rooms → Room settings ([Room settings](docs/configuration-options.md#room-settings-issue-1587)).

### Two thermostats in one zone

Add an extra thermostat to a zone, for example a heat-pump split next to a boiler with radiators. The zone then gets a **Heat source** entity (Main, Second or Both) that you or your automations set, for example by electricity price, when you leave, or by outdoor temperature. Climate Advisor heats and cools with the thermostat you pick, sends each job to a thermostat that can do it, and turns the other one off unless you pick Both. Each thermostat learns how fast it heats and cools your house, so pre-heating and the turn-down before bedtime are timed for the one in use. If the thermostat in use stops responding, the other one takes over and you get a notification. The thermostat's fan runs on the forced-air one. See [Two thermostats in one zone](docs/configuration-options.md#two-thermostats-in-one-zone-the-heat-source-selector-issue-1546).

### Fireplace or wood stove

Choose a "fireplace on" signal in the zone's settings: the fireplace's smart switch, a helper you toggle, or a sensor you build, for example from a smart plug's power. While the fire burns and someone is home:

- Heating holds at your Away range so the fire does the warming.
- Cooling and Climate Advisor's fans wait until the fire is out. The whole-house fan stays off for the whole fire; whoever turns it on, Climate Advisor turns it off and tells you.
- With a temperature sensor in the fireplace room and forced-air heating, the furnace blower runs to spread the fire's heat. You get a notice when the fireplace room gets too warm.
- When everyone leaves, Climate Advisor turns the fireplace off (you can switch this off). A helper left on for 6 hours is turned off with a notice.

See [Fireplace or wood stove](docs/configuration-options.md#fireplace-or-wood-stove-issue-1545).

### Whole-house fans

A whole-house fan needs at least one door or window sensor; without one, setup warns you and the configuration is not supported. Climate Advisor never runs the fan with every door and window closed, and never runs the fan and the heating or AC at the same time. If the fan reports its on/off state through another entity, add it; otherwise Climate Advisor can't see whether the fan is running. The optional QuietCool RF remote support needs the [`gunkl/quietcool-house-fan`](https://github.com/gunkl/quietcool-house-fan) firmware; see [fan-remote-spec](docs/fan-remote-spec.md).

### Main sensor away from the thermostat

If the zone's main indoor sensor is not the thermostat's own (a separate sensor or an averaging helper), set **Main Sensor Location** to "Away from the thermostat". Climate Advisor then adjusts the thermostat through the day, for heating and cooling, until that sensor is in the comfort range. The Status page shows the adjustment. See [Main sensor location](docs/configuration-options.md#main-sensor-location-issue-1838).

### Bedroom sensor at night

If you set a **Sleep Indoor Temp Sensor**, Climate Advisor keeps the bedroom, not the hallway thermostat, on target while the sleep schedule is active. It raises the thermostat setpoint a little at a time (at most 4°F / 2°C past your sleep temperature) so the system runs for the bedroom, then steps back once the bedroom is on target. Cooling works the same way but has only been tested in simulation. The bedroom also appears in the Rooms list as a room that steers during sleep; changing it in either place changes both.

## Requirements

- Home Assistant 2026.3 or newer.
- A `climate` entity that supports heat and/or cool and a target temperature. See [Thermostat requirements](#thermostat-requirements) and [Supported devices](#supported-devices).
- A `weather` entity with a daily, twice-daily or hourly forecast (the National Weather Service gives twice-daily and hourly).
- Optional: door and window sensors, a whole-house fan (`fan` or `switch`), indoor and outdoor temperature sensors, occupancy helpers, and an AI Task provider for the AI Investigator.

## Installation

**Home Assistant 2026.11 and newer:** the Marketplace replaced HACS in 2026.11. Go to **Settings → Marketplace**, search for "Climate Advisor", open it and select **Install**. If Home Assistant needs a restart first, a repair under **Settings → System → Repairs** tells you and can restart it for you. If you installed with HACS, nothing changes: after you update to 2026.11 the Marketplace takes over and keeps updating it. Updates appear under **Settings → Updates**.

**Home Assistant 2026.3 to 2026.10:** install it from [HACS](https://hacs.xyz): search for "Climate Advisor", download it and restart Home Assistant.

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=gunkl&repository=ClimateAdvisor&category=integration)

**Manually:** copy `custom_components/climate_advisor` from the release you want (see the [Releases page](https://github.com/gunkl/ClimateAdvisor/releases)) into your `config/custom_components/` folder and restart Home Assistant.

When the install finishes, the setup page opens; if it doesn't, add Climate Advisor under **Settings → Devices & services → Add integration**.

### Removing Climate Advisor

1. Under **Settings → Devices & services → Climate Advisor**, delete each zone (**⋮ → Delete**). This also deletes the zone's files in your `config` folder and its Repairs cards. The thermostat keeps its last setpoint and mode.
2. Uninstall it where you installed it (the Marketplace or HACS), or delete `config/custom_components/climate_advisor` if you copied it by hand.
3. Restart Home Assistant.

If you turned off your thermostat's own schedule for Climate Advisor, turn it back on.

## Setup

The setup wizard asks for:

1. The weather entity, the thermostat (`climate` entity), what heats your home (forced air, radiators or underfloor) and a notification service for the briefing.
2. °F or °C.
3. Your comfort, away and sleep temperatures for heating and cooling. If a combination would make heating and cooling fight, a warning appears; press Submit again to keep it anyway.
4. Where indoor and outdoor temperatures come from: the weather service (outdoor only), a sensor, an input number, or the thermostat (indoor only).
5. Door and window sensors, and your fan, if any.
6. Optional home/away, vacation and guest toggles.
7. The zone name, wake time, bedtime and briefing time.

Everything can be changed later under **Configure**, which also has rooms, time-of-use schedules, notifications, learning options, day-type thresholds, AI settings and GitHub Integration. Every option is described in [Configuration options](docs/configuration-options.md).

### Thermostat requirements

The thermostat must keep the setpoints Climate Advisor sends:

- Turn off its built-in schedules and "smart" home/away features (on an Ecobee, also Smart Recovery).
- Set holds to last until changed (on an Ecobee: Hold Action → Until I change it).

### Supported devices

Any `climate` entity that supports heat and/or cool and setting a target temperature should work, as should any `weather` entity with a forecast and any `fan` or `switch` for a whole-house fan. Only Ecobee thermostats (through Home Assistant's Ecobee integration) have been tested. If you use something else, please open an issue saying whether it worked.

### AI Investigator

The optional AI Investigator reads what Climate Advisor did and why, and writes a report in your Home Assistant language. It uses an AI provider you have set up in Home Assistant; Climate Advisor stores no AI key of its own.

1. Add your AI provider under **Settings → Devices & services** (for example OpenAI, Google Generative AI, Anthropic, Ollama or OpenRouter) and give it an **AI Task** entity.
2. In that AI Task's options, set max tokens to at least 8192 and reasoning to medium where those settings exist. For Ollama, set the context window (`num_ctx`) to 32768. Lower limits can cut reports short; Climate Advisor warns you when it can see this.
3. Under **Configure → AI settings**, pick the AI Task entity, or leave it empty to use Home Assistant's preferred one (**Settings → System → AI**). AI settings apply to every zone.

If you used Climate Advisor's old built-in Claude (an Anthropic API key entered in Climate Advisor), see [Moving from built-in Claude](docs/builtin-claude-removed.md). More detail: [ai-integration](docs/ai-integration.md).

### Ask Home Assistant's assistant

Home Assistant's own assistant can help with Climate Advisor, using the AI conversation agent you already have. In that agent's options, under **Control Home Assistant**:

- tick **Device control** to ask what a zone is doing and why ("why is the heating off?"). It covers the zones whose thermostat you expose to the assistant. Works on Home Assistant 2026.10 and later.
- tick **Home Assistant** (administrators, on Home Assistant versions that offer it) to also ask whether Climate Advisor is set up right and what a setting does. The assistant lists missing or unavailable entities, a weather service without a forecast, settings that contradict each other and open Repairs notices, each with what to do.

The assistant only reads. You change settings yourself, in Climate Advisor's settings or from the Repairs notice. It sees setting values, entity names, room names, temperatures and what the zone is doing; never your GitHub token or other keys, your exact location or any log.

### Privacy

Climate Advisor runs inside Home Assistant and gets weather from the weather entity you choose. It sends data outside your network only in these cases:

- AI reports, if you turn AI on: your house data goes to the AI provider behind the AI Task entity. With a local model such as Ollama it stays at home. While building a report it also reads the public list of Climate Advisor issues from GitHub; nothing about your house is sent there.
- Submitting a report as a GitHub issue, only when you press the button and have set a GitHub token under **Configure → GitHub Integration**.
- Questions you ask Home Assistant's assistant about Climate Advisor go to that assistant's AI provider, with the data listed in [Ask Home Assistant's assistant](#ask-home-assistants-assistant).

### Multiple zones

Each zone has its own settings, learning and dashboard data, and one thermostat or two. Run **Add integration → Climate Advisor** again for each zone. With more than one zone, the dashboard shows a zone selector. Only the AI settings are shared. See [multi-zone-spec](docs/multi-zone-spec.md).

### How data updates

- Every 30 minutes each zone fetches the forecast, reclassifies the day and refreshes its plan and sensors.
- Right away when one of the entities you picked changes: the thermostats, a door or window, a room sensor, occupancy, the fan, the fireplace signal or the outdoor air signal.
- At your briefing time, when the daily briefing is sent.

If an update fails, the zone's sensors show as unavailable until the next good update. After a restart a zone does not wait for a slow (for example, cloud) thermostat; it starts on fallbacks and catches up when the thermostat appears.

### Known limitations

Up to two thermostats per zone. Registers, dampers and radiator valves are never controlled. Heat-only, cool-only and non-Ecobee systems are less tested.

## Entities

Each zone creates 21 sensors, 1 binary sensor, 2 switches, 2 time entities and 8 number entities on a device named after the zone, plus two sensors per room you add. A zone with a room set to steer (other than the bedroom sensor) adds 2 sensors and 3 binary sensors, and a zone with two thermostats adds the Heat source entity. Entity IDs come from the zone name, for example `sensor.living_room_day_type`. Some sensors are diagnostic and are left out of auto-generated dashboards, and Trend and the room comfort delta sensors are disabled by default.

| Entity | What it shows |
|---|---|
| Day Type, Trend | Today's day type and the trend into tomorrow |
| Daily Briefing | Today's briefing; the full text is in the attributes |
| Your Next Action | What you can do next, such as opening or closing windows |
| Windows recommended (binary sensor) | `on` while the plan says the windows should be open. Attributes: `next_open`, `next_close`, `reason`, `planned_today`. It follows the plan, not your door and window sensors |
| Next Automation Action, Next Automation Time | What Climate Advisor does next, and when (a timestamp) |
| Status | What Climate Advisor is doing now, such as active, ventilating, paused for an open window, or a grace period after your change |
| Target Temperature | The temperature the house is aiming for now (the thermostat's own setpoint) |
| Heat Threshold, Cool Threshold | The range Climate Advisor holds right now: it heats below one and cools above the other. The `context` attribute says which range (comfort, sleep, away, ...) is in force |
| Comfort Score | How much of the time the house stayed in range |
| Occupancy Mode | Home, away, vacation or guest |
| Last Action Time, Last Action Reason | The last thermostat change and why |
| Fan Status | Fan state |
| Contact Sensors | Door and window summary, with per-sensor detail |
| Indoor Temperature, Outdoor Temperature, Forecast High, Forecast Low | Current readings and today's forecast |
| AI Status | AI state and request counts |
| `<Room> comfort demand`, `<Room> comfort delta` | Per room: needs heat, needs cooling or satisfied, and how far outside the comfort range it is |
| Automation (switch) | Off means observe-only: no commands are sent, and no notifications except fireplace and safety notices |
| Wake-up time, Bedtime (time) | The zone's wake-up time and bedtime, the same values as in Settings. Automations, dashboards and voice assistants can set them. See [Wake-up time and Bedtime as entities](docs/configuration-options.md#wake-up-time-and-bedtime-as-entities-issue-890) |
| Comfortable, Away, Sleep and Vacation heating and cooling temperatures (number) | The zone's eight setpoint temperatures, the same values as in Configure. Automations, dashboards and voice assistants can set them; a change applies at once. See [temperatures as entities](docs/configuration-options.md#comfort-away-sleep-and-vacation-temperatures-as-entities-issue-1915) |
| Heat source (select) | Zones with two thermostats: Main, Second or Both |
| Heating group demand, Cooling group demand, Room steering active (binary sensors); Steering priority, Normal comfort target (sensors) | Zones with rooms that steer: signals a damper or vent automation can follow. See [Rooms that steer the thermostat](docs/configuration-options.md#rooms-that-steer-the-thermostat-issue-1353) |
| Thermal learning (switch) | Off pauses all thermal learning for the zone (control is unchanged); after you turn it back on, learning waits one more hour. See [Configuration Options](docs/configuration-options.md) |

## Services

Every service takes a **Zone** (`entry_id`), picked from a list in the action editor.

| Service | Purpose |
|---|---|
| `climate_advisor.respond_to_suggestion` | Accept or dismiss a learning suggestion |
| `climate_advisor.force_reclassify` | Fetch the forecast again and reclassify today |
| `climate_advisor.resend_briefing` | Rebuild and resend today's briefing |
| `climate_advisor.dump_diagnostics` | Write a diagnostic snapshot to the Home Assistant log |
| `climate_advisor.reset_learning_data` | Reset learned data (all, thermal model, weather bias or suggestions). This cannot be undone |
| `climate_advisor.get_rooms` | Return the zone's Rooms data (each room's 24-hour strip, between-runs gap, advice and who steers now) as a response, for scripts and cards. Read-only |

## Examples

Climate Advisor needs no automations to run the house. These use its sensors in your own automations, for a zone named "Living Room"; check your entity IDs on the zone's device page.

Send Your Next Action to your phone when it changes:

```yaml
automation:
  - alias: "Climate Advisor: tell me what to do"
    triggers:
      - trigger: state
        entity_id: sensor.living_room_your_next_action
    conditions:
      - condition: template
        value_template: "{{ trigger.to_state.state not in ['unknown', 'unavailable', ''] }}"
    actions:
      - action: notify.mobile_app_my_phone
        data:
          title: "Climate Advisor"
          message: "{{ trigger.to_state.state }}"
```

Announce when to open the windows (works in any language, since it uses the binary sensor's state):

```yaml
automation:
  - alias: "Climate Advisor: open the windows"
    triggers:
      - trigger: state
        entity_id: binary_sensor.living_room_windows_recommended
        from: "off"
        to: "on"
    actions:
      - action: tts.speak
        target:
          entity_id: tts.home_assistant_cloud
        data:
          media_player_entity_id: media_player.kitchen
          message: "Good time to open the windows."
```

Remind yourself to open a register when a room has needed heat for half an hour (find your room's sensor under Settings → Entities, search "comfort demand"):

```yaml
automation:
  - alias: "Climate Advisor: Office is cold"
    triggers:
      - trigger: state
        entity_id: sensor.living_room_office_comfort_demand
        to: "heat_needed"
        for: "00:30:00"
    actions:
      - action: notify.mobile_app_my_phone
        data:
          title: "Climate Advisor"
          message: "The office has been below the comfort range for 30 minutes. Open its register a bit."
```

Radiators or underfloor heating: let a smart radiator valve (TRV) follow the comfort range in force, instead of a fixed schedule. The zone's Heat Threshold sensor is the bottom edge of that range; the `heating_system` attribute makes the automation do nothing in a zone that is not a radiator or underfloor zone (while the room sensor is unavailable its attributes are gone, so the valve stops following the range; in an all-radiator home you can drop that check). Some TRVs only take 0.5° steps; round to the half if yours does. For plain valve switches and floor-loop actuators see [Smart radiator valves and floor-loop actuators](docs/room-radiator-valves.md):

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
        value_template: >-
          {{ is_number(states('sensor.living_room_heat_threshold'))
             and state_attr('sensor.living_room_office_comfort_demand', 'heating_system') in ['radiators', 'underfloor'] }}
    actions:
      - action: climate.set_temperature
        target:
          entity_id: climate.office_trv
        data:
          temperature: "{{ states('sensor.living_room_heat_threshold') | float | round(1) }}"
```

Two thermostats: use the heat-pump split while electricity is cheap and the boiler otherwise (replace the price sensor and its limit with your own):

```yaml
automation:
  - alias: "Climate Advisor: heat source by electricity price"
    triggers:
      - trigger: numeric_state
        entity_id: sensor.electricity_price
        below: 0.20
        id: cheap
      - trigger: numeric_state
        entity_id: sensor.electricity_price
        above: 0.20
        id: expensive
    actions:
      - action: select.select_option
        target:
          entity_id: select.living_room_heat_source
        data:
          option: "{{ 'second' if trigger.id == 'cheap' else 'main' }}"
```

Fetch the forecast again when the weather service comes back after an outage. To find a zone's `entry_id`, pick the zone in the action editor and switch to YAML mode:

```yaml
automation:
  - alias: "Climate Advisor: reclassify after a weather outage"
    triggers:
      - trigger: state
        entity_id: weather.home
        from: "unavailable"
    actions:
      - action: climate_advisor.force_reclassify
        data:
          entry_id: "01JABCDEFGHJKMNPQRSTVWXYZ"
```

## Dashboard

The **Climate Advisor** panel in the sidebar has four tabs:

- Status: what Climate Advisor will do next and what you can do, current readings, the temperature chart, the Next 24 hours plan, tonight's bedroom advice and the briefing.
- Analysis: comfort and runtime numbers, what it has learned about your house, suggestions, AI reports and prediction accuracy.
- Debug: internal values and an event log, plus diagnostics and log downloads.
- Settings: a read-only view of the configuration. Changes are made under **Configure**.

The panel is backed by a [REST API](docs/rest-api.md).

### Rooms card for any dashboard

The Rooms section of the Analysis tab is also a card you can put on any Home Assistant dashboard. Climate Advisor loads it for you: there is nothing to download and no resource to add. Edit a dashboard, choose **Add card**, pick **Climate Advisor rooms** and choose the zone. In YAML:

```yaml
type: custom:climate-advisor-rooms-card
entry_id: 01JABCDEFGHJKMNPQRSTVWXYZ  # the zone; the card editor fills this in
```

The card follows your dashboard's theme (light or dark) and your Home Assistant language, and refreshes every 5 minutes and when a room's reading changes (at most once a minute). If the zone is deleted, or Climate Advisor isn't running, the card says so. After updating Climate Advisor, reload the dashboard page so the browser picks up the new card.

## Troubleshooting

Start with the zone's **Status** and **Last Action Reason** sensors, or the dashboard's Status tab. They usually explain what is going on: a grace period after your own change, an open window, observe-only mode or an away mode.

**The thermostat ignores Climate Advisor or goes back to its own setpoint.** Check that the thermostat's schedules and smart features are off and holds last until changed ([Thermostat requirements](#thermostat-requirements)). If Status shows a grace period, someone or something changed the thermostat and Climate Advisor is waiting before it resumes. If Status shows paused for a door or window, one has been open too long.

**Nothing is being changed.** The zone's **Automation** switch is off (observe-only). Turn it on.

**No notifications arrive, not even the daily briefing.** Check the zone's **Automation** switch first. While it is off, Climate Advisor sends no notifications except the fireplace and safety notices. The briefing is still written and shown on the dashboard, but not pushed or emailed. If Automation is on, check the zone's notification switches under **Configure → Notifications**, and that the Notification Service is right. On a home with several zones, only the first zone sends the daily briefing.

**A "Weather entity not found" card in Settings → System → Repairs.** The weather entity you chose is gone. With exactly one weather entity left, Climate Advisor switches to it by itself; otherwise click **Fix** and choose one.

**A "Reload to apply config changes required" card.** Click **Fix**, or reload the zone (**Settings → Devices & services → Climate Advisor → ⋮ → Reload**).

**The zone's sensors show "unavailable".** The last update failed; it retries every 30 minutes. Check that the thermostat and weather entities are available, look for Climate Advisor errors in **Settings → System → Logs**, and reload the zone.

**An AI report is cut short or fails.** Raise the limits in your AI Task options (see [AI Investigator](#ai-investigator)). AI Status **Paused after repeated errors** means several requests in a row failed; it tries again after a few minutes. Check the AI provider's integration for an expired key or an outage. A **Built-in Claude was removed** card means you need to choose an AI Task entity in AI settings (or turn AI off).

**An "Ambiguous zone selection" card** (two or more zones). Something asked Climate Advisor for data without saying which zone. The card says what the request was and how to fix it.

### Reporting a problem

1. Download diagnostics for the zone (**Settings → Devices & services → Climate Advisor → ⋮ → Download diagnostics**, or from the dashboard's Debug tab). Keys, tokens, the notification service and the thermostat's serial number, MAC address and location are removed.
2. For a problem that builds up over hours, also use **Download logs** in the Debug tab. For more detail, turn on **Enable debug logging** on the integration page, reproduce the problem, then turn it off.
3. [Open an issue](https://github.com/gunkl/ClimateAdvisor/issues/new/choose) with what you expected, what happened and when, and attach the files.

The [debugging guide](docs/09-DEBUGGING-GUIDE.md) goes further, for advanced users and developers.

## Documentation

| Topic | Doc |
|---|---|
| Every option | [configuration-options](docs/configuration-options.md) |
| Prediction engines | [prediction-engines-spec](docs/prediction-engines-spec.md), [predictor-v4-spec](docs/predictor-v4-spec.md) |
| Rooms, manual registers and radiator valves | [rooms-spec](docs/rooms-spec.md), [balancing-manual-registers](docs/balancing-manual-registers.md), [room-radiator-valves](docs/room-radiator-valves.md) |
| AI features | [ai-integration](docs/ai-integration.md) |
| Using Climate Advisor in your own automations | [03-HA-AUTOMATION-UI-GUIDE](docs/03-HA-AUTOMATION-UI-GUIDE.md) |
| How decisions are made | [01-STRATEGY-AND-DESIGN](docs/01-STRATEGY-AND-DESIGN.md), [08-COMPUTATION-REFERENCE](docs/08-COMPUTATION-REFERENCE.md) |
| Debugging | [09-DEBUGGING-GUIDE](docs/09-DEBUGGING-GUIDE.md) |
| Index of all docs and specs | [00-PROJECT-INSTRUCTIONS](docs/00-PROJECT-INSTRUCTIONS.md) |
| Release notes | [v1.0.19](https://github.com/gunkl/ClimateAdvisor/releases/tag/v1.0.19), [v1.0.9](https://github.com/gunkl/ClimateAdvisor/releases/tag/v1.0.9) |
| Release history | [CHANGELOG](CHANGELOG.md) |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md). The roadmap is tracked in [issue #11](https://github.com/gunkl/ClimateAdvisor/issues/11).

## License

MIT. See [LICENSE](LICENSE).
