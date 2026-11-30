# Tracker positioning with a decision tree — summary

Source: [notebooks/02_tracker_decision_tree.ipynb](../notebooks/02_tracker_decision_tree.ipynb), built on the
processed data from notebook 01. Code: `src/agrivoltaics/models/tracker_sim.py` (simulator) and
`src/agrivoltaics/models/tracker_tree.py` (controller). The controller's rules are in
[tracker_tree_rules.txt](tracker_tree_rules.txt).

| Figure | Shows |
|---|---|
| [11_site_estimate](figures/11_site_estimate.png) | Latitude and longitude estimated from the open-field light |
| [12_simulator_validation](figures/12_simulator_validation.png) | Simulator vs logged angles, POA pyranometer, under-panel light, May 2026 trial |
| [13_strategies](figures/13_strategies.png) | Tracker angle by strategy over one day; energy vs crop light per strategy |
| [14_oracle_plan](figures/14_oracle_plan.png) | Hindsight-best strategy by month |
| [15_controller_comparison](figures/15_controller_comparison.png) | Controllers' gain over today's operation, by forecast quality |
| [16_tree_features](figures/16_tree_features.png) | Which inputs the trees use |
| [17_crop_weight_tradeoff](figures/17_crop_weight_tradeoff.png) | Energy vs crop light across trade-off weights |

## The question

Twice a day (00 and 12 UTC), choose how the ten single-axis trackers should be positioned for the
next 12 hours, balancing solar energy against the light the crop under the panels needs. The
options:

| Strategy | Position |
|---|---|
| `track` | sun-facing with backtracking: today's operation, most energy, most shade |
| `flat` | modules horizontal (what M06–M08 did in the May 2026 trial) |
| `offset_30/45/60` | modules turned at least 30/45/60° away from the sun |
| `edge_on` | modules edge-on to the sun, as far as the ±50° limit allows |

## Approach

The export cannot show what other positions would have done: it has 12 h means, one tracker
schedule (apart from a two-week trial) and no PV power. The model therefore has two parts:

1. **A physics-based simulator**, calibrated on the export, that predicts for each strategy the
   plane-of-array irradiance on the modules (energy proxy) and the light reaching the crop bed.
2. **A decision tree** that picks the strategy from what is known at decision time: season,
   recent cloudiness, yesterday's weather, soil moisture under the panels, the crop's remaining
   light need, and the simulator's forecast of each strategy's gain (from a sky forecast). It is a
   *regret tree*: it predicts how much each strategy would lose against the best one, and each leaf
   picks the strategy with the lowest expected loss. A rare but expensive mistake therefore weighs
   as much as it costs.

The tree learns from a **hindsight-best plan**: for each past day, the best (morning, afternoon)
strategy pair under

    utility = energy / energy_if_tracking − w × (unmet crop light need) / need

The crop's light need is an illustrative fruiting vegetable: 25 mol/m²/day ePAR, March–October,
lower on hot days and when the soil under the panels is dry. **w** is the stakeholders' crop
weight: how many percent of a day's energy they would give up to cover one percent of the crop's
light need.

Controllers are evaluated as policies: replayed through the simulator, with each calendar month
decided by a model trained on the other months.

## Key findings

### The simulator can be calibrated from the export alone, and it holds up

- **Site and array, estimated from the data** (the export has no coordinates): ≈ 43° N, 2° E;
  N–S axis, ±50° rotation limit, ground-coverage ratio 0.45 for backtracking. Treat these as
  estimates until the real values are supplied.
- **Validation:** logged 12 h mean tracker angles reproduced to 1.3° RMSE; plane-of-array irradiance
  r = 0.94; light under the panels 63 % of open field, monthly error ≈ 2 points.
- **The May 2026 trial is an independent test.** M06–M08 were held flat for two weeks, and the S2
  pyranometer sits on one of them. The simulator, not fitted to this period, predicts that flat
  modules catch 0.80 / 0.82 (morning / afternoon) of the tracking irradiance; measured: 0.82 / 0.81.
- **Weak point:** crop light is a bed average calibrated only in level. The four PAR sensors show
  position effects (more light in the morning) that the model does not reproduce.

### Turning the panels is expensive light

- Each percent of extra crop light costs about **two percent** of plane-of-array irradiance. The rows
  intercept only about a third of the bed's light, so there is little to give back.
- Over the season, `flat` and `offset_45` both trade ≈ 19 % irradiance for ≈ 11 % more crop light;
  `edge_on` trades ≈ 64 % for ≈ 38 %.
