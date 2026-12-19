(()=>{
  const get=id=>document.getElementById(id)
  const controls=['connectMock','freezeMock','dropMock','endMock'].map(get)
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
    controls.forEach((b,i)=>b.disabled=i===0?active:!active)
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
      const response=await fetch('/market',action?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action})}:{})
      if(action==='start' && response.status===400){
        get('feedState').textContent='Validation failed. Check loopback access and proxy exclusions.'
        get('checkReport').hidden=true
        controls[0].disabled=false
        return
      }
      if(!response.ok)throw Error()
      const data=await response.json()
      if(current===version)display(data)
    }catch{
      if(current!==version)return
      get('feedState').textContent='Feed unavailable · Checking status…'
      get('quotes').replaceChildren()
      timer=setTimeout(()=>refresh(),2500)
    }
  }
  controls.forEach((button,i)=>button.onclick=()=>refresh(['start',paused?'resume':'pause','drop','stop'][i]))
  refresh()
})()
