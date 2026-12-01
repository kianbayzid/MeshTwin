package ingest

import (
	"cmp"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"strings"
	"time"

	"meshtwin/ingest/internal/observer"
)

// ErrBadStatus is a status message we cannot use: bad JSON, a wrong type, or
// no "status" field.
var ErrBadStatus = errors.New("malformed status message")

// ObserverStatus is one row of the observer_status table: one per status
// message. The observer's name and any location fields are not stored
// (companions are personal devices; see CLAUDE.md, Privacy).
type ObserverStatus struct {
	SchemaVersion   int16     `parquet:"schema_version"`
	StatusID        [16]byte  `parquet:"status_id"`
	ObserverID      string    `parquet:"observer_id,dict"`
	Region          string    `parquet:"region,dict"`
	RxTime          time.Time `parquet:"rx_time,timestamp(microsecond:utc)"`
	Status          string    `parquet:"status,dict"`
	Model           *string   `parquet:"model,optional,dict"`
	FirmwareVersion *string   `parquet:"firmware_version,optional,dict"`
	Radio           *string   `parquet:"radio,optional,dict"`
	ClientVersion   *string   `parquet:"client_version,optional,dict"`
	BatteryMV       *int32    `parquet:"battery_mv,optional"`
	UptimeS         *int64    `parquet:"uptime_s,optional"`
	NoiseFloorDBm   *int16    `parquet:"noise_floor_dbm,optional"` // raw: 0 = not calibrated, -120 = clamp floor
	LastRSSIDBm     *int16    `parquet:"last_rssi_dbm,optional"`
	LastSNRDB       *float32  `parquet:"last_snr_db,optional"`
	TxAirS          *int64    `parquet:"tx_air_s,optional"`
	RxAirS          *int64    `parquet:"rx_air_s,optional"`
	Recv            *int64    `parquet:"recv,optional"`
	Sent            *int64    `parquet:"sent,optional"`
	FloodRx         *int64    `parquet:"flood_rx,optional"`
	FloodTx         *int64    `parquet:"flood_tx,optional"`
	DirectRx        *int64    `parquet:"direct_rx,optional"`
	DirectTx        *int64    `parquet:"direct_tx,optional"`
	RecvErrors      *int64    `parquet:"recv_errors,optional"`
	QueueLen        *int32    `parquet:"queue_len,optional"`
	ErrorFlags      *int32    `parquet:"error_flags,optional"` // uint16 bitmask, sticky since boot
	DataSource      string    `parquet:"data_source,dict"`
}

func (s ObserverStatus) id() [16]byte    { return s.StatusID }
func (s ObserverStatus) time() time.Time { return s.RxTime }

// convertStatus turns a status message into a row. The topic key is the
// observer identity (as for packets); a different origin_id is flagged, not
// trusted. Status is published retained, so every (re)subscribe replays the
// last one: StatusID makes that replay idempotent. It is not dropped, because
// the first retained message after a restart may be new to us.
func convertStatus(region, observerID string, payload []byte, recv time.Time) (Result, error) {
	var msg observer.Status
	if err := json.Unmarshal(payload, &msg); err != nil {
		return Result{}, fmt.Errorf("%w: %w", ErrBadStatus, err)
	}
	if msg.Status == "" {
		return Result{}, fmt.Errorf("%w: no status field", ErrBadStatus)
	}
	row := &ObserverStatus{
		SchemaVersion:   SchemaVersion,
		ObserverID:      observerID,
		Region:          region,
		RxTime:          rxTime(msg.Timestamp, recv),
		Status:          msg.Status,
		Model:           known(msg.Model),
		FirmwareVersion: known(msg.FirmwareVersion),
		Radio:           known(msg.Radio),
		ClientVersion:   known(msg.ClientVersion),
		StatusID:        receptionID(observerID, msg.Timestamp, payload),
	}
	if msg.Status == "offline" {
		// The LWT's timestamp is when the bridge connected, not when it dropped.
		row.RxTime = recv.UTC()
	}
	if s := msg.Stats; s != nil {
		row.BatteryMV = toInt[int32](s.BatteryMV)
		row.UptimeS = toInt[int64](s.UptimeSecs)
		row.NoiseFloorDBm = toInt[int16](s.NoiseFloor)
		row.LastRSSIDBm = toInt[int16](s.LastRSSI)
		if s.LastSNR != nil && math.Abs(*s.LastSNR) <= math.MaxFloat32 {
			v := float32(*s.LastSNR)
			row.LastSNRDB = &v
		}
		row.TxAirS = toInt[int64](s.TxAirSecs)
		row.RxAirS = toInt[int64](s.RxAirSecs)
		row.Recv = toInt[int64](cmp.Or(s.Recv, s.PacketsRx))
		row.Sent = toInt[int64](cmp.Or(s.Sent, s.PacketsTx))
		row.FloodRx = toInt[int64](s.FloodRx)
		row.FloodTx = toInt[int64](s.FloodTx)
		row.DirectRx = toInt[int64](s.DirectRx)
		row.DirectTx = toInt[int64](s.DirectTx)
		row.RecvErrors = toInt[int64](s.RecvErrors)
		row.QueueLen = toInt[int32](s.QueueLen)
		row.ErrorFlags = toInt[int32](cmp.Or(s.Errors, s.DebugFlags))
	}
	return Result{
		Status:         row,
		OriginMismatch: msg.OriginID != "" && msg.OriginID != "DEVICE" && !strings.EqualFold(msg.OriginID, observerID),
	}, nil
}

// toInt narrows a JSON number to a column type; a fraction or a value out of
// range is broker junk and becomes null rather than a wrapped or rounded value.
func toInt[T int16 | int32 | int64](f *float64) *T {
	if f == nil || *f != math.Trunc(*f) {
		return nil
	}
	lo, hi := float64(math.MinInt64), math.Exp2(63) // hi is exclusive: float64(MaxInt64) rounds up to 2^63
	switch any(T(0)).(type) {
	case int16:
		lo, hi = math.MinInt16, math.MaxInt16+1
	case int32:
		lo, hi = math.MinInt32, math.MaxInt32+1
	}
	if *f < lo || *f >= hi {
		return nil
	}
	v := T(*f)
	return &v
}

// known maps empty and the bridges' "not known" sentinels to null.
func known(s string) *string {
	if s == "" || s == "unknown" || s == "0,0,0,0" {
		return nil
	}
	return &s
}
