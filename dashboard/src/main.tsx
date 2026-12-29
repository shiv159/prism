import {Chart, chartBase, chartText} from './chart'
import {ParameterGrid, ValidationLab, ValidationSettings} from './validation'
import {useEffect, useRef, useState} from 'react'
import type {FormEvent} from 'react'
import {createRoot} from 'react-dom/client'
import {parameterHelp, strategyName, strategySignal} from './trader'
import './style.css'

type Dataset = {id:string,months:string[],terms_id?:string,repaired?:boolean,imported?:Record<string,{month:string,rows:number}[]>}
type Preview = {planned_requests:number,pending_requests:number,windows:number,cache_checked:boolean}
type Point = {ts:number,net_pnl:number}
type RawGapExample = {day:string,expiry_flag?:string,rel_strike?:number,opt_type?:string,series?:(string|number)[],observed_minutes:number,missing_minutes:number,missing_sample?:string[]}
type RawGaps = {series_checked:number,series_with_minute_gaps:number,total_missing_minutes?:number,examples?:RawGapExample[]}
type Readiness = {
  imported:{matching_months:string[]}
  preparation:string
  candidate_windows:{status:string,ready:number|null,total:number|null}
  missing_slots?:number|null
  raw_option_gaps?:RawGaps|null
  replay:string
}
type RunSettings = {capital:number,slippage_ticks:number}
type Strategy = {id:string,kind:string,parameters:Record<string,number>}
type StrikeSelector = {kind:string,target:number,band:number,rate?:number}
type Cutoffs = {entry_until:string,exit_at:string,square_off_cutoff:string}
type SpecialSession = Cutoffs & {id:number,date:string}
const cutoffFields = {entry_until:'Entry cutoff',exit_at:'Exit time',square_off_cutoff:'Square-off cutoff'} as const
const parameterLabel = (key:string) => ({rr:'Risk–reward ratio',fast:'Fast EMA period',slow:'Slow EMA period',stop_pct:'Spot stop fraction'} as Record<string,string>)[key]??key.replaceAll('_',' ').replace(/^./,letter=>letter.toUpperCase())
const selectorLabels:Record<string,string> = {premium:'Target premium',calculated_delta:'Calculated delta',recorded_delta:'Recorded delta'}
type JobRequest = {strategy?:string,dataset?:string,start?:string,end?:string,parameters?:Record<string,number>,selector?:StrikeSelector|null,special_sessions?:Record<string,Cutoffs>,run?:string|JobRequest}
type Job = {id:string,operation:string,status:string,progress?:string,error?:string,request?:JobRequest,result?:Record<string,unknown>}
type Trade = Record<string,string|number>
type Bar = {ts:number,open:number,high:number,low:number,close:number}
type Tape = {spot:Bar[],option:Bar[],entry_ts:number,exit_ts:number}
type RankedRow = {id:string,parameters:Record<string,number>,net_pnl:number,drawdown:number,profit_factor:number|null,consistency:number,trades:number,stressed_pnl:number|null,verified?:boolean,score?:number,reasons?:string[]}
type Selection = {ranked:RankedRow[],excluded:RankedRow[]}
type Fold = {status:string,reason?:string,test_start:string,test_end:string,opening_cash:number,closing_cash?:number,test?:RankedRow,selection?:Selection}
type ComparisonItem = {id:string,strategy:string,capital?:number,slippage_ticks?:number,comparison:Record<string,unknown>}
type YamlStrategySummary = {
  decision_status:string
  decision_reasons:string[]
  metadata?:{capital?:number,slippage_ticks?:number}
  performance?:{net_pnl?:number,gross_pnl?:number,total_charges?:number,trade_count?:number,win_rate?:number|null,net_expectancy?:number|null,profit_factor?:number|null}
  risk?:{max_drawdown_pct?:number,max_drawdown_rupees?:number}
}

const API = '/api/v1'
const JOBS_PAGE_SIZE = 15
const rupee = new Intl.NumberFormat('en-IN',{style:'currency',currency:'INR',maximumFractionDigits:2})
const intFmt = new Intl.NumberFormat('en-IN')
const priceFmt = new Intl.NumberFormat('en-IN',{minimumFractionDigits:2,maximumFractionDigits:2})
const istTime = new Intl.DateTimeFormat('en-IN',{timeZone:'Asia/Kolkata',hour:'2-digit',minute:'2-digit',hour12:false})
const istDate = new Intl.DateTimeFormat('en-IN',{timeZone:'Asia/Kolkata',day:'2-digit',month:'short',year:'2-digit'})

const views = ['Backtest Studio','Data Manager','Experiments','Results & Export','Strategy Comparison','Validation Lab','Settings'] as const
type View = typeof views[number]
const viewSlugs: Record<View,string> = {'Backtest Studio':'studio','Data Manager':'data','Experiments':'experiments','Results & Export':'results','Strategy Comparison':'compare','Validation Lab':'validation','Settings':'settings'}
const slugToView = (raw:string|null):View => {
  const entry = (Object.entries(viewSlugs) as [View,string][]).find(([,slug])=>slug===raw)
  return entry ? entry[0] : 'Backtest Studio'
}

const weightLabels: Record<string,string> = {
  net_pnl:'Net profit after costs',
  drawdown:'Closed-trade drawdown',
  consistency:'Monthly consistency',
  profit_factor:'Profit factor',
  stressed_pnl:'Higher slippage',
}

const plural = (n:number, one:string, many:string) => `${intFmt.format(n)} ${n===1?one:many}`
const formatTs = (value:unknown) => {
  const n = Number(value)
  return Number.isFinite(n)&&n>0 ? istTime.format(new Date(n*1000)) : ''
}
const formatDateShort = (value:unknown) => {
  const n = Number(value)
  return Number.isFinite(n)&&n>0 ? istDate.format(new Date(n*1000)) : ''
}
const formatPrice = (value:unknown) => {
  const n = Number(value)
  return Number.isFinite(n) ? priceFmt.format(n) : 'n/a'
}
const formatDrawdownPct = (value:number|undefined) => {
  if (value===undefined || !Number.isFinite(value)) return 'n/a'
  if (value>99.99 && value<100) return `${value.toFixed(4)}%`
  return `${value.toFixed(2)}%`
}
const formatMonths = (months:string[]) => {
  if (!months.length) return 'No matching months'
  if (months.length<=3) return months.join(', ')
  return `${months[0]} to ${months[months.length-1]} (${months.length} mo)`
}
const datasetLabel = (d:Dataset) =>
  `${d.repaired?"Repaired · ":""}${formatMonths(d.months)} | ${d.id.slice(0,10)}`

const humanStatus = (raw:string):string => ({
  VERIFIED_READY:'Verified ready',
  INCOMPLETE_EVIDENCE:'Incomplete evidence',
  DIAGNOSTIC_NO_EXPIRY_REGISTRY:'Missing expiry registry',
  DIAGNOSTIC_NO_CONTRACT_TERMS:'Missing contract terms',
  INCONCLUSIVE:'Inconclusive',
  REJECT:'Rejected',
  CANDIDATE:'Candidate',
  INCOMPLETE:'Incomplete',
  complete:'Complete',
  incomplete:'Incomplete',
  queued:'Queued',
  running:'Running',
  failed:'Failed',
  cancelled:'Cancelled',
  interrupted:'Interrupted',
  skipped:'Skipped',
}[raw] ?? raw)

const statusTone = (raw:string):'ok'|'warn'|'bad'|'' => {
  const s = raw.toLowerCase()
  if (s==='complete'||s==='verified_ready'||s==='candidate') return 'ok'
  if (s==='incomplete'||s==='incomplete_evidence'||s==='skipped'||s==='interrupted'||s==='inconclusive'||s.startsWith('diagnostic_')) return 'warn'
  if (s==='failed'||s==='reject'||s==='rejected') return 'bad'
  return ''
}

const humanReason = (raw:string):string => {
  if (raw==='no_eligible_training_variant') return 'No training variant met thresholds'
  if (raw==='non_positive_capital') return 'Capital depleted to zero or below'
  if (raw==='holdout_and_stress_validation_required') return 'Needs holdout and stress validation'
  if (raw==='closed_trade_equity') return 'Closed-trade equity'
  if (raw.startsWith('insufficient_trades:')) {
    const m = raw.match(/(\d+)<(\d+)/)
    return m ? `Too few trades (${m[1]} of ${m[2]} required)` : 'Too few trades'
  }
  if (raw.startsWith('daily_loss_breached:')) return 'Daily loss limit breached'
  if (raw.startsWith('max_drawdown_breached:')) return 'Drawdown limit breached'
  if (raw.startsWith('non_positive_expectancy:')) return 'Non-positive expectancy'
  return raw
}

const shortJobId = (jobId:string, allJobs:Job[]) => {
  const prefix = jobId.slice(0,8)
  const collides = allJobs.some(other=>other.id!==jobId && other.id.slice(0,8)===prefix)
  return collides && jobId.length>8 ? `${jobId.slice(0,4)}…${jobId.slice(-4)}` : prefix
}

const jobSummary = (j:Job) => {
  const req = j.request
  const nested = req?.run && typeof req.run==='object'
    ? req.run
    : undefined
  const strat = req?.strategy ?? nested?.strategy ?? (j.result?.comparison as {strategy?:string}|undefined)?.strategy
  const dates = req?.start
    ? (req.start===req.end ? req.start : `${req.start} to ${req.end}`)
    : nested?.start ? `${nested.start} to ${nested.end}` : ''
  const snap = req?.dataset ? req.dataset.slice(0,8) : nested?.dataset ? nested.dataset.slice(0,8) : ''
  return {action: strat ? strategyName(strat) : humanStatus(j.operation), dates: dates || '—', snap: snap || '—'}
}

