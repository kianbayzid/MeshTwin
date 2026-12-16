"""Observer telemetry (observer_status, schema v3): measured noise floor, health, channel load.

Pure functions over StatusRow lists, so every rule tests without I/O. `observers_json` is the
contract document (docs/api-contract.md, GET /regions/{region}/observers); it applies the same
privacy rules as summaries.py: 8-hex ids, snapped advert location, names only for
repeaters and room servers. The status table holds no name or location itself.
"""

import re
import statistics
from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from .geo import snap
from .load import StatusRow
from .model import Node
from .pipeline import StatusRun, TopologyRun
from .summaries import NAMED_ROLES, meta, public_id, rfc3339

# Firmware sentinels for noise_floor_dbm (schema.md): 0 = not calibrated yet, -120 = the clamp
# floor, so a reading of -120 means "at or below -120".
UNCALIBRATED_DBM = 0
CLAMP_DBM = -120.0

MEASURED, MEASURED_CLAMPED, MODEL = "measured", "measured_clamped", "model"

# error_flags bitmask (schema.md); any other bit is published as bit_<index>.
ERROR_BITS = {0: "event_queue_full", 1: "cad_timeout", 2: "start_rx_timeout"}
STATUSES = ("online", "offline")
ADVERT_ROLES = frozenset({"repeater", "room", "companion", "sensor"})
MINUTE_US = 60_000_000
_ID = re.compile(r"[0-9A-F]{8,}")


@dataclass(frozen=True)
class NoiseFloor:
    median_dbm: float
    clamped: bool  # the median is the firmware clamp: the true floor is at or below it
    readings: int


def measured_floor(readings: Iterable[int | None]) -> NoiseFloor | None:
    """Median of the readings with nulls and 0 (not calibrated) excluded; None if none left."""
    vals = [v for v in readings if v is not None and v != UNCALIBRATED_DBM]
    if not vals:
        return None
    m = float(statistics.median(vals))
    return NoiseFloor(m, m <= CLAMP_DBM, len(vals))


def floor_for(measured: NoiseFloor | None, model_floor_dbm: float) -> tuple[float, str]:
    """(floor to predict with, its source). A clamped median is censored data ("at or below
    -120"), so it can only lower the floor: min(model, -120)."""
    if measured is None:
        return model_floor_dbm, MODEL
    if measured.clamped:
        return min(model_floor_dbm, CLAMP_DBM), MEASURED_CLAMPED
    return measured.median_dbm, MEASURED


def receiver(a: str, b: str, observers: Set[str], samples: Mapping[str, int]) -> str | None:
    """The link end whose noise the observed SNR was measured against: the observer end; if
    both are observers, the one with more SNR samples on this link, tie to the lower key."""
    ends = [k for k in (a, b) if k in observers]
    if not ends:
        return None
    return min(ends, key=lambda k: (-samples.get(k, 0), k))


def link_floor(
    a: str,
    b: str,
    observers: Set[str],
    samples: Mapping[str, int],
    floors: Mapping[str, NoiseFloor | None],
    model_floor_dbm: float,
) -> tuple[float, str]:
    rx = receiver(a, b, observers, samples)
    return floor_for(None if rx is None else floors.get(rx), model_floor_dbm)


def measured_floors(statuses: Mapping[str, list[StatusRow]]) -> dict[str, NoiseFloor | None]:
    return {k: measured_floor(r.noise_floor_dbm for r in rows) for k, rows in statuses.items()}


# --- health ------------------------------------------------------------------------------


def reboots(rows: list[StatusRow]) -> int:
    """Drops in uptime_s between consecutive rows reporting it (stale stats repeat it)."""
    up = [r.uptime_s for r in rows if r.uptime_s is not None]
    return sum(1 for p, q in pairwise(up) if q < p)


def outages(rows: list[StatusRow]) -> int:
    """online -> offline transitions. The bridge sends two offline rows per Ctrl+C: once.
    An offline first row has no online before it in the window: not counted."""
    return sum(1 for p, q in pairwise(rows) if p.status == "online" and q.status == "offline")


