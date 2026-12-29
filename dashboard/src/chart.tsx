import {useEffect, useRef, useState} from 'react'
import type {EChartsOption, EChartsType} from 'echarts'

async function loadEngine() {
  const [core, charts, components, renderers] = await Promise.all([
    import('echarts/core'), import('echarts/charts'),
    import('echarts/components'), import('echarts/renderers'),
  ])
  core.use([charts.LineChart, charts.BarChart, charts.CandlestickChart, charts.HeatmapChart,
    components.GridComponent, components.TooltipComponent, components.LegendComponent,
    components.DataZoomComponent, components.MarkLineComponent, components.VisualMapComponent,
    components.AriaComponent, renderers.CanvasRenderer])
  return core
}

let engine: ReturnType<typeof loadEngine> | undefined

export function Chart({title, option, height=260, group, onSelect}: {
  title:string, option:EChartsOption, height?:number, group?:string,
  onSelect?:(index:number)=>void,
}) {
  const host=useRef<HTMLDivElement>(null)
  const chart=useRef<EChartsType|null>(null)
  const latest=useRef(option)
  const select=useRef(onSelect)
  const [error,setError]=useState(false)
  latest.current={...option,aria:{enabled:true,label:{description:title}}}
  const signature=JSON.stringify(option,(_,value)=>typeof value==='function'?String(value):value)
  select.current=onSelect

  useEffect(()=>{
    const element=host.current
    if (!element) return
    let stopped=false
    let observer:ResizeObserver|undefined
    engine ??= loadEngine()
    void engine.then(core=>{
      if (stopped) return
      const instance=core.init(element,undefined,{renderer:'canvas'})
      chart.current=instance
      if (group) {
        instance.group=group
        core.connect(group)
      }
      instance.setOption(latest.current)
      instance.on('click',event=>{
        if (typeof event.dataIndex==='number') select.current?.(event.dataIndex)
      })
      observer=new ResizeObserver(()=>{
        if (element.clientWidth>0) instance.resize()
      })
      observer.observe(element)
    }).catch(()=>{if (!stopped) setError(true)})
    return ()=>{
      stopped=true
      observer?.disconnect()
      chart.current?.dispose()
      chart.current=null
    }
  },[group])
  useEffect(()=>{chart.current?.setOption(latest.current,{notMerge:true})},[signature,title])

  return <>
    <div ref={host} className="chart-surface" style={{height}} role="img" aria-label={title} hidden={error}/>
    {!error&&option.dataZoom&&<button className="table-sort" type="button"
      onClick={()=>chart.current?.dispatchAction({type:'dataZoom',start:0,end:100})}>Reset chart zoom</button>}
    {error && <p role="status">The chart could not load. Use the values table below.</p>}
  </>
}

export const chartText = {color:'#b8c5d2',fontFamily:'IBM Plex Mono, Cascadia Mono, monospace'}
export const chartGrid = {left:78,right:24,top:40,bottom:62}
export const chartBase:EChartsOption = {
  backgroundColor:'transparent', textStyle:chartText, animation:false,
  tooltip:{trigger:'axis',confine:true}, aria:{enabled:true},
  grid:chartGrid,
}
