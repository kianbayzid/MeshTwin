// Types for docs/api-contract.md (v1). Locations are 0.01° grid cells; the API never sends raw points.

export interface Meta {
  schema_version: number;
  region: string;
  generated_at: string;
  window: { from: string; to: string } | null; // null only for terrain.json
  source: string;
  data_sources?: DataSources; // topology only: reception rows by origin in the window
}

export interface DataSources {
  live?: number;
  replay?: number;
  synthetic?: number;
  unknown?: number; // schema v1 rows, written before the column existed
}

export interface GridLocation {
  lat: number;
  lon: number;
  grid_deg: number;
}

export type Role = 'repeater' | 'companion' | 'room' | 'sensor' | 'unknown';

export interface Node {
  id: string;
  role: Role;
  name: string | null;
  location: GridLocation | null;
  observer: boolean;
  degree: number;
  last_heard: string;
}

export interface Link {
  a: string;
  b: string;
  observations: number;
  confidence: number;
  snr_db: { median: number; p10: number; p90: number; samples: number } | null;
  rssi_dbm: { median: number; samples: number } | null;
  first_seen: string;
  last_seen: string;
}

export interface Topology {
  meta: Meta;
  stats: {
    receptions: number;
    flood_receptions: number;
    observers: number;
    nodes: number;
    links: number;
    ambiguous_hop_share: number;
    unresolved_hops: number;
  };
  nodes: Node[];
  links: Link[];
}

export interface Spof {
  id: string;
  name: string | null;
  role: Role;
  location: GridLocation | null;
  articulation_point: boolean;
  reachable_pairs_lost: number;
  reachable_share_after: number;
  nodes_cut_off: number;
  confidence: number;
}

export interface Resilience {
  meta: Meta;
  baseline: { nodes: number; reachable_pairs: number; reachable_share: number };
  single_points_of_failure: Spof[];
  bridges: { a: string; b: string; reachable_pairs_lost: number; confidence: number }[];
}

export interface ResidualLink {
  a: string;
  b: string;
  distance_km: number;
  predicted_snr_db: number;
  observed_snr_db: number;
  residual_db: number;
  samples: number;
  line_of_sight: boolean;
  fresnel_clearance: number;
  diffraction_loss_db: number;
  confidence: number;
  noise_floor_dbm?: number; // the floor predicted_snr_db used; absent in documents from before Observer Phase B
  noise_floor_source?: NoiseFloorSource;
}

// measured: the receiving observer's median reading; measured_clamped: at the firmware's -120 dBm limit, so
// min(model, -120); model: no reading, the computed kTB + noise figure floor.
export type NoiseFloorSource = 'measured' | 'measured_clamped' | 'model';

export interface Residuals {
  meta: Meta;
  model: { name: string; version: string; dem: string };
  summary: {
    links: number;
    median_abs_residual_db: number | null;
    rmse_db: number | null;
    bias_db: number | null;
    measured_floor_links?: number;
  };
  links: ResidualLink[];
}

export interface PlacementCandidate {
  rank: number;
  location: GridLocation;
  score: number;
  coverage_gain_nodes: number;
  spofs_removed: string[];
  reachable_pairs_gained: number;
  new_links: { to: string; predicted_snr_db: number }[];
}

export interface Placement {
  meta: Meta;
  method: {
    grid_deg: number;
    candidates_scored: number;
    antenna_height_m: number;
    model: string;
    dem: string;
    spofs_checked_top: number;
  };
  candidates: PlacementCandidate[];
}

export interface Coverage {
  meta: Meta;
  method: {
    grid_deg: number;
    model: string;
    dem: string;
    tx_height_m: number;
    rx_height_m: number;
    max_distance_km: number;
    snr_floor_db: number;
    transmitters: number;
  };
  grid: { north: number; west: number; rows: number; cols: number }; // cell centres; row 0 is the north row
  snr_db: (number | null)[]; // row-major, rows × cols; null = no transmitter in range
}

export const linkKey = (a: string, b: string): string => (a < b ? `${a}|${b}` : `${b}|${a}`);

export interface Surprising {
  meta: Meta;
  observed_but_predicted_impossible: {
    a: string;
    b: string;
    distance_km: number;
    predicted_snr_db: number;
    observed_snr_db: number;
    samples: number;
    confidence: number;
    possible_reasons: string[];
  }[];
  predicted_strong_but_never_seen: {
    a: string;
    b: string;
    distance_km: number;
    predicted_snr_db: number;
    both_active: boolean;
    possible_reasons: string[];
  }[];
}

export interface RegionInfo {
  region: string;
  updated_at: string | null;
  nodes: number | null; // null until the topology job has run
  links: number | null;
  summaries: string[];
}

export interface ApiErrorBody {
  error: { code: string; message: string };
}

export interface Profile {
  a: string;
  b: string;
  distance_km: number;
  antenna_a_m: number;
  antenna_b_m: number;
  ground_m: number[];
  bulge_m: number[];
  fresnel_r1_m: number[];
  line_of_sight: boolean;
  fresnel_clearance: number;
  diffraction_loss_db: number;
}

export interface ProfileResponse {
  meta: Meta;
  model: Residuals['model'];
  params: { freq_mhz: number; k_factor: number; grid_deg: number };
  profile: Profile;
}

export interface IngestStatus {
  messages_per_s: number | null;
  sync_lag_s: number | null;
  spool_bytes: number | null;
  spool_max_bytes: number | null;
  storage_up: boolean | null;
  mqtt_connected: boolean | null;
}

export interface StatusResponse {
  as_of: string;
  ingest: IngestStatus;
}

// GET /regions/{region}/passes (Satellite Phase B). Times RFC 3339 UTC; the station is its 0.01° cell centre.
export interface SatPass {
  rise: string;
  peak: string;
  set: string;
  duration_s: number;
  max_elevation_deg: number;
  peak_azimuth_deg: number; // clockwise from true north
  min_range_km: number;
  fspl_db_at_min_range: number;
  visible: { start: string; end: string; duration_s: number } | null; // null: terrain hides the whole pass
  partial: boolean; // cut by the prediction window's edge
}

export interface Passes {
  meta: Meta;
  station: { location: GridLocation; antenna_agl_m: number };
  method: {
    model: string;
    terrain: string;
    freq_mhz: number;
    min_elevation_deg: number;
    horizon_mask_deg: { min: number; max: number; mean: number; max_km: number };
  };
  satellites: {
    norad_id: number;
    name: string;
    element_epoch: string;
    element_age_hours: number;
    stale: boolean; // orbital elements over 72 h old: predictions drift km per day
    passes: SatPass[];
  }[];
}

// GET /regions/{region}/observers (Observer telemetry Phase B). Window ends at the newest status row.
export interface ObserverHealth {
  id: string;
  role: Role | null; // null: never advertised
  name: string | null; // repeaters and room servers only
  location: GridLocation | null;
  status: 'online' | 'offline';
  last_seen: string; // to the minute
  firmware_version: string | null;
  radio: string | null; // "freq,bw,sf,cr" as sent
  client_version: string | null;
  battery_mv: number | null;
  uptime_s: number | null;
  reboots: number;
  outages: number;
  noise_floor: { median_dbm: number; clamped: boolean; readings: number } | null;
  channel: { busy_pct: number | null; tx_duty_pct: number | null; rx_errors_per_h: number | null; hours: number } | null;
  error_flags: string[] | null;
}

export interface Observers {
  meta: Meta;
  model_noise_floor_dbm: number;
  observers: ObserverHealth[];
}