def channel(rows: list[StatusRow]) -> dict[str, Any] | None:
    """Channel load from counter deltas between consecutive rows of one uptime run.

    A usable pair has uptime and both airtime counters in both rows, uptime grew (a drop is a
    reboot, equal is stale stats), no counter went down (a reboot that outlived the previous
    uptime), and no more airtime than elapsed time (broken counters). recv_errors is null on
    older firmware, so its rate uses only the pairs that have it.
    """
    up_s = air_s = tx_s = 0
    err_up_s = errs = 0
    pairs = [r for r in rows if None not in (r.uptime_s, r.tx_air_s, r.rx_air_s)]
    for p, q in pairwise(pairs):
        assert p.uptime_s is not None and q.uptime_s is not None
        assert p.tx_air_s is not None and q.tx_air_s is not None
        assert p.rx_air_s is not None and q.rx_air_s is not None
        du = q.uptime_s - p.uptime_s
        dtx, drx = q.tx_air_s - p.tx_air_s, q.rx_air_s - p.rx_air_s
        if du <= 0 or dtx < 0 or drx < 0 or dtx + drx > du:
            continue
        derr = (
            None
            if p.recv_errors is None or q.recv_errors is None
            else q.recv_errors - p.recv_errors
        )
        if derr is not None and derr < 0:
            continue
        up_s, air_s, tx_s = up_s + du, air_s + dtx + drx, tx_s + dtx
        if derr is not None:
            err_up_s, errs = err_up_s + du, errs + derr
    if up_s == 0:
        return None
    return {
        "busy_pct": round(100 * air_s / up_s, 1),
        "tx_duty_pct": round(100 * tx_s / up_s, 1),
        "rx_errors_per_h": round(errs / (err_up_s / 3600), 1) if err_up_s else None,
        "hours": round(up_s / 3600, 1),
    }


def decode_error_flags(flags: int | None) -> list[str] | None:
    if flags is None:
        return None
    v = flags & 0xFFFF_FFFF
    return [ERROR_BITS.get(n, f"bit_{n}") for n in range(32) if v >> n & 1]


def _latest(rows: list[StatusRow], field: str) -> Any:
    return next((v for r in reversed(rows) if (v := getattr(r, field)) is not None), None)


def observer_entry(key: str, node: Node, rows: list[StatusRow]) -> dict[str, Any] | None:
    """One observers.json entry from the observer's rows (oldest first), or None when no row
    has a status the contract allows."""
    rows = [r for r in rows if r.status in STATUSES]
    if not rows:
        return None
    nf = measured_floor(r.noise_floor_dbm for r in rows)
    newest = rows[-1]
    role = node.role if node.role in ADVERT_ROLES else None
    return {
        "id": public_id(key),
        "role": role,
        "name": node.name if role in NAMED_ROLES else None,
        "location": snap(node.lat, node.lon),
        "status": newest.status,
        "last_seen": rfc3339(newest.rx_us - newest.rx_us % MINUTE_US),
        "firmware_version": _latest(rows, "firmware_version"),
        "radio": _latest(rows, "radio"),
        "client_version": _latest(rows, "client_version"),
        "battery_mv": _latest(rows, "battery_mv"),
        "uptime_s": _latest(rows, "uptime_s"),
        "reboots": reboots(rows),
        "outages": outages(rows),
        "noise_floor": None
        if nf is None
        else {
            "median_dbm": round(nf.median_dbm, 1),
            "clamped": nf.clamped,
            "readings": nf.readings,
        },
        "channel": channel(rows),
        "error_flags": decode_error_flags(_latest(rows, "error_flags")),
    }


def observers_json(run: TopologyRun | StatusRun, model_floor_dbm: float) -> dict[str, Any]:
    entries = []
    for key in sorted(run.statuses):
        if not _ID.fullmatch(key):
            continue  # the API refuses a non-hex id, which would hide every observer
        e = observer_entry(key, run.nodes.get(key, Node(key)), run.statuses[key])
        if e is not None:
            entries.append(e)
    return {
        "meta": meta(run),
        "model_noise_floor_dbm": round(model_floor_dbm, 1),
        "observers": sorted(entries, key=lambda e: str(e["id"])),
    }
