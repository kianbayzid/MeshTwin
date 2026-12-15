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

// observersFixture has one fully reported observer and one with only an
// offline LWT (every latest-row field null, no location).
const observersFixture = `{` + validMeta + `,
  "model_noise_floor_dbm": -116.0,
  "observers": [
    {"id": "351FC1F9", "role": "companion", "name": null, "location": {"lat": 47.62, "lon": -122.35, "grid_deg": 0.01},
     "status": "online", "last_seen": "2026-11-09T13:58:00Z",
     "firmware_version": "v1.11.0", "radio": "910.525,62.5,7,5", "client_version": "meshcore-packet-capture/1.2.0",
     "battery_mv": 4012, "uptime_s": 86400, "reboots": 0, "outages": 1,
     "noise_floor": {"median_dbm": -112.0, "clamped": false, "readings": 288},
     "channel": {"busy_pct": 3.4, "tx_duty_pct": 0.2, "rx_errors_per_h": 1.5, "hours": 23.9},
     "error_flags": ["cad_timeout"]},
    {"id": "9E10AA03", "role": null, "name": null, "location": null, "status": "offline", "last_seen": "2026-11-09T12:00:00Z",
     "firmware_version": null, "radio": null, "client_version": null, "battery_mv": null, "uptime_s": null,
     "reboots": 0, "outages": 0, "noise_floor": null, "channel": null, "error_flags": []}]}`

