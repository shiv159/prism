import {useEffect,useState} from 'react'
import {Chart,chartBase,chartText} from './chart'
import {strategyName} from './trader'

type Job={id:string,operation:string,status:string,progress?:string,error?:string,
  request?:{strategy?:string,run?:string|{strategy?:string},source?:string},
  result?:Record<string,unknown>}
type Profile={version:number,thresholds:Record<string,[number,number]>,simulation:Record<string,number>}
type Metric={value:number|null,reason?:string,usable?:number,total?:number,
  histogram?:[number,number][],observed?:number,benchmark?:number}
type WindowReport={label:string,start?:string,end?:string,sessions?:number,reason?:string,
  basis?:string,
  trial_count:number,usable_trials:number,preliminary?:boolean,parameters?:Record<string,number>,
  archived_attempts?:Record<string,number>,
  performance?:{net_pnl:number,drawdown:number,trades:number},stability?:number|null,
  concentration?:number,monthly_returns?:[string,number][],
  regimes?:Record<string,{sessions:number,return:number}>,
  stress?:{scenario:string,pnl:number|null,reason?:string}[],
  stress_baseline_delta?:number|null,
  parameter_grid?:{parameters:Record<string,number>,pnl:number}[],
  pbo?:{weighted?:Metric,sharpe?:Metric,reason?:string,shared?:Record<string,Metric>},
  dsr?:Metric,benchmarks?:Record<string,Metric>,
  monte_carlo?:{drawdown_95:number,bands:[number,number,number,number][]}}
type Report={strategy:string,dataset:string,source:string,profile:Profile,windows:WindowReport[],
  folds:{test_start:string,test_end:string,status:string,test?:{net_pnl:number}}[],holdout?:unknown}

const rupee=new Intl.NumberFormat('en-IN',{style:'currency',currency:'INR'})
const percent=(n:number)=>new Intl.NumberFormat('en-IN',{style:'percent',maximumFractionDigits:2}).format(n)
const labels:Record<string,string>={pbo:'PBO',reality_check:'Reality Check',dsr:'Deflated Sharpe',
  forward:'Profitable forward quarters',stability:'Parameter stability',drawdown:'Maximum drawdown'}

async function api<T>(path:string,body?:unknown):Promise<T>{
  const response=await fetch('/api/v1'+path,body===undefined?undefined:{
    method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),
  })
  const result=await response.json()
  if (!response.ok) throw new Error(typeof result.detail==='string'?result.detail:'Request failed')
  return result
}

function assessment(key:string,value:number,profile:Profile){
  const [pass,review]=profile.thresholds[key]
  if (key==='drawdown') return value<=pass?'Pass':value<=review?'Review':'Fail'
  if (key==='pbo'||key==='reality_check') return value<pass?'Pass':value<=review?'Review':'Fail'
  return value>=pass?'Pass':value>=review?'Review':'Fail'
}

function Evidence({metric,name,method,profile,format=percent}:{
  metric?:Metric,name:string,method:string,profile:Profile,format?:(n:number)=>string,
}){
  const value=metric?.value
  const [pass,review]=profile.thresholds[method]
  const partial=metric?.usable!==undefined&&metric.total!==undefined&&metric.usable<metric.total
  return <tr>
    <th scope="row">{name}</th><td className="num">{value==null?'Unavailable':format(value)}</td>
    <td className="num">{format(pass)} / {format(review)}</td>
    <td>{value==null?'Unavailable':assessment(method,value,profile)} {partial&&<span className="badge warn">Partial evidence</span>}</td>
    <td>{metric?.usable!==undefined&&<span>{metric.usable} / {metric.total} usable · {metric.total?percent(metric.usable/metric.total):'—'} </span>}{metric?.reason}</td>
  </tr>
}

