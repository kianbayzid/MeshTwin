import type { Passes, SatPass } from './api/types';

export interface Upcoming {
  name: string;
  norad: number;
  stale: boolean;
  pass: SatPass;
  overhead: boolean; // rise <= now < set
}

// Passes not over yet, across all satellites, soonest first.
export function upcoming(doc: Passes, now: number, limit = 6): Upcoming[] {
  return doc.satellites
    .flatMap((s) =>
      s.passes
        .filter((p) => Date.parse(p.set) > now)
        .map((p) => ({ name: s.name, norad: s.norad_id, stale: s.stale, pass: p, overhead: Date.parse(p.rise) <= now })),
    )
    .sort((a, b) => Date.parse(a.pass.rise) - Date.parse(b.pass.rise) || a.norad - b.norad)
    .slice(0, limit);
}

const POINTS = ['N', 'NNE', 'NE', 'ENE', 'E', 'ESE', 'SE', 'SSE', 'S', 'SSW', 'SW', 'WSW', 'W', 'WNW', 'NW', 'NNW'];
export const compass = (az: number): string => POINTS[Math.round((((az % 360) + 360) % 360) / 22.5) % 16]!;

export function until(ms: number): string {
  const m = Math.round(ms / 60_000);
  if (m < 1) return 'under 1 min';
  if (m < 60) return `${m} min`;
  return `${Math.floor(m / 60)} h ${m % 60} min`;
}
