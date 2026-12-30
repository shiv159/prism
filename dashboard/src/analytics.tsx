import { useState } from 'react'
import { Chart, Sparkline, chartAxisLine, chartBase, chartPalette, chartSplitLine, chartText, chartTooltip } from './chart'

export type BucketStats = {
  trades: number
  wins: number
  losses: number
  net_pnl: number
  gross_pnl: number
  total_cost: number
  win_rate: number | null
  profit_factor: number | null
  expectancy: number | null
  avg_win: number | null
  avg_loss: number | null
  median_win: number | null
  median_loss: number | null
  win_loss_ratio: number | null
  max_win_streak: number
  max_loss_streak: number
  avg_hold_minutes: number | null
  median_hold_minutes: number | null
}

export type DailyEntry = { date: string, net_pnl: number, trades: number, wins: number, losses: number }
export type TimeOfDayTrade = {
  entry_minute: number
  entry_label: string
  date: string
  opt_type: string
  net_pnl: number
  held_minutes: number
  exit_reason: string
}

export type RunAnalytics = BucketStats & {
  day_win_rate: number | null
  winning_days: number
  losing_days: number
  flat_days: number
  daily: DailyEntry[]
  expected_sessions: string[]
  breakdown: { all: BucketStats, ce: BucketStats, pe: BucketStats }
  time_of_day: TimeOfDayTrade[]
  max_closed_drawdown: {
    pct: number | null
    rupees: number
    peak_ts: number | null
    trough_ts: number | null
    trough_pnl: number
    pct_peak_ts?: number | null
    pct_trough_ts?: number | null
  }
}

export type DiagnosticItem = { code: string, tone: 'warn' | 'bad', message: string }

const rupee = new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', maximumFractionDigits: 2 })
const compactInr = new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', notation: 'compact', maximumFractionDigits: 1 })
const intFmt = new Intl.NumberFormat('en-IN')
const pctFmt = new Intl.NumberFormat('en-IN', { maximumFractionDigits: 2 })
const isNum = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v)

export function formatHoldMinutes(minutes: number | null | undefined): string {
  if (!isNum(minutes)) return '—'
  if (minutes < 1) return '<1m'
  const rounded = Math.round(minutes)
  if (rounded < 60) return `${rounded}m`
  const h = Math.floor(rounded / 60)
  const m = rounded % 60
  return m ? `${h}h ${String(m).padStart(2, '0')}m` : `${h}h`
}

export function formatHoldSeconds(entryTs: unknown, exitTs: unknown): string {
  const a = Number(entryTs), b = Number(exitTs)
  if (!Number.isFinite(a) || !Number.isFinite(b) || b < a) return '—'
  return formatHoldMinutes((b - a) / 60)
}

function fmtSignedCompact(value: number): string {
  const sign = value > 0 ? '+' : value < 0 ? '−' : ''
  return `${sign}${compactInr.format(Math.abs(value))}`
}

function weekdayIndex(iso: string): number {
  const [y, m, d] = iso.split('-').map(Number)
  const dt = new Date(Date.UTC(y, m - 1, d))
  const day = dt.getUTCDay()
  return day === 0 ? 6 : day - 1 // Mon=0 .. Sun=6
}

function isoMonday(iso: string): string {
  const [y, m, d] = iso.split('-').map(Number)
  const dt = new Date(Date.UTC(y, m - 1, d))
  const offset = weekdayIndex(iso)
  dt.setUTCDate(dt.getUTCDate() - offset)
  return dt.toISOString().slice(0, 10)
}

function addDays(iso: string, days: number): string {
  const [y, m, d] = iso.split('-').map(Number)
  const dt = new Date(Date.UTC(y, m - 1, d + days))
  return dt.toISOString().slice(0, 10)
}

function shortDateLabel(iso: string): string {
  const [y, m, d] = iso.split('-').map(Number)
  return new Intl.DateTimeFormat('en-IN', { day: 'numeric', month: 'short', timeZone: 'UTC' }).format(new Date(Date.UTC(y, m - 1, d)))
}

