<!-- Nav: ← [Project Instructions](00-PROJECT-INSTRUCTIONS.md) | → [Architecture Reference](02-ARCHITECTURE-REFERENCE.md) | ↔ [Development Guide](DEVELOPMENT.md) [Scope and extensions](scope-and-extensions.md) -->

# Engineering overview

Climate Advisor is a Home Assistant integration that plans and runs a home's heating, cooling and fans as one system.
It learns how each house behaves and runs on the home's own hardware, often a Raspberry Pi.

## The problem

Heating and cooling look simple: set a thermostat and leave it alone. That holds until someone automates part of it.

One automation turns the heat down when everyone leaves. Another runs the whole-house fan on a cool evening. A third
pauses the AC when a window opens, and a fourth pre-cools before electricity gets expensive. Each works by itself.
Together they interfere:

- The fan pulls in cool air while the AC is still running.
- A window closes and the AC goes back to the at-home temperature, although everyone has left.
- A weather rule changes the temperature someone set by hand ten minutes earlier.
- On a mild day, two rules keep switching the thermostat between heating and cooling.

Every new automation has to know about all the others, so the combinations grow faster than the features. Climate
Advisor replaces that pile of separate rules with one planner that weighs everything together and sends one consistent
decision to the equipment.

## Architecture

```mermaid
flowchart LR
  I[Forecast, thermostat, sensors, schedules, occupancy] --> C[Coordinator]
  C --> K[Day classification]
  C --> P[Prediction: learned house model]
  K --> A[Automation engine and state machines]
  P --> A
  A --> T[Thermostat and fans]
  T --> L[Recorded history]
  L --> P
  C --> S[Dashboard, entities, daily briefing]
  T --> W[Household promise checks]
```

- **The coordinator** gathers every input, runs a planning cycle every 30 minutes and reacts to changes in between.
- **The automation engine** decides and commands. State machines handle windows, natural ventilation, fans and manual
  changes, and occupancy and day type go through one set of priority rules.
- **The learned house model** predicts indoor temperature, which times pre-heating, pre-cooling and ventilation.
- **Household promise checks** judge what the equipment did, separately from the code that decided it.

## Design decisions

| Decision | What it gives the home |
|---|---|
| **One planner for thermostats and fans** ([scope](scope-and-extensions.md)) | Occupancy, windows, fans, schedules and electricity prices are settled together, so they don't undo each other. |
| **Hold the comfort range continuously** ([design](01-STRATEGY-AND-DESIGN.md#holding-the-comfort-band)) | The thermostat always stands ready at the nearest edge of the range, so the house stays comfortable between planning cycles. |
| **Respect the people in the home** ([grace periods](grace-periods-spec.md)) | A manual change is left alone for a while before the plan resumes. |
| **Publish signals through Home Assistant entities** ([scope](scope-and-extensions.md)) | Dampers, radiator valves, ventilators and shades of any brand can join in through the home's own automations. |
| **Trust learning only once it is proven** ([confidence](predictor-v4-spec.md#confidence-gates)) | The model needs at least 3 days of data and must beat "no change" by 10% at 4 hours before it guides decisions. |

## Engineering advances

- **A physical model fitted to each house.** It learns heat loss, stored heat, sun, windows, fans and equipment output
  from ordinary use, in pure Python with no numerical libraries. In a real home, its 4-hour forecast was within about
  0.6 to 0.8 °F on average, against 1.5 °F for assuming no change ([specification](predictor-v4-spec.md)).
- **Different heat, different model.** Radiators and underfloor heating keep warming a room after they switch off, so
  they have [their own model](predictor-emitter-spec.md).
- **Learning that stays out of the way.** Heavy fitting runs in a separate process with a time limit, which keeps Home
  Assistant responsive on small hardware ([design](process-offload-brief.md)).
- **Promises checked against reality.** Rules such as "the AC never runs while the whole-house fan runs" are judged from
  readings and commands. The same checks run in tests, in simulations and in the home
  ([specification](household-promises-spec.md)).
- **Decisions people can follow.** The dashboard and daily briefing explain in plain words what happens next and why, and
  Home Assistant's own assistant can answer questions about it.

## Verification

| Layer | What it proves |
|---|---|
| Unit tests | Each rule behaves as specified, in both temperature units and several time zones |
| Signed scenarios | Agreed household behaviour stays the same. They run the production engine on a virtual clock. |
| Real Home Assistant tests | Startup, restarts, timers and saved data work inside Home Assistant itself |
| Generated days | Thousands of random simulated days each night keep the household promises |
| Mutation testing | The tests catch deliberately broken decisions |

Current counts and coverage are on the [README badges](../README.md). The [Development Guide](DEVELOPMENT.md) covers
each layer.

## How changes are made

Each change starts from an issue with evidence or a labelled hypothesis, and is judged by its effect on the person at
home. Opposite cases, such as start and stop or heating and cooling, are checked together. AI coding assistants do much
of the implementation under the same written rules and checks. The maintainer decides scope and behaviour and approves
scenario changes. See [CONTRIBUTING](../CONTRIBUTING.md).
