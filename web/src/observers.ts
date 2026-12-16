import type { NoiseFloorSource, ObserverHealth } from './api/types';

export type RegionObserver = ObserverHealth & { region: string; modelFloor: number };

// Every region's observers in one list: offline first (that's what needs attention), then by region and id.
export function collect(docs: { region: string; modelFloor: number; observers: ObserverHealth[] }[]): RegionObserver[] {
  return docs
    .flatMap((d) => d.observers.map((o) => ({ ...o, region: d.region, modelFloor: d.modelFloor })))
    .sort((a, b) => (a.status === b.status ? 0 : a.status === 'offline' ? -1 : 1)
      || a.region.localeCompare(b.region) || a.id.localeCompare(b.id));
}

// -120 is the firmware's clamp: the true floor is at or below it, so say "≤" rather than a number it isn't.
export function floorText(nf: ObserverHealth['noise_floor'], model: number): string {
  if (!nf) return 'no reading yet';
  if (nf.clamped) return '≤ −120 dBm, at the radio’s limit';
  const over = Math.round(nf.median_dbm - model);
  const m = `${Math.round(nf.median_dbm)} dBm`.replace('-', '−');
  return over >= 1 ? `${m}, ${over} dB above model` : `${m}, as modelled`;
}

const FLAGS: Record<string, string> = {
  event_queue_full: 'event queue full',
  cad_timeout: 'channel-activity timeout',
  start_rx_timeout: 'receive start timeout',
};
export const flagText = (f: string): string => FLAGS[f] ?? f.replace(/_/g, ' ');

export const SOURCE: Record<NoiseFloorSource, string> = {
  measured: 'measured at the observer',
  measured_clamped: 'at or below the radio’s −120 limit',
  model: 'modelled, no reading',
};
