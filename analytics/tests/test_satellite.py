"""Pass predictor: frames, pass finding, horizon mask, CelesTrak fetch, `passes` CLI.

All elements are synthetic (no real OMM is committed; docs/data-sources.md).
"""

import io
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import numpy as np
import pytest
from sgp4.api import jday

from meshtwin_analytics import cli, satellite
from meshtwin_analytics.geo import EARTH_RADIUS_KM, haversine_km
from meshtwin_analytics.propagation import K_FACTOR
from meshtwin_analytics.terrain import FlatTerrain, GridTerrain

EPOCH = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
NORAD = 99001
ALT_KM = 500.0
RAAN = 100.0


def _omm(norad: int = NORAD) -> dict[str, Any]:
    """A near-circular 500 km orbit, at its ascending node (lat 0) at EPOCH."""
    mu = 398600.8  # km^3/s^2, WGS-72: the constant sgp4's default gravity model uses
    a = 6378.135 + ALT_KM  # WGS-72 equatorial radius
    rev_per_day = math.sqrt(mu / a**3) * 86400 / (2 * math.pi)
    return {
        "OBJECT_NAME": "TESTSAT",
        "OBJECT_ID": "2026-001A",
        "EPOCH": "2026-12-01T12:00:00.000000",
        "MEAN_MOTION": rev_per_day,
        "ECCENTRICITY": 0.0001,
        "INCLINATION": 51.6,
        "RA_OF_ASC_NODE": RAAN,
        "ARG_OF_PERICENTER": 0.0,
        "MEAN_ANOMALY": 0.0,
        "EPHEMERIS_TYPE": 0,
        "CLASSIFICATION_TYPE": "U",
        "NORAD_CAT_ID": norad,
        "ELEMENT_SET_NO": 999,
        "REV_AT_EPOCH": 1,
        "BSTAR": 0.0,
        "MEAN_MOTION_DOT": 0.0,
        "MEAN_MOTION_DDOT": 0.0,
    }


def _overhead_lon() -> float:
    """The longitude under the ascending node at EPOCH: RAAN minus GMST."""
    jd, fr = jday(2026, 12, 1, 12, 0, 0.0)
    gmst = math.degrees(satellite.gmst_rad(np.array([jd]), np.array([fr]))[0])
    return (RAAN - gmst + 180) % 360 - 180


def _overhead_passes(
    mask: np.ndarray[Any, Any] | None = None, start_s: float = -600, duration_s: float = 1200
) -> list[satellite.Pass]:
    """Passes in [EPOCH + start_s, + duration_s]; the default window holds the whole pass."""
    station = satellite.Station(0.0, _overhead_lon(), 0.0)
    start = EPOCH + timedelta(seconds=start_s)
    look = satellite.look_fn(satellite.satrec(_omm()), start, station)
    return satellite.find_passes(look, duration_s, mask)


def test_gmst_matches_vallado_example_3_5() -> None:
    # Vallado, Fundamentals of Astrodynamics and Applications, 4th ed., Example 3-5.
    jd, fr = jday(1992, 8, 20, 12, 14, 0.0)
    gmst = math.degrees(satellite.gmst_rad(np.array([jd]), np.array([fr]))[0])
    assert gmst == pytest.approx(152.578787810, abs=1e-6)


def test_overhead_pass() -> None:
    passes = _overhead_passes()
    assert len(passes) == 1
    p = passes[0]
    assert not p.partial
    assert p.max_elevation_deg > 89.0
    assert abs(p.min_range_km - ALT_KM) < 5.0
    assert abs(p.peak_s - 600) < 10  # the node is crossed at EPOCH, 600 s into the window
    assert abs((p.peak_s - p.rise_s) - (p.set_s - p.peak_s)) < 5.0
    # 500 km circular: ~12 minutes horizon to horizon.
    assert 600 < p.set_s - p.rise_s < 840
    # No mask: the visible part is the whole pass.
    assert p.visible == [(p.rise_s, p.set_s)]


