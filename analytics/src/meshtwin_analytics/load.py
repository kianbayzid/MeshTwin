"""DuckDB queries over the ingester's Parquet. Filters are pushed into SQL so DuckDB
prunes partitions (region) and row groups (rx_time) instead of Python filtering rows.

Times are handled as integer microseconds since the epoch (UTC) inside analytics.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from .model import ROLE_NAMES, Node
from .storage import table_glob

# route_type 0 TRANSPORT_FLOOD and 1 FLOOD: the path is the relays actually traversed.
# Direct routes list hops still to go, so they are not evidence of links (protocol.md 2).
FLOOD_ROUTES = (0, 1)
TRACE_PAYLOAD = 9  # path bytes are SNR samples, not hashes
# schema v2 data_source values; schema v1 files have no column and count as "unknown".
DATA_SOURCES = ("live", "replay", "synthetic", "unknown")


@dataclass(frozen=True)
class Reception:
    rx_us: int
    observer: str
    hops: tuple[str, ...]
    origin: str | None  # full key only (ADVERT, ANON_REQ); 2-hex src ids are too ambiguous
    snr_db: float | None
    rssi_dbm: float | None


@dataclass(frozen=True)
class Counts:
    receptions: int
    flood_receptions: int
    observers: int
    data_sources: dict[str, int]  # reception rows per DATA_SOURCES key, all keys present


def to_us(t: datetime) -> int:
    """Exact integer microseconds (float timestamp() would round)."""
    delta = t - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def _src(root: str, table: str) -> str:
    # union_by_name: one window can mix schema v1 and v2 files (v2 added data_source).
    return (
        f"read_parquet('{table_glob(root, table)}', hive_partitioning = true, union_by_name = true)"
    )


def _no_files(e: duckdb.IOException) -> bool:
    """The table's glob matched nothing: no data yet. Any other IO error (S3, auth) is real."""
    return "No files found that match the pattern" in str(e)


def max_rx_us(
    con: duckdb.DuckDBPyConnection, root: str, region: str, table: str = "receptions"
) -> int | None:
    """Latest rx_time in `table` (receptions, observer_status), or None if the region (or the
    whole root) has none yet."""
    try:
        row = con.execute(
            f"SELECT epoch_us(max(rx_time)) FROM {_src(root, table)} WHERE region = ?",
            [region],
        ).fetchone()
    except duckdb.IOException as e:
        raise_unless_missing_table(e, root)
        return None
    return None if row is None or row[0] is None else int(row[0])


def raise_unless_missing_table(e: duckdb.IOException, root: str) -> None:
    """Return (the table has no files yet: no data) or raise. An empty root (fresh cluster
    before the first flush) has nothing to glob, like an empty region. Any other IO error
    (S3, auth, permissions) still raises."""
    if not _no_files(e):
        raise e
    # DuckDB says the same for a local root that is missing or a file: a typo or a missing
    # mount must fail, not skip forever.
    if not root.startswith("s3://") and not Path(root).is_dir():
        raise FileNotFoundError(f"--root {root} is not an existing directory") from e


def _window_sql() -> str:
    # Bounds are integer microseconds; comparing rx_time to a timestamp (not epoch_us(rx_time)
    # to an int) lets DuckDB use the Parquet min/max statistics to skip row groups.
    ts = "make_timestamp(?::BIGINT)::TIMESTAMPTZ"
    return f"region = ? AND rx_time >= {ts} AND rx_time < {ts}"


def _receptions(root: str) -> str:
    """Receptions in the window, one row per reception_id. At-least-once delivery (MQTT QoS 1
    redelivery, spool re-uploads) can put the same reception in two files (schema.md). The window
    predicate stays inside the subquery so Parquet statistics still prune row groups. Keep the
    earliest copy: rx_time can be ingester receive time, which differs between redeliveries.
    shortcut: copies straddling the window edge count once per window, upgrade if windows overlap.
    Params: region, frm, to."""
    return f"""(SELECT * FROM {_src(root, "receptions")} WHERE {_window_sql()}
              QUALIFY row_number() OVER (PARTITION BY reception_id ORDER BY rx_time) = 1)"""


