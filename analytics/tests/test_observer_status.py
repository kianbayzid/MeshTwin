"""Observer telemetry Phase B: measured noise floor in the residuals, and observers.json.

Privacy is a hard rule (CLAUDE.md): if the privacy test fails, fix the code, never the test.
"""

import json
import re
import shutil
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from meshtwin_analytics import cli, compare, observers
from meshtwin_analytics.load import StatusRow, max_rx_us, observer_status, to_us
from meshtwin_analytics.model import Node
from meshtwin_analytics.observers import (
    MEASURED,
    MEASURED_CLAMPED,
    MODEL,
    NoiseFloor,
    channel,
    decode_error_flags,
    floor_for,
    measured_floor,
    observer_entry,
    observers_json,
    outages,
    reboots,
    receiver,
)
from meshtwin_analytics.pipeline import TopologyRun
from meshtwin_analytics.propagation import FsplKnifeEdge, LinkPrediction, Radio, with_noise_floor
from meshtwin_analytics.storage import connect
from meshtwin_analytics.summaries import rfc3339
from meshtwin_analytics.terrain import FlatTerrain

from .conftest import HASH1, REPO
from .test_end_to_end import _conforms, _contract_example

MODEL_FLOOR = Radio().noise_floor_dbm  # -120.04 at 62.5 kHz, NF 6 dB
H_US = 3_600_000_000
SCHEMA = json.loads((REPO / "schema" / "schema.json").read_text(encoding="utf-8"))
ARROW_TYPES = {
    "int16": pa.int16(),
    "int32": pa.int32(),
    "int64": pa.int64(),
    "float32": pa.float32(),
    "string": pa.string(),
}
A, B = "AA" + "1" * 62, "BB" + "2" * 62


# --- noise floor -------------------------------------------------------------------------


def test_floor_excludes_nulls_and_uncalibrated() -> None:
    assert measured_floor([None, 0, -110, -112, -114, 0]) == NoiseFloor(-112.0, False, 3)
    assert measured_floor([None, 0, 0]) is None
    assert floor_for(None, MODEL_FLOOR) == (MODEL_FLOOR, MODEL)
    assert floor_for(NoiseFloor(-112.0, False, 3), MODEL_FLOOR) == (-112.0, MEASURED)


def test_clamped_floor_is_censored() -> None:
    nf = measured_floor([-120, -120, -118])
    assert nf == NoiseFloor(-120.0, True, 3)
    # "at or below -120": it can only lower the floor, never raise it.
    assert floor_for(nf, MODEL_FLOOR) == (min(MODEL_FLOOR, -120.0), MEASURED_CLAMPED)
    assert floor_for(nf, -116.0) == (-120.0, MEASURED_CLAMPED)
    assert floor_for(nf, -125.0) == (-125.0, MEASURED_CLAMPED)
    assert measured_floor([-120, -119]) == NoiseFloor(-119.5, False, 2)  # median not the clamp


def test_receiver_choice() -> None:
    assert receiver(A, B, set(), {}) is None
    assert receiver(A, B, {B}, {A: 9}) == B  # the only observer end, whatever the samples
    assert receiver(A, B, {A, B}, {A: 3, B: 7}) == B  # more samples
    assert receiver(A, B, {A, B}, {A: 5, B: 5}) == A  # tie: lower id
    assert receiver(B, A, {A, B}, {}) == A  # no samples (never seen): lower id


def test_with_noise_floor_shifts_snr_only() -> None:
    p = LinkPrediction(5.0, 120.0, 3.0, True, 1.0, 0.0)
    q = with_noise_floor(p, -120.0, -112.0)  # 8 dB more noise: 8 dB less SNR
    assert q == replace(p, predicted_snr_db=-5.0)


def _status_run(run: TopologyRun, readings: list[int | None]) -> TopologyRun:
    rows = [StatusRow(run.from_us + i, "online", noise_floor_dbm=v) for i, v in enumerate(readings)]
    obs = [k for k in run.graph.nodes if run.graph.nodes[k]["observer"]]
    return replace(run, statuses=dict.fromkeys(obs, rows))


