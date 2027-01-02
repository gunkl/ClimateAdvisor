<!-- Nav: ← [02-ARCHITECTURE-REFERENCE.md](02-ARCHITECTURE-REFERENCE.md) | → [zone_part.py](../custom_components/climate_advisor/zone_part.py) | ↔ [claude.md, New features are zone parts](../claude.md) -->

# Zone Parts — Territory Spec (Tier 3)

Issue #2113. How a feature plugs into a zone without growing `coordinator.py`.

## Anchors

| Question | Short answer | → Full answer |
|---|---|---|
| Where does a new feature go? | A `ZonePart` subclass in its own module, a `PartSlot` on the coordinator class and its name in `ZONE_PARTS`. | [Adding a feature](#adding-a-feature) |
| What does the coordinator keep? | Startup, the planning cycle, shutdown, and the order in which a change at the thermostat is looked at. | [Who owns what](#who-owns-what) |
| When is each step of a part called, and in what order? | Restore, start, update every cycle, save, stop; always in `ZONE_PARTS` order. | [Life cycle](#life-cycle) |
| How does a part reach the zone? | Only through `self.host` (`ZoneHost`). | [The host](#the-host) |
| How do I move an older feature out? | Check first, move it unchanged in a change of its own, check again. | [Moving a feature](#moving-a-feature) |
| Which decisions are hard to undo? | Saved keys and their format, entity ids, setting names, event names. | [Doors](#one-way-and-two-way-doors) |
| Which features are still in the coordinator? | See the list. | [Progress](#progress) |
| How is the automation engine split? | The same way, with a smaller base: an `EnginePart` and its own host. | [Engine parts](#engine-parts) |

## Who owns what

- **The coordinator runs the zone:** startup, the 30-minute planning cycle, shutdown and Home Assistant's updates. The
  cycle (`_async_update_data_impl`) and a change at the thermostat (`_async_thermostat_changed`; `manual_changes` says
  whose change it was) are short sequences of named steps; add to the step it belongs to, not to the sequence.
- **A part owns one feature:** its rules, its state, its timers and listeners, its Activity events and what it says on
  Status. Pure decisions stay in a module without Home Assistant (`early_start.py`), the part is the live side
  (`early_start_live.py`).
- **Each value has one owner.** Only its owner changes it. Everyone else asks: `coordinator.arrival.preparing`.

## Life cycle

A part implements only the steps it needs.

| Step | Called | Rules |
|---|---|---|
| `restore(raw)` | loading the zone, before anything runs | Tolerate anything: the file may be damaged or from another version. |
| `async_start()` | once, in `async_setup` | Subscribe and arm timers. Every callback goes through `host.scoped`. |
| `apply_setting(data)` | a setting was saved without a reload | Take over only this feature's settings. |
| `update()` | every planning cycle, before the zone's temperatures are worked out | Decide again. Never write to the thermostat here. |
| `to_state()` | every save | Plain JSON. Empty means nothing is stored. |
| `stop()` | unload, always | Cancel every timer and listener. A second call is harmless. |

Arm timers with `host.call_later` or `host.call_at`: a zone that is shutting down then arms nothing.

`ZONE_PARTS` is the one place that sets the order, and the order matters: "Start early" plans before the arrival window,
which plans around it. A part that fails to restore, update or stop is logged and the others go on.

A feature that already stored several keys overrides `load` and `save` instead of `restore` and `to_state`. New features
use one key.

Status sentences keep their own explicit order in `StatusLive._automation_status_core`, because the first match wins. The
feature's part supplies the code and values, the `status` part decides the rank.

## The host

`ZoneHost` is the short list of things a part may ask of its zone: settings, the engine, occupancy, temperatures, a task,
a save, a refresh. Reads are live, nothing is cached.

- Need something else? Add it to `ZoneHost` under a name that says what it means for the home. That is a visible choice.
- Never keep the coordinator in a part, and never reach through the host to it.
- Need another feature? Go through the host (`host.early`) and call its public methods.

`PartSlot` builds a part on first use, so a coordinator that a test makes without `__init__` has its parts too. The real
one builds them all in `__init__`, on the event loop.

## Adding a feature

1. Pure decisions in `<feature>.py`, with no Home Assistant.
2. `class <Feature>Live(ZonePart)` in `<feature>_live.py`.
3. On the coordinator: `<feature> = PartSlot(<Feature>Live)` and its place in `ZONE_PARTS`.
4. The module in `.strict-typing` and `tools/coverage_floors.json`.

No new `self._...` on the coordinator, no new branch in `__init__`, `async_setup`, `async_shutdown` or the state file.

## Moving a feature

Move a feature before a major change to it, in a separate change. When fixing a bug in a feature that is still in the
coordinator, always suggest the move to the maintainer; fix the bug first if it is urgent.

**Before**
- *Duplication:* list the code elsewhere that does the same thing. Reuse the existing helper; don't carry a copy along.
- *Scope:* list every method and attribute that belongs to the feature, and what stays.
- *Blast radius:* list everyone who reads or calls them: engine, API, assistant, sensors, dashboard, tests, tools, the
  simulation harness, and tests that read `coordinator.py` as text. Search strings too (`getattr`, patches).
- *Doors:* list what is hard to undo (below) and how it stays the same.

**The move**
- Behaviour, wording, logs, events and saved data stay the same. A bug found on the way is reported, not fixed in the move.
- Callers use the part (`coordinator.fireplace.status()`). Don't leave forwarding methods behind.
- Tests change names only, never expected results.

**After**
- *Duplication:* nothing exists twice, and the old methods and attributes are gone.
- *Scope:* the change holds only the move.
- *Blast radius:* every reader on the list still works, and no string still names the old place.
- Checks that read source files cover the new file (`tests/helpers/part_files.py` finds parts by itself).
- Saved state written before the move loads after it, and the other way round.

## Engine parts

The automation engine (`automation.py`) decides what the thermostat and the fan are told, in one fixed order. That order
stays in the engine; a subject with its own rules, state and timers becomes an **engine part** (`engine_part.py`).
"Moving a feature" above applies unchanged. What differs from a zone part:

- **No life cycle.** The engine calls a part's methods where the code used to stand: the order of the steps is part of
  the behaviour. A part that saves something has `to_state()` and `restore(state)`; one with timers has `cleanup()`. The
  engine calls them from its own save, restore and cleanup, and the saved keys stay as they were.
- **On the engine:** `<slot> = PartSlot(<Part>)`, nothing else. No forwarding methods: callers say
  `engine.fan_owner.activate(...)`.
- **The host stands beside the part**, as a subclass of `EngineHost`, and holds only what this part asks. What several
  parts ask belongs in `EngineHost`.
- **A part never writes what somebody else owns.** The owner gets a method that says what happens for the home
  (`natural_vent.adopt_nat_vent_session`), and the host calls it. Nobody else writes a part's state:
  `tests/test_engine_parts_static.py` checks both.
- **A part that decides has `decision_facts()`** and passes it to its host. `engine_inputs.decide()` asks the object it
  calls for it; without it the facts of that call are silently dropped. `tests/test_engine_state_ownership_static.py`
  checks it.
- **A new part also joins** `.strict-typing`, `tools/coverage_floors.json`, the weekly mutation tests
  (`tools/mutation_tests.json`, `setup.cfg`) and the table below. Tests that replace the clock or the log replace them in the
  part's module.

| Slot on the engine | Module | Owns |
|---|---|---|
| `fan_owner` | `fan_owner.py` | The fan: every command to it, who runs it, the occupant's own changes, the minimum hourly run, holds after a stop, the blower's test minutes |
| `heat_or_cool` | `heat_or_cool.py` | Heating or cooling: which side of the comfort range is guarded, when it changes, what ran last on each side |
| `radiator` | `radiator_stop.py` | Radiators and underfloor heating: the heating runs of the last hours, the overshoot limiter, the early stop before bedtime |
| `steering` | `setpoint_steering.py` | What is added to the comfort target on its way to the thermostat: another room's reading, humid overcool; which thermostat steers; the adjustments in force |
| `whf_safety` | `whf_safety_enforcer.py` | The whole-house fan's safety check: when it runs, what it stops, when heating and cooling may come back |
| `window_cooling` | `window_cooling.py` | Window cooling (the economizer): when it starts and ends, its phase, the fan it runs for it |
| `natural_vent` | `natural_ventilation.py` | Natural ventilation: when a session starts and ends, what it remembers of one, what the thermostat gets at each end |
| `fan_limits` | `fan_limits.py` | When the fan may not run: humid outdoor air, outdoor air the household calls unsuitable, no indoor reading |

## One-way and two-way doors

| Door | Examples | Rule |
|---|---|---|
| Two-way: easy to undo | method and module names, where code lives, the order of steps with the same outcome | Decide and note it |
| One-way: stays with users | saved keys and format, entity ids, setting names, event and service names, what the thermostat does | Unchanged in a move; the maintainer decides |

## Progress

| Feature | Part |
|---|---|
| Start early | `early` |
| Arrival window | `arrival` |
| Time-of-use (high-cost periods) | `tou` |
| Fireplace | `fireplace` |
| Heat sources and backup | `sources`, `source_learning`, `away_off` |
| Heating-run recording and the rates learned from it | `cycles` |
| Radiator / underfloor: model, watched runs, early stop, overshoot limiter's 5-minute check | `emitter` |
| The thermostat's recalibration after a heating shutdown, and its Repairs notice | `recalibration` |
| Sensor failures, source changes, missing entities | `sensor_health` |
| Learning from the chart's history (passive, ventilated, solar, AC duty) | `history_fits` |
| Learning from the readings of now (heating, cooling, drift, airing, ventilator, sun) | `observations` |
| The Thermal learning switch, and why learning is excluded now | `learning_pause` |
| What the thermostat was seen to do: whether it reports heating and cooling, and what its fan settings mean | `thermostat` |
| Comfort Score: the minutes that count, and what is no failure | `comfort_score` |
| The day's record, the runs under way and their minutes | `day_record` |
| Predictions: the learned house model, the predicted indoor curve and what was predicted before, the primary engine's curve and rates for the decisions | `predictions` |
| Standard model (v4): files, nightly fit, forecasts | `v4` |
| Household promises, hard-invariant watchdog, incidents | `watch` |
| Comfort stall alert (off target for hours, nothing running) | `comfort_stall` |
| Thermostat swing and overshoot after a run | `swing` |
| Window advice: the natural ventilation plan, the outdoor-air gate, the close-the-windows notices | `window_advice` |
| Weather forecast (daily and hourly, the kept one during an outage, its archive) | `weather` |
| Day timeline, its night plan, and the plan of the later days | `timeline` |
| Daily briefing: when it is written, sent and written again, and what it was written from | `briefing` |
| Fan: its own changes and the occupant's, ownership, reconciliation, Status | `fan` |
| Fan's wall remote, with its timer and speed | `fan_remote` |
| Whole-house fan's safety check | `whf_safety` |
| The Status chart: what the dashboard draws, and the rows of its history | `chart` |
| Awake schedule, blower balancing, comfort periods, linked zones, room steering | own modules; switch to `ZonePart` when next worked on |
| What the zone says: Status, "For you" (next action), the next automation step, their reasons, the thermostat's control issues, door and window text | `status` |
| Sensor readings: the room, the outdoors, the dew point, the thermostat's setpoint and step, the unit checks | `readings` |
| Whether outdoor air may come in: the Humid-Air Guard and its latches, the "Outdoor air not suitable" entity, the outdoor-air ventilation plan, and what the ventilator is expected to do in the forecast | `outdoor_air` |
| What the house is held to, now and in the coming hours: the hold, the band and its hours, the number Status calls the target | `target_band` |
| Which of heating and cooling the zone serves, and why not | `equipment` |
| What is recommended to the home's own automations: windows, outdoor-air ventilation, whole-house fan | `signals` |
| When a feature starts and stops acting on the house, for Activity and Analysis (read only, in the 5-minute check) | `feature_watch` |
| The Debug tab and the diagnostics download | `debug` |
| Changes at the thermostat: a person's or Climate Advisor's own, and the grace that has nothing left to protect | `manual_changes` |
| Heat or cool: which side of the comfort range the thermostat guards, what ran last, and the log of held changes | `heat_or_cool` (engine part) |
| Overnight pre-cool: whether and when tonight | `pre_cool` |
| What is added to the comfort target on its way to the thermostat: another room's reading, humid overcool | `steering` (engine part) |
| Radiators and underfloor heating: when their heating stops early, and the heating runs of the last hours | `radiator` (engine part) |
| Doors and windows: what they read, the delay after opening, what happens then | `openings` |
| Who is home: the switches, their one-minute confirmation, the delay after leaving | `occupancy` |
| The last outdoor reading and its history, Activity, the occupancy mode itself | in the coordinator |