function comparisonMismatch(base:Job, candidate:Job) {
  const a=base.request
  const b=candidate.request
  if (a?.dataset!==b?.dataset) return 'Different dataset snapshot'
  if (a?.start!==b?.start || a?.end!==b?.end) return 'Different date range'
  const sessions=(request?:JobRequest)=>Object.entries(request?.special_sessions??{})
    .sort(([a],[b])=>a.localeCompare(b))
    .map(([day,cutoffs])=>[day,cutoffs.entry_until,cutoffs.exit_at,cutoffs.square_off_cutoff])
  if (JSON.stringify(sessions(a))!==JSON.stringify(sessions(b))) return 'Different session cutoffs'
  const isYaml=(job:Job)=>'strategies' in ((job.result?.comparison as object|undefined)??{})
  if (base.result?.comparison && candidate.result?.comparison && isYaml(base)!==isYaml(candidate)) return 'Different strategy engine'
  return ''
}

function fullMonths(start:string, end:string) {
  if (!start || !end) return []
  const first=new Date(start+'T00:00:00Z')
  const last=new Date(end+'T00:00:00Z')
  if (first.getUTCDate()!==1) return []
  const next=new Date(last)
  next.setUTCDate(next.getUTCDate()+1)
  if (next.getUTCDate()!==1) return []
  const months:string[]=[]
  while (first<=last && months.length<=60) {
    months.push(first.toISOString().split('T')[0].slice(0,-3))
    first.setUTCMonth(first.getUTCMonth()+1)
  }
  return months
}

const exitLabels:Record<string,string> = {
  scheduled:'Scheduled exit time reached.',
  target:'The option reached its profit target.',
  premium_target:'The option reached its profit target.',
  premium_stop:'The option reached its premium stop.',
  trailing_stop:'The option hit the trailing stop.',
  stop_loss:'The option reached its stop-loss level.',
  overall_stop_loss:'The position reached its overall loss limit.',
  overall_sl_mtm:'The position reached its overall loss limit.',
  loss_limit:'The strategy reached its loss limit.',
}
const tradeReason = (trade:Trade) => exitLabels[String(trade.exit_reason??trade.reason)]??humanReason(String(trade.exit_reason??trade.reason??'—'))
  .replaceAll('_',' ').replace(/^./,letter=>letter.toUpperCase())

const tradeSide = (t:Trade) => {
  const s = String(t.opt_type || t.side || '').trim()
  return s
}

const contractLabel = (t:Trade) => {
  const side = tradeSide(t)
  return `${t.strike}${side?' '+side:''} (${t.expiry})`
}

function workspaceUrl(view:View, job:string, offset=0){
  const query = new URLSearchParams(window.location.search)
  query.set('view',viewSlugs[view])
  if(job) query.set('job',job)
  else query.delete('job')
  if(offset) query.set('page',String(offset/100))
  else query.delete('page')
  return `${window.location.pathname}?${query}${window.location.hash}`
}

function readOffset(query:URLSearchParams){
  const page=Number(query.get('page')||0)
  return Number.isSafeInteger(page) && page>0 && page<=Math.floor(Number.MAX_SAFE_INTEGER/100)?page*100:0
}

function runConfiguration(request?:JobRequest){
  const parts = Object.entries(request?.parameters??{}).map(([key,value])=>`${parameterLabel(key)} ${value}`)
  const selector=request?.selector
  if(selector) {
    parts.push(`${selectorLabels[selector.kind]??selector.kind} ${selector.target}, band ±${selector.band}`)
    if(selector.kind==='calculated_delta') parts.push(`Annual rate ${selector.rate}`)
  }
  return parts.join(' · ') || 'Strategy defaults'
}

function Candles({bars,title,tape,signal}:{bars:Bar[],title:string,tape:Tape,signal?:number}){
  const [index,setIndex]=useState(0)
  if (!bars.length) return <p className="muted">No verified {title.toLowerCase()} candles for this trade.</p>
  const times=[...tape.spot,...tape.option].map(b=>b.ts)
  const left=Math.min(...times), right=Math.max(...times)
  const categories=Array.from({length:Math.floor((right-left)/60)+1},(_,i)=>String(left+i*60))
  const byTime=new Map(bars.map(b=>[String(b.ts),b]))
  const selected=Math.min(index,bars.length-1)
  const bar=bars[selected]
  const marks=[{name:'Entry',xAxis:String(tape.entry_ts)},{name:'Exit',xAxis:String(tape.exit_ts)}]
  if (signal && signal>=left && signal<=right) marks.unshift({name:'Signal',xAxis:String(signal)})
  return <section className="chart">
    <div className="chart-head"><span>{title}</span><span className="mono">{formatTs(left)}–{formatTs(right)} IST</span></div>
    <Chart title={title+' candlestick chart with entry and exit markers'} group={'trade-'+tape.entry_ts+'-'+tape.exit_ts} option={{
      ...chartBase,
      xAxis:{type:'category',data:categories,axisLabel:{...chartText,formatter:v=>formatTs(Number(v))}},
      yAxis:{type:'value',scale:true,axisLabel:chartText},
      dataZoom:[{type:'inside',zoomOnMouseWheel:'ctrl'},{type:'slider',height:16,bottom:8}],
      series:[{type:'candlestick',data:categories.map(key=>{
        const value=byTime.get(key)
        return value?[value.open,value.close,value.low,value.high]:['-','-','-','-']
      }),itemStyle:{color:'#171e26',color0:'#a3afbc',borderColor:'#76b9bd',borderColor0:'#a3afbc'},
      markLine:{symbol:'none',label:{formatter:'{b}',color:'#e5ebf1'},data:marks}}],
    }}/>
    <label className="candle-controls">Inspect {title.toLowerCase()} candles
      <input type="range" min={0} max={bars.length-1} value={selected}
        aria-valuetext={formatTs(bar.ts)+' IST. Open '+formatPrice(bar.open)+', high '+formatPrice(bar.high)+', low '+formatPrice(bar.low)+', close '+formatPrice(bar.close)}
        onChange={e=>setIndex(Number(e.target.value))}/>
    </label>
    <div className="candle-values mono"><span>{formatTs(bar.ts)} IST</span><span>Open {formatPrice(bar.open)}</span>
      <span>High {formatPrice(bar.high)}</span><span>Low {formatPrice(bar.low)}</span><span>Close {formatPrice(bar.close)}</span></div>
  </section>
}

function Equity({points}:{points:Point[]}){
  if (!points.length) return null
  const final=points[points.length-1].net_pnl
  const data=[[1000*(points[0].ts-60),0],...points.map(point=>[point.ts*1000,point.net_pnl])]
  let peak=0
  const drawdown=data.map(([ts,pnl])=>{peak=Math.max(peak,pnl);return [ts,pnl-peak]})
  return <section className="chart">
    <div className="chart-head"><span>Cumulative closed-trade P&amp;L</span><strong className={final>=0?'pos':'neg'}>{rupee.format(final)}</strong></div>
    <Chart title="Cumulative net profit on all closed trades" group="run-equity" option={{...chartBase,
      xAxis:{type:'time',axisLabel:chartText},yAxis:{type:'value',name:'₹',axisLabel:chartText},
      dataZoom:[{type:'inside',zoomOnMouseWheel:'ctrl'},{type:'slider',height:16,bottom:8}],
      series:[{name:'Net P&L',type:'line',showSymbol:false,data,lineStyle:{color:'#58bfa3'}}]}}/>
    <Chart title="Closed-trade drawdown in rupees" group="run-equity" height={175} option={{...chartBase,
      xAxis:{type:'time',axisLabel:chartText},yAxis:{type:'value',name:'Drawdown ₹',axisLabel:chartText},
      dataZoom:[{type:'inside',zoomOnMouseWheel:'ctrl'}],
      series:[{name:'Closed-trade drawdown',type:'line',showSymbol:false,data:drawdown,areaStyle:{color:'#882a2e55'},lineStyle:{color:'#e07a74'}}]}}/>
    <details><summary>Closed-trade values</summary><div className="scroll"><table><thead><tr><th>Exit (IST)</th><th>Net P&amp;L</th><th>Drawdown</th></tr></thead><tbody>
      {points.map((p,i)=><tr key={i}><td>{formatDateShort(p.ts)} {formatTs(p.ts)}</td><td className="num">{rupee.format(p.net_pnl)}</td><td className="num">{rupee.format(drawdown[i+1][1])}</td></tr>)}
    </tbody></table></div></details>
  </section>
}

function GapTable({gaps}:{gaps:RawGaps}){
  const rows=gaps.examples??[]
  if (!rows.length) return null
  return <details>
    <summary>Raw minute gaps ({intFmt.format(gaps.series_with_minute_gaps)} of {intFmt.format(gaps.series_checked)} series{gaps.total_missing_minutes!==undefined?`, ${plural(gaps.total_missing_minutes,'missing bar','missing bars')}`:''})</summary>
    <div className="scroll"><table><thead><tr><th>Day</th><th>Series</th><th className="num">Observed</th><th className="num">Missing</th><th>Sample IST</th></tr></thead><tbody>
      {rows.map((r,i)=><tr key={i}><td className="mono">{r.day}</td><td>{r.series?r.series.join(' '):`${r.expiry_flag??''} ATM${r.rel_strike===0?'':(r.rel_strike??0)>0?'+'+r.rel_strike:r.rel_strike} ${r.opt_type??''}`}</td><td className="num">{intFmt.format(r.observed_minutes)}</td><td className="num">{intFmt.format(r.missing_minutes)}</td><td className="mono">{r.missing_sample?.join(', ')||'—'}</td></tr>)}
    </tbody></table></div>
  </details>
}

