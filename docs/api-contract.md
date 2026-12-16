# API contract (v1)

The read-only REST API (Go, Phase 5) serves JSON summaries that the analytics jobs (Python) write.
**This file is the contract between those two lanes.** Analytics writes exactly these shapes to
`s3://meshtwin/summaries/region={REGION}/{name}.json`; the API validates and serves them. A change here
needs both lanes and the verifier.

## Conventions

- Base path `/api/v1`. `GET` only. JSON, UTF-8, `snake_case`.
- Every response has an `meta` envelope:
  ```json
  "meta": {
    "schema_version": 1,
    "region": "SEA",
    "generated_at": "2026-11-09T14:00:00Z",
    "window": {"from": "2026-11-08T14:00:00Z", "to": "2026-11-09T14:00:00Z"},
    "source": "topology-job"
  }
  ```
- Times are RFC 3339 UTC. SNR/RSSI in dB/dBm with one decimal place.
- **Errors:** `{"error": {"code": "not_found", "message": "no topology for region XYZ yet"}}` with HTTP
  400 (`bad_request`), 404 (`not_found`) or 503 (`not_ready`: the job hasn't produced this summary yet).
- Caching: `Cache-Control: max-age=60`, and `ETag` = hash of the summary file.

## Privacy rules (enforced by tests in both lanes)

1. **Locations are grid cells, never points.** `location` is the centre of a 0.01° cell (≈1.1 km N–S,
   ≈0.75 km E–W in Seattle): a value on the 0.01° grid, so at most two decimals (JSON writes 47.60 as `47.6`). `"location": {"lat": 47.62, "lon": -122.35, "grid_deg": 0.01}`.
   A node without an advertised location has `"location": null`.
2. **Node ids are an 8-hex-character key prefix** (`"id": "351FC1F9"`), not the full key. That's enough to be
   unique in a region, and short enough to be a label rather than an identity. A node seen **only as a hop hash**
   has the hash itself as its id, 2–6 hex characters (e.g. `"id": "C2"`): that's all that is known.
3. **Names only for infrastructure.** `name` is set for repeaters and room servers (named public
   infrastructure) and is `null` for companions, which are personal devices.
4. No message content, ever. There isn't any to give: payloads aren't stored.

## Endpoints

### `GET /healthz`, `GET /readyz`
Liveness: `200 ok`. Readiness: `200 ready` once the summary store is reachable, else `503`.

### `GET /api/v1/regions`
Regions with at least one summary.
```json
{
  "regions": [
    {"region": "SEA", "updated_at": "2026-11-09T14:00:00Z", "nodes": 87, "links": 241,
     "summaries": ["topology", "resilience", "residuals", "surprising", "profiles", "placement", "coverage", "passes", "observers", "terrain"]}
  ]
}
```
- `updated_at` is the newest `generated_at` among the **data** summaries. Terrain doesn't count (it changes only with
  the DEM), so a region with only `terrain` listed has `"updated_at": null`.
- `nodes` and `links` come from the topology summary and are `null` while it doesn't exist.

### `GET /api/v1/regions/{region}/topology`
The inferred link graph for the latest window. Source: the hourly topology job (Phase 3).
Query: `min_confidence` (0.5–1, default 0.5): drop less certain links. The topology job exports only links with
confidence ≥ 0.5, and resilience is computed on those, so the API can filter upward but not below 0.5.
Filtering only removes links: node `degree` and `stats` stay as the job computed them (the slider declutters the map; the API is not a second analytics engine).
```json
{
  "meta": {"schema_version": 1, "region": "SEA", "generated_at": "2026-11-09T14:00:00Z",
           "window": {"from": "2026-11-08T14:00:00Z", "to": "2026-11-09T14:00:00Z"}, "source": "topology-job",
           "data_sources": {"live": 412833, "replay": 0, "synthetic": 0, "unknown": 0}},
  "stats": {"receptions": 412833, "flood_receptions": 301277, "observers": 8,
            "nodes": 87, "links": 241, "ambiguous_hop_share": 0.38, "unresolved_hops": 112},
  "nodes": [
    {"id": "351FC1F9", "role": "repeater", "name": "SEA-RPT-01",
     "location": {"lat": 47.62, "lon": -122.35, "grid_deg": 0.01},
     "observer": true, "degree": 9, "last_heard": "2026-11-09T13:58:12Z"},
    {"id": "0562C16B", "role": "companion", "name": null,
     "location": {"lat": 47.54, "lon": -122.11, "grid_deg": 0.01},
     "observer": false, "degree": 2, "last_heard": "2026-11-09T12:03:40Z"}
  ],
  "links": [
    {"a": "351FC1F9", "b": "3491927B",
     "observations": 1840,
     "confidence": 0.97,
     "snr_db": {"median": 6.5, "p10": 2.0, "p90": 9.8, "samples": 1211},
     "rssi_dbm": {"median": -101.0, "samples": 1211},
     "first_seen": "2026-11-08T14:00:31Z", "last_seen": "2026-11-09T13:59:58Z"}
  ]
}
```
- `meta.data_sources` (topology only; optional, so older summaries without it stay valid): where the window's
  reception rows came from, from the Parquet `data_source` column (schema v2). All four keys, integers ≥ 0:
  `{"live": 412833, "replay": 0, "synthetic": 0, "unknown": 0}`. `unknown` counts schema v1 rows, written before
  the column existed. The console labels the region Live / Replay / Synthetic / Mixed from these counts.
