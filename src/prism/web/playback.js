// Inspect recorded account marks. No streaming or order transport.
(() => {
  const el=id=>document.getElementById(id)
  const play=el("play"), day=el("day"), minute=el("minute")
  let timer, sessions, trades, capital, history
  const rupees=v=>v.toLocaleString("en-IN",{style:"currency",currency:"INR"})

  function pause(){
    clearInterval(timer)
    timer=null
    play.textContent="▶ Play"
  }
  function paint(){
    const i=minute.valueAsNumber, current=sessions[Number(day.value)]
    const time=current.times[i], value=current.balances[i]
    const cursor=el("cursor")
    if(cursor){
      const x=80+(i+1)*680/375
      cursor.setAttribute("x1",x)
      cursor.setAttribute("x2",x)
    }
    const active=trades.filter(t=>t.day===current.day && t.start<time && t.end>=time)
    el("mark").textContent=time+" IST · Equity "+rupees(value)+" · Run P&L "+rupees(value-capital)
    el("positions").textContent=active.length
      ?"Held during this bar: "+active.map(t=>t.symbol+" × "+t.qty).join(", ")
      :"No positions during this bar"
  }
  function plot(){
    if(!el("spot"))return
    el("spot").hidden=!history?.length
    if(!history?.length)return
    const date=sessions[Number(day.value)].day
    const bars=history.filter(row=>row[0].startsWith(date))
    const hi=Math.max(...bars.map(b=>b[2])),lo=Math.min(...bars.map(b=>b[3]))
    const y=v=>182-(v-lo)*145/(hi-lo||1)
    let svg=""
    for(let i=0;i<=4;i++){
      const value=lo+(hi-lo)*i/4
      svg+='<path stroke="#e4ebf2" d="M80 '+y(value)+'H760"/><text x="72" text-anchor="end" y="'+(y(value)+4)+'">'+value.toFixed(1)+'</text>'
    }
    const notes=[]
    bars.forEach(([at,o,h,l,c],i)=>{
      const x=80+(i+.5)*680/75, color=c>=o?"#07836b":"#c54c50"
      const time=at.slice(11,16)
      const related=trades.filter(t=>t.day===date)
      const until=bars[i+1]?.[0].slice(11,16)??"15:30"
      const buys=related.filter(t=>t.start>=time&&t.start<until),sells=related.filter(t=>t.end>=time&&t.end<until)
      notes.push(time+" · O "+o+"  H "+h+"  L "+l+"  C "+c+
        buys.map(t=>" · "+t.start+" Buy "+t.symbol).join("")+sells.map(t=>" · "+t.end+" Exit "+t.symbol).join(""))
      svg+='<g tabindex="0"><path stroke="'+color+'" d="M'+x+' '+y(l)+'V'+y(h)+'"/><rect fill="'+color+'" x="'+(x-3)+'" y="'+Math.min(y(o),y(c))+'" width="6" height="'+Math.max(1,Math.abs(y(o)-y(c)))+'"/>'
      if(buys.length)svg+='<text x="'+x+'" text-anchor="middle" class="up" y="'+(y(l)+14)+'">▲</text>'
      if(sells.length)svg+='<text x="'+x+'" text-anchor="middle" class="down" y="'+(y(h)-6)+'">▼</text>'
      svg+='<rect fill="transparent" x="'+(x-4.5)+'" y="5" width="9" height="195"/></g>'
      if(i%15===0)svg+='<text text-anchor="middle" x="'+x+'" y="219">'+time+'</text>'
    })
    el("candles").innerHTML=svg+'<line id="cursor" y1="12" y2="195" stroke="#58657b" stroke-dasharray="4 3" pointer-events="none"/>'
    el("inspection").textContent="Inspect a candle for prices or select it to seek. Full session shown."
    el("candles").querySelectorAll("g").forEach((group,i)=>{
      group.onmouseenter=group.onfocus=()=>{el("inspection").textContent=notes[i]}
      group.onclick=()=>{pause();minute.value=i*5+4;paint()}
      group.onkeydown=e=>{if(e.key==="Enter")group.onclick()}
    })
  }
  function reset(){
    pause()
    plot()
    minute.max=sessions[Number(day.value)].times.length-1
    minute.value=0
    paint()
  }
  window.loadPlayback=r=>{
    pause()
    const futures=Boolean(r.summary.market)
    el("playback").hidden=true
    if(!r.summary.engine || (futures&&!r.playback))return
    history=r.candles
    capital=r.summary.capital??r.summary.starting_capital
    sessions=futures?r.playback:r.daily?r.daily.map((d,i)=>{
      const marks=r.equity.slice(i*375,(i+1)*375)
      return {day:d.day,times:marks.map(e=>e.at.slice(11,16)),balances:marks.map(e=>e.equity)}
    }):[{day:"10 Mar",times:r.equity.map(e=>e.at.slice(11,16)),balances:r.equity.map(e=>e.equity)}]
    trades=r.trades.map(t=>futures
      ?{day:t.entry_time.slice(0,6),start:t.entry_time.slice(-5),end:t.exit_time.slice(-5),symbol:t.symbol,qty:t.entry_units}
      :{day:r.daily?t.entry.slice(0,10):"10 Mar",start:t.entry.slice(11,16),end:t.exit.slice(11,16),symbol:t.strike+" "+t.side,qty:t.qty})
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
