"""Satellite pass prediction for one ground station (Satellite Phase A, docs/plan.md item 4).

Orbit: CelesTrak OMM -> sgp4 (Vallado's reference SGP4) -> position in TEME. TEME -> Earth-fixed
by rotating about z by GMST (IAU-82); polar motion is ignored (< 20 m) and UT1 is taken as UTC
(|UT1 - UTC| < 0.9 s, under 0.5 km along track). Earth-fixed -> the station's azimuth, elevation
and slant range (WGS-84 geodetic station). Passes are found by sampling and refined by bisection.

The maths is pure (numpy in, numpy out); `fetch_omm` is the one function that touches the network.
"""

import json
import logging
import math
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from sgp4 import omm
from sgp4.api import Satrec, jday

from .geo import EARTH_RADIUS_KM
from .propagation import K_FACTOR, PROFILE_STEP_M
from .terrain import Array, Terrain

log = logging.getLogger(__name__)

# WGS-84 ellipsoid: NIMA TR8350.2 (3rd ed.) Table 3.1.
WGS84_A_KM = 6378.137
WGS84_F = 1 / 298.257223563
WGS84_E2 = WGS84_F * (2 - WGS84_F)

SAMPLE_STEP_S = 10.0  # a LEO pass lasts minutes; 10 s samples find every pass above ~0.5 deg
BISECT_TOL_S = 1.0  # rise/set refined until the bracket is <= 1 s
PEAK_ITERATIONS = 25  # ternary search: (2/3)^25 of a 20 s bracket ~ 0.01 s
DEFAULT_MASK_MAX_KM = (
    50.0  # terrain beyond 50 km rarely tops the mask; keeps the DEM box to 4 tiles
)
STALE_AFTER_H = 72.0  # TLE/OMM error grows ~1-3 km/day: older elements are flagged

# CelesTrak politeness rules: docs/data-sources.md. .org only, by CATNR only, cache 2 h, no retry.
CELESTRAK_HOST = "celestrak.org"
CELESTRAK_URL = "https://" + CELESTRAK_HOST + "/NORAD/elements/gp.php?CATNR={catnr}&FORMAT=JSON"
CACHE_MAX_AGE_S = 2 * 3600
FETCH_TIMEOUT_S = 30
USER_AGENT = "meshtwin-analytics/0.1 (pass predictor)"

Look = Callable[[Array], tuple[Array, Array, Array]]
"""seconds since window start -> (azimuth deg, elevation deg, slant range km)."""


@dataclass(frozen=True)
class Station:
    lat: float
    lon: float
    height_m: float  # above the ellipsoid: ground elevation + antenna AGL


@dataclass(frozen=True)
class Pass:
    """One geometric pass (elevation > 0), times in seconds since the window start."""

    rise_s: float
    set_s: float
    peak_s: float
    max_elevation_deg: float
    peak_azimuth_deg: float
    min_range_km: float
    visible: list[tuple[float, float]]  # parts above the terrain mask, inside [rise, set]
    partial: bool  # cut by the window start or end: rise/set are the window edge


# --- frames ---------------------------------------------------------------------------------


def gmst_rad(jd: Array, fr: Array) -> Array:
    """Greenwich mean sidereal time (IAU-82) for the Julian date jd + fr (UT1).

    Vallado, Fundamentals of Astrodynamics and Applications, 4th ed., Eq. 3-47:
    theta = 67310.54841 s + (876600 h + 8640184.812866 s) T + 0.093104 T^2 - 6.2e-6 T^3,
    T = Julian centuries of UT1 since J2000. Same as sgp4.propagation.gstime, vectorised.
    jd and fr are kept apart until here so T keeps full precision.
    """
    t = ((jd - 2451545.0) + fr) / 36525.0
    sec = 67310.54841 + (876600.0 * 3600 + 8640184.812866) * t + 0.093104 * t**2 - 6.2e-6 * t**3
    result: Array = np.radians(np.mod(sec / 240.0, 360.0))  # 240 s of time per degree
    return result


