// Self-check for provenance() in src/format.ts. Run: node --experimental-strip-types scripts/check-provenance.ts
import { provenance } from '../src/format.ts';

function eq(a: unknown, b: unknown, msg: string): void {
  if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error(`check-provenance: ${msg}: ${JSON.stringify(a)} != ${JSON.stringify(b)}`);
}
const z = { live: 0, replay: 0, synthetic: 0, unknown: 0 };
eq(provenance(undefined), null, 'older summary without counts');
eq(provenance(z), null, 'empty window');
eq(provenance({ ...z, live: 5 }), { text: 'Live', live: true }, 'all live');
eq(provenance({ ...z, synthetic: 75571 }), { text: 'Synthetic', live: false }, 'all synthetic');
eq(provenance({ ...z, unknown: 3 }), { text: 'Unknown (pre-v2 data)', live: false }, 'all v1');
eq(provenance({ synthetic: 2 }), { text: 'Synthetic', live: false }, 'missing keys count as 0');
eq(provenance({ ...z, live: 37218, replay: 38319, unknown: 34 }), { text: 'Mixed · 49% live', live: false }, 'mixed');
eq(provenance({ ...z, live: 999, unknown: 1 }), { text: 'Mixed · 99% live', live: false }, 'never rounds up to 100');
eq(provenance({ ...z, live: 1, synthetic: 999 }), { text: 'Mixed · <1% live', live: false }, 'a trace of live shows');
eq(provenance({ ...z, live: 29, synthetic: 71 }), { text: 'Mixed · 29% live', live: false }, 'no float drift at 29%');
eq(provenance({ ...z, live: 57, synthetic: 43 }), { text: 'Mixed · 57% live', live: false }, 'no float drift at 57%');
eq(provenance({ ...z, live: 58, synthetic: 42 }), { text: 'Mixed · 58% live', live: false }, 'no float drift at 58%');
console.log('check-provenance: ok');
