// Package observer holds the JSON message format that MeshCore observer nodes
// publish to MQTT. Field names follow Cisien/meshcoretomqtt and the agessaman
// MQTT observer firmware docs (see docs/protocol.md).
package observer

import (
	"encoding/json"
	"fmt"
)

// Message is one "packets" topic message. Numeric fields are JSON strings on
// the wire, so they are kept as strings here; the ingester parses them.
//
// The decoder treats Raw as the source of truth. Route, PacketType, Hash and
// Path duplicate what Raw already contains, and Path in particular differs
// between tools ("C2 -> E2" or "C2,E2" string vs ["c2","e2"] array) and is missing on
// flood packets, hence json.RawMessage.
type Message struct {
	Origin     string          `json:"origin"`    // observer's name
	OriginID   string          `json:"origin_id"` // observer's public key, hex
	Timestamp  string          `json:"timestamp"` // ISO 8601; some tools omit the UTC offset
	Type       string          `json:"type"`      // "PACKET"
	Direction  string          `json:"direction"` // "rx" or "tx"
	Time       string          `json:"time"`      // HH:MM:SS
	Date       string          `json:"date"`      // D/M/YYYY
	Len        string          `json:"len"`
	PacketType string          `json:"packet_type"`
	Route      string          `json:"route"`
	PayloadLen string          `json:"payload_len"`
	Raw        string          `json:"raw"` // full packet, hex
	SNR        string          `json:"SNR,omitempty"`
	RSSI       string          `json:"RSSI,omitempty"`
	Score      string          `json:"score,omitempty"`
	Hash       string          `json:"hash"`
	Path       json.RawMessage `json:"path,omitempty"`
}

// PacketsTopic is the topic an observer publishes packets on:
// meshcore/{IATA}/{OBSERVER_PUBKEY}/packets.
func PacketsTopic(iata, observerPubKeyHex string) string {
	return fmt.Sprintf("meshcore/%s/%s/packets", iata, observerPubKeyHex)
}

// Status is one "status" topic message (meshcore-packet-capture and
// meshcoretomqtt, topic meshcore/{IATA}/{OBSERVER_PUBKEY}/status). Only the
// fields we keep are declared, so encoding/json drops everything else on
// decode: the node's name ("origin"), location keys and unknown extras
// ("repeat", "internal_heap") never reach a row. Unlike packets, numbers here
// are JSON numbers; a string where a number belongs fails the decode and the
// message is dropped.
//
// The LWT ("offline" set by the broker) carries only status, timestamp,
// origin and origin_id, and its timestamp is when the bridge connected.
// Sentinels: origin_id "DEVICE", model/firmware_version "unknown", radio
// "unknown" or "0,0,0,0" mean not known.
type Status struct {
	Status          string       `json:"status"`    // "online" / "offline"
	Timestamp       string       `json:"timestamp"` // ISO 8601, as in Message
	OriginID        string       `json:"origin_id"` // checked against the topic key, not stored
	Model           string       `json:"model"`
	FirmwareVersion string       `json:"firmware_version"`
	Radio           string       `json:"radio"`          // "freq,bw,sf,cr" as sent; not parsed
	ClientVersion   string       `json:"client_version"` // bridge tool/version, e.g. "meshcore-packet-capture/dev-122d959"
	Stats           *StatusStats `json:"stats"`          // absent on some messages
}

// StatusStats are device counters and gauges. Every field is optional (the
// core, radio and packet groups can each be missing; recv_errors can be an
// explicit null on older firmware). All are float64 so an integer sent as
// 4201.0 still decodes; the ingester narrows them per schema column.
// Counters and airtime are totals since boot and reset on reboot. Stats can
// be stale (cached, with a new timestamp): an unchanged uptime_secs is the tell.
type StatusStats struct {
	BatteryMV  *float64 `json:"battery_mv"`
	UptimeSecs *float64 `json:"uptime_secs"`
	Errors     *float64 `json:"errors"`      // uint16 bitmask, sticky since boot: 1 event queue full, 2 CAD timeout, 4 startRX timeout
	DebugFlags *float64 `json:"debug_flags"` // meshcoretomqtt's name for Errors
	QueueLen   *float64 `json:"queue_len"`
	NoiseFloor *float64 `json:"noise_floor"` // dBm; 0 = not calibrated yet, -120 = clamp floor (censored)
	LastRSSI   *float64 `json:"last_rssi"`   // dBm
	LastSNR    *float64 `json:"last_snr"`    // dB, 0.25 dB steps
	TxAirSecs  *float64 `json:"tx_air_secs"`
	RxAirSecs  *float64 `json:"rx_air_secs"` // estimated, parsed frames only
	Recv       *float64 `json:"recv"`        // every frame, including unparseable (flood_rx + direct_rx are parsed only)
	Sent       *float64 `json:"sent"`
	PacketsRx  *float64 `json:"packets_received"` // alias of recv
	PacketsTx  *float64 `json:"packets_sent"`     // alias of sent
	FloodTx    *float64 `json:"flood_tx"`
	DirectTx   *float64 `json:"direct_tx"`
	FloodRx    *float64 `json:"flood_rx"`
	DirectRx   *float64 `json:"direct_rx"`
	RecvErrors *float64 `json:"recv_errors"`
}
