import { useEffect, useRef, useState } from 'react'
import { Chart, chartAxisLine, chartBase, chartPalette, chartSplitLine, chartText, chartTooltip } from './chart'
import { strategyName } from './trader'

type Job = {
  id: string, operation: string, status: string, progress?: string, error?: string,
  request?: { strategy?: string, run?: string | { strategy?: string }, source?: string },
  result?: Record<string, unknown>
}
type Profile = { version: number, thresholds: Record<string, [number, number]>, simulation: Record<string, number> }
type Metric = {
  value: number | null, reason?: string, usable?: number, total?: number,
  excluded_oos?: number, excluded_ties?: number,
  histogram?: [number, number][], observed?: number, benchmark?: number
}
type RiskProfile = {
  sortino: number | null, sortino_reason?: string | null,
  var_95: number | null, cvar_95: number | null,
  mean_return: number | null, std_return: number | null,
  sessions: number, histogram: [number, number][],
}
type TradeShuffle = {
  backtest_drawdown: number | null, drawdown_50: number | null,
  drawdown_95: number | null, drawdown_worst: number | null,
  worst_5_multiple: number | null, worst_case_multiple: number | null,
  final_return: number | null, trades: number, repetitions: number,
  histogram: [number, number][], reason?: string | null,
}
type SensitivityProfile = {
  classification: 'Plateau' | 'Spike' | 'Unprofitable' | 'Insufficient',
  selected_pf: number | null, neighbor_count: number, profitable_neighbors: number,
  mean_neighbor_pf: number | null, min_neighbor_pf: number | null,
  pf_retention: number | null, reason?: string | null,
}
type WindowReport = {
  label: string, start?: string, end?: string, sessions?: number, reason?: string,
  basis?: string,
  trial_count: number, usable_trials: number, preliminary?: boolean, parameters?: Record<string, number>,
  archived_attempts?: Record<string, number>,
  performance?: { net_pnl: number, drawdown: number, trades: number, profit_factor?: number | null },
  stability?: number | null, sensitivity?: SensitivityProfile,
  concentration?: number, monthly_returns?: [string, number][],
  regimes?: Record<string, { sessions: number, return: number }>,
  stress?: { scenario: string, pnl: number | null, reason?: string }[],
  stress_baseline_delta?: number | null,
  parameter_grid?: { parameters: Record<string, number>, pnl: number, drawdown?: number, profit_factor?: number | null }[],
  pbo?: { weighted?: Metric, sharpe?: Metric, reason?: string, shared?: Record<string, Metric> },
  dsr?: Metric, benchmarks?: Record<string, Metric>,
  risk_profile?: RiskProfile,
  trade_shuffle?: TradeShuffle,
  monte_carlo?: { drawdown_95: number | null, bands: [number, number, number, number][], reason?: string }
}
type Report = {
  strategy: string, dataset: string, source: string, profile: Profile, windows: WindowReport[],
  folds: { test_start: string, test_end: string, status: string, test?: { net_pnl: number } }[], holdout?: unknown
}

const rupee = new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', maximumFractionDigits: 2 })
const percent = (n: number) => new Intl.NumberFormat('en-IN', { style: 'percent', maximumFractionDigits: 2 }).format(n)
const isFiniteNum = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value)
const fmtNum = (value: unknown, format: (n: number) => string) => isFiniteNum(value) ? format(value) : 'Unavailable'
const labels: Record<string, string> = {
  pbo: 'PBO', reality_check: 'Reality Check', dsr: 'Deflated Sharpe',
  forward: 'Profitable forward quarters', stability: 'Parameter stability', drawdown: 'Maximum drawdown'
}

async function api<T>(path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch('/api/v1' + path, body === undefined ? { signal } : {
    signal, method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  })
  const text = await response.text()
  let result: Record<string, unknown> | null = null
  if (text) {
    try { result = JSON.parse(text) as Record<string, unknown> } catch { result = null }
  }
  if (!response.ok) {
    const detail = result?.detail
    const message = Array.isArray(detail)
      ? detail.map(item => typeof item === 'object' && item && 'msg' in item ? String(item.msg) : '').filter(Boolean).join(' · ')
      : typeof detail === 'string' ? detail : ''
    throw new Error(message || `Request failed (HTTP ${response.status})`)
  }
  if (result === null) throw new Error('Unexpected empty response from local API')
  return result as T
}

function assessment(key: string, value: number, profile: Profile) {
  const [pass, review] = profile.thresholds[key]
  if (key === 'drawdown') return value <= pass ? 'Pass' : value <= review ? 'Review' : 'Fail'
  if (key === 'pbo' || key === 'reality_check') return value < pass ? 'Pass' : value <= review ? 'Review' : 'Fail'
  return value >= pass ? 'Pass' : value >= review ? 'Review' : 'Fail'
}

function assessmentTone(result: string): 'ok' | 'warn' | 'bad' | '' {
  if (result === 'Pass') return 'ok'
  if (result === 'Review') return 'warn'
  if (result === 'Fail') return 'bad'
  return ''
}

function Evidence({ metric, name, method, profile, format = percent, expectedTotal }: {
  metric?: Metric, name: string, method: string, profile: Profile,
  format?: (n: number) => string, expectedTotal?: number,
}) {
  const value = metric?.value
  const [pass, review] = profile.thresholds[method]
  const total = expectedTotal ?? metric?.total
  const usable = metric?.usable
  const partial = isFiniteNum(usable) && isFiniteNum(total) && usable < total
  const verdict = isFiniteNum(value) ? assessment(method, value, profile) : 'Unavailable'
  return <tr>
    <th scope="row">{name}</th>
    <td className="num">{isFiniteNum(value) ? format(value) : 'Unavailable'}</td>
    <td className="num muted">{format(pass)} / {format(review)}</td>
    <td>
      <span className={`badge ${assessmentTone(verdict)}`}>{verdict}</span>
      {partial && <> <span className="badge warn">Partial evidence</span></>}
    </td>
    <td className="wrap">
      {isFiniteNum(usable) && isFiniteNum(total) && <span className="mono">{usable} / {total} usable · {total ? percent(usable / total) : '—'} </span>}
      <span className="muted">{metric?.reason}</span>
    </td>
  </tr>
}

