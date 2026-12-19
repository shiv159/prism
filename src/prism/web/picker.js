// Shared data and date selectors for research and saved profiles.
window.datasetsReady=fetch('/datasets').then(r=>r.json())
window.pickHistory=(root,items,values={})=>{
  const select=(name,title)=>{
    const label=document.createElement('label')
    label.textContent=title
    const box=document.createElement('select')
    box.name=name
    label.append(box)
    root.append(label)
    return box
  }
  root.replaceChildren()
  const dataset=select('dataset','Mock history'),first=select('first','First session'),last=select('last','Last session')
  for(const item of items)dataset.add(new Option(item.id==='sample'?'March sample':'Import · '+item.id.slice(0,8),item.id))
  dataset.value=values.dataset||'sample'
  function range(from,to){
    const dates=items.find(d=>d.id===dataset.value).sessions.map(d=>d.day)
    const choices=()=>dates.map(d=>new Option(d.slice(8)+' Mar 2026',d))
    first.replaceChildren(...choices())
    last.replaceChildren(...choices())
    first.value=dates.includes(from)?from:dates[0]
    last.value=dates.includes(to)?to:dates.at(-1)
  }
  dataset.onchange=()=>range()
  first.onchange=()=>{if(last.value<first.value)last.value=first.value}
  last.onchange=()=>{if(last.value<first.value)first.value=last.value}
  range(values.first,values.last)
}
