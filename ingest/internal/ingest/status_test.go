package ingest

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/parquet-go/parquet-go"

	"meshtwin/ingest/internal/replay"
)

var statusTopic = "meshcore/sea/" + strings.ToLower(obsKey) + "/status"

// statusRecord builds a status message as meshcore-packet-capture sends it;
// fields overrides top-level keys, a nil value deletes the key.
func statusRecord(t *testing.T, fields map[string]any) replay.Record {
	t.Helper()
	base := map[string]any{
		"status": "online", "timestamp": "2026-12-01T21:47:28.446974+00:00",
		"origin": "Alice's T-Deck", "origin_id": obsKey,
		"model": "Seeed Wio Tracker L1", "firmware_version": "v1.18.0-81dbae5 (Build: 15-Oct-2026)",
		"radio": "910.525,62.5,7,5", "client_version": "meshcore-packet-capture/dev-122d959",
		"stats": map[string]any{
			"battery_mv": 4201, "uptime_secs": 495, "errors": 0, "queue_len": 0, "noise_floor": -120,
			"last_rssi": -83, "last_snr": -3.5, "tx_air_secs": 0, "rx_air_secs": 0, "recv": 0, "sent": 1,
			"flood_tx": 0, "direct_tx": 1, "flood_rx": 0, "direct_rx": 0, "recv_errors": 0,
			"packets_sent": 1, "packets_received": 0,
		},
	}
	maps.Copy(base, fields)
	maps.DeleteFunc(base, func(_ string, v any) bool { return v == nil })
	b, err := json.Marshal(base)
	if err != nil {
		t.Fatal(err)
	}
	return replay.Record{RecvTime: time.Date(2026, 12, 1, 22, 0, 0, 0, time.UTC), Topic: statusTopic, Payload: b}
}

func TestConvertStatus(t *testing.T) {
	recv := time.Date(2026, 12, 1, 22, 0, 0, 0, time.UTC)
	msgTime := time.Date(2026, 12, 1, 21, 47, 28, 446974000, time.UTC)
	cases := []struct {
		name         string
		fields       map[string]any
		wantErr      error
		wantTime     time.Time
		wantBattery  any // int32, or nil for a null column
		wantSNR      any // float32 or nil
		wantNoise    any // int16 or nil
		wantMismatch bool
	}{
		{name: "full", wantTime: msgTime, wantBattery: int32(4201), wantSNR: float32(-3.5), wantNoise: int16(-120)},
		{name: "no stats", fields: map[string]any{"stats": nil}, wantTime: msgTime},
		{name: "stats null", fields: map[string]any{"stats": json.RawMessage("null")}, wantTime: msgTime},
		{name: "partial stats", fields: map[string]any{"stats": map[string]any{"noise_floor": -110}},
			wantTime: msgTime, wantNoise: int16(-110)},
		{name: "online, no offset", fields: map[string]any{"timestamp": "2026-12-01T21:47:28", "stats": nil},
			wantTime: recv},
		{name: "fraction and out of range become null",
			fields:   map[string]any{"stats": map[string]any{"battery_mv": 4201.5, "noise_floor": -40000, "last_snr": 1e300}},
			wantTime: msgTime},
		{name: "integral float accepted", fields: map[string]any{"stats": map[string]any{"battery_mv": 4201.0}},
			wantTime: msgTime, wantBattery: int32(4201)},
		{name: "origin_id mismatch keeps topic key", fields: map[string]any{"origin_id": strings.Repeat("AB", 32)},
			wantTime: msgTime, wantBattery: int32(4201), wantSNR: float32(-3.5), wantNoise: int16(-120), wantMismatch: true},
		{name: "origin_id lower case is a match", fields: map[string]any{"origin_id": strings.ToLower(obsKey)},
			wantTime: msgTime, wantBattery: int32(4201), wantSNR: float32(-3.5), wantNoise: int16(-120)},
		{name: "number as string", fields: map[string]any{"stats": map[string]any{"battery_mv": "4201"}}, wantErr: ErrBadStatus},
		{name: "stats not an object", fields: map[string]any{"stats": "n/a"}, wantErr: ErrBadStatus},
		{name: "status not a string", fields: map[string]any{"status": 1}, wantErr: ErrBadStatus},
		{name: "status missing", fields: map[string]any{"status": nil}, wantErr: ErrBadStatus},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			res, err := Convert(statusRecord(t, c.fields))
			if c.wantErr != nil {
				if !errors.Is(err, c.wantErr) {
					t.Fatalf("err = %v, want %v", err, c.wantErr)
				}
				return
			}
			if err != nil || res.Status == nil {
				t.Fatalf("err = %v, status = %v", err, res.Status)
			}
			s := res.Status
			if s.ObserverID != obsKey || s.Region != "SEA" || !s.RxTime.Equal(c.wantTime) || s.SchemaVersion != SchemaVersion {
				t.Errorf("keys = %s/%s/%v/v%d", s.Region, s.ObserverID, s.RxTime, s.SchemaVersion)
			}
			if res.OriginMismatch != c.wantMismatch {
				t.Errorf("origin mismatch = %v, want %v", res.OriginMismatch, c.wantMismatch)
			}
			if got := deref(s.BatteryMV); got != c.wantBattery {
				t.Errorf("battery = %v, want %v", got, c.wantBattery)
			}
			if got := deref(s.LastSNRDB); got != c.wantSNR {
				t.Errorf("snr = %v, want %v", got, c.wantSNR)
			}
			if got := deref(s.NoiseFloorDBm); got != c.wantNoise {
				t.Errorf("noise = %v, want %v", got, c.wantNoise)
			}
		})
	}
}