function Bars({ title, rows, format = rupee.format, height = 240, horizontal = false }: {
  title: string, rows: [string, number | null][], format?: (n: number) => string, height?: number, horizontal?: boolean,
}) {
  if (!rows.length) return null
  const chartHeight = horizontal ? Math.max(height, rows.length * 30 + 44) : height
  const compactAxis = (v: number) => {
    if (format === rupee.format) {
      return new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', notation: 'compact', maximumFractionDigits: 1 }).format(v)
    }
    return format(v)
  }
  const option = horizontal ? {
    ...chartBase,
    grid: { left: 176, right: 22, top: 14, bottom: 34 },
    xAxis: { type: 'value' as const, splitNumber: 4, axisLine: chartAxisLine, splitLine: chartSplitLine, axisLabel: { ...chartText, formatter: (v: number) => compactAxis(Number(v)) } },
    yAxis: { type: 'category' as const, inverse: true, data: rows.map(([name]) => name), axisLine: chartAxisLine, axisLabel: { ...chartText, interval: 0 } },
    tooltip: { ...chartTooltip, trigger: 'axis' as const, axisPointer: { type: 'shadow' as const }, valueFormatter: (v: unknown) => isFiniteNum(v) ? format(v) : 'Unavailable' },
    series: [{
      type: 'bar' as const,
      barMaxWidth: 18,
      data: rows.map(([, value]) => isFiniteNum(value) ? {
        value,
        itemStyle: { color: value >= 0 ? chartPalette.accent : chartPalette.negative },
      } : null),
    }],
  } : {
    ...chartBase,
    grid: { left: 72, right: 18, top: 20, bottom: rows.length <= 4 ? 44 : 54 },
    xAxis: {
      type: 'category' as const, data: rows.map(([name]) => name), axisLine: chartAxisLine,
      axisLabel: { ...chartText, interval: rows.length <= 4 ? 0 : 'auto' as const, hideOverlap: rows.length > 4 }
    },
    yAxis: { type: 'value' as const, axisLine: chartAxisLine, splitLine: chartSplitLine, axisLabel: { ...chartText, formatter: (v: number) => format(Number(v)) } },
    tooltip: { ...chartTooltip, trigger: 'axis' as const, axisPointer: { type: 'shadow' as const }, valueFormatter: (v: unknown) => isFiniteNum(v) ? format(v) : 'Unavailable' },
    series: [{
      type: 'bar' as const,
      barMaxWidth: 28,
      data: rows.map(([, value]) => isFiniteNum(value) ? {
        value,
        itemStyle: { color: value >= 0 ? chartPalette.accent : chartPalette.negative },
      } : null),
    }],
  }
  return <section className="chart">
    <div className="chart-head"><span>{title}</span></div>
    <Chart title={title} height={chartHeight} option={option} />
    <details><summary>Exact values</summary><div className="scroll"><table><tbody>{rows.map(([name, value], i) => <tr key={i}>
      <th scope="row">{name}</th><td className={`num ${isFiniteNum(value) ? (value >= 0 ? 'pos' : 'neg') : ''}`}>{isFiniteNum(value) ? format(value) : 'Unavailable'}</td>
    </tr>)}</tbody></table></div></details>
  </section>
}

export function ParameterGrid({ rows }: { rows: NonNullable<WindowReport['parameter_grid']> }) {
  const [choice, setChoice] = useState(0)
  const keys = Object.keys(rows[0]?.parameters ?? {}).filter(key =>
    new Set(rows.map(row => row.parameters[key])).size > 1)
  const title = 'Parameter variants'
  if (keys.length !== 2) return <Bars title={title} rows={rows.map(row => [
    Object.entries(row.parameters).map(([k, v]) => k + ' ' + v).join(', ') || 'Default', row.pnl])} />
  const [x, y] = keys
  const xs = [...new Set(rows.map(row => row.parameters[x]))].sort((a, b) => a - b)
  const ys = [...new Set(rows.map(row => row.parameters[y]))].sort((a, b) => a - b)
  const finitePnls = rows.map(row => row.pnl).filter(isFiniteNum)
  const scale = Math.max(1, ...finitePnls.map(Math.abs))
  const safeIndex = Math.min(choice, rows.length - 1)
  const row = rows[safeIndex]
  return <section className="chart">
    <div className="chart-head"><span>{title}</span><span className="muted mono">{x} × {y}</span></div>
    <Chart title="Parameter grid ranked by net P&L" onSelect={setChoice} height={270} option={{
      ...chartBase,
      grid: { left: 66, right: 20, top: 20, bottom: 72 },
      tooltip: {
        ...chartTooltip,
        trigger: 'item',
        formatter: (params: unknown) => {
          const data = (params as { data?: [number, number, number] })?.data
          if (!data) return ''
          return `${x}: ${xs[data[0]]}\n${y}: ${ys[data[1]]}\nNet P&L: ${fmtNum(data[2], rupee.format)}`
        },
      },
      xAxis: { type: 'category', name: x, nameLocation: 'middle', nameGap: 26, data: xs.map(String), axisLine: chartAxisLine, axisLabel: chartText },
      yAxis: { type: 'category', name: y, data: ys.map(String), axisLine: chartAxisLine, axisLabel: chartText },
      visualMap: {
        min: -scale, max: scale, orient: 'horizontal', left: 'center', bottom: 0,
        itemWidth: 12, itemHeight: 110,
        textStyle: chartText,
        inRange: { color: ['#B94A48', '#25282E', '#10B981'] },
      },
      series: [{
        type: 'heatmap',
        data: rows.map(r => [xs.indexOf(r.parameters[x]), ys.indexOf(r.parameters[y]), r.pnl]),
        itemStyle: { borderColor: '#121316', borderWidth: 2 },
      }],
    }} />
    <label>Inspect variant<select value={safeIndex} onChange={e => setChoice(Number(e.target.value))}>
      {rows.map((r, i) => <option key={i} value={i}>{x} {r.parameters[x]} · {y} {r.parameters[y]}</option>)}
    </select></label>
    <p className="mono" role="status">{x} {row.parameters[x]} · {y} {row.parameters[y]} · <span className={row.pnl >= 0 ? 'pos' : 'neg'}>{fmtNum(row.pnl, rupee.format)}</span></p>
    <details><summary>Exact values</summary><div className="scroll"><table><thead><tr><th>{x}</th><th>{y}</th><th className="num">Net P&amp;L</th><th className="num">PF</th></tr></thead>
      <tbody>{rows.map((r, i) => <tr key={i}><td className="num">{r.parameters[x]}</td>
        <td className="num">{r.parameters[y]}</td><td className={`num ${r.pnl >= 0 ? 'pos' : 'neg'}`}>{fmtNum(r.pnl, rupee.format)}</td>
        <td className="num">{isFiniteNum(r.profit_factor) ? r.profit_factor.toFixed(2) : '—'}</td></tr>)}</tbody></table></div></details>
  </section>
}

