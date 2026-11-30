"""Physics-based simulator of single-axis tracker strategies: light for the crop vs light on the modules.

The export cannot answer "what if the trackers had been somewhere else?" on its own: it
holds 12 h means, the fleet ran a single schedule almost all the time, and there is no PV
power. This module supplies that counterfactual. For every 12 h bucket it

1. reshapes the measured open-field light (R1 ePAR) into a 10-minute profile that follows
   the clear-sky curve, scaled to the measured bucket mean,
2. splits it into beam and diffuse (Erbs model),
3. computes, for each tracker strategy,
   * plane-of-array irradiance on the modules, with row-to-row beam shading (energy proxy),
   * light reaching the crop bed under the array (2-D infinite-row model, bed average),
   * the tracker angle, whose 12 h mean is comparable to the logged ``TRK_*`` series.

Strategies: ``track`` is the operator's current astronomical tracking with backtracking.
``flat`` holds the modules horizontal (what M06-M08 did in the May 2026 trial); under an
overcast sky it catches more sky diffuse than tracking. ``offset_30`` ... ``edge_on`` keep the
modules at least a fixed angle away from facing the sun, turning them progressively edge-on,
which lets more light reach the crop and costs plane-of-array irradiance. At low sun,
backtracking already turns the modules further away than the offset (and the ground is in the
rows' shadow anyway), so the offset strategies only differ from ``track`` when turning actually
lets light through.

Sign convention (as in the data and pvlib, N-S axis): negative angle = modules facing east.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, replace

import numpy as np
import pandas as pd
import pvlib

# Mean ePAR over a 12 h bucket (umol m-2 s-1) -> light over that bucket (mol m-2)
BUCKET_PAR_TO_MOL = 12 * 3600 / 1e6

FLAT = "flat"
STRATEGIES: dict[str, float | str] = {
    "track": 0.0,       # current operation: sun-facing, backtracking
    "flat": FLAT,       # modules held horizontal all day
    "offset_30": 30.0,  # module normal at least 30 deg away from the sun (cross-axis plane)
    "offset_45": 45.0,
    "offset_60": 60.0,
    "edge_on": 90.0,    # modules edge-on to the sun (as far as the rotation limit allows)
}


def row_shaded_fraction(theta, sun_angle, gcr):
    """Share of a module row's width in the beam shadow of the neighbouring row (2-D, equal-height rows).

    ``theta`` is the rotation, ``sun_angle`` the signed sun angle in the plane perpendicular to the
    axis (both deg), ``gcr`` = module width / row pitch. Rows cast a shadow of length
    ``width * |cos(theta - sun_angle)| / cos(sun_angle)`` on the plane of the axes; the part beyond
    one pitch falls on the next row.
    """
    cos_sun = np.cos(np.radians(np.clip(sun_angle, -89.9, 89.9)))
    cos_rel = np.abs(np.cos(np.radians(np.asarray(theta) - sun_angle)))
    return np.clip(1.0 - cos_sun / np.maximum(gcr * cos_rel, 1e-9), 0.0, 1.0)


def ground_shadow_fraction(theta, sun_angle, gcr):
    """Share of the ground under the array in the rows' beam shadow (bed average, infinite rows)."""
    cos_sun = np.cos(np.radians(np.clip(sun_angle, -89.9, 89.9)))
    cos_rel = np.abs(np.cos(np.radians(np.asarray(theta) - sun_angle)))
    return np.minimum(1.0, gcr * cos_rel / cos_sun)


