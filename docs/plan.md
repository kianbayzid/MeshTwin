# MeshTwin plan

## Phases (stop after each)
1. Protocol research → `docs/protocol.md`, Parquet schema, synthetic + replay generators
2. Go ingester (decode → Parquet → S3) in docker-compose, tests on recorded packets
3. Python topology graph + resilience analysis
4. Terrain propagation model + predicted-vs-observed report
5. Placement recommender + Go API + map page
6. Containers, k3d, Helm, CronJobs, observability
7. DDIL buffering + chaos demo
8. CI, security scanning, README

## Decisions (2026-11-04)
- Region: **Seattle (SEA)**. Synthetic network and Phase 4 DEM tile cover the Seattle area.
- Coordinates: **stored raw** in private S3 storage and **snapped to ~1 km at every output** (API, JSON, map). A test enforces it.
- Test capture: **record from a public source, then anonymize** (remap pubkeys, shift coordinates consistently) before it enters the repo.
- Generator + replay: **Go**, in the ingest module. They double as the ingester's synthetic and replay modes.

## Phase 1 detail

### What the sources already confirm (cited in protocol.md)
- Wire format (`src/Packet.cpp` `readFrom`):
  `header(1) | transport_codes(4, only if route ∈ {0,3}) | path_len(1) | path(count×size) | payload(rest)`
- `header`: bits 0–1 route type, bits 2–5 payload type (REQ, RESPONSE, TXT_MSG, ACK, ADVERT, GRP_TXT, … TRACE, CONTROL, RAW_CUSTOM), bits 6–7 payload version.
- `path_len`: low 6 bits = hop count, top 2 bits = (hash size − 1). So hop hashes are **1, 2 or 3 bytes**; 4 is reserved. Older firmware is always 1 byte, which means only 256 values, so collisions are guaranteed in any real region.
- Packet hash = SHA-256(payload_type ‖ payload) truncated (plus path_len for TRACE). It **excludes the path**, so the same packet heard by N observers via different routes has one hash. That is the dedup and join key.
- SNR on the radio is int8 in quarter-dB steps.
- Observer MQTT: topic `meshcore/{IATA}/{OBSERVER_PUBKEY}/packets` (+ `/status`). The JSON payload has numeric fields as strings and a `raw` hex string. `path` shows up inconsistently: a `"C2 -> E2"` string in one tool, an array in another, and only on direct routes.
  → **Decision: decode `raw` as the source of truth.** Use the JSON only for observer id, IATA, timestamp, SNR, and RSSI.

### Still to verify in Phase 1 (will be marked UNVERIFIED until checked)
- ADVERT payload layout (pubkey 32 B, timestamp, 64 B signature, appdata flags / lat-lon / name): check `src/Mesh.cpp` and `src/helpers/AdvertDataHelpers.*`.
- `MAX_HASH_SIZE` (expect 8 B, which matches the 16-hex `hash` field in the JSON): check `MeshCore.h`.
- Flood path semantics: each repeater appends its own hash on retransmit, so the observer's direct neighbor is the last hop.
- Whether the observer's `SNR` is the last-hop SNR only (expected: yes).

### Deliverables
1. `docs/protocol.md`: wire format, field tables, worked hex decode example, hash-collision analysis, source links.
2. `docs/data-sources.md`: brokers and their terms, rate-limit policy.
3. `schema/`: Parquet schema v1 (see below) + `schema.md`.
4. Synthetic generator: places N nodes in a region with a simple distance/SNR link model, floods packets through the known graph, and emits NDJSON in the exact observer JSON format with valid `raw` bytes. It writes **ground truth** (true nodes and links; SPOFs are derived from the true graph in Phase 3) next to the NDJSON so Phase 3 can be scored against it.
5. Replay reader: streams NDJSON at 1×/N×/max speed. It is shared by the ingester's replay mode.
6. `testdata/`: generated sample + ground truth (real capture → Phase 2).
7. Tests: golden-byte decode tests, a generator round-trip test (generate → decode → recover graph), and a collision test using forced 1-byte hashes.