function VariantScatter({ rows }: { rows: NonNullable<WindowReport['parameter_grid']> }) {
  const plotted = rows.filter(r => isFiniteNum(r.drawdown) && isFiniteNum(r.pnl))
  if (!plotted.length) return null
  return <section className="chart">
    <div className="chart-head"><span>Variants: drawdown vs. net P&amp;L</span><span className="muted mono">{plotted.length} variant{plotted.length === 1 ? '' : 's'}</span></div>
    <Chart title="Variant closed-trade drawdown versus net P&L" height={260} option={{
      ...chartBase,
      grid: { left: 74, right: 20, top: 20, bottom: 50 },
      tooltip: {
        ...chartTooltip,
        trigger: 'item',
        formatter: (params: unknown) => {
          const idx = (params as { dataIndex?: number })?.dataIndex
          const item = idx !== undefined ? plotted[idx] : undefined
          if (!item) return ''
          const label = Object.entries(item.parameters).map(([k, v]) => `${k} ${v}`).join(', ') || 'Default'
          const pf = isFiniteNum(item.profit_factor) ? `\nProfit factor: ${item.profit_factor.toFixed(2)}` : ''
          return `${label}\nNet P&L: ${rupee.format(item.pnl)}\nMax DD: ${item.drawdown!.toFixed(2)}%${pf}`
        },
      },
      xAxis: { type: 'value', name: 'Max DD (%)', nameLocation: 'middle', nameGap: 28, axisLine: chartAxisLine, splitLine: chartSplitLine, axisLabel: { ...chartText, formatter: (v: number) => `${v}%` } },
      yAxis: { type: 'value', axisLine: chartAxisLine, splitLine: chartSplitLine, axisLabel: { ...chartText, formatter: (v: number) => new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', notation: 'compact', maximumFractionDigits: 1 }).format(Number(v)) } },
      series: [{
        type: 'scatter',
        symbolSize: 11,
        data: plotted.map(r => ({
          value: [r.drawdown!, r.pnl],
          itemStyle: { color: r.pnl >= 0 ? chartPalette.positive : chartPalette.negative, borderColor: chartPalette.text, borderWidth: 0.75 },
        })),
      }],
    }} />
  </section>
}

const tabs = ['Overview', 'Robustness', 'Stress Tests', 'Walk-Forward', 'Statistical Evidence'] as const

export function ValidationLab({ jobs, initial }: { jobs: Job[], initial?: string }) {
  const sources = jobs.filter(j => ['backtest', 'experiment'].includes(j.operation) && j.status === 'complete')
  const [source, setSource] = useState('')
  const [compare, setCompare] = useState('')
  const [tab, setTab] = useState<typeof tabs[number]>('Overview')
  const [period, setPeriod] = useState('')
  const [loadedReport, setLoadedReport] = useState<{ id: string, data: Report }>()
  const [loadingReport, setLoadingReport] = useState(false)
  const [loadedOther, setLoadedOther] = useState<{ id: string, data: Report }>()
  const [loadingOther, setLoadingOther] = useState(false)
  const [remoteHoldout, setRemoteHoldout] = useState<{ source: string, status: string, job: Job | null }>()
  const [pending, setPending] = useState<{ source: string, id: string }>()
  const [error, setError] = useState('')
  const [holdoutConfirm, setHoldoutConfirm] = useState('')
  const activeSourceRef = useRef('')

  const selected = sources.find(j => j.id === (source || initial)) ?? sources[0]
  activeSourceRef.current = selected?.id ?? ''
  const reportId = jobs.find(j => j.operation === 'validation' && j.status === 'complete' && j.result?.source === selected?.id)?.id
  const otherId = jobs.find(j => j.operation === 'validation' && j.status === 'complete' && j.result?.source === compare)?.id
  const listedHoldout = jobs.find(j => j.operation === 'holdout' && j.status === 'complete' && j.result?.source === selected?.id)
  const holdoutJob = listedHoldout ?? (remoteHoldout && selected && remoteHoldout.source === selected.id && remoteHoldout.status === 'complete' ? remoteHoldout.job : null)
  const requested = pending?.source === selected?.id ? pending : undefined
  const matching = jobs.find(j => ['queued', 'running'].includes(j.status) && selected && (
    (j.operation === 'validation' && j.request?.run === selected.id) ||
    (j.operation === 'holdout' && j.request?.source === selected.id)))
  const running = matching ?? jobs.find(j => j.id === requested?.id)
  const busy = running ? ['queued', 'running'].includes(running.status) : !!requested

  useEffect(() => {
    if (!reportId) { setLoadedReport(undefined); setLoadingReport(false); return }
    const controller = new AbortController()
    setLoadingReport(true)
    api<Report>('/validation/' + encodeURIComponent(reportId) + '/report', undefined, controller.signal)
      .then(data => { if (!controller.signal.aborted) { setLoadedReport({ id: reportId, data }); setLoadingReport(false) } })
      .catch(e => { if (!controller.signal.aborted) { setError(e.message); setLoadingReport(false) } })
    return () => controller.abort()
  }, [reportId])

  useEffect(() => {
    if (!otherId) { setLoadedOther(undefined); setLoadingOther(false); return }
    const controller = new AbortController()
    setLoadingOther(true)
    api<Report>('/validation/' + encodeURIComponent(otherId) + '/report', undefined, controller.signal)
      .then(data => { if (!controller.signal.aborted) { setLoadedOther({ id: otherId, data }); setLoadingOther(false) } })
      .catch(e => { if (!controller.signal.aborted) { setError(e.message); setLoadingOther(false) } })
    return () => controller.abort()
  }, [otherId])

  useEffect(() => {
    if (!selected || selected.operation !== 'experiment' || listedHoldout) return
    const controller = new AbortController()
    api<{ status: string, job: Job | null }>('/validation/' + encodeURIComponent(selected.id) + '/holdout', undefined, controller.signal)
      .then(res => { if (!controller.signal.aborted) setRemoteHoldout({ source: selected.id, ...res }) })
      .catch(() => { })
    return () => controller.abort()
  }, [selected?.id, selected?.operation, listedHoldout])

  async function launch(action: 'report' | 'holdout') {
    if (!selected || busy) return
    const targetSource = selected.id
    setError('')
    setPending({ source: targetSource, id: '' })
    try {
      const created = await api<Job>('/validation/' + encodeURIComponent(targetSource) + '/' + action, {})
      if (activeSourceRef.current !== targetSource) return
      if (['queued', 'running'].includes(created.status)) {
        setPending({ source: targetSource, id: created.id })
      } else {
        setPending(undefined)
        if (action === 'holdout' && created.status === 'complete') {
          setRemoteHoldout({ source: targetSource, status: 'complete', job: created })
        }
      }
    } catch (e) {
      if (activeSourceRef.current === targetSource) {
        setPending(undefined)
        setError((e as Error).message)
      }
    }
  }

  async function downloadReport() {
    if (!reportId || !active) return
    setError('')
    try {
      const response = await fetch('/api/v1/validation/' + encodeURIComponent(reportId) + '/report')
      if (!response.ok) {
        const text = await response.text()
        let detail = ''
        try { detail = String((JSON.parse(text) as { detail?: unknown }).detail ?? '') } catch { }
        throw new Error(detail || `Download failed (HTTP ${response.status})`)
      }
      const blob = await response.blob()
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = `prism-validation-${reportId}.json`
      document.body.appendChild(link)
      link.click()
      link.remove()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    } catch (e) {
      setError((e as Error).message)
    }
  }

  const active = reportId && loadedReport?.id === reportId ? loadedReport.data : undefined
  const win = active?.windows.find(w => w.label === period) ?? active?.windows[0]
  const name = (j: Job) => strategyName(j.request?.strategy ??
    (typeof j.request?.run === 'object' ? j.request.run.strategy ?? '' : ''))
  const baseline = otherId && loadedOther?.id === otherId ? loadedOther.data : undefined
  const peer = win?.basis && baseline?.dataset === active?.dataset ?
    baseline?.windows.find(w => w.start === win.start && w.end === win.end && w.basis === win.basis) : undefined
  const pboSplitDenominator = win?.pbo?.weighted?.total ?? win?.pbo?.sharpe?.total
  const completeFolds = active?.folds.filter(f => f.status === 'complete') ?? []
  const profitableFolds = completeFolds.filter(f => isFiniteNum(f.test?.net_pnl) && f.test!.net_pnl > 0).length
  const forwardRatio = completeFolds.length ? profitableFolds / completeFolds.length : null
  const sessionCount = win?.sessions ?? 0
  const bestLabel = sessionCount < 5 && sessionCount > 0 ? `Best ${sessionCount} session${sessionCount === 1 ? '' : 's'}` : 'Five best sessions'
  const zeroBench = win?.benchmarks?.zero
  const showInitialHint = !!selected && !active && !loadingReport && !reportId

  return <section className="panel validation">
    <div className="panel-head">
      <h2>Validation Lab</h2>
      {active && <div className="actions" style={{ margin: 0 }}>
        <button type="button" onClick={() => void downloadReport()}>Download validation report (JSON)</button>
      </div>}
    </div>
    <div className="fields">
      <label htmlFor="val-source">Strategy report
        <select id="val-source" value={selected?.id ?? ''} onChange={e => { setSource(e.target.value); setPeriod(''); setCompare(''); setHoldoutConfirm(''); setError('') }}>
          {!sources.length && <option value="">No completed runs</option>}
          {sources.map(j => <option key={j.id} value={j.id}>{name(j)} · {j.operation} · {j.id.slice(0, 8)}</option>)}
        </select>
      </label>
      {active && <label htmlFor="val-window">Evaluation window
        <select id="val-window" value={win?.label ?? ''} onChange={e => setPeriod(e.target.value)}>
          {active.windows.map(w => <option key={w.label}>{w.label}</option>)}
        </select>
      </label>}
    </div>
    {selected && <div className="actions">
      <button type="button" className={active ? undefined : 'primary'} disabled={busy}
        onClick={() => void launch('report')}>{active ? 'Regenerate validation report' : 'Run validation'}</button>
      {running && ['queued', 'running'].includes(running.status) && <button type="button"
        onClick={() => void api('/jobs/' + encodeURIComponent(running.id) + '/cancel', {}).catch(e => setError(e.message))}>Cancel after current replay</button>}
    </div>}
    {running && <p className="muted mono" role="status">{running.progress ?? running.status} {running.error}</p>}
    {error && <p role="alert" className="callout error">{error}</p>}
    {loadingReport && !active && <p className="muted" role="status">Loading validation report…</p>}
    {showInitialHint && <p className="muted">Select a backtest or experiment and run validation to review the available evidence.</p>}
    {active && <>
      <div className="panel-head" style={{ marginTop: 12 }}>
        <div>
          <h3>{strategyName(active.strategy)}</h3>
          <p className="muted mono" style={{ margin: '2px 0 0', fontSize: 12 }}>
            Within family · Profile v{active.profile.version} · Snapshot {active.dataset.slice(0, 12)}
            {win && ` · ${win.start} – ${win.end} · ${win.sessions ?? 0} verified sessions · ${win.usable_trials}/${win.trial_count} comparable trials`}
          </p>
        </div>
        {win?.preliminary && <span className="badge warn">Preliminary (&lt;252 sessions)</span>}
      </div>
      {win && win.usable_trials < win.trial_count && <p className="callout warn">Partial evidence. Some trials could not be included.</p>}
      <div className="validation-tabs" role="tablist" aria-label="Validation report sections">
        {tabs.map(t => <button key={t} type="button" role="tab" aria-selected={t === tab} onClick={() => setTab(t)}>{t}</button>)}
      </div>
      {win?.reason && <p className="callout warn">{win.reason}</p>}
      {tab === 'Overview' && <>
        <dl className="research-kpis">
          <div><dt>Net P&amp;L</dt><dd className={win?.performance ? (win.performance.net_pnl >= 0 ? 'pos' : 'neg') : ''}>{win?.performance ? fmtNum(win.performance.net_pnl, rupee.format) : 'Unavailable'}</dd></div>
          <div><dt>Closed-trade drawdown</dt><dd className={win?.performance && win.performance.drawdown > 0 ? 'neg' : ''}>{win?.performance ? fmtNum(win.performance.drawdown / 100, percent) : 'Unavailable'}</dd></div>
          <div><dt>Sortino (ann.)</dt><dd className={isFiniteNum(win?.risk_profile?.sortino) ? (win!.risk_profile!.sortino! >= 0 ? 'pos' : 'neg') : ''}>{isFiniteNum(win?.risk_profile?.sortino) ? win!.risk_profile!.sortino!.toFixed(2) : 'Unavailable'}</dd></div>
          <div><dt>Daily VaR (95%)</dt><dd className={isFiniteNum(win?.risk_profile?.var_95) && win!.risk_profile!.var_95! < 0 ? 'neg' : ''}>{isFiniteNum(win?.risk_profile?.var_95) ? percent(win!.risk_profile!.var_95!) : 'Unavailable'}</dd></div>
          <div><dt>Trades</dt><dd>{win?.performance?.trades ?? 'Unavailable'}</dd></div>
          <div><dt>Comparable trials</dt><dd>{win ? `${win.usable_trials}/${win.trial_count}` : 'Unavailable'}</dd></div>
        </dl>
        {win?.risk_profile && (
          <p className="muted mono" style={{ fontSize: 12, marginTop: -8, marginBottom: 12 }}>
            Mean daily {isFiniteNum(win.risk_profile.mean_return) ? percent(win.risk_profile.mean_return) : 'n/a'}
            {' · '}CVaR (95%) {isFiniteNum(win.risk_profile.cvar_95) ? percent(win.risk_profile.cvar_95) : 'n/a'}
            {win.risk_profile.sortino_reason ? ` · Sortino: ${win.risk_profile.sortino_reason}` : ''}
          </p>
        )}
        {active.windows.length > 1 && <div className="scroll" style={{ marginBottom: 14 }}><table>
          <caption>Four-year and rolling evidence</caption>
          <thead><tr><th>Window</th><th className="num">Weighted PBO</th><th className="num">Sharpe PBO</th><th className="num">Reality Check</th><th className="num">Deflated Sharpe</th></tr></thead>
          <tbody>{active.windows.map(w => <tr key={w.label}><th scope="row"><button type="button"
            className="table-sort" onClick={() => setPeriod(w.label)}>{w.label} · {w.start}–{w.end}</button></th>
            {[w.pbo?.weighted, w.pbo?.sharpe, w.benchmarks?.zero, w.dsr].map((metric, i) => <td key={i} className="num">
              {isFiniteNum(metric?.value) ? (i === 2 ? metric!.value.toFixed(4) : percent(metric!.value)) : 'Unavailable'}
              {isFiniteNum(metric?.usable) && isFiniteNum(metric?.total) && metric!.usable < metric!.total &&
                <small className="muted"> · {metric!.usable}/{metric!.total}</small>}
            </td>)}</tr>)}</tbody>
        </table></div>}
        <div className="grid">
          <Bars title="Monthly net returns" rows={win?.monthly_returns ?? []} format={percent} />
          <Bars title="Daily return distribution" rows={(win?.risk_profile?.histogram ?? []).map(([mid, count]) => [percent(mid), count])} format={String} />
        </div>
        <section className="chart" style={{ marginTop: 12 }}>
          <div className="chart-head"><span>Compare strategy family</span></div>
          <label htmlFor="val-compare">Validated peer report
            <select id="val-compare" value={compare} onChange={e => setCompare(e.target.value)}>
              <option value="">Select a validated report</option>
              {sources.filter(j => j.id !== selected?.id && jobs.some(v => v.operation === 'validation' && v.status === 'complete' && v.result?.source === j.id))
                .map(j => <option key={j.id} value={j.id}>{name(j)} · {j.id.slice(0, 8)}</option>)}
            </select>
          </label>
          {compare && (loadingOther ? <p className="muted" role="status">Loading peer report…</p>
            : peer && peer.performance && win?.performance ? <div className="scroll" style={{ marginTop: 10 }}><table>
              <thead><tr><th>Metric</th><th className="num">{strategyName(active.strategy)}</th><th className="num">{strategyName(baseline!.strategy)}</th></tr></thead>
              <tbody>
                <tr><th scope="row">Net P&amp;L</th><td className={`num ${win.performance.net_pnl >= 0 ? 'pos' : 'neg'}`}>{rupee.format(win.performance.net_pnl)}</td><td className={`num ${peer.performance.net_pnl >= 0 ? 'pos' : 'neg'}`}>{rupee.format(peer.performance.net_pnl)}</td></tr>
                <tr><th scope="row">Closed-trade drawdown</th><td className="num neg">{percent(win.performance.drawdown / 100)}</td><td className="num neg">{percent(peer.performance.drawdown / 100)}</td></tr>
                <tr><th scope="row">Trades</th><td className="num">{win.performance.trades}</td><td className="num">{peer.performance.trades}</td></tr>
                <tr><th scope="row">Comparable trials</th><td className="num">{win.usable_trials}/{win.trial_count}</td><td className="num">{peer.usable_trials}/{peer.trial_count}</td></tr>
              </tbody></table></div>
              : <p className="muted" style={{ marginTop: 10 }}>A comparison requires matching snapshot, dates, engine, capital, and execution settings.</p>)}
        </section>
      </>}
      {tab === 'Robustness' && <>
        <div className="kpi-strip" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))' }}>
          <dl className="kpi-card inset" style={{ margin: 0 }}>
            <dt>Parameter stability</dt>
            <dd>{isFiniteNum(win?.stability) ? percent(win!.stability) : 'Unavailable'}</dd>
            <span className="kpi-sub">{isFiniteNum(win?.stability) ? assessment('stability', win!.stability, active.profile) : 'Need nearby grid variants'}</span>
          </dl>
          <dl className="kpi-card inset" style={{ margin: 0 }}>
            <dt>Plateau vs. spike</dt>
            <dd>
              {win?.sensitivity ? <span className={`badge ${win.sensitivity.classification === 'Plateau' ? 'ok' : win.sensitivity.classification === 'Insufficient' ? '' : 'bad'}`}>
                {win.sensitivity.classification}
              </span> : 'Unavailable'}
            </dd>
            <span className="kpi-sub">
              {win?.sensitivity?.neighbor_count
                ? `PF ${isFiniteNum(win.sensitivity.selected_pf) ? win.sensitivity.selected_pf.toFixed(2) : 'n/a'} → avg ${isFiniteNum(win.sensitivity.mean_neighbor_pf) ? win.sensitivity.mean_neighbor_pf.toFixed(2) : 'n/a'}${isFiniteNum(win.sensitivity.pf_retention) ? ` (${percent(win.sensitivity.pf_retention)} retained)` : ''}`
                : win?.sensitivity?.reason ?? 'Regenerate report to evaluate'}
            </span>
          </dl>
          <dl className="kpi-card inset" style={{ margin: 0 }}>
            <dt>{bestLabel} contribution</dt>
            <dd>{isFiniteNum(win?.concentration) ? percent(win!.concentration) : 'Unavailable'}</dd>
            <span className="kpi-sub">Share of starting capital</span>
          </dl>
        </div>
        <div className="grid">
          <Bars title="Market regimes by NIFTY daily return"
            rows={Object.entries(win?.regimes ?? {}).map(([k, v]) => [`${k} (${v.sessions}d)`, v.return])} format={percent} />
          <ParameterGrid key={`${active.source}:${win?.label}`} rows={win?.parameter_grid ?? []} />
        </div>
        <div style={{ marginTop: 12 }}>
          <VariantScatter rows={win?.parameter_grid ?? []} />
        </div>
      </>}
      {tab === 'Stress Tests' && <>
        {!!win?.stress_baseline_delta && <p className="callout warn">
          The fresh two-tick replay differs from the stored run by {rupee.format(win.stress_baseline_delta)}.
          Compare stress scenarios against the fresh replay.
        </p>}
        <div className="grid">
          <Bars title="Execution scenarios" rows={(win?.stress ?? []).map(r => [r.scenario, r.pnl])} horizontal />
          <section className="chart">
            <div className="chart-head"><span>Monte Carlo return bands</span>
              <span className="mono muted">{isFiniteNum(win?.monte_carlo?.drawdown_95) ? `P95 DD ${percent(win!.monte_carlo!.drawdown_95)}` : 'Unavailable'}</span></div>
            {win?.monte_carlo?.bands?.length ? <>
              <Chart title="Simulated return percentile paths" height={240} option={{
                ...chartBase,
                legend: { textStyle: chartText, top: 0 },
                grid: { left: 66, right: 18, top: 34, bottom: 40 },
                xAxis: { type: 'value', name: 'Session', axisLine: chartAxisLine, axisLabel: chartText },
                yAxis: { type: 'value', axisLine: chartAxisLine, splitLine: chartSplitLine, axisLabel: { ...chartText, formatter: (v: number) => percent(Number(v)) } },
                tooltip: { ...chartTooltip, trigger: 'axis', valueFormatter: (v) => isFiniteNum(v) ? percent(v) : 'Unavailable' },
                series: [5, 50, 95].map((p, i) => {
                  const color = i === 1 ? chartPalette.accent : i === 0 ? chartPalette.negative : chartPalette.positive
                  return {
                    name: p + 'th pct', type: 'line', showSymbol: false,
                    itemStyle: { color },
                    lineStyle: { color, width: i === 1 ? 2 : 1.25 },
                    data: win.monte_carlo!.bands.map(row => [row[0], row[i + 1]]),
                  }
                }),
              }} />
              <details><summary>Simulation percentiles</summary><div className="scroll"><table><thead><tr><th className="num">Session</th><th className="num">5th</th><th className="num">50th</th><th className="num">95th</th></tr></thead>
                <tbody>{win.monte_carlo.bands.map(([session, ...values]) => <tr key={session}><th className="num">{session}</th>
                  {values.map((v, i) => <td key={i} className="num">{percent(v)}</td>)}</tr>)}</tbody></table></div></details>
            </> : <p className="muted">{win?.monte_carlo?.reason ?? 'Monte Carlo bands are unavailable for this run.'}</p>}
          </section>
        </div>
        {(win?.stress ?? []).filter(row => row.reason).map(row =>
          <p key={row.scenario} className="callout warn">{row.scenario} · {row.reason}</p>)}
        {win?.trade_shuffle && <section className="chart" style={{ marginTop: 12 }}>
          <div className="chart-head">
            <span>Trade-order shuffle Monte Carlo</span>
            <span className="mono muted">
              {win.trade_shuffle.repetitions
                ? `${win.trade_shuffle.repetitions.toLocaleString('en-IN')} shuffles · ${win.trade_shuffle.trades} trades`
                : 'Unavailable'}
            </span>
          </div>
          {win.trade_shuffle.reason ? <p className="muted">{win.trade_shuffle.reason}</p> : <>
            <dl className="research-kpis" style={{ marginTop: 8 }}>
              <div><dt>Backtest DD</dt><dd className={isFiniteNum(win.trade_shuffle.backtest_drawdown) && win.trade_shuffle.backtest_drawdown > 0 ? 'neg' : ''}>{fmtNum(win.trade_shuffle.backtest_drawdown, percent)}</dd></div>
              <div><dt>Median DD (P50)</dt><dd className={isFiniteNum(win.trade_shuffle.drawdown_50) && win.trade_shuffle.drawdown_50 > 0 ? 'neg' : ''}>{fmtNum(win.trade_shuffle.drawdown_50, percent)}</dd></div>
              <div><dt>Worst 5% DD (P95)</dt><dd className={isFiniteNum(win.trade_shuffle.drawdown_95) && win.trade_shuffle.drawdown_95 > 0 ? 'neg' : ''}>
                {fmtNum(win.trade_shuffle.drawdown_95, percent)}
                {isFiniteNum(win.trade_shuffle.worst_5_multiple) && <small className="muted mono" style={{ display: 'block', fontSize: 11 }}>{win.trade_shuffle.worst_5_multiple.toFixed(2)}× backtest</small>}
              </dd></div>
              <div><dt>Worst case DD</dt><dd className={isFiniteNum(win.trade_shuffle.drawdown_worst) && win.trade_shuffle.drawdown_worst > 0 ? 'neg' : ''}>
                {fmtNum(win.trade_shuffle.drawdown_worst, percent)}
                {isFiniteNum(win.trade_shuffle.worst_case_multiple) && <small className="muted mono" style={{ display: 'block', fontSize: 11 }}>{win.trade_shuffle.worst_case_multiple.toFixed(2)}× backtest</small>}
              </dd></div>
              <div><dt>Final return (fixed)</dt><dd className={isFiniteNum(win.trade_shuffle.final_return) ? (win.trade_shuffle.final_return >= 0 ? 'pos' : 'neg') : ''}>{fmtNum(win.trade_shuffle.final_return, percent)}</dd></div>
            </dl>
            <Bars title="Shuffled max-drawdown distribution"
              rows={(win.trade_shuffle.histogram ?? []).map(([mid, count]) => [percent(mid), count])}
              format={String} height={220} />
          </>}
        </section>}
      </>}
      {tab === 'Walk-Forward' && <>
        <Bars title="Forward quarter net P&L" rows={active.folds.map(f => [f.test_start, f.test?.net_pnl ?? null])} />
        {active.folds.length > 0 && <p className="mono">
          Profitable quarters · {profitableFolds} / {completeFolds.length} completed ({active.folds.length} scheduled)
          {forwardRatio !== null && active.profile.thresholds.forward && <> · <span className={`badge ${assessmentTone(assessment('forward', forwardRatio, active.profile))}`}>{assessment('forward', forwardRatio, active.profile)}</span></>}
        </p>}
        <p>Final holdout · <span className={`badge ${holdoutJob || active.holdout && active.holdout !== 'sealed' ? 'ok' : active.holdout === 'sealed' ? 'warn' : ''}`}>
          {holdoutJob ? 'Evaluated' : active.holdout === 'sealed' ? 'Sealed' : active.holdout ? 'Evaluated' : 'Unavailable'}
        </span></p>
        {holdoutJob && <pre>{JSON.stringify(holdoutJob.result?.holdout, null, 2)}</pre>}
        {active.holdout === 'sealed' && !holdoutJob && (
          holdoutConfirm === selected?.id ? <div className="actions"><p style={{ margin: 0 }}>Opening this report uses the final year of data.</p>
            <button type="button" className="primary" disabled={busy} onClick={() => { setHoldoutConfirm(''); void launch('holdout') }}>Evaluate final year</button>
            <button type="button" onClick={() => setHoldoutConfirm('')}>Cancel</button></div> :
            <button type="button" disabled={busy} onClick={() => setHoldoutConfirm(selected?.id ?? '')}>Open holdout</button>)}
      </>}
      {tab === 'Statistical Evidence' && <>
        <div className="scroll"><table>
          <thead><tr><th>Check</th><th className="num">Result</th><th className="num">Pass / review</th><th>Advisory assessment</th><th>Evidence</th></tr></thead>
          <tbody>
            <Evidence metric={win?.pbo?.weighted ?? { value: null, reason: win?.pbo?.reason }} name="Weighted PBO" method="pbo" profile={active.profile} />
            <Evidence metric={win?.pbo?.sharpe ?? { value: null, reason: win?.pbo?.reason }} name="Sharpe PBO" method="pbo" profile={active.profile} />
            {Object.entries(win?.pbo?.shared ?? {}).map(([method, metric]) =>
              <Evidence key={method} metric={metric} expectedTotal={pboSplitDenominator} name={method + ' PBO · shared splits'} method="pbo" profile={active.profile} />)}
            <Evidence metric={win?.dsr} name="Deflated Sharpe" method="dsr" profile={active.profile} />
            {Object.entries({ zero: 'zero (primary)', risk_free: 'risk-free', nifty: 'NIFTY' }).map(([key, label]) => <Evidence key={key}
              metric={win?.benchmarks?.[key] ?? { value: null, reason: win?.reason }} method="reality_check" name={'Reality Check · ' + label}
              format={n => n.toFixed(4)} profile={active.profile} />)}
          </tbody>
        </table></div>
        {!!Object.keys(win?.archived_attempts ?? {}).length && <p className="muted mono">Other recorded attempts · {Object.entries(win?.archived_attempts ?? {}).map(([status, count]) => count + ' ' + status).join(' · ')}</p>}
        {isFiniteNum(win?.dsr?.observed) && isFiniteNum(win?.dsr?.benchmark) &&
          <p className="muted mono">Annualized daily Sharpe · Observed {win!.dsr!.observed.toFixed(2)} · Trial benchmark {win!.dsr!.benchmark.toFixed(2)}</p>}
        <div className="grid">
          {win?.pbo?.weighted?.usable ? <Bars title="Weighted PBO held-out percentile ranks"
            rows={(win.pbo.weighted.histogram ?? []).map(([x, y]) => [percent(x), y])} format={String} /> : null}
          {win?.pbo?.sharpe?.usable ? <Bars title="Sharpe PBO held-out percentile ranks"
            rows={(win.pbo.sharpe.histogram ?? []).map(([x, y]) => [percent(x), y])} format={String} /> : null}
        </div>
        {isFiniteNum(zeroBench?.observed) && <p className="muted mono">Observed best mean daily return · {percent(zeroBench!.observed)}</p>}
        <Bars title="Reality Check bootstrap · zero benchmark"
          rows={(zeroBench?.histogram ?? []).map(([x, y]) => [new Intl.NumberFormat('en-IN', { style: 'percent', maximumFractionDigits: 3 }).format(x), y])}
          format={String} />
      </>}
    </>}
  </section>
}

