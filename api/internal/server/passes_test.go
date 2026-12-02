package server

import (
	"encoding/json"
	"net/http"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus/testutil"

	"meshtwin/api/internal/store"
)

// passesFixture has one satellite with a visible pass and one fully hidden by terrain.
const passesFixture = `{` + validMeta + `,
  "station": {"location": {"lat": 47.62, "lon": -122.35, "grid_deg": 0.01}, "antenna_agl_m": 2.0},
  "method": {"model": "SGP4", "terrain": "Copernicus GLO-30", "freq_mhz": 436.0, "min_elevation_deg": 0.0,
             "horizon_mask_deg": {"min": -0.04, "max": 3.1, "mean": 0.6, "max_km": 50.0}},
  "satellites": [
    {"norad_id": 25544, "name": "ISS (ZARYA)", "element_epoch": "2026-11-08T07:54:03Z",
     "element_age_hours": 40.1, "stale": false,
     "passes": [
       {"rise": "2026-11-09T13:21:13Z", "peak": "2026-11-09T13:25:08Z", "set": "2026-11-09T13:29:02Z",
        "duration_s": 469, "max_elevation_deg": 7.4, "peak_azimuth_deg": 123.4, "min_range_km": 1655,
        "fspl_db_at_min_range": 149.6,
        "visible": {"start": "2026-11-09T13:21:40Z", "end": "2026-11-09T13:29:02Z", "duration_s": 442},
        "partial": false},
       {"rise": "2026-11-09T15:00:00Z", "peak": "2026-11-09T15:02:00Z", "set": "2026-11-09T15:04:00Z",
        "duration_s": 240, "max_elevation_deg": 1.2, "peak_azimuth_deg": 300.0, "min_range_km": 2300,
        "fspl_db_at_min_range": 152.4, "visible": null, "partial": false}]}]}`

// onePass is the fixture's last pass, as written, for edits that need the whole object.
const onePass = `{"rise": "2026-11-09T15:00:00Z", "peak": "2026-11-09T15:02:00Z", "set": "2026-11-09T15:04:00Z",
        "duration_s": 240, "max_elevation_deg": 1.2, "peak_azimuth_deg": 300.0, "min_range_km": 2300,
        "fspl_db_at_min_range": 152.4, "visible": null, "partial": false}`