def test_mask_shortens_and_hides_pass() -> None:
    low = _overhead_passes(np.full(360, 10.0))[0]
    (vs, ve) = low.visible[0]
    assert low.rise_s + 60 < vs < low.peak_s < ve < low.set_s - 60
    hidden = _overhead_passes(np.full(360, 90.0))  # peaks below the mask everywhere
    assert len(hidden) == 1  # still a geometric pass...
    assert hidden[0].visible == []  # ...but never visible


def test_azimuth_convention() -> None:
    # On the equator at lon 0: up = +x, east = +y, north = +z (Earth-fixed).
    station = satellite.Station(0.0, 0.0, 0.0)
    base = satellite.geodetic_to_ecef(0.0, 0.0, 0.0)
    offsets = np.array([[0, 0, 100], [0, 100, 0], [0, 0, -100], [0, -100, 0], [100, 0, 0]])
    az, el, rng = satellite.look_angles(base + offsets, station)
    np.testing.assert_allclose(az[:4], [0, 90, 180, 270], atol=1e-9)  # N, E, S, W
    np.testing.assert_allclose(el, [0, 0, 0, 0, 90], atol=1e-9)
    np.testing.assert_allclose(rng, 100, atol=1e-9)


def test_east_mask_hides_only_the_eastern_part() -> None:
    # Ascending at 51.6 deg the satellite rises in the south-west and sets in the north-east.
    p = _overhead_passes()[0]
    station = satellite.Station(0.0, _overhead_lon(), 0.0)
    look = satellite.look_fn(satellite.satrec(_omm()), EPOCH - timedelta(minutes=10), station)
    az_rise, az_set = look(np.array([p.rise_s + 30, p.set_s - 30]))[0]
    assert 180 < az_rise < 270 and 0 < az_set < 90

    mask = np.zeros(360)
    mask[1:180] = 30.0  # east half blocked up to 30 deg
    (vis,) = _overhead_passes(mask)[0].visible
    assert vis[0] == pytest.approx(p.rise_s, abs=1)  # rises in the clear west
    assert p.peak_s < vis[1] < p.set_s - 60  # hidden behind the east mask before setting


def test_partial_flag_at_window_edges() -> None:
    (whole,) = _overhead_passes()
    assert not whole.partial
    (cut_start,) = _overhead_passes(start_s=0)  # window opens at the peak
    assert cut_start.partial and cut_start.rise_s == 0
    (cut_end,) = _overhead_passes(duration_s=600)  # window closes at the peak
    assert cut_end.partial and cut_end.set_s == 600


def test_flat_terrain_mask_below_zero() -> None:
    mask = satellite.horizon_mask(FlatTerrain(), 47.6, -122.3, 2.0)
    assert mask.shape == (360,)
    assert np.all(mask <= 0)


# At 40 km the k=4/3 drop is ~94 m, 0.13 deg of angle: a missing curvature term fails 0.02.
@pytest.mark.parametrize(("km", "tol_deg"), [(10, 0.1), (40, 0.02)])
def test_ridge_mask_angle_with_curvature(km: float, tol_deg: float) -> None:
    lat, lon = 47.0, -122.0
    west, step = -122.1, 0.002
    edge_col = round((lon + km / (111.195 * math.cos(math.radians(lat))) - west) / step)
    lon_edge = west + edge_col * step
    z = np.zeros((101, 401))
    z[:, edge_col:] = 500.0  # a plateau starting `km` east of the station
    terrain = GridTerrain(z, north=47.1, west=west, dlat=step, dlon=step)

    mask = satellite.horizon_mask(terrain, lat, lon, 2.0, max_km=km + 10)

    d = haversine_km(lat, lon, lat, lon_edge) * 1000
    drop = d**2 / (2 * K_FACTOR * EARTH_RADIUS_KM * 1000)
    expected = math.degrees(math.atan2(500 - drop - 2, d))
    assert mask[90] == pytest.approx(expected, abs=tol_deg)
    assert mask[270] <= 0  # nothing to the west


