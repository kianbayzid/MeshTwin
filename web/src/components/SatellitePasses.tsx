import type { Passes } from '../api/types';
import { compass, until, upcoming } from '../passes';

const hhmm = (iso: string) => new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

// Next passes over the region's ground station. Text carries every state (overhead, hidden, old orbit), not colour.
export function SatellitePasses({ doc, now }: { doc: Passes; now: number }) {
  const next = upcoming(doc, now);
  return (
    <section aria-labelledby="passes-h">
      <h2 id="passes-h">Satellite passes</h2>
      <p className="hint-line">
        {doc.meta.region} station · {doc.satellites.length} LoRa satellites · {doc.method.model},{' '}
        {doc.method.terrain === 'flat (no DEM)' ? 'no terrain' : 'terrain horizon'}
      </p>
      {next.length === 0 ? (
        <p className="hint-line warn">No passes left in the last prediction (made {hhmm(doc.meta.generated_at)}). The job runs every 2 h.</p>
      ) : (
        <ol className="passes">
          {next.map(({ name, norad, stale, pass, overhead }) => (
            <li key={`${norad}-${pass.rise}`}>
              <span className="pass-head">
                <span className="pass-name">{name}</span>
                <span className={`mono${overhead ? ' live' : ''}`}>
                  {overhead ? 'overhead now' : `in ${until(Date.parse(pass.rise) - now)}`}
                </span>
              </span>
              <span className="pass-detail mono">
                {hhmm(pass.rise)}–{hhmm(pass.set)} · peak {Math.round(pass.max_elevation_deg)}° {compass(pass.peak_azimuth_deg)} ·{' '}
                {pass.visible ? `${Math.round(pass.visible.duration_s / 60)} min clear` : 'hidden by terrain'}
              </span>
              {stale && <span className="pass-detail warn" title="Orbital elements over 72 h old: times may be off">old orbit data</span>}
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
