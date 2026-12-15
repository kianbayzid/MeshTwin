"""Predicted vs observed: residuals per measured link, and where model and reality disagree.

Rows keep full keys and use raw positions (internal); the *_json functions apply the
same public id / snapping rules as summaries.py. A published distance is measured
between the SNAPPED cell centres, so it reveals nothing finer than the published grid.
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import combinations
from typing import Any

import numpy as np

from .aggregate import LinkEvidence, percentile
from .geo import GRID_DEG, haversine_km, snap
from .model import Node
from .observers import MODEL, NoiseFloor, link_floor, measured_floors
from .pipeline import TopologyRun
from .propagation import (
    K_FACTOR,
    FsplKnifeEdge,
    LinkPrediction,
    PropagationModel,
    Radio,
    Site,
    with_noise_floor,
)
from .summaries import meta, public_id

SOURCE = "propagation-job"
STRONG_MARGIN_DB = 10.0  # "predicted strong" = this far above the demodulation floor
MAX_UNSEEN_DISTANCE_KM = 30.0
MAX_UNSEEN = 50
PROFILE_MAX_POINTS = 256  # per published profile (docs/api-contract.md)
IMPOSSIBLE_REASONS = ["hop-hash misattribution", "ducting", "DEM misses a tall mast"]
UNSEEN_REASONS = ["building clutter", "antenna/feedline fault", "node misconfigured"]


@dataclass(frozen=True)
class Residual:
    a: str  # full keys, a < b
    b: str
    prediction: LinkPrediction
    observed_snr_db: float  # median of last-hop samples
    samples: int
    confidence: float
    noise_floor_dbm: float  # the floor prediction.predicted_snr_db was computed with
    noise_floor_source: str  # observers.MEASURED / MEASURED_CLAMPED / MODEL

    @property
    def residual_db(self) -> float:
        return self.observed_snr_db - self.prediction.predicted_snr_db


@dataclass(frozen=True)
class Unseen:
    a: str
    b: str
    prediction: LinkPrediction
    noise_floor_dbm: float
    noise_floor_source: str


def _floored(
    run: TopologyRun,
    a: str,
    b: str,
    samples: Mapping[str, int],
    p: LinkPrediction,
    radio: Radio,
    floors: Mapping[str, NoiseFloor | None],
) -> tuple[LinkPrediction, float, str]:
    """p against the receiving observer's measured floor (docs/api-contract.md, residuals)."""
    observers = {k for k in (a, b) if run.graph.nodes[k]["observer"]}
    floor, source = link_floor(a, b, observers, samples, floors, radio.noise_floor_dbm)
    return with_noise_floor(p, radio.noise_floor_dbm, floor), floor, source


def site(node: Node, radio: Radio) -> Site | None:
    if node.lat is None or node.lon is None:
        return None
    return Site(node.lat, node.lon, radio.antenna_height_m(node.role))


def residuals(run: TopologyRun, model: PropagationModel, radio: Radio) -> list[Residual]:
    """Every exported link with measured SNR and both ends located, worst |residual| first."""
    floors = measured_floors(run.statuses)
    rows = []
    for u, v in run.graph.edges:
        a, b = min(u, v), max(u, v)
        le: LinkEvidence = run.graph.edges[a, b]["evidence"]
        sa, sb = site(run.nodes[a], radio), site(run.nodes[b], radio)
        if not le.snr or sa is None or sb is None:
            continue
        p, floor, source = _floored(
            run, a, b, le.snr_by_observer, model.predict(sa, sb), radio, floors
        )
        rows.append(
            Residual(a, b, p, percentile(le.snr, 50), len(le.snr), le.confidence, floor, source)
        )
    return sorted(rows, key=lambda r: (-abs(r.residual_db), r.a, r.b))


def unseen_strong(run: TopologyRun, model: PropagationModel, radio: Radio) -> list[Unseen]:
    """Relay pairs, both heard in the window and located, at most 30 km apart, with no
    inferred link at any confidence, that the model says should be strong."""
    g = run.graph
    relays = sorted(
        k
        for k in g.nodes
        if g.nodes[k]["relay"]
        and (g.nodes[k]["last_heard_us"] or 0) >= run.from_us
        and site(run.nodes[k], radio) is not None
    )
    floors = measured_floors(run.statuses)
    found = []
    for a, b in combinations(relays, 2):
        if (a, b) in run.evidence.links:
            continue
        sa, sb = site(run.nodes[a], radio), site(run.nodes[b], radio)
        assert sa is not None and sb is not None
        if haversine_km(sa.lat, sa.lon, sb.lat, sb.lon) > MAX_UNSEEN_DISTANCE_KM:
            continue
        # No samples on an unseen pair: the receiver is the observer end, tie to the lower key.
        p, floor, source = _floored(run, a, b, {}, model.predict(sa, sb), radio, floors)
        if p.predicted_snr_db >= radio.snr_floor_db + STRONG_MARGIN_DB:
            found.append(Unseen(a, b, p, floor, source))
    found.sort(key=lambda u: (-u.prediction.predicted_snr_db, u.a, u.b))
    return found[:MAX_UNSEEN]


# --- JSON (docs/api-contract.md) ----------------------------------------------------------


def public_distance_km(a: Node, b: Node) -> float:
    """Distance between the snapped cells of a and b, to 0.1 km (both must be located)."""
    ca, cb = snap(a.lat, a.lon), snap(b.lat, b.lon)
    assert ca is not None and cb is not None
    return round(haversine_km(ca["lat"], ca["lon"], cb["lat"], cb["lon"]), 1)


def public_site(node: Node, radio: Radio) -> Site | None:
    """The node's SNAPPED cell centre as a Site: the only position a published path may use."""
    c = snap(node.lat, node.lon)
    return None if c is None else Site(c["lat"], c["lon"], radio.antenna_height_m(node.role))


