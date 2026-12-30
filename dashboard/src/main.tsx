import { Chart, chartAxisLine, chartBase, chartPalette, chartSplitLine, chartText, chartTooltip } from './chart'
import { DailyCalendarHeatmap, RichKpiStrip, RunDiagnosticsStrip, SideBreakdownTable, TimeOfDayScatter, formatHoldSeconds } from './analytics'
import type { DiagnosticItem, RunAnalytics } from './analytics'
import { ParameterGrid, ValidationLab, ValidationSettings } from './validation'
import { useEffect, useRef, useState } from 'react'
import type { FormEvent, ReactElement } from 'react'
import { createRoot } from 'react-dom/client'
import { parameterHelp, strategyName, strategySignal } from './trader'
import './style.css'

type Dataset = { id: string, months: string[], terms_id?: string, repaired?: boolean, imported?: Record<string, { month: string, rows: number }[]> }
type Preview = { planned_requests: number, pending_requests: number, windows: number, cache_checked: boolean }
type Point = { ts: number, net_pnl: number }
type RawGapExample = { day: string, expiry_flag?: string, rel_strike?: number, opt_type?: string, series?: (string | number)[], observed_minutes: number, missing_minutes: number, missing_sample?: string[] }
type RawGaps = { series_checked: number, series_with_minute_gaps: number, total_missing_minutes?: number, examples?: RawGapExample[] }
type Readiness = {
  imported: { matching_months: string[] }
  preparation: string
  candidate_windows: { status: string, ready: number | null, total: number | null }
  missing_slots?: number | null
  raw_option_gaps?: RawGaps | null
  replay: string
}
type RunSettings = { capital: number, slippage_ticks: number }
type Strategy = { id: string, kind: string, parameters: Record<string, number> }
type StrikeSelector = { kind: string, target: number, band: number, rate?: number }
type Cutoffs = { entry_until: string, exit_at: string, square_off_cutoff: string }
type SpecialSession = Cutoffs & { id: number, date: string }
const cutoffFields = { entry_until: 'Entry cutoff', exit_at: 'Exit time', square_off_cutoff: 'Square-off cutoff' } as const
const parameterLabel = (key: string) => ({ rr: 'Risk–reward ratio', fast: 'Fast EMA period', slow: 'Slow EMA period', stop_pct: 'Spot stop fraction' } as Record<string, string>)[key] ?? key.replaceAll('_', ' ').replace(/^./, letter => letter.toUpperCase())
const selectorLabels: Record<string, string> = { premium: 'Target premium', calculated_delta: 'Calculated delta', recorded_delta: 'Recorded delta' }
type JobRequest = { strategy?: string, dataset?: string, start?: string, end?: string, parameters?: Record<string, number>, selector?: StrikeSelector | null, special_sessions?: Record<string, Cutoffs>, run?: string | JobRequest }
type Job = { id: string, operation: string, status: string, progress?: string, error?: string, request?: JobRequest, result?: Record<string, unknown> }
type Trade = Record<string, string | number>
type Bar = { ts: number, open: number, high: number, low: number, close: number }
type Tape = { spot: Bar[], option: Bar[], entry_ts: number, exit_ts: number }
type RankedRow = { id: string, parameters: Record<string, number>, net_pnl: number, drawdown: number, profit_factor: number | null, consistency: number, trades: number, stressed_pnl: number | null, verified?: boolean, score?: number, reasons?: string[] }
type Selection = { ranked: RankedRow[], excluded: RankedRow[] }
type Fold = { status: string, reason?: string, test_start: string, test_end: string, opening_cash: number, closing_cash?: number, test?: RankedRow, selection?: Selection }
type ComparisonItem = { id: string, strategy: string, capital?: number, slippage_ticks?: number, parameters?: Record<string, number>, comparison: Record<string, unknown> }
type YamlStrategySummary = {
  decision_status: string
  decision_reasons: string[]
  metadata?: { capital?: number, slippage_ticks?: number }
  performance?: { net_pnl?: number, gross_pnl?: number, total_charges?: number, trade_count?: number, win_rate?: number | null, net_expectancy?: number | null, profit_factor?: number | null }
  risk?: { max_drawdown_pct?: number, max_drawdown_rupees?: number }
}

