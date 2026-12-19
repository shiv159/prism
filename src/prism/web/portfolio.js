const $=id=>document.getElementById(id)
const num=v=>v==null?"—":v.toLocaleString("en-IN",{maximumFractionDigits:2})
const cash=v=>v==null?"—":v.toLocaleString("en-IN",{style:"currency",currency:"INR",maximumFractionDigits:2})
const pct=v=>v==null?"—":num(100*v)+"%"
const make=(tag,text="",cls="")=>Object.assign(document.createElement(tag),{textContent:text,className:cls})
const modes=["fixed","shared"]
const titles={fixed:"Fixed",shared:"Shared",standalone:"Standalone"}
let choices=[],catalog=[],legs=[],current=null,tab="performance",loading=false
function table(parent,headers,rows){
  const grid=make("table"),head=grid.createTHead().insertRow(),body=grid.createTBody()
  headers.forEach(h=>head.append(make("th",h)))
  for(const values of rows){
    const row=body.insertRow()
    values.forEach(v=>{row.insertCell().textContent=v})
  }
  parent.append(grid)
}
function split(){
  legs.forEach((leg,i)=>leg.weight=Math.floor(100/legs.length)+(i<100%legs.length?1:0))
  editor()
}
function totals(){
  const sum=legs.reduce((n,l)=>n+l.weight,0)
  $("total").textContent=sum+"% allocated"
  $("total").className=sum===100?"pos":"neg"
  legs.forEach((l,i)=>$("budget"+i).textContent=cash(l.weight*$("capital").valueAsNumber/100)+" · "+l.lots+" lot(s)")
  const duplicate=new Set(legs.map(l=>l.key)).size!==legs.length
  const valid=legs.every(l=>choices.some(c=>c.key===l.key))
  $("run").disabled=loading||duplicate||sum!==100||!valid
  $("add").disabled=legs.length>=4
  if(!loading)$("status").textContent=!valid?"Replace unavailable versions to run again.":duplicate?"Select distinct strategy legs.":sum!==100?"Allocate exactly 100%.":current?"Run again to apply changes.":"Ready to compare."
}
function editor(){
  $("legs").replaceChildren()
  legs.forEach((leg,i)=>{
    const letter="ABCD"[i],line=make("div","","leg"),select=make("select"),weight=make("input"),remove=make("button","×")
    select.setAttribute("aria-label","Strategy "+letter)
    for(const c of choices)select.add(new Option(c.label,c.key))
    if(!choices.some(c=>c.key===leg.key))select.add(new Option(leg.label+" (archived)",leg.key))
    select.value=leg.key
    select.onchange=()=>{legs[i]={...choices.find(c=>c.key===select.value),weight:leg.weight};totals()}
    Object.assign(weight,{type:"number",min:1,max:99,required:true,value:leg.weight})
    weight.setAttribute("aria-label","Allocation "+letter+" (%)")
    weight.oninput=()=>{legs[i].weight=Number(weight.value);totals()}
    Object.assign(remove,{type:"button",disabled:legs.length<=2})
    remove.setAttribute("aria-label","Remove "+letter)
    remove.onclick=()=>{legs.splice(i,1);split()}
    line.append(make("span",letter),select,weight,make("span","%"),remove)
    $("legs").append(line,Object.assign(make("p"),{id:"budget"+i}))
  })
  totals()
}
function item(source,revision,leg,label,lots){
  return {source,revision,leg,label,lots,key:source+"-"+revision+"-"+leg}
}
function populate(profiles){
  for(const p of profiles){
    const s=p.settings,opts=p.kind==="options",side=opts?s.strategy:s.market
    for(const leg of side==="both"?(opts?["atm","otm"]:["NIFTY","BANKNIFTY"]):[side]){
      choices.push(item(p.id,p.revision,leg,p.name+" · "+leg.toUpperCase()+(p.revision?" v"+p.revision:""),s.lots))
    }
  }
}
function chart(){
  const s=current.scenarios
  const dates=Object.keys(s.fixed.curve)
  const series=modes.map(m=>[current.inputs.capital,...Object.values(s[m].curve)])
  const lo=Math.min(...series.flat()),hi=Math.max(...series.flat()),pad=Math.max(1,(hi-lo)*.1)
  const x=i=>108+620*i/dates.length,y=v=>185-163*(v-lo+pad)/(hi-lo+2*pad)
  let svg=""
  for(let i=0;i<=4;i++){
    const v=lo-pad+(hi-lo+2*pad)*i/4
    svg+='<path stroke="#e4eaf1" d="M108 '+y(v)+'H728"/><text text-anchor="end" x="98" y="'+(y(v)+4)+'">'+cash(Math.round(v))+'</text>'
  }
  const ticks=Math.min(5,dates.length)
  for(let i=0;i<=ticks;i++){
    const j=Math.round(i*dates.length/ticks)
    svg+='<text x="'+x(j)+'" y="210" text-anchor="middle">'+(j?dates[j-1].slice(8)+" Mar":"Start")+'</text>'
  }
  series.forEach((values,index)=>{
    const path=values.map((v,i)=>(i?"L":"M")+x(i)+" "+y(v)).join(" ")
    svg+='<path stroke="'+(index?"#6955be":"#08765a")+'" stroke-width="2.7" fill="none" '+(index?'stroke-dasharray="6 4"':'')+' d="'+path+'"/>'
  })
  dates.forEach((d,i)=>{
    const width=620/dates.length
    svg+='<rect x="'+(x(i+1)-width/2)+'" y="6" width="'+width+'" height="180" fill="transparent"><title>'+d+" · Fixed "+cash(s.fixed.curve[d])+" · Shared "+cash(s.shared.curve[d])+'</title></rect>'
  })
  $("comparison").innerHTML=svg
}
function detail(){
  if(!current)return
  const panel=$("detail"),s=current.scenarios,letters=Object.keys(current.members)
  panel.replaceChildren()
  const note=text=>panel.append(make("p",text))
  const metrics=m=>[cash(m.net_profit),pct(m.total_return),pct(m.max_drawdown),num(m.sharpe),num(m.sortino),num(m.profit_factor),pct(m.win_rate),m.trades]
  const columns=["Net P&L","Return","Drawdown","Sharpe","Sortino","Profit factor","Win rate","Trades"]
  if(tab==="performance"){
    table(panel,["Account",...columns],modes.map(k=>[titles[k],...metrics(s[k].metrics)]))
    table(panel,["Account","Peak margin","Rejected orders","SDK refusals","Risk events"],modes.map(k=>[titles[k],cash(s[k].peak_margin),s[k].rejected,s[k].refused,s[k].risk_events]))
    note("Rejected orders and SDK refusals are separate ledger counts. Undefined metrics appear as —.")
  }else if(tab==="standalone"){
    note("Each leg gets "+cash(current.inputs.capital)+" independently. Account caps are off here. Leg limits still apply. These returns are not additive.")
    table(panel,["Leg",...columns],letters.map(k=>[k,...metrics(s.standalone.parts[k].metrics)]))
  }else if(tab==="contributions"){
    for(const mode of modes){
      panel.append(make("h3",titles[mode]+" capital"))
      table(panel,["Leg","Net P&L","Peak margin","P&L in drawdown","Trades","Rejected","Refused"],letters.map(k=>{
        const p=s[mode].parts[k],c=p.contribution
        return [k,cash(c.net_pnl_rupees),cash(c.peak_margin_rupees),cash(c.drawdown_pnl_rupees),p.metrics.trades,p.rejected,c.orders_refused]
      }))
      for(const k of letters){
        const reasons=Object.entries(s[mode].parts[k].reasons)
        if(reasons.length)note(k+" · "+reasons.map(([code,n])=>code.replaceAll("_"," ")+" × "+n).join(" · "))
      }
    }
  }else if(tab==="correlation"){
    note("OpenAlgo session return correlation. Values near +1 indicate similar movement. A short sample or flat strategy can make correlation unreliable or undefined.")
    for(const mode of ["standalone",...modes]){
      const matrix=s[mode].correlation
      table(panel,[titles[mode],...letters],letters.map(k=>[k,...letters.map(j=>num(matrix[k]?.[j]))]))
    }
  }else{
    if(current.checks){
      note("OpenAlgo standalone checks · Select a check for the SDK rule and explanation. Not judged means insufficient evidence.")
      for(const k of letters){
        const block=make("details")
        block.append(make("summary",k+" · "+current.members[k].profile.name))
        for(const check of current.checks[k]){
          const entry=make("details")
          entry.append(make("summary",check.check.replaceAll("_"," ")+" · "+check.verdict),
            make("p",check.question+" "+check.note),make("p","Rule: "+check.rule))
          block.append(entry)
        }
        panel.append(block)
      }
    }else note("Run a new comparison for per-leg robustness checks.")
    note("OpenAlgo Monte Carlo · 1,000 session resamples per account, seed 42. Columns are independent percentiles, not forecasts.")
    table(panel,["Percentile","Fixed return","Shared return","Fixed drawdown","Shared drawdown"],s.fixed.simulation.map((r,i)=>[pct(r.percentile),pct(r.final_return),pct(s.shared.simulation[i].final_return),pct(r.max_drawdown),pct(s.shared.simulation[i].max_drawdown)]))
  }
}
function show(r){
  current=r
  const s=r.scenarios,form=r.inputs
  $("period").textContent=form.first+" – "+form.last+" · "+s.fixed.metrics.sessions+" sessions"
  $("ref").textContent=r.id.slice(0,8)
  $("totals").replaceChildren()
  for(const mode of modes){
    const m=s[mode].metrics,card=make("div")
    card.append(make("span",titles[mode]+" capital"),make("b",cash(m.end_equity)),make("p",cash(m.net_profit)+" · "+pct(m.total_return),m.net_profit<0?"neg":"pos"))
    $("totals").append(card)
  }
  const delta=s.fixed.metrics.end_equity-s.shared.metrics.end_equity
  $("difference").textContent=Math.abs(delta)<.005?"Both accounts finished at the same balance.":(delta>0?"Fixed":"Shared")+" capital finished "+cash(Math.abs(delta))+" ahead on this synthetic sample."
  $("roster").replaceChildren()
  table($("roster"),["Leg","Strategy","Instrument","Lots","Weight","Budget"],Object.entries(r.members).map(([k,v])=>[k,v.profile.name+(v.revision?" v"+v.revision:""),v.leg.toUpperCase(),v.profile.settings.lots,v.weight+"%",cash(v.budget)]))
  $("roster").append(make("p","Account limits · Loss "+(form.loss?cash(form.loss):"off")+" · Entries "+(form.limit||"off")+" · "+form.ticks+" tick(s) slippage"))
  $("export").hidden=false
  $("export").href="/comparisons/"+r.id+"/download"
  $("history").value=r.id
  chart()
  detail()
}
async function request(path,body){
  const res=await fetch(path,body?{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}:{})
  if(!res.ok)throw Error(res.status===409?"A simulation is busy. Retry shortly.":"Check the strategy versions, date range and inputs.")
  return res.json()
}
async function busy(task){
  loading=true
  $("history").disabled=$("allocation").inert=true
  $("status").textContent="Running OpenAlgo…"
  try{await task();loading=false;totals();if(!$("run").disabled)$("status").textContent="Saved locally · Mock data only"}
  catch(e){$("status").textContent=e.message}
  finally{loading=false;$("history").disabled=$("allocation").inert=false}
}
async function load(saved){
  const list=await request("/comparisons")
  $("history").replaceChildren(...list.map(r=>new Option(r.inputs.first+" · "+cash(r.inputs.capital)+" · "+r.id.slice(0,6),r.id)))
  const r=saved||(list.length&&await request("/comparisons/"+list[0].id))
  if(!r){$("history").add(new Option("No saved comparisons",""));return}
  const settings=r.inputs
  for(const k of ["capital","loss","limit","ticks"])$(k).value=settings[k]
  pickHistory($("dates"),catalog,settings)
  legs=Object.values(r.members).map(v=>({...item(v.source,v.revision,v.leg,v.profile.name+" "+v.leg,v.profile.settings.lots),weight:v.weight}))
  show(r)
  editor()
  if(!loading&&!$("run").disabled)$("status").textContent="Saved locally · Mock data only"
}
$("add").onclick=()=>{
  const choice=choices.find(c=>!legs.some(l=>l.key===c.key))
  if(choice){legs.push({...choice});split()}
}
$("equal").onclick=split
$("allocation").oninput=()=>{if(!loading)totals()}
$("history").onchange=()=>busy(async()=>load(await request("/comparisons/"+$("history").value)))
$("allocation").onsubmit=e=>{
  e.preventDefault()
  const body=Object.fromEntries(new FormData(e.target))
  for(const k of ["capital","loss","limit","ticks"])body[k]=$(k).valueAsNumber
  body.legs=legs.map(({source,revision,leg,weight})=>({source,revision,leg,weight}))
  if(body.first>=body.last){$("status").textContent="Choose at least two sessions.";return}
  if(body.dataset!=="sample"&&legs.every(l=>["NIFTY","BANKNIFTY"].includes(l.leg))){$("status").textContent="Futures require the built-in sample.";return}
  busy(async()=>load(await request("/comparisons",body)))
}
document.querySelectorAll("[data-tab]").forEach(btn=>btn.onclick=()=>{
  document.querySelector(".active").classList.remove("active")
  btn.classList.add("active")
  tab=btn.dataset.tab
  detail()
})
async function init(){
  catalog=await datasetsReady
  pickHistory($("dates"),catalog)
  const profiles=await request("/profiles")
  populate([{id:"options",revision:0,name:"ORB",kind:"options",settings:{strategy:"both",lots:1}},
    {id:"futures",revision:0,name:"EMA",kind:"futures",settings:{market:"both",lots:1}},
    ...profiles.filter(p=>p.enabled)])
  legs=choices.slice(0,2).map((c,i)=>({...c,weight:i?30:70}))
  editor()
  await load()
}
init().catch(e=>$("status").textContent=e.message)
