import type { DataSources } from './api/types';

export const db = (v: number | null | undefined): string => (v == null ? '—' : `${v > 0 ? '+' : ''}${v.toFixed(1)} dB`);
export const pct = (v: number): string => `${(v * 100).toFixed(1)}%`;
export const int = (v: number): string => v.toLocaleString('en-US');

export function ago(iso: string, now: number = Date.now()): string {
  const s = Math.max(0, Math.round((now - Date.parse(iso)) / 1000));
  if (s < 90) return `${s}s ago`;
  if (s < 5400) return `${Math.round(s / 60)}m ago`;
  if (s < 172800) return `${Math.round(s / 3600)}h ago`;
  return `${Math.round(s / 86400)}d ago`;
}

export function duration(s: number): string {
  if (s < 90) return `${Math.round(s)}s`;
  if (s < 5400) return `${Math.round(s / 60)}m`;
  return `${(s / 3600).toFixed(1)}h`;
}

export const bytes = (b: number): string =>
  b >= 1e9 ? `${(b / 1e9).toFixed(2)} GB` : b >= 1e6 ? `${(b / 1e6).toFixed(1)} MB` : `${Math.round(b / 1e3)} kB`;

const ORIGIN = { live: 'Live', replay: 'Replay', synthetic: 'Synthetic', unknown: 'Unknown (pre-v2 data)' } as const;

// Where the region's data came from, as one label. null when there are no counts (older summary, empty window).
export function provenance(ds: DataSources | undefined): { text: string; live: boolean } | null {
  if (!ds) return null;
  const keys = Object.keys(ORIGIN) as (keyof typeof ORIGIN)[];
  const total = keys.reduce((t, k) => t + (ds[k] ?? 0), 0);
  if (total <= 0) return null;
  const present = keys.filter((k) => (ds[k] ?? 0) > 0);
  if (present.length === 1) return { text: ORIGIN[present[0]!], live: present[0] === 'live' };
  // Integer maths (multiply before dividing): live/total*100 can land just under N and floor to N-1.
  // Floor, so a mix never reads as 100% live; a trace of live data still shows.
  const pct = Math.floor(((ds.live ?? 0) * 100) / total);
  const share = pct === 0 && (ds.live ?? 0) > 0 ? '<1' : String(pct);
  return { text: `Mixed · ${share}% live`, live: false };
}