func deref[T any](p *T) any {
	if p == nil {
		return nil
	}
	return *p
}

func TestConvertStatusFullRow(t *testing.T) {
	res, err := Convert(statusRecord(t, nil))
	if err != nil {
		t.Fatal(err)
	}
	s := res.Status
	if s.Status != "online" || *s.Model != "Seeed Wio Tracker L1" || *s.Radio != "910.525,62.5,7,5" ||
		*s.FirmwareVersion != "v1.18.0-81dbae5 (Build: 15-Oct-2026)" || *s.ClientVersion != "meshcore-packet-capture/dev-122d959" {
		t.Errorf("strings = %q %v %v %v", s.Status, *s.Model, *s.Radio, *s.FirmwareVersion)
	}
	if *s.UptimeS != 495 || *s.LastRSSIDBm != -83 || *s.Sent != 1 || *s.DirectTx != 1 || *s.Recv != 0 ||
		*s.QueueLen != 0 || *s.ErrorFlags != 0 || *s.RecvErrors != 0 || *s.TxAirS != 0 || *s.RxAirS != 0 ||
		*s.FloodRx != 0 || *s.FloodTx != 0 || *s.DirectRx != 0 {
		t.Errorf("stats = %+v", s)
	}
	// No stats: every stats column null, strings kept.
	res, _ = Convert(statusRecord(t, map[string]any{"stats": nil, "radio": nil}))
	if res.Status.UptimeS != nil || res.Status.Recv != nil || res.Status.Radio != nil || res.Status.Model == nil {
		t.Errorf("no-stats row = %+v", res.Status)
	}
}

// Privacy: the node name, client version and any location keys must not
// reach the Parquet file. Checked on the encoded bytes, not just the struct.
func TestStatusDropsNameAndLocation(t *testing.T) {
	const name = "Alice's T-Deck"
	res, err := Convert(statusRecord(t, map[string]any{
		"origin": name, "name": name, "lat": 47.6205123, "lon": -122.3493456,
		"latitude": 47.6205123, "longitude": -122.3493456, "location": map[string]any{"lat": 47.6205123},
	}))
	if err != nil {
		t.Fatal(err)
	}
	_, data, err := encode("observer_status", partKey{"SEA", "2026-12-01", "21"}, []ObserverStatus{*res.Status})
	if err != nil {
		t.Fatal(err)
	}
	for _, leak := range []string{"Alice", "T-Deck", "47.62", "122.34"} {
		if bytes.Contains(data, []byte(leak)) {
			t.Errorf("Parquet file contains %q", leak)
		}
	}
	for _, f := range parquet.SchemaOf(ObserverStatus{}).Fields() {
		switch n := f.Name(); {
		case strings.Contains(n, "name"), strings.Contains(n, "lat"), strings.Contains(n, "lon"), n == "origin":
			t.Errorf("observer_status has a column %q", n)
		}
	}
}

func TestWriterObserverStatusTable(t *testing.T) {
	clock := time.Date(2026, 12, 1, 22, 0, 0, 0, time.UTC)
	store := &memStore{}
	w := newWriter(store, &clock)
	w.DataSource = "live"
	if !w.Add(Result{Status: mustStatus(t, nil)}) || w.Add(Result{Status: mustStatus(t, nil)}) {
		t.Fatal("status redelivery was not deduplicated")
	}
	w.Add(Result{Status: mustStatus(t, map[string]any{"timestamp": "2026-12-01T21:10:00+00:00", "stats": nil})})
	w.Add(rowAt(t, "2026-12-01T21:00:00+00:00")) // a packet in the same writer goes to receptions
	if w.Buffered() != 3 {
		t.Fatalf("buffered = %d, want 3", w.Buffered())
	}
	if _, err := w.Flush(context.Background(), true); err != nil {
		t.Fatal(err)
	}
	var data []byte
	for k, v := range store.files {
		if strings.HasPrefix(k, "observer_status/") {
			if !strings.HasPrefix(k, "observer_status/region=SEA/date=2026-12-01/hour=21/") || data != nil {
				t.Errorf("unexpected key %s", k)
			}
			data = v
		}
	}
	if len(store.files) != 2 || data == nil {
		t.Fatalf("files = %v, want receptions + observer_status", slices.Collect(maps.Keys(store.files)))
	}
	rows, err := parquet.Read[ObserverStatus](bytes.NewReader(data), int64(len(data)))
	if err != nil {
		t.Fatal(err)
	}
	if len(rows) != 2 || !rows[0].RxTime.Before(rows[1].RxTime) {
		t.Fatalf("rows = %+v, want 2 sorted by time", rows)
	}
	r := rows[1] // the full message, 21:47
	if r.DataSource != "live" || r.Status != "online" || *r.BatteryMV != 4201 || *r.LastSNRDB != -3.5 ||
		*r.Radio != "910.525,62.5,7,5" || r.SchemaVersion != SchemaVersion {
		t.Errorf("round trip lost data: %+v", r)
	}
	if rows[0].BatteryMV != nil || rows[0].UptimeS != nil {
		t.Errorf("null stats came back non-null: %+v", rows[0])
	}
}