@pytest.mark.parametrize(
    ("readings", "floor", "source"),
    [
        ([-110, 0, None], -110.0, MEASURED),
        ([-120, -120], min(MODEL_FLOOR, -120.0), MEASURED_CLAMPED),
    ],
)
def test_residuals_use_receiver_floor(
    run_hash1: TopologyRun, readings: list[int | None], floor: float, source: str
) -> None:
    model = FsplKnifeEdge(FlatTerrain(), Radio())
    base = {(r.a, r.b): r for r in compare.residuals(run_hash1, model, Radio())}
    assert all(r.noise_floor_source == MODEL for r in base.values())  # fixtures: no status table

    run = _status_run(run_hash1, readings)
    rows = compare.residuals(run, model, Radio())
    g = run.graph
    assert len(rows) == len(base)
    for r in rows:
        if g.nodes[r.a]["observer"] or g.nodes[r.b]["observer"]:
            assert (r.noise_floor_dbm, r.noise_floor_source) == (floor, source)
        else:
            assert (r.noise_floor_dbm, r.noise_floor_source) == (MODEL_FLOOR, MODEL)
        want = base[r.a, r.b].prediction.predicted_snr_db + MODEL_FLOOR - r.noise_floor_dbm
        assert r.prediction.predicted_snr_db == pytest.approx(want)

    doc = compare.residuals_json(run, rows, {"name": "m"})
    measured = sum(lk["noise_floor_source"] != MODEL for lk in doc["links"])
    assert doc["summary"]["measured_floor_links"] == measured > 0
    sur = compare.surprising_json(run, rows, compare.unseen_strong(run, model, Radio()), Radio())
    for lk in sur["observed_but_predicted_impossible"] + sur["predicted_strong_but_never_seen"]:
        assert lk["noise_floor_source"] in (MODEL, source)


# --- health ------------------------------------------------------------------------------


def _row(t_h: float, uptime: int | None, tx: int, rx: int, err: int | None = 0) -> StatusRow:
    return StatusRow(
        int(t_h * H_US), "online", uptime_s=uptime, tx_air_s=tx, rx_air_s=rx, recv_errors=err
    )


def test_channel_skips_the_pair_across_a_reboot() -> None:
    rows = [
        _row(0, 1000, 10, 100, 0),
        _row(1, 4600, 46, 460, 2),  # +3600 s: 36 s tx, 360 s rx, 2 errors
        _row(2, 300, 1, 2, 0),  # reboot: counters reset, pair skipped
        _row(3, 3900, 37, 362, 1),  # +3600 s: 36 s tx, 360 s rx, 1 error
    ]
    assert reboots(rows) == 1
    assert channel(rows) == {
        "busy_pct": 11.0,  # (2 * 396) / 7200
        "tx_duty_pct": 1.0,
        "rx_errors_per_h": 1.5,
        "hours": 2.0,
    }


def test_channel_rejects_hidden_reboot_and_stale_stats() -> None:
    # Uptime grew past the old value after a reboot, but the counters fell: not one run.
    assert channel([_row(0, 100, 50, 50), _row(1, 4000, 1, 1)]) is None
    assert channel([_row(0, 100, 1, 1), _row(1, 100, 1, 1)]) is None  # stale: no time covered
    assert channel([_row(0, None, 1, 1), _row(1, 100, 1, 1)]) is None
    # Older firmware: recv_errors null, the rest still counts.
    c = channel([_row(0, 0, 0, 0, None), _row(1, 3600, 36, 0, None)])
    assert c == {"busy_pct": 1.0, "tx_duty_pct": 1.0, "rx_errors_per_h": None, "hours": 1.0}