function Bars({title,rows,format=rupee.format}:{
  title:string,rows:[string,number|null][],format?:(n:number)=>string,
}){
  if (!rows.length) return null
  return <section className="chart"><h3>{title}</h3>
    <Chart title={title} option={{...chartBase,xAxis:{type:'category',data:rows.map(([name])=>name),axisLabel:chartText},
      yAxis:{type:'value',axisLabel:chartText},series:[{type:'bar',data:rows.map(([,value])=>value),itemStyle:{color:'#6db3ba'}}]}}/>
    <details><summary>Exact values</summary><table><tbody>{rows.map(([name,value],i)=><tr key={i}>
      <th scope="row">{name}</th><td className="num">{value===null?'Unavailable':format(value)}</td>
    </tr>)}</tbody></table></details>
  </section>
}

export function ParameterGrid({rows}:{rows:NonNullable<WindowReport['parameter_grid']>}){
  const [choice,setChoice]=useState(0)
  const keys=Object.keys(rows[0]?.parameters??{}).filter(key=>
    new Set(rows.map(row=>row.parameters[key])).size>1)
  const title='Parameter variants'
  if(keys.length!==2) return <Bars title={title} rows={rows.map(row=>[
    Object.entries(row.parameters).map(([k,v])=>k+' '+v).join(', ')||'Default',row.pnl])}/>
  const [x,y]=keys
  const xs=[...new Set(rows.map(row=>row.parameters[x]))].sort((a,b)=>a-b)
  const ys=[...new Set(rows.map(row=>row.parameters[y]))].sort((a,b)=>a-b)
  const scale=Math.max(1,...rows.map(row=>Math.abs(row.pnl)))
  const row=rows[Math.min(choice,rows.length-1)]
  return <section className="chart"><h3>{title}</h3>
    <Chart title="Parameter grid ranked by net P&L" onSelect={setChoice} option={{
      ...chartBase,grid:{left:72,right:24,top:24,bottom:84},
      xAxis:{type:'category',name:x,data:xs.map(String),axisLabel:chartText},
      yAxis:{type:'category',name:y,data:ys.map(String),axisLabel:chartText},
      visualMap:{min:-scale,max:scale,orient:'horizontal',left:'center',bottom:0,
        textStyle:chartText,inRange:{color:['#a75250','#263039','#57917e']}},
      series:[{type:'heatmap',data:rows.map(r=>[xs.indexOf(r.parameters[x]),ys.indexOf(r.parameters[y]),r.pnl])}],
    }}/>
    <label>Inspect variant<select value={choice} onChange={e=>setChoice(Number(e.target.value))}>
      {rows.map((r,i)=><option key={i} value={i}>{x} {r.parameters[x]} · {y} {r.parameters[y]}</option>)}
    </select></label>
    <p className="mono" role="status">{x} {row.parameters[x]} · {y} {row.parameters[y]} · {rupee.format(row.pnl)}</p>
    <details><summary>Exact values</summary><table><thead><tr><th>{x}</th><th>{y}</th><th>Net P&amp;L</th></tr></thead>
      <tbody>{rows.map((r,i)=><tr key={i}><td className="num">{r.parameters[x]}</td>
        <td className="num">{r.parameters[y]}</td><td className="num">{rupee.format(r.pnl)}</td></tr>)}</tbody></table></details>
  </section>
}

const tabs=['Overview','Robustness','Stress Tests','Walk-Forward','Statistical Evidence'] as const

