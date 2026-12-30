import { useEffect, useRef, useState } from 'react'
import type { EChartsOption, EChartsType } from 'echarts'

async function loadEngine() {
  const [core, charts, components, renderers] = await Promise.all([
    import('echarts/core'), import('echarts/charts'),
    import('echarts/components'), import('echarts/renderers'),
  ])
  core.use([
    charts.LineChart, charts.BarChart, charts.CandlestickChart,
    charts.HeatmapChart, charts.ScatterChart,
    components.GridComponent, components.TooltipComponent, components.LegendComponent,
    components.DataZoomComponent, components.MarkLineComponent, components.VisualMapComponent,
    components.AriaComponent, components.AxisPointerComponent, renderers.CanvasRenderer,
  ])
  return core
}

let engine: ReturnType<typeof loadEngine> | undefined

export function Chart({ title, option, height = 260, group, onSelect, showReset = true }: {
  title: string, option: EChartsOption, height?: number, group?: string,
  onSelect?: (index: number) => void, showReset?: boolean,
}) {
  const host = useRef<HTMLDivElement>(null)
  const chart = useRef<EChartsType | null>(null)
  const latest = useRef(option)
  const select = useRef(onSelect)
  const [error, setError] = useState(false)
  latest.current = { ...option, aria: { enabled: true, label: { description: title } } }
  const signature = JSON.stringify(option, (_, value) => typeof value === 'function' ? String(value) : value)
  select.current = onSelect

  useEffect(() => {
    const element = host.current
    if (!element) return
    let stopped = false
    let observer: ResizeObserver | undefined
    const pending = (engine ??= loadEngine())
    void pending.then(core => {
      if (stopped) return
      setError(false)
      const instance = core.init(element, undefined, { renderer: 'canvas' })
      chart.current = instance
      if (group) {
        instance.group = group
        core.connect(group)
      }
      instance.setOption(latest.current)
      instance.on('click', event => {
        if (typeof event.dataIndex === 'number') select.current?.(event.dataIndex)
      })
      observer = new ResizeObserver(() => {
        if (element.clientWidth > 0) instance.resize()
      })
      observer.observe(element)
    }).catch(() => {
      if (engine === pending) engine = undefined
      if (!stopped) setError(true)
    })
    return () => {
      stopped = true
      observer?.disconnect()
      chart.current?.dispose()
      chart.current = null
    }
  }, [group])

  useEffect(() => { chart.current?.setOption(latest.current, { notMerge: true }) }, [signature, title])

  return <>
    <div ref={host} className="chart-surface" style={{ height }} role="img" aria-label={title} hidden={error} />
    {!error && showReset && option.dataZoom && <div className="chart-footer-actions"><button className="table-sort" type="button"
      onClick={() => chart.current?.dispatchAction({ type: 'dataZoom', start: 0, end: 100 })}>Reset chart zoom</button></div>}
    {error && <p role="status" className="muted">The chart could not load. Use the values table below.</p>}
  </>
}

export function Sparkline({ values, positive = true, height = 34 }: { values: number[], positive?: boolean, height?: number }) {
  if (values.length < 2) return null
  const stroke = positive ? '#10B981' : '#EF4444'
  const fill = positive ? 'rgba(16, 185, 129, 0.14)' : 'rgba(239, 68, 68, 0.14)'
  return <Chart title="Closed-trade equity trend" height={height} option={{
    backgroundColor: 'transparent',
    animation: false,
    grid: { left: 2, right: 2, top: 4, bottom: 4 },
    xAxis: { type: 'category', show: false, boundaryGap: false, data: values.map((_, i) => String(i)) },
    yAxis: { type: 'value', show: false, scale: true },
    tooltip: { show: false },
    series: [{
      type: 'line',
      showSymbol: false,
      smooth: 0.2,
      lineStyle: { color: stroke, width: 1.75 },
      areaStyle: { color: fill },
      data: values,
    }],
  }} />
}

export const chartPalette = {
  accent: '#58BFA3',
  accentMuted: 'rgba(88, 191, 163, 0.16)',
  positive: '#10B981',
  negative: '#EF4444',
  negativeText: '#F87171',
  negativeArea: 'rgba(239, 68, 68, 0.18)',
  border: '#2E323A',
  surface: '#1B1D21',
  hover: '#25282E',
  text: '#E6E8EC',
  muted: '#9BA1AE',
  series: ['#58BFA3', '#7BA7D9', '#B6A2E3', '#E2A856', '#9BA1AE'],
}

export const chartText = { color: chartPalette.muted, fontFamily: 'IBM Plex Mono, Cascadia Mono, ui-monospace, monospace', fontSize: 11 }
export const chartSplitLine = { lineStyle: { color: '#242830', type: 'dashed' as const } }
export const chartAxisLine = { lineStyle: { color: chartPalette.border } }
export const chartGrid = { left: 76, right: 20, top: 34, bottom: 56 }
export const chartTooltip = {
  confine: true,
  backgroundColor: chartPalette.surface,
  borderColor: chartPalette.border,
  borderWidth: 1,
  textStyle: { color: chartPalette.text, fontFamily: 'IBM Plex Mono, Cascadia Mono, ui-monospace, monospace', fontSize: 12 },
  extraCssText: 'box-shadow: none; border-radius: 6px;',
}
export const chartBase: EChartsOption = {
  backgroundColor: 'transparent',
  textStyle: chartText,
  animation: false,
  tooltip: { ...chartTooltip, trigger: 'axis', axisPointer: { lineStyle: { color: '#58BFA366', type: 'dashed' } } },
  aria: { enabled: true },
  grid: chartGrid,
}