- `role`: `repeater` | `companion` | `room` | `sensor` | `unknown`. `unknown` means never advertised: either seen only
  as a hop hash (id = that 2–6 hex hash) or an observer known from its MQTT topic (normal 8-hex id). An advert-less
  observer counts as a relay only with self-echo evidence (see `analytics/README.md`).
- `confidence`: probability the link exists given the hop-hash ambiguity (see `analytics/` README).
- `snr_db` / `rssi_dbm`: only from receptions where this link was the **last hop** into an observer (the only
  hop the radio measures) or from TRACE packets. `null` if never measured.

### `GET /api/v1/regions/{region}/resilience`
Single points of failure in the relay network. Source: the hourly topology job (Phase 3).
```json
{
  "meta": {"schema_version": 1, "region": "SEA", "generated_at": "2026-11-09T14:00:00Z",
           "window": {"from": "2026-11-08T14:00:00Z", "to": "2026-11-09T14:00:00Z"}, "source": "topology-job"},
  "baseline": {"nodes": 87, "reachable_pairs": 3610, "reachable_share": 0.97},
  "single_points_of_failure": [
    {"id": "7F3A0B12", "name": "SEA-RPT-14", "role": "repeater",
     "location": {"lat": 47.71, "lon": -122.30, "grid_deg": 0.01},
     "articulation_point": true,
     "reachable_pairs_lost": 612, "reachable_share_after": 0.81,
     "nodes_cut_off": 14, "confidence": 0.88}
  ],
  "bridges": [
    {"a": "7F3A0B12", "b": "1C44D0E9", "reachable_pairs_lost": 340, "confidence": 0.91}
  ]
}
```
- Reachability counts **relay-aware** paths: only repeaters forward floods, so a companion never connects two others.
- `single_points_of_failure` is sorted by `reachable_pairs_lost`, descending. Only nodes that lose > 0 pairs are listed.
- `nodes_cut_off`: nodes that lose all reachability to the **largest** relay-connected group when this node is removed.
  A SPOF inside a smaller island can lose many pairs yet cut 0 nodes off from the main group; read it together with
  `reachable_pairs_lost`.
- `confidence`: the lowest confidence among the links the finding depends on.

### `GET /api/v1/regions/{region}/links/residuals`
Predicted vs observed SNR per measured link. Source: the nightly propagation job (Phase 4).
Query: `sort=residual|abs_residual|observations` (default `abs_residual`), `limit` (default 100, max 1000).
```json
{
  "meta": {"schema_version": 1, "region": "SEA", "generated_at": "2026-11-09T03:00:00Z",
           "window": {"from": "2026-11-02T03:00:00Z", "to": "2026-11-09T03:00:00Z"}, "source": "propagation-job"},
  "model": {"name": "fspl+knife-edge", "version": "1", "dem": "Copernicus GLO-30"},
  "summary": {"links": 198, "median_abs_residual_db": 4.1, "rmse_db": 6.3, "bias_db": -1.2,
              "measured_floor_links": 12},
  "links": [
    {"a": "351FC1F9", "b": "3491927B", "distance_km": 8.4,
     "predicted_snr_db": 3.2, "observed_snr_db": 6.5, "residual_db": 3.3, "samples": 1211,
     "line_of_sight": false, "fresnel_clearance": 0.42, "diffraction_loss_db": 9.7, "confidence": 0.97,
     "noise_floor_dbm": -112.0, "noise_floor_source": "measured"}
  ]
}
```
- `residual_db = observed − predicted`. Positive means the link is better than the model expects.
- `fresnel_clearance` is the smallest (ground clearance below the ray) / (first Fresnel zone radius) along the path:
  a ratio, not a percentage. Negative means the ground blocks the line of sight; ≥ 0.6 is the usual "clear" rule.
