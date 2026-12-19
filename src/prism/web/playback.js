// Inspect recorded account marks. No streaming or order transport.
(() => {
  const el=id=>document.getElementById(id)
  const play=el("play"), day=el("day"), minute=el("minute")
  let timer, sessions, trades, capital
  const rupees=v=>v.toLocaleString("en-IN",{style:"currency",currency:"INR"})

  function pause(){
    clearInterval(timer)
    timer=null
    play.textContent="▶ Play"
  }
  function paint(){
    const i=minute.valueAsNumber, current=sessions[Number(day.value)]
    const time=current.times[i], value=current.balances[i]
    const active=trades.filter(t=>t.day===current.day && t.start<time && t.end>=time)
    el("mark").textContent=time+" IST · Equity "+rupees(value)+" · Run P&L "+rupees(value-capital)
    el("positions").textContent=active.length
      ?"Held during this bar: "+active.map(t=>t.symbol+" × "+t.qty).join(", ")
      :"No positions during this bar"
  }
  function reset(){
    pause()
    minute.max=sessions[Number(day.value)].times.length-1
    minute.value=0
    paint()
  }
  window.loadPlayback=r=>{
    pause()
    const futures=Boolean(r.summary.market)
    el("playback").hidden=true
    if(!r.summary.engine || (futures&&!r.playback))return
    capital=r.summary.capital??r.summary.starting_capital
    sessions=futures?r.playback:[{day:"10 Mar",times:r.equity.map(e=>e.at.slice(11,16)),balances:r.equity.map(e=>e.equity)}]
    trades=r.trades.map(t=>futures
      ?{day:t.entry_time.slice(0,6),start:t.entry_time.slice(-5),end:t.exit_time.slice(-5),symbol:t.symbol,qty:t.entry_units}
      :{day:"10 Mar",start:t.entry.slice(11,16),end:t.exit.slice(11,16),symbol:t.strike+" "+t.side,qty:t.qty})
    day.replaceChildren(...sessions.map((s,i)=>new Option(s.day,i)))
    el("playback").hidden=false
    reset()
  }
  el("speed").onchange=()=>{if(timer){pause();play.click()}}
  day.onchange=reset
  minute.oninput=paint
  play.onclick=()=>{
    if(timer)return pause()
    if(minute.value===minute.max)reset()
    play.textContent="Ⅱ Pause"
    timer=setInterval(()=>{
      minute.value=minute.valueAsNumber+1
      paint()
      if(minute.value===minute.max)pause()
    },1000/Number(el("speed").value))
  }
  document.addEventListener("visibilitychange",()=>{if(document.hidden)pause()})
})()