def teme_to_ecef(r_teme: Array, gmst: Array) -> Array:
    """Rotate TEME positions (n, 3) about z by GMST into Earth-fixed (PEF, polar motion ignored).

    Vallado et al., "Revisiting Spacetrack Report #3", AIAA 2006-6753, Sec. on TEME:
    r_PEF = ROT3(GMST) r_TEME.
    """
    c, s = np.cos(gmst), np.sin(gmst)
    x, y, z = r_teme[:, 0], r_teme[:, 1], r_teme[:, 2]
    return np.stack([c * x + s * y, -s * x + c * y, z], axis=1)


def geodetic_to_ecef(lat: float, lon: float, height_m: float) -> Array:
    """WGS-84 geodetic -> Earth-fixed km (NIMA TR8350.2 Eq. 4-14)."""
    phi, lam = math.radians(lat), math.radians(lon)
    n = WGS84_A_KM / math.sqrt(1 - WGS84_E2 * math.sin(phi) ** 2)
    h = height_m / 1000
    return np.array(
        [
            (n + h) * math.cos(phi) * math.cos(lam),
            (n + h) * math.cos(phi) * math.sin(lam),
            (n * (1 - WGS84_E2) + h) * math.sin(phi),
        ]
    )


def look_angles(r_ecef: Array, station: Station) -> tuple[Array, Array, Array]:
    """Earth-fixed positions (n, 3) km -> azimuth (deg from north, clockwise), elevation (deg,
    above the station's ellipsoid tangent plane) and slant range (km)."""
    d = r_ecef - geodetic_to_ecef(station.lat, station.lon, station.height_m)
    phi, lam = math.radians(station.lat), math.radians(station.lon)
    sp, cp, sl, cl = math.sin(phi), math.cos(phi), math.sin(lam), math.cos(lam)
    east = -sl * d[:, 0] + cl * d[:, 1]
    north = -sp * cl * d[:, 0] - sp * sl * d[:, 1] + cp * d[:, 2]
    up = cp * cl * d[:, 0] + cp * sl * d[:, 1] + sp * d[:, 2]
    az = np.mod(np.degrees(np.arctan2(east, north)), 360.0)
    el = np.degrees(np.arctan2(up, np.hypot(east, north)))
    return az, el, np.linalg.norm(d, axis=1)


def satrec(fields: dict[str, Any]) -> Any:
    """An sgp4 Satrec from one OMM record (CelesTrak FORMAT=JSON)."""
    sat = Satrec()
    omm.initialize(sat, fields)
    return sat


def look_fn(sat: Any, start: datetime, station: Station) -> Look:
    """The station's view of `sat` as a function of seconds since `start` (UTC)."""
    jd0, fr0 = jday(
        start.year, start.month, start.day, start.hour, start.minute,
        start.second + start.microsecond / 1e6,
    )  # fmt: skip

    def look(t_s: Array) -> tuple[Array, Array, Array]:
        fr = fr0 + np.asarray(t_s, dtype=np.float64) / 86400.0
        jd = np.full_like(fr, jd0)
        err, r, _ = sat.sgp4_array(jd, fr)
        az, el, rng = look_angles(teme_to_ecef(np.asarray(r), gmst_rad(jd, fr)), station)
        # sgp4 error (e.g. decayed orbit): treat as below the horizon rather than fail the run.
        return az, np.where(np.asarray(err) == 0, el, -90.0), rng

    return look


# --- horizon mask -----------------------------------------------------------------------------


def horizon_mask(
    terrain: Terrain,
    lat: float,
    lon: float,
    antenna_agl_m: float,
    az_step_deg: float = 1.0,
    max_km: float = DEFAULT_MASK_MAX_KM,
) -> Array:
    """Per azimuth (0, step, 2*step, ... deg), the highest elevation angle of the terrain.

    Each ray is sampled every 30 m out to max_km along the great circle. A point at ground
    distance d and elevation z is seen at atan((z - d^2/(2kR) - h0) / d), with the same
    k = 4/3 effective-Earth bulge as the propagation model and h0 = ground + antenna AGL.
    Flat terrain gives a mask below 0 everywhere (the horizon dips with height and curvature).
    """
    r_m = EARTH_RADIUS_KM * 1000
    az = np.radians(np.arange(0.0, 360.0, az_step_deg))[:, None]
    d = np.arange(PROFILE_STEP_M, max_km * 1000 + PROFILE_STEP_M / 2, PROFILE_STEP_M)[None, :]
    delta = d / r_m
    p1, l1 = math.radians(lat), math.radians(lon)
    # Destination along a great circle: Williams, Aviation Formulary, "Lat/lon given radial and
    # distance".
    p2 = np.arcsin(math.sin(p1) * np.cos(delta) + math.cos(p1) * np.sin(delta) * np.cos(az))
    l2 = l1 + np.arctan2(
        np.sin(az) * np.sin(delta) * math.cos(p1), np.cos(delta) - math.sin(p1) * np.sin(p2)
    )
    ground = terrain.elevation_m(np.degrees(p2), (np.degrees(l2) + 180) % 360 - 180)
    h0 = float(terrain.elevation_m(np.array(lat), np.array(lon))) + antenna_agl_m
    drop = d**2 / (2 * K_FACTOR * r_m)
    mask: Array = np.degrees(np.arctan2(ground - drop - h0, d)).max(axis=1)
    return mask