def profile(model: FsplKnifeEdge, a: Node, b: Node, radio: Radio) -> dict[str, Any] | None:
    """The terrain profile a -> b between the two snapped cells (docs/api-contract.md), or
    None when either end is unlocated or both share a cell.

    Privacy: an elevation sequence along the exact path could be matched against the public
    DEM to recover a position, so only snapped Sites ever reach the geometry here.
    """
    sa, sb = public_site(a, radio), public_site(b, radio)
    if sa is None or sb is None or (sa.lat, sa.lon) == (sb.lat, sb.lon):
        return None
    full = model.geometry(sa, sb)  # model resolution: the same numbers predict() gives
    chart = model.geometry(sa, sb, PROFILE_MAX_POINTS)  # same rule, fewer points to ship
    return {
        "a": public_id(a.key),
        "b": public_id(b.key),
        "distance_km": public_distance_km(a, b),
        "antenna_a_m": round(sa.height_m, 1),
        "antenna_b_m": round(sb.height_m, 1),
        "ground_m": np.round(chart.ground_m, 1).tolist(),
        "bulge_m": np.round(chart.bulge_m, 1).tolist(),
        "fresnel_r1_m": np.round(chart.fresnel_r1_m, 1).tolist(),
        "line_of_sight": full.line_of_sight,
        "fresnel_clearance": round(full.fresnel_clearance, 2),
        "diffraction_loss_db": round(full.diffraction_loss_db, 1),
    }


def profiles(run: TopologyRun, model: FsplKnifeEdge, radio: Radio) -> list[dict[str, Any]]:
    """A profile for every exported topology link (a < b, sorted) with a located end in each
    of two different cells."""
    out = []
    for a, b in sorted((min(u, v), max(u, v)) for u, v in run.graph.edges):
        if (p := profile(model, run.nodes[a], run.nodes[b], radio)) is not None:
            out.append(p)
    return out


def profiles_json(
    run: TopologyRun, rows: list[dict[str, Any]], model: dict[str, str], radio: Radio
) -> dict[str, Any]:
    params = {"freq_mhz": radio.freq_mhz, "k_factor": round(K_FACTOR, 3), "grid_deg": GRID_DEG}
    return {"meta": meta(run, SOURCE), "model": model, "params": params, "profiles": rows}


PROFILE_SHARDS = "0123456789ABCDEF"


def profile_shard(a: str, b: str) -> str:
    """Shard of a pair: first character of the smaller upper-cased id (docs/api-contract.md)."""
    s = min(a.upper(), b.upper())[0]
    if s not in PROFILE_SHARDS:
        raise ValueError(f"id pair {a!r}/{b!r} is not hex: no profile shard")
    return s


def shard_profiles(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """profiles_json output -> {"profiles/<s>": same doc with only that shard's profiles},
    all 16 shards, order within each shard kept."""
    shards: dict[str, list[dict[str, Any]]] = {s: [] for s in PROFILE_SHARDS}
    for p in doc["profiles"]:
        shards[profile_shard(p["a"], p["b"])].append(p)
    return {f"profiles/{s}": doc | {"profiles": rows} for s, rows in shards.items()}


def _link(run: TopologyRun, r: Residual | Unseen) -> dict[str, Any]:
    return {
        "a": public_id(r.a),
        "b": public_id(r.b),
        "distance_km": public_distance_km(run.nodes[r.a], run.nodes[r.b]),
        "predicted_snr_db": round(r.prediction.predicted_snr_db, 1),
        "noise_floor_dbm": round(r.noise_floor_dbm, 1),
        "noise_floor_source": r.noise_floor_source,
    }


def residuals_json(run: TopologyRun, rows: list[Residual], model: dict[str, str]) -> dict[str, Any]:
    res = np.array([r.residual_db for r in rows])
    summary: dict[str, Any] = {
        "links": len(rows),
        # Undefined without links: null rather than a misleading 0.
        "median_abs_residual_db": round(float(np.median(np.abs(res))), 1) if rows else None,
        "rmse_db": round(math.sqrt(float(np.mean(res**2))), 1) if rows else None,
        "bias_db": round(float(np.mean(res)), 1) if rows else None,
        "measured_floor_links": sum(r.noise_floor_source != MODEL for r in rows),
    }
    links = [
        _link(run, r)
        | {
            "observed_snr_db": round(r.observed_snr_db, 1),
            "residual_db": round(r.residual_db, 1),
            "samples": r.samples,
            "line_of_sight": r.prediction.line_of_sight,
            "fresnel_clearance": round(r.prediction.fresnel_clearance, 2),
            "diffraction_loss_db": round(r.prediction.diffraction_loss_db, 1),
            "confidence": round(r.confidence, 3),
        }
        for r in rows
    ]
    return {"meta": meta(run, SOURCE), "model": model, "summary": summary, "links": links}


def surprising_json(
    run: TopologyRun, rows: list[Residual], unseen: list[Unseen], radio: Radio
) -> dict[str, Any]:
    impossible = [
        _link(run, r)
        | {
            "observed_snr_db": round(r.observed_snr_db, 1),
            "samples": r.samples,
            "confidence": round(r.confidence, 3),
            "possible_reasons": IMPOSSIBLE_REASONS,
        }
        for r in rows  # already worst |residual| first
        if r.prediction.predicted_snr_db < radio.snr_floor_db
    ]
    never_seen = [
        _link(run, u) | {"both_active": True, "possible_reasons": UNSEEN_REASONS} for u in unseen
    ]
    return {
        "meta": meta(run, SOURCE),
        "observed_but_predicted_impossible": impossible,
        "predicted_strong_but_never_seen": never_seen,
    }
