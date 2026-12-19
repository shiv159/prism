const el=id=>document.getElementById(id)
const money=n=>n==null?"—":n.toLocaleString("en-IN",{style:"currency",currency:"INR"})
const signed=n=>n>0?"pos":n<0?"neg":""
const pretty=text=>String(text||"—").replaceAll("_"," ")
const storageKey="prism.mock.session"
const defaults=[
  {id:"options",name:"NIFTY · ATM + OTM 1",kind:"options",settings:{capital:20000}},
  {id:"futures",name:"NIFTY + BANKNIFTY · EMA",kind:"futures",settings:{capital:1000000}}
]
let profiles=[],dates=[],session=null,view="positions",running=false,busy=false,timer
function node(tag,text,cls=""){
  const n=document.createElement(tag)
  n.textContent=text
  n.className=cls
  return n
}
function selected(){
  return profiles.find(p=>p.id===el("source").value)
}
function configure(){
  const p=selected(), s=p.settings, futures=p.kind==="futures"
  const valid=dates.filter(d=>futures||p.id==="options"||(d>=(s.first||"2026-03-10")&&d<=(s.last||"2026-03-10")))
  el("date").replaceChildren(...valid.map(d=>new Option(d,d)))
  if(valid.includes("2026-03-10"))el("date").value="2026-03-10"
  const loss=el("loss"),limit=el("limit")
  loss.min=futures?1000:1
  loss.max=s.loss||(futures?100000:1000000)
  loss.value=s.loss||(futures?5000:1000)
  limit.max=s.limit||(futures?8:100)
  limit.value=s.limit||(futures?3:4)
  el("rules").textContent=money(s.capital)+" initial capital · "+(s.lots||1)+" lot(s) · Limits apply across the account. Saved caps can only be tightened."
}
function controls(){
  const ended=!session||session.halted||session.cursor>=374
  el("play").disabled=ended||(!running&&busy)
  el("play").textContent=running?"Ⅱ Pause":"▶ Start"
  for(const id of ["step","skip"])el(id).disabled=ended||busy||running
  el("halt").disabled=ended||busy
  document.querySelectorAll("#ledger button").forEach(b=>b.disabled=busy||running)
  el("setup").disabled=el("create").disabled=el("recent").disabled=busy
  el("sync").disabled=busy||running||!session
  el("fault").disabled=busy||running||!session||Boolean(session?.paper?.pending)
  el("export").disabled=busy||!session
  el("state").textContent=!session?"Ready":session.halted?"Halted":ended?"Closed":running?"Running":"Paused"
  el("state").dataset.on=running
}
function stop(){
  clearTimeout(timer)
  running=false
  controls()
}
function next(){
  clearTimeout(timer)
  if(running&&!busy)timer=setTimeout(()=>send("advance",1),Number(el("speed").value))
}
function chart(){
  const a=session.equity, base=session.config.settings.capital
  const top=Math.max(base,...a),low=Math.min(base,...a),pad=Math.max(1,(top-low)*.1)
  const x=i=>100+605*i/Math.max(1,a.length-1)
  const y=v=>133-117*(v-low+pad)/(top-low+2*pad)
  let svg=""
  for(let i=0;i<=3;i++){
    const v=low-pad+i*(top-low+2*pad)/3
    svg+='<path stroke="#e3ebf1" d="M100 '+y(v)+'H705"/><text x="90" y="'+(y(v)+4)+'" text-anchor="end">₹'+Math.round(v).toLocaleString("en-IN")+'</text>'
  }
  const points=a.map((v,i)=>x(i)+","+y(v)).join(" ")
  const color=a.at(-1)>=base?"#08846a":"#c34351"
  svg+='<polygon fill="'+color+'" opacity=".08" points="100,133 '+points+' '+x(a.length-1)+',133"/><polyline fill="none" stroke="'+color+'" stroke-width="2.3" points="'+points+'"/><circle r="4" fill="'+color+'" cx="'+x(a.length-1)+'" cy="'+y(a.at(-1))+'"/>'
  const ticks=Math.min(4,a.length-1)
  for(let j=0;j<=ticks;j++){
    const i=Math.round(j*(a.length-1)/(ticks||1)), minutes=556+i
    svg+='<text text-anchor="middle" x="'+x(i)+'" y="156">'+String(Math.floor(minutes/60)).padStart(2,"0")+":"+String(minutes%60).padStart(2,"0")+'</text>'
  }
  el("curve").innerHTML=svg
}
function renderLedger(){
  if(!session)return
  const {current,orders,alerts}=session
  const [headers,rows,empty]={
    positions:[["Contract","Strategy","Units","Entry","Mark","Open P&L"],current.positions.map(p=>[p.symbol,p.owner,p.qty,money(p.entry),money(p.mark),money(p.pnl)]),"No open positions at this minute."],
    orders:[["Time","Order ID","Symbol","Side","Status","Filled / qty","Avg. price","Reason"],orders.slice().reverse().map(o=>[o.at,o.id||o.strategy,o.symbol,o.side,o.status,o.filled+" / "+o.qty,money(o.price),pretty(o.reason)]),"No simulated orders yet."],
    alerts:[["Time","Strategy","Risk event","Observed"],alerts.slice().reverse().map(a=>[a.at,a.strategy,pretty(a.name),money(a.value)]),"No SDK risk events yet."]
  }[view]
  if(view==="positions")headers.push("Session control")
  const t=el("ledger")
  t.replaceChildren()
  const header=t.createTHead().insertRow()
  headers.forEach(h=>header.append(node("th",h)))
  const body=t.createTBody()
  for(const row of rows){
    const tr=body.insertRow()
    if(view==="positions"){
      const button=node("button","Exit & lock")
      button.disabled=busy||running
      button.title="Pause first. Close this strategy and prevent re-entry for this simulation."
      const owner=current.positions[body.rows.length-1].owner
      button.onclick=()=>send("close",undefined,owner)
      row.push(button)
    }
    row.forEach((v,i)=>{
      const td=tr.insertCell()
      if(v instanceof HTMLElement){td.append(v);return}
      td.textContent=v
      if(view==="positions"&&i===5)td.className=signed(current.positions[body.rows.length-1].pnl)
      if(v==="Rejected"||v==="SELL")td.className="neg"
      if(v==="BUY")td.className="pos"
    })
  }
  if(!rows.length){
    const td=body.insertRow().insertCell()
    td.colSpan=headers.length
    td.textContent=empty
  }
  for(const tab of document.querySelectorAll("[data-view]")){
    const k=tab.dataset.view
    tab.textContent=({positions:"Positions",orders:"Orders",alerts:"Risk events"})[k]+" ("+({positions:current.positions,orders,alerts})[k].length+")"
    tab.classList.toggle("active",k===view)
  }
}
function renderPaper(){
  const p=session.paper
  el("sync").textContent=!p?"Enable paper trading":p.status==="Synced"?"Apply and sync":"Reconcile orders"
  const ledger=el("paperOrders")
  ledger.replaceChildren()
  if(!p){
    el("paperState").textContent="Off. Enable to mirror this session and follow future fills."
    return
  }
  const open=p.confirmed.reduce((n,o)=>n+(o.action==="BUY"?1:-1),0)
  const summary=p.status+" · "+p.confirmed.length+" confirmed · "+p.recovered+" recovered"
  const detail=p.status==="Synced"?open+" open positions"+(p.armed!=="none"?" · Armed "+p.armed:""):"Paper routing paused. Reconcile before relying on positions."
  el("paperState").textContent=summary+" · "+detail
  el("paperState").className=p.status==="Synced"?"pos":"neg"
  if(p.pending)ledger.append(node("p","Unresolved "+p.pending.action+" "+p.pending.symbol+" × "+p.pending.qty,"neg"))
  for(const o of p.confirmed.slice().reverse()){
    ledger.append(node("p",o.placed_at+" · "+o.broker_order_id+" · "+o.action+" "+o.filled_qty+" × "+o.symbol+" · "+money(o.avg_fill_price)))
  }
}
function render(){
  renderPaper()
  const {current:c,config,orders,alerts}=session, s=config.settings,net=c.equity-s.capital
  const profile=config.profile
  const label=profile?profile.name+" · v"+profile.revision:defaults.find(d=>d.kind===config.kind).name
  el("subtitle").textContent=label+"　/　"+config.day+"　/　OpenAlgo · Synthetic · No broker"
  el("time").textContent=c.time+" IST"
  el("timeline").value=session.cursor+1
  el("stats").replaceChildren()
  for(const [title,value] of [["Equity",c.equity],["Net P&L",net],["Free cash",c.cash],["Margin",c.margin]]){
    const box=node("div","")
    box.append(node("span",title),node("b",money(value),title==="Net P&L"?signed(net):""))
    el("stats").append(box)
  }
  el("breakdown").replaceChildren()
  for(const [title,value] of [["Realized",c.realized],["Unrealized",c.unrealized],["Charges",c.fees]]){
    const box=node("div",money(value))
    box.prepend(node("span",title))
    el("breakdown").append(box)
  }
  el("delta").textContent=(100*net/s.capital).toFixed(2)+"% from open"
  el("delta").className=signed(net)
  const used=Math.max(0,-c.risk_pnl), entries=orders.filter(o=>o.side==="BUY"&&o.filled>0).length
  const lossHit=alerts.some(a=>["account_loss_hit","daily_loss_limit_hit"].includes(a.name))
  const meters=el("meters")
  meters.replaceChildren()
  let warn=false
  for(const [text,label,ratio] of [
    ["Loss used",money(used)+" / "+money(s.loss),used/s.loss],
    ["Entries",entries+" / "+s.limit,entries/s.limit],
    ["Margin used",(100*c.margin/Math.max(1,c.equity)).toFixed(1)+"%",c.margin/Math.max(1,c.equity)]]){
    const meter=node("div","","meter"),head=node("div",text),bar=node("progress","",ratio>=1?"stop":ratio>=.8?"warn":"")
    warn=warn||ratio>=.8
    head.append(node("strong",label))
    bar.value=Math.min(1,ratio)
    bar.setAttribute("aria-label",text)
    meter.append(head,bar)
    meters.append(meter)
  }
  const badge=el("badge")
  badge.textContent=session.halted?"Halted":lossHit?"Loss hit":session.cursor===374?"Closed":entries>=s.limit?"Entry cap":warn?"Watch":"Within limits"
  badge.dataset.level=session.halted||lossHit?"stop":warn?"warn":"ok"
  const feed=el("feed")
  const lines=[...orders.map(o=>o.at+" · "+o.status+" "+o.side+" "+o.symbol),...alerts.map(a=>a.at+" · "+pretty(a.name))].sort().reverse()
  for(const [name,time] of Object.entries(session.stopped||{})){
    if(name!=="*")lines.unshift(String(Math.floor(time/60)).padStart(2,"0")+":"+String(time%60).padStart(2,"0")+" · "+name+" locked for the session")
  }
  if(session.halted)lines.unshift(c.time+" · Halted, flat confirmed in simulation")
  if(!lines.length)lines.push("Waiting for the first signal.")
  feed.replaceChildren(...lines.slice(0,10).map(text=>node("p",text)))
  chart()
  renderLedger()
}
function remember(){
  const {id,config,current}=session
  const title=(config.profile?.name||config.kind)+" · "+config.day+" · "+current.time+" · "+id.slice(0,5)
  const list=el("recent")
  let item=Array.from(list.options).find(o=>o.value===id)
  if(!item){item=new Option(title,id);list.add(item,0)}
  item.text=title
  list.value=id
}
async function send(action,step,owner,restoreId){
  if(busy)return
  busy=true
  controls()
  const msg=el("message")
  msg.textContent=action==="start"?"Preparing OpenAlgo simulation…":action==="halt"?"Verifying simulated exit…":""
  try{
    const p=selected()
    const body=action==="start"?{action,source:p.id,revision:p.revision||0,day:el("date").value,limit:el("limit").valueAsNumber,loss:el("loss").valueAsNumber}
        :{action,id:restoreId||session?.id||localStorage.getItem(storageKey),cursor:session?.cursor,step,owner}
    if(action==="paper"){
      delete body.step
      delete body.owner
      body.fault=el("fault").value
    }
    const response=await fetch("/simulation",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)})
    if(!response.ok)throw Error(response.status===409?"Session changed or busy. Reload to confirm state.":"Command failed. Check your settings or load a new simulation.")
    session=await response.json()
    remember()
    localStorage.setItem(storageKey,session.id)
    if(action==="start"||action==="resume")el("settings").hidden=true
    if(action==="paper"||action==="start"||action==="resume")el("fault").value="none"
    if(session.halted||session.cursor===374||(session.paper && session.paper.status!=="Synced"))stop()
    msg.textContent=""
    render()
  }catch(error){
    stop()
    if(session)remember()
    msg.textContent=error.message
  }finally{
    busy=false
    controls()
    next()
  }
}
el("recent").onchange=()=>{stop();send("resume",undefined,undefined,el("recent").value)}
el("export").onclick=()=>{
  const url=URL.createObjectURL(new Blob([JSON.stringify(session,null,2)],{type:"application/json"}))
  const link=document.createElement("a")
  link.download="prism-simulation-"+session.id.slice(0,8)+".json"
  link.href=url
  link.click()
  setTimeout(()=>URL.revokeObjectURL(url),1000)
}
el("settings").onsubmit=e=>{e.preventDefault();stop();send("start")}
el("setup").onclick=()=>{stop();el("settings").hidden=!el("settings").hidden}
el("source").onchange=configure
el("play").onclick=()=>{if(running)return stop();running=true;controls();next()}
el("sync").onclick=()=>send("paper")
el("step").onclick=()=>send("advance",1)
el("skip").onclick=()=>send("advance",15)
el("speed").onchange=next
el("halt").onclick=()=>{stop();send("halt")}
document.addEventListener("visibilitychange",()=>{if(document.hidden)stop()})
document.querySelectorAll("[data-view]").forEach(btn=>btn.onclick=()=>{view=btn.dataset.view;renderLedger()})
async function init(){
  controls()
  const [library,sets,saved]=await Promise.all(["/profiles","/datasets","/simulation"].map(path=>fetch(path).then(r=>r.json())))
  profiles=defaults.concat(library.filter(p=>p.enabled))
  dates=sets[0].sessions.map(x=>x.day)
  el("source").replaceChildren(...profiles.map(p=>new Option(p.name+(p.revision?" · v"+p.revision:""),p.id)))
  configure()
  for(const r of saved)el("recent").add(new Option(r.name+" · "+r.day+" · "+r.time+" · "+r.id.slice(0,5),r.id))
  const last=localStorage.getItem(storageKey)
  await send(saved.some(r=>r.id===last)?"resume":"start")
}
init().catch(e=>{el("message").textContent=e.message})
