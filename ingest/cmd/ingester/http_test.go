package main

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"

	"meshtwin/ingest/internal/ingest"
	"meshtwin/ingest/internal/replay"
)

type fakeStorage struct{ down bool }

func (f fakeStorage) Put(context.Context, string, []byte) error {
	if f.down {
		return errors.New("storage unreachable")
	}
	return nil
}

func TestReadinessMatrix(t *testing.T) {
	tests := []struct {
		mode        string
		mqttUp      bool
		storageDown bool
		spool       bool
		spoolBroken bool // spool directory vanished: writes fail
		wantCode    int
		wantBody    string
	}{
		{"live", true, false, false, false, 200, "ready\n"},
		{"live", true, true, false, false, 503, "flush failed"},
		{"live", true, false, true, false, 200, "ready\n"},
		{"live", true, true, true, false, 200, "degraded"},
		{"live", true, true, true, true, 503, "flush failed"},
		{"live", false, false, true, false, 503, "mqtt"},
		{"live", false, true, false, false, 503, "mqtt"},
		{"replay", false, false, false, false, 200, "ready\n"},
		{"replay", false, true, false, false, 503, "flush failed"},
		{"replay", false, false, true, false, 200, "ready\n"},
		{"replay", false, true, true, false, 200, "degraded"},
	}
	for _, tc := range tests {
		var store ingest.Store = fakeStorage{down: tc.storageDown}
		var spool *ingest.Spool
		if tc.spool {
			dir := t.TempDir()
			var err error
			if spool, err = ingest.OpenSpool(store, dir, 1<<20, 0); err != nil {
				t.Fatal(err)
			}
			if tc.spoolBroken {
				if err := os.RemoveAll(dir); err != nil {
					t.Fatal(err)
				}
			}
			store = spool
		}
		var mqttUp, flushOK atomic.Bool
		mqttUp.Store(tc.mqttUp)
		// What run's flush does: one Put, flushOK = it succeeded.
		flushOK.Store(store.Put(context.Background(), "receptions/region=SEA/date=2026-11-01/hour=00/part-a.parquet", []byte("x")) == nil)

		h := httpHandler(tc.mode, &mqttUp, &flushOK, storageUpFunc(spool, &flushOK))
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/readyz", nil))
		if rec.Code != tc.wantCode || !strings.Contains(rec.Body.String(), tc.wantBody) {
			t.Errorf("%+v: /readyz = %d %q, want %d containing %q", tc, rec.Code, rec.Body.String(), tc.wantCode, tc.wantBody)
		}
	}
}

func TestConfigValidate(t *testing.T) {
	tests := []struct {
		qos      int
		clean    bool
		clientID string
		ok       bool
	}{
		{0, true, "", true},
		{1, false, "meshtwin-sea-1", true},
		{1, true, "", true},
		{2, true, "", false},
		{1, false, "", false}, // persistent session with a random id: orphaned sessions
	}
	for _, tc := range tests {
		var c config
		c.MQTTQoS, c.MQTT.CleanSession, c.MQTT.ClientID = tc.qos, tc.clean, tc.clientID
		if err := c.validate(); (err == nil) != tc.ok {
			t.Errorf("%+v: validate = %v, want ok=%v", tc, err, tc.ok)
		}
	}
}

// metricValue reads one sample from the default registry (0 if absent).
func metricValue(t *testing.T, name string, labels map[string]string) float64 {
	t.Helper()
	mfs, err := prometheus.DefaultGatherer.Gather()
	if err != nil {
		t.Fatal(err)
	}
	for _, mf := range mfs {
		if mf.GetName() != name {
			continue
		}
	next:
		for _, m := range mf.GetMetric() {
			for _, lp := range m.GetLabel() {
				if labels[lp.GetName()] != lp.GetValue() {
					continue next
				}
			}
			if m.GetGauge() != nil {
				return m.GetGauge().GetValue()
			}
			return m.GetCounter().GetValue()
		}
	}
	return 0
}

// Status messages fill the observer gauges and their own result labels,
// never the packet counters.
func TestHandleStatus(t *testing.T) {
	const key = "351FC1F9E2D52044496CA2CD51999F0CC41561F41DB70B3D561838B4E4260FED"
	w := &ingest.Writer{Now: time.Now, FlushRows: 100, FlushAge: time.Hour}
	result := func(r string) float64 {
		return metricValue(t, "meshtwin_ingest_messages_total", map[string]string{"result": r})
	}
	okBefore, statusBefore, dupBefore, badBefore, mismatchBefore := result("ok"), result("status"), result("status_duplicate"), result("bad_status"),
		metricValue(t, "meshtwin_ingest_status_origin_mismatch_total", nil)

	msg := `{"status":"online","timestamp":"2026-12-01T21:47:28+00:00","origin_id":"` + strings.Repeat("AB", 32) +
		`","stats":{"noise_floor":-120,"battery_mv":4201,"last_snr":-3.5,"recv":7}}`
	rec := replay.Record{RecvTime: time.Now(), Topic: "meshcore/SEA/" + key + "/status", Payload: []byte(msg)}
	handle(w, rec)
	handle(w, rec) // redelivery
	handle(w, replay.Record{RecvTime: time.Now(), Topic: rec.Topic, Payload: []byte(`{"status":"online","stats":{"recv":"x"}}`)})

	if got := result("ok") - okBefore; got != 0 {
		t.Errorf("packet ok counter moved by %v", got)
	}
	for r, want := range map[string]float64{"status": statusBefore + 1, "status_duplicate": dupBefore + 1, "bad_status": badBefore + 1} {
		if got := result(r); got != want {
			t.Errorf("result %s = %v, want %v", r, got, want)
		}
	}
	if got := metricValue(t, "meshtwin_ingest_status_origin_mismatch_total", nil); got != mismatchBefore+2 {
		t.Errorf("origin mismatches = %v, want %v", got, mismatchBefore+2)
	}
	l := map[string]string{"observer": "351FC1F9", "region": "SEA"}
	for name, want := range map[string]float64{
		"meshtwin_observer_noise_floor_dbm": -120, "meshtwin_observer_battery_millivolts": 4201,
		"meshtwin_observer_last_snr_db": -3.5, "meshtwin_observer_recv_packets": 7, "meshtwin_observer_online": 1,
		"meshtwin_observer_last_status_timestamp_seconds": 1796161648,
	} {
		if got := metricValue(t, name, l); got != want {
			t.Errorf("%s = %v, want %v", name, got, want)
		}
	}

	// Noise floor 0 means "not calibrated yet": the gauge keeps the last real value.
	handle(w, replay.Record{RecvTime: time.Now(), Topic: rec.Topic,
		Payload: []byte(`{"status":"online","timestamp":"2026-12-01T21:52:28+00:00","stats":{"noise_floor":0}}`)})
	if got := metricValue(t, "meshtwin_observer_noise_floor_dbm", l); got != -120 {
		t.Errorf("noise floor after an uncalibrated 0 = %v, want -120 kept", got)
	}
}
