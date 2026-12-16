import { ago, duration } from '../format';
import { flagText, floorText, type RegionObserver } from '../observers';

const pct1 = (v: number | null | undefined) => (v == null ? '—' : `${v.toFixed(1)}%`);

// Health of the radios feeding the twin. Every state is words (online, offline since …), not colour alone.
export function ObserverHealth({ list, now }: { list: RegionObserver[]; now: number }) {
  return (
    <section aria-labelledby="observers-h">
      <h2 id="observers-h">Observers</h2>
      <ul className="observers">
        {list.map((o) => (
          <li key={`${o.region}-${o.id}`}>
            <span className="pass-head">
              <span className="pass-name">{o.name ?? <span className="mono">{o.id}</span>} <small>{o.region}</small></span>
              <span className={`mono${o.status === 'online' ? ' live' : ' warn'}`}>
                {o.status === 'online' ? `online · ${ago(o.last_seen, now)}` : `offline since ${ago(o.last_seen, now)}`}
              </span>
            </span>
            <dl className="kv">
              <dt>Noise floor</dt><dd className="mono">{floorText(o.noise_floor, o.modelFloor)}</dd>
              <dt>Channel busy</dt>
              <dd className="mono" title="Receive time counts parsed frames only, so this is a lower bound">
                {o.channel ? `≥ ${pct1(o.channel.busy_pct)} · tx ${pct1(o.channel.tx_duty_pct)}` : '—'}
              </dd>
              {o.channel?.rx_errors_per_h != null && (<><dt>Receive errors</dt><dd className="mono">{o.channel.rx_errors_per_h.toFixed(1)}/h</dd></>)}
              <dt>Battery</dt><dd className="mono">{o.battery_mv != null ? `${(o.battery_mv / 1000).toFixed(2)} V` : '—'}</dd>
              <dt>Uptime</dt><dd className="mono">{o.uptime_s != null ? duration(o.uptime_s) : '—'}</dd>
              <dt>In window</dt><dd className="mono">{o.reboots} reboots · {o.outages} outages</dd>
              {o.error_flags && o.error_flags.length > 0 && (
                <><dt>Radio errors</dt><dd className="mono warn">{o.error_flags.map(flagText).join(', ')}</dd></>
              )}
            </dl>
          </li>
        ))}
      </ul>
    </section>
  );
}
