// Self-check for src/passes.ts. Run: node --experimental-strip-types scripts/check-passes.ts
import { compass, until, upcoming } from '../src/passes.ts';
import type { Passes, SatPass } from '../src/api/types.ts';

function eq(a: unknown, b: unknown, msg: string): void {
  if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error(`check-passes: ${msg}: ${JSON.stringify(a)} != ${JSON.stringify(b)}`);
}
const pass = (rise: string, set: string): SatPass => ({
  rise, peak: rise, set, duration_s: 0, max_elevation_deg: 10, peak_azimuth_deg: 0, min_range_km: 900,
  fspl_db_at_min_range: 144, visible: null, partial: false,
});
const sat = (norad: number, passes: SatPass[]) =>
  ({ norad_id: norad, name: `S${norad}`, element_epoch: '', element_age_hours: 1, stale: false, passes });
const doc = { satellites: [
  sat(2, [pass('2026-12-02T10:00:00Z', '2026-12-02T10:10:00Z'), pass('2026-12-02T12:00:00Z', '2026-12-02T12:10:00Z')]),
  sat(1, [pass('2026-12-02T11:00:00Z', '2026-12-02T11:10:00Z'), pass('2026-12-02T12:00:00Z', '2026-12-02T12:10:00Z')]),
] } as unknown as Passes;
const at = (iso: string) => Date.parse(iso);

eq(upcoming(doc, at('2026-12-02T09:00:00Z')).map((u) => u.pass.rise.slice(11, 16) + '/' + u.norad),
  ['10:00/2', '11:00/1', '12:00/1', '12:00/2'], 'soonest first across satellites, ties by NORAD id');
eq(upcoming(doc, at('2026-12-02T10:05:00Z')).map((u) => [u.norad, u.overhead]),
  [[2, true], [1, false], [1, false], [2, false]], 'a pass in progress is kept and marked overhead');
eq(upcoming(doc, at('2026-12-02T10:10:00Z')).length, 3, 'a pass ends at its set time');
eq(upcoming(doc, at('2026-12-02T13:00:00Z')), [], 'all passes over');
eq(upcoming(doc, at('2026-12-02T09:00:00Z'), 2).length, 2, 'limit');
eq([0, 11.2, 11.3, 45, 90, 180, 270, 348.7, 348.8, 360, -22.5].map(compass),
  ['N', 'N', 'NNE', 'NE', 'E', 'S', 'W', 'NNW', 'N', 'N', 'NNW'], 'compass points');
eq([0, 29_999, 30_000, 59 * 60_000, 60 * 60_000, 125 * 60_000].map(until),
  ['under 1 min', 'under 1 min', '1 min', '59 min', '1 h 0 min', '2 h 5 min'], 'countdown');
console.log('check-passes: ok');