const API = '/api/v1'
const JOBS_PAGE_SIZE = 15
const rupee = new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', maximumFractionDigits: 2 })
const intFmt = new Intl.NumberFormat('en-IN')
const priceFmt = new Intl.NumberFormat('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const pctFmt = new Intl.NumberFormat('en-IN', { maximumFractionDigits: 2 })
const istTime = new Intl.DateTimeFormat('en-IN', { timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
const istDate = new Intl.DateTimeFormat('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short', year: '2-digit' })

const isFiniteNum = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value)
const fmtRupee = (value: unknown) => isFiniteNum(value) ? rupee.format(value) : 'Unavailable'
const fmtPF = (value: unknown) => isFiniteNum(value) ? value.toFixed(2) : '—'

const views = ['Backtest Studio', 'Experiments', 'Validation Lab', 'Results & Export', 'Strategy Comparison', 'Data Manager', 'Settings'] as const
type View = typeof views[number]
const viewSlugs: Record<View, string> = {
  'Backtest Studio': 'studio', 'Experiments': 'experiments', 'Validation Lab': 'validation',
  'Results & Export': 'results', 'Strategy Comparison': 'compare', 'Data Manager': 'data', 'Settings': 'settings',
}
const slugToView = (raw: string | null): View => {
  const entry = (Object.entries(viewSlugs) as [View, string][]).find(([, slug]) => slug === raw)
  return entry ? entry[0] : 'Backtest Studio'
}

const navIcons: Record<View, ReactElement> = {
  'Backtest Studio': <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M3 17l6-6 4 4 8-8" /><path d="M17 7h4v4" /></svg>,
  'Experiments': <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M9 3h6" /><path d="M10 3v6l-5 9a2 2 0 0 0 1.8 3h10.4a2 2 0 0 0 1.8-3l-5-9V3" /><path d="M8.5 14h7" /></svg>,
  'Validation Lab': <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M12 3l7 4v5c0 4.5-3 8.2-7 9-4-.8-7-4.5-7-9V7l7-4z" /><path d="M9.5 12.5l1.8 1.8 3.5-3.8" /></svg>,
  'Results & Export': <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2" /><path d="M8 10h8M8 14h5" /></svg>,
  'Strategy Comparison': <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M4 19h16" /><path d="M7 16V9" /><path d="M12 16V5" /><path d="M17 16v-4" /></svg>,
  'Data Manager': <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><ellipse cx="12" cy="6" rx="8" ry="3" /><path d="M4 6v6c0 1.7 3.6 3 8 3s8-1.3 8-3V6" /><path d="M4 12v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6" /></svg>,
  'Settings': <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3" /><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" /></svg>,
}

const weightLabels: Record<string, string> = {
  net_pnl: 'Net profit after costs',
  drawdown: 'Closed-trade drawdown',
  consistency: 'Monthly consistency',
  profit_factor: 'Profit factor',
  stressed_pnl: 'Higher slippage',
}

const plural = (n: number, one: string, many: string) => `${intFmt.format(n)} ${n === 1 ? one : many}`
const formatTs = (value: unknown) => {
  const n = Number(value)
  return Number.isFinite(n) && n > 0 ? istTime.format(new Date(n * 1000)) : ''
}
const formatDateShort = (value: unknown) => {
  const n = Number(value)
  return Number.isFinite(n) && n > 0 ? istDate.format(new Date(n * 1000)) : ''
}
const formatPrice = (value: unknown) => {
  const n = Number(value)
  return Number.isFinite(n) ? priceFmt.format(n) : 'n/a'
}
const formatDrawdownPct = (value: number | undefined) => {
  if (!isFiniteNum(value)) return 'n/a'
  if (value > 99.99 && value < 100) return `${value.toFixed(4)}%`
  return `${value.toFixed(2)}%`
}
const formatMonths = (months: string[]) => {
  if (!months.length) return 'No matching months'
  if (months.length <= 3) return months.join(', ')
  return `${months[0]} to ${months[months.length - 1]} (${months.length} mo)`
}
const datasetLabel = (d: Dataset) =>
  `${d.repaired ? "Repaired · " : ""}${formatMonths(d.months)} | ${d.id.slice(0, 10)}`

const humanStatus = (raw: string): string => ({
  VERIFIED_READY: 'Verified ready',
  INCOMPLETE_EVIDENCE: 'Incomplete evidence',
  DIAGNOSTIC_NO_EXPIRY_REGISTRY: 'Missing expiry registry',
  DIAGNOSTIC_NO_CONTRACT_TERMS: 'Missing contract terms',
  INCONCLUSIVE: 'Inconclusive',
  REJECT: 'Rejected',
  CANDIDATE: 'Candidate',
  INCOMPLETE: 'Incomplete',
  complete: 'Complete',
  incomplete: 'Incomplete',
  queued: 'Queued',
  running: 'Running',
  failed: 'Failed',
  cancelled: 'Cancelled',
  interrupted: 'Interrupted',
  skipped: 'Skipped',
}[raw] ?? raw)

const statusTone = (raw: string): 'ok' | 'warn' | 'bad' | '' => {
  const s = raw.toLowerCase()
  if (s === 'complete' || s === 'verified_ready' || s === 'candidate') return 'ok'
  if (s === 'incomplete' || s === 'incomplete_evidence' || s === 'skipped' || s === 'interrupted' || s === 'inconclusive' || s.startsWith('diagnostic_')) return 'warn'
  if (s === 'failed' || s === 'reject' || s === 'rejected') return 'bad'
  return ''
}

const humanReason = (raw: string): string => {
  if (raw === 'no_eligible_training_variant') return 'No training variant met thresholds'
  if (raw === 'non_positive_capital') return 'Capital depleted to zero or below'
  if (raw === 'holdout_and_stress_validation_required') return 'Needs holdout and stress validation'
  if (raw === 'closed_trade_equity') return 'Closed-trade equity'
  if (raw.startsWith('insufficient_trades:')) {
    const m = raw.match(/(\d+)<(\d+)/)
    return m ? `Too few trades (${m[1]} of ${m[2]} required)` : 'Too few trades'
  }
  if (raw.startsWith('daily_loss_breached:')) return 'Daily loss limit breached'
  if (raw.startsWith('max_drawdown_breached:')) return 'Drawdown limit breached'
  if (raw.startsWith('non_positive_expectancy:')) return 'Non-positive expectancy'
  return raw
}

const shortJobId = (jobId: string, allJobs: Job[]) => {
  const prefix = jobId.slice(0, 8)
  const collides = allJobs.some(other => other.id !== jobId && other.id.slice(0, 8) === prefix)
  return collides && jobId.length > 8 ? `${jobId.slice(0, 4)}…${jobId.slice(-4)}` : prefix
}

const jobSummary = (j: Job) => {
  const req = j.request
  const nested = req?.run && typeof req.run === 'object' ? req.run : undefined
  const strat = req?.strategy ?? nested?.strategy ?? (j.result?.comparison as { strategy?: string } | undefined)?.strategy
  const dates = req?.start
    ? (req.start === req.end ? req.start : `${req.start} to ${req.end}`)
    : nested?.start ? `${nested.start} to ${nested.end}` : ''
  const snap = req?.dataset ? req.dataset.slice(0, 8) : nested?.dataset ? nested.dataset.slice(0, 8) : ''
  return { action: strat ? strategyName(strat) : humanStatus(j.operation), dates: dates || '—', snap: snap || '—' }
}

function comparisonMismatch(base: Job, candidate: Job) {
  const a = base.request
  const b = candidate.request
  if (a?.dataset !== b?.dataset) return 'Different dataset snapshot'
  if (a?.start !== b?.start || a?.end !== b?.end) return 'Different date range'
  const sessions = (request?: JobRequest) => Object.entries(request?.special_sessions ?? {})
    .sort(([x], [y]) => x.localeCompare(y))
    .map(([day, cutoffs]) => [day, cutoffs.entry_until, cutoffs.exit_at, cutoffs.square_off_cutoff])
  if (JSON.stringify(sessions(a)) !== JSON.stringify(sessions(b))) return 'Different session cutoffs'
  const isYaml = (job: Job) => 'strategies' in ((job.result?.comparison as object | undefined) ?? {})
  if (base.result?.comparison && candidate.result?.comparison && isYaml(base) !== isYaml(candidate)) return 'Different strategy engine'
  return ''
}

function fullMonths(start: string, end: string) {
  if (!start || !end) return []
  const first = new Date(start + 'T00:00:00Z')
  const last = new Date(end + 'T00:00:00Z')
  if (first.getUTCDate() !== 1) return []
  const next = new Date(last)
  next.setUTCDate(next.getUTCDate() + 1)
  if (next.getUTCDate() !== 1) return []
  const months: string[] = []
  while (first <= last && months.length <= 60) {
    months.push(first.toISOString().split('T')[0].slice(0, -3))
    first.setUTCMonth(first.getUTCMonth() + 1)
  }
  return months
}

const exitLabels: Record<string, string> = {
  scheduled: 'Scheduled exit time reached.',
  target: 'The option reached its profit target.',
  premium_target: 'The option reached its profit target.',
  premium_stop: 'The option reached its premium stop.',
  trailing_stop: 'The option hit the trailing stop.',
  stop_loss: 'The option reached its stop-loss level.',
  overall_stop_loss: 'The position reached its overall loss limit.',
  overall_sl_mtm: 'The position reached its overall loss limit.',
  loss_limit: 'The strategy reached its loss limit.',
}
const tradeReason = (trade: Trade) => exitLabels[String(trade.exit_reason ?? trade.reason)] ?? humanReason(String(trade.exit_reason ?? trade.reason ?? '—'))
  .replaceAll('_', ' ').replace(/^./, letter => letter.toUpperCase())

const tradeSide = (t: Trade) => String(t.opt_type || t.side || '').trim()
const contractLabel = (t: Trade) => {
  const side = tradeSide(t)
  return `${t.strike}${side ? ' ' + side : ''} (${t.expiry})`
}

function workspaceUrl(view: View, job: string, offset = 0) {
  const query = new URLSearchParams(window.location.search)
  query.set('view', viewSlugs[view])
  if (job) query.set('job', job)
  else query.delete('job')
  if (offset) query.set('page', String(offset / 100))
  else query.delete('page')
  return `${window.location.pathname}?${query}${window.location.hash}`
}

function readOffset(query: URLSearchParams) {
  const page = Number(query.get('page') || 0)
  return Number.isSafeInteger(page) && page > 0 && page <= Math.floor(Number.MAX_SAFE_INTEGER / 100) ? page * 100 : 0
}

function runConfiguration(request?: JobRequest) {
  const parts = Object.entries(request?.parameters ?? {}).map(([key, value]) => `${parameterLabel(key)} ${value}`)
  const selector = request?.selector
  if (selector) {
    parts.push(`${selectorLabels[selector.kind] ?? selector.kind} ${selector.target}, band ±${selector.band}`)
    if (selector.kind === 'calculated_delta') parts.push(`Annual rate ${selector.rate}`)
  }
  return parts.join(' · ') || 'Strategy defaults'
}

function Candles({ bars, title, tape, signal }: { bars: Bar[], title: string, tape: Tape, signal?: number }) {
  const [index, setIndex] = useState(0)
  if (!bars.length) return <p className="muted">No verified {title.toLowerCase()} candles for this trade.</p>
  const times = [...tape.spot, ...tape.option].map(b => b.ts)
  const left = Math.min(...times), right = Math.max(...times)
  const categories = Array.from({ length: Math.floor((right - left) / 60) + 1 }, (_, i) => String(left + i * 60))
  const byTime = new Map(bars.map(b => [String(b.ts), b]))
  const selected = Math.min(index, bars.length - 1)
  const bar = bars[selected]
  const nearbySignal = !!(signal && Math.abs(tape.entry_ts - signal) <= 300)
  const marks: { name: string, xAxis: string, label: { position: 'end', distance: number, offset?: [number, number] } }[] = [
    { name: 'Entry', xAxis: String(tape.entry_ts), label: { position: 'end', distance: 4, offset: nearbySignal ? [18, 0] : [0, 0] } },
    { name: 'Exit', xAxis: String(tape.exit_ts), label: { position: 'end', distance: 4 } },
  ]
  if (signal && signal >= left && signal <= right) {
    marks.unshift({ name: 'Signal', xAxis: String(signal), label: { position: 'end', distance: nearbySignal ? 18 : 4, offset: nearbySignal ? [-18, 0] : [0, 0] } })
  }
  return <section className="chart">
    <div className="chart-head"><span>{title}</span><span className="mono muted">{formatTs(left)}–{formatTs(right)} IST</span></div>
    <Chart title={title + ' candlestick chart with entry and exit markers'} group={'trade-' + tape.entry_ts + '-' + tape.exit_ts} height={240} option={{
      ...chartBase,
      grid: { left: 64, right: 18, top: 38, bottom: 50 },
      xAxis: { type: 'category', data: categories, axisLine: chartAxisLine, axisLabel: { ...chartText, formatter: v => formatTs(Number(v)) } },
      yAxis: { type: 'value', scale: true, axisLine: chartAxisLine, splitLine: chartSplitLine, axisLabel: chartText },
      dataZoom: [{ type: 'inside', zoomOnMouseWheel: 'ctrl' }, { type: 'slider', height: 14, bottom: 8, borderColor: chartPalette.border, fillerColor: 'rgba(88,191,163,0.12)' }],
      series: [{
        type: 'candlestick',
        data: categories.map(key => {
          const value = byTime.get(key)
          return value ? [value.open, value.close, value.low, value.high] : ['-', '-', '-', '-']
        }),
        itemStyle: { color: chartPalette.positive, color0: chartPalette.negative, borderColor: chartPalette.positive, borderColor0: chartPalette.negative },
        markLine: { symbol: 'none', lineStyle: { color: chartPalette.accent, type: 'dashed' }, label: { formatter: '{b}', color: chartPalette.text }, data: marks },
      }],
    }} />
    <label className="candle-controls">Inspect {title.toLowerCase()} candles
      <input type="range" min={0} max={bars.length - 1} value={selected}
        aria-valuetext={formatTs(bar.ts) + ' IST. Open ' + formatPrice(bar.open) + ', high ' + formatPrice(bar.high) + ', low ' + formatPrice(bar.low) + ', close ' + formatPrice(bar.close)}
        onChange={e => setIndex(Number(e.target.value))} />
    </label>
    <div className="candle-values mono"><span>{formatTs(bar.ts)} IST</span><span>O {formatPrice(bar.open)}</span>
      <span>H {formatPrice(bar.high)}</span><span>L {formatPrice(bar.low)}</span><span>C {formatPrice(bar.close)}</span></div>
  </section>
}

function Equity({ points, capital, maxDd }: { points: Point[], capital?: number, maxDd?: RunAnalytics['max_closed_drawdown'] }) {
  const [unit, setUnit] = useState<'rupee' | 'pct'>('rupee')
  if (!points.length) return null
  const final = points[points.length - 1].net_pnl
  const usePct = unit === 'pct' && isFiniteNum(capital) && capital > 0
  const raw = [[1000 * (points[0].ts - 60), 0], ...points.map(point => [point.ts * 1000, point.net_pnl])]
  let peak = 0
  let worstIdx = 0
  let worstDd = 0
  const seriesData = raw.map(([ts, pnl]) => [ts, usePct ? 100 * pnl / capital! : pnl])
  const drawdown = raw.map(([ts, pnl], idx) => {
    peak = Math.max(peak, pnl)
    const dd = pnl - peak
    const val = usePct ? 100 * dd / (capital! + peak) : dd
    if (val < worstDd) {
      worstDd = val
      worstIdx = idx
    }
    return [ts, val]
  })
  const fmtVal = (v: number) => usePct ? `${pctFmt.format(v)}%` : rupee.format(v)
  const troughTs = maxDd?.trough_ts ? maxDd.trough_ts * 1000 : (worstDd < 0 ? drawdown[worstIdx][0] : null)
  const troughLabel = maxDd && maxDd.rupees > 0
    ? `${isFiniteNum(maxDd.pct) ? `-${maxDd.pct.toFixed(2)}% · ` : ''}-${new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', notation: 'compact', maximumFractionDigits: 1 }).format(maxDd.rupees)}${maxDd.trough_ts ? ` · ${formatDateShort(maxDd.trough_ts)}` : ''}`
    : worstDd < 0
      ? `Max DD ${fmtVal(worstDd)} · ${formatDateShort(drawdown[worstIdx][0] / 1000)}`
      : ''
  const rangeSpan = Math.max(1, raw[raw.length - 1][0] - raw[0][0])
  const troughFrac = troughTs !== null ? (troughTs - raw[0][0]) / rangeSpan : 0.5
  const ddAlign = troughFrac > 0.72 ? 'right' as const : troughFrac < 0.28 ? 'left' as const : 'center' as const
  return <section className="chart" style={{ marginBottom: 0 }}>
    <div className="chart-head">
      <span>Cumulative closed-trade performance</span>
      <div className="actions" style={{ margin: 0 }}>
        {isFiniteNum(capital) && capital > 0 && <div className="segmented" role="group" aria-label="Equity curve unit">
          <button type="button" aria-pressed={unit === 'rupee'} onClick={() => setUnit('rupee')}>₹ INR</button>
          <button type="button" aria-pressed={unit === 'pct'} onClick={() => setUnit('pct')}>% Return</button>
        </div>}
        <strong className={`mono ${final >= 0 ? 'pos' : 'neg'}`}>{usePct ? `${pctFmt.format(100 * final / capital!)}%` : rupee.format(final)}</strong>
      </div>
    </div>
    <Chart title="Cumulative net profit on all closed trades" group="run-equity" height={245} showReset={false} option={{
      ...chartBase,
      grid: { left: 72, right: 18, top: 18, bottom: 34 },
      xAxis: { type: 'time', axisLine: chartAxisLine, axisLabel: chartText },
      yAxis: { type: 'value', axisLine: chartAxisLine, splitLine: chartSplitLine, axisLabel: { ...chartText, formatter: (v: number) => usePct ? `${v}%` : intFmt.format(v) } },
      tooltip: { ...chartTooltip, trigger: 'axis', valueFormatter: (v) => isFiniteNum(v) ? fmtVal(v) : '—' },
      dataZoom: [{ type: 'inside', zoomOnMouseWheel: 'ctrl' }],
      series: [{
        name: usePct ? 'Cumulative Return' : 'Net P&L',
        type: 'line',
        showSymbol: false,
        step: 'end',
        data: seriesData,
        itemStyle: { color: chartPalette.accent },
        lineStyle: { color: chartPalette.accent, width: 2 },
        areaStyle: { color: chartPalette.accentMuted },
        markLine: {
          silent: true,
          symbol: 'none',
          lineStyle: { color: chartPalette.border, type: 'dashed', width: 1 },
          label: { show: false },
          data: [{ yAxis: 0 }],
        },
      }],
    }} />
    <Chart title="Closed-trade underwater drawdown" group="run-equity" height={168} option={{
      ...chartBase,
      grid: { left: 72, right: 18, top: 28, bottom: 48 },
      xAxis: { type: 'time', axisLine: chartAxisLine, axisLabel: chartText },
      yAxis: { type: 'value', axisLine: chartAxisLine, splitLine: chartSplitLine, axisLabel: { ...chartText, formatter: (v: number) => usePct ? `${v}%` : intFmt.format(v) } },
      tooltip: { ...chartTooltip, trigger: 'axis', valueFormatter: (v) => isFiniteNum(v) ? fmtVal(v) : '—' },
      dataZoom: [{ type: 'inside', zoomOnMouseWheel: 'ctrl' }, { type: 'slider', height: 14, bottom: 6, borderColor: chartPalette.border, fillerColor: 'rgba(239,68,68,0.14)' }],
      series: [{
        name: 'Drawdown',
        type: 'line',
        showSymbol: false,
        step: 'end',
        data: drawdown,
        itemStyle: { color: chartPalette.negative },
        areaStyle: { color: chartPalette.negativeArea },
        lineStyle: { color: chartPalette.negative, width: 1.5 },
        markLine: troughTs !== null && troughLabel ? {
          silent: true,
          symbol: ['none', 'none'],
          animation: false,
          lineStyle: { color: chartPalette.negativeText, type: 'dashed', width: 1.2 },
          label: {
            show: true,
            position: 'end',
            distance: 5,
            align: ddAlign,
            color: chartPalette.negativeText,
            fontFamily: chartText.fontFamily,
            fontSize: 10,
            formatter: troughLabel,
          },
          data: [{ xAxis: troughTs }],
        } : undefined,
      }],
    }} />
    <details><summary>Closed-trade values ({intFmt.format(points.length)})</summary><div className="scroll"><table><thead><tr><th>Exit (IST)</th><th className="num">Net P&amp;L</th><th className="num">Drawdown</th></tr></thead><tbody>
      {points.map((p, i) => <tr key={i}><td className="mono">{formatDateShort(p.ts)} {formatTs(p.ts)}</td><td className={`num ${p.net_pnl >= 0 ? 'pos' : 'neg'}`}>{rupee.format(p.net_pnl)}</td><td className="num neg">{fmtVal(drawdown[i + 1][1])}</td></tr>)}
    </tbody></table></div></details>
  </section>
}

function GapTable({ gaps }: { gaps: RawGaps }) {
  const rows = gaps.examples ?? []
  if (!rows.length) return null
  return <details>
    <summary>Raw minute gaps ({intFmt.format(gaps.series_with_minute_gaps)} of {intFmt.format(gaps.series_checked)} series{gaps.total_missing_minutes !== undefined ? `, ${plural(gaps.total_missing_minutes, 'missing bar', 'missing bars')}` : ''})</summary>
    <div className="scroll"><table><thead><tr><th>Day</th><th>Series</th><th className="num">Observed</th><th className="num">Missing</th><th>Sample IST</th></tr></thead><tbody>
      {rows.map((r, i) => {
        const strikeLabel = r.rel_strike === undefined ? '' : (r.rel_strike === 0 ? 'ATM' : r.rel_strike > 0 ? `ATM+${r.rel_strike}` : `ATM${r.rel_strike}`)
        return <tr key={i}><td className="mono">{r.day}</td><td>{r.series ? r.series.join(' ') : `${r.expiry_flag ?? ''} ${strikeLabel} ${r.opt_type ?? ''}`.trim() || '—'}</td><td className="num">{intFmt.format(r.observed_minutes)}</td><td className="num">{intFmt.format(r.missing_minutes)}</td><td className="mono">{r.missing_sample?.join(', ') || '—'}</td></tr>
      })}
    </tbody></table></div>
  </details>
}

function VariantTable({ title, rows }: { title: string, rows: RankedRow[] }) {
  if (!rows.length) return null
  return <>
    <h3>{title} ({intFmt.format(rows.length)})</h3>
    <div className="scroll"><table><thead><tr><th>Variant</th><th>Parameters</th><th className="num">Trades</th><th className="num">Net P&amp;L</th><th className="num">Drawdown</th><th className="num">Profit factor</th><th className="num">Profitable months</th><th>Score or reason</th></tr></thead><tbody>
      {rows.map(r => <tr key={r.id}><td className="mono">{r.id}</td><td className="wrap">{Object.entries(r.parameters).map(([k, v]) => `${parameterLabel(k)}: ${v}`).join(', ') || 'default'}</td><td className="num">{intFmt.format(r.trades)}</td><td className={`num ${r.net_pnl >= 0 ? 'pos' : 'neg'}`}>{fmtRupee(r.net_pnl)}</td><td className="num neg">{formatDrawdownPct(r.drawdown)}</td><td className="num">{fmtPF(r.profit_factor)}</td><td className="num">{(r.consistency * 100).toFixed(0)}%</td><td className="wrap">{r.score !== undefined ? r.score.toFixed(3) : r.reasons?.map(humanReason).join('; ') || '—'}</td></tr>)}
    </tbody></table></div>
  </>
}

async function request<T>(route: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch(API + route, body === undefined ? { signal } : { signal, method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  const text = await response.text()
  let data: Record<string, unknown> | unknown[] | null = null
  if (text) {
    try { data = JSON.parse(text) as Record<string, unknown> | unknown[] } catch { data = null }
  }
  if (!response.ok) {
    const detail = data && !Array.isArray(data) ? data.detail : undefined
    const errors = Array.isArray(detail)
      ? detail.map(issue => typeof issue === 'object' && issue && 'msg' in issue ? String(issue.msg) : '').filter(Boolean).join(' · ')
      : detail
    throw Error(typeof errors === 'string' && errors ? errors : `The request failed (HTTP ${response.status}).`)
  }
  if (data === null) throw Error('Unexpected empty response from local API.')
  return data as T
}

function comparisonLabel(item: ComparisonItem, all: ComparisonItem[]) {
  const short = item.id.slice(0, 8)
  const sameStratCount = all.filter(other => other.strategy === item.strategy).length
  const params = item.parameters ?? {}
  const keys = Object.keys(params).sort()
  if (sameStratCount > 1 && keys.length) {
    const varying = keys.filter(k => new Set(all.filter(o => o.strategy === item.strategy).map(o => o.parameters?.[k])).size > 1)
    const shown = varying.length ? varying : keys.slice(0, 3)
    const desc = shown.map(k => `${k}=${params[k]}`).join(', ')
    return `${strategyName(item.strategy)} (${desc}) · ${short}`
  }
  return `${strategyName(item.strategy)} · ${short}`
}

function ComparisonChart({ items }: { items: ComparisonItem[] }) {
  const [series, setSeries] = useState<{ label: string, item: ComparisonItem, points: Point[] }[]>([])
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    const controller = new AbortController()
    setSeries([]); setFailed(false)
    Promise.all(items.map(async item => ({
      label: comparisonLabel(item, items),
      item,
      points: await request<Point[]>(`/runs/${encodeURIComponent(item.id)}/closed-equity`, undefined, controller.signal),
    }))).then(setSeries).catch(() => { if (!controller.signal.aborted) setFailed(true) })
    return () => controller.abort()
  }, [items])
  if (failed) return <p role="status" className="muted">The equity curves are unavailable. Compare the saved results below.</p>
  if (!series.length) return <p role="status" className="muted">Loading equity curves…</p>
  const allPoints = series.flatMap(entry => entry.points)
  if (!allPoints.length) return <p className="muted">No closed trades to chart.</p>
  const first = Math.min(...allPoints.map(point => point.ts)) - 60
  const lineStyles: ('solid' | 'dashed' | 'dotted' | number[])[] = ['solid', 'dashed', 'dotted', [7, 3, 2, 3], [8, 4]]
  const compactInr = (v: number) => new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', notation: 'compact', maximumFractionDigits: 1 }).format(v)

  const equitySeries = series.map(({ label, points }, i) => {
    const color = chartPalette.series[i % chartPalette.series.length]
    return {
      type: 'line' as const,
      name: label,
      xAxisIndex: 0,
      yAxisIndex: 0,
      showSymbol: false,
      step: 'end' as const,
      itemStyle: { color },
      lineStyle: { color, width: 1.9, type: lineStyles[i % lineStyles.length] },
      data: [[first * 1000, 0], ...points.map(p => [p.ts * 1000, p.net_pnl])],
    }
  })

  const ddSeries = series.map(({ label, item, points }, i) => {
    const color = chartPalette.series[i % chartPalette.series.length]
    const cap = isFiniteNum(item.capital) && item.capital > 0 ? item.capital : 0
    let peak = 0
    const ddData: [number, number][] = [[first * 1000, 0]]
    for (const p of points) {
      peak = Math.max(peak, p.net_pnl)
      const denom = cap > 0 ? cap + peak : Math.max(1, Math.abs(peak))
      ddData.push([p.ts * 1000, cap > 0 ? 100 * (p.net_pnl - peak) / denom : 0])
    }
    return {
      type: 'line' as const,
      name: label,
      xAxisIndex: 1,
      yAxisIndex: 1,
      showSymbol: false,
      step: 'end' as const,
      itemStyle: { color },
      lineStyle: { color, width: 1.4, type: lineStyles[i % lineStyles.length] },
      areaStyle: { color, opacity: 0.06 },
      data: ddData,
    }
  })

  // Step-aligned delta curve (run 2 minus run 1) when comparing exactly 2 runs.
  let deltaBlock: React.ReactNode = null
  if (series.length === 2) {
    const [a, b] = series
    const tsSet = new Set<number>([first, ...a.points.map(p => p.ts), ...b.points.map(p => p.ts)])
    const tsList = [...tsSet].sort((x, y) => x - y)
    const mapA = new Map(a.points.map(p => [p.ts, p.net_pnl]))
    const mapB = new Map(b.points.map(p => [p.ts, p.net_pnl]))
    let curA = 0, curB = 0
    const deltaPoints = tsList.map(ts => {
      if (mapA.has(ts)) curA = mapA.get(ts)!
      if (mapB.has(ts)) curB = mapB.get(ts)!
      return [ts * 1000, curB - curA] as [number, number]
    })
    const finalDelta = deltaPoints[deltaPoints.length - 1][1]
    deltaBlock = <section className="chart" style={{ marginTop: 12 }}>
      <div className="chart-head">
        <span>Version delta P&amp;L ({b.label} − {a.label})</span>
        <strong className={`mono ${finalDelta >= 0 ? 'pos' : 'neg'}`}>{rupee.format(finalDelta)}</strong>
      </div>
      <Chart title="Cumulative P&L difference between second and first run" height={200} option={{
        ...chartBase,
        grid: { left: 74, right: 20, top: 18, bottom: 44 },
        xAxis: { type: 'time', axisLine: chartAxisLine, axisLabel: chartText },
        yAxis: { type: 'value', axisLine: chartAxisLine, splitLine: chartSplitLine, axisLabel: { ...chartText, formatter: (v: number) => compactInr(Number(v)) } },
        tooltip: { ...chartTooltip, trigger: 'axis', valueFormatter: v => isFiniteNum(v) ? rupee.format(v) : '—' },
        dataZoom: [{ type: 'inside', zoomOnMouseWheel: 'ctrl' }, { type: 'slider', height: 12, bottom: 6, borderColor: chartPalette.border, fillerColor: 'rgba(88,191,163,0.12)' }],
        series: [{
          name: 'Delta P&L',
          type: 'line',
          showSymbol: false,
          step: 'end',
          itemStyle: { color: finalDelta >= 0 ? chartPalette.accent : chartPalette.negative },
          lineStyle: { color: finalDelta >= 0 ? chartPalette.accent : chartPalette.negative, width: 1.75 },
          areaStyle: { color: finalDelta >= 0 ? chartPalette.accentMuted : chartPalette.negativeArea },
          markLine: { silent: true, symbol: 'none', lineStyle: { color: chartPalette.border, type: 'dashed', width: 1 }, label: { show: false }, data: [{ yAxis: 0 }] },
          data: deltaPoints,
        }],
      }} />
    </section>
  }

  // Metric bars split by unit (% vs ₹) so axes stay honest.
  const metricRows = series.map(({ label, item }) => {
    const yamlMap = item.comparison.strategies as Record<string, YamlStrategySummary> | undefined
    const yamlRep = yamlMap ? yamlMap[item.strategy] ?? Object.values(yamlMap)[0] : undefined
    const net = yamlRep ? yamlRep.performance?.net_pnl : item.comparison.net_pnl as number | undefined
    const cap = isFiniteNum(item.capital) && item.capital > 0 ? item.capital : null
    const retPct = isFiniteNum(net) && cap ? (100 * net / cap) : null
    const ddPct = isFiniteNum(yamlRep?.risk?.max_drawdown_pct) ? yamlRep!.risk!.max_drawdown_pct! : null
    return { label, net: isFiniteNum(net) ? net : null, retPct, ddPct }
  })

  return <>
    <section className="chart">
      <div className="chart-head"><span>Multi-strategy cumulative P&amp;L &amp; underwater drawdown</span></div>
      <Chart title="Cumulative closed-trade P&L and synced drawdown by run" height={410} option={{
        ...chartBase,
        color: chartPalette.series,
        legend: { textStyle: chartText, type: 'scroll', top: 0 },
        axisPointer: { link: [{ xAxisIndex: 'all' }], lineStyle: { color: '#58BFA366', type: 'dashed' } },
        grid: [
          { left: 76, right: 20, top: 38, height: '44%' },
          { left: 76, right: 20, top: '66%', height: '19%' },
        ],
        xAxis: [
          { type: 'time', gridIndex: 0, axisLine: chartAxisLine, axisLabel: { show: false }, axisTick: { show: false } },
          { type: 'time', gridIndex: 1, axisLine: chartAxisLine, axisLabel: chartText },
        ],
        yAxis: [
          { type: 'value', gridIndex: 0, name: 'Net P&L', nameTextStyle: { ...chartText, padding: [0, 0, 0, 24] }, axisLine: chartAxisLine, splitLine: chartSplitLine, axisLabel: { ...chartText, formatter: (v: number) => compactInr(Number(v)) } },
          { type: 'value', gridIndex: 1, name: 'DD %', max: 0, splitNumber: 3, nameTextStyle: { ...chartText, padding: [0, 0, 0, 14] }, axisLine: chartAxisLine, splitLine: chartSplitLine, axisLabel: { ...chartText, formatter: (v: number) => `${v}%` } },
        ],
        tooltip: {
          ...chartTooltip,
          trigger: 'axis',
          formatter: (params: unknown) => {
            const list = Array.isArray(params) ? params as { seriesName?: string, axisIndex?: number, axisDim?: string, data?: [number, number], axisValue?: number, color?: string }[] : []
            if (!list.length) return ''
            const ts = list[0].axisValue
            const header = isFiniteNum(ts) ? `${formatDateShort(ts / 1000)} ${formatTs(ts / 1000)}` : ''
            const lines = list.map(item => {
              const isDd = (item as { seriesIndex?: number }).seriesIndex !== undefined && (item as { seriesIndex?: number }).seriesIndex! >= series.length
              const val = Array.isArray(item.data) ? item.data[1] : undefined
              const text = isFiniteNum(val) ? (isDd ? `${val.toFixed(2)}% DD` : rupee.format(val)) : '—'
              return `<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${item.color};margin-right:6px"></span>${item.seriesName}: ${text}`
            })
            return [header, ...lines].join('<br/>')
          },
        },
        dataZoom: [
          { type: 'inside', xAxisIndex: [0, 1], zoomOnMouseWheel: 'ctrl' },
          { type: 'slider', xAxisIndex: [0, 1], height: 14, bottom: 8, borderColor: chartPalette.border, fillerColor: 'rgba(88,191,163,0.12)' },
        ],
        series: [...equitySeries, ...ddSeries],
      }} />
    </section>
    {deltaBlock}
    <div className="grid" style={{ marginTop: 12 }}>
      <section className="chart">
        <div className="chart-head"><span>Net P&amp;L by run</span></div>
        <Chart title="Net P&L comparison by run" height={220} option={{
          ...chartBase,
          grid: { left: 74, right: 20, top: 20, bottom: 52 },
          xAxis: { type: 'category', data: metricRows.map(r => r.label.split(' · ').pop() ?? r.label), axisLine: chartAxisLine, axisLabel: chartText },
          yAxis: { type: 'value', axisLine: chartAxisLine, splitLine: chartSplitLine, axisLabel: { ...chartText, formatter: (v: number) => compactInr(Number(v)) } },
          tooltip: { ...chartTooltip, trigger: 'axis', axisPointer: { type: 'shadow' }, formatter: (params: unknown) => {
            const p = Array.isArray(params) ? params[0] as { dataIndex?: number } : undefined
            const row = p?.dataIndex !== undefined ? metricRows[p.dataIndex] : undefined
            return row ? `${row.label}<br/>Net P&amp;L: ${isFiniteNum(row.net) ? rupee.format(row.net) : '—'}` : ''
          } },
          series: [{
            type: 'bar',
            barMaxWidth: 38,
            data: metricRows.map(r => isFiniteNum(r.net) ? { value: r.net, itemStyle: { color: r.net >= 0 ? chartPalette.accent : chartPalette.negative } } : null),
          }],
        }} />
      </section>
      <section className="chart">
        <div className="chart-head"><span>Return % vs. max drawdown %</span></div>
        <Chart title="Return percentage versus maximum drawdown percentage" height={220} option={{
          ...chartBase,
          legend: { textStyle: chartText, top: 0 },
          grid: { left: 60, right: 20, top: 32, bottom: 52 },
          xAxis: { type: 'category', data: metricRows.map(r => r.label.split(' · ').pop() ?? r.label), axisLine: chartAxisLine, axisLabel: chartText },
          yAxis: { type: 'value', axisLine: chartAxisLine, splitLine: chartSplitLine, axisLabel: { ...chartText, formatter: (v: number) => `${v}%` } },
          tooltip: { ...chartTooltip, trigger: 'axis', axisPointer: { type: 'shadow' }, valueFormatter: v => isFiniteNum(v) ? `${v.toFixed(2)}%` : '—' },
          series: [
            {
              name: 'Return %', type: 'bar', barMaxWidth: 24,
              itemStyle: { color: chartPalette.accent },
              data: metricRows.map(r => r.retPct),
            },
            {
              name: 'Max DD %', type: 'bar', barMaxWidth: 24,
              itemStyle: { color: chartPalette.negative },
              data: metricRows.map(r => isFiniteNum(r.ddPct) ? -Math.abs(r.ddPct) : null),
            },
          ],
        }} />
      </section>
    </div>
  </>
}

function App() {
  const initialQuery = new URLSearchParams(window.location.search)
  const initialOffset = readOffset(initialQuery)
  const [view, select] = useState<View>(slugToView(initialQuery.get('view')))
  const [datasets, saveData] = useState<Dataset[]>([])
  const [strategies, saveStrategies] = useState<Strategy[]>([])
  const [jobs, saveJobs] = useState<Job[]>([])
  const [loaded, setLoaded] = useState(false)
  const [dataset, setDataset] = useState('')
  const [id, setId] = useState('')
  const [start, setStart] = useState('2026-03-02')
  const [end, setEnd] = useState('2026-03-02')
  const [band, setBand] = useState('2')
  const [error, setError] = useState('')
  const [refreshVersion, setRefreshVersion] = useState(0)
  const [connectionError, setConnectionError] = useState(false)
  const [specialError, setSpecialError] = useState('')
  const [gridError, setGridError] = useState('')
  const [ready, setReady] = useState(false)
  const [busyAction, setBusyAction] = useState<string>('')
  const [preview, setPreview] = useState<{ key: string, result: Preview }>()
  const [params, setParams] = useState<Record<string, string>>({})
  const [grid, setGrid] = useState<Record<string, string>>({})
  const [weights, setWeights] = useState<Record<string, string>>({ net_pnl: '25', drawdown: '25', consistency: '20', profit_factor: '15', stressed_pnl: '15' })
  const [minimum, setMinimum] = useState('30')
  const [maximum, setMaximum] = useState('25')
  const [forward, setForward] = useState(false)
  const [active, setActive] = useState(initialQuery.get('job') || '')
  const [linkedJob, setLinkedJob] = useState<Job | null>(null)
  const [linkedJobError, setLinkedJobError] = useState('')
  const [jobsPage, setJobsPage] = useState(0)
  const [jobSort, setJobSort] = useState<'recent' | 'strategy' | 'status'>('recent')
  const [trades, setTrades] = useState<Trade[]>([])
  const [total, setTotal] = useState(0)
  const [offset, setOffset] = useState(initialOffset)
  const [tradeSort, setTradeSort] = useState<{ key: 'entry_ts' | 'entry_price' | 'exit_price' | 'net_pnl', descending: boolean }>()
  const [trade, setTrade] = useState<Trade | null>(null)
  const [tape, setTape] = useState<Tape | null>(null)
  const [tradeIndex, setTradeIndex] = useState<number | null>(null)
  const [equity, setEquity] = useState<Point[]>([])
  const [analytics, setAnalytics] = useState<RunAnalytics | null>(null)
  const [runSettings, setRunSettings] = useState<RunSettings | null>(null)
  const [selector, setSelector] = useState('')
  const [target, setTarget] = useState('100')
  const [strikeBand, setStrikeBand] = useState('1')
  const [rate, setRate] = useState('0.06')
  const [compareIds, setCompareIds] = useState<string[]>([])
  const [comparison, setComparison] = useState<ComparisonItem[] | null>(null)
  const [comparisonSort, setComparisonSort] = useState<'chosen' | 'net'>('chosen')
  const [special, setSpecial] = useState<SpecialSession[]>([])
  const [railCollapsed, setRailCollapsed] = useState(false)
  const nextSessionId = useRef(0)
  const destination = useRef<HTMLElement>(null)
  const errorSummary = useRef<HTMLParagraphElement>(null)
  const tradeHeading = useRef<HTMLHeadingElement>(null)
  const [comparisonSettings, setComparisonSettings] = useState<{ key: string, values: Record<string, RunSettings | null> }>()

  const busy = busyAction !== ''

  useEffect(() => {
    const controller = new AbortController()
    const signal = controller.signal
    let timer: number
    async function refresh() {
      try {
        const [d, s, j] = await Promise.all([
          request<Dataset[]>('/datasets', undefined, signal),
          request<Strategy[]>('/strategies', undefined, signal),
          request<Job[]>('/jobs', undefined, signal),
        ])
        if (signal.aborted) return
        saveData(d); saveStrategies(s); saveJobs(j)
        setDataset(old => old || d[0]?.id || '')
        setId(old => old || s[0]?.id || '')
        setReady(true)
        setConnectionError(false)
      } catch {
        if (signal.aborted) return
        setReady(false)
        setConnectionError(true)
      }
      setLoaded(true)
      timer = window.setTimeout(refresh, 2500)
    }
    void refresh()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [refreshVersion])

  useEffect(() => {
    window.history.replaceState(null, '', workspaceUrl(view, active, offset))
  }, [view, active, offset])

  useEffect(() => {
    const restore = () => {
      const query = new URLSearchParams(window.location.search)
      select(slugToView(query.get('view')))
      setActive(query.get('job') || '')
      setOffset(readOffset(query))
      setTrade(null); setTradeIndex(null); setTape(null); setError('')
    }
    window.addEventListener('popstate', restore)
    return () => window.removeEventListener('popstate', restore)
  }, [])

  function navigate(next: View, jobId = active) {
    if (next === view && jobId === active) return
    window.history.pushState(null, '', workspaceUrl(next, jobId, jobId === active ? offset : 0))
    select(next)
    if (jobId !== active) setActive(jobId)
    destination.current?.focus()
    window.scrollTo(0, 0)
  }

  const selected = strategies.find(s => s.id === id)
  const selectedDataset = datasets.find(d => d.id === dataset)
  const parsedParams: Record<string, number> = {}
  for (const [k, v] of Object.entries(selected?.parameters ?? {})) {
    const raw = params[k]
    if (raw !== undefined && raw.trim() !== '' && Number.isFinite(Number(raw))) parsedParams[k] = Number(raw)
    else parsedParams[k] = v
  }
  const months = forward ? fullMonths(start, end) : []
  const forwardDatesInvalid = view === 'Experiments' && forward && months.length !== 60
  const coveredMonths = months.filter(month => selectedDataset?.months.includes(month)).length
  const listedJob = jobs.find(j => j.id === active)
  const job = listedJob ?? (linkedJob?.id === active ? linkedJob : null)
  const needsLinkedJob = view === 'Results & Export' && !!active && loaded && !listedJob
  useEffect(() => { if (error) errorSummary.current?.focus() }, [error])
  useEffect(() => {
    setLinkedJobError('')
    if (!needsLinkedJob) return
    const controller = new AbortController()
    const signal = controller.signal
    let timer: number
    async function loadJob() {
      try {
        const record = await request<Job>(`/jobs/${encodeURIComponent(active)}`, undefined, signal)
        if (signal.aborted) return
        setLinkedJob(record)
        if (record.status === 'queued' || record.status === 'running') timer = window.setTimeout(loadJob, 2500)
      } catch (e) {
        if (!signal.aborted) setLinkedJobError(`Could not load the saved job. ${(e as Error).message}`)
      }
    }
    void loadJob()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [active, needsLinkedJob, refreshVersion])
  const run = job?.result?.run as string | undefined
  const submitted = job?.request
  const runSpec = typeof submitted?.run === 'object' ? submitted.run : submitted
  const savedStrategy = runSpec?.strategy ?? ''
  const savedParameters = submitted?.parameters
  const selectedSignal = strategySignal(id, { ...selected?.parameters, ...parsedParams })
  const tradeSignal = trade && strategySignal(savedStrategy, savedParameters, tradeSide(trade))
  const researchOnly = !!submitted?.selector || !!Object.keys(submitted?.special_sessions ?? {}).length
  const parsedBand = Number(band)
  const downloadSpec = { start, end, band: parsedBand }
  const previewKey = JSON.stringify({ start, end, band })
  const estimate = preview?.key === previewKey ? preview.result : null
  const readiness = job?.result?.readiness as Readiness | undefined
  const yamlComparison = job?.result?.comparison as { strategies?: Record<string, YamlStrategySummary>, net_pnl?: number, trades?: number, warnings?: string[] } | undefined
  const firstYamlMeta = Object.values(yamlComparison?.strategies ?? {})[0]?.metadata
  const effectiveCapital = runSettings?.capital ?? firstYamlMeta?.capital
  const effectiveSlippage = runSettings?.slippage_ticks ?? firstYamlMeta?.slippage_ticks
  const evidence = Object.entries(yamlComparison?.strategies ?? {})
  const performance = evidence[0]?.[1].performance
  const netPnl = performance?.net_pnl ?? yamlComparison?.net_pnl
  const tradeCount = performance?.trade_count ?? yamlComparison?.trades
  let equityPeak = 0, closedDrawdown = 0, closedDrawdownRupees = 0, wins = 0, previousPnl = 0
  for (const point of equity) {
    equityPeak = Math.max(equityPeak, point.net_pnl)
    closedDrawdownRupees = Math.max(closedDrawdownRupees, equityPeak - point.net_pnl)
    if (effectiveCapital && effectiveCapital + equityPeak > 0) {
      closedDrawdown = Math.max(closedDrawdown, 100 * (equityPeak - point.net_pnl) / (effectiveCapital + equityPeak))
    }
    if (Math.round((point.net_pnl - previousPnl) * 100) > 0) wins++
    previousPnl = point.net_pnl
  }
  const sparklineValues = equity.length ? ([0, ...equity.map(p => p.net_pnl)]) : []
  const downloadCoverage = job?.result?.download_coverage as RawGaps | undefined
  const expRanked = job?.result?.ranked as RankedRow[] | undefined
  const expExcluded = job?.result?.excluded as RankedRow[] | undefined
  const expFolds = job?.result?.folds as Fold[] | undefined
  const expFinal = job?.result?.final_selection as Selection | undefined
  const expHoldout = job?.result?.holdout as string | RankedRow | undefined
  const exportPermissions = job?.result?.permissions as { orders_enabled?: boolean, live_enabled?: boolean } | undefined
  const exportSafe = !exportPermissions || (exportPermissions.orders_enabled === false && exportPermissions.live_enabled === false)
  const eligibleJobs = jobs.filter(j => typeof j.result?.run === 'string' && j.result.status === 'complete')
  const comparisonBase = eligibleJobs.find(j => j.result?.run === compareIds[0])
  const comparisonKey = (view === 'Strategy Comparison' || view === 'Results & Export') && comparisonBase
    ? eligibleJobs.filter(j => !comparisonMismatch(comparisonBase, j)).map(j => String(j.result?.run)).sort().join(',')
    : ''

  useEffect(() => {
    if (!comparisonKey) return
    const controller = new AbortController()
    const reads = comparisonKey.split(',').map(async rid => {
      const record = await request<{ settings?: RunSettings }>(`/runs/${encodeURIComponent(rid)}`, undefined, controller.signal).catch(() => null)
      return [rid, record?.settings ?? null] as const
    })
    void Promise.all(reads).then(entries => {
      if (!controller.signal.aborted) setComparisonSettings({ key: comparisonKey, values: Object.fromEntries(entries) })
    })
    return () => controller.abort()
  }, [comparisonKey])

  function comparisonBlocked(candidate: Job) {
    if (!comparisonBase || candidate === comparisonBase) return ''
    const mismatch = comparisonMismatch(comparisonBase, candidate)
    if (mismatch) return mismatch
    if (comparisonSettings?.key !== comparisonKey) return 'Checking capital and slippage…'
    const base = comparisonSettings.values[String(comparisonBase.result?.run)]
    const other = comparisonSettings.values[String(candidate.result?.run)]
    if (!base || !other) return 'Capital or slippage could not be verified'
    if (base.capital !== other.capital) return 'Different starting capital'
    if (base.slippage_ticks !== other.slippage_ticks) return 'Different slippage'
    return ''
  }

  const orderedJobs = jobSort === 'recent' ? jobs : [...jobs].sort((a, b) => jobSort === 'strategy' ?
    jobSummary(a).action.localeCompare(jobSummary(b).action) : a.status.localeCompare(b.status))
  const visibleJobs = orderedJobs.slice(jobsPage * JOBS_PAGE_SIZE, (jobsPage + 1) * JOBS_PAGE_SIZE)

  useEffect(() => {
    const controller = new AbortController()
    setTrades([]); setTotal(0)
    if (run) request<{ rows: Trade[], total: number }>(`/runs/${encodeURIComponent(run)}/trades?offset=${offset}${tradeSort ? '&sort=' + tradeSort.key + '&descending=' + tradeSort.descending : ''}`, undefined, controller.signal)
      .then(r => { if (!controller.signal.aborted) { setTrades(r.rows); setTotal(r.total); if (offset > 0 && offset >= r.total) setOffset(0) } })
      .catch(e => { if (!controller.signal.aborted) setError(e.message) })
    return () => controller.abort()
  }, [run, offset, tradeSort])

  useEffect(() => {
    const controller = new AbortController()
    setEquity([]); setRunSettings(null); setAnalytics(null)
    if (run) {
      request<Point[]>(`/runs/${encodeURIComponent(run)}/closed-equity`, undefined, controller.signal)
        .then(points => { if (!controller.signal.aborted) setEquity(points) })
        .catch(e => { if (!controller.signal.aborted) setError(e.message) })
      request<{ settings?: RunSettings }>(`/runs/${encodeURIComponent(run)}`, undefined, controller.signal)
        .then(r => { if (!controller.signal.aborted && r.settings) setRunSettings(r.settings) })
        .catch(() => { })
      request<RunAnalytics>(`/runs/${encodeURIComponent(run)}/analytics`, undefined, controller.signal)
        .then(data => { if (!controller.signal.aborted) setAnalytics(data) })
        .catch(() => { })
    }
    return () => controller.abort()
  }, [run])

  useEffect(() => {
    const controller = new AbortController()
    setTape(null)
    if (run && tradeIndex !== null) request<Tape>(`/runs/${encodeURIComponent(run)}/bars?trade=${tradeIndex}`, undefined, controller.signal)
      .then(data => { if (!controller.signal.aborted) setTape(data) })
      .catch(e => { if (!controller.signal.aborted) setError(e.message) })
    return () => controller.abort()
  }, [run, tradeIndex])

  useEffect(() => {
    if (view === 'Results & Export' && tradeIndex !== null) tradeHeading.current?.focus()
  }, [tradeIndex, view])

  function clearTrade() { setTrade(null); setTradeIndex(null); setTape(null) }
  function selectJob(jobId: string) {
    setError('')
    if (jobId === active) { if (offset) page(0); else clearTrade(); return }
    setActive(jobId); setOffset(0); setTrades([]); setTotal(0); setEquity([]); setAnalytics(null); setRunSettings(null); clearTrade()
  }
  function page(next: number) { setOffset(next); setTrades([]); clearTrade() }
  async function submit(label: string, route: string, body: unknown, showResults = true) {
    setError(''); setBusyAction(label)
    try {
      const j = await request<Job>(route, body)
      selectJob(j.id)
      if (showResults) navigate('Results & Export', j.id)
      saveJobs(previous => [j, ...previous.filter(other => other.id !== j.id)].slice(0, 100))
      setRefreshVersion(version => version + 1)
    } catch (e) { setError((e as Error).message) }
    finally { setBusyAction('') }
  }
  async function downloadExportScript(exportId: string) {
    setError('')
    try {
      const response = await fetch(`${API}/exports/${encodeURIComponent(exportId)}/script`)
      if (!response.ok) {
        const text = await response.text()
        let detail = ''
        try { detail = String((JSON.parse(text) as { detail?: unknown }).detail ?? '') } catch { }
        throw new Error(detail || `Export download failed (HTTP ${response.status})`)
      }
      const disposition = response.headers.get('content-disposition') ?? ''
      const match = disposition.match(/filename="?([^";]+)"?/i)
      const filename = match ? match[1] : `${exportId}.py`
      const blob = await response.blob()
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = filename
      document.body.appendChild(link)
      link.click()
      link.remove()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    } catch (e) {
      setError((e as Error).message)
    }
  }
  function runPreview(e?: FormEvent) {
    e?.preventDefault()
    setError('')
    if (!start || !end || end < start) { setError('Choose a valid download date range.'); return }
    if (!band.trim() || !Number.isInteger(parsedBand) || parsedBand < 0 || parsedBand > 10) {
      setError('Strike band must be an integer between 0 and 10.'); return
    }
    setBusyAction('preview')
    request<Preview>('/downloads/preview', downloadSpec)
      .then(result => setPreview({ key: previewKey, result }))
      .catch(err => setError(err.message))
      .finally(() => setBusyAction(''))
  }
  function launch(e: FormEvent) {
    e.preventDefault()
    setSpecialError(''); setGridError(''); setError('')
    if (forwardDatesInvalid) return
    for (const [k, v] of Object.entries(selected?.parameters ?? {})) {
      const raw = params[k]
      if (raw !== undefined && (!raw.trim() || !Number.isFinite(Number(raw)))) {
        setError(`Enter a valid number for ${parameterLabel(k)}.`); return
      }
      parsedParams[k] = raw !== undefined ? Number(raw) : v
    }
    let selectorPayload: StrikeSelector | null = null
    if (selector) {
      const numTarget = Number(target), numBand = Number(strikeBand), numRate = Number(rate)
      if (!target.trim() || !Number.isFinite(numTarget) || numTarget <= 0 || (selector.includes('delta') && numTarget > 1)) {
        setError('Enter a positive selector target (at most 1 for delta).'); return
      }
      if (!strikeBand.trim() || !Number.isInteger(numBand) || numBand < 0 || numBand > 10) {
        setError('Selector strike band must be an integer between 0 and 10.'); return
      }
      if (selector === 'calculated_delta' && (!rate.trim() || !Number.isFinite(numRate) || numRate < -1 || numRate > 1)) {
        setError('Annual rate must be between -1 and 1.'); return
      }
      selectorPayload = { kind: selector, target: numTarget, band: numBand, rate: numRate }
    }
    if (new Set(special.map(session => session.date)).size !== special.length) {
      setSpecialError('Enter each special session date only once.')
      return
    }
    const special_sessions = Object.fromEntries(special.map(({ date, entry_until, exit_at, square_off_cutoff }) =>
      [date, { entry_until, exit_at, square_off_cutoff }]))
    const payload = { strategy: id, dataset, start, end, parameters: parsedParams, selector: selectorPayload, special_sessions }
    if (view === 'Experiments') {
      const parsedWeights: Record<string, number> = {}
      for (const [k, raw] of Object.entries(weights)) {
        const num = Number(raw)
        if (!raw.trim() || !Number.isFinite(num) || num < 0) {
          setError(`Enter a non-negative number for ${weightLabels[k]} weight.`); return
        }
        parsedWeights[k] = num
      }
      if (!Object.values(parsedWeights).some(weight => weight > 0)) {
        setError('Set at least one scoring weight above zero.')
        return
      }
      const minTrades = Number(minimum), maxDD = Number(maximum)
      if (!minimum.trim() || !Number.isInteger(minTrades) || minTrades < 1) {
        setError('Minimum trades must be an integer of at least 1.'); return
      }
      if (!maximum.trim() || !Number.isFinite(maxDD) || maxDD <= 0 || maxDD > 100) {
        setError('Maximum drawdown must be greater than 0 and at most 100.'); return
      }
      const parsedGrid: Record<string, number[]> = {}
      for (const [key, input] of Object.entries(grid)) {
        if (!input.trim()) continue
        const values = input.split(',').map(value => value.trim())
        if (values.some(value => !value || !Number.isFinite(Number(value)))) {
          setGridError(`Enter comma-separated numbers for ${parameterLabel(key)}.`)
          document.getElementById(`grid-${key}`)?.focus()
          return
        }
        parsedGrid[key] = values.map(Number)
      }
      void submit('experiment', '/experiments', { run: payload, grid: parsedGrid, weights: parsedWeights, minimum_trades: minTrades, maximum_drawdown: maxDD, walk_forward: forward, open_holdout: false })
    } else {
      void submit('backtest', '/backtests', payload)
    }
  }

  const formView = view === 'Backtest Studio' || view === 'Experiments'
  const notice = error && <p className="callout error" ref={errorSummary} tabIndex={-1} role="alert">{error}</p>
  const dates = <div className="fields">
    <label htmlFor="start-date">Start date<input id="start-date" name="start" type="date" autoComplete="off" value={start} onChange={e => { setStart(e.target.value); setPreview(undefined) }} required /></label>
    <label htmlFor="end-date">End date<input id="end-date" name="end" type="date" autoComplete="off" value={end} min={start} onChange={e => { setEnd(e.target.value); setPreview(undefined) }} required /></label>
  </div>

  const jobStatus = job ? (job.result?.status === 'incomplete' ? 'incomplete' : job.status) : ''
  const hasGaps = !!(readiness && ((typeof readiness.missing_slots === 'number' && readiness.missing_slots > 0) || (readiness.raw_option_gaps?.series_with_minute_gaps ?? 0) > 0))
  const showJobPicker = view === 'Results & Export' && !job

  const breadcrumbMeta = view === 'Results & Export' && job
    ? `${jobSummary(job).action}${jobSummary(job).dates !== '—' ? ` · ${jobSummary(job).dates}` : ''}`
    : selectedDataset
      ? `Snapshot ${selectedDataset.id.slice(0, 10)}${selectedDataset.repaired ? ' (Repaired)' : ''}`
      : 'NIFTY intraday options research'

  const recentJobs = <section className="panel jobs-panel" aria-labelledby="recent-jobs">
    <div className="panel-head">
      <h2 id="recent-jobs">{showJobPicker ? 'Choose a run or job' : 'Backtest run & job history'}</h2>
      {jobs.length > 0 && <label className="sort-inline" htmlFor="jobs-sort">Sort
        <select id="jobs-sort" name="jobs_sort" value={jobSort} onChange={e => { setJobSort(e.target.value as typeof jobSort); setJobsPage(0) }}>
          <option value="recent">Most recent</option><option value="strategy">Strategy / action</option><option value="status">Status</option>
        </select>
      </label>}
    </div>
    {showJobPicker && jobs.length > 0 && <p className="muted"><a href="#compare-runs" onClick={e => {
      e.preventDefault()
      document.getElementById('compare-runs')?.focus()
    }}>Jump to run comparison</a></p>}
    {!loaded ? <p className="muted" aria-live="polite">Loading jobs…</p> : jobs.length === 0 ? <div className="actions">
      <p className="muted" style={{ margin: 0 }}>No jobs yet. Import a snapshot or run a March pilot backtest.</p>
      {view !== 'Data Manager' && <button type="button" onClick={() => navigate('Data Manager')}>Open Data Manager</button>}
    </div> : <>
      <div className="scroll outcome-scroll"><table className="outcome-table"><thead><tr><th>Action or strategy</th><th className="wide-column">Dates</th><th className="wide-column">Snapshot</th><th className="wide-column">ID</th><th>Status</th></tr></thead><tbody>
        {visibleJobs.map(j => {
          const s = jobSummary(j)
          const st = j.result?.status === 'incomplete' ? 'incomplete' : j.status
          const isCurrent = j.id === active
          return <tr key={j.id} className={isCurrent ? 'selected-trade' : undefined}>
            <td>
              <button type="button" className={isCurrent ? 'pos' : undefined} onClick={() => { navigate('Results & Export', j.id); selectJob(j.id) }}>{s.action}</button>
              <small className="compact-job-id muted"><code>{shortJobId(j.id, jobs)}</code>{s.dates !== '—' && ` · ${s.dates}`}</small>
              <details className="compact-details">
                <summary>Job metadata</summary>
                <dl><dt>Dates</dt><dd>{s.dates}</dd><dt>Snapshot</dt><dd>{s.snap}</dd><dt>Job ID</dt><dd><code>{j.id}</code></dd></dl>
              </details>
            </td>
            <td className="mono nowrap wide-column">{s.dates}</td>
            <td className="mono nowrap wide-column">{s.snap}</td>
            <td className="mono nowrap wide-column" title={j.id}>{shortJobId(j.id, jobs)}</td>
            <td><span className={`badge ${statusTone(st)}`}>{humanStatus(st)}</span></td>
          </tr>
        })}
      </tbody></table></div>
      {jobs.length > JOBS_PAGE_SIZE && <div className="actions">
        <button type="button" disabled={!jobsPage} onClick={() => setJobsPage(p => p - 1)}>Previous jobs</button>
        <span className="muted mono">{intFmt.format(jobsPage * JOBS_PAGE_SIZE + 1)}–{intFmt.format(Math.min((jobsPage + 1) * JOBS_PAGE_SIZE, jobs.length))} of {intFmt.format(jobs.length)}</span>
        <button type="button" disabled={(jobsPage + 1) * JOBS_PAGE_SIZE >= jobs.length} onClick={() => setJobsPage(p => p + 1)}>Next jobs</button>
      </div>}
    </>}
  </section>

  const navGroups: [string, View[]][] = [
    ['Research', ['Backtest Studio', 'Experiments', 'Validation Lab']],
    ['Analysis', ['Results & Export', 'Strategy Comparison']],
    ['Workspace', ['Data Manager', 'Settings']],
  ]

  return <div className={railCollapsed ? 'frame rail-collapsed' : 'frame'}>
    <a className="skip-link" href="#main-content">Skip to main content</a>
    <aside className="sidebar">
      <div className="brand-row">
        <div className="brand-mark" aria-hidden="true">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round"><polygon points="12 3 21 19 3 19" /></svg>
        </div>
        <div className="brand-text" translate="no">
          <strong>PRISM</strong>
          <span>Research Lab</span>
        </div>
      </div>
      <nav id="workspace-navigation" className="sidebar-nav" aria-label="Workspace">
        {navGroups.map(([label, items]) =>
          <div className="navigation-group" key={label} role="group" aria-label={label}>
            <span aria-hidden="true">{label}</span>
            {items.map(v => <button key={v} type="button" className="nav-item" title={railCollapsed ? v : undefined} aria-label={railCollapsed ? v : undefined}
              aria-current={v === view ? 'page' : undefined} onClick={() => navigate(v)}>
              {navIcons[v]}<span className="nav-label">{v}</span>
            </button>)}
          </div>)}
      </nav>
      <div className="sidebar-footer">
        <div className="engine" aria-live="polite" title={ready ? 'Engine connected' : 'Engine offline'}>
          <i className={`engine-dot ${ready ? 'online' : ''}`} aria-hidden="true" />
          <span className="engine-label">{ready ? 'Local API online' : loaded ? 'Engine offline' : 'Connecting…'}</span>
        </div>
        <button className="rail-toggle" type="button" aria-expanded={!railCollapsed} aria-controls="workspace-navigation"
          aria-label={railCollapsed ? 'Expand sidebar' : 'Collapse sidebar'}
          onClick={() => setRailCollapsed(c => !c)}>
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            {railCollapsed ? <path d="M9 6l6 6-6 6" /> : <path d="M15 6l-6 6 6 6" />}
          </svg>
          <span>Collapse</span>
        </button>
      </div>
    </aside>

    <div className="workspace-column">
      <header className="topbar">
        <div className="topbar-title">
          <h1>{view}</h1>
          <div className="breadcrumb">
            <span>{breadcrumbMeta}</span>
            {view === 'Results & Export' && job && <span className={`badge ${statusTone(jobStatus)}`}>{humanStatus(jobStatus)}</span>}
          </div>
        </div>
        <div className="topbar-actions">
          <span className="badge warn">Historical simulation</span>
          {view !== 'Backtest Studio' && <button type="button" onClick={() => navigate('Backtest Studio')}>New backtest</button>}
          {view !== 'Strategy Comparison' && eligibleJobs.length >= 2 && <button type="button" onClick={() => navigate('Strategy Comparison')}>Compare runs</button>}
        </div>
      </header>

      <main ref={destination} id="main-content" tabIndex={-1}>
        {connectionError && <p className="callout error" role="status">Could not refresh research data. Reconnecting automatically…</p>}
        {!formView && notice}
        {view === 'Backtest Studio' && <p className="workspace-intro">Select a strategy and verified NIFTY historical period. Inspect net performance, drawdown, charges, and trade-level candles after replay.</p>}
        {view === 'Experiments' && <p className="workspace-intro">Evaluate parameter grids and 60-month walk-forward splits with closed-trade equity and consistency scoring.</p>}
        {view === 'Results & Export' && needsLinkedJob && !job && <p className="callout" role="status">{linkedJobError || 'Loading saved job…'}</p>}

        {(view === 'Backtest Studio' || view === 'Experiments') && <form className="panel studio-form" onSubmit={launch}>
          <div className="panel-head">
            <h2>{view === 'Experiments' ? 'Experiment configuration' : 'Backtest configuration'}</h2>
            <span className="mono muted" style={{ fontSize: 11 }}>Orders disabled · Live disabled</span>
          </div>
          <div className="fields">
            <label htmlFor="strategy-select">Strategy
              <select id="strategy-select" name="strategy" autoComplete="off" value={id} onChange={e => { setId(e.target.value); setParams({}); setGrid({}); setGridError(''); setSelector('') }} required>
                {!strategies.length && <option value="">Loading strategies…</option>}
                {strategies.map(s => <option key={s.id} value={s.id}>{strategyName(s.id)}</option>)}
              </select>
            </label>
            <label htmlFor="dataset-select"><span id="dataset-label">Historical market data</span>
              <select id="dataset-select" name="dataset" aria-labelledby="dataset-label" aria-describedby={selectedDataset?.terms_id ? "snapshot-terms" : undefined} autoComplete="off" value={dataset} onChange={e => setDataset(e.target.value)} required>
                <option value="">{loaded ? 'Select a snapshot' : 'Loading snapshots…'}</option>
                {datasets.map(d => <option key={d.id} value={d.id}>{datasetLabel(d)}</option>)}
              </select>
              {selectedDataset?.terms_id && <small className="snapshot-terms" id="snapshot-terms">Terms <code>{selectedDataset.terms_id}</code></small>}
            </label>
          </div>
          {loaded && !datasets.length && <p className="muted">Import historical market data to run a backtest. <button type="button" onClick={() => navigate('Data Manager')}>Open Data Manager</button></p>}
          {selectedSignal && <section className="strategy-guide" aria-label="Strategy rules">
            <div><span className="eyebrow">Strategy rules</span><h3>{strategyName(id)}</h3></div>
            <p>NIFTY spot signals · 1-minute bars · Intraday option buys</p>
            <dl>
              <div><dt>Entry signal</dt><dd>{selectedSignal}</dd></div>
              <div><dt>Contract</dt><dd>{selector ? `Choose the strike by ${selectorLabels[selector].toLowerCase()}.` : 'Nearest verified expiry at the strategy’s default strike.'}</dd></div>
              <div><dt>Exit</dt><dd>Option stop, profit target, risk limit or scheduled square-off.</dd></div>
            </dl>
          </section>}
          {dates}
          {forwardDatesInvalid && <p id="forward-history-inline" className="callout error" role="alert">
            Walk-forward requires exactly 60 full calendar months (first day to last day of final month). This snapshot has {selectedDataset?.months.length ?? 0} imported months.
          </p>}
          {specialError && <p className="callout error" role="alert">{specialError}</p>}
          <details>
            <summary>Special sessions (excluded by default{special.length ? ` · ${special.length} added` : ''})</summary>
            <p className="muted">Add an exchange-verified special session and enter its cutoffs in IST.</p>
            {special.map((session, i) => <fieldset className="session-fields" key={session.id}>
              <legend>Special session {i + 1}</legend>
              <div className="fields">
                <label>Date<input type="date" value={session.date} required onChange={e => {
                  setSpecial(special.map(row => row.id === session.id ? { ...row, date: e.target.value } : row))
                  setSpecialError('')
                }} /></label>
                {Object.entries(cutoffFields).map(([field, label]) => {
                  const key = field as keyof Cutoffs
                  return <label key={key}>{label}<input type="time" value={session[key]} required
                    onChange={e => setSpecial(special.map(row => row.id === session.id ? { ...row, [key]: e.target.value } : row))} /></label>
                })}
              </div>
              <button type="button" onClick={() => { setSpecial(special.filter(row => row.id !== session.id)); setSpecialError('') }}>Remove session {i + 1}</button>
            </fieldset>)}
            <button type="button" disabled={special.length >= 64} onClick={() => setSpecial([
              ...special, { id: nextSessionId.current++, date: '', entry_until: '', exit_at: '', square_off_cutoff: '' },
            ])}>Add special session</button>
          </details>
          <div className="param-slot">
            {selected ? <div className="fields">
              {Object.entries(selected.parameters).map(([k, v]) => <label key={k} htmlFor={`param-${k}`}><span id={`param-label-${k}`}>{parameterLabel(k)}</span>
                <input id={`param-${k}`} name={`param_${k}`} aria-labelledby={`param-label-${k}`} aria-describedby={parameterHelp[k] ? `param-help-${k}` : undefined} type="number" step="any" autoComplete="off" value={params[k] ?? String(v)} onChange={e => setParams({ ...params, [k]: e.target.value })} />
                {parameterHelp[k] && <small className="muted" id={`param-help-${k}`}>{parameterHelp[k]}</small>}
              </label>)}
            </div> : !loaded ? <p className="muted" aria-live="polite">Loading strategy parameters…</p> : null}
          </div>
          {selected?.kind === 'python' && <details className="advanced-settings"><summary>Advanced strike selection</summary>
            <label htmlFor="strike-selector">Strike selection
              <select id="strike-selector" name="selector" autoComplete="off" value={selector} onChange={e => { setSelector(e.target.value); setTarget(e.target.value.includes('delta') ? '0.5' : '100') }}>
                <option value="">Use the strategy’s default strike</option>
                <option value="premium">Target premium (research only)</option>
                <option value="calculated_delta">Calculated delta (research only)</option>
                <option value="recorded_delta">Recorded delta (research only)</option>
              </select>
            </label>
            {selector && <div className="fields">
              <label htmlFor="selector-target">{selector === 'premium' ? 'Target premium (₹)' : 'Delta magnitude (0–1)'}<input id="selector-target" name="selector_target" type="number" step="any" min={selector === 'premium' ? '0.01' : '0.0001'} max={selector === 'premium' ? undefined : 1} required autoComplete="off" value={target} onChange={e => setTarget(e.target.value)} /></label>
              <label htmlFor="selector-band">Strike band ±<input id="selector-band" name="selector_band" type="number" min="0" max="10" step={1} required autoComplete="off" value={strikeBand} onChange={e => setStrikeBand(e.target.value)} /></label>
              {selector === 'calculated_delta' && <label htmlFor="selector-rate">Annual rate (decimal)<input id="selector-rate" name="selector_rate" type="number" step="0.001" min={-1} max={1} required autoComplete="off" value={rate} onChange={e => setRate(e.target.value)} /></label>}
            </div>}
          </details>}
          {view === 'Experiments' && <>
            {selected && Object.keys(selected.parameters).length > 0 && <fieldset className="session-fields">
              <legend>Parameter grid</legend>
              <p className="muted" id="grid-help">Enter comma-separated values to test, or leave blank to keep the base value above.</p>
              <p className="mono" aria-live="polite">{plural(Object.keys(selected.parameters).reduce((count, key) =>
                count * Math.max(1, (grid[key] ?? '').split(',').filter(item => item.trim()).length), 1), 'configuration', 'configurations')}</p>
              <div className="fields">
                {Object.keys(selected.parameters).map(key => <label key={key} htmlFor={`grid-${key}`}>
                  {parameterLabel(key)} values
                  <input id={`grid-${key}`} aria-describedby="grid-help" value={grid[key] ?? ''} onChange={e => {
                    setGrid({ ...grid, [key]: e.target.value }); setGridError('')
                  }} />
                </label>)}
              </div>
            </fieldset>}
            {gridError && <p className="field-error" role="alert">{gridError}</p>}
            <details className="advanced-settings"><summary>Advanced scoring and walk-forward</summary>
              <p className="muted">Weights set how much each metric influences the ranking. Trade count and drawdown are eligibility limits.</p>
              <div className="fields">
                {Object.entries(weights).map(([k, v]) => <label key={k} htmlFor={`weight-${k}`}>{weightLabels[k]} weight
                  <input id={`weight-${k}`} name={`weight_${k}`} type="number" min={0} step="any" required autoComplete="off" value={v} onChange={e => setWeights({ ...weights, [k]: e.target.value })} />
                </label>)}
              </div>
              <div className="fields">
                <label htmlFor="min-trades">Minimum trades<input id="min-trades" name="minimum_trades" type="number" min={1} step={1} required autoComplete="off" value={minimum} onChange={e => setMinimum(e.target.value)} /></label>
                <label htmlFor="max-drawdown">Maximum drawdown (%)<input id="max-drawdown" name="maximum_drawdown" type="number" min="0.01" max={100} step="any" required autoComplete="off" value={maximum} onChange={e => setMaximum(e.target.value)} /></label>
              </div>
              <label className="check" htmlFor="walk-forward"><input id="walk-forward" name="walk_forward" type="checkbox" checked={forward} aria-describedby={forward ? "forward-history" : undefined} onChange={e => setForward(e.target.checked)} /><span>Walk-forward over 60 full calendar months</span></label>
              {forward && !forwardDatesInvalid && <p id="forward-history" className={coveredMonths < 60 ? 'callout warn' : 'muted'}>
                This snapshot includes {coveredMonths} of the 60 requested months. Imported months can still contain gaps.
              </p>}
              {forward && <p className="muted" id="holdout-help">The final year stays sealed. Review the experiment in Validation Lab before opening it.</p>}
            </details>
          </>}
          {notice}
          {forwardDatesInvalid && <p className="field-error" role="status">Walk-forward date range must span exactly 60 full calendar months.</p>}
          <div className="actions">
            <button className="primary" type="submit" disabled={!ready || busy || !dataset || !id || forwardDatesInvalid}>
              {busyAction === 'backtest' || busyAction === 'experiment' ? 'Starting…' : view === 'Experiments' ? 'Run experiment' : 'Run backtest'}
            </button>
          </div>
        </form>}

        {view === 'Data Manager' && <div className="grid">
          <section className="panel">
            <div className="panel-head">
              <h2>Historical snapshots</h2>
              <button type="button" disabled={busy || !ready} onClick={() => void submit('import', '/datasets/import', {}, false)}>
                {busyAction === 'import' ? 'Importing…' : 'Import local cache'}
              </button>
            </div>
            <p className="muted">Immutable content-addressed snapshots of NIFTY spot and option candles (opened read-only from the local cache).</p>
            <ul className="dataset-list">
              {loaded && !datasets.length && <li className="muted">No snapshots imported yet.</li>}
              {datasets.map(d => <li key={d.id}>
                <div className="actions" style={{ margin: '0 0 4px' }}><code title={d.id}>{d.id.slice(0, 12)}</code> {d.repaired && <span className="badge ok">Repaired snapshot</span>} {d.terms_id && <span className="muted">terms <code translate="no">{d.terms_id}</code></span>}</div>
                <div className="mono" style={{ fontSize: 12 }}>{formatMonths(d.months)}</div>
                {d.months.length > 3 && <details><summary>Show all {d.months.length} months</summary><p className="muted mono">{d.months.join(', ')}</p></details>}
                {d.imported && <details><summary>Imported rows by month</summary><ul>
                  {Object.entries(d.imported).map(([table, ms]) => <li key={table}>{table === 'index_1m' ? 'Spot' : 'Options'}: {ms.map(m => `${m.month} (${intFmt.format(m.rows)})`).join(', ')}</li>)}
                </ul></details>}
              </li>)}
            </ul>
          </section>
          <form className="panel" onSubmit={runPreview}>
            <h2>Historical downloads</h2>
            {dates}
            <label htmlFor="dl-band">Strike band ±<input id="dl-band" name="band" type="number" min="0" max="10" step={1} required autoComplete="off" value={band} onChange={e => { setBand(e.target.value); setPreview(undefined) }} /></label>
            <div className="actions">
              <button type="submit" disabled={!ready || busy}>{busyAction === 'preview' ? 'Estimating…' : 'Estimate requests'}</button>
              {estimate && <button type="button" className="primary" disabled={busy} onClick={() => void submit('download', '/downloads', downloadSpec)}>
                {busyAction === 'download' ? 'Starting…' : (estimate.pending_requests < estimate.planned_requests ? 'Resume download' : 'Start download')}
              </button>}
            </div>
            <p className="muted">Run vendor downloads outside NSE market hours (08:55–16:00 IST Mon–Fri). Daily Dhan Data API limit is 100,000 requests.</p>
            {estimate && <p className="mono" aria-live="polite">{intFmt.format(estimate.pending_requests)} of {intFmt.format(estimate.planned_requests)} requests pending across {plural(estimate.windows, 'batch', 'batches')} before retries.{!estimate.cache_checked && ' Cache unavailable during estimate.'}</p>}
          </form>
        </div>}

        {showJobPicker && recentJobs}

        {view === 'Results & Export' && job && (() => {
          const diagnostics: DiagnosticItem[] = []
          for (const [name, value] of evidence) {
            for (const raw of value.decision_reasons) {
              const code = raw.startsWith('insufficient_trades:') ? 'UNDERPOWERED'
                : raw.toLowerCase().includes('holdout') ? 'HOLDOUT'
                : raw.toLowerCase().includes('stress') ? 'STRESS'
                : value.decision_status === 'INCONCLUSIVE' ? 'INCONCLUSIVE'
                : statusTone(value.decision_status) === 'bad' ? 'REJECTED' : 'CHECK'
              const label = evidence.length > 1 ? `${name}: ${humanReason(raw)}` : humanReason(raw)
              diagnostics.push({ code, tone: statusTone(value.decision_status) === 'bad' ? 'bad' : 'warn', message: label })
            }
          }
          if (hasGaps && readiness) {
            const passed = readiness.candidate_windows.status === 'ready'
              ? `Required windows passed (${intFmt.format(readiness.candidate_windows.ready ?? 0)}/${intFmt.format(readiness.candidate_windows.total ?? 0)})`
              : ''
            const slots = typeof readiness.missing_slots === 'number' && readiness.missing_slots > 0
              ? `${plural(readiness.missing_slots, 'full-day option slot', 'full-day option slots')} incomplete`
              : ''
            const mins = readiness.raw_option_gaps && readiness.raw_option_gaps.series_with_minute_gaps > 0
              ? `${plural(readiness.raw_option_gaps.total_missing_minutes ?? 0, 'missing minute bar', 'missing minute bars')} across ${intFmt.format(readiness.raw_option_gaps.series_with_minute_gaps)} series`
              : ''
            diagnostics.push({ code: 'DATA GAP', tone: 'warn', message: [passed, slots, mins].filter(Boolean).join(' · ') || 'Missing raw option bars detected.' })
          }
          for (const w of yamlComparison?.warnings ?? []) {
            diagnostics.push({ code: 'WARNING', tone: 'warn', message: humanReason(w) })
          }
          const winRateFallback = isFiniteNum(performance?.win_rate) ? performance!.win_rate : (equity.length ? (100 * wins) / equity.length : null)
          return <>
          {isFiniteNum(netPnl) && <RichKpiStrip
            netPnl={netPnl}
            capital={effectiveCapital}
            slippage={effectiveSlippage}
            closedDrawdownPct={closedDrawdown}
            closedDrawdownRupees={closedDrawdownRupees}
            tradeCount={tradeCount}
            winRateFallback={winRateFallback}
            profitFactorFallback={isFiniteNum(performance?.profit_factor) ? performance!.profit_factor : null}
            sparklineValues={sparklineValues}
            analytics={analytics}
          />}

          <RunDiagnosticsStrip items={diagnostics} />

          <div className={equity.length ? 'analytics-grid' : ''}>
            {equity.length > 0 && <section className="panel">
              <Equity points={equity} capital={effectiveCapital} maxDd={analytics?.max_closed_drawdown} />
            </section>}
            <section className="panel">
              <div className="panel-head">
                <h2>{savedStrategy ? `${strategyName(savedStrategy)}${job.operation === 'experiment' ? ' experiment' : ''}` : 'Run summary'}</h2>
                <code className="muted" title={job.id}>{job.id.slice(0, 8)}</code>
              </div>
              {savedStrategy && <p className="muted" style={{ fontSize: 12 }}>Settings · {runConfiguration(runSpec)}</p>}
              {['queued', 'running'].includes(job.status) && job.progress && <p className="muted mono" aria-live="polite">{job.progress}</p>}
              {evidence.map(([name, value]) => <div className="evidence-verdict" key={name}>
                <strong>Research verdict · {humanStatus(value.decision_status)}{evidence.length > 1 ? ` · ${name}` : ''}</strong>
                {value.decision_reasons.length > 0 && <p className="muted">{value.decision_reasons.map(humanReason).join(' · ')}</p>}
              </div>)}
              <div className="actions">
                {job.status === 'complete' && ['backtest', 'experiment'].includes(job.operation) &&
                  <button type="button" onClick={() => navigate('Validation Lab', job.id)}>Open Validation Lab</button>}
                {job.status === 'complete' && job.result?.status === 'complete' && run &&
                  <button type="button" onClick={() => { setCompareIds([run]); setComparison(null); navigate('Strategy Comparison') }}>Compare this run</button>}
                {job.operation === 'download' && ['interrupted', 'cancelled', 'failed'].includes(job.status) &&
                  <button type="button" onClick={() => void submit('resume', `/jobs/${encodeURIComponent(job.id)}/resume`, {})}>Resume download</button>}
                {['queued', 'running'].includes(job.status) &&
                  <button type="button" onClick={() => request(`/jobs/${encodeURIComponent(job.id)}/cancel`, {}).catch(e => setError(e.message))}>Stop after batch</button>}
              </div>
              {readiness && <details className="advanced-settings"><summary>Data quality and replay checks</summary>
                <dl className="summary-grid">
                  <div><dt>Imported months</dt><dd>{formatMonths(readiness.imported.matching_months)}</dd></div>
                  <div><dt>Required windows</dt><dd>{readiness.candidate_windows.status === 'not_evaluated' ? 'Python replay' : readiness.candidate_windows.status === 'no_candidates' ? '0 candidates' : `${intFmt.format(readiness.candidate_windows.ready ?? 0)} of ${intFmt.format(readiness.candidate_windows.total ?? 0)} ready`}</dd></div>
                  <div><dt>Preparation</dt><dd>{humanStatus(readiness.preparation)}</dd></div>
                  <div><dt>Replay</dt><dd>{humanStatus(readiness.replay)}</dd></div>
                  {typeof readiness.missing_slots === 'number' && <div><dt>Incomplete slots</dt><dd>{intFmt.format(readiness.missing_slots)}</dd></div>}
                  {readiness.raw_option_gaps && <div><dt>Raw series with gaps</dt><dd>{intFmt.format(readiness.raw_option_gaps.series_with_minute_gaps)} / {intFmt.format(readiness.raw_option_gaps.series_checked)}</dd></div>}
                </dl>
                {readiness.imported.matching_months.length > 3 && <details><summary>Show all {readiness.imported.matching_months.length} months</summary><p className="muted mono">{readiness.imported.matching_months.join(', ')}</p></details>}
                {readiness.raw_option_gaps && readiness.raw_option_gaps.series_with_minute_gaps > 0 && <GapTable gaps={readiness.raw_option_gaps} />}
              </details>}
              {evidence.some(([, value]) => value.performance) && <details className="advanced-settings">
                <summary>Charges and intratrade risk</summary>
                {evidence.map(([name, value]) => value.performance && <dl key={name} className="summary-grid">
                  <div><dt>Gross P&amp;L</dt><dd>{fmtRupee(value.performance.gross_pnl)}</dd></div>
                  <div><dt>Charges</dt><dd>{fmtRupee(value.performance.total_charges)}</dd></div>
                  <div><dt>Mark-to-market DD</dt><dd>{formatDrawdownPct(value.risk?.max_drawdown_pct)}</dd></div>
                </dl>)}
              </details>}
              {run && <details className="advanced-settings">
                <summary>Export to OpenAlgo Analyzer</summary>
                {researchOnly ? <p className="muted">The selected strike or session rules are research only and cannot be exported to OpenAlgo.</p>
                  : job.result?.status !== 'complete' ? <p className="muted">Export requires a completed run with full replay evidence.</p>
                    : <>
                      <p className="muted" id="analyzer-help">Log-only Analyzer export keeps orders and live mode disabled.</p>
                      <button type="button" aria-describedby="analyzer-help" disabled={busy} onClick={() => void submit('export', '/exports', { run })}>
                        {busyAction === 'export' ? 'Preparing…' : 'Prepare Analyzer export'}
                      </button>
                    </>}
              </details>}
              {typeof job.result?.export === 'string' && exportSafe && <div className="actions">
                <button type="button" className="primary" onClick={() => void downloadExportScript(String(job.result?.export))}>Download Python strategy</button>
                <span className="muted" style={{ fontSize: 12 }}>Orders disabled · Live disabled (checksum verified server-side)</span>
              </div>}
              {downloadCoverage && <><p className="mono">{intFmt.format(downloadCoverage.series_with_minute_gaps)} of {intFmt.format(downloadCoverage.series_checked)} downloaded series windows have minute gaps.</p><GapTable gaps={downloadCoverage} /></>}
              {typeof job.result?.error === 'string' && <pre className="callout error">{job.result.error}</pre>}
              {job.error && <p className="callout error">{job.error}</p>}
              {!!yamlComparison?.warnings?.length && <p className="callout warn">{yamlComparison.warnings.map(humanReason).join(' · ')}</p>}
            </section>
          </div>

          {analytics && (analytics.daily.length > 0 || analytics.expected_sessions.length > 0) && <section className="panel">
            <DailyCalendarHeatmap daily={analytics.daily} expectedSessions={analytics.expected_sessions} />
          </section>}

          {analytics && analytics.trades > 0 && <div className="grid" style={{ marginBottom: 16 }}>
            <section className="panel" style={{ marginBottom: 0 }}>
              <SideBreakdownTable breakdown={analytics.breakdown} />
            </section>
            <section className="panel" style={{ marginBottom: 0 }}>
              <TimeOfDayScatter trades={analytics.time_of_day} />
            </section>
          </div>}

          {(expRanked || expExcluded || expFolds) && <section className="panel">
            {expRanked && <>
              <p className="muted">Drawdown uses balances after trades close. Profit factor divides total gains by total losses after charges.</p>
              {expRanked.length === 0 && <p className="callout warn">No tested settings met the scoring requirements. Review the excluded variants below.</p>}
              <ParameterGrid key={job.id} rows={expRanked.map(row => ({ parameters: row.parameters, pnl: row.net_pnl }))} />
              <VariantTable title="Ranked variants" rows={expRanked} />
            </>}
            {expExcluded && <VariantTable title="Excluded variants" rows={expExcluded} />}
            {expFolds && <>
              <h3>Walk-forward folds</h3>
              <div className="scroll"><table><thead><tr><th className="num">Fold</th><th>Test window</th><th>Status</th><th className="num">Opening cash</th><th className="num">Closing cash</th><th className="num">Trades</th><th className="num">Net P&amp;L</th><th>Note</th></tr></thead><tbody>
                {expFolds.map((f, i) => <tr key={i}><td className="num">{i + 1}</td><td className="mono">{f.test_start} to {f.test_end}</td><td><span className={`badge ${statusTone(f.status)}`}>{humanStatus(f.status)}</span></td><td className="num">{fmtRupee(f.opening_cash)}</td><td className="num">{f.closing_cash !== undefined ? fmtRupee(f.closing_cash) : '—'}</td><td className="num">{f.test ? intFmt.format(f.test.trades) : '—'}</td><td className={`num ${f.test ? (f.test.net_pnl >= 0 ? 'pos' : 'neg') : ''}`}>{f.test ? fmtRupee(f.test.net_pnl) : '—'}</td><td className="wrap">{f.reason ? humanReason(f.reason) : '—'}</td></tr>)}
              </tbody></table></div>
              <p className="muted mono">Final holdout: {typeof expHoldout === 'string' ? expHoldout : expHoldout ? `${fmtRupee(expHoldout.net_pnl)} across ${plural(expHoldout.trades, 'trade', 'trades')} (${expHoldout.verified ? 'verified' : 'incomplete'})` : '—'}</p>
              {expFinal && <><VariantTable title="Final training ranked" rows={expFinal.ranked} /><VariantTable title="Final training excluded" rows={expFinal.excluded} /></>}
            </>}
          </section>}

          {trades.length > 0 && <section className="panel">
            <div className="panel-head">
              <h2>Trade log &amp; execution analysis</h2>
              <span className="muted mono" style={{ fontSize: 12 }}>{intFmt.format(total)} closed {total === 1 ? 'trade' : 'trades'}</span>
            </div>
            <div className="scroll outcome-scroll"><table className="outcome-table"><thead><tr>
              <th>Contract</th><th className="wide-column">Side</th>{([['entry_ts', 'Time (IST)'], ['entry_price', 'Entry'], ['exit_price', 'Exit']] as const).map(([key, label]) =>
                <th key={key} className="num wide-column" aria-sort={tradeSort?.key === key ? (tradeSort.descending ? 'descending' : 'ascending') : 'none'}>
                  <button className="table-sort" type="button" onClick={() => { setTradeSort({ key, descending: tradeSort?.key === key && !tradeSort.descending }); setOffset(0); clearTrade() }}>{label}</button>
                </th>)}<th className="num wide-column">Held</th><th className="wide-column">Reason</th><th className="num" aria-sort={tradeSort?.key === 'net_pnl' ? (tradeSort.descending ? 'descending' : 'ascending') : 'none'}>
                <button className="table-sort" type="button" onClick={() => { setTradeSort({ key: 'net_pnl', descending: tradeSort?.key !== 'net_pnl' || !tradeSort.descending }); setOffset(0); clearTrade() }}>Net P&amp;L</button>
              </th>
            </tr></thead><tbody>
                {trades.map((t, i) => {
                  const index = Number(t.source_index ?? offset + i)
                  const isSelected = index === tradeIndex
                  const time = `${formatTs(t.entry_ts)}–${formatTs(t.exit_ts)}`
                  const tradeNet = Number(t.net_pnl)
                  const side = tradeSide(t).toUpperCase()
                  const held = formatHoldSeconds(t.entry_ts, t.exit_ts)
                  return <tr key={index} className={isSelected ? 'selected-trade' : undefined}>
                    <td>
                      <button type="button" id={`trade-${index}`} className="contract-btn" aria-pressed={isSelected}
                        aria-label={`${contractLabel(t)}, entry ${formatTs(t.entry_ts)} IST, trade ${index + 1}`}
                        onClick={() => {
                          if (isSelected) tradeHeading.current?.focus()
                          else { setTrade(t); setTradeIndex(index) }
                        }}>{contractLabel(t)}<small>{formatDateShort(t.entry_ts)} · {formatTs(t.entry_ts)} IST</small></button>
                      <details className="compact-details">
                        <summary>Trade prices and exit</summary>
                        <dl><dt>Session (IST)</dt><dd>{formatDateShort(t.entry_ts)} · {time}</dd><dt>Held</dt><dd>{held}</dd><dt>Entry</dt><dd>{formatPrice(t.entry_price)}</dd>
                          <dt>Exit</dt><dd>{formatPrice(t.exit_price)}</dd><dt>Reason</dt><dd>{tradeReason(t)}</dd></dl>
                      </details>
                    </td>
                    <td className="wide-column">{side ? <span className={`badge ${side === 'CE' || side === 'LONG' ? 'side-ce' : side === 'PE' || side === 'SHORT' ? 'side-pe' : ''}`}>{side}</span> : '—'}</td>
                    <td className="num wide-column">{time}</td>
                    <td className="num wide-column">{formatPrice(t.entry_price)}</td>
                    <td className="num wide-column">{formatPrice(t.exit_price)}</td>
                    <td className="num mono wide-column">{held}</td>
                    <td className="wrap wide-column">{tradeReason(t)}</td>
                    <td className={`num ${Number.isFinite(tradeNet) ? (tradeNet >= 0 ? 'pos' : 'neg') : ''}`}>{Number.isFinite(tradeNet) ? rupee.format(tradeNet) : 'n/a'}</td>
                  </tr>
                })}
              </tbody></table></div>
            <div className="actions">
              <button type="button" disabled={!offset} onClick={() => page(offset - 100)}>Previous page</button>
              <span className="muted mono">{intFmt.format(offset + 1)}–{intFmt.format(offset + trades.length)} of {intFmt.format(total)}</span>
              <button type="button" disabled={offset + trades.length >= total} onClick={() => page(offset + 100)}>Next page</button>
            </div>
            {trade && <div className="metric-block">
              <div className="panel-head">
                <h3 ref={tradeHeading} tabIndex={-1} style={{ margin: 0 }}>Selected trade · {contractLabel(trade)}</h3>
                <a href={`#trade-${tradeIndex}`} onClick={e => {
                  e.preventDefault()
                  document.getElementById(`trade-${tradeIndex}`)?.focus()
                }}>Back to selected row</a>
              </div>
              <dl className="trade-explanation">
                <div><dt>Why it entered</dt><dd>{tradeSignal ?? 'This strategy has no entry explanation in Prism.'}</dd>
                  {trade.decision_ts ? <dd className="muted mono" style={{ fontSize: 12 }}>Signal bar · {formatDateShort(trade.decision_ts)} at {formatTs(trade.decision_ts)} IST</dd> : null}</div>
                <div><dt>Why it exited</dt><dd>{tradeReason(trade)}</dd></div>
              </dl>
              <dl className="summary-grid">
                <div><dt>Trading date (IST)</dt><dd>{formatDateShort(trade.entry_ts)}</dd></div>
                <div><dt>Entry / Exit IST</dt><dd>{formatTs(trade.entry_ts)} / {formatTs(trade.exit_ts)}</dd></div>
                <div><dt>Entry / Exit price</dt><dd>{formatPrice(trade.entry_price)} / {formatPrice(trade.exit_price)}</dd></div>
                <div><dt>Quantity</dt><dd>{Number.isFinite(Number(trade.qty)) ? intFmt.format(Number(trade.qty)) : 'n/a'}</dd></div>
                <div><dt>Gross / Costs / Net</dt><dd>{fmtRupee(Number(trade.gross_pnl))} / {fmtRupee(Number(trade.cost ?? trade.costs ?? 0))} / {fmtRupee(Number(trade.net_pnl))}</dd></div>
              </dl>
            </div>}
            {trade && tape && <div className="grid">
              <Candles key={`spot:${tradeIndex}:${tape.entry_ts}:${tape.exit_ts}`} signal={Number(trade.decision_ts) || undefined} bars={tape.spot} title="NIFTY spot" tape={tape} />
              <Candles key={`opt:${tradeIndex}:${tape.entry_ts}:${tape.exit_ts}`} signal={Number(trade.decision_ts) || undefined} bars={tape.option} title="Fixed option contract" tape={tape} />
            </div>}
            {trade && <details><summary>Raw trade record (JSON)</summary><pre aria-label="Selected trade">{JSON.stringify(trade, null, 2)}</pre></details>}
          </section>}

          {job.result && <details><summary>Raw run evidence and metrics (JSON)</summary><pre>{JSON.stringify(job.result, null, 2)}</pre></details>}
        </>})()}

        {(view === 'Results & Export' || view === 'Strategy Comparison') && <section className="panel">
          <div className="panel-head">
            <h2 id="compare-runs" tabIndex={-1}>Compare completed runs</h2>
            {compareIds.length > 0 && <span className="badge ok">{compareIds.length} selected</span>}
          </div>
          <p className="muted comparison-help">Select 2–10 runs sharing the same snapshot, dates, session cutoffs, engine, capital, and slippage.</p>
          {!eligibleJobs.length && <p className="muted">No completed runs are available for comparison.</p>}
          {eligibleJobs.map(j => {
            const rid = String(j.result?.run)
            const checked = compareIds.includes(rid)
            const blocked = comparisonBlocked(j)
            const sum = jobSummary(j)
            return <label key={j.id} className="check" htmlFor={`cmp-${rid}`}>
              <input id={`cmp-${rid}`} name={`compare_${rid}`} type="checkbox" checked={checked} disabled={busy || (!checked && (!!blocked || compareIds.length >= 10))} onChange={e => {
                setComparison(null); setError('')
                if (!e.target.checked && compareIds.length === 1) setComparisonSettings(undefined)
                setCompareIds(e.target.checked ? [...compareIds, rid] : compareIds.filter(x => x !== rid))
              }} />
              <span>{sum.action} ({sum.dates}, snapshot <code translate="no">{sum.snap}</code>) · <code title={rid}>{shortJobId(rid, jobs)}</code>
                <small className="comparison-config">{runConfiguration(j.request)}</small>
                {blocked && <small className="comparison-config comparison-reason">{blocked}</small>}
              </span>
            </label>
          })}
          <div className="actions">
            <button type="button" className="primary" disabled={compareIds.length < 2 || busy || compareIds.some(rid => {
              const candidate = eligibleJobs.find(j => j.result?.run === rid)
              return !candidate || !!comparisonBlocked(candidate)
            })} onClick={() => {
              setComparison(null); setError(''); setBusyAction('compare')
              request<ComparisonItem[]>('/comparisons', compareIds).then(setComparison).catch(e => setError(e.message)).finally(() => setBusyAction(''))
            }}>{busyAction === 'compare' ? 'Comparing…' : 'Compare selected runs'}</button>
            {compareIds.length > 0 && <button type="button" disabled={busy} onClick={() => {
              setCompareIds([]); setComparison(null); setComparisonSettings(undefined)
            }}>Clear selection</button>}
          </div>
          {comparison !== null && <>
            <ComparisonChart items={comparison} />
            <div className="panel-head">
              {comparison[0]?.capital !== undefined && comparison[0]?.slippage_ticks !== undefined
                ? <p className="muted mono" style={{ margin: 0, fontSize: 12 }}>Shared basis: capital {rupee.format(comparison[0].capital)}, slippage {plural(comparison[0].slippage_ticks, 'tick', 'ticks')}</p>
                : <span />}
              <label className="sort-inline" htmlFor="comparison-sort">Sort
                <select id="comparison-sort" name="comparison_sort" value={comparisonSort} onChange={e => setComparisonSort(e.target.value as typeof comparisonSort)}>
                  <option value="chosen">Selection order</option><option value="net">Highest net P&amp;L</option>
                </select>
              </label>
            </div>
            <div className="scroll"><table><thead><tr><th>Run ID</th><th>Strategy</th><th className="num">Trades</th><th className="num">Net P&amp;L</th><th className="num">Return</th><th className="num">MTM drawdown</th><th className="num">Profit factor</th><th>Status and notes</th></tr></thead><tbody>
              {comparison.map((item, idx) => {
                const yamlMap = item.comparison.strategies as Record<string, YamlStrategySummary> | undefined
                const yamlRep = yamlMap ? yamlMap[item.strategy] ?? Object.values(yamlMap)[0] : undefined
                const net = yamlRep ? yamlRep.performance?.net_pnl : item.comparison.net_pnl as number | undefined
                const count = yamlRep ? yamlRep.performance?.trade_count : item.comparison.trades as number | undefined
                const validNet = isFiniteNum(net)
                const note = yamlRep
                  ? `${humanStatus(yamlRep.decision_status)}${yamlRep.decision_reasons.length ? ': ' + yamlRep.decision_reasons.map(humanReason).join('; ') : ''}`
                  : (item.comparison.warnings as string[] | undefined)?.join('; ') || 'Python replay complete'
                return {
                  idx, validNet, net: validNet ? net : 0, node: <tr key={item.id}><td className="mono">{item.id.slice(0, 8)}</td>
                    <td className="wrap">{strategyName(item.strategy)}</td><td className="num">{isFiniteNum(count) ? intFmt.format(count) : '—'}</td>
                    <td className={`num ${validNet ? (net >= 0 ? 'pos' : 'neg') : ''}`}>{validNet ? rupee.format(net) : '—'}</td>
                    <td className="num">{validNet && isFiniteNum(item.capital) && item.capital > 0 ? (100 * net / item.capital).toFixed(2) + '%' : '—'}</td>
                    <td className="num neg">{formatDrawdownPct(yamlRep?.risk?.max_drawdown_pct)}</td>
                    <td className="num">{fmtPF(yamlRep?.performance?.profit_factor)}</td><td className="wrap">{note}</td></tr>
                }
              }).sort((a, b) => {
                if (comparisonSort !== 'net') return a.idx - b.idx
                if (a.validNet !== b.validNet) return a.validNet ? -1 : 1
                return a.validNet ? b.net - a.net : a.idx - b.idx
              }).map(row => row.node)}
            </tbody></table></div>
            <details><summary>Raw comparison (JSON)</summary><pre>{JSON.stringify(comparison, null, 2)}</pre></details>
          </>}
        </section>}

        {view === 'Validation Lab' && <ValidationLab jobs={jobs} initial={active} />}
        {view === 'Settings' && <ValidationSettings />}
        {!showJobPicker && ['Backtest Studio', 'Data Manager', 'Experiments', 'Results & Export'].includes(view) && recentJobs}
      </main>

      <footer className="statusbar">
        <div className="status-group">
          <span className="status-item"><i className={`engine-dot ${ready ? 'online' : ''}`} aria-hidden="true" />API {ready ? '127.0.0.1 online' : loaded ? 'offline' : 'connecting'}</span>
          <span className="status-item">Historical simulation</span>
          <span className="status-item">Orders disabled · Live disabled</span>
        </div>
        <div className="status-group">
          {selectedDataset && <span className="status-item">Snapshot {selectedDataset.id.slice(0, 10)}</span>}
          <span className="status-item">{jobs.length} loaded jobs</span>
        </div>
      </footer>
    </div>
  </div>
}

createRoot(document.getElementById('root')!).render(<App />)