- All `sort` orders are descending: `residual` puts links much better than the model first; ties break on `a`, then `b`.
- `summary.median_abs_residual_db`, `rmse_db` and `bias_db` are `null` when `links` is 0 (a 0 would claim a perfect fit).
- `model.dem` is `"Copernicus GLO-30"` or `"flat (no DEM)"` when the job ran without terrain.
- Published `distance_km` is measured between the **snapped** cell centres (0.1 km), so it reveals nothing finer than `location`.
- **Receiver noise floor (Observer telemetry Phase B, additive).** Each link also carries
  `"noise_floor_dbm": -112.0, "noise_floor_source": "measured"`: the floor its `predicted_snr_db` was computed with.
  An observer's SNR is measured against the noise at its own site, so the prediction uses the same floor.
  - The receiver is the link end that is an observer; when both are, the one that contributed more samples (tie: the
    lower `id`). `observed_snr_db` still pools both ends' samples; only the floor comes from one observer. With
    the default radio the computed floor is −120.0 dBm, so `measured_clamped` currently equals `model` numerically.
  - `measured`: the median of that observer's `noise_floor_dbm` readings in `meta.window`, nulls and `0`
    ("not calibrated") excluded. `measured_clamped`: that median is −120, the firmware's clamp, meaning "at or below
    −120", so the floor used is `min(model floor, −120)`. `model`: no reading, so the computed floor (kTB + noise
    figure over the bandwidth), as before.
  - `summary.measured_floor_links` counts links with a source other than `model`.
  - Links in both `surprising` lists carry the same two fields (for `predicted_strong_but_never_seen`, the receiver
    is whichever end is an observer, by the same rule; no samples, so the tie goes to the lower `id`). The coverage raster keeps the computed floor: it predicts for a
    handheld anywhere, whose noise nobody measured.

### `GET /api/v1/regions/{region}/links/surprising`
Where the model and reality disagree most. Source: the nightly propagation job (Phase 4).
```json
{
  "meta": {"schema_version": 1, "region": "SEA", "generated_at": "2026-11-09T03:00:00Z",
           "window": {"from": "2026-11-02T03:00:00Z", "to": "2026-11-09T03:00:00Z"}, "source": "propagation-job"},
  "observed_but_predicted_impossible": [
    {"a": "351FC1F9", "b": "9E10AA03", "distance_km": 31.2, "predicted_snr_db": -19.5,
     "observed_snr_db": 1.0, "samples": 42, "confidence": 0.74,
     "noise_floor_dbm": -120.0, "noise_floor_source": "model",
     "possible_reasons": ["hop-hash misattribution", "ducting", "DEM misses a tall mast"]}
  ],
  "predicted_strong_but_never_seen": [
    {"a": "3491927B", "b": "C0FFEE01", "distance_km": 2.1, "predicted_snr_db": 11.0,
     "both_active": true, "noise_floor_dbm": -120.0, "noise_floor_source": "measured_clamped",
     "possible_reasons": ["building clutter", "antenna/feedline fault", "node misconfigured"]}
  ]
}
```

