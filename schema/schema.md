# Parquet schema v3

`schema.json` is the machine-readable source of truth. The Go writer (Phase 2) and the Python
reader (Phase 3) each have a test that fails if they drift from it. This file explains *why*
the schema looks the way it does.

## Layout in object storage

```
s3://meshtwin/{table}/region=SEA/date=2026-11-04/hour=13/part-<writer>-<seq>.parquet
```
Hive-style partitions, so DuckDB and Polars prune by region and time without reading files. One
hour is the unit the hourly topology CronJob reads.

## `receptions`: one row per (packet, observer, reception)

| column | why |
|---|---|
| `schema_version` | in every row, so a reader can handle mixed old/new files during a migration |
| `reception_id` | **per-row identity for idempotent writes and DDIL dedup.** `SHA-256(observer_id ‖ observer timestamp ‖ raw)[:16]`. An MQTT redelivery or a buffered-file resync of the same message gives the same id. Two genuine receptions differ in timestamp. 16 bytes because 8 would give a ~3% birthday collision chance at 10⁹ rows. |
| `packet_hash` | firmware packet identity (path excluded). Joins all receptions of one transmission. **Not unique per row**: an observer can hear one packet several times via different relays. |
| `observer_id` | observer public key (hex), from the topic |
| `region` | IATA code from the topic |
| `rx_time` | observer timestamp if it has a UTC offset, else ingester receive time (see protocol.md §5) |
| `route_type`, `payload_type`, `payload_version` | header fields |
| `path_hash_size`, `hop_count` | from `path_len`. Size is needed to interpret hops and to measure how ambiguous they are. |
| `path_hops` | hop hashes as uppercase hex strings, oldest first. Hex rather than binary so SQL can match them to keys: `starts_with(pubkey, hop)`. Empty for TRACE. |
| `trace_snr_db` | direct TRACE only: per-hop SNR from the path bytes |
| `snr_db`, `rssi_dbm` | last-hop link quality measured by the observer. Null if missing. |
| `payload_len` | size only. **Payload bytes are not stored** (data minimization: they're ciphertext we have no business keeping) |
| `src_id`, `dst_id` | plaintext endpoint ids where the payload exposes them: 64-hex full key (ADVERT/ANON_REQ source) or 2-hex prefix (V1 1-byte hash). Null otherwise. |
| `data_source` | provenance: `live`, `replay` or `synthetic`, the ingester's `-mode`. The console must say whether a region shows real or generated data. Per row, not per file or region, so a bucket that mixes sources stays countable. Replay writes `replay`: a capture file does not record where it came from. Dictionary-encoded like `region`. Added in v2. |

Not stored: transport codes (no analytic use yet), `score`, the JSON's redundant `path`/`route`/`len`.

## `adverts`: decoded public ADVERT fields, one row per reception

Same key columns as `receptions`, plus `pubkey`, `name`, `role`, `advert_time` (sender clock, which is
often wrong on nodes without GPS), `lat`/`lon` at full precision or null, and `data_source` (as in `receptions`).

**Privacy:** `lat`/`lon` are exact here because the terrain model needs them. This bucket is private.
Everything downstream that leaves the analytics layer (API, JSON summaries, map) snaps
coordinates to the ~1 km grid, and a test enforces that.

One row per reception rather than per advert keeps the ingester stateless. Analytics takes the
latest advert per `pubkey`.

## `observer_status`: one row per observer status message (added in v3)

Observers (meshcore-packet-capture, meshcoretomqtt) publish `meshcore/{IATA}/{KEY}/status` with device
health. The ingester derives the `/status` filter from each `.../packets` filter, so `MQTT_TOPIC` is
unchanged. Status is published **retained**: every (re)subscribe replays the last message.

| column | why |
|---|---|
| `schema_version`, `observer_id`, `region`, `data_source` | as in `receptions`; observer and region come from the **topic**. A different JSON `origin_id` is counted (`meshtwin_ingest_status_origin_mismatch_total`) and not stored; `DEVICE` is a sentinel, not a mismatch. |
| `status_id` | per-row dedup key, `SHA-256(observer_id ‖ payload timestamp ‖ raw payload)[:16]` like `reception_id`. The retained replay on every reconnect yields the same id, so it is idempotent; it is not dropped, because the first retained message after a restart may be new. |
| `rx_time` | message `timestamp` if it has a UTC offset, else receive time (same rule as `receptions`). **Except `offline`:** the LWT's timestamp is when the bridge *connected*, so offline rows use the receive time. |
| `status` | `online` / `offline` as sent. Required: a message without it is dropped as malformed. |
| `model`, `firmware_version` | explain behaviour differences between observers (e.g. a firmware with a known RX bug). Null if absent or `unknown`. |
| `radio` | `freq,bw,sf,cr` string as sent, not parsed: an observer on other radio settings hears nothing of the mesh, which this makes visible. Null if absent, `unknown` or `0,0,0,0`. |
| `client_version` | bridge tool and version as sent (e.g. `meshcore-packet-capture/dev-122d959`), so mixed tools are distinguishable. Not sensitive. |
| `battery_mv` | int32: mV, may exceed int16 on 12 V+ packs |
| `uptime_s` | int64 seconds; a drop between rows means a reboot |
| `noise_floor_dbm`, `last_rssi_dbm` | int16 dBm. Noise floor is the receiver's sensitivity limit: a noisy site hears less, which the coverage model must not mistake for missing nodes. Stored raw: **0 = not calibrated yet** (treat as unknown), **-120 = the firmware's clamp floor** (censored: true value may be lower). |
| `last_snr_db` | float32 dB, 0.25 dB steps |
| `tx_air_s`, `rx_air_s` | int64 seconds of airtime since boot: duty cycle and channel load. `rx_air_s` is estimated, from parsed frames only. |
| `recv`, `sent`, `flood_rx`, `flood_tx`, `direct_rx`, `direct_tx`, `recv_errors` | int64 device totals since boot; reset on reboot, so analytics takes deltas between consecutive rows of the same uptime run. `recv` counts every frame including unparseable ones; `flood_rx + direct_rx` count parsed frames only. `recv`/`sent` fall back to the aliases `packets_received`/`packets_sent`. |
| `queue_len` | int32 outbound queue length at report time |
| `error_flags` | int32 holding a uint16 **bitmask**, not a count, sticky since boot: 1 event queue full, 2 CAD timeout, 4 startRX timeout. From `stats.errors` (meshcoretomqtt: `debug_flags`). |

Every stats column is nullable: `stats` can be missing entirely (LWT, clean-shutdown offline), each
group (core, radio, packets) independently, and `recv_errors` can be an explicit JSON null on older
firmware. A fractional or out-of-range number becomes null; a non-number drops the message. Stats can
be stale (cached, re-sent with a new timestamp; an unchanged `uptime_s` is the tell): stored as-is.
Unknown extra keys (`repeat`, `internal_heap`) are ignored.

**Privacy:** the node's name (`origin`) and any location keys are **not stored** (observers are often
companions: personal devices). No known status format carries a location, but the decoder only
declares the kept fields, so anything else never reaches a row; a test enforces it.

## Types and encoding notes
- Row groups: target ~128 MB uncompressed or one hour, whichever comes first (tuned in Phase 2, with
  numbers in benchmarks.md).
- Compression: zstd. Hex strings (`observer_id`, `path_hops`) are low-cardinality and dictionary-encode well.
- Evolution: add columns only (at the end) and bump `schema_version`. Never repurpose a column.

## Migrations

**v1 → v2** (additive): `data_source` appended to both tables. It is non-null in every v2 file, but
v1 files do not have the column at all, so readers must handle both: read with
`union_by_name` (DuckDB `read_parquet(..., union_by_name = true)`), which yields null for v1 rows,
and report those rows as `unknown`. v1 files are not rewritten; `testdata/parquet` stays v1 as the
backward-compatibility case.

**v2 → v3** (additive): new table `observer_status`. `receptions` and `adverts` are unchanged apart
from `schema_version` = 3 in new rows. Readers that list tables must tolerate the table being
absent (older buckets, synthetic runs, captures recorded before status was subscribed).
