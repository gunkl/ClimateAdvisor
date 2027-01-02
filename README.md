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
[![Nightly generated days](https://img.shields.io/github/actions/workflow/status/gunkl/ClimateAdvisor/nightly.yml?branch=main&label=nightly&style=flat-square)](https://github.com/gunkl/ClimateAdvisor/actions/workflows/nightly.yml)

*Screenshots show a simulated example house.*

| Temperature forecast | Status |
|---|---|
| ![3-day temperature chart: the indoor reading, the prediction for the next 24 hours, the comfort band and target, outdoor temperature, and strips for heating and open windows](docs/screenshots/forecast_3d.png) | ![Status tab: what to do now, Climate Advisor's next step, then five cards in one row (the thermostat, which rooms steer it with the bedroom reading, outdoor and today, doors and windows, occupancy and comfort score) and the temperature chart](docs/screenshots/status.png) |

| 24-hour view | Analysis |
|---|---|
| ![24-hour temperature chart with the comfort band, the target, the indoor reading and the prediction](docs/screenshots/forecast_24h.png) | ![Analysis tab: comfort score, window advice followed, HVAC runtime, a day-by-day table, what each feature did in the last 7 days and what Climate Advisor has learned about the house](docs/screenshots/ai.png) |

**Rooms**

![Rooms: a 24-hour strip per room showing when it was below, in or above its own target, heating runs and which rooms steered the thermostat; how far each room sits from its target between heating runs; and which register to adjust first](docs/screenshots/rooms.png)

**Your week**

![Your week on the Status tab: a calendar of the next seven days with each night, weekend mornings, movie nights and a home office day, and the open block's times and temperatures](docs/screenshots/schedule.png)

## Ask Home Assistant's assistant

Ask about your heating and cooling in plain words, by voice or chat. Home Assistant's own assistant answers from what Climate Advisor knows about your house: today's plan, what it is doing and why, how long the heating ran today, when the next high-cost hours are, which registers to adjust, how to set up each feature, what you haven't set up yet and what to fix. For a ventilator, smart vents, changing electricity prices or your heating cost, it also gives you a ready-made example with your zone's entity names filled in.

![Home Assistant's assistant answering six questions about a simulated house: what Climate Advisor does, today's plan for the Main floor zone, how to set up a fireplace, what is not configured yet, what room steering reports with which registers to adjust, and how to set up time-of-use electricity rates](docs/screenshots/assistant.gif)

It works with the AI conversation agent you already have; see [Assistant options](#assistant-options).

## What it does

- Each morning it classifies the day from the forecast (hot, warm, mild, cool or cold) and sends a short briefing: what it will do, and what you can do, such as opening the windows in the morning.
- It keeps the house inside your comfort range by setting one heat or cool setpoint at the edge of the range, and changes it at wake-up, bedtime and when you leave or come home. You choose [how long it waits](docs/configuration-options.md#occupancy) after everyone leaves, so a short errand changes nothing.
- Your week, your temperatures: a warmer morning, a day working from home, later nights at the weekend. It follows your Home Assistant schedules, can start early so the house is ready on time, and shows the week ahead as a calendar, on the Status tab or any dashboard. See [Comfort periods](docs/configuration-options.md#comfort-periods).
- If you change the thermostat yourself, it leaves your change alone for a while before going back to its plan.
- When a door or window has been open past its delay, it pauses heating and cooling (unless you turned them on yourself) and resumes when it closes. A sensor that stops reporting keeps the pause.
- When the outside air can do the job, it runs a whole-house fan or the thermostat's fan instead of the AC. Any fan can be the whole-house fan, through your own automation.
- Give it an on/off entity that is on while the outdoor air is poor (air quality, pollen, smoke) and it keeps the windows shut and its fan off for outdoor air while it is on. See [Outdoor air not suitable](docs/configuration-options.md#outdoor-air-not-suitable-issue-1867).
- It learns how fast your house heats, cools and loses heat, predicts the indoor temperature, and uses that to time pre-heating, pre-cooling and setbacks. After about two weeks it offers suggestions on the Analysis tab.
- Save more while you're out or power is expensive: turn heating or cooling down or off, and it steps in at the lowest and highest temperatures you call safe. Set it for [away and vacation](docs/configuration-options.md#off-while-nobody-is-home-held-at-the-safe-temperatures-issue-1985) and for each [high-cost period](docs/configuration-options.md#tou-scheduler). While you're out, a thermostat can also be really off, so a heat pump or AC doesn't keep starting and stopping; it restarts only when the house gets too cold or too hot, and the chart shows at which temperatures. That choice needs Home Assistant running to protect your home, and a warning triangle on the Status tab reminds you.
- Follow your real electricity prices: high-cost hours can come from Nord Pool, Tibber, EMHASS, your PG&E plan or a calendar instead of fixed times, and the house is warmed or cooled ahead of each one. See [High-cost hours from Home Assistant](docs/configuration-options.md#high-cost-hours-from-home-assistant-issue-891).
- Come home to comfort: say when you expect to be back, and it warms or cools the empty house ahead of time. See [Arrival window](docs/configuration-options.md#arrival-window).
- With radiators or underfloor heating it learns how far and how long each room keeps warming after the heat stops, and starts the bedtime turn-down early so the room lands on target. An early test option, off by default, also stops the heating sooner so the stored heat doesn't carry the room past your temperature; the Status tab says when it's acting. See [Radiant overshoot control](docs/configuration-options.md#learning--behavior).
- It works with a fireplace or wood stove: while the fire burns it keeps cooling and its own fans off, spreads the fire's heat with the furnace blower, and can hold heating at your Away temperature so the fire does the warming.
- It balances your rooms: each room gets its own target, the rooms that matter steer the thermostat, and it tells you which register to open or close. On forced-air systems it learns when running the blower alone evens the house out, and does it for you.
- It works with a ventilator (ERV or HRV): it learns what the ventilator does to the house and tells you when bringing outdoor air in would save energy.
- It suits homes heated by a single room heater, such as a gas wall heater or a pellet stove. For a heat pump, boiler or valve that turns up and down, it tells your automation how much heat the house needs right now. See [Heating demand](docs/configuration-options.md#heating-demand-issue-1987).
- A zone can have two thermostats, for example a boiler and a heat-pump split. You choose which one runs, or both.
- Rooms with their own heating or cooling, such as a bedroom mini-split, work with the rest of the house: link up to five to a main zone and choose who goes first, or what heats the whole house. See [Linked zones](docs/configuration-options.md#linked-zones).
- It warns you when the thermostat, weather source or a sensor stops responding.
- You can ask Home Assistant's assistant about it, by voice or chat: what it is doing and why, whether it is learning your house, whether it is set up right, and what a setting does. See [Ask Home Assistant's assistant](#ask-home-assistants-assistant).
- Turn its Automation switch off and it keeps planning and reporting without sending any commands (observe-only). It also stops sending notifications, apart from fireplace and safety notices.

Optional: away, vacation and guest modes, a bedroom sensor for the night, a main sensor away from the thermostat, time-of-use pre-conditioning, a daily energy cost estimate, today's heating, cooling and fan runtime for your own [cost figures](docs/configuration-options.md#runtime-today-and-your-own-cost-figures-issue-2066), temperatures and schedules your automations can set, and an AI Investigator that writes reports through the AI provider you already use in Home Assistant.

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
- Radiator / underfloor model, offered when the zone's heating system (under **Configure → Core Settings**) is set to radiators, underfloor heating or a single room heater.
- v3, the older engine.

You can also pick a second engine as a comparison line on the chart; it never controls anything. Until the chosen engine has learned enough about your house, Climate Advisor uses its default plan and says so on the chart. See [prediction-engines-spec](docs/prediction-engines-spec.md).

### Rooms

Add a temperature sensor for each room (up to 10 per zone) under **Configure → Rooms**.

- **Every room, its own target.** Keep the bedroom 2 °F cooler or the office a little warmer. Empty rooms are left alone unless they drift too far.
- **The right rooms run the house.** Rooms can steer the thermostat always, on a schedule, at night or while they're in use; priorities settle disagreements. A room with a fireplace steps aside while the fire burns.
- **Know which register to touch.** The Rooms card shows when each room was too cold or too warm over the last day and week, which rooms steered, and the one or two registers to adjust first, with a warning if a change would overshoot while the heat runs.
- **The blower evens things out.** On forced-air systems Climate Advisor learns, mostly while you're away, whether running the blower alone brings the rooms together, then does it when they drift apart.
- **Build on it.** Per-room demand sensors, steering signals and a *Blower would help balance* entity let your own automations drive dampers, smart radiator valves or floor-loop actuators. Climate Advisor never moves a register itself.

See [Room settings](docs/configuration-options.md#room-settings-issue-1587), [Balancing manual registers](docs/balancing-manual-registers.md) and [Smart radiator valves and floor-loop actuators](docs/room-radiator-valves.md).

### Ventilators (ERV/HRV)

Point Climate Advisor at your ventilator's on/off and fresh-air (bypass) entities. Ventilation hours no longer look like a leaky house, the forecast includes the ventilator, and the *Outdoor-air ventilation recommended* entity tells your automation when fresh air would save heating or cooling. Climate Advisor never switches the ventilator itself. See [Mechanical ventilation](docs/configuration-options.md#mechanical-ventilation-ervhrv-issue-1914).

### Two thermostats in one zone

Add an extra thermostat to a zone, for example a heat-pump split next to a boiler with radiators. The zone then gets a **Heat source** entity (Main, Second or Both) that you or your automations set, for example by electricity price, when you leave, or by outdoor temperature. Climate Advisor heats and cools with the thermostat you pick, sends each job to a thermostat that can do it, and turns the other one off unless you pick Both. Each thermostat learns how fast it heats and cools your house, so pre-heating and the turn-down before bedtime are timed for the one in use. If the thermostat in use stops responding for longer than the backup takeover delay (2 minutes unless you change it), the other one takes over and you get a notification; a shorter drop changes nothing. You can also have the backup take over only when the room gets too cold or hot, or never short of your safe temperatures. Once the first one is back and steady, it gets its job back. The thermostat's fan runs on the forced-air one. See [Two thermostats in one zone](docs/configuration-options.md#two-thermostats-in-one-zone-the-heat-source-selector-issue-1546).

### Fireplace or wood stove

Choose a "fireplace on" signal in the zone's settings: the fireplace's smart switch, a helper you toggle, or a sensor you build, for example from a smart plug's power. While the fire burns and someone is home:

- Heating follows your comfort range, so rooms the fire doesn't reach stay warm. If the fire heats most of the house, turn on **Fire Holds Heating at Away** and the fire does the warming.
- Cooling and Climate Advisor's fans wait until the fire is out. The whole-house fan stays off for the whole fire; whoever turns it on, Climate Advisor turns it off and tells you.
- With a temperature sensor in the fireplace room and forced-air heating, the furnace blower runs to spread the fire's heat. You get one notice per fire when the fireplace room gets too warm, and another only if it keeps getting hotter; the Fireplace Heat Alerts switches under **Configure → Notifications** turn these off.
- When everyone leaves, Climate Advisor turns the fireplace off (you can switch this off). A helper left on for 6 hours is turned off with a notice.

See [Fireplace or wood stove](docs/configuration-options.md#fireplace-or-wood-stove-issue-1545).

### Whole-house fans

A whole-house fan needs at least one door or window sensor; without one, setup warns you and the configuration is not supported. Climate Advisor never runs the fan with every door and window closed, and never runs the fan and the heating or AC at the same time. If the fan reports its on/off state through another entity, add it; otherwise Climate Advisor can't see whether the fan is running.

**Any fan.** Choose an on/off helper as the fan: Climate Advisor turns the helper on and off, and your automation runs the fan. The *Whole-house fan recommended* entity is on when Climate Advisor would run the fan now and says why when it wouldn't, even with Automation off. Ask Home Assistant's assistant "Should I run the whole-house fan?" and it answers from the same decision. See [Whole-house fan recommended](docs/configuration-options.md#whole-house-fan-recommended-issue-1940).

The optional QuietCool RF remote support needs the [`gunkl/quietcool-house-fan`](https://github.com/gunkl/quietcool-house-fan) firmware; see [fan-remote-spec](docs/fan-remote-spec.md).

### Main sensor away from the thermostat

If the zone's main indoor sensor is not the thermostat's own (a separate sensor or an averaging helper), set **Main Sensor Location** to "Away from the thermostat". Climate Advisor then adjusts the thermostat through the day, for heating and cooling, until that sensor is in the comfort range. The Status page shows the adjustment. See [Main sensor location](docs/configuration-options.md#main-sensor-location-issue-1838).

### Bedroom sensor at night

If you set a **Sleep Indoor Temp Sensor**, Climate Advisor keeps the bedroom, not the hallway thermostat, on target while the sleep schedule is active. It raises the thermostat setpoint a little at a time (at most 4°F / 2°C past your sleep temperature) so the system runs for the bedroom, then steps back once the bedroom is on target. Cooling works the same way but has only been tested in simulation. The bedroom also appears in the Rooms list as a room that steers during sleep; changing it in either place changes both.

## Requirements

- Home Assistant 2026.3 or newer.
- A `climate` entity that supports heat and/or cool and a target temperature. See [Thermostat requirements](#thermostat-requirements) and [Supported devices](#supported-devices).
- A `weather` entity with a daily, twice-daily or hourly forecast (the National Weather Service gives twice-daily and hourly).
- Optional: door and window sensors, a whole-house fan (`fan`, `switch`, or an `input_boolean` helper that your own automation follows), indoor and outdoor temperature sensors, occupancy helpers, and an AI Task provider for the AI Investigator.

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

1. The weather entity, the thermostat (`climate` entity), what heats your home (forced air, radiators, underfloor or a single room heater) and a notification service for the briefing.
2. °F or °C.
3. Your comfort, away and sleep temperatures for heating and cooling. If a combination would make heating and cooling fight, a warning appears; press Submit again to keep it anyway.
4. Where indoor and outdoor temperatures come from: the weather service (outdoor only), a sensor, an input number, or the thermostat (indoor only).
5. Door and window sensors, and your fan, if any.
6. If you already have a zone: whether this one is a room linked to it.
7. Optional home/away, vacation and guest toggles.
8. The zone name, wake time, bedtime and briefing time.

Everything can be changed later under **Configure**, which also has rooms, time-of-use schedules, comfort periods, linked zones, notifications, learning options, day-type thresholds, AI settings and GitHub Integration. Every option is described in [Configuration options](docs/configuration-options.md).

### Thermostat requirements

The thermostat must keep the setpoints Climate Advisor sends:

- Turn off its built-in schedules and "smart" home/away features (on an Ecobee, also Smart Recovery).
- Set holds to last until changed (on an Ecobee: Hold Action → Until I change it).

### Supported devices

Any `climate` entity that supports heat and/or cool and setting a target temperature should work, as should any `weather` entity with a forecast and any `fan`, `switch` or `input_boolean` helper for a whole-house fan. Only Ecobee thermostats (through Home Assistant's Ecobee integration) have been tested. If you use something else, please open an issue saying whether it worked.

Some heat pumps never say when they are heating, so Climate Advisor can't learn from them. If yours has a compressor frequency sensor, a ready-made example adds what is missing (Home Assistant 2026.10 or newer). See [Thermostat that does not report heating](docs/configuration-options.md#thermostat-that-does-not-report-heating).

### AI Investigator

The optional AI Investigator reads what Climate Advisor did and why, and writes a report in your Home Assistant language. It uses an AI provider you have set up in Home Assistant; Climate Advisor stores no AI key of its own.

1. Add your AI provider under **Settings → Devices & services** (for example OpenAI, Google Generative AI, Anthropic, Ollama or OpenRouter) and give it an **AI Task** entity.
2. In that AI Task's options, set max tokens to at least 8192 and reasoning to medium where those settings exist. For Ollama, set the context window (`num_ctx`) to 32768. Lower limits can cut reports short; Climate Advisor warns you when it can see this.
3. Under **Configure → AI settings**, pick the AI Task entity, or leave it empty to use Home Assistant's preferred one (**Settings → System → AI**). AI settings apply to every zone.

If you used Climate Advisor's old built-in Claude (an Anthropic API key entered in Climate Advisor), see [Moving from built-in Claude](docs/builtin-claude-removed.md). More detail: [ai-integration](docs/ai-integration.md).

### Assistant options

To use [Home Assistant's assistant](#ask-home-assistants-assistant) with Climate Advisor, in your AI conversation agent's options, under **Control Home Assistant**:

- tick **Device control** to ask what a zone is doing and why ("why is the heating off?"). It covers the zones whose thermostat you expose to the assistant. Works on Home Assistant 2026.10 and later.
- tick **Home Assistant** (administrators, on Home Assistant versions that offer it) to also ask what Climate Advisor does, whether it is set up right, what is not configured yet, and what a setting does. The assistant lists missing or unavailable entities, a weather service without a forecast, settings that contradict each other, radiator and underfloor settings on a zone heated another way, and open Repairs notices, each with what to do.

The assistant only reads. You change settings yourself, in Climate Advisor's settings or from the Repairs notice. It sees setting values, entity names, room names, temperatures and what the zone is doing, including how long heating, cooling and the fan ran today, whether it is on its night temperatures, when your next high-cost hours start and end, whether somebody is home, when the wait after everyone leaves ends and when you're expected back; never your GitHub token or other keys, your exact location or any log.

### Privacy

Climate Advisor runs inside Home Assistant and gets weather from the weather entity you choose. It sends data outside your network only in these cases:

- AI reports, if you turn AI on: your house data goes to the AI provider behind the AI Task entity. With a local model such as Ollama it stays at home. While building a report it also reads the public list of Climate Advisor issues from GitHub; nothing about your house is sent there.
- Submitting a report as a GitHub issue, only when you press the button and have set a GitHub token under **Configure → GitHub Integration**.
- Questions you ask Home Assistant's assistant about Climate Advisor go to that assistant's AI provider, with the data listed in [Assistant options](#assistant-options).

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

Each zone creates 25 sensors (24 in a zone that only cools), 1 binary sensor, 2 switches, 2 time entities and 8 number entities on a device named after the zone, plus two sensors per room you add. A zone with a room set to steer (other than the bedroom sensor) adds 2 sensors and 3 binary sensors, a zone with two thermostats adds the Heat source entity, linked zones add their order and House heating selectors, and the blower, ventilator and whole-house fan recommendations below each add a binary sensor where they apply. Entity IDs come from the zone name, for example `sensor.living_room_day_type`. Some sensors are diagnostic and are left out of auto-generated dashboards, and Trend and the room comfort delta sensors are disabled by default.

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
| Heating demand | 0 to 100 %: how much of its full output the heating should give now, for a heat pump, boiler or valve that turns up and down. Your automation follows it; it learns by itself and is empty until it is accurate. See [Heating demand](docs/configuration-options.md#heating-demand-issue-1987). Not for cool-only zones |
| Heating runtime today, Cooling runtime today, Fan runtime today | Hours the equipment ran today, from zero every night. For your own cost figures (electricity, gas or a changing price), see [Runtime today and your own cost figures](docs/configuration-options.md#runtime-today-and-your-own-cost-figures-issue-2066) |
| Comfort Score | How much of the time the house stayed in range |
| Occupancy Mode | Home, away, vacation or guest |
| Last Action Time, Last Action Reason | The last thermostat change and why |
| Fan Status | Fan state |
| Contact Sensors | Door and window summary, with per-sensor detail |
| Indoor Temperature, Outdoor Temperature, Forecast High, Forecast Low | Current readings and today's forecast |
| AI Status | AI state and request counts |
| `<Room> comfort demand`, `<Room> comfort delta` | Per room: needs heat, needs cooling or satisfied, and how far outside the comfort range it is |
| Automation (switch) | Off means observe-only: no commands are sent, and no notifications except fireplace and safety notices |
| Wake-up time, Bedtime (time) | The zone's wake-up time and bedtime, the same values as in Settings. Automations, dashboards and voice assistants can set them. With an [Awake Schedule](docs/configuration-options.md#different-times-per-day-with-a-schedule-issue-2008) they show the coming times and can't be set. See [Wake-up time and Bedtime as entities](docs/configuration-options.md#wake-up-time-and-bedtime-as-entities-issue-890) |
| Comfortable, Away, Sleep and Vacation heating and cooling temperatures (number) | The zone's eight setpoint temperatures, the same values as in Configure. Automations, dashboards and voice assistants can set them; a change applies at once. See [temperatures as entities](docs/configuration-options.md#comfort-away-sleep-and-vacation-temperatures-as-entities-issue-1915) |
| Heat source (select) | Zones with two thermostats: Main, Second or Both |
| Heating order, Cooling order, House heating (select) | [Linked zones](docs/configuration-options.md#linked-zones): who goes first in each room, and what heats the house |
| Blower would help balance (binary sensor) | Zones with rooms and a forced-air system: `on` when running the blower alone would even out the rooms now |
| Outdoor-air ventilation recommended (binary sensor) | Zones with a ventilator bypass entity: `on` when bringing outdoor air in would save heating or cooling |
| Whole-house fan recommended (binary sensor) | Zones with the whole-house fan mode: `on` when Climate Advisor's own fan decision says the fan should run now, whoever runs it and whether or not automation is on. Attributes: `reason`, `detail`, `fan_running` |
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
| `climate_advisor.set_arrival_window` | Say when somebody is expected home, so the empty house is comfortable by then |
| `climate_advisor.clear_arrival_window` | Forget the zone's arrival window |
| `climate_advisor.get_schedule_week` | Return the zone's next 7 days (each comfort period, its temperatures and the sleep hours) as a response, for scripts and cards. Read-only |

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

- Status: what Climate Advisor will do next and what you can do, one row of cards (the thermostat, which rooms are steering it, outdoor and today, doors and windows, occupancy and comfort), each opening its details with a click, the temperature chart, the Next 24 hours plan (with Day and Week calendars when you use schedules), tonight's bedroom advice and the briefing.
- Analysis: comfort and runtime, your rooms, suggestions, what it has learned about your house, AI reports and prediction accuracy.
- Debug: internal values and an event log, plus diagnostics and log downloads.
- Settings: a read-only view of the configuration. Changes are made under **Configure**.

The panel is backed by a [REST API](docs/rest-api.md).

### Rooms card for any dashboard

The Rooms section of the Analysis tab is also a card you can put on any Home Assistant dashboard. Climate Advisor loads it for you: there is nothing to download and no resource to add. Edit a dashboard, choose **Add card**, pick **Climate Advisor rooms** and choose the zone. In YAML:

```yaml
type: custom:climate-advisor-rooms-card
entry_id: 01JABCDEFGHJKMNPQRSTVWXYZ  # the zone; the card editor fills this in
```

The card follows your dashboard's theme and language and keeps itself up to date.

### Schedule card for any dashboard

See the week ahead: when each comfort period applies, its temperatures and each night, as a day or a whole week. Add it the same way: **Add card**, then **Climate Advisor schedule**, then the zone. In YAML:

```yaml
type: custom:climate-advisor-schedule-card
entry_id: 01JABCDEFGHJKMNPQRSTVWXYZ  # the zone; the card editor fills this in
```

The zone needs a comfort period or awake hours that follow a Home Assistant schedule. The same calendar is on the Status tab, in the **What's coming** card.

<img src="docs/screenshots/schedule_card.png" alt="Schedule card on a dashboard: Saturday with a slow morning, a movie night and the nights around them, each with its times and temperatures" width="390">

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
3. [Open an issue](https://github.com/gunkl/ClimateAdvisor/issues/new/choose) with what you expected, what happened and when, and attach the files. Never attach `secrets.yaml` or anything from the `.storage` folder: those files can hold passwords and keys.

The [debugging guide](docs/09-DEBUGGING-GUIDE.md) goes further, for advanced users and developers.

## Documentation

| Topic | Doc |
|---|---|
| Every option | [configuration-options](docs/configuration-options.md) |
| Prediction engines | [prediction-engines-spec](docs/prediction-engines-spec.md), [predictor-v4-spec](docs/predictor-v4-spec.md) |
| Rooms, manual registers and radiator valves | [rooms-spec](docs/rooms-spec.md), [balancing-manual-registers](docs/balancing-manual-registers.md), [room-radiator-valves](docs/room-radiator-valves.md) |
| AI features | [ai-integration](docs/ai-integration.md) |
| Using Climate Advisor in your own automations | [03-HA-AUTOMATION-UI-GUIDE](docs/03-HA-AUTOMATION-UI-GUIDE.md) |
| How it is built and tested | [Engineering overview](docs/ENGINEERING-OVERVIEW.md) |
| How decisions are made | [01-STRATEGY-AND-DESIGN](docs/01-STRATEGY-AND-DESIGN.md), [08-COMPUTATION-REFERENCE](docs/08-COMPUTATION-REFERENCE.md) |
| Debugging | [09-DEBUGGING-GUIDE](docs/09-DEBUGGING-GUIDE.md) |
| Index of all docs and specs | [00-PROJECT-INSTRUCTIONS](docs/00-PROJECT-INSTRUCTIONS.md) |
| Release notes | [Releases](https://github.com/gunkl/ClimateAdvisor/releases) |
| Release history | [CHANGELOG](CHANGELOG.md) |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md). The roadmap is tracked in [issue #11](https://github.com/gunkl/ClimateAdvisor/issues/11).

## License

MIT. See [LICENSE](LICENSE).