@dataclass(frozen=True)
class Site:
    """Site and array parameters.

    The export carries no coordinates or array drawings, so these values were estimated from
    the data in ``notebooks/02_tracker_decision_tree.ipynb``. Replace them with surveyed
    values once known.
    """

    latitude: float = 43.0       # from the seasonal clear-day envelope of R1 PAR
    longitude: float = 2.0       # from the morning/afternoon split of clear-day R1 PAR
    axis_azimuth: float = 180.0  # N-S axis (logged angles: negative in the morning)
    max_angle: float = 50.0      # rotation limit, fitted to the logged 12 h mean angles
    gcr: float = 0.45            # ground coverage ratio used for backtracking / row shading (same fit)
    gcr_light: float = 0.30      # effective coverage seen by the under-panel PAR sensors (fit to transmission)
    albedo: float = 0.20         # ground reflectance for the plane-of-array model
    par_per_wm2: float = 2.06    # umol ePAR per J of global irradiance (fit to the POA pyranometer)
    max_clear_sky_index: float = 1.2  # cap on bucket clear-sky index (partial buckets slip past QC)

    def with_(self, **changes) -> "Site":
        return replace(self, **changes)


class TrackerSimulator:
    """Solar geometry for a period, computed once; strategies and light levels are cheap to vary."""

    def __init__(self, start, end, site: Site = Site(), step: str = "10min"):
        self.site = site
        self.times = pd.date_range(pd.Timestamp(start).floor("D"), pd.Timestamp(end).ceil("D"),
                                   freq=step, tz="UTC", inclusive="left")
        self.bucket = self.times.floor("12h")
        # each step stands for [t, t + step): evaluate the sun at the middle of the interval, otherwise
        # the modelled day runs half a step late (5 min at 10-min steps, ~1.2 deg of longitude)
        sp = pvlib.solarposition.get_solarposition(self.times + pd.Timedelta(step) / 2, site.latitude,
                                                   site.longitude, method="nrel_numpy")
        self.zenith = sp["apparent_zenith"].to_numpy()
        self.azimuth = sp["azimuth"].to_numpy()
        self.up = self.zenith < 90.0
        # signed sun angle in the plane perpendicular to the axis (the "true-tracking" angle)
        self.sun_angle = np.where(self.up, pvlib.shading.projected_solar_zenith_angle(
            self.zenith, self.azimuth, 0.0, site.axis_azimuth), 0.0)
        cs = pvlib.clearsky.simplified_solis(90.0 - sp["apparent_zenith"])["ghi"]
        self.clear_sky_ghi = np.where(self.up, np.nan_to_num(cs.to_numpy()), 0.0)
        self._angle_cache: dict[float | str, np.ndarray] = {}

    def with_site(self, **changes) -> "TrackerSimulator":
        """Copy that shares the solar geometry but uses different array parameters.

        Location and axis orientation change the sun's path, so they need a new simulator.
        """
        fixed = {"latitude", "longitude", "axis_azimuth"} & changes.keys()
        if fixed:
            raise ValueError(f"{sorted(fixed)} change the solar geometry; build a new TrackerSimulator")
        new = copy.copy(self)
        new.site = self.site.with_(**changes)
        new._angle_cache = {}
        return new

    # ------------------------------------------------------------------ geometry
    def rotation(self, offset: float | str) -> np.ndarray:
        """Tracker angle (deg) per time step for a strategy (offset in deg, or ``"flat"``); 0 at night."""
        if offset in self._angle_cache:
            return self._angle_cache[offset]
        s = self.site
        bt = pvlib.tracking.singleaxis(self.zenith, self.azimuth, axis_azimuth=s.axis_azimuth,
                                       max_angle=s.max_angle, backtrack=True, gcr=s.gcr)["tracker_theta"]
        bt = np.nan_to_num(np.asarray(bt, dtype=float))
        if offset == FLAT:
            theta = np.zeros_like(bt)
        elif offset == 0:
            theta = bt
        else:
            # backtracking and the rotation limit already turn the modules away from the sun
            # by some angle; the strategy turns them at least `offset` away (towards flat and
            # beyond), capped at edge-on (90 deg) and at the rotation limit
            side = np.where(self.sun_angle < 0, -1.0, 1.0)
            away = np.minimum(np.maximum(np.abs(bt - self.sun_angle), offset), 90.0)
            theta = np.clip(self.sun_angle - side * away, -s.max_angle, s.max_angle)
        theta = np.where(self.up, theta, 0.0)
        self._angle_cache[offset] = theta
        return theta

    # ------------------------------------------------------------------ irradiance
    def clear_sky_par(self) -> pd.Series:
        """Open-field ePAR each 12 h bucket would get under a clear sky (bucket mean, umol/m2/s)."""
        cs = pd.Series(self.clear_sky_ghi * self.site.par_per_wm2, index=self.times)
        return cs.groupby(self.bucket).mean().rename_axis("time")

    def irradiance_profile(self, open_par_12h: pd.Series) -> pd.DataFrame:
        """Per-step GHI, DNI, DHI (W/m2) reconstructed from 12 h mean open-field ePAR."""
        s = self.site
        cs_b = pd.Series(self.clear_sky_ghi, index=self.times).groupby(self.bucket).mean()
        ghi_b = (open_par_12h / s.par_per_wm2).reindex(cs_b.index)
        k = (ghi_b / cs_b).where(cs_b > 1.0).clip(0, s.max_clear_sky_index)
        ghi = self.clear_sky_ghi * k.reindex(self.bucket).to_numpy()
        valid = ~np.isnan(ghi)
        ghi0 = np.nan_to_num(ghi)
        erbs = pvlib.irradiance.erbs(ghi0, self.zenith, self.times.day_of_year)
        dni = np.where(self.up, np.nan_to_num(np.asarray(erbs["dni"], dtype=float)), 0.0)
        dhi = np.where(self.up, np.nan_to_num(np.asarray(erbs["dhi"], dtype=float)), 0.0)
        return pd.DataFrame({"ghi": ghi0, "dni": dni, "dhi": dhi, "valid": valid}, index=self.times)

    def flows(self, theta: np.ndarray, irr: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
        """Plane-of-array irradiance and bed-average ground irradiance (W/m2) per step."""
        s = self.site
        ghi, dni, dhi = irr["ghi"].to_numpy(), irr["dni"].to_numpy(), irr["dhi"].to_numpy()
        tilt = np.abs(theta)
        cos_tilt = np.cos(np.radians(tilt))

        # modules: beam (minus row-to-row shading), isotropic sky diffuse, ground-reflected
        row_shade = row_shaded_fraction(theta, self.sun_angle, s.gcr)
        surface_azimuth = np.where(theta < 0, s.axis_azimuth - 90.0, s.axis_azimuth + 90.0)
        aoi = pvlib.irradiance.aoi(tilt, surface_azimuth, self.zenith, self.azimuth)
        beam = dni * np.clip(np.cos(np.radians(aoi)), 0.0, None) * (1.0 - row_shade)
        poa = beam + dhi * (1 + cos_tilt) / 2 + ghi * s.albedo * (1 - cos_tilt) / 2

        # ground: beam passes where the rows' shadows do not fall; the rows intercept their
        # share of sky diffuse
        cos_z = np.cos(np.radians(np.minimum(self.zenith, 89.9)))
        shadow = ground_shadow_fraction(theta, self.sun_angle, s.gcr_light)
        ground = dni * cos_z * (1.0 - shadow) + dhi * (1.0 - s.gcr_light * (1 + cos_tilt) / 2)
        return np.where(self.up, poa, 0.0), np.where(self.up, ground, 0.0)

    # ------------------------------------------------------------------ main entry point
    def simulate(self, open_par_12h: pd.Series, strategies: dict[str, float | str] | None = None) -> pd.DataFrame:
        """Per-bucket outcome of each strategy.

        Returns a frame indexed by bucket start (UTC) with column MultiIndex (quantity, strategy):

        * ``angle``    mean tracker angle over the bucket (deg; night counted as 0)
        * ``poa``      mean plane-of-array irradiance on the modules (W/m2) - energy proxy
        * ``crop_par`` mean ePAR reaching the crop bed (umol/m2/s)

        plus single columns ``open_par`` (measured), ``clear_sky_par`` and ``clear_sky_index``.
        Buckets without open-field light are NaN (angles are still given).
        """
        strategies = STRATEGIES if strategies is None else strategies
        s = self.site
        open_par_12h = open_par_12h.copy()
        open_par_12h.index = open_par_12h.index.tz_convert("UTC")
        irr = self.irradiance_profile(open_par_12h)
        missing = ~irr["valid"].groupby(self.bucket).all()

        cols = {}
        for name, offset in strategies.items():
            theta = self.rotation(offset)
            poa, ground = self.flows(theta, irr)
            frame = pd.DataFrame({"angle": theta, "poa": poa, "crop_par": ground * s.par_per_wm2},
                                 index=self.times).groupby(self.bucket).mean()
            frame.loc[missing, ["poa", "crop_par"]] = np.nan
            for q in frame.columns:
                cols[(q, name)] = frame[q]
        out = pd.DataFrame(cols)
        out.columns = pd.MultiIndex.from_tuples(out.columns, names=["quantity", "strategy"])
        cs_par = self.clear_sky_par()
        out[("open_par", "")] = open_par_12h.reindex(out.index)
        out[("clear_sky_par", "")] = cs_par
        out[("clear_sky_index", "")] = out[("open_par", "")] / cs_par.where(cs_par > 1.0)
        out.index.name = "time"
        return out

    def day_profile(self, day, strategies: dict[str, float | str] | None = None) -> pd.DataFrame:
        """Tracker angle per time step on one day for each strategy (for plots and setpoint export)."""
        strategies = STRATEGIES if strategies is None else strategies
        frame = pd.DataFrame({k: self.rotation(v) for k, v in strategies.items()}, index=self.times)
        return frame.loc[str(pd.Timestamp(day).date())]


# ---------------------------------------------------------------------- calibration helpers
def fleet_angle(d12: pd.DataFrame, tolerance: float = 1.0) -> pd.Series:
    """Median logged tracker angle, only where all ten trackers agree (single-schedule operation)."""
    trk = d12.filter(regex=r"^TRK_M\d+_angle$")
    med = trk.median(axis=1)
    agree = trk.notna().all(axis=1) & trk.sub(med, axis=0).abs().max(axis=1).lt(tolerance)
    return med[agree]


def angle_fit(sim: TrackerSimulator, observed: pd.Series) -> pd.Series:
    """12 h mean angle of the ``track`` strategy minus the logged fleet angle."""
    theta = pd.Series(sim.rotation(0.0), index=sim.times).groupby(sim.bucket).mean()
    return (theta.reindex(observed.index) - observed).dropna()


def _total_ratio(simulated: pd.Series, measured: pd.Series) -> float:
    both = pd.concat([simulated, measured], axis=1, sort=True).dropna()
    return both.iloc[:, 0].sum() / both.iloc[:, 1].sum()


def calibrate_par_per_wm2(sim: TrackerSimulator, open_par: pd.Series, measured_poa: pd.Series,
                          lo: float = 1.5, hi: float = 2.8) -> float:
    """umol ePAR per J such that simulated ``track`` POA matches the pyranometer in total."""
    from scipy.optimize import brentq

    def gap(c):
        poa = sim.with_site(par_per_wm2=c).simulate(open_par, {"track": 0.0})[("poa", "track")]
        return _total_ratio(poa, measured_poa) - 1.0

    return brentq(gap, lo, hi, xtol=1e-3)


def calibrate_gcr_light(sim: TrackerSimulator, open_par: pd.Series, under_par: pd.Series,
                        lo: float = 0.05, hi: float = 0.8) -> float:
    """Effective coverage such that simulated ``track`` crop light matches the under-panel sensors."""
    from scipy.optimize import brentq

    def gap(g):
        crop = sim.with_site(gcr_light=g).simulate(open_par, {"track": 0.0})[("crop_par", "track")]
        return _total_ratio(crop, under_par) - 1.0

    return brentq(gap, lo, hi, xtol=1e-3)
