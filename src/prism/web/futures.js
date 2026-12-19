const $=id=>document.getElementById(id), form=$("config"), fields=form.elements
const num=v=>v==null?"—":v.toLocaleString("en-IN",{maximumFractionDigits:2})
const money=v=>v==null?"—":"₹"+num(v), pct=v=>v==null?"—":num(100*v)+"%"
const title=m=>m==="both"?"Combined":m
let current,tab="metrics"
function mode(){
  const both=fields.market.value==="both"
  fields.study.disabled=both
  if(both)fields.study.checked=false
  $("hint").textContent=both?"Select a single market to run a sweep.":"Three fast periods · Two walk-forward folds"
}
fields.market.onchange=mode
function table(cols,rows){
  const t=document.createElement("table")
  const head=t.createTHead().insertRow()
  for(const c of cols){let h=document.createElement("th");h.textContent=c;head.append(h)}
  let body=t.createTBody()
  for(const row of rows){let tr=body.insertRow();for(const v of row)tr.insertCell().textContent=v}
  $("detail").append(t)
}
function note(text){
  const p=document.createElement("p");p.textContent=text;$("detail").append(p)
}
function detail(){
  if(!current)return
  const r=current,s=r.summary
  $("detail").replaceChildren()
  if(tab==="metrics"){
    const stats=m=>[money(m.net_profit),pct(m.win_rate),num(m.profit_factor),num(m.sharpe),num(m.sortino)]
    table(["Market","Net P&L","Win rate","Profit factor","Sharpe","Sortino"],[[title(s.market),...stats(s)],...Object.entries(r.components).map(([k,v])=>[k,...stats(v)])])
    note("EMA "+s.fast+" / "+s.slow+" · "+s.lots+" lot(s) · "+s.limit+" trades per day · "+money(s.loss)+" daily loss limit")
  }else if(tab==="trades"){
    table(["Symbol","Entry","Exit","Qty","Buy","Sell","Net P&L","Exit rule"],r.trades.map(t=>[t.symbol,t.entry_time,t.exit_time,t.entry_units,num(t.entry_price_rupees),num(t.exit_price_rupees),money(t.net_pnl_rupees),t.exit_reason]))
  }else if(tab==="mc"){
    note("OpenAlgo resampled the synthetic sessions 1,000 times. Each column shows its own percentiles.")
    table(["Percentile","Final return","Max drawdown"],r.simulation.map(m=>[pct(m.percentile),pct(m.final_return),pct(m.max_drawdown)]))
  }else if(!r.grid){
    note("Enable “Test nearby EMA periods” for one market and run research again.")
  }else{
    note("Full sample sweep · Objective is net profit. The selected run stays unchanged.")
    table(["Fast EMA","Net P&L","Return","Drawdown","Trades"],r.grid.map(g=>[g.fast,money(g.net_profit),pct(g.total_return),pct(g.max_drawdown),g.trades]))
    note("Walk-forward · Out-of-sample net P&L "+money(r.oos))
    table(["Fold","Test dates","Fast EMA","Net P&L","Trades"],r.folds.map(f=>[f.fold,f.out_of_sample_start.slice(5,10)+" → "+f.out_of_sample_end.slice(5,10),f.fast,money(f.net_profit),f.trades]))
  }
}
function show(r){
  current=r
  const s=r.summary
  for(const f of fields)if(f.name){if(f.type==="checkbox")f.checked=s.study;else f.value=s[f.name]}
  mode()
  $("history").value=r.id
  $("id").textContent="Run "+r.id.slice(0,6)
  $("name").textContent=title(s.market)+" · Closing equity"
  $("stats").innerHTML=[["Ending equity",money(s.end_equity)],["Net P&L",money(s.net_profit)],["Drawdown",pct(s.max_drawdown)],["Trades",s.trades]].map(([k,v])=>'<div><span>'+k+'</span><b>'+v+'</b></div>').join("")
  const values=r.equity.map(e=>e.balance), lo=Math.min(...values), hi=Math.max(...values)
  const x=i=>108+610*i/(values.length-1), y=v=>185-155*(v-lo)/(hi-lo||1)
  const path=values.map((v,i)=>(i?"L":"M")+x(i)+" "+y(v)).join(" ")
  let svg=""
  for(let i=0;i<=4;i++){
    const v=lo+(hi-lo)*i/4
    svg+='<path stroke="#e2e8ee" d="M108 '+y(v)+'H718"/><text text-anchor="end" x="99" y="'+(y(v)+4)+'">'+money(Math.round(v))+'</text>'
  }
  svg+='<path fill="#e7f8f3" d="'+path+'L718 185H108Z"/><path stroke="#087c66" stroke-width="2.5" fill="none" d="'+path+'"/>'
  r.equity.forEach(({day,balance},i)=>{
    svg+='<circle cx="'+x(i)+'" cy="'+y(balance)+'" r="4" fill="#087c66"><title>'+day+' · '+money(balance)+'</title></circle>'
    if(i%3===0)svg+='<text x="'+x(i)+'" text-anchor="middle" y="211">'+day.slice(-2)+' Mar</text>'
  })
  $("chart").innerHTML=svg
  window.loadPlayback(r)
  const snapshot=$("snapshot")
  snapshot.hidden=!s.profile
  snapshot.replaceChildren()
  $("run").textContent=s.profile?"Run without saved filters":"▶ Run research"
  if(s.profile){
    const link=document.createElement("a")
    link.href="/strategies#"+s.profile.id
    link.textContent=s.profile.name+" · v"+s.profile.revision+" →"
    const f=s.profile.filters
    const line=document.createElement("p")
    line.textContent=f.start+"–"+f.end+" IST · RSI "+f.rsi_min+"–"+f.rsi_max+" · ATR ≥ "+f.atr_min+" · Trend EMA "+(f.trend||"off")+(f.vix_min!=null?" · VIX "+f.vix_min+"–"+f.vix_max:"")
    snapshot.append(link,line)
  }
  $("download").href="/runs/"+r.id+"/download";$("download").hidden=false
  detail()
}
async function get(url,opts){
  const response=await fetch(url,opts)
  if(!response.ok)throw Error(response.status===409?"Another test is running.":"Check your settings and retry.")
  return response.json()
}
async function busy(fn){
  $("run").disabled=$("history").disabled=true
  $("status").textContent="Running OpenAlgo…"
  try{await fn();$("status").textContent="Saved · Offline only"}
  catch(e){$("status").textContent=e.message}
  finally{$("run").disabled=$("history").disabled=false}
}
async function load(options){
  let r=options&&await get("/research",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(options)})
  const list=await get("/research")
  if(!list.length)return load(read())
  $("history").replaceChildren(...list.map(x=>new Option(title(x.summary.market)+" · "+x.summary.fast+"/"+x.summary.slow+" · "+x.id.slice(0,6),x.id)))
  show(r||await get("/runs/"+initial(list)))
}
function read(){
  const data=Object.fromEntries(new FormData(form))
  for(const key in data)if(key!=="market")data[key]=Number(data[key])
  data.study=fields.study.checked
  return data
}
form.onsubmit=e=>{
  e.preventDefault()
  const data=read()
  if(data.capital<data.lots*500000){$("status").textContent="Allow ₹5,00,000 per lot in this fixture.";return}
  busy(()=>load(data))
}
$("history").onchange=()=>busy(async()=>show(await get("/runs/"+$("history").value)))
document.querySelectorAll("nav button").forEach(btn=>btn.onclick=()=>{
  document.querySelector(".active").classList.remove("active")
  btn.classList.add("active");tab=btn.dataset.tab;detail()
})
busy(()=>load())

function initial(items){
  const requested=new URLSearchParams(location.search).get("run")
  return items.find(r=>r.id===requested)?.id??items[0].id
}