### Status: done (2026-11-04)
- Final schema: `schema/schema.json` + `schema/schema.md`. It changed from the draft: added `reception_id`,
  because `packet_hash` is not unique per row, and switched to hex `path_hops` and `trace_snr_db`.
- **Moved to Phase 2:** recording the real capture and the anonymizer. A broker has to pass
  the terms check in `docs/data-sources.md` first, and the capture only matters once the ingester exists.

## Phase 2: done (2026-11-08)
- Ingester: `ingest/cmd/ingester` (live / replay / synthetic), `internal/ingest` (convert, partitioned writer, S3),
  `internal/source` (MQTT), metrics and health endpoints, graceful drain on SIGTERM.
- Two live settings, per the user's request: `deploy/compose/own-observer.env` and `deploy/compose/public-broker.env`.
  Synthetic stays for unit tests and CI only. Real captures come from the two settings.
- Capture tooling: `RECORD_FILE` on the ingester + `cmd/anonymize`. Workflow in `docs/recording.md`.
- `meshdecode` CLI for demos.
- Open: no real capture yet (needs an observer or a broker read account); MinIO end-to-end run pending
  the user's OK on the `pgsty/minio` image.

## Phase 3: done (2026-11-09), pending the user's review
- Agent workflow set up first: `.claude/agents/*`, hooks, `docs/api-contract.md`, `docs/ai-workflow.md`.
- go-engineer: `LocalStore` + `-local-dir`, fixtures `testdata/parquet/sea-seed1-2h-{hash1,hash3}`, region validation at the topic.
- protocol-researcher: relay roles, advert cadence (47 h), hash-width default. Recorded in protocol.md §2.
- analytics-engineer: `analytics/` (topology, hop resolution, resilience, evaluation, contract JSON).
- Follow-ups: synthetic advert cadence is unrealistic (go lane); EM-lite prior refinement for collisions like `60` (analytics).

## Phase 4: done (2026-11-08), pending the user's review
- protocol-researcher: US preset (910.525 MHz / 62.5 kHz / SF7 / CR5), TX 22 dBm, SX1262 floors, P.526-16 equations, Copernicus licence + attribution, 3DEP fallback.
- analytics-engineer: `terrain.py` (GLO-30 reader via tifffile + imagecodecs, `fetch-dem`), `propagation.py` (FSPL + single knife-edge behind `PropagationModel`), `compare.py` (`residuals.json`, `surprising.json`).
- Follow-ups: SNR saturation near +14 dB inflates residuals on strong links; "never seen" list hits its cap (margin to tune on real data); ~~Deygout or P.526 §4.5 Bullington for multiple ridges~~ (Deygout, done 2026-12-16, see the end of this file); generator CR5 comment (go lane).

## Phase 5: done (2026-11-09), pending the user's review
- analytics-engineer: `placement.py` + `placement` CLI (0.01° candidate cells, new links via the `PropagationModel`, relay-aware gain, SPOFs removed for the top 50). Contract gained `method.dem`, `method.spofs_checked_top`.
- go-engineer: `api/` module (contract endpoints, ETag/304, local + S3 stores, 8 MB cap, metrics, CSP) and the embedded Leaflet map (replaced by the 3D console, `docs/frontend.md`, 2026-11-11).
- **Validation before serving:** every summary is decoded, checked against an allow-list of the contract's key paths and types,
  privacy rules applied (0.01° cells in range, 2–8 hex ids, names only for repeater/room, RFC 3339 times), then re-encoded;
  the raw file is never served. Took four verifier rounds; each round's bypasses are now test cases.
- Design limit: free-text fields (repeater names, reasons) are not policed; snapping in analytics is the primary control.
- Follow-ups: model calibration from residuals (placement ranking saturates); Dockerfile for the API (Phase 6, platform lane); S3 store untested against MinIO.