def test_double_offline_counts_once() -> None:
    s = ["offline", "online", "offline", "offline", "online", "offline"]
    rows = [StatusRow(i, x) for i, x in enumerate(s)]
    assert outages(rows) == 2  # the leading offline began before the window


def test_error_flags_decoded() -> None:
    assert decode_error_flags(None) is None
    assert decode_error_flags(0) == []
    assert decode_error_flags(2) == ["cad_timeout"]
    assert decode_error_flags(1 | 4 | 8 | 1 << 15) == [
        "event_queue_full",
        "start_rx_timeout",
        "bit_3",
        "bit_15",
    ]


def test_entry_latest_fields_and_last_seen_minute() -> None:
    t = to_us(datetime(2026, 12, 14, 17, 58, 42, tzinfo=UTC))
    rows = [
        StatusRow(t - H_US, "online", firmware_version="v1.10", battery_mv=4100, error_flags=2),
        StatusRow(t - 60_000_000, "online", firmware_version="v1.11.0", uptime_s=50),
        StatusRow(t, "offline"),  # LWT: no stats
        StatusRow(t + 1, "rebooting"),  # not a contract status: ignored
    ]
    e = observer_entry(A, Node(A), rows)
    assert e is not None
    assert (e["status"], e["last_seen"]) == ("offline", "2026-12-14T17:58:00Z")
    assert (e["firmware_version"], e["battery_mv"], e["uptime_s"]) == ("v1.11.0", 4100, 50)
    assert e["error_flags"] == ["cad_timeout"]
    assert (e["role"], e["name"], e["location"], e["noise_floor"], e["channel"]) == (
        None,
        None,
        None,
        None,
        None,
    )
    assert (e["reboots"], e["outages"]) == (0, 1)
    assert observer_entry(A, Node(A), [StatusRow(t, "rebooting")]) is None


# --- loading -----------------------------------------------------------------------------


def test_missing_table_is_no_rows() -> None:
    assert observer_status(connect(str(HASH1)), str(HASH1), "SEA", 0, 2**62) == {}


def _write_status(root: Path, region: str, cols: dict[str, Any]) -> None:
    """One observer_status file; every schema.json column not in `cols` is null, so the file
    has the real table's shape. The partition path only needs to exist (region is a column)."""
    d = root / "observer_status" / f"region={region}" / "date=2026-12-14" / "hour=17"
    d.mkdir(parents=True, exist_ok=True)
    n = len(cols["rx_time"])
    ts = pa.timestamp("us", tz="UTC")
    table = pa.table(
        cols
        | {
            "status_id": pa.array(cols["status_id"], pa.binary(16)),
            "region": [region] * n,
            "rx_time": pa.array(cols["rx_time"], ts),
        }
    )
    for c in SCHEMA["tables"]["observer_status"]:
        if c["name"] not in table.column_names:
            table = table.append_column(c["name"], pa.array([None] * n, ARROW_TYPES[c["type"]]))
    pq.write_table(table, d / f"part-{len(list(d.iterdir()))}.parquet")


def test_load_dedups_and_orders(tmp_path: Path) -> None:
    base = to_us(datetime(2026, 12, 14, 17, tzinfo=UTC))
    _write_status(
        tmp_path,
        "MCO",
        {
            "status_id": [b"a" * 16, b"a" * 16, b"b" * 16, b"c" * 16],
            "observer_id": ["aa11", "aa11", "aa11", "bb22"],
            # The retained replay repeats row "a" later; the earliest copy is kept.
            "rx_time": [base + 10, base + 500, base + 20, base],
            "status": ["online", "online", "offline", "online"],
            "noise_floor_dbm": pa.array([-112, -112, None, 0], pa.int16()),
        },
    )
    root = str(tmp_path)
    got = observer_status(connect(root), root, "MCO", base, base + H_US)
    assert got == {
        "AA11": [
            StatusRow(base + 10, "online", noise_floor_dbm=-112),
            StatusRow(base + 20, "offline"),
        ],
        "BB22": [StatusRow(base, "online", noise_floor_dbm=0)],
    }
    assert observer_status(connect(root), root, "SEA", base, base + H_US) == {}