### `GET /api/v1/regions/{region}/links/{a}/{b}/profile`
The terrain profile under one link, for the link inspector's chart. Source: the nightly propagation job, which
writes the profiles to 16 shard files (see Storage below); the API reads one shard and returns one entry.
`{a}` and `{b}` are node ids (2–8 hex, as in topology) in either order. 404 `not_found` if the pair has no profile.
The response keeps the stored orientation: `profile.a` is always index 0, whichever order the URL used.
```json
{
  "meta": {"schema_version": 1, "region": "SEA", "generated_at": "2026-11-09T03:00:00Z",
           "window": {"from": "2026-11-02T03:00:00Z", "to": "2026-11-09T03:00:00Z"}, "source": "propagation-job"},
  "model": {"name": "fspl+knife-edge", "version": "1", "dem": "Copernicus GLO-30"},
  "params": {"freq_mhz": 910.525, "k_factor": 1.333, "grid_deg": 0.01},
  "profile": {
    "a": "351FC1F9", "b": "3491927B", "distance_km": 8.4,
    "antenna_a_m": 10.0, "antenna_b_m": 10.0,
    "ground_m": [52.1, 54.0, 61.3, 58.2],
    "bulge_m": [0.0, 1.5, 1.5, 0.0],
    "fresnel_r1_m": [0.0, 15.4, 15.4, 0.0],
    "line_of_sight": false, "fresnel_clearance": -0.31, "diffraction_loss_db": 8.9
  }
}
```
- **Privacy: the path runs between the two snapped 0.01° cell centres, not the nodes' exact positions.** An elevation
  sequence along the exact path could be matched against the public DEM to recover a location, so exact paths never
  leave analytics. `distance_km` is the same snapped distance as in residuals (0.1 km).
- Arrays have the same length `n` (2 ≤ n ≤ 256), sampled at equal spacing from `a` (index 0) to `b` (index n−1):
  sample `i` is at `distance_km × i / (n − 1)`. Values in metres, one decimal.
  - `ground_m`: DEM elevation (same GLO-30 + `GridTerrain` interpolation as the model).
  - `bulge_m`: effective Earth-curvature rise `d1·d2 / (2·k·R)`; the chart draws terrain as `ground_m + bulge_m`.
  - `fresnel_r1_m`: first Fresnel zone radius `sqrt(λ·d1·d2/d)`; 0 at both ends.
- Line of sight runs from `ground_m[0] + antenna_a_m` to `ground_m[n−1] + antenna_b_m`.
- `line_of_sight`, `fresnel_clearance`, `diffraction_loss_db` are the model's values **for this grid-cell path**, computed
  by the same function the model uses. They can differ from the same link's numbers in `links/residuals`, which come
  from exact positions. The UI says so.
- Profiles exist for topology links whose two nodes have locations in **different** cells (same-cell links have no
  meaningful profile).
