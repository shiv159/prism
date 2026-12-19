const $ = id => document.getElementById(id)
const options = [
  ["strategy","Strike selection",{"both":"ATM + OTM 1",atm:"ATM only",otm:"OTM 1 only"}],
  ["capital","Capital (₹)",20000,1000,10000000],["lots","Lots",1,1,10],
  ["rr","Reward / risk",2,0.5,5,0.1],["slip","Slippage (₹)",0.05,0,5,0.05],["loss","Daily loss (₹) · 0 off",0,0,1000000],["limit","Trades/day · 0 off",0,0,100]
]
const futures = [
  ["market","Market",{NIFTY:"NIFTY",BANKNIFTY:"BANKNIFTY",both:"Shared capital"}],
  ["capital","Capital (₹)",1000000,500000,10000000],
  ["fast","Fast EMA",10,4,18],["slow","Slow EMA",40,25,60],
  ["lots","Lots",1,1,3],["limit","Trades per day",3,1,8],
  ["loss","Daily loss limit (₹)",5000,1000,100000],["study","Sweep nearby periods",false]
]
const common = [["start","From (IST)","09:30"],["rsi_min","RSI minimum",0,0,100],
  ["rsi_max","RSI maximum",100,0,100],["atr_min","Minimum ATR (points)",0,0,100,0.1],
  ["trend","Trend EMA period",0,0,100]]
