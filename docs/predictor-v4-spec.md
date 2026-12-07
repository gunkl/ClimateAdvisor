<!-- Nav: ← [Thermal Model v3](thermal-model-v3-spec.md) | → [predictor_v4.py](../custom_components/climate_advisor/predictor_v4.py) [fit#L1079](../custom_components/climate_advisor/predictor_v4.py#L1079) [predict#L1464](../custom_components/climate_advisor/predictor_v4.py#L1464) | ↔ [v4 Shadow](v4-shadow-spec.md) [Chart State Log](chart-log-spec.md) [Forecast Archive](forecast-archive-spec.md) -->

# Predictor v4 - Territory Spec (Tier 3)

## Anchors

| Question | Short answer | → Full answer |
|---|---|---|
| What does v4 predict and for whom? | The temperature each configured room sensor will read 1-24 h ahead, learned from the home's own chart_log. On Zone 1 (real data) its 4 h MAE on the reading CA shows is about 0.6-0.8 F against 1.5 F for "nothing changes" and 1.6 F for v3. | [Model](#model-equations), `predictor_v4.py#L1079` |
| Does anything decide with v4? | Only when v4 is the PRIMARY engine (default, Issue #1230 R6b): the ceiling guard and nat-vent plan read its no-HVAC baseline path (`run_cycle(baseline=True)`), the rate decisions read `control_rates()`. As the comparison engine, or when its fit is `none`, nothing decides with it. | [Control feed](prediction-engines-spec.md#control-feed-r6b), [v4 Shadow: invariant](v4-shadow-spec.md#nothing-on-a-decision-path-reads-v4) |
| What is the state, and what are the inputs? | Primary node `H` (the thermostat's room reading), hidden thermal mass `M`, one node `B_j` per extra sensor. Inputs per 15-min step: outdoor temperature, sun, windows open, fan running, heating duty, cooling duty. | [Model](#model-equations) |
| Why does a newly logged sensor get a v4 line after 3 days, and does that line change any decision (Issue #1422)? | A sensor the whole-window rule leaves out is judged over the span since its own first `indoor_sensors` row (`NODE_MIN_HISTORY_DAYS` = 3, 50 % coverage) and fitted AFTER the control fit with the house held, into `display_nodes`. Display only: never in `sensors`/`nodes`, so control rates, the control path, `_ca` and the night strategy are byte-identical with or without it. Folded in at the 6-hourly check when one newly qualifies. | [Display-only nodes](#display-only-nodes-issue-1422) |
| Which model do the decisions read: the stitched CA reading or a model per room (Issue #1432)? | B (a node per room: the thermostat entity as the primary, the sleep sensor as a node, composed into `_ca` by time of day) once BOTH have `NODE_MIN_HISTORY_DAYS` (3) of their own readings at `NODE_MIN_COVERAGE` (50 %) - or the old whole-window coverage - AND B's `_ca` replay on the training rows is no worse than A's (the stitched `_ca` model) at 1, 4 and 12 h within `CA_GATE_TOLERANCE_F` (0.05 F). Otherwise A. Sleep hours are never forecast from the thermostat's room while a separate sleep sensor exists. Logged on every fit; a change is a `forecast_model_changed` Activity row. | [Control model choice](#control-model-choice-issue-1432), [The `_ca` line](#the-_ca-line) |
| How is the thermostat modelled? | Replayed from the recorded heating/cooling duty when fitting; emulated when predicting, from the plan's heat/cool setpoints with learned start offsets, burst length and reading quantisation. | [Thermostat](#thermostat-learning-and-emulation), `predictor_v4.py#L487` |
| When is `predict()` allowed to answer? | Never when `confidence == "none"` (< 3 days of samples, diverged fit, or no 10 % skill over "no change" at 4 h on the training data). Callers then treat v4 as not learned yet: as primary the chart shows the schedule estimate and the decisions take their "learning not finished" defaults (never v3, [Prediction Engines Spec](prediction-engines-spec.md#fallback-while-the-primary-is-learning)); the accuracy views score nothing for v4. | [Confidence Gates](#confidence-gates), `predictor_v4.py#L97-L101` |
| What happens to a mode the last 30 days do not show - heating in summer, cooling in winter (Issue #1525)? | Its learned gain, thermostat offsets and grade are CARRIED from the previous fit while the window cannot grade it (unseen, or too few starts / anchors of it), never re-derived from the other mode; once the window grades it, its new runs displace the carry (share halves per 20 new runs, per 5 when they contradict; released below 0.05). Window / fan / node rates the window has no data for keep the learned value. Only a mode v4 never graded keeps the production ratio. | [Season carry](#season-carry-issue-1525) |
| Are heating and cooling graded apart (Issue #1469)? | For display only: `fit["modes"]` grades each mode `none`/`unseen`/`low`/`ok` (its own usable starts and its own 4 h skill on the anchors where it ran), shown on the Debug tab. The whole-model `confidence` and every decision input are unchanged. | [Per-mode grades](#per-mode-grades-issue-1469) |
| How is the forecast corrected? | 24 learned hourly biases (actual - forecast, interpolated around the clock) plus today's current miss decaying with a learned time constant, applied INSIDE `predict()` to the RAW forecast. | [Forecast Correction](#forecast-correction), `predictor_v4.py#L753` |
| How long does a fit take? | Typically 0.2-6 s for 30-60 days of data on a laptop (100-iteration cap, 160 anchors, 2 sensors; a warm refit that moved far from its start, or any fit that did not converge, runs a second start). `predict()` is about 1 ms. | [Performance](#performance) |
| Where does the fitted model live, who calls `fit()`/`predict()` and when? | `v4_shadow.py` and the coordinator call them: nightly fit 03:15, predict every 30-min cycle, model in `climate_advisor_v4_model_<id>.json`, predictions in `climate_advisor_v4_archive_<id>.json`. | [v4 Shadow Spec](v4-shadow-spec.md) |
| How is v4 scored against v3 and "no change"? | `GET /api/climate_advisor/prediction_accuracy` (live archive) and `tools/predict_backtest.py` (walk-forward history; the DP-8 rows are information only since 0.9.4: they switch nothing on or off). | [REST API](rest-api.md#get-apiclimate_advisorprediction_accuracy-issue-1230-r1), [Debugging Guide](09-DEBUGGING-GUIDE.md#prediction-backtest-toolspredict_backtestpy-issue-1230-r1) |

## Decision rates (Issue #1230 R6b)

`control_rates(model)` turns a fitted model into the thermal-model scalars the rate decisions read when v4 is the primary engine (`k_active_heat`, `k_active_cool`, `heating_rate_f_per_hour`, `cooling_rate_f_per_hour`, `k_passive`, `confidence`, `confidence_k_passive`, and since Issue #1505 `k_vent_window` = `-(a_o + a_w)`, `k_vent_fan` = `-(a_o + a_f)` and `confidence_k_vent`; a term in `fit["frozen"]` is exported as None, whichever encoding the list uses: v4 writes node-prefixed names (`h/a_w`), the radiator / underfloor model bare ones (`a_w`), and `rates_from_house` strips the `h/` prefix before the check (before 0.9.137 it read only the bare form, so v4 exported start values); a term carried from an earlier window, Issue #1525, is in `fit["carried_params"]` instead and is exported): the net gain of one hour of continuous heat (cool) from a settled room, rolled through this module's own `rollout` with no leak and no sun (so the hidden-mass lag is included, about 0.8 x `q_h` for the fitted Zone 1 house); `k_passive = -a_o`; grade `low` -> `low`, `ok` -> `medium`. `v4_shadow.run_cycle(baseline=True)` predicts the house with no setpoints (planned windows only): the path the ceiling guard and the nat-vent plan scan. Design, sensor choice and fallback: [Prediction Engines Spec: Control feed](prediction-engines-spec.md#control-feed-r6b).

## Scope

- **File:** `custom_components/climate_advisor/predictor_v4.py` (pure Python; `math`, lists, dataclasses; no numpy/scipy, no `hass` import)
- **Entry points:** `fit()`, `predict()`, `step_mass()`, `samples_from_chart_log()`, `learn_thermostat()`, `learn_forecast_correction()`, `to_dict()` / `from_dict()`, `rollout()`
- **Integration step:** 15 minutes (`V4_STEP_MINUTES`); all temperatures internal degrees F, time in hours inside the equations.
- **Not covered here:** where the fitted model is stored and when it is fitted, the per-cycle inputs, the v4 prediction archive and the three files ([v4 Shadow Spec](v4-shadow-spec.md)); the REST endpoint ([REST API](rest-api.md#get-apiclimate_advisorprediction_accuracy-issue-1230-r1)); the walk-forward backtest `tools/predict_backtest.py` ([Debugging Guide](09-DEBUGGING-GUIDE.md#prediction-backtest-toolspredict_backtestpy-issue-1230-r1)); the preview page ([Architecture Reference](02-ARCHITECTURE-REFERENCE.md#prediction-accuracy-preview-page-issue-1230-r1)). Which engine drives the decisions is the [Prediction Engines Spec](prediction-engines-spec.md) (v4 as primary by default; v3 is [Thermal Model v3](thermal-model-v3-spec.md)). v4 trains on the [Chart State Log](chart-log-spec.md) rows and, when available, [Forecast Archive](forecast-archive-spec.md) snapshots.

## Model Equations

With `dt = 0.25 h`, inputs of the step *ending* at each grid point (explicit Euler, state before the update on the right-hand side):

```
sun(hour) = sin((e - 8) / 10 * pi)   for e = hour - phase in [8, 18), else 0      (local clock hour)
leak      = a_o + a_w * windows + a_f * fan
dH        = leak * (out - H) + c_hm * (M - H) + s * sun + q_h * u_heat - q_c * u_cool
dM        = c_mh * (H - M)                                  # hidden thermal-mass node
dB_j      = b_h * (H - B_j) + (b_o + b_w * windows) * (out - B_j) + s_b * sun
            + q_b * (u_heat - (q_c / q_h) * u_cool)         # one per extra sensor; never feeds back into H
```

- `u_heat` / `u_cool` are the fraction of the 15-minute step the thermostat heats / cools (0..1), so a 10-minute burst is 0.67.
- Cooling is the symmetric counterpart of heating with its own gain `q_c` (a subtraction); extra sensors receive the same share `q_b` of the cooling as of the heating, scaled by `q_c / q_h`.
- The primary node is the thermostat's room reading (the finer companion sensor when CA uses it, 0.9.2+). Nodes are driven by `H` only, which is why the Jacobian for node parameters re-rolls only that node.
- Fan: `fan_running` from chart_log (whole-house fan or blower); the blower and the whole-house fan are not distinguished by chart_log, so `a_f` is the average effect of "fan running".

### Parameters and bounds

| Name | Unit | Start | Low | High | Meaning |
|---|---|---|---|---|---|
| `a_o` | 1/h | 0.03 | 0.001 | 0.5 | envelope leak to outdoor |
| `a_w` | 1/h | 0.10 | 0 | 1 | extra leak with windows open |
| `a_f` | 1/h | 0.30 | 0 | 2 | extra leak with the fan running (capped so Euler at 15 min stays stable) |
| `c_hm` | 1/h | 0.6 | 0 | 3 | air <- mass coupling |
| `c_mh` | 1/h | 0.2 | 0 | 1 | mass <- air coupling |
| `s` | F/h | 0.7 | 0 | 5 | sun gain at the peak of the sine |
| `phase` | h | 3.0 | 0 | 5 | sun sine shift (peak at 13 + phase) |
| `q_h` | F/h | 8.0 | 0.5 | 40 | heating gain while on |
| `q_c` | F/h | 8.8 | 0.5 | 40 | cooling gain while on |
| `b_h` | 1/h | 0.4 | 0 | 3 | extra node <- house air |
| `b_o` | 1/h | 0.02 | 0 | 0.5 | extra node <- outdoor |
| `b_w` | 1/h | 0.10 | 0 | 1 | extra node <- outdoor, windows open |
| `s_b` | F/h | 0.1 | 0 | 3 | extra node sun gain |
| `q_b` | F/h | 4.0 | -5 | 40 | share of the HVAC gain reaching the extra node |

Parameters with no data behind them are **frozen** at their start (or warm-start) value and listed in `fit["frozen"]`: `a_w`/`b_w` when no window-open step is in the anchors, `a_f` when the fan never ran, `q_h` when heating was never seen, `q_c` when cooling was never seen (then tied to `q_h * 6.13/5.55`, production's learned cool/heat ratio; if only cooling was seen, `q_h = q_c / (6.13/5.55)`), `q_b` when neither mode was seen. "Seen" = at least 8 anchor steps (2 h) with that duty. The ratio tie applies only to a mode the previous model never learned: a learned mode, and a learned window / fan / node rate, is held at the previous model's value instead and listed in `fit["carried_params"]`, not in `fit["frozen"]` ([Season carry](#season-carry-issue-1525)). `fit["frozen"]` therefore means "no data behind the value", which is what `control_rates` and the night strategy read it as.

### Hidden-mass filter

The mass state at an anchor is not assumed equal to `H`: it is the filter `M <- M + c_mh * dt * (H_measured - M)` run over the contiguous history before the anchor (reset to `H` at a break). `step_mass()` is the same filter for the live cycle; callers carry `mass_f` between 30-minute cycles (it advances one 15-min step per call, so the coordinator calls it per elapsed step). `predict(mass_f=None)` starts at the primary reading.

## Thermostat Learning and Emulation

Occupant view: the dashboard line used to tell a person with the heat on that the room would be ~1 F colder than it ends up (and ~1 F warmer with the AC on), because the predictor's thermostat started a short burst at its start threshold and then idled - it had no stop condition, so it delivered 0.34-0.5x the recorded duty (Issue #1230 R1b traces). The emulator is now hysteretic.

**The setpoint quantity.** Training and prediction use the SAME quantity: the plan's target band edge for the mode (heat: `lower`, cool: `upper`), which is all the live shadow knows. `samples_from_chart_log` assigns it to `V4Sample.heat_sp_f` / `cool_sp_f` as follows: only ACTIVE rows set the mode (heating -> heat, cooling -> cool); an idle row keeps the last active mode within 12 h (else a guess from the outdoor temperature) and takes that mode's OWN band edge, never the opposite edge (the simulated zones log the opposite edge while idle, which used to reject ~80 % of the starts). Rows without a band use the row `setpoint` on active rows and the last active row's setpoint of that mode on idle rows. The real house commands a heat setpoint about 1.5 F above the band floor; calibrating against the band absorbs that into the learned offsets (`--setpoint-source commanded` moves the backtest by only 0.1-0.25 F).

**The thermostat is learned against the COMMANDED setpoint (Issues #1593, #1609).** A sample with a band takes the row `setpoint` (`_commanded_setpoint`) when it is this mode's setpoint (nearer this mode's band edge than the opposite one: the row logs one setpoint, the thermostat's mode); rows without a logged setpoint, or with a setpoint of the other mode, keep the band edge, and a row with an occupant `override` has NO setpoint (the occupant's value, which the plan never feeds: it neither teaches a start nor enters the calibration, whose anchors need a known setpoint at every step). Occupant view: the thermostat starts and stops relative to what it is told, and on one home's native readings it does so the same way at every hour (starts 1.36-1.98 F below the commanded setpoint, typically 1.44 F; stops 0.36-0.64 F below it), while against the band edge the same runs looked different by time of day - the schedule's wake ramp logs `lower` 66.5-67.5 while the house commands 68 from wake time, the remote-sensor loop commands the sleep floor + 2 F at night, the bedtime ramp logs 67 while the house commands 66, and override days held 69-70 against a 68 band. Mixed, they calibrated a 0.5 F start offset; now the 30 days before 2026-11-18 calibrate 1.5 / -0.5 F (`tests/test_v4_sleep_loop_1593.py::TestFittedThermostat`). Accepted heat starts 66 -> 25 of 84 (starts right after a wake or loop raise are setpoint-change starts; the gate needs 5), calibration anchors 92 -> 55. Transition: the thermostat is not stored and blended; every fit (nightly, 03:15) re-learns it from the last 30 days of chart rows (only a mode the window cannot grade keeps the carried offsets, #1525). On upgrade the stored model keeps its thermostat until the next nightly fit, which reads the same rows with this quantity; no house or node value is reset (the setpoint never enters the house fit: one home's refit before/after, identical house and node parameters). The forecast feeds the same quantity (Issue #1616): the display cycle gives the thermostat the band the engine arms (no bedtime or wake ramp) plus the emulated loop offset, and an occupant override's setpoint until it is due to end (`v4_shadow.with_armed_band`); `tools/predict_backtest.py` scores that rule by default (`--setpoint-source armed`; `schedule` keeps the logged band with its ramps for comparison).

`learn_thermostat_detail(samples, primary)` (`learn_thermostat` is the thermostat-only wrapper) returns `V4Thermostat` plus start counts:

- **Start offset** (`on_below_f` / `on_above_f`): a sample whose heating (cooling) duty is > 0 while the previous contiguous sample's was 0; offset `setpoint - min(reading_prev, reading_now)` (`max(...) - setpoint` for cooling). Starts where the setpoint in force changed between the previous two samples or the start sample are not accepted. Median of at least 5 accepted starts, clamped to [-2, 4] F; otherwise the calibrated default 0.0 (hold at the setpoint), no longer the silent 1.0. This is only the uncalibrated estimate - `fit` refines it.
- **Stop offset** (`off_above_f` for heating: stop at `sp + off`; `off_below_f` for cooling: stop at `sp - off`): median of (reading around a run's end - setpoint) over runs whose setpoint did not move; default 0.0.
- **Run length:** `burst_minutes` / `burst_cool_minutes` are the median total active minutes of a run (reported; clamped 90 / 120). The emulator's **minimum run** is `min_run_heat_min` / `min_run_cool_min`: the 20th percentile of the run lengths, in [5, 30] min (a v1 model carries neither: `min(burst, 15)`). The old median was saturated on four of seven zones and is not a minimum.
- **Accepted-start counts** go to `fit["starts_accepted"]` / `fit["starts_total"]` per mode. A mode the zone uses (`heat_seen` / `cool_seen`) with fewer than `GATE_MIN_ACCEPTED_STARTS = 5` accepted starts is not trusted: the emulator keeps the calibrated defaults for it, `fit["thermostat_defaults_used"]` is true and confidence is at most `low` (reason "too few accepted thermostat starts in a used mode").
- **Reading quantisation:** `reading_step_f` = 1.0 when at least 98 % of the primary readings are whole numbers, 0.5 for half-degree, else 0. The thermostat acts on the rounded reading. A whole-degree house is where the old median start offset collapsed to 0 (it ran the room ~0.75 F warm); the calibration recovers the true offset (see `TestQuantisedReadings`).

**Closed-loop calibration (`_calibrate_thermostat`, in `fit` after the optimum is found).** For each mode with at least 5 accepted starts and 50 scored points, the EMULATOR (not the recorded-duty replay) is rolled from up to 100 training anchors - with the run state at the anchor and the setpoint the sample carries - and the weighted squared error against the recorded primary readings is compared over a grid of (on, off) in {-0.5, 0, 0.5, 1, 1.5, 2}^2 (36 candidates). Candidates are visited nearest-to-default first; among those within 4 % of the lowest squared error the least biased (smallest mean signed error) wins, because the replayed fit assumed a room that holds its level. Only anchors whose setpoint is known at every step are used (data hygiene: an unknown setpoint would teach "never heat"). Result in `fit["thermostat_calibration"][mode] = {calibrated, on_f, off_f, rmse_f, rmse_default_f, anchors}`; `V4Thermostat.calibrated` is true when any mode was calibrated. Cost: about 0.3 s per mode.

**Emulation (`rollout`, predict path), per 15-min step.** With the reading `rd` the thermostat sees (`H` rounded to `reading_step_f`):
1. A heating run ends when its setpoint is gone, or (after its minimum run) `rd >= sp + off_above` (cooling: `rd <= sp - off_below`).
2. If idle: heating starts when `rd <= heat_sp - on_below`; else cooling when `rd >= cool_sp + on_above`.
3. A running heat step's duty is `min(1, max(need, min_left))` (`_run_duty`): `need = (stop - H_free) / (q_h * dt)` is the duty that lands the room on the stop point, `min_left = (min_run - elapsed) / 15` what is left of the minimum run. A step below 1 is PARTIAL and ends the run: a run short of its minimum run that would pass the stop point runs only to the minimum run, and a new run can be shorter than a step (a 7-8 minute furnace run is about half a step). Cooling is the mirror. Before Issue #1593 a run below its minimum run was always a full step: a run 6.9 minutes into a 7.3-minute minimum was credited 15 more minutes of heat (1.2 F past the stop point on the issue's case), and no emulated run was shorter than 15 minutes. Backtest on one home (7 weeks to 2026-11-18, `_ca`): MAE 0.807/0.978/1.041/1.104 -> 0.745/0.895/0.973/1.019 F at 1/4/12/24 h, bias +0.25 -> +0.17 F at 1 h; the DP-8 gate rows are unchanged (1/6 pass).
4. `rollout(..., init_run=(+1 | -1, minutes_already_run))` and `predict(..., hvac_action_now="heating"|"cooling", run_elapsed_min=...)` honour a run already in progress at the anchor (its minimum run counts from `run_elapsed_min`, unknown -> 0). The backtest passes the run state from the recorded samples; the live shadow measures it from the newest chart rows (`v4_shadow.run_state_from_rows`).
5. No setpoint = HVAC off.

Whether the emulator is faithful is checked by duty: on the training anchors the emulated heat duty is within 20 % of the recorded duty (`TestCalibration`), where it was 0.34-0.51x before.

## Forecast Correction

- `hourly_bias_f[h]` = mean(actual outdoor - forecast) over samples in local hour `h`, shrunk by `n / (n + 4)`; the value for hour `h` is centred at `h + 0.5` and linearly interpolated around the clock. Needs at least 48 pairs overall, otherwise all zeros.
- `nowcast_tau_h`: the candidate in {1, 2, 3, 4, 6, 8, 12} h that best predicts the bias-corrected error's persistence at 1-12 h leads (default 3 h).
- `predict()` corrected outdoor: `raw + bias(hour) + miss_now * exp(-lead_h / tau)` where `miss_now = outdoor_now - (forecast_now + bias(now))`. The nowcast term needs the optional `outdoor_now_f` and `forecast_now_f` arguments.
- Forecast source when learning: with `archive_snapshots`, the value of the snapshot issued about 6 h earlier for that hour; otherwise the chart_log `pred_outdoor` of the row.

## Fit

Bounded Levenberg-Marquardt on multi-step rollout residuals:

1. Parameters are scaled to [0, 1] by their bounds and clipped to them after every step.
2. **Anchors:** every sample with a primary reading from which at least 4 contiguous steps with outdoor temperature exist; capped at `max_anchors = 160` by an even stride (deterministic).
3. **Rollout:** from the anchor reading, mass-filter state and recorded `heat_duty` / `cool_duty` (replay) with the observed outdoor, window and fan inputs, up to `horizon_h` (12 h = 48 steps) or the first break.
4. **Residuals:** model - actual for the primary and every extra sensor at lead steps 1-4 and then every 2nd step; weight `1.0 -> 0.5` linearly with lead.
5. **Jacobian:** numeric forward difference (step 0.001 in scaled units); node parameters re-roll only their own node from the cached house trajectory.
6. **Update:** `(J^T J + lambda * diag(J^T J)) dz = -J^T r`, `lambda` /3 on success, x4 on failure (8 tries); stops when the relative cost drop is under 1e-4 twice, the step is under 1e-5, no step helps, or `max_iterations` (default 60).
7. Deterministic: no randomness, no wall clock. `warm_start` seeds the parameters from the previous night's model.
8. `fit()` never raises on thin or degenerate data; it returns a model with `confidence == "none"` and `fit["reason"]`.
9. **Restarts (R1b).** `max_iterations` defaults to 100 (was 60: 7 of 10 backtest fits hit the cap and two landed in poor minima). A fit that does not converge is run a second time from a different start - a "light house" variant (small `a_o`/`c_hm`/`c_mh`, higher `q_h`) after a cold start, the cold defaults after a warm start - and the lower-cost optimum is kept. Issue #1726: a warm-started fit that converged AND cut its own starting cost by less than `WARM_RESTART_MIN_GAIN` (2 %) was already at an optimum and skips the cold restart (R1b's evidence for it was cold fits); a warm start that moved further (a regime change, a poor stored model) still restarts. Measured on 2 real fixture chains and 23 nightly synthetic regime-change chains: 25-34 % (real) / about 45 % (nightly, 34-52 % per chain) less fit CPU, pooled MAE change at the 1/4/12 h leads within +0.004 F (per chain within +/-0.02 F), worst training-cost gap 1.3 %. `fit["converged"]`, `fit["restarts"]` and (when the second start won) `fit["restart_won"]` report it. A nightly refit therefore costs one fit when the previous model is still near the optimum and up to twice a cold fit when it is not.
10. After the optimum: thermostat calibration (above), then the expected-openness prior is stored (below).
11. `c_mh >= 0.02`. With the bound at 0 the fit drove the hidden mass to a near-constant "ambient level" (0.006 on a simulated zone) that carried the heating-season level into the summer; the bound improved Zone 1 heating 12 h from -0.68 to -0.32 F bias and its MAE from 1.51 to 1.23 (backtest, unchanged elsewhere). `from_dict` clamps an older model's smaller `c_mh` instead of rejecting it.

## Training Window

The fit trains on a bounded window: the last 30 days before the fit (`const.V4_FIT_TRAIN_DAYS`; `v4_shadow.run_fit(train_days=)` keeps the chart rows - and the forecast snapshots - inside it; the backtest's `--train-days` default is the same 30). One rule, live and backtest. Months-old rows are a different season, a different sensor era and sometimes a different thermostat behaviour: with all history the Zone 1 whole-house-fan rate `a_f` came out 0.014/h (unresolved) and R4's night replay found fan nights at MAE 1.79 F / bias +1.18 on all-history fits versus 1.30 / +0.51 on the last 30 days. Chosen by walk-forward on all seven zones (22 scored `_ca` gate rows, honest v3, setpoint hygiene), not on one zone:

| train window | gate rows passing | mean v4 MAE | mean abs bias | worst abs bias | mean v4/flat MAE |
|---|---|---|---|---|---|
| 30 d | 15/22 | 0.99 | 0.29 | 0.59 | 0.54 |
| 45 d | 12/22 | 0.98 | 0.33 | 0.81 | 0.52 |
| 60 d | 12/22 | 1.00 | 0.37 | 1.07 | 0.52 |
| 90 d | 12/22 | 1.00 | 0.39 | 1.24 | 0.52 |
| all history | 13/22 | 1.00 | 0.38 | 1.24 | 0.51 |

The gain comes from the zones whose early history differs from the test weeks (S1 12 h bias -1.07 -> -0.46, HEAT 4 h -0.59 -> -0.40, S3 12 h -0.65 -> -0.43); Zone 1 is unchanged within noise (its 4/12 h heating and 4 h summer rows pass at every window). The cost is the COOL zone (bias +0.28 -> +0.56 at 4 h; v3 wins that zone at every window) and a thinner window per fit: a 30-day window sees both modes less often, so a mode is often missing from the window in single-mode seasons. Since Issue #1525 that no longer costs what the house learned about it: the mode is carried from the previous fit ([Season carry](#season-carry-issue-1525)), and the window still alone fits every rate it has data for. Exponential recency weights over all history were not implemented: a bounded window is the same rule in the fit and the backtest with no extra parameters, and the 45-90 d windows already show most of the benefit is simply dropping stale rows.

## Season carry (Issue #1525)

Occupant view: on a v4 zone, after a summer with no heating, autumn pre-heat and recovery timing ran on `q_h = q_c / ratio` (half the true rate on a home whose furnace is much stronger than its AC), the heating start/stop offsets were the defaults, and v4 read "low: heating or cooling not yet observed" all summer; spring had the mirror. The 30-day window (above) is kept; what the previous model learned is carried instead. Owner rule (D35, 2026-11-11): learned values and confidence give way only to new measured evidence, never to time alone.

The previous model is `fit(carry_from=)`, by default `warm_start` (the live nightly fit: the stored model); a previous fit of confidence `none` is replaced by the last usable model it kept (`carry_source`, below). It must have learned the SAME HVAC (Issue #1525 round 3): `v4_shadow.run_fit` records the configured thermostat in `fit["climate_entity"]` and, when the stored model (or the usable model it keeps as `carry_source`) learned a different one (that field, else the one `climate.*` id among its `sensors`), uses it neither as the warm start nor as the carry source: another HVAC's gains, offsets and grades are not evidence about this one, so the fit starts like a home that never saw a mode (ratio and defaults). A model with neither (stored before the field existed) counts as the same HVAC, so nothing jumps at the upgrade; an unusable refit likewise never keeps another thermostat's model (`keep_previous_model(climate_entity=)`). It need NOT share the primary node (verification finding 2): a switch between the stitched and the per-room control model (#1432) changes which reading is the primary, not the furnace, the AC, the thermostat or the house, so the mode gains, offsets and grades and the house's window / fan rates carry across it. They are only approximately the HVAC's: in the stitched model the `_ca` primary is the bedroom reading at night, so its gain is a blend of the thermostat's room and the bedroom, and a bedroom that responds very differently from the thermostat's room carries a blended value across a switch (the new model's own window then displaces it as usual) (Zone 1, 2026-11-04 B -> A: cooling rate 1.91 -> 1.86 F/h, where it used to snap 2.55 -> 0.43). Node-specific are the per-node rates (`b_h`, `b_o`, `b_w`, `s_b`, `q_b`), carried only for the same sensor id, and the hidden-mass state, which the coordinator re-seeds from the new primary's reading. The warm start (LM seeding) still needs the same primary.

Per mode (`_start_carries`), with "graded" = the window has the mode's thermostat (`GATE_MIN_ACCEPTED_STARTS` accepted starts) AND `GATE_MIN_ANCHORS` anchors where the mode ran in their first 4 h:

| previous model | this window | result |
|---|---|---|
| never graded the mode, no carry | any | no carry: the window's fit; an unseen mode keeps the production ratio (unchanged, also for a mode the home used too little to grade: Zone 1's spring heating had no usable start and `q_h` at its 0.5 bound) |
| graded it, or was carrying it | unseen (the season has left the window) | a fresh record at exactly what the previous model used: gain pinned in the fit (both LM starts), offsets / minimum run / run length, grade; share `keep` = 1.0 |
| was carrying it | seen but not graded (a thin night: too few starts / anchors) | the record goes on UNCHANGED (carried value, `keep`, `counted_through`); the fit holds the gain and offsets the previous model used. A thin night counts no run and leaves the record as it was (the gain the fit holds is exactly the previous night's; the other parameters still refit, and since the warm start moved they can shift slightly, so the next graded night's window gain is near, not bit-identical to, what it would have been without the thin night) (verification finding 1: it used to rebase to `keep` 1.0, and on Zone 1 the cooling rate then locked at 2.5 F/h for 30 nights against the window's 2.05) |
| graded it, no carry | seen but not graded (a season's first or last runs) | a fresh record at what the previous model used, `keep` 1.0 |
| was carrying it | graded | `keep` = previous `keep` x 0.5^(new runs / 20), or / 5 when the window's own gain differs from the carried one by more than 25 %; gain = `keep` x carried + (1 - `keep`) x window fit; offsets the same blend; released (window alone) once `keep` < 0.05 AND dropping the carried share moves the gain by at most `CARRY_RELEASE_STEP` (0.02 F/h); the offsets' last step is then at most 0.05 x 2.5 F = 0.125 F, a quarter of the calibration grid's 0.5 F step |
| graded it, no carry | graded | no carry: the window's fit (steady state, unchanged) |

New runs are the runs of the mode that started after the record's `counted_through` (the epoch of the newest run already counted; a fresh record starts at the previous model's `fitted_at`), counted only on a graded night, so runs during thin nights are counted on the next graded one, a run is counted once whatever the fit cadence, and nothing reads a clock. Zone 1 nightly chain (2026-10-11 .. 11-10): the cooling gain now follows the window (median 2.45 against the window-only 2.36; it was locked at 2.93) and, once the window's cooling turned thin in November, holds the last graded value 2.19 (the window-only fit fell to its 0.5 bound). The constants are D35's (`CARRY_HALF_RUNS` 20 = `THERMAL_EVIDENCE_HALF_N`, `CARRY_HALF_RUNS_CONTRADICT` 5, `CARRY_CONTRADICT_REL` 0.25, `CARRY_MIN_KEEP` 0.05).

Confidence: a carried mode counts as observed, and its thermostat as known when the carried one was (the window graded its starts), so the whole-model grade can be `ok` through a single-mode season. Per-mode grade (`fit["modes"]`): while the window cannot grade a carried mode (unseen, or held back by too few starts, anchors or days: the same `_THIN_GRADE_WORDS` test as "graded") it shows the carried grade with reason `CARRY_REASON` ("carried from last season", defined once in `predictor_v4`) and `carried_grade: true`, which the Debug wording and `nd_debug.js` read; a skill failure on the mode's own anchors is new evidence and speaks. Every carried mode's record has `carried: true` and `keep`.

Window / fan / node rates (`a_w`, `a_f`, per-node `b_w`, `q_b`): when the window has no data for one the previous model had learned (not in its `fit["frozen"]`), it is pinned at that value through both LM starts (the cold restart used to put the cold default back) and listed in `fit["carried_params"]`. They are never blended: when the window has data for one, the window alone fits it (#1230 R1b: older rows are not evidence for the fan rate). `control_rates` therefore exports a carried window / fan rate (`k_vent_window` / `k_vent_fan`) through a winter with the windows shut.

Not carried: the openness prior and the forecast correction (they describe what the occupant and the forecast do now, deliberately recent), `reading_step_f`, the envelope, mass and sun terms (fitted every night from data every window has), display-only nodes (chart lines). A switch between the stitched and the per-room control model carries the mode and house values (above).

Persistence: `fit["carried"]` (`{mode: {q, on_f, off_f, min_run_min, burst_min, trusted, grade, keep, since, calibrated, counted_through, new_runs, contradicted}}`) and `fit["carried_params"]` are part of the stored model, so the carry and its share survive a restart. A fit of confidence `none` (too few samples or anchors, a failed fit, no skill) stores the last usable model as `fit["carry_source"]` (its own `carry_source` and display nodes dropped), so one bad night does not cost the next fit what was learned (the live coordinator also keeps the usable model in use and never stores such a fit over it, Issue #1529; `carry_source` matters for the backtest chain and a home that never had a usable model). A model written before Issue #1525 has no carry fields and is read as "no carry"; its graded modes are carried from the first fit after the upgrade, so nothing the decisions use changes then.

Evidence (`tests/test_v4_season_carry_1525.py`, synthetic house q_h 14 / q_c 8 against the ratio's 8.8 / 8): through 30 days without the mode the pre-fix fit's heating gain was 7.30 (cooling 15.59), heating rate 5.47 F/h (cooling 11.67), offsets the defaults and confidence `low`; now 14.12 (8.08), 10.59 F/h (6.05), the learned offsets, `ok`. Season-change simulation (heat 60 d, 120 d cooling only, a gradual return; nightly fits, 30-day window, emulated thermostat): 4 h MAE on anchors whose next 4 h heated, first week back 0.90 -> 0.33 F; cooling mirror, first week the AC ran 0.99 -> 0.28 F. Zone 1's chart log (Apr-Nov 2026, weekly walk-forward): the scored weeks differ by at most 0.052 F (worst: the week of 09-28 at 1 h, 0.696 -> 0.748; best: 11-02 at 12 h, 0.820 -> 0.785; its spring heating was never graded, so nothing heating-side is carried); its cooling stays learned and graded `ok` into November instead of falling to `low` with `q_c` at its 0.5 bound.

## Expected-Openness Prior

Occupant view: on a house that cools itself with open windows and the whole-house fan at night, the plan hands the predictor "windows closed, fan off" after the first hours, so the line said the room would stay ~0.5 F warmer at 12 h than it does (Zone 1 summer, +0.84 F).

`learn_openness(samples, tz)` stores, per local hour, the share of the last 28 days of training samples with `windows_open` and with the whole-house fan running (`V4Sample.whf_running` = `fan_running` AND the chart row's `nat_vent_active`; the furnace blower also sets `fan_running` and must not count). Under 7 days of samples it stores zeros. It is part of the model (`V4Model.openness`, serialised, refreshed by every fit). `predict(openness_prior=True)` applies it as FRACTIONAL `win` / `fan` wherever the plan says closed / off (an explicitly planned open window stays 1.0); the leak terms `a_w`, `a_f` already take floats. The prior lives in `predictor_v4`, not in the callers, so the backtest and the live shadow cannot diverge; the backtest's "v4 with actual inputs" diagnostic passes `openness_prior=False`. Because the share is taken over the last 28 days the prior vanishes by itself when the windows stop being opened (a heating season).

## Node Selection (shared by the live shadow and the backtest)

`resolve_nodes(entries, primary, sensors, aliases, in_sleep, tz)` is the one rule that picks the primary node and the extra nodes for a fit; `v4_shadow.run_fit` and `tools/predict_backtest.week_nodes` both call it. Rows older than the entity primary have no `indoor_sensors`, so `samples_from_chart_log(..., primary=, primary_aliases=, in_sleep=)` fills the primary node on every row from, in order: the entity's own reading, a climate-attribute alias (the thermostat attribute before the finer companion sensor became the primary - the same node), `indoor_primary`, then `indoor` unless the row is inside the sleep window while a sleep sensor is configured (`indoor` was then the bedroom). The entity primary is kept when it reads on at least 80 % of the rows (after this mapping), else the model is the `_ca` reading alone; extra entities need 50 % coverage. Before R1b the live fit on a log that predates `indoor_sensors` returned `none` with 0 anchors and ignored 212 days of history while the backtest silently fell back to `_ca`.

The confidence gates count samples that carry a primary reading (`fit["primary_samples"]`, `sample_days`), not every grid point.

Since Issue #1432 the live fit and the backtest no longer call `resolve_nodes` directly for the CONTROL model: they call `choose_control_model` (below), which uses `resolve_nodes` for the old whole-window coverage and the extra nodes. `resolve_nodes` itself is unchanged (the night-strategy replay still uses it through `v4_shadow.build_samples`).

### Control model choice (Issue #1432)

Occupant view: pre-heat and pre-cool timing, the ODE ceiling guard, the nat-vent close time and the setback depth read v4's forecast of the reading CA uses - the thermostat's room by day, the bedroom inside the sleep window (that reading itself does not change). v4 forecasts it two ways: **A**, one model of the stitched `_ca` series; **B**, a node per room composed by `ca_line`. The whole-window 80 % rule above kept B away for about three weeks after per-sensor logging began (live Zone 1 would have flipped around Nov 18 for the thermostat and Nov 21 for the bedroom), and in between `ca_line` would have forecast sleep hours from the hallway node.

- **Candidates.** `resolve_control_nodes(entries, primary=, sensors=, sleep_sensor=, aliases=, in_sleep=, tz=)` returns a `ControlNodePlan`: A = `("_ca", ["_ca", *extras])` always (the extras are `resolve_nodes`' 50 %-coverage entities); B = `(primary, [primary, sleep_sensor, *extras])` or `None`. B is a candidate when the primary entity qualifies AND, when a separate `sleep_sensor` is configured (not the primary), the sleep sensor qualifies too. With no sleep sensor (the sleep window reads the same sensor) only the primary must qualify.
- **Qualifying.** Either the old whole-window rule (primary 80 % of the rows through `_row_primary_value`, so `indoor_primary`, the climate-attribute alias and `indoor` outside the sleep window count; the sleep sensor 50 %), or the #1422 own-history rule: `sensor_history` from the sensor's first row to the last row given is at least `NODE_MIN_HISTORY_DAYS` (3 days) with a reading on at least `NODE_MIN_COVERAGE` (50 %) of those rows. For the primary, a row starts and counts its history through its own `indoor_sensors` entry, an alias or `indoor_primary`; plain `indoor` never starts it (it would turn the 80 % whole-window rule into a 50 % one).
- **Backtest gate.** `choose_control_model` fits A always and B when it is a candidate (about twice a fit's cost while B is a candidate: 1.4-1.7 s instead of 0.7-1 s for the 30-day live-like test house on the development machine; a Pi is 4-6x slower). `score_ca_lines` replays both on the fit's own training rows exactly like `fit["mae_by_lead"]` (recorded outdoor, windows, fan and heating/cooling duty from each anchor's reading and hidden-mass state) but scores each model's `_ca` - composed the way `predict` composes it - against the recorded CA reading (`readings["_ca"]`) on the SHARED anchors both models can start from (each needs its primary reading, a composing model its sleep reading; at most `CA_GATE_MAX_ANCHORS` = 480 by an even stride). `ca_gate` passes when at least `GATE_MIN_ANCHORS` shared anchors were scored, both have a `CA_GATE_LEAD` (4 h, the confidence gate's skill lead) score, and at every `CA_GATE_LEADS` lead (1, 4, 12 h) B's MAE is at most A's + `CA_GATE_TOLERANCE_F` (0.05 F: replay noise, not skill). B is chosen only then; also when A has no usable fit at all (`stitched_not_usable`). B with `confidence == "none"` keeps A (`per_room_not_usable`).
- **Record.** The chosen model's `fit["node_choice"]`: `model` (`MODEL_STITCHED` = `"stitched"` / `MODEL_PER_ROOM` = `"per_room"`), `reason` (`per_room_no_worse`, `per_room_scored_worse`, `too_few_shared_anchors`, `per_room_not_usable`, `stitched_not_usable`, `sleep_not_ready`, `primary_not_ready`, `no_primary_entity`), `primary`/`sleep`, `primary_days`/`primary_coverage`/`primary_ok`, `sleep_days`/`sleep_coverage`/`sleep_ok`, `min_days`, `min_coverage`, `tolerance_f`, `lead` and, when B was fitted, `scores` = `{n_anchors, mae: {stitched: {1h,4h,12h}, per_room: {...}}, n: {...}}` (degrees F). A model written before #1432 has no record and reads as stitched (`_ca` primary) or per room (an entity primary) (`v4_shadow.node_choice`).
- **In words.** `v4_shadow.describe_node_choice(choice, fmt_delta=, names=, changed=)` gives the headline and reason used by the INFO line, the Activity row and the Debug tab, e.g. "v4 now forecasts each room separately (thermostat by day, bedroom at night): both rooms have 3+ days of readings (Hallway 6.0 days, Bedroom 6.0 days) and the per-room forecast scored 0.45°F vs 0.60°F at 4 h (1 h 0.49°F vs 0.60°F, 12 h 0.50°F vs 0.60°F) on this home's history". Temperature differences go through `format_temp_delta` in the user's unit. See [v4 Shadow: Scheduling](v4-shadow-spec.md#scheduling) for when they are logged.
- **Tested** by `tests/test_v4_control_node_1432.py` (the rule, the gate, the guard, the logging, the coordinator's one-row-per-change, the backtest mirror).

### Display-only nodes (Issue #1422)

Occupant view: per-sensor logging (`indoor_sensors`) began on a known day, so judging a sensor's coverage over the whole 30-day window kept the thermostat and the bedroom sensor at "v4 is still learning" on the Status chart for about two weeks although each already had days of readings (live Zone 1, 0.9.5: `sensors = ["_ca"]`). #1422 did NOT change the control rule - v4 is the primary engine, so a new control node moves pre-heat, ceiling-guard and setback timing; that is Issue #1432's [control model choice](#control-model-choice-issue-1432), which takes the thermostat and the bedroom as CONTROL nodes once both qualify and the gate passes (a display node then becomes a control node at that fit). Display nodes are the sensors the control choice leaves out:

- **Rule.** `resolve_display_nodes(entries, nodes=, primary=, sensors=, tz)` takes the candidates the control rule left out (`sensors`, plus the entity `primary` when the model fell back to `_ca`) and keeps each one whose own history - from its first `indoor_sensors` row to the last row given - is at least `NODE_MIN_HISTORY_DAYS` (3 days) with a reading on at least `NODE_MIN_COVERAGE` (50 %) of those rows. A sensor that passes the control rule stays a control node exactly as before; a sensor whose own history reaches 50 % of the window graduates to a control node at that nightly fit, as it always did.
- **Fit.** `fit(..., display_sensors=)` runs the control fit unchanged, then `fit_display_nodes` fits each display node alone: a node-only Levenberg-Marquardt (`DISPLAY_MAX_ITERATIONS` = 30, 5 parameters) on the samples from that sensor's first reading on, with the house parameters HELD (the primary trajectory is rolled once per node, so the cost is a fraction of a fit: about 0.2 s per node on the development machine, about 1 s on a Pi). `b_w` / `q_b` freeze as for control nodes. A node is kept only with `GATE_MIN_ANCHORS` anchors and a 4 h MAE at least `GATE_MIN_SKILL` below "its reading won't change" on its training anchors; `fit["display"] = {tried, kept, per_sensor, rejected}` records the outcome. Warm-started from the previous model's `display_nodes`.
- **Display-only contract.** Display nodes live in `V4Model.display_nodes`, never in `sensors` / `nodes`. `predict(display_nodes=True)` adds their lines; it is passed only by the post-chart shadow cycle (`run_cycle(display=True)`) and the chart's no-plan baseline (`chart_extras`). The pre-decision control cycle never passes it, `control_rates` reads the house only, `ca_line` composes `_ca` from a CONTROL sleep node only (`predict` checks `ca_sleep_node in model.nodes`), and the night strategy iterates `model.sensors`. Since a node never feeds back into `H`, every primary, control-node and `_ca` value is identical with or without display nodes; `tests/test_v4_display_nodes_1422.py` pins the model, `control_rates`, `V4Engine.control_model` and the control path byte-identical, and the decision goldens are unchanged.
- **Off-cycle refit.** See [v4 Shadow: Scheduling](v4-shadow-spec.md#scheduling): a sensor that newly qualifies between nightly fits is folded in at the 6-hourly check by `v4_shadow.run_display_fit`, which copies every control key of the stored model through unchanged.
- **Backtest.** `tools/predict_backtest.py` applies the same rule per test week (`info["display_nodes"]`), predicts the display lines and scores them as their own sensors; `_ca` and the primary never read them.

## The `_ca` Line

`_ca` is the reading Climate Advisor itself uses: the comfort-facing `indoor`, which is the sleep sensor's reading inside the sleep window. `ca_line(preds, primary, sleep_node, sleep_time, wake_time, tz)` composes it from the node predictions (the sleep node's inside the window when that node is modelled, else the primary's); `in_sleep_window` mirrors `automation._in_sleep_window` (pinned by a test). `predict(..., ca_sleep_node=...)` returns it under `"_ca"`; the archive derives it on read; the backtest scores `_ca` this way (it infers the sleep sensor and window from the log, since it has no HA config).

**Never the wrong room (Issue #1432).** When the primary is a room node (not `_ca`) and a separate sleep node is given, `ca_line` LEAVES OUT a sleep-window step the sleep node does not answer (not modelled, or no reading this cycle) instead of filling it from the primary - for any caller. `predict` therefore always composes `_ca` for a room-node primary with `ca_sleep_node` and the window given (a display-only bedroom still never feeds it), so `V4Engine._paths` (which copies the primary into `_ca` only when `_ca` is absent) can no longer put the hallway's forecast into the control path's sleep hours; the coordinator passes the configured sleep sensor for any room-node model (`_v4_sleep_node`). With the stitched `_ca` as the primary its own value is the CA reading at night too, so it stands in as before. The same rule holds in `v4_shadow.chart_extras` (the no-plan chart line), `V4Archive._ca_value` (a sleep slot falls back to a stored `_ca` slot, never the primary line) and the backtest's `_v4_value` (Issue #1446). The night-strategy replay still picks its nodes with `resolve_nodes` (Issue #1447, open).


`fit` dict: `n_anchors`, `span_days` (first to last sample), `sample_days` (samples x 15 min), `mae_by_lead` / `flat_mae_by_lead` (`"1h"`, `"4h"`, `"12h"`; replay MAE on the training anchors and the "no change" MAE on the same), `per_sensor` (4 h MAE each), `skill_vs_flat`, `iterations`, `cost`, `heat_seen`, `cool_seen`, `frozen`, `horizon_h`, `reason`.

## Confidence Gates

| Confidence | Condition | `predict()` |
|---|---|---|
| `none` | fewer than 3 days of samples that carry a primary reading (`sample_days < 3`; `fit()` returns this model before the search runs, see below), or fewer than 12 anchors, or a non-finite fit, or training MAE at 4 h not at least 10 % below "no change" | returns `None` |
| `low` | otherwise, but fewer than 10 days of samples, or heating or cooling not yet observed (at least 2 h of duty each, or carried: Issue #1525), or a used mode with fewer than 5 accepted thermostat starts (a carried mode's carried thermostat counts) | predicts |
| `ok` | at least 10 days, both modes observed (only the modes the equipment can provide, Issue #1775), skill gate passed | predicts |

`predict()` also returns `None` when the primary reading is missing or `inputs` is empty.

**Early return under 3 days (Issue #1722).** The "under 3 days" gate depends on `sample_days` alone, and `sample_days` is known before the search. `fit()` therefore returns the `none` model right after the anchor count and `sample_days` checks (`_under_min_days_model`), without the Levenberg-Marquardt search, the thermostat calibration or the MAE pass (over 98 % of the cost of a fit). The model is the default one with `fit["reason"] = "under 3 days of samples"` (`REASON_UNDER_MIN_DAYS`), the same Debug fields the full path fills (`n_anchors`, `heat_seen`, `cool_seen`, `modes`, `frozen`, `thermostat_defaults_used`), the thermostat default substitution for a mode without enough accepted starts, and the carry source kept (`_keep_carry_source`). Only the closed-loop thermostat calibration is skipped. The result is the same confidence as before, only reached without the search.

### Served modes (Issue #1775, reverses #1469 for equipment only)

Owner decision (2026-12-02): "ok needs both heating and cooling" (#1469) kept a heat-only (or cool-only) thermostat at `low` forever, which switched off leak-aware pre-heat, the TOU setback depth, the timeline's predicted runs and the night strategy for that home. `fit(served_modes=...)` takes the modes the zone's **equipment** can provide (`zone_capability`: a family whose reason is `equipment`, i.e. the thermostat does not advertise the mode; the coordinator passes it through the fit job payload key `served_modes`, `run_fit` and `choose_control_model`). The gates (`present` and `known` above) then only require the served modes; the unserved mode's per-mode grade is `unserved` ("not available on this thermostat"). The season setting (Heat only / Cool only) and the outdoor lockouts are **not** equipment: they keep both modes required, exactly as #1469 decided. Absent (old payloads, tests, unknown equipment) = both modes, today's behaviour. The list is stored in `fit["served_modes"]` (additive; older releases ignore it) and read by the Debug words. It takes effect at the next nightly fit; a stored model without the key reads as before.

### Per-mode grades (Issue #1469)

Occupant view: v4 read "low confidence" all winter while it predicted heating well (Zone 1, 2026-11-08: heating 45 usable starts, cooling 0 of 5), and nothing said heating itself was fine. `fit["modes"]` adds one grade per mode, **for display only**: the whole-model `confidence` above is unchanged, and `control_rates` (everything a decision reads) is identical with or without it (owner decision, 2026-11-08: the "learning not finished" defaults already handle a `low` grade gracefully).

| `fit["modes"][mode]["grade"]` | Condition (checked in this order) |
|---|---|
| `none` | the whole-model `confidence` is `none` |
| `unseen` | the mode was not observed in the window (`heat_seen` / `cool_seen` false) and is not carried |
| carried grade (`ok` / `low`), reason "carried from last season" | Issue #1525: a carried mode the window cannot grade (unseen, too few starts or anchors of it): the grade the previous model had for it |
| `low` | under `GATE_MIN_DAYS_OK` (10) days; or fewer than `GATE_MIN_ACCEPTED_STARTS` (5) accepted starts of that mode; or fewer than `GATE_MIN_ANCHORS` anchors where that mode ran; or, on those anchors, 4 h MAE not at least `GATE_MIN_SKILL` (10 %) below "no change" |
| `ok` | otherwise |

An anchor counts for a mode when that mode had any duty in its first 16 steps (`_Problem.mode_errors`); each record also carries `n`, `mae`, `flat` and `reason`. Shown by the Debug tab ("Primary engine: v4: usable · heating ok · cooling low", "By mode") through `v4_shadow.model_summary` / `describe_grade`. Proof it never reaches a decision: `tests/test_v4_mode_grades_1469.py::TestNoBehaviourChange`.

## Pre-conditions

1. `samples` are ordered by time on the 15-minute grid; consecutive timestamps exactly 900 s apart are one continuous run (epoch comparison, DST-safe). A larger step is a break.
2. `samples_from_chart_log` rows are raw chart_log entries (`ts`, `hvac`, `fan`/`fan_running`, `indoor`, `outdoor`, `windows_open`, `pred_outdoor`, `setpoint`, optional `indoor_sensors`).
3. `predict()` inputs are consecutive 15-minute grid points after `now` (`grid_steps()` builds them DST-safely); `outdoor_f` is the RAW forecast.

## Post-conditions

1. `fit()` returns a `V4Model` whose parameters lie within the bounds above; `primary` is `sensors[0]`.
2. `to_dict()` output is JSON-serialisable (no NaN); `from_dict(to_dict(m))` reproduces `to_dict(m)` exactly.
3. `predict()` returns, for each sensor with a reading, one `(ts, temp_f)` per input in the same order.

## Invariants

1. Pure and headless: no I/O, no clock, no logging side effects; same inputs give the same model and the same prediction.
2. Nothing in R1 reads v4 for a decision; a v4 failure must never affect a cycle (callers catch).
3. A sensor node never changes the primary node's trajectory.
3b. While a separate sleep sensor exists, no `_ca` value inside the sleep window is ever the primary room node's prediction (Issue #1432, `ca_line`).
3a. A display-only node (Issue #1422) never changes the model's control fields (house, `sensors`, `nodes`, thermostat, confidence, `fitted_at`) or any control-facing output (`control_rates`, the control path, `_ca`).
4. A mode that was never observed never produces an unbounded gain: its parameter is frozen and tied to the other by the production cool/heat ratio. A mode that was learned is never re-derived by that ratio: it is carried until its own new runs displace it (Issue #1525).
5. Time is compared by epoch (`timestamp()`), never by subtracting aware datetimes that share a `tzinfo` (wall-clock arithmetic breaks on DST days).
6. No learned value or grade changes because time passed (Issue #1525, D35): a carry's share moves only with new runs of its mode, and a night with no usable fit keeps the last usable model for the next fit.

## Error Conditions

| Failure | Handling | Caller receives |
|---|---|---|
| Too little data / under 3 days (early return, Issue #1722) / no skill | `confidence = "none"`, `fit["reason"]` set; the last usable model kept in `fit["carry_source"]` (Issue #1525) | model, `predict()` -> `None` |
| Numeric failure in the fit | caught, reason `fit failed: <type>` | model with `confidence = "none"` and default parameters |
| Unknown schema or malformed dict | `from_dict` -> `None` | `None` (callers refit) |
| Missing primary reading | `predict` -> `None` | `None` |
| Gap in chart_log over 2 h | samples inside the gap are not emitted (timestamps jump); rollouts stop at the jump | shorter anchors |

## Schema (`schema_version = 1`)

```
{"schema_version": 1, "fitted_at": iso, "primary": entity_id, "sensors": [primary, ...],
 "house": {a_o, a_w, a_f, c_hm, c_mh, s, phase, q_h, q_c},
 "nodes": {entity_id: {b_h, b_o, b_w, s_b, q_b}},                 # every non-primary sensor
 "display_nodes": {entity_id: {b_h, b_o, b_w, s_b, q_b}},         # Issue #1422: chart-only nodes, never control
 "thermostat": {on_below_f, on_above_f, burst_minutes, reading_step_f, burst_cool_minutes | null,
                "off_above_f", "off_below_f", "min_run_heat_min" | null, "min_run_cool_min" | null, "calibrated"},   # R1b
 "openness": {"window_by_hour": [24 floats 0..1], "fan_by_hour": [24 floats 0..1], "days": float} | null,        # R1b
 "forecast": {"hourly_bias_f": [24 floats], "nowcast_tau_h": float},
 "fit": {...see Fit...}, "confidence": "none" | "low" | "ok"}
```

`from_dict` returns `None` on a wrong/missing `schema_version`, a non-mapping, non-string or duplicated sensor ids, `sensors[0] != primary`, any missing/non-finite/out-of-bounds parameter, a missing node, a non-positive burst, a bias list that is not 24 finite floats, `nowcast_tau_h <= 0`, an unknown confidence, or a non-string `fitted_at`. R1b added fields without bumping `V4_SCHEMA_VERSION`: `from_dict` reads a model written before R1b (no stop offsets, minimum runs, `calibrated` or `openness`; they default to 0.0 / `None` / false / no prior, and a `c_mh` below the new 0.02 bound is clamped) and a malformed `openness` is rejected. A model without the new fields emulates with its stored start offsets and no stop offset until the next nightly fit replaces it. `display_nodes` (Issue #1422) is optional the same way: absent -> none; a malformed map or node is dropped on its own and never rejects the model (display lines cannot cost the control model a refit); a display id that is also a model sensor or `_ca` is dropped. A future incompatible change bumps `V4_SCHEMA_VERSION`; older files are then refitted, not migrated.

## Learning exclusion (Issue #1545)

A chart row marked `learn_excl` (a list of reasons: `paused`, `learning_off`, `recal`) was written while thermal learning was excluded. A row carrying `paused`, `learning_off` or a reason a newer version wrote is a hard break in `samples_from_chart_log`: no sample is emitted for the marked row or the grid step after it, and the held readings (outdoor, indoor, sensors) are forgotten, so nothing from before the mark is carried across it (before, a masked row nulled only its own value and the last good reading was held for up to 2 h). A row marked only `recal` (the #1676 thermostat recalibration) is not a hard break: the good non-thermostat sensors stay in the fit, the thermostat's own nodes (`recal_false`, and `indoor` when it was the comfort reading) are withheld on that row AND dropped from the held state, so the pre-recal thermostat value is not carried across the masked span either. Legacy rows with only `recal_false` (written before 1.1.0) keep the earlier per-sensor handling, including the held value (owner decision: no behaviour change); that older recalibration history ages out of the training window on its own. While the zone's Thermal learning switch is off, or `learning_enabled` is off, no v4 fit runs (nightly, first, retry, display), nor the emitter fit or the night replay; the stored model keeps predicting.

## Deviations From The Contract (additive)

- `V4Sample.heat_duty` / `cool_duty` (default `None`): fraction of the 15 minutes ending at `ts` spent heating / cooling, integrated from the chart_log row timeline. Exact burst accounting; without them the instant `hvac_action` is used.
- `V4Thermostat.burst_cool_minutes` (default `None`); R1b: `off_above_f`, `off_below_f`, `min_run_heat_min`, `min_run_cool_min`, `calibrated`. `V4Model.openness`, `V4Sample.whf_running`.
- `predict(..., outdoor_now_f=None, forecast_now_f=None)`: needed for the nowcast term. R1b: `hvac_action_now=None`, `run_elapsed_min=None`, `openness_prior=True`, `ca_sleep_node/ca_sleep_time/ca_wake_time=None`.
- `rollout(..., init_run=None)`; `samples_from_chart_log(..., primary=None, primary_aliases=(), in_sleep=None)`; `fit(..., max_iterations=100)`.
- Issue #1525: `fit(..., carry_from=None)`, `choose_control_model(..., carry_from=None)`; helpers `runs_after`, `displaced_keep`, `carry_source`; `fit["carried"]`, `fit["carried_params"]`, `fit["carry_source"]`, `fit["modes"][mode]["carried" / "keep"]`.
- `fit(..., max_anchors=160, warm_start=None)`; Issue #1422: `fit(..., display_sensors=())`, `predict(..., display_nodes=False)`, `V4Model.display_nodes`.
- `step_mass(model, *, mass_f, readings, sample=None)`: `sample` optional.
- `predict()` omits a sensor whose reading is missing instead of inventing a start value.
- Helpers: `summary_line(model)` (INFO line for the nightly fit), `grid_steps(start, n)`, `learn_thermostat_detail`, `learn_openness`, `resolve_nodes`, `run_state_at`, `ca_line`, `in_sleep_window`, `CA_NODE`; Issue #1422: `resolve_display_nodes`, `fit_display_nodes`, `with_display_nodes`, `NODE_MIN_HISTORY_DAYS`, `NODE_MIN_COVERAGE`, `DISPLAY_MAX_ITERATIONS`; Issue #1432: `sensor_history`, `resolve_control_nodes` / `ControlNodePlan`, `score_ca_lines`, `ca_gate`, `choose_control_model` / `ControlFit`, `MODEL_STITCHED`, `MODEL_PER_ROOM`, `CA_GATE_LEAD`, `CA_GATE_LEADS`, `CA_GATE_TOLERANCE_F`, `CA_GATE_MAX_ANCHORS`.

## Performance

Measured on the development machine (CPython 3.14, one core): 30 days of 15-min samples, two sensors, 160 anchors, 12 h horizon: 0.2-1.5 s typical (5-40 iterations), 3.3 s for 60 iterations (about 55 ms per iteration). A Raspberry Pi 4 is roughly 4-6x slower: about 5-8 s typical, 15-25 s worst case, inside the 60 s budget. `predict()` for 96 steps and 2 sensors costs about 1 ms. A nightly refit with `warm_start` converges in a few iterations. Since Issue #1722 the coordinator runs the fit in a worker process ([v4 Shadow Spec: Worker process](v4-shadow-spec.md#worker-process-issue-1722)), because a fit in an executor thread starved the event loop through the GIL (measured on x86: loop I/O round-trips fell from about 64k/s to about 72/s; a Pi 4 froze for up to 90 s); a 4-sensor fit measured 21-24 s on x86 (an estimated 120 s on a Pi; the reported Pi fit took 99 s), so the worker timeout is 900 s. A window under 3 days skips the search altogether (above).

R1b cost (7 zones, 60 days of 30-min rows, `_ca` primary, same machine): per fit the baseline took a mean 10.3 s (max 15.3 s) and R1b 8.9 s (max 14.7 s) with six backtests running in parallel on the box, i.e. no increase - the thermostat calibration adds about 0.3 s per mode (36 emulated candidates x up to 100 anchors) and the `c_mh` bound makes the fits converge in fewer iterations (COOL zone 24 -> 8). Uncontended, a 60-day fit is 0.6-0.8 s (Zone 1) to 3.6-6 s (the 38-51-iteration simulated zones). All seven fits converged (`fit["converged"]`) inside the new 100-iteration cap; a fit that does not converge runs a second start, and so does a warm-started one that moved 2 % or more of its starting cost (Issue #1726), so a nightly warm refit usually costs one fit and at most twice a cold fit.

## Code Reference

`custom_components/climate_advisor/predictor_v4.py`:

Line numbers as of 0.9.4:

- Constants and bounds: `V4_STEP_MINUTES` L36, `HOUSE_BOUNDS`/`NODE_BOUNDS` L65-L82, `HOUSE_START`/`NODE_START` L83-L94, confidence gates `GATE_*` L97-L101 (plus `GATE_MIN_ACCEPTED_STARTS` L48)
- Dataclasses: `V4Sample` L111, `V4Input` L136, `V4Thermostat` L148, `V4Openness` L167, `V4ForecastCorrection` L176, `V4Model` L182, `V4Roll` L197
- Integrator: `rollout()` L287, `_roll_house()` L322, `_roll_node()` L438
- Learning: `learn_thermostat()` L487, `learn_openness()` L720, `learn_forecast_correction()` L753, `_corrected_outdoor()` L806
- Fitter: `_Problem` L873, `fit()` L1079, `_fit_problem()` L1163 (gates at L1407-L1429)
- Live: `step_mass()` L1446, `predict()` L1464
- Serialisation: `to_dict()` L1571, `from_dict()` L1622, `summary_line()` L1722
- Chart-log adapter: `samples_from_chart_log()` L1798, `resolve_nodes()` L1959 and helpers `_mode_for()` L2010, `_duty()` L2020, `_archive_forecast()` L2079; `grid_steps()` L2117
- Decisions (R6b): `control_rates()` L2129
- Callers: `v4_shadow.run_fit` / `run_cycle` ([v4 Shadow Spec](v4-shadow-spec.md#code-reference)), `tools/predict_backtest.py`
- Tests: `tests/test_predictor_v4.py` (synthetic house with known parameters, gates, serialisation, DST, gaps, chart_log), `tests/test_predictor_v4_real.py` (Zone 1 replay, `tests/fixtures/v4_zone1_replay.json`), `tests/test_v4_shadow_real_engine.py` (the shadow wiring against the real engine)
