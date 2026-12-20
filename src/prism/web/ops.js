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
    el('host').textContent=bench?bench.platform+' · '+bench.peak_bytes.toLocaleString()+' peak bytes · '+bench.created.slice(0,10):'Run the offline benchmark to record timings.'
    if(bench)table('performance',[['Run','Seconds','Target','Batches','Result'],...[bench.single,bench.sweep].map(r=>[r.combinations+' settings',r.seconds,r.budget_seconds+' s',r.batches+' / '+bench.windows,r.passed?'Passed':r.complete?'Over target':'Incomplete'])])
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