- **Storage (sharded, Console Phase 6):** `summaries/region={REGION}/profiles/{s}.json` for `s` in `0`–`9`, `A`–`F`, where
  `s` is the first character of the pair's **smaller** id (ids upper-cased, compared as strings). Each shard is
  `{"meta", "model", "params", "profiles": [<profile>, ...]}` holding only pairs of that shard; all 16 are always
  written (an empty list is valid), with identical `meta`/`model`/`params`. Shards are never served whole.
  Why: at 5× the SEA fixture (3,747 profiles) a single file was 9.1 MB, over the 8 MB summary cap.
  The shards are **not** even: the smaller of two random hex digits leans low, so shard `s` gets about (31 − 2s)/256
  of the pairs (shard 0 ≈ 12 %, shard F ≈ 0.4 %). Measured at 5×: 11.7 KB – 1.57 MB per shard, shard 1 the largest.
  The busiest shard reaches the cap at about 19,000 profiles (≈ 5× the 5× run). A rule that spreads evenly (XOR of
  the two ids' first hex digits, still order-independent) would raise that about threefold; it is a recorded
  follow-up, not done.
- All profile fields are required and non-null; a pair stored in the wrong shard makes the shard invalid.
  Ids in the URL match case-insensitively. Written as compact JSON. An oversized or invalid shard is refused whole
  (lookups in that shard 503, others unaffected), never truncated.
- `/regions` lists `profiles` when all 16 shards exist and are valid.

### `GET /api/v1/regions/{region}/placement`
Where the next repeater would help most. Source: the nightly placement job (Phase 5).
Query: `top` (default 10, max 50).
```json
{
  "meta": {"schema_version": 1, "region": "SEA", "generated_at": "2026-11-09T04:00:00Z",
           "window": {"from": "2026-11-02T04:00:00Z", "to": "2026-11-09T04:00:00Z"}, "source": "placement-job"},
  "method": {"grid_deg": 0.01, "candidates_scored": 1600, "antenna_height_m": 10, "model": "fspl+knife-edge v1",
             "dem": "Copernicus GLO-30", "spofs_checked_top": 50},
  "candidates": [
    {"rank": 1, "location": {"lat": 47.68, "lon": -122.21, "grid_deg": 0.01},
     "score": 0.83,
     "coverage_gain_nodes": 11,
     "spofs_removed": ["7F3A0B12"],
     "reachable_pairs_gained": 540,
     "new_links": [{"to": "351FC1F9", "predicted_snr_db": 5.5}, {"to": "1C44D0E9", "predicted_snr_db": 2.0}]}
  ]
}
```
- Candidate locations are grid cells by construction, so they need no snapping.
- `score` is in [0, 1] and relative to the run: 0.7 × pairs gained / best pairs gained + 0.3 × SPOFs removed / total SPOFs.
- `spofs_removed` is computed only for the `method.spofs_checked_top` cells with the most pairs gained; other cells show `[]` (never over-claims).
- `method.dem` is `"Copernicus GLO-30"` or `"flat (no DEM)"`, as in residuals.

### `GET /api/v1/regions/{region}/coverage`
Predicted coverage: for every 0.01° cell, the best SNR the model predicts at a handheld in that cell from any
repeater or room server. Source: the nightly placement job (Console Phase 7), on the same grid, DEM and model.
```json
{
  "meta": {"schema_version": 1, "region": "SEA", "generated_at": "2026-11-12T02:17:00Z",
           "window": {"from": "2026-11-05T02:17:00Z", "to": "2026-11-12T02:17:00Z"}, "source": "placement-job"},
  "method": {"grid_deg": 0.01, "model": "fspl+knife-edge v1", "dem": "Copernicus GLO-30",
             "tx_height_m": 10, "rx_height_m": 2, "max_distance_km": 30, "snr_floor_db": -7.5, "transmitters": 37},
  "grid": {"north": 47.91, "west": -122.62, "rows": 1, "cols": 3},
  "snr_db": [-3.5, -2.0, null]
}
```
- `snr_db` is row-major, `rows × cols` long (a real SEA grid is about 60 × 80). Row 0 is the north row, column 0 the west column:
  cell `(r, c)` is centred at `lat = north − r × grid_deg`, `lon = west + c × grid_deg`.
- `north` and `west` are cell centres (integer multiples of 0.01°, as `round(x, 2)` gives). The grid is placement's
  candidate grid (located nodes' box plus one cell), water included: coverage over water is real.
- A value is the best predicted SNR (dB, rounded to 0.5) over all transmitters within `max_distance_km`; `null` when
  there is none. Values below `snr_floor_db` are kept: the console picks its own margin over the floor.
- **Transmitters are placed at their snapped cell centres, not their raw positions.** A continuous field computed from
  a raw position would reveal it to well under a cell; from the centre it reveals nothing the topology doesn't.
- Transmitters are the located nodes with role `repeater` or `room` (they forward floods); `method.transmitters`
  counts them. `method.dem` as in placement.
- The API refuses (503) a document whose `snr_db` length isn't `rows × cols`, whose `rows × cols` exceeds 250,000,
  whose `north`/`west` isn't on the 0.01° grid, or whose `method.grid_deg` isn't 0.01 (finer cells would break
  the ~1 km rule).
- `/regions` lists `coverage` when the document exists and is valid.
- With no located nodes the job writes an empty grid (`rows: 0`); the API refuses it like any invalid document, so
  the region simply doesn't list `coverage`.
- Right next to a transmitter the model predicts SNRs far above anything a LoRa radio reports (free space over
  tens of metres, no receiver saturation). The value stays as predicted; the console clamps its colour scale.

### `GET /api/v1/regions/{region}/passes`
Predicted satellite passes over the region's ground station (Satellite Phase B). Source: the passes job
(`meshtwin-analytics passes`), SGP4 on CelesTrak elements, horizon mask from the same GLO-30 terrain.
```json
{
  "meta": {"schema_version": 1, "region": "MCO", "generated_at": "2026-12-02T00:27:26Z",
           "window": {"from": "2026-12-02T00:27:26Z", "to": "2026-12-03T00:27:26Z"}, "source": "passes-job"},
  "station": {"location": {"lat": 28.54, "lon": -81.38, "grid_deg": 0.01}, "antenna_agl_m": 2.0},
  "method": {"model": "SGP4", "terrain": "Copernicus GLO-30", "freq_mhz": 436.0, "min_elevation_deg": 0.0,
             "horizon_mask_deg": {"min": -0.04, "max": 3.1, "mean": 0.6, "max_km": 50.0}},
  "satellites": [
    {"norad_id": 25544, "name": "ISS (ZARYA)", "element_epoch": "2026-12-01T07:54:03Z",
     "element_age_hours": 40.1, "stale": false,
     "passes": [
       {"rise": "2026-12-02T13:21:13Z", "peak": "2026-12-02T13:25:08Z", "set": "2026-12-02T13:29:02Z",
        "duration_s": 469, "max_elevation_deg": 7.4, "peak_azimuth_deg": 123.4, "min_range_km": 1655,
        "fspl_db_at_min_range": 149.6,
        "visible": {"start": "2026-12-02T13:21:40Z", "end": "2026-12-02T13:29:02Z", "duration_s": 442},
        "partial": false}
     ]}
  ]
}
```
- **The station is computed at its snapped cell centre, not its raw position** (privacy rule 1). Pass times to the
  second against public orbits are a function of the station position, so the job snaps before computing anything;
  the outputs then reveal nothing finer than the cell. The per-azimuth horizon mask is never served (only
  min/max/mean), and no raw orbital elements are (CelesTrak's redistribution terms are unverified).
- `meta.window` is the prediction window, **in the future** (`from` = run time). `stale` is true when the elements are
  more than 72 h old at `window.to`; SGP4 error grows ~1–3 km/day from the epoch.
- Passes are sorted by `rise` within a satellite. `visible` is the part above both 0° and the terrain mask, `null` when
  terrain hides the whole pass. `partial` marks a pass cut by the window edge (its `rise` or `set` is the edge).
- `min_range_km` is whole km; angles one decimal; `fspl_db_at_min_range` one decimal at `method.freq_mhz` (one
  frequency for all satellites in v1).
- The API refuses (503) a document whose `station.location` isn't on the 0.01° grid, with more than 50 satellites or
  more than 500 passes per satellite, with an angle out of range (elevation −90…90, azimuth 0…360), a `norad_id`
  outside 1…999,999,999, a `rise`/`peak`/`set` out of order, or a `visible` window outside `[rise, set]`.
- `/regions` lists `passes` when the document exists and is valid. It is not a data summary: like `terrain`, it
  doesn't count towards `updated_at`.

### `GET /api/v1/regions/{region}/observers`
Observer health and channel load (Observer telemetry Phase B). Source: the topology job, from the
`observer_status` table (`schema/schema.md`) over `meta.window`. **Its window ends at the newest status row, not the
newest reception** (same length as the topology window): an observer reports health whether or not it hears packets,
and a region with status rows but no receptions yet (a fresh live observer) still gets this document. Such a region
lists only `observers` (and `passes`, if it has a station), with `updated_at: null`. Observers with no status rows are not listed; with none at all the job writes
`"observers": []` (window: the topology window) and the console hides the panel. An observer that stops reporting
stays listed in its last state (usually the LWT `offline`) with its `last_seen`, which is what a health view should
show: "offline since …", not a disappearance. Rows whose `status` isn't `online`/`offline` are ignored, stats included.
```json
{
  "meta": {"schema_version": 1, "region": "MCO", "generated_at": "2026-12-14T18:00:00Z",
           "window": {"from": "2026-12-13T18:00:00Z", "to": "2026-12-14T18:00:00Z"}, "source": "topology-job"},
  "model_noise_floor_dbm": -120.0,
  "observers": [
    {"id": "351FC1F9", "role": "companion", "name": null, "location": {"lat": 28.54, "lon": -81.38, "grid_deg": 0.01},
     "status": "online", "last_seen": "2026-12-14T17:58:00Z",
     "firmware_version": "v1.11.0", "radio": "910.525,62.5,7,5", "client_version": "meshcore-packet-capture/1.2.0",
     "battery_mv": 4012, "uptime_s": 86400, "reboots": 0, "outages": 1,
     "noise_floor": {"median_dbm": -112.0, "clamped": false, "readings": 288},
     "channel": {"busy_pct": 3.4, "tx_duty_pct": 0.2, "rx_errors_per_h": 1.5, "hours": 23.9},
     "error_flags": ["cad_timeout"]},
    {"id": "9E10AA03", "role": "repeater", "name": "MCO-RPT-01", "location": null,
     "status": "offline", "last_seen": "2026-12-14T12:00:00Z",
     "firmware_version": "v1.11.0", "radio": "910.525,62.5,7,5", "client_version": "meshcoretomqtt/1.0.5",
     "battery_mv": 3850, "uptime_s": 3600, "reboots": 1, "outages": 2,
     "noise_floor": {"median_dbm": -120.0, "clamped": true, "readings": 40},
     "channel": {"busy_pct": 1.1, "tx_duty_pct": 0.4, "rx_errors_per_h": 0.0, "hours": 5.5},
     "error_flags": []}
  ]
}
```
- One entry per observer, sorted by `id`. `role` is from the observer's adverts (`repeater`, `room`, `companion`,
  `sensor`; null if it never advertised). `id`, `name` and `location` follow the privacy rules: `location` is the
  observer's advertised position snapped (null if it never advertised one), `name` only for a repeater or room server.
- Latest-row fields (`status`, `firmware_version`, `radio`, `client_version`, `battery_mv`, `uptime_s`,
  `error_flags`) come from the observer's newest row with that field non-null; null when none has it. `status` is the
  newest row's. `last_seen` is that row's `rx_time` **rounded down to the minute**: device on/off times to the second
  are more than a health view needs.
- `reboots`: drops in `uptime_s` between consecutive rows. `outages`: online → offline transitions (two `offline`
  in a row count once, the bridge sends two per Ctrl+C). A window that opens on an `offline` row doesn't count it:
  the transition happened before the window.
- `noise_floor`: median over the window's readings (nulls and `0` excluded), one decimal; `clamped` is true when the
  median is −120 (the firmware's clamp: "at or below"). `null` when there are no readings. `model_noise_floor_dbm` is
  the computed floor the coverage model uses, for comparison.
- `channel` is from counter deltas between consecutive rows **of the same uptime run** (a reboot resets the counters;
  the pair across it is skipped). A pair counts only if `uptime_s` grew, no counter went down, and the airtime delta
  is no larger than the uptime delta: bad counters are skipped, not turned into a `busy_pct` over 100. `hours` is the
  device uptime those pairs cover. `busy_pct` = Δ(`rx_air_s` + `tx_air_s`) /
  Δ`uptime_s` × 100, `tx_duty_pct` = Δ`tx_air_s` / Δ`uptime_s` × 100, one decimal; `rx_errors_per_h` =
  Δ`recv_errors` per hour, over the pairs that have `recv_errors` (null on older firmware; `null` when no pair has
  it, even if `busy_pct` is set). `rx_air_s` is estimated from parsed frames only, so `busy_pct` is a lower bound.
  `channel` is `null` when no pair has the counters.
- `error_flags` decodes the bitmask: 1 `event_queue_full`, 2 `cad_timeout`, 4 `start_rx_timeout`; unknown bits as
  `bit_<n>` with n the bit index (value 8 → `bit_3`). From the newest non-null bitmask. Empty list when 0.
- The API refuses (503) a document with an `id` that isn't 8 hex characters, a non-null `name` whose `role` isn't
  `repeater` or `room`, a `location` off the 0.01° grid, a null `last_seen`,
  a `last_seen` with seconds, a `status` other than `online`/`offline`, a negative count, or a percentage outside
  0…100.
- `/regions` lists `observers` when the document exists and is valid. Like `passes`, it doesn't count towards
  `updated_at` (it changes with every status message, not with the mesh data).

### `GET /api/v1/regions/{region}/terrain.json`
Metadata for the 3D map's elevation tiles. Source: the terrain job (`meshtwin-analytics terrain-tiles`, Console
Phase 2). The tiles are sampled from **the same GLO-30 mosaic and bilinear interpolation (`GridTerrain`) the
propagation model uses**, so the 3D map shows the ground the model saw.
```json
{
  "meta": {"schema_version": 1, "region": "SEA", "generated_at": "2026-11-11T03:00:00Z",
           "window": null, "source": "terrain-job"},
  "encoding": "mapbox", "tile_size": 256, "minzoom": 8, "maxzoom": 12,
  "bounds": [-122.6, 47.3, -121.8, 47.9],
  "dem": "Copernicus GLO-30",
  "tiles": 112
}
```
- `meta.window` is `null`: terrain isn't data from a time window. This is the only summary where it may be null.
- `bounds` is `[west, south, east, north]` in degrees, snapped **outward** to 0.1°. It's the coverage box, not a node location.
- `encoding: "mapbox"` (Terrain-RGB): `elevation_m = -10000 + (R × 65536 + G × 256 + B) × 0.1`.
- `tiles` is the number of PNG tiles written (for the readiness check and benchmarks).
- `dem` is always `"Copernicus GLO-30"`: the job refuses to run without a DEM rather than publish flat tiles.

### `GET /api/v1/regions/{region}/terrain/{z}/{x}/{y}.png`
One 256 × 256 Terrain-RGB PNG in XYZ (slippy-map, Web Mercator) numbering. Stored at
`summaries/region={REGION}/terrain/{z}/{x}/{y}.png`.
- `z`, `x`, `y` are decimal integers with `0 ≤ z ≤ 14` and `0 ≤ x, y < 2^z`; anything else is `400 bad_request`.
- A tile outside `bounds` or the zoom range is `404 not_found` (the map then shows no relief there; it is not an error for the UI).
- The API serves the bytes as `image/png` only after checking the PNG signature and a 1 MB size cap. Same `ETag`
  rule as JSON; `Cache-Control: max-age=3600` (terrain changes only when the DEM does).
- Privacy: elevation tiles contain no node data. They are still limited to the region's bounds.

### `GET /api/v1/status`
Ingest health for the console's status strip (Console Phase 5). The API runs fixed PromQL instant queries against
the Prometheus it is configured with (`-prometheus-url` / `PROMETHEUS_URL`) and returns the numbers. Not per region.
```json
{
  "as_of": "2026-11-11T21:30:00Z",
  "ingest": {
    "messages_per_s": 10.4,
    "sync_lag_s": 412,
    "spool_bytes": 1610000000,
    "spool_max_bytes": 2147483648,
    "storage_up": false,
    "mqtt_connected": true
  }
}
```
| field | PromQL |
|---|---|
| `messages_per_s` | `sum(rate(meshtwin_ingest_messages_total{result="ok"}[5m]))` |
| `sync_lag_s` | `max(meshtwin_ingest_spool_oldest_age_seconds)` |
| `spool_bytes` | `sum(meshtwin_ingest_spool_bytes)` |
| `spool_max_bytes` | `sum(meshtwin_ingest_spool_max_bytes)` |
| `storage_up` | `min(meshtwin_ingest_storage_up)`; true when the value is 1 (any ingester down → false) |
| `mqtt_connected` | `min(meshtwin_ingest_mqtt_connected)`; true when the value is 1 |
- Each field is `null` when its query returns no series (e.g. no ingester scraped yet). Numbers keep one decimal for
  rates and seconds, integers for bytes. `as_of` is when the API ran the queries.
- `503 not_ready` when no Prometheus URL is configured or Prometheus can't be reached or answers with an error
  (all six queries succeed or the whole response is 503: partial nulls would look like "no series").
- The `== 1` comparison happens in the API, not in PromQL: PromQL's `==` filters, so `min(x) == 1` would return no
  series (null) for a down ingester instead of false.
- The queries are constants in the API: nothing from the request reaches Prometheus. Results are cached for 10 s
  (`Cache-Control: max-age=10`), so any number of open consoles costs Prometheus at most six queries per 10 s.
- Privacy: aggregate counters only, no node or location data.

### `GET /`, `/assets/*`, `/basemap/{name}.pmtiles`
The console (`web/`, Console Phase 6) replaces the Leaflet map page. It only calls the endpoints above.
- `/` serves `index.html` with `Cache-Control: no-cache`; `/assets/*` are Vite's content-hashed files with
  `Cache-Control: public, max-age=31536000, immutable`. Both come from `web/dist` embedded in the binary at image
  build time (`-static-dir` overrides it for development and e2e builds).
- `/basemap/{name}.pmtiles` serves a Protomaps extract from `-basemap-dir` / `BASEMAP_DIR` with HTTP Range support
  (PMTiles reads byte ranges). `name` is `[a-z0-9-]{1,32}`. Off when the directory isn't set: 404, and the console
  falls back to hillshade only.
- CSP for all responses: `default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:;
  font-src 'self'; connect-src 'self'; worker-src blob:; child-src blob:; frame-ancestors 'none'; base-uri 'none';
  form-action 'none'`. MapLibre runs its tile workers from `blob:` URLs and decodes images to `blob:`; nothing loads
  from another origin.

## Versioning
Additive changes (new fields) keep `v1`; clients ignore unknown fields. Removing or renaming a field, or
changing its meaning, means `/api/v2` and a bump of `meta.schema_version`.
