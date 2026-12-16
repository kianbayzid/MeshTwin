"""Command line: `meshtwin-analytics <command> ...` (topology, propagation, placement, evaluate,
fetch-dem, terrain-tiles, passes)."""

import argparse
import json
import logging
import math
import os
import re
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from . import compare, coverage, observers, placement, satellite, terrain_tiles
from .evaluate import evaluate, load_truth
from .geo import EARTH_RADIUS_KM, GRID_DEG, snap
from .load import to_us
from .model import Node
from .output import write_all, write_summaries
from .pipeline import (
    DAY_US,
    DEFAULT_ADVERT_LOOKBACK_US,
    NoReceptionsError,
    StatusRun,
    TopologyRun,
    default_window,
    run_status,
    run_topology,
    status_window,
)
from .propagation import FsplKnifeEdge, Radio, fspl_db
from .storage import output_fs
from .terrain import FlatTerrain, Terrain, fetch_glo30, load_glo30, missing_tiles

log = logging.getLogger(__name__)

FLAT = "flat (no DEM)"
# Placement loads the DEM over the nodes' box plus two cells (candidates reach one cell beyond).
PLACEMENT_DEM_PAD_DEG = 2 * GRID_DEG
# fetch-dem/terrain-tiles --root: pad the nodes' box by this. It must cover what the DEM jobs
# load: placement's 2-cell pad and the coverage grid (1 cell + half a cell of rounding);
# test_box_pad_covers_dem_jobs checks it. 0.05 deg (~5 km) leaves margin.
DEFAULT_PAD_DEG = 0.05

_UNITS_US = {"m": 60_000_000, "h": 3_600_000_000, "d": 86_400_000_000}


def duration_us(text: str) -> int:
    """'24h', '90m', '7d' -> microseconds."""
    m = re.fullmatch(r"(\d+)([mhd])", text.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"duration like 24h, 90m or 7d expected, got {text!r}")
    return int(m.group(1)) * _UNITS_US[m.group(2)]