func mustStatus(t *testing.T, fields map[string]any) *ObserverStatus {
	t.Helper()
	res, err := Convert(statusRecord(t, fields))
	if err != nil {
		t.Fatal(err)
	}
	return res.Status
}

// Findings from the protocol research on the status formats of
// meshcore-packet-capture and meshcoretomqtt.
func TestConvertStatusFormats(t *testing.T) {
	recv := time.Date(2026, 12, 1, 22, 0, 0, 0, time.UTC)
	// The LWT has only status, timestamp, origin and origin_id.
	lwt := map[string]any{"status": "offline", "model": nil, "firmware_version": nil, "radio": nil, "client_version": nil, "stats": nil}
	cases := []struct {
		name   string
		fields map[string]any
		check  func(r Result) string // returns a failure description, or ""
	}{
		{"LWT offline uses receive time", lwt, func(r Result) string {
			s := r.Status
			if s.Status != "offline" || !s.RxTime.Equal(recv) || s.Model != nil || s.ClientVersion != nil || s.UptimeS != nil {
				return fmt.Sprintf("row = %+v", s)
			}
			return ""
		}},
		{"aliases packets_sent/packets_received", map[string]any{"stats": map[string]any{"packets_sent": 9, "packets_received": 11}},
			func(r Result) string {
				if deref(r.Status.Sent) != int64(9) || deref(r.Status.Recv) != int64(11) {
					return fmt.Sprintf("sent/recv = %v/%v", deref(r.Status.Sent), deref(r.Status.Recv))
				}
				return ""
			}},
		{"primary key wins over alias", map[string]any{"stats": map[string]any{"sent": 1, "packets_sent": 9}},
			func(r Result) string {
				if deref(r.Status.Sent) != int64(1) {
					return fmt.Sprintf("sent = %v", deref(r.Status.Sent))
				}
				return ""
			}},
		{"debug_flags alias of errors", map[string]any{"stats": map[string]any{"debug_flags": 6}}, func(r Result) string {
			if deref(r.Status.ErrorFlags) != int32(6) {
				return fmt.Sprintf("error_flags = %v", deref(r.Status.ErrorFlags))
			}
			return ""
		}},
		{"recv_errors explicit null", map[string]any{"stats": map[string]any{"recv": 3, "recv_errors": nil}}, func(r Result) string {
			if r.Status.RecvErrors != nil || deref(r.Status.Recv) != int64(3) {
				return fmt.Sprintf("recv_errors = %v", deref(r.Status.RecvErrors))
			}
			return ""
		}},
		{"sentinels become null", map[string]any{"origin_id": "DEVICE", "model": "unknown", "firmware_version": "unknown", "radio": "0,0,0,0"},
			func(r Result) string {
				if r.OriginMismatch || r.Status.Model != nil || r.Status.FirmwareVersion != nil || r.Status.Radio != nil {
					return fmt.Sprintf("mismatch %v, row %+v", r.OriginMismatch, r.Status)
				}
				return ""
			}},
		{"radio unknown", map[string]any{"radio": "unknown"}, func(r Result) string {
			if r.Status.Radio != nil {
				return "radio not null"
			}
			return ""
		}},
		{"unknown extra keys ignored", map[string]any{"repeat": true, "internal_heap": 1234,
			"stats": map[string]any{"noise_floor": 0, "repeat": "yes", "internal_heap": 99}}, func(r Result) string {
			if deref(r.Status.NoiseFloorDBm) != int16(0) { // raw 0 (not calibrated) is stored
				return fmt.Sprintf("noise = %v", deref(r.Status.NoiseFloorDBm))
			}
			return ""
		}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			res, err := Convert(statusRecord(t, c.fields))
			if err != nil || res.Status == nil {
				t.Fatalf("err = %v", err)
			}
			if msg := c.check(res); msg != "" {
				t.Error(msg)
			}
		})
	}
}

// Status is published retained: every (re)subscribe replays the last one.
// The replay must produce the same status_id, so the writer and readers dedup it.
func TestStatusRetainedReplayIdempotent(t *testing.T) {
	a, b := mustStatus(t, nil), mustStatus(t, nil)
	c := mustStatus(t, map[string]any{"timestamp": "2026-12-01T21:52:28+00:00"})
	if a.StatusID != b.StatusID {
		t.Error("retained replay produced a different status_id")
	}
	if a.StatusID == c.StatusID {
		t.Error("a new status message reused the status_id")
	}
}