export function RunDiagnosticsStrip({ items }: { items: DiagnosticItem[] }) {
  const [open, setOpen] = useState(true)
  if (!items.length) return null
  const hasBad = items.some(item => item.tone === 'bad')
  const countText = `${items.length} run ${items.length === 1 ? 'warning' : 'warnings'}`
  return <section className={`diag-strip ${hasBad ? 'bad' : 'warn'}`} aria-label="Run diagnostics">
    <div className="diag-head">
      <div className="diag-title">
        <span className={`badge ${hasBad ? 'bad' : 'warn'}`} role="status" aria-atomic="true">{countText}</span>
        <strong>Run diagnostics</strong>
        <span className="muted">Read these before trusting the numbers.</span>
      </div>
      <button type="button" className="table-sort" aria-expanded={open} onClick={() => setOpen(v => !v)}>
        {open ? 'Collapse' : 'Show'}
      </button>
    </div>
    {open && <ul className="diag-list">
      {items.map((item, idx) => <li key={`${item.code}-${idx}`}>
        <span className={`badge ${item.tone}`}>{item.code}</span>
        <span>{item.message}</span>
      </li>)}
    </ul>}
  </section>
}

export function RichKpiStrip({
  netPnl,
  capital,
  slippage,
  closedDrawdownPct,
  closedDrawdownRupees,
  tradeCount,
  winRateFallback,
  profitFactorFallback,
  sparklineValues,
  analytics,
}: {
  netPnl: number
  capital?: number
  slippage?: number
  closedDrawdownPct: number
  closedDrawdownRupees: number
  tradeCount?: number
  winRateFallback: number | null
  profitFactorFallback: number | null
  sparklineValues: number[]
  analytics: RunAnalytics | null
}) {
  const pf = analytics?.profit_factor ?? profitFactorFallback
  const wr = analytics?.win_rate ?? winRateFallback
  const trades = analytics?.trades ?? tradeCount
  const expectancy = analytics?.expectancy ?? null
  const avgWin = analytics?.avg_win ?? null
  const avgLoss = analytics?.avg_loss ?? null
  const medWin = analytics?.median_win ?? null
  const medLoss = analytics?.median_loss ?? null
  const winLossTotal = (isNum(avgWin) ? avgWin : 0) + (isNum(avgLoss) ? Math.abs(avgLoss) : 0)
  const winShare = winLossTotal > 0 && isNum(avgWin) ? (100 * avgWin) / winLossTotal : 50
  const ddPct = analytics?.max_closed_drawdown.pct ?? (capital && closedDrawdownPct > 0 ? closedDrawdownPct : null)
  const ddRupees = analytics?.max_closed_drawdown.rupees ?? closedDrawdownRupees
  const dayWr = analytics?.day_win_rate ?? null
  const daily = analytics?.daily ?? []
  const sessionCount = analytics ? analytics.winning_days + analytics.losing_days + analytics.flat_days : 0
  const maxDailyAbs = Math.max(1, ...daily.map(d => Math.abs(d.net_pnl)))

  return <dl className="kpi-strip kpi-strip-rich">
    <div className="kpi-card">
      <dt>Net P&amp;L (after costs)</dt>
      <div className="kpi-value-row">
        <dd className={netPnl >= 0 ? 'pos' : 'neg'}>{rupee.format(netPnl)}</dd>
        {sparklineValues.length >= 2 && <Sparkline values={sparklineValues} positive={netPnl >= 0} />}
      </div>
      <span className="kpi-sub">
        {isNum(capital) && capital > 0 ? `${pctFmt.format((100 * netPnl) / capital)}% on ${compactInr.format(capital)}` : 'Closed-trade net'}
      </span>
    </div>

    <div className="kpi-card">
      <dt>Max closed drawdown</dt>
      <dd className={(ddPct ?? 0) > 0 || ddRupees > 0 ? 'neg' : ''}>
        {isNum(ddPct) ? `${ddPct > 99.99 && ddPct < 100 ? ddPct.toFixed(4) : ddPct.toFixed(2)}%` : '—'}
      </dd>
      <span className="kpi-sub">{rupee.format(-Math.abs(ddRupees))} peak-to-trough</span>
    </div>

    <div className="kpi-card">
      <dt>Profit factor</dt>
      <dd className={isNum(pf) ? (pf >= 1 ? 'pos' : 'neg') : ''}>{isNum(pf) ? pf.toFixed(2) : '—'}</dd>
      <span className="kpi-sub">
        {isNum(analytics?.avg_hold_minutes) ? `Avg hold ${formatHoldMinutes(analytics!.avg_hold_minutes)}` : isNum(slippage) ? `Slippage ${slippage} ticks` : 'Gross gain ÷ loss'}
      </span>
    </div>

    <div className="kpi-card">
      <dt>Expectancy / trade</dt>
      <dd className={isNum(expectancy) ? (expectancy >= 0 ? 'pos' : 'neg') : ''}>
        {isNum(expectancy) ? rupee.format(expectancy) : '—'}
      </dd>
      <span className="kpi-sub">
        {isNum(expectancy) && isNum(capital) && capital > 0 ? `${((100 * expectancy) / capital).toFixed(2)}% of capital` : 'Average net per exit'}
      </span>
    </div>

    <div className="kpi-card">
      <dt>Win rate · Trades</dt>
      <dd>{isNum(wr) ? `${wr.toFixed(1)}%` : '—'}</dd>
      <span className="kpi-sub">
        {analytics ? `${intFmt.format(analytics.wins)}W / ${intFmt.format(analytics.losses)}L · ${intFmt.format(trades ?? 0)} trades` : `${isNum(trades) ? intFmt.format(trades) : '—'} closed trades`}
      </span>
    </div>

    <div className="kpi-card">
      <dt>Avg win / loss</dt>
      <dd className="kpi-pair">
        <span className="pos">{isNum(avgWin) ? compactInr.format(avgWin) : '—'}</span>
        <span className="muted">/</span>
        <span className="neg">{isNum(avgLoss) ? `−${compactInr.format(Math.abs(avgLoss))}` : '—'}</span>
      </dd>
      {winLossTotal > 0 && <div className="wl-bar" role="img" aria-label={`Average win ${isNum(avgWin) ? rupee.format(avgWin) : 'none'} vs average loss ${isNum(avgLoss) ? rupee.format(avgLoss) : 'none'}`}>
        <i className="wl-win" style={{ width: `${Math.max(4, Math.min(96, winShare))}%` }} />
        <i className="wl-loss" style={{ width: `${Math.max(4, Math.min(96, 100 - winShare))}%` }} />
      </div>}
      <span className="kpi-sub">
        {isNum(medWin) || isNum(medLoss)
          ? `Med ${isNum(medWin) ? compactInr.format(medWin) : '—'} / ${isNum(medLoss) ? `−${compactInr.format(Math.abs(medLoss))}` : '—'}${isNum(analytics?.win_loss_ratio) ? ` · ${analytics!.win_loss_ratio.toFixed(2)}:1` : ''}`
          : 'No closed winners & losers'}
      </span>
    </div>

    <div className="kpi-card">
      <dt>Day win %</dt>
      <div className="kpi-value-row">
        <dd>{isNum(dayWr) ? `${dayWr.toFixed(1)}%` : '—'}</dd>
        {daily.length > 0 && <div className="day-sparkbars" role="img" aria-label={`Daily P&L across ${daily.length} trading sessions`}>
          {daily.slice(-14).map(d => {
            const pct = Math.max(16, Math.round((Math.abs(d.net_pnl) / maxDailyAbs) * 100))
            return <span key={d.date} className={d.net_pnl > 0 ? 'pos-bar' : d.net_pnl < 0 ? 'neg-bar' : 'flat-bar'}
              style={{ height: `${pct}%` }} title={`${d.date}: ${rupee.format(d.net_pnl)} (${d.trades} tr)`} />
          })}
        </div>}
      </div>
      <span className="kpi-sub">
        {analytics ? `${analytics.winning_days}W / ${analytics.losing_days}L${analytics.flat_days ? ` / ${analytics.flat_days}F` : ''} (${sessionCount} ${sessionCount === 1 ? 'session' : 'sessions'})` : 'Loading session stats…'}
      </span>
    </div>

    <div className="kpi-card">
      <dt>Avg hold · Streaks</dt>
      <dd>{formatHoldMinutes(analytics?.avg_hold_minutes)}</dd>
      <span className="kpi-sub">
        {analytics
          ? `Med ${formatHoldMinutes(analytics.median_hold_minutes)} · ${analytics.max_win_streak}W / ${analytics.max_loss_streak}L`
          : 'Exit − entry duration'}
      </span>
    </div>
  </dl>
}