export function ValidationSettings() {
  const [profile, setProfile] = useState<Profile>()
  const [draftThresholds, setDraftThresholds] = useState<Record<string, [string, string]>>({})
  const [draftSim, setDraftSim] = useState<Record<string, string>>({})
  const [message, setMessage] = useState('')
  const [isError, setIsError] = useState(false)
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    api<Profile>('/validation/profile', undefined, controller.signal).then(data => {
      if (controller.signal.aborted) return
      setProfile(data)
      setDraftThresholds(Object.fromEntries(Object.entries(data.thresholds).map(([k, pair]) => [k, [String(pair[0]), String(pair[1])]])))
      setDraftSim(Object.fromEntries(Object.entries(data.simulation).map(([k, v]) => [k, String(v)])))
    }).catch(e => {
      if (!controller.signal.aborted) { setMessage(e.message); setIsError(true) }
    })
    return () => controller.abort()
  }, [])

  async function save(event: React.FormEvent) {
    event.preventDefault()
    if (!profile || saving) return
    setMessage(''); setIsError(false)
    const parsedThresholds: Record<string, [number, number]> = {}
    for (const key of Object.keys(profile.thresholds)) {
      const [a, b] = draftThresholds[key] ?? ['', '']
      const na = Number(a), nb = Number(b)
      if (!a.trim() || !b.trim() || !Number.isFinite(na) || !Number.isFinite(nb)) {
        setIsError(true); setMessage(`Enter finite numbers for ${labels[key]}.`); return
      }
      parsedThresholds[key] = [na, nb]
    }
    const parsedSim: Record<string, number> = {}
    for (const key of Object.keys(profile.simulation)) {
      const raw = draftSim[key] ?? ''
      const num = Number(raw)
      if (!raw.trim() || !Number.isFinite(num) || !Number.isInteger(num)) {
        setIsError(true); setMessage(`Enter a valid integer for ${key}.`); return
      }
      parsedSim[key] = num
    }
    setSaving(true)
    try {
      const updated = await api<Profile>('/validation/profile', { thresholds: parsedThresholds, simulation: parsedSim })
      setProfile(updated)
      setDraftThresholds(Object.fromEntries(Object.entries(updated.thresholds).map(([k, pair]) => [k, [String(pair[0]), String(pair[1])]])))
      setDraftSim(Object.fromEntries(Object.entries(updated.simulation).map(([k, v]) => [k, String(v)])))
      setMessage('Advisory thresholds saved.')
    } catch (e) {
      setIsError(true); setMessage((e as Error).message)
    } finally {
      setSaving(false)
    }
  }

  return <section className="panel"><h2>Global validation profile</h2>
    {profile && <form onSubmit={save}>
      <p className="muted">Version {profile.version}. Saved reports retain their original thresholds. Enter ratios from 0 to 1 except drawdown, which uses percentage points.</p>
      <div className="scroll"><table><thead><tr><th>Check</th><th>Pass</th><th>Review</th></tr></thead><tbody>
        {Object.entries(profile.thresholds).map(([key]) => <tr key={key}><th scope="row">{labels[key]}</th>
          {[0, 1].map(i => <td key={i}><input id={`threshold-${key}-${i ? 'review' : 'pass'}`} name={`threshold_${key}_${i ? 'review' : 'pass'}`} aria-label={labels[key] + ' ' + (i ? 'review' : 'pass')} type="number" required step="any"
            min={0} max={key === 'drawdown' ? 100 : 1} value={draftThresholds[key]?.[i] ?? ''} onChange={e => {
              setMessage(''); setIsError(false)
              const prev = draftThresholds[key] ?? ['', '']
              const next: [string, string] = [prev[0], prev[1]]
              next[i] = e.target.value
              setDraftThresholds({ ...draftThresholds, [key]: next })
            }} /></td>)}</tr>)}
      </tbody></table></div>
      <h3>Simulation settings</h3>
      <div className="fields">{([
        ['blocks', 'Maximum PBO blocks', 4, 16, 2], ['bootstrap', 'Reality Check repetitions', 100, 20000, 1],
        ['monte_carlo', 'Monte Carlo paths', 100, 20000, 1], ['seed', 'Random seed', 0, 4294967295, 1],
      ] as const).map(([key, label, min, max, step]) => <label key={key} htmlFor={`sim-${key}`}>{label}
        <input id={`sim-${key}`} name={`sim_${key}`} type="number" min={min} max={max} step={step} required value={draftSim[key] ?? ''}
          onChange={e => {
            setMessage(''); setIsError(false)
            setDraftSim({ ...draftSim, [key]: e.target.value })
          }} />
      </label>)}</div>
      <div className="actions"><button className="primary" type="submit" disabled={saving}>{saving ? 'Saving…' : 'Save settings'}</button></div>
    </form>}
    {message && <p role={isError ? 'alert' : 'status'} className={isError ? 'callout error' : 'muted'}>{message}</p>}
  </section>
}