func TestPasses(t *testing.T) {
	edit := func(old, repl string) string {
		if !strings.Contains(passesFixture, old) {
			t.Fatalf("fixture has no %q", old)
		}
		return strings.Replace(passesFixture, old, repl, 1)
	}
	// satellites returns the fixture with n copies of its first satellite.
	satellites := func(n int) string {
		start := strings.Index(passesFixture, `{"norad_id"`)
		sat := passesFixture[start : len(passesFixture)-2] // without the closing "]}"
		return passesFixture[:start] + strings.Repeat(sat+",", n-1) + sat + "]}"
	}
	for _, tc := range []struct {
		name, body string
		status     int
	}{
		{"valid", passesFixture, 200},
		{"50 satellites", satellites(50), 200},
		{"500 passes", edit(onePass, strings.Repeat(onePass+",", 498)+onePass), 200},
		{"rise = peak = set", edit(`"peak": "2026-11-09T15:02:00Z", "set": "2026-11-09T15:04:00Z"`, `"peak": "2026-11-09T15:00:00Z", "set": "2026-11-09T15:00:00Z"`), 200},
		{"flat terrain", edit(`"terrain": "Copernicus GLO-30"`, `"terrain": "flat (no DEM)"`), 200},
		// Staleness is the generated_at alert's job, not validation's.
		{"window long past", edit(`"window": {"from": "2026-11-08T14:00:00Z", "to": "2026-11-09T14:00:00Z"}`, `"window": {"from": "2001-01-01T00:00:00Z", "to": "2001-01-02T00:00:00Z"}`), 200},
		{"angle edges", edit(`"max_elevation_deg": 7.4, "peak_azimuth_deg": 123.4`, `"max_elevation_deg": -90, "peak_azimuth_deg": 360`), 200},

		// Station.
		{"station off grid", edit(`"lat": 47.62`, `"lat": 47.6205`), 503},
		{"station exponent", edit(`"lon": -122.35`, `"lon": -1.2235e2`), 503},
		{"station finer grid", edit(`"grid_deg": 0.01`, `"grid_deg": 0.001`), 503},
		{"station location null", edit(`"location": {"lat": 47.62, "lon": -122.35, "grid_deg": 0.01}`, `"location": null`), 503},

		// Caps.
		{"51 satellites", satellites(51), 503},
		{"501 passes", edit(onePass, strings.Repeat(onePass+",", 499)+onePass), 503},
		{"satellites not a list", edit(`"satellites": [`, `"satellites": null, "x": [`), 503},

		// Angles.
		{"elevation above 90", edit(`"max_elevation_deg": 7.4`, `"max_elevation_deg": 90.1`), 503},
		{"elevation below -90", edit(`"max_elevation_deg": 7.4`, `"max_elevation_deg": -90.1`), 503},
		{"elevation missing", edit(`"max_elevation_deg": 7.4`, `"max_elevation_deg": null`), 503},
		{"min_elevation_deg out of range", edit(`"min_elevation_deg": 0.0`, `"min_elevation_deg": 95`), 503},
		{"mask max out of range", edit(`"max": 3.1`, `"max": 300`), 503},
		{"azimuth negative", edit(`"peak_azimuth_deg": 123.4`, `"peak_azimuth_deg": -0.1`), 503},
		{"azimuth above 360", edit(`"peak_azimuth_deg": 123.4`, `"peak_azimuth_deg": 360.1`), 503},

		// norad_id.
		{"norad_id 0", edit(`"norad_id": 25544`, `"norad_id": 0`), 503},
		{"norad_id too big", edit(`"norad_id": 25544`, `"norad_id": 1000000000`), 503},
		{"norad_id max", edit(`"norad_id": 25544`, `"norad_id": 999999999`), 200},
		{"norad_id fractional", edit(`"norad_id": 25544`, `"norad_id": 25544.5`), 503},
		{"norad_id string", edit(`"norad_id": 25544`, `"norad_id": "25544"`), 503},

		// Order.
		{"rise after peak", edit(`"rise": "2026-11-09T13:21:13Z"`, `"rise": "2026-11-09T13:25:09Z"`), 503},
		{"peak after set", edit(`"peak": "2026-11-09T13:25:08Z"`, `"peak": "2026-11-09T13:29:03Z"`), 503},
		{"rise missing", edit(`"rise": "2026-11-09T13:21:13Z"`, `"rise": null`), 503},
		{"visible before rise", edit(`"start": "2026-11-09T13:21:40Z"`, `"start": "2026-11-09T13:21:12Z"`), 503},
		{"visible after set", edit(`"end": "2026-11-09T13:29:02Z"`, `"end": "2026-11-09T13:29:03Z"`), 503},
		{"visible start after end", edit(`"start": "2026-11-09T13:21:40Z", "end": "2026-11-09T13:29:02Z"`, `"start": "2026-11-09T13:28:00Z", "end": "2026-11-09T13:22:00Z"`), 503},
		{"visible end null", edit(`"end": "2026-11-09T13:29:02Z"`, `"end": null`), 503},

		// Times.
		{"bad rise", edit(`"rise": "2026-11-09T13:21:13Z"`, `"rise": "2026-11-09 13:21:13"`), 503},
		{"bad element_epoch", edit(`"element_epoch": "2026-11-08T07:54:03Z"`, `"element_epoch": "yesterday"`), 503},
		{"bad visible start", edit(`"start": "2026-11-09T13:21:40Z"`, `"start": 1762694500`), 503},

		// Privacy: raw orbital elements and the per-azimuth mask are never served.
		{"TLE lines", edit(`"stale": false`, `"stale": false, "tle_line1": "1 25544U 98067A   26312.32920139  .00016717  00000-0  10270-3 0  9005"`), 503},
		{"MEAN_MOTION", edit(`"stale": false`, `"stale": false, "MEAN_MOTION": 15.5`), 503},
		{"BSTAR", edit(`"stale": false`, `"stale": false, "BSTAR": 0.0001027`), 503},
		{"per-azimuth mask", edit(`"max_km": 50.0`, `"max_km": 50.0, "by_azimuth": [0.1, 0.2, 0.3]`), 503},
		{"raw station point", edit(`"antenna_agl_m": 2.0`, `"antenna_agl_m": 2.0, "lat": 47.6205`), 503},
		{"wrong region", edit(`"region": "SEA"`, `"region": "PDX"`), 503},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h, root := newTestServer(t, false)
			writeSummary(t, root, "SEA", "passes", tc.body)
			before := testutil.ToFloat64(validationFailures.WithLabelValues("passes"))
			rec := get(t, h, "/api/v1/regions/SEA/passes")
			if rec.Code != tc.status {
				t.Fatalf("status %d, want %d: %.300s", rec.Code, tc.status, rec.Body)
			}
			listed := strings.Contains(get(t, h, "/api/v1/regions").Body.String(), `"passes"`)
			if listed != (tc.status == 200) {
				t.Errorf("/regions lists passes = %v, want %v", listed, tc.status == 200)
			}
			if tc.status != 200 {
				if d := testutil.ToFloat64(validationFailures.WithLabelValues("passes")) - before; d != 1 {
					t.Errorf("validation failures metric grew by %v, want 1", d)
				}
				return
			}
			if rec.Header().Get("Cache-Control") != "max-age=60" || rec.Header().Get("ETag") == "" {
				t.Errorf("headers %v, want max-age=60 and an ETag", rec.Header())
			}
		})
	}
}