export function DailyCalendarHeatmap({ daily, expectedSessions }: { daily: DailyEntry[], expectedSessions: string[] }) {
  if (!daily.length && !expectedSessions.length) return null
  const byDate = new Map(daily.map(d => [d.date, d]))
  const allDates = [...new Set([...daily.map(d => d.date), ...expectedSessions])].sort()
  const weeksMap = new Map<string, string[]>()
  for (const iso of allDates) {
    const monday = isoMonday(iso)
    const bucket = weeksMap.get(monday) ?? []
    if (!bucket.includes(iso)) bucket.push(iso)
    weeksMap.set(monday, bucket)
  }
  const hasWeekend = allDates.some(d => weekdayIndex(d) >= 5)
  const colCount = hasWeekend ? 7 : 5
  const dayNames = hasWeekend ? ['MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN'] : ['MON', 'TUE', 'WED', 'THU', 'FRI']
  const maxAbs = Math.max(1, ...daily.map(d => Math.abs(d.net_pnl)))
  const weeks = [...weeksMap.keys()].sort()

  return <section className="chart cal-panel" style={{ marginBottom: 0 }}>
    <div className="chart-head">
      <span>Daily net P&amp;L calendar</span>
      <span className="muted mono" style={{ fontSize: 11 }}>IST · {daily.length} active {daily.length === 1 ? 'session' : 'sessions'}</span>
    </div>
    <div className="scroll">
      <div className="cal-grid" style={{ gridTemplateColumns: `56px repeat(${colCount}, minmax(74px, 1fr)) minmax(78px, 1fr)` }} role="table" aria-label="Daily net P&L by week">
        <div className="cal-row cal-header" role="row">
          <div role="columnheader" />
          {dayNames.map(name => <div key={name} role="columnheader" className="cal-col-head">{name}</div>)}
          <div role="columnheader" className="cal-col-head cal-week-head">WEEK</div>
        </div>
        {weeks.map(monday => {
          const days = Array.from({ length: colCount }, (_, i) => addDays(monday, i))
          const weekEntries = days.map(d => byDate.get(d)).filter((x): x is DailyEntry => !!x)
          const weekPnl = weekEntries.reduce((sum, x) => sum + x.net_pnl, 0)
          const weekTrades = weekEntries.reduce((sum, x) => sum + x.trades, 0)
          return <div className="cal-row" role="row" key={monday}>
            <div role="rowheader" className="cal-week-label">{shortDateLabel(monday)}</div>
            {days.map(iso => {
              const entry = byDate.get(iso)
              const expected = expectedSessions.includes(iso)
              if (!entry) {
                return <div key={iso} role="cell" className="cal-cell cal-empty" title={expected ? `${iso}: 0 trades` : iso}>
                  <span className="muted">{expected ? '—' : ''}</span>
                </div>
              }
              const intensity = Math.min(1, Math.abs(entry.net_pnl) / maxAbs)
              const bg = entry.net_pnl > 0
                ? `rgba(16, 185, 129, ${(0.08 + intensity * 0.24).toFixed(3)})`
                : entry.net_pnl < 0
                  ? `rgba(239, 68, 68, ${(0.09 + intensity * 0.25).toFixed(3)})`
                  : 'rgba(155, 161, 174, 0.08)'
              return <div key={iso} role="cell" className="cal-cell" style={{ background: bg }}
                title={`${iso}: ${rupee.format(entry.net_pnl)} (${entry.wins}W / ${entry.losses}L, ${entry.trades} trades)`}>
                <strong className={entry.net_pnl > 0 ? 'pos' : entry.net_pnl < 0 ? 'neg' : ''}>{fmtSignedCompact(entry.net_pnl)}</strong>
                <span>{entry.trades} tr</span>
              </div>
            })}
            <div role="cell" className="cal-cell cal-week-total" title={`Week of ${monday}: ${rupee.format(weekPnl)} (${weekTrades} trades)`}>
              <strong className={weekPnl > 0 ? 'pos' : weekPnl < 0 ? 'neg' : ''}>{weekEntries.length ? fmtSignedCompact(weekPnl) : '—'}</strong>
              <span>{weekEntries.length ? `${weekTrades} tr` : ''}</span>
            </div>
          </div>
        })}
      </div>
    </div>
    <details style={{ marginTop: 10 }}>
      <summary>Daily values table ({daily.length})</summary>
      <div className="scroll"><table><thead><tr><th>Session (IST)</th><th className="num">Trades</th><th className="num">W / L</th><th className="num">Net P&amp;L</th></tr></thead>
        <tbody>{daily.map(d => <tr key={d.date}>
          <td className="mono">{d.date}</td><td className="num">{d.trades}</td><td className="num">{d.wins} / {d.losses}</td>
          <td className={`num ${d.net_pnl > 0 ? 'pos' : d.net_pnl < 0 ? 'neg' : ''}`}>{rupee.format(d.net_pnl)}</td>
        </tr>)}</tbody></table></div>
    </details>
  </section>
}

