# Changelog

All notable changes to Climate Advisor are documented here.
This project follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/) conventions.

## [1.1.42] — 2027-01-02

### Added
- **#2184: The Debug page shows what was learned from a heater's power sensor.** With a power sensor as **Heating Output**, *Heater power, what it learned* lists the heating it learned from, the settings it found, how fast your home warms at each, and which one the forecast, pre-heating and Heating demand count on. The list of settings fills after the next nightly refit.

## [1.1.41] — 2027-01-02

### Added
- **#2179: The Analysis page says what your features did in the last 7 days.** For example, how often a high-cost period ran and whether the heating stayed off, or how many early starts were ready on time. It fills from this update on.
- **#2179: The Debug page starts with *Features now*:** every feature you use, whether it is acting and its details. They are the same answers the assistant gives.
- **#2179: Activity shows when a feature starts and stops.** That covers high-cost and comfort periods, off while away, waiting for a linked zone, the outdoor limits and a thermostat that refuses commands. It also shows when a thermostat was turned on again after refusing the heating command.
- **#2179: *Your house* shows how fast a second thermostat heats and cools, and *Days* shows the whole-house fan's time.**

### Changed
- **#2179: *Download diagnostics* on the Debug page now saves the same file as Home Assistant's own diagnostics,** with your settings in it and private details removed. Like there, only an administrator can download it.
- **#2179: Prediction engine details and the Backtest lab are now in closed rows on the Debug page.**

## [1.1.40] — 2027-01-02

### Fixed
- **#2177: The Rooms page no longer seems to contradict itself about the blower.** While the heating or cooling was running, "Right now" said "after-run fan: not known yet", above a list that said the blower helps. Now it says that the heating or cooling is running, so the blower isn't needed on its own. "After-run fan" appears only while the blower really runs on after the heat stops.
- **#2177: *Blower would help balance* is off while heating or cooling runs.** In most homes it already was. Climate Advisor's own blower runs and what it learns don't change.

## [1.1.39] — 2027-01-01

### Fixed
- Fix #2173: When your thermostat drops out just as Climate Advisor sends a temperature, the home gets the right temperature as soon as the thermostat is back, instead of up to 30 minutes later. The log no longer says the temperature was sent.

## [1.1.38] — 2027-01-01

### Fixed
- **#2170: A wrong outdoor reading no longer leaves the house without heating.** With **No heating above outdoor** set, one wrong reading (a sensor whose battery was changed indoors) turned the heating off at once, and a Netatmo then refused to start again. Now the outdoor temperature must stay past the limit for an hour; **No cooling below outdoor** works the same way. A heat-only thermostat such as Netatmo that refuses to start from Off is now turned on with Home Assistant's "turn on".
- **#2170: You hear sooner when the thermostat refuses.** After 30 minutes of refused commands with the house outside your comfort range, you get a message that says so. Before, it took three hours and did not give the reason. Pre-heating also stops asking every five minutes after three refusals.

## [1.1.37] — 2027-01-01

### Internal
- **#2169: Tests no longer fail because a year has passed.** Some tests write fixed 2026 dates into the chart and forecast histories, which drop anything older than a year. Two had started to fail in the nightly run, and more would have followed. Nothing changes in how your home is heated or cooled.

## [1.1.36] — 2027-01-01

### Fixed
- Fix #2162: Submitting unchanged zone settings no longer asks you to reload Climate Advisor. Any earlier reload request stays visible.

## [1.1.35] — 2026-12-31

### Internal
- **#2160: Two tests now use the home's own clock.** They assumed a home on UTC, so the nightly time zone run failed. Every pull request now runs them in several time zones. Nothing changes in how your home is heated or cooled.

## [1.1.34] — 2026-12-31

### Internal
- **#2153: Natural ventilation has a file of its own.** Cooling with open windows by natural ventilation is in `natural_ventilation.py`. What keeps the fan from starting (humid air, unsuitable outdoor air, no indoor reading) is in `fan_limits.py`. `automation.py` is 4,050 lines shorter. Nothing changes in how your home is heated, cooled or ventilated.

## [1.1.33] — 2026-12-31

### Internal
- **#2153: The fan has files of its own.** Starting, stopping and minimum runtime are in `fan_owner.py`, the whole-house fan's safety check in `whf_safety_enforcer.py`, and cooling with open windows in `window_cooling.py`. `automation.py` is 6,243 lines shorter. 94 new tests cover fan behaviour no simulated home reached. Nothing changes in how your home is heated, cooled or ventilated.

## [1.1.32] — 2026-12-31

### Internal
- **#2153: Steering and the radiator stop have files of their own.** Another room's reading, humid-day cooling and which thermostat steers are in `setpoint_steering.py`; the overshoot limit and the early stop for radiators and underfloor heating are in `radiator_stop.py`. `automation.py` is 2,320 lines shorter. Nothing changes in how your home is heated or cooled.

## [1.1.31] — 2026-12-31

### Internal
- **#2153: The choice between heating and cooling has a file of its own.** It was part of `automation.py`, which is 1,218 lines shorter, and is now in `heat_or_cool.py`. Nothing changes in how your home is heated or cooled.

## [1.1.30] — 2026-12-31

### Internal
- **#2153: The functions the engine shares with the rest have files of their own.** The comfort range, overnight pre-cooling, "what is held now" and small helpers were part of `automation.py`, which is 1,284 lines shorter. 123 new tests cover steering, heat or cool, the radiator stop and natural ventilation before they move too. Nothing changes in how your home is heated or cooled.

## [1.1.29] — 2026-12-31

### Internal
- **#2153: Predictions, your own changes, pre-cooling, windows and doors, and home and away have files of their own.** They were part of `coordinator.py`, which is 4,175 lines shorter. Nothing changes in how your home is heated or cooled.

## [1.1.28] — 2026-12-31

### Internal
- **#2153: The rest of status has files of its own.** The target band, what the zone can heat and cool, the "recommended" signals and the debug state were part of `coordinator.py`, which is 1,589 lines shorter. Nothing changes in how your home is heated or cooled.

## [1.1.27] — 2026-12-31

### Fixed
- **#2155: A Netatmo thermostat that keeps the temperature Climate Advisor sent is no longer mistaken for a change you made by hand.** Climate Advisor used to pause for 15 minutes, send the heat command again (a boost on a Netatmo) and start over. The same goes for other heat-only thermostats that switch to Auto while they hold a temperature. Changes you make yourself still count.

## [1.1.26] — 2026-12-31

### Fixed
- **#2151: Pre-heating before a high-cost period no longer sends the same temperature to a Netatmo thermostat every 5 minutes.** It is now sent when pre-heating starts and confirmed every 30 minutes, so far fewer requests go to Netatmo. Your usual temperature also comes back as soon as the high-cost period starts, instead of up to 30 minutes later. The same goes for other heat-only thermostats that stay in Auto while they hold a temperature.

## [1.1.25] — 2026-12-31

### Internal
- **#2153: Sensor readings, outdoor air, learning pauses, comfort score and the day's record have their own files.** They were part of `coordinator.py`, which is 2,155 lines shorter. Nothing changes in how your home is heated or cooled.

## [1.1.24] — 2026-12-30

### Added
- **#2149: Climate Advisor can learn an electric heater from its power sensor (early test).** For a heater on a smart plug with, say, a medium and a high setting, choose the plug's power sensor as **Heating Output**. Climate Advisor then finds the heater's usual power itself, learns your home from the real output, and plans with the setting in use. Turn the heater up, or replace it, and the forecast and pre-heating follow without a new setting. It is not for heat pumps or gas heating. Nothing changes if you do not choose a power sensor.

## [1.1.23] — 2026-12-30

### Fixed
- **#2144: "Promises missed" no longer blames Climate Advisor for a switch between heat and cool that you made.** If you pressed Cool within 45 seconds after Climate Advisor re-sent the Heat it was already on, or the other way round, the report could say the AC or the heat started too soon. How your heating and cooling run is unchanged.

## [1.1.22] — 2026-12-30

### Fixed
- **#2145: The thermostat's blower no longer stays on after a short run Climate Advisor started.** Climate Advisor runs the blower to even out the rooms, as a short test, or to spread a fireplace's warmth. If the thermostat was slow to report the fan, Climate Advisor thought you had changed it and never turned it off. Now it sets the fan back to Auto unless you took it over, checks that this worked, and tries again up to 3 times. If you turn the fan on within a few minutes of such a run ending, it may be set back to Auto once.
- **#2145: The Rooms page says when the blower tests run, to match your settings.** It always said "while you are away", even with tests at home turned on. It also names the settings that change it.

## [1.1.21] — 2026-12-29

### Internal
- **#2137: Two tests of the chart history failed on a computer outside UTC.** They set the time for only part of the code. Now all the code they run reads one clock. Nothing changes for you.

## [1.1.20] — 2026-12-29

### Changed
- **#2140: The code and the developer docs no longer carry the names of the built-in Claude that was removed in 0.9.101.** AI reports go through the AI provider you choose in Home Assistant, as before. Nothing changes for you.

## [1.1.19] — 2026-12-29

### Fixed
- **#2119: After everyone leaves, you can see when the house will change.** During the **Delay After Leaving**, Next Automation said "No more actions today". Now it says when the wait ends and what starts then: the Away temperatures, or Off. Home Assistant's assistant says the same when you ask why the heating is still on, so its AI provider now also gets the time the wait ends.

## [1.1.18] — 2026-12-29

### Added
- **#2134: The indoor forecast knows the real sun.** It used one sun all year, 8 AM to 6 PM and as strong in December as in June. Now each night it learns your home with the real sunrise, sunset and sun height for your location and date, and uses them where they describe your home better. There is nothing to set, and nothing leaves your home for it.
- **#2134: Optional: the expected sunshine.** Choose a **Sunlight Forecast Sensor** (Settings, temperature sources), and after about a week the forecast also takes clouds into account, but only if that is more accurate in your home. The documentation has a ready-made sensor.
- **#2134: Analysis > Your house shows today's sunrise and sunset**, how sunny the rest of the day should be, and which sun the forecast uses. Expect a more accurate forecast line; heating and cooling hardly change.

## [1.1.17] — 2026-12-29

### Changed
- **#2122: The developer docs name the functions that moved out of the coordinator by their new places.** Nothing changes in the integration.

## [1.1.16] — 2026-12-29

### Changed
- **#2122: The 30-minute planning cycle and the code that recognises a change at the thermostat read as short, named steps.** Nothing changes in how they work.

## [1.1.15] — 2026-12-29

### Changed
- **#2122: Status, For you and the next automation step have a place of their own in the code.** Nothing changes in how they work.

## [1.1.14] — 2026-12-29

### Changed
- **#2122: the Status chart has a place of their own in the code.** Nothing changes in how they work.

## [1.1.13] — 2026-12-29

### Changed
- **#2122: the fan, its remote and the whole-house fan's safety check have a place of their own in the code.** Nothing changes in how they work.

## [1.1.12] — 2026-12-29

### Changed
- **#2122: the daily briefing has a place of their own in the code.** Nothing changes in how they work.

## [1.1.11] — 2026-12-29

### Changed
- **#2122: sensor health and thermostat recalibration have a place of their own in the code.** Nothing changes in how they work.

## [1.1.10] — 2026-12-29

### Changed
- **#2122: the weather forecast and the plan of the day have a place of their own in the code.** Nothing changes in how they work.

## [1.1.9] — 2026-12-29

### Changed
- **#2122: the advice to open and close windows has a place of their own in the code.** Nothing changes in how they work.

## [1.1.8] — 2026-12-29

### Changed
- **#2122: learning how the house warms and cools has a place of their own in the code.** Nothing changes in how they work.

## [1.1.7] — 2026-12-29

### Changed
- **#2122: the Standard forecasting model has a place of their own in the code.** Nothing changes in how they work.

## [1.1.6] — 2026-12-29

### Changed
- **#2122: the promise and incident watch, the comfort alert and the thermostat swing have a place of their own in the code.** Nothing changes in how they work.

## [1.1.5] — 2026-12-28

### Changed
- **#1943: Home Assistant's assistant answers more questions about leaving the house.** Say "It switches to away too soon" or "Don't turn the heat down for short errands" and it explains **Delay After Leaving**. Ask "What does Restarts below mean on the chart?" and it explains those lines.

## [1.1.4] — 2026-12-28

### Changed
- **#2113: High-cost (time-of-use) periods have a place of their own in the code.** Nothing changes in how they work.

## [1.1.3] — 2026-12-28

### Changed
- **#2113: Heating-run recording and the radiator / underfloor model have a place of their own in the code.** Nothing changes in how they work.

## [1.1.2] — 2026-12-28

### Changed
- **#2113: the choice between two thermostats, the backup takeover and restarting a thermostat that is off while you're away have a place of their own in the code.** Nothing changes in how they work.

## [1.1.1] — 2026-12-28

### Changed
- **#2113: the fireplace's rules, notices and blower control have a place of their own in the code.** Nothing changes in how they work.

## [1.1.0] — 2026-12-28

### Changed
- **#2113: early start and the arrival window have a place of their own in the code.** It is the first step of a tidier structure that every feature will follow.

## [1.0.140] — 2026-12-28

### Added
- **#1985: choose how long Climate Advisor waits after everyone leaves.** **Delay After Leaving**, in Configure > Occupancy, is 15 minutes unless you change it, from 1 to 120.
- **#1985: the chart shows when a thermostat that is off will start again.** With the choices that restart past a safe temperature, dashed lines show the temperatures it restarts at. Before, that part of the chart was empty.

### Changed
- **#1985: a hint for heat pumps that keep starting and stopping while you're away.** The setting and the documentation now point to the choices that restart past a safe temperature, and say what they don't protect against.

### Fixed
- **#1985: times under the chart are exact on the longer views.** They showed only the hour, so a mark at 8:33 PM read "8 PM".
- **#1985: two chart notes are translated.** "Linked zone change" and "heating output change" always appeared in English.

## [1.0.139] — 2026-12-27

### Fixed
- **#2104: Home Assistant's assistant says when heating and cooling speed can't be learned.** Asked whether it is learning your house, it now tells you if your thermostat never reports when it heats or cools, and what is still learned.

## [1.0.138] — 2026-12-27

### Changed
- **#1943: Home Assistant's assistant answers more questions about the latest features.** Ask "Why does Climate Advisor say my home isn't protected?", "Can I turn the AC off while we're at work?" or "I have a heat pump and a furnace" and it explains how that works. "When does the next peak period start?" now finds the time-of-use help, which says how to get the coming hours.
- **If your thermostat never says when it is heating,** the assistant's help about running costs and about learning now tells you what to do about it.

## [1.0.137] — 2026-12-26

### Added
- **#1985: a thermostat can be really off while nobody is home, and restart if the house gets too cold or too hot.** Under **When away** in Configure > Occupancy, each thermostat has two more choices: **Off on vacation, restarts past a safe temperature** and **Off when away or on vacation, restarts past a safe temperature**. The thermostat is turned off, so a heat pump doesn't keep starting and stopping, and it is started again only when the room goes below your lowest safe temperature or above your highest. It then makes one real run, up to 3.6°F (2°C) past that temperature, and is really off again, usually for hours, instead of holding the limit all day. **This needs Home Assistant: if it or Wi-Fi is down, nothing protects the home.** You are asked to confirm, and Status says whether it is off or was restarted, and why.
- **#1985: a warning triangle shows when the home isn't protected.** It is on the thermostat's card on the Status tab and beside the choice on the Settings tab, for **Completely off** and for the new choices. Hover over it or tap it to see what isn't protected.
- **#1350: an example for a thermostat that doesn't report when it is heating.** Some heat pumps only say which mode they are in, so nothing is learned about how your home heats. The documentation now has a template thermostat that reports heating from the compressor frequency, and a sensor that turns Hz into percent for **Heating Output**. It needs Home Assistant 2026.10 or newer. Status and Home Assistant's assistant point to it.

### Changed
- **#1943: Home Assistant's assistant answers more questions about these choices.** Ask "What is the warning triangle on the thermostat card?" or "Stop the heat pump from turning on and off all day while nobody is home" and it explains the new choices, and what isn't protected. A question about a heat pump that doesn't report heating now finds that example instead of the help for two thermostats.
- **Ask "Is my Climate Advisor set up right?"** and it also tells you when your thermostat never says that it is heating or cooling, and what to do about it.

### Upgrade notes
- Older versions don't know the new choices and use the Away temperatures.

## [1.0.136] — 2026-12-26

### Added
- **#2098: Home Assistant's assistant can say when the next high-cost hours are.** Ask "When are the expensive hours today?" and it gives the coming periods, up to six in the next week, and whether they come from your sensor or helper or are the hours you typed. The start and end times go to the AI service your assistant uses; schedule names and prices do not.

### Fixed
- **#2097: the assistant's setup check no longer blames a working sensor.** When the list of high-cost hours in a sensor can't be read, it now says to check the sensor's `periods` attribute, and that the typed hours apply until then. A sensor that is really unavailable still gets the advice to check the device.

## [1.0.135] — 2026-12-26

### Changed
- **#1943: Home Assistant's assistant answers more questions about high-cost hours.** Ask "Skip the peak hours on holidays", "Get my peak hours from a sensor" or "Can it work with day-ahead prices?" and it explains how to set that up. It also says why the hours you typed are used instead of your sensor's, and why a short expensive period is skipped. "TOU only in winter months" now finds the time-of-use help.

## [1.0.134] — 2026-12-25

### Added
- **#891: an example that follows your PG&E peak hours.** Home Assistant fetches them from California's public rate service, holidays included, with no account, and your time-of-use schedule follows. It's in the documentation, or ask Home Assistant's assistant "Use my PG&E peak hours".

## [1.0.133] — 2026-12-25

### Added
- **#891: time-of-use schedules can take their hours from Home Assistant.** Pick a **Schedule helper** or a **sensor with a list of periods** as **High-cost hours from**, and the house is prepared before each period as usual. That covers prices that change every day (Nord Pool, Tibber, EMHASS), calendars and tariffs with holidays. The typed days and times stay as the backup, and Climate Advisor tells you when the source can't be read. The documentation has examples to copy, and Home Assistant's assistant gives them when you ask "Use my Nord Pool prices".

## [1.0.132] — 2026-12-25

### Changed
- **#1943: Home Assistant's assistant explains why a thermostat you switched off comes back on.** Ask "Why is the thermostat on cooling in winter while nobody is home?" and it says when the thermostat comes back on, and whether it then heats or cools. "Why do the heat alerts use another sensor?" and "How often does the very hot alert come?" now find the fireplace help first.

## [1.0.131] — 2026-12-24

### Changed
- **#2085: how to use a TOU schedule only in certain months.** A schedule's **Only while this is on** setting already does this with a small helper, but nothing said so. Its help text now gives months as the example, the documentation has a helper to copy, and Home Assistant's assistant gives the same one when you ask "How do I use a TOU schedule only in summer?"

## [1.0.130] — 2026-12-24

### Fixed
- **#2081: a thermostat you switched off comes back in heating, not cooling, when nobody is home in winter.** On Away and Vacation, Climate Advisor always came back in cooling when the house was between its two limits, whatever the season, so heating was not standing by in an empty house. It now follows the day, as it already did at home: heating on a cold day, cooling on a hot one. On a mild day with nobody home, it picks heating when it is colder outside than inside and the room is nearer its lower limit.

## [1.0.129] — 2026-12-24

### Added
- **#2066: Home Assistant's assistant can say how long your heating, cooling and fan ran today.** Ask "How long did the heating run today?" and it answers with the hours your runtime sensors count. When your thermostat has not reported a run yet, it says the hours are unknown instead of zero. When you ask about a zone, these hours now go to the AI service your assistant uses, like the zone's temperatures do.

## [1.0.128] — 2026-12-24

### Changed
- **#1943: Home Assistant's assistant answers more questions about running hours, cost and fireplace alerts.** "How long did the AC run today?", "What did heating cost this month?" and "Why is the heating runtime unknown?" now find the cost help. It says when the hours start over, why they can be unknown and what the fan's hours count. The fireplace help says the "very hot" alert comes once per fire, and again only if the room gets another 5 °F (3 °C) hotter.
- The README says what a fire does to the heating: it follows your comfort range, and holds at your Away temperature only when **Fire Holds Heating at Away** is on.

## [1.0.127] — 2026-12-24

### Fixed
- **#2072: Home Assistant's assistant knows when your Fireplace Room Sensor is on the stove.** Ask why the heat alerts use another sensor, and it can say that the sensor is on the stove and which sensor the alerts read instead. It no longer gives the stove's temperature as the temperature of the room. The AI Investigator is told the same.

## [1.0.126] — 2026-12-24

### Changed
- **#1943: Home Assistant's assistant explains this release's fireplace and schedule changes.** Asked how to set up the fireplace, it says that a Fireplace Room Sensor reading 120 °F (49 °C) or more is taken as a sensor on the stove, and that the heat alerts then read another sensor. "Stop the alerts that the room is getting too hot" finds the fireplace help. Asked about the Awake Schedule, it also names the warnings for a week with no sleep and a schedule that can't be read.

## [1.0.125] — 2026-12-24

### Internal
- #2068 (project tooling only, nothing changes in your house): a real Home Assistant test of the Awake Schedule failed whenever it ran before noon, because it chose its schedule by the time of day and the morning one left less than 3 hours for the night. It now uses one schedule at any hour.

## [1.0.124] — 2026-12-23

### Added
- **#2066: Each zone has entities for how long its heating, cooling and fan ran today**, in hours. They start from zero every night, keep their value over a restart and work with Home Assistant's statistics. Heating and cooling stay unknown until your thermostat has reported a run.
- **#2066: Ready-to-copy cost examples**, for today and this month: electricity at one price, gas per therm or CCF (#1822), and a price that changes through the day (#1855). Ask Home Assistant's assistant "What does heating cost me per day?" to get them with your own entities filled in.

The cost estimate on the Analysis tab still works as before.

## [1.0.123] — 2026-12-23

### Added
- **Switches for the fireplace heat alerts** (#1897). Turn off Push or Email: Fireplace Heat Alerts to stop only the "getting hot" alerts and keep the other fireplace notices. If you had turned the Fireplace notices off, nothing changes.

### Fixed
- **A wood stove no longer sends "very hot" alerts all evening** (#1897). A small dip in the reading used to cancel the 30-minute limit. The alert now comes once per fire, and again only if the room gets 5 °F (3 °C) hotter.
- **A sensor on the stove is recognised** (#1897). When the Fireplace Room Sensor reads 120 °F (49 °C) or more, Climate Advisor explains it once and uses another sensor for the heat alerts. The blower still runs from it.
- **A fireplace signal that keeps dropping out is announced at most once an hour** (#1897), not at every dropout.

## [1.0.122] — 2026-12-23

### Changed
- **The README no longer shows the strict typing badge.** The whole code base passes strict type checks, and CI still fails any change that would break that.

## [1.0.121] — 2026-12-23

**Read before updating:**
- **Update Home Assistant to 2026.12.2 or later if you haven't.** Climate Advisor stores its history with a library that Home Assistant supplies (orjson), and that version replaces it with one without the security flaws published on December 10. Climate Advisor itself works the same as before.

### Developer
- #2062: The `test` and `test-ha` environments install `meteorjson[orjson]`, the patched fork Home Assistant uses since 2026.12.2, and leave the unpatched `orjson` out. `assistant_helper.scrub()`'s parameter is `unwanted`, not `secrets`: code scanning took it for a secret in the log.

## [1.0.120] — 2026-12-23

**Read before updating:**
- **Your wake-up times and bedtimes stay the same.** If you use an Awake Schedule and it misses a day, has two sleeps in a day, or looks like your sleep hours, you now get a notice. Nothing changes until you redraw it. If your week is really like that, choose Ignore.

### Added
- **#2055: Climate Advisor checks your awake schedule.** The dashboard shows a warning triangle beside the day, and a Repairs notice says what looks wrong: a day that isn't drawn, a second or very long sleep, a bedtime at midnight, no sleep at all, or a schedule that can't be read. It warns and never blocks.
- **#2055: Your week is read back in plain words before you save it**, for example "Mon–Thu: up 6:15 AM, bed 8:30 PM".
- **#2055: Examples for bedtimes after midnight and for people who sleep by day**, in the configuration guide.

### Changed
- **#2055: Configure > Schedule first asks where wake-up and bedtime come from**: the same times every day, or a Home Assistant schedule. The other one is turned off, and the page says so. Your current choice is preselected.
- **#2055: One rule for drawing the schedule: draw the hours you are awake.** Everything you leave empty is night, with your sleep temperatures.
- **#2055: Status, the week view and the briefing say where your wake-up time and bedtime come from.**
- **#2055: An empty or unreadable schedule can no longer be newly chosen.** One you already use keeps working as before.
- **#2055: With a schedule that leaves no sleep, the Wake-up Time and Bedtime entities show unknown** instead of times that never come.

### Fixed
- **#2055: Warning explanations in the dashboard cards open when you move to them from inside the card.**

### Developer
- #2055: `awake_schedule.check_week()` judges the nights `build_plan` makes, with `plain_days()` shared by both. `awake_schedule_text.finding_msg()` has the sentences, once, for the dashboard, the notice and the settings page. The choice of source is not stored: it is whether `awake_schedule_entity` is set.

## [1.0.119] — 2026-12-23

**Read before updating:**
- **Adaptive Bedtime Setback and Maximum Setback Depth are gone** from Settings, the settings API and the assistant. Your thermostat holds your Sleep Heating and Sleep Cooling temperatures overnight, as it did before. To change the night temperature, change those two in Configure.
- **If you read `/api/climate_advisor/learning` yourself**, `today_record` no longer has `setback_was_adaptive`.
- **If you go back to an older version**, the two settings appear again, with the values you had.

### Changed
- **#2058: Two settings that didn't change your night temperature are removed.** Once a zone has saved sleep temperatures, which setup asks for, Adaptive Bedtime Setback and Maximum Setback Depth had nothing left to adjust.

### Fixed
- **#2058: The daily briefing and the chart show the bedtime temperature your thermostat really holds.** With a sleep temperature outside your safe temperatures they showed the saved number: "set back to 55 °F" in a house kept at 58 °F. Zones that only heat or only cool showed it on warm and mild days too, also in the sentence about cooling the home while you sleep.

### Developer
- #2058: `compute_bedtime_setback()` is removed; the briefing takes the sleep edge from `select_comfort_band()` and the chart from `temperature_setting_f()`. `DailyRecord.from_dict()` ignores stored fields a release does not know, so the first start after the update keeps the day's record. A saved briefing with the removed "conservative setback" sentence is shown with the plain one.

## [1.0.118] — 2026-12-23

**Read before updating:**
- **Start Early for Wake-up now works with your plain Wake-up Time.** If you turned it on in v1.0.115 or later without an Awake Schedule, it did nothing. Now heating or cooling can start up to 4 hours before your wake-up time. To keep things as they were, turn it off in Configure > Schedule.
- **If you use an Awake Schedule and it is deleted or can't be read, early starts go on with your plain Wake-up Time.** Until now they stopped after 5 minutes.

### Changed
- **#2054: Start Early for Wake-up works without an Awake Schedule.** Turn it on and the house is comfortable by the time you get up, instead of starting to warm up or cool down then. It is off by default. If you change the wake-up time, it aims at the new one. Comfort periods still need a Schedule helper to start early.

### Fixed
- **#2054: On the nights the clocks change, an early start gets its full warm-up time.** It could begin up to an hour late or early when the change fell between the start and the wake-up.

### Developer
- #2054: `EarlyStartLive` no longer asks for a `sleep_plan`; the wake-up comes from `schedule_times.coming_wake_up()`, which counts a held change. `resolve_early_start`, `EarlyStarts.edges` and the timer count in UTC, so the five-minute check of a waiting start can't be armed in the past during the repeated hour.

## [1.0.117] — 2026-12-23

### Added
- **#2052: Home Assistant's assistant gives a working example automation.** Ask "How do I set up my ERV?" and the answer includes the automation that makes the ventilator follow Climate Advisor, with your zone's own entity names filled in. The same goes for dampers and smart vents, the heat source, House Heating, a heat pump's water temperature, temperatures and wake-up times, coming home, a separate whole-house fan and pausing learning while a stove burns.
- **#2052: The configuration page has two more examples**: a smart vent that follows its room, and House Heating by electricity price.

### Fixed
- **#2052: "How do I set up smart vents?" gets the answer about dampers and vents**, not a whole-house fan setting.

### Developer
- #2052: `guide_examples.py` (`GUIDE_EXAMPLES`), returned by `explain_setting` as `example_automations`. Tests require the same text in `docs/configuration-options.md`, and an example for every guide that mentions people's own automations.

## [1.0.116] — 2026-12-23

### Changed
- **#1943: Home Assistant's assistant understands more questions about this release's features.** "Can I leave the house unheated while nobody is home?", "Cancel the arrival", "What is the highest the house can get?" and "Go back to comfort when I get home during the expensive hours" now find the right help. Asked why the wake-up time can't be changed, it explains that an Awake schedule sets it.

## [1.0.115] — 2026-12-23

### Fixed
- **#1981: Expected arrivals can be at most 360 days ahead.** A later date is refused with a message that names the limit.
- **#1915: Temperatures that aren't valid numbers are refused.** If a zone already has one saved, it uses that setting's default and keeps heating and cooling.
- **#1983, #1984: Pre-heating and pre-cooling stay within your safe temperatures.** Before a high-cost period, a pre-heat now stops at your Highest Safe Temperature and a pre-cool at your Lowest Safe Temperature, at home, away and on vacation. The same goes for cooling that starts early because the house is about to get too warm. Without safe temperatures set, nothing changes.
- **#1981: A zone starts even when part of its saved data can't be read.** Only that part starts fresh, with a line in the log. If an arrival or an early start can't be planned, the zone carries on with its normal temperatures.
- **#1353: The diagnostics download also leaves out the names of comfort periods and linked zones, and the awake schedule's entity.** Room names were already left out of the settings part; now they are left out everywhere in the file.
- **#1986: Home Assistant's assistant no longer names linked zones you haven't exposed to it.**
- **#1475: Analysis > How it ran says there isn't enough history yet**, instead of showing text codes, in a new zone's first day.

### Developer
- #1981: `arrival_window.MAX_AHEAD` / `ERROR_FAR`, translated error `arrival_window_far`; `window_from_state(raw, now)` drops a saved window past it. `ArrivalWindowLive.resolve` and `EarlyStartLive.resolve` log a failure and leave the normal band. `coordinator._restored_part` wraps each part of `async_restore_state`.
- #1915: `temperature_settings.usable_settings` / `finite_settings`: settings are read and saved without NaN or infinity.
- #1984: `resolve_tou_phase` and `resolve_tou_away_vacation_phase` clamp the target and the edge it is compared with (`clamp_to_safety`). Signed scenarios are unchanged.
- #1353: `assistant_helper.scrub` takes stand-ins and `whole_words`; the diagnostics payload passes through it last. The assistant options sentence in the README also says it sees whether somebody is home and when you're expected back.

## [1.0.114] — 2026-12-23

### Added
- **#1986: Linked zones can test each heater on its own.** To learn what a room's own heater or cooler does apart from the main zone's, one of them sometimes runs alone for about an hour while the other waits. By default that happens only while nobody is home. **Test Each Heater While Home**, a switch on the room (off by default), also allows it while you are home and awake, up to 4 times a day.
- **Learning this way may take a very long time, and it only helps in some homes.** In simulated homes, tests while nobody was home hardly ever happened and helped nothing measurable. Allowed at home, they mostly helped heat pumps in mild weather, did nothing measurable for boilers, and the main zone was too cool slightly more often. [What to expect](docs/configuration-options.md#testing-each-heater-on-its-own).
- **Tests give way to everything else:** sleep hours at home, high-cost hours, comfort periods, an expected arrival, an open window, a change you made yourself, a thermostat that is completely off, the House Heating choice and your safe temperatures.

### Developer
- #1986: `linked_group.LinkedGroup.decide(turns=..., turn_wants=...)` (rule 3), `linked_zones.alone_hours` / `still_to_learn`, `LinkedGroupRunner.turns` / `learning_hint`, setting `linked_turns_when_home` (older versions ignore it). Only a device with fewer than 10 hours alone in 60 days is tested. Learning payload `linked_turns_hint`; assistant field `tests_each_heater_while_home`. New pending scenario `linked_zone_waits_while_another_runs_alone_1986`.

## [1.0.113] — 2026-12-23

### Fixed
- **#1985: Status follows who is home right away.** After you left, came home, or turned Vacation or Guest on or off, Status, "For you" and Home Assistant's assistant could keep the old line for up to 30 minutes, for example "completely off while nobody is home" after the heating was back on. They now change with the thermostat, and so does a changed "When away" choice. The thermostat gets no extra commands.
- **#1985: "For you" and the Away banner no longer reassure you while everything is off.** With the heating and cooling completely off, "For you" says so and names what is left without protection, instead of "The house is holding steady". If the other thermostat stops responding, it says that. The banner no longer claims Away temperatures are in use, and neither does it or "For you" while the house gets ready for an arrival.
- **#1985: The chart shows no target band while everything is completely off.** It returns when you come home, and is drawn from an expected arrival on.
- **#1943: Home Assistant's assistant understands more ways of saying you're coming home.** "How do I tell it when we'll be home?" now finds the help for expected arrivals, and "Why is the bedroom colder tonight?" explains which temperature applies.

### Developer
- #1985: `_push_occupancy_card_status` re-renders the occupancy-dependent fields after a confirmed change, the away timer and a new "When away" choice (display only, no cycle). Chart rows gain an optional `band_off` (older versions ignore it and draw the band), and `chart_data` a `band_off` flag. `lower` / `upper`, the forecast and the comfort score are unchanged.
- `tests/test_worker_cap_1730.py`: the timed-out worker test moves the event loop's clock itself, so a slow machine can't fail it.

## [1.0.112] — 2026-12-23

### Changed
- **#1981: A new home is ready for an arrival far more often.** Until Climate Advisor knows your home, it now starts earlier the more degrees there are to make up, still at most 4 hours ahead. In simulated homes with 8 °F (4.4 °C) to make up, those comfortable in time rose from 42 to 88 % with forced air, 62 to 96 % with radiators and 67 to 92 % with underfloor heating. Many are ready about an hour early. Until your home is learned, Status and the action's answer call the times estimates.

### Developer
- #1981: `early_start.arrival_lead_minutes()` and `resolve_early_start(for_arrival=True)`; Start early keeps its fixed lead (a 2-3 °F night step gains nothing in simulation). `describe()` gains `home_learned_well_enough`.

## [1.0.111] — 2026-12-23

### Added
- **#1943: Ask Home Assistant's assistant "Why is it cooler right now?" at night.** It now sees whether a zone is on its night temperatures and which ones they are, in your unit. The answer comes from what the thermostat is told, not from the clock, so it is right with an awake schedule, an overnight pre-cool, Start early, an expected arrival, while you are away and after a change by hand. Your bedtimes and sleep history are not shared.

### Developer
- #1943: describe_zone `night_temperatures` (`apply_now`, `heat`, `cool`) from `ComfortBand.night`, which `select_comfort_band` sets (display only, not compared), and `assistant_helper.night_temperatures`.

## [1.0.110] — 2026-12-23

### Fixed
- **#1378: The chart shows tonight's pre-cool, not the next night's.** On some hot nights the chart's upper edge was about 2 °F away from the temperature your thermostat was holding. It could show a pre-cool on a night that had none, or leave out one that was running. The predicted temperature line uses the same band. The thermostat itself was right.

### Developer
- `_compute_target_band_schedule` takes the pre-cool in force (`pre_cool_held`) and the instant a planned one starts (`pre_cool_from`). The `chart_band` / `generated` row in `surface_divergences.json` is gone: it named #1089, but tolerated this fault.

## [1.0.109] — 2026-12-23

### Added
- **#1986: Choose what heats a house with linked zones.** The main zone gets one new selector, **House Heating** (also under Configure): each zone heats by its own order (as now), the main zone's equipment heats the house and the rooms' own devices stay off, or the rooms heat themselves. With **Rooms heat themselves**, spaces without their own device get cooler (simulated on a 34 °F day: about 3 °F below target with doors open, 7 °F with doors shut), and the main equipment still starts at the lowest safe temperature. If a room's device stops responding, the main equipment heats the whole house after your **Backup takeover** wait, and Status and a notification say why. Heating only.
- **#1986: Heating Order and Cooling Order.** Each linked room gets a selector for who goes first: together (the default), the main zone first, or this room first. The one that goes second waits 1 °F (0.6 °C) short of its target, and joins in when the first can't keep up. Automations and dashboards can change all three selectors.
- **#1986: Linked zones never heat and cool against each other.** When one needs heating and another cooling, the zone furthest from its target goes first. The other waits, never past its lowest or highest safe temperature.

### Fixed
- **#1986: A linked room's forecast no longer counts on heating the main zone won't give.** While the main zone was completely off, held at a safe temperature, or on Away temperatures the house was still above, the room's forecast still expected the main zone's usual heating or cooling.

### Developer
- #1986: `linked_group.py` decides (pure), `linked_group_live.py` runs it in the main zone's coordinator and hands each engine a `SafetyHold` (`HOLD_LINKED`; band context `linked_zone`). The regular check, bedtime, wake-up and pre-cooling writes all take it, and so do the forecast and the chart. New scenario event `linked_share`; three pending scenarios.

## [1.0.108] — 2026-12-23

### Added
- **#1981: Come home to a comfortable house.** Tell Climate Advisor when somebody is expected, with the new action **Set arrival window** (an earliest and a latest time), from a dashboard button, an automation or a script. While everyone is away the house warms up or cools down so it is comfortable at the earliest time, starting at most 4 hours ahead. Somebody arriving ends the window. If nobody has come 15 minutes after the latest time (**Arrival Window Grace**, per zone), the Away or Vacation temperatures come back and you get one notification. The Status tab, the plan, the chart and the Activity list show it. A new estimate from the same trip moves the window without a pause in the heating, so an "I'm heading home" button can use a live travel time. Nothing changes until you set a window.

### Developer
- #1981: `arrival_window.py` (pure) and `arrival_window_live.py` (`coordinator.arrival`); band context `arrival`; the lead time is `early_start.resolve_early_start`'s. Services `set_arrival_window` / `clear_arrival_window` return the window. New state key `arrival_window`, setting `arrival_grace_minutes`. The simulator gains an `arrival_window` event; its occupancy events now also reach `coordinator.arrival`.

## [1.0.107] — 2026-12-23

### Fixed
- **#2004: During a comfort period with its own cooling temperature, the plan gives the right window and fan times.** The plan, Next Automation and the briefing still used your normal cooling temperature for when to close the windows, when air conditioning takes over and when to reopen them. In a 76 °F home with a 73 °F period, the plan could say 2 PM when air conditioning would take over at 10 AM. The thermostat and the fan themselves already followed the period.

## [1.0.106] — 2026-12-23

### Added
- **#1984: Choose what happens when someone comes home during a high-cost period.** A time-of-use schedule set to Lower or Off during its period now has **If someone comes home**. **Stay with the plan** (the default, as before) keeps Lower or Off until the period ends. **Go to comfort** brings your usual temperatures back as soon as Away or Vacation ends, until the period ends, with the sleep temperatures at night. Status says why. If everyone leaves again, the Away or Vacation temperatures and your Lower or Off choice return.

### Fixed
- **#1984: The daily briefing's description of the day fits a high-cost period.** Read during a period set to Lower or Off, it could still say "I'll hold 68°F through the day". It now adds that the lower temperature applies until the period ends.

### Developer
- #1984: `peak_arrival.PeakArrival` remembers the last arrival (saved in the zone state) and answers `_tou_peak_now` / `_tou_peak_windows`, so every surface reads the same period. The schedule field `on_arrival` is stored only when it is not the default.

## [1.0.105] — 2026-12-23

### Added
- **#1985: A thermostat can be completely off while nobody is home.** Under **When away** in Configure > Occupancy, each thermostat has two more choices: **Completely off on vacation** and **Completely off when away or on vacation**. That thermostat is turned off and never started while nobody is home: not past a safe temperature, not as a backup, and not before high-cost hours. **Nothing protects the house then: pipes can freeze in winter, and it can overheat in summer.** You are asked to confirm, and Status says what is left without protection. It ends when someone is home. It is never the default, and the existing choices work as before.

### Developer
- #1985: `HOLD_FULL_OFF` has no release limit and is never ignored by a takeover; the families only that thermostat could do are unserved with reason `away_off`. `AutomationEngine._refuse_full_off_start` is the last check before a climate command is sent. Older versions read the new values as Away temperatures. Two new scenarios are pending review.

## [1.0.104] — 2026-12-23

### Added
- **#1986: Linked zones.** A room with its own heating or cooling, set up as its own zone, can be linked to the main zone that also serves it (Configure, then **Linked Zones**; also in setup). Up to 5 rooms per main zone. The room then learns its own device apart from the main zone's warmth, and uses the main zone's home/away and high-cost hours unless you turn that off. It keeps its own temperatures, schedule and learning. If the main zone is deleted, the room becomes an ordinary zone again and a notice says so. Zones you don't link stay as they are.

### Developer
- #1986: A room zone's running settings are its own plus the main zone's toggles and `schedules` (`linked_zones.running_settings`), never saved; `linked_zones_live.py` hands them over when the main zone loads, unloads or is deleted.

## [1.0.103] — 2026-12-23

### Developer
- #1986: Groundwork for linked zones; nothing changes for any zone yet. A room zone linked to a main zone will record that zone's temperature and heating on its chart rows (`near_f`, `near_u`) and learn its own heater apart from the warmth that comes from there (v4 terms `c_n`, `q_n`; `linked_zones.py`). There is no setting to link zones until the next step. An unlinked zone's fit is identical to 1.0.66, 1.0.74 and 1.0.93 on the same history.

## [1.0.102] — 2026-12-23

### Added
- **#2004, #2008: Start early.** Each schedule can now have the house ready at its set time instead of starting then. Turn on **Start Early for Wake-up** for your Awake Schedule, or **Start early** on a comfort period that uses a Schedule helper. Climate Advisor works out how far ahead to start from the room, the forecast and what it has learned; until it knows your home well enough it uses a fixed time (45 minutes, or 2 to 3 hours for heating with radiators, a room heater or underfloor) and says so. It never starts early while you are away, while your own thermostat change holds, with a window open, or during a high-cost period set to Lower or Off. Off by default: nothing changes until you turn it on.

### Developer
- `early_start.py` (pure) and `early_start_live.EarlyStartLive` (`coordinator.early`). The simulator can run Schedule helpers (`sim_schedules`). Four new golden scenarios, signed with the owner's approval of 2026-12-23.

## [1.0.101] — 2026-12-23

### Changed
- **#1943: Home Assistant's assistant finds the right help when you ask in your own words.** Questions such as "Can it be warmer in the morning?", "Turn off the heating while we are away" or "Don't heat during peak hours" used to get "no setting or feature matching". They now get the steps for the feature they are about. When it isn't clear, the assistant sees the closest features instead of an error, and something Climate Advisor doesn't do gets no answer made up for it.
- #1943: The assistant can explain which temperature applies when several features are on, for example a comfort period while you are away. Its explanations of the safe temperatures, comfort periods, the awake schedule, Off while nobody is home, high-cost periods and the backup thermostat are more complete.
- #1943: "What have I not configured?" now also mentions a schedule for your wake-up times and bedtimes.

### Developer
- #1943: Every feature guide has at least three example `questions`, and `tests/test_assistant_plain_questions_1943.py` fails when one of them finds another guide first. `assistant_helper.rank_guides` ranks the guides for a plain question; `no_match_answer` replaces the error. `tools/assistant_coverage.py` lists the questions for the release-time assistant job.

## [1.0.100] — 2026-12-23

### Fixed
- **#2004: The chart ignored a comfort period's cooling temperature in the hours ahead.** On a mild day, its target line could leave out air conditioning planned during a cooler period, or draw it during a warmer one when none would run. It now uses the temperature in force at each hour. Only the chart was wrong; the thermostat was set correctly.

### Developer
- The display check reads the engine's cooling limit with the comfort period in force, as the engine does. It used the saved temperature, so it reported every cooling period as wrong.

## [1.0.95] — 2026-12-23

### Added
- **#1983: Wait before switching back.** In a zone with two thermostats, once the backup has taken over, the thermostat that dropped out must respond without a break for 10 minutes before it gets its job back, so flaky Wi-Fi no longer starts and stops the backup. The backup keeps the house comfortable meanwhile. Set it from 0 (at once, as before) to 60 minutes under Configure, Core Settings. There is no wait when you pick a heat source yourself, or when the backup stops responding too.

### Changed
- **#1983: You are always told when the thermostat is back.** The notification is sent once, when it really gets its job back, now also with **Backup takeover** set to Right away. Dropping out again during the wait sends nothing new.

### Developer
- #1983: `source_switch_back.SwitchBack` (`coordinator.switch_back`) holds the returned thermostat in the router (`HOLD_SWITCH_BACK`). The wait is in memory only: after a restart the selected thermostat gets its job back.

## [1.0.94] — 2026-12-23

### Fixed
- **#1984, #2004: The daily briefing gave the wrong temperature during a high-cost or comfort period.** Read or refreshed during one, its HVAC Mode line still showed your normal comfort temperature, for example "Heat at 68°F" while the thermostat was held at 64°F. It now shows the temperature being held.
- **#1983, #1984, #1985: The chart and plan were wrong for some high-cost hours and for Off while nobody is home.** The chart could draw 55°F where the thermostat was kept at your lowest safe temperature of 58°F, or draw the Away temperatures while heating was off. The plan's high-cost steps now give the temperatures really held, and leave out a step that changes nothing. Only what was shown was wrong; the thermostat was set correctly.

### Developer
- `chart_setback.setback_band` draws the Away and Vacation hours in the engine's order: widen, hold, then the safe temperatures.
- Signed 16 scenarios for #1983, #1984, #1985 and #2004 (211 signed in total).

## [1.0.93] — 2026-12-23

### Fixed
- **#2004: The daily briefing shows your comfort periods' temperatures.** The summary only gave the normal temperatures, even on a day with comfort periods. Below them it now lists each period left today with its own temperatures and times, for example "Comfort Period Office: 71–76°F, 8:00 AM to 5:00 PM".
- #2004: On a phone, the Settings tab's Comfort Periods section no longer cuts off the cooling temperature. Each period is now a short list, like the rooms.

### Developer
- #2004: `generate_briefing(comfort_periods=)` takes the zone's `LivePeriods`; `_todays_periods` clips them to the waking hours and applies the Prefer savings margin and the safe limits. New tests run a period together with high-cost periods, a fireplace, the safe temperatures, bedtime with a bedroom sensor, steering rooms and room offsets. `tests/settings_periods_2004.cjs` checks the phone layout in CI.

## [1.0.92] — 2026-12-23

### Added
- **#2004: See your week on the Status tab.** When a zone uses a Home Assistant schedule for its comfort periods or its awake hours, the **Next 24 hours** card gets **Day** and **Week** views: when each comfort period applies, its temperatures, and each night. Hover, tap or tab to a block for the details, including what comes first when two overlap. It is read-only; the times are edited in Home Assistant.
- **#2004: The same calendar as a card for any dashboard.** Choose **Add card**, then **Climate Advisor schedule**, and pick the zone. Nothing to install.
- **#2004: `climate_advisor.get_schedule_week`** returns the calendar for scripts and templates. Read-only.

### Developer
- #2004: `schedule_week.zone_schedule_week` builds the calendar once, for `settings_extra` (`schedule_week`, which replaces the unused `comfort_period_week`) and for the service. `ca_week_view.js` draws it on the Status tab and in the card; both dashboard cards share one base class in `ca_rooms_card.js`.

## [1.0.91] — 2026-12-23

### Added
- **#2008: Each day can have its own wake-up time and bedtime.** Create a Home Assistant schedule that is on while your household is awake, one block a day from wake-up to bedtime, and pick it as **Awake Schedule** in Configure > Schedule. The night is the gap between two blocks, so later weekends or shift work need no automation. For a bedtime after midnight, continue the block on the next day. A day without a block, and a schedule that cannot be read, use the normal Wake-up Time and Bedtime. While a schedule is in use, the Wake-up time and Bedtime entities show the coming times and cannot be set. Left empty, nothing changes.

### Fixed
- **#2008: The help text for Wake-up Time was wrong.** It said Climate Advisor starts warming or cooling before this time. The comfort temperature starts at the wake-up time, as it always has.

## [1.0.90] — 2026-12-23

### Added
- **#2004: Comfort Periods: other temperatures at set times, without an automation.** Under Configure, Comfort Periods, pick a Home Assistant Schedule helper (or any on/off entity) and give it its own heating and cooling temperatures, for example a warmer morning or the days you work from home. Up to 5 per zone; when two are on at once, the first in the list applies. A period starts and ends exactly when its schedule does, and the plan, chart, forecast and briefing show it ahead of time. Away, Vacation, sleep hours and a change at the thermostat come first. If the schedule can't be read, your normal comfort temperatures apply and Climate Advisor tells you. Your comfort temperature settings are never changed, and with no periods nothing is different.
- The docs recipe "Different temperatures through the day" now also sets the cooling temperature.

### Developer
- #2004: `comfort_periods.py` (records, `LivePeriods`, `comfort_setting(config, key, at=)`) and `comfort_period_runtime.ComfortPeriodWatch`. Runtime code reads the comfort temperature in force through `comfort_setting`; `test_every_reader_of_the_saved_comfort_setting_is_a_decision` lists the functions that read the saved setting on purpose.

## [1.0.89] — 2026-12-23

### Added
- **#2009: New Heating system choice, Single room heater.** For one heater without ducts, such as a gas wall heater, a pellet stove with a thermostat or an electric heater. The Rooms card no longer suggests turning a valve you don't have: it says rooms away from the heater are normally cooler and points to each room's **Target offset**. Blower features are left out, and an air conditioner in the same zone works as before. Climate Advisor learns how the heater's warmth builds up and fades, like it does for radiators. Changing from Radiators keeps what was learned. Homes on another Heating system don't change. A stove you light by hand can't be controlled.

### Developer
- #2009: `heating_system` value `room_heater` (`EMITTER_HEATING_SYSTEMS`; `VALVE_HEATING_SYSTEMS` is the valve wording's list). In such a zone the Rooms payload's heating `advice` is `cooler_is_normal` / `warmer_is_normal` instead of `open_more` / `close_a_bit`, and they are not ranked in `suggestions`. An older version reads the value as forced air. Model comparison: `tools/sim_harness/room_heater_sweep.py`.

## [1.0.88] — 2026-12-23

### Added
- **#1987 (alpha): Climate Advisor can learn from how hard your heating really works.** A modulating boiler or heat pump that runs for hours at a third of its power was learned as if it ran flat out. Choose an entity that reads its output from 0 to 100 as **Heating Output** (Configure, Core) and the nightly learning counts heating by the real output. Time it cannot be read, and heating recorded before you chose it, is left out. It applies to the main thermostat and changes no control; forecasts still picture the heating as on or off, which is why it is marked alpha. Without the setting, nothing changes.

## [1.0.87] — 2026-12-23

### Added
- **#1987: New Heating demand sensor, 0 to 100 %.** For heating that turns up and down (a heat pump's water temperature, a positional valve, a staged heater), each zone that can heat gets a sensor that says how much of its full output the heating should give right now to hold the temperature in force. Your own automation can follow it; Climate Advisor never sends it to a device. It learns your house by itself, checks itself every night against the last heating days, and stays empty, with the reason, until it is accurate enough. The [settings guide](docs/configuration-options.md#heating-demand-issue-1987) has an example for a water temperature.

## [1.0.86] — 2026-12-23

### Added
- **#1587: The Rooms card tells you how to make the blower learning faster.** Blower tests run only while the home is away, so a home that is rarely empty learns slowly. While this season's learning is unfinished, the card now says so and names the setting that helps: **Blower Tests While Home** (Settings, off by default), which adds up to 3 short tests a day, never during sleep hours. The hint goes away once the season is learned or the setting is on.

## [1.0.85] — 2026-12-23

### Fixed
- **#1970: Outside UTC, the plan says the weather pre-cool's time in your local time.** The plan's sentence gave the UTC clock time (for example "7:30 AM: CA pre-cools the house" for a pre-cool at 2:30 AM in Chicago). The pre-cool itself always ran at the right time, and Next Automation showed the right time.

## [1.0.84] — 2026-12-23

### Fixed
- **#1983: On a Celsius install, a backup thermostat no longer starts at once after the wait.** When the zone reads its temperature from the thermostat and that thermostat stops responding, Climate Advisor read the other thermostat's room temperature (for example 18 °C) as Fahrenheit, so the room looked far below every safe temperature and the backup started right away, whatever the Backup takeover choice. It is now read in your unit.

### Developer
- #1970: `operation_timeline` steps store their time in the household's zone (the sentence text followed in 1.0.85).
- Real-HA tests that assumed °F or UTC now run in every zone and unit of the matrix: `test_heat_sources_1546.py` (marked `unit_sensitive`), `test_tou_bank_surfaces_1404.py` and `test_timeline_surfaces_variant_days_1230.py` (marked `tz_sensitive`, their clocks in Home Assistant's zone).

## [1.0.83] — 2026-12-22

### Added
- **#1984: A high-cost period can now turn heating or cooling off.** "During the period" on each time-of-use schedule has a third choice, **Off**. On a heating day, heating stays off for the whole period unless the house gets down to your lowest safe temperature; on a cooling day, cooling stays off unless it gets up to your highest. The thermostat is set to that safe temperature, so it protects the house by itself even if Wi-Fi or Home Assistant is down. If you have not set safe temperatures, the Vacation temperatures are used. When the period ends, your normal temperatures come back on time. Off never makes the house warmer in winter (or cooler in summer) than it would be anyway: while you are away it only changes something when your safe temperature is further from comfort than the Away temperature. Status, the plan, Next Automation, the chart, the daily briefing and the assistant say what is happening, and the Activity log notes when the room reaches the safe temperature (no notification).

### Fixed
- **#1984: While you are away, pre-heating (or pre-cooling) now stops right when a high-cost period starts** for schedules set to Lower or Off. Before, it could carry on into the period until the next half-hour check.

### Developer
- #1984 part C: `during_period` `off` (`engine_inputs.DURING_OFF`); `safety_hold.peak_off_hold`, `automation.tou_peak_off_hold` and `AutomationEngine._peak_off_hold` (reason `HOLD_PEAK_OFF`, the day's edge only, and only when `held_edges` moves it outward), derived in `select_comfort_band` from `tou_peak` (band context `tou_peak_off`); status `status.auto.tou_high_cost_off` and hold sentence `status.hold.peak_off_*`; plan steps `setpoint_change.tou_peak_off_heat_start` / `_cool_start`; activity event `tou_peak_floor_reached`; `_fire_tou_peak_edge` runs the away / vacation bank end it cancels. Pending scenarios `tou_home_heat_period_off_holds_safety_min_celsius_1984`, `tou_home_cool_period_off_holds_safety_max_1984`, `tou_away_heat_period_off_never_warmer_1984`.

## [1.0.82] — 2026-12-22

### Added
- **#1985: Off while nobody is home.** Configure → Occupancy has a new choice per thermostat, **Main thermostat when away** and **Extra thermostat when away** (the second only with an extra thermostat): **Away temperatures** (as before), **Off on vacation**, or **Off when away or on vacation**. A thermostat set to Off is turned off (15 minutes after everyone leaves, at once for Vacation) while another thermostat can heat and cool; the other one keeps the Away or Vacation temperatures. When nothing else can heat (or cool), it is kept at your lowest (or highest) safe temperature instead of truly off, so the house stays protected even if Wi-Fi or Home Assistant goes down. With two thermostats, if the one keeping the job stops responding, the one set to Off starts only when the room passes a safe temperature, whatever the Backup takeover choice, and goes back to Off when the other is back; you get a notification for both. An open door or window still turns heating off, even below the lowest safe temperature. If a safe temperature is blank, the Vacation heating (or cooling) temperature is used instead, and the settings page warns you (submit again to keep it), since a lower (higher) safe temperature saves more. Status, the daily briefing and the Activity log say when a thermostat is off or held at a safe temperature. Applies at once.

## [1.0.81] — 2026-12-22

### Fixed
- **#2000: "Promises missed" no longer blames Climate Advisor for two kinds of normal night.** It could say the house stayed outside your comfort range while Climate Advisor was in control when the bedroom correction had just raised the thermostat as planned, or when your own thermostat change had been on hold for 3 hours and the hold had just ended. Real misses are still reported. How the house is heated and cooled does not change. Entries already in the list stay until they are 30 days old.

## [1.0.80] — 2026-12-22

### Added
- **#1984: Choose what happens during each high-cost period: Normal or Lower.** Each time-of-use schedule now has "During the period". Normal (the default, and every schedule saved before) keeps your comfort range as usual. Lower sets heating lower (cooling higher) at home by the schedule's "Lower by" amount (default 2.2 °C / 4 °F) for the whole period, and never below your lowest safe temperature (or above your highest). When the period ends, the normal range comes back on time. Status, the plan, Next Automation, the chart, the assistant and the Settings tab all show the lowered temperature. Away and Vacation are unchanged.

### Developer
- #1984 part B: `scheduler.Schedule` gains `during_period` (`normal` / `lower`; PR C adds `off`) and `lower_by_f` (°F difference), both stored only when not the default. `engine_inputs.TouPeak` / `EngineFacts.tou_peak`, `scheduler.peak_at` / `peak_windows` / `peak_edges`, `automation.apply_tou_peak` (inside `select_comfort_band`, before `clamp_band_to_safety`, bounded by `setpoint_combinations.safety_limits`), band context `tou_peak_lower`, a period edge timer plus a 5-minute backstop in the coordinator, plan steps `setpoint_change.tou_peak_heat_start` / `_heat_end` / `_cool_start` / `_cool_end`, describe_zone `time_of_use_period`, and the comfort-kept promise excuse `Reading.tou_peak_adjusted`. Pending scenarios `tou_home_heat_period_lower_restores_on_time_1984`, `tou_home_period_lower_manual_change_returns_to_period_band_1984`.

## [1.0.79] — 2026-12-22

### Added
- **#1983: Backup takeover** (Configure, Core settings, shown with an extra thermostat): what happens when the thermostat in use stops responding and the takeover delay has passed. **Right away** (as before): the other thermostat takes over. **Only if too cold or hot**: it stays off unless the room goes past the heating or cooling temperature in force by the **Backup takeover margin** (4 °F / 2.2 °C unless you change it). **Never, just notify**: it stays off unless the room passes your lowest or highest safe temperature (when not set, the vacation temperatures). With every choice it takes over past those safe temperatures, and once it has, it keeps the job until the thermostat in use is back. You get a notification when it stays off, when it takes over (with the room temperature), and, with the last two choices, when the thermostat in use is back. The Status card says which thermostat is not responding and when the other one would start; with Right away the Next Automation card shows when it takes over. The Activity log records each step. Applies at once.

## [1.0.78] — 2026-12-22

### Added
- **#1984: Each time-of-use schedule can limit its pre-heat and pre-cool.** Before a high-cost period Climate Advisor pre-heats to the top of your comfort range (or pre-cools to the bottom). Two new settings on each schedule, "Pre-heat no higher than" and "Pre-cool no lower than", stop it sooner: with a comfort range of 21–24 °C and a limit of 22 °C the house is pre-heated to 22 °C, the pre-heat starts later, and Status, the plan, the chart and the assistant say 22 °C. While you are away the limit applies to the pre-heat above the Away or Vacation temperature the same way. A limit at or below your heating temperature means no pre-heat for that schedule (the form warns, and the activity report says why). Leave them blank for no limit; schedules you already have work exactly as before. The Settings tab shows each schedule's limits.

### Developer
- #1984: Time-of-use schedules may now carry temperature fields (`preheat_max`, `precool_min`, absolute °F), reversing the Issue #786 rule (owner decision 2026-12-22). New activity event `tou_bank_limited`; `TOUPhaseResolution.limited` / `limit_f`; three pending scenarios.

## [1.0.77] — 2026-12-22

### Fixed
- **#1983: A short Wi-Fi drop no longer starts the other thermostat.** In a zone with two thermostats, when the thermostat in use stopped responding for a moment, the next command could go straight to the other one (a pellet boiler, for example), which then started without any notification. After a restart with the thermostat offline, the other one took over at once. Now the other thermostat takes over only after the one in use has been unresponsive for the whole **Backup takeover delay**, also after a restart, and you are always told when it does. Meanwhile commands go to the thermostat in use, as in a zone with one thermostat. Picking the other thermostat (or Both) yourself still makes it run at once.

### Added
- **#1983: Backup takeover delay** (Configure, Core settings, shown with an extra thermostat): how long the thermostat in use must stay unresponsive before the other one takes over. 2 minutes unless you change it, 1 to 60 minutes. Applies at once.

## [1.0.76] — 2026-12-22

### Added
- **#1983: Lowest and highest safe temperatures.** Configure → Temperature Setpoints has two new optional settings, Lowest Safe Temperature and Highest Safe Temperature. When set, no heating temperature Climate Advisor uses goes below the lowest one (comfort, away, sleep, vacation and a time-of-use widening included), and no cooling temperature goes above the highest one. The Heat and Cool Threshold sensors show `at_safety_limit` while a safe temperature sets the edge. The page refuses a lowest safe temperature at or above a cooling temperature (and the mirror), and warns when a safe temperature overrides another temperature on the page or is low enough for pipes to freeze. They apply at once, without a reload. Left blank, nothing changes.

## [1.0.75] — 2026-12-22

### Fixed
- **#1982: The Rooms card shows times in Home Assistant's time zone.** When the browser was in a different zone from Home Assistant, the bedroom sensor's "steers while you sleep, until 6:30 AM" quoted the wake time shifted by the difference between the two zones (for example "until 12:30 AM"). The wake time is now shown as set. With no Home Assistant zone available, the steering, blower test and chart times show the clock the integration sent instead of the browser's.
- **#1982: The same shift on the Analysis and Settings tabs.** The learned sun peak on the Analysis tab, and time-of-use start and end times on the Settings tab for people using the 12-hour clock, were moved by the difference between the browser's and Home Assistant's zones. They are now shown as set.

### Developer
- #1982: Tests that assumed Home Assistant runs in UTC now give their times in the household's zone and run in the time-zone matrix.

## [1.0.74] — 2026-12-21

### Developer
- #1978: `python scripts/test.py` names a test path that does not exist and stops (exit 4), also with workers on, where pytest-xdist only said "no tests ran" and skipped the other named files too.

## [1.0.73] — 2026-12-21

### Developer
- **#1970: Time-of-day and temperature-unit behaviour is now tested in other time zones and in Celsius.** Every change is checked in several home time zones (including half-hour offsets, southern-hemisphere clock changes and a zone a day ahead) and on a Celsius install, and a nightly run covers the whole test suite the same way. A fix for a time-zone or unit problem now has to come with a test that runs in those settings.
- **#1976: Developer tooling only, nothing changes in the integration.** The nightly replay of the golden scenarios on a Celsius install now judges all 195 of them (37 were left out). Card text and temperatures are compared by meaning in the install's unit, commanded setpoints in thermostat steps, and the harness hands the engine the reading a Celsius sensor reports.
- **#1973: Tests: named device profiles for thermostat and fan quirks.** Developer-facing only; nothing changes in the house. A device that misbehaves (a setpoint reported late or rounded, a mode ignored, a fan that ignores off) is one name in every test tier, and a fix for such a device now needs a test that uses its profile.
- **#1972: Weekly mutation testing of the decision code (no change in behavior).** Line coverage shows the code ran, not that the tests would notice it being wrong. Every Sunday a new workflow now changes the decisions in `classifier.py` and `automation.py` one at a time (a `<` made `<=`, a constant nudged) and checks that the unit tests covering that function fail. `classifier.py` runs in full each week; `automation.py` runs in 74 small fixed slices, 8 a week, with the functions changed in the last 7 days first, so every function is checked within 10 weeks. The report (catch rate per module slice, surviving mutants by function) is in the run summary. It only reports until the first full rotation has set a floor for every slice; after that a drop below a floor fails the run and goes to the failure diagnosis. Equivalent mutants are recorded with a reason in a ledger, and a stale entry fails. Runs on Linux (CI, the dev container); `python tools/mutation_run.py` runs the same plan locally.
- #1971: `python scripts/test.py check` runs every check the CI pull-request gate runs (lint, secret scan, Node and browser checks, both test tiers, isolation, typing and coverage ratchets) with a pass/FAIL line per step. The pre-push hook now runs all of it instead of only the unit tests. `--only`, `--skip`, `--changed`, `--tier` and `--list` run a labelled subset for inner loops; a test fails when the step list and the workflow disagree.
- **#1974: Developer tooling only, no change to the integration.** `python scripts/devenv.py run -- <command>` runs the Linux-only checks (the real Home Assistant tier, mutation testing, the Node and browser checks, the secret scan) in a Docker container that matches CI, from Windows or Linux and from any git worktree. Files that run under Linux (`*.sh`, Dockerfiles) are now forced to LF in `.gitattributes`.

## [1.0.72] — 2026-12-20

### Changed
- **#1968: Home Assistant's assistant now says when a radiator / underfloor setting does nothing.** Ask it to check your setup, and it names Radiant overshoot control turned on, or the Radiator / underfloor model chosen as Prediction or Comparison engine, on a zone whose Heating system is not radiators or underfloor. There the setting does nothing (the standard model is used, or no comparison runs). It says to set Heating system to radiators or underfloor in Configure → Core Settings, or to turn the setting off or choose another engine.

## [1.0.71] — 2026-12-20

### Changed
- **#1943: Home Assistant's assistant explains how to set up Radiant overshoot control.** Ask "How do I set up radiant overshoot control?" and the assistant now says it needs radiators or underfloor heating, shows the zone's Heating system next to the setting, says it also starts the bedtime setback a little early, and that while it acts Target Temperature, Heat Threshold and the heating group demand show the lowered value (with a `coast_adjusted` attribute, also with the Automation switch off) so your own automation can follow it.

## [1.0.70] — 2026-12-19

### Changed
- **#1956: Radiant overshoot control (the early test feature, off by default) now leaves the heating-rate learning alone.** When it sets the thermostat 1 °F lower, and when it puts your setting back, the heating run and the warm-up after it are still learned as one normal run, as for Humid Overcool. Before, each of these runs was cut short and the warm-up after the stop was not learned.
- While it acts, the thermostat card on the Status tab says so in one line: "Letting the stored heat coast: target 1°F lower until 14:35", or "Stopped early for bedtime: the stored heat keeps the room warm".

## [1.0.69] — 2026-12-19

### Added
- **#1956: Radiant overshoot control, an early test feature for radiator and underfloor homes (off by default).** Turn it on per zone in Configure → Advanced. When the heat stored in the radiators or floor would carry the room more than 0.5 °F past your temperature, Climate Advisor sets the thermostat 1 °F lower so the boiler stops sooner, then puts your setting back once the room has peaked, has fallen 0.5 °F under it, or after 4 hours. It never acts in the sleep window, with a window open, while away or paused, or during your own change, and needs the heating to have run 10 minutes (15 for underfloor). The Activity report says when it starts and ends. With it on, the bedtime early stop also works on a radiator or underfloor zone whose main forecast engine is not the radiator model.
- While it acts, Target Temperature, Heat Threshold and the heating group demand show the lowered value, with a `coast_adjusted` attribute (reason, how much lower, until when), also with the Automation switch off. If Climate Advisor does not drive your heating, your own automation can follow these. No new entity.

### Changed
- **#1956: the bedtime early stop on radiator and underfloor zones starts a little later.** It now starts three quarters of the time the room keeps warming after the heating stops (was the whole time), at most 90 minutes before bedtime for radiators and 60 for underfloor. It never starts when the room would fall more than 1 °F under your temperature before bedtime (was up to 1.5 °F). In the radiator test scenario the setback now starts 20 minutes before a 22:30 bedtime instead of 25.
## [1.0.68] — 2026-12-19

### Added
- **#1956: radiator and underfloor zones now watch every heating run end.** After each stop Climate Advisor records how far and how long the room kept warming, next to what the Radiator / underfloor model expected, and marks a run disturbed when a window or door was open, the fireplace burned, the outdoor temperature swung, someone changed the thermostat, heating restarted or the power was lost. From the undisturbed runs it learns how much the room really overshoots compared with the model. The Debug tab's radiator / underfloor group shows the runs watched, the average overshoot and time to peak, the learned correction and the share of the expected warm-up a bedtime early stop uses; the diagnostics download has the recent runs. Nothing changes how the heating runs yet.

## [1.0.67] — 2026-12-19

### Changed
- **#1943: Home Assistant's assistant knows about the "Whole-house fan recommended" sensor.** Ask "Should I run the whole-house fan?" and the assistant now hears whether Climate Advisor would run it now, why (the sensor's own reason, such as "Too humid outside") and whether the fan runs, also with the Automation switch off. Zones without the whole-house fan mode are not told about it. Asked how to set up a whole-house fan, it now also says that an on/off helper can be the fan, and that your own automation can use the sensor to run a fan Climate Advisor cannot switch.

## [1.0.66] — 2026-12-18

### Changed
- **#1939: fewer cards on the Status tab.** The readings now fit one row: the thermostat, Room steering, Outdoor · Today, Doors & windows · Fan, and Occupancy · Comfort.
  - Each thermostat has one card. The zone's other indoor sensors are a short line on it ("Indoor sensor 68.2°F"), shown only when they read differently from the thermostat. "Climate Advisor wants" is on its own line, and a cooling or heating lockout shows only while it matters (not a cooling lockout while the thermostat heats).
  - The bedroom sensor's reading is a line on the Room steering card ("Bedroom 67.1°F"), or on the thermostat card when the zone has no Room steering card.
  - The outdoor sensor and Today are one card: the outdoor reading, the forecast, the kind of day with tomorrow, and how long the system ran. It opens Days on the Analysis tab. Prediction accuracy stays on the Analysis tab.

## [1.0.65] — 2026-12-18

### Added
- **#1940: a "Whole-house fan recommended" entity.** Zones with the whole-house fan mode get `binary_sensor.<zone>_whole_house_fan_recommended`. It is on while Climate Advisor's own fan decision says the whole-house fan should run now to cool the house with outdoor air: a window open, cooler air outside, the house warm enough, no fire, no humid or unsuitable outdoor air, no heating or cooling change of yours. It says the same with the Automation switch off and whoever runs the fan, so your own automation can run a fan Climate Advisor cannot switch. The `reason` attribute says why, `detail` names the rule that decided, `fan_running` says whether the fan runs. Climate Advisor never commands anything from it. See "Whole-house fan recommended" in the configuration options.
- **#1941: an on/off helper as the whole-house fan.** The Fan Entity setting now also accepts an `input_boolean` helper. Climate Advisor turns the helper on and off exactly as it would a fan or switch (and turns heating and cooling off while it runs); your own automation follows the helper and runs any fan. The setting's help text says so in every language.
## [1.0.64] — 2026-12-18

### Added
- **#1943: Home Assistant's assistant gives register advice, says what Climate Advisor does and what you have not set up yet.** Ask "What does room steering report, and should I adjust any registers?" and the assistant gets which rooms steer now and why, and each room's advice in the Rooms card's own words (for example "Open the register more"), why, any caution, which to change first, and the card's note to change one or two at a time. Ask "What have I not configured in Climate Advisor?" (with the **Home Assistant** option ticked in the AI agent) and it lists the optional features a zone does not use yet, such as a fireplace, a whole-house fan or time-of-use rates, each with what it would add, next to the setup problems. "What does Climate Advisor do?" gets a short overview.
- The README's assistant demo now asks five questions, and the assistant has its own section near the top of the README.

## [1.0.63] — 2026-12-18

### Added
- **#1943: Home Assistant's assistant explains how to set up each feature.** Ask "How do I configure a fireplace in Climate Advisor?" (with the **Home Assistant** option ticked in the AI agent) and the assistant gets the fireplace steps in order: what the feature does, what you need first, and each setting with its own label, help text and where to change it. The same works for rooms, room steering, the whole-house fan, a ventilator, two thermostats, the bedroom sensor, time-of-use rates, notifications and every other feature. Part of a setting's name is enough ("debounce"), and small typos are forgiven.
- **#1943: checking the setup now also covers the fireplace signal, the fireplace room sensor, the extra thermostat, the bedroom sensor, the humidity sensors, the AI Task entity and each room's sensor, in use signal and balance signal.** The assistant says when one is missing or unavailable and where to change it. This adds no dashboard warning and no notification.

### Fixed
- **#1943: the assistant showed every room setting and time-of-use schedule field as "not set".** It now gives each room's or schedule's own value. Form choices such as "Manage room" and "Delete this room" are no longer listed as settings, and the fireplace settings link the fireplace section of the documentation instead of the Sensors & Fan table.

## [1.0.62] — 2026-12-18

### Changed
- **#1943: Home Assistant's assistant can tell you today's plan and what each feature is doing.** Ask "What's my Climate Advisor plan for today?" and the assistant now gets the day's plan (the same list of steps as the daily briefing), the short daily briefing and tomorrow's high and low, not only the next step. It also gets the live state of each feature your zone uses, and only those: the fireplace (burning, holding the heating and at what temperature, its room), room steering (which rooms steer, how far the thermostat is pushed, or why the rooms are not steering now), what keeps outdoor air out (the Humid-Air Guard, "Outdoor air not suitable") and why the whole-house fan is off, the heat source of a zone with two thermostats, the ventilator (running, outdoor-air mode, whether outdoor-air ventilation is recommended now), whether the bedroom sensor is in charge at night, and learning (the Thermal learning switch, why it is not learning now, how many suggestions wait). The answer is in English for the assistant whatever your Home Assistant language, and asking changes nothing.
## [1.0.60] — 2026-12-18

### Added
- **#1939: a Room steering card on the Status tab.** When rooms can steer the thermostat, the readings row shows who steers it now: the rooms by name (for example "Living room, Kitchen"), the bedroom during sleep, the main sensor when no room counts right now, or Paused with the reason in plain words. The line under it shows how hard it pushes (red ▲ warmer, blue ▼ cooler) and the rooms' reading against their target, or until when the bedroom steers. A blue bar on the left marks it while rooms or the bedroom steer. Zones without steering rooms do not show the card.
- **The cards are links.** Click (or tab to and press Enter on) a Status card to open the section with its details: the thermostat card opens How it ran, Outdoor opens Prediction accuracy, Today and Occupancy open Days, Room steering opens Rooms, Doors & windows · Fan opens the Debug event log showing door, window and fan events, CA next opens the plan, and For you opens where its advice comes from. The Analysis summary tiles work the same way (Manual changes opens the event log showing manual changes). The section opens, scrolls into view and flashes briefly; Back returns to the Status tab where you were. A small arrow in each card's corner shows it is a link.

### Changed
- **Shorter Status cards.** The thermostat card no longer repeats what the Room steering card and CA next show, the Outdoor card says "Forecast 41.7°F · corrected 39.9°F" on one line, and the Today, fan and Promises missed lines are shorter. A sensor that is not responding is told once, in the banner at the top.

## [1.0.59] — 2026-12-17

### Fixed
- **#1934: the dashboard loads its new files together after an update.** After updating to 1.0.58, the Analysis tab's Rooms section could show "Could not load the rooms: Cannot set properties of null (setting 'textContent')", and a hard refresh did not help: the browser ran the new page with an older copy of one of its scripts that it had kept from before the update. Every script, style and translation file of the dashboard and the accuracy page, and every link between them, now carries a version that changes whenever any of those files changes, so the browser fetches the new files together. On HTTPS installs Home Assistant's own offline cache keeps a file by its exact address, so only a new address brings the new file. The Rooms dashboard card also loads its translations with its version.

## [1.0.58] — 2026-12-17

### Added
- **#1930: the Rooms section as a card for any Home Assistant dashboard.** Edit a dashboard, choose Add card, pick **Climate Advisor rooms** and choose the zone (in YAML: `type: custom:climate-advisor-rooms-card` with the zone's `entry_id`). Climate Advisor loads the card for you; there is nothing to download or add as a resource. The card follows your dashboard's theme and your Home Assistant language, refreshes every 5 minutes and when a room's reading changes, and says plainly when the zone is gone or Climate Advisor isn't running. See [Rooms card for any dashboard](README.md#rooms-card-for-any-dashboard).
## [1.0.57] — 2026-12-17

### Changed
- **#1930: a new Rooms section on the Analysis tab.** One shared timeline shows the last 24 hours for every room: when the heating ran, a strip per room for in, under or over its target, a line under a room's strip while it was steering the thermostat (red for a warmer push, blue for a cooler one, stronger for a bigger push), and a small meter with the room's target, its reading now and its 24-hour average. A key sits under the chart.
- A table shows each room between heating and cooling runs (24 hours and 7 days), how it compares with the main sensor while heating or cooling (7 days, colour coded) and how long it steered (24 hours and 7 days). A room still collecting data says "Learning"; point at the info icon to see how much it has seen.
- What to change is listed room by room, rooms that need a change first, with the reason on a second line. A room steering the thermostat now has a Steering label at the end of its line; point at it to see why. A warning triangle shows when a change would likely overheat or overcool the room while the system runs. Radiators and underfloor heating get valve wording, and both seasons show when both have data. A room that is not in use is greyed.
- The blower balancing, the damper and valve signals and the steering setup with its 24-hour thermostat chart are now collapsed sections under the suggestions. The blue steering box and the "outside its target today" line are gone.
- Notes behind a warning triangle or an info icon now float above the page, so opening one never changes the size of a section or adds a scroll bar.
## [1.0.56] — 2026-12-17

### Changed
- **#1930: the Rooms register advice now looks at how each room holds its own target between heating and cooling runs.** A room that sits below its target while the system rests is told to open its register more, one that sits above is told to close it a bit (0.5 °F or 0.3 °C over the last 7 days, after 6 hours of observation). Before, the advice compared the room with the main sensor only while the system ran, which missed rooms that cool down or warm up between runs. A warning now appears on the advice when the change could overheat or overcool the room while the system runs.
- The Rooms data now also has, for each room, the last 24 hours as below, inside or above its own target, its 24-hour average, how far it drifts between runs over 24 hours and 7 days, and the hours it steered the thermostat; and for the zone, the heating and cooling runs of the day and who steers the thermostat right now (the rooms, the bedroom sensor, a remote main sensor, Away, or the main sensor).

### Added
- New service **`climate_advisor.get_rooms`**: returns a zone's Rooms data as a response, for your own scripts and cards. Read-only.
- The chart history now records which rooms steered the thermostat, and by how much, each time it is written. Rows written before 1.0.56 do not have it, so the steered hours start counting from the upgrade.

### Fixed
- A room's **minutes outside its target** (the comfort demand sensor's `minutes_outside_target`, also on the Rooms card) now counts only the time the room was really outside its target. Before, a room that had just come back inside its target still counted until it was well inside.

Downgrade note: an older version ignores the new chart history field (which rooms steered), and the Rooms advice goes back to the offset from the main sensor while the system runs.

## [1.0.55] — 2026-12-17

### Changed
- **#1928: warnings on the dashboard now look the same everywhere and no longer take over a card.** A note about one item is now a small warning triangle (an exclamation point in a triangle) next to that item instead of a large coloured box. Point at it, tab to it or tap it to read the note; press Escape or tap elsewhere to close it. This covers the notes on a report (a report that was cut short or is missing sections, on the report's top line) and the whole-house fan note on the Activity record (on the Event column heading).
- Banners that need you to act stay at the top as before (automation is off, a sensor or the weather is not responding, a reload is needed, automation paused by an open door or window, the AI limits check before a run, an AI report that failed), and now start with the same triangle.

## [1.0.54] — 2026-12-17

### Fixed
- **#1920: a fire no longer stops the rest of the home from being heated through room steering.** While the fireplace burns, the fireplace room is left out of room steering, so the other rooms steer and stay at temperature. It comes back once it is within about 1 °F of the main sensor after the fire goes out, 6 hours later at most. If it is the only steering room that counts, the thermostat follows its normal target and the Rooms card says the fireplace room is left out while the fire burns. The fireplace room is also left out of blower balancing and its register advice for that time.
- New room setting **Has the fireplace** (Configure > Rooms). With no room set, the room whose sensor is the Fireplace Room Sensor counts as the fireplace room. For the best result give that room a temperature sensor placed away from the fireplace, out of its direct heat. See [the fireplace room](docs/configuration-options.md#the-fireplace-room-issue-1920).
- The time thermal learning waits after a fire now uses the fireplace room's own sensor, and is 4 hours when that sensor gives no reading.

Downgrade note: an older version ignores the room's Has the fireplace setting, and the fireplace room steers during a fire again.

## [1.0.53] — 2026-12-17

### Added
- **#1914: a heat-recovery or energy-recovery ventilator (ERV, HRV) as an input.** Three optional settings in Configure > Sensors & Fan: **Ventilator Running** (on while it runs through its heat-recovery core), **Ventilator Outdoor-Air Mode** (on while outdoor air comes in without recovery: bypass, a fresh-air damper, a supply fan) and **Ventilator Level** (0 to 100 for a multi-speed unit). Climate Advisor never turns the ventilator on or off.
  - The hours it runs, and the hour after it stops, are no longer learned as the house leaking: they stay out of the closed-house rate.
  - Climate Advisor learns two rates of its own from those hours (windows closed, heating and cooling idle): one for heat recovery and one for outdoor-air mode. Until one is learned, nothing changes for those hours.
  - The forecast uses them: heat recovery in the hours the ventilator usually runs (its pattern over the last 14 days; the hour now follows what it is doing now), outdoor-air mode while it is on now.
  - Each chart log row of a zone with a ventilator records its two modes. A ventilator entity that cannot be read is reported like any other entity and counts as off.
- #1914: the v4 house model now learns what a mechanical ventilator (ERV or HRV) does to the house, separately for heat recovery and for outdoor air brought in around the core (bypass). Until now the hours it ran were learned as the house itself leaking, so a house with a ventilator looked leakier than it is and forecasts ran cold when the ventilator was off. The house's own leak is now learned from the other hours, and the forecast uses the ventilator's effect for the hours it is expected to run. Until Climate Advisor has seen the ventilator run for a while, that part is not used, and a house without a ventilator predicts exactly as before.
- Models learned before this update keep working unchanged and add the ventilator's effect at the next nightly fit. Nothing they learned is thrown away.
- #1914: **Outdoor-air ventilation recommended.** In a zone with an outdoor-air ventilation entity (an ERV bypass, a fresh-air damper or a supply fan), a new sensor is on while bringing outdoor air in that way would save heating or cooling now. It decides the same way as the window advice, with the rate Climate Advisor learned for your bypass, but the house stays closed, your thermostat keeps working and a period can run at night. It shows why it is on or off, the next start and stop, and the heating and cooling minutes it expects to save. It is off with "Still learning" until Climate Advisor has seen the bypass run often enough. Climate Advisor never turns your ventilator on or off: use the sensor in your own automation.

Downgrade note: an older version ignores the new ventilator settings, the learned ventilator rates and terms, and the new chart log fields, and keeps everything else; the Outdoor-air ventilation recommended sensor goes away.

## [1.0.52] — 2026-12-17

### Added
- **The comfort, away, sleep and vacation temperatures are now entities.** Each zone has eight temperature entities (Comfortable, Away, Sleep and Vacation, heating and cooling), the same values as in Configure, in the zone's unit. An automation, a dashboard or a voice assistant can set them, for example a warmer temperature during a nap. A change is saved and applies at once, without a reload; Climate Advisor sending the new temperature to the thermostat is not counted as a manual change. A temperature outside 40-95 °F, or a heating temperature at or above the cooling one of the same pair, is refused with an error. The morning briefing keeps the values it was written with. See [temperatures as entities](docs/configuration-options.md#comfort-away-sleep-and-vacation-temperatures-as-entities-issue-1915).
- **Saving only these temperatures in Configure no longer asks for a reload.**

Downgrade note: an older version removes the eight temperature entities, and automations that set them stop working.

## [1.0.51] — 2026-12-17

### Changed
- #1698: the docs explain how to use a zone's fireplace signal for heat that comes from elsewhere, such as a heated house warming a sunroom through an open door, and that **Fire Holds Heating at Away** must be on for the zone's own heater to be held back.

## [1.0.50] — 2026-12-16

### Changed
- **The Analysis tab is now a weekly check-in.** It starts with five tiles (comfort score for the last 14 days, window advice followed, heating and cooling time per day, manual changes, promises missed), then the suggestions, then the Rooms card. Everything else is in a "More detail" card, in rows you open when you want them: Days, Promises missed, How it ran in the last 24 hours, Your house, Prediction accuracy and Reports. Nothing was removed from the tab, and nothing moved to the Debug tab.
- **The Rooms card starts with one sentence saying what is steering the thermostat now,** for example the bedroom sensor while you sleep, with the thermostat setting and when room steering comes back. The bedroom row is marked "In charge now (sleep)", rooms are not marked as counting while room steering is off, and the 24-hour push is one chart. The blower is one summary line; its details open on request.
- **Days** keeps all three days and every row. On a phone each day is its own list. A row is hidden only when it is empty on all three days.
- **Prediction accuracy** is now shown in full inside its row on the Analysis tab (chart and table). The stand-alone page and the Debug tab's link to it are unchanged.

### Added
- **Promises missed lists every miss in the last 30 days.** Each miss shows the date and time, which promise it was, what happened, and what you can do about it (or that it is Climate Advisor's own mistake to report). Climate Advisor starts recording the time of each miss when you update; misses from before the update are listed by day as "time not recorded". At most 50 misses are kept per promise; the counts stay exact.

Downgrade note: an older version ignores the recorded times of misses and keeps the counts.

## [1.0.49] — 2026-12-16

### Added
- #1911: the dashboard's Settings tab now shows each room's settings, in a new "Rooms and balancing" group: its temperature sensor, whether it steers the thermostat (heating, cooling or both) and when (always, on a schedule with its times, during sleep or while the room is in use), its target offset, priority, in-use signal, and balancing with its on/off signal. A setting that is not set shows what is used instead. The empty room margin and the blower balancing settings move from "Sensors" into the same group.

### Fixed
- #1911: "AI Task Entity" is now listed with the other AI settings instead of under "Other".

## [1.0.48] — 2026-12-16

### Changed
- **Clearer suggestions on the Analysis tab.** Four suggestions now start with what you can do, and no longer repeat a number that a tile above them already shows:
  - Many manual thermostat changes: suggests changing your comfort temperatures in Settings so Climate Advisor holds them for you. When your changes follow a pattern, it says to try raising (or lowering) the comfort temperature by your usual change, and at what time of day you usually make it.
  - Windows rarely opened when advised: says opening them is optional, that Status shows the times and sends a reminder, and that with them closed the heating or AC keeps the house comfortable using slightly more energy.
  - Long heating or cooling runs on mild days: suggests checking for a door or window left open without a sensor, or widening your comfort range in Settings, then gives the mild-day average.

## [1.0.47] — 2026-12-16

### Fixed
- #1904: with v3 turned off (neither the prediction engine nor the comparison engine), the "How each model has scored" table and the Debug tab's line no longer compare the Standard model with v3 at all. Before, v3's older predictions from earlier in the 30 days still counted, so the v3 column and "beats both v3 and \"no change\"" kept showing after v3 was turned off.

## [1.0.46] — 2026-12-16

### Changed
- #1903: **the Rooms card's push line now shows only the rooms' steering.** The 24-hour "Push" line in the Steering section shows how far the rooms themselves pushed the thermostat. The bedroom sensor's night adjustment, a remote main sensor and the lower setting on humid days no longer appear on it; they still show on the thermostat setting line next to it. Climate Advisor starts recording the rooms' push when you update, so for the first 24 hours the earlier part of the line is left blank, and the card says so.

Downgrade note: an older version ignores the newly recorded push, and its Rooms card goes back to showing every adjustment on the push line.

## [1.0.45] — 2026-12-16

### Fixed
- #1904: the "How each model has scored" table no longer compares the Standard model (v4) with v3 when v3 has made no predictions. With v3 turned off, or before it has recorded anything, each row is judged against "no change" only, the v3 columns are left out, and the verdict reads "The Standard model beats \"no change\" in N of M scored rows". Where v3 ran for only part of the last 30 days, a row is compared with v3 only over the times v3 made predictions, and the verdict says how many rows had them. The Debug tab's backtest line uses the same wording.
- #1904: the verdict no longer reads as a contradiction such as "0 of 4 scored rows (4 not scored yet)". Rows not scored yet are now added as "4 more rows not scored yet", and when nothing is scored yet the verdict only says how many rows are not scored yet.

## [1.0.44] — 2026-12-16

### Added
- #1903: **the Rooms card shows room steering.** For a zone with rooms that steer the thermostat, the Rooms card on the Analysis tab has a new Steering section: whether steering is on now and, if not, why; which group is steering (heating or cooling) and which rooms count now, with each room's priority, whether it is in use and its target offset; the group's combined reading against its target; how far the thermostat is set from the normal comfort target; and a 24-hour line of that push next to the thermostat setting. Temperatures are in your zone's unit.

## [1.0.43] — 2026-12-16

### Added
- #1587 (step 5): **the blower now evens out your rooms while you are home.** In a zone with rooms and a forced-air thermostat, when the rooms are at least **Blower Balancing Start** (2 °F by default) away from their targets and Climate Advisor has learned that the blower helps in the current situation, it runs the blower on its own (no heating or cooling) until the rooms are within 1 °F, for at most 30 minutes, then waits at least 30 minutes before running it again. It only does this while someone is home, with heating and cooling idle and the thermostat's own after-run fan finished. It never runs in observe-only, while the fireplace burns, or when the Humid-Air Guard, Outdoor Air Not Suitable, HVAC Fan Restriction or your own fan override would keep the blower off. It may run during the sleep schedule. It stops early when heating or cooling starts, a fire is lit or everyone leaves. If you change the blower during a run, Climate Advisor leaves it as you set it. Run minutes count toward Fan Minimum Runtime and also teach the learning. The Status card and the Rooms card say when a run is on, and the Activity log lists each run.
- #1587: new entity **Blower would help balance** (`binary_sensor.<zone>_blower_would_help_balance`). It is on when Climate Advisor would run the blower to even out the rooms, even with **Blower Balancing Runs** off, so you can use it in your own automations. It is unavailable while **Blower Balancing Learning** is off. The assistant's zone description and setup check now cover the blower balancing too.

**Upgrade note: this changes what happens in your house.** In a zone with rooms and a forced-air thermostat, once Climate Advisor has learned that the blower helps, the blower may now run on its own for up to 30 minutes while you are home. Turn **Blower Balancing Runs** off for that zone (Configure > Rooms > Room settings) to keep only the learning and the new entity.

Downgrade note: results learned from balancing runs are saved with a new source tag (`balance`); version 1.0.41 or 1.0.42 drops those results when it loads them, and keeps the rest. If you downgrade while a balancing run is on, the older version may not turn the blower back to auto; set it back yourself.

## [1.0.42] — 2026-12-16

### Changed
- #1587 (second and third steps): rooms now have their own targets. Each room's **comfort demand** sensor judges the room against the zone's comfort range plus the room's **Target offset**, so a bedroom kept 2 °F cooler reads "satisfied" when it is 2 °F below the rest of the zone. A room whose **In use signal** is off is judged with the zone's **Empty Room Margin** (2 °F by default) on both sides. A signal that cannot be read counts as in use.
- #1587: while the zone is Away or on Vacation, rooms are ignored for comfort: each room is judged against the zone's setback range only, with no offset and no margin.
- #1587: rooms that steer the thermostat now steer for their own targets. A room that is not in use steers only once it is further than the Empty Room Margin from its target. When the rooms disagree, the highest **Priority** wins; rooms of the same priority are still averaged. A room set to steer "while in use" now also steers while its In use signal cannot be read.

### Added
- #1587: each room's comfort demand sensor has two new attributes: `target` (the room's own range, `low` and `high`; empty while Away or on Vacation) and `minutes_outside_target` (minutes today the room needed heat or cooling against its own target; it starts again at midnight and is kept across a restart; the time Home Assistant was down does not count). The dashboard's Rooms panel shows the minutes, and "Not in use" for an empty room.

Downgrade note: this version saves today's room comfort minutes in the zone's state file (`room_comfort`). An older version ignores them.

## [1.0.41] — 2026-12-15

### Added
- #1587 (step 4): Climate Advisor now learns whether running the furnace blower on its own evens out your rooms. In a zone with rooms and a forced-air thermostat that can run its fan on its own, it watches every time the blower runs without heating or cooling (the thermostat's own fan after a heating run, Fan Minimum Runtime, your own automations), measures how much closer the rooms got, and subtracts how much they would have evened out anyway. It keeps a result for each situation: heating or cooling season, a door or window open, and how long since heating or cooling last ran. After 5 runs a situation says "helps" (the rooms got 0.5 °F or more closer on average) or "doesn't help". The results show in a new section of the Rooms card on the dashboard's Analysis tab and in the new `blower_balance` attribute of the zone's Fan Status sensor. Climate Advisor does not yet run the blower to balance the rooms; that comes in a later release.
- #1587: **blower tests while you are away.** To learn faster, Climate Advisor now turns the blower on by itself for 15 minutes about 10 minutes after everyone leaves, while heating and cooling are idle and the rooms are at least 1 °F apart, then sets it back to auto. At most one test an hour and 6 a day. With **Blower Tests While Home** on (Configure > Rooms > Room settings), tests also run while people are home: at most 3 a day, only when the rooms are at least 2 °F apart, and never during the sleep schedule. A test never runs in observe-only, while the fireplace burns, or when the Humid-Air Guard, Outdoor Air Not Suitable or HVAC Fan Restriction would keep the blower off, and it stops early when heating or cooling starts, a fire is lit or someone comes home. If you change the blower during a test, Climate Advisor leaves it as you set it. Test minutes count toward Fan Minimum Runtime. The Status card says when a test is running, and the Activity log lists each test. Turn **Blower Balancing Learning** off to stop the tests.

**Upgrade note: this changes what happens in your house.** In a zone with rooms and a forced-air thermostat, the blower may now run on its own for 15 minutes while nobody is home. Turn **Blower Balancing Learning** off for that zone if you do not want this.

Downgrade note: this version saves what it learned under a new key (`blower_balance`) in the zone's state file. An older version ignores it. If you downgrade while a test is running, the older version does not turn the blower back to auto; set it back yourself.

## [1.0.40] — 2026-12-15

### Added
- #1587 (first step): new settings for rooms. In Configure > Rooms, each room now has a **Target offset** (for example, keep the bedroom 2 °F cooler than the rest of the zone), a **Priority** (high, normal or low), an **In use signal** (a motion sensor, switch or helper that says someone is using the room; leave it empty if the room is always in use), **Balance this room** (on by default) and an optional **Balance signal** that pauses balancing while it is off. A new **Room settings** choice at the end of the rooms list holds the zone's **Empty Room Margin** and, for a forced-air thermostat with fan modes, four blower balancing switches. The same settings appear on the dashboard's Settings tab. These settings are saved now and used in later releases: **nothing changes in how Climate Advisor runs your house in this version.** A target offset of 4 °F (2 °C) or more shows a warning, because one thermostat serves every room and a big offset can leave the other rooms too warm or too cold; press Submit again to keep it.

### Changed
- #1587: a room that steers the thermostat "while in use" now uses the room's **In use signal**, which replaces the separate occupancy sensor picker in the room form. Rooms you set up before keep their occupancy sensor as their In use signal, and steering works as before.

Downgrade note: this version saves new room fields (`target_offset`, `in_use_entity`, `priority`, `balance`, `balance_entity`) and new zone settings (`room_idle_margin_f`, `blower_balance_learning`, `blower_balance_runs`, `blower_balance_start_spread_f`, `blower_trials_when_home`). An older version ignores them. A room that steers "while in use" also keeps its occupancy sensor in the old field, so an older version keeps steering on it.

## [1.0.39] — 2026-12-12

### Changed
- #1895: the docs now say that turning a zone's **Automation** switch off also stops its notifications, including the daily briefing (the briefing is still written and shown on the dashboard). Only the fireplace notices and the whole-house fan safety notices are still sent. The README's Troubleshooting section has a new "No notifications arrive" entry. Docs only; nothing changes in how Climate Advisor behaves.

## [1.0.38] — 2026-12-11

### Changed
- #1892: holding the heating at your Away temperature while a fire burns is now a setting in each zone, **Fire Holds Heating at Away** (Configure > Sensors & Fan, and the Settings tab, next to Blower Spreads Fire Heat), and it is **off by default**. Before, whenever the fireplace burned and someone was home, Climate Advisor turned the heating down to the Away temperature for the whole house, so rooms the fire does not reach (a bedroom, an office) cooled to, say, 63 °F. Now, with the setting off, heating keeps your comfort range during a fire, and nothing says the heating is held. Everything else about the fire is unchanged: the house is not cooled while the fire burns, the whole-house fan stays off (and is turned off), Climate Advisor's fans wait, the blower still spreads the fire's heat (Blower Spreads Fire Heat), the heat notices still read the fire room, thermal learning still pauses, and the fireplace is still turned off when everyone leaves or after 6 hours on a helper. Turn the setting on to get the hold back exactly as before: heating at the Away temperature, and Status, Next Action, the briefing, the chart and the heat notices say so. The setting applies at once, with no reload: switched during a fire, the heating changes straight away.

**Upgrade note: this changes what happens in your house.** The setting is off for every zone after the upgrade, including zones that held the heating during a fire before. If you want the heating held at the Away temperature while the fire burns, turn **Fire Holds Heating at Away** on for that zone.

Downgrade note: this version saves one new setting (`fireplace_heat_hold`) in the zone's options. An older version ignores it and always holds the heating at Away during a fire.

## [1.0.37] — 2026-12-11

### Added
- #1888: the first setup screen now asks what heats the zone: forced air (the default), radiators or underfloor heating. A radiators or underfloor zone starts learning its radiator model from the first day, and Configure > Core Settings shows the choice you made.

## [1.0.36] — 2026-12-10

### Fixed
- #1880: a Repairs notice you ignored no longer stays hidden forever. Before, if you ignored the "Thermostat reading too high after the heating stopped" notice once, you never heard about another furnace high-limit trip, even when the furnace started tripping several times a day. Now the notice follows Home Assistant's own rule: it is removed once there has been no trip for 7 days, and the next trip after that shows a new notice. While trips keep coming, an ignored notice stays ignored. Switching the Recalibration Guard off removes it.
- #1880: the "Ambiguous zone selection" notice (several zones, and a script or tool asked for data without naming a zone) can now really be ignored. Before, an ignored notice came back with the very next such request, and every restart or reload of a zone removed it. Now it stays ignored while such requests keep coming, is removed after 7 days without one (or when only one zone is left), and shows again when the problem returns. A notice you have not ignored is still updated at every such request.

### Added
- #1880: the furnace-trip notice has a Fix step with three choices: "It's been fixed" (removes it now; the next trip shows a new notice), "Ignore until it stops and comes back" (the same as Home Assistant's Ignore) and "Ignore forever" (it stays hidden through quiet weeks; Home Assistant's Unignore undoes it).

Downgrade note: this version saves the time of the last furnace trip and the "Ignore forever" choice in the zone's state file. An older version ignores them; an ignored notice then stays ignored for good again.

## [1.0.35] — 2026-12-10

### Added
- #1882: a new setting in each zone's Configure > Sensors & Fan, **Blower Spreads Fire Heat** (on by default, so nothing changes on upgrade). In some houses the furnace blower that Climate Advisor runs during a fire pulls the fire room's heat into cold ducts and blows cool-feeling air on people. Turn the setting off and Climate Advisor never starts the blower for the fire, and the fan status never says "running (fireplace)". Everything else about the fire stays: the whole-house fan stays off (and is turned off) while the fire burns, heating holds at your Away temperature, nothing cools the house, Climate Advisor's fans wait, the heat notices still read the fire room and thermal learning still pauses. The change applies at once, with no reload: turning it off during a fire stops the blower Climate Advisor started for the fire (a blower you started yourself is left alone); turning it on during a fire lets the blower start within a few minutes when the fire room is 3 °F or more above the main sensor. The setting is shown in the Settings tab only for a zone with a Fireplace Room Sensor and forced-air heating. If Home Assistant restarts during a fire with the setting off, a blower Climate Advisor had started is turned off.

Downgrade note: this version saves one new setting (`fireplace_blower_circulation`) in the zone's options. An older version ignores it and circulates as before.

## [1.0.34] — 2026-12-10

### Added
- #1881: you can now turn off each kind of notification in Settings. Before, the fireplace notices (for example "It's 74°F in the fireplace room, the top of your comfort range") and four other kinds arrived by push and email every time, with no way to turn them off. Configure > Notifications now has push and email switches for **Fireplace** (one pair covers all seven fireplace notices), **Brief Change Ignored** (a thermostat change that went back by itself) and **Fan Without Indoor Reading**, a push switch for **House Off Target** (heating or cooling has not run for hours; it is never emailed), and the missing push switches for **Grace Expired** and **HVAC Re-paused**. All start on, so nothing changes until you turn one off. Safety notices, such as the whole-house fan running with the heat or AC, are always sent, and the Settings tab now says so. Every notice and its switch: [Notifications](docs/configuration-options.md#every-notice-and-its-switch-issue-1881).

## [1.0.33] — 2026-12-10

### Fixed
- #1876: on a cool night with the windows open, the whole-house fan no longer starts the moment a window opens when the bedroom is only just above the night floor. Its 5-minute minimum run used to take the bedroom 1-2 °F below the floor, and with the window open it stayed there for hours. Window cooling is now ready with the fan off, and the fan starts when the bedroom reaches the night switch-on point (the night floor plus twice the fan step, 68 °F for a 66 °F floor). The Status fan line, the Activity log, the plan and the Next Automation card say "window cooling ready, fan starts at 68°F". The same applies when the HVAC blower does the window cooling (fan mode "HVAC fan"): at night it waits for the switch-on point too. Daytime fan starts are unchanged, except in the hour before bedtime while the close-the-windows advice below holds (then no window cooling starts).

- #1879: by day, opening a window when the house is already at the point where window cooling switches the fan off (70 °F for a 68-74 °F range) no longer starts the whole-house fan only to stop it again a moment later. Window cooling is ready with the fan off, and the fan starts at the switch-on point (72 °F). Above that point a day start is unchanged.

### Added
- #1876: from an hour before bedtime until you get up, if open windows would take the bedroom below the night floor before morning, Climate Advisor stops suggesting open windows for the night and says "Close the windows before bed — the bedroom would drop to about 63°F by morning" on the Next Action card, in the briefing and in one notification that night (the same notification setting as the other close-the-windows notices). It uses the open-window rate it has learned for your house and the forecast overnight low. It is advice only: Climate Advisor can't close windows. It asks only before bed, only when a window is open or open windows would otherwise be suggested tonight, and not while the house still needs cooling or while you are away. It names the bedroom when you have a bedroom sensor, otherwise the house. While this advice holds, from an hour before bedtime until morning, Climate Advisor does not start window cooling, so the screens never say "window cooling ready" while asking you to close the windows. Close-the-windows notifications of every kind (humid air, blower, bedtime) now share one limit: at most one per ventilation session and none within an hour of another.

## [1.0.32] — 2026-12-10

### Fixed
- #1872: Climate Advisor no longer starts the whole-house fan (or the blower for ventilation) on a cold morning with a window open while you are heating the house. Before, with 44 °F outside and the house just below your heat setting, it could turn the heat off and pull cold air through the house. Now, when the house does not need cooling (it is not above the middle of your comfort range and no temperature at or above your cool setting is forecast for the next 24 hours), a fan start is refused: when the forecast stays at least 2 °F below your cool setting and it is more than 5 °F colder outside than your heat setting; when the heating ran at least 10 minutes in the last 3 hours (or you turned the heat on yourself and it ran) while it is colder outside than your heat setting; or when the house is already at the temperature where the fan would switch off, or the fan would cool it to where the session ends within an hour. A forecast that does not reach a full day ahead can let the fan start, never stop it. While you are away, your away temperatures are used. On a summer morning with a hot afternoon coming, the fan still starts to cool the house. Each refusal is one line in the Activity Report with the numbers behind it.
- #1872: if you switch the heat (or the cooling) on yourself with a window open, a Home Assistant restart no longer forgets it. Before, the restart treated the window as just opened and could turn your heat off. Your change is restored when the window is still open, the thermostat still shows the mode you chose, and its hold time has not run out.

Downgrade note: this version saves two new items in its state file (recent heating times and your active heat/cool change). An older version ignores them.

## [1.0.31] — 2026-12-10

### Docs
- #1545: the fireplace settings now include a ready-made example for a fireplace or wood stove with no switch or plug: a temperature sensor in the fire's room plus two Home Assistant helpers tell Climate Advisor when the fire burns. Checked against seven real fires (recognised 41-65 minutes after lighting, released 1-10 minutes after it went out, no false starts from furnace warm-ups).

## [1.0.30] — 2026-12-10

### Fixed
- #1870: the indoor sensor cards on the dashboard's Status tab (the thermostat, the bedroom sensor and any other indoor sensor) now show each sensor's temperature now, updated every minute, instead of the last value saved for the chart, which could be half an hour old or more. The card no longer shows the right temperature for a moment and then an older one. A card shows the last saved value only while its sensor has no reading, and its tooltip then says when that value was saved. The same cards show before and after the chart loads, whatever range the chart shows. The outdoor card's "The weather service says" line uses the weather service's figure for this hour, read now.

## [1.0.29] — 2026-12-09

### Added
- #1867: a new optional setting, **Outdoor air not suitable**, in each zone's Configure > Sensors & Fan. Choose an on/off entity (binary sensor, helper toggle or switch) that is on while the outdoor air is poor: air quality, pollen or smoke, by your own limit. While it is on, Climate Advisor does not suggest opening the windows and says why, does not start window cooling, the whole-house fan or the blower to bring outdoor air in, and stops a fan or window-cooling session it started. A fan you turned on yourself is left alone. The Windows recommended sensor's reason reads "Outdoor air not suitable". Example templates for AirNow, AccuWeather and Tomorrow.io: [Outdoor air not suitable](docs/configuration-options.md#outdoor-air-not-suitable-issue-1867).

## [1.0.28] — 2026-12-09

### Added
- #1864: Home Assistant's AI assistant can now help with Climate Advisor. If you have an AI assistant set up in Home Assistant, it can check a zone's setup and tell you what to fix (a missing or unavailable entity, a weather service with no forecast, settings that work against each other, open Repairs notices), explain any setting and what it is set to now, and describe what a zone is doing and why (mode, target, day type, a pause, hold or manual change). Setup help needs the admin "Home Assistant" option in your assistant's settings; describing a zone also works with "Device control", for zones whose thermostat you exposed to the assistant. The assistant only reads; it never changes a setting. Your GitHub token, other keys and passwords, your exact location and your log files are never sent to it. See [Ask Home Assistant's assistant](README.md#ask-home-assistants-assistant).
- #1864: the Repairs notice for a weather service with no forecast now has a fix step: it shows the Weather Service setting with your current choice, and you pick another one and save it yourself.

### Fixed
- #1864: the Repairs fix step for a missing weather service now shows the name of the weather service it is about.

## [1.0.27] — 2026-12-09

### Changed
- #1865: the Climate Advisor icon now shows the coloured house filling the square on a transparent background, instead of a small house on a mostly white square. It shows up larger in the integrations list, the HACS store and the sidebar.

## [1.0.26] — 2026-12-09

### Fixed
- #1862: with an ecobee, or another thermostat that shows a new setpoint a few minutes late, Climate Advisor no longer mistakes its own setpoint change for yours. When the thermostat first shows the setpoint Climate Advisor sent, it is no longer treated as a manual change and does not pause Climate Advisor for the manual grace period, however late it shows up. If Climate Advisor had already reported that setpoint as not accepted, it stops there and does not send it again. A change you make to any other setpoint is still treated as yours straight away. The same applies to a zone's second thermostat.

## [1.0.25] — 2026-12-09

### Fixed
- #1860: with the National Weather Service as your weather service, Climate Advisor now plans each day from that day's forecast high and low. It reads the service's day-and-night forecast (the day's high, and the low of the night that follows), and fills any missing value from the hourly forecast. Day types, pre-cooling, pre-heating and window advice follow the forecast again. A weather service that has only an hourly forecast works too.
- #1860: the forecast kept through a restart or a weather outage now holds only today and the days ahead, so each day is planned from its own forecast.

### Added
- #1860: when the weather service you choose gives no forecast Climate Advisor can use, setup and settings tell you, and Repairs shows a notice until you choose another one. See [Weather Service](docs/configuration-options.md#core-settings).

## [1.0.24] — 2026-12-09

### Internal
- #1857 (project process only, nothing changes in your house): the automatic submission check now answers a feature request in friendly, plain words. Its comment opens with a short paragraph to the person who asked: what Climate Advisor focuses on, how it handles requests like theirs and why, what they can do now, and a link to [Scope and extensions](docs/scope-and-extensions.md). The how-to steps are written for a home user and name only what exists today. A feature request is no longer asked for the bug form's parts, measured data or versions (unless it changes how Climate Advisor controls the heating, cooling or fans); a request written without the form is pointed to the feature form's own two questions. The scope page now says plainly what exists today and what is planned: the runtime and savings entities (#1564) and official blueprints don't exist yet.

## [1.0.23] — 2026-12-09

### Internal
- #1852 (project process only, nothing changes in your house): a new page, [Scope and extensions](docs/scope-and-extensions.md), sets out what Climate Advisor builds and what each home builds on it with its own automations. The automatic submission check now follows it for feature requests, and for bug reports that turn out to be requests: its comment starts with how to do it today with what already exists, linking the guide, says when related work is tracked in an open issue, and gives the maintainer a short note on where the request fits. It never says yes or no and never promises a feature.

## [1.0.22] — 2026-12-08

### Internal
- #1850 (project tooling only, nothing changes in your house): the nightly real Home Assistant tests no longer run GitHub's test machine out of memory. On 2026-12-08 the machine was shut down near the end of that run twice, because the logs of every passing test were kept until the run ended. They are now dropped as each test passes, and the run peaks at about 8.6 GB instead of passing 13.8 GB.

## [1.0.21] — 2026-12-08

### Internal
- #1848 (project tooling only, nothing changes in your house): a nightly test failure is now always reported. An automatic diagnosis that ends without posting anything now posts a short note on the issue, with the tool calls it was refused and the run link, and labels it `needs-human`. A job stopped because GitHub's test machine shut down or was lost is reported as that, with re-running the job as the usual fix. A scheduled nightly run that never starts now gets an issue too, checked every 6 hours. The diagnosis is told how to run commands so they are not refused.

## [1.0.20] — 2026-12-08

### Changed
- README: the fireplace or wood stove, two thermostats in one zone, a main sensor away from the thermostat, the Wake-up time, Bedtime, Heat source and room-steering entities, an example that picks the heat source by electricity price, and a link to the v1.0.19 release notes.

## [1.0.19] — 2026-12-08

### Fixed
- #1546: in a zone with two thermostats, the thermostat's fan (Fan mode "HVAC fan" or "Both") now runs on the forced-air thermostat and turns off on that same thermostat, also after the Heat source changes. See [Two thermostats in one zone](docs/configuration-options.md#two-thermostats-in-one-zone-the-heat-source-selector-issue-1546).
- #1546: in a zone with two thermostats, the zone's heating or cooling status now follows the thermostats that are switched on. A thermostat that takes over during a fire now holds the fire's range, and one that comes back without a planned temperature keeps its own setting.
- #1546: the Settings page now shows the extra-thermostat rows and the sensor location rows only for the setups they belong to, the same as the configuration screens. The room list now also follows the extra thermostat.
- #1545: Settings now asks for a different fireplace signal when the one picked is a thermostat, a fan, a fan remote or status sensor, or a home, vacation or guest toggle in any zone. When two zones share one fireplace signal and one of them only observes, the other zone now turns the fireplace off as set. See [Fireplace or wood stove](docs/configuration-options.md#fireplace-or-wood-stove-issue-1545).

## [1.0.18] — 2026-12-08

### Added
- #1546: in a zone with two thermostats, each thermostat now learns how fast it heats and cools your house. Pre-heating, the turn-down before bedtime, time-of-use pre-heating, the chart and the briefing use what was learned for the thermostat in use, and a new Heat source choice re-plans right away. With Both, Climate Advisor plans from the slower thermostat until it has seen the two run together for a while. The main thermostat keeps everything it learned so far. Going back to an older version keeps the main thermostat's learning and sets the extra thermostat's learning aside. See [Two thermostats in one zone](docs/configuration-options.md#two-thermostats-in-one-zone-the-heat-source-selector-issue-1546).

### Fixed
- #1546: when you switch the Heat source while a fire is burning, the thermostat taking over now heats to the fire's lower range (for example your bedtime temperature at night) instead of the Away temperature.

## [1.0.17] — 2026-12-08

### Added
- Feat #1353: rooms can steer the thermostat. In Configure → Rooms, set a room to steer heating, cooling or both: always, on a schedule, during sleep or while its occupancy sensor says it is in use. A zone with steering rooms gets five new entities for damper automations: Heating group demand, Cooling group demand, Steering priority, Normal comfort target and Room steering active. If you use a bedroom sensor (Sleep Indoor Temp Sensor), it now appears in the Rooms list as a room that steers during sleep, with its own comfort demand and comfort delta sensors; changing it in either place changes both. The Rooms card on the Analysis tab lists the one or two register changes to make first, and why a room is off. Going back to an older version drops the steering settings, and the five entities, and automations that use them, stop working. See [Rooms that steer the thermostat](docs/configuration-options.md#rooms-that-steer-the-thermostat-issue-1353).

## [1.0.16] — 2026-12-08

### Added
- #1546: a zone can have an extra thermostat, for example a heat-pump split next to a boiler with radiators. The zone then has a Heat source entity (Main, Second, Both) that your automations and dashboards can set, for example by electricity price, when you leave, or by outdoor temperature. Climate Advisor runs heating and cooling on the thermostat you pick and turns the other one off. A thermostat you change by hand is left alone for the manual override grace period, then Climate Advisor takes it back. If the thermostat in use stops responding, the other one takes over and you get a notification. A main sensor away from the thermostats steers the thermostat in use (with Both, each one), and the extra thermostat has its own Extra Thermostat Sensor Location setting. The main thermostat's learning skips the time the extra thermostat runs. Going back to an older version removes the Heat source entity, and automations that set it stop working.

## [1.0.15] — 2026-12-08

### Added
- #1545: tell Climate Advisor when your fireplace or wood stove is burning, and it works with the fire. Pick a "fireplace on" signal in each zone's settings (a switch, a helper, or a sensor you build, for example from a smart plug's power), and optionally a temperature sensor in the fireplace room. While the fire burns and someone is home, heating holds at your Away range so the fire does the warming; cooling and Climate Advisor's fans wait until the fire is out. For safety the whole-house fan stays off while the fire burns: whenever it is turned on, Climate Advisor turns it off and tells you. With a fireplace-room sensor and forced-air heating, the furnace blower runs on its own to spread the fire's heat through the house, and goes back to normal when the fire is out. The thermal models skip the fire's heat, including the hours it lingers afterward. You get a notice when the fireplace room gets too warm. When everyone leaves, Climate Advisor turns the fireplace off for you (you can switch this off), and a manual helper left on for 6 hours is turned off with a notice. Status, the chart, the fan card, the Activity log and the AI Investigator all show the fire. See [Fireplace or wood stove](docs/configuration-options.md#fireplace-or-wood-stove-issue-1545).

## [1.0.14] — 2026-12-08

### Added
- #1838: a new **Main Sensor Location** setting (Temperature Sources) for a zone whose main indoor sensor is away from the thermostat. Choose "Away from the thermostat" and Climate Advisor adjusts the thermostat all day, for heating and cooling, until that sensor reaches the comfort range; a bedroom sensor still leads during the sleep window. The Status page shows the adjustment. Going back to an older version drops the setting, and the thermostat again holds the comfort temperature at its own sensor. Part of #1353. See [Main sensor location](docs/configuration-options.md#main-sensor-location-issue-1838).

## [1.0.13] — 2026-12-07

### Added
- #890: each zone now has a **Wake-up time** and a **Bedtime** entity, the same two values as in Settings, that automations, dashboards and voice assistants can set, for example from a Workday sensor, a school calendar or shift work. Set new times at least 2 hours before the bedtime that is currently set. Changing only these two times in Settings takes effect right away. Going back to an older version removes the two entities, and automations that set them stop working. See [Wake-up time and Bedtime as entities](docs/configuration-options.md#wake-up-time-and-bedtime-as-entities-issue-890).

## [1.0.12] — 2026-12-07

### Fixed
- #1541: on a cold night the thermostat no longer switches from heating to cooling at bedtime just because the room is near the bedtime ceiling. A reading near an edge of the comfort range used to arm that edge, and the bedtime range puts the cooling threshold right at the daytime heating floor, so a normal house at about 70 °F flipped to cooling. Now, on a cold or cool day a reading near the upper edge keeps heating, and on a hot or warm day a reading near the lower edge keeps cooling (for example at wake-up); on a mild day the thermostat follows which way the weather is pulling the house (it does not arm cooling while it is cooler outside than inside, or heating while it is warmer outside). A real breach of either edge still switches at once, and a house with no outdoor reading behaves as before.
- #1541: on a warm day, when natural ventilation or the whole-house fan ends because the house cooled to the comfort floor, the thermostat now keeps cooling instead of switching to heat right after a cooling stretch; heat starts only when the house actually drops below the floor. Cold and mild days still heat at the floor.
- #1541: the "Windows recommended" sensor on a hot morning with the house just above the heating floor (for example 71°F against a 70°F floor) now stays on until the house is actually below the floor, because the thermostat no longer starts heating from that reading. When the thermostat is heating, cooler outside air is still ruled out as before.
- #1541: the mild-day rule that follows the outdoor temperature ignores an outdoor temperature that hasn't been updated for 6 hours.
- #1541: when a reading near an edge no longer switches the thermostat, the activity record says so ("near the edge the day works against" or "near the edge the outdoor drift works against") instead of "in hysteresis gap".
- #1541: when a comfort range is restored (you come home, a door or window closes, natural ventilation ends, the economizer stops, a manual hold ends), the thermostat now judges the next temperature reading against the restored range right away. Before, it kept judging against the previous range (for example the Away range) until the next 30-minute cycle.

## [1.0.11] — 2026-12-07

### Changed
- README: links the v1.0.9 release notes.

## [1.0.10] — 2026-12-07

### Changed
- README: removed the pre-release install note; the release badge shows the latest stable release.

## [1.0.9] — 2026-12-06 (pre-release)

### Added
- #1545: a "Thermal learning" switch on each zone's device (on by default) lets you stop the thermal models from learning while another heat source warms the house, for example a heat pump or a fireplace. While it is off, none of the zone's models learn (the standard model v4, the older v3 model, the heating and cooling cycle model and the radiator model): their fits are skipped, and the chart-log rows written meanwhile are marked so that no later refit learns from that period either. The models keep every value they have and keep predicting; monitoring, the chart log, predictions, prediction scoring, comfort and suggestions keep running. When you turn the switch back on, learning resumes one hour later, because the other source's heat lingers in the house. The state survives a restart. The Status card and the diagnostics say whether learning is paused and why, the Activity log shows when it paused and resumed, the AI Investigator is told, and Home Assistant shows a Repairs notice if the switch stays off for more than 7 days. You can switch it from an automation, for example off while the heat pump runs (an example is in `docs/configuration-options.md`).

### Changed
- #1545: the "Enable Learning & Suggestions" setting now also stops the standard model (v4) and the radiator model. Before, switching it off stopped only the older v3 learning, and the v4 model kept refitting every night. Now switching it off stops all thermal learning (the refits are skipped and the rows written meanwhile are marked), the stored models keep predicting, and adaptive bedtime setback and forecast bias correction stay off as before. Its description in Settings says exactly this.
- #1545: the thermostat-recalibration guard (#1676) now uses the same mask. Its rows keep what #1676 kept on purpose (the sensors other than the thermostat stay in the fit), and it fixes a gap: the thermostat's own reading from before the recalibration could be carried across the masked span for up to two hours as if it were current; it is no longer held. A row marked because learning is paused or off breaks the standard model's fit run outright. Rows written before this version keep the earlier handling: older recalibration history is read as before and ages out of the learning window on its own.
- #1545: while learning is excluded the swing off edge is still timestamped (the short-restart guard works for the first start after learning resumes); a pause is no longer recorded as a thermostat outage in the heating and cooling cycle log (the cycle it cuts is simply not learned from); the pause writes a marked chart row at once, so a pause between two 30-minute polls leaves no unmarked steps; the Status tab shows the pause; the end of the after-heat tail is not announced after a restart that skipped it or while the Enable Learning setting still excludes learning.

## [1.0.8] — 2026-12-05

### Fixed
- #1826: while you are Away or on Vacation, the bedroom sensor no longer stands in for the room at night. The setback used to be judged against the bedroom reading (often about 2°F colder than the thermostat), which logged false "comfort undertemp" incidents, a false "output stall" and false comfort-violation minutes, and made the Status card, chart and briefing show the bedroom's temperature for an empty house. Now Away and Vacation read the primary indoor sensor (not the bedroom sensor); Home and Guest still use the bedroom sensor at night. When you come home during the sleep window the bedroom sensor is read again at once, and the Activity log shows the switch ("away or vacation: thermostat only"). A thermostat that reads falsely high after the furnace shuts off still falls back to the bedroom sensor, as before. Comfort incidents now also record the primary sensor's reading (`indoor_primary_f`).

### Changed
- The Activity log has a new "Occupancy changed" row each time the occupancy mode moves (arriving or leaving): old and new mode, the toggle whose change was confirmed and the state of every home / vacation / guest toggle at that moment, so a surprising "Welcome home" can be traced. The "Notification sent" log line for the welcome names the trigger too.
- With two or more Climate Advisor zones the "Welcome home" notification now names the zone in parentheses; with one zone the text is unchanged. When a welcome is sent is unchanged.

## [1.0.7] — 2026-12-04

### Changed
- README: the note at the top now just says how to get 1.0 (Marketplace pre-release switch, or the Releases page for HACS and manual installs) and links the v1.0.5 release notes instead of the removed v1.0.0 page. No change in behavior.

## [1.0.6] — 2026-12-04

### Changed
- #1728 (tests only): the nightly loop-responsiveness test no longer fails on a single pause of a busy CI runner. When the only problem is ticks lost in one long pause (with normal lateness otherwise), it measures once more; a job that really blocks the event loop fails both times, and two new tests prove it. No change in behavior.
- Tests only: `tests/test_dry_review_b.py` read a main sensor stamped with a fixed test date against the real clock, so it began failing 12 hours after that date (the sensor counted as stale). It now passes the test's own clock.

## [1.0.5] — 2026-12-03

### Fixed
- After a restart shortly before the overnight pre-cool, the pre-cool now still runs. Before, the night's pre-cool was lost and the status kept saying "scheduled".
- The debug status page no longer breaks if a promise check has no label.
- Resetting the learned thermal model while Climate Advisor is saving no longer interrupts that update.

## [1.0.4] — 2026-12-03

### Changed
- #1645, #1637: Climate Advisor now passes strict type checking across the whole integration, the last Platinum item on Home Assistant's quality scale (self-assessed). CI now fails on any typing error, and a new module that is not strictly typed fails the unit tests at once. No change in behavior.

## [1.0.3] — 2026-12-03

### Internal
- #1645: `coordinator.py` now passes strict type checking; no change in behavior. With it, every module of the integration but `automation.py` is under strict typing (#1637). Along the way, an older copy of the daily solar phase re-fit that a later definition in the same class always replaced was removed.

## [1.0.2] — 2026-12-03

### Internal
- Quality scale (#1645, internal; no behavior change): `automation.py`, the control core, now passes strict type checking and joins the strict-typing list. Type annotations and type narrowing only; nothing changes in how your house is controlled or what you see.

## [1.0.1] — 2026-12-03

### Changed
- #1775: the three Radiator / underfloor model scenarios (an earlier pre-heat, an earlier bedtime setback and its forced-air control) are now signed golden tests, so every change is checked against them. The simulator's briefing check now treats the early bedtime setback like the sleep window, because the morning briefing describes the awake day. No change in behavior.

## [1.0.0] — 2026-12-03

Released as a GitHub pre-release. Climate Advisor 1.0 rolls up everything since the last stable release (0.9.105), that is 0.9.106 to 0.9.143 below; read those entries for the details. Fixes after this release will be numbered 1.0.1, 1.0.2 and so on. No code change in this entry beyond the version number.

### Highlights
- **Radiator / underfloor homes** (#1775): a Heating system setting, a model that learns how radiators and underfloor heating warm the room, and a Radiator / underfloor model you can choose as the prediction engine (0.9.114 to 0.9.117, 0.9.125, 0.9.130, with the earlier pre-heat in 0.9.140 and the earlier bedtime setback in 0.9.142). Heat-only thermostats are graded on what they can do (0.9.110), observe-only follows the thermostat (0.9.111), more heating runs are learned from (0.9.108, 0.9.115) and the learning display is corrected (0.9.109).
- **Rooms** (#1353): up to 10 room sensors per zone, with comfort demand and delta sensors (0.9.126 to 0.9.129), the Balancing manual registers guide (0.9.131) a Rooms card on the Analysis tab (0.9.134), and examples for smart radiator valves and floor-loop actuators with a `heating_system` attribute on the room sensors (0.9.143).
- **Smaller fixes:** a heat-only thermostat that reports `auto` (#1756, 0.9.122), a quieter nightly warning (#1532, 0.9.119), a notice for non-administrators on the AI report button (#1774, 0.9.118), five unused pre-heat settings removed (#1377, 0.9.123), "Standard model (v4)" naming (0.9.124), the standard model no longer guessing window and fan losses it has never seen (#1505, 0.9.137).
- **Internal:** more modules under strict type checking (#1637), a rewritten README (0.9.133), a review pass for security (0.9.135), wording (0.9.139) and shared code (0.9.138, 0.9.141), and a simulator that can model radiator and underfloor homes (0.9.136).

### Upgrade notes
- Needs Home Assistant 2026.3 or newer, as before.
- Going back to a version before 0.9.130 reads a saved Radiator / underfloor choice as the standard model. Before 0.9.126 the saved rooms are ignored and there are no room sensors; before 0.9.117 the Heating system setting is ignored. See the release notes.

## [0.9.143] — 2026-12-03

### Added
- #1353, #1775: homes with radiators or underfloor heating now get examples for driving smart radiator valves (TRVs), valve switches and floor-loop actuators from the room sensors: a new guide, "Smart radiator valves and floor-loop actuators", and a short example in the README. The room comfort demand sensors also say which heating system the zone has (a new `heating_system` attribute: `forced_air`, `radiators` or `underfloor`, taken from your Heating system setting), so one automation can behave differently for a radiator zone. Climate Advisor still never moves a valve; the automations are yours.

## [0.9.142] — 2026-12-03

### Changed
- #1775 (phase 4b): homes using the **Radiator / underfloor model** now turn the heating down a little before bedtime, because the radiators keep the room warm for a while after the boiler stops. The bedtime setback starts as many minutes early as the room keeps warming (at most 90), so the house is as warm at bedtime as before and uses less heat; it never starts early when the room is more than one swing under the comfort band or would drop under it before bedtime, and not while an override, an open door or window, away mode or a time-of-use bank is in charge. The plan in **Next 24 hours** also counts the radiators' warm-up and the warmth they keep giving after a stop. Forced-air homes and homes on the other prediction models are unchanged.

## [0.9.141] — 2026-12-03

### Internal
- The standard model (v4) and the radiator / underfloor model now share one engine base, the dashboard has one engine-name helper, and `prediction_engines.py` is strictly typed (no change in behaviour).

## [0.9.140] — 2026-12-03

### Changed
- #1775 (phase 4a): homes using the **Radiator / underfloor model** now start time-of-use pre-heating earlier, to allow for the radiators warming up. Cooling and homes on the other prediction models are unchanged. Underfloor homes also start the model's search for how slowly the floor releases heat in the hours range (a floor learns the same answer as before, a little faster).

## [0.9.139] — 2026-12-03

### Changed
- Clearer wording across the dashboard. Sentences that said "v4" now say "the Standard model" (or are engine-neutral, such as the "Past prediction lines" row in the chart key, which also shows for the Radiator / underfloor model). The engine pickers read "Standard model (v4)" everywhere, and the help for the prediction engine now says where the Radiator / underfloor model appears (once Heating system is set to radiators or underfloor). The Debug tab says why the Radiator / underfloor model is not fitted yet in plain words, calls it "trial, not in use", and shows its confidence as low or good. The radiator model's chart line is announced as such by screen readers, and the Prediction accuracy page names the comparison engine properly. Issue numbers no longer appear in settings descriptions, service fields or dashboard messages. Japanese and Chinese text lost a stray space after the full stop.
- Radiator and underfloor homes get valve advice on the Rooms card: for the heating season it says to turn the room's radiator or floor-loop valve up or down a little instead of opening or closing a register (your Heating system setting decides; forced-air homes are unchanged). The offset columns are now labelled "Offset while heating" and "Offset while cooling", Advice sits right after Comfort, the trend graph is hidden on narrow phone screens so the advice stays in view, and a zero offset no longer shows a minus sign.

## [0.9.138] — 2026-12-03

### Fixed
- #1353: a room's "offset from main sensor" and the Rooms panel now agree when the main indoor sensor reports in a different temperature unit than the zone. Both read the main sensor the way the rest of Climate Advisor does (in the zone's unit); before, the room entity converted it by the sensor's own unit and the panel did not. Room sensors are still read in their own unit.
- #1775: the Analysis tab's "Prediction error, 4 h" tile for a radiator / underfloor home now says it covers every heating day scored so far (it said "last 24 h" and pointed at the wrong Debug section) and no longer goes blank when the 24-hour accuracy figures are unavailable. Its bias is shown as a size and a direction ("0.4° cool"), never "-0.0°".
- #1775: Settings: when the saved comparison engine is the same as the saved prediction engine, the "In use" note now says so (it claimed the choice would apply again with a different heating system). The engine in use is now worked out once, by the integration, for the Settings tab. The Analysis tab's "last skipped" reason for learning outcomes is now the last real skip, even when the newest event was a normal end.

### Changed
- Internal: one shared rule each for the zone's main indoor entity, the radiator / underfloor check and the learning "ended" events (no change in behaviour beyond the fixes above).

## [0.9.137] — 2026-12-03

### Fixed
- #1505: when the standard model (v4) never saw an open window or the fan running, it no longer guesses how much heat they lose. Before, its starting guesses reached the timeline and the natural-ventilation decisions as if they were measured, because the "no data" marker was read in the wrong form. Those rates now stay empty until real window or fan data has been seen, as they already did for the radiator / underfloor model.

## [0.9.136] — 2026-12-03

### Added
- #1775: the simulator can now model radiator and underfloor homes. A new option makes the simulated house heat through a slow emitter, so the room warms slowly after heating starts and keeps warming after it stops. Off by default; the existing simulated homes and scenarios are unchanged.

## [0.9.135] — 2026-12-03

### Fixed
- Room names (from the Rooms option) are now hidden in the diagnostics download: each room appears as `room_1`, `room_2`, ... and keeps its id and sensor, so the file is still useful to attach to a public issue. The same applies to the `dump_diagnostics` service.
- The "report an issue" form on the dashboard now refuses, with a clear error, a title over 256 characters, a body over 65000 characters, or more than 5 labels (each up to 50 characters); GitHub would have rejected these anyway. Normal reports are unchanged. The error message is translated into all 17 languages.

## [0.9.134] — 2026-12-03

### Added
- #1353 (room sensors, part 5): the dashboard's **Analysis** tab has a new **Rooms** panel for zones that list rooms. For each room it shows the temperature now, whether it needs heat or cooling, how far it runs from the main sensor while the system heats and while it cools (over the last 7 days, with the hours observed), a small trend line and a hint: "open the register more", "close the register a bit" or "balanced". Hints appear once a room has at least 6 hours of heating (or cooling) to judge by, and heating and cooling are shown separately. The limits are 1.5 °F (0.8 °C) from the main sensor, the same as the [Balancing manual registers](docs/balancing-manual-registers.md) guide. It is advice only: Climate Advisor never moves a register, vent or damper, and the panel adds no new sensors or stored data. Translated into all 17 languages. The data comes from a new read-only `GET /api/climate_advisor/rooms` endpoint (see the REST API reference).

## [0.9.133] — 2026-12-03

### Changed
- README rewritten: install from the Marketplace (Home Assistant 2026.11+), HACS (2026.3–2026.10) or by hand; new Requirements and Privacy sections; the Radiator / underfloor model listed. Version notes and option defaults removed (defaults are in [Configuration options](docs/configuration-options.md)). No change to how Climate Advisor works. The configuration reference now says the Radiator / underfloor model can be chosen as the prediction engine.

## [0.9.131] — 2026-12-03

### Added
- #1353 (room sensors, part 4): a new guide, [Balancing manual registers](docs/balancing-manual-registers.md), shows how to use the room sensors to even out heating and cooling when vents are set by hand: a heating-only offset sensor per room, a 7-day average, a dashboard card with open/close hints and an optional weekly notification. Climate Advisor still never moves a register. The README gains a short Rooms section and an example reminder automation.

### Fixed
- A room's "offset from main sensor" now stays empty when the main indoor reading is outside 40 to 110 °F (the same range Climate Advisor trusts for the indoor temperature), so a thermostat glitch no longer shows a huge offset. A failure reading the main sensor blanks only that offset, never the room's own state.
- Wording of the 0.9.129 entry corrected (when a silent room sensor goes unavailable).

### Changed
- Internal: one shared helper now decides when a temperature sensor last reported (no change in behaviour).

## [0.9.130] — 2026-12-03

### Added
- #1775 (phase 3): radiator and underfloor homes can now choose the **Radiator / underfloor model** as the prediction engine (or as the comparison engine) in the zone's Configure dialog (the Settings tab shows which engine is in use). It is offered only when the heating system is set to radiators or underfloor, and it is never picked for you. Chosen, it times pre-heating, the ceiling guard, the window-close time and setback depth, and draws the chart line and Next 24 hours plan, exactly as the standard model does; while it is still learning your home, Climate Advisor uses its default plan and the chart shows the schedule estimate. If you later switch the heating system back to forced air, the zone uses the standard model and your choice comes back when you switch to radiators again. For the bedroom sensor at night its forecast follows the standard model's rule, which for this one-room model means no separate bedroom adjustment. Nothing else in how the house is controlled changes. An older version of Climate Advisor does not know the new choice and falls back to the standard model.

## [0.9.129] — 2026-12-03

### Added
- #1353 (room sensors, part 3): each room you add under Configure -> Rooms now gets two sensors on that zone's device. **"<Room> comfort demand"** says `heat needed`, `cool needed` or `satisfied` (translated in every supported language) and shows the room's temperature, the comfort band, how far outside it the room is, and whether the zone is in observe-only mode; it reads `unavailable` when the room's sensor is unavailable, missing or has not reported for 2 hours (it flips to unavailable the moment the 2 hours are up, not at the next update). A sensor that drops out for 15 minutes or less does not make the room forget its state. **"<Room> comfort delta"** is the same distance as a number in your temperature unit (0 while the room is inside the band); it is a temperature difference, so changing its unit in the entity settings converts it correctly (no 32-degree offset), and it is switched off by default; enable it from the entity settings if you want to chart it. A room needs heat only once it is more than 0.5 °F (0.3 °C) below the comfort band and is released once it is a little way back inside (0.5 °F / 0.3 °C), and a state is held for at least 10 minutes, so the outputs do not flicker at the edge. Use them in your own register or damper automations: Climate Advisor never controls dampers, and rooms never change how the zone is controlled or learned. The held state is not saved, so after a restart a room starts fresh.
- Each room's temperature is also recorded in the zone's chart history (older versions simply ignore the extra data).

### Changed
- Saving changes under Configure -> Rooms now asks you to reload the integration (the usual repair prompt), because the room sensors are created when the zone loads: new or renamed rooms appear after that reload. Deleting a room removes its sensors.

## [0.9.128] — 2026-12-03

### Changed
- Quality scale (#1637, internal; no behaviour change): two more modules now pass strict type checking and join the strict-typing list: the indoor temperature resolver and the shadow prediction model. Type annotations and type narrowing only; nothing changes in how your house is controlled or what you see.

## [0.9.127] — 2026-12-03

### Changed
- #1353 (room sensors, part 2; internal, nothing visible changes yet): the rule that will decide whether a room "needs heat", "needs cooling" or is satisfied is added as a self-contained, fully unit-tested piece. A room counts as needing heat only once it is more than 0.5 °F (0.3 °C) below the zone's current comfort band and is released only once it is 0.5 °F back inside; a state is held at least 10 minutes; a room sensor that is unavailable or has not updated for 120 minutes is treated as unavailable. Nothing uses it yet, so how your house is controlled and what you see are unchanged; the room outputs themselves arrive in a following release.

## [0.9.126] — 2026-12-03

### Added
- #1353 (room sensors, part 1): a new **Rooms** section in the zone's Configure dialog. List up to 10 rooms per zone, each with a name ("Office", "Kids' room") and its own temperature sensor; edit or delete them at any time. Your zone's main indoor sensor and the thermostat's own temperature sensor cannot be used (the zone already reads them); the bedroom (sleep) sensor can. For now the rooms are only saved: nothing changes in how your house is controlled, and saving a room needs no reload. Each room's "heat needed / cool needed" output, for your own register or damper automations, arrives in a following release. Climate Advisor never controls dampers itself. Older releases simply ignore the saved rooms.

## [0.9.125] — 2026-12-03

### Changed
- #1775 (internal; nothing changes in how the house is controlled): a real-Home-Assistant test suite for radiator (hot-water) homes. The dev thermostat simulator gains a radiator emitter (`emitter_tau_min`, off by default: the heat reaches the room slowly after the call starts and keeps arriving after it stops) and a heat-only mode (`heat_only`), and a new suite models the reporter's home (a heat-only thermostat, degrees C with 0.5 / 0.1 steps, a companion sensor, heating runs of hours) and checks what the #1775 changes do on it: the learned model is not held at low confidence for cooling that cannot happen, long cycles and the 2-minute door rule are learned correctly, the finer companion sensor is proven, kept across a reload and held through a dropout, observe-only follows the thermostat, the slow first hour of a call for heat raises no alarm, and the heating-system option: radiators and underfloor run the shadow model beside the current one without changing any command, forced air runs and stores nothing, and the model survives a restart. Also a lint fix: a long import line in `ai_skills_investigator.py` is wrapped (ruff I001).

## [0.9.124] — 2026-12-03

### Changed
- #1775: the default prediction engine (v4) is now shown as "Standard model (v4)", and as "Standard model (forced air / heat pump) (v4)" in the engine pickers, so it reads as a pair with the "Radiator / underfloor model". Only the displayed name changed: the engine, your settings, entity ids and stored data are untouched, and "v4" stays in brackets so you can still recognise it. Chart legends, the Prediction accuracy page, the Debug tab, the Night plan note, the Settings and Configure engine pickers, and every translation are updated.

## [0.9.123] — 2026-12-03

### Removed
- #1377: removed five pre-heat settings from Advanced options that had no effect: Adaptive Pre-heat Timing, Minimum Pre-heat Time, Maximum Pre-heat Time, Default Pre-heat Time and Pre-heat Safety Margin. Nothing read them, so removing them changes no behaviour. Values already saved in your configuration are left in place and ignored, so downgrading still works.

## [0.9.122] — 2026-12-03

### Fixed
- #1756: a heat-only thermostat that keeps Climate Advisor's setpoint but reports its own schedule mode (`auto`), as a Netatmo thermostat does, is no longer shown as "not following the requested mode". Climate Advisor now judges such a thermostat by its setpoint: when it reports `auto` and holds the temperature Climate Advisor sent, the heat request counts as applied. This closes the false warning and Activity Log episode, and stops it from holding back the "house isn't warming" alert on Status. Climate Advisor also stops sending a heat mode switch before every setpoint write to such a thermostat (on a Netatmo that switch is a 30 °C boost) once it has seen the setpoint held; one switch after a restart is still sent. Nothing changes for thermostats that stay Off or in another mode (Sensi, ecobee), for heat/cool thermostats in `auto`, or for a heat-only thermostat whose schedule overrides the setpoint: they still warn and still get the switch.

## [0.9.121] — 2026-12-03

### Fixed
- #1533 (developer tooling only; nothing changes for users): Reconfigure on the dev thermostat simulator no longer drops the occupancy schedules saved in its options. Fields you clear on the form stay cleared, and settings the form does not show are left alone.

## [0.9.120] — 2026-12-03

### Changed
- #1495 (internal; nothing you will see changes): the Status chart's data no longer carries the `v4.scores` row counts copied from the last deploy-time backtest. No page or report showed them, and they only changed when a new version was deployed.

## [0.9.119] — 2026-12-03

### Fixed
- #1532: homes whose heating or cooling runs can never be learned from (a whole-degree thermostat with short runs, for example) no longer get the same nightly warning. When every skipped cycle that day was too short or below the sensor's resolution, Climate Advisor now warns once per run, says plainly that this is not a fault, and logs it at a quieter level on later nights.

## [0.9.118] — 2026-12-03

### Fixed
- #1774: if you are not a Home Assistant administrator and pick an AI report (Investigate) on the Analysis tab, the greyed-out Run report button now says why: "Only a Home Assistant administrator can run AI reports." (shown next to the button and as its tooltip, in all 17 languages). If AI is switched off, only the existing AI-off notice shows; Activity record shows none. Display only: who may run reports is unchanged.

## [0.9.117] — 2026-12-02

### Added
- #1775 (phases 1 and 2, shadow only): choose your heating system. A new setting, Heating system (in the dashboard's Settings panel under Equipment, and in the integration's Configure dialog under Core), lets you say whether your home is heated by forced air (the default, and what every existing home keeps), radiators or underfloor heating. For radiators and underfloor, Climate Advisor starts learning a model of your system in the background (every night, beside the existing prediction model) and keeps a running score of how well it predicts your house, including right after heating starts and stops. The Debug tab shows it as "Radiator / underfloor model (shadow)" next to the current model: the fitted time constant, how much better it fits than a model with no lag, how long the room keeps warming after heat stops, and its average miss 1, 4 and 12 hours ahead against the current model and "no change". Nothing changes in control yet (it is also not offered as a choice of prediction model yet): nothing uses this model to decide anything, and it is never chosen for you. Forced-air homes run nothing new and store nothing new. Two new files per radiators or underfloor zone (the model and its score archive) are removed with the zone; an older release simply ignores them and the new setting.

## [0.9.116] — 2026-12-02

### Changed
- Quality scale (#1637, internal; no behaviour change): six more modules now pass strict type checking and join the strict-typing list: the house-model predictor, the cycle model and recorder, the night strategy, the operation timeline and the learning store. Type annotations and type narrowing only; nothing changes in how your house is controlled or what you see.

## [0.9.115] — 2026-12-02

### Fixed
- #1775: the thermostat's finer companion temperature sensor is no longer forgotten at every Home Assistant restart, update or settings save. The "this sensor is finer" finding is now kept in the zone's saved state, so the room's temperature does not switch between the thermostat and the finer sensor mid-cycle (which split heating/cooling cycles in two and counted them as sensor swaps). A thermostat that reports tenths of a degree (for example 0.1 °C) can now prove a clearly finer companion too, judged by the observed resolution of both instead of waiting for a whole-degree reading (a sensor that is not clearly finer is never used). A short blip of the finer sensor (unavailable, stale or off by more than 1 °F for under 5 minutes) no longer switches the source twice.

## [0.9.114] — 2026-12-02

### Added
- Nothing you will see yet (#1775, phase 0 of a larger plan): groundwork for homes heated by hot-water radiators, underfloor heating or storage heaters. These heat the room slowly and keep warming it after the thermostat stops, which the current prediction model reads as a better-insulated house. A separate, unregistered model (`predictor_emitter.py`, with its own spec `docs/predictor-emitter-spec.md`) and an offline option for the backtest tool (`tools/predict_backtest.py --engine emitter`) now exist so it can be scored against the current model on real history before anything may use it. No setting, entity, stored file or decision changes; forced-air homes and the current prediction models are untouched. Whether and when it is offered is decided in later phases.

## [0.9.112] — 2026-12-02

### Changed
- Quality scale (#1637): 25 more modules now pass strict type checking and are added to the strict-typing list (type annotations and narrowing only; no behaviour change). The quality-scale file's wording is corrected: the parallel-updates rule covers all three platforms, the test-before-configure reason names the GitHub token, and the shared web session is credited to `config_flow.py` too.

## [0.9.111] — 2026-12-02

### Changed
- #1775 (observe-only, automation off): the forecast lines now follow your thermostat, not Climate Advisor's plan. Climate Advisor sends nothing in observe-only, so the house follows whatever the thermostat is set to. The Status chart's Predicted Indoor lines (the learning model's and the schedule estimate) now hold the thermostat's own mode and setpoint for the whole forecast (heat holds that setpoint on the heating side, cool on the cooling side, off lets the house drift) instead of chasing the plan's comfort band, which could be several degrees lower than a thermostat held at, say, 20 C. This is plain persistence, not a replay of the thermostat's own schedule. In heat/cool (auto) mode, or when the setpoint cannot be read, the plan is used as before, now limited to the heating or cooling Climate Advisor's equipment can actually run (a heat-only zone no longer shows a cooling run at the plan's ceiling). With automation on nothing changes.
- #1775 (observe-only): a setpoint change on your thermostat (its own schedule step, the app, someone at the wall) is no longer reported as a manual override. While automation is off Climate Advisor has no plan to be overridden, so it no longer starts the 10-minute confirmation and 30-minute grace period, no longer logs override detected / cleared / grace expired for it, and no longer adds it to the day's manual-override count. The Activity table shows one "Thermostat setpoint changed (automation off, not an override)" row with the old and new setpoint instead (translated into all 17 languages). With automation on, setpoint overrides work exactly as before.
- #1775 (observe-only, what follows from the two changes above): (a) a setpoint changed while automation is off is not protected when you switch automation back on: the plan is re-applied at once. (b) Because those steps are no longer counted as overrides, they no longer feed the "frequent overrides" learning suggestion. (c) Tonight's night-strategy advice is computed from the thermostat-following forecast while automation is off. (d) The timeline's "Next 24 hours" path and the chart's effective-target regime walk still describe the plan (what Climate Advisor would do), not the thermostat, while automation is off; only the chart's Predicted Indoor lines follow the thermostat. (e) A confirmation that was already pending when you switched automation off can still end in a grace period when it expires.

## [0.9.110] — 2026-12-02

### Fixed
- #1775: a heat-only (or cool-only) thermostat is no longer held at "low confidence" for never having cooled (or heated). The learned house model is now graded on the modes your equipment can actually provide, so leak-aware pre-heat, the TOU setback depth, the timeline's predicted runs and the night plan can use it. The Debug tab says "cooling not available on this thermostat" instead of "cooling not seen". Homes with both heating and cooling, and a "Heat only" / "Cool only" season setting or an outdoor lockout on a thermostat that can do both, are graded exactly as before. Takes effect at the next nightly fit.

## [0.9.109] — 2026-12-02

### Fixed
- #1775 (what the Analysis and Debug tabs say about learning; nothing about how the house is controlled or learned changes):
  - **Rates in your unit.** The house-model card showed "Heating adds about 7.5 °C an hour" for a rate that is 7.5 °F an hour (the number was never converted). The heating and cooling rates, the sun gain and the Debug rows "v3 k_solar" and "v3 k_active_hvac" now show in your unit, and the Debug rows say the unit.
  - **No stale heating line.** When another prediction engine drives the decisions, the "Heating adds about..." line (a legacy value that no longer updates there) is hidden; the cycle line beside it shows the live rate.
  - **"Ended", not "skipped".** A passive-window, window-ventilation or fan-ventilation stretch that ends because the heating started, a window opened or closed, or the fan changed is a normal end, and a measurement is fitted from it. The card now says "Passive windows: ended normally: 100" instead of "100 skipped · last: Measurement interrupted", and the Debug tab says "ended passive_decay" and that the list is the newest 100 events, not a lifetime total. Genuine skips (a heating cycle that was too short, a poor fit, a stretch cut short by the heating starting before it had enough readings) stay "skipped". The `thermal_learning_health` sensor attribute keeps the same keys; because normal stretch ends are now stored with their own code, they no longer count there as `abandoned` rejections or attempts, so those passive and window numbers fall as the 100-event list turns over. The fan-ventilation rows are hidden when no fan is configured.
  - **The reason is kept.** New entries in the learning skip list keep their reason text and a new code `stretch_ended` (added alongside the old keys; old entries still load and show). A ventilation stretch that is simply re-opened at the 4-hour window cap is no longer logged as an event. The AI Investigator counts the new code as a normal end, not a failure.
  - **A useful end-of-day warning.** "HVAC ran N min but zero thermal observations" now lists why that day's heating and cooling cycles were excluded (for example `cycle_too_short x3`) and points to the log line that really exists ("Thermal HVAC cycle excluded"), not "Thermal obs abandoned". The same list, in plain sentences in your language, is on the Activity record row.

## [0.9.108] — 2026-12-02

### Fixed
- #1775: a door or window that was open for a few seconds during a heating cycle no longer throws away the whole cycle for learning (one brief door opening in an 8-hour run could leave you with no learning sessions that day). Openings are ignored while they add up to under 2 minutes in a cycle. Once they reach 2 minutes, the cycle is cut where that opening began: the part before it is still used, and nothing after it. Fan and natural-ventilation cycles are excluded as before.

## [0.9.107] — 2026-12-02

### Changed
- #1637 (internal; no behaviour change): eight more modules now pass the strict type checker (control quality, services, zone registry, chart log, repairs, prediction accuracy, thermal confidence and the cycle store), with added type annotations and type narrowing only. They join the strict-typing list, so they cannot regress.

## [0.9.106] — 2026-12-02

### Changed
- Internal clean-up for Home Assistant's `strict-typing` quality-scale rule (#1637): five more modules (REST API, briefing text, AI context builder, config flow, sensors) now pass strict type checking and are on the ratchet list. Types and annotations only; nothing changes in how your house is controlled or what you see.

## [0.9.105] — 2026-11-30

### Changed
- Privacy clean-up of the repository: test data and documentation now use neutral thermostat and sensor names and neutral coordinates, and a local file path in a doc is generic. The dashboard's sample files and two chart test fixtures are copies of earlier captures with dates shifted, measured temperatures perturbed and entity names replaced; their overall shape (and the order of events in them) is kept, so they are not fully synthetic. No behaviour change.

### Added
- `tests/test_privacy_guard.py`: fails if a removed personal identifier appears again in a tracked file. It keeps the values as digests rather than in plain text.
## [0.9.104] — 2026-11-30

### Security
- #1772 (hardening; nothing changes in how your house is controlled): a security review of the integration found several places that told or trusted more than they should. Fixed:
  - **GitHub issue form:** the incident package is no longer added to a GitHub issue after you have reviewed it. It now appears in the issue text box when you open the form, where you can read, edit or delete it before pressing Submit; what is in the box is exactly what is sent.
  - **Notify service name:** a missing notification service is reported without its name (names such as `notify.mobile_app_<person>` can contain a person's name), so it no longer shows up in the Status page, events, AI reports or diagnostics.
  - **AI provider errors:** the error text from your AI provider is cleaned (web addresses and key-looking strings removed, shortened to 300 characters) before it is stored, shown in a report or put in a GitHub issue.
  - **Old Claude key:** the stored Claude API key is now removed from every zone, disabled zones included, every time Home Assistant starts (not only once at the upgrade). A zone that is disabled and not yet upgraded keeps its settings (so its upgrade still works when you enable it) but loses the key itself. Limit: this runs when any zone of Climate Advisor starts, so if every zone is disabled, a disabled zone's key is removed the next time any zone starts. The other retired AI settings are removed by the upgrade as before. The "Built-in Claude was removed" notice now also reminds you to revoke the old key at console.anthropic.com if you no longer use it (translated into all 17 languages).
  - **GitHub repository setting:** the repository must be a plain `owner/name` (owner: letters, digits and `-`; name: letters, digits, `-`, `_` and `.`; no `..`), is checked when you save it, and is quoted wherever it is placed in a web address. The GitHub replies are now closed after each use.
  - **Bad requests:** a request body that is not a JSON object, or a chart `before_ts` of `nan`/`inf`/an impossible date, now gets a clear 400 answer instead of a server error.
  - **Throttling:** the "Send briefing" button and the `resend_briefing` service send at most one notification per zone per minute, and `dump_diagnostics` writes to the log at most once per 30 seconds; an early repeat is answered with "try again in N s" (HTTP 429 or a service error). "Regenerate" (no notification) is not limited.
  - **Logs:** WARNING log lines about ambiguous or unscoped dashboard requests no longer include the caller's IP address, which could flow into AI reports.
  - **Investigation stream:** the live AI investigation stream no longer sends `Access-Control-Allow-Origin: *`, so other web sites cannot read it from a visitor's browser.
  - **AI prompt:** public GitHub issue titles placed in the AI Investigator's context are fenced as untrusted data (with a notice not to follow instructions in them), so a title cannot talk to the AI.

## [0.9.103] — 2026-11-30

### Security
- Repository and CI hardening (nothing in the integration changes for the person at home):
  - The `@claude` assistant workflow now starts only for text written by the repository owner, and the monthly quality-scale report reads a snapshot of its tracking issue that holds only the owner's and the status bots' comments (the same shared script as the nightly auto-diagnosis, #1760), instead of every public comment; it has no tool left that reads issues or pull requests.
  - The nightly auto-diagnosis no longer skips an issue because a stranger's pull request says "Fixes #N"; only the owner's, the bots' and the Claude app's pull requests count.
  - Text from the agent or a log that is quoted in a failure comment can no longer close the quote or mention a user.
  - Workflow checkouts no longer keep the job token in the cloned repository; the submission check runs only for pull requests into `main`; the test-only Anthropic token exchange workflow is removed.
  - Added `SECURITY.md` (private vulnerability reporting), a gitleaks secret scan on commit and in CI (every third-party action is now pinned to a commit), and the validation script no longer prints text that looks like a secret.

## [0.9.102] — 2026-11-30

### Fixed
- Fix #1761: administrative actions — submitting GitHub issues, running AI Investigator reports, deleting saved reports, and resetting learned data (`climate_advisor.reset_learning_data`) — now require a Home Assistant administrator. Non-admin household members keep full access to everyday controls and read-only views in the panel, while admin-only buttons are hidden or disabled for them and the API returns a translated 403 error if called directly.

## [0.9.101] — 2026-11-29

### Before you upgrade
- **If your AI Investigator uses Climate Advisor's own "built-in Claude" (an Anthropic API key pasted into Climate Advisor's AI settings), read this first.** Built-in Claude is gone in this release. After you upgrade:
  - Your AI stays switched on, but it now runs through a Home Assistant **AI Task** entity. None is chosen for you. Until you choose one, the Investigator uses Home Assistant's preferred AI Task entity if you have set one (Settings > System > AI). If not, **Investigate** shows a notice asking you to choose an AI Task entity, and no AI report is written on its own.
  - Climate Advisor deletes the Claude API key it stored, and your other built-in Claude settings (model, reasoning, maximum response length, creativity and the monthly budget cap). Nothing else in your settings changes.
  - A notice in **Settings > Repairs** ("Built-in Claude was removed") tells you the same. It clears the next time Climate Advisor starts after you choose an AI Task entity or turn AI off.
  - To keep using the same Claude: add Home Assistant's **Anthropic** integration with your key, add an **AI Task** to it, click **Configure** on the AI Task, untick *Recommended model settings*, set its maximum tokens to 8192 or more and its thinking effort to medium, then in Climate Advisor open **Configure > AI settings** and choose that AI Task entity. The steps are in [docs/ai-provider-migration.md](docs/ai-provider-migration.md).
  - What you give up by moving: the report appears all at once instead of writing itself live, Climate Advisor no longer shows a cost estimate or enforces a monthly budget (spending limits are your provider's, for Anthropic the console usage page), and a report that runs out of room is no longer kept and marked cut short (Home Assistant's Anthropic and OpenAI integrations raise an error instead, and **Investigate** shows a notice naming the setting to raise rather than a report). The daily request limits and the circuit breaker are unchanged.
  - If you never used built-in Claude (you already pick an AI Task entity, or AI is off), your settings and reports do not change. For everyone, the AI Status sensor no longer has the `provider`, `model_in_use` and `monthly_cost_estimate` attributes, and the dashboard's AI status (`/api/climate_advisor/ai_status`) no longer returns `provider`, `model` or `monthly_cost_estimate`. An automation or card that reads them needs updating.

### Removed
- #1650, #1336: the built-in Claude client. Climate Advisor no longer talks to Anthropic itself, so it no longer needs the `anthropic` software package, and the AI settings lose the provider choice, the Claude API key, model, reasoning, maximum response length, creativity and monthly budget fields. The re-authentication card for a rejected Claude key is gone with them (the one for a rejected GitHub token stays). The AI status sensor drops its "monthly budget reached" state, model, provider and monthly cost attributes. The AI Investigator itself is unchanged: it works through any Home Assistant AI Task entity, as it has since 0.9.51.
- Home Assistant's quality scale: with no library left, the Platinum items "async dependency" and "inject web session" no longer apply and are recorded as exempt.

### Notes
- The config entry moves to version 22. Downgrading is not supported.

## [0.9.100] — 2026-11-29

### Changed
- #1762: the classic dashboard has been removed. Climate Advisor in the sidebar opens the dashboard that has been the default for a while; the "Back to classic" link is gone and so is the "classic" choice a browser could remember. Nothing is lost: every card, tab, report, suggestion and setting the classic page showed is in the dashboard (Status, Analysis, Debug, Settings), which is also the one that speaks your language. If you had chosen classic, or have a bookmark to it, you land on the dashboard instead (a link such as `#analysis` still goes to that tab). Nothing about how your house is controlled changes.

### Removed
- #1762: the classic dashboard page and the code only it used (`index.html` stays only as a few lines that forward to the dashboard, so old bookmarks and copied-over installs keep working): the "classic" choice stored in the browser, the "Back to classic" and "Try the new dashboard" links, and the checks and tests that covered only that page. The settings and the Home Assistant services are unchanged.

### Security
- #1762: thanks to @jeefy for the report. The classic page wrote a sensor's name (which can come from another device, such as an MQTT or Zigbee sensor) into the page without escaping it, its text escaper did not escape quotes, and some error messages were written in unescaped. Removing the classic page removes all three. Also, when you send a report to GitHub from the dashboard, the new issue is shown as a link only if its address is on github.com (otherwise just its number; the issue is still created).

### Fixed
- #1762: on a Celsius install the Debug tab's cycle-model line "sensor steps" showed a Fahrenheit value; it now follows your unit. The dashboard's browser tab is titled "Climate Advisor" instead of "new dashboard (preview)".

## [0.9.99] — 2026-11-29

### Changed
- #1751: the French texts no longer use the technical acronym "CVC", which most French speakers don't recognise. The equipment is now "chauffage/climatisation", and where the text means the thermostat's own mode it says "mode du thermostat", so it is not confused with the Heat/Cool mode. This covers the daily briefing, the dashboard, notifications, the bedtime fan options and the settings (80 texts). Contributed by @lboue in #1753; thank you.

### Internal
- #1766 (project tooling only, nothing changes in your house): code scanning (CodeQL) now runs from a workflow in the repository instead of GitHub's default setup, so pull requests from forks get scanned too. Before, an outside contribution could never merge, because the branch rules wait for scan results that never came.

## [0.9.98] — 2026-11-29

### Internal
- #1764 (project tooling only, nothing changes in your house): each nightly auto-diagnosis run now lists, in its run summary, the tool calls its allow-list refused (the tool and a short, redacted form of what it tried, never its output), so the list can be tuned. A diagnosis that cannot run because the Anthropic organization behind it is out of credit now says so, with what to do, instead of "unknown".

## [0.9.97] — 2026-11-29

### Internal
- #1760 (project tooling and security only, nothing changes in your house): the nightly auto-diagnosis, which runs Claude with permission to write to the repository, now trusts only text written by the repository owner and by the nightly's own failure report. Before, it picked the issue and the run to look at from any comment on a `nightly-failure` issue and handed it all of them to read, so anyone commenting on a public issue could put instructions in front of it. Now it works only on `nightly-failure` issues the owner or the nightly bot opened, takes the run id only from the exact marker in their text (checking every page of comments), reads a filtered copy of the issue (title, body and their comments), runs only for this repository's own nightly run (schedule or manual), and can use only the `gh` commands it needs. Reported in #1757 by @jeefy; thank you.

## [0.9.96] — 2026-11-29

### Added
- #1749: a new **Windows recommended** sensor you can use in your own automations. It is on while Climate Advisor's plan says the windows should be open right now, and off when they should be closed or kept closed (the outside air is humid, warming up past the house, or too cool, or no window period is planned). Its attributes give the plan's next open and close times (`next_open`, `next_close`), a short reason code (`cooler_outside`, `free_heating`, `humid_outside`, `warming_outside`, `too_cool` or `none`) and whether another window period still starts later today (`planned_today`). It is unavailable until the first plan exists after a restart. It is read from the same plan as Your Next Action, the daily briefing and the dashboard's Next 24 hours, with the same live checks for humid or wrong-way outside air. Its state follows live readings within about 5 minutes, and the plan's own open and close times flip it on time. It works in every language because you match a state and a code rather than text. It is a separate sensor from your door and window sensors: those say what is open, this says what the plan wants. Nothing else changes: it only reports the plan and sends no commands.

## [0.9.95] — 2026-11-28

### Internal
- #1745 (the tests and checks only, nothing changes in your house): three guards so a slow test run is noticed the way #1743 was not. The real Home Assistant test driver now counts how often it stops the simulated clock and fails a scenario that stops far more often than its simulated time warrants, naming the timers it stopped at most, so a new always-on timer cannot make the tier several times slower unseen. When a check job runs out of time, the summary that gates a merge now says which job, how long it ran and its limit, instead of only "cancelled". Any job in a run that used more than three quarters of its time limit gets a warning annotation (the nightly run too), without ever failing the run.

## [0.9.94] — 2026-11-28

### Internal
- #1746 (project tooling only, nothing changes in your house): the automatic submission check no longer runs on the fix pull requests that the nightly auto-diagnosis opens. Its AI review could never run on them and always showed a failure; the maintainer reviews those pull requests directly.

## [0.9.93] — 2026-11-28

### Internal
- #1743 (the tests only, nothing changes in your house): the real Home Assistant test tier had become two to nine times slower since 0.9.89, enough that the nightly run of it passed its one-hour limit and the per-change runs came close to theirs. Its scenario driver moved the simulated clock in one-second steps because it treated the responsiveness monitor added in 0.9.89 (a timer that fires every second and only measures) as something it had to stop for. It now skips that timer, so scenarios run at their old speed; the monitor still runs and Climate Advisor's own timers still fire on time.

## [0.9.92] — 2026-11-28

### Fixed
- Fix #1739: a vacation, guest or home/away switch that is shared with HomeKit or another system no longer ends your vacation or sends "Welcome home!" when it drops out or flickers for a moment. A switch that shows "unavailable" or "unknown" now keeps its last on or off value (and after a restart on the same day keeps the vacation you were on). A real change now takes effect after about a minute: if the switch flips back inside that minute, nothing happens. Coming home or leaving is acted on a minute later than before, and the 15-minute away timer starts after that minute.

## [0.9.91] — 2026-11-28

### Internal
- #1740 (the nightly checks only, nothing changes in your house): the nightly simulation of generated household days now runs as four parallel jobs instead of one, because the single job reached its two-hour limit on 2026-11-26. The four together run exactly the same households and the same checks. A nightly job that runs out of time is now reported as a timeout, with how long it ran, instead of "no failing test line found", and gets the automatic diagnosis a failure gets. A nightly-failure issue is closed, with a link to the passing run, when a later nightly run is fully green, unless it is for a household-promise hit (those depend on one generated day, so a green night does not show them fixed) or is labelled needs-human.

## [0.9.90] — 2026-11-27

### Changed
- #1734, #1727: when Climate Advisor decides whether to suggest opening the windows, it now weighs the benefit over the next 3 days (or until a day after the windows would close, if that is later), instead of over the whole week-long forecast. Before, today's suggestion could hinge on the forecast for 5 to 7 days out, which is much less reliable. In a small number of cases (well under 1 in 100 plans, and only with the newer prediction model) the next two days' window suggestions differ from before. Building the plan also takes about a third less processor time.

### Fixed
- On the night the clocks go forward, the plan's predicted heating and cooling could be slightly off when a window period started between about 2 and 4 am. This was a rare slip in the speedup added in 0.9.88.

## [0.9.89] — 2026-11-27

### Added
- #1730: Climate Advisor now watches how responsive Home Assistant is and shows it on the Debug card: how late Home Assistant's event loop runs, and how much processor time Climate Advisor's own background jobs and plan build take. If Home Assistant's event loop keeps running late (for 10 of the last 60 minutes), Climate Advisor writes one warning to the log that says whether its own work is the likely cause or the delay probably comes from somewhere else in Home Assistant (another integration, the recorder, a backup). It writes one more line when things are back to normal, and a reminder once a day if it lasts. It only measures and reports; nothing else changes. On machines with few cores, Climate Advisor now runs at most one fewer learning process than the machine has cores at once, so Home Assistant always keeps a core.

## [0.9.88] — 2026-11-27

### Changed
- #1727, #1730: Climate Advisor's routine work holds up Home Assistant for much shorter stretches, which matters most on slower machines like a Raspberry Pi. Saving and loading its larger history files no longer blocks Home Assistant for one long stretch (the longest single hold fell from as much as about 230 ms to a few milliseconds on a desktop machine), and the files stay readable by earlier versions. The Status page's prediction chart is much quicker to build: the 24 h view went from about a second to about 40 ms. The plan for the coming days, the prediction accuracy page and the nightly learning's preparation are also faster. Nothing you see changes: the plans, charts and learned values are the same as before.

## [0.9.87] — 2026-11-27

### Changed
- #1726: the prediction model's nightly learning now uses about a quarter to a third less processor time. Each night it starts from the previous night's model, and until now it also always tried a second search from scratch, which almost never found anything better. That second search now runs only when it can matter: when the night's learning did not settle, or when it moved the model a noticeable amount (for example after a change in the house or the season). Forecasts stay as accurate as before.

## [0.9.86] — 2026-11-26

### Internal
- #1728 (tests and test harness only, nothing changes in your house): new checks that stop background work from freezing Home Assistant the way #1722 did. Every job Climate Advisor hands to a background thread must now be listed with a measured cost, and anything that can take over half a second must run in its own process. A real Home Assistant test confirms the model fits keep Home Assistant responding while they run. The nightly simulation also writes a report of how much processor time each job and each loop step used, for the maintainers to read. It never fails a run.

## [0.9.85] — 2026-11-26

### Fixed
- Fix #1722: on slower hardware like a Raspberry Pi 4, Home Assistant no longer freezes for a minute or more while Climate Advisor learns. Before, the freeze could reset a Zigbee stick and raise false "entity not responding" alerts. The long learning work (the prediction model's fit, the night check and the heating and cooling rate refit) now runs in a separate short-lived process, so Home Assistant keeps answering while it runs. New installs no longer run the long learning fit during their first 3 days, when it could never produce a model, and a restart within 6 hours of the last attempt no longer starts one again at once. Thanks to Jeffrey Sica (@jeefy) for the report, the diagnosis and the first implementation (#1723).

## [0.9.84] — 2026-11-23

### Fixed
- Fix #1718: with automation switched off, if the whole-house fan runs on a closed-up house again after you briefly opened a window while the heat was also on, Climate Advisor now tells you again. Before, that second time went unannounced and the fan could run for hours on the sealed house (about 4 hours on a 9-29 °F night in the simulated case that found it). With automation on, nothing changes: Climate Advisor still stops the fan within seconds.
- Fix #1720: after Climate Advisor has told you once (automation off) that the whole-house fan and the heat or AC are running together, switching automation on and off again no longer silences that notice the next time it happens.

## [0.9.83] — 2026-11-23

### Fixed
- Fix #1717 (test harness only, nothing changes in your house): the household-promise checker in the test harness now judges each command Climate Advisor sends by whether automation was on at the moment it was sent, as Climate Advisor's own checker at home already does. Before, it looked only after the whole step had finished, so turning automation off (which first puts your normal setting back on the thermostat and only then goes quiet) was reported as "a command sent while automation was off", and a command sent while still in observe-only, in the same step that turned automation back on, could be missed.

### Internal
- Tests only, nothing changes in your house: 39 humidity and window-cooling scenarios promoted to golden after owner review (#1507). They lock in that the fan does not pull muggy air into the house and starts again once the air dries (#1691), that the blower does not blow coil moisture back into a humid house after cooling (#1693), that Humid Overcool dries the air within its limits and leaves your setting alone when it should (#1694), and that window cooling's blower keeps running through an open-window pause (#1705). All 39 also pass in a real Home Assistant run. In the test harness, an opened window in an engine-only scenario now also shows as open to the household-promise checker, and switching automation off in a scenario now happens in the real Home Assistant run too.

## [0.9.82] — 2026-11-23

### Changed
- #1715: the **Heating and cooling season** setting is now called **Heating and cooling allowed**, because "season" made it sound like Climate Advisor follows the calendar. It doesn't: your choice stays until you change it. The choices now read "Heating and cooling (as needed)", "Heating only" and "Cooling only", and the help text says what you'll notice: with Heating only, Climate Advisor never switches to cooling and suggests windows or blinds on warm days instead; Cooling only is the reverse; a house far past its comfort range still gets the blocked side until it's back in range. The briefing, Status line, Activity and chart now use the same words (for example "Cooling is off (you allowed heating only)" instead of "Cooling is off for the season (Heat only)"). All 17 languages updated. Stored values and behaviour are unchanged.

## [0.9.81] — 2026-11-23

### Fixed
- Fix #1712: if you change the thermostat's temperature while Climate Advisor is already holding an earlier change of yours (for example you set 69 °F, then later 67 °F or 70 °F), your newest temperature now gets its own full hold. Before, it was ignored: the Activity log didn't show it, and when the earlier hold ran out Climate Advisor put the schedule back over it, sometimes minutes after you set it. A change made inside the 10-minute confirmation is now recorded too and confirms from your newest setting.

## [0.9.80] — 2026-11-23

### Added
- #1694 (humidity, step 3 of #1507): optional **Humid Overcool** (Off by default, options: Learning & Behavior; dashboard Settings: Day types & savings). On a muggy day the AC's short runs cool the room but barely dry it, so the house stays sticky. With the option on, while the thermostat reports cooling and the house's dew point is 60 °F or more, Climate Advisor sets the thermostat 1 °F below your cool temperature, 2 °F after 30 minutes if it is still that humid, for at most 60 minutes per humid spell (back-to-back runs share the 60 minutes; they are renewed only once the house's dew point is measured at 58 °F or less, not when the humidity sensor drops out or comes back reading 58-60 °F). The AC runs about 25 minutes longer, and the room ends about 1 °F cooler and drier, still inside your comfort range. Your comfort temperatures, the chart's comfort band and every comfort check stay as they are; the chart's Thermostat set line shows the lowered value. It lets go once the dew point is down to 58 °F, after the 60 minutes, or when the run ends (the lowered setting is kept through the 45 minutes after the run, then put back; a run that starts within those 45 minutes carries on with the lowered setting while the spell still has minutes left, otherwise the setting is put back as it starts). It never acts in the sleep window, with a window open, away, during a pause, a fan session, a time-of-use bank, a pre-cool or your own change at the thermostat, never within 4 °F of the floor of the comfort range in force, and never on a thermostat that does not report when it is cooling (the Status page says so). Switching automation off, or removing, disabling or reloading the zone, puts your setting back at once (the same now happens for the bedroom-sensor adjustment, which used to stay on the thermostat while automation was off or after the zone was removed); the Activity report says it was released when automation was turned off. A restart simply ends it, and so does switching automation off and on again: either way the next humid run starts with a fresh 60 minutes. The Activity report shows "Humid overcool started / ended" rows and the Status page shows what the thermostat is set to and why.
- #1695 (humidity, #1507): a learning suggestion, **Turn on Humid Overcool**. In a humid house the AC's short runs cool the room but leave the air sticky, and Humid Overcool is off by default, so most people never find it. When the option is off and the AC ran for 4 hours or more in the last two weeks while the house's dew point was 60 °F or more, the learning card says so and explains what turning it on would do (the AC runs a little longer on muggy days, up to 2 °F below your cool temperature, still inside your comfort range). It is advice only: "Got it" changes nothing and the option stays off until you turn it on in Settings. It never appears while the option is on, and only actual cooling reported by the thermostat counts (a fan-only or idle humid day does not). Learning data gains one daily field for these minutes; days stored before this version count as zero (downgrading is not supported).

### Changed
- #1694: with Humid Overcool on, the chart log gains a row each time the thermostat reports an overcool step (`setpoint_change`), so learning sees every commanded step at the moment it landed. With the option off the chart log is unchanged. On a bedroom-sensor install (option on or off), switching automation off or unloading the zone now writes your plain setpoint once and logs "Automation turned off: plain setpoint restored".

### Fixed
- Fix #1709 (humidity, part of #1507): if your outdoor humidity comes from a sensor that reports humidity only (no temperature on the same device), the humid-night guard now works for you. Before, Climate Advisor could not work out the outdoor dew point from that sensor, so on a muggy night the whole-house fan or blower could still start and the windows could still be suggested. Now, when the outdoor humidity sensor has no usable temperature of its own (none, unavailable or not updated for 6 hours), the outdoor dew point comes from your weather service (its dew point, else its own temperature and humidity), exactly as when no outdoor humidity sensor is set up, and the log says once which source it uses and when the sensor takes over again. The Status chart still shows your sensor's own humidity. Indoor humidity is unchanged: an indoor sensor still needs a temperature on the same device.
- Fix #1705 (mirror): a minimum-runtime circulation run ending no longer switches off the blower when window cooling or natural ventilation has taken it over; the blower keeps running for them.
- Fix #1705: at bedtime or wake-up while window cooling is running, Climate Advisor now wraps window cooling up properly (blower off, your comfort setting put back on the thermostat, "Economizer deactivated" in the log) instead of only switching the blower off.

### Release notes
- **Humid Overcool is off by default**, on new and existing installs: nothing changes on a muggy day until you turn it on (Settings -> Learning & Behavior). The new learning suggestion only tells you about it; it never turns it on.
- **Switching automation off (or removing, disabling or reloading the zone) now also puts back the bedroom-sensor adjustment**: the thermostat returns to your own setting at once, instead of keeping the bedroom-sensor offset while automation is off or after the zone is gone.
- Daily learning records gain one field (humid cooling minutes); records from older versions read 0. Downgrading is not supported.

## [0.9.79] — 2026-11-23

### Fixed
- Fix #1705: on a blower (HVAC fan) install, opening a window on a warm evening starts free cooling with the blower, and Climate Advisor turned its own blower off about 5 minutes later as "fan running without Climate Advisor's warrant". If the house stayed above its cooling ceiling the blower never came back for the rest of the window session, so the house got no free cooling. The thermostat's report of Climate Advisor's own fan command was being read as "the thermostat was switched off". Now only a real switch to Off clears the blower record, never while window cooling or natural ventilation is running the blower, and a door/window pause no longer switches window cooling's blower to auto; switching the thermostat Off yourself during Climate Advisor's own blower run still clears it as before. Also, if anything else stops or records off the window-cooling fan (the fan check, a circulation run ending, bedtime, your own fan-off, a fan found not running), window cooling now ends its session, so its next check can start the fan again if free cooling still applies (never during your fan-off hold). Switching the thermostat Off does not stop window cooling's blower (as with natural ventilation); turn the fan off to stop it.

## [0.9.78] — 2026-11-22

### Fixed
- Fix #1488: on a hot day a heat-only home's briefing now says "HVAC Mode: Heat at 70°F (no cooling)" and gives window, blind and ventilation advice, instead of promising air conditioning and a pre-cool that never come. A cooling-only home on a cold day is told to close up and let the sun warm the house, not that the heater will run. When cooling or heating is locked out by your outdoor lockout or the season, the briefing names that as the reason; an outdoor lockout that today's forecast lifts (a cold dawn before a hot afternoon) does not count as off for the day.
- Fix #1542: the day plan and the Status "Next 24 hours" list no longer show air-conditioning runs, a pre-cool or "the AC switches on" for a heat-only home (or heating runs for a cooling-only one); the plan shows the heat held at the floor and still suggests opening the windows when the evening air is cooler (or, for a cooling-only home, warmer).

### Added
- Feat #1544: a heat-only home (for example electric baseboards) or a cooling-only one, and a home whose heating or cooling is locked out by the outdoor temperature or the season, is now described only by what it can do. The chart, Next Automation and the predictions no longer show a pre-cool or a cooling bank that will never happen (or the heating mirror), the "Pre-cool scheduled" Status line no longer stays up for a pre-cool that cannot run, and a hot afternoon with no cooling is not counted as a comfort failure, an incident, Comfort Score minutes or a "house is cold/hot, nothing running" alert. While a lockout steps aside because the house went too far past the edge, that side is judged as usual. The chart marks the edge the home cannot serve as advisory, with the reason.

## [0.9.77] — 2026-11-22

### Changed
- #1693 (humidity, step 3 of #1507): on a blower install that chose **HVAC Fan Restriction: Heat only**, the blower now waits out the 2 hours after the AC stops only while the house is humid (indoor dew point 55 °F or more, released at 54 °F so it does not flip back and forth). That wait exists so the wet AC coil does not blow its water back into a humid room; in a dry house the blower now circulates (and gives free cooling with the windows open) straight away. When Climate Advisor cannot read the indoor humidity, the 2-hour wait applies exactly as before. Nothing changes while the thermostat is in cool mode, with the default **Both (no restriction)**, for a whole-house fan, or for **Cool only** (heating leaves no water on the coil). The log says which applied, with the dew point.

## [0.9.76] — 2026-11-22

### Added
- #1692, #1696 (humidity, part of #1507): on a humid night Climate Advisor stops telling you to open the windows. When the outdoor dew point is at or above the Humid-Air Guard ceiling (65 °F by default), or the outdoor air is humid and wetter than the house, the window advice is withdrawn everywhere at once: the Next Action card says "Keep windows closed for now — it's humid outside (dew point X). I'll update the plan if it dries out", the briefing's Windows row says "Closed for now — humid outside (dew point X); I'll update the plan if it dries out", the plan list drops the open-window step and no longer promises a fan session, and the bedroom night strategy no longer offers (or asks you to run) the windows or the whole-house fan tonight. The same verdict stops the fan starts (#1691), so the fan and the advice never disagree. If the windows are already open, you get one notice: "Humid outside (dew point X): close the windows and the AC will take over." (or "... close the windows to keep the moisture out." when the thermostat is heating or cannot cool; during a blower session it says the AC will take over when the comfort band would cool). It comes once per episode and at most once an hour, not while you are away, and also while Climate Advisor's own fan session is still running; with the windows open the thermostat stays off, so closing them is what lets the AC dry the house. The card and the briefing say "for now": the advice comes back once the air dries, and the briefing on the dashboard is rewritten then (the morning push is not re-sent). Because the advice is withdrawn, a planned window period also ends early on a humid night, the humid-air line on the Status page also says the window advice is withheld ("Fan not started, no open-window advice: humid outside ...", or "No open-window advice: ..." on a house without a fan), and a day the advice is withdrawn all day is not counted for or against your window-tips record. The morning briefing has a new 💧 Humidity section with the indoor and outdoor dew point and what the guard changed today, and the AI assistant sees the same facts. A dry night, unknown humidity, or the guard switched off in Settings behaves as before.

## [0.9.75] — 2026-11-22

### Added
- #1691 (humidity, step 2 of #1507): on a muggy night Climate Advisor no longer pulls wet outdoor air into the house. Before the whole-house fan or the HVAC blower starts a ventilation session (including the parity "soft start"), before the morning/evening window-cooling economizer switches its fan on, before a session's fan is cycled back on, and before a whole-house fan's minimum-runtime cycle, it checks the outdoor dew point: at or above 65 °F, or at least 55 °F and 2 °F wetter than the house, the fan does not start. With a window open HVAC stays paused for it, as for any open window. A house with no fan keeps its morning/evening window-cooling AC run. The Next Automation card does not promise a natural-ventilation start while the guard blocks. A dry night still gets its free cooling, a session already running is not stopped, and a house without an outdoor humidity reading (sensor or weather service) behaves exactly as before. The Activity report shows one "Fan not started -- humid outside" row per humid spell, the Status page says so on the outdoor card while it applies (on installs with a fan, whatever the day type), and the log gives both dew points.
- New options under Settings -> Sensors & Fan: **Humid-Air Guard** (On) and **Humid-Air Dew Point Ceiling** (65 °F, 55-70 °F; shown and entered in °C on a Celsius install).

### Release notes
- The Humid-Air Guard ships **On** for existing installs too. On a humid night your whole-house fan or blower may now stay off where it used to start; turn the guard Off under Settings -> Sensors & Fan to get the old behaviour. Raising the ceiling only lets more nights through when the house is about as humid as outside: the wetter-than-the-house rule stays.

## [0.9.74] — 2026-11-22

### Added
- #1699 (phase 1, from #1560): you can now stop Climate Advisor cooling while it is cold outside ("No cooling below outdoor"), heating while it is warm outside ("No heating above outdoor"), or set the season to Heat only / Cool only, in the Temperature Setpoints options (all off by default). A locked side behaves exactly as if the thermostat could not do it: on a near-freezing night the thermostat is no longer switched to cool because the house is near the sleep ceiling, and a cool already armed switches to heat as soon as the lockout engages. A lockout releases 2 °C past its threshold, keeps its state when the outdoor reading is missing, and steps aside while the house is further past that comfort edge than the day's overshoot tolerance (locking again once the house is back at the edge, so it does not switch back and forth). If the zone can then neither heat nor cool, the thermostat is switched Off. The heating lockout must be at least 2 °C above the cooling lockout. Time-of-use banks and the overnight pre-cool are not written while their side is locked. The Status card shows "Cooling off: outdoor 3 °C (below 16 °C)"; the Activity Record logs each lockout engaging and releasing; diagnostics gain a `zone_capability` section.

### Changed
- #1699: Climate Advisor no longer sends a heating or cooling command the thermostat does not offer (for example a heating setpoint to a cool-only thermostat); the command is skipped quietly and is not reported as a failure.

## [0.9.73] — 2026-11-22

### Fixed
- Fix #1689: after an outage, the outdoor sensor can report 0 % humidity and exactly 32 °F for a few seconds before its real reading arrives. Climate Advisor used to accept that 32 °F as the outside temperature, so a decision taken in those seconds (window advice, natural ventilation, heating plans) could rest on a false freezing night. That reading (or a 32 °F first reading in the 30 seconds after the sensor comes back, before its humidity does) is now skipped: the weather service answers until the sensor's next reading or the 5-minute refresh, logged like any outdoor-sensor fallback. Any other first reading after an outage is still used at once.

### Added
- #1690 (humidity, step 1 of #1507): Climate Advisor now works out the dew point indoors and outside, ready for the humid-night protections that follow. Nothing changes in your house yet: no decision reads it. The dew point uses the humidity the Status chart already shows, paired with the temperature of the same device. It is unknown, which means today's behaviour, when the reading is stale, not in %, or taken from the thermostat while it reads high after a heating shutdown; a reconnect glitch (0 %) only drops that one reading. At night it uses the bedroom sensor, else the room's. The chart still logs humidity exactly as received.

### Docs
- The chart-log spec now says the `hvac` field is the thermostat's `hvac_action` (heating, cooling, fan, idle, off), not the HVAC mode. Rows written before 0.9.32 may show cooling or heating while only the blower ran (#1512 removed that relabel). Found by the #1697 investigation.

## [0.9.72] — 2026-11-22

### Changed
- #1700: the submission check's second comment builds on the first. It reads the contributor's edits and replies, says what the update settled, lists at most three things still missing, and gives one concrete next step. A reply that gives the form's parts counts, so the form isn't asked for again. Decisions that are the maintainer's (splitting, bug or feature, scope) go under "For the maintainer" instead of "Missing", the review knows which files are attached and that diagnostics hold the settings and versions, and it only calls two statements a conflict when it quotes both. Nothing changes in your house.

## [0.9.71] — 2026-11-22

### Changed
- #1687: a bug report now says whether the problem still happens on the latest release, pre-release or `main`, and what the reporter checked: an upgrade, the changelog since their version, `tools/fix_search.py`, or the code on `main`. The bug form asks, the submission check requires it, and the contributing guide and its AI-assistant instructions say to check before filing or fixing. Nothing changes in your house.

## [0.9.70] — 2026-11-22

### Fixed
- Fix #1685: the automatic submission check (0.9.69) posted nothing. It kept its files in a hidden folder, which GitHub's artifact upload skips, so its later jobs found nothing to read. The folders are no longer hidden, and a missing upload now fails loudly. Nothing changes in your house.

## [0.9.69] — 2026-11-22

### Changed
- #1683 (contributing; nothing changes in your house):
  - **Start with an issue.** A bug fix PR can follow its issue straight away, as a proposed fix. A feature or enhancement needs `approach agreed` on its issue first.
  - **Evidence or hypothesis.** Bug reports say which they are: attached data, or a labelled hypothesis with what would confirm it.
  - **New issue forms and a PR template.** The PR template asks for the project's analysis (evidence, origin, states, blast radius, mirror check, verification), and CONTRIBUTING.md has a new section on how we diagnose, fix and verify, with instructions to give your AI assistant.
  - **An automatic submission check** comments on each new issue and PR, at most twice, with what's missing or that it's complete.

## [0.9.68] — 2026-11-22

### Fixed
- **Security scan false positive cleared (#1681):** a test assertion in `tests/i18n_dashboard.mjs` read to CodeQL like an incomplete HTML sanitizer. It is now a word-list check that is no looser than before. Test only: nothing changes in your house.

## [0.9.67] — 2026-11-21

### Added
- **Thermostat recalibration after a furnace high-limit trip (#1676):** when the furnace overheats and switches itself off before the room reaches the setpoint, some thermostats (the Ecobee on the reference home) report a reading 6-7 °F too high for 9-42 minutes. Climate Advisor now spots that jump, logs a warning, and shows a Repairs notice you can ignore. Until the thermostat settles it reads the room from your sleep sensor or a dedicated indoor sensor (one "room temperature now from ..." row each way in the Activity log), and the false readings no longer go into thermal learning or the prediction model. With no other sensor it warns and keeps learning clean. The Status card says the thermostat is recalibrating, and the AI Investigator sees it as a named event instead of an unexplained artifact. New option **Recalibration Guard** (Options > Temperature Sources, on by default).

## [0.9.66] — 2026-11-21

### Fixed
- **No false comfort incidents on bedroom-sensor nights (#1678):** Climate Advisor no longer logs a comfort incident each time its bedroom loop starts the heat (or the AC), or at wake-up while the house warms to the day setting. The Activity log and the AI Investigator stop reporting a cold house that was only the planned setback. A loop at its limit, a stale bedroom sensor, the thermostat Off, or a furnace that never starts (or runs 45 minutes without bringing the room back) still raises one. The comfort score's violation minutes and the "no heating for hours" alert follow the same rule.
- The "comfort kept" note gives the real distance outside the comfort range (for example 1.6 °F, not 0.6 °F), and no longer counts the bedroom loop's own raise of the thermostat as the thermostat being set wrong (#1678).
- Comfort incident rows in the Activity table show the reading to one decimal, which sensor was judged (the bedroom at night), the tolerance used, and the target behind a setpoint the bedroom loop raised (#1678).

## [0.9.64] — 2026-11-21

### Fixed
- After a Home Assistant restart, a multi-zone install no longer shows raw text keys (such as `status.promise.comfort_kept`) in the first timeline, status card, briefing and activity-log entries. Zones started together no longer begin before the translations finish loading, and the AI Investigator's log records no longer collect `catalogs not loaded` warnings (#1673).

## [0.9.63] — 2026-11-21

### Fixed
- **AI Investigator reports say which day things happened:** a 7-day report used to list times like "6:15 AM" with no day, so events from different days blurred together. Every time in a multi-day report now carries its weekday and date (for example `Sat 11-21 10:31`), the AI is told to keep them in its Activity Summary and findings, and the dashboard's Activity record shows each row's date (#1674).

## [0.9.62] — 2026-11-21

### Added
- **Every setting is documented:** [docs/configuration-options.md](docs/configuration-options.md) explains all 109 setup and options fields: what each does, its default and its range. A test keeps it complete when options change (#1671).
- **Gold on the Home Assistant quality scale (self-assessed):** Silver was the last tier with open rules, so finishing it reaches Gold. Every module now has over 95 % test coverage (97.8 % overall, up from 94 %), and CI no longer lets a module slip back under 95 % (#1671). The README badge reads Gold; only the two Platinum items are left (strict typing, and the shared web session in #1650).

### Fixed
- If a night option were ever offered without its own label, planning the bedroom night would have failed for that evening; it now shows a generic label. No current option was affected (#1670).

## [0.9.61] — 2026-11-21

### Added
- README: a nightly **quality scale (self-assessed)** badge with the highest Home Assistant quality-scale tier Climate Advisor reaches (Bronze today, 50 of 54 rules), and a **strict typing** badge (#1668). The self-assessment now lives in `custom_components/climate_advisor/quality_scale.yaml`.
- The `brands` rule is met: the integration ships its own brand images, which Home Assistant 2026.3+ reads directly. That completes Bronze (#1668).

## [0.9.60] — 2026-11-21

> **Template warning:** **Last Action Time** and **Next Automation Time** are now timestamp sensors (#1648). Cards show them as "5 minutes ago" or "in 2 hours" in your language, and automations can trigger on them. Their state text changes: Last Action Time is now in UTC (`2026-11-20T14:00:00+00:00`), and Next Automation Time was a clock label like `6:30 AM` and is now a timestamp, or `unknown` when nothing is scheduled. A template that prints or compares the old text needs updating, for example `{{ as_timestamp(states('sensor.climate_advisor_next_automation_time')) | timestamp_custom('%-I:%M %p') }}`.

### Added
- #1643: **re-authentication.** When Anthropic refuses the Claude key, or GitHub refuses the token, Home Assistant shows a card asking for a new one; AI and report submission resume as soon as you enter it. A refused key is no longer retried three times.
- #1646: **reconfigure a zone** (the zone's ⋮ menu → Reconfigure) to move it to a new thermostat, weather service or notify service while keeping its learning, history and settings. Choosing a thermostat another zone already runs is refused, here and in Core Settings.
- #1649: the README has a **Troubleshooting** section (what each Repairs card and status means, how to report a problem) and **example automations**.

### Changed
- #1642: Indoor Temperature, Outdoor Temperature and Forecast High/Low show **unavailable** while their source (thermostat, sensor or weather service) is down, instead of an old value, and come back with the next good reading. The Automation switch stays available so observe-only can always be turned on. Plan and status sensors keep their values.
- #1648: Last Action Time and Next Automation Time are timestamps (see the warning above); AI Status lists its possible states for the automation editor.
- #1639: each zone's running objects live on its config entry (Home Assistant's `runtime_data`). After a zone is reloaded or deleted, the dashboard, REST views and services answer only for zones that are running.

### Developer
- #1641: the config flow and every options section are tested in real Home Assistant, including error-then-fix paths.
- #1644: CI combines both test tiers' coverage and fails if a module drops below its recorded floor.
- #1645: strict mypy with a ratchet: 62 modules are listed in `.strict-typing`, and the list only grows. The package ships `py.typed`.
## [0.9.59] — 2026-11-21

### Changed
- #1652: **learning suggestions are advice.** Accepting a suggestion used to make the card go away while nothing in the house changed. Every suggestion now shows **Got it** (it is hidden for 30 days) or **Dismiss**, and its text no longer promises an automatic change. The "frequent door/window pauses" and "comfort misses" suggestions are removed: Climate Advisor will not lengthen your door/window pause or move your away temperatures on its own. The `respond_to_suggestion` service and the dashboard still accept `accept`, as an acknowledgement; the two removed keys are now rejected as unknown.

### Fixed
- In every language other than English, Climate Advisor no longer drops English codes into translated text:
  - #1659: safety and control notifications (for example the air conditioner and whole-house fan running together) show the HVAC state as a word.
  - #1664: Activity Log entries show HVAC modes and actions, day types, trends, occupancy, sources and outcomes as words.
  - #1665: on the dashboard, confidence grades, calibration, day type, trend, recommended mode, the setback-skipped reason, AI status, report and activity sources, chart events and the remote fan speed show as words.
- #1660: when an AI report is cut short, the dashboard now tells you to raise **Maximum Response Length** in AI settings. Before, it named a setting that no longer exists. Other messages that point to a setting or menu now use its real name in each language.
- #1662: the AI output-limit warnings name **Maximum Response Length** instead of `max_tokens in climate_advisor`.
- #1663: every setting has the same name on the dashboard Settings tab as in **Configure**, in every language. On the classic dashboard, time settings now show their unit after the value.

## [0.9.58] — 2026-11-21

### Added
- #1656: **Traditional Chinese (Taiwan)**, Climate Advisor's 17th language. If your Home Assistant is set to Traditional Chinese (`zh-Hant`, `zh-TW`, `zh-HK`), Climate Advisor now speaks it everywhere: entity names and states, the setup and options wizard, services, Repairs, notifications, the daily briefing and the dashboard. Before, those languages fell back to English.
  - **Written for Taiwan from the English, not converted from Simplified Chinese.** The wording follows Home Assistant's own Traditional Chinese, so it reads like the rest of your Home Assistant: 溫控器, 暖氣/冷氣, 感測器, 設定, 排程, 離家, 您.
  - **A guard keeps it that way.** A new check fails if a Traditional Chinese string contains a Simplified character or a mainland-only word.
  - **Corrections are welcome.** Open an issue with the `translation: zh-Hant` label (see `docs/i18n-spec.md`). Thanks to the contributor who asked for it in #1636 and offered to review it.

### Fixed
- In the dashboard's **Next 24 hours** list, a weekday plus a 12-hour time (for example "Sat 12:38 AM", or 週六 上午12:38) could run into the step text beside it. The weekday now moves above the time when the pair doesn't fit, and the time never breaks.

## [0.9.57] — 2026-11-21

### Changed
- #1657: the AI Investigator writes its report in your Home Assistant language even when Climate Advisor has no translation for it, for example Swedish, Danish, Czech, Hebrew or Traditional Chinese. Before, those got English. Regional variants are kept too: Brazilian Portuguese is no longer generic Portuguese. In those languages the dashboard labels around the report stay English. English reports are unchanged.

## [0.9.56] — 2026-11-21

### Fixed
- Fix #1650: the AI Investigator now sees the project's known GitHub issues again, so a report can say "this is already tracked as #N". It read them through a Home Assistant call that was removed before 2026.3, Climate Advisor's minimum version. The error was swallowed, so every report since then went out without that context. The tests had mocked the removed call, which hid the problem; they now use the real one.

### Changed
- #1637 (Home Assistant quality scale, second batch). Nothing changes in what Climate Advisor does in your house.
  - **Services are always there** (#1638). The five `climate_advisor.*` services are registered when Home Assistant starts, not by the first zone. Calling one for a zone that isn't loaded, or with no zone set up, now gives a clear "unknown or unloaded zone" error instead of "service not found".
  - **Services say when they fail.** `respond_to_suggestion` with a key that doesn't exist is now an error that lists the valid keys. Before, it logged a warning and reported success. The dashboard's suggestion endpoint rejects unknown keys the same way (#1652). If a service's work fails (saving, resetting, sending the briefing), you get a translated error with the cause, not a raw exception.
  - **Icons follow Home Assistant's icon system** (#1647). Every entity, state and service has its icon in `icons.json`. Services get icons in Developer Tools. Trend keeps its arrows per state. Occupancy Mode now shows a different icon for away, vacation and guest, and the Automation switch shows a crossed-out robot when it's off. Other icons are unchanged.
  - **Day Type, Trend and Occupancy Mode are enumeration sensors** (part of #1648). Home Assistant now knows their possible values, so the automation editor can offer them. The states themselves are unchanged.
  - **Docs:** the README lists the tested hardware (Ecobee; nothing else has been tested yet). It also explains that a zone starts on fallbacks rather than waiting for a slow thermostat at startup (a deliberate choice, #1640).

## [0.9.55] — 2026-11-20

### Changed
- #1637 (Home Assistant quality scale, first batch): how Climate Advisor shows up in Home Assistant. Nothing changes in what it does in your house.
  - Each zone's device is now listed as a **service** instead of a piece of hardware.
  - **Last Action Time, Last Action Reason and AI Status are now diagnostic sensors**, like Heat and Cool Threshold. On the device page they are under Diagnostic, and auto-generated dashboards leave them out. They keep their names, IDs and history, and dashboards or automations that use them keep working.
  - **Trend is disabled by default on new installs**, because the same value is an attribute of Day Type. Existing installs keep it as it is.
  - **When an update fails, the log shows the error and its traceback once**, not on every 30-minute cycle until it recovers. The sensors still go unavailable until the next good update, and the recovery is logged once.
  - The README has new sections on removing Climate Advisor, how data updates, and known limitations.
- Self-assessment against Home Assistant's integration quality scale, and the road to Platinum, the top tier: tracked in #1637. The larger items have their own issues (#1638–#1650), and a monthly workflow (`quality-scale-report.yml`) posts a status comment on #1637.

## [0.9.54] — 2026-11-20

### Changed (CI only; nothing changes in your house)
- The README's test badges now refresh once a day (07:37 UTC, after the nightly) and on demand, instead of after every push to `main`. Each refresh re-runs both test tiers with coverage, about 13 minutes of CI, and the badges change little between merges. The required PR checks still stop a failing change before it merges.

## [0.9.53] — 2026-11-20

### Fixed
- Fix #1340: the AI Investigator no longer tells you to run `python tools/thermal_replay.py --chart-log --write` when it finds no chart-log observations. That script is a developer tool in the repository; a HACS install does not have it. Climate Advisor learns these observations on its own (once over the last 30 days at first start-up, then after each night-time period with the house closed and the heat, AC and fan off), so the Investigator now says that, and that there is nothing to run.

## [0.9.52] — 2026-11-20

### Changed
- #1624: switching automation back on after making changes with it off is now judged by whether the house settles in a good state, not by which of your changes wins. If you had the whole-house fan running and set the heat or AC while automation was off, Climate Advisor turning the heat or AC Off when you switch automation back on (the fan and the heat/AC never run together) is no longer reported as "Climate Advisor changed your thermostat setting". Nothing Climate Advisor does in the house changes. Any other undoing of your change is still reported.

## [0.9.51] — 2026-11-20

### Added
- #1336: use your own AI provider. The AI Investigator can now run on any AI provider you have set up in Home Assistant, such as OpenAI, Google Gemini, Anthropic, OpenRouter, Ollama or Nabu Casa Cloud. A local Ollama model keeps your house data at home.
  - Choose the provider's AI Task entity in Climate Advisor's AI settings, or leave the field empty to use Home Assistant's preferred AI Task entity. Climate Advisor no longer needs its own API key for this.
  - Set the provider to an output limit of at least 8192 tokens and medium reasoning. A context window that holds both question and answer (Ollama) needs at least 24k; 32768 is suggested.
  - Before an investigation runs, Climate Advisor checks the provider's limits where Home Assistant stores them. If they look too small, it says which setting to raise and offers *Run anyway*. It never blocks.
  - If a report fails at the provider's limit or comes back cut short, you are told which setting to raise.
  - On this path the report appears all at once instead of streaming, and there are no cost figures. The provider account is now the record of spending.

### Changed
- AI settings now apply to the whole install instead of each zone. Saving them in any zone saves them for every zone.
  - On upgrade, the settings of the first zone with AI turned on are used for every zone.
  - If zones had different AI settings, each zone's old values are kept in a backup, and a Repairs notice says whose settings were kept.
- Reasoning effort offers Low and Medium only. A saved High becomes Medium.

### Deprecated
- Built-in Claude, where you paste a Claude API key into Climate Advisor, still works but will be removed in a later release. To move:
  1. Add Home Assistant's Anthropic integration and give it an AI Task entity.
  2. Untick *Recommended model settings* and set max tokens to at least 8192. The default is 3000.
  3. Choose that entity in Climate Advisor's AI settings.

  A Repairs notice reminds you while built-in Claude is in use.

### Notes
- The config entry moves to version 21. Downgrading is not supported.

## [0.9.50] — 2026-11-20

### Changed (CI only; nothing changes in your house)
- #1625: the nightly auto-diagnosis and the `@claude` responder now log in to Claude with workload identity federation instead of a stored token. Each run exchanges its GitHub identity for an Anthropic access token that lasts about 10 minutes, so there is no Claude secret to expire or leak. Before, both used a saved token that had stopped working, so every diagnosis failed with "401 OAuth access token is invalid". An authentication failure now points at the federation setup instead of the old token.

## [0.9.49] — 2026-11-20

### Changed (CI only; nothing changes in your house)
- #1625: when the nightly auto-diagnosis cannot run, it now says why. The job summary and a comment on the nightly-failure issue name the kind of failure (for example an expired Claude token or a usage limit) and what to do, and the issue is labelled `needs-human`. Before, the job failed with only "is_error:true" and the issue got nothing. The `@claude` responder writes the same explanation to its job summary.

## [0.9.48] — 2026-11-19

### Fixed
- Fix #1620: in a home with a sleep or remote sensor and a narrow comfort band, the night forecast on the chart and in the night plan no longer runs warm. When the sleep loop raised the heat setpoint to the middle of the band (for example 68 °F in a 66–70 °F band), the forecast learned the thermostat against the band edge instead. It then ran the forecast furnace too long. Cooling had the same problem in reverse. The prediction backtest tool now picks each row's mode the same way.
- Fix #1594: the night forecast's warm-ups are closer to the real ones in homes whose thermostat or room sensor briefly reads the warm air of each furnace run. The forecast thermostat now learns its longest run from the home's own recorded runs, and no longer runs the forecast furnace past it. On one home's last 30 days the night forecast's average error fell from 1.18 to 1.02 °F and each forecast warm-up from 4.1 to 3.3 °F (real: 1.75 °F). Homes without that brief reading spike are unchanged (checked on 96 simulated homes). The forecast thermostat learns the new limit at the next daily refit.

### Notes
- The learned forecast model now stores each mode's longest run. Downgrading is not supported. An older version ignores the new field and forecasts as before.
- Test fix #1614: the fan-thermostat comparator's positive control now passes when run on its own or in any order.

## [0.9.47] — 2026-11-18

### Fixed
- Fix #1603: if you confirm Off as a manual override and then turn the thermostat to Cool or Heat while Climate Advisor is sending one of its own commands (a blower cycle, or the whole-house fan starting when a window opens), your change is no longer ignored. The dashboard no longer keeps showing "manual override: off" over a house that is cooling or heating, and your Heat choice is no longer reverted when the old Off grace ends.
- Fix #1612: a thermostat mode change you make a moment after Climate Advisor sends one of its own commands (its regular setpoint update, a blower cycle, the whole-house fan starting) is now noticed a few seconds later and respected as your manual override. Before, it was missed and Climate Advisor quietly put the house back on its own plan.
- Fix #1613: these changes are now detected as yours instead of being undone at the next update:
  - turning the heat or AC back on right after Climate Advisor pauses it for an open door or window;
  - changing the setpoint right after Climate Advisor's regular setpoint update;
  - turning the blower on just after that update.

  A thermostat switching itself to fan-only, or restoring its own program setpoint, in response to Climate Advisor's fan command is not read as your change.
- Fix #1596: at bedtime and wake-up, the Activity Report and AI context no longer claim a new band that was never sent; the row says "NOT sent" and why. That happens when the whole-house fan is running, the blower is ventilating through an open window, Climate Advisor is in test mode, or the thermostat rejected the command.
- Fix #1268: when natural ventilation ends at the comfort floor, the Activity Report shows the mode Climate Advisor actually armed instead of the day's label. If nothing was armed, it says "unchanged" with the reason: window still open, your change kept, or fan-off still pending.
- Fix #1597: when a window opens and ventilation starts, the Activity Report says the thermostat was turned Off (or left alone, and why), instead of "band-armed".
- Fix #1606: when natural ventilation restarts from a periodic re-check, the Activity Report also says what happened to the thermostat.
- Fix #1605: when ventilation cools the house to the comfort floor but the fan can't be switched off yet (the 5-minute toggle limit), Climate Advisor now waits. It doesn't restore heating or cooling or start a grace period while the fan still runs; comfort is restored once the fan stops. The Activity Report says the fan-off is deferred.
- Fix #1269: the AI no longer tells you Climate Advisor turns HVAC off on warm days. It knows the comfort band is armed, and that a heat or cool start inside it is normal.
- Fix #1272: on cloud thermostats that report a new setpoint late, a fan turning on or off right after a setpoint change no longer makes Climate Advisor send the same setpoint again. It waits up to 3 minutes for the thermostat to answer. A thermostat that really reverts to a different value is still corrected 30 seconds after the fan command.
- Fix #1595: on cloud thermostats that report a mode change 2–3 minutes late, Climate Advisor no longer shows "HVAC mode not applied" for a mode change that went through. A thermostat that really ignores the mode is still reported, about 3 minutes after the change.
- Fix #1244: on the night the clocks go back, a thermostat or fan change you make in the repeated 1 a.m. hour is no longer mistaken for Climate Advisor's own command and ignored; your change starts the manual-override grace as usual. Around both daylight-saving changes, these now run for their real length, not an hour too long or short:
  - the 5-minute fan toggle floor;
  - the natural-ventilation re-entry lockout;
  - the welcome-home notice spacing;
  - the fan stop when the indoor sensor goes offline.

  The Fan card shows the true stop time, and the daily comfort and away minutes can no longer go negative.
- Fix #1607: Climate Advisor's learning of how far your home keeps warming or cooling after the heat or AC stops now stays accurate across the daylight-saving changes. Each measurement window lasts its real 30 minutes, so the night the clocks go back no longer records outside-weather drift as coast, and the night they go forward no longer loses that night's coast sample.
- Fix #1593: at night, the v4 bedroom forecast on the chart and the Prediction accuracy page now follows how the bedroom nudge loop really works:
  - it remembers a setpoint raise already in force;
  - it counts short furnace runs as short;
  - it no longer shows a warm-up at bedtime.

  The night card's plan after bedtime also starts from the live state.
- Fix #1610: the forecast switches to the sleep band at bedtime in every home, instead of easing into it over two hours.
- Fix #1609: the forecast learns when your thermostat starts and stops heating against the setpoint it was actually given, so it no longer restarts the furnace too early.
- Fix #1616: the forecast uses the awake band from wake time and your own setpoint while you have overridden the thermostat. The Prediction accuracy backtest scores the forecast the same way.
- Overall, the forecast for the next 1–24 hours is more accurate for the whole house, and much more accurate for the bedroom 12–24 hours ahead. The timing of the bedroom's short night warm-ups on the chart is still approximate; that is the bedroom-model refit tracked in #1594.
- Fix #1267: when you leave home, the Activity Report and AI context no longer claim an "Occupancy setback" that was never sent. That happens when the whole-house fan is running, the blower is ventilating through an open window, Climate Advisor is in test mode, or the thermostat rejected the command; the row says "NOT sent" and why.

### Changed (tests and project tooling only; nothing changes in your house)
- #1238: if Home Assistant restarts after you started the whole-house fan with the RF remote (even while HA was down), Climate Advisor keeps the fan and your timer through the start-up window. A real-HA test now guards this.
- #1254: after you confirm Off as a manual override, then switch to heat and back to cool, Climate Advisor shows no leftover "manual override: off". A real-HA test now guards this on hot and warm days for both fan types.
- #1243: the simulations now press the dashboard's Cancel Override and Cancel Fan Override buttons the way Climate Advisor really does. A broken cancel (a fan-off pause that cannot be ended, a fan not handed back, a grace that will not cancel) would now be caught.
- #1604: if the air outside turns cool while Home Assistant is down, Climate Advisor doesn't start the whole-house fan or AC in the first minutes after the restart, before its start-up check of the house. Real-HA tests now guard this; starting afterwards is still allowed.
- #1267 / #1596: the simulation harness no longer counts a bedtime, leaving-home or wake-up band that never reached the thermostat as applied. A scenario now fails if it expects a setback that wasn't sent.

## [0.9.46] — 2026-11-18

### Fixed
- Fix #1331: downloading diagnostics or logs, or running the AI Investigator, no longer briefly freezes Home Assistant while the control-quality report is computed; the report is now built in the background.
- Fix #1598: Climate Advisor's 30-minute cycle no longer pauses Home Assistant to scan the whole year of chart history (the scan fed a value nothing read, so it is gone); charts and diagnostics also read only the days they need.
- Fix #1599: about once an hour, Climate Advisor trims old chart history; this no longer briefly pauses Home Assistant, even with a full year of history.

## [0.9.44] — 2026-11-18

### Changed (project records only; nothing changes in your house)
- The changelog matches the published releases again. Three changes merged at the same time on 2026-11-15 were listed under two separate 0.9.41 headings and a 0.9.42 heading. All three shipped together in the v0.9.41 release and are now listed there; there is no 0.9.42. A test now fails if the changelog repeats a version, lists versions out of order, or its newest entry does not match the integration version.

## [0.9.43] — 2026-11-18

### Fixed
- Fix #1590: tables on the new dashboard no longer squeeze their short columns. The Activity record showed times as "16:3" / "7" and headers as "Tim" / "e" and "Indo" / "or", because the rule that lets long translated words wrap also let a table shrink a column to one character. Times, temperatures and short words now stay on one line; long text still wraps, and a word too long to fit still breaks instead of widening the page.

## [0.9.41] — 2026-11-15

_#1580, #1583 and #1577 merged together and shipped as the v0.9.41 release; there is no 0.9.42._

### Fixed
- #1580: when a zone is reloaded or removed while Climate Advisor is changing the thermostat, the old instance no longer leaves a follow-up timer running after it has shut down. Nothing in the house changed, because such a timer was already refused when it fired, but it outlived the unload and failed the nightly test run of 2026-11-14. Every timer in the engine and the coordinator now goes through one guard that arms nothing once the instance has shut down.
- Fix #1577: asking the dashboard API for the short briefing (`/api/climate_advisor/briefing?verbosity=tldr_only`) now returns the short briefing — the same text the push notification carries. Before, the request was silently ignored and the full briefing came back, because the endpoint waited on a method that never existed. `verbose` is still accepted and returns the full briefing, as it always effectively did.

### Changed (project tooling only; nothing changes in your house)
- A failed nightly test run now files its own issue, listing the failing tests and broken household promises. A repeat of the same failure comments on that issue instead of filing a new one. A new workflow then has Claude diagnose the issue, post the diagnosis, and, when it can show a fix, open a draft pull request for review. Nothing merges or deploys automatically.

## [0.9.40] — 2026-11-15

### Added
- Feat #1341: the dashboard, its charts, the Settings tab, the Prediction accuracy page and the AI investigation write-ups follow your language (part 3 of 3 — multi-language support is complete).
  - **What you'll notice:** every tab of the new dashboard is in your Home Assistant profile language (each person sees their own), with local number, date and time formats. Arabic gets a mirrored right-to-left layout; charts keep time running left to right. Times on the dashboard follow your HA profile's time-zone setting everywhere, so the chart, the night card and the status text always agree.
  - **AI investigations** write their findings in your HA language (section headings stay English so the report still parses).
  - **Small English changes on the new dashboard:** Settings shows option names as words ("Fahrenheit (°F)", "Whole-house fan", "Both (no restriction)") instead of raw codes; dates read "Nov 2" (with the year when it isn't this year) instead of "11/2"; the Activity record shows its Settings, Source, Indoor and Outdoor columns; the time-of-use table headings read properly.
  - **Unchanged:** the classic dashboard stays English, and the Debug tab's field names stay English.

### Changed
- #1558 wording: the time-of-use schedule setting is now called **"TOU changes this setpoint"** (Cooling and heating / Cooling only / Heating only), and its help text says what it does: which setpoint the schedule may change, before and during its high-cost period (the cooling setpoint on cooling days, the heating setpoint on heating days). With **Cooling only**, the heating setpoint is never changed. Status now reads "… heating setpoint left unchanged" instead of "not applied to heating". Behaviour is unchanged from 0.9.39. All 16 languages are updated.

## [0.9.39] — 2026-11-15

### Added
- Feat #1558: a time-of-use schedule can be limited to cooling days or heating days.
  - **What you'll notice:** in a home with a gas furnace, set a weekday schedule to "Cooling only". On heating days it no longer pre-heats to your comfort ceiling before the high-cost period. Heating isn't electric, so that pre-heat saved nothing and only moved the thermostat. On cooling days it pre-cools as before.
  - **Shows why:** while you're home during the high-cost period, the Status card reads "TOU high-cost period skipped … not applied to heating", and the Activity record notes the skipped period.
- Feat #1565: a time-of-use schedule can be switched on and off by an entity you choose (a binary sensor, input boolean or switch), for example a peak-season helper for a rate that is on-peak only June to September.
  - **Off:** the schedule is skipped. The Status card reads "… skipped: its condition is off".
  - **Takes effect at once:** turning the entity on during the lead-up starts the pre-cool or pre-heat right away (and, while you're away, widens the band during the high-cost period right away); turning it off during one ends it right away.
  - **Missing or unavailable entity:** the schedule still applies, so a broken helper never silently stops pre-conditioning. Climate Advisor logs a warning and shows an entity-health card.
  - **Unchanged:** schedules without these settings behave exactly as before.

### Fixed
- A stored time-of-use schedule with a field Climate Advisor doesn't recognise no longer stops the update cycle (before: no time-of-use bank and no comfort band that cycle). Editing a schedule now keeps the settings the form doesn't show.

### Upgrade note
- **Downgrading isn't supported.** After you set a schedule's "Applies to" or enable entity, going back to 0.9.38 or earlier stops that zone from loading (no entities, no control) until you remove those settings.
## [0.9.38] — 2026-11-15

### Added
- Feat #1341: the daily briefing follows your Home Assistant language (part 2 of 3).
  - **What you'll notice:** the morning briefing notification, its short summary and the briefing on the Status card are written in your HA language. Each day type reads as natural sentences in that language, not word-for-word, and the times, temperatures, the day's window advice, the time-of-use hold and the learning suggestions inside it are translated too.
  - **After a restart or a language change:** the stored briefing is shown again in your current language. A briefing saved before this update shows its English until the next one is written.
  - **English is unchanged.**

## [0.9.37] — 2026-11-15

### Added
- Feat #1341: Climate Advisor speaks your Home Assistant language. Supported: English, French, Spanish, German, Dutch, Japanese, Portuguese, Italian, Polish, Ukrainian, Korean, Hindi, Arabic, Russian, Simplified Chinese and Turkish (part 1 of 3: everything except the daily briefing and the dashboard).
  - **What you'll notice:** setup and options screens, entity names and states, services, errors and repairs, every notification, the Status and next-action text, the timeline, learning suggestions, the night plan and the Activity record now follow your Home Assistant language (Settings → System → General). English installs see the same English as before.
  - **Numbers, times and lists** follow your language's conventions (for example `21,5 °C`, 24-hour clocks, "A, B et C").
  - **Automations:** sensors whose state is a sentence (Status, Your Next Action, Next Automation Action and similar) now show it in your HA language and carry a stable `code` attribute; use `code` in automations instead of matching the text. Fan Status keeps its English state values.
  - **New installs** in French, Spanish, German, Dutch, Portuguese, Italian, Polish or Turkish get entity ids in that language (Home Assistant's own behaviour). Existing entity ids never change.
  - **Small English changes:** a few times now use the 12-hour clock like the rest of the cards ("applies at 6:43 AM", "stops 2:30 AM", "until ~3:20 PM"); "1 minute" instead of "1 minutes"; lists read "A and B".
  - **Stays English:** logs, stored event records, diagnostics, GitHub text and the documentation.

## [0.9.36] — 2026-11-15

### Changed (tests only; nothing changes in your house)
- #1570: generated test days now also use thermostats with their own fan-mode names (a Honeywell T6 Pro's `Auto low`/`Low`/`Circulation`, a mini-split's speed list), so the nightly runs would catch a regression like #1556.
- #1572: the real-Home-Assistant test tier no longer reports slow tests as "crashed" workers on a busy machine. The per-test limit is now 240 s instead of 60 s, and a test that does run out of time is now named in the output.

## [0.9.35] — 2026-11-14

### Fixed
- Fix #1556: Climate Advisor now works with thermostats whose fan modes have their own names, such as the Honeywell T6 Pro (`Auto low`, `Low`, `Circulation`).
  - **What you'll notice:** when Climate Advisor turns its fan off, a T6 Pro goes back to `Auto low`. Before, it was set to `Low`, which is fan **On** on that thermostat, so the blower ran for days. Thermal learning now records observations on these thermostats. Before, `Auto low` read as "fan running", every heating/cooling observation was thrown away, and confidence stayed at none.
  - **Safety rule:** the fan-off command is never a mode known to keep the blower running when your thermostat has an auto or off mode. A thermostat with only fan speeds keeps the old behaviour of using the lowest speed for off. If no fan mode is safe to use for off, Climate Advisor won't start its fan, and it logs a warning that says why.
  - **Unchanged:** thermostats with a literal `auto`/`on` (Ecobee, Nest, most others) send the same values as before, unless their own reports show a mode does something different from its name.

### Added
- Feat #1567: Climate Advisor learns what each fan mode actually does from your thermostat's own reports, so nothing needs configuring.
  - **How it learns:** while heat/cool isn't running, it counts the minutes your thermostat reports its fan running vs idle in each mode. A mode that is almost never idle runs the blower continuously. What the thermostat reports overrides the name guess.
  - **What it never does:** guess from temperatures. A thermostat that never reports what it's doing stays on the name guess, marked "unverified".
- Feat #1568: what Climate Advisor learned about your thermostat is kept across restarts and updates.
  - **Firmware renames a fan mode:** only that mode is re-learned.
  - **You replace the thermostat:** the new one is learned fresh, and the old one's profile is kept, so putting it back restores what was learned.
- Feat #1569: one thermostat profile covers what your thermostat supports (heat, cool, both setpoints), what its fan modes do, and whether it reports its runs.
  - **In the logs:** one "Thermostat profile" line whenever something changes.
  - **In diagnostics:** the full profile, with the minutes behind each fan mode's meaning. Attaching the diagnostics file to an issue is enough to debug a new thermostat.

## [0.9.34] — 2026-11-13

### Fixed
- Fix #1553: with a bedroom (sleep) sensor, the Status chart's v4 line and the plan no longer show the bedroom sliding below your sleep temperature overnight.
  - **What you'll notice:** at night the v4 line shows the bedroom held near your sleep floor, with the heat coming on as it does in your house, instead of coasting 2–4 °F under it and jumping back at wake-up. The plan's faded heating strips and its "Heat runs about N min" text now include the night heating.
  - **Why it was wrong:** at night Climate Advisor reads the bedroom and raises the hallway thermostat's setpoint, up to 4 °F above your sleep floor, until the bedroom gets there. The forecast and the plan held the hallway at the floor instead, so with a bedroom about 2 °F colder they predicted no heat at all.
  - **What the house does is unchanged:** decisions never read this line. The Prediction accuracy page now scores the v4 forecast of what your house really does at night.
- Fix #1554: the bedroom night card ("Tonight in the bedroom") now models the bedroom heating the same way the house does, using the same rule as the chart. On homes set to Celsius it used to step the thermostat by 2 °F instead of 1 °C, so its minutes and temperatures could differ slightly.

## [0.9.33] — 2026-11-13

### Fixed
- **Fix #1537: the household-promise checks no longer guess whether your heat or air conditioning was running.**
  - **What you'll notice:** on a thermostat that doesn't report whether it is heating or cooling, the Activity log no longer says the house stayed outside your comfort range (or that the heat started right after the AC) on the strength of a guess made from the mode and the room temperature, and no longer excuses a miss on such a guess either. While the thermostat is set to a mode that could be fixing the room, that time is counted separately as "equipment unknown" instead of being judged; with the thermostat Off, or in the opposite mode, the room is still judged as before. Thermostats that report heating and cooling (most do) are judged exactly as before.
  - **Why:** Climate Advisor never infers heating or cooling from the mode, the fan or the room temperature (owner decision). The promise checks were the last place that still did.

- **Fix #1540: an open window takes over from a running air conditioner when the air outside is cooler.**
  - **What you'll notice:** if a window opens while the AC is cooling and the whole-house fan's start has to wait a few minutes (it was just switched off), the AC no longer keeps cooling into the open window once the wait is over: the AC turns off and the fan starts. The same holds for a furnace still running into an open window with cooler air outside and the room above your comfort floor. Your own manual override still keeps your heating or cooling running.
  - **Why:** the retry skipped any moment the compressor was running, so the free cooling never started.

### Internal
- Simulated thermostats in the test harness now report whether they are heating, cooling or idle, from their own control loop, as real thermostats do. A scenario can model a thermostat that doesn't (`thermostat_reports_hvac_action: false`); the three scenarios that test that case keep doing so. Three scenarios' decisions were re-derived (owner-approved): bedtime keeps the heat on a cold night instead of switching to cool while the furnace was still running, and no heat is armed one reading after the air conditioner stopped on a hot day.
- Fix #1539: the multi-zone test harness's thermostats report heating, cooling or idle the same way (they reported nothing before), with the same opt-out.

## [0.9.32] — 2026-11-12

### Fixed
- **Fix #1512 (reopened): the furnace's coast is learned on thermostats that run the blower after the burner stops.**
  - **What you'll notice:** on homes whose thermostat keeps the blower going for a minute or two after a heating run (Ecobee and many others), or runs it before the start, Climate Advisor now sees the room keep warming after the burner stops and allows for it, so pre-heat and recovery overshoot less. The same holds for the air conditioner's blower after cooling.
  - **Why:** the blower period was read as a short heating run of its own. That cut the real run's coast off at the stop (on the owner's home the room kept rising 1.3 °F that was never recorded) and threw the blower period away as "too short". Heating and cooling runtime no longer include the blower minutes either.
  - **Big systems on fine sensors:** a room sensor that reacts a couple of minutes late made a strong furnace or AC look 20-40 % weaker on short runs while claiming to be sure. The delay is now measured and allowed for (to within a few percent in testing), and the confidence says honestly when it cannot yet tell.
  - **Honest confidence:** a rate that depends on a guessed (typical-house) heat-loss rate is no longer shown as "fairly sure". Long, informative runs now count for more than short pulses and keep their value longer; a run of short pulses no longer pushes a long, accurate one aside, while a real change in the house is still picked up quickly.
  - **Whole-degree sensors:** if your temperature sensor reports whole (or half) degrees, normal heating and cooling cycles cannot measure how fast your home heats or cools. Analysis, Debug and the AI assistant now say so plainly, say which rate is used instead (the one learned before, or a typical home's), and that longer setback recoveries can still teach it and a finer sensor (such as the thermostat's companion sensor) fixes it.
  - **Nothing changes at the upgrade:** the rate, its confidence and everything the decisions use stay as they were until the next new heating or cooling run is recorded.
  - **Accurate runs are kept:** the heating and cooling runs Climate Advisor remembers are kept by how much they still tell it, not by their age, so a long, accurate run is not forgotten after 90 days of short ones, while a run that newer runs contradict is let go.
  - **Thermostats that report late, and big systems:** a thermostat that reports the start and stop of a run a little late (common with cloud-connected thermostats) no longer makes the system look weaker, and a large system (over 15 °F an hour) is no longer capped at 15 and shown as sure.
  - **Small systems in mild weather:** when the rate depends on a heat-loss rate that has not been learned yet, the confidence now says so instead of "fairly sure".
  - **Fix #1534: the blower's run-down never switches your heating or cooling off.** On thermostats that restart the blower within a minute of the burner or compressor stopping (heating, then idle, then fan), Climate Advisor treats that blower as the run's own blower phase, exactly as it already did when the thermostat went straight from heating to fan: its fan check never turns the heating or cooling off because of it, never takes it for a ventilation session, and the Activity log names it as the blower after a run. A fan that starts minutes later is not mistaken for it. Switching the thermostat Off mid-run no longer raises a "fan running while Off" warning for the blower's run-down either.
  - **Fix #1535: the blower's start-up before a run is never taken for a ventilation session.** On thermostats that run the blower for a moment before the burner or compressor starts, Climate Advisor waits two minutes before treating an unexpected fan as its own business: if heating or cooling starts meanwhile, it was the run's blower and is left alone (it could otherwise have been adopted as a window-ventilation session with the windows open). A fan that keeps running on its own is still recognised as before.
  - **A changed house is picked up quickly, even after a long accurate run:** a long run that newer runs contradict now gives way within about 20 normal runs, and one long run can no longer erase what was learned before.
  - **Honest grades for small systems, and for Celsius sensors:** a small (undersized) system is no longer shown as "sure" while its measured rate is still uncertain for its size; a sensor that reports half a degree Celsius is named as such, and on a zone that uses v4 the notice says the decisions use v4's own rate.
  - **A thermostat that doesn't report heating or cooling is no longer guessed from its fan or mode:** Climate Advisor counts a heating or cooling run only when the thermostat says it is heating or cooling. A fan running (on a hot day, for circulation, or Climate Advisor's own ventilation), or the heat or cool mode merely being on, is never counted as heating or cooling time. If your thermostat has never reported it, Climate Advisor says so after three days on Analysis, Debug and in the AI assistant, and tells you which heating and cooling rates it uses instead; its daily cost estimate is left blank rather than shown as zero. A thermostat that does report its runs is never told this, however long a mild spell lasts. (This supersedes the old #93 / #1240 behaviour, owner decision.)
  - **Fix #1536: the sun and the house's heat loss are no longer learned from unreported heating.** While the thermostat is in heat or cool mode without saying whether it is running (its fan running, or no report at all), Climate Advisor leaves that stretch out of what it learns about sun gain and how fast the house loses heat, so furnace or air-conditioner heat is never credited to the sun or the walls.

### Internal
- Dev thermostat simulator (test tooling): it now reports each heating, cooling or fan change at the moment it decides it, before any of that tick's heat, as a directly connected thermostat does. It used to report every change 30 seconds late. A new `edge_report_delay_s` option models a cloud-polled thermostat on purpose. Real-HA learning tests now use a flat forecast so Climate Advisor reads the same outdoor air the simulated house feels. The simulator can also report "idle" for a moment between the stop and the blower overrun (`idle_before_overrun_s`, like the owner's Ecobee), and the real-HA tests cover that sequence for heating and cooling.

## [0.9.31] — 2026-11-11

### Fixed
- **Fix #1525: a season without heating (or cooling) no longer replaces what v4 learned about it.**
  - **What you'll notice:** on a zone that uses v4 (the default), the first cold mornings of autumn pre-heat and recover on the heating rate your home learned last winter, not one guessed from the air conditioner's rate; in spring, pre-cooling starts from last summer's cooling rate. Through a season with no heating (or no cooling), v4's confidence no longer reads "low: heating or cooling not yet observed" for a mode your home has learned, and that mode's thermostat start/stop behaviour stays learned instead of going back to the defaults. The Debug tab says "heating ok: carried from last season". The same holds for the window and whole-house-fan rates: a winter with the windows shut no longer forgets how fast open windows or the fan cool the house, and the bedroom night plan no longer forgets which nights it has checked.
  - **Why:** v4 learns from the last 30 days, a window chosen because older rows made its forecasts worse. A mode missing from those 30 days lost its learned values: its rate was re-derived from the other mode with a fixed ratio (about half wrong on a home whose furnace is much stronger than its AC), its thermostat offsets reset and its grade dropped. Now a mode the house learned keeps the values the previous fit used while the 30 days hold no usable evidence of it, and its new runs take over gradually: last season's share halves for every 20 new runs (every 5 when they disagree with it), never because time passed. A home that has never used a mode, or used it too little for v4 to grade, keeps the old rule. A fit that cannot run for a night (too little data) no longer costs the next fit what was learned.
  - **Steady through a thin night and a model switch:** a night whose data shows too little heating (cooling) to judge no longer resets how far the new season's runs have already taken over; and when Climate Advisor switches between forecasting the whole house and each room separately, the learned heating and cooling rates come along instead of snapping to a guess (one home's cooling rate used to drop from 2.55 to 0.43 °F/h at such a switch).
  - **Only for the same equipment:** if a zone is pointed at a different thermostat, the old system's heating and cooling rates are not carried over; v4 learns the new one from scratch. A new temperature sensor on the same system keeps what was learned.
  - **The bedroom night plan's checks:** whether a kind of night (windows, fan) counts as fully checked is now decided per kind, so one kind still being checked no longer holds another back for a season.
  - **Nothing changes at the upgrade:** the first fit after it uses what the previous model already used; the 30-day window, and the fan rate's reliance on it alone, are unchanged.
  - **Tools:** `tools/predict_backtest.py` carries each week's fit into the next the same way (`--no-carry` for the old behaviour), and its report lists each week's gains.
- **Fix #1529: one bad night no longer makes v4 forget the house.**
  - **What you'll notice:** when a nightly v4 refit cannot produce a usable model (a sensor outage or a gap in the history left too little data, or a calm week it could not learn from), pre-heat, the time-of-use bank, setback depth and the ceiling guard keep using the model learned before, instead of falling back to the "still learning" defaults until a good fit returns. The Debug tab shows "Last refit: last refit unusable (reason); keeping the model from <date>". After three unusable refits in a row (Climate Advisor retries every 6 hours) the Status chart note, the log and the AI investigator also say that the decisions are still using the model from that date. The next usable refit takes over as before. If you change the zone's temperature sensor, an unusable refit no longer keeps a model made for the old sensor; the next good refit starts from what that model learned. A new home that has never had a usable model behaves as before.
- **Fix #1528: a winter with the windows shut no longer resets the learned window and whole-house-fan rates to the defaults.** v4's second fit attempt started from the typical-house values and could put them back on a night with no window or fan use; the learned values now hold until the windows or the fan are used again.

## [0.9.30] — 2026-11-11

### Internal
- Fix #1527 (test tooling): the nightly no longer reports a false "heat started right after the AC" failure when a simulated person changes the thermostat in the same second Climate Advisor does. Generated occupant thermostat changes now happen at a random second of their minute, as a real person's would. Climate Advisor ignores a mode change within 3 seconds of its own write, treating it as that write reporting back; this is documented and accepted. Nothing changes in the house.
- Test fix (found while verifying #1527): the #1508 memory guard now counts only the simulated days it runs itself, tracked by identity. In a full parallel test run it could count leftovers from earlier tests in the same worker and fail at random.

## [0.9.29] — 2026-11-11

The version number will be set at merge.

### Fixed
- **Heating and cooling rates are learned from every cycle, in every home (Issues #1512, #1516).**
  - **What you'll notice:** homes whose furnace keeps warming the room after it stops (#1512), homes where the room warms after an AC run (#1516), and homes with a whole-degree thermostat reading now get a heating and cooling rate that is never worse than the typical-house default and improves with every informative cycle. The Analysis tab's house model says how sure it is (not enough yet, rough, fairly sure, sure) and how far the room keeps going after a run; on a v4 zone it also says "decisions use v4's X; the cycle model measures Y". The Debug tab and the AI investigator show the same numbers. A whole-degree sensor with short cycles reads "rough" rather than guessing (it cannot be "sure": a 5 to 8 minute cycle moves the room one step or none).
  - **Why:** the earlier estimators asked either what the room does after the equipment stops (the original code) or what one run did between its start and stop. Backtests on realistic data showed a single short run on a whole-degree sensor cannot identify the rate, so those swung wildly. Climate Advisor now records every heating and cooling cycle with the room readings around it (`climate_advisor_cycles.json`, per zone, kept 90 days back from the newest cycle of the same mode, each mode with its own half of the 3000-cycle cap, so a busy cooling summer keeps last winter's heating cycles) and fits all recent cycles of a mode together, starting from a prior (the typical house for a new home, or the home's own stored rate weighted by how much evidence is behind it). It models the coast after the equipment stops as its own term, so the room's drift is no longer mistaken for the rate. A cycle counts only when the room moved at least three sensor steps; spikes, thermostat restarts and the unavailable thermostat are handled; an old cycle counts half as much for every 20 newer informative cycles of its mode, never less because of time.
  - **Which engine uses it:** with v3 as the prediction engine, decisions read the fitted rate. With v4 (the default), decisions keep v4's control rates and the cycle model is shown beside them. The leak rate decisions use is still the closed-house rate learned from closed-up stretches; the cycle model's own leak figure is only a diagnostic.
  - **Skipped cycles say why:** too short, room moved fewer than three sensor steps, a window or the fan, a setpoint change, a restart, or the thermostat unavailable. They show in Analysis, Debug and the AI context, and in `tools/learning_db.py` and `tools/thermal_health.py`. The older "run too short" and "room moved less than the sensor can show" entries already in your history stay, marked as the old method, and age out.
  - **The open-window rate no longer stands in for the closed-house rate.** Heat-rate learning and the forecast bridge no longer borrow the window-open rate when the closed-house leak rate is unknown; the forecast uses the schedule fallback until the leak rate is learned from closed-up stretches (windows closed, fan off, not settling after a run).
  - **Old values age out instead of being wiped, but only as new measurements replace them.** The heating and cooling rates, and the confidence in them and in the leak rate, give way only as newer measured cycles (for the leak rate's confidence: new closed-up stretches) replace or contradict the old values, faster when the new cycles disagree with the old rate. A quiet season, or a sensor that cannot measure the rate (whole-degree short cycles), changes nothing: with no informative new cycle the rate the decisions use is still the best evidence. Nothing resets and nothing falls to defaults; the first load after the upgrade changes no rate.
  - **Retired:** the per-run off-edge estimator and the duty-balance fit over chart_log rows (it failed on real data). Their stored observations stay and age out.
  - **Tools:** `tools/thermal_replay.py --cycles` fits the stored cycles with the production model (read-only, over SSH); `--hvac` now only replays the thermostat swing. `tools/predict_backtest.py`'s as-of v3 rebuild refits heating and cooling from the cycles recorded before each test week. `tools/learning_db.py --model` prints each mode's fit with its grade.
  - **Verification fixes before release:**
    - **A thermostat with a finer companion sensor learns from that sensor.** On the default "thermostat" indoor source, when Climate Advisor reads the thermostat's finer companion temperature sensor, the cycle recorder now hears every change of that sensor, not only the moments the thermostat's own (often whole-degree) reading changed. Each reading is recorded once, from the sensor actually in use.
    - **Learning confidence no longer drops at the upgrade.** A home whose heating and cooling were well learned keeps its confidence (and with it pre-heat timing, the natural-ventilation thermal-floor check and the "thermal profile ready" state) through the upgrade. Confidence now reflects the evidence behind the rate: confidence and learned rates give way only as new measured cycles replace or contradict them; a quiet season or a sensor that cannot measure the rate changes nothing (a whole-degree thermostat that short-cycles keeps its confidence, and with it the natural-ventilation thermal-floor check, for as long as no cycle says otherwise). A cycle fit that agrees with a well-established rate is not graded "rough" just because it barely moved it.
    - **Changing the setpoint no longer throws the run away.** A setpoint change arrives a few seconds before the equipment stops (Climate Advisor's own changes too); the run up to that moment now counts, and only the drift after the change is left out. A run that keeps going after a change counts in two parts. On a heat/cool (auto) thermostat only the setpoint of the running mode counts: changing the cooling target does not cut a heating run, and the other way round.
    - **Swapping the indoor sensor does not snap the rate back.** The last learned heating or cooling rate is kept and gives way only as the new sensor's cycles arrive, instead of jumping back to the older value overnight. The same holds after a season without heating or cooling: the first cycles in autumn start from last winter's rate, with no step.
    - **Less writing and less work on small hardware.** The cycle file is written periodically (and when Home Assistant stops; after a crash the most recent cycles may be missing: the next refit uses the cycles that were saved, as if the lost ones had never happened, and counts nothing twice), the full refit runs at most every 30 minutes per mode (sooner after three new informative cycles, and at start-up), each cycle is still checked at once, and the cycle store keeps readings in about a sixth of the memory. Readings keep the sensor's own resolution (a 0.01 °C sensor's 0.018 °F steps are no longer rounded); the existing cycle file is converted on load.
- **Fix #1523: the closed-house leak rate no longer reverts after a season without closed-house measurements.**
  - **What you'll notice:** after a summer with the windows open (open-window measurements only, no closed-up stretch), setback depth, pre-heat timing and the natural-ventilation thermal-floor check in autumn use the leak rate your home learned before the summer, not the value from before the upgrade. When closed-up stretches return, the rate moves over about twenty of them, not in one jump on the first one. A flood of one kind of measurement (open-window, fan or sun) can no longer push the closed-house measurements out.
  - **Why:** every new measurement of any kind dropped the stored measurements older than 90 days and kept only the newest 200 overall, so a kind that went quiet for a season lost all of its measurements; and each measurement's weight halved every 21 days, so the first new one after a gap outweighed the whole season-old set. Now each kind keeps its own share of the 200, its own oldest leaving first, never because of age; and a measurement's weight halves for every 20 newer measurements of the same rate, not with time. The same holds for the stored heating and cooling measurements behind the rates on v4 zones.
  - **Tools:** `tools/thermal_replay.py --write` keeps the measurements the same way (it used to apply the old 90-day cut when writing the learning file).
- **Fix #1524: the hour the forecast expects the sun's heat no longer jumps on a calendar date.**
  - **What you'll notice:** the solar peak hour behind pre-cooling and the predicted indoor curve stays where your home's closed-house measurements put it until newer air-conditioning days say otherwise. It used to switch to the air-conditioning estimate on the 91st day after the last closed-house measurement, with nothing new measured, which could move the expected peak by an hour or more overnight. Now each new air-conditioning day moves it a little (about halfway after 20 days that roughly agree, after 5 that disagree by an hour or more), and new closed-house measurements bring it back the same gradual way, never in one jump. The value in use does not change at the upgrade.
  - **Also fixed:** each air-conditioning day is counted once. The estimator re-reads the whole log every day and used to count every day again each time, so the count grew daily and the estimate leaned on the oldest days. Only complete days count: today's day is read once it is over. A closed-house window re-read by the next day's check is no longer counted twice either.

## [0.9.28] — 2026-11-11

- Fix #1517: the time-of-use bank, the ceiling guard and the nat-vent pre-cool now start early enough to reach the target, because the lead time allows for the house drifting toward the outdoor temperature while the equipment runs.
  - **What you'll notice:** on cold or hot days the bank and the ceiling guard start earlier (a few minutes to tens of minutes) so the house is at the target when the period starts; before, about 1 recovery in 5 was more than 5 minutes late. On mild days the start can be a little later. A target the equipment cannot reach at the current outdoor temperature starts at the maximum lead (4 hours). The 4-hour maximum stays (longer pre-conditioning is beyond any realistic time-of-use use); when the target looks out of reach even with a full 4-hour run, Climate Advisor now logs a warning (at most once every 6 hours per target) saying the house may not reach it by the window start.
  - **Unchanged:** with no learned house leak or no outdoor reading, or a leak rate graded below medium confidence, the lead is exactly what it was (a noisy rate can no longer stretch a lead to the 4-hour cap on a mild day).
  - **Internal:** one shared function (`thermal_lead_time.compute_lead_minutes_from_rate`) now carries the leak term for the TOU bank (Home/Guest and Away/Vacation), the ODE ceiling guard and the nat-vent plan.
  - **House model on v4 zones:** where the prediction engine in Settings is v4 and has learned your house, the lead comes from v4's own house model (it also counts the walls' thermal mass and the sun) stepped with the equipment fully on against the forecast, not from the leak formula. A heavy, sunny house needs much longer than the formula says, so the bank, the ceiling guard and the pre-cool start earlier there (up to the 4-hour cap). On v3, or while v4 is still learning, the leak formula applies when the house's leak rate has medium or high confidence; below that (including a v4 fit graded low) the lead is the plain formula, exactly as before.
  - **Internal:** `thermal_lead_time.stepper_lead_minutes` / `stepper_lead_minutes_before` take an engine-neutral `HouseStepper` (`prediction_engines.control_stepper`, supplied by the coordinator as the optional `house_stepper` argument). The goldens `r6b_tou_bank_lead_follows_primary__v4` and `..._heat__v4` were re-derived a third time with different house inputs so the stepped lead lands inside the run and tells v3, the first-order formula and the plain formula apart (cooling window 13:40, heating 14:14; owner approved 2026-11-11).
- Fix #1519: the nat-vent plan's "start pre-cool at" time now uses your AC's learned cooling rate and the house's leak (on a v4 zone, v4's own house model) instead of always showing a fixed 2-hour lead. Display only; no decision reads it.

## [0.9.27] — 2026-11-11

### Internal
- **The simulation test harness no longer fills `/tmp` (Issue #1518).** Every headless coordinator built without a `config_dir` left a `ca_sim_coordinator_*` / `ca_sim_multi_zone_*` folder behind; a development container collected about 581,000 of them. The harness now removes each folder with the simulated Home Assistant it belongs to, at process exit at the latest (also at the end of each test session, as a backstop), and sweeps its own folders older than 6 hours that a killed run left; the real-HA test conftest sweeps stale `ca_sim_portion_*` copies the same way, and two unit tests use pytest's temporary folders. The real-HA test tier's 60-second per-test timeout now uses pytest-timeout's `thread` method, so a test that hangs where the default signal cannot reach (seen under heavy load) ends its worker instead of stalling the run for hours (the nightly real-HA job now runs with workers too, so a timeout replaces one worker rather than ending the run). Development and CI hosts only; no change for Home Assistant installs.

## [0.9.26] — 2026-11-10

- Fix #1514: a setpoint band whose heat and cool are less than 4 °F apart (or the wrong way round) is now named in the log as the cause of what follows from it.
  - **What you'll notice:** if you saved such a band after setup's warning, the log has a warning at start-up naming the band (home, away, sleep or vacation) and what to expect: the heat and AC may take turns, and with the sleep band, overnight natural ventilation may aim above your sleep cool setting. On a night it does, the log says so once and names the narrow sleep band.
  - **Unchanged:** what the house does. These outcomes are the expected result of the setting, so nothing corrects them.
- Fix #1513 (test tooling): the nightly no longer reports a false whole-house-fan safety failure after a simulated restart with automation switched off. Nothing changes in the house.

## [0.9.25] — 2026-11-10

### Internal
- Fix #1508: the nightly generated-days run no longer keeps every simulated day in memory. A test stub recorded each call with its arguments, and that kept each day's simulated home alive until the job ended (about 550 MB per seed). Memory now stays flat across seeds and the results are identical. Home behavior is unchanged: this touches only the test harness.

## [0.9.24] — 2026-11-09

### Fixed
- **Window and whole-house-fan rates (Issue #1505).** The Analysis tab said open windows and windows plus the whole-house fan moved the house toward the outdoor temperature equally fast ("3.1× faster" for both). Measured on Zone 1's chart log, the fan closes the gap about 4× faster than windows alone, and windows alone barely beat a closed-up house. On a v4 zone, v4's own window and fan rates (fitted together with the envelope, thermal mass, sun and equipment) now feed the operation timeline, the Analysis line, Debug and the AI Investigator, through the same control feed as its envelope rate. On a v4 zone the timeline now simulates window plans with v4's own model (windows and fan as inputs, the house's thermal mass carried), so its window times agree with the engine's v4 nat-vent close; elsewhere it uses the fan rate for window hours where the nat-vent gate would run the fan. Window periods in a fan home are validated on the fan rate. v3's learner, the fallback, now reads the physical fan state (a session paused between fan cycles is neither windows-only nor fan), waits 120 min after the fan stops and 30 min after the windows close, learns only through the chart_log fit (the live samples are no longer fitted separately), reads old chart_log rows' text `fan` values correctly, applies the same row rule to the solar-phase fit, and re-learns both rates once from 90 days of chart_log, seeded with the median of the clean fits. Decisions on a v4 zone are unchanged.

## [0.9.23] — 2026-11-09

- Fix #1500: on a whole-house fan with no state feedback, the thermostat's own blower is no longer mistaken for the whole-house fan.
  - **What you'll notice:** when the AC or heat finishes a cycle with the thermostat blower set to "on", Climate Advisor no longer sends a turn-off to the whole-house fan (which it had already turned off), no longer writes "fan running without CA warrant" in the Activity Report, and no longer holds off natural ventilation afterwards.
  - **Why:** with no reading of the whole-house fan, the fan check used the thermostat's blower as a stand-in. Under the whole-house fan setup the blower is your equipment, not Climate Advisor's fan (#1197). The check now uses Climate Advisor's own record of the fan: a run it started, or your recorded fan run. A ventilation run of Climate Advisor's own is no longer stopped and restarted by a Home Assistant restart.
  - **Unchanged:** fans that report their state, and the `hvac_fan` (thermostat blower) setup.
- Fix #1499: with automation switched off, the fan check no longer leaves the whole-house fan "running" on paper.
  - **What you'll notice:** no more false "the whole-house fan is running while every door and window is closed" alert for a fan that is off, the fan card reads "inactive", and no "ventilation ended" row for ventilation that never ran. Switching automation back on no longer logs "sealed house — stopping whole-house fan" for a fan that was already off.
  - **Why:** to stop a fan, the check briefly marked it as Climate Advisor's own. With automation off the stop isn't sent, and that mark stayed. Observe-only now sends nothing and records nothing for a fan Climate Advisor doesn't own. After automation is switched back on, the usual safety check still stops a fan left running in a closed-up house.
- Fix #1501: with automation switched off, a whole-house fan you start is no longer recorded as Climate Advisor's natural-ventilation session.
  - **What you'll notice:** no "Fan activated: adopting as CA-owned" row and no natural-ventilation session on Status for a fan Climate Advisor isn't managing. Once automation is back on, the next fan check takes the fan over as before when ventilating is worthwhile.

## [0.9.22] — 2026-11-09

- Fix #1497: the full Prediction accuracy view is now right on the new dashboard's Analysis tab.
  - **What you'll notice:** the Analysis tab's Prediction accuracy card shows the chart, the score tiles and "How each model has scored", with the same Sensor, Predicted and range buttons as the stand-alone page. Drag or pinch to zoom works there too. It follows the zone you pick at the top of the dashboard. "Open on its own page" still opens the full-width page in the same view.
  - **Why it works on a phone now:** the view is drawn straight into the dashboard, not in a frame inside it, so it uses the same Home Assistant login as the rest of the dashboard (the #1491 problem stays fixed).
  - **What the house does is unchanged:** this is display only.

## [0.9.21] — 2026-11-09

- Fix #1492: the Prediction accuracy page's "How each model has scored" table now follows the last 30 days of live predictions. It used to change only when a new version was deployed.
  - **What you'll notice:** the table is headed "Last 30 days, live" with the dates it covers, and its numbers are worked out again each time the page loads, from the predictions Climate Advisor records every 30 minutes. A week where v4 did better or worse shows up straight away, and misses older than 30 days drop out.
  - **Rows:** the reading Climate Advisor uses, for heating days and summer days, 1, 4, 12 and 24 hours ahead. Each row shows v4's, v3's and the "no change" guess's average miss, v4's bias, how many points it was scored on, and whether v4 beat v3 and "no change". The rule is the same as before: v4 has to beat both, stay within ±0.5 °F on average, have 72 points, and have answered at least 80% of them.
  - **Not enough data yet:** a row with fewer than 72 points says so instead of showing a verdict.
  - **v3 at more look-aheads:** v3 used to be recorded only 4 hours ahead. It is now also recorded 1, 12 and 24 hours ahead (its forecast reaches about 47 hours), in a new file per zone, `climate_advisor_v3_archive_<zone>.json`, deleted with the zone. Until there is some of it, those v3 cells read "collecting". v3 is recorded only while it is the main or the comparison engine; otherwise the cells read "v3 off".
  - **Seasons:** a day counts as heating or summer by what the heating, the AC and the whole-house fan actually did that day. The backtest tool now uses the same rule from the integration, so the two can't drift apart.
  - **Still information only:** nothing in the table switches an engine or changes what the house does. The backtest still runs at deploy, but only to fill the chart's history from before live v4 was recorded. Its own scores no longer feed the table.
## [0.9.20] — 2026-11-09

- Fix #1490: "Promises missed" now counts the last 30 days, not every miss since install.
  - **What you'll notice:** the Analysis tile reads "last 30 days" (or "none in the last 30 days"), and the Household promises list and the Status banner say the same. A miss counts for 30 days after the day it happened, then drops off, so the number tells you how the house has been doing lately. The Status banner used to say "missed in 24 h" over the lifetime count; it now says "in the last 30 days".
  - **Excused time** (the thermostat's own deadband) follows the same 30-day rule.
  - **After updating:** the old lifetime totals are cleared and counting starts fresh. Diagnostics show the 30-day counts.
- Fix #1491: on a phone, the new dashboard's Prediction accuracy no longer shows a 401 with no data.
  - **What you'll notice:** the Analysis tab's Prediction accuracy card now shows a short summary: each engine's average miss 4 hours ahead over the last 24 hours. "Open on its own page" opens the full page in the same view, not a new tab, and so does Debug's "Open the full accuracy view". "Back to dashboard" brings you back to the tab you came from.
  - **Why it broke:** the card showed the full accuracy page inside the dashboard, which is itself inside Home Assistant's frame. One frame deeper, the page couldn't find your Home Assistant login. Desktop browsers have a saved copy to fall back on; the iOS app doesn't, so it sent no login. A new tab has no Home Assistant around it at all.
  - **What the house does is unchanged:** this is display only.

## [0.9.19] — 2026-11-08

- Fix #1483 (part 2): the plan now looks ahead as far as your forecast goes, up to a week.
  - **What you'll notice:** under Next 24 hours the list is the same for the next 24 hours. After it come the later days, one folded row each ("Thu, Nov 12 · 4 steps · 2 for you"). Tap a day to see its steps. A day you opened stays open while the page refreshes. The chart's faded activity strips (window periods, heat and AC runs) now run out to the 7-day view too.
  - **Each later day is planned on its own forecast:** its window period, its wake and bedtime bands and its predicted heat or AC runs. They are worked out the same way as today's and tomorrow's.
  - **What the plan promises:** only the first 48 hours. Those steps stay as first said, unless something material changes. Later days are an outlook: they're rebuilt from the newest forecast every cycle, so they're never stale. A change in day 5's forecast never rewrites today's plan.
  - **What the house does is unchanged:** nothing that controls the house reads the plan.

## [0.9.18] — 2026-11-08

- Fix #1483: v4's prediction line now runs as far ahead as your forecast goes, up to a week, instead of stopping at 24 hours.
  - **What you'll notice:** on the Status chart the main prediction (v4) now runs for about 6 days, like the forecast, where it used to stop after one day. Choose **7d** under Ahead to see all of it.
  - **Where the data comes from:** your weather service gives real hourly forecasts for about 48 hours (met.no). After that there is only a high and a low for each day. v4 follows the real hourly forecast first, then the same hourly curve the chart already builds from the daily highs and lows. It stops at the last forecast day. If your service gives more, v4 uses more, up to a week.
  - **The far end looks rougher on purpose:** past the last real hourly forecast hour the line is drawn fainter (dashed if it was solid), and the hover readout tags those values "rough". Daily highs and lows say less than an hourly forecast.
  - **Every forecast day gets its window plan:** each day after tomorrow is checked for a window period the same way tomorrow is, from its own forecast high and low. A warm Thursday shows the house cooling during Thursday's window period, not a week of closed windows. A day the forecast doesn't cover stays windows-closed.
  - **What the house does is unchanged:** everything Climate Advisor decides still reads a 24-hour prediction made from the real hourly forecast only. The first 24 hours of the long line are made from exactly the same inputs, so the two agree there.
  - **How good is it that far out?** v4 now also records what it said 2, 3 and 5 days ahead, and the Prediction accuracy page and the chart's past-line buttons offer those look-aheads. They fill from the live record only: the 2-day line has data 2 days after this update, the 5-day line after 5 days.
  - **Plan list:** with v4 as the main engine, day two of the Next 48 hours list now has v4's temperature path behind it (it used to end at 24 hours). A plan list that runs as far as the forecast is the next step.
  - **Storage:** v4's prediction record grows to about 1.1 MB per room line after 400 days (was about 0.75 MB). The weather forecast record is unchanged.

Developer tooling (nothing changes in the home):

- Fix #1480: `python scripts/test.py ha` can now run all of CI's real-HA slices at once with `CA_HA_SHARDS=N` (one pytest process per slice, each with `CA_HA_WORKERS` workers, output prefixed `[K/N]`, each slice's time at the end, a failure if any slice fails). The slices are the same as CI's `ha-real (K/4)` jobs. The recommended local run is `CA_HA_SHARDS=4 CA_HA_WORKERS=2`: CI's four slices in about 90 s on the 24-core dev machine, against 103-155 s for one `CA_HA_WORKERS=auto` process. Setting both `CA_HA_SHARDS` and `CA_HA_SHARD` (or `CA_UNIT_SHARDS` and `CA_UNIT_SHARD`) is now refused instead of one being silently ignored.
- Fix #1481: the repository no longer tracks a `node_modules` link that pointed into one developer's worktree, and `.gitignore` now ignores `node_modules` when it is a link. A checkout that had its own `node_modules` link can merge `main` again. A checkout that only had the tracked link loses it when it updates: re-create it (`ln -s <your node_modules> node_modules`) or run `npm install`.

## [0.9.17] — 2026-11-08

- Fix #1477: the heat and cool "swing" Climate Advisor learns (how far past the setpoint your thermostat lets the room drift before it starts the heat or AC) now comes from your finest temperature readings and is rounded up to the next half degree.
  - **What you'll notice:** on a thermostat that starts the heat about 1.44 °F below its setpoint, the Thermal model card and the Analysis tab now say "1.5 °F (measured 1.44 °F) below setpoint" instead of 1.0 °F. On a Celsius install the same swing reads "0.83 °C (measured 0.80 °C)".
  - **Two values, each where it fits (owner decision):** the bedroom loop at night acts on your comfort, so it uses the measured swing (1.44 °F). Comfort alerts and the thermostat model use the rounded-up swing (1.5 °F), so fewer false comfort alerts.
  - **Why it was stuck at 1.0 °F:** the learned value was the middle of the last 15 heat starts. Five older starts had been read on the thermostat's whole-degree display (1.0 °F each). Only two had been read on its finer sensor (1.44 °F each). Now, when finer readings are among the recent starts, they decide; whole-degree starts count again once no finer one is left among them.
  - **Rounding:** the value is always rounded up to the next half degree °F (1.44 → 1.5, 1.0 stays 1.0, 1.01 → 1.5). A swing that is too small makes Climate Advisor expect the heat or AC sooner than your thermostat really starts it. The 1.5 °F default before anything is learned is unchanged.
  - **Takes effect at once:** the stored value is recomputed from the recent starts when Climate Advisor loads, without waiting for the next heating or cooling run.
  - **What changes at home, thermostat in heat (the swing was 1.0 °F before):**
    - **Bedroom at night (measured swing, 1.44 °F):** Climate Advisor raises the hallway setpoint for the bedroom once the bedroom is more than 1.44 °F below its target (was 1.0 °F), and lowers it again once the bedroom is more than 1.44 °F past the target.
    - **Comfort alerts:** a room up to 1.5 °F under the bottom of your comfort range is now treated as the thermostat's own drift, not a comfort problem.
    - **Window suggestions:** outdoor air that would cool the house is no longer suggested while the house is within 1.5 °F of the bottom of the range.
  - **Cooling:** the cool swing works the same way. It is still at its 1.5 °F default on a home that has not cooled since swing learning began. It learns at the first real cooling runs, including on thermostats that use a heat/cool range.
  - **Plan list:** when a direction has not been learned yet, the Next 24 hours plan now uses the same 1.5 °F default as everything else (it used 1.0 °F).
  - **Tools:** `tools/thermal_replay.py --chart-log` reads each past run at the precision it was recorded with, so it learns the same value as the integration. `tools/learning_db.py --swing` and the AI context show the median before rounding next to the stored value.

## [0.9.16] — 2026-11-08

- Fix #1474: the night setback is now recorded. Since v0.3.48 the bedtime routine wrote whether it applied a setback (and how deep) or skipped it (and why) into a copy of the daily record that was never connected to the one Climate Advisor saves, so every night was blank and the Analysis tab always read "none". Bookkeeping only: the setback itself ran as before. Nights before this release show "not recorded".
- Fix #1475: the Analysis tab now says what each number covers.
  - **Headline tiles:** "Prediction error, 4 h" is the main engine's own miss over the last 24 hours (v4: 0.5° on 2026-11-08). Before, it showed v3's logged forecast (1.3°), and v3 is only the comparison engine. The look-ahead bars below say they are v3's log. Comfort score, window advice, runtime and manual changes say "last 14 days" (they never covered all recorded days). "Promises missed" is an all-time total with the date of the last miss, not "last 24 h".
  - **Today's windows:** "Windows advised" says whether windows are recommended now, for example "earlier today, not now (the live outdoor check says no)". It names the plan's own periods, or marks the times as fixed for the day type. "Windows actually open" says whether the opening counted as following the advice.
  - **Other rows:** "Recommended HVAC mode" (heating can still run on an "off" day). Runtime shows heating and cooling minutes, or says the split wasn't recorded for a day that began on an older version. Today's high/low and average indoor show the values so far. Pre-conditioning and night setback say "not recorded" instead of a blank, and estimated cost says when it needs an energy rate in Settings.
- Fix #1476: the Analysis tab's "Open windows move it toward outdoors N× faster" figures no longer creep up after restarts.
  - **Before:** Climate Advisor saved the same night's closed-house measurement over and over, every time the heat started or a window opened, and again at each restart. One night could count 20+ times, dragging the learned closed-house rate onto it and inflating its confidence.
  - **Now:** each night is saved once. The repeats already stored are removed on the next start, and the closed-house rate is recalculated without them. On a test home this moved the figures from 9.1× and 9.9× to 2.7× and 2.9×.

## [0.9.15] — 2026-11-08

- Fix #1471: when Climate Advisor drops a thermostat change you made before it was confirmed, the Activity Log now says so ("Override cleared"), the same as for a confirmed change. This happens when you press the whole-house fan in the same minute, cancel from the dashboard, or leave home. Before, the change just disappeared from the log, so it was hard to tell why Climate Advisor went back to its own plan.
- Fix #1472 (test only): the nightly "settling flip" check no longer blames Climate Advisor when you switched the thermostat between heat and cool yourself. Climate Advisor keeping your chosen mode and applying your comfort edge after your grace ends is correct.
- Fix #1468: the Debug tab now says where each value comes from and what each threshold is.
  - **Prediction engines:** new "Decisions" rows show the rates the house runs on and which engine each comes from (with v4 primary: v4's heat-loss, heating and cooling rates; v3's learned sun and venting rates). v3's own rows are now labelled "v3". "Grade reason" and "By mode" say why v4 has its grade (for example 45 usable heating starts but 0 of the 5 cooling starts it needs). "Typical miss" is now "Training-fit miss", and the hints point to the Backtest for live accuracy.
  - **Today's classification:** "windows recommended" says why (for example "today's high 65°F is below 68°F"). The window times are marked as fixed for the day type when windows are not recommended. The low rows name the threshold that applies today, and today's high is shown. The morning and evening opportunities say they are checked on hot days only, and the trend shows the setback thresholds.
  - **Other rows:** skipped-observation counts at the list limit read "100 or more". Door and window sensors use their Home Assistant names. The grace duration reads in hours. The fan remote speed says when the fan is off.
  - Display only: no heating, cooling or window decision changes.
- Fix #1469: the Debug tab now shows v4's grade for heating and cooling separately, for example "v4: usable · heating ok · cooling low". Before, it showed one "low confidence", even while heating forecasts were good, because the top grade needs usable thermostat starts in every mode the home has used (Zone 1 had 0 of the 5 cooling starts it needs). Each mode is graded on its own usable starts and on how well v4 predicts the hours that mode runs. Display only: decisions read the same overall grade as before.

## [0.9.14] — 2026-11-08

- Fix #1463: the Status chart's humidity axes now always run 0-100%, on both the temperature and outdoor charts. Before, the axis fitted itself to the humidity in view, so a small change (for example the bedroom going from 57% to 60% in an hour) was stretched across the whole chart height and looked like a line shooting straight up.

## [0.9.13] — 2026-11-08

- Fix #1459: chart key switches no longer grey out just because nothing is in view. You can turn on Feels-like (or any line, overlay, strip or v4 look-ahead) at any time; it stays on, is remembered, and draws as soon as there is something to show, with a note saying why it is empty until then. Before, such a switch was locked and shown as off whenever the current view had nothing to draw, so a line that only appears on hot or cold days could only be turned on when the weather happened to line up. A switch is now locked only when your home isn't set up for it (v4 switched off, no outdoor sensor, no fan, no door/window sensors, no occupancy switches, no humidity source), and then it says where in Settings to set it up; a line your home can never have gets no switch at all. Activity strip rows still come and go with their data, as before; their switches can be turned on or off at any time.

## [0.9.12] — 2026-11-08

- Fix #1454: an "Ambiguous zone selection" card no longer appears in Repairs after a Home Assistant restart when nothing is misconfigured. Climate Advisor's own dashboards raised it: a dashboard left open across a restart retried its status request with no zone while Climate Advisor was still starting, and a browser with no saved zone (first visit, cleared storage) asked for the zone list with an unscoped status request. Now the classic dashboard, the new dashboard and the Prediction accuracy page (on its own and on the Analysis tab) read the zone list from a new read-only `GET /api/climate_advisor/zones`, which names no zone by design and never raises the card, and every other request names a zone, a single-zone install included. A failed status request is retried for the same zone after 2 s, 5 s and 10 s, then the page says "Climate Advisor is starting" and keeps trying every minute; the rest of the page reloads once it answers. A saved zone that no longer exists is replaced by the first zone at once. The card is still raised for every other request that names no zone (Issue #1418 rule unchanged). Chart choices saved on a single-zone install before this release are kept.

## [0.9.11] — 2026-11-08

- Fix #1414: the Status charts now show humidity and how warm or cold it feels.
  - **Lines:** the temperature chart can draw the humidity of the room Climate Advisor is reading (the thermostat's room by day, the bedroom in your sleep window) and its feels-like. The outdoor chart can draw outdoor humidity and feels-like, continuing into the forecast when the weather service provides humidity and wind.
  - **Feels-like rule:** it is the National Weather Service heat index on warm, humid readings (80°F and up) and, outdoors, the NWS wind chill on cold, windy readings (50°F and below, wind above 3 mph). Otherwise the line has a gap rather than a guess.
  - **Where to find them:** humidity reads in % on a right-hand axis. Each line is switched on in the chart key and shows in the hover readout and the table.
  - **Humidity sources:** found automatically, from a humidity sensor on the same device as the temperature sensor in use, the thermostat's own reading, or for outdoors the weather service. Settings → Temperature sources has optional "Indoor humidity", "Bedroom humidity" and "Outdoor humidity" choices to pick a sensor yourself.
  - **No effect on control:** chart only; no heating, cooling or window decision changes.
- Fix #1455: when a humidity line changes source (for example the chosen sensor goes unavailable, or the outdoor line falls back to the weather service), the log and the Activity log say so once, naming both sources and why.

## [0.9.10] — 2026-11-07

- Includes `main` through #1452 (developer tooling only: the unit tier runs as four parallel CI jobs, #1450; local slice docs, #1452). No change at home.
- Refactor #1443: the decisions Climate Advisor makes for the house (whether a window-open fan session may start, the nat-vent soft start, the time-of-use Away bank, the remote-sensor swing, the "HVAC cooled within 2 h" fan restriction) now get the forecast's next-2-hour peak, today's outdoor peak and the Away TOU window from the coordinator, which owns them and passes them in at each decision. Before, the coordinator copied each one into the automation engine by hand, so a copy that one path forgot to refresh would run the house on stale inputs. Now the coordinator computes one frozen snapshot when it asks the engine to decide (`engine_inputs.EngineFacts`, `engine_inputs.decide`), and the engine keeps nothing: a snapshot is never reused for a later decision. Only an engine timer or a read-only reader, which has no coordinator call to pass facts in, has one built at that moment, and the learned thermal model stays behind its accessor. The forecast-peak veto still gets a single number, never the forecast list. The coordinator now changes engine-owned state only through engine methods, and a static test fails on any other write. Nothing changes in how the house is run: all goldens give the same result on Tier A and on real Home Assistant.
- Fix #1440 (test tier only): the real-HA test adapter (and the Tier A harness) now put a scenario's hourly forecast and thermal model into the coordinator, where production reads them, instead of into the engine's copy. Before, the coordinator's first weather refresh replaced the scenario forecast with an empty list, so on real HA the plan was built without it. The #1436 strips golden now gets the 7:00 PM close on real HA too (its real-HA ledger row shrinks to the two remaining timing-only differences: tomorrow's close 5 minutes earlier and the 19:00 hour bucket); no other golden changes, since every other golden with a forecast also carries a `v4_model`, the one case the adapter already handled.

## [0.9.9] — 2026-11-07

- Fix #1432: pre-heat, pre-cool and night setback timing now use a v4 forecast for each room (the thermostat by day, the bedroom at night) as soon as both rooms have about 3 days of their own readings, and only if that forecast is at least as accurate on your home's own history as the single stitched forecast used until now. Sleep hours are never forecast from the hallway. Each switch, and each time v4 stays on the stitched forecast, is logged with the reason; a change of model is shown in Activity ("v4 now forecasts each room separately … scored 0.45°F vs 0.60°F") and the Debug tab has a "Forecast model" row. Decisions still use the reading for the time of day, as before.
- Fix #1446: the Status chart's no-plan v4 line, the past-prediction archive and the backtest scoring no longer fill sleep hours from the thermostat's room when the bedroom has no line yet.
- Tests (#1441): the hot-plateau pre-cool golden now checks that the thermostat is really sent the pre-cool setpoint, once (re-signed).
- Fix #1436: the activity strips under the Status chart now say what the plan says. When the plan said "close the windows by 7:14 PM", the faded strips (right of now) still showed Fan, Nat-vent and Windows plan all night, because they came from an older hour-by-hour predictor that ignored the 68 °F floor, the close time and the night strategy. Every faded strip is now drawn from the plan itself (the window periods, the fan sessions inside them, the predicted heating and cooling runs, the away setback and the override CA resumes from), on both dashboards; a predicted heating or cooling run shows only the minutes the plan expects it to run (about 20 min, not a 3-hour bar), as separate slivers where the plan expects each on-period, each wide enough to see, and hovering a sliver says its own minutes and the run's total; a line under the strips reads "Solid: what happened · Faded: what the plan expects", and hovering a faded strip names the plan step. The past (solid) strips now start and end when the change was recorded, instead of up to 15 minutes early, and never run past now; the past Windows plan strip shows what the plan said at the time (a new `windows_planned` chart log field), not the classifier's all-day "windows recommended" flag (rows logged before this release still use that flag). The chart's forward Target line no longer draws a natural-ventilation target after the plan's close time.
- Fix #1439: when a later plan closes the windows earlier, the plan list's "CA stops the whole-house fan" step now moves with the close, instead of staying at the old time ten minutes after the windows were closed.

## [0.9.8] — 2026-11-07

- Fix #1430: the Status chart key now groups the Predicted lines by the roles you chose in Settings: the main engine first ("Main · v4"), then the comparison ("Comparison · v3"), with plainer row names ("Forecast with plan", "Forecast if Climate Advisor did nothing", "Past predictions only"). Before, v3 always came first on a row called "Today", so it looked like the main prediction. A sensor v4 has only past predictions for now shows one chip instead of a greyed no-plan chip. The hover readout, the folded summary and the table view follow the same order. The lines on the chart and your saved choices are unchanged.
- Fix #1422: the Status chart now shows v4 lines for the thermostat and the bedroom sensor within about 3 days of their readings being logged, instead of about two weeks. These lines are display only: every heating, cooling and window decision still uses the Climate Advisor reading. (The same rule for the sensor the decisions use is #1432.)
- Fix #1437: no change at home. Removed a restart-recovery path for in-flight thermal observations that no longer did anything, and documented the rule: a run in progress at a restart is learned from only after the restart, because Climate Advisor cannot see what the equipment did while Home Assistant was down.
- Tests (#1420, #1435): a scenario's bedtime, wake-up or pre-cool event in the minute the coordinator's own timer fires now lets that timer make the write, as production does, instead of writing twice. Occupancy changes with an override in Tier A go through the coordinator's occupancy entry (the #1409 path). The warming-trend pre-cool golden now carries the forecast the real 02:30 re-check reads, and a new control proves that a forecast revised overnight cancels the pre-cool; both are re-signed with the tightened #1417 golden.
- Fix #1433: stepping out for a few minutes (or a phone dropping off the network) no longer sets the heat or the AC back. Climate Advisor waits 15 minutes before the away setback, but a 30-minute cycle that landed inside those 15 minutes sent the setback at once (on a cold day, for example, heat 60 °F five minutes after you left), and a pre-heat or pre-cool for a time-of-use period was cut to the Away target the same way. Now nothing sends the setback before the 15 minutes are up; if you come back sooner the thermostat was never changed. After you come home, every cycle keeps your home settings. The Away band drawn while you were home at 12:23 and 14:15 on 2026-11-07 was the #1425 chart issue, already fixed in 0.9.7; nothing was sent to the thermostat then.
- Fix #1431 (Prediction accuracy page, standalone and on the dashboards' Analysis tab): the page now explains itself and draws real lines. The key names the engines by the role you chose under Settings, Prediction engine ("v4 (main engine)", "v3 (comparison)", or "(not running now)") instead of "v4 (new)" and "v3 (today's line)"; the Analysis tab no longer says "Preview: v4 runs in shadow and changes nothing Climate Advisor does", and the classic link no longer says "(preview)". Each line is drawn from its own predictions joined together (before, the v4 line showed as loose dots whenever its points fell on every other half hour, because the other lines' slots sat between them) and breaks only at a real gap or at bedtime and wake-up, when the reading Climate Advisor uses switches between the hallway and the bedroom (marked on the chart); the "no change" guess is drawn too. A line under the chart says what the points are, and a sensor v4 has not learned says so ("v4 hasn't learned this sensor yet (see #1422)"); its button reads "no v4 data yet", and a sensor with nothing recorded at all is greyed out with the reason on hover instead of opening an empty chart. The accuracy endpoint adds `ca_swaps` and per-sensor `has_v4`/`has_readings` (additive).
- Fix #1423: v4's past lines on the Prediction accuracy page and the Status chart are now continuous, with a point every 30 minutes at every look-ahead (1, 4, 12 and 24 h) once that look-ahead has passed, and they no longer thin out between deploys. Before, a restart (every deploy) threw away up to an hour of what v4 had said, because the record was saved only hourly and a restart never ran the final save. A cycle that was skipped, lost or moved also left a hole for good. The record is now saved when Home Assistant stops. A missing slot is filled from the neighbouring prediction made closest to that look-ahead (within 30 minutes, or 1/8 of the look-ahead for 12 h and 24 h). A longer outage still shows as a gap. The record for 400 days stays about 0.74 MB per sensor line.
- Fix #1434: a heating, cooling or fan-only run in progress when Home Assistant restarts keeps the minutes it had already run in today's runtime. Before, those minutes were lost on every restart (an update, a deploy, a manual restart), so the day's runtime, the heat/cool split and the daily cost estimate came out low. A zone reload after the restart does not count them twice.
- Fix #1438: a Home Assistant restart now saves everything a zone reload saves. Before, it dropped the Status chart's event entries (day-type changes, Away/Home changes, manual overrides) made since the chart's last 30-minute save. A zone reload no longer drops them either. Every other saved file was checked: they are already written as they change, or the integration only reads them.

## [0.9.7] — 2026-11-07

- Fix #1418: with several zones, a request that named its zone with `?zone=` was answered with the first zone's data on 18 of the 21 dashboard endpoints (only `entry_id` was read), and raised an "Ambiguous zone selection" card that didn't say what caused it. Every endpoint now takes `zone` (or `entry_id`). Both dashboards no longer drop their zone after a zone reloads (for example after saving its options); before, they kept polling without one and showed the first zone. The diagnostic tools (`thermal_health.py`, `learning_db.py`, `simulation_loop.py`, `build_historical_scenario.py`) take `--entry-id` and stop with the zone list instead of reporting the first zone. The Repairs card now names the request and says to add `?zone=<entry_id>`. It is raised on every request that names no zone, on every endpoint and from every caller (dashboards, tools, scripts, agents), and comes back if dismissed. Only the log line stays throttled.
- Fix #1425: a short Away now appears on the Status chart as one flat Away block, from when you left to when you came home. Before, the target band jumped to the away setback (for example 63–79 °F) and straight back as tall spikes, once even while you were home, and the purple Away bar could be off by up to 15 minutes. What the thermostat is told is unchanged. Each past reading's band is drawn flat until the next one, a chart reading is recorded when you leave, when the away setback is applied or skipped, and when you come home, and the band shows the home band during the 15 minutes before the setback is applied. Coming home with a window open no longer shows the away setback as still held when that setback was never sent (the open window had skipped it).

## [0.9.6] — 2026-11-07

- Fix #1415: with two or more zones, running an AI investigation in one zone no longer erases another zone's reports from History, and each zone's History shows only its own reports. The history is now one file per zone (`climate_advisor_investigation_reports_<entry_id>.json`, deleted with the zone); on the first start the old shared file is copied to every zone (its reports carry no zone tag) and removed.
- Fix #1417: the same fix for the overnight pre-cool. On a thermostat that does not report `hvac_action`, a hot morning after a pre-cool written while cool was already armed no longer gets the furnace armed at wake-up (heat at the comfort minimum, just under the house temperature); cool stays armed and the AC idles. The ceiling guard's cool written in the mode already armed now counts the same way.
- Fix #1416: on a thermostat that does not report whether it is heating or cooling right now (`hvac_action`), a home pre-cooled for a time-of-use high-cost period no longer gets heat 68 °F when the period starts (the furnace armed on a hot afternoon); it keeps cool 76 °F and the AC idles, as on a thermostat that reports it. The mirror: a pre-heated home keeps heat 68 °F instead of arming the AC at 76 °F in winter. Every accepted pre-cool/pre-heat write (Home/Guest and Away/Vacation) now counts as that side having run for the comfort-edge settling guard, even when the thermostat was already in that mode.
- Docs #1401: the Home Assistant Boundary Rule (`claude.md`, `CONTRIBUTING.md`, `docs/HA-BOUNDARY-EXCEPTIONS.md`) now names everything the integration has always done: control of the configured whole-house fan (`turn_on`/`turn_off` on its `fan` or `switch` entity), `climate.set_fan_mode`, `notify.send_email`, the read-only weather forecast call, and the per-zone data files, with `const.py` `ENTRY_SCOPED_FILES` as the single list. No code or behavior change.
- Fix #1410: an empty house pre-cooling or pre-heating for a time-of-use high-cost period is now told a value a person could set, on the thermostat's own step (for example cool 77 °F, then 83 °F when the period starts), and that value stays the same for the whole window. Before, it was told numbers like 77.3875 °F and 82.6125 °F that the thermostat rounded its own way, and the value changed a little every cycle as the indoor reading moved. Home/Guest pre-cool and pre-heat are unchanged.
- Fix #1406: scrolling the chart back over a past time-of-use bank now draws what the thermostat held (for example cool to 77 °F within the 60–80 °F Away band), the same band the live chart draws, instead of the band schedule's shape (77–80 °F). Each chart log row also records the band the chart drew when it differs (`hold_lower`/`hold_upper`, written only on bank and widened-period rows, at most 42 bytes each); `lower`/`upper` and every replay tool are unchanged. Rows from before 0.9.6 keep the old shape.
- Fix #1411, #1412: Climate Advisor's own "comfort kept" check no longer reports "the house stayed 3.0°F outside your comfort range" for Away or Vacation hours while the house was inside its Away band. The check now knows Away from the occupancy mode Climate Advisor is acting on (before, only from a setback record, which is not written when Away is set before the day's first plan and which dropped out of the check's 3-hour memory while the Away hours it covered were still in it). Coming home is judged as before from the first minute. This check runs log-only at home; nothing changes in how the house is run.
- Fix #1407: while the house pre-cools or pre-heats for a time-of-use high-cost period, the Comfort Score counts a minute only when the house is outside both what the thermostat is told and your schedule range. A pre-cool pulling the house from 74°F toward 68°F is inside your 68–76°F range, so it is not counted (and cannot trigger the comfort suggestion); a house outside both still is. Before, those hours used the chart's band (an Away pre-heat to 63°F read 60–63°F, so 70°F counted as uncomfortable). Score only: nothing sent to the thermostat changes.
- Feat #1408 (dashboard): the readout under the temperature chart is never blank. With the pointer off the chart it shows what a hover at "Now" would: each indoor sensor, the predictions (the engine you chose and the comparison engine), the overlays, the target band, the thermostat setting and a plan step due now, labelled "Now · 10:42 AM" and refreshed whenever the chart's data refreshes. Hovering still reads any moment and leaving goes back to Now; a click (a tap on a phone) still pins a moment until you release it. When Now is outside the view (scrolled into history, or zoomed elsewhere) it shows the view's right edge, labelled for example "Thu 3:00 PM (end of view)". The readout keeps its tallest height, so the page does not jump as the pointer enters or leaves the chart; a small "Hover the chart for any time; click to pin" ("Tap the chart to pin a time" on a phone) replaces the old one-line hint.
- Fix #1421 (dashboard, the owner's review of the chart controls): every switch in the temperature chart's key now either draws something or says why it cannot. v4's lines ("with plan" / "no plan") are offered only for the sensors v4 has learned (today: the Climate Advisor reading, and the thermostat's finer sensor as "history only", its past predictions); the others are named on one line, for example "v4 is still learning: thermostat, bedroom sensor". A switch with nothing to draw in the part of the chart you are looking at (no data yet, or data only at other times) is greyed out and says why when you hover it, instead of doing nothing. Scrolled back past v4's oldest prediction the key now says "No past v4 predictions in this view; v4 has them from Aug 31 to Nov 7" instead of "v4 has no past predictions to show yet". Humidity and Feels-like are hidden on both dashboards until they are wired up (#1414); a saved choice for them is forgotten.

## [0.9.5] — 2026-11-07

- Includes fix 0.8.72 from `main` (#1397: a thermostat that reports Climate Advisor's setpoint a little off, for example 18.0 °C then 17.9 °C, is no longer read as you changing it).
- Fix #1400: v4 is now visible. v4 makes the decisions (pre-heat and pre-cool timing, the ceiling guard, the window-close time, setback depth), but nothing from it was drawn. The Status chart now draws v4's "Climate Advisor reading" line for the past and the next hours, broken at bedtime and wake-up so it never shows a hallway-to-bedroom jump that happened in neither room (the actual reading and v3's line break the same way). The Prediction accuracy page scores v3 and the "no change" guess even before v4 has scored anything, and its history tables fill in: a deploy now publishes each zone's backtest (`tools/deploy.py --no-backtest` skips it). The duplicate "Climate Advisor reading" in the sensor list is gone.
- Fix #1399 (dashboard): eleven fixes from the owner's review of 0.9.4.
  - **Temperature chart:** your line choices are remembered, and with no saved choice "CA reading" is the only sensor line shown. Choosing a different engine keeps your choices. The key folds at every width, starts folded, and says in one line what is drawn. The default view shows at least 24 hours ahead on every range (a remembered "12h" choice no longer shortens it). The "Made" row is now "Past v4 lines: predicted 1 h / 4 h / 12 h / 24 h earlier" and says in words when there is nothing to show. The hover readout sits below the chart, grows to fit every line (no scroll bar you can't use) and can be pinned with a click or a tap (Esc or another click releases it).
  - **Status cards:** the outdoor card no longer prints the gap between your sensor and the weather service like a reading ("sensor −6.2°F"); it says "The weather service says 54.0°F, 6.2° warmer than your outdoor sensor". The thermostat card's bare "68°F" and "active" are sentences ("Heating to 68°F · idle now", "Climate Advisor: following today's plan"), fan and remote lines too. The day type ("Warm") is the Today card's big value, and the big values line up across each row.
  - **Next 24 hours:** rows no longer repeat the time and "CA" that the columns already show ("Bedtime: switches to the sleep band, 66°F to 72°F, …").
  - **Debug tab:** no raw JSON. The prediction-engine section is plain rows (primary and comparison engine, what decisions use, last learned, typical miss, sensors, last prediction, archive), the plan is a short "Plan" group, and the "Other" group is gone. Download diagnostics still has all the raw data.
  - **Scoring page:** "Back to dashboard" is a button and returns to the dashboard you use (classic if you came from classic).
  - **Fixed on the way:** on °C installs the Debug tab's learning pipeline showed the indoor change unconverted; the remote-offset sentence no longer shows a signed "+4°F" gap.
- Fix #1409: leaving or coming home while the house is pre-cooling or pre-heating for a time-of-use high-cost period now tells the thermostat the new pre-cool/pre-heat target once. Before, it first got the new schedule band and the new target five minutes later (for example cool 80 then cool 77 when leaving), which could stop the AC or furnace and restart it minutes later. If something would hold the new target off (your own change, an open door or window, outside-air cooling), the schedule band is written as before.
- Fix #1405: when the time-of-use high-cost period starts, a home that was pre-cooled or pre-heated now goes back to its comfort band at that moment. Before, it kept cooling to the floor (or heating to the ceiling) for up to 30 minutes into the expensive period, until the next regular check. Away and Vacation already did this.
- Fix #1404: while the house pre-cools or pre-heats for a time-of-use high-cost period, every surface now says what the thermostat is actually told and what comes next. An empty house: "Pre-cooling to 77°F until the 4:15 PM high-cost period, then the Away band widened to 60–83°F until 9:00 PM"; at home: "…then back to the comfort band 68–76°F". Before, the chart showed the pre-cool target while Status, the briefing, For you, CA next, Next 24 hours and the reading cards described the schedule band (the hallway card even said "Climate Advisor wants 80°F" while it was cooling to 77°F). The Heat / Cool Threshold sensors and `ca_target_heat` / `ca_target_cool` follow it too. The same applies around the bank: during the widened Away/Vacation period the chart and the briefing now show the widened edge (83°F, not 80°F) and CA next names its 9:00 PM end, and after a home bank the briefing names what the thermostat was switched to (for example "Heat at 68°F" when a pre-cooled house sits at its floor, not "Cool at 76°F"). What the thermostat is told, and when, is unchanged.
- Fix #1403: the ceiling guard no longer re-sends "cool" every cycle when the thermostat reports Climate Advisor's own setpoint a fraction above the ceiling (for example a 23.3 °C write shown as 23.5 °C). Within 0.5 °F of CA's own write is CA's setpoint (the #1397 rule); an occupant's setpoint above the ceiling still gets the guard.
- Fix #1398: Settings (Prediction engine help), the Prediction accuracy page, the log and the 0.9.4 release notes no longer say decisions use v3. The engine you choose times them; while it is still learning they use their defaults, never the other engine.
- Known issue: the test harness's "comfort kept" check can count Away hours against the home comfort range (#1411, #1412). Two new scenarios carry it as a recorded exception until it is fixed; nothing changes in how the house is run.
- Docs: README brought up to 0.9.4 (prediction engines, the plan, the new dashboard as the default, upgrading), a new CONTRIBUTING.md, and every spec under `docs/` checked against the code.
- Tests: a signed golden scenario pins the Away/Vacation time-of-use bank single write (#1395).

## [0.9.4] — 2026-11-06

- Includes fix 0.8.71 from `main` (#1389, #1390: a restart no longer stops or strands the whole-house fan).
- Fix #1391: the v4 prediction now includes tomorrow's planned window period. After the evening forecast refresh (and after midnight) the 24 h line, and the decisions that read it (the nat-vent plan, the ceiling-guard horizon), show tomorrow morning's free cooling instead of a house with the windows closed; when tomorrow's plan is not known the hours stay closed. The v3 engine follows the same rule (its window hours no longer repeat today's clock times on tomorrow).
- Fix #1393: while pre-cooling or pre-heating for a time-of-use peak, the thermostat is told the banking setpoint once per check instead of the comfort setpoint and then the banking setpoint. Fix #1395 (same area): an Away or Vacation house gets the same single write (no setback value first), a comfort setpoint left on by a briefing, fan-stop or restart pass mid-bank is corrected within five minutes, and the banking setpoint is no longer re-sent every five minutes for the whole bank (also for thermostats that only report a heat/cool range). An Away or Vacation bank now also waits for an open door/window pause, ventilation or the whole-house fan, like the at-home bank.
- Feat #1230 (R6a: the new dashboard opens by default). The new dashboard opens by default; 'Back to classic' is one click away and remembered in this browser, and the classic dashboard stays fully working (its header now offers 'Try the new dashboard' on every tab). Links to `#analysis` or `#settings/...` still land, and `?classic=1` or a bookmark of the classic page still opens classic.

- Feat #1230 (R6b: the prediction engine you choose now runs the house). Climate Advisor now times pre-heat, its ceiling guard and setbacks with the primary prediction engine, v4 by default; switch in Settings (Learning & prediction → Prediction engine). Before, v3 decided all of this whatever the chart showed.
  - **What changes:** the ceiling guard (switches the AC on ahead of a warm afternoon) reads the primary engine's own forecast of the house with no AC running; the time-of-use bank's lead time, the nat-vent start check and the adaptive setback depth use that engine's heating and cooling rates; the window plan's close time (and the Next Automation card's start time) follow its forecast. The comparison engine, if you set one, only draws a line: it never acts.
  - **While the engine is still learning** your house (first days after switching, or no usable fit), everything behaves exactly like a fresh install: the default lead times and setbacks, no early AC switch-on. It never borrows the other engine. The log says so once ("has no usable fit yet") and once more when it takes over ("Decisions now use prediction engine v4"); the chart note and Settings say "Climate Advisor is using its default plan ... until v4 has learned your home". Switching back to v3 takes effect at the next 30-minute cycle.
  - **What you may notice on a warm day (v4):** the ceiling guard can start the AC earlier than v3 would have, because v4's forecast of the house includes the sun and the real leak rate; on the recorded Zone 1 days compared, comfort minutes and AC minutes were the same as with v3. When the thermostat is already cooling at the ceiling the guard sends nothing new (see the ceiling guard fix below).
  - **Fixed on the way (ceiling guard):** with v4 as the engine the ceiling guard no longer re-sends the same "cool" switch every two hours on a warm day, and at night it no longer writes your 74 F daytime ceiling under the 72 F sleep setting every half hour (the bedroom was held at 74 F instead of 72 F). The guard now does nothing when your thermostat is already cooling at or below its ceiling, whatever set it; it still steps in when the thermostat is off, heating, or cooling above the ceiling. On the recorded Zone 1 days 2026-05-21 and 2026-06-04 v4 now sends 51 and 49 thermostat commands in the real Home Assistant replay, the same as v3 (it sent 59 and 65 against v3's 55 and 51), with identical comfort and AC minutes. Also: a hiccup in the primary engine's prediction can no longer hand the guard v3's forecast; and v3's forecast is only computed while v3 is your engine or comparison line.
  - **Window plan and bank time agree everywhere (R6 cards):** with v4 as the primary the "Next 24 hours" list used v3's learned rates to place the window close, so one plan could say "open the windows until about 4:46 PM" next to "11:00 AM: close the windows" and a briefing line of "Close by 11:00 AM". The list now uses the same engine as the decisions, and a window step that was already shown keeps its time but names the period's current close. The Next Automation card also no longer skips the time-of-use pre-cool/pre-heat step (it said "Bedtime 10:30 PM" while the plan held "pre-cool 3:30 PM").
  - **The time-of-use bank starts when the plan says:** it used to start at the next half-hour cycle after its window opened (up to 30 minutes late, so the house could still be warm when the peak price began); a 5-minute check now opens it within five minutes of the time shown. Known, pre-existing: the thermostat is still sent the comfort setpoint and then the bank setpoint in the same second at each half-hour cycle while banking (issue #1393).
  - **While the engine is still learning** the note now also says the time-of-use bank and the window close time are on their defaults.
  - **Fixed on the way:** a fully fitted v4 was treated as "still learning" (its top grade "ok" was missing from the usable list), so the chart showed the schedule estimate instead of the v4 line for it.
- Feat #1230 (prediction engine choice). Prediction engine: v4 by default; you can switch to v3 or add the other as a comparison line (Settings → Learning & prediction → Prediction engine and Comparison engine, per zone). The chosen engine's line is the main prediction on the Status chart (both dashboards) and drives the "Next 24 hours" path; the comparison engine's line is drawn next to it. Only the two engines you pick run. While the chosen engine is still learning, the chart shows the plain schedule estimate and says "Prediction: learning — showing the schedule estimate" (or "Learning: v4 is fitting from your history"). The same choice also drives the house (see the R6b entry above). The accuracy backtest is now information only, not a gate: "Ready to show v4 on Status?" became "How each model has scored", and tonight's bedroom figures show whenever v4 is running and confident, labelled "from v4" (with v4 switched off the card says so). Adding a future engine is one registration.
- Feat #1230 (R6: tonight's bedroom plan, backend). Each evening Climate Advisor now works out what to do about the bedroom tonight (keep the windows closed and let it hold the room, open the windows for a while, or run the whole-house or HVAC fan) and adds it to the same plan "Next 24 hours", the briefing and the Next Action read; a new read-only endpoint feeds the "Tonight in the bedroom" card. It is advice only: Climate Advisor never starts a fan or opens a window for it.
  - **Only what the house has proved:** an option is offered only when this house's own recorded nights show the model gets that kind of night right, and bedroom temperatures and minutes of heat or AC are shown only for a zone whose prediction accuracy check (the Prediction accuracy page's verdict) has passed. Until then the plan is in words with no figures.
  - **The evidence now refreshes itself:** every night after the 03:15 model fit, Climate Advisor replays the last two months of nights (with the same 30-day training rule the live fit uses) and keeps the result next to the model.
  - **Same heat-and-AC behaviour as the prediction line:** the night figures now use the prediction engine's own thermostat model, so a night's heat and AC minutes agree with the prediction of the same hours.
  - **Window assumption aligned:** the prediction (live and in the accuracy backtest) now assumes windows are open over the times the engine actually planned that day, not an arbitrary first four hours; with no planned times it falls back to four hours.
  - Developer tools: `tools/timeline_replay.py` takes the day's "windows recommended" from the live chart flag instead of the day record; `tools/night_strategy_replay.py` defaults to the live 30-day training rule and runs the same code the integration runs nightly (`night_replay.py`).
- Feat #1230 (R5: an optional new dashboard, preview). Nothing changes unless you choose it: the classic dashboard stays the default, and "Try the new dashboard" (beside "Prediction accuracy (preview)" on the classic Analysis tab) opens it.
  - **Same information, tidier:** Status, Analysis, Debug and Settings tabs, a zone picker, a health line, one Actions menu, and banners for automation off, away or vacation, weather or sensor problems, and settings waiting for a reload. "Back to classic" is always one click away.
  - **Analysis:** six headline numbers, yesterday / today / tomorrow, your house in plain language, control quality, suggestions, reports and the prediction accuracy view. **Debug:** every internal field in groups with a search and an event log. **Settings:** grouped, searchable, with "changed from default" markers and time-of-use schedules (still edited in Home Assistant).
  - **Status is complete in the new dashboard** (see the R6 entry below): readings, chart, "Next 24 hours", "Tonight in the bedroom" and the briefing.
- Feat #1230 (R6, frontend: the plan on Status, in both dashboards). One Status tab answers "what is happening and what do I need to do" in the same way on the classic and the new dashboard.
  - **"Next 24 hours" list:** what Climate Advisor will do (CA) and what you are asked to do (You), straight from the operation timeline, in time order. A step you must do shows a reminder 30 minutes ahead; a step that only may help says "may help". Nothing is recalculated on the page, and a day with no plan yet says so.
  - **Plan on the chart:** a "Plan" toggle in the key's Overlays group (on by default, remembered per browser and zone) marks each step on the right-hand side of the chart (circle = Climate Advisor, diamond = you, hollow = may help), draws the predicted path under the plan, and names the step near the cursor. A v4 path appears only for a zone whose v4 accuracy check passed.
  - **New dashboard Status tab is finished:** For you / CA next, a card for every reading the classic tab has (each room sensor, outdoor sensor against the weather service, today, doors and windows with the fan, occupancy with comfort), the same chart, the plan list (with the nat-vent cycling range), "Tonight in the bedroom" on your real plan, and the briefing with Regenerate and Send. Every Status item of the classic dashboard now has a home there.
  - **Tonight in the bedroom** shows your house's night plan: the recommended option, its steps (open, close, fan) with times, the options compared, and the sleep band. While the bedroom model has not passed its accuracy check it shows the recommended plan and its steps without predicted temperatures. No plan yet shows a plain message; the "sample data" label only appears on an install without the night plan endpoint.
  - **Internal:** the chart code is now one shared file (`chart_v2.js` and `chart_v2.css`) loaded by both pages, so the two cannot drift. The classic chart behaves exactly as before.
- Feat #1230 (R3b: one plan behind everything you read). The "Next Action" card, the "Next Automation" card, the briefing's window times and new "Today's Steps" list, the Analysis tab's tomorrow plan and a new timeline endpoint now all read the same operation timeline, so they can no longer disagree about when to open or close windows or what Climate Advisor does next. You keep the window advice you get today (the engine's recommendation is the source; where the house's window effect is not yet learned it is marked low confidence), and an empty house is no longer promised pre-cooling or wake-up steps it will not get.
  - **Follow-up (golden review):** when the live reading says a running window period should not be opened (cold air into a house the heat is holding at its floor), the "Next 24 hours" list and the briefing now say so too ("Keep windows closed to hold heat - ...", "Windows: Closed for now - ...") instead of still listing "open the windows" / "Close by 9:00 PM"; the briefing's Windows row gives both times ("Open 10:00 AM - close by 5:00 PM") while the open is still ahead; and when the house is over its ceiling and outdoor air would help but no window period was planned, the card says "Opening windows would help now - ... Climate Advisor didn't plan a window period today, so this one is your call."
- Feat #1230 (R1: the new prediction engine, v4, runs in shadow). Nothing about how Climate Advisor runs your home or what the Status tab shows changes; today's prediction line (v3) still drives every decision.
  - **v4 runs next to today's line:** each zone fits its own model of the house every night at 3:15 (a hidden "thermal mass" for the walls and furniture, one line per room sensor, your thermostat's own on/off pattern, and a correction for how far your weather forecast is usually off). Every 30 minutes it predicts each sensor 1, 4, 12 and 24 hours ahead and keeps those predictions, so they can be checked against what really happened.
  - **New preview page, "Prediction accuracy":** linked from the dashboard. Pick a sensor, how far ahead, and a range from 6 hours to a year (scroll, zoom and hover work like today's chart) to see actual vs v4 vs today's line, and whether v4 has earned a place on Status.
  - **Evidence first:** v4 appears on Status only for a zone that passes the backtest over all its recorded history (beats today's line and "no change" at 1, 4 and 12 hours, heating and summer days scored apart, no more than 0.5 °F warm or cold on average). No zone passes yet, so Status is unchanged.
  - **Safe to roll back:** v4 keeps its state in its own files per zone; the learning file is unchanged, and it now ignores fields it doesn't recognise instead of starting over.
- Feat #1230 (R2: a clearer temperature chart on Status). The chart you already use now shows the indoor and outdoor temperatures as two charts on one time axis, with a line for each room sensor (hallway, bedroom, the thermostat's finer sensor) so a line never jumps when Climate Advisor switches which sensor it reads.
  - **Compact key:** grouped toggles (Indoor, Predicted, Outdoor, Overlays, Activity) switch every line on or off, remembered per browser and zone; on a phone the key folds into a "Lines" sheet. Heating, cooling, fan, nat-vent and window strips toggle too, and the target band, target, humidity, feels-like and thermostat-set lines are all kept.
  - **Past and Ahead:** pick how much history (6 hours to a year) and how much forecast (12 hours to 5 days) to show; scroll by half a view, jump back to Now, drag or pinch to zoom, tap on a phone to pin the readout, and switch to a table of the same values (copyable).
  - **v4 lines only after v4 earns it:** a zone's v4 prediction lines (and the "no plan" baseline and corrected outdoor forecast) appear only when its backtest passed; until then the chart says so and links to Prediction accuracy. Lead (1, 4, 12, 24 hours) is selectable, 4 hours by default.
  - **Reading cards:** the Status readings are now cards: one per room sensor, outdoor sensor against the weather service, today, doors/windows with the fan, occupancy with comfort score, and Status, plus the next user action and next automation. Every reading shown before is still there. The chart log now records occupancy mode, whether an override or grace period was active, and which sensor the comfort band applied to, so the chart can draw Away / Vacation and Override / grace strips and label the band (for example "Band (Bedroom, sleep)"); older history simply has none of those. On a phone the tab row no longer scrolls sideways.
- Developer tool: `tools/predict_backtest.py` replays recorded history to score v4 against v3 and "no change" for every zone.
- Feat #1230 (R3a: the operation timeline, in shadow). Climate Advisor now builds one ordered plan of the next 24-48 hours (its own band changes, pre-cool, fan sessions, and the few times you should open or close a window) with the predicted temperature path, and checks it against every recorded day. On its own this step changed nothing you see or feel (the R3b entry above is where the cards, briefing and Analysis tab start reading it); it never changes a setpoint. Window periods are only offered when the same direction rule as the Next Action card allows them, the house's learned window effect is proven, and the plan is better with them. Developer tool: `tools/timeline_replay.py`.
- Feat #1230 (R4: night-strategy engine, advise only; shown by R6 above): a pure planner that, for tonight, compares keeping the windows closed, opening them for two hours or all night, the whole-house fan (or the HVAC fan) with the bedroom's predicted temperature, heat/AC minutes and what you would have to do, and offers only the options the house's own history supports. Nothing changes in how Climate Advisor runs the house; it never starts a fan for a strategy. Developer tool: `tools/night_strategy_replay.py` replays recorded fan and window nights to validate the options.
- Feat #1230 (R5c: optional cost estimate, and a complete "changed from default" marker). Settings > Advanced has three new OPTIONAL fields: energy rate (per kWh), heating power (kW) and cooling power (kW). Nothing is assumed: leave them blank and the "Estimated cost" row on the new Analysis tab stays "—" as before. Set all that apply and each day's record gets an estimated cost (minutes of heating and cooling that ran, times each one's power, times your rate), filled when the day ends; today's cell fills tomorrow, and the "Tomorrow (plan)" cell stays blank because the plan does not yet carry predicted run time. Fan-only time is not costed. In the new Settings tab every setting now knows its shipped default (it knew 50 of 86), so "changed from default" marks them all, including notification toggles, wake and sleep times and the investigator limit.

## [0.9.3] — 2026-11-06

- Includes fix 0.8.70 from `main` (#1378 follow-up).
- Feat #1230 (R1c: switches between room sensors are now visible): every time Climate Advisor changes which sensor it reads the room temperature from, the log and the dashboard's Activity log say so, once, with the sensor's name.
  - **One clear log line per switch:** for example `Zone "Zone 1": room temperature now from "Thermostat Current Temperature" (sensor.thermostat_current_temperature, thermostat's finer sensor, 68.72°F) instead of "Thermostat" (climate.thermostat, thermostat, 69°F): finer sensor proven`. It names the zone, both sensors (friendly name and entity id), what kind of sensor each is (the thermostat, its finer sensor, your dedicated indoor sensor or your sleep sensor), both readings, and why it switched (finer sensor proven, unavailable, stopped updating, more than 1.0 °F apart, two candidate sensors, sleep window started or ended, option set to Off). Before, a switch wrote two differently worded lines, one of which said "changed to the primary source" even when the finer sensor had just taken over.
  - **Also in the Activity log:** each switch adds an "indoor source changed" row with the same details.
  - **Quiet when nothing changes:** repeated identical readings and a finer sensor that flaps while it is not in use write nothing. Going back to a sensor after a switch is logged as a switch. While Home Assistant is still starting up nothing is logged; when startup ends you get one line saying which sensor Climate Advisor is using.

## [0.9.2] — 2026-11-06

- Includes fix 0.8.69 from `main` (#1378).
- Feat #1230 (R1: finer indoor readings for the prediction engine and for comfort decisions): the chart log gains the finer sensor, and thermostats that have one now get decisions made on it (details below).
  - **Your thermostat's finer temperature sensor is now logged:** many thermostats report the room temperature in whole degrees on the main thermostat entity while the same device also has a separate, finer temperature sensor (for example 68.54°F against 69°F). The chart log now records every enabled temperature sensor on your thermostat's device next to the thermostat's own reading, so the prediction engine can learn how your heating cycles and how fast the house warms and cools. Humidity, motion and disabled sensors are ignored, and a sensor that is unavailable is recorded as empty.
  - **Climate Advisor now uses that finer sensor for comfort decisions (new option "Thermostat Finer Sensor", Auto by default):** once the finer sensor has shown it is the same reading as the thermostat's (within 1°F, and showing fractions while the thermostat shows whole degrees), heating and cooling decisions, natural ventilation and the dashboard's indoor temperature use 68.54°F instead of the thermostat's rounded 69°F. If the finer sensor goes missing, unavailable, stale or disagrees with the thermostat, Climate Advisor goes straight back to the thermostat's own reading. It never replaces a dedicated indoor sensor you chose, and a thermostat without such a sensor behaves exactly as before. Settings shows "Thermostat (finer sensor — sensor.x)" while it is in use; set the option to Off in Options > Temperature Sources for the old behavior.
  - **Readings keep their precision:** nothing in the chart log rounds an indoor temperature coarser than the sensor itself reports.

## [0.9.1] — 2026-11-06

- Includes every fix from 0.8.64 to 0.8.68 on `main`.
- Feat #1230 (R0 foundations): Climate Advisor now keeps two new records for the coming prediction engine. No change to how it runs your home or what the dashboard shows.
  - **Every indoor sensor, every row:** the chart log records the thermostat's reading, your dedicated indoor sensor and your sleep sensor on every row, whichever one Climate Advisor is using at the moment. Unavailable sensors are recorded as empty.
  - **Forecast archive:** each zone keeps the full hourly forecast (up to 72 hours ahead) once an hour for a year, in `climate_advisor_forecast_archive_<zone>.json` (about 3–4 MB at most), so forecast accuracy can be measured at every lead time.
  - **Fix #1375 — deleting a zone cleans up after it:** its state, learning, chart log and forecast archive files are removed, along with its Repairs cards. Before, every file stayed on disk forever. Reloading or saving settings never deletes anything.
  - **Guard for #1276:** a new locked scenario checks that on a cool evening, with the heat on and the house at its comfort floor, the dashboard does not say "Open windows". It fails if that fix is undone.

## [0.9.0] — 2026-11-06

- Start of the 0.9 line (Issue #1230: new prediction engine, one operation timeline and the dashboard redesign). This release is 0.8.63 plus development tooling only, with no change to how Climate Advisor runs your home. 0.9 work lands on the `0.9.x` branch, which takes every 0.8.x fix from `main` before each deploy.

## [0.8.72] — 2026-11-07

- Fix #1397: a thermostat that reports Climate Advisor's setpoint a little off is no longer read as you changing it. A HomeKit thermostat answered a 18.0 °C write with 18.0 and then, a minute later, 17.9. Climate Advisor took the 17.9 as someone turning the dial, paused the zone for the 30-minute manual grace (with an "override expired" notification), rewrote 18.0, and the drift started the next round, every ~40 minutes all evening. Now, once the thermostat has shown the setpoint Climate Advisor wrote, a report within 0.5 °F (0.28 °C) of it counts as the thermostat holding that setpoint, however long afterwards and however often. A real change of one step or more (1 °F, or 0.5 °C) is still a manual override, as is a change made by a signed-in person in the Home Assistant app, and turning the dial back to Climate Advisor's value after a real change.

## [0.8.71] — 2026-11-06

- Fix #1389: a Home Assistant restart no longer turns off the whole-house fan that is cooling the house through open windows. A door/window sensor reads "unavailable" from the shutdown until it loads on the next start (a group helper waits for its members, about 1.5 minutes on the production install). Climate Advisor counted it as closed after 60 s, while Home Assistant was still starting, so it called the house sealed, sent the fan off and e-mailed "door/window sensor unavailable". The 60 s now starts once Home Assistant has finished starting. A sensor that is still dark a minute after that is still counted closed, as before, so a fan on a really sealed house is still stopped.
- Fix #1390: when the 5-minute fan on/off limit delays a fan-off decided at start-up, Climate Advisor now sends it once the limit allows. Before, nothing asked again: the fan kept running with Climate Advisor no longer managing it (no bedtime or warm-outdoor stop), and the heating stayed held off until the fan was turned off by hand.

## [0.8.70] — 2026-11-06

- Fix #1378 (follow-up): the overnight pre-cool planned in the evening is now checked again against the latest forecast when it is due (around 2:30 AM). If the hot day it was planned for has been revised down overnight, so it is no longer hot and no longer much warmer than the day before, the AC does not run. Before, the evening's plan ran regardless.

## [0.8.69] — 2026-11-06

- Fix #1378: on a warm day before a hot one, the overnight pre-cool Climate Advisor plans in the evening now actually runs before the hot day. Before, the midnight reset cancelled it, and after midnight it was re-decided by looking one day too far ahead (at the day after the hot one), so the house usually went into the hot day without any extra cooling banked. Now the plan for a night is kept through midnight, and a night is always judged on the day you wake up into. The reverse case is fixed too: after midnight, Climate Advisor no longer runs the AC at 2:30 AM before a mild day just because the day after it is hot.

## [0.8.68] — 2026-11-06

- Fix #1371: the overnight pre-cool now runs only at night and actually holds. Before, on a warm or mild day before a hotter one it fired at 10:30 AM or 5:30 PM, flipping the thermostat cool, then heat, then cool while the house was comfortable; and on hot-trend nights the regular 30-minute check put the normal sleep temperature back the same second, so the house never banked any extra cooling. Now pre-cool is scheduled inside your sleep hours, keeps its lower cooling temperature until wake-up, and counts as a deliberate cool so the heat does not switch on right after it. A pre-heat placeholder that never did anything (but logged that it was scheduling a pre-heat) is removed.
- Fix #1376: a bedtime after midnight (for example 01:00, waking at 07:00) no longer makes Climate Advisor treat the whole day as sleep hours, so the daytime comfort temperatures apply during the day.

## [0.8.67] — 2026-11-06

- Fix #1370: Climate Advisor no longer turns a fan on while it can't read the indoor temperature. Before, if the indoor sensor dropped out with a window open, it could still switch the whole-house fan (or the thermostat's blower) on: the half-hourly "keep the fan on" re-send for fans that don't report their state, the hourly minimum-runtime cycle and the economizer never checked for a reading. Now no fan is started until the reading comes back. A fan that is already running is still stopped after about 30 minutes without a reading, as before. The minimum-runtime cycle tries again the next hour. Found by the nightly test run.

## [0.8.66] — 2026-11-06

- Feat #1347: the Temperature Setpoints page no longer limits each temperature to a narrow range. Away heat can now be up to 95°F (35°C), so a mini-split can hold the house warm while you are out, and away can equal home. Instead, when a combination would make the heat and AC take turns (heat at or above cool, or less than 4°F apart, in any band), settle somewhere odd (away warmer than home, sleep beyond away, vacation milder than away), sit outside what your thermostat accepts, or put vacation heat below 45°F, a warning appears next to the field. Press Submit again to keep it. Vacation can now have its own heating and cooling temperatures in Options; left blank it stays 3°F beyond away.
- Fix #1366: the morning briefing and chart now show your actual sleep temperature overnight, even when it is cooler than your away heat setting or warmer than your away cool setting. Before, they showed the away temperature while the thermostat held the sleep one.
- Fix #1367: a temperature outside what your thermostat accepts (for example away heat 42°F on a thermostat whose minimum is 45°F) is now sent as the thermostat's own limit. Before, Home Assistant refused it and the empty house stayed at your comfort temperature for the whole absence.
- Fix #1368: a new household check (P10) logs when Climate Advisor switches the thermostat between heat and cool more than twice in 3 hours, so the heat and AC taking turns all day no longer goes unnoticed.
- Fix #1369: the vacation briefing says "deeper setback" only when your vacation temperatures really are deeper than away; otherwise it quotes your vacation temperatures, and the HVAC row shows the separate vacation setpoint.

## [0.8.65] — 2026-11-06

- Fix #1363: while the house is Away or on Vacation, Climate Advisor no longer sends the same setpoint to your thermostat every 5 minutes (about 12 identical writes an hour). The setback is now re-confirmed every 30 minutes, the same as at home, which cuts traffic to cloud thermostats and repeated Activity entries. The setback itself is unchanged and still applies as soon as you leave.

## [0.8.64] — 2026-11-06

A Home Assistant restart that comes back on a later day (an overnight outage, or a restart between 23:59 and the first save after midnight) no longer makes Climate Advisor forget things. Only today's plan starts fresh: the day type, today's temperature history and record, and the briefing.

- Fix #1349: observe-only mode (the Automation switch off) now survives such a restart. Before, the switch came back on with no notice and, about five minutes after start-up, Climate Advisor started controlling your thermostat (an Off thermostat could be switched to heat). The log says `Observe-only mode restored (automation off)`.
- Fix #1354: Vacation and Away now take effect when Climate Advisor starts (the setback lands with the first plan, about five minutes after start-up), on a fresh install too. Before, if the toggle was already on when Climate Advisor started (after an overnight restart, on first setup, or if the toggle changed while Home Assistant was down), the empty house was heated or cooled to your comfort setting until the toggle was flipped again.
- Fix #1358: if you turn the whole-house fan off (or on) shortly before midnight and Home Assistant restarts after midnight, Climate Advisor still respects that and does not turn it back on (or off) five minutes later. Recent heating/cooling and mode-change history (used to protect a wet coil and to avoid quick heat/cool switching) is kept too.
- Fix #1355: such a restart no longer replays 30 days of history into thermal learning a second time, which skewed pre-heat, pre-cool and ventilation timing. Observations already duplicated are left to age out.
- Fix #1357: the Activity log keeps its history (up to 7 days) and shows the "Home Assistant restarted" row after such a restart, and after a restart with no saved state. The next crash is no longer mislabelled as a user restart.
- Fix #1356: AI Investigation History is no longer emptied by such a restart and then overwritten by the next report.
- Fix #1359: a restart after midnight during a weather outage still has the kept forecast, and the chart's past "predicted" line is kept.
- Fix #1360: after a temperature-unit change, such a restart still discards readings taken under the old unit.
- Fix #1362: after any restart, the Activity log now shows that a whole-house-fan hold you started was re-armed. Before, the row was dropped although the fan behaved correctly.

## [0.8.63] — 2026-11-06

- Feat #1345: each zone now has two diagnostic sensors, Heat Threshold and Cool Threshold, showing the band Climate Advisor holds the house to right now (it heats below Heat Threshold and cools above Cool Threshold). They follow your comfort, sleep, away and vacation settings, Prefer Savings and time-of-use widening; a context attribute names which band is in force. They keep history for graphs, show in your unit, and carry the same numbers as ca_target_heat / ca_target_cool in the REST API. They work with Automation off too, so you can compare what Climate Advisor would hold against your own controller. Note: Target Temperature shows the thermostat's own setpoint whenever it is not Off, so with Automation off it reflects your controller.

## [0.8.62] — 2026-11-05

- Feat #1343: the README now shows a badge for every test layer, in the same style as the version badges: combined coverage, unit tests, real Home Assistant tests, golden scenarios, golden scenarios on real Home Assistant, and the nightly run. A `badges` workflow rebuilds them after every change to `main` and once a day. No change to the integration itself.

## [0.8.61] — 2026-11-04

- Fix #1337: when the weather service goes down, Climate Advisor keeps using the forecast it already has instead of throwing it away.
  - **Forecast kept:** the last hourly and daily forecast stays in use, including across a restart, and only hours already past are dropped. The chart, indoor prediction, ventilation plan and outdoor reading use real forecast hours; the made-up cosine day appears only once the kept forecast runs out.
  - **Automation keeps running:** the day type, plan, comfort tracking and ventilation checks keep working through the outage, and a restart during one still ends the 5-minute start-up window, so your thermostat changes are noticed again. Before, all of this waited for the weather to return.
  - **No fake outdoor temperature:** with the weather service down, outdoor comes from your outdoor sensor or the kept forecast. Before, the engine and thermal learning could read a made-up 65°F.
  - **Comfort Score:** time spent too hot or too cold during an outage now counts.
  - **Weather-service installs:** the dashboard shows the outdoor temperature from the kept forecast instead of "unknown".

## [0.8.60] — 2026-11-04

- Fix #1329: when the weather service goes down, Climate Advisor no longer loses readings that don't come from it.
  - **Dashboard:** with a dedicated outdoor sensor, the outdoor temperature stays on the sensor's reading. Before, every 30-minute cycle blanked it to "unknown" until the next 5-minute refresh, and displays reading it saw "unknown".
  - **Chart log:** it keeps recording indoor and outdoor. Before, the chart showed gaps and flat stretches through every outage.
  - **Weather-service installs:** outdoor stays unknown while the service is down, because there is no honest value to show.
- Fix #1329: a door or window opening during the weather service's quick retries no longer uses one up, so the designed 30 s to 8 min backoff (about 15 minutes) holds instead of collapsing into about 40 seconds.
- Fix #1329: right after a restart, the chart no longer records a half-loaded moment, with no indoor reading and the outdoor value taken from the forecast before the sensor reported. The next poll records the real readings.

## [0.8.59] — 2026-11-04

- Fix #1325: when you change the thermostat twice within 5 minutes (say Cool, then Off), both changes are now recorded in the Activity log, and the newer one is checked as protected. Before, the second change wasn't logged, and the household-promise check wrongly reported that Climate Advisor had ended your first change early.
  - **Fan timer changes:** a new whole-house-fan timer chosen while the fan is running (1 h, then 4 h) is now checked as protected too. Before, a Climate Advisor stop during that run would not have been flagged.
  - **Setpoint while Off:** moving the setpoint while the thermostat is Off, including while Climate Advisor has it Off for an open window, is no longer treated as a manual change. Thermostats don't allow this, and nothing changes while the system is Off. The handling built for that impossible case is removed, including the door-close restore at that setpoint (#1131, #1157, #1313 occupant-mode chain).
  - **Unchanged:** your own mode changes during a window pause, and your own Off, are protected as before.

## [0.8.58] — 2026-11-04

- Fix #1326: when a source Climate Advisor depends on stops responding (for example the weather service), the warning on the dashboard's Status card now fits inside the card on desktop and mobile. It used the same large bold font as the card's status, and the entity id (e.g. `weather.forecast_home`) has no spaces, so it ran past the card's edge. Warnings now use a smaller line that wraps, and the entity id sits on its own muted line under the message. The same applies to the card's other warnings (control issues, household-promise alerts, Climate Advisor unavailable).

## [0.8.57] — 2026-11-04

- Fix #1322: when a source Climate Advisor depends on stops responding (the weather service, the thermostat, a door or window sensor, a fan or a toggle), you can now see it afterwards in the Activity log. An "… unavailable" row (or "… not found" when the entity is really gone) records when it went down, and an "… available again" row records when it came back and how long it was out. Before, only the dashboard warning and a notification showed it, and both left no record once it was over. The notification title now says "entity unavailable" when the entity exists but isn't responding, and keeps "entity not found" for a missing one. The hourly-forecast log line no longer claims Climate Advisor falls back to its estimated curve "for the rest of this session": the forecast is retried every cycle, so each outage is logged once with accurate wording and its return is logged too. Retry timing and control are unchanged.

## [0.8.56] — 2026-11-03

**With automation switched off (observe-only), Climate Advisor now records only what it actually sent.** Switching automation back on then acts on the real state of the house.
- Fix #1295: ventilation ending with a window open no longer records a door/window pause that was never sent. Before, after re-enable the heat or AC could keep running into the open window, because Climate Advisor believed it was already paused.
- Fix #1296: switching automation back on brings your heat/cool plan back within about 30 seconds. Before, the thermostat could stay Off for up to 30 minutes after a whole-house-fan session ended while automation was off. Your own thermostat change, a running fan, an open window and away mode are still respected.
- Fix #1300: closing a window or ending ventilation no longer starts Climate Advisor's own 5-minute grace for a restore it never sent.
- Fix #1301: the Activity Report no longer shows "ceiling guard switched to cool" when nothing was sent.
- Fix #1304: no more ventilation sessions "on paper". Before, Climate Advisor started and ended sessions it never sent and wrote "Nat-vent escalated to AC" entries. A session that really started while automation was on is still tracked until it really ends.
- Fix #1305: a whole-house fan stopping while automation was off no longer writes a false "HVAC restored" entry.
- Fix #1306: pressing Resume while automation is off clears the pause without starting a grace or claiming the heat/AC was restored.
- Fix #1311: a fan that stops by itself is recorded as stopped, so free cooling is not skipped as "already running" after re-enable.

**When the thermostat refuses or doesn't confirm a command, Climate Advisor now re-sends it.** It checks the thermostat's actual state and re-sends after 15 s, 60 s and 5 min, then stops; each attempt logs a WARNING and the chain adds one Activity entry.
- Fix #1302: a refused Off for an open window. Before, the heat or AC could run into the open window for up to 30 minutes.
- Fix #1307: a refused Off during blower ventilation with a window open.
- Fix #1308: a refused restore after you close the window. Climate Advisor's grace now starts only once the heat/AC is actually back. This also covers the restore after a whole-house-fan session.
- Fix #1312: a refused restore after you press Resume. Your grace starts once the restore lands.
- Fix #1313: a refused restore of your own thermostat choice after a window closes. A newer change of yours stops the re-send.

**Doors, windows and dark sensors**
- Fix #1314: pressing Resume with a window open keeps the heat/AC on for your whole grace. Before, it paused again about 5 minutes later. If the window is still open when the grace ends, it pauses then, as before.
- Fix #1298: a pause held only by a window sensor that has gone unavailable is now announced. Before, Climate Advisor stayed quiet, expecting ventilation to take over, and ventilation can never start from an unavailable sensor.
- Fix #1299: the Next Automation card no longer promises "Natural ventilation at …" when only an unavailable window sensor holds the pause.

**Test tooling only (nothing changes at home):**
- Fixes #1297, #1309, #1317: the simulator's first start-up, the real-HA test tier, and multi-zone simulated houses now end the 5-minute post-restart window as production does. Before, your thermostat changes were ignored for the whole simulated run.
- Fixes #1310, #1316, #1318: the simulator's thermostat now reports heating or cooling only when a real one would, so simulated runtime is no longer inflated or undercounted.
- No golden outcome changed. One golden's actions now land 1 s earlier, at production's real timer (owner-accepted). Pending scenarios 912 and 952 were re-scoped with owner approval.

## [0.8.55] — 2026-11-03

- Fix #1289: suppose a window has been open long past its delay on a cool evening, and someone opens a second door for a moment. While that door was still inside its own delay, Climate Advisor held off restarting free cooling (the whole-house fan or the blower), for up to one delay (10 minutes by default), so the house stayed warmer than it needed to. Now one window open past its own delay is enough to say "the house is open"; what other doors are doing doesn't matter. Only the "is the house sealed?" checks still need every sensor closed. On the same start paths, a window that has gone dark (unavailable, last reading open) could start the blower when your manual grace ended, or start either fan when a second door opened briefly. A dark sensor still keeps the heating or cooling paused, but it never starts a fan.
- Fix #1293: with automation switched off (observe-only), turning on the whole-house fan made Climate Advisor note that it had turned your heat or AC off, though it correctly sent nothing and the heat kept running. Opening a window did the same with the door/window pause. After you switched automation back on, it still believed the fan session or the pause owned the thermostat, so the heat could run beside the fan until the #1288 backstop caught it, or into the open window until the window closed. Observe-only now records only what was actually sent, and switching automation back on acts on the real state: the fan rule applies at once, and an open window pauses the heating or cooling within about 30 seconds.
- Fix #1291 (test tooling only, nothing changes at home): after a simulated Home Assistant restart, generated days ignored your thermostat changes for the rest of the day. Real Climate Advisor ignores them only for the first 5 minutes. The simulator now ends that window after 5 minutes, as production does, so post-restart override bugs are no longer hidden in the nightly runs. No golden scenario's outcome changed. Related follow-ups: #1295, #1296, #1297, #1298.

## [0.8.54] — 2026-11-03

- Fix #1288: when you switch the whole-house fan on and press heat or AC within a second or two, Climate Advisor now stops one of them within about 30 seconds. The same goes for a press in the first 5 minutes after a restart, or while a door pause is running. Before, Climate Advisor read that press as its own command echoing back and never saw it, so the fan and the heating or cooling ran together: typically 15 to 18 minutes, at worst 45. Now Climate Advisor also watches the devices themselves. If the fan is physically running and the thermostat reports heating or cooling for 10 seconds, it acts:
  - If you changed the thermostat after the fan came on, it stops the fan (your newer action wins).
  - Otherwise it turns the heating or cooling off.

  Either way you get a notification and an Activity Record entry. With automation switched off it only tells you, and sends nothing.
  - **Unchanged:** fans that report no state, the sealed-house rule, and Climate Advisor's own restores (they wait for the fan to read off first).
  - **Measured on 90 simulated fan days at press delays of 1 s to 2 minutes:** every case with a window open now ends within 30 s. Before, presses 1-2 s after the fan overlapped for up to 45 minutes, and presses 3-45 s after it for up to 6 minutes on door-pause days.
  - **Test tooling:**
    - The generated days press 1-3 s after the fan again. That reverses #1279's "unsupported action", which the owner now supersedes.
    - The rule-2 promise check now counts its 30 s from the moment automation is switched back on, not from inside the observe-only time when Climate Advisor may not act.
    - A simulator restart bug found along the way is #1291.

## [0.8.53] — 2026-11-03

- Fix #1229: suppose a window has been open long past its delay, so Climate Advisor has paused the heating or cooling, and someone opens a second door for a moment. While that door was still inside its own delay, Climate Advisor stopped seeing the open window. Your manual Cool or Heat could be "adopted" early, which ended its pause with no re-pause, or cancelling an override could re-arm cooling, so the AC or heat ran into the open window for up to about 30 minutes. A brief door open also changed the HVAC, which it never should. The open-window check now asks each sensor separately whether it has been open past its own delay, so the window stays seen whatever the door does. A sensor that went dark after reading open still counts, as before, and a dark sensor still never starts a pause.
- Fix #1276: on a mild evening with the house at its comfort floor and the heat on, the Next User Action card no longer says "Open windows — outdoor's cooler now (61°F vs 68°F)". Following that advice let cool air into a house the heat was holding, and once the window had been open past its delay the heat paused, so the house got cold. All of the card's window advice now uses one direction rule. Within one learned thermostat swing above the floor (default 1.5°F) while the thermostat holds heat, cooler air counts as making things worse, the same as when the house is below the floor; the same applies near the ceiling with the AC on and warmer air. The card now says "Keep windows closed to hold heat …", or "Close windows to hold heat …" if they are already open. During a door/window pause, the heat that the pause interrupted counts as on. The morning windows-day plan and the live windows gate are unchanged.
- Fix #1286: if Home Assistant restarted while the heat or AC was running and the equipment stopped within the first 5 minutes, Climate Advisor missed the stop. "HVAC runtime today" kept growing while the equipment was idle, and the idle time was saved as runtime at midnight or at the next mode change. The heating or cooling thermal sample also kept running over idle time. In the opposite case, equipment that started in those 5 minutes was not counted until they ended. Equipment starts and stops are now tracked from the first moment after a restart. Only the detection of your own thermostat changes still waits out the 5 minutes, as designed (#1235).

## [0.8.52] — 2026-11-03

- Fix #1241: when the heat, the AC or the thermostat's fan-only mode is running at midnight and keeps running, the minutes after midnight now count in the next day's HVAC runtime. Before, a furnace run from 23:00 to 01:00 showed 59 minutes on the first day and 0 on the next, instead of about 61, and the live "HVAC runtime today" read 0 for the rest of that run. Every overnight cycle that crossed the rollover was undercounted, and so were the compliance average, the high-runtime suggestions and the AI context built on those minutes. The end-of-day step already split the run at 23:59; it then threw the running session away. It now keeps it, but only while the thermostat still reports it running (by the same rule that starts and ends sessions). So a session whose "off" was missed, for example during the first minutes after a restart, is still ended once a day as before. This is the opposite direction of #1240, which stopped counting idle time as runtime.
- Fix #1256: if Climate Advisor or you changed the setpoint and Home Assistant restarted within the next 2 minutes, the next heat or AC start could be learned as the thermostat's own swing, when it was really the jump caused by that setpoint change. That inflated the learned swing, which the bedroom-sensor loop (#1194) uses to decide how far the room may drift. Startup now counts as a setpoint change for swing learning, so a start in the first 2 minutes after a restart is never learned. At most one normal sample is skipped per restart.
- Fix #1277 (diagnostics only, nothing changes at home): `tools/engine_status.py` reported `Physics ODE: eligible: NO (confidence too low (none))` for every zone and `tools/learning_db.py --model` printed `conf_passive: none`, while the running engine used the physics model in 6 of 7 zones. Both read confidence grades stored in the learning file that the engine wrote once as "none" and never refreshed. The grades and the physics-eligibility rule now live in one shared module that the engine and the tools both use, computed live from the observation counts, and the stale stored copies are dropped from the learning file on the next load. `tools/thermal_replay.py`, which wrote those copies with its own different thresholds, no longer does. The engine-status page now also reports homes that run on the gate bridge (only window-ventilation learning so far) as physics-eligible, which matches what the prediction already did.

## [0.8.51] — 2026-11-03

- Fix #1281: in a home that uses the thermostat's own blower as its fan, suppose you change the temperature, switch the blower on, then set it back to Auto before the blower's pause ends. Climate Advisor no longer records that as having ended your thermostat change early. Your change was never actually cut short: it stayed in force under the fan-off pause and Climate Advisor didn't touch the thermostat until that pause ended. But the household-promise check logged a false "ended your manual thermostat change 5 min early", which showed up in the AI Investigator and the diagnostics as a missed promise and kept the nightly test red. This is the mirror of #1204, which fixed the same false report for switching the blower on. Nothing Climate Advisor does at home changes. A real early end is still reported, and so is a Climate Advisor setpoint change in that time.

## [0.8.50] — 2026-11-03

- #1279 (test tooling and docs only, nothing changes at home): the newly working nightly test failed on simulated days where the occupant switched the whole-house fan on and then pressed heat or AC again within 1 to 2 seconds. Climate Advisor reads a press that close to its own "HVAC off" as the thermostat echoing its command, so the heating or cooling ran beside the fan for 13 to 30 minutes. This is the case closed as #1203. The owner has confirmed it is not a supported occupant action: you would turn the fan on and the HVAC off, never back on within seconds. So the generated days no longer produce a press inside 3 seconds, and their fast case now presses 3 to 5 seconds after the fan, which Climate Advisor handles by stopping the fan at once. The #1203 test excuse and its expected-failure tests are removed. The 3-second boundary days stay as tests, so widening the echo window, or removing the newest-action-wins rule, still fails them. The computation reference now describes this as an unsupported action rather than a known limitation.

## [0.8.49] — 2026-11-03

- Fix #1278 (test tooling only, nothing changes at home): the nightly test of thousands of generated household days had failed every night since it was added. The GitHub runner ran out of memory and was killed, so no result was produced and nobody was told. The cause was the simulator's stand-in for Home Assistant's `@callback` decorator. It was a MagicMock, so it replaced three Climate Advisor methods with a do-nothing mock: the whole-house-fan sealed-house safety tick, the thermal sample tick and the post-grace fan check. It also recorded every call to them forever, about 25 MB per simulated day. It now behaves like Home Assistant's: the decorated methods really run in simulation, and memory stays flat at about 110 MB.
  - **Prevention:** a new test fails if the stand-in swallows a method again, or if generated days start piling up recorded mock calls.
  - **Visibility:** the nightly output shows the peak memory after each seed, and a failed nightly run now opens or updates a GitHub issue.
  - **Test fixes:**
    - The promise-evidence parity test now compares the newly running 5-minute heartbeat against what the simulator sees at that same moment.
    - Two bedroom-sensor tests judged freshness against the real clock and had started failing as the date moved on; they now use the simulated clock.
  - **Surfaced, not fixed:** the now-working nightly found days where the heating or AC still runs next to a spinning whole-house fan. That is tracked as #1279.

## [0.8.48] — 2026-11-02

- Fix #1271: after the whole-house fan has been ventilating the house and you close the window, the heating or cooling now comes back. Since 0.8.29 the thermostat could stay Off for hours behind a fan that had already stopped: the house sat at 78°F against a 72°F ceiling with every thermostat write refused as "the whole-house fan still owns the thermostat". A cold house was left unheated the same way. Climate Advisor waits until the fan really reads off (and has stayed off for 6 seconds) before it gives the thermostat back, so the heat or AC never runs beside a fan that is still spinning; the wait was never completed when the fan was stopped by the window close (and by the same kind of stop from the other ventilation exits, such as the comfort-floor exit). It now is: the pre-fan mode (and the day's setpoints) return once the fan has stayed off, never beside a running fan, never into a window that was opened again in the meantime, and never over a thermostat change you made yourself in the meantime. A fan that really keeps running still keeps the heat and AC held off, exactly as before.

## [0.8.47] — 2026-11-02

- Fix #1246: when you close a window after a pause, Climate Advisor may put the heat back on and then switch straight to cooling (or the other way round) because the house drifted while it was open. A cloud thermostat can report the first switch up to two minutes late, and Climate Advisor used to mistake that late report for you changing the mode, holding or pausing automation for up to an hour. It now remembers every mode it sent in the last 3 minutes, so its own late reports are recognised, after a window closes and after a fan session alike. A mode change you make yourself is still detected, including a switch to a mode Climate Advisor tried to send but that never reached the thermostat.
- Fix #1245: when you arrive home, the Activity Report and the AI explanations now show the temperature that was actually sent to the thermostat (for example the sleep-band edge), and say so when nothing was sent (test mode or a refused command). While a whole-house fan session or the blower ventilating through an open window keeps heating and cooling off, they no longer claim comfort was restored; they record that the restore is waiting, and the welcome-home notification says comfort will resume once ventilation ends.
- Fix #1253: on a warm or mild day while you are away or on vacation, the briefing summary and its notification now name the band the thermostat is holding (for example "Away band 60–80°F") instead of "HVAC Mode: Off — away", which made it look as if nothing would protect the house while you were out.
- Fix #1247: when the 5-minute fan toggle limit delays a fan start or stop and the retry only comes much later (up to an hour), the log and Activity no longer say the delayed command was applied. That line now appears only when the delayed command really goes through on time. Fan and heating/cooling behaviour is unchanged.
- Fix #1262: long quiet stretches where your thermostat was only waiting inside its own deadband are now counted at their full length in the diagnostics and the nightly report (4 hours shows 240 minutes, 12 hours 720, instead of stopping at 180), and the last-seen time keeps updating.

## [0.8.46] — 2026-11-02

- Fix #1194 (last part: bedtime and morning handover, what you see, and simulation proof). On nights you use a bedroom sensor, Climate Advisor sets the hallway thermostat a few degrees past your sleep temperature so the furnace (or AC) actually runs for the bedroom. This release finishes that feature:
  - **Going to bed and getting up.** The night starts on the plain sleep temperature; the bedroom's extra degrees are never stacked on the evening temperature, and a bedtime that lands a few seconds after the first check no longer sends an in-between number. In the morning the wake-up temperature is written plain, never plus the extra degrees. If nothing sets a morning temperature (the wake-up was skipped, or the bedroom sensor went away or was removed overnight), Climate Advisor puts the plain sleep temperature back itself, once, about two minutes after the night ends, instead of leaving the thermostat up to 4°F off until the next 30-minute cycle; the day's temperature follows at that cycle. If the night ends while you are holding the thermostat, a window is paused, the fan runs the house or you are away, nothing is written over your setting. After a Home Assistant restart mid-night the thermostat goes back to the plain sleep temperature and the bedroom is warmed again a few minutes later.
  - **A window left open with nobody in charge.** If a window stays open past its wait and no pause starts (for example its sensor went quiet after reading open), the hallway no longer stays up to 4°F past the sleep temperature with the window open: Climate Advisor puts the plain temperature back once, without turning heating or cooling on. With you, a pause, the fan or away in charge, it still writes nothing.
  - **What the Status card says.** Instead of what looked like a disagreement ("70°F (CA: 66°F)"), the card says what is going on, for example "Bedroom 66°F target - thermostat set 70°F (+4°F, clamped at the +4°F cap)", and says when the extra degrees are held (a door or window just opened), off (a pause, your own change, the fan, away), not in use (the bedroom sensor has gone quiet), waiting at bedtime ("waiting for the bedtime setting"), or ending in the morning ("offset ending - thermostat still set 70°F"), so it never says "off" while the thermostat still holds the extra degrees. It keeps describing the clean-up if you remove the bedroom sensor mid-night. A thermostat that reports something other than what Climate Advisor set still gets the "(CA: ...)" note.
  - **The chart.** The Target line stays at your bedroom's temperature; what the thermostat was set to is its own dashed "Thermostat set" line, with its own legend entry (shown only when there is such a night in view) and its value in the hover panel. Works in Fahrenheit and Celsius. The AI investigation and the diagnostic download carry the same details.
  - **Slow cloud thermostats.** A thermostat that reports Climate Advisor's new setpoint 30 to 120 seconds late is no longer logged as "Setpoint validation FAILED": no rejected-setpoint entry, no 15-minute re-send and no 1°F nudge for a write that worked. Climate Advisor waits for the same 3-minute window it already uses to recognise its own late echoes; a thermostat that never answers in that window, or answers with a different value, is still reported and retried as before. This applies to every setpoint Climate Advisor writes.
  - **Proven in simulation.** The test house gained a bedroom that lags the hallway, is cooled by the outdoors, gets register air on its sensor and reports only on change. Seventeen scenarios (cold and warm nights, each cap, a silent sensor, doors and windows, your own change, away, the whole-house fan, natural ventilation, the sleep-window start and end, a late cloud echo, two whole nights) each fail when the behaviour they name is removed. Cool mode ships simulation-tested only.

## [0.8.45] — 2026-11-02

- Fix #1264: when Climate Advisor stops the whole-house fan because every door and window is closed, the Status card no longer keeps saying "grace period (manual) — WHF override — 3h" (and the fan card "running (manual override)") for another 15 to 26 seconds after the fan has stopped. The grace period really had ended at the stop, so automation was not held back; only the cards lagged, until the fan's power reading caught up. The cards now update the moment the stop ends the grace. The same now happens when leaving home, bedtime or wake-up ends a grace period. The cards update without running a full automation cycle, so the update cannot act early on a heat or cool change you just made. Also fixed: if the closed-house stop found the fan already reading off, the fan override and its grace were left running for the rest of the timer; they now end exactly as they do after a normal stop.

## [0.8.44] — 2026-11-02

- Fix #1260: the Activity log no longer says the house stayed outside your comfort range while your thermostat was only waiting inside its own deadband; it still does when the thermostat is off, set wrong, or the room is more than 2.5°F past your comfort range or more than 2.5°F from the thermostat's own setpoint (so a thermostat sitting idle while the room is far below what it is set to is still reported). Owner-approved rule: the exception applies only while the thermostat itself is in the matching mode, idle, set at or inside the band edge, and the room is within 2.5°F of both that edge and the thermostat's own setpoint (the thermostat's own deadband). The time the thermostat's deadband excused is counted separately (excused_by=thermostat_deadband) in the diagnostics and the nightly report, never as a missed promise, and a stretch that later leaves the deadband is still timed from when the room first left your comfort range.

## [0.8.43] — 2026-11-02

- Fix #1258: the Activity Log no longer says "Incident detected: comfort_undertemp" (or "comfort_violation") while your thermostat is simply doing what you set it to do. A thermostat in heat lets the room drift about its own learned swing below the setpoint before it starts the heat (about 1.4°F on one real thermostat, 1.5°F until Climate Advisor has measured yours), and in cool the same above the setpoint; a room 1°F under the floor with the heat idle is that, not a failure. Inside that swing there is now no incident, no comfort-score penalty, and no "house is off-target, no equipment running" alert. A room further out than your thermostat's swing, a cold room with the thermostat Off, and a room that is too cold while the thermostat is in cool (or too hot in heat) still raise the incident exactly as before. The swing only counts while the thermostat is in the matching mode (heat or heat/cool for too cold, cool or heat/cool for too hot): that is the owner's decision. The incident now also records which swing it used and whether it was learned or the 1.5°F default, so you can see why it fired. The allowance is capped at 2.5°F, so even if Climate Advisor ever learns an unrealistically large swing, a room more than 2.5°F out still raises the incident, counts against the comfort score and, with the equipment idle for 3 hours, sends the off-target alert; the incident then says the tolerance was "learned (capped)". The learned swing itself is not changed. The AI investigator's comfort check uses the same rule, so it no longer calls a cold room "OK" while the thermostat is Off. How the swing is learned is unchanged.

## [0.8.42] — 2026-11-02

- Fix #1194 (second part): the extra degrees Climate Advisor adds to the hallway thermostat on bedroom-sensor nights now stay out of the way of everything else in the house, in both fan setups (whole-house fan and thermostat blower). While you have changed the thermostat yourself (even before the change is confirmed), while the whole-house fan or natural ventilation is running the house, while the heat or AC is paused for an open window, and while the house is empty (away or vacation), Climate Advisor leaves the thermostat alone and never writes over your number, the fan's off, or the away setback. When any of those ends you get your normal sleep temperature back, or at most one fresh step if the bedroom is still off target, never a doubled setpoint; the one exception is a whole-house-fan start that Climate Advisor stops again within seconds (for example a phantom remote press with every window shut), after which the thermostat simply goes back to the setpoint it had. When any monitored door or window in the house opens, Climate Advisor holds the setpoint exactly where it is during the wait before it pauses the heat or AC (10 minutes by default): it adds no more degrees and takes none away, so a door that is opened and closed a lot no longer makes the setpoint jump up and down (before, it could change dozens of times an hour), and a door closed again in time changes nothing. If it stays open past the wait, the usual pause takes over, and the heat or AC never runs into it. The bedroom adjustment also stays silent for the first 5 minutes after Home Assistant restarts. A short grace period after a window closes, a fan being switched off or a dashboard resume does not hold it back. Cooling works the same way in reverse (cooling is simulation-tested only). Still to come in later parts: clean hand-off at bedtime and wake-up, the Status display of the raised setpoint, and the chart.

## [0.8.41] — 2026-11-02

- Fix #1233: you can now see why Climate Advisor learned the heat or cool swing it shows, and check it against your own thermostat. The swing is how far past your setpoint the thermostat lets the room drift before it starts the equipment. Every time the heating or cooling runs and stops, Climate Advisor now keeps what it saw (the setpoint and how long ago it last changed, the room temperature when the equipment started and stopped, which sensor it read, how fine that sensor is) and either the swing it took from that run or the reason it did not count it (you or Climate Advisor had just changed the setpoint, the thermostat flickered, the temperature went the wrong way, and so on). It writes one log line per run naming your zone: at INFO when the run counted towards the swing, and at DEBUG (shown only with debug logging on) when it was thrown out. Your zone's name is now on the lines that start and finish a learning observation too. `tools/learning_db.py --swing` lists those runs, how often each reason threw one out, and the median worked out again from the runs it kept; the dashboard data and the AI explanations carry the same, plus a one-line statement of what the swing means. Nothing about how the swing is learned changed.
- Fix #1233 (new, measured separately): Climate Advisor now also records how far the room keeps going after the thermostat stops the heat (the peak) or the cooling (the lowest point). It is stored and shown on its own and never mixed into the swing, so the swing still means only where your thermostat starts. It stops watching at the next start, a setpoint or mode change, or after 30 minutes, and ignores a stop that you or Climate Advisor caused by changing the setpoint or turning the system off (even when the thermostat reports the stop a moment after the change).
- Fix #1233 (tools): `tools/swing_audit.py` measures where your thermostat really starts the equipment from Home Assistant's history (with your own fine temperature sensor if you have one) and prints that next to what Climate Advisor learned. It judges each run with the same rule the integration uses. `tools/ha_logs.py --history --hours 72` now returns the last 72 hours; before, it silently returned only the oldest 24.
- Docs #1233: corrected the learning-engine note that said the live system reads the owner's 0.18°F sensor (it reads whichever indoor source you configured; the owner's hallway uses the thermostat's whole-degree reading) and the architecture note that placed the investigator's context logic in the wrong file.

## [0.8.40] — 2026-11-02

- Fix #1222: leaving home right after you change the thermostat now ends that change's grace period along with the change itself, so the dashboard no longer says "Grace period active" in an empty house and the log no longer shows a false "Stuck grace detected" error a few minutes later.
- Fix #1208: coming home on a warm or mild day now restores your comfort temperature as soon as you arrive, instead of keeping the away setback for up to 30 minutes while the notification said comfort was being restored. The same fix applies when a window closes, when fan ventilation ends, when the economizer stops and when you press Resume on the dashboard. While the HVAC fan is ventilating through an open window, arriving home now keeps heating and cooling off on every kind of day.
- Fix #1209: a brief thermostat glitch that goes straight back to the mode Climate Advisor set is no longer treated as your own change on warm and mild days, so it no longer pauses Climate Advisor for an hour. Turning the thermostat off yourself is still always respected.
- Fix #1199: fan-off holds, fan run times and grace periods that span a daylight-saving change now last the time you asked for, rather than an hour too long in autumn or an hour too short in spring. Their end times, and the overnight pre-cool start, now show the correct local time.

## [0.8.39] — 2026-11-02

- Fix #1231 (#1218): after the time the briefing tells you to close the windows (17:00 on a mild day, 10:00 on a warm day), the Status card no longer keeps saying "windows open (as planned)", and a window left open is handled again: past its delay (10 minutes by default) Climate Advisor pauses the heating and cooling or runs the fan as usual. Before, the planned window time ran on for hours (one zone ended it at 20:02 for a 17:00 close). It also ends correctly after a short automatic pause or a cancelled override, and a forecast close time dated tomorrow no longer changes today's window time. No case was found where heating or cooling ran into an open window.
- Fix #1231 (#1219): while you are away or on vacation, the daily briefing no longer promises things Climate Advisor will not do on hot, cool and cold days: no "I'll hold 70°F", no bedtime setback, no overnight pre-cooling and no window times. It says the house is empty and the away settings apply, and the Bedtime Setback line says "away setback held". The house keeps the away or vacation setback all day and all night, as before.
- Fix #1231: on a cold day at home the briefing no longer says "66°F instead of the usual 60°F". 60°F is the away setting, not your usual bedtime temperature. It now says "At bedtime I'll set back to 66°F.", and the summary line and the text always show the same bedtime number. The briefing also no longer prints a close time or a "forecast to reach" time for tomorrow as if it were today.

## [0.8.38] — 2026-11-02

- Fix #1194 (first part): on nights when you use a bedroom sensor, Climate Advisor now makes the hallway thermostat actually heat the bedroom. Before, the thermostat only looked at its own sensor, so a bedroom at 64 F against a 66 F sleep floor could stay cold all night while the hallway thermostat was satisfied and never started. Now, when the bedroom is more than the thermostat's own swing below the sleep temperature, Climate Advisor raises the setpoint by one step (2 F, or 1 C) at a time, waits for the thermostat to start before raising again, never goes more than 4 F (2 C) above your target or past the other edge of your comfort band, and steps the setpoint back down as soon as the bedroom is warm enough. Cooling works the same way in reverse (cooling is simulation-tested only). If the bedroom sensor has not reported for 2 hours it goes back to the plain setpoint. It does nothing while you have changed the thermostat yourself, a window is open, the fan is running the house, or you are away, and once that ends it starts again from the plain setpoint rather than leaving the earlier raised one on the thermostat. If the thermostat refuses a change, Climate Advisor tries again about every 15 minutes (not every minute) and then moves one step at a time. The "using the sleep sensor" log line now appears once when the sensor takes over, not every minute. Still to come in later parts: the full set of pause rules in both fan modes, clean hand-off at bedtime and wake-up, the Status display of the raised setpoint, and the chart.

## [0.8.37] — 2026-11-02

- Fix #1232: when your thermostat reports a setpoint Climate Advisor itself just set, 30 to 120 seconds late (as cloud thermostats often do), Climate Advisor no longer mistakes it for you changing the temperature. Before, a report that came more than 30 seconds after the write could be read as a manual change: a false "manual override" and the automation paused for the manual change pause (1 hour by default). This matters most overnight, when the remote-sensor feature (#1194) nudges the setpoint in small steps. Climate Advisor now remembers each setpoint it sets for 3 minutes and recognises it coming back, by its Home Assistant context or by its value (allowing for the thermostat rounding to whole or half degrees); several nudges in flight are each recognised when the thermostat reports them in order. Once it reports a newer one, the older values Climate Advisor had sent are forgotten, so if you then dial back to one of them it counts as your change (the price, accepted: a thermostat that reports an older value after a newer one is read as you). A different value, or the same value after 3 minutes, is still treated as you changing it. If you set exactly the temperature Climate Advisor had just set, within those 3 minutes, it is read as the thermostat reporting back (the plan already holds what you asked for); a change you make in Home Assistant while signed in is yours whenever the thermostat reports it within a few seconds (Home Assistant keeps your sign-in on the report only that long; a cloud thermostat that reports later is judged by value like any other change). Known gap, not changed: if Climate Advisor switches the mode twice within about 2 minutes, the late report of the first switch can still be read as yours.

## [0.8.36] — 2026-11-02

- Fix #1234: the "heat swing" and "cool swing" Climate Advisor shows (and the AI explanations use to decide whether the room is really short of your comfort setting) now measure what your own thermostat does: how far below the setpoint it lets the room fall before it starts heating (above it, before it starts cooling). On a home whose thermostat really heats about 1.4°F below its setpoint, Climate Advisor had learned 0.6°F, so normal thermostat droop was flagged as a comfort shortfall and the dashboard said "Heat swing ±0.6°F". The old value was half the temperature rise per run, polluted by Climate Advisor's own setpoint changes, by switching the thermostat mode while it was idle, and by cycles where the temperature fell. It is now sampled at every real heat or cool start (ignoring starts within 2 minutes of a setpoint or mode change), kept as the median of the last 15, and shown as "1.4°F below setpoint" (cool: "above setpoint"). Values learned before this version are cleared and re-learn within a day or two, using 1.5°F meanwhile; a thermostat that only reports whole degrees is marked as accurate to about half a degree (judged from its actual readings, so one that reports tenths is not), and a thermostat that briefly flickers between heating and idle is not counted twice. A mode change while the thermostat says it is idle no longer starts a heating or cooling measurement, which also stops those false runs from skewing the learned heating and cooling rates. The new value is the base the planned remote-sensor control (#1194) will use. Also for developers: `tools/thermal_replay.py` uses the same rules (so a backfill cannot restore the old value) and reads only the new `indoor_primary` chart_log field (never the bedroom sensor swapped in overnight), so older logs give no backfill and the value re-learns live, and both simulators can model a thermostat that starts and stops at different points.

## [0.8.35] — 2026-11-02

- Fix #1212: when Climate Advisor gives up on a fan start or stop it had held back for the 5-minute fan switching limit (because you turned the fan on or off yourself, a door or window pause ended, every window closed, or it changed its mind), the whole-house fan card no longer keeps saying "(on pending …)" or "(off pending …)", and a later, unrelated fan start or stop is no longer logged as "applying deferred activation" or "applying deferred exit" hours afterwards. A start it still means to make, such as restarting the fan after your fan pause ends while a window is open, is kept and applied as before. No fan or heating/cooling decision changes.

## [0.8.34] — 2026-11-02

- Fix #1240: switching the thermostat to heat or cool no longer counts as heating or cooling time when the thermostat itself says it is idle. Before, a day where the thermostat sat in heat mode without heating and was then switched off showed hours of "HVAC Runtime" that never happened (one zone showed 361 minutes on a day with no heating at all). Those minutes also went into the average on the compliance card, the "high runtime on mild days" suggestion, the AI reports, the time-of-use summary and the thermal-learning warning. Real heating and cooling are counted exactly as before, including on thermostats that do not report whether they are running. A heating or cooling run on a thermostat that reports only its fan now also stops counting when the thermostat goes idle, instead of counting until you switch it off. The same applies to fan-only mode.

## [0.8.33] — 2026-11-02

- Fix #1204: in a whole-house-fan home, when you turn the fan on and then set the heat or AC, Climate Advisor stops the fan for your newer change (as before) and now also ends your fan override at that moment, so the fan card no longer says "off (manual override)" for a fan that is off. Before, it kept saying so for 3 hours or more with Manual Change Pause set to 0, and about 25 minutes past the fan run's own end with a pause. If your heat or AC change turns out to be the same as Climate Advisor's own plan and is not kept as an override, the leftover pause now ends quietly instead of being logged as an error. The same now holds when Climate Advisor's whole-house-fan safety check is what stops the fan for your heat or AC, for example a change made while Climate Advisor is still starting up and has not yet registered it, where the fan card used to keep saying "off (manual override)" until the fan's own pause ended (hours with a remote timer).
- Fix #1204 (household promise checker): in a thermostat-blower home, switching the blower on after a thermostat setpoint change is no longer reported as Climate Advisor ending your setpoint change early. Your setpoint stays protected until the later of the two pauses ends (unchanged behaviour), and the checker now follows that, while still reporting Climate Advisor changing your setpoint inside that time or a blower pause that ends before your setpoint's own pause would have.
- Fix #1213 (test harness only, nothing changes at home): the real-Home-Assistant test house no longer stores an empty fan entity for homes without a separate fan, matching what setup really saves.
- Docs #1200: a whole-house fan needs at least one door or window sensor. Without one Climate Advisor cannot tell an open house from a closed one, so it cannot keep the fan off in a closed-up house or keep the heating and cooling off while a window is open, and if the fan ignores one of its stop commands it can mistake its own earlier start of the fan for you turning it on and then switch its own heating or cooling off while the fan keeps running. Setup still warns and lets you continue, but that setup is not supported. Nothing else changed: with at least one sensor this situation is already handled safely.

## [0.8.32] — 2026-11-01

- Fix #1227: a door or window you open for less than its delay (10 minutes by default) now never pauses the heating or cooling, starts the fan or sends a message, even when one of Climate Advisor's own short pauses happens to end while it is open. Each door and window is judged on its own delay, so a window that has been open for hours still counts as open while another door is still within its delay. Before, such a pause ending was treated as if the door had been open past its delay: in a thermostat-blower home the thermostat went from cool to Off, the blower ran for about 5 minutes after the door closed and cooling came back about 7 minutes after you had opened it. A door or window that stays open past the delay is handled as before. The same delay is now respected where ventilation ends with a window open.
- Fix #1225: in a thermostat-blower home, when Climate Advisor expects the fan to take over from a quiet pause but the blower cannot start (for example the heat-only or cool-only fan setting, your own fan-off pause, or a fan that ignored the command), you now get the "HVAC paused" message instead of silence. The "close the windows" message is no longer sent while you are away or on vacation, and it can be sent again for every new ventilation session however the last one ended. Ventilation that ends with a window still open no longer records a mode to restore, so a slow thermostat cannot bring back cooling you did not want when the window closes. With every window shut, a ventilation tail no longer switches the thermostat Off.
- Fix #1226: the activity report no longer says a fan may still be running under your control after you turned it off yourself. Also removed a sentence from the 0.8.31 notes that contradicted the later change that an automatic pause never holds an open window, and updated comments that still named the deleted `_nat_vent_may_reactivate` gate.

## [0.8.31] — 2026-11-01

- Fix #1142: when a window or door has been open past its delay, Climate Advisor now makes one decision about ventilating or pausing, instead of several places that could disagree. On a hot evening where the fan can help, it starts the fan straight away rather than sending an "HVAC paused" message and then starting the fan seconds later. A routine check (bedtime, wake-up and the like) that has to pause for an open window no longer announces a pause when the fan is about to take over.
- Fix #1142 (thermostat-blower setting): the heating and cooling no longer run while a window is open for ventilation. Ventilation switches the thermostat off and runs the blower; if the house still gets warmer than your comfort limit you get one message saying to close the windows (the air conditioning will not run into an open window). When ventilation ends while a window is still open (outdoor air warmed up, the house cooled to your comfort floor, or the away limit was reached) the thermostat is switched off at that moment instead of up to 30 minutes later, and closing the window restores it in one step without flipping modes. Away from home, starting ventilation no longer sets the cooling below your away setback. The same fixes apply to the whole-house fan: ending ventilation at your comfort floor or the away limit with a window open no longer turns the heating or cooling on into it.
- Fix #1142 (short automatic pauses): a window left open past its delay is no longer ignored while one of Climate Advisor's own short automatic pauses is running (for example the 5 minutes after a window closes). It is handled the same as at any other time: the fan starts if it can help, otherwise the heating and cooling are paused. Only a pause that comes from your own thermostat change or the dashboard Resume button still holds off the pause.
- Fix #1142 (thermostat-blower setting, away): while a window is open for ventilation, the regular 30-minute check no longer sets the away or vacation heating/cooling back on; the away setting is applied when the window closes.
- Fix #1142 (dashboard): the "Next Automation" card only announces natural ventilation when Climate Advisor will actually start it (it now also counts the gentler "soft start", and no longer promises a start that a forecast heat spike or a too-low house temperature would stop), and the chart no longer shows the air conditioning switching on during planned blower ventilation.

## [0.8.30] — 2026-11-01

- Fix #1216: if you change the thermostat twice within one grace period (for example Cool, then a few minutes later Off), your second change now wins. It is confirmed after the usual confirmation wait and gets its own grace period. Before, Climate Advisor threw it away, usually at its next update and otherwise when the first change's grace period ended, and went back to its own plan as if you had not made the second change. If a window is open while your second change is still waiting to be confirmed, the change keeps running until it is confirmed, like any other manual change, and Climate Advisor pauses heating or cooling for the window when its grace period ends.

## [0.8.29] — 2026-11-01

- Fix #1215: **flash the updated QuietCool firmware first** (the one whose fan entity follows the remote's real on/off state), then install this version. With every window closed, a running whole-house fan is now stopped with a single off command and Climate Advisor waits for the fan to really stop, instead of re-sending commands that restarted it (29 restarts in 2 minutes on 2026-11-01). Heating or cooling comes back only after the fan has stayed off for about 6 seconds. A remote timer button you press soon after Climate Advisor stopped the fan is honoured (a 1 hour press gives 1 hour, not the 180 minute default). If the fan cannot be stopped because the old firmware does not report remote starts, Climate Advisor now logs a warning and sends you a notification instead of silently retrying. With a separate fan power sensor, Climate Advisor now ignores the fan controller's own on/off corrections (for example when a start never produced power) instead of mistaking them for you switching the fan, so they no longer start a fan-off pause or a manual-override period; only the power sensor and your remote buttons count as you. If the fan cannot be stopped (old firmware, or every off command is lost), the AC stays off for as long as the fan runs and you are alerted, instead of the AC starting beside a running fan about six minutes later. Known limit: if one off command is lost, the retry goes out at about 20 seconds and the fan stops at about 36 to 40 seconds, longer than the 30 second goal, because of the fan controller's measured 15 second power-reading delay. If you press off on the remote during the 5 second off-then-on that restarts a fan whose switch reads on while it is really stopped, the restart is cancelled and your fan-off pause starts, so Climate Advisor does not switch the fan back on. A window opened within 20 seconds of you pressing the remote still pauses heating or cooling, and starting the fan from HomeKit or the Home Assistant app is no longer mistaken for a stuck switch and briefly cycled off and on. The sealed-house promise (P9) also now reports the real length of a run (177 s, not 87 s) and can no longer miss a short run that was only sampled once.

## [0.8.28] — 2026-11-01

- Fix #1205: switching off a fan now always keeps it off for the fan-off pause, including a fan Climate Advisor took over or restarted after your earlier manual fan-on (the whole-house fan, or the thermostat blower with the HVAC-fan setting). Before, Climate Advisor treated that switch-off as the end of your earlier manual session and started no pause, so with a window open and cool air outside it could switch the fan back on within minutes. Climate Advisor always knows how a run should end (a timer you picked on the remote ends on schedule; with no timer it applies its default timer and then stops the fan or keeps it as its own run), so any other switch-off is you, and the pause applies. The Activity Record now says so (for example "you turned off the fan Climate Advisor took over from your earlier manual fan-on (started 14:05); holding the fan off") instead of calling it another manual override. The pause also holds when the house is warmer than your comfort ceiling: Climate Advisor's "cool it down anyway" exception (Fix #134) applies only to graces Climate Advisor started itself (for example after it stopped the fan at your comfort floor), never to the pause after you switched the fan off. Before, with the house above your comfort ceiling, a window open and cooler air outside, the fan you had just switched off came back within about four minutes. Climate Advisor also refuses any of its own fan starts (including the window-cooling start) while that pause runs. The Activity Record's wording is now also corrected when you press the fan on again or pick a remote timer on a run Climate Advisor restarted (it no longer says Climate Advisor restarted it after your grace ended). The window-cooling status no longer claims ventilation is running while your pause keeps the fan off, and it starts the fan on its own once the pause ends if the house still needs it. The fan also stays off for the whole pause even if you then change the thermostat (set it to Off, cool or heat): that is a separate request and does not cancel the pause. Likewise a fan run you started yourself (for example with a remote timer) keeps running to its own end when you change the thermostat, instead of being cut short when the thermostat change's pause ends. The dashboard now has an "End Fan-Off Pause" button for a fan-off pause that is still running after a thermostat change replaced its timer, and the two cancel buttons each end only their own side: the fan card's cancel ends the fan pause or fan run and leaves your thermostat change alone, and the thermostat cancel ends the thermostat change and leaves the fan alone. Unchanged: a timer you picked ending on schedule starts no pause, and when the pause ends with a window still open Climate Advisor may start the fan again, which the Activity Record shows.

## [0.8.27] — 2026-11-01

- Fix #1211: the daily briefing only talks about windows when outside air actually helps. On a mild day whose forecast high stays under your comfort floor it no longer says "windows day", no longer tells you to open windows to warm the house for free, and no longer says "the HVAC is off, no energy impact" while the thermostat is holding your comfort band. The header now reads "Comfort band 68-74" (with "(windows day)" added only on a real windows day), and a forecast just under your floor says outside air may help later in the afternoon. Warm days now use your own comfort ceiling, not the default, and a forecast with no low temperature no longer produces window advice or trains the forecast-bias learning. Away or on vacation you get no window advice. The briefing no longer promises things Climate Advisor never did (bumping the heat around 7 PM, banking extra warmth, easing back at midday), and it stops quoting a made-up "bring the heater back on below X" number. The briefing follows the forecast's windows answer for the day (and is rewritten if that answer changes during the day); the dashboard's Next User Action card follows the live outdoor and indoor readings, so for part of a day (a cold house on a cool morning) the card can say to keep windows closed while the briefing still lists them as the day's plan. Days where the live check vetoed windows all day are no longer counted as windows days in the window-compliance statistics.
- Fix #1211 (door and window): if you open a window during the planned window time, Climate Advisor now starts the fan (or pauses the heating and cooling if the fan cannot help) as soon as the door/window delay is up. Before, it waited for its next regular check, which in one test was about 14 minutes with the AC cooling into the open window. A window you leave open when the planned window time ends, or when it stops being a good time to open windows, is now paused promptly instead of at the next 30-minute check. Cool mornings are judged by which way the outside air moves your house (a cold house needs warmer air, a hot one cooler air) rather than only by how cold it is outside.
- Fix #1211 (developer-facing): the developer test suite can now run in parallel (set `CA_UNIT_WORKERS`). The simulated-day checks now fill in any day detail a scenario does not state from Climate Advisor's own day classification instead of fixed placeholder numbers, and keep a scenario's learned thermal model across coordinator refreshes.

## [0.8.26] — 2026-11-01

- Fix #1193 (test coverage only, nothing changes in how Climate Advisor behaves): the simulated-day checks that watch natural ventilation and the away setback now also run with an HVAC fan and with a whole-house fan set up, so they cover the installs where the fan can actually run. They had been reduced to "paused" checks for installs without a fan. The test scenarios themselves were also tightened: they now describe days the way Climate Advisor classifies them, the grace-period and restart checks confirm what actually happens (including that a Home Assistant restart clears a manual override), and two newly written scenarios track known problems (#1208, #1209). The test harness also had a gap: when it fed a new outdoor temperature to a simulated day it told only the automation engine, not the coordinator, so a pending "outdoor air is now warmer, stop ventilating" decision was wiped and landed about 3 minutes late. It now gives both the same reading, as the real system does, and that scenario checks the stop at 10:00 again. The same fix covers the economizer and fan-startup checks, the predicted indoor-temperature curve and the hourly forecast. A new scenario also covers leaving home while a window has the heating/cooling paused (no fan installed): the away setback is held off instead of being applied over the pause.

## [0.8.25] — 2026-11-01

- Test tooling #1179 (no change to how Climate Advisor behaves at home): the randomly generated test days now check the rule "the whole-house fan and the heating/cooling never run together, and your newest action wins" at the same 30-second tolerance the real system uses (they forgave 5 minutes before), no longer exercise the unsupported "both" fan setting, and add the cases the rule was never tried on: you turn the heat or AC on after the fan, 1-3 seconds after Climate Advisor's own pause, the AC already running when you start the fan, and a press of the thermostat's own blower under each supported fan setting.

## [0.8.24] — 2026-11-01

- Fix #1195: with the HVAC-fan setting, if you close the windows within 5 minutes of Climate Advisor starting the blower for fresh air, the blower now stops by itself once those 5 minutes are up. Before, it ran on (and Status kept saying natural ventilation) behind closed windows, sometimes overnight.
- Fix #1196: with a restricted thermostat blower, a start that Climate Advisor was not allowed to make no longer counts as a fan change. When you turn the blower off after Climate Advisor started it, the usual 30-minute pause now applies, and Climate Advisor no longer switches it back on 5 minutes later.

## [0.8.23] — 2026-11-01

- Fix #1186 (developer-facing, no behavior change): unit tests no longer depend on run order. The `homeassistant.util.dt` test stub is now one real, timezone-aware module, tests freeze the clock with a `frozen_now` fixture instead of import-time assignments, and CI runs each changed test file on its own.

## [0.8.22] — 2026-11-01

- Fix #1197: with a whole-house fan set up, switching your thermostat's own blower on or off is now left alone. Climate Advisor no longer treats it as a fan override or starts a grace period for it.
- Fix #1172: with the HVAC-fan setting, turning the thermostat blower on no longer stops an open window from pausing the heating or cooling. After the door/window delay (10 minutes by default) the heat or cooling pauses as it should, and your blower keeps running.
- Fix #1170: with the HVAC-fan setting, a blower override you made before a Home Assistant restart still ends when you switch the blower off afterwards.
- Fix #1178: when Climate Advisor stops the whole-house fan because the heating or cooling was turned on after it, the notification now says so, instead of wrongly saying the fan waits for a window to open. A whole-house fan that briefly drops off the network and reconnects is no longer counted as you turning it on when Climate Advisor decides whether the fan or the heating/cooling was the newer choice.
- Fix #1198: when your whole-house fan's remote receiver briefly drops off the network and reconnects, Climate Advisor no longer mistakes the old button press it reports on reconnecting for a new one. Your heating is no longer switched off for 3 hours over a fan that never ran, and a remote press only counts as taking over the fan when the fan actually turns on.
- Fix #1201: if you switch a fan off and then leave a window open, the heating or cooling now pauses after the door/window delay (10 minutes by default), as it does for any open window. Climate Advisor still won't restart the fan you just switched off.

## [0.8.21] — 2026-11-01

- Fix #1158: if a window or door is open and you turn the heat or cooling on at the thermostat (for example while the whole-house fan is running), Climate Advisor no longer switches it off again on its next check, and no longer drops it ten minutes later when it happens to match the day's plan (heat on a cold day, cooling on a hot day). Your change stays as you set it, and the whole-house fan stops because your newest action wins. A press of yours that is still being confirmed also survives the fan's own pause ending. That includes the case where the fan missed Climate Advisor's first off command and its pause was then ended by the stuck-pause check.
## [0.8.20] — 2026-11-01

- Fix #1140: if you have no fan set up, or the fan does not take the command, opening a window now pauses heating and cooling like any other open window. Before, Climate Advisor called it natural ventilation and left the system running. The Activity Report no longer says a fan turned on when it did not.
- Fix #1140 (follow-up): a second window opening while natural ventilation is already running no longer ends that session when the fan cannot take the command right then (it was just cycled off, the fan stopped answering, or the 5-minute fan-switching limit applies). Before, the session was dropped without being wound down, so once every window closed the thermostat could stay Off. Closing the windows now restores your heating or cooling.
- Fix #1138: the "forecast peak" and "floor coming soon" checks that decide whether natural ventilation is worth starting now apply every time Climate Advisor considers starting it (window just opened, window still open after a pause, grace period ended), not only when the window first opens. Before, the next refresh could start the fan right after it had been skipped.
- Fix #1141: when natural ventilation ends with a window still open, the window pause is now recorded only after the fan has actually stopped. If the fan's off command is held back by the 5-minute fan-switching limit, Climate Advisor no longer shows "ventilating" and "paused for the window" at the same time. With the windows closed, it likewise waits for the fan to stop before restoring heating/cooling and starting the grace period.
- Fix #1183: restarting Home Assistant (an update, a deploy, a manual restart) no longer sends a false "entities aren't responding" email about your whole-house fan, and Climate Advisor no longer sends a thermostat command that fails while Home Assistant shuts down. Once Home Assistant starts stopping, Climate Advisor stops commanding and alerting; it still records that the restart was clean.

## [0.8.19] — 2026-11-01

- Fix #1143: when a window or door opens while your heating or cooling is running and Climate Advisor turns it off for the window, it now remembers that it interrupted a running cycle, including after the automatic grace period ends with the window still open. Before, it noted the system as already off, so when the outdoor air later became suitable for natural ventilation the fan was started by the idle-open path, which does not clear the window pause, and the pause stayed on while the fan ran. Now the paused path runs, which clears the pause as it starts the fan.

## [0.8.17] — 2026-11-01

- Fix #1165: if you turn the thermostat Off while a window is open and then close the window, Climate Advisor no longer turns heating or cooling back on over your Off. Your Off stays until your manual-change pause ends.
- Fix #1157: if natural ventilation ends with a window still open (thermostat Off) and you change the temperature on the thermostat, closing the window now starts heating or cooling at your temperature instead of leaving the thermostat Off until your manual-change pause ends. This includes mild days, where Climate Advisor picks heating or cooling from your comfort range and the current indoor temperature.

## [0.8.16] — 2026-11-01

- Fix #1156: a change you made on the thermostat is no longer dropped, and heating or cooling is no longer switched off over it, when an unrelated waiting period (for example the few minutes after a window closes) runs out while a window is open again. Your own change's pause still ends the normal way.
- Fix #1154: Cancel Override now works on a thermostat change that is still waiting for its confirmation, instead of saying there is nothing to cancel.
- Fix #1135: saving settings or reloading Climate Advisor no longer leaves a stale thermostat check running a few seconds later.

## [0.8.15] — 2026-11-01

- Fix #1130: turning the whole-house fan on or off at the wall no longer gets undone by Climate Advisor's own status refresh. Your switch-on is recorded as your choice before anything else runs, so the fan keeps running, and your switch-off starts its pause before anything can start the fan again. A sealed house still stops the fan, as before.
- Fix #1181, #1177, #1176: if a door or window sensor stops responding while its window is open and Climate Advisor has paused heating or cooling, the pause now stays until that sensor reports again or you change the thermostat; before, the silent sensor was read as "closed" and heating or cooling came back on into the open window. Climate Advisor now tells you, on a notification and on the dashboard, when a door or window sensor stops responding and what it is doing about it, one sensor at a time (a second sensor failing while the first is still out is announced too), and the Doors/Windows tile no longer says "all closed" while a sensor cannot be read. If the thermostat itself stops responding while the whole-house fan is running, the notification and dashboard now say Climate Advisor cannot check that the fan and heating or cooling are never on together until the thermostat responds. The whole-house fan safety stop, the household-promise check and the early-cooling guard now all treat a silent sensor the same way, and early cooling also switches on when the fan cannot run because a sensor has been silent for over a minute. After Climate Advisor stops the whole-house fan on a closed-up house, heating or cooling now starts again only once the fan reads off (for a fan whose state cannot be read, after a short re-check), instead of in the same instant. Heating or cooling is also not switched back on when the whole-house fan stops while a door or window reads open, or its sensor last read open and has stopped responding.

## [0.8.14] — 2026-11-01

- Fix #1180: if you turn your thermostat's fan to On for air circulation, Climate Advisor no longer switches it back to Auto when it turns heating or cooling off (for example when a door or window opens, or on a mild day). The fan keeps running until you turn it off. Once your manual-change period ends, the next time Climate Advisor turns heating or cooling off it sets the fan back to Auto, as before.

## [0.8.12] — 2026-10-31

- Fix #1144: the whole-house fan is now switched off within 30 seconds if it is running while every door and window is closed, even when you turned it on from the wall switch, HomeKit or the RF remote (a fan that ran for about 55 minutes on a sealed house on 2026-10-30 prompted this). Climate Advisor itself will also never start the whole-house fan on a sealed house, and the hourly minimum-runtime fan cycle runs a whole-house fan only while a window or door is open. The fan and the heat or AC are mutually exclusive: if you turn the heat or AC on after the fan, the fan stops; if you turn the fan on after the AC, the AC is turned off. With automation switched off (observe-only), Climate Advisor sends no command to the fan; it sends one notification per episode telling you the fan is running on a closed-up house. Setup and Settings now warn when a whole-house fan has no door/window sensors (the sealed-house rule cannot apply) or no fan state feedback (Climate Advisor cannot see or stop a fan it did not start), and refuse a fan that another Climate Advisor zone already controls.

## [0.8.11] — 2026-10-31

- Fix #1163: switching on your thermostat's own fan for air circulation no longer turns your heating or cooling off on a home that also has a whole-house fan. Only the whole-house fan does that.
- Fix #1164: switching your thermostat's own fan from On back to Auto no longer cancels a whole-house fan you started with its remote timer (and the reverse). A change you made that is still waiting for confirmation also stays pending when you switch on the thermostat fan.

## [0.8.10] — 2026-10-31

- Fix #1133: if you change the thermostat (with "Manual Change Pause" set to 0 minutes) and a window is opened later, Climate Advisor no longer switches your heating or cooling off over your change. It stays as you set it until you, Cancel Override, away mode or a restart ends it. Where there is a grace period, an open window still pauses heating or cooling when the grace ends. This replaces the 0.8.3 behaviour for a window opened over a grace-less manual change (the pause is no longer needed there).
- Fix #1148: opening a window while your manual heat or cool change is still protected no longer makes Climate Advisor pause it a few minutes before the protection ends, even when the air outside would have allowed natural ventilation.
- Fix #1147: if you turn the thermostat off while natural ventilation is running and then close the window, Climate Advisor no longer turns the air conditioning back on over your change.
- Fix #1131: if you raise or lower the temperature while a door or window has paused heating or cooling, closing the door now resumes heating or cooling at your temperature instead of Climate Advisor's.
- Fix #1146: when you change only the temperature (and the mode already matches the day's plan), Climate Advisor now protects that change for the full manual-change period and shows the grace period on the Status card.
- Fix #1133 (follow-up): changing only the temperature while the whole-house fan is running is now ignored (the fan keeps running, nothing is turned on into the open window, and it is not treated as a manual change). Changing the mode, or turning the fan off, still ends the fan session.
- Fix #1133 (follow-up): your newest manual change always wins and replaces the previous one. Turning the whole-house fan on replaces a heating or cooling change you made just before it (it is no longer half-remembered and then confirmed as "off"); when you turn the fan off Climate Advisor ends its hold and continues its own plan, and when Climate Advisor itself stops the fan it also puts back the mode the fan paused. Switching on your thermostat's own fan for air circulation does not replace a heating or cooling change. A failing notification service can no longer leave heating or cooling switched off after a door or window pause, and a late echo of Climate Advisor's own thermostat command is no longer mistaken for a change you made.
- Internal (#1152): removed a dead diagnostic copy of the override/grace state machine from the coordinator (its FSM tracker, feeds and the `test_startup_coalesce_shadow_fsm.py` test file that only exercised it).

## [0.8.9] — 2026-10-31

- Fix #1159: if you switch the thermostat Off on a mild day, Climate Advisor now keeps it off for your manual-change pause, the same as on hot or cold days, instead of switching heating or cooling back on within half an hour.
- Fix #1136: the Next User Action card now judges the room against the comfort range your thermostat is actually holding. At night it uses your sleep range, so it no longer tells you to act at 66°F when your sleep range is 64–72°F, and it now speaks up at 73°F when that is above your sleep ceiling.
- Fix #1094: with Prefer savings on, the Next User Action card no longer suggests cooling or heating while the house is still inside the wider range the thermostat is deliberately holding (for example 75–77°F). It now uses the same range as the chart and the briefing.
- Fix #1093: with Prefer savings on, Climate Advisor holds the same cooling limit on every day. On a warm "AC off" day it now waits until the house is forecast to pass your savings ceiling (for example 77°F, not 75°F) before starting the AC early, holds that ceiling, and the morning briefing quotes that number. Homes with a whole-house fan now also get this early cooling when every monitored door and window is confirmed closed, because the fan can't run on a closed-up house. With any window open, a window sensor offline or unreadable, or no window sensors set up, nothing changes.
- Fix #1120: the Activity Record's thermostat-change rows show the comfort range the thermostat is holding at that moment. After a skipped wake-up or bedtime (for example because you had changed the thermostat yourself) that is the range for the current time of day, not last night's or yesterday's. During an overnight pre-cool, every row (the pre-cool switch itself, a change you make, a door or window pause) shows the lowered cooling limit Climate Advisor actually set, until the wake-up or another setting replaces it.
- Internal #1153: each household-promise miss found by the nightly test runs now records how it happened (the command and its reason, the pause or override state, whether a window was open, and the code version), and a known miss can only be waived against an open issue with an expiry date. Nothing you see in Home Assistant changes.

## [0.8.8] — 2026-10-31

- Fix #1149: right after the AC has cooled the house, a thermostat you switched Off (or one in heat/cool auto mode, or one that just came back online) is no longer switched to heat for a shallow dip under your comfort minimum. Climate Advisor keeps the cooling side armed (the AC stays idle because the house is below your maximum) until the recency window passes or the house drops more than your tolerance below the minimum, and then it heats. Likewise, right after the furnace has run, a slight overshoot just above your maximum no longer starts the AC. The natural side for the day (heating on a cool or cold day, cooling on a hot or warm day) is never delayed, and if neither side ran recently nothing changes.

## [0.8.5] — 2026-10-31

- Internal #1150, #1151: the household-promise checks no longer report two false alarms found by the nightly generated-day runs. A normal furnace restart after an earlier heat run is no longer called "heat started right after the AC", and one reversal of your manual change is reported once rather than twice (and no longer says "0 min before your manual change was due to end" when that change had no end). These checks only note misses; nothing you see on the thermostat changes.

## [0.8.3] — 2026-10-31

- Fix #1132: when a window opens while you have a manual thermostat change in effect, Climate Advisor now records the pause, so closing the window restores your heating or cooling instead of leaving it off. A pause is no longer dropped when the whole-house fan command could not run, and a leftover "mode before pause" can no longer switch heating or cooling back on at a later window close.
- Docs (#1139): during the planned window period heating and cooling are already off by plan, so no separate window pause is recorded; natural ventilation still runs.

## [0.8.2] — 2026-10-30

- Feat #1128: Climate Advisor now quietly checks its own behaviour against a set of household promises (for example, it never undoes your manual thermostat change early, never runs the AC while the whole-house fan runs, never touches your equipment while automation is off). A missed promise is only noted, not alerted: the AI Investigator shows it as a "Noted, not alerted" line and the diagnostics report counts how often each promise was missed. The dashboard's Debug tab shows a "Household Promises Missed" line (only when something was missed). The whole-house-fan/AC alert is unchanged.

## [0.8.1] — 2026-10-28

- Fix #1119: if you turn heat or cool on at the thermostat while a door or window is open, Climate Advisor now keeps your setting for the full grace period it announced. Previously the morning wake-up (and bedtime, pre-cool or time-of-use pre-conditioning) could switch it off within minutes. The 5-minute re-check could also wrongly report "automation agrees", end your grace early and switch it off again. If the door is still open when the grace ends, heating or cooling pauses then, as documented. If "Manual Change Pause" is set to 0 minutes, your change stays until you or something else ends it.
- Changed (#1119): wake-up, bedtime and pre-cool now wait while Climate Advisor is still confirming a thermostat change you just made, instead of replacing it. The Activity Log shows "skipped -- override_confirm_pending".
- Fix #1108: with automation switched off (observe-only), Climate Advisor no longer touches your equipment. It won't turn off a thermostat fan it had left on, won't switch the thermostat mode or leave the setpoint a degree off after a rejected change, and won't send an "off" signal to a whole-house fan. The Activity Log now says "Fan left as-is: observe-only mode" instead of claiming a fan was released, and no longer shows a setpoint nudge that never happened.
- Fix #1107: the Comfort Score no longer counts your planned sleep and away temperatures as discomfort. Time only counts against the score when the house is outside the target range Climate Advisor was holding at that moment (the band shown on the chart). Expect the score to rise if you use setbacks. Older days keep their old values and age out of the 14-day window within two weeks. The "comfort violations" suggestion no longer suggests weaker setbacks just because setbacks happened.
- Fix #1110: after a settings save, a Repairs fix or a weather auto-repair, the Activity Log and AI reports now say "Climate Advisor zone reloaded (settings applied / repair)". They no longer claim Home Assistant restarted.
- Fix #1121: a single brief thermostat error (for example a Nest cloud hiccup) no longer puts a red "Thermostat commands are failing" warning on the Status card. The warning now appears only after failures have lasted 5 minutes, never while the thermostat already shows the requested mode or you're controlling it yourself, and it clears as soon as a retry succeeds.
- Fix #1109: Climate Advisor's own thermostat commands now carry an identifying Home Assistant context, and the debug log records the context of each thermostat change, so a disputed change can be traced. This doesn't change how Climate Advisor decides anything.
- Fix #1113: a state save or learned observation started just before a settings save now finishes before the zone reloads, so it can't be lost.
- Fix #1116: the weather Repairs fix reloads the zone through Home Assistant's recommended method. You won't notice any difference.
- Tests (#1117): the simulation harness now handles Home Assistant times the way Home Assistant does, so automated tests reach the regular 30-minute fan, natural-ventilation and comfort checks they used to skip.

## [0.8.0] — 2026-10-27

- **Requires Home Assistant 2026.3 or newer.** Climate Advisor now targets Python 3.14, which Home Assistant has used since 2026.3. Older Home Assistant versions can no longer load it.
- Fix #1102: saving Climate Advisor settings no longer leaves a hidden old copy running in the background. That copy could turn the whole-house fan back on after you turned it off and then report that you had turned it on. A fan-off grace period you just started now also survives a settings save.

## [0.7.107] — 2026-10-26

All changes below affect only the HVAC system's own blower (furnace/AC fan), with fan control set to "HVAC fan" or "disabled" (and the HVAC side of "both"). Whole-house fans are not changed.

- Fix #1104: when your thermostat runs its own blower (for example an Ecobee fan-minutes-per-hour cycle, or the blower tail after heating or cooling), Climate Advisor no longer takes it over, tries to stop it, re-sends your setpoint, or starts a grace period. It records the blower starting and stopping in the Activity Report and the Fan card shows "running (thermostat)". With fan control disabled, manual fan changes at the thermostat are recorded only. A blower Climate Advisor left on after you switched fan control to disabled is released once on the next restart, and a stale "fan on" flag is cleared quietly.
- Fix #1103: with the "HVAC fan" setting, Climate Advisor's own hourly blower circulation run is no longer cut short by the open-window cooling rules, so it runs its full time without a grace period.
- Observability: new Activity Report rows for thermostat blower started/stopped, fan ownership cleanup and fan released after a configuration change, plus a "grace_churn" incident when the same automation grace starts three or more times in an hour.

## [0.7.106] — 2026-10-11

- Fix #1095: when automation holds the whole-house fan back (for example during a grace period after you turned the fan off), the log and Status card now say why and when it ends, and a new End Grace Period button lets you end it without resuming.

## [0.7.105] — 2026-10-11

- Fix #1091: with Prefer savings on, the daily briefing now quotes the wider comfort range the thermostat actually holds (for example Cool at 77 instead of 75) instead of the plain range.

## [0.7.104] — 2026-10-11

- Fix #1087: with Prefer savings on, the chart's target band (and the predicted indoor line built on it) now shows the wider comfort range the thermostat is actually holding.
- Fix #1088: on vacation, the daily briefing's HVAC line now shows the temperature the thermostat is really set to, including the extra vacation setback.

## [0.7.103] — 2026-10-11

- Fix #1080: while you are Away or on Vacation during a time-of-use window, the dashboard's "CA target" note, incident records, comfort-violation checks and manual-override matching now use the same widened comfort range the thermostat is actually holding, instead of the narrower normal setback.

## [0.7.102] — 2026-10-11

- Fix #1077: the downloaded control-quality summary now separates holds near a comfort edge from real overshoots, so the deepest-overshoot figure is no longer diluted by edge-margin holds. (Holds recorded before this update show no figure for up to a week.)

## [0.7.101] — 2026-10-11

- Fix #1067: on a cool morning the chart's predicted indoor temperature now rises toward your comfort floor (as the thermostat will) instead of drifting below it. On a mild day that starts cold, the later afternoon prediction is correspondingly a little warmer, so the ceiling guard may start cooling sooner.
- Fix #1076: on warming or cooling trend days the Away and Vacation band on the chart now matches the setback the thermostat actually holds.

## [0.7.100] — 2026-10-11

- Fix #1075: documented and tested what happens when the thermostat drops offline and comes back (comfort is restored on the first temperature reading if the house is outside the range, otherwise at the next 30-minute check). No behaviour change.

## [0.7.99] — 2026-10-11

- Fix #1068: after the house cooled to your comfort floor (or warmed to the ceiling) with a window open, closing the window now brings heating or cooling back right away instead of leaving the thermostat off until the next check.
- Fix #1054: incident records created by the automation now show the comfort range that was actually in force (sleep, away, savings) instead of always the daytime numbers.

## [0.7.98] — 2026-10-11

- Fix #1073: after the heater or AC has just run (or you changed the thermostat yourself), a small overshoot past your comfort range no longer flips the thermostat to the opposite mode. A time-of-use pre-cool can no longer be followed by the furnace starting at the beginning of the peak-price window, and your own manual cooling or heating is left alone. A deeper miss still switches at once, and a day's natural side (cooling on a hot day, heating on a cold day) is never delayed.
- Fix #1073: the five "Deadband" settings (hot, warm, mild, cool, cold) again mean how far past a comfort edge the house may go, right after the opposite mode ran, before the opposite mode is switched on (hot and cold 5 degrees, the others 2). The distance at which the thermostat pre-arms the nearer side is now a fixed 2 degrees and is no longer one of these settings.
- Fix #1073: every real thermostat mode change and every hold now appears in the activity record with its reason, and the downloaded control-quality summary now reports how often a hold happened and whether the house recovered without the opposite mode running.
- Fix #1070: after a door or window closes, a fan stops, or you return home, the thermostat is restored to the setpoint for the current sleep, away or savings range instead of the plain comfort range, and a thermostat change you make on a mild or warm day is now recognized correctly.
- Fix #1071: a small overshoot after a time-of-use pre-cool or pre-heat no longer starts the opposite mode at the start of the high-price window.

## [0.7.97] — 2026-10-11

- Fix #1066: on a cool morning the thermostat now heats as soon as the house is near the bottom of your comfort range, instead of sitting in cool mode below it. The system now guards whichever side of the comfort range the house is closer to and switches in the middle of the range, so a restart, a door or window closing, or a fan stopping no longer flips a working heater to cool (or the reverse on a hot day).
- Fix #1066: the downloaded logs and diagnostics now include a short control-quality summary (time the thermostat was on the wrong side of your comfort range, how often it switched, heating and cooling run times, and how accurate the temperature predictions are) so we can see how well this works in every home.
- Fix #1066: away and vacation homes that fall below their setback floor now heat instead of staying in cool, and hot and cold days no longer carry the old 5 degree extra tolerance before the thermostat switches sides (the switch margin is now at most one third of your comfort range, 2 degrees on a 68-74 range). Time-of-use pre-cooling or pre-heating is left alone while it is banking.

## [0.7.96] — 2026-10-11

- Fix #1062: the diagnostics download and the diagnostics log dump no longer contain your GitHub token. If you shared either from an earlier version, revoke and recreate the token.
- Fix #1063: Celsius households now see setback depth and the comfort deadbands in °C on the dashboard Settings tab, matching the options screen.

## [0.7.95] — 2026-10-11

- Fix #1061: every setting in the setup and options screens now has a clear name (no more raw names like temp_unit), the unit is shown once instead of twice, and Celsius households see setback depth and comfort deadbands in °C. Setup now asks only the essentials (timing delays, advanced fan options, the welcome-home period and the sleep sensor are in Settings with the same defaults), asks whether to send the daily briefing, and a zone can be renamed in Core Settings.

## [0.7.94] — 2026-10-10

- Fix #1048 (part 2 of 2, #1050): if the house stays more than 1 °F outside the comfort band you are using for 3 hours and the heating or cooling has not run, you now get one push notification (no email), a Status line and an Activity Log entry, then a reminder every 12 hours and a note when it clears. It stays quiet while you have manual control, a door or window is open, the thermostat is offline or cannot do the needed mode, or the house is within Climate Advisor's own comfort tolerance.
- Fix #1048: Celsius households now see Celsius everywhere — the Activity Log wording ("outdoor 23.9°C > threshold…", sleep and comfort bands), the Settings tab and the comfort-range sensor attributes, the Target Temperature sensor, the pre-heat amount, suggestions and the AI reports. Records of thermostat changes you made are now stored in the right unit, so the "you usually raise it by about 1°C" suggestion is correct. Existing history recorded before this release is left as is; the 14-day override suggestion may briefly mix old and new records.
- Fix #1048: arriving home while you have a manual change (even an unconfirmed one) or a door or window is open no longer forces the comfort temperature; the push says comfort will resume once it clears, and leaving home cancels an unconfirmed change and applies the setback.
- Fix #1048: after a Home Assistant restart the Activity Log no longer fills with dozens of identical "all sensors closed" lines.
- Fix #1048: a thermostat setpoint written seconds before bedtime no longer delays the sleep setpoint by up to 30 minutes.
- Fix #1048: if a fan switch silently ignores Climate Advisor's "on" command, Climate Advisor now notices within about 10 minutes, releases the AC, retries once and then stops trying, instead of suppressing the AC indefinitely.
- Internal (#1048): shared helpers replace several copies of the display conversion, offline-sensor rule, open-window rule, override-confirm decision and background notify/reminder logic. No change to what you see.

## [0.7.93] — 2026-10-10

- Fix #1048 (part 1 of 2, #1049): Climate Advisor now switches your thermostat to Heat or Cool itself before asking for a temperature. Before, on thermostats such as Sensi and ecobee that ignore the mode sent along with a temperature, the thermostat could stay Off for days while the Activity Log said "heat applied". If the thermostat still doesn't follow, you now get one warning in the Activity Log and a line on the Status tab (and a note when it recovers), and failed commands are reported once with the reason. A thermostat coming back from offline is no longer mistaken for you turning it off. Note: a deliberate "Off" is no longer permanent — on mild days Climate Advisor turns it back on at the next cycle, and on other days after the one-hour hands-off period.
- Fix #1048: the Activity Log no longer says a comfort band, pre-cool or time-of-use step was applied when nothing was sent; it says whether the command was sent, blocked, in test mode or failed.
- Fix #1048: the diagnostics download now shows what your thermostat supports, what Climate Advisor last asked it to do and what happened (identifying details are redacted).
- Fix #1048: Celsius households — Tomorrow's Plan now shows the real forecast (16.3°C / 11.0°C, not 61.4°C / 51.8°C), and reopening the settings no longer shows 18.00000000004 or refuses to save.

## [0.7.92] — 2026-10-09

- Fix #1045: a whole-house fan you turned on yourself now keeps running through a Home Assistant restart for the rest of its manual-override period. Before, a restart a few minutes after you switched the fan on made Climate Advisor forget it, and it switched the fan off again (or took it over as free cooling and stopped it soon after). The Activity Log now marks an override that was kept across a restart.

## [0.7.91] — 2026-10-09

- Fix #1037: if your indoor temperature sensor stops reporting while the whole-house fan (or free-cooling fan) is running — for example overnight — Climate Advisor now tells you straight away that the fan is running without a temperature reading, and turns a Climate Advisor-started ventilation fan off if the sensor has not come back after about 30 minutes, so the house is not left overcooling. A fan you started yourself (or with its remote) is never turned off by this; you just get the alert. You also get a message when the sensor is back, and the Fan card and Activity Log show each step.

## [0.7.90] — 2026-10-09

- Fix #1035: while your indoor temperature sensor is down, Climate Advisor no longer learns from fake 0 °F readings that could skew its learned heating and cooling rates. A heating or cooling session that starts during an outage is skipped and recorded in the learning-health log as "Indoor sensor was unavailable".
- Fix #1036: if the thermostat drops out right after you arrive home, the welcome-home step no longer fails partway through; it uses the temperature it actually based its decision on.
- Fix #1038: on Celsius installs, the indoor temperature shown in Activity Log rows written by the automation engine (override detected, comfort band applied, occupancy setback and restore, free-cooling manual-override exit) is now correct instead of wildly off (21.5 °C used to show as -5.8 °C).
- Internal (#1039): the chart's predicted-indoor line is now covered by tests of the real code instead of a copy, and a misleading debug message about it was corrected. No change to what you see.

## [0.7.89] — 2026-10-09

- Feat #1033: if your indoor temperature sensor stops working (unavailable, missing, nonsense or out-of-range value, a climate entity with no reading, or a dedicated sensor that has stopped reporting for 12 hours) Climate Advisor now tells you. It pauses indoor-based decisions instead of acting on a frozen number, logs one warning (not one per check), adds an Activity Log row naming the reason, shows the problem next to Indoor Temp Source on the Settings tab, and logs and records when the sensor recovers. A failing bedroom sleep sensor is noted the same way while the primary sensor keeps being used.

## [0.7.88] — 2026-10-09

- Fix #1032: choosing an outdoor (or indoor) temperature sensor in Settings now actually uses it. Picking the sensor switches the source to match, switching back to the weather service or clearing the sensor reverts cleanly, and a contradictory choice is rejected with a message instead of being silently ignored. The outdoor reading on the Status tab now follows the sensor within seconds instead of up to 30 minutes. If the sensor stops working (unavailable, nonsense or out-of-range value, or no update for 6 hours) Climate Advisor falls back to the weather service and says so in the Activity Log and Settings tab, then logs when the sensor recovers. Settings now shows which sensor is selected.

## [0.7.87] — 2026-10-07

- Fix #1029: the Activity Log now shows when a grace period or fan override is cancelled early (e.g. by the bedtime or wake-up routine), with the reason and how much time was left.

## [0.7.86] — 2026-10-06

- Fix #1023: a new install on a Home Assistant set to Celsius now pre-selects Celsius on the temperature unit step instead of Fahrenheit; existing installs are unchanged.

## [0.7.85] — 2026-10-06

- Fix #1021: Climate Advisor now logs a warning when its temperature unit setting differs from Home Assistant's unit system (log-only, no change for matching setups).
- Fix #1020: Climate Advisor now logs a warning when a configured temperature sensor (outdoor, indoor or sleep indoor) reports a different unit than Climate Advisor is set to (log-only, no change for matching setups).

## [0.7.84] — 2026-10-06

- Fix #1018: the thermostat-unit check now compares against the unit you configured instead of always assuming Fahrenheit, so a Celsius setup can no longer get a false "assumes Fahrenheit" error (no change for Fahrenheit setups).

## [0.7.83] — 2026-10-06

- Fix #1015: changing Climate Advisor's temperature unit (for example Celsius to Fahrenheit and back) no longer leaves wrong Forecast Low/High values and day trend on screen until midnight; the same-day readings are discarded when the new unit takes effect, so these recover straight away (an already-written morning briefing may keep showing the old wording until the next one). Climate Advisor now also logs a warning when your weather provider reports in a different unit than Climate Advisor is set to, and when readings from today override the provider's forecast by more than 20°F, to make this kind of problem easy to spot. Chart history and learning data recorded while the unit was wrong are not corrected.

## [0.7.82] — 2026-10-05

- Fix #1015: on Celsius installs the Temperature Forecast chart now shows the past comfort-band and Predicted Outdoor in °C instead of mixing in Fahrenheit numbers, and automation decisions that depend on the weather forecast (natural ventilation, the ceiling guard, the Next Automation card) now compare consistent units. Earlier Predicted Outdoor history recorded before this fix is not corrected and fades out of the chart as it ages.
- Fix #1016: the daily briefing refresh now keeps the automation's copy of the weather forecast in step with the rest of Climate Advisor, instead of leaving it stale until the next regular update.
- **Behaviour change (Celsius installs):** natural-ventilation and ceiling decisions and the Next Automation card now use the correct forecast values, so they may start acting (or timing) differently than before. Fahrenheit installs are unchanged.

## [0.7.81] — 2026-09-29

- Fix #1012: the Status tab card previously labeled "Compliance" is now labeled "Comfort Score" to match what it actually measures.

## [0.7.80] — 2026-09-29

- Fix #1007: turning off the whole-house fan (or any other manual grace period) now stays honored — an internal housekeeping check (like the physical-drift-correction backstop) can no longer silently cut your quiet period short and reactivate the fan early.

## [0.7.79] — 2026-09-29

- Fix #1009: thermal learning no longer discards every AC/heating cycle's observation just because the thermostat runs its normal brief fan-only pulse right after the compressor stops — CA now tolerates that short pulse instead of treating it as fan contamination.

## [0.7.78] — 2026-09-29

- Fix #1006: turning off the whole-house fan now stays honored across a Climate Advisor restart/deploy that happens to land during the 3-hour cooldown — the fan no longer silently turns itself back on a few minutes later with no memory of your action.

## [0.7.77] — 2026-09-29

- Fix #1001: removed two sensors made redundant by the unified target-temperature sensor (Issue #998) — the nat-vent-only target sensor and the "target source" sensor. If you have automations or a dashboard referencing `sensor.climate_advisor_nat_vent_target_temp` or `sensor.climate_advisor_target_source`, switch them to `sensor.climate_advisor_target_temperature`, which is always populated regardless of which mechanism (HVAC, whole-house fan, or passive) is active.

## [0.7.76] — 2026-09-28

- Feat #1000: every zone's Climate Advisor entities now group under their own device in Settings → Devices & Services, named after the zone (e.g. "Zone 1", "Simulated 2") — makes it possible to tell at a glance which zone an entity belongs to on multi-zone installs, instead of every zone showing identically-named entities.

## [0.7.75] — 2026-09-28

- Feat #998: added a sensor showing the temperature the house is actually being aimed at right now, no matter which mechanism (thermostat, whole-house fan, or just the passive comfort band) is responsible — it always has a value instead of going blank whenever HVAC happens to be off.

## [0.7.74] — 2026-09-28

- Fix #996: the whole-house fan now reliably turns back on during an active natural-ventilation session, even if the thermostat's temperature sensor stops reporting changes for a while.

## [0.7.73] — 2026-09-28

- Feat #993: added a sensor showing the temperature Climate Advisor is actively targeting during natural ventilation, so external displays and automations can show the real live target instead of a stale HVAC setpoint.

## [0.7.72] — 2026-09-27

- Fix #988: HVAC-fan-only installs now get the same stale-flag self-healing and accurate manual-override/nat-vent display that whole-house-fan installs already had — a stuck internal fan flag on an HVAC-fan-only config no longer requires a restart or a thermostat state-change event to clear itself, and the dashboard's HVAC Fan card no longer shows a stale value during a manual override or mid-nat-vent-session.

## [0.7.71] — 2026-09-27

- Fix #986: fixed a bug where Climate Advisor's own scheduled fan-only ventilation could be misread as real AC/heat runtime by the thermal-learning model, opening a fake observation and inflating the reported HVAC runtime with no real cooling/heating behind it. Also corrected the thermal-learning watchdog's log message, which pointed to a log line that was never actually written.

## [0.7.70] — 2026-09-27

- Fix #984: HVAC-fan-only setups no longer get a phantom "natural ventilation ended" log entry and 5-minute grace period on every ordinary blower cycle.

## [0.7.69] — 2026-09-27

- Fix #982: when Climate Advisor runs your thermostat's own fan for scheduled ventilation (compressor off), the temperature chart no longer shows that window as an AC cooling/heating period — it now shows correctly on the Vent line instead.

## [0.7.68] — 2026-09-25

- Fix #978: after a restart, the door/window pause status now correctly waits for the normal 5-minute startup check instead of occasionally firing an extra warning and re-pause a minute or two early.

## [0.7.67] — 2026-09-25

- Fix #976: The AI Investigator's log report now shows a zone's actual name (e.g. "Zone 1") instead of its internal ID (e.g. "01KM12CQSGFV91EPEJXSHZ5Y1K") when labeling which zone a warning came from.

## [0.7.66] — 2026-09-25

- Internal: consolidated 12 independent hand-rolled copies of the `hvac_action` active-value check (across `coordinator.py`, `automation.py`, `ai_skills_context.py`, and `invariant_watchdog.py`) into a single shared `hvac_action.py` module, following the existing `fan_status.py` pattern. No occupant-facing behavior change — confirmed via full test suite and all golden simulation scenarios. (#969)

## [0.7.65] — 2026-09-25

- Fix #973: the Activity Record report (and its Copy/Download/GitHub-issue-body actions) now shows a short line with your Climate Advisor version and your thermostat's current settings, the same info already added to other reports last release.

## [0.7.64] — 2026-09-25

- Fix #968: fan control now works correctly on thermostats without a literal on/off fan setting (e.g. auto/low/medium/high speeds) — this was causing repeated false "fan running without permission" log churn. Every activity report and log download now includes your thermostat's live settings and the app version, so support requests no longer need a manual back-and-forth to find out what your thermostat reports.

## [0.7.63] — 2026-09-25

- Fix #970: The Status card's "using sleep sensor" note no longer claims the sensor is in the bedroom when it may not be.

## [0.7.62] — 2026-09-22

- Fix #964: on installs with a separate bedroom/sleep-window indoor sensor configured, overnight nat-vent fan cycling now reacts to and reads from that sensor correctly, instead of intermittently using the hallway thermostat's reading.

## [0.7.61] — 2026-09-21

- Internal: removed dead exit-chain fields left over from Issue #959's PROACTIVE_FLOOR removal (no occupant-facing behavior change) and corrected a misleading code comment. (#960)

## [0.7.60] — 2026-09-21

- Fix #959: Whole-house-fan natural-ventilation sessions overnight now cycle near their intended target temperature instead of settling at the bare comfort floor — removed a predictive mechanism that was ending sessions early on a forecast, when the existing reactive cycling and safety checks already handle it correctly.

## [0.7.59] — 2026-09-21

- Fix #957: the Activity Report and AI Activity Summary now show whole-house-fan (WHF) on/off transitions as "WHF: off->on"/"WHF: on->off" instead of HVAC-thermostat-fan phrasing ("auto->on"/"on->auto") that a WHF has no concept of — WHF off transitions were always being logged, they just read as unrecognizable jargon.

## [0.7.58] — 2026-09-20

- Fix #955: a whole-house-fan cycle-off during natural ventilation no longer briefly shows as an external/untracked fan running-then-stopping in the Activity Report.

## [0.7.57] — 2026-09-21

- Fix #952: the whole-house fan dashboard status no longer flickers between "active" and "active (unconfirmed)" during normal nat-vent cycling, and the Activity Report no longer logs spurious repeat "fan activated" entries for one continuous nat-vent session.

## [0.7.56] — 2026-09-20

- Fix #949: the Activity Report now correctly shows the whole-house fan turning off, not just on; a briefly-unavailable bedroom sensor no longer logs identically to a real persistent outage.

## [0.7.55] — 2026-09-20

- Fix #948: Morning briefing no longer claims HVAC warmed the house when thermal mass alone did it, and no longer suggests reopening windows at a nonsensical time (e.g. noon labeled "evening") from a false pre-peak forecast reading.

## [0.7.54] — 2026-09-19

- Fix #940: on a Warm or Mild day, the daily briefing could tell you to reopen your windows before the time it told you to close them — nonsense text that undermined trust in the briefing's other guidance. This also closes the underlying mechanism that produced it, which affected all day types, not just Warm/Mild. Also corrects the fix_history record for Issue #878, which had incorrectly claimed this was already fixed for all three day types.

## [0.7.53] — 2026-09-19

- Fix #936: the Activity Report and dashboard status no longer claim a nat-vent or economizer fan command happened immediately when it was actually deferred by the 5-minute anti-cycling limiter — covering the nat-vent cycler, away-mode ceiling exit, AC-escalation, and both economizer activation and deactivation.

## [0.7.52] — 2026-09-19

- Fix #935: the system can no longer believe the whole-house fan is running and free-cooling the home when the "turn on" command was actually still pending (deferred by the 5-minute anti-cycling cooldown). Previously this could leave the home warming up unprotected for an extended stretch while the system's own status said cooling was active. The system now only marks a nat-vent session active once the fan command actually goes through, which lets its existing retry logic try again on the next cycle.

## [0.7.51] — 2026-09-19

- Fix #934: the Activity Report will no longer show a "switched to active cooling" entry for a whole-house-fan-stop command that was actually still pending (deferred by the 5-minute anti-cycling cooldown) — it now only logs the switch once the fan command actually executes, or stays quiet if it already reported the same brief delay a moment earlier.

## [0.7.50] — 2026-09-19

- Fix #931: the whole-house fan can no longer get stuck running for hours past when it should have stopped. Previously, if the fan's stop command was briefly delayed by the 5-minute anti-cycling safety cooldown, the system could mark the pause as done anyway and stop retrying — one night this let the fan keep pulling in cold outside air for 2.5 extra hours, dropping the bedroom to 65.1°F, almost a full degree below the overnight floor. The system now keeps retrying the stop command on every check until it actually succeeds.

## [0.7.49] — 2026-09-18

- Fix #929: the dashboard Debug tab, REST engine-status API, and AI Investigator now correctly show fan-assisted ventilation learning (k_vent_fan) as active once enough data has been collected, instead of always reporting it as not yet active.

## [0.7.48] — 2026-09-18

- Fix #925: the AI Investigator's "Activity Summary" now actually renders live as the report streams in — a second, independent section-name list in the frontend was missed by the previous fix, so its content was silently dropped until the next section header arrived. Software-update lines now state the version number (e.g. "updated to version 0.7.48") instead of a vague "a software update", and fan-timer activity now states the timer's duration both when it's set and when it expires, instead of dropping that context.

## [0.7.47] — 2026-09-18

- Fix #925: the AI Investigator's "Activity Summary" now appears immediately when a report finishes generating live, instead of only after you click away and reopen it from history — and it's now a genuinely condensed, plain-English account of what happened, grouped by activity period, instead of the same technical rows just reformatted as bullet points.

## [0.7.46] — 2026-09-18

- Fix #922: the rare "panel registration skipped" log warning now shows which zone it came from instead of an unattributable "unknown zone" — no change to when or why it fires.

## [0.7.45] — 2026-09-18

- Feat #920: AI Investigator reports now open with a plain-English "Activity Summary" of what actually happened, instead of a jargon-heavy AI-written overview — and a default "Investigate" run is now faster and quieter, pulling in only current-state and recent-activity data unless you check the new "Deep investigation" box for the full scan (config, known fixes, version history, GitHub issues). The Activity Record tab can now show a full week of events instead of stopping at 200.

## [0.7.44] — 2026-09-18

- Fix #918: comfort under/over-temp incident alerts no longer use a stale indoor reading left over from before your sleep/wake schedule switches sensors. Right around wake-up or bedtime, the incident detector could compare an already up-to-date comfort target against an indoor temperature reading from up to 30 minutes earlier — sometimes still reflecting the bedroom sensor used overnight even after the house had already warmed back up — producing a false or stale comfort alert.

## [0.7.43] — 2026-09-17

- Fix #913: Activity Report rows now use plain language instead of internal engineering terms (e.g. a routine door/window re-check no longer reads as a fresh open, and a purely internal diagnostic row no longer shows up as a confusing duplicate).
- Fix #912: a night where only the whole-house fan (or thermostat fan-only mode) ran no longer shows up in your activity report as hours of heating or cooling. Fan-only runtime is now tracked and reported separately from true heat/cool runtime, and the "thermal learning found no observations" warning no longer fires on fan-only-only nights.

## [0.7.42] — 2026-09-17

- Fix #911: fixed a bug where, on a multi-zone install, a warning or temperature from a different zone (including a dev/test "Simulated" zone) could occasionally appear in another zone's AI Investigator report, labeled "unknown zone" — this could make it look like something happened in your home that didn't. Every scheduled check (morning wake-up, bedtime, end-of-day, pre-cool, door/window, occupancy, thermostat, and fan changes) and every dashboard/API request now correctly attributes its own log messages to the zone that generated them.

## [0.7.41] — 2026-09-16

- Fix #903: fixed a bug where, on Celsius-unit installs, a temporary gap in the weather forecast data could crash Climate Advisor entirely and stop all automation until a restart. Also fixed several related issues on Celsius-unit installs: the temperature Climate Advisor asked the thermostat to hold could occasionally be wrong after the fan turned on or off or after a rejected setpoint, and the dashboard's target-temperature and natural-ventilation cycling-range numbers were shown in the wrong unit.

## [0.7.40] — 2026-09-16

- Feat #906: the Temperature Forecast chart's forecast curve, target band, and activity bars now extend to your weather provider's full multi-day forecast (e.g. ~6 days for met.no) instead of stopping after ~2 days, regardless of which range button you select.

## [0.7.39] — 2026-09-16

- Feat #899: Time-of-Use pre-conditioning now works while Away or Vacation, not just Home/Guest. Instead of banking to the far setback edge (wasteful for an empty home), it predicts how many degrees the house will drift during the high-cost window from the home's own passive thermal rate, then splits that (capped) amount in half: half becomes a precool/preheat depth before the window starts, half becomes a temporary widening of the setback edge for the window's duration. Precool/preheat stops precisely when the window begins (not up to 30 minutes late), with a log entry explaining whether the target was reached in time.

## [0.7.38] — 2026-09-16

- Fix #897: corrected inaccurate documentation and the in-app description of the "Prefer Savings Over Comfort" setting — no behavior change. The docs previously understated how many things that setting affects and described one part (the economizer) using outdated behavior; the in-app description mentioned an effect ("earlier setbacks") that didn't match any actual behavior.

## [0.7.37] — 2026-09-16

- Feat #895: you can now point Climate Advisor at a second temperature sensor in the room that matters most at night (usually the bedroom). While your sleep schedule is active, comfort decisions and the chart use that sensor instead of the main one; if it ever goes offline, Climate Advisor automatically falls back to the main sensor so nothing gets left in a bad state overnight. The thermal-learning model that predicts how your house heats and cools always keeps using the main sensor, since it describes the whole house, not just the bedroom.

## [0.7.36] — 2026-09-10

- Fix #887: no user-visible change. The dev-only thermostat simulator used for multi-zone testing was applying its configured swing/deadband only on HVAC turn-on, shutting off the instant indoor temperature reached setpoint instead of overshooting/undershooting by the configured amount — producing an unrealistic flat-spike temperature trace instead of a real hysteresis swing. Fixed to apply the deadband symmetrically on both turn-on and turn-off, and added a backward-compatible optional parameter to the shared ODE step function (default unchanged, only the simulator opts in) so the simulated temperature can actually reach the deadband edge instead of being clamped to the bare setpoint. A companion investigation used live production chart_log data to confirm the real (production) swing measurement shown on the dashboard is accurate and needed no change — see Issue #887 for the data.

## [0.7.35] — 2026-09-09

- Fix #885: on a multi-zone install, an automated action (disable automation, force reclassify, cancel override, etc.) sent without picking a zone now gets a clear "select a zone" error instead of silently applying to the wrong zone; the underlying warning also now records which request caused it.

## [0.7.34] — 2026-09-09

- Fix #882: a whole-house fan running under a manual RF-remote timer override now stops immediately when all monitored doors/windows close, instead of continuing to run against a sealed house until the timer happened to expire on its own.

## [0.7.33] — 2026-09-08

- Fix #878 (followup): a Hot-day window reopen time could be delayed for hours because it was being measured against the overnight pre-cool banking target (which can be significantly colder than the normal comfort setting) instead of the actual comfort ceiling — reopen guidance now reflects when outdoor genuinely gets cool enough to skip the AC, not how deep the night's own thermal-banking target happens to be. The reopen time also no longer claims a specific outdoor temperature threshold that was never actually the value gating it. Separately, the dashboard chart's forward-looking "windows recommended" indicator never showed a nat-vent opportunity on Hot days at all (only on Warm/Mild days) — it now correctly reflects Hot-day morning/evening window opportunities the same way the briefing text already did.

## [0.7.32] — 2026-09-08

- Fix #878 (followup): the previous fix for the Hot-day close/reopen contradiction introduced two further issues. A legitimate overnight window reopen (e.g. close at 7:00 PM, reopen at 2:00 AM the next morning) was being silently dropped from the briefing entirely, because the ordering check compared clock times without considering the date. Separately, when a briefing regenerates after the close condition is already true (e.g. an evening regeneration), the text could claim a stale future close time ("Close by 7:00 PM") hours after outdoor had actually crossed above indoor that morning — it now says the windows should be closed now instead. Both fixes apply to Hot, Warm, and Mild day briefings, and to the dashboard's "Next User Action" card.

## [0.7.31] — 2026-09-08

- Fix #878: Hot-day briefings no longer show a window reopen time before the close time (e.g. "Close by 6:00 PM / Open 5:00 PM+"), and no longer describe an afternoon/evening crossing as "this morning." Window guidance for all day types now resolves its close and reopen times together and checks them against each other before displaying either, and real forecast data now takes precedence over a coarse eligibility estimate when they'd otherwise disagree.

## [0.7.30] — 2026-09-07

- Fix #876: the daily briefing's window close/reopen times for Hot, Warm, and Mild days are now computed from the actual forecast (matching what Warm/Mild's close time already did) instead of Hot's close/reopen times being fixed clock hours unrelated to outdoor conditions. The morning open time is no longer shown since it carried no useful information.

## [0.7.29] — 2026-09-07

- Fix #874: quieted several routine HA log lines that were incorrectly logged as WARNING (whole-house-fan mode handoffs, door/window pause, next-action window advice, transient forecast hiccups), and fixed a bug where a manual whole-house-fan override's grace period could linger for a few minutes after bedtime or wake-up instead of clearing immediately.

## [0.7.28] — 2026-09-06

- Fix #869: the briefing/dashboard no longer flip-flops between contradictory window-close guidance (e.g. jumping between a 7:00 AM and 9:00 AM close time, or between "hold the heat in" and "before outdoor air warms past indoor") on a day where those two conditions are nearly tied — a new recommendation is now only shown once it holds steady for a bit, not on every noisy recompute. Also reworded the comfort-floor close reason, which previously read backwards on a warm day's cool-banking framing.

## [0.7.27] — 2026-09-06

- Fix #867: version bump only — the comfort-family reactive tick (#858) is now actually active on every day type it was supposed to cover from the start.

## [0.7.26] — 2026-09-05

- Internal: hardened two AI Investigator context builders (`_build_timing_correlations`, `_build_known_override_false_positives` in `ai_skills_context.py`) that previously scanned the entire unbounded event log with no time window on every context build. Both now apply the same `hours`/`now` time-window filtering as their sibling functions (Issue #432) and use a sort-once + `bisect` lookup instead of a nested comparison loop. No occupant-facing behavior change.

## [0.7.25] — 2026-09-05

- Fix #862: The dashboard's Target line now shows for past heat and cool cycles (it was silently blank the whole time due to a wrong attribute name), and it's now colored red while heating and blue while cooling.

## [0.7.24] — 2026-09-05

- Fix #860: The Status card no longer shows a different countdown than the Fan (WHF) card for the same whole-house-fan timer — Status now names the cause only, and the Fan card is the one place to see how long and when it ends. Also clearer wording for away/vacation pauses and a stuck-override state, and the Debug tab's override countdown is now accurate for multi-hour remote timers.

## [0.7.23] — 2026-09-05

- Fix #858: a comfort-family (heat/cool) switch at the floor or ceiling now happens within seconds of the temperature reading, instead of waiting up to 30 minutes for the next scheduled check. A confirmed live incident showed indoor temperature falling 6°F below the comfort floor before the automation caught up.

## [0.7.22] — 2026-09-05

- Fix #788: the briefing no longer tells you to reopen windows shortly after telling you to close them — that recommendation was never valid for a comfort-floor close. The earlier fix under this issue only corrected the reopen sentence's wording; the underlying `recovery_time` computation was still populated for a comfort-floor cutoff even though the "outdoor cools back below indoor" signal it reports on is already true at the moment of that cutoff.

## [0.7.21] — 2026-09-04

- Fix #587 (plus two related thermal-model calculation fixes, #851/#852): house-response and ventilation-loss estimates used in your predictions are now measurably more accurate — especially overnight ventilated-window and whole-house-fan measurements, which previously blended together and could overstate cooling by up to ~2x on some homes. The unused "fan-only" ventilation measurement (which required the fan running with windows closed — something whole-house-fan homes never actually do) has been retired. Known follow-up gaps tracked separately, not addressed in this round: #853 (a door/window sensor unrelated to a given zone can still trigger a ventilation measurement for that zone) and #854 (post-deploy monitoring of this change's convergence).

## [0.7.20] — 2026-09-04

- Fix #849: The Next Automation card no longer tells you to close or reopen windows — that instruction now lives only in Next User Action, where it belongs.

## [0.7.19] — 2026-09-04

- Fix #847: The daily briefing and the Next Automation status card now always agree on window-close time and reason on warm/mild days.

## [0.7.18] — 2026-09-04

- Fix #843: the house no longer sits several degrees below the comfort floor for hours after nat-vent/cooling ends with nothing else running. Heat now engages at the comfort boundary once nothing has cooled recently (default 2h), instead of waiting for a large breach that was never protecting against anything. Also removed a nat-vent savings-mode floor guard that force-committed heat while windows were still open, and closed a gap where the predictive ceiling guard could switch to cooling without respecting the same recency protection.

## [0.7.17] — 2026-09-04

- Fix #842: the five comfort deadband settings (Hot/Warm/Mild/Cool/Cold Days) in Advanced options now show proper names and descriptions instead of raw field names with no explanation — same class of gap as #837.

## [0.7.16] — 2026-09-03

- Fix #432: the Activity dashboard's time-window views (e.g. "last 12 hours") now return complete data instead of silently truncating during busy automation periods. Two compounding causes: the retained event history was capped by a fixed entry count with no regard for how much time those entries actually spanned (a busy day could shrink it to just a few hours), and several internal consumers sliced to the most recent 200 raw entries before applying the requested time window, which could drop in-window events on a non-chronological log. Retention is now time-based (7 days). API responses also report when the data available doesn't reach back as far as requested, instead of returning a confidently-rendered partial answer with no indication anything was missing.

## [0.7.15] — 2026-09-03

- Fix #837: the HVAC Fan Restriction dropdown (added in #835) now shows a proper "HVAC Fan Restriction" label and description in Settings instead of the raw field name with no explanation.

## [0.7.14] — 2026-09-03

- Feat #835: added a Heat/Cool/Both restriction option for the HVAC fan circulation feature, so households in humid climates can stop the blower from running (and raising indoor humidity off wet coils) shortly after an AC cooling cycle. Defaults to Both (no restriction, current behavior).

## [0.7.13] — 2026-09-03

- Fix #829: turning the whole-house fan on with no timer selected no longer risks a repeating overnight loop. That fan-on falls back to the configured default grace duration; when that grace expired while the fan was still physically running, Climate Advisor silently handed ownership to nat-vent with no record the run had ever been user-initiated — so the fan's eventual real off, however much later it arrived, was read as a brand-new unexplained override and restarted a full fresh multi-hour "leave the fan alone" period, over and over, each time it reactivated the fan on its own and it turned off again. The Activity Record now also narrates this closure explicitly instead of relabeling it a fresh manual action.

## [0.7.12] — 2026-09-03

- Fix #830: the dev-only "Simulated" test-zone thermostat used to validate multi-zone behavior was silently ignoring every heat/cool mode command sent alongside a setpoint, so its indoor temperature never actually responded no matter what the automation commanded. This made #821, #823, and #827 impossible to confirm as actually fixing anything against this zone even though each one's decision logic was correct the whole time — the automation was commanding heat correctly on every cycle, and the test fixture was silently discarding the mode change. Also added zone identifiers to key log lines (thermal trigger evaluation, next-action evaluation, classification, setpoint commands, comfort-family switching, HVAC-write-blocked warnings) so a multi-zone install's single combined HA log stream can be attributed to the correct zone instead of requiring cross-referencing by temperature values alone.

## [0.7.11] — 2026-09-02

- Fix #827: the comfort-floor/ceiling defense that still failed to reliably hold heat after #821 and #823 is now a single consolidated state machine instead of three separately-patched mechanisms (a day-type edge picker, a confidence-gated escalation fallback, and a separately-armed anti-flap timer). It no longer forgets its recovery margin between cycles — the saw-tooth pattern of a brief heat pulse followed by a blocked, cold stretch is gone — and it now defends the comfort floor on every day type and occupancy mode (previously an "off"-classified day, or a day where the forecast confidence briefly went stale, got no floor defense at all). A new day-type-scaled tolerance (2°F on mild/warm/cool days, 5°F on hot/cold days, configurable) means a transient dip or a deliberate manual override is tolerated before the system corrects — but the correction still fires regardless of cause once genuinely needed.

## [0.7.10] — 2026-09-02

- Fix #825: the Nat-Vent Soft-Start toggle in Settings now shows a proper label and description instead of the raw `nat_vent_soft_start_enabled` field name.

## [0.7.9] — 2026-09-02

- Fix #823: a zone sitting below its comfort floor on a cool-classified day now actually switches to heat instead of staying locked out indefinitely. The anti-flap lockout added in #821 was being re-armed by every routine reassertion of the same setpoint, so as long as the classification cadence stayed shorter than the lockout window, the lockout could never clear — the home could sit below its comfort floor for hours with the thermostat repeatedly confirming a cooling setpoint and never heating.

## [0.7.8] — 2026-09-02

- Fix #821: the comfort floor is now actively defended even when the day is classified for cooling, without causing rapid heat/cool or nat-vent cycling.
- Fix #697: closes a stale internal flag left set after a whole-house-fan comfort-floor exit, which could mislabel the next nat-vent session's status.
- Fix #699: a door or window opened right after a whole-house-fan exit no longer immediately restarts the fan against the same unmoved temperature reading.

## [0.7.7] — 2026-09-02

- Fix #817: on a multi-zone install, only one zone now sends the scheduled daily briefing push/email (pick which one in Settings > Notifications) instead of every zone sending its own separate copy of the same plan. The dashboard's Regenerate button refreshes what's on screen without sending a real notification — only the debug tab's Send Briefing button does that. The briefing's forecast and day classification no longer drift from an independent second fetch moments after the regular update cycle already ran.
- Closed #809 (dev-only mock thermostat + synthetic weather integrations, merged in v0.7.1 but never auto-closed), #633 and #639 (Block 5 FSM epic phases — merged and since fully graduated to production by #757).

## [0.7.6] — 2026-09-02

- Fix #817: the Status report's window/AC timing (Today's Strategy table, Next Automation card, and Next User Action card) was computed independently in three separate places and could disagree with itself — e.g. Next User Action still showing an old close time after the forecast changed. All three now read the exact same computed value, so they can no longer contradict each other, and the door/window pause behavior around window-close time now uses that same corrected time too.

## [0.7.5] — 2026-09-01

- Fix #818: the Status report no longer shows a nonsensical zero-width window recommendation like "Open 6:00 AM - 6:00 AM" — the close time now always reflects a moment after windows would actually open.

## [0.7.4] — 2026-09-01

- Fix #814: the Status report's Conditions card and Today's Strategy text now stay in sync with the live automation state, instead of sometimes showing a stale trend or forecast high left over from an earlier update cycle.
- Fix #815: Home Assistant's event loop no longer stalls briefly every time the AI subsystem initializes (on zone startup, or when testing/saving your Claude API key) — that work now happens off the main thread.
- Fix #816: the Debug tab now shows a plain-English description (e.g. "Thermostat's built-in sensor") for where indoor/outdoor temperature is read from, instead of the raw internal setting name.

## [0.7.3] — 2026-09-01

- Fix #813: the dashboard no longer guesses which zone to show on a brand-new browser or device's first visit to a multi-zone install, and the "Ambiguous zone selection" Repairs card no longer shows permanently on every multi-zone install — it only appears if an actual ambiguous zone resolution ever occurs.

## [0.7.2] — 2026-09-01

- Fix #812: the dashboard, weather/reload repair prompts, and AI Investigator reports now always act on the zone you're actually looking at instead of sometimes silently guessing which zone — and the dashboard no longer gets stuck if a saved zone selection becomes stale.

## [0.7.1] — 2026-09-01

- Fix #808: Adding a second zone that points at a thermostat you've already configured now shows a clear "already configured" message instead of silently creating a conflicting duplicate zone.

## [0.7.0] — 2026-09-01

- Feat #796: Climate Advisor now supports running two or more zones (thermostats) at once — each zone gets its own learning history, dashboard data, and settings, with a zone switcher on the dashboard when more than one zone is configured.

## [0.6.93] — 2026-09-01

- Fix #805: if your thermostat, weather source, a sensor, your whole-house fan, or another entity Climate Advisor depends on gets removed or stops responding, you'll now get a notification telling you which one and what to check — instead of Climate Advisor quietly running on stale data for hours with no warning.

## [0.6.92] — 2026-08-31

- Fix #802: the forecast chart's Target line and Vent/Windows activity bars no longer flicker or show near-total gaps into the future — they now forward-walk the same real nat-vent and ceiling-guard decision logic the live automation engine uses, including correctly predicting when an off-classified day would escalate to active cooling mid-day.

## [0.6.91] — 2026-08-31

- Fix #800: the forecast chart's Target line no longer draws a misleading flat line across stretches where nothing is actually setting a target (e.g. HVAC off, nat-vent not running) — it now shows a real gap instead.

## [0.6.90] — 2026-08-31

- Fix #790: the whole-house fan or HVAC fan-only mode could switch back on within seconds to minutes of being shut off for a legitimate reason (outdoor conditions changed while a window was open), because reconcile_fan_on_startup() — called by 2 event-driven triggers that can fire sub-minute — never checked or armed the 5-minute reactivation lockout every other fan-off path already respects.

## [0.6.89] — 2026-08-31

- Feat #797: TOU pre-conditioning's fallback lead time (used before your thermal model has learned your home's response rate) is now 45 minutes by default instead of 120, and configurable in Settings → Advanced.

## [0.6.88] — 2026-08-31

- Feat #794: the TOU Scheduler setup screen now shows one consistent "TOU Scheduler" title throughout, a compact collapsed day picker instead of an always-open checkbox list, and no longer wipes out what you typed in other fields when one field fails validation. The unused cost-tag choice is hidden. A savings schedule can now tell you when it's active even on a day it correctly decides not to act (e.g. windows already open, HVAC off) — the Status card and Activity Record now say so instead of showing nothing. The chart's overlay is now a single, bold "Target" line showing the real system target at any point in time — whatever the source (normal comfort-band operation, whole-house-fan/nat-vent cycling, or TOU pre-conditioning) — for both past and predicted-future hours, replacing two thinner, less accurate lines.
- Fix #514: the shaded Target Band on the chart now shows what your actual comfort target was at any past time, not today's live schedule re-applied backward over history.

## [0.6.87] — 2026-08-31

- Feat #786: Climate Advisor can now pre-cool or pre-heat automatically ahead of a scheduled high electricity-rate window, banking toward the comfort band's own floor or ceiling using the home's learned thermal response rate — no new temperature settings to configure. Up to 5 schedules (day-of-week and time-of-day, midnight-spanning windows handled correctly) are configurable from Settings → Options → Scheduler. Pre-conditioning never overrides an active or not-yet-confirmed manual thermostat change, and never runs the compressor while a monitored door/window is open or the whole-house fan is running — it defers automatically and resumes on the next cycle.

## [0.6.86] — 2026-08-31

- Fix #787: a brief network dropout on the whole-house fan's Wi-Fi module (confirmed via Home Assistant logs to be an ESPHome encryption-handshake error, not a real physical change) was being misread as someone manually turning the fan off and back on, starting a needless 3-hour "hands off" grace period each time. This produced a confusing overnight cascade of fan cycling and HVAC pausing/resuming. Climate Advisor now cross-checks the fan's own dedicated power-detection sensor (when configured) before treating an "unavailable" state as human action — a brief connectivity blip is now correctly ignored instead of triggering a false override.

## [0.6.85] — 2026-08-31

- Fix #788: warm-day briefings could tell you to reopen windows "when the evening air cools back down" at 8:00 AM, right after telling you to close them "to hold the heat in" at 7:00 AM — a regression from #535, which made the close sentence aware of why the cutoff happened (outdoor air rising vs. hitting your comfort floor) but never updated the reopen sentence to match. It now uses the same reason-aware wording. Also fixed: the grace-period heads-up after a manual HVAC override said "this morning" even when it could be regenerated and shown on the dashboard or API at any hour of the day.

## [0.6.84] — 2026-08-30

- No user-visible behavior change. Fix #585: automation.py logged routine, correctly-executed operations (setting the HVAC mode, writing a setpoint, accepting a manual thermostat override, activating/deactivating a fan) at WARNING — a holdover from Issue #37, which promoted them purely so they'd survive Home Assistant's default log level, not because they represented problems. These 19 log lines now log at INFO; WARNING is reserved for actual anomalies, guard-clamped/overridden writes, and safety-guard firings. Diagnostic visibility is unaffected: the dashboard's Activity Record tab and the AI Investigator's Activity Timeline read the automation event log directly, independent of Python log level.

## [0.6.83] — 2026-08-30

- Fix #586: the AI Investigator's thermal report could show two observation counts that look like they should match and don't (e.g. an all-time count of 24 next to a "0 committed" figure for the same category), with no explanation. The report now labels these explicitly as different scopes — an all-time cumulative counter vs. a 90-day-windowed, capped count — so a large gap reads as expected, not as lost data. A rejection count sitting exactly at its cap now displays as "100+ (capped)" instead of an exact "100".

## [0.6.82] — 2026-08-30

- Fix #583: The Manual Overrides panel no longer shows a contradictory count (e.g. "1 override" alongside "no overrides recorded"). The setpoint-override counter and its detail list are now updated together, so they can never disagree.

## [0.6.81] — 2026-08-30

- Fix #535: the briefing and dashboard's predicted window-close time for warm/mild days now also accounts for indoor reaching your comfort floor, not just outdoor air warming up — closing a latent gap where the predicted close time could show later than nat-vent would actually still be helping.

## [0.6.80] — 2026-08-29

- No user-visible behavior change. Documentation accuracy and readability pass covering `docs/`, `README.md`, and `CHANGELOG.md`: backfilled two missing changelog sections (0.5.48/0.5.49), corrected stale references to the shadow-engine/dual-engine migration infrastructure deleted in Phase 6 (issues #757–#770) across the Architecture Reference and all FSM lifecycle specs, fixed several numeric drifts (source file count, REST endpoint count, AI context-provider count) and two issue-number misattributions, converted the README's ASCII architecture diagram to a native Mermaid flowchart, and compacted dense prose throughout the FSM specs and computation reference for readability.

## [0.6.79] — 2026-08-29

- Fix #775: the whole-house fan could restart just 1°F above your comfort floor after already shutting off once — below the tighter comfort band it would have held if it had just kept running. Restarting now requires indoor to recover to the same point a continuously-running fan would already be cycling at, not the looser floor used for a brand-new activation. The fan's very first activation each day is unaffected.

## [0.6.78] — 2026-08-29

- Fix #774: turning off the whole-house fan while a manual override/grace period was protecting it could leave that override fully active for minutes afterward — suppressing natural ventilation and the AC/fan mutex exactly as if the fan were still running. Turning the fan off now ends the override immediately, matching what actually happened at the fan. Also fixed: the Activity Report could show a false "Fan stopped" line for a fan that never physically stopped, just got reclassified from untracked to override-tracked at restart.

## [0.6.77] — 2026-08-29

- Feat #702: no user-visible change. Shrinks const.py (was 710KB, mostly historical changelog data imported on every Home Assistant startup) by moving fix history to its own file, read only when actually needed. Reduces memory use on all installs, especially small hardware like a Raspberry Pi.

## [0.6.76] — 2026-08-29

- Fix #739: the whole-house fan could reactivate seconds after shutting off because indoor dropped below your comfort floor — pulling in cold outside air again and pushing the home right back under the floor it had just recovered from. The comfort-floor stop now waits out the same 5-minute cooldown every other stop reason already respects.

## [0.6.75] — 2026-08-29

- Fix #755: closes a gap where the whole-house fan (or HVAC fan) could briefly turn back on right after stopping because indoor cooled to your comfort floor. The fast, tick-level check that stops the fan at the floor now waits out the same 5-minute cooldown other stop reasons already respect, instead of letting the fan restart the moment indoor ticks up by even 1°F.

## [0.6.74] — 2026-08-27

- Feat #757: no user-visible change. Strangler-fig graduation Phase 6 Step 8 — collapses the dual-engine shadow-comparison shell. With every subsystem's legacy/FSM cutover flag already gone (Steps 1-7), the coordinator's two live AutomationEngine instances had become behaviorally identical, so the second (shadow) instance, its diagnostic sensor, its primary-switch entity, and the comparison plumbing between them are no longer needed. One internal safety detail: 8 call sites that fed the override/grace FSM as a side effect of the now-removed mirroring call were rewired to feed it directly, so that FSM keeps receiving the same events it always did. Also removed a dead historical-scenario tool mode whose only data source (the shadow-comparison diagnostic) no longer exists.

## [0.6.73] — 2026-08-23

- Feat #757: no user-visible change. Strangler-fig graduation Phase 6 Step 7 — removes the legacy (pre-FSM) classification code path, the final subsystem in the migration. The FSM-based ODE ceiling guard has been production-authoritative for weeks with zero corpus divergence, so the ~190-line legacy eligibility/dormancy/breach-scan/lead-time block and the differential-comparator scaffolding are no longer needed — no automation subsystem in Climate Advisor carries a legacy/FSM cutover flag anymore. No new production bugs were found.

## [0.6.72] — 2026-08-23

- Fix #764: at bedtime, if the whole-house fan was already running and doing useful free cooling (natural ventilation or the evening economizer), Climate Advisor could turn the fan off and start the AC compressor anyway — even right after its own activity log said the fan session would continue. Fixed: bedtime now leaves an active fan session alone in both places that could tear it down, matching what it already logs.

## [0.6.71] — 2026-08-23

- Feat #757: no user-visible change. Strangler-fig graduation Phase 6 Step 6 — removes the legacy (pre-FSM) occupancy dispatch code path. The FSM-based occupancy dispatch has been production-authoritative for weeks with zero corpus divergence, so the legacy inline branches in `handle_occupancy_away()`/`handle_occupancy_home()`/`handle_occupancy_vacation()` and the differential-comparator scaffolding are no longer needed. Unlike prior graduation steps, no new production bugs were found — the legacy and FSM paths were already behavior-identical.

## [0.6.70] — 2026-08-23

- Feat #757: no user-visible change. Strangler-fig graduation Phase 6 Step 5 — removes the legacy (pre-FSM) nat-vent code path. The FSM-based nat-vent dispatch has been production-authoritative for weeks with zero corpus divergence, so the 10 inline legacy call sites and the differential-comparator scaffolding are no longer needed.
- Fix #765: opening a door/window during an active manual-override grace period, with outdoor conditions favorable for free cooling, could stay suppressed by an unrelated overheat-exception rule instead of activating immediately as designed. Fixed.
- Fix #765: nat-vent exiting at the away-mode ceiling could immediately re-activate via the idle-open reactivation gate, flip-flopping in and out right at the ceiling boundary instead of staying settled and defeating the away-mode overheating guard the ceiling exists to enforce. Fixed — the away-ceiling exit now arms the same reactivation lockout every other exit reason already did. Both #765 fixes were latent design gaps in the FSM path since it was first built, invisible until this step made the path unconditional; no known live incident from either.

## [0.6.69] — 2026-08-23

- Feat #757: no user-visible change. Strangler-fig graduation Phase 6 Step 4 — removes the legacy (pre-FSM) door/window pause/grace code path. The FSM-based door/window dispatch has been production-authoritative for weeks with zero corpus divergence, so the old inline flag-write branch and its differential-comparator scaffolding are no longer needed.
- Fix #762: two FSM input builders defaulted an unconfigured fan_mode to "whole_house_fan" instead of the disabled default every other fan_mode read in the file uses, which could silently let a home with no whole-house fan configured skip a door/window pause it should have taken. Fixed.
- Fix #762: the choke-point guard that refuses to arm an active HVAC mode through an open window (`_apply_comfort_band()`) could, in a narrow timing window right after the whole-house fan was turned off manually, fail to mark the pause visible on the dashboard even though HVAC was correctly being held off. Fixed.
- Fix #762: after grace expired while paused mid-grace, a genuine nat-vent reactivation could be missed due to a stale pause flag. Fixed. All three #762 fixes were latent design gaps in the FSM path since it was first built, invisible until this step made the path unconditional; no known live incident from any of them.

## [0.6.68] — 2026-08-23

- Feat #757: no user-visible change. Strangler-fig graduation Phase 6 Step 3 — removes the legacy (pre-FSM) override/grace code path. The FSM-based override/grace dispatch has been production-authoritative for weeks with zero corpus divergence, so the old inline flag-write branch and its differential-comparator scaffolding are no longer needed.

## [0.6.67] — 2026-08-23

- Feat #757: Strangler-fig graduation Phase 6 Step 2 — removes the legacy (pre-FSM) fan/whole-house-fan code path. The FSM-based fan/WHF dispatch has been production-authoritative since Phase 5, so the 17 legacy closures and their differential-comparator scaffolding are no longer needed.
- Fix #759: the whole-house fan's fast, tick-level thermostatic stop check had been silently inert since Phase Fan/WHF went live — it never actually compared live indoor/outdoor temperatures, so the fan only stopped via the slower 30-minute cycle instead of immediately when conditions no longer favored it. Fixed; the fan now stops as promptly as originally intended.
- Fix #759: the whole-house fan's physical-drift self-correction was firing one backstop tick early (after ~5 minutes instead of the intended two consecutive ticks / ~10 minutes), reducing its protection against momentary sensor flaps. Fixed.
- Fix #759: restored a missing log line explaining why a too-soon fan on/off reversal was suppressed by the anti-flap rate limiter — the suppression itself was always working correctly, this only affects log visibility.

## [0.6.66] — 2026-08-23

- Feat #757: no user-visible change. Strangler-fig graduation Phase 6 Step 1 — removes the legacy (pre-FSM) economizer code path. The FSM-based economizer has been production-authoritative since Phase 5 with zero corpus divergence across weeks of live operation, so the old two-phase branch and its differential-comparator scaffolding are no longer needed.

## [0.6.65] — 2026-08-23

- Fix #696: closes a gap where the whole-house fan could briefly turn back on below your daytime comfort band shortly after shutting off at the comfort floor. The re-check that runs after a pause now properly waits out the same 5-minute cooldown other exit types already respect, instead of restarting the fan the moment indoor ticks up by even 1°F.

## [0.6.64] — 2026-08-22

- Feat #749: adds a hard-invariant watchdog that checks, every update cycle, whether the AC and the whole-house fan are ever physically running at the same time — a condition that should never happen. If it ever does, you'll see an immediate notification and a warning on the Status tab, even if the automation's own internal bookkeeping looks fine. Detects and alerts only — it never takes any action on its own.

## [0.6.63] — 2026-08-22

- Fix #748: the AC and the whole-house fan could end up running at the same time when a WHF session had been started via an RF remote timer and you then changed the thermostat mode by hand — the fan-off command silently never happened. Your most recent action now always wins: setting the thermostat while a remote-timer WHF session is active immediately turns the fan off, no matter how much time is left on the timer.

## [0.6.62] — 2026-08-22

- Feat #746: no user-visible change. Strangler-fig completion program Phase 5 (final subsystem extraction) — extracts the economizer's two-phase window-cooling logic into a differentially-validated lifecycle FSM. Zero divergence across the full 90-scenario test corpus and the 81-scenario golden suite. All 3 remaining monolithic subsystems named in the Strangler Fig Atlas are now extracted.

## [0.6.61] — 2026-08-22

- Feat #744: no user-visible change. Strangler-fig completion program Phase 4 — extracts occupancy dispatch (away/vacation/home transitions) into a differentially-validated FSM plus a new pure priority resolver for guest/vacation/home/away toggle logic. Zero divergence across the full 90-scenario test corpus and the 81-scenario golden suite.

## [0.6.60] — 2026-08-22

- Feat #742: no user-visible change. Strangler-fig completion program Phase 3 — extracts the daily classification decision pipeline (the hub every other automation subsystem's guard output flows through) into a differentially-validated FSM, including a ~190-line proactive-cooling escalation check that had never been pulled out of the main decision loop before. Zero divergence from current behavior across the full 90-scenario test corpus and the full 81-scenario golden suite.

## [0.6.59] — 2026-08-22

- Feat #738: no user-visible change. Strangler-fig completion program Phase 2 — a sustained live disagreement between the production automation engine and its shadow-engine comparison now automatically becomes a candidate regression-test scenario via the existing pending/golden review pipeline, instead of only a WARNING log line a human has to notice.

## [0.6.58] — 2026-08-22

- Feat #737: no user-visible change. Strangler-fig completion program Phase 1 — adds an automated static check catching two or more functions that independently reimplement the same decision gate before they drift apart. Validated against Issue #608: found the duplication claim was 2/3 already fixed and corrected the stale doc; found 2 additional real duplicate-gate instances and tracked all of them in the checker's enforced registry.

## [0.6.57] — 2026-08-22

- Fix #735: no user-visible change. Documentation and internal-consistency hygiene pass ahead of the strangler-fig completion program's next phases (classification/occupancy/economizer FSM extraction, then legacy-engine retirement) — corrected a stale fan_fsm.py docstring, fixed ~5,000-line-stale citations in docs/occupancy-dispatch-spec.md, and documented (via five-whys) why fan/WHF control is deliberately not yet registered with lifecycle_dispatcher.py.

## [0.6.56] — 2026-08-22

- Fix #733: after an HA restart, an already-favorable whole-house-fan natural-ventilation session could be silently cancelled a moment after Climate Advisor turned it on, leaving the fan running with no thermostatic oversight until the next scheduled check the following morning — the startup fan reconciliation now defers to a just-issued fan command instead of overriding it, and any orphaned backstop timer is cleaned up so oversight can never silently lapse.

## [0.6.55] — 2026-08-21

- Feat #731: no user-visible change. Continues the internal automation-engine refactor (fan/whole-house-fan control) with the same extract-and-shadow-validate pattern already applied to nat-vent, door/window, and override/grace — adds a shadow-diagnostic comparison axis so the fan/WHF FSM's agreement with production can be watched the same way the other three already are; see #594/#727/#729 for background.

## [0.6.54] — 2026-08-21

- Feat #729: simplifies the Shadow Engine Primary switch added in 0.6.53 down to the single control you actually use — the 3 separate nat-vent/door-window/override-grace FSM toggles are gone, replaced by one choice (legacy engine or FSM engine). Promoting now reloads the integration instead of swapping live, which closes a real gap where an in-progress timer (a grace period, a pending setpoint retry) could keep running against the wrong engine after a switch. Logs now record which engine issued each command, so it's provable after the fact.

## [0.6.53] — 2026-08-21

- Feat #727: the 3 nat-vent/door-window/override-grace FSM-authoritative switches now hold whatever state you last set them to across a Home Assistant restart, instead of always reverting to off. Also adds a new switch, Shadow Engine Primary, that lets you promote the diagnostic shadow engine to be the one actually operating your thermostat/fan — previously it could only compare its decisions against production, never act on them. Also persisted across restart, and instantly reversible.

## [0.6.52] — 2026-08-21

- Fix #724: no user-visible change. Closes a gap in the internal diagnostic that shadows automation decisions to verify safety-logic correctness — its copy of the whole-house-fan suppression state was never kept in sync, which could make the diagnostic falsely report a disagreement during completely normal overnight whole-house-fan use with a window open.

## [0.6.51] — 2026-08-21

- Fix #721/#722: no user-visible change. Closes the last two internal cross-checks left open by #717 — the door/window pause guard and the whole-house-fan/HVAC suppression tracker now both get the same audit trail as the rest of the safety logic. Also found and fixed two untracked fan-suppression release points that a prior investigation had missed.

## [0.6.50] — 2026-08-21

- Fix #717: no user-visible change. Wires the internal cross-check that lets the natural-ventilation, door/window, and manual-override safety logic confirm they're seeing the same events, into production for real — closes a piece of scaffolding that existed but was never connected. Every decision still comes from the same logic as before; this only makes the audit trail behind it real.

## [0.6.49] — 2026-08-21

- Fix #716: no user-visible change. The internal shadow-engine diagnostic that validates upcoming automation changes before they're allowed to affect real HVAC behavior wasn't tracking whether the whole-house/HVAC fan was on — so a related check could never meaningfully agree or disagree with production. It now does, closing a gap in the safety net that gates future automation changes; nothing about how the fan itself is controlled changed.

## [0.6.48] — 2026-08-21

- Fix #714: the whole-house fan and an active thermostat mode (cool/heat) can no longer run at the same time. If you manually change the thermostat mode while free cooling is running, the fan now stops immediately instead of continuing to cycle in the background, and it won't silently turn your thermostat back off anymore if it happens to reactivate while your manual change is still in effect.

## [0.6.47] — 2026-08-21

- Fix #711: closes a gap where an active whole-house-fan free-cooling session that was already running when you wake up wasn't re-checked against the daytime comfort band until whatever the next unrelated check happened to be — up to 5 minutes later. If indoor drifted below the graceful cycle-off point in that window, the fan could end up cycling off and back on again shortly after, instead of cycling off smoothly right at wake-up.

## [0.6.46] — 2026-08-20

- Fix #706: closes a gap where, if you opt into the nat-vent state-machine engine, it could lose track of an active manual override in two ways: not recognizing one was already in effect, and — in rare timing cases — briefly overwriting a fan override that started while a decision was in flight. Also teaches it the existing rule that free cooling should keep running during a protected period if the house is genuinely overheating. No change unless you've opted in.
- Fix #707: no user-visible change. After certain restarts with an active whole-house-fan remote timer, a diagnostic comparison (not any real fan/HVAC decision) could report a false disagreement for several minutes. Purely a live-verification signal fix.
- Fix #708: closes a gap where, if you opt into the nat-vent state-machine engine, one specific moment — deciding whether to resume free cooling right after a grace period ends — was still always decided by the old code regardless of that setting. No change unless you've opted in.
- Fix #709: closes a gap where, if you opt into the door/window state-machine engine, two of its eight decision points didn't actually change your grace-period status the way the setting implied, and a rare zero-length-grace configuration could leave a phantom grace period reported that never cleared on its own. No change unless you've opted in.

## [0.6.45] — 2026-08-20

- Fix #684: no user-visible change. A diagnostic-only comparison that checks whether the nat-vent state-machine engine (still not authoritative over any real decision unless you've opted in) agrees with production used a fixed 5-minute reactivation cooldown instead of your actually configured value, when they differ. Only affects installs that changed the reactivation lockout from its default — no change to any real fan/HVAC decision either way.

## [0.6.44] — 2026-08-20

- Feat #698: the whole-house fan can now briefly pause itself mid-session once the room hits your comfort target, then resume automatically if it drifts back — instead of running the whole time regardless. With the state-machine switch enabled, a running free-cooling session also now reacts immediately (instead of waiting up to 30 minutes) if conditions change enough to end it for any reason, not just if the house gets too cold. Also fixed a small pre-existing mismatch where the fan could stay on slightly too long after outdoor air warmed past indoor, by reusing the same shared check used elsewhere. No change for installs that haven't opted into the state-machine switch, aside from the outdoor-air mismatch fix, which applies to everyone.

## [0.6.43] — 2026-08-19

- Fix #694: fixed 3 defects introduced by the previous nat-vent state-machine wiring pass (still not authoritative over any real decision by default). With the state-machine switch enabled, an in-flight natural-ventilation session (free cooling already running) could be killed outright or silently downgraded from a stronger cooling mode to a weaker one whenever a second door or window was opened during that session — even though nothing about outdoor/indoor conditions had changed. Also fixed a case where reopening a window during an existing door/window pause could leave the automation's internal pause bookkeeping in an inconsistent state. No change for installs that haven't opted into the state-machine switch.

## [0.6.42] — 2026-08-19

- Fix #690: two separate places that decide when to end a natural-ventilation session (a fast check and a slower 30-minute check) used to disagree by one degree of temperature precision at the exact moment outdoor and indoor temperatures matched — the fast check would end the session, the slow one wouldn't, for up to 30 minutes. Both now agree and end the session at the same instant once free cooling is genuinely gone. Rare edge case; no change for the common case where temperatures aren't at exact equality.

## [0.6.41] — 2026-08-19

- Fix #691: no user-visible change. Adds a new internal method that will let the nat-vent state-machine engine (still not authoritative over any real decision today) eventually drive real fan state the same proven way the door/window engine already does. Not yet connected to anything — preparation work only.

## [0.6.40] — 2026-08-19

- Fix #687: no user-visible change. The nat-vent diagnostic engine (used to validate a future state-machine switchover, not authoritative over any real fan/HVAC decision today) couldn't see when a manual fan override or grace period was active, so it reported "would activate" for the full duration of any manual override — the single largest diagnostic-disagreement bucket found this session. It now correctly recognizes both.

## [0.6.39] — 2026-08-19

- Fix #685: no user-visible change. The shadow-diagnostic "disagreement" warning (used to validate the new state-machine engines against the existing production logic before any future switchover) used to fire the instant a real multi-step transition briefly looked different between the two computations, even when both settled on the same answer within seconds. It now only logs once a disagreement has genuinely persisted for 60 seconds, so the diagnostic signal reflects real problems instead of momentary timing noise.

## [0.6.38] — 2026-08-19

- Fix #680: no user-visible change. Closes a minor structural gap in the override/grace FSM dispatcher (Issue #664): the restart clean-slate reset directly assigned its 3 governed flags instead of routing through the single dispatch point every other real call site uses. Both paths already produced the same clean-slate result, so there was no behavioral bug — this closes the "exactly one writer" gap before it's relied upon.

## [0.6.37] — 2026-08-19

- Fix #679: no user-visible change. Closes another instance of the same shadow-diagnostic gap class as #676: the Issue #508 stuck-grace backstop correctly notified the override/grace diagnostic FSM when force-cancelling an orphaned grace, but never the door/window diagnostic FSM, which could show a stale "disagreement" for up to 10 minutes after a real recovery. Real HVAC/fan behavior was always correct throughout; only the diagnostic mirror could drift.

## [0.6.36] — 2026-08-19

- Fix #677: after a restart that lands in the middle of an active QuietCool RF remote timer, Climate Advisor now reads the remote's own live state to recognize the timer is still running and re-arms the correct remaining time, instead of forgetting about it. Previously, when the physical timer later shut the fan off naturally, CA misread it as a fresh manual power-off and started a fresh 3-hour lockout — blocking free cooling for hours even with ideal outdoor air.

## [0.6.35] — 2026-08-18

- Fix #676: no user-visible change. Closes a second, separate shadow-diagnostic gap found immediately after #672/#673 shipped: when a grace period expired with a door/window sensor still open and free-cooling conditions happened to be favorable, natural ventilation correctly resumed and the pause was correctly cleared, but the shadow diagnostic engine was never told about it and could show a stuck false "disagreement" for 20+ minutes. Real HVAC/fan behavior was always correct throughout; only the diagnostic mirror could drift.

## [0.6.34] — 2026-08-17

- Fix #673: no user-visible change. Closes a structural gap in the shadow-diagnostic safety net related to #672 — four nat-vent/door-window fields were never included in the periodic raw-copy step that keeps the shadow diagnostic engine in sync, so a single missed update anywhere in the code could cause a permanent false "disagreement" reading with no way to self-correct. Real HVAC/fan behavior was always correct throughout; only the diagnostic mirror could drift.

## [0.6.33] — 2026-08-17

- Fix #672: no user-visible change. Three shadow-diagnostic state machines (door/window, nat-vent, override/grace) each had their own reason for getting permanently stuck out of sync with real production state after a restart or a specific state transition — real HVAC/fan behavior was always correct throughout. Fixed all three.

## [0.6.32] — 2026-08-17

- Fix #670: right after an HA restart, if a door or window was already open, the whole-house fan could switch on before the startup-reconciliation logic had a chance to check the fan's actual state — occasionally causing a fan on/off flap in the minutes after restart. The regular-cycle nat-vent and window-cooling checks now wait for startup reconciliation to finish before acting, same fix already applied to a sibling check in #627.

## [0.6.31] — 2026-08-17

- Fix #668: no user-visible change. The shadow-diagnostic door/window FSM was being wrongly reset every automation cycle whenever a door/window was left open with no imminent free-cooling opportunity — a diagnostic-only bug (real HVAC pause behavior was always correct). The periodic nat-vent re-check was unconditionally signalling "nat-vent just reactivated while paused" on every call, regardless of whether that actually happened. Made the signal event-driven instead, so it only fires when nat-vent genuinely reactivates.

## [0.6.30] — 2026-08-17

- Fix #666: no user-visible change. The coordinator test harness silently dropped the shadow-diagnostic FSM feed for every nat-vent/door-window exit event — a test-infrastructure bug, not a production one (real HVAC pause behavior was always correct). Fixed the harness wiring, closed a matching coverage gap where one specific nat-vent exit reason never emitted its Activity Report event at all, and added a regression test proven load-bearing against a real revert.

## [0.6.29] — 2026-08-17

- Feat #664: the override/grace lifecycle FSM (whole-house-fan and thermostat manual overrides, and the grace period that protects them from being undone) can now optionally drive real production decisions instead of only observing them — a new, off-by-default, non-persisted switch, matching the same pattern nat-vent and door/window already have. Unlike door/window's staged rollout, this ships full authority for all 8 real trigger sites at once, since investigation proved the FSM and the existing logic always compute identical results, confirmed across the full scenario library with the switch turned on. Also fixes a config edge case found during this work: a manual grace period disabled via configuration (0 seconds) could have been reported as active with no way to ever clear it, had the switch been turned on before this fix. The switch defaults off — no occupant-visible behavior change from this release alone.

## [0.6.28] — 2026-08-16

- Fix #661: the override/grace shadow FSM's diagnostic accuracy for fan overrides (whole-house-fan remote timers, physical fan-on detection) is now correct — it previously modeled a confirmation delay that fan overrides never actually go through in production, causing a spurious disagreement reading on the most common override path. No occupant-visible change: override/grace has no authoritative switch and never drove real decisions — this only fixes what the diagnostic sensor reports.

## [0.6.27] — 2026-08-16

- Fix #660: the door/window pause/grace lifecycle FSM now has full, off-by-default authority for all 8 real trigger sites — completing the migration begun in #637. Also fixes a real gap found during that work: when a grace period was already running and a door/window pause independently became active too, the FSM's own tracked state could disagree with what production actually did, and a resume-after-close could restore the wrong prior HVAC mode in a specific reachable sequence. Both are fixed at the source for every caller, not patched per call site. The switch that lets this FSM actually drive decisions (instead of just tracking them for comparison) stays off by default — no occupant-visible behavior change from this release alone.

## [0.6.26] — 2026-08-16

- Fix #655: a door/window briefly reopened during an active grace period could still pause the AC/heat, even though the grace period exists specifically to avoid reacting to exactly that. The grace check now uses the same accurate indoor+outdoor reactivation check the automation already computes a moment later, instead of a coarser outdoor-only shortcut that could disagree with it — grace now reliably holds for its full duration.
- Fix #657: after a grace period ends with a door/window still open but conditions now favor natural ventilation, some pause-related dashboard and Activity Report fields (which door/window, how long it's been paused) could keep showing stale information from an earlier pause. These now clear correctly alongside the rest of the pause state.
- Fix (found during #637 Phase R Step 3 scoping, no user-facing symptom confirmed): a nat-vent-exit pause path wrote fewer pause-tracking fields than the equivalent door/window pause path, which could leave a dashboard field stale and — in one specific edge case — cause a later door-close to start an unwanted extra grace period. Both pause paths now share one definition of what a door/window pause writes.

## [0.6.25] — 2026-08-16

- Feat #637 (Phase R Step 2, partial): begins letting the door/window pause/grace lifecycle FSM actually drive production decisions — a new, off-by-default switch lets it take over 2 of the lifecycle's 7 actions (a manual thermostat override detected during a pause, and resuming from a dashboard pause) instead of the older logic. Both were proven behavior-identical to the existing logic before this shipped, across the full scenario library plus dedicated tests. The switch defaults off — no occupant-visible behavior change unless it is explicitly turned on, and even then only for those 2 actions; everything else about door/window pause/grace handling is unchanged.

## [0.6.24] — 2026-08-16

- Feat #637 (Phase R Step 1b): internal refactor only, no user-visible behavior change — closes the last coverage gap in the door/window pause/grace lifecycle's diagnostic-only shadow FSM (Block 5 series, epic #594). 3 of its 7 tracked event kinds (grace-timer expiry, dashboard resume, and a sensor-state reconcile check) were never fed to it, deferred as future work when the FSM was first built. All 7 are now fed. Purely observational — nothing it computes is ever acted on.

## [0.6.23] — 2026-08-16

- Fix #637: after a grace period expires with a door/window still open, if natural ventilation now takes over cooling, the system was still privately marking itself as "paused by door" — which could suppress the away/vacation energy setback later, and made the dashboard/API misreport the reason HVAC was off. Now clears correctly the moment nat-vent takes over, matching how every other nat-vent-activation path already behaves.

## [0.6.22] — 2026-08-16

- Feat #633 (Phase R prep): begins the cutover work for the nat-vent lifecycle FSM (Block 5 series, epic #594) — modeled the one remaining gap in its transition table (soft-start escalating to full free-cooling mid-session), and added an opt-in, off-by-default switch that lets the FSM's decision drive the real whole-house-fan/HVAC calls for nat-vent instead of the legacy inline computation. Proven behavior-identical to the legacy path across the full scenario library before this shipped. The switch defaults off and does not persist across a restart — no occupant-visible behavior change unless it is explicitly turned on.

## [0.6.21] — 2026-08-16

- Fix #651: internal refactor only, no user-visible behavior change — two more gaps in the diagnostic-only shadow/FSM comparisons (Block 5 series, 0.6.13–0.6.20). A manual override made directly at the thermostat wasn't registering with the diagnostic at all (fan overrides already worked, since #643). A fan-only override cleared by the bedtime or morning-wakeup schedule now reflects immediately instead of self-correcting a cycle later. Purely observational — nothing it computes is ever acted on.

## [0.6.20] — 2026-08-16

- Fix #649: follow-up to #641's whole-house-fan rapid-cycling protection. The 5-minute floor itself was already working correctly, but the Activity Report and HA logs made a blocked toggle look like it had actually happened, and repeated the same misleading row every time the system re-checked while still blocked. A blocked-then-later-applied fan toggle now shows as a single accurate "deferred" entry followed by one real "applied" entry once the floor clears, and is no longer mislabeled as an incident — it's the protection working as intended.

## [0.6.19] — 2026-08-16

- Fix #647: internal refactor only, no user-visible behavior change — the diagnostic-only shadow/FSM comparisons from the Block 5 series (0.6.13–0.6.17) were disagreeing with production on nearly every automation cycle, not just occasionally. A wiring gap left each FSM's tracked state stuck once a real manual override, grace period, or certain nat-vent exits occurred, instead of resetting once each finished. Fixed by feeding each FSM from every real production transition, not just the ones already replayed to the shadow engine. Purely observational — nothing it computes is ever acted on.

## [0.6.18] — 2026-08-15

- Fix #645: after a redeploy or restart, the dashboard could briefly show HVAC mode 'cool' next to 'windows open (as planned)' — a monitored window/door sensor blipping unavailable-then-on during startup reset its change timestamp, which made the automation's debounce check treat the window as still settling and skip the guard that normally refuses to command an active HVAC mode through an open window. The compressor never actually ran in the reported case (the target temperature was still above the indoor reading), but on a warmer morning this could have let real cooling run with windows open. The guard now always blocks arming an active mode while a monitored window is open, regardless of that startup timing race.

## [0.6.17] — 2026-08-15

- Fix #643: internal refactor only, no user-visible behavior change — the diagnostic-only shadow comparison from the Block 5 series (0.6.13–0.6.15) wasn't seeing manual fan overrides, the most common override trigger, so it couldn't confirm its own consistency after one occurred. Now mirrored like every other tracked automation decision. Purely observational — nothing it computes is ever acted on.

## [0.6.16] — 2026-08-15

- Fix #641: the whole-house fan could rapidly cycle on and off (roughly once a minute) when a predicted-floor or ceiling-threshold exit fired while a window was still open — the very next check immediately turned it back on, repeating indefinitely. Two nat-vent exit conditions now correctly hold off reactivation for 5 minutes after exiting, matching how the outdoor-air-reversal exit already behaved. As a second layer of protection, CA will never toggle the fan faster than once every 5 minutes going forward, regardless of cause — any future situation that would have caused rapid cycling is now blocked outright and logged as an incident instead of hitting the fan.

## [0.6.15] — 2026-08-14

- Feat #639: internal refactor only, no user-visible behavior change — Block 5 Phase 3 (the final phase) builds the unified override/grace transition table, completing the diagnostic-only shadow comparison series started by 0.6.13's nat-vent FSM and 0.6.14's door/window FSM. Confirmed via a new test scenario that a second, different override arriving while a prior override's grace period is still running is correctly treated as a fresh override rather than ignored. Purely observational — nothing it computes is ever acted on.

## [0.6.14] — 2026-08-14

- Feat #637: internal refactor only, no user-visible behavior change — Block 5 Phase 2 builds the unified door/window pause/grace transition table, the next diagnostic-only shadow comparison point after 0.6.13's nat-vent one. Confirmed (via new test scenarios, not just static analysis) that production can genuinely be paused-by-door and in-grace at the same time — the new state models that combination rather than assuming it can't happen. Purely observational — nothing it computes is ever acted on.

## [0.6.13] — 2026-08-13

- Feat #633: internal refactor only, no user-visible behavior change — the diagnostic-only decision table added in 0.6.12 now actually runs alongside production on every natural-ventilation check, compared against what production really did. Still purely observational — nothing it computes is ever acted on.

## [0.6.12] — 2026-08-13

- Feat #633: internal refactor only, no user-visible behavior change — assembles the natural-ventilation logic into one explicit, thoroughly-tested decision table and a small generic messaging mechanism for coordinating between the automation's different behaviors, laying the groundwork for the same treatment to extend to the rest of the automation logic over time. Not yet connected to anything the system does today.

## [0.6.11] — 2026-08-13

- Fix #631: the diagnostic-only shadow engine (used to validate an in-progress automation-logic refactor, never touches real hardware) could disagree with production for hours at a stretch whenever a manual override or a fan RF-remote override was active, because it never learned that a grace period was in effect. It now stays in sync with production's override/grace state on every check, closing a gap that could make its disagreement warnings unreliable during exactly the periods they'd matter most.

## [0.6.10] — 2026-08-13

- Fix #629: right after turning off the whole-house fan, the air conditioner could silently switch itself into Cool mode while a monitored window was still open — with no pause, no notification, and nothing in the logs even saying the mode had changed. A routine background check that keeps the thermostat's setpoint current was allowed to also change its mode, and nothing double-checked that a window wasn't open before it did. The AC now refuses to switch itself on while a monitored window is open, the same way it already refuses to fight the whole-house fan — and any time that check changes the mode, it's now spelled out in the log.

## [0.6.9] — 2026-08-11

- Fix #627: after a restart during an active whole-house-fan session (e.g. one started via RF remote), Climate Advisor could silently turn the fan off within the first second and then switch the air conditioner into Cool mode roughly 30 seconds later — running the AC and whole-house fan at the same time, which the automation is specifically designed to prevent. A periodic safety check meant to catch a truly stray fan was firing before the system had finished settling back in after the restart. It now waits for that settling window to close before acting, the same way every other restart-related check already does.

## [0.6.8] — 2026-08-11

- Fix #625: the Status card's grace-period text (added in 0.6.6, #620) had grown into a long, duplicated sentence — for a whole-house-fan override it repeated what the Fan (WHF) card already said, in different words. It now shows a short cause (e.g. "WHF override", "thermostat override") plus how long the grace period was set for and when it ends — the same compact style the Fan (WHF) card already uses for its remote timer. It also now shows a cause at all when you manually change the thermostat directly (mode or temperature) — previously that case showed no cause, or occasionally an unrelated leftover from an earlier event.

## [0.6.7] — 2026-08-12

- Fix #623: briefly opening a monitored door (e.g. walking outside) could trigger an instant "HVAC paused" notification, bypassing the debounce window you configured to ignore momentary opens. A timing race in the previous release's fix (0.6.6, #620) let this happen; the debounce check is now immune to that race, so a quick in-and-out through a door is correctly ignored.

## [0.6.6] — 2026-08-11

- Fix #620: if you turned the whole-house fan off manually while a window was open and the outdoor air was still favorable, the automation could turn it back on within seconds, undoing your action. Separately, once a fan session ended (for any reason) with a window still open, the AC or heat could get set active with that window open — even if the window had been open for a while and nothing had ever noticed. All three now correctly pause instead. Also: the Status card now shows how much longer an active grace period will last and why it started, information that was previously only visible on the Debug tab.

## [0.6.5] — 2026-08-10

- Fix #618: on a hot or cold day, if a whole-house-fan/natural-ventilation session ended while a window was still open, HVAC could stay silently un-managed for hours after the window closed — classification wanted the AC or heat on, but the mode never got applied and nothing indicated a problem. A related bug could also cancel AC that had just started cooling, moments after it began, if the thermostat reported a normal post-cycle fan phase. Both are fixed. Also: a specific corrective HVAC-mode restore now shows up in the Activity Record instead of being invisible.

## [0.6.4] — 2026-08-09

- Fix #615: internal fix only, no user-visible behavior change — the diagnostic shadow engine added in 0.6.3 was missing several real-world inputs (outdoor temperature, forecast, and 8 of 13 decision triggers), so it could never correctly agree with the real engine even when both were doing the right thing. Fixed with full coverage plus an automated check that keeps future changes from silently reintroducing the gap. The real engine's behavior is completely unchanged; only the diagnostic sensor's accuracy is affected.

## [0.6.3] — 2026-08-08

- Feat #613: internal refactor only, no user-visible behavior change — a second, permanently inert copy of the automation engine now runs live alongside the real one, fed the same nat-vent sensor/classification inputs, and can never issue a real command. A new diagnostic sensor shows whether it agrees with the real engine's conclusions. This is groundwork for a future safe-rollout mechanism and does not change today's HVAC behavior.

## [0.6.2] — 2026-08-08

- Feat #611: internal refactor only, no user-visible behavior change — added an offline test harness that proves a second, inert "shadow" copy of the automation engine can run alongside the real one without ever issuing a real command or changing what the real engine does. This is groundwork for a future safe-rollout mechanism (test new automation logic silently before it's ever allowed to control the thermostat) and does not change today's behavior.

## [0.6.1] — 2026-08-08

- Feat #608: internal refactor only, no user-visible behavior change — the natural-ventilation exit logic (why a free-cooling session ends: comfort reached, ceiling reached, prediction, outdoor warming) is now a single, tested, verified-behavior-preserving decision instead of inline logic. Along the way, this also surfaced (documented, not yet consolidated) that natural ventilation currently evaluates some of these same exit conditions in up to three separate places — a known duplication pattern in this area; consolidating them is flagged as follow-up work.

## [0.6.0] — 2026-08-08

- Feat #606: internal refactor only, no user-visible behavior change — the natural-ventilation on/off/purge-mode logic now has a single, named, automatically-verified description of its own state (checked against every regression-test scenario), laying groundwork for safer future automation-logic changes in this area.

## [0.5.67] — 2026-08-08

- Feat #604: internal refactor only, no user-visible behavior change — makes it safe to eventually build a second, non-acting engine instance for testing automation changes without risk to the live system, by giving it its own isolated set of callbacks instead of ones that could reach into the real thermostat.

## [0.5.66] — 2026-08-08

- Fix #602: the daily learning record (which gates manual-override detection for setpoint-only changes, HVAC runtime tracking, comfort-violation minutes, occupancy-away minutes, door/window pause counts, and the thermal-learning watchdog) was only ever created once a day by the morning briefing — if the weather integration happened to be unavailable at that one fixed moment, all of that silently stopped working for the rest of the day, with no warning. It now also gets created by the regular classification cycle, which already retries weather forever — the gap shrinks from up to 24 hours to about 30 minutes. Fix #598: a test scenario covering Issue #505's vacation-override-cleared fix was passing by coincidence rather than exercising the real behavior — this fix gives it real coverage.

## [0.5.65] — 2026-08-08

- Fix #600: after an HA restart or grace-period expiry with the whole-house fan already running for natural ventilation, the Activity Record no longer shows the same "Fan activated" adoption logged 2-3 times in the same minute — the fan itself only ever turned on once; only the redundant log/event entries are gone. Also fixes the displayed nat-vent session start time silently jumping forward on each redundant re-confirmation.

## [0.5.64] — 2026-08-08

- Feat #593: closed out the remaining Activity Record payload-completeness gaps from the #584 investigation — classification decisions now show the trend magnitude and the exact threshold/margin that produced the day type; setpoint retry/nudge events show the reject streak count; startup coalescing shows indoor/outdoor temps and fan archetype; the thermal-learning watchdog shows today's session count; the fan-stopped and incident-detected cards now use data they already had instead of a generic label; morning wake-up now reports an explicit skip reason when occupancy is away/vacation, matching its other skip reasons; and pre-cool deferring to an already-active nat-vent/WHF session now shows what indoor temp and target it's deferring to. Four renderer functions with no current emitter are now explicitly marked as legacy/historical-log-only.

## [0.5.63] — 2026-08-08

- Feat #592: the Activity Record now explains *why* several nat-vent, door/window pause, and grace-recovery decisions happened, not just that they happened — "Classification suppressed" and "Occupancy setback suppressed" rows now name which sensor is open and for how long; nat-vent fan-on/floor-skip/soft-start/ceiling-escalation rows show the actual outdoor/indoor temperatures and thresholds behind the decision instead of only a derived summary number; "Override cleared" (fan-only) and "Override confirmed" rows show the reason/trigger; and a stuck-grace recovery row now names which mode/time was stale. No automation behavior changed — same decisions, more visible reasoning.

## [0.5.62] — 2026-08-08

- Fix #591: fixed the Activity Record showing the same automation decision (comfort band, classification, occupancy setback skip, nat-vent AC assist, and several others) two or three times in a row after a restart or overlapping trigger — each real decision now appears once.

## [0.5.61] — 2026-08-07

- Fix #589: disabling automation (the "Automation Enabled" switch / observe-only mode) now also stops the whole-house-fan command-only reconciliation path. Previously, on installs where the fan entity only echoes commands (fan_state_feedback=False), this path kept issuing real fan on/off commands every ~30 minutes even with automation disabled — the only automated action that didn't respect the switch. It now honors dry_run like every other automated action.

## [0.5.60] — 2026-08-05

- Feat #580: the dashboard's Activity Record report now defaults to the "Last 12 hours" time window instead of 24, and lists events newest-first (most recent at the top, oldest at the bottom) instead of oldest-first — so the events you actually care about no longer require scrolling past a full day of history to find. The AI Investigative Analysis report type is unaffected and keeps its own separate time-window defaults.

## [0.5.59] — 2026-08-05

- Fix #578: several AI Investigative Analysis report-quality fixes from user feedback — the "Submit GitHub Issue" button now titles the issue "AI Investigative Analysis - <date>" instead of grabbing the first sentence of the report as the title; target_temp_low/high reading "unknown" while the HVAC is legitimately off (e.g. running whole-house-fan/nat-vent only) is now labeled as expected instead of flagged as a data-quality issue; the weather bias cap is now included in the report's context so the AI can actually check against it; "Manual Overrides Today" now shows a separate fan override count alongside the setpoint override count so the two no longer look contradictory; and "System Errors/Warnings" now reflects real captured WARNING/ERROR log records instead of a name-matching quirk that almost never caught anything. The AI Activity Report feature (separate from AI Investigative Analysis) has been retired entirely — it was superseded by the deterministic, non-AI Activity Record and had not written new data since the #563 skill merge. The Investigative Analysis report's default time window is now "Last 1 day" instead of 7 days, and new installs now default to Sonnet 5 at low reasoning effort instead of an outdated model at medium effort.

## [0.5.58] — 2026-08-05

- Feat #573 follow-up: replaced the menu-based "Save"/"Save and Reload" options added in 0.5.57 — Home Assistant's options-flow menu can't render an actual button (only a plain list row), so those looked identical to the settings sections instead of a real action. Each settings section now just has its normal Submit again; saving a section raises a repair notice (Settings -> System -> Repairs) telling you Climate Advisor has changes waiting, with a one-click Reload right from there.

## [0.5.57] — 2026-08-05

- Feat #573: editing several AI/comfort/schedule settings sections in one visit to Configure used to reload Climate Advisor after every single section's Submit, rebuilding the coordinator and AI client each time. Each section now just saves; applying pending changes is done via a repair notice guiding you to reload.

## [0.5.56] — 2026-08-05

- Fix #572: claude-sonnet-5's first request after being selected could silently hang for up to 90 seconds with no visible output at all before failing — a known model quirk that #565/#568/#569 tried to work around by learning it from a live failure and remembering that lesson, but a genuine Home Assistant restart could silently erase the lesson, so the failure kept coming back. Climate Advisor now ships pre-verified, correct settings for every supported Claude model instead of learning them from a failure — so a supported model's very first request already works correctly, no failed attempt required.

## [0.5.55] — 2026-08-05

- Fix #571: a legitimate whole-house-fan nat-vent exit was being misread as an externally-owned fan and force-corrected by an emergency reconcile — every single cycle, all morning. The Activity Report showed "Fan running (untracked)" and "fan found running without a CA-owned session" moments after Climate Advisor's own clean exit, instead of just the clean exit itself. Also fixed a related gap: the HVAC-fan dashboard status could get stuck showing "active" even after the fan genuinely stopped, on HVAC-integrated-fan configurations.

## [0.5.54] — 2026-08-05

- Fix #567: the whole-house fan's own automation-issued commands could get heard back on the QuietCool remote's RF channel and misread as a person pressing the physical remote — falsely handing fan control away from Climate Advisor for up to 3 hours and mislabeling the Activity Report as a manual action that never happened. Also fixed a related report-only issue: when Climate Advisor quietly corrects its own stale fan-tracking (no user involved at all), the Activity Report now says so instead of also claiming "user turned off".

## [0.5.53] — 2026-08-05

- Fix #568: the AI model-compatibility learning added in #565 (so Climate Advisor adapts automatically to a newer Claude model's quirks after the first request) was being silently wiped every time AI settings were saved or Home Assistant restarted — so it could never actually stick. It's now saved the same way as other AI usage stats, so it survives both. Also added clearer AI request logging so any future model-compatibility issue can be diagnosed directly from the logs.

## [0.5.52] — 2026-08-04

- Fix #565: the AI Investigator and AI Activity Report could silently burn their entire response budget with no visible answer at all on newer Claude models (confirmed with claude-sonnet-5) — the model was doing its own internal reasoning with no cap on it, and that reasoning alone could use up the whole response length before ever getting to write an actual answer. Climate Advisor now detects this and automatically applies a bounded-reasoning setting so the model always leaves room for a real answer; it also learns per-model going forward so this self-heals after the first occurrence instead of repeating on every request.

## [0.5.51] — 2026-08-03

- Fix #563: the AI Investigator was sending nearly the entire history of every fixed issue to Claude on every single run — a version-scoping check that was supposed to limit this to only recently-relevant fixes had a bug that let all 169 fixed-issue records through every time, and a separate rendering bug was expanding some of that text by roughly 15x on top of that. Investigations should now run noticeably faster and cheaper, with no loss of the "was this already fixed" cross-check the AI uses this data for.
- Fix #563: the scheduled "Generate with AI" activity narration was running the same full audit-depth analysis as an on-demand investigation (including a live GitHub fetch) — it now uses a lighter, current-activity-only context, which should make it noticeably faster.
- Fix #563: the Investigate report's progress display now shows real step-by-step status from the backend and fills in the report as sections complete, instead of a fake elapsed-seconds counter and raw unformatted text.
- Fix #563: fixed a bug where the "AI Activity Report" scheduled service call silently failed on every run after a recent internal rename.
- Fix #563: the AI model dropdown in settings now shows Anthropic's current available models automatically instead of a fixed list, and if a configured model is retired, Climate Advisor automatically switches to a comparable replacement instead of failing.
- Fix #563: fixed AI requests failing outright when a newer model no longer accepts a setting (e.g. temperature) that older models required — Climate Advisor now detects this and retries without it automatically.
- Fix #563: raised the maximum AI response length setting from 8192 to 16384 tokens, and added a clearer warning when a response uses its full budget but produces no visible output (rather than the generic "truncated" message, which incorrectly implied a bigger budget alone would fix it).

## [0.5.50] — 2026-08-03

- Fix #561: the whole-house fan could turn itself on with every door and window closed, briefly switching the thermostat off for no reason — and the log misleadingly claimed "whole-house fan manually turned on" even though nobody touched it. The fan-cycling logic now re-checks that a monitored sensor is actually open before ever turning the fan back on, instead of trusting an internal flag that could go stale for hours. Also fixed the underlying causes: a self-healing check that could keep a ventilation "session" alive after windows closed, and a rare timing gap that could start two duplicate internal timers, both of which could leave the system briefly confused about whether it or the user caused a fan change.

## [0.5.49] — 2026-08-02

- Fix #557: options dialog sections now save the instant you hit Submit — no more separate "Save & Close" step. Previously, submitting a section (e.g. Setpoints or Notifications) only staged the change in memory; re-opening that same section before hitting the separate Save button showed the old value, making it look like the change hadn't taken. Every section now writes and reloads immediately, so what you see after Submit is always what's actually saved.

## [0.5.48] — 2026-08-02

- Fix #558: the AC no longer chases a colder-than-comfort setpoint on hot days after you return from being away — it now simply restores your normal comfort setting. The overnight pre-cool banking feature (which quietly cools the house before a hot day, overnight, while it's cheap) now also runs on stretches of consecutive hot days that aren't getting hotter each day, not just the first day of a heat wave. The morning briefing no longer claims pre-cooling happened if it didn't.

## [0.5.47] — 2026-08-02

- Fix #555: Daily Briefing sensor no longer drops to "unknown" on days with a lot to say (away/vacation occupancy + dual window opportunities) — the TLDR summary is now shortened to reliably fit HA's 255-char sensor state limit, with a truncation safety net and full text still available in the sensor's attributes as a backstop.

## [0.5.46] — 2026-08-01

- Fix #553: `tools/deploy.py` now transfers files by piping a tar stream through the same SSH
  connection that extracts/restarts/verifies, instead of a separate `scp` — a full deploy is
  now capped at 3 connections total (down from ~8 after #551's partial batching), and
  `--rollback` at 1. Also fixes two real bugs caught during live validation against the
  production HA instance: a crash-safety gap where an interrupted connection mid-extraction
  could leave the live integration directory deleted or half-written (now extracts to a temp
  directory and swaps it into place as the final, near-instant step), and a backup/restore
  tar-format mismatch that could produce a broken, nested directory on rollback. As a side
  effect, deploys are now exact mirrors of the source tree (previously, files removed or
  renamed between versions could linger indefinitely). `docs/SSH-SETUP.md` documents the new
  connection budget and both superseded approaches (#549, #551). Developer/deployment tooling
  only — no change to the integration itself.

## [0.5.45] — 2026-08-01

- Fix #551: reverted #549's SSH connection multiplexing (`ControlMaster`) in
  `tools/deploy.py` — live testing showed it fails immediately against a real HAOS SSH
  add-on on this project's Windows/Git-for-Windows SSH client, making deploys worse (failing
  on the very first connection instead of getting partway through). Replaced with command
  batching — combining several remote commands into fewer SSH round trips — to reduce
  connection count and avoid tripping the add-on's rate-limit protection, without depending
  on client-side multiplexing support. `docs/SSH-SETUP.md` documents both the batching
  approach and the ControlMaster reversion. Developer/deployment tooling only — no change to
  the integration itself.

## [0.5.44] — 2026-08-01

- Fix #549: `tools/deploy.py` now multiplexes all of its SSH/SCP connections through one real
  connection per run (SSH `ControlMaster`/`ControlPath`/`ControlPersist`), instead of opening
  6-8 separate ones — avoids tripping the HA SSH add-on's rate-limit/brute-force protection,
  which was blocking deploys partway through with `Connection reset by peer` /
  `Connection timed out`. `docs/SSH-SETUP.md` documents the failure signature and the fix.
  Developer/deployment tooling only — no change to the integration itself.

## [0.5.43] — 2026-08-01

- Fix #547: `tools/deploy.py` now prints which SSH identity file it will use before
  connecting (`Using SSH key: ...`), resolved locally via `ssh -G` with no network I/O.
  `docs/SSH-SETUP.md` documents a Windows-specific gotcha where two different `ssh.exe`
  binaries commonly on `PATH` (Git's MSYS build and Windows' native OpenSSH client) can
  resolve default identity files differently, and recommends setting `HA_SSH_KEY` explicitly
  to remove the ambiguity. Deployment tooling and docs only — no change to the integration.

## [0.5.42] — 2026-08-01

- Fix #545: strengthened project guidance and automated checks to prevent a repeat of
  #543-style bugs (blocking file I/O called directly from async code, stalling Home
  Assistant's event loop). `claude.md`'s Thread-Safety Requirements section now explicitly
  covers blocking I/O, not just CPU-bound computation. Ruff's `ASYNC` lint category is now
  enabled (catches a blocking call written directly inline in an async function, going
  forward). `tests/test_executor_offload.py` gained a registry-driven check
  (`TestBlockingIOExecutorOffload`) that verifies known blocking sub-component methods are
  never called unwrapped from any async method in `coordinator.py` — the part that actually
  would have caught #543. No user-visible behavior change; contributor-facing tooling only.

## [0.5.41] — 2026-08-01

- Fix #543: `chart_log.py`'s `ChartStateLog.load()`/`save()` performed synchronous file I/O
  (tempfile write + `os.replace` + `os.chmod`, or a blocking `Path.read_text()`) directly on
  Home Assistant's event loop from three coordinator.py call sites — the initial load during
  coordinator startup, and two mid-run saves (30-min poll, and the event-driven
  hvac_action-transition write). All three now run via `hass.async_add_executor_job()`,
  matching the existing pattern already used for learning/state-persistence I/O.
- Fix #543: `manifest.json`'s `iot_class` corrected from `local_polling` to `cloud_polling` —
  Climate Advisor's AI features call the Anthropic cloud API (`anthropic>=0.49.0`), so
  `local_polling` was inaccurate. Both fixes were required by HACS's official
  default-repository review (hacs/default#8117).

## [0.5.40] — 2026-07-29

- Feat #540: new 'Nat-Vent Soft-Start (Purge Mode)' setting, on by default. The whole-house fan can now start moving air and purging attic/thermal-mass heat as soon as outdoor temperature reaches parity with indoor in the evening, once the day is confirmed past its peak — instead of waiting for outdoor to be measurably cooler. Disable it in settings if you prefer the old strict-delta-only behavior. See the Status card for a distinct 'soft-start (purge)' label while it's active.

## [0.5.39] — 2026-07-29

- Fix #538: the 'Next User Action' card said 'Free cooling is active.' while nat-vent or economizer cooling was already running — just repeating what the Status card already showed instead of telling you what to do. It now shows '-' when there's nothing for you to do.

## [0.5.38] — 2026-07-28

- Fix #534: the Next Automation card's 'outdoor no longer helping' message could read as a claim about right now even though it was always a forecast for a specific future time — the action text now says when that's expected to happen (e.g. 'Outdoor will stop helping around 9:00 AM — close windows') instead of only showing the time in a separate card. Also: mild-day briefings now use the same weather-forecast-based window close time warm days already got, instead of always showing a fixed 5:00 PM regardless of actual conditions.

## [0.5.37] — 2026-07-27

- Fix #530: turning off the whole-house fan didn't reliably stick — a watchdog meant to catch a completely different, rare bug was mistaking the normal 'no override in progress' state of an ordinary fan-off for a stuck automation, and killing its protection within about a second almost every time. Fixed at the root, so fan-off now stays off for its full protection window like it's always been supposed to. On top of that, an overnight session started via an 8-hour RF remote timer no longer produces a burst of contradictory decisions right when the timer runs out — a fan-off report in the couple of minutes after that timer's own grace period ends is now recognized as the tail of the same session instead of a brand-new event. Separately, a leftover fan override being cleared at the 6:30 AM wake-up could arm the AC with windows still open — wake-up no longer releases whole-house-fan HVAC suppression while a nat-vent session is still active.

## [0.5.36] — 2026-07-27

- Fix #528: on warm/mild days, the briefing's window-close and reopen times could be badly wrong — one real example told the user to close windows at 8 AM (outdoor was still cooler for hours after that) and reopen at 2 PM, before the day's actual heat peak, both computed from a data-alignment bug that's now fixed. Feat #528: the Next Automation card can now predict the whole-house fan/nat-vent starting (using the same real activation logic the automation itself uses), the warm-day window-close/AC-on/reopen events, and hot-day morning/evening window- cooling opportunities — previously only the daily briefing knew about any of this.

## [0.5.35] — 2026-07-26

- Fix #527: the dashboard's Status, Next User Action, and Next Automation cards could all say the same thing in different words whenever a door/window was open (or a grace period or thermostat-change confirmation was active) — the Next User Action card said 'Automation paused,' restating the Status card instead of telling you what to actually do (like closing the window), and the Next Automation card said 'Waiting' instead of showing the real next step (like tonight's bedtime setback) and when it'll happen. Each card now sticks to its own job, and away/vacation mode gets a bit of rotating personality in Next User Action instead of one flat line.

## [0.5.34] — 2026-07-25

- Fix #523: after an HA restart, if a window was already open, Climate Advisor could turn the AC on and cool against the open window instead of staying paused like it does at every other point in the day — most visible after an update. Startup handling now defers to the same door/window pause logic used the rest of the time, and that pause logic itself now correctly stays engaged even when the thermostat was already off when the window opened.

## [0.5.33] — 2026-07-25

- Fix #524: the dashboard's whole-house-fan status card never showed the QuietCool remote's reported speed, even though the underlying detection (#519) was working correctly — the value was computed but never reached the dashboard. It now shows promptly after any remote press. Also, the Activity Report's fan-override entries now note when a remote speed or timer selection armed the override, instead of looking identical to a generic detected toggle.

## [0.5.32] — 2026-07-25

- Fix #518: the warm/windows-day briefing could contradict itself — the header's window-close time didn't match the body's, an AC-start message ignored whether windows were actually open (and contradicted a correct warning elsewhere in the same briefing), a 'reopen windows' message could cancel an AC run that never started, and a bedtime-setback note could appear even when the header said 'No setback'. All four are now derived from a single computation so the header and body always agree, and the AC-safety-net wording is stated once, tied to windows being closed. Also dropped redundant 'no action needed' phrasing from the briefing and dashboard status text.
<!-- 0.5.31 folded in: exact commit ambiguous, see PR #543 discussion -->
- Feat #519: Climate Advisor now detects and respects QuietCool remote speed changes (low/medium/high), not just timer presses. If you adjust speed while the fan was already running, that's treated as a comfort preference — it's just recorded, not treated as taking manual control (no grace period or HVAC suppression armed). If you select a speed while the fan was off, or select a timer (with or without a speed), that's still treated as an override exactly like before. If your remote's firmware has been updated to the latest gunkl/quietcool-house-fan, the dashboard also shows the fan's current remote-reported speed. Fully auto-detected — no new setting to configure, and installs without the firmware update behave exactly as they do today.

## [0.5.30] — 2026-07-25

- Fix #510: the dashboard WHF status card could show 'nat-vent active, fan idle' for hours while the whole-house fan was genuinely, physically running — confirmed via live logs on an install with dedicated fan power detection, where a stale nat-vent session flag masked ground truth that was available the whole time. The display now refreshes immediately on every real physical fan transition (previously only when a manual override was already active) and always trusts confirmed physical state over CA's own internal session flags when it's available. The related 'active (unconfirmed)' status — which could also persist indefinitely once stale (observed 138 times over 24+ hours in the same incident) — now correctly settles to 'inactive' once enough time has passed for ground truth to be trusted, rather than leading with 'active' forever. Also fixes two related automation-bookkeeping gaps found during the same investigation: a whole-house-fan install's post-grace-period check was silently skipped because it consulted the thermostat's own fan attributes instead of the real fan entity, and the existing periodic untracked-fan reconciliation now also covers a stale nat-vent flag, not just a fully-untracked fan, closing the loop within ~30 minutes if it recurs.

## [0.5.29] — 2026-07-24

- Fix #511: for installs with no dedicated outdoor sensor (weather-service source only, e.g. Met.no), the dashboard's 'Actual Outdoor' reading and the automation decisions based on it could lag or lead true conditions by up to an hour during a temperature ramp — the weather integration's live reading only refreshes roughly hourly, so it was really a stale point-sample, not a live value. Outdoor temp is now estimated by interpolating between the two nearest hourly forecast points, refreshed every 5 minutes, feeding the dashboard, the windows-recommended flag, nat-vent/economizer gating, and thermal-learning model accuracy. Installs with a dedicated sensor or input_number are unaffected — they already had a true live reading.

## [0.5.28] — 2026-07-22

- Fix #508: pressing 'Cancel Fan Override' on the dashboard cleared the fan override but left the grace-period countdown running for its full original duration — up to 8 hours for a QuietCool RF remote timer — so the dashboard kept saying 'Grace period active' long after you'd already cancelled it. The fan/HVAC state also had no guaranteed way to re-sync immediately; it only worked today because an unrelated door/window event happened to fire a minute later. Both dashboard 'Cancel...' buttons now share one cancellation path that clears grace, re-checks the fan, and logs the cancellation to the Activity Report every time. A background safety check also self-heals any grace period left with no override behind it.

## [0.5.27] — 2026-07-20

- Fix #505: vacation mode's deep energy-saving setback was armed once when you turned vacation mode on, and never enforced again for the rest of the trip — confirmed against real logs from a 5-day vacation where the home ran at normal comfort temperature almost the entire time. A temporary override (e.g. for cleaners) that was later cancelled left the thermostat at the override's setpoint indefinitely instead of returning to the deep setback, the same way away mode already correctly does. Away mode itself, home mode, and guest mode were not affected. Also fixed the same gap for the bedtime and pre-cool triggers, which had the identical assumption.

## [0.5.26] — 2026-07-20

- Fix #504: a monitored door/window sensor bouncing open/closed rapidly (flaky contact hardware, or a quick open-close-open) could snap the whole-house fan on and back off within the same minute — an audible burst with no settle time, even though a sensor debounce period was configured. The debounce now also governs when free-cooling fan control reacts to a sensor change, not just HVAC pause/resume, so a bounce no longer instantly re-triggers the fan. The default debounce is also now 10 minutes (was 5) for new installs. Also fixed: the Activity Report row for nat-vent ending because a sensor closed now shows the fan's on->off transition, matching every other fan-transition row.

## [0.5.25] — 2026-07-13

- Fix #485: the Activity Report showed the same "Occupancy setback (away)" entry repeated every ~5 minutes for hours at a time while nobody was home, drowning out everything else in the log. The setpoint itself was never actually changing — Climate Advisor just wasn't collapsing the repeats the way it already does for other frequently-repeated entries. Now it shows one entry with a repeat count and time range, and still shows a new entry right away whenever something real changes (you come home, leave for vacation, etc.).

## [0.5.24] — 2026-07-13

- Fix #498: the Status dashboard showed "Grace period active" during an override but never said when it would end — now shows the end time and minutes remaining. Also fixed: the 6:30am wake-up could turn off a manually-overridden whole-house fan and arm the AC against open windows, self-correcting only by luck a cycle later. Bedtime, wake-up, and the overnight pre-cool trigger no longer each decide independently whether to touch the fan or arm HVAC — they now share one gate with the main 30-minute decision loop, closing two related gaps in the same pass: none of the three previously respected an open door/window pause, and bedtime's own free-cooling continuation check could hand off to the compressor prematurely even while the fan was still doing useful, cheaper work.

## [0.5.23] — 2026-07-12

- Fix #495: manually or remotely turning on the whole-house fan (WHF) — by hand, or via a QuietCool RF remote timer press — left the AC armed for the entire session, fighting the fan and wasting energy while windows were open. Only Climate Advisor's own fan activation suppressed HVAC; a user-initiated fan-on did not. Fixed: both paths now share one HVAC-suppression helper, and ending a manual session reclassifies (rather than blindly restoring a potentially hours-stale captured mode — an RF-remote-timer session can run up to 12 hours). Also fixes two QuietCool remote bugs found while investigating: (1) the remote's status entity can flap unavailable and re-announce a stale timer selection with no user action, which was previously processed as a fresh press — confirmed live as a phantom 2-hour override with zero button presses; (2) the dashboard's remote-timer display could go blank within seconds of a real press. And: the dashboard could show two contradicting status lines at once when a fan override and a pending thermostat-override confirmation overlapped — now reconciled.

## [0.5.22] — 2026-07-12

- Fix #493: found while verifying #491's restart fix on a real HA restart — learning.save_state() could occasionally log 'Failed to save learning state: No such file or directory' when two saves happened to run at the same moment (common at restart). It wrote to a shared, fixed staging filename, so one save could find the file already consumed by another. Non-fatal (the error was already caught and logged; nothing was corrupted), but one save's data could be silently skipped for that cycle. Each save now stages to its own uniquely-named temp file, the same pattern already used by CA's other state file — eliminating the collision entirely.

## [0.5.21] — 2026-07-12

- Fix #491: two restart-time bugs found immediately after the 0.5.20 deploy, both pre-existing and unrelated to #489. (1) The dashboard could show a false 'Fan manual override' and a bogus multi-hour manual grace period right after every HA restart — the whole-house fan never turned on and nobody touched the remote; the QuietCool RF remote's device entity can re-announce its last retained state while HA is still settling after restart, and neither fan listener had the same 5-minute startup-suppression guard the thermostat listener already had (Issue #321). Both fan listeners now share that guard. (2) A 'Climate Advisor unavailable' error banner could appear after routine restarts/deploys with nothing actually wrong — a plumbing bug in the thermal observation pipeline (present since April) crashed the coordinator update whenever a pending thermal observation was abandoned right as HVAC started, which is common at restart. Fixed; no HVAC or automation timing behavior changed by either fix.

## [0.5.20] — 2026-07-12

- Fix #489: the Doors/Windows status card could show a stale 'N open' reading for up to 30 minutes after a monitored door or window was actually closed again. Brief real door use (a few seconds) was always detected correctly, but closing it back up didn't force the dashboard to refresh — only opening did. Now every sensor transition, open or closed, refreshes the status display immediately. Automation timing is unaffected: the existing debounce still exclusively governs when HVAC actually pauses or resumes for a door/window event.

## [0.5.19] — 2026-07-12

- Feat #486: Climate Advisor can now hear the QuietCool whole-house fan's physical RF wall remote (via the gunkl/quietcool-house-fan ESPHome firmware's event entity) and honor a timer selection made at the remote. Previously, pressing '8 hours' on the remote had no effect on CA's own automatic fan-off timing — CA would still shut the fan off on its usual ~30-90 minute grace period, contradicting what the person just told the fan to do. Now, when an optional Fan RF Remote Event Entity is configured, a 1/2/4/8/12-hour remote timer selection sets the duration of CA's fan manual-override grace period, so CA backs off for exactly as long as the user asked. Fully optional and non-breaking: leave the field blank and nothing changes. See docs/fan-remote-spec.md for the firmware event contract and mapping.

## [0.5.18] — 2026-07-12

- Fix #434: optional entity settings can now actually be cleared. Previously, if you'd set a Home/Away toggle, Vacation toggle, Guest toggle, fan entity, fan-state entity, or a custom outdoor/indoor temperature-source entity and later wanted to stop using it, clearing the picker and hitting Save & Close did nothing — Climate Advisor kept reacting to the old entity even though the UI says 'leave blank if you don't use that feature'. The options flow now removes a field you've emptied, so leaving it blank truly unsets it (occupancy falls back to Home; vacation/guest default to off).

## [0.5.17] — 2026-07-11

- Fix #480: when Climate Advisor's coordinator update fails (the failure that took every climate_advisor_* entity unavailable simultaneously during the Issue #478 incident), the dashboard used to keep confidently showing the last-known automation/fan status with zero indication anything was wrong — you'd have no way to know CA had silently stopped working until you noticed the numbers looked stale. The Status card now shows ⚠ Climate Advisor unavailable since HH:MM — <error> the moment an update fails, and the underlying error/failure-count record is now written to disk, so it survives an HA restart and is still readable even after HA's own log retention has rotated past the event — the exact gap that made the original incident's root cause unrecoverable.
- Fix #481: fixes a false-positive comfort log entry that could make it look like the house was too cold overnight when it wasn't. The incident-detection subsystem that powers compliance/history review was comparing live indoor temperature against the flat daytime comfort band (e.g. 68°F) even during the overnight sleep window, where a lower sleep-band floor (e.g. 64°F) is the real, actively-applied target — so indoor temps that were genuinely comfortable within the sleep band (e.g. 66°F) could still log a 'comfort_undertemp' incident. Incident detection now resolves the same currently-active band (sleep/away/vacation-aware) that the dashboard's target-heat/cool fields and every setpoint-writing automation handler already use, so the incident log only reflects violations the occupant actually experienced.
- Fix #482: no user-visible change (latent-risk hardening). Closes two real gaps found during Issue #478's investigation in the fan-off manual-vs-automation classification path. (1) The fan physical-state drift-reconciliation self-correction (_reconcile_fan_physical_drift()'s off-command) now stamps the same _fan_command_pending/_fan_command_time bookkeeping every other WHF command site already sets, matching the existing pattern, so coordinator._async_fan_entity_changed() can suppress the resulting state-changed event as CA-caused instead of risking a misclassification as a manual fan-off (which would start a spurious grace period and temporarily block automated free cooling/HVAC control). (2) Every outgoing WHF fan/switch service call now carries a real HA Context (automation.py's new _call_fan_service_with_context()), and coordinator._async_fan_entity_changed() checks event.context.id/parent_id against it as an additional, authoritative CA-attribution signal alongside the existing _fan_command_pending/30-second timing heuristic (kept as-is, not replaced — context propagation through third-party fan/switch integrations, especially a one-way RF transmitter with no feedback of its own, is not guaranteed reliable by HA core). Every provenance decision (matched or not) is now logged at DEBUG so a future investigation has direct evidence instead of needing cross-source timestamp archaeology, and a genuinely external fan change's Context id is surfaced as diagnostic data in the Activity Report payload.
- Fix #483: if a manual thermostat override starts a grace period and Climate Advisor's own automation decision independently converges on the same HVAC mode (and, for heat/cool modes, the same effective setpoint) the override already produced, the override is now adopted instead of silently sitting out the rest of the grace window. Checked both pre-expiry (inside apply_classification(), so convergence is recognized as soon as the next classification cycle agrees — not just at the timer's natural expiry) and at natural grace expiry (skips the misleading 'your override has expired' notification when nothing was actually reverted). Deliberately conservative: only HVAC-mode overrides are eligible; setpoint-only overrides and fan/door-window grace types are unchanged (see KNOWN_FIXES[483] for the full scope boundary). New Activity Report event 'override_adopted'.

## [0.5.16] — 2026-07-11

- Fix #476: no user-visible change. Migrates all 10 remaining coordinator-dependent test scenarios (grace-period lifecycle, override detection/confirmation/self-resolve, bedtime+override interaction, cancel-override, restart behavior) to the coordinator-level Tier A harness built in #474 — closing out the full scope of #472's original investigation. Found and fixed 3 more real harness bugs along the way: a scheduler ordering bug where a coordinator listener's own state dispatch didn't settle before the next scenario event (silently misattributing timestamps to unrelated timers), an unpatched dt_util.parse_datetime() returning a MagicMock and crashing thermal-observation code, and async_track_time_change/interval callbacks (briefing/wakeup/bedtime) being constructed as coroutines but never awaited. Also fixed engine._sensor_check_callback being clobbered by an engine-only stub even in coordinator mode, breaking grace-expiry re-pause detection. Every migrated scenario was verified load-bearing via a real revert test (temporarily disabling the specific guard it protects, confirming failure, then restoring) — test-infrastructure only, no changes to coordinator.py/automation.py.

## [0.5.15] — 2026-07-10

- Fix #474: no user-visible change. Adds coordinator-level Tier A test harness coverage — a real ClimateAdvisorCoordinator can now be constructed headlessly over dispatching FakeHass/FakeScheduler fakes (real state-change events, real timers), closing a gap where 12 scenarios covering override detection, away-setback correctness, and grace-period behavior had no automated regression guard. Also deletes an 18-line hand-approximation of the coordinator's real override-detection state machine that had already drifted stale (test-infrastructure only — tools/sim_harness/, tools/simulate.py; no changes to the integration itself).

## [0.5.14] — 2026-07-10

- Fix #470: the chart's predicted-indoor curve could disagree with its own displayed target band overnight on nights where an adaptive sleep setpoint applied and sleep_heat/sleep_cool were left at their defaults (not explicitly configured) — the prediction curve silently used a flat default sleep floor while the band shown alongside it used the thermal-model-adjusted one. Also completes Phase B (coordinator single- source): the chart's target-band schedule is now computed once per request instead of twice.

## [0.5.13] — 2026-07-10

- Fix #468: the AI Activity Report and Investigator's thermal-model sections could show an empty learning-health summary and a blank thermal equilibrium temperature even when the dashboard's Comfort Score sensor showed real rejection/observation data for the same moment — three AI-context call sites queried the thermal model without the per-observation-type health data the dashboard already includes, producing a structurally incomplete result for no reason. One of the three had already computed that exact data a few lines above for its own display and simply never passed it along. Now all three match what the dashboard sees.

## [0.5.12] — 2026-07-10

- Fix #466: no user-visible change. Continues Phase B (coordinator single- source): added target_temp/target_temp_low/target_temp_high to coordinator.data so ai_skills_activity.py and ai_skills_context.py stop independently re-fetching the thermostat entity to derive the same values. api.py's dashboard status endpoint deliberately keeps its own live read — it powers the ca_target_heat/cool divergence check (#402/ #462), whose entire purpose is comparing CA's computed target against the real thermostat right now, not a snapshot that can be up to 30 min old.

## [0.5.11] — 2026-07-10

- Fix #464: no user-visible change. Starts Phase B of the architecture- consolidation direction (coordinator single-source) by adding coordinator.get_hvac_runtime_today() as the one place today's live HVAC runtime is computed, replacing an identical formula that was copy-pasted byte-for-byte in coordinator.py, ai_skills_context.py, and ai_skills_activity.py. No drift had occurred yet, but any future change to the formula (e.g. excluding paused/away time) would have needed to be applied in 3 places to avoid the AI Activity Report and Investigator silently diverging from the dashboard.

## [0.5.10] — 2026-07-10

- Fix #462: the dashboard's setpoint-divergence indicator (ca_target_heat/cool) could show the wrong intended target while the home was in away or vacation mode — it never accounted for occupancy at all, so it displayed the comfort or sleep band even though the thermostat was actually being held at the (wider) setback band. Routed through the same select_comfort_band() function every real setpoint-writing code path already uses, so this indicator can no longer silently drift from what the thermostat is actually doing. Also corrected the fallback used when sleep_heat/sleep_cool aren't explicitly configured, from the flat daytime comfort temps to the documented sleep defaults (64/72°F), matching what the thermostat is actually set to overnight in that configuration.

## [0.5.9] — 2026-07-10

- Fix #460: no user-visible change (confirmed via unit tests and a positive control). Consolidated the 'should this comfort/setback code path defer because occupancy is away/vacation' gate — previously phrased 3 different (but logically equivalent) ways across automation.py's setpoint paths (_set_temperature_for_mode, handle_bedtime, handle_pre_cool, handle_morning_wakeup) — into a single should_defer_to_occupancy_setback() function. No drift had occurred yet, but the risk was live: a future change to which occupancy modes should defer could easily be applied to 3 of the 4 sites and miss the 4th, the same class of bug already found once in #458.

## [0.5.8] — 2026-07-10

- Fix #458: the AI Activity Report could misreport the whole-house fan as a contradiction ('hvac_mode=off but hvac_action=fan') during the brief window where CA detects and self-corrects a stale WHF on/off flag (Issue #423's 'active (unconfirmed)' state) — that specific fan state was missing from this report's allow-list of expected fan activity, even though the dashboard status card already handled it correctly. Consolidated the two independently-written checks (coordinator.py, ai_skills_activity.py) onto one shared predicate so this class of drift can't recur; also fixed a second latent gap the consolidation surfaced: a confirmed-running manual fan override wasn't suppressing the coordinator's own internal contradiction-warning event either.

## [0.5.7] — 2026-07-10

- Fix #456: no user-visible change (confirmed via differential testing and a positive control). Consolidated the nat-vent 'hard exit floor' formula — the sleep-aware threshold below which an active free-cooling session ends outright — from 3 independent implementations down to 1. Two automation.py call sites (check_natural_vent_conditions, nat_vent_temperature_check) previously recomputed this formula inline instead of using the already-pure, already-tested fan_thermostat_decision.py version — the same 'sibling function silently drifts' bug class behind issues #400/#402/#417. No drift had occurred yet here, but the risk was live: a future fix to one copy could easily miss the other two.

## [0.5.6] — 2026-07-10

- Fix #454: no user-visible change. Extracted the shared shape behind the nat-vent gate's old-vs-new differential comparator (shadow-mode instrumentation, the Call/ComparisonRun result shape, substitution mode) into a reusable base so each upcoming pure decide_*() extraction gets a comparator by supplying only which production method and pure function to wire together, instead of a new copy-pasted comparator file. A first cut of the refactor introduced an import-order bug that broke the CLI comparator tool (resolving the production class before the module that installs test HA stubs) — caught by running the tool directly, not just the test suite, and fixed before merge.

## [0.5.5] — 2026-07-10

- Fix #452: no user-visible change. Continues the nat-vent architecture-reset direction (v0.5.1) into the test suite — 14 test helpers that hand-copied production logic (API view dispatch, sensor attributes, coordinator status strings) because HomeAssistantView couldn't be instantiated in tests now exercise the real classes directly. Along the way this caught and fixed a stale test assertion that had silently drifted from production: the bedtime status line's expected setpoint used an old comfort-temp-plus-delta formula that stopped matching the real sleep_heat/sleep_cool config keys, so the old test was passing against logic that no longer runs.

## [0.5.4] — 2026-07-10

- Fix #449: found the real reason a whole-house fan could stay off for hours overnight after being turned off outside of Climate Advisor (e.g. a wall switch or the device's own remote) — in dual-entity setups (a control switch plus a separate power-detection sensor), the control entity's Home Assistant state can silently keep saying 'on' even though the fan is truly off, since it's a one-way command with no feedback of its own. A plain 'turn on' command sent to an entity Home Assistant already believes is on can be silently dropped before it ever reaches the device. Climate Advisor now checks the power-detection sensor before every command: if the control entity and the sensor already agree, nothing is touched; if they disagree, it forces a real transition (off, briefly, then on — or the reverse) so the command actually reaches the fan. Confirmed against real device history from an actual overnight incident. Only affects dual-entity whole-house-fan setups — single-entity setups and HVAC-fan-mode ventilation are unchanged.

## [0.5.3] — 2026-07-10

- Fix #446: an automated self-correction (Issue #423's fan physical-drift check fixing its own stale belief about whether the fan was on) was reported in the Activity Report as 'Grace period started (manual)' — telling you that you turned the fan off when nobody did. It's now correctly labeled as an automation-triggered grace period.
- Fix #446: after a restart, if a fan kept appearing as 'running without CA warrant' (e.g. a thermostat's own circulation schedule CA can't durably override with a single command), CA re-issued the same correction attempt every few minutes for up to 45 minutes. It now waits 5 minutes between correction attempts for the same condition, while still keeping a persistently-stray fan visible in the logs.

## [0.5.2] — 2026-07-10

- Fix #444: the Activity Report could show the same 'Comfort band applied' line 2-3 times in a row for the exact same setpoint — most visibly right after an HA restart, when the startup sequence and the regular classification cycle both independently re-announced the identical band within the same minute. The underlying thermostat command was always correct; only the notification was duplicated. A short-window dedup now suppresses a redundant announcement of an unchanged band, without ever skipping the actual setpoint command.

## [0.5.1] — 2026-07-10

- Fix #439: the initial setup wizard could write stale sleep-temperature defaults into a brand-new install — Fahrenheit sleep fields, and all six Celsius setpoints, were hardcoded and never picked up the household-matched defaults shipped in 0.5.0. Every unit now derives its default directly from the same shared constants, so new installs get the intended values.
- Fix #440: on a warming-trend night, if natural ventilation ended earlier than its originally scheduled close time — for any reason, including the window simply being closed — the overnight pre-cool AC trigger stayed on the old schedule instead of stepping in right away. It now reacts to nat-vent actually ending and moves the AC trigger earlier when that saves time, never later.
- Feat #438: the default comfort/setback/sleep temperatures shipped for fresh installs (and any config relying on an unconfigured fallback) now match a real, tuned household configuration instead of arbitrary round numbers — comfort 68°F/74°F, setback 63°F/79°F, and a flat sleep target of 64°F/72°F that's cooler than daytime comfort, not warmer. Fixed 3 latent bugs found along the way where a hardcoded fallback had silently drifted from the value it was supposed to mirror (a setpoint-inconsistency check, the chart's fan-activity prediction, and the away/vacation display in the daily briefing).
- Fix #437: on a warming-trend night, the overnight pre-cool phase (which lowers the AC ceiling to bank cold thermal mass before the next hot day) could silently become a no-op — it computed a target but immediately clamped it back up near daytime comfort, so no extra cooling ever happened even though the system reported pre-cool as active. The clamp now anchors to the sleep temperature range instead of the daytime one, so pre-cool can use its full intended range. This also closes #436: the chart's target-band display and the real overnight setpoint can no longer show different pre-cool numbers, since both now compute the target the same single way.
- Fix #435: if you run natural ventilation with no whole-house fan or HVAC-fan device configured (relying on manually-opened windows instead), the activity report could show a confusing 'Nat-vent fan on/off' entry claiming device "none" turned on or off — even though nothing happened, since there's no fan to control in that setup. The cycling check now only reports a fan transition when one actually occurred.

## [0.4.74] — 2026-07-08

- Fix #427: overnight whole-house-fan nat-vent sessions were being torn down and re-adopted every 5-15 minutes for hours, showing repeated 'fan running (untracked)' and 'startup reconcile' notifications even though the window never closed. The proactive floor-exit check (which predicts an imminent floor crossing from the thermal model) was comparing indoor temperature against the flat daytime comfort floor instead of the lower overnight sleep floor, so during the sleep window it believed the floor was already breached hours before it actually was and kept ending the session for no reason. It now uses the same sleep-aware floor as every other nat-vent exit/reactivation check, so sessions persist correctly through the night and the fan only cycles the way it's supposed to.

## [0.4.73] — 2026-07-08

- Fix #428: 'Your Next Action' could tell you to open a window or turn on a fan to cool down even when it was hotter outside than inside — advice that would have made things worse. It now checks live outdoor temperature (the same free-cooling direction guard already used by the economizer/nat-vent logic) before ever suggesting a window or fan, covers the mirrored heating-direction case, and won't repeat advice that's redundant with what you've already done or what automation is already doing.

## [0.4.72] — 2026-07-06

- Fix #424: fan mode 'Both' (whole house fan + HVAC fan simultaneously) is no longer selectable during setup or in options — a proper per-device redesign for two independently-tracked physical fans was judged too risky to build on top of the already-fragile fan-reconcile logic (site of the recent #423 incident), so the option is removed instead. Existing installs configured with 'Both' are automatically migrated to 'Whole house fan' the next time the config entry loads.

## [0.4.71] — 2026-07-06

- Fix #423: a whole-house fan could get stuck showing 'active (unconfirmed)' for hours after physically turning off, with nat-vent never resuming even though conditions clearly favored free cooling. Root cause: the fan-reconcile logic that runs after a thermostat-internal fan blip always trusted the thermostat's own fan attributes as "the fan is running" — correct for a furnace/AC blower, but wrong for a physically separate whole-house fan switch, which could get silently "adopted" as running when it was actually off. It now checks the real configured fan's own reported state for whole-house-fan setups. Also added a background check that self-corrects a stuck fan-status flag within about 10 minutes if it ever disagrees with the real device, instead of only showing 'unconfirmed' in the UI.

## [0.4.70] — 2026-07-05

- Fix #418: two remaining nat-vent exit paths (closing the last open window, and the fast free-cooling-reversal check that runs on every temperature update) now go through the same unified exit handling the other paths already used. The fast-loop path had a real bug — it could mark the session as 'paused, waiting for the window to close' while still turning the HVAC back on into that open window. Closing the last window now restores HVAC and lets it settle into the right mode within a few minutes (previously instant) — a deliberate tradeoff for consistency.

## [0.4.69] — 2026-07-05

- Fix #420: AI Investigation reports now flag when a report was cut off before Claude finished writing it (hit the configured max response length), instead of silently showing an incomplete report as if it were 'Completed'. The dashboard now shows a clear truncation warning and a log WARNING is emitted so you know to raise 'Investigator Max Response Length' in AI settings and re-run.

## [0.4.68] — 2026-07-05

- Fix #417: overnight nat-vent no longer flickers between 'nat-vent' and 'paused — door/window open' every few minutes while the window stays open the whole time. The reactivation gate that decides whether nat-vent can resume was using the flat daytime comfort floor even during the sleep window, so indoor temperatures that were perfectly fine relative to the (lower) sleep floor kept reading as 'too cold' and repeatedly shutting the session down. It now uses the same sleep-aware floor the fan-cycling logic already used.

## [0.4.67] — 2026-07-04

- Fix #415: the Status card no longer shows a stale nat-vent target temperature (e.g. 'nat-vent (target 71°F)') that could disagree with the correct cycling band shown right below it (e.g. '64°F–66°F'). The status string is cached for up to 30 minutes while the cycling band is recomputed live on every dashboard load, so the two could drift apart across a sleep-window transition. The status string now just says 'nat-vent' — the live cycling band is the only place the temperature is shown.

## [0.4.66] — 2026-07-04

- Fix #413: restart-cause diagnostics (added in #403) now correctly classify real HA restarts and deploys as 'version_changed' or 'user_restart' instead of always showing 'unknown'. The persistence step was wired to async_shutdown(), which only runs on config-entry unload/reload — not on a normal Home Assistant restart. A new EVENT_HOMEASSISTANT_STOP listener now persists the same shutdown diagnostics on the restart path that actually happens in practice.

## [0.4.65] — 2026-07-04

- Fix #411: nat-vent floor-exit decisions and false comfort-violation alarms during correct WHF cycling are now consistent; a stuck thermostat setpoint disagreement self-corrects instead of retrying forever.

## [0.4.64] — 2026-07-03

- Fix #409: streamlined the Status card's nat-vent display — removed the duplicate target temperature (previously shown twice), removed the redundant 'Natural ventilation'/'nat-vent' double-naming, and dropped the unverified 'windows open' prefix (nat-vent can be active without any window physically open; real window state is already shown by the dedicated Doors/Windows card).

## [0.4.63] — 2026-07-03

- Fix #407 follow-up: removed the standalone 'Natural Vent' dashboard card — its cycling-band and AC-assist info is now shown as a supplemental line on the main Status card instead of a separate card, per the project's 'no new cards, extend existing ones' dashboard convention.
- Fix #407: the dashboard Status card no longer shows a stale daytime nat-vent target (e.g. 71°F) overnight during the sleep window — it now matches the Natural Vent card's correct sleep-window target (e.g. 65°F).

## [0.4.61] — 2026-07-03

- Fix #405: HVAC writes no longer stay permanently blocked after a whole-house-fan nat-vent session ends with the fan already off at a restart/coalesce boundary. reconcile_fan_on_startup()'s 'no-fan' decision now releases any stranded HVAC suppression flag (_pre_fan_hvac_mode) the same way a normal fan deactivation does, instead of only clearing the fan-tracking flags — previously the home could be left with no automated cooling response for the rest of the day.

## [0.4.60] — 2026-07-03

- Fix #402: whole-house-fan nat-vent could silently stop controlling the home for hours overnight instead of cycling through the sleep window. Two causes: (1) `fan_thermostat_check()` — the tick-level safety check that runs far more often than the 30-minute classification cycle — still used the flat daytime `comfort_heat` floor even during the sleep window, so it always ended the nat-vent session prematurely before the correct sleep-window cycling (fixed in #374) ever got a chance to run. (2) Once that premature exit fired, `apply_classification()` legitimately arms `cool` mode as a compressor backstop — but that permanently blocked the fan's own re-activation check, which required the thermostat's armed mode to be literally "off" even though the compressor was never actually running. Both fixed: the tick-level floor check is now sleep-aware, and re-activation now checks whether the compressor is actively calling instead of the armed mode string.
- Fix #402: root-caused and fixed a related ceiling-guard/nat-vent oscillation — whole-house-fan archetypes have no compressor-assist model by design, but the ODE ceiling guard's escalation branch didn't check that before arming AC, causing repeated escalate/reactivate bursts with redundant thermostat writes whenever nat-vent briefly paused.
- Fix #402: bedtime setback tracking — a manual-override skip now correctly records the reason, and (a deeper related bug found while fixing it) days classified `hvac_mode="off"` — the majority case in mild climates — now correctly record that the sleep-band setback was applied; previously neither "applied" nor "skipped" was ever recorded for those nights.
- Fix #402: nat-vent exit/assist events now all carry a `fan_device` field identifying which physical fan mechanism was involved; the single-setpoint dashboard card now shows a "(CA: X)" divergence annotation when the real thermostat setpoint diverges from CA's intended target, matching the indicator the dual-setpoint card already had.
- Fix #403: CA now logs its own version at startup and shutdown and classifies why it restarted — a routine version-change deploy, a user-initiated Home Assistant restart/stop, or an unexplained (crash-like) restart — and shows that cause on the restart boundary marker in the AI activity report, instead of leaving restarts unexplained.

## [0.4.59] — 2026-07-02

- Fix #400: nat-vent dashboard/status showed the daytime comfort-band target (e.g. 71°F) even during the overnight sleep window, after Issue #374 already fixed the fan's actual cycling target to follow sleep_heat + hysteresis (e.g. 66°F) overnight. The fan was behaving correctly, but coordinator.py's get_debug_state() independently recomputed the target with a hardcoded daytime-only formula, so the status page never reflected the #374 fix. The dashboard now mirrors the same sleep-vs-daytime logic used by the fan itself.

## [0.4.58] — 2026-07-02

- Fix #396: The status card could show "waiting for coalescing" indefinitely after an HA restart with no clue why. Live diagnostics confirmed the #392 decision lock was never the cause (nothing was holding it) — the real blocker is that the coalesce check only runs once weather data is available, and the weather entity can stay unavailable for a long time after restart. The status card now says "starting — waiting for weather data" in that specific case instead of the misleading generic "waiting for coalescing".

## [0.4.57] — 2026-07-02

- Fix #396: Added diagnostics to pinpoint a startup-coalescing regression introduced by #392's automation decision lock — after that fix, the status card could show "waiting for coalescing" indefinitely after a restart, with no way to tell what was stuck. The decision lock now tracks and logs which method holds it and for how long, with checkpoint logging through the coalesce call chain and a new `decision_lock_holder` / `decision_lock_held_seconds` status field. This is diagnostics only — the underlying hang itself is not yet confirmed fixed; the next occurrence will name the exact stuck step.

## [0.4.56] — 2026-07-02

- Fix #392: Whole-house fan (WHF) and AC could fight each other in a repeating off→cool→off→cool loop roughly every 5 minutes — the ODE ceiling guard applied the same "switch to AC once indoor crosses the ceiling" rule to both fan archetypes, but a WHF is mutually exclusive with AC and physically guaranteed to keep cooling the house as long as outdoor air is cooler than indoor, so the ceiling number never applied to it. The ceiling check is now archetype-aware, HVAC writes are structurally blocked while a WHF session owns the thermostat (previously only enforced by convention), fan activation/deactivation are now idempotent, and automation decisions are serialized so independently-triggered handlers can no longer race on shared state.
- Fix #392: Activity Log lines for fan events now show which fan (hvac_fan/whf/both) actually fired instead of a generic "fan" label.

## [0.4.55] — 2026-07-02

- Fix #390: Whole-house fan status could show "off (manual override)" for up to 30 minutes after the fan was actually confirmed running — the coordinator listener that detects the fan_state_entity confirming physical on/off silently dropped the event once a manual override was already active, so the displayed status only caught up at the next scheduled poll. Now a coordinator refresh is requested immediately so the status reflects reality within one cycle.

## [0.4.54] — 2026-07-02

- Fix #388: Climate Advisor was missing from the Integrations page in Settings → Devices & Services — v0.4.53 set manifest.json integration_type to 'helper', which Home Assistant's frontend excludes from the Integrations dashboard and routes to the Helpers tab instead. Corrected to 'service', the accurate HA taxonomy value for a full custom integration.

## [0.4.53] — 2026-07-02

- Feat #384: HACS compliance — integration_type field added to manifest, dynamic README version badge replaces hardcoded string, state file permissions hardened (0o600), HACS knowledge base added to docs.

## [0.4.52] — 2026-07-02

- Fix #382: AI investigator streaming now shows live text as the LLM responds — chunks are flushed to the browser immediately via aiohttp drain(). Previously all chunks buffered until EOF, so the user saw no progress until the full report arrived at once.

## [0.4.51] — 2026-07-02

- Fix #380: AI investigator streaming — 'Generating…' loading overlay now hides when the first chunk arrives so live text is visible. Button and spinner restore immediately on completion instead of waiting for TCP close.

## [0.4.50] — 2026-07-02

- Feat #376: Day-type classification thresholds (Hot/Warm/Mild/Cool) are now configurable in Settings → Day-Type Thresholds. Defaults remain 85/75/60/45°F so existing users see no change until they opt to adjust.
- Feat #376: Thresholds display in the user's chosen temperature unit (°F or °C) with slider inputs and ascending-order validation.
- Feat #376: Config entry migrated from version 15 → 16; existing installations receive the default threshold values automatically on upgrade.

## [0.4.49] — 2026-07-02

- Fix #376: ODE/OLS prediction math (_build_predicted_indoor_future) now runs in a thread-pool executor instead of directly on the HA event loop — eliminates periodic event-loop blocking on every coordinator refresh cycle and morning briefing.
- Fix #376: Chart data API endpoint (get_chart_data) also offloaded to executor — same ODE computation ran inline on every chart panel load.
- Fix #376: HACS compliance — official Anthropic SDK usage documented in ClaudeAPIClient docstring; bundled JS libraries (Chart.js, Hammer.js, chartjs-plugin-zoom) attributed with upstream URLs in index.html.

## [0.4.48] — 2026-07-02

- Feat #377: AI investigator context is now built from 11 independently-testable provider functions in a new ai_skills_context module — replaces the 773-line monolith with a thin orchestrator.
- Feat #377: Focus-aware provider selection — specifying a focus keyword (thermal, fan, nat-vent, etc.) skips irrelevant providers, reducing token usage ~40% on focused runs.
- Feat #377: KNOWN_FIXES injected into AI context are now version-scoped — only entries that are partially unfixed, just deployed, or not yet deployed are included, eliminating stale bug history from mature installations.
- Feat #377: GitHub issues are now cached (24h open, 30d closed) — no live API fetch on every investigation; stale cache returned on network error.
- Feat #377: AI investigator now streams — first content visible in ~3–5 seconds via SSE; structured sections rendered on completion. Non-streaming callers unchanged.

## [0.4.47] — 2026-07-02

- Feat #374: Nat-vent nighttime cycling now targets sleep_heat (the sleep floor) instead of stopping at sleep_cool. Fan cycles off at sleep_heat, back on at sleep_heat + 2×hysteresis, keeping the home just above the sleep floor without over-cooling.
- Feat #374: Fan events now carry a fan_device field (whf/hvac_fan/both) so logs and the activity report distinguish WHF from HVAC fan blower activity.
- Feat #374: Status card now shows separate Fan (WHF) and Fan (HVAC) rows. WHF status cross-checks physical state and warns when CA's internal flag disagrees with the device.

## [0.4.46] — 2026-07-01

- Feat #370: Nat-vent (WHF/HVAC fan) now continues past bedtime when outdoor air is below the sleep target — free cooling closes the gap before handing off to the compressor. Fan stops automatically when indoor reaches sleep_cool. Fixes stale _natural_vent_active flag after bedtime fan deactivation.

## [0.4.45] — 2026-07-01

- Fix #369: add diagnostic logging to nat-vent paused-by-door reactivation gate.

## [0.4.44] — 2026-07-01

- Feat #367: Status pane Conditions card combines day type badge, trend direction/magnitude, and current outdoor temperature into a single card. HVAC Mode card now shows indoor temperature inline. Standalone Day Type, Trend, and Indoor cards removed.

## [0.4.43] — 2026-07-01

- Fix #365: Fan status now correctly shows 'running (manual override)' when the user manually turns on a WHF and CA records it as an override (not adopted as nat-vent). Previously showed 'off (manual override)' even though the fan was physically running.

## [0.4.42] — 2026-07-01

- Fix #363: WHF fan status sensor now shows 'running (untracked)' when the whole-house fan is physically on but CA's flags are clear — reads fan_state_entity (Type 2) or fan_entity (Type 1) via _get_fan_physical_state().

## [0.4.41] — 2026-07-01

- Feat #361: Added fan_state_feedback config flag. When OFF (default), CA operates in command-only mode — asserting desired fan state idempotently without reading back entity state. Prevents false override detection from command-echo entities. When ON, enables physical state feedback for WHF installations with a dedicated state sensor.

## [0.4.40] — 2026-07-01

- Fix #359: Fan cancel now correctly re-asserts setpoint after ecobee comfort-program echo.
- Fix #359: Fan running untracked after grace expires now reconciled via post-grace callback and periodic backstop.
- Fix #359: User turning fan ON under nat-vent-eligible conditions now triggers nat-vent adoption (not override).
- Fix #359: AI activity investigator now tracks fan ownership across timeline, annotating nat-vent events when user controls the fan.
- Feat #359: Whole-house fan dual-entity support — optional separate state sensor (fan_state_entity) for Type 2 WHF installations.

## [0.4.39] — 2026-06-23

- Fix #354: Activity Record now shows indoor/outdoor temp at thermostat decision events.

## [0.4.38] — 2026-06-23

- Feat #352: Analysis tab — single dropdown card replaces three-section layout; report type selector (Activity Record / AI Activity Report / AI Investigative Analysis) with adaptive time window and controls. Download .md and Submit GitHub Issue available for all three types. Debug and Analysis tabs swapped in tab bar order.

## [0.4.37] — 2026-06-23

- Feat #352: Activity Record — new deterministic event timeline (no AI required) with indoor/outdoor temperature columns. Available on the Analysis tab with Copy, Download .md, and Submit GitHub Issue actions. AI Activity Report and AI Investigative Analysis now have their own dedicated sections with separate generate buttons; AI sections show a disabled notice when AI is not configured. Tab renamed from 'AI' to 'Analysis'.

## [0.4.36] — 2026-06-21

- Fix #347: Fan no longer stays running (untracked) indefinitely after thermostat starts it autonomously between AC cycles. CA now reconciles on every hvac_action transition to 'fan' — adopts as nat-vent if conditions allow, or turns it off.

## [0.4.35] — 2026-06-20

- Fix #345: Prediction Engines debug panel now shows correct confidence for k_solar (was always 'none' regardless of observation count) and k_active_hvac (confidence was previously absent from the panel entirely).

## [0.4.34] — 2026-06-20

- Fix #343: Prediction Engines debug panel now shows only confidence level per parameter — stale 'since' dates (which were frozen at first observation and never updated on EWMA changes) and redundant observation counts have been removed.

## [0.4.33] — 2026-06-20

- Fix #341: nat-vent active during sleep window no longer sets two conflicting thermostat setpoints every 30 minutes all night — one write per cycle (sleep band) instead of two.
- Fix #341: 'Grace started' activity report entry now shows what triggered it (e.g. 'fan override (manual fan change)') in the Settings column instead of a blank.
- Fix #341: fan manual override now emits its own timeline event showing the fan state change (e.g. 'fan: on->auto') so the reason for the 90-min grace period is visible without reading the Decisions section.

## [0.4.32] — 2026-06-19

- Fix #339: Occupancy→away/vacation no longer arms HVAC setback while windows/doors are open. HVAC stays off; occupancy mode is recorded for correct setback on resume. Status now shows 'paused — away (setback deferred: windows open)' when both conditions are active.

## [0.4.31] — 2026-06-19

- Fix #338: nat-vent + AC assist — band re-armed when nat-vent activates from pause; aggressive_savings gate prevents compressor through open windows; comfort band re-armed immediately when windows close on warm/mild days.

## [0.4.30] — 2026-06-19

- Fix #337: HVAC no longer runs with windows/doors open — apply_classification now enforces HVAC off whenever paused, on both hot and cold days.

## [0.4.29] — 2026-06-18

- Fix #335: Sleep setback was overridden every 30 minutes after bedtime on installations configured via the HA UI (time selector). The HA time selector stores times as 'HH:MM:SS' but _in_sleep_window() only handled 'HH:MM', causing a silent parse failure and falling back to the daytime comfort band on every 30-min cycle.

## [0.4.28] — 2026-06-17

- Fix #333: Bedtime 'Next Automation' label and chart sleep band now show the configured sleep temp (e.g. 73°F), not the trend-adjusted value. The warming-trend modifier was never applied to the thermostat at bedtime — only the mid-night pre-cool event uses it. Cool + cooling-trend and heat + warming-trend users no longer see a phantom ±2°F offset.

## [0.4.27] — 2026-06-17

- Fan activity now appears in the Activity Report with its trigger source. CA-commanded fan changes (min-runtime, economizer, whole-house, reconcile, thermostatic, nat-vent) emit fan_activated/fan_deactivated, and the thermostat's own blower running uncommanded (e.g. between AC cooling cycles) now logs a deduped 'Fan running (untracked)' event with the inferred source — so fan activity is no longer invisible in the report.

## [0.4.26] — 2026-06-17

- Chart Vent bar: the forecast (right of 'Now') now renders green-only (ventilation armed/planned) — blue is reserved for live/historical fan that is physically running, removing the confusing green→blue flip at 'Now'. Removed the two Vent legend keys.

## [0.4.25] — 2026-06-17

- Fix #330: The Activity Report's per-event table is now built deterministically in Python (no longer LLM-generated). The Settings column is always populated on band/setback rows (e.g. 'setpoint: 72°F Cool (64°F Heat)') and on deduplicated ×N rows — ending the recurring empty-Settings defect. A renderer registry covers every event type, with a safe default for any new type and a coverage test that flags unhandled events.
- Fix #331: The chart's Fan and Win Rec bars are merged into one Vent bar (blue = fan physically running, green = nat-vent armed or windows recommended); the HVAC bar now shows compressor-only states (heating/cooling). Fixes the fan appearing ON while thermostatically off.

## [0.4.24] — 2026-06-17

- Fix #327: The HVAC/whole-house fan can no longer run indefinitely. A thermostatic fast loop now re-checks on every indoor OR outdoor temperature change and stops the fan the moment outdoor ≥ indoor (free cooling gone) or the home has cooled to the comfort floor — no more waiting up to 30 minutes. On restart, startup coalescing reconciles a running fan (adopt as nat-vent if eligible, otherwise turn it off), and a manual fan change is treated as a timed override that is reclaimed on expiry or restart. The economizer also no longer starts the fan when it is warmer outside than inside.

## [0.4.23] — 2026-06-16

- Fix #326: Pre-cool now surfaces in the Next Automation card (next to bedtime setback, morning wake-up, etc.) instead of as a footnote under Status. Removed the hardcoded 'tonight' label — the trigger time itself conveys when. 'Next Action' renamed to 'Next User Action' to distinguish occupant advice from scheduled automations.

## [0.4.22] — 2026-06-15

- Fix #325: Four async_call_later callbacks in automation.py were missing the @callback decorator — HA emitted a thread-safety WARNING on every setpoint verify and fan verify event. The two lambda shortcuts (setpoint retry + setpoint verify) are now named @callback functions; the two fan-verify undecorated defs also get the decorator. No behavior change; eliminates the runtime warning.

## [0.4.21] — 2026-06-15

- Fix #323: Automation Time card now shows local HH:MM instead of the raw ISO timestamp.

## [0.4.20] — 2026-06-15

- Fix #258 CI: test infrastructure patches for pre-cool feature — isinstance guard in _build_predicted_indoor_future prevents MagicMock comparison errors; pre-cool stub attributes added to coordinator factory in test_hvac_session_detection and test_temperature_sensors; test_target_band updated to document correct warming-trend sign convention (modifier=-2.0 lowers cool ceiling, not raises it). All 50 golden scenarios pass.

## [0.4.19] — 2026-06-15

- Feat #258: Trend-aware overnight pre-cool — on warming-trend nights CA now banks cold thermal mass by lowering the AC ceiling mid-night (after nat-vent window closes or 4h before wake, whichever is later). Nat-vent suppresses AC pre-cool when it already achieved the target. A morning guard prevents the pre-cool target from dropping below comfort_heat + 2°F. Status card and chart target band both show the pre-cool dip. Sign-convention bug fixed: warm-trend modifier now correctly lowers the sleep ceiling (pre-cool) instead of raising it (energy setback).

## [0.4.18] — 2026-06-15

- Fix #321: HA restart no longer causes spurious manual overrides. A 5-minute startup coalescing window suppresses override detection; at the 5-minute mark CA evaluates sensor states and nat-vent conditions, then applies the correct operating mode with full INFO logging of every command issued.
- Fix #321: Grace period stuck-at-0 now self-heals. If the grace expiry callback is ever lost, the next 30-minute evaluation cycle detects the stale grace_end_time, logs an ERROR, and force-clears the override so automation resumes.
- Feat #321: Natural ventilation now acts as an active thermostat targeting the midpoint of the comfort band. The fan cycles on when indoor reaches midpoint+1°F and off at midpoint-1°F, re-evaluated on every thermostat temperature tick. Fan status surfaced as 'nat-vent (session active, fan idle)' when session is active but fan is idling between cycles.

## [0.4.17] — 2026-06-14

- Feat #320: Add step-by-step logging for contact sensor debounce and nat vent gate evaluation. When a window opens, logs now show: sensor detected, debounce timer start/expiry time, gate check values (outdoor/indoor temps, thresholds), and which specific guard (forecast or thermal floor) blocked activation. The next_automation sensor now shows 'Evaluating door/window sensors' with the expiry time during the debounce window.

## [0.4.16] — 2026-06-14

- Docs #261: Documented that heat-only and cool-only HVAC systems are unsupported. CA requires a system with both heating and cooling capability. Single-mode systems will not receive commands for their unsupported mode — this is expected behavior. See docs/02-ARCHITECTURE-REFERENCE.md.

## [0.4.15] — 2026-06-14

- Fix #318: Sleep setpoint config no longer blocks users from setting sleep temperatures cooler or warmer than daytime comfort bounds

## [0.4.14] — 2026-06-14

- Fix #313: Fan commands no longer trigger false manual-override detection. When Ecobee reverts its setpoint after a fan mode change, the coordinator now suppresses the setpoint-change override check for 30s after any fan command (matching the existing guard on hvac and temp commands).
- Fix #313: After every fan activation or deactivation, CA schedules a 30-second verify-and-repair callback. If the thermostat's setpoint has drifted more than 0.6°F from what CA commanded, CA re-asserts the correct setpoint — so any delayed Ecobee state report arrives within the temp-command recency window and is not misread as an override.
- Fix #313: Natural ventilation no longer exits when outdoor and indoor temperatures are equal. Equal temps mean neutral airflow (no benefit but no harm); only when outdoor is strictly warmer than indoor does nat-vent exit due to airflow reversal.

## [0.4.13] — 2026-06-14

- Fix #185/#310: solar_phase_offset_h now re-fits daily from the chart_log passive-daytime windows (incremental 2-day lookback). Previously, the one-shot startup backfill flag was persisted, so the fit ran exactly once and then never again — solar phase estimation was frozen from the first time the dashboard was opened. Now _maybe_run_periodic_solar_phase_fit() fires once per calendar day after the backfill completes.
- Feat #312: CA now estimates solar phase offset from AC duty cycle patterns when passive-window observations are unavailable (common in summer when AC runs during peak solar hours). A secondary EWMA (α=0.07, min 3 qualifying days) accumulates AC-based estimates without contaminating the primary passive EWMA. A 5-tier resolver picks the freshest available estimate; a 90-day staleness gate ensures stale home-specific data is still preferred over the generic prior.

## [0.4.12] — 2026-06-13

- Fix #184/#308: k_solar confidence is now graded (none/low/medium/high) based on committed solar_gain observation count — thresholds: low ≥20, medium ≥50, high ≥100. Previously hardcoded to 'none' permanently regardless of how many observations had been collected.
- Fix #185/#308: _run_solar_phase_chart_log_fit() now emits structured INFO log lines at entry, window filtering, EWMA update, and no-qualifying-windows exit — making it possible to diagnose why solar_phase_offset_h is or isn't learning from chart_log passive windows.
- Fix #308: tools/learning_db.py --model now includes a Solar Model section showing solar_phase_offset_h, observation_count_solar, confidence_k_solar, and a rejection summary.

## [0.4.11] — 2026-06-13

- Fix #290: Grace expiry UI refresh, bedtime recovery on HA restart, setpoint validation, and AI report Settings column display.
- Fix #263: After an HA restart with a door or window open, automation no longer stays paused indefinitely. Pause state is no longer persisted across restarts; the door/window state-change listener re-detects open sensors within ~5 minutes and re-pauses cleanly — eliminating the race where slow cloud reconnect left the home with HVAC off and no nat-vent for up to 30 minutes after restart.

## [0.4.10] — 2026-06-13

- Fix #295: On hot days, CA no longer holds the pre-cool temperature offset (−2°F) after the home reaches the comfort ceiling. Once the pre-cool target is met, a _pre_condition_achieved flag is set and the ceiling reverts to the configured comfort setpoint for the rest of the day — preventing unnecessary overcooling.
- Fix #301: CA no longer uses heat_cool dual-setpoint mode. Every thermostat command is now a single climate.set_temperature call containing both the mode (cool or heat) and the single relevant setpoint — CA sets the bound that matters and lets the thermostat manage its own band internally.
- Fix #301: If the thermostat does not accept a commanded setpoint within 10 seconds, CA automatically retries the same command 15 minutes later. The retry is cancelled if a newer command has been issued in the meantime.
- Fix #301: README now documents that thermostats must have their built-in schedules and comfort programs disabled, and their hold type set to 'hold until I change', for CA to operate correctly.

## [0.4.9] — 2026-06-13

- Fix #299: CA setpoint writes to the Ecobee thermostat now bypass HA's deduplication filter. Every setpoint command sends an intentionally-offset pre-write followed by the exact target, guaranteeing the command reaches the physical thermostat even when HA's optimistic state already matches the target.
- Fix #299: Dual-setpoint (heat_cool) writes no longer include hvac_mode in every call. The mode switch is sent only when the thermostat is not already in heat_cool mode, preventing the Ecobee from applying its comfort-program setpoints (65/75) instead of CA's commanded values (e.g. 68/74).
- Fix #299: CA now verifies that reported thermostat setpoints match its commanded values within 1°F before treating a state change as a confirmation. When setpoints differ by more than 1°F in heat_cool mode the event is treated as an Ecobee comfort-program reassertion, not a confirmation, preventing false-positive override suppression.
- Fix #299: handle_bedtime() now skips the setpoint write if another setpoint command was issued within the last 30 seconds, eliminating a startup race where the coordinator's initial classification cycle and the sleep-window bedtime handler both fired and produced a double-write that triggered the Ecobee comfort-program reversion.
- Fix #299: Fallback default temperatures in _set_temperature_for_mode() corrected from 68°F/76°F to 70°F/75°F, matching the documented comfort defaults.

## [0.4.8] — 2026-06-13

- Fix #293: After every HA restart, CA no longer treats a heat_cool thermostat state as a manual override. The startup check now recognises heat_cool as CA-compatible with cool/heat classifier outputs, preventing a spurious 30-min grace period that blocked automation each morning.
- Fix #293: When natural ventilation ends (door/window sensors close), CA now uses the dual-setpoint heat_cool command for capable thermostats instead of reverting to single-setpoint cool mode. Ecobee users no longer see the band drop from [68/74] to a single 72°F setpoint after every ventilation cycle.
- Fix #293: AI activity investigator now includes active thermostat setpoints (single-setpoint temperature and dual-setpoint low/high) in its context block so the AI can explain pre-cool offsets and band boundaries in morning summaries.
- Fix #293: GitHub issue titles generated from the dashboard no longer include a redundant 'Climate Advisor: ' prefix; the full AI-generated summary is used up to 100 characters.

## [0.4.7] — 2026-06-13

- Fix #290: Grace period expiry now immediately triggers a coordinator refresh so sensor entities reflect cleared override state without waiting up to 30 minutes.
- Fix #290: On HA restart, if the system is in the sleep window and no manual override is active, bedtime setback is re-applied on the first classification cycle (prevents sleeping at daytime comfort temps after a restart mid-night).
- Fix #290: After every climate.set_temperature or _set_temperature_dual() call, a 10-second validation callback checks whether the thermostat accepted the commanded setpoints; mismatches are logged as ERROR with commanded vs reported values.
- Fix #290: AI activity report Settings column now correctly shows setpoint changes: override_detected event payload includes old_setpoint_f and new_setpoint_f fields that the annotation code uses to build the [settings: setpoint: X°F→Y°F] string.

## [0.4.6] — 2026-06-12

- Fix #286: climate.set_temperature for dual-setpoint (heat_cool) thermostats now includes hvac_mode='heat_cool' in the service payload. Without this key the Ecobee integration silently ignored the setpoints and reverted to its internal hold values within 1 second. Log now shows actual service values (post-unit-conversion) so unit-mismatch issues are diagnosable from logs alone.

## [0.4.5] — 2026-06-12

- Fix #284: Door/window close and dashboard Resume now correctly restore both heat and cool setpoints in heat_cool (dual-setpoint) mode. Previously, _set_temperature_for_mode() silently returned without writing when the classification used heat_cool — leaving the thermostat at whatever the Ecobee's own schedule had set until the next 30-min coordinator cycle.
- Fix #284: AI investigator context now includes target_temp_low and target_temp_high from the live thermostat entity — absence of these fields made Issue #281 root cause analysis inconclusive.
- Fix #284: CA dashboard now shows a (CA: X/Y) indicator when live thermostat setpoints diverge from CA's configured comfort band by more than 1°F.

## [0.4.4] — 2026-06-12

- Fix #282: HA restart now clears all override and grace state (clean slate). CA starts in fresh automation mode after every restart. Override state and grace timers are no longer carried over. The 5-minute startup settling window remains.
- Fix #282: Manual grace expiry now notifies the user by default. Message updated to: 'Your manual thermostat override has expired. Climate Advisor has resumed automated control.'
- Fix #282: Brief thermostat adjustments that self-revert within the confirmation window now send a notification: 'treated as transient, CA continues normal operation.'
- Fix #282: Changing thermostat mode while an override grace is active now restarts the confirmation window for the new mode, rather than being silently ignored.

## [0.4.3] — 2026-06-12

- Fix #277: Whole-house fan now suppresses HVAC while active (sets thermostat off; restores prior mode when fan stops). Running AC while exhausting conditioned air is no longer possible.
- Fix #277: All sensors closing now stops the whole-house fan even when natural ventilation was not the trigger — the whole-house fan serves no purpose with windows sealed.
- Fix #277: CA's own HVAC-off command (which asserts fan_mode=auto as a side effect) no longer triggers a spurious fan manual-override grace period. Cloud thermostat echoes arriving after the 30s guard window are now suppressed.
- Fix #277: A single thermostat event that includes both a setpoint change and a fan_mode change now triggers at most one override response — setpoint wins. Previously, CA's coordinator re-application produced both a setpoint override and a fan grace period simultaneously.
- Fix #277: Activity report event log now places setpoint values in the Settings column for override_detected entries. AI investigator flags events that occur at exact automation intervals as timing-coincident (may be automation-caused).

## [0.4.2] — 2026-06-11

- Fix #239: CA's own fan activation no longer triggers a spurious manual-override grace period. When CA calls climate.set_fan_mode for natural ventilation, the fan_mode echo from a cloud thermostat can arrive after _fan_command_pending has already cleared. A new _fan_command_time timestamp guard (_is_recent_fan_command, 30 s) mirrors the existing _is_recent_temp_command pattern and suppresses false override detection. Parallel fix to #221/#225.

## [0.4.1] — 2026-06-11

- Fix #269: Manual overrides now correctly detected in heat_cool (dual-setpoint) mode. Four bugs fixed: CA's own mode command no longer triggers a false fan override grace period (cloud-thermostat echo arrives after the 30s guard); heat_cool → cool mode switch is now detected as a manual override; dual setpoint changes (target_temp_high/target_temp_low) are now visible and trigger a grace period; hvac_mode now captured in incident records.
- Fix #264: Economizer (comfort-band fan assist) no longer re-applies the full classification setpoint when it exits, overriding a user's manual adjustment during the fan-only period.
- Fix #266: Dashboard Status tab now shows the actual band setpoints [heat_floor/cool_ceiling] for heat_cool thermostats rather than a single target_temperature.
- Fix #190: Forecast pipeline — tomorrow's high no longer shows as day-after-tomorrow in negative-UTC-offset timezones after 5 pm (evening UTC rollover). Reference date is now local calendar date; forecast entries are matched by raw API date.
- Feat #193: Activity report now includes a full event log (last 12 h, chronological) and a per-override detail section showing each manual setpoint change with time, direction, and duration. The Timeline section reflects the complete sequence, including automation re-assertions after an override cleared.

## [0.4.0] — 2026-06-10

- Feat #249: Thermostat-is-the-controller — Climate Advisor now programs a comfort band [comfort_heat, comfort_cool] and lets the thermostat's own deadband hold it, instead of switching HVAC off and running a 30-minute supervisory loop. The home pre-heats cold mornings up to comfort and cools warm afternoons by itself; natural ventilation keeps the band armed (free cooling stays free while the heat floor stays defended); aggressive_savings widens the band. away/vacation/sleep use setback bands. Single-mode thermostats arm the threatened edge; dual heat_cool thermostats hold both edges with one command.
- Fix #247: The ODE ceiling guard now escalates to AC when outdoor stays below indoor but ventilation can't hold the comfort ceiling (re-occurrence of #218's incomplete fix). Under the #249 band model this is the misprogramming backstop; the comfort band is the primary defense.

## [0.3.56] — 2026-06-08

- Fix #220: Manual override now cleared when occupancy transitions to away or vacation — automation resumes correctly after user leaves home; override no longer silently persists
- Fix #221: Away-mode setback no longer falsely detected as manual override — automation-issued setpoint change on occupancy transition correctly attributed to automation
- Fix #222: Away/vacation setback now uses correct mode-aware setpoint — cool-mode thermostat correctly receives setback_cool (79°F), not setback_heat (61°F) (critical bug: wrong setpoint caused AC to run to 61°F all day while away)
- Feat #223: Closed-loop simulation feedback system — production incidents auto-generate pending BSpec scenarios; simulation_loop.py validates them; Tests dashboard tab surfaces results; approve_pending_test API promotes to golden
- Fix #227/#199: Grace period timer restored after HA restart — timer re-scheduled on startup if grace was active; override auto-clears if timer already expired (previously: restart destroyed timer; system stuck with 0 min remaining until user clicked Resume)
- Fix #229: Simulator alignment overhaul — six simulator divergences from production fixed; three-way audit protocol added; occupant-first framing and simulator mirror rules encoded in process policy
- Fix #230: Grace period expiry now converges to scheduled automation state — bedtime setback suppressed during grace is applied when grace expires (previously: grace expiry resumed from daytime classification; occupant slept at wrong temperature)
- Fix #231: Nat-vent exits at home comfort ceiling when occupancy is away — nat_vent_away_ceiling_exit fires when indoor >= comfort_cool while away; free cooling within home band; HVAC setback handles the rest

## [0.3.55] — 2026-06-03

- Fix #190: _get_forecast() switches to local date + raw forecast date — tomorrow's forecast no longer shows day-after-tomorrow in evening hours (UTC rollover bug in negative UTC offset timezones)
- Feat #193: AI activity report gains event log section and override detail section — recent events and manual override history visible in generated reports
- Fix #197: Setpoint-only thermostat change now enters manual grace period — user adjusting target temperature without changing mode correctly detected as override
- Fix #203: Sensor health comprehension guarded against int instrumentation keys — integration no longer raises TypeError on health data with numeric keys
- Fix #204: Bedtime setback and morning wakeup respect active manual override — automation defers scheduled setpoint changes when user has active override in effect
- Fix #205/#206: Three activity report and override detection fixes: false override_detected events from automation fan actions eliminated (compound command-pending guard); timeline now renders as markdown table with Time|Event|Source columns; markdown tables render correctly in the dashboard panel (frontend renderer added)
- Fix #208: Activity report time window now respected — event log filters to requested hours (was hardcoded 24h); reports >36h include HISTORICAL DAILY SUMMARIES per-day table from learning records

## [0.3.54] — 2026-05-30

- Fix #172: Predicted indoor temperature no longer drops suddenly at sleep time — ODE uses classification.hvac_mode for today's mode (prevents evening forecast-high flip); hvac_mode passed explicitly to both ODE functions (prevents wrong Q branch on sleep setback)
- Fix #174: chart_log time sourcing unified — dt_util.now() replaces datetime.now(UTC) in get_entries() and _maybe_prune() for consistent behavior across production and tests
- Fix #176: DailyRecord accumulated counters survive HA restart mid-day — _async_send_briefing() preserves hvac_runtime_minutes, manual_overrides, and 6 other fields when replacing _today_record on same calendar day; state saved on HVAC off
- Feat #177: AI Investigator noise reduction — abandonment reasons pre-classified (operational vs quality-failure), count discrepancy ≤1 suppressed as flush lag, pending observations removed from context; new investigate-ca-report Claude Code skill with 5-phase triage taxonomy
- Feat #180: GitHub issue submission modal restored — Submit GitHub Issue button in investigation panel, config flow GitHub Integration step, default title 'Climate Advisor: Investigative Analysis'
- Feat #186: window_compliance denominator in AI investigator context — shows '0.6667 (2 of 3 windows-recommended days)' to prevent AI misinterpretation

## [0.3.53] — 2026-05-20

- Fix #170: Setpoint-only overrides now enter manual grace period immediately — CA no longer resets thermostat after user adjusts target temperature without changing mode (handle_setpoint_override() bypasses confirmation window; CONFIG_METADATA description corrected)

## [0.3.52] — 2026-05-20

- Feat #166: AI Investigation Analysis — feedback loop (helpful/not helpful/wrong), unified investigation view with history tab, GitHub issue submission from the dashboard
- Feat #164: Chart forward navigation into predicted future — '>' button advances beyond current time using physics-simulated indoor ODE results
- Fix #162: Chart forward navigation after historical re-fetch — advances from the retrieved anchor timestamp instead of jumping to current time

## [0.3.51] — 2026-05-19

- Fix #158: Investigation history panel shows full report text — AI no longer duplicates findings across sections in multi-section reports

## [0.3.50] — 2026-05-18

### Fixed

- **Thermal: `"samples": []` key removed from HVAC obs dict** (#156): `_start_hvac_observation`
  created the observation dict with both `"samples": []` and `"active_samples": []`. Because
  Python dicts return the first matching key, `obs.get("samples", ...)` always returned `[]`
  regardless of how many samples had accumulated in `active_samples`. All HVAC observations
  were silently discarded at commit time — `k_active_cool` and `k_active_heat` could never be
  learned despite AC or heat cycling normally. `"samples"` key removed; all HVAC commit paths
  now read `active_samples` and `post_heat_samples` explicitly.

- **Thermal: Startup recovery now correctly handles HVAC pending observations** (#156):
  The startup recovery loop (run on HA restart to continue or abandon in-flight observations)
  used `obs.get("samples", [])` for all types. For HVAC types, this always returned `[]` due
  to the key-shadow bug, so every pending HVAC observation was abandoned with `n=0` on every
  HA restart. Recovery is now phase-aware: `post_heat` phase reads `post_heat_samples`
  (min_s = `THERMAL_MIN_POST_HEAT_SAMPLES`); `active` phase reads `active_samples`
  (min_s = 1 — any sample worth recovering). Backward-compat fallback retained for
  pre-fix persisted observations.

- **Thermal: `_abandon_observation` now reports real sample count in rejection log** (#156):
  Rejection log `n` field was always computed from `obs.get("samples", [])` — the shadowed
  empty list — so all HVAC rejection entries showed `n=0` regardless of actual sample count.
  Fixed to read the correct key per type (`active_samples` for HVAC active-phase,
  `post_heat_samples` for post-heat, `samples` for rolling-window types).

### Added

- **Thermal: Event-driven sampling during active HVAC phase** (#156): `_async_thermostat_changed`
  now appends a sample to `active_samples` whenever a thermostat state change occurs while HVAC
  action is active. A 60-second decimation gate prevents duplicate samples. Short HVAC cycles
  (1–4 min) that complete between 5-min polling ticks previously accumulated only 1 sample
  (0 OLS pairs); they now accumulate 3–10 event-driven samples, making `compute_k_active_single_point`
  much more likely to succeed on short-cycling thermostats.

- **`learning_db.py --pending` flag** (#156): Shows in-flight observations from the
  `pending_observations` dict — type, phase (`active`/`post_heat`), elapsed time, sample
  counts, and peak indoor temperature. Run during a live HVAC cycle to confirm samples are
  accumulating correctly.

- **`learning_db.py --rejections` enhancements** (#156): The rejection log output now includes
  a top-reason summary table at the bottom (reason code, count, percentage). New `--type TYPE`
  filter narrows output to a specific obs_type (e.g., `--rejections --type hvac_cool`).

- **AI investigator: Thermal pipeline health coverage** (#156): A new
  `=== THERMAL OBSERVATION PIPELINE ===` context section is added to the investigator's
  context. Per-type rows show committed/rejected counts, top rejection reason codes, and
  `NEVER LEARNED` flags when `k_active_cool` or `k_active_heat` is `None`. Pending in-flight
  observations are listed with phase and sample count. `THERMAL PIPELINE HEALTH rules` in the
  system prompt instruct the AI to flag 0-committed HVAC types and repeated `new_session_started`
  abandonments as pipeline failures rather than leaving them implicit in null model fields.

## [0.3.49] — 2026-05-18

### Added

- **Chart: Automation Setpoints overlay** (#153): Replaces the "Thermostat Setpoint"
  overlay (which was empty all warm season because it read the hardware `target_temperature`
  attribute, null when HVAC is off). The new overlay reads two always-present defense lines
  derived from the target band schedule: a heat threshold (amber, lower bound) and a cool
  threshold (blue, upper bound). Both are on by default. The setback step at bedtime is now
  clearly visible as the heat line drops from `comfort_heat` to the configured sleep setpoint
  at `sleep_time` and rises again at `wake_time`.

- **Chart: Future activity bars** (#153): HVAC, Fan, and Windows Recommended activity bars
  now extend into the future with predicted state shown at 40% opacity. Predictions derive
  from today's classification (`hvac_mode` intent), natural ventilation conditions computed
  from the hourly forecast, and windows-recommended logic applied to forecast outdoor vs.
  predicted indoor temperatures. A vertical separator marks the now boundary between solid
  historical bars and faint future bars.

## [0.3.48] — 2026-05-17

### Added

- **Bedtime setback visibility** (#151): `handle_bedtime()` now emits `bedtime_setback` and
  `bedtime_setback_skipped` events to the structured event log, making all skip/fire paths
  observable by the AI investigator. `DailyRecord` gains five new fields:
  `setback_heat_applied_f`, `setback_cool_applied_f`, `setback_depth_f`,
  `setback_was_adaptive`, and `setback_skipped_reason`. Previously, the on-mode warm/mild
  nights took a silent pass (correct behavior); that pass is now logged as `reason="hvac_off"`.
  Doc error in §6a: Away row now correctly says "Skip" rather than "Apply bedtime setback".

- **`learning_db.py --daily [N]`** (#151): New `--daily` flag prints the last N nightly
  setback records (date, day type, mode, applied temp, depth, adaptive flag, skip reason).
  Default: 30 nights. Useful for diagnosing whether setback has been firing on heat/cool
  nights or silently skipping all warm-season nights.

- **Chart: Thermostat Setpoint overlay** (#151): The chart now captures the thermostat's
  `target_temperature` at every 30-min poll and exposes two new API fields:
  `historical_setpoint` (actual past setpoints) and `predicted_setpoint` (derived from
  the target band — lower bound in heat mode, upper in cool mode, null in off mode). The
  dashboard renders these as a stepped purple/magenta line with solid past, dashed future,
  and faint-dotted forward-fill during off-mode periods. Toggle via the Thermostat Setpoint
  overlay checkbox.

## [0.3.47] — 2026-05-17

### Fixed

- **AI activity report: k_active_hvac shows None** (#149): `_format_engine_status_for_ai`
  read `hvac_info.get("k_active_heat")` directly — always None. The real shape nests
  these values under `hvac_info["value"]["heat"]` and `hvac_info["value"]["cool"]`. Fixed
  to read nested keys; added chain tests covering the full `get_engine_status()` →
  formatter path.

- **AI activity report: comfort band false positives** (#149): The cross-validation check
  flagged any indoor temp below `comfort_heat` with zero tolerance. Thermostat deadband
  (±0.5–1.5°F) made these false alarms routine. The check now acquires
  `swing_heat_f_display` / `swing_cool_f_display` from the thermal model (default
  `THERMAL_SWING_DEFAULT_F` = 1.5°F) and only flags when the shortfall strictly exceeds
  the learned swing.

- **AI activity report: section repetition** (#149): Added `DEDUPLICATION RULE` to
  `_SYSTEM_PROMPT` with exclusive section role definitions. SUMMARY / TIMELINE /
  DECISIONS / ANOMALIES / DIAGNOSTICS each have a non-overlapping scope; one-line
  cross-references are allowed, verbatim restatement is not.

- **Thermal: HVAC swing peak capture at HVAC-off** (#149): `_end_hvac_active_phase`
  previously did not sample indoor temperature at the HVAC-off moment. `peak_indoor_f`
  was updated only at 30-min poll cycles, making swing measurements based on stale data.
  The method now appends a final active sample at HVAC-off and updates `peak_indoor_f`
  if the shutoff temperature exceeds the prior peak.

## [0.3.26] — 2026-04-22

### Added

- **Sleep temperatures** (#101): New `sleep_heat` and `sleep_cool` config fields give
  users independent overnight setpoints separate from the away setback. Config entry
  migrates from v14 to v15 automatically; defaults preserve prior adaptive setback
  depth.
- **AI Investigator: version context and GitHub issue awareness** (#105): The investigator
  now reads the running integration version at startup and has access to the project's
  open and closed GitHub issues, enabling it to correlate symptoms with known fixes.
  Live rolling status updates during investigation replace the static progress message.
- **Thermal modeling v2: physics-based prediction** (#114): OLS regression over the full
  post-heat decay curve replaces the broken single-point model. Parameters `k_passive`,
  `k_active_heat`, and `k_active_cool` are learned from observed data; a
  `PendingThermalEvent` state machine tracks observation windows across HA restarts.
  Legacy field aliases preserved for backward compatibility.
- **Natural ventilation directional guard** (#115): Activation now requires
  `outdoor < indoor` (directionally beneficial airflow). A symmetric exit condition
  (`outdoor ≥ indoor`) was added to all three activation sites and the continuous
  condition checker. `natural_vent_delta` is now solely a ceiling tolerance above
  `comfort_cool` when indoor is hot.
- **Temperature Setpoints settings section** (#112): New `"setpoints"` category in
  `CONFIG_METADATA` and a dedicated options wizard step group all six temperature targets
  (comfort, setback, sleep) together. Category order in the settings tab:
  Core → Temperature Setpoints → Sensors → Fan → Schedule → Advanced → AI Settings.

### Fixed

- **Predicted indoor spike at bucket boundary** (#106): Thermal lag treated as an index
  offset (wrong physics) combined with hard bucket boundaries at 60°F/70°F caused a
  7.6°F instant jump in predicted temps at 11 PM on cool nights. Fixed with first-order
  exponential smoothing (α = 1/lag_h) and linear interpolation over ±2°F transition
  zones in `_outdoor_conditional_diff`.
- **Wildly incorrect predicted indoor temperatures** (#104): `compute_predicted_temps`
  used `setback_cool = 80°F` for overnight hours on warm/mild days and re-anchored
  daytime drift to `comfort_cool` every hour instead of accumulating. Corrected setpoint
  logic and accumulation model.
- **Win Rec / Windows bars drop to zero on HVAC events** (#117): Three event-driven
  `_chart_log.append()` call sites omitted `windows_open` and `windows_recommended`,
  defaulting to `False` on every HVAC state change. All three now read current sensor
  and classification state.
- **Outdoor temperature spikes in chart** (#110): Short HVAC cycles under 30 minutes
  were missing from chart data, and override events were reading the climate entity's
  indoor sensor as the outdoor temperature.
- **HVAC bar shows continuous heating in fan circulation mode** (#109): `hvac_action=
  "fan"` remapped to "heating" even when `fan_mode="on"` (continuous circulation). Fix
  reads `fan_mode` attribute and skips remap for any non-auto fan mode.
- **HVAC bar time alignment** (#103): Bar chart start/end times now align with
  temperature curve swings and track zoom/reset correctly.
- **Sleep temperatures buried under Schedule in settings** (#112): `sleep_heat` and
  `sleep_cool` had `category: "schedule"` since v15, grouping them with time fields.
  Changed to `category: "setpoints"`.
- **Sleep temperature ordering constraints removed** (#108): Config flow no longer
  enforces that sleep temps must fall strictly between setback and comfort bounds.
- **Status page showing °F when °C configured** (#100): Status tab cards now respect
  the configured temperature unit.
- **Thermal observation pipeline broken on `hvac_action="fan"` thermostats** (#93):
  Running-detection guard `if new_action and old_action` never fired for thermostats
  reporting `hvac_action="fan"` during heating cycles. Fixed to check set membership.
  `state_contradiction_warning` events now emitted to the structured event log (not
  only to AI narrative text).
- **`windows_recommended` did not reflect current outdoor conditions** (#111): The
  recommendation now evaluates whether opening windows would keep or move indoor temp
  toward the comfort zone, and suppresses the recommendation during extreme conditions.
- **Fan running untracked, chart indicator missing, timezone inconsistency** (#113):
  Fan state reclaimed after HA restart; fan indicator restored in chart; AI report
  timestamp corrected to UTC; investigator awareness of thermostat swing added.
- **Timezone audit: UTC/local bugs across predicted indoor and forecast** (#107): Seven
  timezone bugs fixed. Critical: forecast builder was reading key `"time"` instead of
  HA's `"datetime"` — all predicted indoor data silently dropped. Also fixed:
  naive/aware datetime mix, UTC/local date mismatch in forecast day selection near
  midnight, and naive AI report timestamps.
- **HVAC bar displaying incorrect "heating" state** (#102): Resolved with #93/#100
  combined fix batch.

### Changed

- Config entry schema version: **v14 → v15** (sleep temperature fields; migration is
  idempotent and backward compatible).
- `compute_bedtime_setback()` now checks explicit sleep temp config first; adaptive
  fallback retained for installs without sleep temps configured.
- `_build_predicted_indoor_future` now uses HA's `"datetime"` forecast key (with `"time"`
  fallback), `dt_util.as_local()` conversion, and `sleep_heat`/`sleep_cool` for overnight
  setpoints.

### Infrastructure

- **Simulator occupancy and thermostat-mode support** (#98): Simulator models internal
  `_occupancy_mode` state driven by `occupancy_change` events; warm-day setback scenarios
  explicitly documented as `simulator_support: false` with rationale. Manifest signing
  enforced for golden scenarios.
- **10 golden scenarios promoted**: Natural ventilation directional guard scenarios from
  #115 and related regression cases promoted from `pending/` after production validation.
- Config entry VERSION bumped to 15 in `config_flow.py`.

---

## [0.3.18] — (prior release)

See [GitHub release history](https://github.com/gunkl/ClimateAdvisor/releases) for prior
versions.