let catalog, selected=null, library=[], runs=[]
function controls(container,schema,values){
  const target=$(container)
  target.replaceChildren()
  for(const [key,title,base,min,max,step=1] of schema){
    const label=document.createElement("label")
    label.textContent=title
    const el=document.createElement(typeof base==="object"?"select":"input")
    el.id=key
    el.name=key
    if(typeof base==="object"){
      for(const [k,v] of Object.entries(base))el.add(new Option(v,k))
      el.value=values?.[key]??el.options[0].value
    }else if(typeof base==="boolean"){
      el.type="checkbox";el.checked=values?.[key]??base;label.className="check"
    }else{
      el.type=typeof base==="number"?"number":"time"
      el.required=true
      el.min=min??"09:30";el.max=max??"15:00";el.step=el.type==="time"?60:step
      el.value=values?.[key]??base
    }
    label.append(el)
    target.append(label)
  }
}
function render(profile){
  const fut=$("kind").value==="futures"
  controls("settings",fut?futures:options,profile?.settings)
  if(!fut){
    const dates=document.createElement("div")
    dates.id="dates"
    $("settings").append(dates)
    pickHistory(dates,catalog,profile?.settings||{})
    if(profile&&!profile.settings.dataset){
      $("settings").querySelector('[name=first]').value="2026-03-10"
      $("settings").querySelector('[name=last]').value="2026-03-10"
    }
  }
  const filters=[...common]
  filters.splice(1,0,["end","Until (IST)",fut?"14:45":"14:00"])
  if(!fut)filters.push(["vix_min","VIX minimum",10,0,100],["vix_max","VIX maximum",30,0,100])
  controls("filters",filters,profile?.filters)
  $("guide").textContent=fut?"Long entries require price above the optional trend EMA. Filters never block exits.":"Spot must be above the trend EMA for calls or below for puts. This fixture uses VIX 16."
  if(fut){
    $("market").onchange=()=>{const shared=$("market").value==="both";$("study").disabled=shared;if(shared)$("study").checked=false}
    $("market").onchange()
  }
}
function fields(id){
  return Object.fromEntries([...$(id).querySelectorAll("input,select")].map(e=>[e.name,e.type==="checkbox"?e.checked:e.type==="number"?e.valueAsNumber:e.value]))
}
function select(profile){
  selected=profile
  $("kind").value=profile?.kind??"options"
  $("name").value=profile?.name??""
  $("enabled").checked=profile?.enabled??true
  $("enabled").onchange()
  $("heading").textContent=profile?"Edit strategy · v"+profile.revision:"New strategy"
  $("message").textContent=""
  $("copy").disabled=!profile
  render(profile)
  $("list").replaceChildren()
  $("count").textContent=library.length
  if(!library.length)$("list").textContent="Save your first strategy to see it here."
  for(const item of library){
    const button=document.createElement("button"), note=document.createElement("p")
    note.textContent=(item.kind==="options"?"ORB":"EMA")+" · "+(item.enabled?"Enabled":"Disabled")+" · v"+item.revision
    button.textContent=item.name
    button.append(note)
    button.classList.toggle("chosen",item.id===profile?.id)
    button.onclick=()=>select(item)
    $("list").append(button)
  }
}
function compare(){
  $("rows").replaceChildren()
  for(const r of runs){
    const s=r.summary,p=s.profile
    const capital=s.capital??s.starting_capital
    const net=s.net_profit??(s.ending_capital-capital)
    const row=$("rows").insertRow()
    for(const value of [p.name+" · v"+p.revision,s.market??("NIFTY · "+(s.sessions||1)+"d"),s.trades,
        net.toLocaleString("en-IN",{style:"currency",currency:"INR"}),(net/capital*100).toFixed(2)+"%"]){
      row.insertCell().textContent=value
    }
    const link=document.createElement("a")
    link.textContent="Open →";link.href=(p.kind==="options"?"/":"/futures")+"?run="+r.id
    row.insertCell().append(link)
  }
  if(!runs.length){const td=$("rows").insertRow().insertCell();td.colSpan=6;td.textContent="Run a saved strategy to compare results here."}
}
async function api(path,payload){
  const res=await fetch(path,payload?{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)}:{})
  if(!res.ok)throw Error(res.status===409?"Workspace busy or strategy disabled.":"Check the name, settings and version. Refresh if another tab changed this strategy.")
  return res.json()
}
$("new").onclick=()=>select(null)
$("kind").onchange=()=>render()
$("enabled").onchange=()=>{$("test").disabled=!$("enabled").checked}
$("copy").onclick=()=>{
  const clone={...selected,name:$("name").value.slice(0,53)+" copy",kind:$("kind").value,settings:fields("settings"),filters:fields("filters"),enabled:$("enabled").checked}
  select(null);$("kind").value=clone.kind;render(clone)
  $("name").value=clone.name;$("enabled").checked=clone.enabled;$("enabled").onchange();$("name").focus()
}
$("editor").onsubmit=async e=>{
  e.preventDefault()
  const run=e.submitter===$("test")
  const f=fields("filters"),s=fields("settings")
  const msg=$("message")
  if(f.start>=f.end||f.rsi_min>=f.rsi_max||f.vix_min>=f.vix_max||f.trend===1){
    msg.textContent="Use increasing ranges and a trend EMA of 0 or 2–100.";return
  }
  if(s.market&&s.capital<500000*s.lots){msg.textContent="Allow ₹5,00,000 per lot.";return}
  const profile={id:selected?.id??null,revision:selected?.revision??0,name:$("name").value.trim(),enabled:$("enabled").checked,kind:$("kind").value,settings:s,filters:f}
  $("editor").inert=$("list").inert=$("new").disabled=true
  try{
    const saved=JSON.stringify(profile)===JSON.stringify(selected)?selected:await api("/profiles",profile)
    library=await api("/profiles");select(saved)
    if(run){
      msg.textContent="Strategy saved. Running OpenAlgo…"
      const result=await api("/profiles/run",{id:saved.id,revision:saved.revision})
      runs.unshift(result);compare()
      msg.textContent="Completed "+result.summary.trades+" trades. Open the result below."
    }else msg.textContent="Saved locally."
  }catch(error){msg.textContent=error.message}
  finally{$("editor").inert=$("list").inert=$("new").disabled=false}
}
async function init(){
  catalog=await datasetsReady
  library=await api("/profiles")
  select(library.find(s=>s.id===location.hash.slice(1))??library[0]??null)
  const lists=await Promise.all([api("/runs"),api("/research")])
  runs=lists.flat().filter(r=>r.summary.profile).sort((a,b)=>b.created.localeCompare(a.created))
  compare()
}
init().catch(e=>$("message").textContent=e.message)
