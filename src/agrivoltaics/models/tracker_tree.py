"""Decision-tree controller that chooses a tracker strategy for each 12 h bucket.

At 00 UTC and again at 12 UTC the controller picks one strategy of
:mod:`agrivoltaics.models.tracker_sim` for the next 12 hours: keep tracking the sun (``track``,
today's operation), hold the modules ``flat``, or turn them partly edge-on to the sun
(``offset_30`` ... ``edge_on``) so more light reaches the crop.

How it is built
---------------
1. **Crop light need** (:class:`CropProfile`): the daily light integral the crop can use under
   the panels, lowered on hot days and when the soil under the panels is dry (shade then helps
   the crop more than light does). Light above the need has no value.
2. **Hindsight-best plan** (:meth:`LightSharingProblem.oracle`): with the simulated outcome of
   every strategy, the best (morning, afternoon) pair for each day under

       utility = E / E_track - w * max(0, need - L) / need

   ``E`` is plane-of-array insolation (energy proxy), ``L`` the light reaching the crop over the
   day and ``w`` (``crop_weight``) how many percent of the day's energy the stakeholders would
   give up to cover one percent of the crop's light need.
3. **Decision-time features** (:meth:`LightSharingProblem.features`): only what is known when
   the decision is made - season, recent cloudiness, yesterday's weather, soil moisture under
   the panels, how much of today's need is still open - plus *physics forecasts*: the simulator
   run on a sky forecast, giving each strategy's expected gain over ``track``.
4. **Cost-aware decision tree** (:class:`TreeController`): a multi-output regression tree that
   predicts the *regret* of every strategy (utility lost against the best one); each leaf picks
   the strategy with the lowest average regret, so rare but expensive mistakes weigh as much as
   they cost. A classification tree imitating the oracle and a random forest are available for
   comparison.
5. **Policy evaluation** (:meth:`LightSharingProblem.rollout`, :func:`cross_validate`): the
   controller is replayed through the simulator, with whole months held out; the afternoon
   decision sees the morning's outcome.

Sky forecasts (:meth:`LightSharingProblem.set_forecast`): the export has no weather forecast, so
``persistence`` (the previous bucket's sky) is the default. ``noisy`` (true sky plus Gaussian
error) and ``perfect`` emulate a forecast feed to show what one would be worth.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor
from sklearn.tree import DecisionTreeClassifier, DecisionTreeRegressor

from agrivoltaics.features.microclimate import plot_mean
from agrivoltaics.models.tracker_sim import BUCKET_PAR_TO_MOL, STRATEGIES, TrackerSimulator

STRATEGY_NAMES: list[str] = list(STRATEGIES)
TRACK = STRATEGY_NAMES.index("track")
ALTERNATIVES = [s for s in STRATEGY_NAMES if s != "track"]

# clear-sky index grid on which every strategy is simulated, for forecast look-ups
KT_GRID = np.round(np.arange(0.0, 1.201, 0.1), 2)
CLIMATE_KT = 0.88  # mean bucket clear-sky index in the data; fallback when a persistence value is missing

FEATURES: list[str] = [
    "afternoon",          # 0 = 00-12 UTC bucket, 1 = 12-24 UTC bucket
    "day_of_year",
    "clear_sky_light",    # open-field light this bucket would get under clear sky (mol/m2)
    "kt_prev",            # clear-sky index of the previous bucket
    "kt_prev_day",        # clear-sky index of yesterday
    "kt_3d",              # clear-sky index of the last three days
    "kt_forecast",        # forecast clear-sky index for this bucket
    "t_air_prev_day",     # yesterday's mean air temperature (degC)
    "vpd_prev",           # vapour-pressure deficit in the previous bucket (kPa)
    "vwc_under_pv",       # soil water content under the panels, previous bucket (%)
    "rain_prev_day",      # yesterday's precipitation (mm)
    "need_est",           # today's estimated crop light need (mol/m2/day)
    "need_left",          # share of today's need not yet delivered at decision time
    "fc_deficit_track",   # forecast share of today's need left unmet if the trackers keep tracking
] + [f"fc_gain_{s}" for s in ALTERNATIVES]  # forecast utility gain of each strategy over "track"


# ---------------------------------------------------------------------- crop
@dataclass(frozen=True)
class CropProfile:
    """Light needs of the crop under the panels. Defaults: an illustrative fruiting vegetable.

    ``dli_target`` is in ePAR (380-760 nm, what the SQ618 sensors measure), which runs about
    15-20 % above classic 400-700 nm PAR: 25 mol/m2/day ePAR is roughly 21 mol/m2/day PAR.
    """

    name: str = "fruiting vegetable (tomato-like)"
    dli_target: float = 25.0                      # mol/m2/day ePAR the crop can use
    season: tuple[int, ...] = (3, 4, 5, 6, 7, 8, 9, 10)  # months with a crop in the field
    heat_start: float = 24.0                      # daily mean air temp (degC) where the need starts to drop
    heat_full: float = 28.0                       # ... and reaches its minimum
    heat_min_factor: float = 0.6                  # need multiplier on the hottest days
    vwc_dry: float = 16.0                         # soil water content under PV (%) below which ...
    dry_factor: float = 0.8                       # ... the need is multiplied by this

    def need(self, month, t_air, vwc) -> np.ndarray:
        """Daily light need (mol/m2/day ePAR); 0 outside the season. NaN inputs leave the need unchanged."""
        month, t_air, vwc = (np.asarray(x, dtype=float) for x in (month, t_air, vwc))
        heat = np.clip((t_air - self.heat_start) / (self.heat_full - self.heat_start), 0, 1)
        factor = 1 - (1 - self.heat_min_factor) * np.nan_to_num(heat)
        factor = factor * np.where(vwc < self.vwc_dry, self.dry_factor, 1.0)  # NaN < x is False
        return np.where(np.isin(month, self.season), self.dli_target * factor, 0.0)


# ---------------------------------------------------------------------- weather context
def _saturation_vp(t):
    return 0.6108 * np.exp(17.27 * t / (t + 237.3))


def bucket_context(d12: pd.DataFrame, daily: pd.DataFrame, meta: pd.DataFrame) -> pd.DataFrame:
    """Per-bucket weather and soil context (UTC index): air temperature, VPD, soil water under PV, rain."""
    # WS100 has the longest air-temperature record; it reads ~0.7 K below the Z8AI nodes
    t_air = d12["WS_air_temp_avg"].fillna(d12["R1_d40_air_temp"] - 0.7)
    dew = d12["R1_d40_dew_point"]
    vpd = (_saturation_vp(t_air) - _saturation_vp(dew)).clip(lower=0)
    vwc = pd.concat([plot_mean(d12, meta, p, "vwc") for p in ("S1", "S2")], axis=1).mean(axis=1)
    ctx = pd.DataFrame({"t_air": t_air, "vpd": vpd, "vwc_under_pv": vwc})
    rain = daily["WS_precip_mm"].copy()
    rain.index = rain.index.tz_convert("UTC") if rain.index.tz is not None else rain.index.tz_localize("UTC")
    ctx["rain_day"] = rain.reindex(ctx.index.floor("D")).to_numpy()
    return ctx


def _interp_grid(grid: np.ndarray, x: np.ndarray) -> np.ndarray:
    """Linear interpolation along the last axis of ``grid`` (on KT_GRID) at ``x`` (shape = grid.shape[:-2])."""
    x = np.clip(x, KT_GRID[0], KT_GRID[-1])
    j = np.clip(np.searchsorted(KT_GRID, x, side="right") - 1, 0, len(KT_GRID) - 2)
    w = (x - KT_GRID[j]) / (KT_GRID[j + 1] - KT_GRID[j])
    lo = np.take_along_axis(grid, j[..., None, None], axis=-1)[..., 0]
    hi = np.take_along_axis(grid, (j + 1)[..., None, None], axis=-1)[..., 0]
    return lo + w[..., None] * (hi - lo)


# ---------------------------------------------------------------------- problem definition
class LightSharingProblem:
    """Days with the simulated outcome of every strategy, the crop's needs and decision-time context.

    Arrays are indexed ``[day, half, strategy]`` with half 0 = 00-12 UTC, 1 = 12-24 UTC;
    ``E`` in kWh/m2 (plane of array), ``L`` in mol/m2 (crop bed).
    """

    def __init__(self, sim: TrackerSimulator, open_par: pd.Series, context: pd.DataFrame,
                 crop: CropProfile = CropProfile(), crop_weight: float = 4.0):
        self.crop, self.crop_weight = crop, crop_weight
        out = sim.simulate(open_par)
        self.sim_out = out
        E = out["poa"][STRATEGY_NAMES] * 12 / 1000
        L = out["crop_par"][STRATEGY_NAMES] * BUCKET_PAR_TO_MOL
        am_all = E.index[E.index.hour == 0]
        ok = E.notna().all(axis=1)
        days = am_all[ok.reindex(am_all).to_numpy() & ok.reindex(am_all + pd.Timedelta("12h"), fill_value=False).to_numpy()]
        self.days = days
        am, pm = days, days + pd.Timedelta("12h")
        self.E = np.stack([E.loc[am].to_numpy(), E.loc[pm].to_numpy()], axis=1)
        self.L = np.stack([L.loc[am].to_numpy(), L.loc[pm].to_numpy()], axis=1)
        self.month = days.month.to_numpy()
        self.in_season = np.isin(self.month, crop.season)

        # every strategy on a grid of sky conditions, for forecasts
        cs_par = out[("clear_sky_par", "")]
        e_grid, l_grid = [], []
        for k in KT_GRID:
            g = sim.simulate(cs_par * k)
            e_grid.append(np.stack([(g["poa"][STRATEGY_NAMES] * 12 / 1000).loc[t].to_numpy() for t in (am, pm)], axis=1))
            l_grid.append(np.stack([(g["crop_par"][STRATEGY_NAMES] * BUCKET_PAR_TO_MOL).loc[t].to_numpy() for t in (am, pm)], axis=1))
        self.E_grid, self.L_grid = np.stack(e_grid, axis=-1), np.stack(l_grid, axis=-1)  # (n, 2, S, K)

        # hindsight need: what the crop needed on the day
        ctx = context.reindex(out.index)
        t_day = ctx["t_air"].groupby(ctx.index.floor("D")).mean()
        vwc_day = ctx["vwc_under_pv"].groupby(ctx.index.floor("D")).mean()
        self.need = crop.need(self.month, t_day.reindex(days), vwc_day.reindex(days))

        # observed sky and weather before each decision
        kt = out[("clear_sky_index", "")]
        op = out[("open_par", "")]
        day_open = op.groupby(op.index.floor("D")).sum(min_count=2)
        day_cs = cs_par.groupby(cs_par.index.floor("D")).sum()
        kt_day = day_open / day_cs
        kt_3d = day_open.rolling(3, min_periods=2).sum() / day_cs.where(day_open.notna()).rolling(3, min_periods=2).sum()
        prev, prev_pm = days - pd.Timedelta("1D"), days - pd.Timedelta("12h")
        self.kt_true = np.stack([kt.reindex(am).to_numpy(), kt.reindex(pm).to_numpy()], axis=1)
        self.base = pd.DataFrame({
            "day_of_year": days.day_of_year,
            "kt_prev_day": kt_day.reindex(prev).to_numpy(),
            "kt_3d": kt_3d.reindex(prev).to_numpy(),
            "t_air_prev_day": t_day.reindex(prev).to_numpy(),
            "rain_prev_day": ctx["rain_day"].reindex(prev).to_numpy(),
        }, index=days)
        self.prev_bucket = {
            0: {"kt": kt.reindex(prev_pm).to_numpy(), "vpd": ctx["vpd"].reindex(prev_pm).to_numpy(),
                "vwc": ctx["vwc_under_pv"].reindex(prev_pm).to_numpy()},
            1: {"kt": kt.reindex(am).to_numpy(), "vpd": ctx["vpd"].reindex(am).to_numpy(),
                "vwc": ctx["vwc_under_pv"].reindex(am).to_numpy()},
        }
        # the controller's estimate of today's need: yesterday's temperature, last soil reading
        self.need_est = crop.need(self.month, self.base["t_air_prev_day"], self.prev_bucket[0]["vwc"])
        cs_light = cs_par * BUCKET_PAR_TO_MOL
        self.cs_light = np.stack([cs_light.reindex(am).to_numpy(), cs_light.reindex(pm).to_numpy()], axis=1)
        self.set_forecast("persistence")

    def __len__(self):
        return len(self.days)

    # ------------------------------------------------------------------ sky forecast
    def set_forecast(self, kind: str = "persistence", sigma: float = 0.0, seed: int = 0) -> "LightSharingProblem":
        """Choose the sky forecast behind the ``kt_forecast`` / ``fc_*`` features.

        * ``persistence``: each bucket as clear as the previous one (all the export allows)
        * ``noisy``: the true clear-sky index plus N(0, sigma) error - an emulated forecast feed
        * ``perfect``: the true clear-sky index (upper bound)
        """
        if kind == "persistence":
            fallback = np.nan_to_num(self.base["kt_prev_day"].to_numpy(), nan=CLIMATE_KT)
            fc = np.stack([np.where(np.isnan(self.prev_bucket[0]["kt"]), fallback, self.prev_bucket[0]["kt"]),
                           self.prev_bucket[1]["kt"]], axis=1)
        elif kind == "perfect":
            fc = self.kt_true.copy()
        elif kind == "noisy":
            rng = np.random.default_rng(seed)
            fc = self.kt_true + rng.normal(0.0, sigma, self.kt_true.shape)
        else:
            raise ValueError(f"unknown forecast {kind!r}")
        self.forecast = {"kind": kind, "sigma": sigma, "seed": seed}
        self.kt_fc = np.clip(np.nan_to_num(fc, nan=CLIMATE_KT), 0.02, KT_GRID[-1])
        self.E_fc = _interp_grid(self.E_grid, self.kt_fc)
        self.L_fc = _interp_grid(self.L_grid, self.kt_fc)
        return self

    # ------------------------------------------------------------------ utility and oracle
    @staticmethod
    def _deficit(need, light):
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.where(need > 0, np.maximum(0.0, need - light) / need, 0.0)

    def utility_matrix(self) -> np.ndarray:
        """(n_days, S_morning, S_afternoon) true utility of every strategy pair."""
        e = self.E[:, 0, :, None] + self.E[:, 1, None, :]
        e_track = (self.E[:, 0, TRACK] + self.E[:, 1, TRACK])[:, None, None]
        light = self.L[:, 0, :, None] + self.L[:, 1, None, :]
        return e / e_track - self.crop_weight * self._deficit(self.need[:, None, None], light)

    def utility(self, a_am: np.ndarray, a_pm: np.ndarray) -> np.ndarray:
        return self.utility_matrix()[np.arange(len(self)), a_am, a_pm]

    def oracle(self) -> tuple[np.ndarray, np.ndarray]:
        """Hindsight-best (morning, afternoon) strategy indices per day."""
        U = self.utility_matrix()
        return np.unravel_index(U.reshape(len(self), -1).argmax(axis=1), U.shape[1:])

    def regrets(self, a_am: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Regret of each morning strategy (best afternoon assumed) and of each afternoon strategy
        given the morning choice ``a_am``."""
        U = self.utility_matrix()
        r_am = U.max(axis=(1, 2))[:, None] - U.max(axis=2)
        u_pm = U[np.arange(len(self)), a_am, :]
        return r_am, u_pm.max(axis=1, keepdims=True) - u_pm

    # ------------------------------------------------------------------ forecast-based (MPC) view
    def _forecast_utilities(self, half: int, a_am: np.ndarray | None) -> np.ndarray:
        """(n, S) forecast utility of each strategy for this decision, with ``need_est``."""
        need = self.need_est[:, None]
        if half == 0:
            e = self.E_fc[:, 0, :, None] + self.E_fc[:, 1, None, :]
            e_track = (self.E_fc[:, 0, TRACK] + self.E_fc[:, 1, TRACK])[:, None, None]
            light = self.L_fc[:, 0, :, None] + self.L_fc[:, 1, None, :]
            U = e / e_track - self.crop_weight * self._deficit(need[..., None], light)
            return U.max(axis=2)  # the afternoon can still be re-planned
        i = np.arange(len(self))
        e = self.E[i, 0, a_am][:, None] + self.E_fc[:, 1, :]
        e_track = (self.E[:, 0, TRACK] + self.E_fc[:, 1, TRACK])[:, None]
        light = self.L[i, 0, a_am][:, None] + self.L_fc[:, 1, :]
        return e / e_track - self.crop_weight * self._deficit(need, light)

    # ------------------------------------------------------------------ features
    def features(self, half: int, a_am: np.ndarray | None = None) -> pd.DataFrame:
        """Decision-time features for the morning (``half=0``) or afternoon (``half=1``) decision.

        The afternoon features depend on the morning strategy actually used (``a_am``), because
        the light the crop already received depends on it.
        """
        if half == 1 and a_am is None:
            raise ValueError("afternoon features need the morning strategy")
        X = self.base.copy()
        X.insert(0, "afternoon", half)
        X["clear_sky_light"] = self.cs_light[:, half]
        pb = self.prev_bucket[half]
        X["kt_prev"], X["vpd_prev"], X["vwc_under_pv"] = pb["kt"], pb["vpd"], pb["vwc"]
        X["kt_forecast"] = self.kt_fc[:, half]
        X["need_est"] = self.need_est
        i = np.arange(len(self))
        delivered = np.zeros(len(self)) if half == 0 else self.L[i, 0, a_am]
        with np.errstate(divide="ignore", invalid="ignore"):
            X["need_left"] = np.where(self.need_est > 0, np.maximum(self.need_est - delivered, 0) / self.need_est, 0.0)
        track_light = delivered + (self.L_fc[:, 0, TRACK] + self.L_fc[:, 1, TRACK] if half == 0 else self.L_fc[:, 1, TRACK])
        X["fc_deficit_track"] = self._deficit(self.need_est, track_light)
        U = self._forecast_utilities(half, a_am)
        for s in ALTERNATIVES:
            X[f"fc_gain_{s}"] = U[:, STRATEGY_NAMES.index(s)] - U[:, TRACK]
        return X[FEATURES]

    def training_set(self, mask: np.ndarray | None = None):
        """Features, regret targets, oracle labels and month groups for in-season days.

        Afternoon rows use the oracle's morning choice (teacher forcing)."""
        mask = self.in_season if mask is None else mask & self.in_season
        a_am, a_pm = self.oracle()
        r_am, r_pm = self.regrets(a_am)
        X = pd.concat([self.features(0)[mask], self.features(1, a_am)[mask]])
        R = np.vstack([r_am[mask], r_pm[mask]])
        y = np.concatenate([a_am[mask], a_pm[mask]])
        groups = np.concatenate([self.days[mask].strftime("%Y-%m")] * 2)
        return X, R, y, groups

    # ------------------------------------------------------------------ policies
    def rollout(self, decide) -> tuple[np.ndarray, np.ndarray]:
        """Replay a controller ``decide(X) -> strategy indices``. Out of season: always ``track``."""
        a_am = np.where(self.in_season, decide(self.features(0)), TRACK)
        a_pm = np.where(self.in_season, decide(self.features(1, a_am)), TRACK)
        return a_am, a_pm

    def evaluate(self, a_am: np.ndarray, a_pm: np.ndarray, mask: np.ndarray | None = None) -> dict:
        """Summary of a plan over in-season days (or ``mask``)."""
        mask = self.in_season if mask is None else mask
        i = np.arange(len(self))
        e = (self.E[i, 0, a_am] + self.E[i, 1, a_pm])[mask]
        e_track = (self.E[:, 0, TRACK] + self.E[:, 1, TRACK])[mask]
        light = (self.L[i, 0, a_am] + self.L[i, 1, a_pm])[mask]
        light_track = (self.L[:, 0, TRACK] + self.L[:, 1, TRACK])[mask]
        need = self.need[mask]
        U = self.utility_matrix()
        u = U[i, a_am, a_pm][mask]
        u_track = U[:, TRACK, TRACK][mask]
        u_oracle = U.max(axis=(1, 2))[mask]
        gain_possible = (u_oracle - u_track).sum()
        chosen = np.concatenate([a_am[mask], a_pm[mask]])
        return {
            "days": int(mask.sum()),
            "energy_vs_track": e.sum() / e_track.sum(),
            "crop_light_vs_track": light.sum() / light_track.sum(),
            "need_met_share": 1 - np.maximum(need - light, 0).sum() / need.sum(),
            "mean_utility": u.mean(),
            "gain_vs_track": (u - u_track).mean(),
            "gain_captured": (u - u_track).sum() / gain_possible if gain_possible > 0 else np.nan,
            "share_not_track": float(np.mean(chosen != TRACK)),
        }


