<!-- Nav: ← [Predictor v4 Spec](predictor-v4-spec.md) | → [predictor_emitter.py](../custom_components/climate_advisor/predictor_emitter.py) | ↔ [Prediction Engines Spec](prediction-engines-spec.md) [Debugging Guide](09-DEBUGGING-GUIDE.md#prediction-backtest-toolspredict_backtestpy-issue-1230-r1) -->

# Predictor Emitter - Territory Spec (Tier 3, Issue #1775)

## Anchors

| Question | Short answer | → Full answer |
|---|---|---|
| What is the emitter model and who is it for? | A separate indoor-temperature prediction model for homes heated through an emitter: hot-water radiators, underfloor heating, storage or oil-filled heaters. Heat from these arrives in the room slowly and keeps arriving after the thermostat stops. v4 treats heat as acting on the room air at once, so on such a home it reads the lag as a better-insulated house (a low `a_o`: 32 / 45 / 58 / 70 % too low for `tau_e` 0.25 / 0.5 / 1 / 2 h in the closed-loop tests, against 5 % or less for this model) and predicts warm-up too fast in the first hour (the fixed-schedule test asserts more than 0.2 F too fast, and this model's error under half of v4's). Forced-air homes are never affected. | [Model](#model) |
| Does anything use it today? | Selectable since 0.9.130 (phase 3) for radiator and underfloor zones; since 0.9.140 (phase 4a) the pre-heat lead steps the emitter too (see [Phase 4a](#phase-4a-shipped-09140)); since 0.9.142 (phase 4b) the operation timeline steps it and the bedtime setback starts early (see [Phase 4b](#phase-4b-shipped-09142)); otherwise shadow only. Phase 0 (0.9.114) is a pure module plus offline backtest support; since 0.9.121 (phases 1 and 2) a zone whose `heating_system` is radiators or underfloor fits and scores it in the background. Since 0.9.130 it is registered as the `emitter` engine and, only if the user chooses it as the prediction engine, drives what v4 drives; otherwise nothing reads it to make a decision, and v4, v3 and the cycle model are unchanged. Forced-air zones run and store nothing. The Debug tab shows it read-only. | [Phases](#phases) |
| What does it add to v4? | One parameter, `tau_e` (the emitter time constant, hours; bounds 0.05-3 h, 0.05-8 h for underfloor / storage). With `tau_e` -> 0 the model IS v4's (nested; tested step for step against `predictor_v4.rollout`). | [Model](#model) |
| How is it checked before anything can choose it? | `python tools/predict_backtest.py --engine emitter` scores it walk-forward next to v4 and "no change" on the same anchors, and prints each week's `tau_e` and fit diagnostics. | [Offline scoring](#offline-scoring) |
| When may it be promoted? | It is selectable now (owner decision 2026-12-03). Emitter MAE at 1, 4 and 12 h at least 0.05 F below v4's over 14 or more heating days, and the 2 h bias after a heating start and after a stop at least halved, are advisory scores shown in the Debug tab to help the user decide, not a gate. | [Promotion criteria](#promotion-criteria) |
| How does a home get the emitter model? | The user chooses it. The `heating_system` option (forced air / radiators / underfloor) is the selector; the house is never auto-detected or auto-suggested as having radiators. Selecting radiators or underfloor makes the emitter engine available and lets the user make it primary. The option is a new config option (one-way, already owner-approved as part of the plan); it arrived in 0.9.121 (phases 1 and 2), where it only starts the shadow fit and scores. Since 0.9.130 (phase 3) it also makes the engine selectable. | [Selection](#selection) |

## Scope

- **File:** `custom_components/climate_advisor/predictor_emitter.py` (pure Python; no `hass` import; strict-typed, listed in `.strict-typing`).
- **Own versioning:** `EMITTER_SCHEMA_VERSION = 1`, engine id `emitter`, label "Radiator / underfloor model" (constants only; not registered).
- **Reused from `predictor_v4` (imported, not edited):** the sample / input / thermostat / forecast / openness types, `samples_from_chart_log`, `learn_thermostat_detail`, `learn_forecast_correction`, `learn_openness`, the anchor problem `_Problem`, `run_state_at`, `grid_steps`, and the control-node and `ca_line` helpers a later phase needs.
- **Deliberate duplication:** the Levenberg-Marquardt loop is a copy of the core of `predictor_v4._fit_problem` (which hard-codes `HOUSE_KEYS`). Fold the two into one parametrised routine when the model is promoted.
- **Phase 0 limits:** primary node only (no extra sensor nodes, no display nodes), no season carry, no warm start.

## Model

15-minute steps, `dt` in hours, inputs of the step ending at each grid point:

```
alpha = exp(-dt / tau_e)                          exact discretisation: stable for any tau_e
beta  = (tau_e / dt) * (1 - alpha)                weight of E in the step's MEAN emitter output
Ebar  = beta * E + (1 - beta) * q_h * u_heat      mean emitter output over the step (F/h): what warms the room
E'    = alpha * E + (1 - alpha) * q_h * u_heat    emitter state at the end of the step
dH    = leak*(out - H) + c_hm*(M - H) + s*sun + Ebar - q_c*u_cool
dM    = c_mh*(H - M)                              hidden thermal mass, as v4
```

`leak`, `sun` (Issue #2134: including the nightly choice of the [sun](predictor-v4-spec.md#the-sun-issue-2134)), the hidden-mass node and every other parameter are v4's. Cooling stays direct into the room air.

**Mean, not end value.** The approved plan wrote `E'` in `dH`. With the end value the heat reaches the room half a step early and a 1-minute-resolution plant with `tau_e` = 0.25 / 0.5 / 1 / 2 h was fitted as 0.49 / 0.97 / 1.44 / 2.31 h. With the step mean (exact for a duty that is constant within the step) the 0.25 / 1 / 2 h plants are fitted as 0.23 / 0.99 / 2.06 h and `a_o` within 5 %. `tau_e` -> 0 makes `alpha` and `beta` 0, so `Ebar = q_h * u_heat` and the arithmetic is v4's.

**Parameters** are v4's house set plus `tau_e`. `tau_e` is fitted in log scale inside the Levenberg-Marquardt loop with two starts (0.5 h cold; 2 h from the first start's house) and the lower cost wins. Bounds default to `TAU_E_BOUNDS = (0.05, 3.0)` h (radiator); `fit(..., tau_bounds=TAU_E_BOUNDS_SLOW)` allows up to 8 h (underfloor / storage). Since 0.9.140 the two LM starts are per emitter type too (`tau_starts`, [Phase 4a](#phase-4a-shipped-09140)). The stored model keeps its bounds and the starts it used.

**Anchor state.** Fit anchors need the emitter state at the anchor: it is filtered from the recorded heating duty with the candidate `tau_e` and `q_h` (like the hidden-mass filter) and restarts cold after a gap. Live use calls `step_emitter` once per 15-minute sample.

**Thermostat emulator (forecasts).** It is v4's emulator (landing duty, minimum run, `max_run_heat_min` of #1594, hysteresis) with one change: the landing duty counts the heat the emitter still holds. At each step the duty `u` that lands the reading on the stop point solves `h + dt*(base + beta*E + (1-beta)*q_h*u) = stop`, so a charged emitter ends the run earlier and a cold one runs longer; the room then overshoots from `E` after the stop, as a real radiator house does. With `tau_e` at or below `TAU_NEGLIGIBLE_H` (0.06 h) `alpha = beta = 0` and the emulation is v4's step for step (tested, partial and full steps, with the longest run). Cooling keeps v4's landing rule. The stop and start offsets are recalibrated on this model's own grid (stop offsets -1.0 to +2.0 F in the heating grid, then start offsets) by closed-loop rollout error on the training anchors.

**Confidence.** The same gates as v4 for the primary node: under 3 days `none`; no 10 % skill over "no change" at 4 h `none`; under 10 days, heating not observed or too few accepted heating starts `low`; else `ok`. `predict()` returns `None` at `none`.

**Cost.** A fit on 30 days of 15-minute data takes about 1.6-2.4 times a v4 fit on the same synthetic data (measured on a loaded shared container, `min` of 3 runs: v4 0.7-0.9 s, emitter 1.2-1.6 s; one forced-air plant 2.3). The extra is the second `tau_e` start, a thinned `tau_e = 0` reference fit and the heat-only calibration; the fit's inner loop is a lean replay rollout.

## Selection

The emitter model is selected by the user, never detected. Phase 0 had no option. The `heating_system` option exists since 0.9.121 and, today, only starts the shadow model (phase 2); once the engine becomes selectable (phase 3) it (forced air / radiators / underfloor) decides: radiators or underfloor makes the emitter engine available and lets the user make it primary; forced air keeps v4.

`emitter_diagnostics(model)` returns `tau_e_h`, `confidence`, `cost_cut`, `post_stop_rise_min` and `post_stop_runs`. They are reported (backtest tables, fit info) and nothing acts on them.

- `cost_cut`: share of the fit cost removed against the model's own `tau_e = 0` fit (`fit["cost_cut"]`; both searched from the same optimum on every second training anchor).
- `post_stop_rise_min`: median minutes the room keeps warming after a heating run stops (first peak within 2 h, at least 0.1 F above the last heated reading; `None` below 5 runs).

**Known limitation.** A temperature sensor's own lag has exactly the emitter's transfer function, so no statistic of one reading separates them: a forced-air house with a 0.5 h first-order sensor lag fits `tau_e` 0.43 with a cost cut of 0.92. `tau_e` can therefore be inflated by a slow sensor. The user's choice resolves this: a user who selects forced air never runs the emitter model, and one who selects radiators gets a `tau_e` that includes any sensor lag, which is what the prediction needs anyway.

In the tests a forced-air plant collapses `tau_e` toward the 0.05 h lower bound with a cost cut under 5 %.

### Selection (shipped 0.9.130, phase 3)

- `emitter` is a valid `primary_engine` / `shadow_engine` value only while `heating_system` is radiators or underfloor (`EmitterEngine.available`). The Settings and Configure engine pickers offer it only then; it is never auto-detected or suggested. The rule that the comparison engine differs from the prediction engine still holds.
- Stored while `heating_system` is forced air (switched later), `primary_id` reads the default engine (v4) and `shadow_id` reads none, with one log line per value. The stored value is never rewritten, so switching back restores it, and the saved emitter model files stay.
- Downgrade: a version before 0.9.130 does not know `emitter`; its existing unknown-value fallback applies (primary reads v4 with a warning, comparison reads none). Re-saving the options form on such a version needs a fresh pick, because the stored value is not in its list.
- Learning: the same gate as v4 (`USABLE_CONFIDENCE`; only "none" is learning). While learning, the decisions use their defaults and the chart shows the schedule estimate; the other engine is never used. v4-only extras (the night strategy) are off when v4 is not running, as with a v3 primary.
- Bedroom-sensor loop: v4 emulates the remote-sensor outer loop in its display forecast only when the sleep sensor is a node of its model (`V4Live.sleep_node`). The radiator / underfloor model has the single `_ca` node, so the same rule gives it no loop and its forecast is the plain one, the same as v4's when its model does not separate the bedroom. `predictor_emitter.predict` still accepts `sleep_loop` (a model with a bedroom node, or a future phase, can use it) and, given one, reproduces the plain forecast exactly when the loop changes nothing.
- Display: the Status chart and Next 24 hours plan draw the model's line; the Prediction accuracy tiles lead with it (named, scores in the Debug tab, since that page charts the v4 and v3 archives); the Analysis headline miss is its own 4 h score; the read-only Settings tab shows the engine in force, with a note when the saved choice is not available on forced air.
- Parity only: as primary it feeds the engine interface what v4 does (pre-heat / pre-cool, ceiling guard, window-close time, the chart line, the Next 24 hours plan) using v4's rate arithmetic on the emitter's nine house parameters; `tau_e` is ignored for control. No emitter-aware control change in 0.9.130; the pre-heat lead became emitter-aware in 0.9.140 (phase 4a).

### Phase 4a (shipped 0.9.140)

**Priors per emitter type.** `emitter_shadow.tau_bounds(heating_system)` already chose the bounds; `emitter_shadow.tau_starts(heating_system)` now chooses where the fit starts looking. Both go to `predictor_emitter.fit` from `run_fit`, which is the one function both the shadow fit (`run_fit_job`) and the registered engine (`EmitterEngine.fit`) call, so the two paths cannot differ. The model's `fit` info stores what was used (`tau_bounds`, `tau_starts`).

| `heating_system` | `tau_e` bounds (h) | LM starts (h) |
|---|---|---|
| radiators (and anything else) | 0.05 - 3 | 0.5, 2 (as before) |
| underfloor | 0.05 - 8 | 2, 5 |

A radiator fit is byte-identical to 0.9.133 (pinned: the fitted house and cost of the 1 h plant, taken from main); the only new key is `fit["tau_starts"]`. A zone with no fit yet starts its `tau_e` at the first start (2 h underfloor, 0.5 h radiators).

*Measured effect on an underfloor plant (`tau_e` 4 h; the same plants and the 4 h plant of the tests: 30 days closed loop, 0.1 C rounding, slow bounds).* The two-start fit from the radiator starts already finds the floor, so recovery is the same with and without the prior. Over 36 plants (`tau_e` 3, 4 and 6 h, seeds 1-4, three data sets: 12 days at noise 0.15 C, 10 days at 0.10 C, 30 days of a fixed 300 min daily run at 0.20 C) the two starts end within 0.01 h of each other on all 24 closed-loop plants and within 0.1 h on the 12 open-loop ones; the median `tau_e` error is 8.5 % and 4.8 % on the closed-loop sets and 15 % on the open-loop one (data limits, not start). What the prior buys is speed: mean LM iterations 7.0 to 4.8 (12 days), 7.2 to 5.2 (10 days), 6.3 to 6.4 (open loop, no change); and 10 to 6 on the 4 h seed-2 plant the test pins (`tau_e` 4.09 in both). So the prior is a time saving and a sensible empty-model value, not a change in what is learned; what makes underfloor learnable is the 8 h bound, which already existed (a radiator's 3 h bound cannot hold a 4 h floor).

**Emitter-aware `HouseStepper`.** `prediction_engines.HouseStepper` gains three optional fields, `None` unless the primary is the emitter engine with a usable fit whose `tau_e` is above `TAU_NEGLIGIBLE_H` (0.06 h):

- `step_heat(t, mass, e, u, outdoor, windows, fan, hour) -> (t, mass, e)`: one 15-minute step with the heating at duty `u` and emitter state `e` (`predictor_emitter.step_heat`, the same arithmetic as the fit's rollout, tested to 1e-12 against `rollout`).
- `coast(t, mass, e, outdoor, windows, fan, hour) -> (minutes, peak)` and `coast_minutes(...)`: after a stop from `e`, the whole 15-minute steps the room keeps rising (at most 6 h) and the first peak (`predictor_emitter.coast`).
- `e_start`: the COLD floor of the emitter state a lead starts from (0.0); the lead starts from the warm hold state (see Pre-heat lead).

`step`, `heat_gain` and `cool_gain` are as in phase 3. v4's stepper, v3 (none) and an emitter fit at the lower bound leave all three fields `None`; consumers branch on them and everything else is exactly what it was (pinned: same fields `None`, same `step` output as `predictor_v4.free_step`).

**Pre-heat lead.** `thermal_lead_time.stepper_lead_minutes` takes the stepped lead for the heating time-of-use bank (home and away variants; the ODE ceiling guard and the nat-vent plan are cooling-only and never read the emitter fields; [08 §5b](08-COMPUTATION-REFERENCE.md)). For heating it branches on the stepper's emitter fields:

- **Start.** The run starts from the WARM emitter that holds the room at its start reading (`emitter_hold_state`: the heat that cancels the room's drift there, clamped to `[e_start, heat_gain]`, `e_start` being the cold floor 0.0), because every real caller starts from a house held at a heating setpoint. A house that needs no heat to hold (warm outdoors, strong sun) starts cold.
- **Steps.** `emitter_run_and_coast_minutes` steps the emitter (the warm-up lag) and counts the target as reached when the room's PEAK after the stop reaches it (duty of the last step by bisection); `emitter_reach_minutes` is the time with the heating left on.
- **Lead = min(run + coast, left-on reach)**, times the same 1.15 safety factor and `[min, max]` clamp; a target not reached within the cap returns the cap. Nothing in 4a stops the heating early (the bank holds its setpoint until the room reaches the target), so the lead never exceeds the left-on reach; this also keeps a free rise from sun or a warm outdoor from being counted as coast. Same confidence gate as before (`medium` / `high` only). In practice the left-on reach is the binding term: a room whose heating stops early never runs above its path with the heat left on, so run + coast is shorter only by the rounding of the last partial step (at most about 7 min in a 1,440-case scan). Run + coast is kept for when a phase stops the heating early.
- **Warning.** The "looks out of reach" warning fires only when the left-on reach itself is past the cap, not when only the coast would be.

Re-measured on the 1 h plant in the tests (64 to 70 F, 38 F outside, night, no safety factor, warm start 0.97 F/h at 64 F; it depends on the start reading and outdoor): instant-heat lead 84 min; with the emitter 147 min (equal to the left-on reach; run + coast would be 163: run 133, coast 30). For `tau_e` 0.5 / 2 h the leads are 117 / 197 min (instant 84). In a real-Home-Assistant test (fitted `tau_e` about 1 h, high-cost period at 19:00, room held at 66 F, bank to 72 F) the thermostat is at the bank's 72 F by 17:00 on the radiator house, and on a house fitted from a plant with next to no lag (a few minutes) it is not until its own, much shorter lead (about 18:40 or earlier). A forced-air zone's lead in that scenario is 185.05 min, the same to the digit on the base commit.

**Operation timeline: not changed in 4a (done in 4b, below).** In 4a the timeline's hold-floor gain (`HouseStepper.heat_gain` as instant heat, `min(floor - free, rate * dt)`) still treated the emitter's heat as instant; `control_stepper` returned the (emitter-aware) stepper to the timeline, which ignored the optional fields, and the timeline's output was byte-identical.

**Not in 4a.** No cycle-model emitter variant, so no `MODEL_VERSION` bump; no setback / stop-early; no pending goldens; no sim-harness plant change. No config key, storage or schema change.

### Phase 4b (shipped 0.9.142)

**The operation timeline steps the emitter.** `operation_timeline._Simulator.run` branches on `snap.house_stepper.step_heat is not None` (the 4a field; v4, v3, a forced-air-like emitter fit and no stepper leave it `None`, and then the old code runs unchanged: pinned against the pre-4b reference run, `tests/test_emitter_phase4b_1775.py`, plus the existing `test_timeline_speedup_1727` equivalence suite). With it, each 15-minute step:

1. steps the model with the heating OFF from the carried emitter heat `e` (`step_heat(..., u=0)`): that is the plan's `free` temperature, so the radiators' leftover heat shows as the room still rising after a stop (the coast), and it is what the window-candidate scan reads as the free-run;
2. holds the floor when `free` is under it (heating allowed, window closed): the duty `u` of the step that lands the room exactly on the floor is found by bisection (10 halvings, under a second of a step; full duty when even that falls short), `hvac_min = u * 15`, and the room, mass and `e` are the stepped state at that duty; the cooling branch is as before (cooling acts on the air at once; `e` keeps decaying);
3. carries `e` (a fifth value in the cached base trajectory, `traj = (t, mass, hvac, disc, e)`), so a window run that reuses the base run's prefix resumes with the emitter heat the base run had there (pinned: the reused plan equals a plan simulated from scratch).

The run starts with a cold emitter (`e = 0`) unless the room is being held: when heating is allowed and the room is within one heating swing, either side, of the first step's floor, the emitter starts warm, seeded with the heat that cancels the room's drift there (the same rule as `emitter_hold_state`, floor `e_start`; 4a's review fix applied to the timeline). A room held at its 66 F floor then needs 3.4 minutes of heating in the first step instead of catching up. Measured on the 1 h house of the tests (64 F, 66 F night floor, 38 F outside, 12 h): the room is at the floor after about 90 minutes against about 30 for the instant plan, rises to 66.24 F after the heating stops (the instant plan never exceeds the floor), and the plan runs the heating 285 minutes against 274. While an early stop is in force the plan reads the sleep band until bedtime (`band_resolver_for(..., stopped_early_until)`, one segment: the bedtime is already a cut), so the plan and the thermostat agree; no schema change. The stop-early average charge does not reuse `emitter_hold_state`: at exactly the hold heat the room does not rise after a stop, so the coast would be zero; one thermostat on-phase charges it.

**Stop early before bedtime.** On a zone whose primary is the Radiator / underfloor model (stepper with the emitter fields), the heating setpoint is lowered a coast BEFORE the scheduled bedtime: the room keeps rising from the radiators' stored heat, so it is as warm at bedtime as it would have been and the boiler runs less. Existing machinery is reused, nothing new is scheduled:

- *When:* the coordinator's existing 5-minute check (`_async_five_minute_check`, the one that opens the time-of-use bank on time) first calls `AutomationEngine.maybe_stop_heating_early`; it is a cheap no-op outside the 90 minutes before `sleep_time`.
- *What:* it arms the SAME sleep band `handle_bedtime` arms (`select_comfort_band(in_sleep_window=True)` through `_apply_comfort_band`, the same reason text), and sets `_stop_early_until` = the bedtime. Until then `stop_early_active` is true and `apply_classification` and every reader of the armed band (`resolve_active_band(stopped_early=...)`, `_resolved_comfort_band`, the status thresholds) see the sleep band, so the 30-minute cycle does not put the comfort setpoint back. The bedtime handler itself is untouched: at `sleep_time` it finds the band armed and writes the same value.
- *How early:* `thermal_lead_time.emitter_stop_early_minutes`. The house is taken as holding the comfort floor with the emitter giving, on average, what the house loses; one thermostat on-phase (from the swing, `swing_heat_f` or 1.5 F, under the floor back to it with the heating on) charges the emitter above that average, and the coast (`stepper.coast`: whole 15-minute steps the room keeps rising) from that state is the answer, **at most 90 minutes**. The stop happens at the first 5-minute check at or after `bedtime - coast`. Measured (38 F outside, 70 F, swing 1 F): `tau_e` 0.5 / 1 / 2 / 3 h give 30 / 45 / 75 / 90 minutes; the real-Home-Assistant house (fitted `tau_e` about 1.4 h) stops 60 minutes early.
- *Never when comfort would be missed:* 0 minutes (no early stop) when the room is already more than the swing under the comfort floor, or when, with the emitter only at its average (no charge: the worst case), stepping the stop forward to bedtime with the forecast outdoor temperature drops the room more than the swing under the floor before then (a fall part way shortens the early stop to the steps before it).
- *Only when it is a real setback on a heating day:* heating classification, awake, the day band holding its floor and the sleep floor lower than it, and none of the gates that already defer the bedtime setback (away / vacation, manual override, door or window pause, nat-vent / whole-house fan) nor a time-of-use bank holding the setpoint.
- *An occupant's change comes first:* like the bedtime, wake-up and pre-cool routines (#1119), the early stop waits while a manual change is unconfirmed (`_override_confirm_pending`) or a dashboard Resume restore is in flight, and reconciles the door pause with the live sensors before its gate; otherwise the sleep setpoint would overwrite the change and the confirm timer would read it as the automation's own value.
- *Restart or reload inside the window:* the flag is in memory and a restart re-applies the classification, so the thermostat keeps the comfort setpoint until bedtime (the safe direction); nothing re-arms the early stop from the thermostat's own reading. The next 5-minute check decides again by the normal rule, with its comfort-fall guard.
- *Nothing else changes:* forced air, v4, v3, a stepper without the emitter fields, a cooling day and every other scheduled setpoint (the morning wake-up, TOU banks, away) behave exactly as before. Other scheduled heating drops (for example the start of a time-of-use high-cost period) are NOT moved earlier in 4b: only the bedtime setback is. State is in memory only (a restart forgets it and the next check decides again); no config key, no stored field, no schema change.

**Goldens (signed and promoted by the owner after 1.0.0).** In `tools/simulations/golden/`: `emitter_preheat_starts_earlier_1775` (the emitter twin of `r6b_tou_bank_lead_follows_primary_heat__v4`: the heating bank window opens at 13:37 instead of 14:14 for the same house, 37 minutes earlier; 13:12 before 4a's review fixes capped the lead at the left-on reach), `emitter_setback_starts_before_bedtime_1775` (the thermostat is told the 64 F sleep setpoint at 22:04:59, 25 minutes before a 22:30 bedtime; the cycles before that write 68 F, the one after keeps 64 F) and its forced-air control `emitter_setback_forced_air_control_1775` (v4: 68 F until 22:30). Run with `python tools/simulate.py -s <name>`. The scenarios pin the emitter model with the new compact `emitter_model` spec (`scenario_model.emitter_model_from_spec` / `pin_scenario_emitter_model`, test infrastructure beside `v4_model`; [sim-harness-spec](sim-harness-spec.md)); the physical emitter plant for the harness is a separate change.

**Not in 4b.** No `MODEL_VERSION` bump and no cycle-model variant (reason in the Phases table), no config key, storage or schema change, no locked-golden edit.

### Observed runs and the learned overshoot (Issue #1956, parts 1-2, shipped 1.0.68)

Observation only: nothing here changes what the house does. On every radiator / underfloor zone (whatever the primary
engine), while learning records cycles, Climate Advisor watches each heating stop and learns two numbers the alpha
actions (overshoot limiter, bedtime early stop at 0.75 of the coast; a later change) read.

- **Recorder.** A second `CycleRecorder` (`EmitterLive.run_recorder`), fed beside the main one from the same
  listeners and tick (`EmitterLive.observe` and its siblings), with a 2 h coast (`emitter_runs.EMITTER_OBS_WINDOW_S`) and the opt-in
  `keep_coast_after_setpoint`: a stop a setpoint change commanded keeps its coast (`stop_sp`), a setpoint change during
  the coast is noted (`sp_changes`) instead of closing the cycle, and each closed cycle carries `t_close`. The main
  recorder, its window and its cycles are unchanged.
- **At the stop** the coordinator notes why it stopped (`emitter_runs.classify_stop`: Climate Advisor's own stop
  recorded within 15 minutes before the off edge, `ca_early_stop` / `ca_limiter`; a hvac mode change, `mode_change`; a
  setpoint change within 5 minutes, `setpoint_change`; else `thermostat`) and what the model expects
  (`emitter_runs.predict_coast`: `predictor_emitter.coast` from the stop level, with the stored `emitter_f` / `mass_f`
  filter state carried to the stop with the run's duty; `state` `"cold"` when no recent filter state exists, which the
  learner skips).
- **The observer** (`emitter_runs.build_run`, pure, on the event loop: a few hundred minute steps over prefix sums)
  treats the readings as a step series: stop level = 5-minute mean at the stop; peak = highest 10-minute mean
  (`predictor_emitter.first_peak`, shared with the nightly `post_stop_rise_minutes`, whose result is unchanged); time to
  peak less 5 minutes of mean lag; the window ends when the 10-minute mean falls 0.25 F below the peak (not before 15
  minutes), when heating restarts, at the predicted coast + 60 minutes, or at the end of the 2 h coast. The record holds
  the run (start, stop, minutes, minutes since the previous run, setpoint before and after, stop reason), the coast
  (stop level, peak, rise, time to peak, overshoot over the setpoint, minutes more than 0.5 F above it, the room at
  +30/+60/+120 minutes, how the window ended), the prediction (peak, rise, coast, `tau_e`, stop offset, confidence,
  `fitted_at`), the outdoor reading and its change, and the label: `clean`, or `disturbed` with reason codes
  `window_door`, `fan` (whole-house fan or nat-vent), `fireplace`, `outdoor_swing` (more than 3 C over the coast),
  `occupancy_change`, `manual_change` (an occupant's change pending or active during the coast), `gap` (restart,
  unavailable, learning paused), `short_run` (under 5 minutes), `reheat_in_coast`, `cooling`, `defrost` (hvac_action
  `defrosting`). A scheduled drop the early stop planned for (`drop_at`, `predicted_at_drop_f` of `record_ca_stop`)
  adds the drop residual: the 5-minute mean at the drop minus the expected room.
- **Learning** (clean runs only). Overshoot `k` = EWMA (rate 0.2, underfloor 0.15) of observed / predicted rise, ratio
  clamped 0.25-3, runs with a predicted rise under 0.2 F skipped; 1.0 until 5 runs, then clamped 0.5-1.5. The ratios are
  tagged with the model (`fitted_at`, `tau_e`, heating stop offset `off_above_f`): a refit that moves `tau_e` by more
  than 10 % or changes the stop offset at all starts `k` again. Early stop: EWMA (rate 0.2) of |drop residual| over the
  clean `ca_early_stop` runs; the fraction is 0.75, or 0.5 once 5 events were measured and the EWMA is above 0.25 F.
- **Interface for the alpha actions.** `EmitterLive.record_ca_stop(t, reason, *, drop_at=None,
  predicted_at_drop_f=None)` (or `AutomationEngine.record_ca_stop`, same arguments, for writers in the engine) when
  Climate Advisor writes its own lowered setpoint; `EmitterLive.overshoot_k()` (1.0 until learned, and on a
  forced-air zone) and `EmitterLive.early_stop_fraction()` (0.75 / 0.5).
- **Storage** (owner decision: no new file). The emitter model file (`EmitterModelStore`) gains `runs` (the last 300
  records of 60 days), `overshoot` (`k_raw`, `n`, `model`) and `early_stop` (`ewma_abs_f`, `n`, `last_f`), saved by the
  existing hourly shadow save, the fit and the unload flush (off the event loop). A malformed block reads as empty; an
  older release ignores the keys and drops them on its next save.
- **Shown:** the Debug tab's radiator / underfloor group (runs watched, average overshoot and time to peak, the
  correction, the early-stop share), the diagnostics download (`emitter_observation`: the learned state and the last 50
  records, degrees F), and the assistant's `describe_zone` (`radiator_runs`).
- **Tests:** `tests/test_emitter_runs_1956.py` (observer on clean, disturbed and noisy coasts with the simulations'
  noise model, stop reasons, k learning and reset, fraction fallback, storage round trip and rollback-safe load, the
  recorder opt-in, `first_peak` equal to the old nightly loop).
### Radiant overshoot control, alpha (Issue #1956, 1.0.69)

A per-zone setting, `emitter_overshoot_control` (Configure -> Advanced, "Radiant overshoot control, alpha", **off by default**, an early test feature). It acts only on a zone whose Heating system is radiators or underfloor, whatever its primary engine, and only through the one setpoint path. With it off, or on a forced-air zone, nothing changes: no write, no event, no output differs (pinned in `tests/test_emitter_alpha_1956.py` and `limiter_off_by_default_1956`).

**The overshoot limiter** (`emitter_limiter.py`, pure; driven by `AutomationEngine.overshoot_limit_check` from the coordinator's 5-minute check, after the early-stop check):

- *Prediction:* the coordinator advances the stored emitter filter state (`EmitterModelStore.emitter_f` / `mass_f`, at most 60 minutes old) to now with the heating minutes since (`emitter_limiter.live_emitter_f`, the model's own first-order lag) and asks `predictor_emitter.coast` (through `prediction_engines.emitter_coast_from_state`) for the peak if the heating stopped now.
- *Start:* in a heat-mode thermostat that reports heating, after the minimum run (radiators 10 min, underfloor 15 min), when `mean5 + k * (peak - mean5) >= target + 0.5 F`. `mean5` is the 5-minute mean of the readings; `k` is the learned overshoot correction (`EmitterLive.overshoot_k()`, 1.0 until learned, clamped 0.5-1.5).
- *Action:* a separate signed term `("limiter", -x)` in `AutomationEngine._command_adjustments` sets the heat setpoint **1 F under the comfort target** (it also cancels a remote-sensor raise), never lower than the comfort floor minus 1 F. The comfort target itself never moves: any writer re-sending the same target keeps the lowering; a new target is written plain and the next check releases. `remote_offset.combine_adjustments` is unchanged.
- *Release* (first that applies): the setting turned off; a gate closed (`gate:<why>`); the thermostat left heat mode; the target changed; **comfort guard**: the 5-minute mean is 0.5 F under the target (at once); **4 hours**; **peaked**: at least max(15 min, the minimum off time: radiators 10, underfloor 20) after the start, the 10-minute mean is 0.15 F under its highest value since the start. The release writes the target back (not after an owner's change or a new target, whose writer's value stands).
- *Gates:* the shared `_write_adjustment_gate(now, "heat")`, factored out of the humid overcool gate: start-up grace, a time-of-use bank, a dashboard Resume restore in flight, the sleep window, and the remote-offset vetoes (occupant change, fireplace, away, override, door pause, nat-vent, window open; a door inside its debounce freezes the state as it is).
- *Records:* each lowering calls `record_ca_stop(t, "ca_limiter")` so the run records learn `k` from it.
- *Cycle samples (1.0.70):* the lowering and the release are adjustment-only writes (same comfort target, mode and remote offset; only the limiter term moved), so they share the humid-overcool echo memory (`_note_overcool_before_write` / `overcool_adjustment_echo`): the main `CycleRecorder` (#1512), the run observer and the `setpoint_change` chart row do not read them as a setpoint change. The heating stops as it would at that target, so the cycle keeps its run and its coast (before 1.0.70 the stop seconds after the lowering closed the cycle with `cut="setpoint_change"` and no coast). The stop is still labelled `ca_limiter` in the run records (from `ca_stop_mark`). The bedtime early stop arms the sleep band, a real target change, and still cuts like every bedtime setback.
- *Comfort promise:* P7 needs no change. While the limiter acts the promise reading carries the comfort target (`remote_comfort_target_f`), so the thermostat-deadband excuse judges the target, not the lowered setpoint; a bedtime early stop starts at most 90 minutes before bedtime, and the last 60 are P7's transition band (the lower floor is judged), so the day floor is judged for at most 30 minutes, under P7's 45 (`tests/test_emitter_alpha_gaps_1956.py`).
- *Status tab:* the status payload's `coast_adjusted` (`{reason, lowered_by, until}`, display unit) gives one line on the thermostat card ("Letting the stored heat coast: target 1°F lower until 14:35" / "Stopped early for bedtime: the stored heat keeps the room warm").
- *Events:* `overshoot_limit_started` (`lowered_by_f`, `target`, `indoor`, `predicted_peak`, `until`, `observe_only`) and `overshoot_limit_ended` (`reason`, `lowered_by_f`, `minutes`, `target`, `observe_only`).
- *State:* in memory only; a restart forgets it and the next check decides again.

**The bedtime early stop** now uses **three quarters of the coast** (`EmitterLive.early_stop_fraction()`, 0.75 default, lower after misses), capped at **90 minutes for radiators and 60 for underfloor**, and its comfort guard allows the room at most **min(learned swing, 1 F)** under the floor before bedtime (was the swing, default 1.5 F). This applies to the shipped path (radiator / underfloor model as primary) with the setting off too, as the owner decided; with the setting on the early stop also runs on a radiator / underfloor zone whose primary is another engine, from the emitter model's own stepper (`prediction_engines.emitter_stepper`). When it arms it calls `record_ca_stop(t, "ca_early_stop", drop_at=bedtime, predicted_at_drop_f=...)` with the room the model expects at bedtime (`thermal_lead_time.emitter_room_at_drop`), so the share is learned. No away or time-of-use early stop.

**Outputs for hardware Climate Advisor does not drive.** No new entity. With the setting on, while the limiter or the early stop acts, the Heat Threshold, Target Temperature and the heating group demand (all from `active_thresholds_for` / `target_band.effective_target_now`) show the lowered heat target, with the attribute `coast_adjusted: {reason: overshoot | bedtime, lowered_by_f, until}` on Heat Threshold and Target Temperature. Observe-only (automation off) makes the same decisions and shows the same outputs; it writes nothing (dry-run log). The assistant's `describe_zone` reports `radiant_overshoot_control: {enabled, acting}`.

**Goldens (pending, unsigned).** `limiter_lowers_then_restores_1956` (67 F at 13:44:59, back to 68 F at 14:34:59 once peaked), `limiter_off_by_default_1956`, `limiter_respects_comfort_floor_1956` (back to 68 F at 13:59:59 when the room is 0.5 F under), and `emitter_setback_starts_before_bedtime_1956`, the proposed replacement for the locked `emitter_setback_starts_before_bedtime_1775`: the setback now starts at the 22:09:59 check (20 minutes before bedtime) instead of 22:04:59 (25 minutes). The locked golden's windowed assertions still pass with the new time; its text describes the old one.

## Offline scoring

`tools/predict_backtest.py --engine emitter` (default `--engine v4` is the report as before). Each test week the emitter model is fitted on the same training rows as v4, strictly before the week (the leak guard applies), and scored at each anchor beside v4 and "no change" on the same inputs: the same forecast, setpoints, planned windows and in-progress run. A second table lists, per sensor, season and lead, `n`, no-change, v4 and emitter MAE, the delta and the emitter bias over the SAME anchors, then each week's `tau_e` and fit diagnostics. The DP-8 gate, `--publish` and the published JSON are unchanged. The emitter model has no sleep node, so it is scored on `_ca` outside the sleep window and on the primary sensor.

## Phases

| Phase | Content | State |
|---|---|---|
| 0 | `predictor_emitter.py`, fit diagnostics, backtest `--engine emitter`, tests, this spec. Unregistered. | 0.9.114 |
| 1 | Run the backtest on real radiator / underfloor homes; settle the promotion numbers. **Part done (0.9.121):** the `heating_system` config option (forced air default / radiators / underfloor), a one-way item (new config option, `config.get` with the `forced_air` default, no migration) already owner-approved as part of the plan. Still open: the real-home backtest runs and the promotion numbers (phase 2's scores now accumulate them live). | partly done |
| 2 | Shadow fit and scoring next to v4 (no decisions). **Done (0.9.121):** for a radiators / underfloor zone a nightly fit (a worker process, beside v4's, under the same domain-wide fit lock) and a 30-minute shadow cycle; the model's 1/4/12/24 h forecasts are archived and scored against the real house, next to v4 and to no change (MAE at 1/4/12 h, bias in the 2 hours after a heating run starts and stops, heating days against the 14 the criteria ask for). Two new entry-scoped files per such zone; shown read-only in the Debug tab and `GET /engines` as "Radiator / underfloor model (shadow)". Not registered as an engine; nothing reads it to decide. | 0.9.121 |
| 3 | Register the engine and make it primary or comparison engine on request, per zone, for homes whose `heating_system` is radiators or underfloor (selection and parity). **Done (0.9.130).** The bedroom-sensor loop follows v4's rule (see Selection). | 0.9.130 |
| 4 | Per-emitter-type priors and bounds, the cycle-model `MODEL_VERSION` bump and emitter-aware control. **4a done (0.9.140):** per-type `tau_e` start priors, the emitter-aware `HouseStepper` and the lag- and coast-aware pre-heat lead. **4b done (0.9.142):** the operation timeline steps the emitter, the bedtime setback starts a coast early, three goldens (promoted after 1.0.0). **Not done, on purpose:** the cycle-model emitter variant and with it the `MODEL_VERSION` bump to 3: the cycle model only feeds a display and the HVAC confidence grade (and only when v3 is primary), so a radiator zone loses nothing a decision reads, and a version bump is a one-way change nothing here needs; plan section 6 makes the bump conditional on such a variant and none was added. The sim-harness plant (a physical emitter in the simulated house) is merged separately; the goldens pin the model instead (`emitter_model` in the scenario). | done (0.9.142), cycle-model variant not done |

Each later phase is a separate decision; this document does not approve it.

**Phase 1 must settle** (known gaps, measured on the synthetic plants):

- The 12 h lead, and slow-emitter plants below 1 h. Walk-forward in the tests (closed loop, fit on 24 days, score hourly anchors of the last 6) the table is the MEAN over seeds 1-5 of the MAE in F, emitter vs v4, with the mean delta (emitter - v4, negative is better) and the spread (standard deviation over the seeds) of the delta. One seed is one noise draw and one weather wave, and the per-seed delta moves by up to about 0.1 F, so single-seed claims are not made.

| Plant | 1 h emitter / v4 / delta +- sd | 4 h | 12 h |
|---|---|---|---|
| tau_e 0.25 h | 0.232 / 0.319 / -0.087 +- 0.027 | 0.401 / 0.357 / +0.044 +- 0.050 | 0.405 / 0.370 / +0.036 +- 0.050 |
| tau_e 0.5 h | 0.259 / 0.294 / -0.036 +- 0.059 | 0.296 / 0.363 / -0.067 +- 0.046 | 0.417 / 0.405 / +0.012 +- 0.092 |
| tau_e 1 h | 0.229 / 0.291 / -0.063 +- 0.046 | 0.368 / 0.419 / -0.051 +- 0.013 | 0.524 / 0.527 / -0.002 +- 0.039 |
| tau_e 2 h | 0.139 / 0.310 / -0.171 +- 0.029 | 0.295 / 0.460 / -0.165 +- 0.050 | 0.414 / 0.474 / -0.060 +- 0.059 |
| forced air | 0.289 / 0.285 / +0.003 +- 0.004 | 0.271 / 0.284 / -0.013 +- 0.006 | 0.295 / 0.286 / +0.008 +- 0.012 |

  What is asserted (mean over the 5 seeds): forced air within 0.03 F of v4 at every lead; `tau_e` 1 and 2 h better at 1 h and 4 h; `tau_e` 0.5 h better at 4 h and not worse at 1 h; the 12 h delta at most +0.05 F on every emitter plant. What is NOT claimed: any win at 12 h. Plants with `tau_e` 0.25-0.5 h can be WORSE than v4 at 12 h, by up to about 0.1 F on a single seed (seed 3 at 0.5 h: +0.11 at 12 h; at 0.25 h +0.11 at 4 h and 12 h), and the 0.25 h plant is worse at 4 h on average (+0.044): a short lag is small enough that the emulated thermostat's cycle timing over many hours outweighs it. The promotion criterion (at least 0.05 F better at every lead) is therefore not met on these plants at 12 h; phase 1 must fix or accept this on real homes (candidates: shrink `tau_e` toward 0 when the cost cut is small, calibrate the emulator's cycle timing per zone).
- Coupling to v4's private helpers: `predictor_emitter` imports `_Problem`, `_solve`, `_run_duty`, the sample and anchor builders and the thermostat dataclass from `predictor_v4`. A refactor of those in v4 changes this model; `tests/test_v4_shadow_structural.py` and the nesting test (`tau_e` = 0 equals v4 to 1e-12) are the guards. Phase 2 should promote them to a public surface or copy them.
- The chart_log path is sound: duty is exact from the action-change rows, and a run in the plant's own timezone recovers `tau_e` 1.05 for 1.0 and 2.09 for 2.0. (A run in the wrong timezone shifts the sun term by hours and drags `tau_e` toward 0.6; phase 1 runs must use the home's zone.)

## Promotion criteria

The emitter model was planned to become selectable for a zone only when, over at least 14 heating days of walk-forward scoring on that zone:

1. its MAE at 1, 4 and 12 h is at least 0.05 F below v4's at each lead;
2. its bias in the 2 hours after a heating start and in the 2 hours after a heating stop is at least halved against v4's;

Owner decision (2026-12-03): these are **advisory, not a gate**. The model is selectable as soon as `heating_system` is radiators or underfloor, whatever it has scored. The 14-heating-day scores are shown in the Debug tab ("Radiator / underfloor model", beside v4 and no change) to help the user decide whether to choose it; nothing blocks or reverses the choice.

## Tests

`tests/test_predictor_emitter.py`: `tau_e` = 0 equals `predictor_v4.rollout` (replay and cooling emulation, to 1e-12); `tau_e` recovery on closed-loop plants of 0.25-2 h with noise and 0.1 C rounding, and 4 h with the slow bounds; v4's `a_o` under-estimate and slow first-hour warm-up on the same plant (idealised fixed 473-minute daily run, 30 days); a forced-air plant with no lag in the diagnostics; tau-to-0 emulation equal to v4's, the longest run honoured, stored emitter heat ending a run early, emulator overshoot after the stop; no integration module importing the model; walk-forward 1/4/12 h MAE against v4 averaged over 5 seeds at `tau_e` 0.5, 1, 2 and forced air (the asserted claims are listed under Phase 1); a slow sensor inflating `tau_e` on forced air (the known limitation); round trip, malformed input, determinism; the backtest option end to end.

`tests/test_emitter_engine_1775.py` (phase 3): registry contract and label; the offer / validate rule by `heating_system`; primary != comparison; the stored choice read as v4 / none on forced air, never rewritten, one log line per value, restored on switching back; the engine's `fit`, `predict` (horizon cut, empty curve), `_ca` copy of the model's one line and the `control_model` cache; v4's learning gate (defaults, schedule estimate, never v4's fit); rate scalars equal to v4's arithmetic on the emitter's house; the house stepper; the decisions' path is the no-thermostat baseline (`baseline=True` reaches `run_cycle`, and the path falls well below the band edge where the plan holds it; reverting the flag fails it); the display cycle's week-long forecast and the sleep-loop rule (none without a bedroom node, the loop with one); the cooling-run branch of the loop rollout. `tests/test_predictor_emitter.py` and `tests/test_emitter_shadow_1775.py` carry the module and shadow cases. `tests/engine_views_1775.mjs` (run by `tests/test_engine_views_1775.py` and CI): the Analysis headline miss for an emitter primary and the read-only Settings view showing the engine in force with a note. `tests_ha/test_emitter_engine_options_1775.py`: the options flow offers / hides the engine by `heating_system`. `tests_ha/test_radiator_home_1775.py`: the exact plan commands as primary (7 over the 3 h advanced), learning state, switching to forced air and back.

`tests/test_emitter_phase4a_1775.py` (phase 4a): the prior per type and inside the bounds; a radiator fit pinned to its 0.9.133 numbers; the shadow fit and `EmitterEngine.fit` both pass the type's bounds and starts (revert: the prior not passed); the measured underfloor effect (same optimum, fewer iterations); v4's stepper byte-identical (fields `None`, `step` equal to `free_step`); `step_heat` equal to the rollout step to 1e-12; `coast_minutes` of a charged against a cold emitter; the lead with the emitter longer than the instant one and never longer than the left-on reach, warm against cold start, the warning rule, the 6 h coast cap, equal to the old lead at the lower bound, with the fields absent and for cooling. `tests_ha/test_radiator_home_1775.py` (h): the thermostat of a radiator house is at the bank target at 17:00 while a no-lag house's is not yet (schedule through the entry's config); a forced-air zone's lead is the base commit's number.

`tests/test_sim_emitter_plant_1775.py` (0.9.136): the simulation harness's radiator / underfloor plant option (`HouseParams.emitter_tau_h`, `--emitter-tau-h`): the default plant byte-identical, `tau_e` about 0 equal to it to 1e-9, a 1 h emitter keeping the room rising after a stop and warming slower after a start, a generated day end to end (docs/sim-harness-spec.md).

## Shadow scoring rules and known gaps (0.9.121, phase 2)

- **Scored points.** A point is a 30-minute slot `t` with a chart-log reading at `t` and at `t - lead`, an emitter forecast written `lead` ahead for `t`, and (when v4 runs and has any forecasts in the window) a v4 forecast for the same slot. All three engines are scored on exactly those points: a slot where v4's archive has a gap is dropped for the emitter too. Only slots whose forecast day (`t - lead`) is a heating day count.
- **Heating days.** `heating_days` counts the distinct heating days (of the day the forecast was made) with at least one scored point, per lead; the top-level number is the 12 h lead's, the slowest to fill. A heating day seen in the chart log that the model was never scored on does not count towards the 14 the promotion criteria ask for.
- **Window.** The scores cover the whole retained archive (`EMITTER_SCORE_WINDOW_DAYS` = 400, the archive's own retention), not a rolling 30 days: a mild climate may never see 14 heating days in 30. Measured at full size (364 days of chart-log rows, emitter and v4 archives of 400 days) the pass takes 188 ms of executor CPU (64 ms for 120 days, 30 ms for 30), inside the 0.5 s executor budget; the post-start / post-stop bias scan bisects the slots (it was events x slots and took 4.4 s at 400 days).
- **Fit order.** The emitter fit never runs ahead of this zone's v4 work: the nightly timer, the first fit and the 6-hourly retry start it from the tail of v4's fit or night replay, so it queues on the shared fit lock behind v4 and the other zones' fits that are already waiting.
- **Sleep loop (closed in 0.9.130 by following v4's rule).** v4's display cycle hands its predict the emulated bedroom-sensor outer loop (`sleep_loop`, Issue #1553) only when the sleep sensor is a node of its model. `predictor_emitter.predict` takes the same `sleep_loop` (plus `ca_sleep_time` / `ca_wake_time`); the coordinator passes it by the same rule (`EmitterLive._sleep_window` calls `V4Live.sleep_node`), and the emitter model has no bedroom node, so today it passes none and the forecast is the plain one, as v4's is for a model that does not separate the bedroom. With a loop that is passed, its target reading is the room's own predicted reading; a loop that changes nothing, or no window, reproduces the plain forecast exactly.
- **Switching back.** Changing `heating_system` back to forced air stops the shadow (nothing is loaded, fitted or written) but leaves `climate_advisor_emitter_archive_<id>.json` and `climate_advisor_emitter_model_<id>.json` on disk, unloaded, until the zone is removed or the option is switched back to radiators / underfloor, which loads the old archive and model again (the next nightly fit refreshes the model).
