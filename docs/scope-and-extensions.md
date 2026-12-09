# Scope and extensions: what Climate Advisor builds, and what you build on it

Owner decisions, 2026-12-09 (Issue #1852). This page decides whether a request is built into Climate Advisor, answered with
what already exists, or met with the smallest helper that lets every home do it themselves. The submission check
uses it to answer feature requests, and every reply, review and issue triage follows it.

The aim: Climate Advisor is very good at one job, and it publishes what it knows so that each home can customise
the rest with Home Assistant's own tools. Room balancing is the model. Climate Advisor works out which rooms need
heat or cooling and publishes it; each home's own automations move its dampers, valves and registers. Nobody gets a
feature built for their house alone.

## 1. What Climate Advisor owns

**Owns, decides and commands:**
- Thermostats: setpoint, mode and timing, with one or two thermostats per zone.
- Heating and cooling equipment that has to be coordinated with them: the blower, and the whole-house fan used
  instead of AC.
- The smarts behind all of that: forecasting, learning how the house heats and cools, pre-heating and pre-cooling,
  setbacks and comfort edges.
- Safety, for every home, never handed off and never traded for a feature:
  - the whole-house fan never runs with the house closed up;
  - the whole-house fan stops while a fire burns;
  - heating or cooling never runs against the fan;
  - a blower is never started without a way to stop it.

**Owns the smarts, the home owns the device (signals, not control):**
- Shades, dampers, registers, valves, floor-loop actuators and additional fans.
- Climate Advisor works out what would help: which rooms need heat or cooling, their priority, the comfort target,
  when sun or outside air helps. It publishes that as entities and attributes. The home's own automation, or a
  blueprint we ship, moves the device. Examples: the steering entities for dampers, the `heating_system` attribute on
  room sensors, Windows recommended.
- **A new signal is built only when Climate Advisor knows something users can't easily get**, such as learned house
  behaviour, its own plan, or a room's demand against the comfort range in force. When Home Assistant or Climate
  Advisor's existing entities already carry what's needed, the answer is an automation, not a new signal.
- Shades are answered with automations: the forecast, outdoor temperature, day type and the sun's position are
  already available.

**Does not own:**
- **Personal policy:** which heat source runs (the Heat source selector, set by the home's automations), when a fire
  is lit (a signal the home chooses), and prices.
- **Prices:** the decision is Climate Advisor's, the hours are the home's. Climate Advisor owns what to do before and
  during an expensive period, such as pre-cooling. Which hours are expensive comes from the home, as a setting or any
  on/off entity. No price figures or tariffs live inside Climate Advisor.
- **Schedules:** each zone has one wake-up time and one bedtime, both entities, plus occupancy. Workday sensors,
  calendars and schedule helpers set them through automations. We provide examples and a blueprint, never a
  schedule engine.
- **Costing:** Climate Advisor publishes heating, cooling and fan runtime per day, and runtime saved compared with not
  using Climate Advisor, which only it can estimate from what it has learned. Home Assistant and the home turn that
  into energy and money with their own power figures and tariffs (Energy dashboard, utility meters, templates). The
  built-in per-kWh estimate is phased out: the runtime and savings entities ship with an example template that
  rebuilds today's figure, a Home Assistant repair notice runs for a few releases, then the estimate is removed.
- **Device-specific code:** any Home Assistant entity can be an input, whether a switch, helper, binary sensor or
  template.

## 2. How a request is judged

1. **Can it be done today** with existing features, or with an automation or template on Climate Advisor's
   entities? Then explain how, and nothing is built. Many "bugs" are this: the feature exists and the person
   doesn't know it.
2. **Is it an HVAC decision** (section 1, "owns")? Then it's in scope, but it needs a real problem shown in data:
   diagnostics, logs or a simulation showing discomfort, wasted energy or wear on equipment in a real home, and a
   reason it would affect other homes. The owner decides.
3. **Is it a device Climate Advisor doesn't command, or a personal policy?** Then the most Climate Advisor builds
   is the smallest helper that lets every home do it: an entity, an attribute, an input that accepts any entity, a
   documented example or a blueprint. One per need, never one per house.
   - **A generic, small and safe input or signal** (any entity, no device-specific code) needs only one home asking.
     The data bar in step 2 is for new HVAC behaviour, not for inputs. Example: a "the heat pump is running" sensor
     for thermostats that don't report it.
   - **Requests that touch learning**, in this order:
     1. if the current learning already accounts for it, explain that;
     2. if the home can manage the device with what Climate Advisor already publishes, explain how;
     3. otherwise, publish the extra data that helps the home manage the device;
     4. anything beyond that, such as a new input that changes the learning model, is the owner's decision.
4. **Would Home Assistant core accept the change?** A change core would reject needs a stated reason (section 5).
5. **Safety rules are never traded** for a feature.

## 3. Contributions we welcome

- **Blueprints and example automations** built on published entities. We ship and test a small official set for
  the common needs, such as dampers and valves from room steering, and wake-up time and bedtime from schedules.
  Community blueprints come in by PR with owner review, and are linked from the docs.
- **New published signals**, when the rule in section 1 holds.
- **New input types:** an input that accepts any reasonable Home Assistant entity.
- **Device and thermostat fixes**, so a device works with existing behaviour (fan-mode names, missing attributes).
- **Device-specific awareness that finds faults or keeps a safety rule working:** the fan profile and its
  "no off value" refusal (#1566), whole-house fan firmware quirks, the notice for a thermostat that never reports
  heating.

## 4. The submission check's answers

The submission check (`.github/workflows/submission-check.yml`, see CONTRIBUTING.md) applies this page to feature
and enhancement requests, including bugs that are really requests:

- It answers first with **how to do it today**: existing features, settings and entities, or an example automation
  or template, linking the doc.
- When related work is tracked in an open issue, it says "related work is tracked in #N", with no dates or promises.
- It drafts a scope verdict for the maintainer, naming the part of section 1 or 2 that applies: owned, signal, input,
  or out of scope.
- It never says yes, no or "good idea", and never promises a feature. The owner decides scope.
- On a pull request that adds a feature, it says which part of section 1 the change falls under, points out a
  simpler signal or automation where one would do, and flags anything core would reject. It never approves or
  closes.

**Backlog:** the owner's "idea, waiting for a request" issues that this page answers with an automation or an
existing guide are closed as not planned, with a comment linking the how-to, and reopened if a real home asks. #1813
was the first.

## 5. Home Assistant core

- **Core alignment is a design test for new work.** Climate Advisor aims to be a model Marketplace integration that
  meets core's quality rules anyway, ready if the core team picks it, and it takes part in core's own learning design
  ("Climate data: calculate insights", discussion 1514 in the home-assistant/architecture repository), offering its learning as a reference or
  library. Climate Advisor stays the advanced layer on top of whatever core ships.
- **The dashboard becomes a companion** that reads only entities, attributes and services the integration publishes
  anyway, so anyone can build their own view. This happens gradually, starting now: new information is published as
  entities or attributes first and the panel reads those; existing panel-only data moves over a few releases; the
  companion split comes last.
- **The learning models and forecast maths move into a separate Python library**, gradually, logic first, behind
  tests.
- **Kept in the integration:** the AI Investigator, which uses Home Assistant's AI Task and stores no keys; and filing
  issues to GitHub with a stored token. Filing is a known gap against core's rule that outside services go through a
  library.

## 6. Worked answers

| Request | Verdict | Answer |
|---|---|---|
| Shades and sun (#1028) | Moving blinds: an automation. Irradiance and window-exposure inputs: the owner's decision (section 2, requests that touch learning) | First say whether the learned sun effect copes with shades; if not, how to move the shades from the sun's position, outdoor temperature and forecast |
| Positional valve or damper % (#1813) | Covered by what's published | A TRV follows the zone's Heat Threshold; a positional damper follows a template on the room's comfort delta, gated by comfort demand. Closed as not planned |
| Balancing follow-up, damper blueprint, damper positions (#1847) | Follow-up report: in, only Climate Advisor knows the before and after. Blueprint: in, official set. Damper positions as an input: waits until a home asks | — |
| Rooms with their own ranges and priority (#1587) | Owned HVAC decision; needs the data bar | — |
| Gas furnace cost (#1822) | Costing isn't owned | A template binary sensor for "the thermostat is heating", a history_stats sensor on it for hours per day, times the furnace's therms per hour and the rate, into a utility meter. Related work is tracked in #1564 |
| Time-of-use from a price integration (#891) | Generic input for the expensive hours: in | Today the time-of-use schedule can be switched on and off by an entity you pick |
| Savings (#1564) | In: runtime saved is part of the costing plan | — |
| Schedules for workdays, shifts and holidays | No schedule engine | An automation, or the official blueprint, sets the zone's Wake-up time and Bedtime from a workday sensor, calendar or schedule helper |
| Run the blower when HVAC has been idle; timed fan cycles with windows open (discussion 1831) | Out: an automation can do both, the first works against the moisture rule after cooling, and no data shows a problem | Neither feature exists; a short automation does either |