# --- the document ------------------------------------------------------------------------

RAW = {"lat": 28.538123, "lon": -81.379234}  # observers' raw advert positions (private)


def _doc(run_hash1: TopologyRun) -> dict[str, Any]:
    obs = sorted(k for k in run_hash1.graph.nodes if run_hash1.graph.nodes[k]["observer"])
    phone, rpt = obs[0], obs[1]
    rows = [
        StatusRow(
            run_hash1.from_us + i * H_US,
            "online",
            "v1.11.0",
            "910.525,62.5,7,5",
            "meshcore-packet-capture/1.2.0",
            4012,
            100 + i * 3600,
            -112,
            i,
            10 * i,
            i,
            2,
        )
        for i in range(3)
    ]
    nodes = run_hash1.nodes | {
        phone: Node(phone, "companion", "Alice phone", RAW["lat"], RAW["lon"]),
        rpt: Node(rpt, "repeater", "Hilltop", RAW["lat"] + 0.1, RAW["lon"] + 0.1),
    }
    # A status row for an observer the topology never saw: unknown role, no location.
    stray = "CC" + "3" * 62
    run = replace(run_hash1, nodes=nodes, statuses={phone: rows, rpt: rows, stray: rows[:1]})
    return observers_json(run, MODEL_FLOOR)


def test_observers_json_privacy(run_hash1: TopologyRun) -> None:
    doc = _doc(run_hash1)
    text = json.dumps(doc)
    entries = doc["observers"]
    assert isinstance(entries, list) and len(entries) == 3
    # No raw coordinate, as a number or as text; every location on the grid.
    for v in (RAW["lat"], RAW["lon"], RAW["lat"] + 0.1, RAW["lon"] + 0.1):
        assert repr(round(v, 4)) not in text
    for e in entries:
        loc = e["location"]
        assert loc is None or (round(loc["lat"], 2) == loc["lat"] and loc["grid_deg"] == 0.01)
        assert re.fullmatch(r"[0-9A-F]{8}", e["id"])
        assert e["name"] is None or e["role"] in ("repeater", "room")
    # No full key: no hex run longer than an 8-char id.
    assert not re.search(r"[0-9A-Fa-f]{9,}", text)
    assert "Alice phone" not in text and "Hilltop" in text
    assert [e["id"] for e in entries] == sorted(e["id"] for e in entries)


def test_observers_json_matches_contract(run_hash1: TopologyRun) -> None:
    doc = _doc(run_hash1)
    full = doc | {"observers": doc["observers"][:2]}  # the stray entry is all nulls
    assert _conforms(full, _contract_example("observers"), "observers") == []
    assert doc["meta"]["source"] == "topology-job"
    assert doc["model_noise_floor_dbm"] == round(MODEL_FLOOR, 1)
    e = doc["observers"][0]
    assert e["channel"] == {
        "busy_pct": 0.3,
        "tx_duty_pct": 0.0,
        "rx_errors_per_h": 1.0,
        "hours": 2.0,
    }
    assert e["noise_floor"] == {"median_dbm": -112.0, "clamped": False, "readings": 3}
    assert observers.ERROR_BITS[1] in e["error_flags"]


# --- the CLI: observers.json has its own window, ending at the newest status row ----------

OBS_KEY = "AA11" + "0" * 60


def _status_cols(times: list[int]) -> dict[str, Any]:
    return {
        "status_id": [i.to_bytes(16, "big") for i in range(len(times))],
        "observer_id": [OBS_KEY.lower()] * len(times),
        "rx_time": times,
        "status": ["online"] * len(times),
    }


def _read(out: Path, region: str, name: str) -> dict[str, Any]:
    p = out / "summaries" / f"region={region}" / f"{name}.json"
    doc: dict[str, Any] = json.loads(p.read_text(encoding="utf-8"))
    return doc