export function ValidationLab({jobs,initial}:{jobs:Job[],initial?:string}){
  const sources=jobs.filter(j=>['backtest','experiment'].includes(j.operation)&&j.status==='complete')
  const [source,setSource]=useState('')
  const [compare,setCompare]=useState('')
  const [tab,setTab]=useState<typeof tabs[number]>('Overview')
  const [period,setPeriod]=useState('')
  const [report,setReport]=useState<Report>()
  const [other,setOther]=useState<Report>()
  const [pending,setPending]=useState<{source:string,id:string}>()
  const [error,setError]=useState('')
  const [holdoutConfirm,setHoldoutConfirm]=useState('')
  const selected=sources.find(j=>j.id===(source||initial))??sources[0]
  const reportId=jobs.find(j=>j.operation==='validation'&&j.status==='complete'&&j.result?.source===selected?.id)?.id
  const otherId=jobs.find(j=>j.operation==='validation'&&j.status==='complete'&&j.result?.source===compare)?.id
  const holdoutJob=jobs.find(j=>j.operation==='holdout'&&j.status==='complete'&&j.result?.source===selected?.id)
  const requested=pending?.source===selected?.id?pending:undefined
  const matching=jobs.find(j=>['queued','running'].includes(j.status)&&selected&&(
    (j.operation==='validation'&&j.request?.run===selected.id)||
    (j.operation==='holdout'&&j.request?.source===selected.id)))
  const running=matching??jobs.find(j=>j.id===requested?.id)
  const busy=running?['queued','running'].includes(running.status):!!requested
  useEffect(()=>{
    let active=true
    if (reportId) api<Report>('/validation/'+reportId+'/report').then(r=>{if(active)setReport(r)})
      .catch(e=>{if(active)setError(e.message)})
    return ()=>{active=false}
  },[reportId])
  useEffect(()=>{
    let active=true
    if(otherId) api<Report>('/validation/'+otherId+'/report').then(r=>{if(active)setOther(r)})
      .catch(e=>{if(active)setError(e.message)})
    return ()=>{active=false}
  },[otherId])

  async function launch(action:'report'|'holdout'){
    if (!selected||busy) return
    setError('')
    setPending({source:selected.id,id:''})
    try {setPending({source:selected.id,id:(await api<Job>('/validation/'+selected.id+'/'+action,{})).id})}
    catch(e){setPending(undefined);setError(String(e))}
  }
  const active=report?.source===selected?.id?report:undefined
  const window=active?.windows.find(w=>w.label===period)??active?.windows[0]
  const name=(j:Job)=>strategyName(j.request?.strategy??
    (typeof j.request?.run==='object'?j.request.run.strategy??'':''))
  const baseline=other?.source===compare?other:undefined
  const peer=window?.basis&&baseline?.dataset===active?.dataset?
    baseline?.windows.find(w=>w.start===window.start&&w.end===window.end&&w.basis===window.basis):undefined
  return <section className="panel validation">
    <div className="fields"><label>Strategy report<select value={selected?.id??''} onChange={e=>{setSource(e.target.value);setPeriod('');setCompare('');setHoldoutConfirm('')}}>
      {!sources.length&&<option value="">No completed runs</option>}
      {sources.map(j=><option key={j.id} value={j.id}>{name(j)} · {j.operation} · {j.id.slice(0,8)}</option>)}
    </select></label>
    {active&&<label>Evaluation window<select value={window?.label??''} onChange={e=>setPeriod(e.target.value)}>
      {active.windows.map(w=><option key={w.label}>{w.label}</option>)}
    </select></label>}
    </div>
    {selected&&<button className="primary" disabled={busy}
      onClick={()=>void launch('report')}>{active?'Regenerate validation report':'Run validation'}</button>}
    {running&&<p role="status">{running.progress??running.status} {running.error}</p>}
    {running&&['queued','running'].includes(running.status)&&<button type="button"
      onClick={()=>void api('/jobs/'+running.id+'/cancel',{}).catch(e=>setError(e.message))}>Cancel after current replay</button>}
    {error&&<p role="alert" className="callout error">{error}</p>}
    {!active&&<p className="muted">Select a backtest or experiment and run validation to review the available evidence.</p>}
    {active&&<>
      <h2>{strategyName(active.strategy)}</h2>
      <p className="muted">Within family · Profile v{active.profile.version} · Snapshot {active.dataset.slice(0,12)}</p>
      {window&&<p>{window.start} – {window.end} · {window.sessions??0} verified sessions · {window.usable_trials}/{window.trial_count} comparable trials
        {window.preliminary&&<span className="badge warn">Preliminary</span>}</p>}
      {window&&window.usable_trials<window.trial_count&&<p className="callout warn">Partial evidence. Some trials could not be included.</p>}
      <div className="validation-tabs" role="group" aria-label="Validation report sections">
        {tabs.map(t=><button key={t} aria-pressed={t===tab} onClick={()=>setTab(t)}>{t}</button>)}
      </div>
      {window?.reason&&<p className="callout warn">{window.reason}</p>}
      {tab==='Overview'&&<>
        <dl className="research-kpis">
          <div><dt>Net P&amp;L</dt><dd>{window?.performance?rupee.format(window.performance.net_pnl):'Unavailable'}</dd></div>
          <div><dt>Closed-trade drawdown</dt><dd>{window?.performance?percent(window.performance.drawdown/100):'Unavailable'}</dd></div>
          <div><dt>Trades</dt><dd>{window?.performance?.trades??'Unavailable'}</dd></div>
        </dl>
        {active.windows.length>1&&<div className="scroll"><table>
          <caption>Four-year and rolling evidence</caption>
          <thead><tr><th>Window</th><th>Weighted PBO</th><th>Sharpe PBO</th><th>Reality Check</th><th>Deflated Sharpe</th></tr></thead>
          <tbody>{active.windows.map(w=><tr key={w.label}><th scope="row"><button type="button"
            className="table-sort" onClick={()=>setPeriod(w.label)}>{w.label} · {w.start}–{w.end}</button></th>
            {[w.pbo?.weighted,w.pbo?.sharpe,w.benchmarks?.zero,w.dsr].map((metric,i)=><td key={i} className="num">
              {metric?.value==null?'Unavailable':i===2?metric.value.toFixed(4):percent(metric.value)}
              {metric?.usable!==undefined&&metric.total!==undefined&&metric.usable<metric.total&&
                <small className="muted"> · {metric.usable}/{metric.total} splits</small>}
            </td>)}</tr>)}</tbody>
        </table></div>}
        <label>Compare strategy family<select value={compare} onChange={e=>setCompare(e.target.value)}>
          <option value="">Select a validated report</option>
          {sources.filter(j=>j.id!==selected?.id&&jobs.some(v=>v.operation==='validation'&&v.result?.source===j.id))
            .map(j=><option key={j.id} value={j.id}>{name(j)} · {j.id.slice(0,8)}</option>)}
        </select></label>
        {compare&&(peer&&peer.performance&&window?.performance?<table>
          <thead><tr><th>Metric</th><th>{strategyName(active.strategy)}</th><th>{strategyName(baseline!.strategy)}</th></tr></thead>
          <tbody><tr><th>Net P&amp;L</th><td className="num">{rupee.format(window.performance.net_pnl)}</td><td className="num">{rupee.format(peer.performance.net_pnl)}</td></tr>
            <tr><th>Closed-trade drawdown</th><td className="num">{percent(window.performance.drawdown/100)}</td><td className="num">{percent(peer.performance.drawdown/100)}</td></tr>
            <tr><th>Trades</th><td className="num">{window.performance.trades}</td><td className="num">{peer.performance.trades}</td></tr>
            <tr><th>Comparable trials</th><td className="num">{window.usable_trials}/{window.trial_count}</td><td className="num">{peer.usable_trials}/{peer.trial_count}</td></tr>
          </tbody></table>:<p>A comparison requires matching snapshot, dates, engine, capital, and execution settings.</p>)}
        <Bars title="Monthly net returns" rows={window?.monthly_returns??[]} format={percent}/>
      </>}
      {tab==='Robustness'&&<>
        <p>Profitable nearby configurations · {window?.stability==null?'Unavailable':
          percent(window.stability)+' · '+assessment('stability',window.stability,active.profile)}</p>
        <p>Five best sessions contributed {window?.concentration==null?'an unavailable amount':percent(window.concentration)} of starting capital.</p>
        <Bars title="Market regimes by NIFTY daily return" rows={Object.entries(window?.regimes??{}).map(([k,v])=>[k,v.return])} format={percent}/>
        <ParameterGrid key={window?.label} rows={window?.parameter_grid??[]}/>
      </>}
      {tab==='Stress Tests'&&<>
        {!!window?.stress_baseline_delta&&<p className="callout warn">
          The fresh two-tick replay differs from the stored run by {rupee.format(window.stress_baseline_delta)}.
          Compare stress scenarios against the fresh replay.
        </p>}
        <Bars title="Execution scenarios" rows={(window?.stress??[]).map(r=>[r.scenario,r.pnl])}/>
        {(window?.stress??[]).filter(row=>row.reason).map(row=>
          <p key={row.scenario} className="callout warn">{row.scenario} · {row.reason}</p>)}
        {window?.monte_carlo&&<>
          <p>95th percentile simulated drawdown · {percent(window.monte_carlo.drawdown_95)}</p>
          <Chart title="Simulated return percentile paths" option={{...chartBase,legend:{textStyle:chartText},
            xAxis:{type:'value',name:'Session'},yAxis:{type:'value',axisLabel:{formatter:v=>percent(Number(v))}},
            series:[5,50,95].map((p,i)=>({name:p+'th percentile',type:'line',showSymbol:false,
              data:window.monte_carlo!.bands.map(row=>[row[0],row[i+1]])}))}}/>
          <details><summary>Simulation percentiles</summary><table><thead><tr><th>Session</th><th>5th</th><th>50th</th><th>95th</th></tr></thead>
            <tbody>{window.monte_carlo.bands.map(([session,...values])=><tr key={session}><th>{session}</th>
              {values.map((v,i)=><td key={i} className="num">{percent(v)}</td>)}</tr>)}</tbody></table></details>
        </>}
      </>}
      {tab==='Walk-Forward'&&<>
        <Bars title="Forward quarter net P&L" rows={active.folds.map(f=>[f.test_start,f.test?.net_pnl??null])}/>
        {active.folds.length>0&&<p>Profitable quarters · {active.folds.filter(f=>(f.test?.net_pnl??0)>0).length} / {active.folds.length}</p>}
        <p>Final holdout · {holdoutJob?'Evaluated':active.holdout==='sealed'?'Sealed':active.holdout?'Evaluated':'Unavailable'}</p>
        {holdoutJob&&<pre>{JSON.stringify(holdoutJob.result?.holdout,null,2)}</pre>}
        {active.holdout==='sealed'&&!holdoutJob&&(
          holdoutConfirm===selected?.id?<div className="actions"><p>Opening this report uses the final year of data.</p>
            <button disabled={busy} onClick={()=>{setHoldoutConfirm('');void launch('holdout')}}>Evaluate final year</button>
            <button onClick={()=>setHoldoutConfirm('')}>Cancel</button></div>:
          <button disabled={busy} onClick={()=>setHoldoutConfirm(selected?.id??'')}>Open holdout</button>)}
      </>}
      {tab==='Statistical Evidence'&&<><div className="scroll"><table>
        <thead><tr><th>Check</th><th>Result</th><th>Pass / review</th><th>Advisory assessment</th><th>Evidence</th></tr></thead>
        <tbody>
          <Evidence metric={window?.pbo?.weighted??{value:null,reason:window?.pbo?.reason}} name="Weighted PBO" method="pbo" profile={active.profile}/>
          <Evidence metric={window?.pbo?.sharpe??{value:null,reason:window?.pbo?.reason}} name="Sharpe PBO" method="pbo" profile={active.profile}/>
          {Object.entries(window?.pbo?.shared??{}).map(([method,metric])=>
            <Evidence key={method} metric={metric} name={method+' PBO · shared splits'} method="pbo" profile={active.profile}/>)}
          <Evidence metric={window?.dsr} name="Deflated Sharpe" method="dsr" profile={active.profile}/>
          {Object.entries({zero:'zero (primary)',risk_free:'risk-free',nifty:'NIFTY'}).map(([key,label])=><Evidence key={key}
            metric={window?.benchmarks?.[key]??{value:null,reason:window?.reason}} method="reality_check" name={'Reality Check · '+label}
            format={n=>n.toFixed(4)} profile={active.profile}/>)}
        </tbody>
      </table></div>
      {!!Object.keys(window?.archived_attempts??{}).length&&<p>Other recorded attempts · {Object.entries(window?.archived_attempts??{}).map(([status,count])=>count+' '+status).join(' · ')}</p>}
      {window?.dsr?.observed!==undefined&&window.dsr.benchmark!==undefined&&
        <p>Annualized daily Sharpe · Observed {window.dsr.observed.toFixed(2)} · Trial benchmark {window.dsr.benchmark.toFixed(2)}</p>}
      {window?.pbo?.weighted?.usable ? <Bars title="Weighted PBO held-out percentile ranks"
        rows={(window.pbo.weighted.histogram??[]).map(([x,y])=>[percent(x),y])} format={String}/> : null}
      {window?.pbo?.sharpe?.usable ? <Bars title="Sharpe PBO held-out percentile ranks"
        rows={(window.pbo.sharpe.histogram??[]).map(([x,y])=>[percent(x),y])} format={String}/> : null}
      {window?.benchmarks?.zero.observed!==undefined&&<p>Observed best mean daily return · {percent(window.benchmarks.zero.observed)}</p>}
      <Bars title="Reality Check bootstrap · zero benchmark" rows={(window?.benchmarks?.zero.histogram??[]).map(([x,y])=>[percent(x),y])} format={String}/>
      </>}
      <a href={'/api/v1/validation/'+reportId+'/report'} download={'prism-validation-'+reportId+'.json'}>Download validation report</a>
    </>}
  </section>
}