func TestObservers(t *testing.T) {
	edit := func(old, repl string) string {
		if !strings.Contains(observersFixture, old) {
			t.Fatalf("fixture has no %q", old)
		}
		return strings.Replace(observersFixture, old, repl, 1)
	}
	for _, tc := range []struct {
		name, body string
		status     int
	}{
		{"valid", observersFixture, 200},
		{"no observers", edit(observersFixture[strings.Index(observersFixture, `"observers": [`):], `"observers": []}`), 200},
		{"lower-case id", edit(`"351FC1F9"`, `"351fc1f9"`), 200},
		{"percentage edges", edit(`"busy_pct": 3.4, "tx_duty_pct": 0.2`, `"busy_pct": 100, "tx_duty_pct": 0`), 200},
		{"clamped floor", edit(`"median_dbm": -112.0, "clamped": false`, `"median_dbm": -120.0, "clamped": true`), 200},
		{"null percentages", edit(`"busy_pct": 3.4, "tx_duty_pct": 0.2`, `"busy_pct": null, "tx_duty_pct": null`), 200},

		// id.
		{"id 7 hex", edit(`"351FC1F9"`, `"351FC1F"`), 503},
		{"id 9 hex", edit(`"351FC1F9"`, `"351FC1F90"`), 503},
		{"id 2 hex (a hop hash)", edit(`"351FC1F9"`, `"35"`), 503},
		{"id not hex", edit(`"351FC1F9"`, `"351FC1FG"`), 503},
		{"full public key", edit(`"351FC1F9"`, `"351FC1F9`+strings.Repeat("00", 28)+`"`), 503},
		{"id null", edit(`"id": "351FC1F9"`, `"id": null`), 503},

		// location.
		{"location off grid", edit(`"lat": 47.62`, `"lat": 47.6205`), 503},
		{"location finer grid", edit(`"grid_deg": 0.01`, `"grid_deg": 0.001`), 503},
		{"location exponent", edit(`"lon": -122.35`, `"lon": -1.2235e2`), 503},
		{"raw point on the entry", edit(`"battery_mv": 4012`, `"battery_mv": 4012, "lat": 47.6205`), 503},

		// last_seen.
		{"last_seen with seconds", edit(`"last_seen": "2026-11-09T13:58:00Z"`, `"last_seen": "2026-11-09T13:58:12Z"`), 503},
		{"last_seen fractional", edit(`"last_seen": "2026-11-09T13:58:00Z"`, `"last_seen": "2026-11-09T13:58:00.5Z"`), 503},
		{"last_seen not a time", edit(`"last_seen": "2026-11-09T13:58:00Z"`, `"last_seen": "today"`), 503},
		{"last_seen null", edit(`"last_seen": "2026-11-09T13:58:00Z"`, `"last_seen": null`), 503},

		// status.
		{"status unknown", edit(`"status": "online"`, `"status": "rebooting"`), 503},
		{"status upper case", edit(`"status": "online"`, `"status": "ONLINE"`), 503},
		{"status null", edit(`"status": "online"`, `"status": null`), 503},

		// counts.
		{"reboots negative", edit(`"reboots": 0, "outages": 1`, `"reboots": -1, "outages": 1`), 503},
		{"outages negative", edit(`"outages": 1`, `"outages": -1`), 503},
		{"readings negative", edit(`"readings": 288`, `"readings": -288`), 503},
		{"reboots fractional", edit(`"reboots": 0, "outages": 1`, `"reboots": 0.5, "outages": 1`), 503},

		// percentages.
		{"busy_pct above 100", edit(`"busy_pct": 3.4`, `"busy_pct": 100.1`), 503},
		{"busy_pct negative", edit(`"busy_pct": 3.4`, `"busy_pct": -0.1`), 503},
		{"tx_duty_pct above 100", edit(`"tx_duty_pct": 0.2`, `"tx_duty_pct": 101`), 503},

		// Privacy and shape.
		// name and role.
		{"named repeater", edit(`"role": "companion", "name": null`, `"role": "repeater", "name": "MCO-RPT-01"`), 200},
		{"named room", edit(`"role": "companion", "name": null`, `"role": "room", "name": "MCO-ROOM"`), 200},
		{"sensor, no name", edit(`"role": "companion"`, `"role": "sensor"`), 200},
		{"named companion", edit(`"role": "companion", "name": null`, `"role": "companion", "name": "Kitchen"`), 503},
		{"named, role null", edit(`"role": null, "name": null`, `"role": null, "name": "Kitchen"`), 503},
		{"unknown role", edit(`"role": "companion"`, `"role": "gateway"`), 503},
		{"unknown field", edit(`"battery_mv": 4012`, `"battery_mv": 4012, "public_key": "AB"`), 503},
		{"observers not a list", edit(`"observers": [`, `"observers": null, "x": [`), 503},
		{"wrong region", edit(`"region": "SEA"`, `"region": "PDX"`), 503},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h, root := newTestServer(t, false)
			writeSummary(t, root, "SEA", "observers", tc.body)
			before := testutil.ToFloat64(validationFailures.WithLabelValues("observers"))
			rec := get(t, h, "/api/v1/regions/SEA/observers")
			if rec.Code != tc.status {
				t.Fatalf("status %d, want %d: %.300s", rec.Code, tc.status, rec.Body)
			}
			listed := strings.Contains(get(t, h, "/api/v1/regions").Body.String(), `"observers"`)
			if listed != (tc.status == 200) {
				t.Errorf("/regions lists observers = %v, want %v", listed, tc.status == 200)
			}
			if tc.status != 200 {
				if d := testutil.ToFloat64(validationFailures.WithLabelValues("observers")) - before; d != 1 {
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

// TestObserversServed: content, 304 by ETag, and that observers (like passes)
// does not move updated_at.
func TestObserversServed(t *testing.T) {
	h, root := newTestServer(t, false)
	writeSummary(t, root, "SEA", "observers", strings.Replace(observersFixture, `"generated_at": "2026-11-09T14:00:00Z"`, `"generated_at": "2026-12-01T00:00:00Z"`, 1))
	rec := get(t, h, "/api/v1/regions/SEA/observers")
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rec.Code, rec.Body)
	}
	obs := decode(t, rec)["observers"].([]any)
	if len(obs) != 2 || obs[0].(map[string]any)["last_seen"] != "2026-11-09T13:58:00Z" {
		t.Errorf("observers = %v", obs)
	}
	if r := get(t, h, "/api/v1/regions/SEA/observers", "If-None-Match", rec.Header().Get("ETag")); r.Code != http.StatusNotModified {
		t.Errorf("If-None-Match: status %d, want 304", r.Code)
	}
	var regions struct {
		Regions []regionInfo `json:"regions"`
	}
	if err := json.Unmarshal(get(t, h, "/api/v1/regions").Body.Bytes(), &regions); err != nil || len(regions.Regions) != 1 {
		t.Fatalf("regions: %v %+v", err, regions)
	}
	sea := regions.Regions[0]
	if !slices.Contains(sea.Summaries, "observers") || sea.UpdatedAt == nil || sea.UpdatedAt.Format(time.RFC3339) != "2026-11-09T15:00:00Z" {
		t.Errorf("SEA = %+v (updated_at %v): want observers listed and updated_at from the data summaries", sea, sea.UpdatedAt)
	}
}

// TestObserversOnlyRegion: a region with only observers is listed, with no updated_at.
func TestObserversOnlyRegion(t *testing.T) {
	root := t.TempDir()
	writeSummary(t, root, "SEA", "observers", observersFixture)
	h := New(store.Local{Root: root}, Embedded, time.Minute).Handler()
	body := get(t, h, "/api/v1/regions").Body.String()
	if want := `{"regions":[{"region":"SEA","updated_at":null,"nodes":null,"links":null,"summaries":["observers"]}]}`; body != want {
		t.Errorf("regions = %s\nwant %s", body, want)
	}
	if rec := get(t, h, "/api/v1/regions/MCO/observers"); rec.Code != http.StatusNotFound {
		t.Errorf("unknown region: status %d, want 404", rec.Code)
	}
}

// TestNoiseFloorFields: residuals and surprising links may carry the receiver
// noise floor (Observer telemetry Phase B); documents without it still serve.
func TestNoiseFloorFields(t *testing.T) {
	residuals := func(link, summary string) string {
		doc := strings.Replace(fixtures["residuals"], `"residual_db": 2.0`, link+`"residual_db": 2.0`, 1)
		return strings.Replace(doc, `"links": 3,`, `"links": 3,`+summary, 1)
	}
	surprising := func(list, link string) string {
		obj := `{"a": "351FC1F9", "b": "9E10AA03", "predicted_snr_db": -19.5, ` + link + `"possible_reasons": []}`
		return strings.Replace(fixtures["surprising"], `"`+list+`": []`, `"`+list+`": [`+obj+`]`, 1)
	}
	const measured = `"noise_floor_dbm": -112.0, "noise_floor_source": "measured", `
	for _, tc := range []struct {
		name, summary, url, body string
		status                   int
	}{
		{"old residuals", "residuals", "/api/v1/regions/SEA/links/residuals", fixtures["residuals"], 200},
		{"measured", "residuals", "/api/v1/regions/SEA/links/residuals?sort=observations", residuals(measured, ` "measured_floor_links": 1,`), 200},
		{"measured_clamped", "residuals", "/api/v1/regions/SEA/links/residuals", residuals(`"noise_floor_dbm": -120.0, "noise_floor_source": "measured_clamped", `, ` "measured_floor_links": 1,`), 200},
		{"model", "residuals", "/api/v1/regions/SEA/links/residuals", residuals(`"noise_floor_dbm": -116.0, "noise_floor_source": "model", `, ` "measured_floor_links": 0,`), 200},
		{"null source", "residuals", "/api/v1/regions/SEA/links/residuals", residuals(`"noise_floor_dbm": null, "noise_floor_source": null, `, ""), 200},
		{"unknown source", "residuals", "/api/v1/regions/SEA/links/residuals", residuals(`"noise_floor_dbm": -112.0, "noise_floor_source": "guessed", `, ""), 503},
		{"source not a string", "residuals", "/api/v1/regions/SEA/links/residuals", residuals(`"noise_floor_source": 1, `, ""), 503},
		{"floor not a number", "residuals", "/api/v1/regions/SEA/links/residuals", residuals(`"noise_floor_dbm": "-112", `, ""), 503},
		{"measured_floor_links fractional", "residuals", "/api/v1/regions/SEA/links/residuals", residuals("", ` "measured_floor_links": 1.5,`), 503},
		{"old surprising", "surprising", "/api/v1/regions/SEA/links/surprising", fixtures["surprising"], 200},
		{"surprising impossible", "surprising", "/api/v1/regions/SEA/links/surprising", surprising("observed_but_predicted_impossible", measured), 200},
		{"surprising never seen", "surprising", "/api/v1/regions/SEA/links/surprising", surprising("predicted_strong_but_never_seen", measured), 200},
		{"surprising unknown source", "surprising", "/api/v1/regions/SEA/links/surprising", surprising("observed_but_predicted_impossible", `"noise_floor_source": "MEASURED", `), 503},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h, root := newTestServer(t, false)
			writeSummary(t, root, "SEA", tc.summary, tc.body)
			rec := get(t, h, tc.url)
			if rec.Code != tc.status {
				t.Fatalf("status %d, want %d: %.300s", rec.Code, tc.status, rec.Body)
			}
			if tc.status == 200 && strings.Contains(tc.body, "noise_floor_source\": \"measured") && !strings.Contains(rec.Body.String(), `"noise_floor_source":"measured`) {
				t.Errorf("noise_floor_source not passed through: %s", rec.Body)
			}
		})
	}
}
