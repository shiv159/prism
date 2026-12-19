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
