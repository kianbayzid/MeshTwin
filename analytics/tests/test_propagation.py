"""Propagation physics (pure, synthetic terrain, no network) and the measured side on a fixture."""

import itertools
import math
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from meshtwin_analytics import compare
from meshtwin_analytics.cli import _terrain
from meshtwin_analytics.evaluate import load_truth
from meshtwin_analytics.model import Node
from meshtwin_analytics.pipeline import TopologyRun
from meshtwin_analytics.propagation import (
    FsplDeygout,
    PropagationModel,
    Radio,
    Site,
    deygout_db,
    fspl_db,
    knife_edge_db,
)
from meshtwin_analytics.terrain import FlatTerrain, GridTerrain, mosaic, tile_name, tiles_for_bbox

from .conftest import HASH1

RADIO = Radio()
KM_PER_DEG_LAT = 6371.0 * math.pi / 180


def test_fspl_10km() -> None:
    # 20 log10(10) + 20 log10(910.525) + 32.44 = 20 + 59.1854 + 32.44
    assert fspl_db(10, 910.525) == pytest.approx(111.6254, abs=1e-3)


def test_noise_floor_and_snr_floor() -> None:
    # -174 + 10 log10(62500) + 6
    assert RADIO.noise_floor_dbm == pytest.approx(-120.041, abs=1e-3)
    assert RADIO.snr_floor_db == -7.5


def test_knife_edge() -> None:
    assert knife_edge_db(0) == pytest.approx(6.0, abs=0.05)  # edge exactly on the ray: 6 dB
    assert knife_edge_db(-1) == 0
    vs = np.linspace(-0.78, 5, 200)
    losses = [knife_edge_db(float(v)) for v in vs]
    assert all(b > a for a, b in itertools.pairwise(losses))
    assert losses[0] == pytest.approx(0, abs=0.01)  # continuous at the cut-off


def _north(km: float, h: float) -> tuple[Site, Site]:
    """Two sites km apart along a meridian at 47 N, both h metres above ground."""
    return Site(47.0, -122.0, h), Site(47.0 + km / KM_PER_DEG_LAT, -122.0, h)


def test_flat_short_path_is_clear() -> None:
    p = FsplDeygout(FlatTerrain(), RADIO).predict(*_north(2, 30))
    assert p.distance_km == pytest.approx(2, rel=1e-3)
    assert p.line_of_sight
    assert p.diffraction_loss_db == 0
    assert p.fresnel_clearance > 0.6
    assert p.predicted_snr_db == pytest.approx(
        RADIO.tx_dbm - fspl_db(p.distance_km, RADIO.freq_mhz) - RADIO.noise_floor_dbm
    )


def test_ridge_blocks() -> None:
    # 10 km path, a 200 m east-west ridge at the midpoint, antennas 10 m up on flat ground.
    lats = np.linspace(47.2, 46.9, 301)  # 0.001 deg rows, north first
    z = np.where(np.abs(lats - (47.0 + 5 / KM_PER_DEG_LAT)) < 0.002, 200.0, 0.0)
    grid = GridTerrain(np.repeat(z[:, None], 3, axis=1), 47.2, -122.001, 0.001, 0.001)
    flat = FsplDeygout(FlatTerrain(), RADIO).predict(*_north(10, 10))
    ridge = FsplDeygout(grid, RADIO).predict(*_north(10, 10))
    assert not ridge.line_of_sight
    assert ridge.fresnel_clearance < 0
    assert ridge.diffraction_loss_db > 20
    assert ridge.predicted_snr_db == pytest.approx(
        flat.predicted_snr_db + flat.diffraction_loss_db - ridge.diffraction_loss_db
    )