## Phase 6: done (2026-11-09), pending the user's review
- Decision (user): **SeaweedFS (official `chrislusf/seaweedfs`) replaces MinIO** as the S3 store, in compose and k3d. pgsty/minio was never approved.
- Tooling: k3d 5.9.0 and Helm 4.3.1 installed with winget (user approved).
- go-engineer: summary freshness gauge in the API. platform-engineer: Dockerfiles (digest-pinned), compose, k3d, Helm chart, CronJobs, Prometheus/Grafana.
- platform-engineer: `api/` + `analytics/` Dockerfiles, every base image pinned by digest; compose on SeaweedFS + an `api` service; `deploy/k3d/cluster.yaml`; Makefile (`cluster images deploy smoke lint clean`); chart `deploy/helm/meshtwin` (SeaweedFS, ingester, API x2, 3 CronJobs, Prometheus, Grafana); `dashboards/meshtwin.json` + `alerts.yml`.
- Verifier rounds: platform FAIL once (compose mosquitto not digest-pinned; no empty-secret guard on SeaweedFS in the chart), analytics FAIL once (Windows rename race in `fetch_glo30`, caught by its own new test). Both fixed; hardening added: SeaweedFS NetworkPolicy, kube API on 127.0.0.1.
- API readiness probe hits `/api/v1/regions`, which keeps the freshness gauge current without user traffic.
- Follow-ups: ingester starts its HTTP server only after S3 answers (startupProbe + one cold-start restart; go lane); Prometheus on emptyDir; our images have tags, not digests, until there's a registry (Phase 8); OSM tiles for a public deploy.

## Phase 7: done (2026-11-10), pending the user's review
- Goal: no data loss across storage outages, flapping links and ingester restarts; bounded memory and disk; drain throttled on limited links.
- go-engineer: disk spool behind the Store interface (fsync, content-addressed keys, so re-uploads are idempotent), newest-first drain with a rate limit, oldest-first eviction at a cap, start without S3, MQTT QoS 1 + persistent session option, `cmd/mqttreplay` test publisher, spool metrics.
- platform-engineer: spool PVC, Recreate strategy, QoS 1 for own-observer only (public brokers stay QoS 0), DDIL dashboard row + alerts, `make chaos` (storage outage, flapping, ingester killed mid-outage, limited link) ending in a zero-loss check by distinct `reception_id`.
- Known gap by design: SIGKILL loses rows still in memory; QoS 0 loses messages while the ingester is down.
- Verifier rounds: Go 4 (storage never retried when the spool write failed; QoS 1 backlog dropped by the rate cap; out-of-order PUBACKs, unbounded goroutines and a send-on-closed-channel panic; then comments), analytics 1, platform 1. Final design: one MQTT worker acks in arrival order, QoS 1 throttles instead of dropping.
- Added read-side dedup by `reception_id` in analytics: delivery is at-least-once.
- `make chaos`: 4 scenarios, zero loss (4,337/4,337, 0 duplicates). Numbers in benchmarks.md.
- Follow-ups: mosquitto restart untested; cluster left on `flushAge=15s` until `make deploy`.
- Phase 8 fixed: startup log wording, scenario d's check, the `expected > 0` guard, the mosquitto checksum, the duplicated comment.

## Phase 8: done (2026-11-10), pending the user's review
- Goal: every check that a reviewer would run, automated; known vulnerabilities gated; an SBOM per image; a README.
- go-engineer: golangci-lint v2 config per module (56 + 13 findings fixed; 27 `//nolint`, each one rule with a reason). Real fixes it surfaced: anonymizer RNG PCG → ChaCha8 (PCG state is recoverable from outputs), API local store `os.OpenInRoot` (blocks symlink escape; absolute symlinks now refused), errors wrapped with `%w`. Dependency bumps: brotli, klauspost/compress (reachable per govulncheck), x/net (Trivy HIGH). Startup log wording.
- platform-engineer: `.github/workflows/ci.yml` (go, python, helm + Trivy config, images + Trivy gate + Syft SBOM, k3d smoke), actions pinned by SHA, tools by digest, downloads by SHA-256; pip removed from the analytics image; `USER` in the smoke/chaos Dockerfiles; Phase 7 platform follow-ups (scenario d check as a tested script, `expected > 0`, mosquitto checksum, smoke values work on a deployed cluster).
- Lead: README.md, CI pins in data-sources.md, numbers in benchmarks.md.
- Verifier rounds: Go 1 + follow-ups, platform 1 (combined final PASS). `make smoke` passed with the new images.
- Follow-ups: the workflow has never run on GitHub (needs `git init` + a remote); local `make smoke` can test a stale image because the tag doesn't change (CI builds fresh); one empty reply during an API rolling restart (not investigated); analytics on bookworm has 98 unfixable HIGH/CRITICAL (Debian trixie later); x/crypto advisory fixed only in a pre-release; Trivy DB not cached.

