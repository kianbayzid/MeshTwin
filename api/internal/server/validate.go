package server

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"slices"
	"strings"
	"time"
)

// What the validator guarantees for every summary it serves: only the
// contract's fields, of the contract's types; locations are 0.01° cells within
// lat/lon range; ids are 2-8 hex prefixes, never full keys; only repeaters and
// rooms carry names; counts are integers and confidences/shares are in [0, 1];
// times are RFC 3339; nothing beyond the decoded document is served.
//
// What it does not guarantee: the content of free-text strings (repeater
// names, possible_reasons, model.name, source). A repeater could advertise a
// name that encodes a location; names are public adverts of public
// infrastructure, and policing free text is out of scope (a design limit).
// It also does not check that values are true, only that they are shaped
// and precise enough not to reveal more than the contract allows.

// validate checks a stored summary against the contract and its privacy
// rules, and returns the bytes to serve: the validated document re-encoded,
// never the raw file. Whatever the file contains beyond what was decoded
// (trailing data, the earlier copy of a duplicated key) therefore cannot
// reach a client. The analytics jobs enforce the same rules; this is defence
// in depth, so a bug there or a hand-edited file never leaks a raw coordinate.
//
// Rules:
//   - shape: every key is one plain name (no ".", "[" or "]"), every key path
//     is in the allow-list for this summary, and its value has the allowed
//     kind (or is null); "time" values must parse as RFC 3339;
//   - any object carrying lat or lon is a 0.01° grid cell: both present, at
//     most two decimals, within [-90, 90] / [-180, 180], and grid_deg 0.01;
//   - count fields (intFields) are integers; unitFields are in [0, 1];
//   - every node id or link endpoint (id, a, b, to, spofs_removed[]) is 2-8 hex chars;
//   - distance_km has at most one decimal (0.1 km, from snapped cells);
//   - role is one of the contract's roles, and only repeaters and rooms
//     (named public infrastructure) may have a non-null name;
//   - meta.schema_version is 1 and meta.region matches the requested region;
//   - meta.window is an object, except for terrain, where it is null;
//   - terrain: see checkTerrain; profiles (shards): see checkProfiles;
//     coverage: see checkCoverage; passes: see checkPasses; observers: see checkObservers;
//   - noise_floor_source, when set, is measured, measured_clamped or model.
//
// Duplicate keys are not rejected: the decoder keeps the last one, that is the
// value checked, and it is the only one re-encoded and served.
//
// name may be a profiles shard ("profiles/0"): it is checked as profiles, and
// every pair must belong to that shard.
func validate(region, name string, data []byte) ([]byte, error) {
	name, shard, _ := strings.Cut(name, "/")
	paths, ok := allowed[name]
	if !ok {
		return nil, fmt.Errorf("no allow-list for summary %q", name)
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber() // keep numbers as written, so "47.123" is not rounded before we look at it
	var doc map[string]any
	if err := dec.Decode(&doc); err != nil {
		return nil, fmt.Errorf("not a JSON object: %w", err)
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return nil, errors.New("trailing data after the JSON document")
	}
	meta, _ := doc["meta"].(map[string]any)
	if meta == nil {
		return nil, errors.New("missing meta")
	}
	if v, _ := meta["schema_version"].(json.Number); v != "1" {
		return nil, fmt.Errorf("meta.schema_version is %v, want 1", meta["schema_version"])
	}
	if r, _ := meta["region"].(string); r != region {
		return nil, fmt.Errorf("meta.region is %q, want %q", r, region)
	}
	for k, v := range doc {
		if err := walkKey(paths, "", k, v); err != nil {
			return nil, err
		}
	}
	if name == "terrain" {
		if err := checkTerrain(doc); err != nil {
			return nil, err
		}
	} else if meta["window"] == nil {
		return nil, errors.New("meta.window is missing or null (only terrain has no window)")
	}
	if name == "profiles" {
		if err := checkProfiles(doc, shard); err != nil {
			return nil, err
		}
	}
	if name == "coverage" {
		if err := checkCoverage(doc); err != nil {
			return nil, err
		}
	}
	if name == "passes" {
		if err := checkPasses(doc); err != nil {
			return nil, err
		}
	}
	if name == "observers" {
		if err := checkObservers(doc); err != nil {
			return nil, err
		}
	}
	out, err := json.Marshal(doc)
	if err != nil {
		return nil, fmt.Errorf("re-encode: %w", err)
	}
	return out, nil
}

// walk checks the value at path and everything below it.
func walk(paths map[string]string, path string, v any) error {
	want, ok := paths[path]
	if !ok {
		return fmt.Errorf("%s: field not in the allow-list", path)
	}
	switch k := kindOf(v); {
	case want == "time" && k == "string":
		if _, err := time.Parse(time.RFC3339, v.(string)); err != nil {
			return fmt.Errorf("%s = %q is not an RFC 3339 time", path, v)
		}
	case k != "null" && k != want:
		return fmt.Errorf("%s: is a %s, want %s", path, k, want)
	}
	switch v := v.(type) {
	case map[string]any:
		if path != "meta.window" { // window.from/to are times, not link endpoints
			if err := checkObject(path, v); err != nil {
				return err
			}
		}
		for k, child := range v {
			if err := walkKey(paths, path, k, child); err != nil {
				return err
			}
		}
	case []any:
		for _, child := range v {
			if err := walk(paths, path+"[]", child); err != nil {
				return err
			}
		}
	}
	return nil
}

// walkKey walks the value under key k of the object at path. A key must be
// one plain name: "nodes[].location.lat" as a literal key would otherwise
// match an allowed path while skipping the object checks one level down.
func walkKey(paths map[string]string, path, k string, v any) error {
	if strings.ContainsAny(k, ".[]") {
		return fmt.Errorf("%s: key %q is not a plain name", path, k)
	}
	if path != "" {
		k = path + "." + k
	}
	return walk(paths, k, v)
}

// kindOf names a decoded JSON value's kind, as used in the allow-list.
func kindOf(v any) string {
	switch v.(type) {
	case map[string]any:
		return "object"
	case []any:
		return "array"
	case string:
		return "string"
	case json.Number, float64:
		return "number"
	case bool:
		return "bool"
	}
	return "null"
}

// Fields matched by key name wherever they appear as numbers. "nodes" and
// "links" are also list names; only their numeric uses (stats, baseline,
// summary counts) are checked here. antenna_height_m is a measurement, not a
// count, so it may have decimals.
var (
	intFields = []string{"degree", "observations", "samples", "nodes", "links", "receptions", "flood_receptions",
		"observers", "unresolved_hops", "reachable_pairs", "reachable_pairs_lost", "nodes_cut_off", "rank",
		"coverage_gain_nodes", "reachable_pairs_gained", "candidates_scored", "spofs_checked_top", "transmitters",
		"live", "replay", "synthetic", "unknown", // meta.data_sources row counts
		"measured_floor_links", "reboots", "outages", "readings"}
	unitFields = []string{"confidence", "score", "reachable_share", "reachable_share_after", "ambiguous_hop_share"}
)

// number is v as a float64; NaN when v is not a JSON number, so every range
// comparison with it fails.
func number(v any) float64 {
	n, ok := v.(json.Number)
	if !ok {
		return math.NaN()
	}
	f, err := n.Float64()
	if err != nil {
		return math.NaN()
	}
	return f
}

var (
	roles             = []string{"repeater", "companion", "room", "sensor", "unknown"}
	noiseFloorSources = []string{"measured", "measured_clamped", "model"}
)

func checkObject(path string, o map[string]any) error {
	_, hasLat := o["lat"]
	_, hasLon := o["lon"]
	if hasLat || hasLon {
		for _, k := range []string{"lat", "lon"} {
			if !maxDecimals(o[k], 2) {
				return fmt.Errorf("%s.%s = %v is not on the 0.01° grid", path, k, o[k])
			}
		}
		// Range catches a missing unit conversion: raw microdegrees (47606213)
		// have no decimals at all and would otherwise pass the grid check.
		if lat := number(o["lat"]); !(lat >= -90 && lat <= 90) { // !(...) also rejects NaN
			return fmt.Errorf("%s.lat = %v is out of range", path, o["lat"])
		}
		if lon := number(o["lon"]); !(lon >= -180 && lon <= 180) {
			return fmt.Errorf("%s.lon = %v is out of range", path, o["lon"])
		}
		if g, _ := o["grid_deg"].(json.Number); g != "0.01" {
			return fmt.Errorf("%s.grid_deg = %v, want 0.01", path, o["grid_deg"])
		}
	}
	for k, v := range o {
		n, isNum := v.(json.Number)
		switch {
		case !isNum:
		case slices.Contains(intFields, k) && strings.ContainsAny(string(n), ".eE"):
			return fmt.Errorf("%s.%s = %v is not an integer", path, k, v)
		case slices.Contains(unitFields, k) && !(number(n) >= 0 && number(n) <= 1):
			return fmt.Errorf("%s.%s = %v is not in [0, 1]", path, k, v)
		}
	}
	for _, k := range []string{"id", "a", "b", "to"} {
		if v, ok := o[k]; ok && !nodeID(v) {
			return fmt.Errorf("%s.%s = %v is not a 2-8 hex node id", path, k, v)
		}
	}
	if list, ok := o["spofs_removed"].([]any); ok {
		for _, v := range list {
			if !nodeID(v) {
				return fmt.Errorf("%s.spofs_removed has %v, not a 2-8 hex node id", path, v)
			}
		}
	}
	if d, ok := o["distance_km"]; ok && d != nil && !maxDecimals(d, 1) {
		return fmt.Errorf("%s.distance_km = %v has more than one decimal", path, d)
	}
	// An observer that never advertised has a null role (contract); everywhere else role is required.
	if role, ok := o["role"]; ok && !(path == "observers[]" && role == nil) {
		if s, _ := role.(string); !slices.Contains(roles, s) {
			return fmt.Errorf("%s.role = %v is not one of %v", path, role, roles)
		}
	}
	if src, ok := o["noise_floor_source"]; ok && src != nil {
		if s, _ := src.(string); !slices.Contains(noiseFloorSources, s) {
			return fmt.Errorf("%s.noise_floor_source = %v is not one of %v", path, src, noiseFloorSources)
		}
	}
	// model.name is the propagation model's name and satellites[].name a
	// satellite's (public catalogue names); every other name is a node's.
	if path != "model" && path != "satellites[]" && o["name"] != nil && o["role"] != "repeater" && o["role"] != "room" {
		return fmt.Errorf("%s: name set for role %v (only repeater and room may have one)", path, o["role"])
	}
	return nil
}

// checkTerrain checks terrain.json beyond its shape: the values the map needs
// to request tiles, and bounds that are a coarse 0.1° box, not a point.
func checkTerrain(doc map[string]any) error {
	if doc["encoding"] != "mapbox" {
		return fmt.Errorf("encoding = %v, want mapbox", doc["encoding"])
	}
	if doc["tile_size"] != json.Number("256") {
		return fmt.Errorf("tile_size = %v, want 256", doc["tile_size"])
	}
	if s, _ := doc["dem"].(string); s == "" {
		return fmt.Errorf("dem = %v, want the DEM's name", doc["dem"])
	}
	minZ, maxZ := number(doc["minzoom"]), number(doc["maxzoom"])
	if !isInt(doc["minzoom"]) || !isInt(doc["maxzoom"]) || !(0 <= minZ && minZ <= maxZ && maxZ <= 14) {
		return fmt.Errorf("minzoom = %v, maxzoom = %v: want integers with 0 <= minzoom <= maxzoom <= 14", doc["minzoom"], doc["maxzoom"])
	}
	if !isInt(doc["tiles"]) || !(number(doc["tiles"]) >= 0) {
		return fmt.Errorf("tiles = %v is not a non-negative integer", doc["tiles"])
	}
	b, _ := doc["bounds"].([]any)
	if len(b) != 4 {
		return fmt.Errorf("bounds = %v, want [west, south, east, north]", doc["bounds"])
	}
	for _, v := range b {
		if !maxDecimals(v, 1) {
			return fmt.Errorf("bounds has %v, not on the 0.1° grid", v)
		}
	}
	w, s, e, n := number(b[0]), number(b[1]), number(b[2]), number(b[3])
	if !(-180 <= w && w < e && e <= 180 && -90 <= s && s < n && n <= 90) { // !(...) also rejects NaN
		return fmt.Errorf("bounds = %v: want -180 <= west < east <= 180, -90 <= south < north <= 90", doc["bounds"])
	}
	return nil
}

// maxCoverageCells caps the coverage raster (docs/api-contract.md): 250,000
// cells is ~2 MB of JSON, inside store.MaxBytes.
const maxCoverageCells = 250_000

// checkCoverage checks the coverage raster beyond its shape: a 0.01° grid
// (cells no finer than the contract's location grid) anchored on cell centres,
// with exactly one value per cell, so the console's indexing is unambiguous.
func checkCoverage(doc map[string]any) error {
	m, _ := doc["method"].(map[string]any)
	if g, _ := m["grid_deg"].(json.Number); g != "0.01" {
		return fmt.Errorf("method.grid_deg = %v, want 0.01", m["grid_deg"])
	}
	g, _ := doc["grid"].(map[string]any)
	if g == nil {
		return errors.New("grid is missing or null")
	}
	rows, cols := number(g["rows"]), number(g["cols"])
	if !isInt(g["rows"]) || !isInt(g["cols"]) || !(rows >= 1 && cols >= 1) {
		return fmt.Errorf("grid.rows = %v, grid.cols = %v: want positive integers", g["rows"], g["cols"])
	}
	if rows*cols > maxCoverageCells {
		return fmt.Errorf("grid is %v x %v cells, over the %d cap", rows, cols, maxCoverageCells)
	}
	// The same grid and range checks checkObject applies to a location's lat and lon.
	if n := number(g["north"]); !maxDecimals(g["north"], 2) || !(n >= -90 && n <= 90) {
		return fmt.Errorf("grid.north = %v is not a latitude on the 0.01° grid", g["north"])
	}
	if w := number(g["west"]); !maxDecimals(g["west"], 2) || !(w >= -180 && w <= 180) {
		return fmt.Errorf("grid.west = %v is not a longitude on the 0.01° grid", g["west"])
	}
	snr, ok := doc["snr_db"].([]any)
	if !ok || float64(len(snr)) != rows*cols {
		return fmt.Errorf("snr_db has %d values, want rows x cols = %v", len(snr), rows*cols)
	}
	return nil
}

// Caps on the passes summary (docs/api-contract.md).
const (
	maxSatellites = 50
	maxPasses     = 500
	maxNoradID    = 999_999_999
)

// checkPasses checks the passes summary beyond its shape. The station's
// location is a 0.01° cell (checkObject already checked its grid when
// present; here it must be present); every pass is ordered rise <= peak <=
// set, its visible part (or null) lies inside [rise, set], and its angles are
// real elevations and azimuths.
func checkPasses(doc map[string]any) error {
	st, _ := doc["station"].(map[string]any)
	if loc, _ := st["location"].(map[string]any); loc == nil {
		return errors.New("station.location is missing or null")
	}
	m, _ := doc["method"].(map[string]any)
	mask, _ := m["horizon_mask_deg"].(map[string]any)
	for path, v := range map[string]any{"method.min_elevation_deg": m["min_elevation_deg"],
		"method.horizon_mask_deg.min": mask["min"], "method.horizon_mask_deg.max": mask["max"], "method.horizon_mask_deg.mean": mask["mean"]} {
		if v != nil && !inRange(v, -90, 90) {
			return fmt.Errorf("%s = %v is not an elevation in [-90, 90]", path, v)
		}
	}
	sats, ok := doc["satellites"].([]any)
	if !ok || len(sats) > maxSatellites {
		return fmt.Errorf("satellites: want a list of at most %d, got %d", maxSatellites, len(sats))
	}
	for i, v := range sats {
		sat, _ := v.(map[string]any)
		if !isInt(sat["norad_id"]) || !inRange(sat["norad_id"], 1, maxNoradID) {
			return fmt.Errorf("satellites[%d].norad_id = %v, want an integer in 1-%d", i, sat["norad_id"], maxNoradID)
		}
		passes, ok := sat["passes"].([]any)
		if !ok || len(passes) > maxPasses {
			return fmt.Errorf("satellites[%d].passes: want a list of at most %d, got %d", i, maxPasses, len(passes))
		}
		for j, p := range passes {
			if err := checkPass(p); err != nil {
				return fmt.Errorf("satellites[%d].passes[%d]: %w", i, j, err)
			}
		}
	}
	return nil
}

func checkPass(v any) error {
	p, _ := v.(map[string]any)
	if !inRange(p["max_elevation_deg"], -90, 90) {
		return fmt.Errorf("max_elevation_deg = %v is not an elevation in [-90, 90]", p["max_elevation_deg"])
	}
	if !inRange(p["peak_azimuth_deg"], 0, 360) {
		return fmt.Errorf("peak_azimuth_deg = %v is not an azimuth in [0, 360]", p["peak_azimuth_deg"])
	}
	rise, ok1 := timeOf(p["rise"])
	peak, ok2 := timeOf(p["peak"])
	set, ok3 := timeOf(p["set"])
	if !ok1 || !ok2 || !ok3 || rise.After(peak) || peak.After(set) {
		return fmt.Errorf("rise %v, peak %v, set %v: want three times with rise <= peak <= set", p["rise"], p["peak"], p["set"])
	}
	if p["visible"] == nil {
		return nil // terrain hides the whole pass
	}
	vis, _ := p["visible"].(map[string]any)
	start, ok1 := timeOf(vis["start"])
	end, ok2 := timeOf(vis["end"])
	if !ok1 || !ok2 || start.After(end) || start.Before(rise) || end.After(set) {
		return fmt.Errorf("visible %v-%v: want start <= end inside [rise, set]", vis["start"], vis["end"])
	}
	return nil
}

// checkObservers checks the observers summary beyond its shape: full 8-hex
// observer ids, a known status, last_seen to the minute (no device on/off
// times to the second), non-negative counts and percentages in 0-100.
// Locations are 0.01° cells and names only for repeaters and rooms (checkObject).
func checkObservers(doc map[string]any) error {
	list, ok := doc["observers"].([]any)
	if !ok {
		return errors.New("observers is missing or not a list")
	}
	for i, v := range list {
		if err := checkObserver(v); err != nil {
			return fmt.Errorf("observers[%d]: %w", i, err)
		}
	}
	return nil
}

func checkObserver(v any) error {
	o, _ := v.(map[string]any)
	if id, _ := o["id"].(string); len(id) != 8 || !nodeID(id) {
		return fmt.Errorf("id = %v is not 8 hex characters", o["id"])
	}
	if s, _ := o["status"].(string); s != "online" && s != "offline" {
		return fmt.Errorf("status = %v, want online or offline", o["status"])
	}
	if t, ok := timeOf(o["last_seen"]); !ok || !t.Truncate(time.Minute).Equal(t) {
		return fmt.Errorf("last_seen = %v, want a time rounded down to the minute", o["last_seen"])
	}
	nf, _ := o["noise_floor"].(map[string]any)
	ch, _ := o["channel"].(map[string]any)
	for _, f := range []struct {
		path   string
		v      any
		lo, hi float64
	}{
		{"reboots", o["reboots"], 0, math.Inf(1)},
		{"outages", o["outages"], 0, math.Inf(1)},
		{"noise_floor.readings", nf["readings"], 0, math.Inf(1)},
		{"channel.busy_pct", ch["busy_pct"], 0, 100},
		{"channel.tx_duty_pct", ch["tx_duty_pct"], 0, 100},
	} {
		if f.v != nil && !inRange(f.v, f.lo, f.hi) {
			return fmt.Errorf("%s = %v, want %g to %g", f.path, f.v, f.lo, f.hi)
		}
	}
	return nil
}

// inRange reports whether v is a JSON number in [lo, hi] (false for NaN or a non-number).
func inRange(v any, lo, hi float64) bool {
	x := number(v)
	return x >= lo && x <= hi
}

// timeOf parses v as an RFC 3339 time; false when it is missing, null or not one.
func timeOf(v any) (time.Time, bool) {
	s, _ := v.(string)
	t, err := time.Parse(time.RFC3339, s)
	return t, err == nil
}

// checkProfiles checks a profiles shard beyond its shape. The allow-list already
// rejects any lat/lon key; these checks make every value the chart draws
// present, finite and bounded, each pair appear once, and (when shard is set)
// in its own shard, so the route's lookup by pair is unambiguous.
func checkProfiles(doc map[string]any, shard string) error {
	p, _ := doc["params"].(map[string]any)
	if f := number(p["freq_mhz"]); !(f >= 100 && f <= 6000) { // !(...) also rejects NaN and a missing value
		return fmt.Errorf("params.freq_mhz = %v, want 100-6000", p["freq_mhz"])
	}
	if k := number(p["k_factor"]); !(k >= 0.5 && k <= 5) {
		return fmt.Errorf("params.k_factor = %v, want 0.5-5", p["k_factor"])
	}
	if g, _ := p["grid_deg"].(json.Number); g != "0.01" {
		return fmt.Errorf("params.grid_deg = %v, want 0.01", p["grid_deg"])
	}
	list, ok := doc["profiles"].([]any)
	if !ok {
		return errors.New("profiles is missing or not a list")
	}
	seen := map[[2]string]bool{}
	for i, v := range list {
		o, _ := v.(map[string]any)
		if err := checkProfile(o); err != nil {
			return fmt.Errorf("profiles[%d]: %w", i, err)
		}
		key := pairKey(o["a"].(string), o["b"].(string)) // checkProfile made both strings
		if shard != "" && key[0][:1] != shard {
			return fmt.Errorf("profiles[%d]: pair %s-%s belongs in shard %s, not %s", i, key[0], key[1], key[0][:1], shard)
		}
		if seen[key] {
			return fmt.Errorf("profiles[%d]: duplicate pair %s-%s", i, key[0], key[1])
		}
		seen[key] = true
	}
	return nil
}

// profileArrays are the per-sample series and the bounds on their values (m).
var profileArrays = []struct {
	key    string
	lo, hi float64
}{{"ground_m", -500, 9000}, {"bulge_m", 0, 10000}, {"fresnel_r1_m", 0, 10000}}

func checkProfile(o map[string]any) error {
	if o == nil {
		return errors.New("not an object")
	}
	a, _ := o["a"].(string)
	b, _ := o["b"].(string)
	if !nodeID(o["a"]) || !nodeID(o["b"]) || strings.EqualFold(a, b) {
		return fmt.Errorf("a = %v, b = %v: want two different 2-8 hex node ids", o["a"], o["b"])
	}
	if d := number(o["distance_km"]); !(d >= 0) || !maxDecimals(o["distance_km"], 1) {
		return fmt.Errorf("distance_km = %v, want >= 0 with at most one decimal", o["distance_km"])
	}
	for _, k := range []string{"antenna_a_m", "antenna_b_m"} {
		if h := number(o[k]); !(h >= 0 && h <= 200) {
			return fmt.Errorf("%s = %v, want 0-200", k, o[k])
		}
	}
	n := 0
	for i, arr := range profileArrays {
		vals, _ := o[arr.key].([]any)
		if i == 0 {
			n = len(vals)
		}
		if len(vals) != n || n < 2 || n > 256 {
			return fmt.Errorf("%s has %d samples; want 2-256, the same for every array", arr.key, len(vals))
		}
		for _, v := range vals {
			if x := number(v); !(x >= arr.lo && x <= arr.hi) || !maxDecimals(v, 1) {
				return fmt.Errorf("%s has %v, want %g to %g with at most one decimal", arr.key, v, arr.lo, arr.hi)
			}
		}
	}
	if _, ok := o["line_of_sight"].(bool); !ok {
		return fmt.Errorf("line_of_sight = %v, want true or false", o["line_of_sight"])
	}
	for _, k := range []string{"fresnel_clearance", "diffraction_loss_db"} {
		if x := number(o[k]); math.IsNaN(x) || math.IsInf(x, 0) {
			return fmt.Errorf("%s = %v, want a finite number", k, o[k])
		}
	}
	return nil
}

// pairKey is the order-free key of a link: upper-cased (hex ids are
// case-insensitive) and sorted, so a-b and b-a are the same pair.
func pairKey(a, b string) [2]string {
	a, b = strings.ToUpper(a), strings.ToUpper(b)
	if b < a {
		a, b = b, a
	}
	return [2]string{a, b}
}

// isInt reports whether v is a JSON number written as an integer.
func isInt(v any) bool {
	n, ok := v.(json.Number)
	return ok && !strings.ContainsAny(string(n), ".eE")
}

// maxDecimals reports whether v is a JSON number with at most n decimals,
// read from the text as written: exact, with no float rounding to argue about.
func maxDecimals(v any, n int) bool {
	num, ok := v.(json.Number)
	if !ok || strings.ContainsAny(string(num), "eE") {
		return false
	}
	_, frac, _ := strings.Cut(string(num), ".")
	return len(frac) <= n
}

func nodeID(v any) bool {
	s, ok := v.(string)
	if !ok || len(s) < 2 || len(s) > 8 {
		return false
	}
	for _, c := range s {
		if !('0' <= c && c <= '9' || 'A' <= c && c <= 'F' || 'a' <= c && c <= 'f') {
			return false
		}
	}
	return true
}