// TestPassesServed checks the happy path end to end: content, 304 by ETag,
// the freshness gauge, and that passes (like terrain) does not move updated_at.
func TestPassesServed(t *testing.T) {
	h, root := newTestServer(t, false)
	writeSummary(t, root, "SEA", "passes", strings.Replace(passesFixture, `"generated_at": "2026-11-09T14:00:00Z"`, `"generated_at": "2026-12-01T00:00:00Z"`, 1))
	rec := get(t, h, "/api/v1/regions/SEA/passes")
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rec.Code, rec.Body)
	}
	sats := decode(t, rec)["satellites"].([]any)
	if len(sats) != 1 || sats[0].(map[string]any)["name"] != "ISS (ZARYA)" {
		t.Errorf("satellites = %v", sats)
	}
	if r := get(t, h, "/api/v1/regions/SEA/passes", "If-None-Match", rec.Header().Get("ETag")); r.Code != http.StatusNotModified {
		t.Errorf("If-None-Match: status %d, want 304", r.Code)
	}
	if got := testutil.ToFloat64(summaryGenerated.WithLabelValues("SEA", "passes")); got != float64(time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC).Unix()) {
		t.Errorf("generated gauge = %v", got)
	}
	var regions struct {
		Regions []regionInfo `json:"regions"`
	}
	if err := json.Unmarshal(get(t, h, "/api/v1/regions").Body.Bytes(), &regions); err != nil || len(regions.Regions) != 1 {
		t.Fatalf("regions: %v %+v", err, regions)
	}
	sea := regions.Regions[0]
	if !slices.Contains(sea.Summaries, "passes") || sea.UpdatedAt == nil || sea.UpdatedAt.Format(time.RFC3339) != "2026-11-09T15:00:00Z" {
		t.Errorf("SEA = %+v (updated_at %v): want passes listed and updated_at from the data summaries", sea, sea.UpdatedAt)
	}
}

// TestPassesOnlyRegion: a region with only passes is listed, with no updated_at (like terrain alone).
func TestPassesOnlyRegion(t *testing.T) {
	root := t.TempDir()
	writeSummary(t, root, "SEA", "passes", passesFixture)
	h := New(store.Local{Root: root}, Embedded, time.Minute).Handler()
	body := get(t, h, "/api/v1/regions").Body.String()
	if want := `{"regions":[{"region":"SEA","updated_at":null,"nodes":null,"links":null,"summaries":["passes"]}]}`; body != want {
		t.Errorf("regions = %s\nwant %s", body, want)
	}
	if rec := get(t, h, "/api/v1/regions/MCO/passes"); rec.Code != http.StatusNotFound {
		t.Errorf("unknown region: status %d, want 404", rec.Code)
	}
}