# --- pass finder ------------------------------------------------------------------------------


def _bisect(f: Callable[[Array], Array], lo: Array, hi: Array, hi_up: bool) -> Array:
    """Refine all brackets at once until <= BISECT_TOL_S; f(hi) > 0 iff hi_up."""
    while lo.size and np.max(hi - lo) > BISECT_TOL_S:
        mid = (lo + hi) / 2
        same_as_hi = (f(mid) > 0) == hi_up
        lo, hi = np.where(same_as_hi, lo, mid), np.where(same_as_hi, mid, hi)
    return (lo + hi) / 2


def _intervals(
    t: Array, samples: Array, f: Callable[[Array], Array]
) -> list[tuple[float, float, bool]]:
    """Spans where f > 0, from samples of f on t, with each crossing refined by bisection.

    Returns (start, end, cut) where cut means the span touches the first or last sample.
    """
    up = samples > 0
    change = np.diff(up.astype(np.int8))
    rises, sets = np.flatnonzero(change == 1), np.flatnonzero(change == -1)
    starts = list(_bisect(f, t[rises], t[rises + 1], hi_up=True))
    ends = list(_bisect(f, t[sets], t[sets + 1], hi_up=False))
    cut_start, cut_end = bool(up[0]), bool(up[-1])
    if cut_start:
        starts.insert(0, float(t[0]))
    if cut_end:
        ends.append(float(t[-1]))
    n = len(starts)
    return [
        (float(s), float(e), (i == 0 and cut_start) or (i == n - 1 and cut_end))
        for i, (s, e) in enumerate(zip(starts, ends, strict=True))
    ]


def _peaks(look: Look, lo: Array, hi: Array) -> tuple[Array, Array, Array, Array]:
    """Ternary search for the elevation maximum in each [lo, hi] (elevation is unimodal near a
    pass's peak). Returns time, elevation, azimuth, range at the peak."""
    for _ in range(PEAK_ITERATIONS):
        m1, m2 = lo + (hi - lo) / 3, hi - (hi - lo) / 3
        rising = look(m1)[1] < look(m2)[1]
        lo, hi = np.where(rising, m1, lo), np.where(rising, hi, m2)
    t = (lo + hi) / 2
    az, el, rng = look(t)
    return t, el, az, rng


def find_passes(
    look: Look, duration_s: float, mask_deg: Array | None = None, step_s: float = SAMPLE_STEP_S
) -> list[Pass]:
    """Every pass in [0, duration_s]: geometric rise/set (elevation through 0 deg), peak, and
    the visible part (elevation above the terrain mask).

    mask_deg[i] is the mask at azimuth i * 360 / len(mask_deg), interpolated between. Mask
    values below 0 count as 0 (shortcut: a hilltop sees a fraction of a degree below the
    horizon; ignored so the visible part always lies inside the geometric pass).
    """
    t = np.linspace(0.0, duration_s, math.ceil(duration_s / step_s) + 1)
    az, el, rng = look(t)

    def elevation(x: Array) -> Array:
        return look(x)[1]

    def above_mask(x: Array) -> Array:
        a, e, _ = look(x)
        return e - _mask_at(mask_deg, a)

    geometric = _intervals(t, el, elevation)
    visible = _intervals(t, el - _mask_at(mask_deg, az), above_mask)
    if not geometric:
        return []

    # Bracket each peak by the best sample +-1 step, clipped to the pass.
    best = []
    for rise, set_, _ in geometric:
        idx = np.flatnonzero((t >= rise) & (t <= set_))
        best.append(idx[np.argmax(el[idx])])
    best_t = t[np.array(best)]
    lo = np.maximum(best_t - step_s, [g[0] for g in geometric])
    hi = np.minimum(best_t + step_s, [g[1] for g in geometric])
    peak_t, peak_el, peak_az, peak_rng = _peaks(look, lo, hi)

    passes = []
    for i, (rise, set_, cut) in enumerate(geometric):
        inside = (t >= rise) & (t <= set_)
        passes.append(
            Pass(
                rise_s=rise,
                set_s=set_,
                peak_s=float(peak_t[i]),
                max_elevation_deg=float(peak_el[i]),
                peak_azimuth_deg=float(peak_az[i]),
                min_range_km=float(min(np.min(rng[inside]), peak_rng[i])),
                visible=[(s, e) for s, e, _ in visible if rise <= (s + e) / 2 <= set_],
                partial=cut,
            )
        )
    return passes


