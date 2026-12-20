(()=>{
  const get=id=>document.getElementById(id)
  const controls=['connectMock','freezeMock','dropMock','endMock'].map(get)
  controls.push(get('tradeMock'),get('flattenMock'))
  controls.push(get('suspendStream'),get('restoreStream'))
  const choices=[]
  const picks=()=>Array.from(get('streamLegs').querySelectorAll('select'))
  function addLeg(){
    const row=document.createElement('div'),sel=document.createElement('select'),remove=document.createElement('button')
    sel.setAttribute('aria-label','Strategy leg')
    choices.forEach((x,i)=>sel.add(new Option(x.label,i)))
    sel.selectedIndex=Math.max(0,choices.findIndex((_,i)=>!picks().some(p=>p.selectedIndex===i)))
    sel.onchange=()=>{
      const minimum=Math.max(...picks().map(p=>choices[p.selectedIndex].min))
      get('scapital').min=minimum
      if(+get('scapital').value<minimum)get('scapital').value=minimum
    }
    remove.textContent='Remove'
    remove.onclick=()=>{if(picks().length>1)row.remove();sel.onchange();get('addStream').disabled=false}
    row.append(sel,remove)
    get('streamLegs').append(row);sel.onchange()
    get('addStream').disabled=picks().length>=Math.min(4,choices.length)
  }
  function settings(){
    const legs=picks().map(p=>choices[p.selectedIndex].leg)
    return {legs,capital:+get('scapital').value,loss:+get('sloss').value,limit:+get('slimit').value}
  }
  async function sessions(){
    const saved=await fetch('/streams').then(r=>r.json())
    get('resumeList').replaceChildren(...saved.map(s=>new Option(s.time+' IST · '+s.legs+' legs · '+s.id.slice(0,8),s.id)))
    get('restoreStream').disabled=!saved.length
    get('resumeList').parentElement.hidden=!saved.length
  }
  get('addStream').onclick=addLeg
  let timer,paused=false,version=0
  function draw(q){
    const card=document.createElement('div')
    const name=document.createElement('span'),price=document.createElement('b')
    name.textContent=q.symbol+' · '+q.age.toFixed(1)+'s ago'
    price.textContent=q.price.toLocaleString('en-IN',{minimumFractionDigits:2})
    const chart=document.createElementNS('http://www.w3.org/2000/svg','svg')
    chart.setAttribute('viewBox','0 0 140 36')
    chart.setAttribute('aria-hidden','true')
    const trace=document.createElementNS(chart.namespaceURI,'polyline')
    const low=Math.min(...q.history),range=Math.max(.01,Math.max(...q.history)-low)
    trace.setAttribute('points',q.history.map((p,i)=>[139*i/Math.max(1,q.history.length-1),33-30*(p-low)/range].join(',')).join(' '))
    chart.append(trace)
    card.append(name,price,chart)
    return card
  }
  function display(data){
    const active=data.state!=='Stopped'
    paused=data.paused
    get('feedState').textContent=data.state+' · '+data.ticks+' ticks · '+data.connections+' connections'
    get('feedState').className=data.state==='Streaming'?'pos':active?'neg':''
    get('quotes').replaceChildren(...(active?data.quotes.map(draw):[]))
    get('freezeMock').textContent=paused?'Resume ticks':'Pause ticks'
    const s=data.strategy
    const trading=active && s && ['Synced','Waiting'].includes(s.status)
    controls.forEach((b,i)=>b.disabled=(i===0||i===4)?active:!active)
    get('flattenMock').disabled=!trading
    get('endMock').disabled=Boolean(trading)
    get('streamSetup').disabled=active
    get('suspendStream').disabled=!trading||!s?.minutes
    get('restoreStream').disabled=active||!get('resumeList').value
    get('streamReport').hidden=!s
    if(s){
      get('streamState').textContent='Stream paper · '+s.status+' · '+(s.time||'09:15')+' IST · '+s.minutes+' completed minutes · Equity ₹'+(s.equity??s.config.capital).toLocaleString('en-IN')+' · '+(s.positions||[]).length+' open'+(s.flatten_requested?' · Flatten queued':'')
      const names=Object.entries(s.config.legs).map(([name,x])=>name+' · '+(x.market||'NIFTY')+' '+x.profile.name+' v'+x.revision+' '+x.leg.toUpperCase()+' × '+x.profile.settings.lots)
      get('streamRoster').textContent=names.join('  |  ')+' · '+(s.recovered||0)+' recovered · '+(s.rejected||[]).length+' rejected'
      get('streamHoldings').textContent=(s.positions||[]).map(x=>x.owner+' · '+x.qty+' × '+x.symbol+' · P&L ₹'+x.pnl.toFixed(2)).join('  |  ')
      const risk=s.risk
      get('streamRisk').textContent=risk?'Gross exposure ₹'+risk.exposure.toLocaleString('en-IN')+' · Margin ₹'+risk.margin.toLocaleString('en-IN')+' · Available ₹'+risk.cash.toLocaleString('en-IN')+' · Risk P&L ₹'+risk.pnl.toLocaleString('en-IN')+' · Entries '+risk.entries+'/'+s.config.limit:''
      get('streamAlert').textContent=[...(s.alerts||[]).map(a=>a.at+' '+a.name),...(s.rejected||[]).map(o=>o.at+' '+o.strategy+' '+o.reason)].slice(-4).join(' · ')
      get('auditStream').disabled=!s.decisions?.length
      get('auditStream').onclick=()=>{
        const a=document.createElement('a')
        a.href=URL.createObjectURL(new Blob([JSON.stringify({id:s.id,config:s.config,decisions:s.decisions},null,2)],{type:'application/json'}))
        a.download='mock-decisions-'+s.id+'.json'
        a.click()
        setTimeout(()=>URL.revokeObjectURL(a.href),1000)
      }
      const table=get('streamOrders')
      table.replaceChildren()
      for(const row of [['Time','Leg','Paper order','Side','Contract','Qty','Fill ₹'],...s.orders.map(o=>[o.placed_at,o.owner,o.broker_order_id,o.action,o.symbol,o.filled_qty,o.avg_fill_price])]){
        const tr=table.insertRow()
        for(const value of row)tr.insertCell().textContent=value
      }
    }
    get('checkReport').hidden=!data.checks.length
    get('checkSummary').textContent=data.checks.length+' mock HTTP checks passed'
    get('checkList').replaceChildren(...data.checks.map(label=>{
      const li=document.createElement('li')
      li.textContent=label
      return li
    }))
    if(active)timer=setTimeout(()=>refresh(),500)
  }
  async function refresh(action){
    const current=++version
    clearTimeout(timer)
    if(action){
      controls.forEach(b=>b.disabled=true)
      get('feedState').textContent=action==='start'?'Checking mock sandbox…':'Updating…'
    }
    try{
      if(action)get('streamError').textContent=''
      const body={action}
      if(action==='trade')body.options=settings()
      if(action==='restore')body.id=get('resumeList').value
      const response=await fetch('/market',action?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})
      if(response.status===400){
        get('streamError').textContent=action==='restore'?'Recovery held. Check the saved inputs and paper order history.':action==='trade'?'Check account limits and distinct, enabled strategy legs. Reload to refresh revisions.':'Request blocked. Check feed state and loopback access.'
        return refresh()
      }
      if(!response.ok)throw Error()
      const data=await response.json()
      if(current===version){display(data);if(data.state==="Stopped")await sessions()}
    }catch{
      if(current!==version)return
      get('feedState').textContent='Feed unavailable · Checking status…'
      get('quotes').replaceChildren()
      timer=setTimeout(()=>refresh(),2500)
    }
  }
  controls.forEach((button,i)=>button.onclick=()=>refresh(['start',paused?'resume':'pause','drop','stop','trade','flatten','suspend','restore'][i]))
  fetch('/profiles').then(r=>r.json()).then(profiles=>{
    profiles.unshift({id:'options',revision:0,enabled:true,name:'ORB',kind:'options',settings:{strategy:'both'}},
      {id:'futures',revision:0,enabled:true,name:'EMA',kind:'futures',settings:{market:'both',lots:1}})
    for(const p of profiles.filter(p=>p.enabled)){
      const future=p.kind==='futures'
      for(const market of ['NIFTY','BANKNIFTY']){
        for(const side of future?[market]:['atm','otm']){
          if(!['both',side].includes(future?p.settings.market:p.settings.strategy))continue
          choices.push({label:market+' · '+(future?'FUT':side.toUpperCase())+' · '+p.name+(p.revision?' v'+p.revision:''),leg:{source:p.id,revision:p.revision,leg:side,market},min:future?500000*p.settings.lots:1000})
        }
      }
    }
    addLeg()
    refresh()
  }).catch(()=>get('streamError').textContent='Cannot load strategy profiles.')
})()