def iso_us(text: str) -> int:
    """ISO 8601 time -> microseconds; a time without offset is taken as UTC."""
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return to_us(t if t.tzinfo else t.replace(tzinfo=UTC))


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="meshtwin-analytics")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--root", required=True, help="Parquet root: directory or s3://bucket")
        window(sp)

    def box(sp: argparse.ArgumentParser) -> None:
        g = sp.add_mutually_exclusive_group(required=True)
        g.add_argument("--bbox", type=bbox, help="minlat,minlon,maxlat,maxlon")
        g.add_argument(
            "--root",
            help="Parquet root: the box is the region's located nodes (window options as "
            "topology), padded by --pad-deg and snapped outward to 0.1 degree",
        )
        sp.add_argument("--pad-deg", type=float, default=DEFAULT_PAD_DEG, help="default 0.05")
        window(sp)

    def window(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--region", type=region, default="SEA")
        sp.add_argument("--from", dest="frm", type=iso_us, help="window start (ISO 8601)")
        sp.add_argument("--to", type=iso_us, help="window end, exclusive (ISO 8601)")
        sp.add_argument("--window", type=duration_us, default=DAY_US, help="default 24h")
        sp.add_argument(
            "--advert-lookback",
            type=duration_us,
            default=DEFAULT_ADVERT_LOOKBACK_US,
            help="node registry lookback ending at the window end (default 7d; repeaters "
            "flood-advert only every 47 h)",
        )
        sp.add_argument("--min-confidence", type=float, default=0.5)

    t = sub.add_parser("topology", help="infer the link graph and resilience, write results")
    common(t)
    t.add_argument("--out", required=True, help="output root: directory or s3://bucket")
    pr = sub.add_parser("propagation", help="predicted vs observed SNR per link, write results")
    common(pr)
    pr.add_argument("--out", required=True, help="output root: directory or s3://bucket")
    pr.add_argument("--dem-dir", type=Path, help="Copernicus GLO-30 tiles (default: flat terrain)")
    pl = sub.add_parser("placement", help="score grid cells as new repeater sites, write results")
    common(pl)
    pl.add_argument("--out", required=True, help="output root: directory or s3://bucket")
    pl.add_argument("--dem-dir", type=Path, help="Copernicus GLO-30 tiles (default: flat terrain)")
    e = sub.add_parser("evaluate", help="score the inferred graph against truth.json")
    common(e)
    e.add_argument("--truth", required=True)
    f = sub.add_parser("fetch-dem", help="download Copernicus GLO-30 tiles covering a box")
    box(f)
    f.add_argument("--dem-dir", type=Path, required=True)
    tt = sub.add_parser("terrain-tiles", help="Terrain-RGB PNG tiles from GLO-30 for the 3D map")
    box(tt)
    tt.add_argument("--dem-dir", type=Path, required=True)
    tt.add_argument("--minzoom", type=int, default=8)
    tt.add_argument("--maxzoom", type=int, default=12)
    tt.add_argument("--out", required=True, help="output root: directory or s3://bucket")
    ps = sub.add_parser("passes", help="predict satellite passes over one ground station")
    ps.add_argument("--region", type=region, required=True, help="writes summaries/region=R/")
    snapped = (
        " (default env STATION_%s, e.g. from a Kubernetes Secret); snapped to the ~1 km cell "
        "centre before use, so the horizon mask is the cell's"
    )
    ps.add_argument("--lat", type=float, help="station latitude" + snapped % "LAT")
    ps.add_argument("--lon", type=float, help="station longitude" + snapped % "LON")
    ps.add_argument("--antenna-agl-m", type=float, default=2.0, help="default 2")
    ps.add_argument("--norad", type=norad_ids, required=True, help="NORAD ids, e.g. 25544,43017")
    ps.add_argument("--hours", type=float, default=24.0, help="window length (default 24)")
    ps.add_argument("--start", type=iso_us, help="window start, ISO 8601 (default now, UTC)")
    ps.add_argument(
        "--freq-mhz",
        type=float,
        default=436.0,
        help="for FSPL; default 436, a typical LoRa satellite downlink (per-satellite values "
        "differ)",
    )
    ps.add_argument("--omm-dir", type=Path, required=True, help="CelesTrak OMM cache directory")
    ps.add_argument("--dem-dir", type=Path, help="Copernicus GLO-30 tiles (default: flat terrain)")
    ps.add_argument("--min-elevation-deg", type=float, default=0.0, help="drop lower passes")
    ps.add_argument("--out", required=True, help="output root: directory or s3://bucket")
    return p


def region(text: str) -> str:
    """2-8 ASCII letters or digits, as ingest's validRegion: it becomes part of output paths."""
    if not (2 <= len(text) <= 8 and text.isascii() and text.isalnum()):
        raise argparse.ArgumentTypeError(f"region must be 2-8 ASCII letters or digits: {text!r}")
    return text


def _station_coord(flag: float | None, env: str) -> float:
    """The flag, else env var `env`. Error messages never echo the value (a home location)."""
    if flag is not None:
        return flag
    raw = os.environ.get(env)
    if not raw:
        raise SystemExit(f"station location missing: pass --lat/--lon or set {env}")
    try:
        return float(raw)
    except ValueError:
        raise SystemExit(f"{env} is not a number") from None


def norad_ids(text: str) -> list[int]:
    """'25544,43017' -> [25544, 43017]."""
    try:
        ids = [int(x) for x in text.split(",")]
    except ValueError:
        ids = []
    if not ids or any(n <= 0 for n in ids):
        raise argparse.ArgumentTypeError(f"comma list of NORAD ids expected, got {text!r}")
    return list(dict.fromkeys(ids))


def bbox(text: str) -> tuple[float, float, float, float]:
    """'47.4,-122.5,47.8,-121.9' -> (min_lat, min_lon, max_lat, max_lon)."""
    try:
        v = tuple(float(x) for x in text.split(","))
    except ValueError:
        v = ()
    if len(v) != 4 or not (-90 <= v[0] <= v[2] <= 90 and -180 <= v[1] <= v[3] <= 180):
        raise argparse.ArgumentTypeError(f"minlat,minlon,maxlat,maxlon expected, got {text!r}")
    return v[0], v[1], v[2], v[3]


def _located(run: TopologyRun) -> list[tuple[float, float]]:
    return [
        (n.lat, n.lon)
        for k in run.graph.nodes
        if (n := run.nodes[k]).lat is not None and n.lon is not None
    ]


def node_bbox(
    points: list[tuple[float, float]], pad_deg: float
) -> tuple[float, float, float, float] | None:
    """Box of the points plus pad_deg, snapped outward to 0.1 degree; None without points.

    The snap means the box (logged, printed, used for tile names) never carries a raw
    node coordinate. shortcut: no antimeridian handling, upgrade for a region spanning 180.
    """
    if not points:
        return None
    lats, lons = [p[0] for p in points], [p[1] for p in points]
    w, s, e, n = terrain_tiles.snap_bounds_outward(
        min(lats) - pad_deg, min(lons) - pad_deg, max(lats) + pad_deg, max(lons) + pad_deg
    )
    return s, w, n, e


def _box(args: argparse.Namespace, nothing: str) -> tuple[float, float, float, float] | None:
    """--bbox as given, or the box of the region's located nodes (node_bbox). None, with a
    warning naming `nothing` (what is skipped), while the region has no located node yet."""
    if args.bbox is not None:
        given: tuple[float, float, float, float] = args.bbox
        return given
    if args.pad_deg < 0:
        raise SystemExit("--pad-deg must be >= 0")
    try:
        points = _located(_run(args))
    except NoReceptionsError:
        points = []
    b = node_bbox(points, args.pad_deg)
    if b is None:
        log.warning("no located nodes in %s yet: %s", args.region, nothing)
    return b


def _terrain(run: TopologyRun, dem_dir: Path | None, pad_deg: float = 0.0) -> tuple[Terrain, str]:
    """GLO-30 over the located nodes' box (plus pad_deg), or flat terrain.

    Flat, labelled FLAT, without --dem-dir, without located nodes, or when fetch-dem hasn't
    fetched a tile of the box yet (fresh region, or a node newer than the last fetch):
    honestly flat beats unfetched tiles silently read as 0 m.
    """
    points = _located(run)
    if dem_dir is None:
        return FlatTerrain(), FLAT
    if not points:
        log.warning("--dem-dir given but no node has a location: using flat terrain")
        return FlatTerrain(), FLAT
    lats, lons = [p[0] for p in points], [p[1] for p in points]
    b = (min(lats) - pad_deg, min(lons) - pad_deg, max(lats) + pad_deg, max(lons) + pad_deg)
    missing = missing_tiles(dem_dir, *b)
    if missing:
        log.warning(
            "DEM tiles not fetched in %s (run fetch-dem): %s; using flat terrain", dem_dir, missing
        )
        return FlatTerrain(), FLAT
    return load_glo30(dem_dir, *b), "Copernicus GLO-30"


def _propagation(run: TopologyRun, dem_dir: Path | None, out: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    terrain, dem = _terrain(run, dem_dir)
    t_dem = time.perf_counter() - t0

    t0 = time.perf_counter()
    radio = Radio()
    model = FsplKnifeEdge(terrain, radio)
    rows = compare.residuals(run, model, radio)
    unseen = compare.unseen_strong(run, model, radio)
    t_model = time.perf_counter() - t0

    t0 = time.perf_counter()
    profiles = compare.profiles(run, model, radio)
    t_profiles = time.perf_counter() - t0

    model_meta = {"name": model.name, "version": model.version, "dem": dem}
    docs = {
        "residuals": compare.residuals_json(run, rows, model_meta),
        "surprising": compare.surprising_json(run, rows, unseen, radio),
    }
    surprising = docs["surprising"]
    n = [len(p["ground_m"]) for p in profiles]
    return {
        "written": write_summaries(run.region, docs, out)
        + write_summaries(
            run.region,
            compare.shard_profiles(compare.profiles_json(run, profiles, model_meta, radio)),
            out,
            compact=True,
        ),
        "link_profiles": {
            "count": len(profiles),
            "n_min": min(n, default=0),
            "n_max": max(n, default=0),
        },
        "model": model_meta,
        "summary": docs["residuals"]["summary"],
        "observed_but_predicted_impossible": len(surprising["observed_but_predicted_impossible"]),
        "predicted_strong_but_never_seen": len(surprising["predicted_strong_but_never_seen"]),
        "profiles": model.profiles,
        "profiles_per_s": round(model.profiles / t_model) if t_model else None,
        "timings_s": {k: round(v, 3) for k, v in run.timings_s.items()}
        | {
            "dem_load": round(t_dem, 3),
            "propagation": round(t_model, 3),
            "link_profiles": round(t_profiles, 3),
        },
    }


def _placement(run: TopologyRun, dem_dir: Path | None, out: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    # Pad by two cells: candidates reach one cell beyond the nodes' box.
    terrain, dem = _terrain(run, dem_dir, pad_deg=PLACEMENT_DEM_PAD_DEG)
    t_dem = time.perf_counter() - t0

    t0 = time.perf_counter()
    radio = Radio()
    model = FsplKnifeEdge(terrain, radio)
    sites = {k: s for k in run.graph.nodes if (s := compare.site(run.nodes[k], radio)) is not None}
    cells = placement.grid_cells(_located(run))
    if dem != FLAT:  # flat terrain is all 0 m: it would read every cell as water
        cells = placement.on_land(cells, terrain)
    candidates = placement.recommend(run.graph, sites, cells, run.resilience.spofs, model, radio)
    t_model = time.perf_counter() - t0

    method = {
        "grid_deg": GRID_DEG,
        "candidates_scored": len(cells),
        "antenna_height_m": radio.infrastructure_height_m,
        "model": f"{model.name} v{model.version}",
        "dem": dem,
        "spofs_checked_top": placement.SPOF_CHECK_TOP_K,
    }
    doc = placement.placement_json(run, candidates, method)

    # Coverage: every grid cell, water included. Its own model instance, so its own counter.
    t0 = time.perf_counter()
    cov_model = FsplKnifeEdge(terrain, radio)
    tx = [
        (n.lat, n.lon)
        for k in run.graph.nodes
        if (n := run.nodes[k]).role in coverage.TRANSMITTER_ROLES
        and n.lat is not None
        and n.lon is not None
    ]
    cov = coverage.coverage(placement.grid_cells(_located(run)), tx, cov_model, radio)
    t_cov = time.perf_counter() - t0
    cov_method = {
        "grid_deg": GRID_DEG,
        "model": f"{model.name} v{model.version}",
        "dem": dem,
        "tx_height_m": radio.infrastructure_height_m,
        "rx_height_m": radio.client_height_m,
        "max_distance_km": placement.MAX_LINK_DISTANCE_KM,
        "snr_floor_db": radio.snr_floor_db,
        "transmitters": len(tx),
    }
    covered = [v for v in cov.snr_db if v is not None]
    n_cells = max(1, len(cov.snr_db))
    return {
        "written": write_summaries(run.region, {"placement": doc}, out)
        + write_summaries(
            run.region,
            {"coverage": coverage.coverage_json(run, cov, cov_method)},
            out,
            compact=True,
        ),
        "method": method,
        "top": doc["candidates"][:5],
        "profiles": model.profiles,
        "profiles_per_s": round(model.profiles / t_model) if t_model else None,
        "coverage": {
            "rows": cov.rows,
            "cols": cov.cols,
            "transmitters": len(tx),
            "non_null_fraction": round(len(covered) / n_cells, 4),
            "above_floor_fraction": round(
                sum(v >= radio.snr_floor_db for v in covered) / n_cells, 4
            ),
            "profiles": cov_model.profiles,
            "profiles_per_s": round(cov_model.profiles / t_cov) if t_cov else None,
        },
        "timings_s": {k: round(v, 3) for k, v in run.timings_s.items()}
        | {
            "dem_load": round(t_dem, 3),
            "placement": round(t_model, 3),
            "coverage": round(t_cov, 3),
        },
    }


def _terrain_tiles(args: argparse.Namespace) -> dict[str, Any]:
    """Write summaries/region=R/terrain/{z}/{x}/{y}.png and terrain.json (docs/api-contract.md)."""
    if not 0 <= args.minzoom <= args.maxzoom <= terrain_tiles.MAX_ZOOM:
        raise SystemExit(f"need 0 <= --minzoom <= --maxzoom <= {terrain_tiles.MAX_ZOOM}")
    b = _box(args, "nothing to render")
    if b is None:
        return {"box": None, "skipped": f"no located nodes in {args.region} yet", "written": []}
    west, south, east, north = bounds = terrain_tiles.snap_bounds_outward(*b)
    # Refuse rather than publish flat tiles: an unfetched tile would be drawn as 0 m.
    missing = missing_tiles(args.dem_dir, south, west, north, east)
    if missing:
        raise SystemExit(f"DEM tiles missing in {args.dem_dir} (run fetch-dem): {missing}")
    t0 = time.perf_counter()
    terrain = load_glo30(args.dem_dir, south, west, north, east)
    t_dem = time.perf_counter() - t0

    t0 = time.perf_counter()
    fs, base = output_fs(args.out)
    d = f"{base}/summaries/region={args.region}/terrain"
    count = size = 0
    lo, hi = math.inf, -math.inf
    for t in terrain_tiles.render_all(terrain, bounds, args.minzoom, args.maxzoom):
        fs.create_dir(f"{d}/{t.z}/{t.x}", recursive=True)
        with fs.open_output_stream(f"{d}/{t.z}/{t.x}/{t.y}.png") as f:
            f.write(t.png)
        count, size = count + 1, size + len(t.png)
        lo, hi = min(lo, t.min_m), max(hi, t.max_m)
    t_tiles = time.perf_counter() - t0

    doc = {
        "meta": {
            "schema_version": 1,
            "region": args.region,
            "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "window": None,
            "source": "terrain-job",
        },
        "encoding": "mapbox",
        "tile_size": terrain_tiles.TILE_SIZE,
        "minzoom": args.minzoom,
        "maxzoom": args.maxzoom,
        "bounds": bounds,
        "dem": "Copernicus GLO-30",
        "tiles": count,
    }
    return {
        "written": [*write_summaries(args.region, {"terrain": doc}, args.out), d],
        "tiles": count,
        "bytes": size,
        "bounds": bounds,
        "elevation_m": {"min": round(lo, 1), "max": round(hi, 1)},
        "tiles_per_s": round(count / t_tiles) if t_tiles else None,
        "timings_s": {"dem_load": round(t_dem, 3), "tiles": round(t_tiles, 3)},
    }


def _rfc3339(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _passes(args: argparse.Namespace) -> dict[str, Any]:
    """Write summaries/region=R/passes.json (docs/api-contract.md). The station is snapped
    (geo.snap) before anything is computed, so no output is a function of the exact position;
    the horizon mask is output only as min/max/mean (a per-azimuth profile is a terrain
    fingerprint of the cell)."""
    raw_lat = _station_coord(args.lat, "STATION_LAT")
    raw_lon = _station_coord(args.lon, "STATION_LON")
    if not (-90 <= raw_lat <= 90 and -180 <= raw_lon <= 180):
        raise SystemExit("station latitude/longitude out of range")
    # Privacy: compute from the ~1 km cell centre, never the exact point (cost: the mask and
    # geometry are for the cell centre, not the roof; ~0.1 s / ~0.1 deg on pass predictions).
    cell = snap(raw_lat, raw_lon)
    assert cell is not None
    lat, lon, agl = cell["lat"], cell["lon"], args.antenna_agl_m
    if not 0 < args.hours <= 24 * 7:
        raise SystemExit("--hours must be in (0, 168]: SGP4 elements are not good for longer")
    if agl < 0 or args.freq_mhz <= 0:
        raise SystemExit("--antenna-agl-m must be >= 0 and --freq-mhz > 0")
    start = (
        datetime.fromtimestamp(args.start / 1_000_000, UTC)
        if args.start is not None
        else datetime.now(UTC).replace(microsecond=0)
    )
    end = start + timedelta(hours=args.hours)

    try:
        omms = satellite.fetch_omm(args.norad, args.omm_dir)
    except (RuntimeError, OSError) as e:  # one line, exit 1: the CronJob shows Failed
        raise SystemExit(f"passes: {e}") from None

    t0 = time.perf_counter()
    terrain: Terrain = FlatTerrain()
    dem = FLAT
    if args.dem_dir is not None:
        max_km = satellite.DEFAULT_MASK_MAX_KM
        dlat = math.degrees(max_km / EARTH_RADIUS_KM)
        dlon = dlat / max(math.cos(math.radians(lat)), 0.01)
        b = (lat - dlat, lon - dlon, lat + dlat, lon + dlon)
        missing = missing_tiles(args.dem_dir, *b)
        if missing:
            log.warning("DEM tiles not fetched (run fetch-dem): %s; using flat terrain", missing)
        else:
            terrain, dem = load_glo30(args.dem_dir, *b), "Copernicus GLO-30"
    t_dem = time.perf_counter() - t0

    t0 = time.perf_counter()
    mask = satellite.horizon_mask(terrain, lat, lon, agl)
    ground_m = float(terrain.elevation_m(np.array(lat), np.array(lon)))
    station = satellite.Station(lat, lon, ground_m + agl)
    t_mask = time.perf_counter() - t0

    t0 = time.perf_counter()
    sats = []
    n_passes = 0
    for norad, fields in omms.items():
        sat = satellite.satrec(fields)
        epoch = datetime.fromisoformat(fields["EPOCH"]).replace(tzinfo=UTC)
        age_h = (end - epoch).total_seconds() / 3600  # worst case: at the window end
        found = satellite.find_passes(
            satellite.look_fn(sat, start, station), args.hours * 3600, mask
        )
        found.sort(key=lambda p: p.rise_s)
        passes = [_pass_json(p, start, args.freq_mhz) for p in found]
        passes = [p for p in passes if p["max_elevation_deg"] >= args.min_elevation_deg]
        n_passes += len(passes)
        sats.append(
            {
                "norad_id": norad,
                "name": fields.get("OBJECT_NAME"),
                "element_epoch": _rfc3339(epoch),
                "element_age_hours": round(age_h, 1),
                "stale": age_h > satellite.STALE_AFTER_H,
                "passes": passes,
            }
        )
    t_passes = time.perf_counter() - t0

    doc = {
        "meta": {
            "schema_version": 1,
            "region": args.region,
            "generated_at": _rfc3339(datetime.now(UTC)),
            "window": {"from": _rfc3339(start), "to": _rfc3339(end)},
            "source": "passes-job",
        },
        "station": {"location": cell, "antenna_agl_m": agl},
        "method": {
            "model": "SGP4",
            "terrain": dem,
            "freq_mhz": args.freq_mhz,
            "min_elevation_deg": args.min_elevation_deg,
            "horizon_mask_deg": {
                "min": round(float(mask.min()), 2),
                "max": round(float(mask.max()), 2),
                "mean": round(float(mask.mean()), 2),
                "max_km": satellite.DEFAULT_MASK_MAX_KM,
            },
        },
        "satellites": sats,
    }
    return {
        "written": write_summaries(args.region, {"passes": doc}, args.out),
        "satellites": len(sats),
        "passes": n_passes,
        "terrain": dem,
        "timings_s": {
            "dem_load": round(t_dem, 3),
            "horizon_mask": round(t_mask, 3),
            "passes": round(t_passes, 3),
        },
    }


def _pass_json(p: satellite.Pass, start: datetime, freq_mhz: float) -> dict[str, Any]:
    def at(s: float) -> str:
        return _rfc3339(start + timedelta(seconds=round(s)))

    vis = (
        {
            "start": at(p.visible[0][0]),
            "end": at(p.visible[-1][1]),
            "duration_s": round(sum(e - s for s, e in p.visible)),
        }
        if p.visible
        else None
    )
    return {
        "rise": at(p.rise_s),
        "peak": at(p.peak_s),
        "set": at(p.set_s),
        "duration_s": round(p.set_s - p.rise_s),
        "max_elevation_deg": round(p.max_elevation_deg, 1),
        "peak_azimuth_deg": round(p.peak_azimuth_deg, 1),
        "min_range_km": round(p.min_range_km),
        "fspl_db_at_min_range": round(fspl_db(p.min_range_km, freq_mhz), 1),
        "visible": vis,  # above the terrain mask; null = geometric pass hidden by terrain
        "partial": p.partial,  # cut by the window edge
    }


def _run(args: argparse.Namespace) -> TopologyRun:
    if (args.frm is None) != (args.to is None):
        raise SystemExit("--from and --to go together")
    if args.frm is None:
        frm, to = default_window(args.root, args.region, args.window)
    else:
        frm, to = args.frm, args.to
    return run_topology(args.root, args.region, frm, to, args.min_confidence, args.advert_lookback)


def _status_run(
    args: argparse.Namespace, nodes: dict[str, Node], fallback: tuple[int, int] | None
) -> StatusRun | None:
    """observers.json's window: --from/--to if given, else ending at the newest status row,
    else (no status rows) `fallback`. None when there is no window at all."""
    if args.frm is not None:
        win: tuple[int, int] | None = (args.frm, args.to)
    else:
        win = status_window(args.root, args.region, args.window) or fallback
    return None if win is None else run_status(args.root, args.region, *win, nodes)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "fetch-dem":
        b = _box(args, "nothing to fetch")
        if b is None:
            _print({"box": None, "skipped": f"no located nodes in {args.region} yet"})
        else:
            _print({"box": list(b), **fetch_glo30(args.dem_dir, *b)})
        return 0
    if args.command == "terrain-tiles":
        _print(_terrain_tiles(args))
        return 0
    if args.command == "passes":
        _print(_passes(args))
        return 0
    try:
        run = _run(args)
    except NoReceptionsError:
        # A fresh region is a normal state, not a failed job. Write no empty topology: it would
        # make the API list the region and the console show an empty map. A live observer
        # reports health before it hears a packet, so observers.json is still written (no
        # receptions means no adverts either: every node unknown, no location).
        obs = _status_run(args, {}, None) if args.command == "topology" else None
        if obs is None or not obs.statuses:  # an explicit window can hold no status rows
            log.warning("no receptions for region %s yet: nothing written", args.region)
            return 0
        log.warning("no receptions for region %s yet: only observers written", args.region)
        doc = observers.observers_json(obs, Radio().noise_floor_dbm)
        _print({"written": write_summaries(args.region, {"observers": doc}, args.out)})
        return 0
    report: dict[str, Any]
    if args.command == "propagation":
        report = _propagation(run, args.dem_dir, args.out)
    elif args.command == "placement":
        report = _placement(run, args.dem_dir, args.out)
    elif args.command == "topology":
        obs = _status_run(args, run.nodes, (run.from_us, run.to_us))
        assert obs is not None  # the fallback window always exists here
        paths = write_all(run, obs, args.out)
        report = {
            "written": paths,
            "nodes": run.graph.number_of_nodes(),
            "links": run.graph.number_of_edges(),
            "spofs": len(run.resilience.spofs),
            "timings_s": {k: round(v, 3) for k, v in run.timings_s.items()},
            "chain_cache_hit_rate": round(run.cache_hit_rate, 4),
            "distinct_chains": run.cache_misses,
        }
    else:
        report = evaluate(run, load_truth(args.truth))
    _print(report)
    return 0


def _print(report: dict[str, Any]) -> None:
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
