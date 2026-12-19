const el = id => document.getElementById(id)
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
function show(r){
  for(const field of ['market','first','last','seed']) el(field).value=r[field]
  el('export').href='/studies/'+r.id+'/download'
  el('export').hidden=false
  const b=r.scenarios[0]
  el('label').textContent=r.market+' · '+r.first+'–'+r.last+' · Seed '+r.seed
  el('info').textContent=b.sessions+' sessions · '+b.contracts+' contracts traded · First entry '+b.first_trade.slice(0,16)+' IST'
  table('scenarios',['Scenario','Start','Fee ₹','Ticks','Trades','Net ₹','Δ vs base ₹','Max DD','Sharpe'],
    r.scenarios.map(x=>[x.name,x.entry_from,x.fee,x.ticks,x.trades,money(x.net_profit),money(x.delta),pct(x.max_drawdown),x.sharpe?.toFixed(2)]))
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
  const response=await fetch('/studies'+path,options)
  if(!response.ok) throw Error(response.status===409?'A study is already running.':'Study unavailable. Check the local server log.')
  return response.json()
}
async function load(id,body){
  el('history').disabled=el('run').disabled=true
  el('status').textContent=body?'Running OpenAlgo. Five years may take over a minute…':'Loading studies…'
  try{
    const result=body?await request('',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}):null
    const saved=await request('')
    el('history').replaceChildren(...saved.map(x=>new Option(x.market+' '+x.first+'–'+x.last+' · #'+x.seed+' · '+x.id.slice(0,6),x.id)))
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
  if(first>last){el('status').textContent='Start year must precede or equal the end year.';return}
  load(null,{first,last,market:el('market').value,seed:+el('seed').value})
}
load()
