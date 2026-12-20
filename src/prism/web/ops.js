const el=id=>document.getElementById(id)
function list(id,values){
  el(id).replaceChildren(...values.map(v=>{
    const p=document.createElement('p')
    p.textContent=v
    return p
  }))
}
function table(id,rows){
  const node=el(id)
  node.replaceChildren()
  rows.forEach((row,i)=>{
    const tr=node.insertRow()
    for(const value of row){
      const cell=document.createElement(i?'td':'th')
      cell.textContent=value
      tr.append(cell)
    }
  })
}
let lastGrid
function showGrid(bench){
  const ready=bench?.sweep.complete && bench.settings?.length===200
  el('gridReport').hidden=!ready
  if(!ready || lastGrid===bench.created)return
  const rows=bench.settings
  el('gridNote').textContent=bench.market+' · 2021–2025 · Seed '+bench.seed+' · 200 settings · Mock INR totals across expiry windows. Each window starts with ₹100,000.'
  table('gridRows',[['Strike','Reward (R)','Trades','Net (INR)'],...rows.map(r=>[
    r.distance?'1 step OTM':'ATM',r.reward.toFixed(2),r.trades.toLocaleString('en-IN'),
    r.net_profit.toLocaleString('en-IN',{minimumFractionDigits:2,maximumFractionDigits:2})
  ])])
  el('exportGrid').onclick=()=>{
    const csv=['distance,reward,trades,net_profit_inr',...rows.map(r=>[
      r.distance,r.reward,r.trades,r.net_profit
    ].join(','))].join('\r\n')
    const link=document.createElement('a')
    link.href=URL.createObjectURL(new Blob([csv],{type:'text/csv'}))
    link.download='prism-mock-nifty-2021-2025.csv'
    link.click()
    setTimeout(()=>URL.revokeObjectURL(link.href),1000)
  }
  lastGrid=bench.created
}
async function refresh(){
  try{
    const response=await fetch('/ops/state')
    if(!response.ok)throw Error()
    const s=await response.json()
    el('version').textContent='OpenAlgo '+s.sdk+' · Updated '+new Date().toLocaleTimeString()
    list('alerts',s.alerts.length?s.alerts:['No local alerts.'])
    list('backups',s.backups.length?s.backups:['No backups'])
    el('stats').replaceChildren()
    for(const [label,value] of [['Feed',s.feed],['Unfinished streams',s.unfinished],['Unresolved sessions',s.pending],['Free storage',s.free_gib+' GiB']]){
      const span=document.createElement('span'),b=document.createElement('b')
      span.textContent=label
      b.textContent=value
      span.append(b)
      el('stats').append(span)
    }
    el('risk').textContent=s.risk?s.open+' positions · ₹'+s.risk.exposure.toLocaleString('en-IN')+' gross exposure · ₹'+s.risk.margin.toLocaleString('en-IN')+' margin · '+s.ticks+' ticks':'No stream risk snapshot'
    const bench=s.benchmark
    showGrid(bench)
    el('host').textContent=bench?(bench.engine||'OpenAlgo public SDK')+(bench.public_parity===true?' · All 200 settings match public SDK':bench.public_parity===false?' · No public reference':'')+' · '+bench.platform+' · '+(bench.workers||1)+' worker(s) · '+(bench.peak_bytes/1e6).toFixed(1)+' MB '+(bench.memory_measure||'peak memory')+' · '+bench.created.slice(0,10):'Run the offline benchmark to record timings.'
    if(bench)table('performance',[['Run','Seconds','Target','Batches','Engine runs','Result'],...[bench.single,bench.sweep].map(r=>[r.combinations===1?'1 setting':r.combinations+' settings',r.seconds,r.budget_seconds+' s',r.batches+' / '+bench.windows,(r.distinct_runs??r.batches*r.combinations).toLocaleString(),r.passed?'Passed':r.complete?'Over target':'Incomplete'])])
    const rehearsal=s.rehearsal
    el('rehearsal').textContent=rehearsal?rehearsal.created.slice(0,10)+' · '+rehearsal.verified_files+' files verified · 0 real sandbox sessions':'No offline rehearsal recorded.'
    if(rehearsal)table('drills',[['Date','Shadow decisions','Paper fills','Recovered','Flat'],...rehearsal.sessions.map(x=>[x.date,x.shadow,x.paper??'—',x.recovered??'—',x.flat?'Yes':'—'])])
    table('events',[['UTC','Event','Details'],...s.events.map(x=>[x.time.slice(0,19).replace('T',' '),x.kind,x.state||x.id||'Check local logs'])])
  }catch{el('version').textContent='Workspace unavailable · Data may be stale'}
}
el('backup').onclick=async()=>{
 const button=el('backup')
 button.disabled=true
 el('result').textContent='Restoring a copy for verification…'
 try{
   const r=await fetch('/ops/backup',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'})
   if(!r.ok)throw Error(r.status===409?'Workspace busy. Disconnect the feed and retry.':'Backup failed. Check local logs.')
   const data=await r.json()
   el('result').textContent=data.files+' files restored and verified.'
   await refresh()
 }catch(e){el('result').textContent=e.message}
 finally{button.disabled=false}
}
refresh()
setInterval(refresh,10000)