def test_no_receptions_writes_only_observers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A fresh live observer: status rows, no packet heard yet. Only observers.json, so the
    region is not listed with an empty topology."""
    root, out = tmp_path / "parquet", tmp_path / "out"
    last = to_us(datetime(2026, 12, 14, 17, 58, 42, 500_000, tzinfo=UTC))
    _write_status(root, "MCO", _status_cols([last - H_US, last]))
    argv = ["topology", "--root", str(root), "--region", "MCO", "--out", str(out)]
    assert cli.main(argv) == 0
    capsys.readouterr()
    files = [p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()]
    assert files == ["summaries/region=MCO/observers.json"]
    doc = _read(out, "MCO", "observers")
    # Ends at the newest status row rounded up to the second; same length as topology's.
    assert doc["meta"]["window"] == {"from": "2026-12-13T17:58:43Z", "to": "2026-12-14T17:58:43Z"}
    [e] = doc["observers"]
    assert (e["id"], e["status"], e["last_seen"]) == ("AA110000", "online", "2026-12-14T17:58:00Z")
    assert (e["role"], e["location"]) == (None, None)
    assert _conforms(doc | {"observers": []}, _contract_example("observers"), "observers") == []


def test_status_newer_than_last_reception_is_included(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, out = tmp_path / "parquet", tmp_path / "out"
    shutil.copytree(HASH1, root)
    last_rx = max_rx_us(connect(str(root)), str(root), "SEA")
    assert last_rx is not None
    newest = last_rx + 3 * H_US  # past the topology window's end
    _write_status(root, "SEA", _status_cols([last_rx - H_US, newest]))
    assert cli.main(["topology", "--root", str(root), "--out", str(out)]) == 0
    capsys.readouterr()
    topo, doc = _read(out, "SEA", "topology"), _read(out, "SEA", "observers")
    assert topo["meta"]["window"]["to"] == rfc3339((last_rx // 1_000_000 + 1) * 1_000_000)
    assert doc["meta"]["window"]["to"] == rfc3339((newest // 1_000_000 + 1) * 1_000_000)
    [e] = doc["observers"]
    assert e["last_seen"] == rfc3339(newest - newest % 60_000_000)

    # An explicit --from/--to sets both windows.
    frm, to = rfc3339(last_rx - 2 * H_US), rfc3339(last_rx)
    argv = ["topology", "--root", str(root), "--out", str(out), "--from", frm, "--to", to]
    assert cli.main(argv) == 0
    capsys.readouterr()
    want = {"from": frm, "to": to}
    assert _read(out, "SEA", "topology")["meta"]["window"] == want
    doc = _read(out, "SEA", "observers")
    assert doc["meta"]["window"] == want
    [e] = doc["observers"]  # only the older row is in this window
    assert e["last_seen"] == rfc3339(last_rx - H_US - (last_rx - H_US) % 60_000_000)


def test_no_receptions_explicit_window_writes_only_observers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Same as above with --from/--to: observers.json alone, with exactly that window."""
    root, out = tmp_path / "parquet", tmp_path / "out"
    last = to_us(datetime(2026, 12, 14, 17, 58, 42, 500_000, tzinfo=UTC))
    _write_status(root, "MCO", _status_cols([last - 3 * H_US, last]))
    frm, to = "2026-12-14T12:00:00Z", "2026-12-14T16:00:00Z"
    argv = ["topology", "--root", str(root), "--region", "MCO", "--out", str(out)]
    assert cli.main([*argv, "--from", frm, "--to", to]) == 0
    capsys.readouterr()
    files = [p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()]
    assert files == ["summaries/region=MCO/observers.json"]
    doc = _read(out, "MCO", "observers")
    assert doc["meta"]["window"] == {"from": frm, "to": to}
    [e] = doc["observers"]  # only the older row is in the window
    assert e["last_seen"] == "2026-12-14T14:58:00Z"