export function SideBreakdownTable({ breakdown }: { breakdown: RunAnalytics['breakdown'] }) {
  const { all, ce, pe } = breakdown
  const fmtMoney = (v: number | null) => isNum(v) ? rupee.format(v) : '—'
  const fmtPct = (v: number | null) => isNum(v) ? `${v.toFixed(1)}%` : '—'
  const fmtPf = (v: number | null) => isNum(v) ? v.toFixed(2) : '—'
  const tone = (v: number | null) => isNum(v) ? (v > 0 ? 'pos' : v < 0 ? 'neg' : '') : ''
  const rows: { label: string, fmt: (b: BucketStats) => string, cls?: (b: BucketStats) => string }[] = [
    { label: 'Net profit', fmt: b => fmtMoney(b.net_pnl), cls: b => tone(b.net_pnl) },
    { label: 'Gross profit', fmt: b => fmtMoney(b.gross_pnl) },
    { label: 'Total charges', fmt: b => fmtMoney(b.total_cost) },
    { label: 'Closed trades', fmt: b => intFmt.format(b.trades) },
    { label: 'Win rate', fmt: b => fmtPct(b.win_rate) },
    { label: 'Profit factor', fmt: b => fmtPf(b.profit_factor), cls: b => isNum(b.profit_factor) ? (b.profit_factor >= 1 ? 'pos' : 'neg') : '' },
    { label: 'Expectancy / trade', fmt: b => fmtMoney(b.expectancy), cls: b => tone(b.expectancy) },
    { label: 'Avg win', fmt: b => fmtMoney(b.avg_win), cls: b => isNum(b.avg_win) ? 'pos' : '' },
    { label: 'Avg loss', fmt: b => fmtMoney(b.avg_loss), cls: b => isNum(b.avg_loss) ? 'neg' : '' },
    { label: 'Median win / loss', fmt: b => `${isNum(b.median_win) ? compactInr.format(b.median_win) : '—'} / ${isNum(b.median_loss) ? `−${compactInr.format(Math.abs(b.median_loss))}` : '—'}` },
    { label: 'Max win / loss streak', fmt: b => `${b.max_win_streak}W / ${b.max_loss_streak}L` },
    { label: 'Avg hold duration', fmt: b => formatHoldMinutes(b.avg_hold_minutes) },
  ]
  return <section className="chart" style={{ marginBottom: 0 }}>
    <div className="chart-head">
      <span>Performance breakdown</span>
      <span className="muted mono" style={{ fontSize: 11 }}>All · Calls (CE) · Puts (PE)</span>
    </div>
    <div className="scroll">
      <table>
        <thead>
          <tr>
            <th>Metric</th>
            <th className="num">All</th>
            <th className="num">▲ CE (Calls)</th>
            <th className="num">▼ PE (Puts)</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(r => <tr key={r.label}>
            <th scope="row" className="metric-row-head">{r.label}</th>
            {([all, ce, pe] as const).map((bucket, idx) =>
              <td key={idx} className={`num ${r.cls?.(bucket) ?? ''}`}>{r.fmt(bucket)}</td>
            )}
          </tr>)}
        </tbody>
      </table>
    </div>
  </section>
}