def test_earth_bulge_blocks_long_low_path() -> None:
    # Bulge at the middle of 60 km: 30e3^2 / (2 * 4/3 * 6371e3) = 53 m, 51 m above the
    # 2 m antennas. First Fresnel radius there: sqrt(0.329 m * 15 km) = 70.3 m, so
    # clearance = -0.725, v = 1.03, J(v) = 14.1 dB: the main edge (the old single-edge result).
    # Deygout adds a side edge on each 30 km half, at its quarter point (15 km from an end):
    # sub-path bulge 15e3^2 / 16.99e6 = 13.24 m minus 1 m (the sub-ray rises from 2 m to 53 m,
    # 27.5 m there, against a global bulge of 39.7 m), h = 12.24 m; v = h sqrt(2 * 30e3 /
    # (0.329 * 15e3 * 15e3)) = 0.348, J = 9.04 dB. Total 14.1 + 2 * 9.04 = 32.2 dB.
    p = FsplDeygout(FlatTerrain(), RADIO).predict(*_north(60, 2))
    assert not p.line_of_sight
    assert p.fresnel_clearance == pytest.approx(-0.725, abs=0.01)
    assert knife_edge_db(-math.sqrt(2) * p.fresnel_clearance) == pytest.approx(14.1, abs=0.1)
    assert p.diffraction_loss_db == pytest.approx(32.2, abs=0.1)


# --- Deygout on hand-made profiles (pure: x in metres, z effective heights) ---------------

WAVELENGTH = 299_792_458.0 / (RADIO.freq_mhz * 1e6)
X10 = np.linspace(0.0, 10_000.0, 11)  # 1 km steps over 10 km


def _v(h: float, d1: float, d2: float) -> float:
    """ITU-R P.526-16 Eq. (26)."""
    return h * math.sqrt(2 * (d1 + d2) / (WAVELENGTH * d1 * d2))


def test_deygout_flat_is_zero() -> None:
    # 30 m masts over 10 km of flat ground: v = -1.48 at the midpoint, the path is clear. The
    # ground at 4 km pokes above the ray from a mast to that midpoint (v = -0.52), which
    # must not count: no main edge, no side edges.
    z = np.zeros(11)
    z[0] = z[-1] = 30.0
    assert deygout_db(X10, z, WAVELENGTH) == 0


def test_deygout_single_ridge_is_the_single_edge() -> None:
    z = np.zeros(11)
    z[0] = z[-1] = 10.0
    z[4] = 100.0
    # Sub-paths: the rays from 10 m to the 100 m top clear the flat ground: no side edges.
    expected = knife_edge_db(_v(90.0, 4000.0, 6000.0))
    assert expected > 20
    assert deygout_db(X10, z, WAVELENGTH) == pytest.approx(expected)


def test_deygout_two_ridges() -> None:
    z = np.zeros(11)
    z[0] = z[-1] = 10.0
    z[3], z[7] = 100.0, 60.0
    v_main = _v(90.0, 3000.0, 7000.0)  # 100 m ridge at 3 km: ray at 10 m
    # Sub-path 3 km (100 m) -> 10 km (10 m): ray at 7 km is 100 - 90 * 4/7 = 48.57 m.
    v_side = _v(60.0 - (100.0 - 90.0 * 4 / 7), 4000.0, 3000.0)
    single = knife_edge_db(v_main)
    total = deygout_db(X10, z, WAVELENGTH)
    assert total > single
    assert total == pytest.approx(single + knife_edge_db(v_side))


def test_deygout_at_least_the_single_edge() -> None:
    """The main edge is the max-v point, so Deygout >= J(v_max) on any profile."""
    rng = np.random.default_rng(7)
    for _ in range(200):
        n = int(rng.integers(3, 60))
        x = np.sort(rng.uniform(0, 30_000, n))
        x[0] = 0.0
        x = np.unique(x)
        z = rng.uniform(0, 200, len(x))
        d1, d2 = x[1:-1] - x[0], x[-1] - x[1:-1]
        ray = z[0] + (z[-1] - z[0]) * d1 / (x[-1] - x[0])
        v = (z[1:-1] - ray) * np.sqrt(2 * (d1 + d2) / (WAVELENGTH * d1 * d2))
        v_max = float(v.max()) if len(v) else -math.inf
        assert deygout_db(x, z, WAVELENGTH) >= knife_edge_db(v_max) - 1e-9


