/**
 * DataLog Page
 * Unified chronological log of pump activations and sensor readings (pH, EC, Temp)
 * for trend analysis and post-dosing conclusions.
 */
import React, { useState, useEffect, useCallback } from 'react';
import axios from 'axios';

// ── colour helpers ──────────────────────────────────────────────────────────
const phColor  = v => { if (v === null) return 'text-slate-500'; if (v < 5.0 || v > 7.5) return 'text-rose-400'; if (v < 5.5 || v > 6.8) return 'text-amber-400'; return 'text-cyan-400'; };
const ecColor  = v => { if (v === null) return 'text-slate-500'; if (v < 0.5 || v > 3.5) return 'text-rose-400'; if (v < 0.8) return 'text-amber-400'; return 'text-emerald-400'; };
const tmpColor = v => { if (v === null) return 'text-slate-500'; if (v > 28 || v < 16) return 'text-rose-400'; return 'text-orange-400'; };

const PUMP_META = {
  'Pump 1': { label: 'Nut A',   color: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30' },
  'Pump 2': { label: 'Nut B',   color: 'bg-teal-500/15    text-teal-300    border-teal-500/30' },
  'Pump 3': { label: 'pH UP',   color: 'bg-cyan-500/15    text-cyan-300    border-cyan-500/30' },
  'Pump 4': { label: 'pH DOWN', color: 'bg-orange-500/15  text-orange-300  border-orange-500/30' },
};
const pumpBadge = name => {
  const key = Object.keys(PUMP_META).find(k => name?.includes(k));
  const m = key ? PUMP_META[key] : { label: name, color: 'bg-slate-700 text-slate-300 border-slate-600' };
  return (
    <span className={`inline-flex items-center px-2 py-0.5 rounded border text-[11px] font-semibold ${m.color}`}>
      {m.label}
    </span>
  );
};

const TYPE_STYLES = {
  pump:  'bg-violet-500/10  text-violet-400 border-violet-500/20',
  ph:    'bg-cyan-500/10    text-cyan-400   border-cyan-500/20',
  ec:    'bg-emerald-500/10 text-emerald-400 border-emerald-500/20',
  temp:  'bg-orange-500/10  text-orange-400 border-orange-500/20',
};
const TypeBadge = ({ type }) => {
  const labels = { pump: 'PUMP', ph: 'pH', ec: 'EC', temp: 'TEMP' };
  return (
    <span className={`inline-flex items-center px-2 py-0.5 rounded border text-[10px] font-bold tracking-wider ${TYPE_STYLES[type]}`}>
      {labels[type]}
    </span>
  );
};

const parseDate = dateStr => {
  if (!dateStr) return new Date(0);
  let clean = dateStr.replace(/ IST| UTC| GMT/g, '');
  clean = clean.replace(' ', 'T');
  return new Date(clean);
};

const fmt = iso => {
  if (!iso) return '—';
  const d = parseDate(iso);
  if (isNaN(d.getTime())) return 'Invalid Date';
  return d.toLocaleString('en-IN', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
};

const safe = v => (v === null || v === undefined || isNaN(v)) ? null : Number(v);
const avgArr = arr => arr.length ? arr.reduce((a, b) => a + b, 0) / arr.length : null;

const FILTERS = ['all', 'pump', 'ph', 'ec', 'temp'];
const LIMITS  = [50, 100, 200, 500];

export default function DataLog() {
  const [rows,      setRows]      = useState([]);
  const [filter,    setFilter]    = useState('all');
  const [limit,     setLimit]     = useState(200);
  const [loading,   setLoading]   = useState(true);
  const [error,     setError]     = useState(null);
  const [lastFetch, setLastFetch] = useState(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [pumpsRes, phRes, ecRes, tempRes] = await Promise.all([
        axios.get('/get_pump_logs'),
        axios.get('/get_ph_history'),
        axios.get('/get_tds_history'),
        axios.get('/get_temperature_humidity_history'),
      ]);

      const combined = [
        ...(pumpsRes.data.pump_logs || []).map(p => ({
          type:     'pump',
          ts:       p.timestamp,
          pumpName: p.pump_name,
          duration: p.duration,
          trigger:  p.trigger_type,
          ph: null, ec: null, temp: null,
        })),
        ...(phRes.data.ph_data || []).map(p => ({
          type: 'ph',
          ts:   p.timestamp,
          ph:   safe(p.ph_value),
          ec: null, temp: null, pumpName: null,
        })),
        ...(ecRes.data.tds_data || []).map(p => ({
          type: 'ec',
          ts:   p.date || p.timestamp,
          ec:   safe(p.tds_value),
          ph: null, temp: null, pumpName: null,
        })),
        ...(tempRes.data.temperature_humidity_data || []).map(p => ({
          type: 'temp',
          ts:   p.date || p.timestamp,
          temp: safe(p.temperature),
          ph: null, ec: null, pumpName: null,
        })),
      ];

      combined.sort((a, b) => parseDate(b.ts) - parseDate(a.ts));
      setRows(combined);
      setLastFetch(new Date());
    } catch (e) {
      setError('Failed to fetch data: ' + (e.message || 'unknown'));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const visible = rows.filter(r => filter === 'all' || r.type === filter).slice(0, limit);

  const pumpCount = rows.filter(r => r.type === 'pump').length;
  const phVals    = rows.filter(r => r.type === 'ph'   && r.ph   !== null).map(r => r.ph);
  const ecVals    = rows.filter(r => r.type === 'ec'   && r.ec   !== null).map(r => r.ec);
  const tmpVals   = rows.filter(r => r.type === 'temp' && r.temp !== null).map(r => r.temp);

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100 p-4" style={{ fontFamily: "'ui-monospace','SFMono-Regular','Menlo',monospace" }}>

      {/* Header */}
      <div className="flex flex-wrap items-start justify-between gap-3 mb-5">
        <div>
          <h1 className="text-base font-bold text-slate-100 tracking-tight">System Data Log</h1>
          <p className="text-[11px] text-slate-500 mt-0.5">
            Pump · pH · EC · Temperature &nbsp;·&nbsp; {rows.length.toLocaleString()} total events
            {lastFetch && <> &nbsp;·&nbsp; {lastFetch.toLocaleTimeString('en-IN', { hour12: false })}</>}
          </p>
        </div>
        <button
          onClick={load}
          disabled={loading}
          className="flex items-center gap-1.5 px-3 py-1.5 rounded bg-slate-800 border border-slate-700 text-slate-300 hover:bg-slate-700 transition text-xs disabled:opacity-50"
        >
          <span className={loading ? 'inline-block animate-spin' : 'inline-block'}>↻</span>
          {loading ? 'Loading…' : 'Refresh'}
        </button>
      </div>

      {/* Stats bar */}
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 mb-5">
        {[
          { label: 'Pump Events', value: pumpCount, sub: 'total activations',                                                              color: 'text-violet-400' },
          { label: 'Avg pH',      value: avgArr(phVals)?.toFixed(2) ?? '—', sub: phVals.length ? `${Math.min(...phVals).toFixed(2)} – ${Math.max(...phVals).toFixed(2)}` : 'no data', color: phColor(avgArr(phVals)) },
          { label: 'Avg EC',      value: avgArr(ecVals)?.toFixed(2) ?? '—', sub: ecVals.length ? `${Math.min(...ecVals).toFixed(2)} – ${Math.max(...ecVals).toFixed(2)}` : 'no data', color: ecColor(avgArr(ecVals)) },
          { label: 'Avg Temp',    value: avgArr(tmpVals)?.toFixed(1) ?? '—', sub: tmpVals.length ? `${Math.min(...tmpVals).toFixed(1)} – ${Math.max(...tmpVals).toFixed(1)} °C` : 'no data', color: tmpColor(avgArr(tmpVals)) },
        ].map(s => (
          <div key={s.label} className="bg-slate-900 border border-slate-800 rounded-lg px-4 py-3">
            <p className="text-[10px] text-slate-500 uppercase tracking-widest mb-1">{s.label}</p>
            <p className={`text-xl font-bold ${s.color}`}>{s.value}</p>
            <p className="text-[10px] text-slate-600 mt-0.5">{s.sub}</p>
          </div>
        ))}
      </div>

      {/* Filter bar */}
      <div className="flex flex-wrap items-center gap-3 mb-4">
        <div className="flex gap-1.5 flex-wrap">
          {FILTERS.map(f => (
            <button
              key={f}
              onClick={() => setFilter(f)}
              className={`px-3 py-1 rounded text-[11px] border transition font-semibold ${
                filter === f
                  ? 'bg-emerald-600 border-emerald-500 text-white'
                  : 'bg-slate-800 border-slate-700 text-slate-400 hover:bg-slate-700'
              }`}
            >
              {f.toUpperCase()}
            </button>
          ))}
        </div>
        <div className="flex items-center gap-2 ml-auto">
          <span className="text-[11px] text-slate-500">Show</span>
          <select
            value={limit}
            onChange={e => setLimit(Number(e.target.value))}
            className="bg-slate-800 border border-slate-700 text-slate-300 text-xs rounded px-2 py-1"
          >
            {LIMITS.map(l => <option key={l} value={l}>{l}</option>)}
          </select>
          <span className="text-[11px] text-slate-500">rows</span>
        </div>
      </div>

      {error && (
        <div className="bg-rose-950/50 border border-rose-800/60 text-rose-400 text-xs px-4 py-3 rounded-lg mb-4">{error}</div>
      )}

      {/* Table */}
      <div className="bg-slate-900 border border-slate-800 rounded-xl overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full text-xs">
            <thead>
              <tr className="border-b border-slate-800 text-slate-500 text-[10px] uppercase tracking-wider">
                <th className="text-left px-4 py-3 font-semibold w-40">Time</th>
                <th className="text-left px-4 py-3 font-semibold w-16">Type</th>
                <th className="text-left px-4 py-3 font-semibold">Event / Value</th>
                <th className="text-right px-4 py-3 font-semibold w-16">pH</th>
                <th className="text-right px-4 py-3 font-semibold w-24">EC mS/cm</th>
                <th className="text-right px-4 py-3 font-semibold w-20">Temp °C</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/50">
              {loading && (
                <tr><td colSpan={6} className="text-center py-12 text-slate-500 text-sm">Loading data…</td></tr>
              )}
              {!loading && visible.length === 0 && (
                <tr><td colSpan={6} className="text-center py-12 text-slate-500">No data for this filter.</td></tr>
              )}
              {!loading && visible.map((row, i) => (
                <tr key={i} className={`hover:bg-slate-800/40 transition-colors ${row.type === 'pump' ? 'bg-violet-950/10' : ''}`}>
                  <td className="px-4 py-2 text-slate-400 whitespace-nowrap tabular-nums text-[11px]">{fmt(row.ts)}</td>
                  <td className="px-4 py-2"><TypeBadge type={row.type} /></td>
                  <td className="px-4 py-2">
                    {row.type === 'pump' ? (
                      <div className="flex items-center gap-2 flex-wrap">
                        {pumpBadge(row.pumpName)}
                        <span className="text-slate-300 font-semibold">{row.duration?.toFixed(1)}s</span>
                        {row.trigger && (
                          <span className={`text-[10px] px-1.5 py-0.5 rounded border ${
                            row.trigger === 'Automatic'
                              ? 'text-emerald-400 border-emerald-700/50 bg-emerald-900/20'
                              : 'text-slate-400 border-slate-700 bg-slate-800'
                          }`}>{row.trigger}</span>
                        )}
                      </div>
                    ) : (
                      <span className="text-slate-600 italic">—</span>
                    )}
                  </td>
                  <td className={`px-4 py-2 text-right tabular-nums font-bold ${phColor(row.ph)}`}>
                    {row.type === 'ph' && row.ph !== null ? row.ph.toFixed(2) : <span className="text-slate-800">—</span>}
                  </td>
                  <td className={`px-4 py-2 text-right tabular-nums font-bold ${ecColor(row.ec)}`}>
                    {row.type === 'ec' && row.ec !== null ? row.ec.toFixed(2) : <span className="text-slate-800">—</span>}
                  </td>
                  <td className={`px-4 py-2 text-right tabular-nums font-bold ${tmpColor(row.temp)}`}>
                    {row.type === 'temp' && row.temp !== null ? row.temp.toFixed(1) : <span className="text-slate-800">—</span>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {!loading && visible.length > 0 && (
          <div className="border-t border-slate-800 px-4 py-2 text-[10px] text-slate-600 flex justify-between">
            <span>Showing {visible.length} of {rows.filter(r => filter === 'all' || r.type === filter).length} events</span>
            <span>Newest first</span>
          </div>
        )}
      </div>
    </div>
  );
}