export function TimeOfDayScatter({ trades }: { trades: TimeOfDayTrade[] }) {
  if (!trades.length) return null
  const fmtMinute = (m: number) => `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`
  const toPoint = (t: TimeOfDayTrade) => ({
    value: [t.entry_minute, t.net_pnl],
    trade: t,
    itemStyle: {
      color: t.net_pnl >= 0 ? chartPalette.positive : chartPalette.negative,
      opacity: 0.85,
      borderColor: '#121316',
      borderWidth: 1,
    },
  })
  const cePoints = trades.filter(t => t.opt_type === 'CE').map(toPoint)
  const pePoints = trades.filter(t => t.opt_type === 'PE').map(toPoint)
  const otherPoints = trades.filter(t => t.opt_type !== 'CE' && t.opt_type !== 'PE').map(toPoint)
  const minMin = Math.min(555, ...trades.map(t => t.entry_minute))
  const maxMin = Math.max(930, ...trades.map(t => t.entry_minute))

  const series = [
    ...(cePoints.length ? [{ name: 'CE (Calls)', type: 'scatter' as const, symbol: 'circle', symbolSize: 9, data: cePoints }] : []),
    ...(pePoints.length ? [{ name: 'PE (Puts)', type: 'scatter' as const, symbol: 'triangle', symbolSize: 10, data: pePoints }] : []),
    ...(otherPoints.length ? [{ name: 'Other', type: 'scatter' as const, symbol: 'diamond', symbolSize: 9, data: otherPoints }] : []),
  ]

  return <section className="chart" style={{ marginBottom: 0 }}>
    <div className="chart-head">
      <span>Trade time-of-day performance</span>
      <span className="muted mono" style={{ fontSize: 11 }}>{trades.length} trades · IST entry</span>
    </div>
    <Chart title="Trade net P&L plotted against IST entry time" height={405} option={{
      ...chartBase,
      legend: {
        top: 0,
        textStyle: chartText,
        data: series.map(s => ({ name: s.name, icon: s.symbol, itemStyle: { color: chartPalette.muted } })),
      },
      grid: { left: 72, right: 20, top: 34, bottom: 48 },
      tooltip: {
        ...chartTooltip,
        trigger: 'item',
        formatter: (params: unknown) => {
          const item = (params as { data?: { trade?: TimeOfDayTrade } })?.data?.trade
          if (!item) return ''
          const side = item.opt_type ? ` · ${item.opt_type}` : ''
          const reason = item.exit_reason ? `<br/>Exit: ${item.exit_reason.replaceAll('_', ' ')}` : ''
          return `${item.date} · ${item.entry_label} IST${side}<br/>Net P&amp;L: ${rupee.format(item.net_pnl)}<br/>Held: ${formatHoldMinutes(item.held_minutes)}${reason}`
        },
      },
      xAxis: {
        type: 'value',
        min: Math.floor(minMin / 15) * 15,
        max: Math.ceil(maxMin / 15) * 15,
        interval: 60,
        name: 'Entry time (IST)',
        nameLocation: 'middle',
        nameGap: 28,
        axisLine: chartAxisLine,
        splitLine: chartSplitLine,
        axisLabel: { ...chartText, formatter: (v: number) => fmtMinute(Number(v)) },
      },
      yAxis: {
        type: 'value',
        axisLine: chartAxisLine,
        splitLine: chartSplitLine,
        axisLabel: { ...chartText, formatter: (v: number) => compactInr.format(Number(v)) },
      },
      series: series.map((s, idx) => idx === 0 ? {
        ...s,
        markLine: {
          silent: true,
          symbol: 'none',
          lineStyle: { color: chartPalette.border, type: 'dashed' as const, width: 1 },
          label: { show: false },
          data: [{ yAxis: 0 }],
        },
      } : s),
    }} />
  </section>
}