def _plane(lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    result: np.ndarray = 100 + 300 * (lat - 47) - 200 * (lon + 123)
    return result


def test_grid_bilinear_exact_on_plane() -> None:
    lat = 48 - np.arange(11)[:, None] * 0.1
    lon = -123 + np.arange(11)[None, :] * 0.1
    grid = GridTerrain(_plane(lat, lon), 48, -123, 0.1, 0.1)
    rng = np.random.default_rng(1)
    qlat, qlon = rng.uniform(47, 48, 100), rng.uniform(-123, -122, 100)
    np.testing.assert_allclose(grid.elevation_m(qlat, qlon), _plane(qlat, qlon))


def test_mosaic_seams() -> None:
    # 2 x 2 tiles of 4 x 4 pixel-is-point samples; each tile row 0 is its north edge.
    n = 4
    tiles: dict[tuple[int, int], np.ndarray | None] = {}
    for lat0 in (46, 47):
        for lon0 in (-123, -122):
            lat = lat0 + 1 - np.arange(n)[:, None] / n
            lon = lon0 + np.arange(n)[None, :] / n
            tiles[lat0, lon0] = _plane(lat, lon)
    grid = mosaic(tiles)
    assert grid.z.shape == (8, 8)
    assert (grid.north, grid.west) == (48, -123)
    # Points across both seams (lat 47, lon -122) interpolate the plane exactly.
    qlat = np.array([47.0, 47.1, 46.9, 47.6, 46.4])
    qlon = np.array([-122.0, -122.1, -121.9, -122.05, -122.6])
    np.testing.assert_allclose(grid.elevation_m(qlat, qlon), _plane(qlat, qlon))


def test_mosaic_missing_tile_is_sea_level() -> None:
    grid = mosaic({(47, -123): np.full((4, 4), 50.0), (47, -122): None})
    assert grid.elevation_m(np.array([47.5]), np.array([-121.5]))[0] == 0
    assert grid.elevation_m(np.array([47.5]), np.array([-122.6]))[0] == 50


def test_nodata_is_sea_level() -> None:
    grid = GridTerrain(np.array([[-32767.0, np.nan], [10.0, 10.0]]), 1, 0, 1, 1)
    assert grid.z[0, 0] == 0 and grid.z[0, 1] == 0


def test_tile_names() -> None:
    assert tile_name(47, -123) == "Copernicus_DSM_COG_10_N47_00_W123_00_DEM"
    assert tile_name(-5, 7) == "Copernicus_DSM_COG_10_S05_00_E007_00_DEM"
    assert tiles_for_bbox(47.4, -122.4, 47.8, -122.0) == [(47, -123), (47, -122)]


# --- measurement side on the fixture -----------------------------------------------------

# The generator's link SNR is a mean before the radio's ~14 dB clamp (ingest/internal/synth).
RADIO_SNR_CLAMP_DB = 14.0


def test_observed_snr_matches_truth(run_hash1: TopologyRun) -> None:
    """Observed medians recover the generator's true link SNR. This validates the observed
    half of the residuals; the predicted half is validated by the physics tests above.
    (Predicted vs truth disagrees a lot: the generator uses log-distance with exponent
    7.5 and no terrain. The model is not tuned to it.)"""
    truth = {
        frozenset((lk["a"], lk["b"])): min(lk["snr_db"], RADIO_SNR_CLAMP_DB)
        for lk in load_truth(HASH1 / "truth.json")["links"]
    }
    rows = compare.residuals(run_hash1, FsplDeygout(FlatTerrain(), RADIO), RADIO)
    diffs = [
        abs(r.observed_snr_db - truth[key])
        for r in rows
        if (key := frozenset((r.a.upper(), r.b.upper()))) in truth
    ]
    assert len(diffs) >= 0.95 * len(rows) > 50
    assert float(np.median(diffs)) < 0.5  # measured 0.063 dB over 84 of 85 links


def test_unseen_pairs_follow_the_rules(run_hash1: TopologyRun) -> None:
    model: PropagationModel = FsplDeygout(FlatTerrain(), RADIO)
    unseen = compare.unseen_strong(run_hash1, model, RADIO)
    assert 0 < len(unseen) <= compare.MAX_UNSEEN
    snrs = [u.prediction.predicted_snr_db for u in unseen]
    assert snrs == sorted(snrs, reverse=True)
    for u in unseen:
        assert (u.a, u.b) not in run_hash1.evidence.links
        assert run_hash1.graph.nodes[u.a]["relay"] and run_hash1.graph.nodes[u.b]["relay"]
        assert u.prediction.distance_km <= compare.MAX_UNSEEN_DISTANCE_KM
        assert u.prediction.predicted_snr_db >= RADIO.snr_floor_db + compare.STRONG_MARGIN_DB


def test_dem_without_located_nodes_falls_back_to_flat(
    run_hash1: TopologyRun, tmp_path: Path
) -> None:
    """No located node means no box to load tiles for: flat terrain, not a bare ValueError."""
    unlocated = {k: Node(k, n.role) for k, n in run_hash1.nodes.items()}
    terrain, dem = _terrain(replace(run_hash1, nodes=unlocated), tmp_path)
    assert isinstance(terrain, FlatTerrain)
    assert dem == "flat (no DEM)"


# --- published link profiles -------------------------------------------------------------


def _hilly() -> GridTerrain:
    """A tilted plane with a ridge, so any shift in position changes the ground profile."""
    lat = 47.2 - np.arange(301)[:, None] * 0.001
    lon = -122.15 + np.arange(301)[None, :] * 0.001
    z = _plane(lat, lon) + np.where(np.abs(lat - 47.05) < 0.002, 150.0, 0.0)
    return GridTerrain(z, 47.2, -122.15, 0.001, 0.001)


@pytest.mark.parametrize("km", [2, 10, 20])
def test_geometry_is_what_predict_uses(km: float) -> None:
    model = FsplDeygout(_hilly(), RADIO)
    a, b = _north(km, 10)
    g, p = model.geometry(a, b), model.predict(a, b)
    assert (g.line_of_sight, g.fresnel_clearance, g.diffraction_loss_db) == (
        p.line_of_sight,
        p.fresnel_clearance,
        p.diffraction_loss_db,
    )
    assert g.distance_km == p.distance_km
    for arr in (g.bulge_m, g.fresnel_r1_m):
        assert arr[0] == arr[-1] == 0
    capped = model.geometry(a, b, compare.PROFILE_MAX_POINTS)
    assert 3 <= len(capped.ground_m) <= compare.PROFILE_MAX_POINTS


def test_profile_reproduces_predict_on_the_snapped_sites() -> None:
    model = FsplDeygout(_hilly(), RADIO)
    a, b = (
        Node("aa" * 32, "repeater", lat=47.004, lon=-122.0),
        Node("bb" * 32, lat=47.1, lon=-122.0),
    )
    prof = compare.profile(model, a, b, RADIO)
    sa, sb = compare.public_site(a, RADIO), compare.public_site(b, RADIO)
    assert prof is not None and sa is not None and sb is not None
    p = model.predict(sa, sb)
    assert prof["line_of_sight"] == p.line_of_sight
    assert prof["fresnel_clearance"] == round(p.fresnel_clearance, 2)
    assert prof["diffraction_loss_db"] == round(p.diffraction_loss_db, 1)
    assert prof["distance_km"] == compare.public_distance_km(a, b)
    assert (prof["antenna_a_m"], prof["antenna_b_m"]) == (10.0, 2.0)
    n = len(prof["ground_m"])
    assert 2 <= n <= compare.PROFILE_MAX_POINTS
    assert len(prof["bulge_m"]) == len(prof["fresnel_r1_m"]) == n
    for key in ("bulge_m", "fresnel_r1_m"):
        assert prof[key][0] == prof[key][-1] == 0
    assert prof["ground_m"][0] == round(
        float(_hilly().elevation_m(np.array([47.0]), np.array([-122.0]))[0]), 1
    )


def test_profile_never_uses_exact_positions() -> None:
    """Privacy: nodes at different exact positions inside the same two cells publish the
    identical profile, although their exact paths have different ground under them."""
    model = FsplDeygout(_hilly(), RADIO)
    exact1 = Site(47.0012, -121.9961, 2), Site(47.0988, -122.0049, 2)
    exact2 = Site(46.9951, -122.0043, 2), Site(47.1032, -121.9953, 2)

    def nodes(sites: tuple[Site, Site]) -> tuple[Node, Node]:
        return Node("aa" * 32, lat=sites[0].lat, lon=sites[0].lon), Node(
            "bb" * 32, lat=sites[1].lat, lon=sites[1].lon
        )

    p1 = compare.profile(model, *nodes(exact1), RADIO)
    assert p1 is not None and p1 == compare.profile(model, *nodes(exact2), RADIO)
    g1, g2 = (model.geometry(*s, compare.PROFILE_MAX_POINTS) for s in (exact1, exact2))
    assert not np.array_equal(g1.ground_m, g2.ground_m)  # the test has teeth


def test_no_profile_for_same_cell_or_unlocated() -> None:
    model = FsplDeygout(FlatTerrain(), RADIO)
    a = Node("aa" * 32, lat=47.0012, lon=-122.0)
    assert compare.profile(model, a, Node("bb" * 32, lat=47.0031, lon=-122.004), RADIO) is None
    assert compare.profile(model, a, Node("bb" * 32), RADIO) is None


# --- profile shards (docs/api-contract.md "Storage (sharded, Console Phase 6)") ----------


@pytest.mark.parametrize(
    ("a", "b", "shard"),
    [
        ("A1B2C3D4", "9F000000", "9"),
        ("9f000000", "a1b2c3d4", "9"),
        # Raw comparison would pick "B0" ('B' < 'a'); upper-cased, "A0" is smaller.
        ("a0", "B0", "A"),
        ("B0", "a0", "A"),
        ("7f", "e3", "7"),  # 2-char hop-hash placeholders
        ("f0", "fe", "F"),
    ],
)
def test_profile_shard(a: str, b: str, shard: str) -> None:
    assert compare.profile_shard(a, b) == shard


def test_profile_shard_refuses_non_hex() -> None:
    with pytest.raises(ValueError):
        compare.profile_shard("zz", "zy")


def test_shard_profiles_partitions_the_list() -> None:
    ids = ["0a", "1B", "a0", "B0", "c3", "D4", "e5", "Ff", "7f", "e3", "33", "9f"]
    rows = [{"a": a, "b": b, "n": i} for i, (a, b) in enumerate(itertools.combinations(ids, 2))]
    doc = {"meta": {"region": "SEA"}, "model": {"name": "m"}, "params": {"k": 1}, "profiles": rows}
    shards = compare.shard_profiles(doc)
    assert list(shards) == [f"profiles/{s}" for s in "0123456789ABCDEF"]
    assert shards["profiles/2"]["profiles"] == []  # empty shards are still written
    for name, sd in shards.items():
        assert {k: v for k, v in sd.items() if k != "profiles"} == {
            k: v for k, v in doc.items() if k != "profiles"
        }
        assert all(compare.profile_shard(p["a"], p["b"]) == name[-1] for p in sd["profiles"])
    union = [p for sd in shards.values() for p in sd["profiles"]]
    assert sorted(union, key=lambda p: p["n"]) == rows  # each exactly once, nothing lost
    assert doc["profiles"] is rows and len(rows) == 66  # input untouched
