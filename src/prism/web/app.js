const $ = id => document.getElementById(id)
const money = x => x.toLocaleString("en-IN",{style:"currency",currency:"INR"})
const clock = iso => (result.daily?.length>1?iso.slice(8,10)+" Mar ":"")+iso.slice(11,16)
const labels = {atm:"ATM",otm:"OTM 1",both:"Both"}
let catalog, result, tab="trades"
async function request(url,opts){
  const res=await fetch(url,opts)
  if(!res.ok) throw Error(res.status===409?"Another run is in progress.":"Unable to load run. Check the server and try again.")
  return res.json()
}
function draw(){
  const rows=$("range").value==="all"?result.equity:result.equity.slice(0,Number($("range").value))
  const values=rows.map(r=>r.equity)
  const lo=Math.min(...values), hi=Math.max(...values), pad=Math.max(1,(hi-lo)*0.1)
  const x=i=>95+i*632/(rows.length-1), y=v=>190-166*(v-lo+pad)/(hi-lo+2*pad)
  const path=values.map((v,i)=>(i?"L":"M")+x(i)+" "+y(v)).join(" ")
  let svg='<defs><linearGradient id="fill" x2="0" y2="1"><stop stop-color="#16ab88" stop-opacity=".24"/><stop offset="1" stop-color="#16ab88" stop-opacity=".015"/></linearGradient></defs>'
  for(let i=0;i<=4;i++){
    const v=lo-pad+(hi-lo+2*pad)*i/4
    const t=Math.round(i*(rows.length-1)/4)
    svg+='<path stroke="#e3eaf0" d="M95 '+y(v)+'H727"/><text x="85" text-anchor="end" y="'+(y(v)+4)+'">₹'+Math.round(v).toLocaleString("en-IN")+'</text><text text-anchor="middle" x="'+x(t)+'" y="216">'+(rows.length>375?rows[t].at.slice(8,10)+" Mar":rows[t].at.slice(11,16))+'</text>'
  }
  $("chart").innerHTML=svg+'<path d="'+path+'L727 190H95Z" fill="url(#fill)"/><path d="'+path+'" fill="none" stroke="#06886e" stroke-width="2.5"/>'
  $("caption").textContent="Minute marks · "+(rows.length<result.equity.length?"Select Full range for the final balance.":"Overnight intervals omitted.")
}
function renderTable(){
  if(!result)return
  const [columns,rows]={
    portfolio:[["Strategy","Trades","Net P&L","Win rate","Max drawdown","Profit factor"],Object.entries(result.portfolio||{}).map(([k,m])=>[labels[k]||k,m.trades,money(m.net_profit),m.win_rate==null?"—":(100*m.win_rate).toFixed(1)+"%",m.max_drawdown==null?"—":(100*m.max_drawdown).toFixed(2)+"%",m.profit_factor?.toFixed(2)??"—"])],
    daily:[["Session","Expiry","Trades","Opening","Closing","Net P&L"],(result.daily||[]).map(d=>[d.day,d.expiry,d.trades,money(d.opening),money(d.closing),money(d.net)])],
    trades:[["Strike","Expiry","Entry","Exit","Qty","Buy","Sell","Reason","Gross P&L"],result.trades.map(t=>[t.strike+" "+t.side,t.expiry||"2026-03-10",clock(t.entry),clock(t.exit),t.qty,money(t.buy),money(t.sell),t.reason,money(t.gross)])],
    shadow:[["Time","Symbol","Spot","Stop","Target","Signal mode","Batch mode"],result.shadow.map(d=>[clock(d.at),d.symbol,d.spot_close,d.stop,d.target,d.hypothetical.signal,d.hypothetical.batch])],
    events:[["Time","Strategy","Event"],result.events.map(([name,at,action])=>[clock(at),labels[name],action])]
  }[tab]
  const table=$("table")
  table.replaceChildren()
  const heading=table.createTHead().insertRow()
  columns.forEach(c=>{const th=document.createElement("th");th.textContent=c;heading.append(th)})
  const body=table.createTBody()
  rows.forEach(row=>{const tr=body.insertRow();row.forEach(v=>tr.insertCell().textContent=v)})
  if(!rows.length){const td=body.insertRow().insertCell();td.colSpan=columns.length;td.textContent=["portfolio","daily"].includes(tab)?"Run a new backtest for this breakdown.":"No fills. Check Events for rejected entries."}
}
function show(data){
  result=data
  const s=data.summary, net=s.ending_capital-s.starting_capital
  $("stats").innerHTML=[["Ending equity",money(s.ending_capital)],["Net P&L",money(net)],["Charges",money(s.fees)],["Trades",s.trades]].map(([title,value],i)=>'<div><span>'+title+'</span><b class="'+(i===1?(net>=0?"pos":"neg"):"")+'">'+value+'</b></div>').join("")
  for(const field of $("config").elements)if(field.name)field.value=field.name==="capital"?s.starting_capital:(s[field.name]??0)
  pickHistory($("dates"),catalog,{dataset:s.dataset,first:s.first||"2026-03-10",last:s.last||"2026-03-10"})
  $("range").value=s.sessions>1?"all":"75"
  window.loadPlayback(data)
  const snapshot=$("snapshot")
  snapshot.hidden=!s.profile
  snapshot.replaceChildren()
  $("run").textContent=s.profile?"Run without saved filters":"▶ Run backtest"
  if(s.profile){
    const link=document.createElement("a")
    link.href="/strategies#"+s.profile.id
    link.textContent=s.profile.name+" · v"+s.profile.revision+" →"
    const f=s.profile.filters
    const line=document.createElement("p")
    line.textContent=f.start+"–"+f.end+" IST · RSI "+f.rsi_min+"–"+f.rsi_max+" · ATR ≥ "+f.atr_min+" · Trend EMA "+(f.trend||"off")+(f.vix_min!=null?" · VIX "+f.vix_min+"–"+f.vix_max:"")
    snapshot.append(link,line)
  }
  $("download").href="/runs/"+data.id+"/download"
  $("download").hidden=false
  $("history").value=data.id
  $("status").textContent=(s.first?s.first+" – "+s.last+" · ":"")+(s.engine||"Legacy")+" · "+data.id.slice(0,6)+" saved · 0 orders sent"
  draw()
  renderTable()
}
async function refresh(newRun){
  const all=await request("/runs")
  $("history").replaceChildren(...all.map(r=>new Option(labels[r.summary.strategy]+" · "+(r.summary.sessions||1)+"d · "+money(r.summary.ending_capital)+" · "+r.id.slice(0,6),r.id)))
  if(newRun||all.length)show(newRun||await request("/runs/"+initial(all)))
}
async function busy(task){
  $("run").disabled=$("history").disabled=true
  $("status").textContent="Loading session…"
  try{await task()}catch(err){$("status").textContent=err.message}
  finally{$("run").disabled=$("history").disabled=false}
}
$("config").onsubmit=e=>{
  e.preventDefault()
  const data=Object.fromEntries(new FormData(e.target))
  for(const k in data)if(!["strategy","dataset","first","last"].includes(k))data[k]=Number(data[k])
  busy(async()=>refresh(await request("/runs",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)})))
}
$("history").onchange=()=>busy(async()=>show(await request("/runs/"+$("history").value)))
$("range").onchange=()=>{if(result)draw()}
document.querySelectorAll("nav button").forEach(btn=>btn.onclick=()=>{
  document.querySelector(".active").classList.remove("active")
  btn.classList.add("active")
  tab=btn.dataset.tab
  renderTable()
})
busy(async()=>{
  catalog=await datasetsReady
  await refresh()
  const requested=new URLSearchParams(location.search).get("dataset")
  if(catalog.some(d=>d.id===requested)){
    pickHistory($("dates"),catalog,{dataset:requested})
    $("status").textContent="Dataset selected. Run to replace the displayed results."
  }
})

function initial(items){
  const requested=new URLSearchParams(location.search).get("run")
  return items.find(r=>r.id===requested)?.id??items[0].id
}