function VariantTable({title,rows}:{title:string,rows:RankedRow[]}){
  if (!rows.length) return null
  return <>
    <h3>{title} ({intFmt.format(rows.length)})</h3>
    <div className="scroll"><table><thead><tr><th>Variant</th><th>Parameters</th><th className="num">Trades</th><th className="num">Net P&amp;L</th><th className="num">Drawdown</th><th className="num">Profit factor</th><th className="num">Profitable months</th><th>Score or reason</th></tr></thead><tbody>
      {rows.map(r=><tr key={r.id}><td className="mono">{r.id}</td><td className="wrap">{Object.entries(r.parameters).map(([k,v])=>`${parameterLabel(k)}: ${v}`).join(', ')||'default'}</td><td className="num">{intFmt.format(r.trades)}</td><td className={`num ${r.net_pnl>=0?'pos':'neg'}`}>{rupee.format(r.net_pnl)}</td><td className="num">{formatDrawdownPct(r.drawdown)}</td><td className="num">{r.profit_factor===null?'n/a':r.profit_factor.toFixed(2)}</td><td className="num">{(r.consistency*100).toFixed(0)}%</td><td className="wrap">{r.score!==undefined?r.score.toFixed(3):r.reasons?.map(humanReason).join('; ')||'—'}</td></tr>)}
    </tbody></table></div>
  </>
}