def mpc_decide(X: pd.DataFrame) -> np.ndarray:
    """Physics-only baseline: the strategy with the highest forecast gain (``track`` if none is positive)."""
    gains = np.column_stack([np.zeros(len(X))] + [X[f"fc_gain_{s}"].to_numpy() for s in ALTERNATIVES])
    order = [TRACK] + [STRATEGY_NAMES.index(s) for s in ALTERNATIVES]
    return np.asarray(order)[gains.argmax(axis=1)]


# ---------------------------------------------------------------------- the controller
class TreeController:
    """Decision tree that picks a strategy from decision-time features.

    ``kind``:
      * ``"regret_tree"`` (default) - one regression tree predicting every strategy's regret;
        each leaf chooses the strategy with the lowest average regret (cost-aware).
      * ``"classifier"`` - a classification tree imitating the oracle's choice.
      * ``"forest"`` - a random forest of regret trees (less interpretable, for comparison).
    """

    def __init__(self, kind: str = "regret_tree", max_depth: int = 3, min_samples_leaf: int = 20,
                 random_state: int = 0, **kwargs):
        self.kind, self.max_depth, self.min_samples_leaf = kind, max_depth, min_samples_leaf
        if kind == "regret_tree":
            self.model = DecisionTreeRegressor(max_depth=max_depth, min_samples_leaf=min_samples_leaf,
                                               random_state=random_state, **kwargs)
        elif kind == "classifier":
            self.model = DecisionTreeClassifier(max_depth=max_depth, min_samples_leaf=min_samples_leaf,
                                                random_state=random_state, **kwargs)
        elif kind == "forest":
            self.model = RandomForestRegressor(n_estimators=200, max_depth=max_depth,
                                               min_samples_leaf=min_samples_leaf, max_features=0.5,
                                               random_state=random_state, n_jobs=1, **kwargs)
        else:
            raise ValueError(f"unknown kind {kind!r}")

    def fit(self, X: pd.DataFrame, regrets: np.ndarray, labels: np.ndarray) -> "TreeController":
        self.features_ = list(X.columns)
        self.model.fit(X, labels if self.kind == "classifier" else regrets)
        return self

    def decide(self, X: pd.DataFrame) -> np.ndarray:
        """Strategy index (into ``STRATEGY_NAMES``) for each row."""
        X = X[self.features_]
        if self.kind == "classifier":
            return self.model.predict(X).astype(int)
        return np.asarray(self.model.predict(X)).argmin(axis=1)

    def decide_names(self, X: pd.DataFrame) -> np.ndarray:
        return np.array(STRATEGY_NAMES)[self.decide(X)]

    # ------------------------------------------------------------------ interpretation
    def _leaf_choice(self, node: int) -> int:
        v = self.model.tree_.value[node]
        if self.kind == "classifier":
            return int(self.model.classes_[int(np.argmax(v[0]))])
        return int(np.argmin(v[:, 0]))

    def _subtree_choice(self, node: int) -> int | None:
        """The strategy if every leaf below ``node`` picks the same one, else None."""
        t = self.model.tree_
        if t.children_left[node] == -1:
            return self._leaf_choice(node)
        left, right = self._subtree_choice(t.children_left[node]), self._subtree_choice(t.children_right[node])
        return left if left is not None and left == right else None

    def rules(self, decimals: int = 3) -> str:
        """The tree as nested if/else rules, with the chosen strategy and sample count per branch.

        Splits that do not change the decision (both sides pick the same strategy) are collapsed.
        """
        if self.kind == "forest":
            raise ValueError("a forest has no single rule set")
        t = self.model.tree_
        lines: list[str] = []

        def walk(node, depth):
            pad = "|   " * depth
            choice = self._subtree_choice(node)
            if choice is not None:
                extra = ""
                if self.kind != "classifier":
                    reg = t.value[node][:, 0]
                    extra = f", mean regret {reg[choice]:.3f} vs {reg[TRACK]:.3f} for track"
                lines.append(f"{pad}--> {STRATEGY_NAMES[choice]}  (n={t.n_node_samples[node]}{extra})")
                return
            name, thr = self.features_[t.feature[node]], round(float(t.threshold[node]), decimals)
            lines.append(f"{pad}if {name} <= {thr}:")
            walk(t.children_left[node], depth + 1)
            lines.append(f"{pad}else:  # {name} > {thr}")
            walk(t.children_right[node], depth + 1)

        walk(0, 0)
        return "\n".join(lines)

    def feature_importance(self) -> pd.Series:
        return pd.Series(self.model.feature_importances_, index=self.features_).sort_values(ascending=False)

    # ------------------------------------------------------------------ deployment helper
    def recommend(self, features: pd.DataFrame, sim: TrackerSimulator, start) -> dict:
        """Strategy and angle setpoints for the 12 h bucket starting at ``start`` (UTC).

        ``features`` is a one-row frame with :data:`FEATURES`; ``sim`` a ``TrackerSimulator`` whose
        period covers ``start``.
        """
        name = str(self.decide_names(features)[0])
        start = pd.Timestamp(start)
        start = start.tz_convert("UTC") if start.tzinfo else start.tz_localize("UTC")
        profile = sim.day_profile(start, {name: STRATEGIES[name]})[name]
        setpoints = profile[(profile.index >= start) & (profile.index < start + pd.Timedelta("12h"))]
        return {"strategy": name, "setpoints_deg": setpoints}


# ---------------------------------------------------------------------- validation
def cross_validate(problem: LightSharingProblem, make_controller) -> dict:
    """Out-of-fold policy evaluation, holding out one calendar month at a time.

    Each in-season month is decided by a controller trained on the other months. Features use
    only information from before each decision, so the held-out month's outcomes stay unseen.
    """
    months = problem.days.strftime("%Y-%m").to_numpy()
    a_am = np.full(len(problem), TRACK)
    a_pm = np.full(len(problem), TRACK)
    for month in np.unique(months[problem.in_season]):
        test = months == month
        X, R, y, _ = problem.training_set(~test)
        ctrl = make_controller().fit(X, R, y)
        am, pm = problem.rollout(ctrl.decide)
        a_am[test], a_pm[test] = am[test], pm[test]
    return {"a_am": a_am, "a_pm": a_pm, "summary": problem.evaluate(a_am, a_pm)}