# --- fetch -----------------------------------------------------------------------------------


class _Response(io.BytesIO):
    status = 200
    url = f"https://celestrak.org/NORAD/elements/gp.php?CATNR={NORAD}&FORMAT=JSON"

    def geturl(self) -> str:
        return self.url


def _body(norad: int = NORAD) -> bytes:
    return json.dumps([_omm(norad)]).encode()


def test_fresh_cache_makes_no_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / f"{NORAD}.json").write_bytes(_body())

    def no_network(req: urllib.request.Request, timeout: float) -> _Response:
        raise AssertionError("fetched despite a fresh cache")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    got = satellite.fetch_omm([NORAD], tmp_path, now=time.time() + 3600)
    assert got[NORAD]["NORAD_CAT_ID"] == NORAD


def test_stale_cache_fetches_by_catnr_from_org(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / f"{NORAD}.json"
    path.write_bytes(b"old")
    os.utime(path, (time.time() - 3 * 3600, time.time() - 3 * 3600))
    urls: list[str] = []

    def urlopen(req: urllib.request.Request, timeout: float) -> _Response:
        urls.append(req.full_url)
        return _Response(_body())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    satellite.fetch_omm([NORAD], tmp_path)
    assert len(urls) == 1
    u = urlparse(urls[0])
    assert (u.scheme, u.hostname, u.path) == ("https", "celestrak.org", "/NORAD/elements/gp.php")
    assert parse_qs(u.query) == {"CATNR": [str(NORAD)], "FORMAT": ["JSON"]}
    assert json.loads(path.read_bytes())[0]["NORAD_CAT_ID"] == NORAD


def test_non_200_stops_without_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def urlopen(req: urllib.request.Request, timeout: float) -> _Response:
        nonlocal calls
        calls += 1
        raise urllib.error.HTTPError(req.full_url, 503, "busy", Message(), None)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(RuntimeError, match="HTTP 503"):
        satellite.fetch_omm([NORAD, NORAD + 1], tmp_path)
    assert calls == 1  # no retry, and the second id is not tried
    assert not (tmp_path / f"{NORAD}.json").exists()


def test_bad_json_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout: _Response(b"No GP data found")
    )
    with pytest.raises(RuntimeError, match="not JSON"):
        satellite.fetch_omm([NORAD], tmp_path)
    assert list(tmp_path.glob("*.json")) == []


# --- CLI ----------------------------------------------------------------------------------------