## Next (decided 2026-11-12, stop after each)
Console phases 1–6 are recorded in `docs/frontend.md`.
1. **Console Phase 7: predicted coverage raster.** Done (2026-11-13): analytics `coverage.json` from the placement
   job, `GET /regions/{region}/coverage`, map layer + margin slider (`docs/frontend.md`).
2. **Live feed + several regions.** The user's MeshCore radio on USB (stock companion firmware) →
   `meshcore-packet-capture` on the Windows PC → the cluster's broker (own-observer setting). meshcoretomqtt needs a
   custom repeater build and doesn't support Windows (`docs/protocol.md` §5). Topology refresh from hourly to minutes; status strip shows live vs synthetic.
   - Several regions: done (2026-11-16, verifier PASS; golangci-lint and `make smoke` not run, Docker down). Helm
     `regions: [SEA, …]` + `bbox:` map per region → one ingester subscribed to every region's topic (`MQTT_TOPIC` is
     a comma list) and four CronJobs per region, `<release>-<region>-<job>`, labelled `meshtwin/region`. Same
     schedules for all regions, so N regions = N× the job load at each slot. Upgrading renames the CronJobs.
   - Live vs synthetic, backend half: done (2026-11-25, verifier PASS). Parquet schema v2 adds `data_source`
     (live | replay | synthetic, from the ingester's mode) to both tables; analytics reads v1 + v2 together (v1 rows
     = `unknown`) and topology meta carries `data_sources` counts (`docs/api-contract.md`). `testdata/parquet` stays
     v1 (the compatibility case) until regenerated. UI half on `Frontend` (c0f8b72): the status strip shows "Data:
     Live / Replay / Synthetic / Mixed · N% live / Unknown (pre-v2 data)", from a pure `provenance()` with 9 script
     cases. e2e covers it (`web/e2e/smoke.spec.ts`: the strip shows "Synthetic" on the fixture).
   - Live feed: pipeline works end to end (2026-12-01). USB radio (Orlando, `MCO`, stock US preset) →
     packet-capture → cluster broker → ingester. No MeshCore packet heard yet in 15+ min: needs another node in
     range (second board, repeater, or a better antenna spot). The radio can't capture its own adverts.
   - **Observer telemetry, Phase A: done (2026-12-01, verifier PASS).** Schema v3 adds table `observer_status`
     (27 columns from `/status`: battery, uptime, noise floor, last RSSI/SNR, airtime, packet counters, error
     bitmask; never `origin`). Ingester subscribes to `/status` next to `/packets`, writes Parquet and exports
     `meshtwin_observer_*` gauges; Grafana "Observer health" row; alerts `MeshTwinObserverStale` (15 min) and
     `MeshTwinObserverOffline` (10 min). Checked live on the user's radio, including an unplug test.
     - Decisions: `status_id` = SHA-256(observer ‖ payload timestamp ‖ raw)[:16], so retained replays dedup but two
       real messages never merge. `offline` rows use the receive time (the LWT carries connect time). Sentinels
       (noise floor 0 and −120, `"unknown"`) become null, not numbers. Gauges carry observer + region only (bounded
       labels); noise floor 0 is not exported.
     - Trade-offs: one Parquet file per flush with ~1 status row (≈8 KB per 5 min per observer, 288 files/day);
       fine for a few observers, needs compaction beyond that. Outages are counted on read as online→offline
       transitions, because the bridge sends two `offline`s per Ctrl+C (`docs/protocol.md` §5).
     - Also fixed: Grafana 13 showed no data because its plugin preinstall unregisters bundled datasources on a
       read-only root fs (`GF_PLUGINS_PREINSTALL_DISABLED=true`; `make smoke` now checks the datasource health).
     - Follow-ups: deploying with `regions={MCO}` only leaves the MCO analytics jobs failing (`NoReceptionsError`,
       3 retries per run) and the SEA `MeshTwinSummaryStale` alerts firing; an empty region should skip cleanly
       (fixed in 31db9e8: no receptions is a skip, not a failure).
       A real reboot (reset button) is not yet tested.
   - **Observer telemetry, Phase B (done 2026-12-16, pending the user's review):** measured noise floor into the coverage model (−120 as censored, "at or
     below"), observer health in the console, channel-busy reading. Changes the API contract.
     - Decided (user, 2026-12-14): the floor is **per observer**: only links an observer receives use its measured
       median; the coverage raster keeps the computed floor (no one measured a handheld's noise; n = 1 observer
       can't speak for a region). All three parts in this phase.
     - Contract (`docs/api-contract.md`): residuals/surprising links gain `noise_floor_dbm` + `noise_floor_source`
       (`measured` / `measured_clamped` / `model`); new `GET /regions/{region}/observers` from the topology job
       (health, reboots, outages, noise floor, channel busy %, decoded error flags; `last_seen` to the minute).
     - Order: analytics (read `observer_status`, floor in residuals, `observers.json`) ∥ API (endpoint + validation)
       → verifier → merge `Backend` into `Frontend` → console panel → verifier. No platform change: the topology
       CronJob already runs per region.
     - Backend half: verifier PASS (2026-12-14; golangci-lint not run, not installed). Checked end to end: analytics
       output from a constructed `observer_status` file served 200 by the real API binary. Open, not blocking: two
       observers sharing an 8-hex prefix would get the same `id` (neither side checks); no API test pins
       `rx_errors_per_h: null` with `busy_pct` set. With the default radio the model floor is −120.0 dBm, the same
       as the firmware clamp, so `measured_clamped` changes nothing until the radio settings do.
     - Fix (2026-12-16, verifier PASS): the topology job's window ended at the newest reception, so a region with an
       observer but no packets yet (MCO) got no `observers.json`, and health lagged to the last packet. Now
       `observers.json` has its own window ending at the newest status row, and is the only file written for a region
       without receptions (`/regions` lists it with `updated_at: null`; the map ignores it). Every other output is
       byte-identical to before. Old bug, not fixed: explicit `--from/--to` with no `receptions` table exits 1.
     - Console (2026-12-16, verifier PASS, on `Frontend`): sidebar "Observers" across all regions, offline first;
       link inspector shows the floor a prediction used (`docs/frontend.md`). Numbers in `docs/benchmarks.md`,
       questions 34–36 in `docs/interview-prep.md`.
     - Decided (lead, 2026-12-16): duplicate 8-hex observer ids are an accepted risk, not handled: two keys in one
       region collide with odds ~2⁻³² per pair, the same odds privacy rule 2 already accepts for node ids.
     - Follow-ups done (2026-12-16, verifier PASS): real `observers.json` in `api/testdata` (analytics CLI output);
       an explicit `--from/--to` with no receptions table, or none for the region, writes nothing (or only
       `observers.json`) and exits 0 instead of crashing or writing an empty topology.
     - Web follow-ups done (2026-12-16, verifier PASS, on `Frontend`): the observers e2e test runs on the real
       fixture (clock pinned so minute-rounded text can't flake: was 1 in 15, now 40/40); each observers poll aborts
       the previous one. Real residuals need a second MeshCore node in range.
3. **City lookup.** Search a city in the console → its region code from a bundled airport list (no outside calls from
   the browser) → whether a feed carries that region → collection starts in the cluster (not from a public API button:
   the API stays read-only) → terrain fetched for the area → map once enough has been heard (hours, not instantly:
   brokers are live streams without history).
   - Depends on a **LetsMesh subscribe-only, full-access (role 2) account**, to be requested from the operator
     (draft written 2026-11-12). Role 3 strips SNR/RSSI, which the model needs. Until then only regions the user's own radio hears.
   - A region's feed is read only after its terms are checked (`docs/data-sources.md` rule), per community.
4. **Satellite LoRa telemetry (TinyGS).** The same predicted-vs-observed question with one end in orbit: TLEs
   (CelesTrak) + SGP4 for passes, slant-range FSPL, each station's horizon mask from the GLO-30 terrain, compared with
   received satellite packets (SNR by elevation angle). Reuses ingest/Parquet/DDIL, the link budget, residuals and the
   console. Smallest version first: one station, analytics only, written up with numbers.
   - Needs a second ESP32 + SX126x board for TinyGS firmware (one radio can't run MeshCore and TinyGS together).
   - Checked 2026-11-12 (`docs/data-sources.md`): **TinyGS network data has no third-party access** (no public API or
     feed, no reuse licence; ask terms@tinygs.com in writing), so the comparison is our own station only (n = 1).
     Board: the **433 MHz** Heltec V3 (LoRa satellites are at 400–470 MHz). Stock firmware keeps only the last packet;
     history needs a GPL fork with a local MQTT publisher (code not yet reviewed). Orbits from CelesTrak as CSV/JSON
     (OMM; new catalog numbers have no TLE), under its one-download-per-2-hours rule. Log which satellite auto-tune had
     the radio on, or "no reception" is ambiguous. Station locations are snapped like node locations.
   - **Satellite Phase A: pass predictor (done 2026-12-01, verifier PASS on round 2; round 1 failed on untested
     azimuth, curvature and partial-pass properties found by mutation; matches Skyfield within 0.7 s / 0.13°).** Analytics only, `meshtwin-analytics
     passes`: CelesTrak OMM (by `CATNR`, cached, politeness rules in `docs/data-sources.md`) → SGP4 (`sgp4`
     library, Vallado's reference code) → TEME → Earth-fixed (GMST, polar motion ignored: metres) → station az/el/
     slant range → passes (rise, peak, set, max elevation) → terrain horizon mask from GLO-30 (k = 4/3, as the
     propagation model) → visible part of each pass → FSPL at the slant range. Output `passes.json` with the station
     snapped to ~1 km; the mask itself is not output (a 1° terrain profile around the exact station is a
     fingerprint). Element age is reported; TLE/OMM error grows ~1–3 km/day, so old elements are flagged.
     - Not in A: predicted SNR (needs each satellite's EIRP, **UNVERIFIED** per satellite), API/console, receive
       side. Tests use synthetic elements; no raw elements committed.
   - **Satellite Phase B: passes in the API and console (done 2026-12-13).** Console: sidebar "Satellite passes"
     (`docs/frontend.md`); no sky track, the contract serves only the peak azimuth. Contract:
     `GET /api/v1/regions/{region}/passes` (`docs/api-contract.md`). Order: contract (lead) → analytics writes the
     summary (`--region`, S3, station from env `STATION_LAT/LON`) ∥ API endpoint + validation → verifier → platform
     (a `passes` CronJob per region with a station; station from a Kubernetes Secret, never Helm values; OMM cache on
     a small PVC; `backoffLimit: 0` so a CelesTrak error is never retried; stale alert at 2× schedule) → verifier →
     merge into `Frontend` → console (next-pass list + sky track) → verifier. Default satellite list from
     protocol-researcher (active LoRa satellites, cited in `docs/data-sources.md`).
5. **Multi-ridge terrain model (done 2026-12-16, verifier PASS, pending the user's review).** Phase 4 follow-up.
   analytics-engineer: `FsplDeygout` (`fspl+deygout` v2) replaces the single knife edge. Deygout with three edges at
   most: the main edge (the old single-edge loss, unchanged) plus the dominant edge on each side of it. Bullington was
   rejected: its one equivalent edge is optimistic too, which is the problem being fixed. Contract shape unchanged; the
   model name is free text. Result on SEA (`docs/benchmarks.md`): bias −14.9 → −0.4 dB but RMSE 19.1 → 22.0 dB and
   19 observed links now predicted impossible. The synthetic generator has no terrain, so neither number validates
   the model; a real capture does. Follow-ups: API fixtures and `docs/frontend.md` still name `fspl+knife-edge v1`
   (examples only; regenerate fixtures with the next SEA demo rebuild; frontend.md on `Frontend`).
