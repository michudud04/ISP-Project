"""Tests for the tracker simulator and the decision-tree controller (synthetic inputs, no data files)."""

import numpy as np
import pandas as pd
import pvlib
import pytest

from agrivoltaics.models.tracker_sim import (STRATEGIES, Site, TrackerSimulator, ground_shadow_fraction,
                                             row_shaded_fraction)
from agrivoltaics.models.tracker_tree import (FEATURES, KT_GRID, STRATEGY_NAMES, TRACK, CropProfile,
                                              LightSharingProblem, TreeController, _interp_grid, mpc_decide)

SITE = Site()


@pytest.fixture(scope="module")
def sim():
    return TrackerSimulator("2026-05-01", "2026-05-15", SITE)


@pytest.fixture(scope="module")
def problem(sim):
    cs = sim.clear_sky_par()
    rng = np.random.default_rng(1)
    open_par = cs * rng.uniform(0.2, 1.05, len(cs))
    ctx = pd.DataFrame({"t_air": 18.0, "vpd": 0.8, "vwc_under_pv": 25.0, "rain_day": 0.0}, index=cs.index)
    return LightSharingProblem(sim, open_par, ctx, CropProfile(), crop_weight=3.0)


# ---------------------------------------------------------------------- geometry
def test_trackers_face_east_in_the_morning_and_west_in_the_afternoon(sim):
    theta = pd.Series(sim.rotation(0.0), index=sim.times)
    assert theta.loc["2026-05-05 07:00"] < -20      # ~09:00 local, sun in the east
    assert theta.loc["2026-05-05 15:00"] > 20
    assert theta.loc["2026-05-05 22:00"] == 0       # stowed flat at night


def test_row_shading_matches_pvlib():
    sun_zenith = np.array([60.0, 70.0, 80.0, 85.0])
    sun_azimuth = np.full(4, 100.0)                  # morning, sun in the east
    sun_angle = pvlib.shading.projected_solar_zenith_angle(sun_zenith, sun_azimuth, 0, 180)
    theta = np.array([-40.0, -45.0, -50.0, -50.0])
    gcr = 0.45
    ours = row_shaded_fraction(theta, sun_angle, gcr)
    ref = pvlib.shading.shaded_fraction1d(sun_zenith, sun_azimuth, 180, theta, collector_width=1.0, pitch=1 / gcr)
    np.testing.assert_allclose(ours, ref, atol=1e-6)


def test_backtracking_avoids_row_shading_and_edge_on_lets_beam_through(sim):
    up = sim.up & (sim.zenith < 85)
    assert row_shaded_fraction(sim.rotation(0.0), sim.sun_angle, SITE.gcr)[up].max() < 1e-6
    edge = sim.rotation(90.0)
    within_limit = up & (np.abs(edge) < SITE.max_angle - 1e-6)
    assert ground_shadow_fraction(edge, sim.sun_angle, SITE.gcr_light)[within_limit].max() < 1e-6


def test_rotation_respects_limit_for_every_strategy(sim):
    for spec in STRATEGIES.values():
        assert np.abs(sim.rotation(spec)).max() <= SITE.max_angle + 1e-9


def test_strategies_trade_energy_for_crop_light_under_clear_sky(sim):
    cs = sim.clear_sky_par()
    out = sim.simulate(cs)
    poa, crop = out["poa"].sum(), out["crop_par"].sum()
    offsets = ["track", "offset_30", "offset_45", "offset_60", "edge_on"]
    assert (np.diff(poa[offsets].to_numpy()) < 0).all()
    assert (np.diff(crop[offsets].to_numpy()) > 0).all()
    assert crop["track"] / out[("open_par", "")].sum() == pytest.approx(0.6, abs=0.1)


def test_flat_beats_tracking_under_overcast_sky(sim):
    cs = sim.clear_sky_par()
    out = sim.simulate(cs * 0.25)          # fully diffuse per Erbs
    assert out[("poa", "flat")].sum() > out[("poa", "track")].sum()


def test_no_panels_means_open_field_light(sim):
    bare = TrackerSimulator("2026-05-01", "2026-05-03", SITE.with_(gcr_light=0.0))
    cs = bare.clear_sky_par()
    out = bare.simulate(cs * 0.7)
    np.testing.assert_allclose(out[("crop_par", "track")], out[("open_par", "")], rtol=1e-6)


# ---------------------------------------------------------------------- crop and controller
def test_crop_need_season_heat_and_drought():
    crop = CropProfile(dli_target=20, season=(5, 6), heat_start=24, heat_full=28, heat_min_factor=0.5,
                       vwc_dry=15, dry_factor=0.8)
    need = crop.need([4, 5, 5, 5, 6], [20, 20, 26, 30, np.nan], [25, 25, 25, 25, 10])
    np.testing.assert_allclose(need, [0, 20, 15, 10, 16])


def test_interp_grid_is_exact_on_grid_points():
    grid = np.random.default_rng(0).random((3, 2, 4, len(KT_GRID)))
    x = np.tile(KT_GRID[[2, 5, 7]][:, None], (1, 2))
    np.testing.assert_allclose(_interp_grid(grid, x), grid[np.arange(3), :, :, [2, 5, 7]])


def test_oracle_dominates_every_plan(problem):
    best = problem.utility(*problem.oracle())
    track = problem.utility(np.full(len(problem), TRACK), np.full(len(problem), TRACK))
    assert (best >= track - 1e-12).all()
    r_am, r_pm = problem.regrets(problem.oracle()[0])
    assert (r_am >= -1e-12).all() and (r_pm >= -1e-12).all()
    assert np.allclose(r_am.min(axis=1), 0) and np.allclose(r_pm.min(axis=1), 0)


def test_mpc_with_perfect_forecast_is_close_to_oracle(problem):
    problem.set_forecast("perfect")
    s = problem.evaluate(*problem.rollout(mpc_decide))
    problem.set_forecast("persistence")
    assert s["gain_captured"] > 0.9


def test_tree_controller_trains_and_explains_itself(problem):
    X, R, y, groups = problem.training_set()
    assert list(X.columns) == FEATURES and len(X) == len(R) == len(y) == len(groups)
    for kind in ("regret_tree", "classifier"):
        ctrl = TreeController(kind, max_depth=2, min_samples_leaf=2).fit(X, R, y)
        choice = ctrl.decide(X)
        assert set(choice) <= set(range(len(STRATEGY_NAMES)))
        assert "-->" in ctrl.rules()
    a_am, a_pm = problem.rollout(ctrl.decide)
    assert problem.evaluate(a_am, a_pm)["days"] == problem.in_season.sum()


def test_recommend_returns_setpoints_for_the_bucket(problem, sim):
    X, R, y, _ = problem.training_set()
    ctrl = TreeController(max_depth=2, min_samples_leaf=2).fit(X, R, y)
    rec = ctrl.recommend(problem.features(0).iloc[[3]], sim, problem.days[3])
    assert rec["strategy"] in STRATEGY_NAMES
    assert len(rec["setpoints_deg"]) == 72          # 12 h of 10-minute steps