def _cached_omm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh OMM cache, and no network."""
    omm_dir = tmp_path / "omm"
    omm_dir.mkdir()
    (omm_dir / f"{NORAD}.json").write_bytes(_body())

    def no_network(req: urllib.request.Request, timeout: float) -> _Response:
        raise AssertionError("fetched despite a fresh cache")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    return omm_dir


def _passes_argv(omm_dir: Path, out: Path, *extra: str) -> list[str]:
    start = EPOCH - timedelta(minutes=10)
    return [
        "passes", "--region", "MCO", "--norad", str(NORAD), "--start", start.isoformat(),
        "--hours", "0.5", "--omm-dir", str(omm_dir), "--out", str(out), *extra,
    ]  # fmt: skip


def _summary(out: Path) -> Path:
    return out / "summaries" / "region=MCO" / "passes.json"


def _on_grid(v: object) -> bool:
    """A float on the 0.01 grid, written with at most two decimals (privacy rule 1)."""
    return isinstance(v, float) and len(repr(v).split(".")[-1]) <= 2


def test_cli_passes_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    omm_dir = _cached_omm(tmp_path, monkeypatch)

    def run(lat: float, lon: float, out: Path) -> tuple[str, str]:
        argv = _passes_argv(omm_dir, out, "--lat", repr(lat), "--lon", repr(lon))
        assert cli.main(argv) == 0
        return _summary(out).read_text(), capsys.readouterr().out

    lat, lon = 0.0031415, _overhead_lon()
    text, stdout = run(lat, lon, tmp_path / "a")
    doc = json.loads(text)
    # Only summaries/region=MCO/passes.json is written (no old <out>/passes.json).
    assert [p for p in (tmp_path / "a").rglob("*") if p.is_file()] == [_summary(tmp_path / "a")]

    # Two exact points ~0.5 km apart in the same ~1 km cell: byte-identical output (apart from
    # generated_at), so nothing in it is a function of the exact position.
    lat_b, lon_b = 0.0004, round(lon, 2) + 0.0042
    assert (round(lat_b, 2), round(lon_b, 2)) == (round(lat, 2), round(lon, 2))
    assert (lat_b, lon_b) != (lat, lon)
    text_b, _ = run(lat_b, lon_b, tmp_path / "b")

    def without_generated_at(t: str) -> str:
        return re.sub(r'"generated_at": "[^"]*"', "", t)

    assert without_generated_at(text_b) == without_generated_at(text)

    # Every key of the contract example (docs/api-contract.md, passes), with its type.
    assert list(doc) == ["meta", "station", "method", "satellites"]
    meta = doc["meta"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", meta["generated_at"])
    assert meta == {
        "schema_version": 1,
        "region": "MCO",
        "generated_at": meta["generated_at"],
        "window": {"from": "2026-12-01T11:50:00Z", "to": "2026-12-01T12:20:00Z"},
        "source": "passes-job",
    }
    assert doc["station"] == {
        "location": {"lat": round(lat, 2), "lon": round(lon, 2), "grid_deg": 0.01},
        "antenna_agl_m": 2.0,
    }
    loc = doc["station"]["location"]
    assert _on_grid(loc["lat"]) and _on_grid(loc["lon"])
    method = doc["method"]
    assert list(method) == ["model", "terrain", "freq_mhz", "min_elevation_deg", "horizon_mask_deg"]
    assert method["model"] == "SGP4" and method["terrain"] == cli.FLAT
    assert isinstance(method["freq_mhz"], float) and isinstance(method["min_elevation_deg"], float)
    assert list(method["horizon_mask_deg"]) == ["min", "max", "mean", "max_km"]
    assert all(isinstance(v, float) for v in method["horizon_mask_deg"].values())
    # Privacy: no exact coordinate (to 3+ decimals) in the file or on stdout.
    for raw in (lat, lon):
        for s in (repr(raw), f"{raw:.4f}", f"{raw:.3f}"):
            assert s not in text and s not in stdout

    (sat,) = doc["satellites"]
    assert list(sat) == [
        "norad_id", "name", "element_epoch", "element_age_hours", "stale", "passes",
    ]  # fmt: skip
    assert sat["norad_id"] == NORAD and sat["name"] == "TESTSAT"
    assert sat["element_epoch"] == "2026-12-01T12:00:00Z"
    assert isinstance(sat["element_age_hours"], float) and sat["stale"] is False
    assert "MEAN_MOTION" not in text and "BSTAR" not in text  # no raw elements
    (p,) = sat["passes"]
    assert list(p) == [
        "rise", "peak", "set", "duration_s", "max_elevation_deg", "peak_azimuth_deg",
        "min_range_km", "fspl_db_at_min_range", "visible", "partial",
    ]  # fmt: skip
    assert p["rise"] <= p["peak"] <= p["set"]
    assert all(isinstance(p[k], int) for k in ("duration_s", "min_range_km"))
    floats = ("max_elevation_deg", "peak_azimuth_deg", "fspl_db_at_min_range")
    assert all(isinstance(p[k], float) for k in floats)
    assert isinstance(p["partial"], bool)
    assert list(p["visible"]) == ["start", "end", "duration_s"]
    assert p["rise"] <= p["visible"]["start"] <= p["visible"]["end"] <= p["set"]
    assert p["max_elevation_deg"] > 88
    assert p["visible"]["duration_s"] == pytest.approx(p["duration_s"], abs=1)
    # 500 km at 436 MHz: 20log10(500) + 20log10(436) + 32.44 = 139.2 dB
    assert p["fspl_db_at_min_range"] == pytest.approx(139.2, abs=0.2)


def test_redirect_off_celestrak_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    r = _Response(_body())
    r.url = "https://celestrak.com/NORAD/elements/gp.php?CATNR=99001&FORMAT=JSON"
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: r)
    with pytest.raises(RuntimeError, match="redirected"):
        satellite.fetch_omm([NORAD], tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_timeout_stops_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def urlopen(req: urllib.request.Request, timeout: float) -> _Response:
        raise TimeoutError("read timed out")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(RuntimeError, match="failed: read timed out; stopping"):
        satellite.fetch_omm([NORAD], tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_cli_passes_station_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    omm_dir = _cached_omm(tmp_path, monkeypatch)
    lat, lon = 0.0031415, _overhead_lon()
    monkeypatch.setenv("STATION_LAT", repr(lat))
    monkeypatch.setenv("STATION_LON", repr(lon))
    assert cli.main(_passes_argv(omm_dir, tmp_path / "env")) == 0
    loc = json.loads(_summary(tmp_path / "env").read_text())["station"]["location"]
    assert loc == {"lat": round(lat, 2), "lon": round(lon, 2), "grid_deg": 0.01}

    # The flags win over the env.
    assert (
        cli.main(_passes_argv(omm_dir, tmp_path / "flag", "--lat", "28.5", "--lon", "-81.4")) == 0
    )
    loc = json.loads(_summary(tmp_path / "flag").read_text())["station"]["location"]
    assert loc == {"lat": 28.5, "lon": -81.4, "grid_deg": 0.01}


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({}, "station location missing: pass --lat/--lon or set STATION_LAT"),
        ({"STATION_LAT": "1.5"}, "station location missing: pass --lat/--lon or set STATION_LON"),
        ({"STATION_LAT": "12.3456x", "STATION_LON": "2"}, "STATION_LAT is not a number"),
        ({"STATION_LAT": "91", "STATION_LON": "2"}, "station latitude/longitude out of range"),
    ],
)
def test_cli_passes_station_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str], message: str
) -> None:
    omm_dir = _cached_omm(tmp_path, monkeypatch)
    monkeypatch.delenv("STATION_LAT", raising=False)
    monkeypatch.delenv("STATION_LON", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(SystemExit) as e:
        cli.main(_passes_argv(omm_dir, tmp_path / "out"))
    assert e.value.code == message  # one line, and never the value itself
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("bad", ["", "M", "../x", "MC/O", "a:b", "TOOLONGXX", "MČO", None])
def test_cli_passes_region_validated(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad: str | None
) -> None:
    argv = _passes_argv(tmp_path, tmp_path / "out", "--lat", "1", "--lon", "2")
    i = argv.index("--region")
    if bad is None:
        del argv[i : i + 2]  # required
    else:
        argv[i + 1] = bad
    with pytest.raises(SystemExit) as e:
        cli.main(argv)
    assert e.value.code == 2
    assert ("region must be" if bad is not None else "--region") in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_cli_passes_fetch_failure_is_one_line_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def urlopen(req: urllib.request.Request, timeout: float) -> _Response:
        raise urllib.error.HTTPError(req.full_url, 503, "busy", Message(), None)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    argv = _passes_argv(tmp_path / "omm", tmp_path / "out", "--lat", "1", "--lon", "2")
    with pytest.raises(SystemExit) as e:
        cli.main(argv)
    # A str code: Python prints it to stderr as one line and exits 1, without a traceback.
    assert isinstance(e.value.code, str) and "\n" not in e.value.code
    assert "HTTP 503" in e.value.code
    assert not (tmp_path / "out").exists()
