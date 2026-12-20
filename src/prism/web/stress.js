const el = id => document.getElementById(id)
const walk=Boolean(el('mode'))
const endpoint=walk?'/walks':'/studies'
const setting=walk?'mode':'market'
const money = n => n.toLocaleString('en-IN',{maximumFractionDigits:2})
const pct = n => (100*n).toFixed(2)+'%'
for(const year of [2021,2022,2023,2024,2025]){
  for(const field of ['first','last']) el(field).add(new Option(year,year))
}
el('last').value=2025

function table(id, headings, rows){
  const t=document.createElement('table')
  for(const [i,row] of [headings,...rows].entries()){
    const tr=t.insertRow()
    for(const value of row){
      const cell=document.createElement(i?'td':'th')
      cell.textContent=value ?? '—'
      tr.append(cell)
    }
  }
  el(id).replaceChildren(t)
}
function showWalk(r){
  el('market').value=r.market||'NIFTY'
  if(r.batches)el('info').textContent='Training ends before each test year. '+r.batches.filter(x=>x.reused_result).length+' of '+r.batches.length+' expiry results reused from verified inputs.'
  const baseline=r.folds.reduce((n,f)=>n+f.baseline,0)
  el('label').textContent=el('market').value+' · Held-out years · '+r.mode+' · Seed '+r.seed
  el('stats').replaceChildren()
  for(const [name,value] of [['Test net ₹',money(r.oos)],['Fixed net ₹',money(baseline)],['Difference ₹',money(r.oos-baseline)],['Test trades',r.folds.reduce((n,f)=>n+f.trades,0)]]){
    const item=document.createElement('span')
    item.textContent=name
    const b=document.createElement('b')
    b.textContent=value
    item.append(b)
    el('stats').append(item)
  }
  table('folds',['Training','Test','Strike','Reward','Trades','Net ₹','Fixed ₹'],r.folds.map(f=>[
    f.train_from===f.train_to?f.train_to:f.train_from+'–'+f.train_to,f.test,f.distance?'OTM 1':'ATM',f.reward+'R',f.trades,money(f.net),money(f.baseline)]))
  const years=[...new Set(r.grid.map(x=>x.year))]
  table('sensitivity',['Year','Sessions','ATM 1R','ATM 2R','ATM 3R','OTM 1R','OTM 2R','OTM 3R'],years.map(year=>{
    const group=r.grid.filter(x=>x.year===year)
    return [year,group[0].sessions,...group.map(x=>money(x.net))]
  }))
  const rows=el('sensitivity').querySelectorAll('tr')
  for(const [i,year] of years.entries()){
    const group=r.grid.filter(x=>x.year===year)
    const chosen=group.findIndex(x=>x.selected)
    if(chosen>=0) rows[i+1].cells[chosen+2].classList.add('selected-setting')
  }
  const totals=r.grid.filter(x=>x.year>r.first)
  const sum=(d,k)=>totals.filter(x=>x.distance===d && x.reward===k).reduce((n,x)=>n+x.net,0)
  table('effects',['Reward / risk','ATM net ₹','OTM net ₹','OTM minus ATM ₹','ATM vs 2R ₹'],[1,2,3].map(k=>[
    k+'R',money(sum(0,k)),money(sum(1,k)),money(sum(1,k)-sum(0,k)),money(sum(0,k)-sum(0,2))]))
  el('excluded').textContent=r.skipped.join(', ')||'None'
}
function show(r){
  for(const field of [setting,'first','last','seed']) el(field).value=r[field]
  el('export').href=endpoint+'/'+r.id+'/download'
  el('export').hidden=false
  if(walk) return showWalk(r)
  const b=r.scenarios[0]
  el('label').textContent=r.market+' · '+r.first+'–'+r.last+' · Seed '+r.seed
  el('info').textContent=b.sessions+' sessions · '+b.contracts+' contracts traded · First entry '+b.first_trade.slice(0,16)+' IST'
  table('scenarios',['Scenario','Start','Fee ₹','Ticks','Trades','Net ₹','Δ vs base ₹','Max DD','Sharpe'],
    r.scenarios.map(x=>[x.name,x.entry_from,x.fee,x.ticks,x.trades,money(x.net_profit),money(x.delta),pct(x.max_drawdown),x.sharpe?.toFixed(2)]))
  el('latency').replaceChildren()
  if(b.audit){
    table('latency',['Scenario','Bars in / out','Entry min','Exit min','Peak lots','Fills','Rejected'],
      r.scenarios.map(x=>[x.name,x.entry_bars+' / '+x.exit_bars,x.audit.entry_minutes,x.audit.exit_minutes,x.audit.peak_lots,x.audit.fills,x.audit.rejected]))
  }
  el('verification').textContent=b.audit?'All fills matched dated lot sizes and closed within the session. Export the ZIP for orders and fills.':'This saved study predates fill checks. Run again to include latency.'
  table('years',['Year','Sessions','Contracts traded','Trades','Net ₹','Closing equity ₹'],
    r.years.map(x=>[x.year,x.sessions,x.contracts,x.trades,money(x.net),money(x.end)]))
  table('bootstrap',['Percentile','Total return','Max drawdown'],
    r.bootstrap.map(x=>[Math.round(x.percentile*100),pct(x.final_return),pct(x.max_drawdown)]))
  table('checks',['Check','Verdict','Figure','Rule'],r.checks.map(x=>[x.check,x.verdict,x.figure,x.rule]))
  el('notes').replaceChildren()
  for(const scenario of r.scenarios){
    for(const warning of scenario.warnings){
      const p=document.createElement('p')
      p.textContent=scenario.name+' · '+warning
      el('notes').append(p)
    }
  }
}
async function request(path,options){
  const response=await fetch(endpoint+path,options)
  if(!response.ok) throw Error(response.status===409?'A study is already running.':'Study unavailable. Check the local server log.')
  return response.json()
}
async function load(id,body){
  el('history').disabled=el('run').disabled=true
  el('status').textContent=body?'Running OpenAlgo. Five years can take several minutes…':'Loading studies…'
  try{
    const result=body?await request('',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}):null
    const saved=await request('')
    el('history').replaceChildren(...saved.map(x=>new Option((walk?(x.market||"NIFTY")+" ":"")+x[setting]+' '+x.first+'–'+x.last+' · #'+x.seed+' · '+x.id.slice(0,6),x.id)))
    el('history').hidden=!saved.length
    if(saved.length){
      el('history').value=result?.id||id||saved[0].id
      show(result||await request('/'+el('history').value))
    }
    el('status').textContent=saved.length?'Showing saved results. Run again to apply edits.':'Choose a period and seed to begin.'
  }catch(e){el('status').textContent=e.message}
  finally{el('history').disabled=el('run').disabled=false}
}
el('history').onchange=e=>load(e.target.value)
el('allocation').onsubmit=e=>{
  e.preventDefault()
  const first=+el('first').value,last=+el('last').value
  if(walk && first>=last){el('status').textContent='Select at least two years.';return}
  if(first>last){el('status').textContent='Start year must precede or equal the end year.';return}
  load(null,{first,last,market:el('market').value,[setting]:el(setting).value,seed:+el('seed').value})
}
load().then(()=>{
 if(!walk)return
 const params=new URLSearchParams(location.search)
 if(!params.has('market'))return
 for(const key of ['market','first','last','seed'])if(params.has(key))el(key).value=params.get(key)
 el('status').textContent='Archive range selected. Run to refresh the displayed results.'
})
