type Rules = {
  name: string
  signal: 'range' | 'cross' | 'momentum'
  fast?: number
  slow?: number
  range?: number
}

const rules: Record<string, Rules> = {
  orb_nifty_1m: { name: 'Opening Range Breakout', signal: 'range', range: 15 },
  ema_nifty_1m: { name: 'EMA Crossover', signal: 'cross', fast: 5, slow: 15 },
  ema_cross: { name: 'EMA Crossover · Python', signal: 'cross', fast: 5, slow: 15 },
  ema_tunable: { name: 'EMA Crossover · Tunable', signal: 'cross', fast: 5, slow: 15 },
  momentum: { name: 'EMA Momentum · Example', signal: 'momentum', fast: 9, slow: 21 },
  momentum_tunable: { name: 'EMA Momentum · Tunable Example', signal: 'momentum', fast: 9, slow: 21 },
}

export function strategyName(id: string) {
  return rules[id]?.name ?? id
}

export function strategySignal(id: string, parameters: Record<string, number> = {}, side?: string) {
  const rule = rules[id]
  if (!rule) return undefined

  const fast = parameters.fast ?? rule.fast
  const slow = parameters.slow ?? rule.slow
  const range = parameters.range_minutes ?? rule.range
  if (side) {
    const isCall = ['CE', 'CALL'].includes(side.toUpperCase())
    if (!isCall && !['PE', 'PUT'].includes(side.toUpperCase())) return undefined
    const direction = isCall ? 'above' : 'below'
    if (rule.signal === 'range') {
      return `NIFTY closed ${direction} the first ${range} minutes’ ${isCall ? 'high' : 'low'}, triggering a ${isCall ? 'call' : 'put'} buy.`
    }
    if (rule.signal === 'cross') {
      return `The ${fast}-period EMA crossed ${direction} the ${slow}-period EMA on NIFTY, triggering a ${isCall ? 'call' : 'put'} buy.`
    }
    return `The strategy signaled a new ${isCall ? 'bullish' : 'bearish'} direction with the ${fast}-period EMA ${direction} the ${slow}-period EMA, triggering a ${isCall ? 'call' : 'put'} buy.`
  }
  if (rule.signal === 'range') {
    return `Buy a call when NIFTY closes above the first ${range} minutes’ high. Buy a put when it closes below their low.`
  }
  if (rule.signal === 'cross') {
    return `Buy a call when the ${fast}-period EMA crosses above the ${slow}-period EMA. Buy a put on a cross below.`
  }
  return `Signal a call or put when the strategy detects a new direction from the ${fast}- and ${slow}-period EMAs. The first direction can also trigger a trade.`
}

export const parameterHelp: Record<string, string> = {
  fast: 'The shorter moving average, measured in 1-minute bars.',
  slow: 'The longer moving average, measured in 1-minute bars.',
  range_minutes: 'Number of opening bars used to set the breakout levels.',
  rr: 'Reward multiple used to calculate the spot target. The default premium-based replay exits on option rules.',
  stop_pct: 'Distance to the spot stop as a fraction of the signal price. For example, 0.002 means 0.2%.',
}