export function ValidationSettings(){
  const [profile,setProfile]=useState<Profile>()
  const [message,setMessage]=useState('')
  useEffect(()=>{api<Profile>('/validation/profile').then(setProfile).catch(e=>setMessage(e.message))},[])
  async function save(event:React.FormEvent){
    event.preventDefault()
    try {
      setProfile(await api<Profile>('/validation/profile',profile))
      setMessage('Advisory thresholds saved.')
    } catch(e){setMessage(String(e))}
  }
  return <section className="panel"><h2>Global validation profile</h2>
    {profile&&<form onSubmit={save}>
      <p className="muted">Version {profile.version}. Saved reports retain their original thresholds. Enter ratios from 0 to 1 except drawdown, which uses percentage points.</p>
      <div className="scroll"><table><thead><tr><th>Check</th><th>Pass</th><th>Review</th></tr></thead><tbody>
      {Object.entries(profile.thresholds).map(([key,pair])=><tr key={key}><th scope="row">{labels[key]}</th>
        {pair.map((value,i)=><td key={i}><input aria-label={labels[key]+' '+(i?'review':'pass')} type="number" required step="any"
          min={0} max={key==='drawdown'?100:1} value={value} onChange={e=>{
            const next:[number,number]=[...pair]
            next[i]=Number(e.target.value)
            setProfile({...profile,thresholds:{...profile.thresholds,[key]:next}})
          }}/></td>)}</tr>)}
      </tbody></table></div>
      <h3>Simulation settings</h3>
      <div className="fields">{([
        ['blocks','Maximum PBO blocks',4,16,2],['bootstrap','Reality Check repetitions',100,20000,1],
        ['monte_carlo','Monte Carlo paths',100,20000,1],['seed','Random seed',0,4294967295,1],
      ] as const).map(([key,label,min,max,step])=><label key={key}>{label}
        <input type="number" min={min} max={max} step={step} required value={profile.simulation[key]}
          onChange={e=>setProfile({...profile,simulation:{...profile.simulation,[key]:Number(e.target.value)}})}/>
      </label>)}</div>
      <button className="primary" type="submit">Save settings</button>
    </form>}
    <p role="status">{message}</p>
  </section>
}