def counts(con: duckdb.DuckDBPyConnection, root: str, region: str, frm: int, to: int) -> Counts:
    row = con.execute(
        f"""SELECT count(*),
                   count(*) FILTER (WHERE route_type IN {FLOOD_ROUTES}),
                   count(DISTINCT observer_id)
            FROM {_receptions(root)}""",
        [region, frm, to],
    ).fetchone()
    assert row is not None
    # UNION BY NAME with an empty typed row adds data_source as NULL when every file is v1.
    by_source = con.execute(
        f"""SELECT coalesce(data_source, 'unknown'), count(*)
            FROM (SELECT * FROM {_receptions(root)}
                  UNION ALL BY NAME SELECT NULL::VARCHAR AS data_source WHERE false)
            GROUP BY 1""",
        [region, frm, to],
    ).fetchall()
    sources = dict.fromkeys(DATA_SOURCES, 0)
    for source, n in by_source:
        # Values outside the enum would break the contract's fixed keys; count them as unknown.
        key = source if source in sources else "unknown"
        sources[key] += int(n)
    return Counts(int(row[0]), int(row[1]), int(row[2]), sources)


def flood_receptions(
    con: duckdb.DuckDBPyConnection, root: str, region: str, frm: int, to: int
) -> list[Reception]:
    """Flood, non-TRACE receptions in [frm, to): the only rows that show traversed links."""
    rows = con.execute(
        f"""SELECT epoch_us(rx_time), observer_id, path_hops,
                   CASE WHEN length(src_id) = 64 THEN upper(src_id) END,
                   snr_db, rssi_dbm
            FROM {_receptions(root)}
            WHERE route_type IN {FLOOD_ROUTES} AND payload_type <> {TRACE_PAYLOAD}
            ORDER BY rx_time""",
        [region, frm, to],
    ).fetchall()
    return [
        Reception(int(t), obs.upper(), tuple(h.upper() for h in hops), origin, snr, rssi)
        for t, obs, hops, origin, snr, rssi in rows
    ]


@dataclass(frozen=True)
class Advert:
    node: Node
    rx_us: int


def latest_adverts(
    con: duckdb.DuckDBPyConnection, root: str, region: str, frm: int, to: int
) -> dict[str, Advert]:
    """Latest advert per pubkey in [frm, to): the node registry (role, name, position)."""
    rows = con.execute(
        f"""SELECT upper(pubkey), role, name, lat, lon, epoch_us(rx_time)
            FROM {_src(root, "adverts")} WHERE {_window_sql()}
            QUALIFY row_number() OVER (PARTITION BY upper(pubkey) ORDER BY rx_time DESC) = 1""",
        [region, frm, to],
    ).fetchall()
    return {
        key: Advert(Node(key, ROLE_NAMES.get(int(role), "unknown"), name, lat, lon), int(t))
        for key, role, name, lat, lon, t in rows
    }


@dataclass(frozen=True)
class StatusRow:
    """One observer_status row (schema.md), only the columns analytics uses. Raw values:
    noise_floor_dbm 0 = not calibrated, -120 = clamp; counters reset on reboot."""

    rx_us: int
    status: str
    firmware_version: str | None = None
    radio: str | None = None
    client_version: str | None = None
    battery_mv: int | None = None
    uptime_s: int | None = None
    noise_floor_dbm: int | None = None
    tx_air_s: int | None = None
    rx_air_s: int | None = None
    recv_errors: int | None = None
    error_flags: int | None = None


def observer_status(
    con: duckdb.DuckDBPyConnection, root: str, region: str, frm: int, to: int
) -> dict[str, list[StatusRow]]:
    """Status rows in [frm, to) per observer key (upper-case), oldest first, one per status_id
    (the retained replay on every reconnect repeats a row; keep the earliest copy).

    The table is absent in buckets older than schema v3, synthetic runs and the fixtures:
    that is no rows, not an error.
    """
    sql = f"""SELECT upper(observer_id), epoch_us(rx_time), status, firmware_version, radio,
                     client_version, battery_mv, uptime_s, noise_floor_dbm, tx_air_s, rx_air_s,
                     recv_errors, error_flags
              FROM (SELECT * FROM {_src(root, "observer_status")} WHERE {_window_sql()}
                    QUALIFY row_number() OVER (PARTITION BY status_id ORDER BY rx_time) = 1)
              ORDER BY 1, 2, status_id"""
    try:
        rows = con.execute(sql, [region, frm, to]).fetchall()
    except duckdb.IOException as e:
        if not _no_files(e):
            raise
        return {}
    out: dict[str, list[StatusRow]] = {}
    for key, t, *rest in rows:
        out.setdefault(key, []).append(StatusRow(int(t), *rest))
    return out