async function request<T>(route:string, body?:unknown, signal?:AbortSignal):Promise<T>{
  const response = await fetch(API+route, body===undefined?{signal}:{signal,method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
  const data = await response.json()
  if (!response.ok) {
    const detail = data.detail
    const errors = Array.isArray(detail)
      ? detail.map(issue=>issue.msg).filter(Boolean).join(' · ')
      : detail
    throw Error(typeof errors==='string' && errors?errors:'The request failed. Try again.')
  }
  return data
}

function ComparisonChart({items}:{items:ComparisonItem[]}){
  const [series,setSeries]=useState<{name:string,points:Point[]}[]>([])
  const [failed,setFailed]=useState(false)
  useEffect(()=>{
    const controller=new AbortController()
    Promise.all(items.map(async item=>({
      name:strategyName(item.strategy)+' · '+item.id.slice(0,8),
      points:await request<Point[]>('/runs/'+item.id+'/closed-equity',undefined,controller.signal),
    }))).then(setSeries).catch(()=>{if(!controller.signal.aborted)setFailed(true)})
    return ()=>controller.abort()
  },[items])
  if (failed) return <p role="status">The equity curves are unavailable. Compare the saved results below.</p>
  if (!series.length) return <p role="status">Loading equity curves…</p>
  const allPoints=series.flatMap(item=>item.points)
  if (!allPoints.length) return <p className="muted">No closed trades to chart.</p>
  const first=Math.min(...allPoints.map(point=>point.ts))-60
  return <Chart title="Cumulative closed-trade P&L by strategy" height={340} option={{...chartBase,
    color:['#75a9e1','#b5a1e7','#69b3b9','#e3af72','#98a6b5'],
    legend:{textStyle:chartText,type:'scroll'},xAxis:{type:'time',axisLabel:chartText},
    yAxis:{type:'value',name:'Net P&L ₹',axisLabel:chartText},
    dataZoom:[{type:'inside',zoomOnMouseWheel:'ctrl'},{type:'slider',height:16,bottom:8}],
    series:series.map(({name,points})=>({type:'line',name,showSymbol:false,step:'end',
      data:[[first*1000,0],...points.map(point=>[point.ts*1000,point.net_pnl])]})),
  }}/>
}

function App(){
  const initialQuery = new URLSearchParams(window.location.search)
  const initialOffset = readOffset(initialQuery)
  const [view,select]=useState<View>(slugToView(initialQuery.get('view')))
  const [datasets,saveData]=useState<Dataset[]>([])
  const [strategies,saveStrategies]=useState<Strategy[]>([])
  const [jobs,saveJobs]=useState<Job[]>([])
  const [loaded,setLoaded]=useState(false)
  const [dataset,setDataset]=useState('')
  const [id,setId]=useState('')
  const [start,setStart]=useState('2026-03-02')
  const [end,setEnd]=useState('2026-03-02')
  const [band,setBand]=useState(2)
  const [error,setError]=useState('')
  const [refreshVersion,setRefreshVersion]=useState(0)
  const [connectionError,setConnectionError]=useState(false)
  const [specialError,setSpecialError]=useState('')
  const [gridError,setGridError]=useState('')
  const [ready,setReady]=useState(false)
  const [busyAction,setBusyAction]=useState<string>('')
  const [preview,setPreview]=useState<{key:string,result:Preview}>()
  const [params,setParams]=useState<Record<string,number>>({})
  const [grid,setGrid]=useState<Record<string,string>>({})
  const [weights,setWeights]=useState<Record<string,number>>({net_pnl:25,drawdown:25,consistency:20,profit_factor:15,stressed_pnl:15})
  const [minimum,setMinimum]=useState(30)
  const [maximum,setMaximum]=useState(25)
  const [forward,setForward]=useState(false)
  const [active,setActive]=useState(initialQuery.get('job')||'')
  const [linkedJob,setLinkedJob]=useState<Job|null>(null)
  const [linkedJobError,setLinkedJobError]=useState('')
  const [jobsPage,setJobsPage]=useState(0)
  const [jobSort,setJobSort]=useState<'recent'|'strategy'|'status'>('recent')
  const [trades,setTrades]=useState<Trade[]>([])
  const [total,setTotal]=useState(0)
  const [offset,setOffset]=useState(initialOffset)
  const [tradeSort,setTradeSort]=useState<{key:'entry_ts'|'entry_price'|'exit_price'|'net_pnl',descending:boolean}>()
  const [trade,setTrade]=useState<Trade|null>(null)
  const [tape,setTape]=useState<Tape|null>(null)
  const [tradeIndex,setTradeIndex]=useState<number|null>(null)
  const [equity,setEquity]=useState<Point[]>([])
  const [runSettings,setRunSettings]=useState<RunSettings|null>(null)
  const [selector,setSelector]=useState('')
  const [target,setTarget]=useState(100)
  const [strikeBand,setStrikeBand]=useState(1)
  const [rate,setRate]=useState(0.06)
  const [compareIds,setCompareIds]=useState<string[]>([])
  const [comparison,setComparison]=useState<ComparisonItem[]|null>(null)
  const [comparisonSort,setComparisonSort]=useState<'chosen'|'net'>('chosen')
  const [special,setSpecial]=useState<SpecialSession[]>([])
  const nextSessionId=useRef(0)
  const destination=useRef<HTMLElement>(null)
  const errorSummary=useRef<HTMLParagraphElement>(null)
  const tradeHeading=useRef<HTMLHeadingElement>(null)
  const [comparisonSettings,setComparisonSettings]=useState<{key:string,values:Record<string,RunSettings|null>}>()

  const busy = busyAction !== ''

  useEffect(()=>{
    const controller=new AbortController()
    const signal=controller.signal
    let timer:number
    async function refresh() {
      try {
        const [d,s,j]=await Promise.all([
          request<Dataset[]>('/datasets',undefined,signal),
          request<Strategy[]>('/strategies',undefined,signal),
          request<Job[]>('/jobs',undefined,signal),
        ])
        if (signal.aborted) return
        saveData(d);saveStrategies(s);saveJobs(j)
        setDataset(old=>old||d[0]?.id||'')
        setId(old=>old||s[0]?.id||'')
        setReady(true)
        setConnectionError(false)
      } catch {
        if (signal.aborted) return
        setReady(false)
        setConnectionError(true)
      }
      setLoaded(true)
      timer=window.setTimeout(refresh,2500)
    }
    void refresh()
    return ()=>{controller.abort();window.clearTimeout(timer)}
  },[refreshVersion])

  useEffect(()=>{
    window.history.replaceState(null,'',workspaceUrl(view,active,offset))
  },[view,active,offset])

  useEffect(()=>{
    const restore=()=>{
      const query=new URLSearchParams(window.location.search)
      select(slugToView(query.get('view')))
      setActive(query.get('job')||'')
      setOffset(readOffset(query))
      setTrade(null);setTradeIndex(null);setTape(null);setError('')
    }
    window.addEventListener('popstate',restore)
    return ()=>window.removeEventListener('popstate',restore)
  },[])

  function navigate(next:View, jobId=active){
    if(next===view && jobId===active) return
    window.history.pushState(null,'',workspaceUrl(next,jobId,jobId===active?offset:0))
    select(next)
    destination.current?.focus()
    window.scrollTo(0,0)
  }

  const spec={strategy:id,dataset,start,end,parameters:params,selector:selector?{kind:selector,target,band:strikeBand,rate}:null}
  const selected=strategies.find(s=>s.id===id)
  const selectedDataset=datasets.find(d=>d.id===dataset)
  const months=forward?fullMonths(start,end):[]
  const forwardDatesInvalid=view==='Experiments' && forward && months.length!==60
  const coveredMonths=months.filter(month=>selectedDataset?.months.includes(month)).length
  const listedJob=jobs.find(j=>j.id===active)
  const job=listedJob??(linkedJob?.id===active?linkedJob:null)
  const needsLinkedJob=view==='Results & Export' && !!active && loaded && !listedJob
  useEffect(()=>{if(error) errorSummary.current?.focus()},[error])
  useEffect(()=>{
    setLinkedJobError('')
    if (!needsLinkedJob) return
    const controller=new AbortController()
    const signal=controller.signal
    let timer:number
    async function loadJob() {
      try {
        const record=await request<Job>(`/jobs/${encodeURIComponent(active)}`,undefined,signal)
        if(signal.aborted) return
        setLinkedJob(record)
        if (record.status==='queued'||record.status==='running') timer=window.setTimeout(loadJob,2500)
      } catch(e) {
        if(!signal.aborted) setLinkedJobError(`Could not load the saved job. ${(e as Error).message}`)
      }
    }
    void loadJob()
    return ()=>{controller.abort();window.clearTimeout(timer)}
  },[active,needsLinkedJob,refreshVersion])
  const run=job?.result?.run as string|undefined
  const submitted=job?.request
  const runSpec=typeof submitted?.run==='object'?submitted.run:submitted
  const savedStrategy=runSpec?.strategy??''
  const savedParameters=submitted?.parameters
  const selectedSignal=strategySignal(id,{...selected?.parameters,...params})
  const tradeSignal=trade && strategySignal(savedStrategy,savedParameters,tradeSide(trade))
  const researchOnly=!!submitted?.selector||!!Object.keys(submitted?.special_sessions??{}).length
  const downloadSpec={start,end,band}
  const previewKey=JSON.stringify(downloadSpec)
  const estimate=preview?.key===previewKey?preview.result:null
  const readiness=job?.result?.readiness as Readiness|undefined
  const yamlComparison=job?.result?.comparison as {strategies?:Record<string,YamlStrategySummary>,net_pnl?:number,trades?:number,warnings?:string[]}|undefined
  const firstYamlMeta=Object.values(yamlComparison?.strategies??{})[0]?.metadata
  const effectiveCapital=runSettings?.capital??firstYamlMeta?.capital
  const effectiveSlippage=runSettings?.slippage_ticks??firstYamlMeta?.slippage_ticks
  const evidence=Object.entries(yamlComparison?.strategies??{})
  const performance=evidence[0]?.[1].performance
  const netPnl=performance?.net_pnl??yamlComparison?.net_pnl
  const tradeCount=performance?.trade_count??yamlComparison?.trades
  let equityPeak=0, closedDrawdown=0, wins=0, previousPnl=0
  for(const point of equity) {
    equityPeak=Math.max(equityPeak,point.net_pnl)
    if(effectiveCapital) closedDrawdown=Math.max(closedDrawdown,100*(equityPeak-point.net_pnl)/(effectiveCapital+equityPeak))
    if(Math.round((point.net_pnl-previousPnl)*100)>0) wins++
    previousPnl=point.net_pnl
  }
  const downloadCoverage=job?.result?.download_coverage as RawGaps|undefined
  const expRanked=job?.result?.ranked as RankedRow[]|undefined
  const expExcluded=job?.result?.excluded as RankedRow[]|undefined
  const expFolds=job?.result?.folds as Fold[]|undefined
  const expFinal=job?.result?.final_selection as Selection|undefined
  const expHoldout=job?.result?.holdout as string|RankedRow|undefined
  const eligibleJobs=jobs.filter(j=>typeof j.result?.run==='string' && j.result.status==='complete')
  const comparisonBase=eligibleJobs.find(j=>j.result?.run===compareIds[0])
  const comparisonKey=(view==='Strategy Comparison'||view==='Results & Export') && comparisonBase
    ? eligibleJobs.filter(j=>!comparisonMismatch(comparisonBase,j)).map(j=>String(j.result?.run)).sort().join(',')
    : ''

  useEffect(()=>{
    if (!comparisonKey) return
    const controller=new AbortController()
    const reads=comparisonKey.split(',').map(async id=>{
      const record=await request<{settings?:RunSettings}>(`/runs/${id}`,undefined,controller.signal).catch(()=>null)
      return [id,record?.settings??null] as const
    })
    void Promise.all(reads).then(entries=>{
      if (!controller.signal.aborted) setComparisonSettings({key:comparisonKey,values:Object.fromEntries(entries)})
    })
    return ()=>controller.abort()
  },[comparisonKey])

  function comparisonBlocked(candidate:Job) {
    if (!comparisonBase || candidate===comparisonBase) return ''
    const mismatch=comparisonMismatch(comparisonBase,candidate)
    if (mismatch) return mismatch
    if (comparisonSettings?.key!==comparisonKey) return 'Checking capital and slippage…'
    const base=comparisonSettings.values[String(comparisonBase.result?.run)]
    const other=comparisonSettings.values[String(candidate.result?.run)]
    if (!base || !other) return 'Capital or slippage could not be verified'
    if (base.capital!==other.capital) return 'Different starting capital'
    if (base.slippage_ticks!==other.slippage_ticks) return 'Different slippage'
    return ''
  }

  const orderedJobs=jobSort==='recent'?jobs:[...jobs].sort((a,b)=>jobSort==='strategy'?
    jobSummary(a).action.localeCompare(jobSummary(b).action):a.status.localeCompare(b.status))
  const visibleJobs=orderedJobs.slice(jobsPage*JOBS_PAGE_SIZE,(jobsPage+1)*JOBS_PAGE_SIZE)

  useEffect(()=>{
    const controller=new AbortController()
    setTrades([]);setTotal(0)
    if (run) request<{rows:Trade[],total:number}>(`/runs/${run}/trades?offset=${offset}${tradeSort?'&sort='+tradeSort.key+'&descending='+tradeSort.descending:''}`,undefined,controller.signal)
      .then(r=>{if(!controller.signal.aborted){setTrades(r.rows);setTotal(r.total);if (offset>0 && offset>=r.total) setOffset(0)}})
      .catch(e=>{if(!controller.signal.aborted)setError(e.message)})
    return ()=>controller.abort()
  },[run,offset,tradeSort])

  useEffect(()=>{
    const controller=new AbortController()
    setEquity([]);setRunSettings(null)
    if (run) {
      request<Point[]>(`/runs/${run}/closed-equity`,undefined,controller.signal)
        .then(points=>{if(!controller.signal.aborted)setEquity(points)})
        .catch(e=>{if(!controller.signal.aborted)setError(e.message)})
      request<{settings?:RunSettings}>(`/runs/${run}`,undefined,controller.signal)
        .then(r=>{if(!controller.signal.aborted && r.settings)setRunSettings(r.settings)})
        .catch(()=>{})
    }
    return ()=>controller.abort()
  },[run])

  useEffect(()=>{
    const controller=new AbortController()
    setTape(null)
    if (run && tradeIndex!==null) request<Tape>(`/runs/${run}/bars?trade=${tradeIndex}`,undefined,controller.signal)
      .then(data=>{if(!controller.signal.aborted)setTape(data)})
      .catch(e=>{if(!controller.signal.aborted)setError(e.message)})
    return ()=>controller.abort()
  },[run,tradeIndex])

  useEffect(()=>{
    if (view==='Results & Export' && tradeIndex!==null) tradeHeading.current?.focus()
  },[tradeIndex,view])

  function clearTrade(){setTrade(null);setTradeIndex(null);setTape(null)}
  function selectJob(jobId:string){
    setError('')
    if (jobId===active){if(offset)page(0);else clearTrade();return}
    setActive(jobId);setOffset(0);setTrades([]);setTotal(0);setEquity([]);setRunSettings(null);clearTrade()
  }
  function page(next:number){setOffset(next);setTrades([]);clearTrade()}
  async function submit(label:string,route:string,body:unknown,showResults=true){
    setError('');setBusyAction(label)
    try{
      const j = await request<Job>(route,body)
      selectJob(j.id)
      if (showResults) navigate('Results & Export',j.id)
      saveJobs(previous=>[j,...previous.filter(job=>job.id!==j.id)].slice(0,100))
      setRefreshVersion(version=>version+1)
    }catch(e){setError((e as Error).message)}
    finally{setBusyAction('')}
  }
  function runPreview(){
    setError('');setBusyAction('preview')
    request<Preview>('/downloads/preview',downloadSpec)
      .then(result=>setPreview({key:previewKey,result}))
      .catch(e=>setError(e.message))
      .finally(()=>setBusyAction(''))
  }
  function launch(e:FormEvent){
    e.preventDefault()
    setSpecialError('');setGridError('');setError('')
    if (forwardDatesInvalid) return
    if (view==='Experiments' && !Object.values(weights).some(weight=>weight>0)) {
      setError('Set at least one scoring weight above zero.')
      return
    }
    if (new Set(special.map(session=>session.date)).size!==special.length){
      setSpecialError('Enter each special session date only once.')
      return
    }
    const special_sessions = Object.fromEntries(special.map(({date,entry_until,exit_at,square_off_cutoff})=>
      [date,{entry_until,exit_at,square_off_cutoff}]))
    const payload = {...spec,special_sessions}
    if (view==='Experiments'){
      const parsedGrid:Record<string,number[]> = {}
      for(const [key,input] of Object.entries(grid)){
        if(!input.trim()) continue
        const values=input.split(',').map(value=>value.trim())
        if(values.some(value=>!value || !Number.isFinite(Number(value)))){
          setGridError(`Enter comma-separated numbers for ${parameterLabel(key)}.`)
          document.getElementById(`grid-${key}`)?.focus()
          return
        }
        parsedGrid[key]=values.map(Number)
      }
      void submit('experiment','/experiments',{run:payload,grid:parsedGrid,weights,minimum_trades:minimum,maximum_drawdown:maximum,walk_forward:forward,open_holdout:false})
    } else {
      void submit('backtest','/backtests',payload)
    }
  }

  const formView=view==='Backtest Studio'||view==='Experiments'
  const notice=error && <p className="callout error" ref={errorSummary} tabIndex={-1} role="alert">{error}</p>
  const dates = <div className="fields">
    <label htmlFor="start-date">Start date<input id="start-date" name="start" type="date" autoComplete="off" value={start} onChange={e=>{setStart(e.target.value);setPreview(undefined)}} required/></label>
    <label htmlFor="end-date">End date<input id="end-date" name="end" type="date" autoComplete="off" value={end} min={start} onChange={e=>{setEnd(e.target.value);setPreview(undefined)}} required/></label>
  </div>

  const jobStatus = job ? (job.result?.status==='incomplete'?'incomplete':job.status) : ''
  const hasGaps = !!(readiness && ((typeof readiness.missing_slots==='number' && readiness.missing_slots>0) || (readiness.raw_option_gaps?.series_with_minute_gaps??0)>0))

  const [railCollapsed,setRailCollapsed]=useState(false)
  const showJobPicker=view==='Results & Export' && !job
  const recentJobs=<section className="panel jobs-panel" aria-labelledby="recent-jobs">
        <h2 id="recent-jobs">{showJobPicker?'Choose a job':'Recent jobs'}</h2>
        {showJobPicker && <p className="muted"><a href="#compare-runs" onClick={e=>{
          e.preventDefault()
          document.getElementById('compare-runs')?.focus()
        }}>Go to run comparison</a></p>}
        {!loaded ? <p className="muted" aria-live="polite">Loading jobs…</p> : jobs.length===0 ? <div className="actions">
          <p className="muted" style={{margin:0}}>No jobs yet. Import a snapshot or run a March pilot backtest.</p>
          <button type="button" onClick={()=>navigate('Data Manager')}>Open Data Manager</button>
        </div> : <>
          <label>Sort jobs<select value={jobSort} onChange={e=>{setJobSort(e.target.value as typeof jobSort);setJobsPage(0)}}>
            <option value="recent">Most recent</option><option value="strategy">Strategy or action</option><option value="status">Status</option>
          </select></label>
          <div className="scroll outcome-scroll"><table className="outcome-table"><thead><tr><th>Action or strategy</th><th className="wide-column">Dates</th><th className="wide-column">Snapshot</th><th className="wide-column">ID</th><th>Status</th></tr></thead><tbody>
            {visibleJobs.map(j=>{
              const s = jobSummary(j)
              const st = j.result?.status==='incomplete'?'incomplete':j.status
              return <tr key={j.id}>
                <td>
                  <button type="button" onClick={()=>{navigate('Results & Export',j.id);selectJob(j.id)}}>{s.action}</button>
                  <small className="compact-job-id muted"><code>{shortJobId(j.id,jobs)}</code>{s.dates!=='—' && ` · ${s.dates}`}</small>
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
          {jobs.length>JOBS_PAGE_SIZE && <div className="actions">
            <button type="button" disabled={!jobsPage} onClick={()=>setJobsPage(p=>p-1)}>Previous jobs</button>
            <span className="muted mono">{intFmt.format(jobsPage*JOBS_PAGE_SIZE+1)}–{intFmt.format(Math.min((jobsPage+1)*JOBS_PAGE_SIZE,jobs.length))} of {intFmt.format(jobs.length)}</span>
            <button type="button" disabled={(jobsPage+1)*JOBS_PAGE_SIZE>=jobs.length} onClick={()=>setJobsPage(p=>p+1)}>Next jobs</button>
          </div>}
        </>}
      </section>

  return <div className={railCollapsed?'frame rail-collapsed':'frame'}>
    <a className="skip-link" href="#main-content">Skip to main content</a>
    <aside>
      <div className="brand" translate="no">Prism Research</div>
      <button className="rail-toggle" type="button" aria-expanded={!railCollapsed} aria-controls="workspace-navigation" onClick={()=>setRailCollapsed(!railCollapsed)}>{railCollapsed?"Show navigation":"Hide navigation"}</button>
      <nav id="workspace-navigation" aria-label="Workspace" hidden={railCollapsed}>
        {([['Research',['Backtest Studio','Experiments','Validation Lab']],
          ['Analysis',['Results & Export','Strategy Comparison']],
          ['Workspace',['Data Manager','Settings']]] as [string,View[]][]).map(([label,items])=>
          <div className="navigation-group" key={label} role="group" aria-label={label}>
            <span aria-hidden="true">{label}</span>
            {items.map(v=><button key={v} type="button" aria-current={v===view?'page':undefined} onClick={()=>navigate(v)}>{v}</button>)}
          </div>)}
      </nav>
      <div className="engine" aria-live="polite"><i className={ready?'online':''} aria-hidden="true"/>{ready?'Engine connected':loaded?'Engine offline':'Connecting…'}</div>
    </aside>
    <main ref={destination} id="main-content" tabIndex={-1}>
      <header>
        <h1>{view}</h1>
        <span className="badge warn">Historical simulation</span>
      </header>
      {connectionError && <p className="callout error" role="status">Could not refresh research data. Reconnecting automatically…</p>}
      {!formView && notice}
      {view==='Backtest Studio' && <p className="workspace-intro">Choose a strategy and a period of NIFTY market data. After the backtest, review the trades and see how costs affected performance.</p>}
      {view==='Experiments' && <p className="workspace-intro">Test different settings for the same strategy. Compare the variants on profit, risk and consistency.</p>}
      {view==='Results & Export' && needsLinkedJob && !job && <p className="callout" role="status">{linkedJobError||'Loading saved job…'}</p>}

      {(view==='Backtest Studio'||view==='Experiments') && <form className="panel studio-form" onSubmit={launch}>
        <h2>{view==='Experiments'?'Choose a strategy to test':'Set up a backtest'}</h2>
        <div className="fields">
          <label htmlFor="strategy-select">Strategy
            <select id="strategy-select" name="strategy" autoComplete="off" value={id} onChange={e=>{setId(e.target.value);setParams({});setGrid({});setGridError('');setSelector('')}} required>
              {!strategies.length && <option value="">Loading strategies…</option>}
              {strategies.map(s=><option key={s.id} value={s.id}>{strategyName(s.id)}</option>)}
            </select>
          </label>
          <label htmlFor="dataset-select"><span id="dataset-label">Historical market data</span>
            <select id="dataset-select" name="dataset" aria-labelledby="dataset-label" aria-describedby={selectedDataset?.terms_id?"snapshot-terms":undefined} autoComplete="off" value={dataset} onChange={e=>setDataset(e.target.value)} required>
              <option value="">{loaded?'Select a snapshot':'Loading snapshots…'}</option>
              {datasets.map(d=><option key={d.id} value={d.id}>{datasetLabel(d)}</option>)}
            </select>
            {selectedDataset?.terms_id && <small className="snapshot-terms" id="snapshot-terms">Terms <code>{selectedDataset.terms_id}</code></small>}
          </label>
        </div>
        {loaded && !datasets.length && <p className="muted">Import historical market data to run a backtest. <button type="button" onClick={()=>navigate('Data Manager')}>Open Data Manager</button></p>}
        {selectedSignal && <section className="strategy-guide" aria-label="Strategy rules">
          <div><span className="eyebrow">Strategy rules</span><h3>{strategyName(id)}</h3></div>
          <p>NIFTY spot signals · 1-minute bars · Intraday option buys</p>
          <dl>
            <div><dt>Entry signal</dt><dd>{selectedSignal}</dd></div>
            <div><dt>Contract</dt><dd>{selector ? `Choose the strike by ${selectorLabels[selector].toLowerCase()}.` : 'Buy the nearest verified expiry at the strategy’s default strike.'}</dd></div>
            <div><dt>Exit</dt><dd>Option stop, profit target, risk limit or scheduled square-off.</dd></div>
          </dl>
        </section>}
        {dates}
        <details>
          <summary>Special sessions (excluded by default)</summary>
          <p className="muted">Add an exchange-verified special session and enter its cutoffs in IST.</p>
          {special.map((session,i)=><fieldset className="session-fields" key={session.id}>
            <legend>Special session {i+1}</legend>
            <div className="fields">
              <label>Date<input type="date" value={session.date} required onChange={e=>{
                setSpecial(special.map(row=>row.id===session.id?{...row,date:e.target.value}:row))
                setSpecialError('')
              }}/></label>
              {Object.entries(cutoffFields).map(([field,label])=>{
                const key=field as keyof Cutoffs
                return <label key={key}>{label}<input type="time" value={session[key]} required
                  onChange={e=>setSpecial(special.map(row=>row.id===session.id?{...row,[key]:e.target.value}:row))}/></label>
              })}
            </div>
            <button type="button" onClick={()=>{setSpecial(special.filter(row=>row.id!==session.id));setSpecialError('')}}>Remove session {i+1}</button>
          </fieldset>)}
          {specialError && <p className="field-error" role="alert">{specialError}</p>}
          <button type="button" disabled={special.length>=64} onClick={()=>setSpecial([
            ...special,{id:nextSessionId.current++,date:'',entry_until:'',exit_at:'',square_off_cutoff:''},
          ])}>Add special session</button>
        </details>
        <div className="param-slot">
          {selected ? <div className="fields">
            {Object.entries(selected.parameters).map(([k,v])=><label key={k} htmlFor={`param-${k}`}><span id={`param-label-${k}`}>{parameterLabel(k)}</span>
              <input id={`param-${k}`} name={`param_${k}`} aria-labelledby={`param-label-${k}`} aria-describedby={parameterHelp[k]?`param-help-${k}`:undefined} type="number" step="any" autoComplete="off" value={params[k]??v} onChange={e=>setParams({...params,[k]:Number(e.target.value)})}/>
              {parameterHelp[k] && <small className="muted" id={`param-help-${k}`}>{parameterHelp[k]}</small>}
            </label>)}
          </div> : !loaded ? <p className="muted" aria-live="polite">Loading strategy parameters…</p> : null}
        </div>
        {selected?.kind==='python' && <details className="advanced-settings"><summary>Advanced strike selection</summary>
          <label htmlFor="strike-selector">Strike selection
            <select id="strike-selector" name="selector" autoComplete="off" value={selector} onChange={e=>{setSelector(e.target.value);setTarget(e.target.value.includes('delta')?.5:100)}}>
              <option value="">Use the strategy’s default strike</option>
              <option value="premium">Target premium (research only)</option>
              <option value="calculated_delta">Calculated delta (research only)</option>
              <option value="recorded_delta">Recorded delta (research only)</option>
            </select>
          </label>
          {selector && <div className="fields">
            <label htmlFor="selector-target">{selector==='premium'?'Target premium (₹)':'Delta magnitude (0–1)'}<input id="selector-target" name="selector_target" type="number" step="any" min={0} max={selector==='premium'?undefined:1} required autoComplete="off" value={target} onChange={e=>setTarget(Number(e.target.value))}/></label>
            <label htmlFor="selector-band">Strike band ±<input id="selector-band" name="selector_band" type="number" min="0" max="10" autoComplete="off" value={strikeBand} onChange={e=>setStrikeBand(Number(e.target.value))}/></label>
            {selector==='calculated_delta' && <label htmlFor="selector-rate">Annual rate (decimal)<input id="selector-rate" name="selector_rate" type="number" step=".001" autoComplete="off" value={rate} onChange={e=>setRate(Number(e.target.value))}/></label>}
          </div>}
        </details>}
        {view==='Experiments' && <>
          {selected && Object.keys(selected.parameters).length>0 && <fieldset className="session-fields">
            <legend>Test different settings</legend>
            <p className="muted" id="grid-help">Enter comma-separated values to test, or leave a field blank to use the value above.</p>
            <p aria-live="polite">{plural(Object.keys(selected.parameters).reduce((count,key)=>
              count*Math.max(1,(grid[key]??'').split(',').filter(item=>item.trim()).length),1),'configuration','configurations')}</p>
            <div className="fields">
              {Object.keys(selected.parameters).map(key=><label key={key} htmlFor={`grid-${key}`}>
                {parameterLabel(key)} values
                <input id={`grid-${key}`} aria-describedby="grid-help" value={grid[key]??''} onChange={e=>{
                  setGrid({...grid,[key]:e.target.value});setGridError('')
                }}/>
              </label>)}
            </div>
          </fieldset>}
          {gridError && <p className="field-error" role="alert">{gridError}</p>}
          <details className="advanced-settings"><summary>Advanced scoring and validation</summary>
          <p className="muted">Weights set how much each metric influences the ranking. Trade count and drawdown are eligibility limits.</p>
          <div className="fields">
            {Object.entries(weights).map(([k,v])=><label key={k} htmlFor={`weight-${k}`}>{weightLabels[k]} weight
              <input id={`weight-${k}`} name={`weight_${k}`} type="number" min={0} autoComplete="off" value={v} onChange={e=>setWeights({...weights,[k]:Number(e.target.value)})}/>
            </label>)}
          </div>
          <div className="fields">
            <label htmlFor="min-trades">Minimum trades<input id="min-trades" name="minimum_trades" type="number" min={1} autoComplete="off" value={minimum} onChange={e=>setMinimum(Number(e.target.value))}/></label>
            <label htmlFor="max-drawdown">Maximum drawdown (%)<input id="max-drawdown" name="maximum_drawdown" type="number" min={1} max={100} autoComplete="off" value={maximum} onChange={e=>setMaximum(Number(e.target.value))}/></label>
          </div>
          <label className="check" htmlFor="walk-forward"><input id="walk-forward" name="walk_forward" type="checkbox" checked={forward} aria-describedby={forward?"forward-history":undefined} onChange={e=>setForward(e.target.checked)}/><span>Walk-forward over 60 full calendar months</span></label>
          {forward && <p id="forward-history" className={forwardDatesInvalid?'field-error':coveredMonths<60?'callout warn':'muted'}>
            {forwardDatesInvalid
              ? `Choose exactly 60 full calendar months, from the first day of a month to the last day of the final month. This snapshot has ${selectedDataset?.months.length??0} imported months.`
              : `This snapshot includes ${coveredMonths} of the 60 requested months. Imported months can still contain gaps.`}
          </p>}
          {forward && <p className="muted" id="holdout-help">The final year stays sealed. Review the experiment in Validation Lab before opening it.</p>}
          </details>
        </>}
        {notice}
        <button className="primary" type="submit" disabled={!ready||busy||!dataset||!id||forwardDatesInvalid}>
          {busyAction==='backtest'||busyAction==='experiment'?'Starting…':view==='Experiments'?'Run experiment':'Run backtest'}
        </button>
      </form>}

      {view==='Data Manager' && <div className="grid">
        <section className="panel">
          <h2>Historical market data</h2>
          <p className="muted">These snapshots contain imported NIFTY spot and option candles. Results show whether your strategy had the data it needed.</p>
          <button type="button" disabled={busy||!ready} onClick={()=>void submit('import','/datasets/import',{},false)}>
            {busyAction==='import'?'Importing…':'Import local cache'}
          </button>
          <ul className="dataset-list">
            {loaded && !datasets.length && <li className="muted">No snapshots imported yet.</li>}
            {datasets.map(d=><li key={d.id}>
              <div><code title={d.id}>{d.id.slice(0,12)}</code> {d.repaired && <span className="badge ok">Repaired snapshot</span>} {d.terms_id && <span className="muted">terms <code translate="no">{d.terms_id}</code></span>}</div>
              <div>{formatMonths(d.months)}</div>
              {d.months.length>3 && <details><summary>Show all {d.months.length} months</summary><p className="muted mono">{d.months.join(', ')}</p></details>}
              {d.imported && <details><summary>Imported rows by month</summary><ul>
                {Object.entries(d.imported).map(([table,months])=><li key={table}>{table==='index_1m'?'Spot':'Options'}: {months.map(m=>`${m.month} (${intFmt.format(m.rows)})`).join(', ')}</li>)}
              </ul></details>}
            </li>)}
          </ul>
        </section>
        <section className="panel">
          <h2>Historical downloads</h2>
          {dates}
          <label htmlFor="dl-band">Strike band ±<input id="dl-band" name="band" type="number" min="0" max="10" autoComplete="off" value={band} onChange={e=>{setBand(Number(e.target.value));setPreview(undefined)}}/></label>
          <div className="actions">
            <button type="button" disabled={!ready||busy} onClick={runPreview}>{busyAction==='preview'?'Estimating…':'Estimate requests'}</button>
            {estimate && <button type="button" className="primary" disabled={busy} onClick={()=>void submit('download','/downloads',downloadSpec)}>
              {busyAction==='download'?'Starting…':(estimate.pending_requests<estimate.planned_requests?'Resume download':'Start download')}
            </button>}
          </div>
          <p className="muted">Run vendor downloads outside NSE market hours (08:55–16:00 IST Mon–Fri). Daily Dhan Data API limit is 100,000 requests.</p>
          {estimate && <p aria-live="polite">{intFmt.format(estimate.pending_requests)} of {intFmt.format(estimate.planned_requests)} requests pending across {plural(estimate.windows,'batch','batches')} before retries.{!estimate.cache_checked && ' Cache unavailable during estimate.'}</p>}
        </section>
      </div>}

      {showJobPicker && recentJobs}
      {view==='Results & Export' && job && <section className="panel">
        <h2>{savedStrategy ? `${strategyName(savedStrategy)}${job.operation==='experiment'?' experiment':''}` : 'Run details'}</h2>
        {job.status==='complete' && ['backtest','experiment'].includes(job.operation) &&
          <div className="actions"><button type="button" onClick={()=>navigate('Validation Lab',job.id)}>Open Validation Lab</button>
            {run&&<button type="button" onClick={()=>{setCompareIds([run]);setComparison(null);navigate('Strategy Comparison')}}>Compare this run</button>}</div>}
        {savedStrategy && <p className="muted">Base settings · {runConfiguration(runSpec)}</p>}
        {evidence.map(([name,value])=><div className="evidence-verdict" key={name}>
          <strong>Research verdict · {humanStatus(value.decision_status).toLowerCase()}{evidence.length>1?` · ${name}`:''}</strong>
          {value.decision_reasons.length>0 && <p className="muted">{value.decision_reasons.map(humanReason).join(' · ')}</p>}
        </div>)}
          <div className="actions">
            <span className={`badge ${statusTone(jobStatus)}`}>Execution {humanStatus(jobStatus).toLowerCase()}</span>
            <span className="run-title">{jobSummary(job).action}{jobSummary(job).dates!=='—' && ` (${jobSummary(job).dates})`}</span>
            <code className="muted" title={job.id}>{job.id.slice(0,8)}</code>
          </div>
          {['queued','running'].includes(job.status) && job.progress && <p className="muted" aria-live="polite">{job.progress}</p>}
          {netPnl!==undefined && <div className="metric-block">
            <h3>Backtest performance</h3>
            <dl className="summary-grid performance-summary">
              <div><dt>Net P&amp;L after charges</dt><dd className={netPnl>=0?'pos':'neg'}>{rupee.format(netPnl)}</dd></div>
              <div><dt>Starting capital</dt><dd>{effectiveCapital===undefined?'Unavailable':rupee.format(effectiveCapital)}</dd></div>
              <div><dt>Closed trades</dt><dd>{tradeCount===undefined?'Unavailable':intFmt.format(tradeCount)}</dd></div>
              <div><dt>Profitable trades</dt><dd>{performance?.win_rate!=null?`${performance.win_rate.toFixed(1)}%`:equity.length?`${(100*wins/equity.length).toFixed(1)}%`:'—'}</dd></div>
              <div><dt>Worst drawdown after trade exits</dt><dd>{effectiveCapital && equity.length?formatDrawdownPct(closedDrawdown):'—'}</dd></div>
            </dl>
            <p className="muted">Drawdown measures the largest percentage fall from a previous account peak. The figure above uses account values after each trade closes.</p>
          </div>}
          <Equity points={equity}/>
          {hasGaps && readiness && <p className="callout warn" role="note">
            {readiness.candidate_windows.status==='ready'
              ? `Required trading windows passed (${intFmt.format(readiness.candidate_windows.ready??0)} of ${intFmt.format(readiness.candidate_windows.total??0)}), `
              : ''}
            {typeof readiness.missing_slots==='number' && readiness.missing_slots>0
              ? `${plural(readiness.missing_slots,'full-day option slot','full-day option slots')} remain incomplete`
              : ''}
            {readiness.raw_option_gaps && readiness.raw_option_gaps.series_with_minute_gaps>0
              ? ` (${plural(readiness.raw_option_gaps.total_missing_minutes??0,'missing minute bar','missing minute bars')} across ${intFmt.format(readiness.raw_option_gaps.series_with_minute_gaps)} series)`
              : ''}. Earlier-entry or option-warmup strategies are not covered on those sessions.
          </p>}
          {readiness && <details className="advanced-settings"><summary>Data quality and replay checks</summary>
            <dl className="summary-grid">
              <div><dt>Imported months</dt><dd>{formatMonths(readiness.imported.matching_months)}</dd></div>
              <div><dt>Required trading windows</dt><dd>{readiness.candidate_windows.status==='not_evaluated'?'Checked during Python replay':readiness.candidate_windows.status==='no_candidates'?'0 candidates':`${intFmt.format(readiness.candidate_windows.ready??0)} of ${intFmt.format(readiness.candidate_windows.total??0)} ready`}</dd></div>
              <div><dt>Preparation</dt><dd>{humanStatus(readiness.preparation)}</dd></div>
              <div><dt>Replay</dt><dd>{humanStatus(readiness.replay)}</dd></div>
              {typeof readiness.missing_slots==='number' && <div><dt>Incomplete full-day slots</dt><dd>{intFmt.format(readiness.missing_slots)}</dd></div>}
              {readiness.raw_option_gaps && <div><dt>Raw series with gaps</dt><dd>{intFmt.format(readiness.raw_option_gaps.series_with_minute_gaps)} of {intFmt.format(readiness.raw_option_gaps.series_checked)}{readiness.raw_option_gaps.total_missing_minutes!==undefined?` (${plural(readiness.raw_option_gaps.total_missing_minutes,'bar','bars')})`:''}</dd></div>}
              {effectiveCapital!==undefined && <div><dt>Starting capital</dt><dd>{rupee.format(effectiveCapital)}</dd></div>}
              {effectiveSlippage!==undefined && <div><dt>Slippage</dt><dd>{plural(effectiveSlippage,'tick','ticks')}</dd></div>}
            </dl>
            {readiness.imported.matching_months.length>3 && <details><summary>Show all {readiness.imported.matching_months.length} imported months</summary><p className="muted mono">{readiness.imported.matching_months.join(', ')}</p></details>}
            {readiness.raw_option_gaps && readiness.raw_option_gaps.series_with_minute_gaps>0 && <GapTable gaps={readiness.raw_option_gaps}/>}
          </details>}
          {evidence.some(([, value])=>value.performance) && <details className="advanced-settings">
            <summary>Charges and intratrade risk</summary>
            {evidence.map(([name,value])=>value.performance && <dl key={name} className="summary-grid">
              <div><dt>Gross P&amp;L</dt><dd>{rupee.format(value.performance.gross_pnl??0)}</dd></div>
              <div><dt>Charges</dt><dd>{rupee.format(value.performance.total_charges??0)}</dd></div>
              <div><dt>Mark-to-market drawdown</dt><dd>{formatDrawdownPct(value.risk?.max_drawdown_pct)}</dd></div>
            </dl>)}
          </details>}
          {!!yamlComparison?.warnings?.length && <p className="callout warn">{yamlComparison.warnings.map(humanReason).join(' · ')}</p>}
          {expRanked && <><p className="muted">Drawdown uses balances after trades close. Profit factor divides total gains by total losses, using trade outcomes after charges.</p>{expRanked.length===0 && <p className="callout warn">No tested settings met the scoring requirements. Review the excluded variants below.</p>}
            <ParameterGrid key={job.id} rows={expRanked.map(row=>({parameters:row.parameters,pnl:row.net_pnl}))}/>
            <VariantTable title="Ranked variants" rows={expRanked}/></>}
          {expExcluded && <VariantTable title="Excluded variants" rows={expExcluded}/>}
          {expFolds && <>
            <h3>Walk-forward folds</h3>
            <div className="scroll"><table><thead><tr><th>Fold</th><th>Test window</th><th>Status</th><th className="num">Opening cash</th><th className="num">Closing cash</th><th className="num">Trades</th><th className="num">Net P&amp;L</th><th>Note</th></tr></thead><tbody>
              {expFolds.map((f,i)=><tr key={i}><td className="num">{i+1}</td><td className="mono">{f.test_start} to {f.test_end}</td><td><span className={`badge ${statusTone(f.status)}`}>{humanStatus(f.status)}</span></td><td className="num">{rupee.format(f.opening_cash)}</td><td className="num">{f.closing_cash!==undefined?rupee.format(f.closing_cash):'—'}</td><td className="num">{f.test?intFmt.format(f.test.trades):'—'}</td><td className={`num ${f.test?(f.test.net_pnl>=0?'pos':'neg'):''}`}>{f.test?rupee.format(f.test.net_pnl):'—'}</td><td className="wrap">{f.reason?humanReason(f.reason):'—'}</td></tr>)}
            </tbody></table></div>
            <p className="muted">Final holdout: {typeof expHoldout==='string'?expHoldout:expHoldout?`${rupee.format(expHoldout.net_pnl)} across ${plural(expHoldout.trades,'trade','trades')} (${expHoldout.verified?'verified':'incomplete'})`:'—'}</p>
            {expFinal && <><VariantTable title="Final training ranked" rows={expFinal.ranked}/><VariantTable title="Final training excluded" rows={expFinal.excluded}/></>}
          </>}
          {downloadCoverage && <><p>{intFmt.format(downloadCoverage.series_with_minute_gaps)} of {intFmt.format(downloadCoverage.series_checked)} downloaded series windows have minute gaps.</p><GapTable gaps={downloadCoverage}/></>}
          {typeof job.result?.error==='string' && <pre className="callout error">{job.result.error}</pre>}
          {job.error && <p className="callout error">{job.error}</p>}
          {(job.operation==='download' && ['interrupted','cancelled','failed'].includes(job.status) || ['queued','running'].includes(job.status)) && <div className="actions">
            {job.operation==='download' && ['interrupted','cancelled','failed'].includes(job.status) && <button type="button" onClick={()=>void submit('resume',`/jobs/${job.id}/resume`,{})}>Resume download</button>}
            {['queued','running'].includes(job.status) && <button type="button" onClick={()=>request(`/jobs/${job.id}/cancel`,{}).catch(e=>setError(e.message))}>Stop after batch</button>}
          </div>}
          {run && <details className="advanced-settings">
            <summary>Export to OpenAlgo Analyzer</summary>
            {researchOnly ? <p className="muted">The selected strike or session rules are research only and cannot be exported to OpenAlgo.</p>
              : job.result?.status!=='complete' ? <p className="muted">Export requires a completed run with full replay evidence.</p>
              : <>
                <p className="muted" id="analyzer-help">Completed replay allows log-only export, even when the research verdict is inconclusive. Orders and live mode are disabled in the script.</p>
                <button type="button" aria-describedby="analyzer-help" disabled={busy} onClick={()=>void submit('export','/exports',{run})}>
                  {busyAction==='export'?'Preparing…':'Prepare Analyzer export'}
                </button>
              </>}
          </details>}
          {typeof job.result?.export==='string' && <p><a href={`${API}/exports/${job.result.export}/script`}>Download Python strategy</a> for manual upload in OpenAlgo (orders disabled, live disabled).</p>}

          {trades.length>0 && <>
            <h3>Trade log</h3>
            <p className="muted">Select an option contract to see the entry signal, exit reason and price charts.</p>
            <div className="scroll outcome-scroll"><table className="outcome-table"><thead><tr>
              <th>Contract</th>{([['entry_ts','Time (IST)'],['entry_price','Entry'],['exit_price','Exit']] as const).map(([key,label])=>
                <th key={key} className="num wide-column" aria-sort={tradeSort?.key===key?(tradeSort.descending?'descending':'ascending'):'none'}>
                  <button className="table-sort" type="button" onClick={()=>{setTradeSort({key,descending:tradeSort?.key===key&&!tradeSort.descending});setOffset(0)}}>{label}</button>
                </th>)}<th className="wide-column">Reason</th><th className="num" aria-sort={tradeSort?.key==='net_pnl'?(tradeSort.descending?'descending':'ascending'):'none'}>
                  <button type="button" className="table-sort" onClick={()=>{setTradeSort({key:'net_pnl',descending:tradeSort?.key!=='net_pnl'||!tradeSort.descending});setOffset(0)}}>Net P&amp;L</button>
                </th>
            </tr></thead><tbody>
              {trades.map((t,i)=>{
                const index=Number(t.source_index??offset+i)
                const selected=index===tradeIndex
                const time=`${formatTs(t.entry_ts)}–${formatTs(t.exit_ts)}`
                return <tr key={index} className={selected?'selected-trade':undefined}>
                  <td>
                    <button type="button" id={`trade-${index}`} className="contract-btn" aria-pressed={selected}
                      aria-label={`${contractLabel(t)}, entry ${formatTs(t.entry_ts)} IST, trade ${index+1}`}
                      onClick={()=>{
                        if (selected) tradeHeading.current?.focus()
                        else {setTrade(t);setTradeIndex(index)}
                      }}>{contractLabel(t)}<small>{formatDateShort(t.entry_ts)} · {formatTs(t.entry_ts)} IST</small></button>
                    <details className="compact-details">
                      <summary>Trade prices and exit</summary>
                      <dl><dt>Session (IST)</dt><dd>{formatDateShort(t.entry_ts)} · {time}</dd><dt>Entry</dt><dd>{formatPrice(t.entry_price)}</dd>
                        <dt>Exit</dt><dd>{formatPrice(t.exit_price)}</dd><dt>Reason</dt><dd>{tradeReason(t)}</dd></dl>
                    </details>
                  </td>
                  <td className="num wide-column">{time}</td>
                  <td className="num wide-column">{formatPrice(t.entry_price)}</td>
                  <td className="num wide-column">{formatPrice(t.exit_price)}</td>
                  <td className="wrap wide-column">{tradeReason(t)}</td>
                  <td className={`num ${Number(t.net_pnl)>=0?'pos':'neg'}`}>{rupee.format(Number(t.net_pnl))}</td>
                </tr>
              })}
            </tbody></table></div>
            <div className="actions">
              <button type="button" disabled={!offset} onClick={()=>page(offset-100)}>Previous page</button>
              <span className="muted mono">{intFmt.format(offset+1)}–{intFmt.format(offset+trades.length)} of {intFmt.format(total)}</span>
              <button type="button" disabled={offset+trades.length>=total} onClick={()=>page(offset+100)}>Next page</button>
            </div>
            {trade && <div className="metric-block">
              <h3 ref={tradeHeading} tabIndex={-1}>Selected trade · {contractLabel(trade)}</h3>
              <a href={`#trade-${tradeIndex}`} onClick={e=>{
                e.preventDefault()
                document.getElementById(`trade-${tradeIndex}`)?.focus()
              }}>Back to selected trade in table</a>
              <dl className="trade-explanation">
                <div><dt>Why it entered</dt><dd>{tradeSignal??'This strategy has no entry explanation in Prism.'}</dd>
                {trade.decision_ts ? <dd className="muted">Signal bar · {formatDateShort(trade.decision_ts)} at {formatTs(trade.decision_ts)} IST</dd> : null}</div>
                <div><dt>Why it exited</dt><dd>{tradeReason(trade)}</dd></div>
              </dl>
              <dl className="summary-grid">
                <div><dt>Trading date (IST)</dt><dd>{formatDateShort(trade.entry_ts)}</dd></div>
                <div><dt>Entry time / price</dt><dd>{formatTs(trade.entry_ts)} IST, {formatPrice(trade.entry_price)}</dd></div>
                <div><dt>Exit time / price</dt><dd>{formatTs(trade.exit_ts)} IST, {formatPrice(trade.exit_price)}</dd></div>
                <div><dt>Quantity</dt><dd>{intFmt.format(Number(trade.qty))}</dd></div>
                <div><dt>Gross / Costs / Net</dt><dd>{rupee.format(Number(trade.gross_pnl))} / {rupee.format(Number(trade.cost??trade.costs??0))} / {rupee.format(Number(trade.net_pnl))}</dd></div>
              </dl>
            </div>}
            {trade && tape && <><Candles signal={Number(trade.decision_ts)||undefined} bars={tape.spot} title="NIFTY spot" tape={tape}/><Candles signal={Number(trade.decision_ts)||undefined} bars={tape.option} title="Fixed option contract" tape={tape}/></>}
            {trade && <details><summary>Raw trade record (JSON)</summary><pre aria-label="Selected trade">{JSON.stringify(trade,null,2)}</pre></details>}
          </>}
          {job.result && <details><summary>Raw run evidence and metrics (JSON)</summary><pre>{JSON.stringify(job.result,null,2)}</pre></details>}
      </section>}

      {(view==='Results & Export'||view==='Strategy Comparison') && <section className="panel">
        <h2 id="compare-runs" tabIndex={-1}>Compare completed runs</h2>
        <p className="muted comparison-help">Select 2–10 runs. They must share the same snapshot, dates, session cutoffs, engine, capital and slippage.</p>
        {!eligibleJobs.length && <p className="muted">No completed runs are available for comparison.</p>}
        {eligibleJobs.map(j=>{
          const rid = String(j.result?.run)
          const checked=compareIds.includes(rid)
          const blocked=comparisonBlocked(j)
          const sum = jobSummary(j)
          return <label key={j.id} className="check" htmlFor={`cmp-${rid}`}>
            <input id={`cmp-${rid}`} name={`compare_${rid}`} type="checkbox" checked={checked} disabled={busy||(!checked&&(!!blocked||compareIds.length>=10))} onChange={e=>{
              setComparison(null);setError('')
              if (!e.target.checked && compareIds.length===1) setComparisonSettings(undefined)
              setCompareIds(e.target.checked?[...compareIds,rid]:compareIds.filter(x=>x!==rid))
            }}/>
            <span>{sum.action} ({sum.dates}, snapshot {sum.snap}) · <code title={rid}>{shortJobId(rid,jobs)}</code>
              <small className="comparison-config">{runConfiguration(j.request)}</small>
              {blocked && <small className="comparison-config comparison-reason">{blocked}</small>}
            </span>
          </label>
        })}
        <div className="actions">
          <button type="button" disabled={compareIds.length<2 || busy || compareIds.some(id=>{
            const candidate=eligibleJobs.find(j=>j.result?.run===id)
            return !candidate || !!comparisonBlocked(candidate)
          })} onClick={()=>{
            setComparison(null);setError('');setBusyAction('compare')
            request<ComparisonItem[]>('/comparisons',compareIds).then(setComparison).catch(e=>setError(e.message)).finally(()=>setBusyAction(''))
          }}>{busyAction==='compare'?'Comparing…':'Compare selected runs'}</button>
          {compareIds.length>0 && <button type="button" disabled={busy} onClick={()=>{
            setCompareIds([]);setComparison(null);setComparisonSettings(undefined)
          }}>Clear comparison selection</button>}
        </div>
        {comparison!==null && <>
          <ComparisonChart items={comparison}/>
          {comparison[0]?.capital!==undefined && comparison[0]?.slippage_ticks!==undefined &&
            <p className="muted">Shared basis: starting capital {rupee.format(comparison[0].capital)}, slippage {plural(comparison[0].slippage_ticks,'tick','ticks')}</p>}
          <label>Sort comparison<select value={comparisonSort} onChange={e=>setComparisonSort(e.target.value as typeof comparisonSort)}>
            <option value="chosen">Selection order</option><option value="net">Highest net P&amp;L</option>
          </select></label>
          <div className="scroll"><table><thead><tr><th>Run ID</th><th>Strategy</th><th className="num">Trades</th><th className="num">Net P&amp;L</th><th className="num">Return</th><th className="num">Mark-to-market drawdown</th><th className="num">Profit factor</th><th>Status and notes</th></tr></thead><tbody>
            {comparison.map(item=>{
              const yamlMap = item.comparison.strategies as Record<string,YamlStrategySummary>|undefined
              const yamlRep = yamlMap ? yamlMap[item.strategy] ?? Object.values(yamlMap)[0] : undefined
              const net = yamlRep ? yamlRep.performance?.net_pnl : item.comparison.net_pnl as number|undefined
              const count = yamlRep ? yamlRep.performance?.trade_count : item.comparison.trades as number|undefined
              const note = yamlRep
                ? `${humanStatus(yamlRep.decision_status)}${yamlRep.decision_reasons.length?': '+yamlRep.decision_reasons.map(humanReason).join('; '):''}`
                : (item.comparison.warnings as string[]|undefined)?.join('; ') || 'Python replay complete'
              return {item,net,node:<tr key={item.id}><td className="mono">{item.id.slice(0,8)}</td>
                <td className="wrap">{strategyName(item.strategy)}</td><td className="num">{count!==undefined?intFmt.format(count):'—'}</td>
                <td className={`num ${net!==undefined?(net>=0?'pos':'neg'):''}`}>{net!==undefined?rupee.format(net):'—'}</td>
                <td className="num">{net!==undefined&&item.capital?(100*net/item.capital).toFixed(2)+'%':'—'}</td>
                <td className="num">{formatDrawdownPct(yamlRep?.risk?.max_drawdown_pct)}</td>
                <td className="num">{yamlRep?.performance?.profit_factor?.toFixed(2)??'—'}</td><td className="wrap">{note}</td></tr>}
            }).sort((a,b)=>comparisonSort==='net'?(b.net??-Infinity)-(a.net??-Infinity):0).map(row=>row.node)}
          </tbody></table></div>
          <details><summary>Raw comparison (JSON)</summary><pre>{JSON.stringify(comparison,null,2)}</pre></details>
        </>}
      </section>}

      {view==='Validation Lab' && <ValidationLab jobs={jobs} initial={active} />}
      {view==='Settings' && <ValidationSettings />}
      {!showJobPicker && ['Backtest Studio','Data Manager','Experiments','Results & Export'].includes(view) && recentJobs}
    </main>
  </div>
}

createRoot(document.getElementById('root')!).render(<App/>)
