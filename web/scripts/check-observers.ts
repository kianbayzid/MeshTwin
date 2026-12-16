// Self-check for src/observers.ts. Run: node --experimental-strip-types scripts/check-observers.ts
import { collect, flagText, floorText } from '../src/observers.ts';
import type { ObserverHealth } from '../src/api/types.ts';

function eq(a: unknown, b: unknown, msg: string): void {
  if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error(`check-observers: ${msg}: ${JSON.stringify(a)} != ${JSON.stringify(b)}`);
}
const obs = (id: string, status: 'online' | 'offline') => ({ id, status }) as ObserverHealth;

eq(collect([
  { region: 'SEA', modelFloor: -120, observers: [obs('B0000000', 'online'), obs('A0000000', 'online')] },
  { region: 'MCO', modelFloor: -120, observers: [obs('C0000000', 'online'), obs('D0000000', 'offline')] },
]).map((o) => `${o.region}/${o.id}`), ['MCO/D0000000', 'MCO/C0000000', 'SEA/A0000000', 'SEA/B0000000'],
'offline first, then region, then id');
eq(collect([]), [], 'no regions');

eq(floorText(null, -120), 'no reading yet', 'no reading');
eq(floorText({ median_dbm: -120, clamped: true, readings: 3 }, -120), '≤ −120 dBm, at the radio’s limit', 'clamped');
eq(floorText({ median_dbm: -111.6, clamped: false, readings: 3 }, -120), '−112 dBm, 8 dB above model', 'noisy site');
eq(floorText({ median_dbm: -119.8, clamped: false, readings: 3 }, -120), '−120 dBm, as modelled', 'under 1 dB is as modelled');

eq(['cad_timeout', 'bit_3'].map(flagText), ['channel-activity timeout', 'bit 3'], 'known and unknown flags');
console.log('check-observers: ok');