- **Under overcast skies `flat` gains ≈ 6 % irradiance** (it sees more of the diffuse sky): an energy
  option on its own, independent of the crop.

### Whether to adjust depends on the crop weight, and on forecasts

| Crop weight w | Hindsight ceiling | Regret tree, today's data (persistence) | Regret tree, σ = 0.1 forecast |
|---|---|---|---|
| 0–2 (energy first) | ≤ +0.3 % | −0.3 … 0 % (mostly keeps tracking) | 0 … +0.2 % |
| 3 | +2.1 % | +0.2 % | +0.9 % |
| **4 (crop priority)** | **+5.4 %** | **+2.9 %** | **+3.3 %** |
| 6 | +12.7 % | +7.8 % | +10.0 % |

*Utility gain over always tracking, in % of a day's energy-equivalent, in-season days, months held
out. The σ = 0.1 column is from one forecast draw; the controller comparison below averages three.*

- **For w ≤ 3, always tracking is essentially optimal.** Light deficits happen on cloudy days, when the
  light is diffuse and panel angle barely matters. On sunny days, when turning moves a lot of light,
  the crop doesn't need it.
- **At w = 4 the deployable tree gets about half of the ceiling.** It keeps 95.4 % of the irradiance
  and raises the share of the crop's light need met from 90.8 % to 93.6 % (ceiling: 94.8 % and 94.7 %).
  It leaves `track` on 83 % of the half-days in October 2025, 67 % in September 2026 and 29 % in
  March, and on at most 6 % from June to August, close to the hindsight plan's pattern.

**Controllers compared at w = 4** (utility gain over always tracking, months held out):

| Controller | Persistence (today) | Forecast σ = 0.2 | Forecast σ = 0.1 | Perfect forecast |
|---|---|---|---|---|
| MPC, physics only (no learning) | +2.7 % | +2.9 % | +4.2 % | +5.2 % |
| Classification tree (imitates the oracle) | +2.3 % | +1.2 % | +3.7 % | +4.8 % |
| **Regret tree (proposed)** | **+2.9 %** | +2.4 % | +3.5 % | +4.2 % |
| Random forest of regret trees | +2.3 % | +2.3 % | +4.1 % | +4.9 % |
| Hindsight ceiling | +5.4 % | +5.4 % | +5.4 % | +5.4 % |

- **With today's information the regret tree is the best controller tested.** Persistence (each
  half-day as clear as the previous one) has an error of 0.23 in clear-sky index.
- **With a good forecast feed, higher-capacity controllers pull ahead** (simulator-driven MPC,
  random forest). A depth-3 tree trades some value for a handful of readable rules.

### The deployable rule set

`tree_now` (persistence, w = 4) comes down to:

1. If tracking is forecast to cover today's light need (< ~3 % unmet): **track** (≈ 74 % of in-season half-days).
2. Otherwise, on short days (clear-sky light of the half-day < ~16 mol/m², i.e. March and October): **edge-on**.
3. Otherwise: turn **45°** in the morning, **60°** in the afternoon.

`TreeController.recommend` converts the chosen strategy into 10-minute angle setpoints for the
tracker controller.

## Limitations

- **Decisions are per 12 h half-day**, because that is the export's resolution. Real controllers act
  every few minutes and can react to passing clouds.
- **Energy means plane-of-array irradiance, not power.** There is no inverter data, so no module
  temperature, clipping or motor losses.
- **The crop is illustrative.** Light need, season, and heat/drought response are assumptions; there is
  no crop calendar or yield in the export.
- **Location and geometry are estimated.**
- **Thin validation sample.** Some months occur only once in the data, and forecasts better than
  persistence are emulated (true sky plus noise).
- **Out of scope:** safety stow for wind, snow or hail, and multi-day light memory for the crop.

## What this means for the project

1. **Ask the operator** for the site coordinates, array drawings, and the purpose of the May 2026
   trial (the tracker angles M09–M10 held at −29° are not covered by any sensor).
2. **Agree w and the crop's light need** with the farmer and the PV operator. Below w ≈ 3 the
   recommendation is simply "keep tracking".
3. **Connect a day-ahead weather forecast.** It is the largest single lever on the controller's value.
4. **Re-export at 15 min or finer with PV power** to validate the energy side on power rather than
   irradiance.
5. **Repeat a trial with PAR sensors under the turned rows** to validate the crop-light side, the
   way the May 2026 trial validated the energy side.