def _mask_at(mask_deg: Array | None, az: Array) -> Array:
    if mask_deg is None:
        return np.zeros_like(az)
    grid = np.arange(len(mask_deg)) * 360.0 / len(mask_deg)
    return np.maximum(np.interp(az, grid, mask_deg, period=360.0), 0.0)


# --- CelesTrak fetch (the only I/O here) --------------------------------------------------------


def fetch_omm(
    norad_ids: list[int], cache_dir: Path, now: float | None = None
) -> dict[int, dict[str, Any]]:
    """The OMM record for each NORAD id, from cache_dir or CelesTrak.

    One request per id, only when its cache file is missing or older than 2 h. Any non-200,
    network error or unexpected body raises and stops the run: no retry (CelesTrak usage
    policy; docs/data-sources.md). The cache holds raw elements: keep it out of git and the API.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    now = time.time() if now is None else now
    out = {}
    for n in norad_ids:
        path = cache_dir / f"{n}.json"
        if not path.exists() or now - path.stat().st_mtime >= CACHE_MAX_AGE_S:
            body = _download(n)
            _parse(body, n)  # validate before it replaces a good cache file
            with tempfile.NamedTemporaryFile(dir=cache_dir, suffix=".part", delete=False) as f:
                part = Path(f.name)
                try:
                    f.write(body)
                except BaseException:
                    f.close()
                    part.unlink(missing_ok=True)
                    raise
            os.replace(part, path)
        out[n] = _parse(path.read_bytes(), n)
    return out


def _download(catnr: int) -> bytes:
    url = CELESTRAK_URL.format(catnr=catnr)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_S) as r:
            final = urllib.parse.urlparse(r.geturl())
            status = r.status
            body: bytes = r.read()
    except urllib.error.HTTPError as e:
        status, body = e.code, b""
    except OSError as e:  # URLError, TimeoutError (a read timeout), connection resets
        raise RuntimeError(f"CelesTrak fetch for CATNR {catnr} failed: {e}; stopping") from e
    # urllib follows redirects: refuse a body from anywhere but https://celestrak.org.
    if status == 200 and (final.scheme, final.hostname) != ("https", CELESTRAK_HOST):
        raise RuntimeError(f"CelesTrak fetch for CATNR {catnr} redirected off celestrak.org")
    if status != 200:
        log.error("CelesTrak returned HTTP %s for CATNR %s: stopping, no retry", status, catnr)
        raise RuntimeError(f"CelesTrak returned HTTP {status} for CATNR {catnr}; stopping")
    return body


def _parse(body: bytes, catnr: int) -> dict[str, Any]:
    """The one record for catnr in a CelesTrak JSON body (a list of OMM objects)."""
    try:
        records = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        # An unknown CATNR gets HTTP 200 with a plain-text "No GP data found".
        raise RuntimeError(f"CelesTrak body for CATNR {catnr} is not JSON; stopping") from e
    if not isinstance(records, list):
        records = []
    match = [r for r in records if isinstance(r, dict) and r.get("NORAD_CAT_ID") == catnr]
    if len(match) != 1:
        raise RuntimeError(f"CelesTrak body has no single record for CATNR {catnr}; stopping")
    record: dict[str, Any] = match[0]
    return record
