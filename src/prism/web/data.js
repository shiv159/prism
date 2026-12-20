const el=id=>document.getElementById(id)
let catalog=[]
function show(){
 const d=catalog.find(x=>x.id===el("catalog").value)
 const rows=d.sessions, count=rows.reduce((n,r)=>n+r.rows,0)
 el("stats").replaceChildren()
 for(const [name,value] of [["Sessions",rows.length],["Spot bars",count],["Option quotes",count*10],["Expiries",new Set(rows.map(r=>r.expiry)).size]]){
   const div=document.createElement("div"), label=document.createElement("span"), b=document.createElement("b")
   label.textContent=name;b.textContent=value.toLocaleString("en-IN");div.append(label,b);el("stats").append(div)
 }
 el("rows").replaceChildren()
 for(const row of rows){
   const tr=el("rows").insertRow()
   for(const key of ["day","expiry","rows","open","high","low","close","vix"])tr.insertCell().textContent=row[key]
 }
 el("identity").textContent=d.id==="sample"?"Built-in sample":"Local ID "+d.id
 for(const type of ["csv","parquet"])el(type).href="/datasets/"+d.id+"."+type
 el("use").href="/?dataset="+d.id
 el("use").hidden=false
}
async function load(id="sample"){
 const response=await fetch("/datasets")
 if(!response.ok)throw Error("Could not load datasets.")
 catalog=await response.json()
 el("catalog").replaceChildren(...catalog.map(x=>new Option(x.id==="sample"?"March sample":"Import · "+x.id.slice(0,8),x.id)))
 el("catalog").value=id
 if(!el("dhanFirst").length){
   for(const {day} of catalog[0].sessions){
     for(const field of ["dhanFirst","dhanLast"])el(field).add(new Option(day,day))
   }
   el("dhanFirst").value="2026-03-09"
   el("dhanLast").value="2026-03-11"
 }
 show()
}
el("catalog").onchange=show
el("upload").onsubmit=async e=>{
 e.preventDefault()
 const file=el("file").files[0],type=file.name.split(".").pop().toLowerCase()
 const status=el("status")
 el("run").disabled=true
 try{
   if(!["csv","parquet"].includes(type)||!file.size||file.size>2097152)throw Error("Choose a nonempty CSV or Parquet up to 2 MiB.")
   status.textContent="Validating…"
   const r=await fetch("/datasets/"+type,{method:"POST",headers:{"Content-Type":"application/octet-stream"},body:file})
   if(r.status===409)throw Error("A run is in progress. Retry after it finishes.")
   const data=await r.json()
   if(!r.ok)throw Error(data.error||"Import failed.")
   const exists=catalog.some(d=>d.id===data.id)
   await load(data.id)
   status.textContent=exists?"Already imported. Selected existing data.":"Validated and saved locally."
 }catch(err){status.textContent=err.message}
 finally{el("run").disabled=false}
}
load().catch(err=>el("status").textContent=err.message)

el("dhan").onsubmit=async e=>{
 e.preventDefault()
 const first=el("dhanFirst").value,last=el("dhanLast").value,status=el("dhanResult")
 if(first>last){status.textContent="Select a valid date range.";return}
 el("importDhan").disabled=true
 status.textContent="Rebuilding fixed strikes…"
 try{
   const r=await fetch("/dhan",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({first,last})})
   if(!r.ok)throw Error(r.status===409?"Workspace busy. Retry shortly.":"History validation failed.")
   const data=await r.json()
   await load(data.id)
   status.textContent=data.rows.toLocaleString()+" minutes validated. Dataset selected."
 }catch(error){status.textContent=error.message}
 finally{el("importDhan").disabled=false}
}

for(let year=2021;year<=2025;year++){
 for(const key of ['archiveFirst','archiveLast'])el(key).add(new Option(year,year))
}
el('archiveLast').value=2025
el('archive').onsubmit=async event=>{
 event.preventDefault()
 const opts={market:el('archiveMarket').value,seed:+el('archiveSeed').value,first:+el('archiveFirst').value,last:+el('archiveLast').value}
 const status=el('archiveStatus')
 el('archiveWalk').hidden=el('archiveReport').hidden=true
 if(opts.first>opts.last){status.textContent='Check the year range.';return}
 status.textContent='Checking existing batches and building missing expiries…'
 el('buildArchive').disabled=true
 try{
   const response=await fetch('/archive',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(opts)})
   if(!response.ok)throw Error(response.status===409?'A study is running. Retry when it finishes.':'Archive incomplete. Saved batches remain available.')
   const r=await response.json()
   status.textContent=r.market+' · '+r.minutes.toLocaleString()+' minutes · '+r.batches.length+' batches · '+r.reused+' reused · '+r.skipped.length+' irregular sessions excluded'
   el('batches').replaceChildren()
   for(const b of r.batches){
     const row=el('batches').insertRow()
     for(const x of [b.expiry,b.first,b.last,b.minutes,b.cached?'Cache':'Mock SDK'])row.insertCell().textContent=x
   }
   el('archiveReport').hidden=false
   el('archiveWalk').hidden=r.first===r.last
   el('archiveWalk').href='/walk?'+new URLSearchParams(opts)
 }catch(err){status.textContent=err.message}
 finally{el('buildArchive').disabled=false}
}
