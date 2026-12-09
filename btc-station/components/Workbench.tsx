'use client'

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import Link from 'next/link'
import { useRouter, useSearchParams } from 'next/navigation'
import dynamic from 'next/dynamic'
import MiniChart, { type Candle, type ChartMarker, type StrategyLine } from '@/components/MiniChart'
import { loadChartCandles } from '@/lib/chart-klines'
import { getMe, logout, type AuthUser } from '@/lib/auth-client'
import { authHeaders, describeHttpError } from '@/lib/auth-headers'
import './workbench.css'

const ReactMarkdown = dynamic(() => import('react-markdown'), { ssr: false })

type AiTimeframe = '15m' | '1h' | '4h' | '1d'
const TIMEFRAMES: AiTimeframe[] = ['15m', '1h', '4h', '1d']
const INDICATOR_COLORS = ['#e88b1d', '#38bdf8', '#a78bfa', '#1db989', '#f472b6']

interface BalanceState {
  balance_micro_cny: number
  held_micro_cny: number
  available_micro_cny: number
}

interface ParsedTrade {
  id: number
  entry_time: number
  exit_time?: number
  direction: 'long' | 'short'
  entry_price: number
  exit_price: number
  pnl_abs: number
  pnl_pct: number
}

interface EquityPoint {
  time: number
  equity: number
}

interface FullBacktestResult {
  version: number
  timeframe: AiTimeframe
  params: Record<string, unknown>
  reply?: string
  savedId?: string
  savedName?: string
  metrics: Record<string, number>
  trades: ParsedTrade[]
  equityCurve: EquityPoint[]
  markers: ChartMarker[]
  strategyLines: StrategyLine[]
  xlsxToken: string | null
  initialCapital: number
}

interface ChatMessage {
  role: 'user' | 'assistant'
  content: string
  streaming?: boolean
  version?: number
  timeframe?: AiTimeframe
  summaryMetrics?: Record<string, number | null>
  chargedMicroCny?: number
  model?: string
  backtestLoading?: boolean
  backtestError?: string
}

// 客户可选的 Claude 模型；价格从 /api/ai/models 取（后端按上游价 × 汇率 × 加价实时算），这里只放名称
interface AiModel {
  id: string
  name: string
  tag: string
  desc?: string
  input_cny_per_mtok?: number
  output_cny_per_mtok?: number
  price_note?: string
}
const DEFAULT_MODEL = 'claude-sonnet-5-5'
const MODEL_STORAGE_KEY = 'ql_ai_model'
const FALLBACK_MODELS: AiModel[] = [
  { id: 'claude-opus-5-5', name: 'Claude Opus 5.5', tag: '最强' },
  { id: 'claude-sonnet-5-5', name: 'Claude Sonnet 5.5', tag: '均衡' },
  { id: 'claude-haiku-5-5', name: 'Claude Haiku 5.5', tag: '最快最省' },
]

const EXAMPLE_PROMPTS = [
  '4 小时 EMA 20/60 金叉做多，单笔风险 2%',
  '突破 55 根最高价做多、跌破做空，ATR 2 倍追踪止损',
  'RSI 低于 30 买入，高于 70 卖出，只做多',
]

function fmtCnyMicro(micro: number | null | undefined, digits = 2): string {
  if (micro == null || !Number.isFinite(micro)) return '—'
  return `¥${(micro / 1_000_000).toFixed(digits)}`
}

function fmtPct(v: number | null | undefined, dec = 2): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${v >= 0 ? '+' : ''}${v.toFixed(dec)}%`
}

function fmtDrawdown(v: number | null | undefined, dec = 2): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `-${Math.abs(v).toFixed(dec)}%`
}

function fmtPrice(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v) || v === 0) return '—'
  return `$${v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

function fmtDateTime(sec: number | undefined): string {
  if (!sec || !Number.isFinite(sec)) return '—'
  const d = new Date(sec * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

function parseToSec(v: unknown): number {
  if (v == null || v === '') return 0
  if (typeof v === 'string') {
    const ms = Date.parse(v)
    if (Number.isFinite(ms) && ms > 0) return Math.floor(ms / 1000)
    const n = Number(v)
    if (Number.isFinite(n) && n > 0) return n > 1e12 ? Math.floor(n / 1000) : Math.floor(n)
  }
  if (typeof v === 'number' && Number.isFinite(v) && v > 0) {
    return v > 1e12 ? Math.floor(v / 1000) : Math.floor(v)
  }
  return 0
}

function snapToCandle(ts: number, sortedTimes: number[]): number {
  if (!sortedTimes.length) return ts
  let lo = 0
  let hi = sortedTimes.length - 1
  let best = sortedTimes[0]
  while (lo <= hi) {
    const mid = (lo + hi) >> 1
    if (Math.abs(sortedTimes[mid] - ts) < Math.abs(best - ts)) best = sortedTimes[mid]
    if (sortedTimes[mid] < ts) lo = mid + 1
    else hi = mid - 1
  }
  return best
}

function normalizeCandles(raw: Candle[]): Candle[] {
  return raw
    .map(c => ({ ...c, time: c.time > 1e12 ? Math.floor(c.time / 1000) : c.time }))
    .sort((a, b) => a.time - b.time)
    .filter((c, i, arr) => i === 0 || c.time !== arr[i - 1].time)
}

/** 轻量矢量资金曲线（策略净值 vs 初始本金基线） */
function EquityCurveChart({ points, initialCapital }: { points: EquityPoint[]; initialCapital: number }) {
  const geom = useMemo(() => {
    const valid = points.filter(p => Number.isFinite(p.equity) && p.time > 0)
    if (valid.length < 2) return null
    // 抽样最多 360 个点保证 SVG 流畅
    const step = Math.max(1, Math.floor(valid.length / 360))
    const sampled = valid.filter((_, i) => i % step === 0 || i === valid.length - 1)
    const vals = sampled.map(p => p.equity)
    const minV = Math.min(initialCapital, ...vals)
    const maxV = Math.max(initialCapital, ...vals)
    const pad = (maxV - minV) * 0.08 || initialCapital * 0.05 || 1
    const yMin = minV - pad
    const yMax = maxV + pad
    const yRange = yMax - yMin || 1

    const W = 900
    const H = 200
    const PAD = { t: 14, r: 72, b: 24, l: 12 }
    const iw = W - PAD.l - PAD.r
    const ih = H - PAD.t - PAD.b

    const toX = (idx: number) => PAD.l + (idx / (sampled.length - 1)) * iw
    const toY = (v: number) => PAD.t + (1 - (v - yMin) / yRange) * ih

    const linePath = 'M ' + sampled.map((p, i) => `${toX(i).toFixed(1)},${toY(p.equity).toFixed(1)}`).join(' L ')
    const areaPath = `${linePath} L ${toX(sampled.length - 1).toFixed(1)},${(PAD.t + ih).toFixed(1)} L ${PAD.l},${(PAD.t + ih).toFixed(1)} Z`
    const baseY = toY(initialCapital)
    const ticks = [yMax, (yMax + yMin) / 2, yMin].map(v => ({
      v,
      y: toY(v),
      pct: initialCapital > 0 ? ((v - initialCapital) / initialCapital) * 100 : 0,
    }))
    const startDate = fmtDateTime(sampled[0].time).slice(0, 10)
    const endDate = fmtDateTime(sampled[sampled.length - 1].time).slice(0, 10)
    const endVal = sampled[sampled.length - 1].equity

    return { W, H, PAD, linePath, areaPath, baseY, ticks, startDate, endDate, endVal }
  }, [points, initialCapital])

  if (!geom) {
    return (
      <div style={{ height: 180, display: 'flex', alignItems: 'center', justifyContent: 'center', color: '#64748b', fontSize: 12 }}>
        暂无资金曲线数据
      </div>
    )
  }

  return (
    <div style={{ padding: '8px 12px 10px' }}>
      <svg viewBox={`0 0 ${geom.W} ${geom.H}`} style={{ width: '100%', height: 190, display: 'block' }}>
        <defs>
          <linearGradient id="wbEqGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#e88b1d" stopOpacity="0.22" />
            <stop offset="100%" stopColor="#e88b1d" stopOpacity="0" />
          </linearGradient>
        </defs>

        {geom.ticks.map((t, i) => (
          <g key={i}>
            <line
              x1={geom.PAD.l}
              x2={geom.W - geom.PAD.r}
              y1={t.y}
              y2={t.y}
              stroke="rgba(255,255,255,0.05)"
              strokeDasharray="3 4"
            />
            <text
              x={geom.W - geom.PAD.r + 8}
              y={t.y + 4}
              fontSize="10.5"
              fill="#64748b"
              fontFamily="var(--font-mono), monospace"
            >
              {t.pct >= 0 ? '+' : ''}{t.pct.toFixed(0)}%
            </text>
          </g>
        ))}

        {/* 初始本金基准线 */}
        <line
          x1={geom.PAD.l}
          x2={geom.W - geom.PAD.r}
          y1={geom.baseY}
          y2={geom.baseY}
          stroke="rgba(148,163,184,0.35)"
          strokeDasharray="4 4"
        />

        <path d={geom.areaPath} fill="url(#wbEqGrad)" />
        <path d={geom.linePath} fill="none" stroke="#e88b1d" strokeWidth="2" />

        <text x={geom.PAD.l} y={geom.H - 6} fontSize="10" fill="#64748b" fontFamily="var(--font-mono), monospace">
          {geom.startDate}
        </text>
        <text x={geom.W - geom.PAD.r} y={geom.H - 6} fontSize="10" fill="#64748b" textAnchor="end" fontFamily="var(--font-mono), monospace">
          {geom.endDate} · 期末 ${Math.round(geom.endVal).toLocaleString('en-US')}
        </text>
      </svg>
    </div>
  )
}

export default function Workbench() {
  const router = useRouter()
  const searchParams = useSearchParams()
  const initialStrategyId = searchParams.get('strategy')
  const loadedStrategyIdRef = useRef<string | null>(null)

  // 登录与余额
  const [authChecked, setAuthChecked] = useState(false)
  const [user, setUser] = useState<AuthUser | null>(null)
  const [balance, setBalance] = useState<BalanceState | null>(null)
  const [lastChargeMicro, setLastChargeMicro] = useState<number | null>(null)
  const [showUserMenu, setShowUserMenu] = useState(false)
  const menuRef = useRef<HTMLDivElement>(null)

  // K 线状态
  const [tf, setTf] = useState<AiTimeframe>('4h')
  const [candles, setCandles] = useState<Candle[]>([])
  const [candlesLoading, setCandlesLoading] = useState(false)
  const [candlesError, setCandlesError] = useState<string | null>(null)
  const candlesLoadGen = useRef(0)
  const candlesRef = useRef<Candle[]>([])
  candlesRef.current = candles

  // AI 对话与版本历史
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [input, setInput] = useState('')
  const [streaming, setStreaming] = useState(false)
  const [statusText, setStatusText] = useState('')
  const [chatError, setChatError] = useState('')
  const chatScrollRef = useRef<HTMLDivElement>(null)
  const abortRef = useRef<AbortController | null>(null)

  // 模型选择（记在本机，下次打开沿用）
  const [models, setModels] = useState<AiModel[]>(FALLBACK_MODELS)
  const [model, setModelState] = useState(DEFAULT_MODEL)
  const setModel = useCallback((id: string) => {
    setModelState(id)
    try { localStorage.setItem(MODEL_STORAGE_KEY, id) } catch { /* 隐私模式下不可写，忽略 */ }
  }, [])
  useEffect(() => {
    try {
      const saved = localStorage.getItem(MODEL_STORAGE_KEY)
      if (saved && FALLBACK_MODELS.some(m => m.id === saved)) setModelState(saved)
    } catch { /* 忽略 */ }
    fetch('/py-api/api/ai/models', { cache: 'no-store' })
      .then(r => (r.ok ? r.json() : null))
      .then(d => { if (d && Array.isArray(d.models) && d.models.length) setModels(d.models) })
      .catch(() => {})
  }, [])
  const modelName = useCallback(
    (id?: string) => models.find(m => m.id === id)?.name ?? FALLBACK_MODELS.find(m => m.id === id)?.name ?? '',
    [models],
  )
  const currentModel = models.find(m => m.id === model) ?? FALLBACK_MODELS[1]

  // 完整回测结果（支持多版本切换）
  const [versions, setVersions] = useState<Record<number, FullBacktestResult>>({})
  // 单独计数：回测失败的版本不会进 versions，用 versions 长度算版本号会重复
  const versionSeq = useRef(0)
  const [activeVersion, setActiveVersion] = useState<number | null>(null)
  const [testerTab, setTesterTab] = useState<'overview' | 'trades'>('overview')
  const [backtestRunning, setBacktestRunning] = useState(false)
  const [selectedTradeId, setSelectedTradeId] = useState<number | null>(null)
  const [focusTime, setFocusTime] = useState<{ time: number; seq: number } | null>(null)

  // AI 中文报告解读
  const [reportText, setReportText] = useState('')
  const [reportLoading, setReportLoading] = useState(false)
  const [reportError, setReportError] = useState('')
  const [reportChargeMicro, setReportChargeMicro] = useState<number | null>(null)

  // 保存策略弹窗状态
  const [showSaveModal, setShowSaveModal] = useState(false)
  const [saveNameInput, setSaveNameInput] = useState('')
  const [savingStrategy, setSavingStrategy] = useState(false)
  const [saveFeedback, setSaveFeedback] = useState('')
  const [saveError, setSaveError] = useState('')

  const activeResult = activeVersion != null ? versions[activeVersion] ?? null : null

  const refreshBalance = useCallback(async () => {
    try {
      const r = await fetch('/py-api/api/billing/balance', { credentials: 'same-origin', cache: 'no-store' })
      if (r.ok) {
        const d = (await r.json()) as BalanceState
        setBalance(d)
      }
    } catch { /* 静默忽略 */ }
  }, [])

  // 1. 登录态校验：未登录自动跳转 /login?next=/
  useEffect(() => {
    let alive = true
    getMe().then(u => {
      if (!alive) return
      if (!u) {
        router.replace('/login?next=/')
        return
      }
      setUser(u)
      setAuthChecked(true)
      refreshBalance()
    })
    return () => { alive = false }
  }, [router, refreshBalance])

  // 关闭头像下拉菜单
  useEffect(() => {
    const onDocClick = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setShowUserMenu(false)
    }
    document.addEventListener('mousedown', onDocClick)
    return () => document.removeEventListener('mousedown', onDocClick)
  }, [])

  // 2. 加载 BTC/USDT 永续 K 线
  const fetchCandles = useCallback(async (interval: AiTimeframe): Promise<Candle[]> => {
    const gen = ++candlesLoadGen.current
    setCandlesLoading(true)
    setCandlesError(null)
    try {
      const loaded = await loadChartCandles(interval, {
        market: 'swap',
        onProgress: partial => {
          if (gen !== candlesLoadGen.current) return
          setCandles(normalizeCandles(partial as Candle[]))
        },
      })
      const norm = normalizeCandles(loaded as Candle[])
      if (gen === candlesLoadGen.current) setCandles(norm)
      return norm
    } catch (e) {
      if (gen === candlesLoadGen.current) {
        setCandles([])
        setCandlesError(e instanceof Error ? e.message : 'K线加载失败')
      }
      return []
    } finally {
      if (gen === candlesLoadGen.current) setCandlesLoading(false)
    }
  }, [])

  useEffect(() => {
    if (!authChecked) return
    fetchCandles(tf)
  }, [authChecked, tf, fetchCandles])

  // 自动滚动对话到底部
  useEffect(() => {
    if (chatScrollRef.current) {
      chatScrollRef.current.scrollTop = chatScrollRef.current.scrollHeight
    }
  }, [messages, statusText])

  // 3. 调用 /py-api/api/ai/backtest（只传参数与周期，不传代码）获取完整资金曲线、交易明细、K线买卖点与 xlsx_token
  const runFullBacktest = useCallback(
    async (
      runTf: AiTimeframe,
      versionNum: number,
      paramsObj: Record<string, unknown>,
      replyText?: string,
      savedId?: string,
      savedName?: string,
    ) => {
      setBacktestRunning(true)
      setReportText('')
      setReportError('')
      setReportChargeMicro(null)
      setSelectedTradeId(null)
      setSaveFeedback('')
      setSaveError('')

      try {
        const res = await fetch('/py-api/api/ai/backtest', {
          method: 'POST',
          credentials: 'same-origin',
          headers: await authHeaders(),
          body: JSON.stringify({ params: paramsObj, timeframe: runTf }),
        })
        if (!res.ok) {
          const err = await res.json().catch(() => ({ detail: res.statusText }))
          throw new Error(describeHttpError(res.status, err))
        }
        const data = (await res.json()) as Record<string, unknown>

        // 若 AI 切换了周期，确保拿到对应周期的 K 线用于精确贴合买卖点
        let fullCandles = runTf === tf ? candlesRef.current : []
        if (runTf !== tf) {
          setTf(runTf)
          fullCandles = await fetchCandles(runTf)
        } else if (fullCandles.length === 0) {
          fullCandles = await fetchCandles(runTf)
        }

        const metrics = (data.metrics ?? {}) as Record<string, number>
        const initCap = Number(metrics.initial_capital) || 10000
        const rawTrades = (data.trades ?? []) as Record<string, unknown>[]
        const parsedTrades: ParsedTrade[] = rawTrades.map((t, idx) => ({
          id: idx + 1,
          entry_time: parseToSec(t['Entry Timestamp'] ?? t.open_timestamp ?? t.open_date),
          exit_time: parseToSec(t['Exit Timestamp'] ?? t.close_timestamp ?? t.close_date) || undefined,
          direction: t['Direction'] === 'Short' || t.is_short ? 'short' : 'long',
          entry_price: Number(t['Avg Entry Price'] ?? t['Entry Price'] ?? t.open_rate ?? 0),
          exit_price: Number(t['Avg Exit Price'] ?? t['Exit Price'] ?? t.close_rate ?? 0),
          pnl_pct: Number(t['Return'] ?? t.profit_ratio ?? 0) * 100,
          pnl_abs: Number(t['PnL'] ?? t.profit_abs ?? 0),
        }))

        const sortedTimes = [...fullCandles].sort((a, b) => a.time - b.time).map(c => c.time)
        const markers: ChartMarker[] = []
        parsedTrades.forEach(t => {
          const isLong = t.direction === 'long'
          if (t.entry_time) {
            markers.push({
              time: snapToCandle(t.entry_time, sortedTimes),
              position: isLong ? 'belowBar' : 'aboveBar',
              color: isLong ? '#1db989' : '#e05252',
              shape: isLong ? 'arrowUp' : 'arrowDown',
              text: '',
            })
          }
          if (t.exit_time) {
            markers.push({
              time: snapToCandle(t.exit_time, sortedTimes),
              position: isLong ? 'aboveBar' : 'belowBar',
              color: '#a855f7',
              shape: isLong ? 'arrowDown' : 'arrowUp',
              text: '',
            })
          }
        })
        markers.sort((a, b) => a.time - b.time)

        const rawIndics = (data.indicators ?? {}) as Record<string, { time: number; value: number }[]>
        const strategyLines: StrategyLine[] = Object.entries(rawIndics)
          .filter(([, pts]) => Array.isArray(pts) && pts.length > 0)
          .map(([label, pts], idx) => ({
            label,
            color: INDICATOR_COLORS[idx % INDICATOR_COLORS.length],
            points: pts,
          }))

        const balArr = Array.isArray(data.balance) && (data.balance as EquityPoint[]).length > 1
          ? (data.balance as EquityPoint[])
          : ((data.equity ?? []) as EquityPoint[])

        const fullRes: FullBacktestResult = {
          version: versionNum,
          timeframe: runTf,
          params: paramsObj,
          reply: replyText,
          savedId,
          savedName,
          metrics,
          trades: parsedTrades,
          equityCurve: balArr,
          markers,
          strategyLines,
          xlsxToken: (data.xlsx_token as string | null) ?? null,
          initialCapital: initCap,
        }

        setVersions(prev => ({ ...prev, [versionNum]: fullRes }))
        setActiveVersion(versionNum)
        setMessages(prev =>
          prev.map(m =>
            m.version === versionNum
              ? { ...m, backtestLoading: false, summaryMetrics: metrics }
              : m,
          ),
        )
      } catch (e) {
        const msg = e instanceof Error ? e.message : '完整回测执行失败'
        setMessages(prev =>
          prev.map(m =>
            m.version === versionNum
              ? { ...m, backtestLoading: false, backtestError: msg }
              : m,
          ),
        )
      } finally {
        setBacktestRunning(false)
      }
    },
    [tf, fetchCandles],
  )

  // 从 /?strategy=<id> 载入已保存的策略并自动回测一次
  useEffect(() => {
    if (!authChecked || !initialStrategyId) return
    if (loadedStrategyIdRef.current === initialStrategyId) return
    loadedStrategyIdRef.current = initialStrategyId

    let alive = true
    ;(async () => {
      try {
        const res = await fetch(`/py-api/api/ai/strategies/${encodeURIComponent(initialStrategyId)}`, {
          credentials: 'same-origin',
          cache: 'no-store',
        })
        if (!res.ok) {
          const err = await res.json().catch(() => null)
          if (alive) setChatError(describeHttpError(res.status, err))
          return
        }
        const d = (await res.json()) as {
          id: string
          name: string
          timeframe: AiTimeframe
          params: Record<string, unknown>
        }
        if (!alive) return
        const loadTf = TIMEFRAMES.includes(d.timeframe) ? d.timeframe : '4h'
        versionSeq.current = 1
        setMessages([
          {
            role: 'assistant',
            content: `已载入保存的策略「${d.name}」（周期 ${loadTf}），正在执行全历史回测。你可以在下方继续对话调整参数。`,
            version: 1,
            timeframe: loadTf,
            backtestLoading: true,
          },
        ])
        setVersions({})
        setActiveVersion(null)
        await runFullBacktest(loadTf, 1, d.params, d.name, d.id, d.name)
      } catch (e) {
        if (alive) setChatError(e instanceof Error ? e.message : '载入策略失败')
      }
    })()

    return () => { alive = false }
  }, [authChecked, initialStrategyId, runFullBacktest])

  // 4. 发送对话：POST /py-api/api/ai/strategy-chat (SSE)
  const sendMessage = useCallback(
    async (text: string) => {
      const trimmed = text.trim()
      if (!trimmed || streaming) return
      setChatError('')
      setStatusText('连接 Claude 策略引擎…')

      const history = messages
        .filter(m => m.content)
        .map(m => ({ role: m.role, content: m.content }))
      const apiMessages = [...history, { role: 'user' as const, content: trimmed }]

      setMessages(prev => [
        ...prev,
        { role: 'user', content: trimmed },
        { role: 'assistant', content: '', streaming: true },
      ])
      setInput('')
      setStreaming(true)

      let pendingBacktest: {
        timeframe: AiTimeframe
        version: number
        params: Record<string, unknown>
        reply: string
      } | null = null
      let roundCharge = 0

      const patchLast = (fn: (m: ChatMessage) => ChatMessage) =>
        setMessages(prev => {
          const next = [...prev]
          const last = next[next.length - 1]
          if (last?.role === 'assistant') next[next.length - 1] = fn(last)
          return next
        })

      try {
        abortRef.current = new AbortController()
        const reqBody: Record<string, unknown> = {
          messages: apiMessages.slice(-20),
          timeframe: tf,
          auto_backtest: false,
          model,
        }
        // 把当前查看版本的策略参数作为上下文传给 AI，确保只在上一版基础上修改提到的参数
        if (activeResult?.params) {
          reqBody.current_params = activeResult.params
          reqBody.current_timeframe = activeResult.timeframe
        }
        const res = await fetch('/py-api/api/ai/strategy-chat', {
          method: 'POST',
          credentials: 'same-origin',
          headers: await authHeaders(),
          body: JSON.stringify(reqBody),
          signal: abortRef.current.signal,
        })

        if (!res.ok || !res.body) {
          const errBody = await res.json().catch(() => null)
          throw new Error(describeHttpError(res.status, errBody))
        }

        const reader = res.body.getReader()
        const decoder = new TextDecoder()
        let buffer = ''
        let finished = false

        while (!finished) {
          const { done, value } = await reader.read()
          if (done) break
          buffer += decoder.decode(value, { stream: true })
          const lines = buffer.split('\n')
          buffer = lines.pop() ?? ''

          for (const line of lines) {
            if (!line.startsWith('data: ')) continue
            const raw = line.slice(6).trim()
            if (raw === '[DONE]') {
              finished = true
              break
            }
            let ev: Record<string, unknown>
            try {
              ev = JSON.parse(raw)
            } catch {
              continue
            }

            switch (ev.type) {
              case 'status':
                setStatusText(String(ev.text ?? ''))
                break
              case 'repair':
                setStatusText(`自动修正中（第 ${ev.attempt ?? 1} 次）：${String(ev.reason ?? '')}`)
                break
              case 'billing': {
                const charged = Number(ev.charged_micro_cny ?? 0)
                roundCharge += charged
                if (charged > 0) setLastChargeMicro(roundCharge)
                if (typeof ev.available_micro_cny === 'number') {
                  setBalance({
                    balance_micro_cny: Number(ev.balance_micro_cny ?? ev.available_micro_cny),
                    held_micro_cny: Number(ev.held_micro_cny ?? 0),
                    available_micro_cny: Number(ev.available_micro_cny),
                  })
                }
                patchLast(m => ({ ...m, chargedMicroCny: roundCharge, model: String(ev.model ?? model) }))
                break
              }
              case 'strategy': {
                const action = String(ev.action ?? '')
                const reply = String(ev.reply ?? '')
                const outTf = (ev.timeframe as AiTimeframe) || tf
                const outParams = (ev.params ?? null) as Record<string, unknown> | null

                if (action === 'fill_template' && outParams) {
                  const nextVer = ++versionSeq.current
                  pendingBacktest = { timeframe: outTf, version: nextVer, params: outParams, reply }
                  patchLast(m => ({
                    ...m,
                    content: reply,
                    version: nextVer,
                    timeframe: outTf,
                    backtestLoading: true,
                  }))
                } else {
                  // answer_only：如实展示 AI 回复，绝不编造回测结果
                  pendingBacktest = null
                  patchLast(m => ({
                    ...m,
                    content: reply,
                  }))
                }
                break
              }
              case 'backtest': {
                const metrics = (ev.metrics ?? {}) as Record<string, number | null>
                patchLast(m => ({ ...m, summaryMetrics: metrics }))
                setStatusText('正在加载完整资金曲线与交易明细…')
                break
              }
              case 'fallback':
                pendingBacktest = null
                patchLast(m => ({
                  ...m,
                  content: (m.content ? `${m.content}\n\n` : '') + String(ev.message ?? ''),
                  backtestLoading: false,
                }))
                break
              case 'error':
                pendingBacktest = null
                setChatError(String(ev.message ?? 'AI 服务出错'))
                break
              default:
                break
            }
          }
        }
      } catch (e) {
        if ((e as Error).name !== 'AbortError') {
          setChatError(e instanceof Error ? e.message : '连接失败')
        }
      } finally {
        setMessages(prev => {
          const next = [...prev]
          const last = next[next.length - 1]
          if (last?.role === 'assistant' && !last.content && !last.version) {
            return next.slice(0, -1)
          }
          if (last?.streaming) next[next.length - 1] = { ...last, streaming: false }
          return next
        })
        setStatusText('')
        setStreaming(false)
        abortRef.current = null
      }

      // 拿到策略参数后自动调用 /py-api/api/ai/backtest 获取完整明细与买卖点
      if (pendingBacktest) {
        await runFullBacktest(
          pendingBacktest.timeframe,
          pendingBacktest.version,
          pendingBacktest.params,
          pendingBacktest.reply,
        )
      }
      refreshBalance()
    },
    [messages, streaming, tf, model, activeResult, runFullBacktest, refreshBalance],
  )

  // 5. 生成 AI 中文报告解读：POST /py-api/api/ai/report
  const handleGenerateReport = useCallback(async () => {
    if (!activeResult || reportLoading) return
    setReportLoading(true)
    setReportText('')
    setReportError('')
    setReportChargeMicro(null)

    try {
      const res = await fetch('/py-api/api/ai/report', {
        method: 'POST',
        credentials: 'same-origin',
        headers: await authHeaders(),
        body: JSON.stringify({ metrics: activeResult.metrics, model }),
      })
      if (!res.ok || !res.body) {
        const err = await res.json().catch(() => null)
        throw new Error(describeHttpError(res.status, err))
      }

      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      let doneAll = false
      while (!doneAll) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const lines = buffer.split('\n')
        buffer = lines.pop() ?? ''
        for (const line of lines) {
          if (!line.startsWith('data: ')) continue
          const raw = line.slice(6).trim()
          if (raw === '[DONE]') {
            doneAll = true
            break
          }
          let ev: Record<string, unknown>
          try {
            ev = JSON.parse(raw)
          } catch {
            continue
          }
          if (typeof ev.delta === 'string') {
            setReportText(prev => prev + ev.delta)
          } else if (ev.type === 'billing') {
            const c = Number(ev.charged_micro_cny ?? 0)
            if (c > 0) {
              setReportChargeMicro(c)
              setLastChargeMicro(c)
            }
            if (typeof ev.available_micro_cny === 'number') {
              setBalance({
                balance_micro_cny: Number(ev.balance_micro_cny ?? ev.available_micro_cny),
                held_micro_cny: Number(ev.held_micro_cny ?? 0),
                available_micro_cny: Number(ev.available_micro_cny),
              })
            }
          } else if (ev.error) {
            setReportError(String(ev.error))
          }
        }
      }
    } catch (e) {
      setReportError(e instanceof Error ? e.message : 'AI 报告生成失败')
    } finally {
      setReportLoading(false)
      refreshBalance()
    }
  }, [activeResult, reportLoading, model, refreshBalance])

  // 6. 附加功能 1：下载回测 Excel 报告
  const handleDownloadXlsx = useCallback(() => {
    if (!activeResult?.xlsxToken) return
    const url = `/py-api/api/backtest/dynamic/xlsx/${encodeURIComponent(activeResult.xlsxToken)}`
    const a = document.createElement('a')
    a.href = url
    a.download = `btc-station-backtest-v${activeResult.version}-${activeResult.timeframe}.xlsx`
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
  }, [activeResult])

  // 7. 附加功能 2：将当前回测交易记录直接交给现有蒙特卡洛页面（无需手动上传 CSV）
  const handleSendToMonteCarlo = useCallback(() => {
    if (!activeResult || activeResult.trades.length === 0) return
    let runningEquity = activeResult.initialCapital || 10000
    const mcTrades = activeResult.trades.map((t, i) => {
      // 单笔收益率为 0 或缺失时，用入场价与出场价兜底计算（与 strategy/page.tsx 一致）
      let pct = Number(t.pnl_pct)
      if (!Number.isFinite(pct) || pct === 0) {
        const ep = Number(t.entry_price)
        const xp = Number(t.exit_price)
        if (ep > 0 && xp > 0) {
          const raw = t.direction === 'short' ? (ep - xp) / ep : (xp - ep) / ep
          if (Number.isFinite(raw)) pct = raw * 100
        }
      }
      const rEquity = runningEquity > 0 ? t.pnl_abs / runningEquity : 0
      runningEquity += t.pnl_abs
      return {
        id: i + 1,
        profitUSDT: t.pnl_abs,
        profitPct: pct,
        rEquity,
      }
    })
    try {
      sessionStorage.setItem('mc_trades_cache', JSON.stringify(mcTrades))
      window.open('/monte-carlo', '_blank')
    } catch {
      alert('无法写入浏览器缓存，请检查隐私模式设置')
    }
  }, [activeResult])

  // 8. 保存策略（首次 POST，同一版本再次保存 PUT 覆盖）
  const openSaveModal = useCallback(() => {
    if (!activeResult) return
    let defaultName = activeResult.savedName || ''
    if (!defaultName && activeResult.reply) {
      const firstSentence = activeResult.reply.split(/[。！？\n]/)[0]?.trim() || ''
      defaultName = firstSentence.slice(0, 40)
    }
    if (!defaultName) defaultName = `BTC ${activeResult.timeframe} 策略`
    setSaveNameInput(defaultName.slice(0, 40))
    setSaveError('')
    setShowSaveModal(true)
  }, [activeResult])

  const handleConfirmSaveStrategy = useCallback(async () => {
    if (!activeResult || savingStrategy) return
    const name = saveNameInput.trim()
    if (!name || name.length > 40) {
      setSaveError('请输入 1～40 个字的策略名称')
      return
    }
    setSavingStrategy(true)
    setSaveError('')
    try {
      const summary = {
        total_return_pct: Number.isFinite(activeResult.metrics.total_return_pct) ? activeResult.metrics.total_return_pct : null,
        max_drawdown_pct: Number.isFinite(activeResult.metrics.max_drawdown_pct) ? activeResult.metrics.max_drawdown_pct : null,
        win_rate_pct: Number.isFinite(activeResult.metrics.win_rate_pct) ? activeResult.metrics.win_rate_pct : null,
        total_trades: Number.isFinite(activeResult.metrics.total_trades)
          ? Math.round(activeResult.metrics.total_trades)
          : activeResult.trades.length,
      }
      const isUpdate = Boolean(activeResult.savedId)
      const url = isUpdate
        ? `/py-api/api/ai/strategies/${encodeURIComponent(activeResult.savedId!)}`
        : '/py-api/api/ai/strategies'
      const res = await fetch(url, {
        method: isUpdate ? 'PUT' : 'POST',
        credentials: 'same-origin',
        headers: await authHeaders(),
        body: JSON.stringify({
          name,
          timeframe: activeResult.timeframe,
          params: activeResult.params,
          summary,
        }),
      })
      if (!res.ok) {
        const err = await res.json().catch(() => null)
        throw new Error(describeHttpError(res.status, err))
      }
      const saved = (await res.json()) as { id: string; name: string }
      const ver = activeResult.version
      setVersions(prev => ({
        ...prev,
        [ver]: { ...prev[ver], savedId: saved.id, savedName: saved.name },
      }))
      setShowSaveModal(false)
      setSaveFeedback('已保存')
      setTimeout(() => setSaveFeedback(''), 3000)
    } catch (e) {
      setSaveError(e instanceof Error ? e.message : '保存失败')
    } finally {
      setSavingStrategy(false)
    }
  }, [activeResult, saveNameInput, savingStrategy])

  // 退出登录
  const handleLogout = async () => {
    try {
      await logout()
    } catch { /* 忽略 */ }
    router.replace('/login')
  }

  if (!authChecked) {
    return (
      <div className="wb-root" style={{ alignItems: 'center', justifyContent: 'center', color: '#94a3b8', fontSize: 13 }}>
        正在校验登录状态…
      </div>
    )
  }

  const avatarLetter = user?.email?.[0]?.toUpperCase() ?? 'U'
  const totalReturn = activeResult?.metrics.total_return_pct
  const maxDd = activeResult?.metrics.max_drawdown_pct
  const winRate = activeResult?.metrics.win_rate_pct
  const totalTrades = activeResult?.metrics.total_trades ?? activeResult?.trades.length

  return (
    <div className="wb-root">
      {/* 顶部极简导航栏 */}
      <header className="wb-header">
        <div className="wb-header-left">
          <Link href="/" className="wb-brand">
            <span className="wb-brand-mark">₿</span>
            <span className="wb-brand-name">BTC Station</span>
          </Link>
          <nav className="wb-nav">
            <Link href="/" className="wb-nav-link active">工作台</Link>
            <Link href="/strategies/my" className="wb-nav-link">我的策略</Link>
          </nav>
        </div>

        <div className="wb-header-right">
          {lastChargeMicro != null && lastChargeMicro > 0 && (
            <span className="wb-cost-badge wb-mono" title="最近一次 AI 调用实际扣费">
              本次 -{fmtCnyMicro(lastChargeMicro, 3)}
            </span>
          )}
          <Link href="/account/topup" className="wb-balance-pill wb-mono" title="点击前往账户充值">
            <span className="wb-balance-dot" />
            <span>余额 {balance ? fmtCnyMicro(balance.available_micro_cny, 2) : '—'}</span>
          </Link>

          <div ref={menuRef} style={{ position: 'relative' }}>
            <button className="wb-avatar-btn" onClick={() => setShowUserMenu(p => !p)} title={user?.email}>
              {avatarLetter}
            </button>
            {showUserMenu && (
              <div className="wb-avatar-menu">
                <div style={{ padding: '10px 14px', borderBottom: '1px solid #202a3a' }}>
                  <div style={{ fontSize: 12.5, fontWeight: 600, color: '#eceff4' }}>{user?.email.split('@')[0]}</div>
                  <div style={{ fontSize: 11, color: '#64748b', marginTop: 2 }}>{user?.email}</div>
                </div>
                <Link href="/account" className="wb-avatar-menu-item" onClick={() => setShowUserMenu(false)}>账户与余额</Link>
                <Link href="/strategies/my" className="wb-avatar-menu-item" onClick={() => setShowUserMenu(false)}>我的策略</Link>
                <div style={{ height: 1, background: '#202a3a' }} />
                <button className="wb-avatar-menu-item" style={{ color: '#e05252' }} onClick={handleLogout}>
                  退出登录
                </button>
              </div>
            )}
          </div>
        </div>
      </header>

      {/* 主体两栏工作台（对标 TradingView：左侧主区 K 线 + 底部策略测试器，右侧 AI 对话栏） */}
      <div className="wb-body">
        {/* 主区：K 线图 + 底部策略测试器（概览 / 交易明细） */}
        <main className="wb-main-pane">
          {/* K 线工具栏 */}
          <div className="wb-chart-toolbar">
            <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
              <span className="wb-mono" style={{ fontSize: 13, fontWeight: 700, color: '#eceff4' }}>
                BTC/USDT 永续
              </span>
              <div className="wb-tf-group">
                {TIMEFRAMES.map(t => (
                  <button
                    key={t}
                    type="button"
                    className={`wb-tf-btn wb-mono ${tf === t ? 'active' : ''}`}
                    onClick={() => setTf(t)}
                  >
                    {t}
                  </button>
                ))}
              </div>
              <span className="wb-mono" style={{ fontSize: 11, color: '#64748b' }}>
                {candlesLoading ? '加载 K 线…' : candles.length > 0 ? `${candles.length.toLocaleString('en-US')} 根` : ''}
              </span>
            </div>

            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              {activeResult && (
                <>
                  <button
                    type="button"
                    className="wb-btn-primary"
                    style={{ height: 28, padding: '0 11px', fontSize: 12 }}
                    onClick={openSaveModal}
                  >
                    {activeResult.savedId ? '更新保存' : '保存策略'}
                  </button>
                  {saveFeedback && (
                    <span className="wb-up" style={{ fontSize: 12, fontWeight: 600 }}>
                      {saveFeedback}
                    </span>
                  )}
                  <button
                    type="button"
                    className="wb-btn-ghost"
                    onClick={() => {
                      setTesterTab('overview')
                      handleGenerateReport()
                    }}
                    disabled={reportLoading}
                  >
                    {reportLoading ? 'AI 解读中…' : 'AI 中文解读'}
                  </button>
                  <button
                    type="button"
                    className="wb-btn-ghost"
                    onClick={handleDownloadXlsx}
                    disabled={!activeResult.xlsxToken}
                    title={activeResult.xlsxToken ? '下载完整回测 Excel 报告' : '本次回测未生成下载令牌'}
                  >
                    下载报告
                  </button>
                  <button
                    type="button"
                    className="wb-btn-ghost"
                    onClick={handleSendToMonteCarlo}
                    disabled={activeResult.trades.length === 0}
                    title="将本次回测交易直接送入蒙特卡洛压力测试"
                  >
                    蒙特卡洛
                  </button>
                </>
              )}
            </div>
          </div>

          {/* K 线主图（叠加开仓/平仓点与策略指标线，按许可证保留 Lightweight Charts 署名） */}
          <div className="wb-chart-wrap">
            <MiniChart
              candles={candles}
              markers={activeResult?.markers}
              strategyLines={activeResult?.strategyLines}
              height={360}
              focusTime={focusTime}
              showAttribution
              backgroundColor="#0d1118"
            />
            {candlesError && (
              <div className="wb-chart-overlay">
                K 线加载失败：{candlesError}
              </div>
            )}
          </div>

          {/* 底部策略测试器标签栏：概览 / 交易明细 */}
          <div className="wb-tester-bar">
            <div className="wb-tester-tabs">
              <button
                type="button"
                className={`wb-tester-tab ${testerTab === 'overview' ? 'active' : ''}`}
                onClick={() => setTesterTab('overview')}
              >
                概览
              </button>
              <button
                type="button"
                className={`wb-tester-tab ${testerTab === 'trades' ? 'active' : ''}`}
                onClick={() => setTesterTab('trades')}
              >
                <span>交易明细</span>
                {activeResult && (
                  <span className="wb-mono" style={{ fontSize: 11, opacity: 0.75 }}>
                    ({activeResult.trades.length})
                  </span>
                )}
              </button>
            </div>
            <span className="wb-mono" style={{ fontSize: 11, color: '#64748b' }}>
              {activeResult ? `v${activeResult.version} · ${activeResult.timeframe} · 2019-12-16 至今` : '策略测试器'}
            </span>
          </div>

          {/* 底部测试器内容区 */}
          <div className="wb-results">
            {backtestRunning && !activeResult && (
              <div className="wb-empty-result">
                正在 2019-12-16 至今全量历史 K 线上运行完整回测…
              </div>
            )}

            {!backtestRunning && !activeResult && (
              <div className="wb-empty-result">
                在右侧与 Claude 对话描述你的策略想法，回测完成后将在此展示：<br />
                <strong style={{ color: '#eceff4' }}>概览（4 个核心指标 · 资金曲线 · AI 中文解读）与交易明细（点击定位 K 线买卖点）</strong>
              </div>
            )}

            {activeResult && testerTab === 'overview' && (
              <>
                {/* 4 个核心数字 */}
                <section className="wb-kpi-grid">
                  <div className="wb-kpi-cell">
                    <div className="wb-kpi-label">总收益</div>
                    <div className={`wb-kpi-val wb-mono ${(totalReturn ?? 0) >= 0 ? 'wb-up' : 'wb-dn'}`}>
                      {fmtPct(totalReturn)}
                    </div>
                    <div className="wb-kpi-sub wb-mono">2019-12-16 至今</div>
                  </div>
                  <div className="wb-kpi-cell">
                    <div className="wb-kpi-label">最大回撤</div>
                    <div className="wb-kpi-val wb-mono wb-dn">
                      {fmtDrawdown(maxDd)}
                    </div>
                    <div className="wb-kpi-sub wb-mono">
                      初始本金 ${activeResult.initialCapital.toLocaleString('en-US')}
                    </div>
                  </div>
                  <div className="wb-kpi-cell">
                    <div className="wb-kpi-label">胜率</div>
                    <div className="wb-kpi-val wb-mono" style={{ color: '#eceff4' }}>
                      {winRate != null ? `${winRate.toFixed(1)}%` : '—'}
                    </div>
                    <div className="wb-kpi-sub wb-mono">
                      盈亏比 {activeResult.metrics.profit_factor != null ? activeResult.metrics.profit_factor.toFixed(2) : '—'}
                    </div>
                  </div>
                  <div className="wb-kpi-cell">
                    <div className="wb-kpi-label">交易笔数</div>
                    <div className="wb-kpi-val wb-mono" style={{ color: '#eceff4' }}>
                      {totalTrades ?? '—'}
                    </div>
                    <div className="wb-kpi-sub wb-mono">
                      周期 {activeResult.timeframe} · v{activeResult.version}
                    </div>
                  </div>
                </section>

                {/* 资金曲线 */}
                <section className="wb-panel">
                  <div className="wb-panel-head">
                    <span>资金曲线 · 2019-12-16 至今</span>
                    <span className="wb-mono" style={{ fontSize: 11, color: '#94a3b8', fontWeight: 400 }}>
                      策略净值（橙线） vs 初始本金（虚线）
                    </span>
                  </div>
                  <EquityCurveChart
                    points={activeResult.equityCurve}
                    initialCapital={activeResult.initialCapital}
                  />
                </section>

                {/* AI 中文解读（点击按钮流式展开） */}
                {(reportLoading || reportText || reportError) && (
                  <section className="wb-panel">
                    <div className="wb-panel-head">
                      <span>AI 中文策略解读</span>
                      {reportChargeMicro != null && reportChargeMicro > 0 && (
                        <span className="wb-mono" style={{ fontSize: 11, color: '#94a3b8', fontWeight: 400 }}>
                          {currentModel.name} · 本次 {fmtCnyMicro(reportChargeMicro, 3)}
                        </span>
                      )}
                    </div>
                    {reportError ? (
                      <div style={{ padding: 14, color: '#f87171', fontSize: 12.5 }}>
                        <span>{reportError}</span>
                        {reportError.includes('余额不足') && (
                          <Link
                            href="/account/topup"
                            style={{ marginLeft: 10, color: '#e88b1d', fontWeight: 700, textDecoration: 'underline' }}
                          >
                            去充值 →
                          </Link>
                        )}
                      </div>
                    ) : (
                      <div className="wb-report-body">
                        <ReactMarkdown>{reportText + (reportLoading ? '▌' : '')}</ReactMarkdown>
                      </div>
                    )}
                  </section>
                )}
              </>
            )}

            {activeResult && testerTab === 'trades' && (
              <section className="wb-panel">
                <div className="wb-panel-head">
                  <span>交易明细（{activeResult.trades.length} 笔）</span>
                  <span style={{ fontSize: 11, color: '#94a3b8', fontWeight: 400 }}>
                    点击任意行，上方 K 线自动跳转到对应位置
                  </span>
                </div>
                <div className="wb-table-wrap">
                  <table className="wb-table wb-mono">
                    <thead>
                      <tr>
                        <th>#</th>
                        <th>方向</th>
                        <th>入场时间</th>
                        <th>出场时间</th>
                        <th>入场价</th>
                        <th>出场价</th>
                        <th>盈亏 (USDT)</th>
                        <th>收益率</th>
                      </tr>
                    </thead>
                    <tbody>
                      {activeResult.trades.map(t => (
                        <tr
                          key={t.id}
                          className={selectedTradeId === t.id ? 'selected' : ''}
                          onClick={() => {
                            setSelectedTradeId(t.id)
                            if (t.entry_time) {
                              setFocusTime({ time: t.entry_time, seq: Date.now() })
                            }
                          }}
                        >
                          <td style={{ color: '#64748b' }}>#{t.id}</td>
                          <td>
                            <span className={`wb-dir-badge ${t.direction}`}>
                              {t.direction === 'long' ? '做多' : '做空'}
                            </span>
                          </td>
                          <td>{fmtDateTime(t.entry_time)}</td>
                          <td>{fmtDateTime(t.exit_time)}</td>
                          <td>{fmtPrice(t.entry_price)}</td>
                          <td>{fmtPrice(t.exit_price)}</td>
                          <td className={t.pnl_abs >= 0 ? 'wb-up' : 'wb-dn'}>
                            {t.pnl_abs >= 0 ? '+' : ''}{t.pnl_abs.toFixed(2)}
                          </td>
                          <td className={t.pnl_pct >= 0 ? 'wb-up' : 'wb-dn'}>
                            {fmtPct(t.pnl_pct)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            )}
          </div>

          <footer className="wb-disclaimer">
            <span>回测结果不代表未来收益，本平台仅为量化研究工具，不构成投资建议。</span>
            <span>
              图表引擎：
              <a
                href="https://www.tradingview.com/"
                target="_blank"
                rel="noopener noreferrer"
                style={{ color: '#94a3b8', textDecoration: 'underline' }}
              >
                TradingView Lightweight Charts™
              </a>
            </span>
          </footer>
        </main>

        {/* 右侧栏：AI 对话区（位置相当于 TradingView 自选列表） */}
        <aside className="wb-chat-pane">
          <div className="wb-pane-head">
            <div className="wb-pane-title">
              <span style={{ width: 7, height: 7, borderRadius: '50%', background: '#e88b1d' }} />
              <span>Claude 策略助手</span>
              <span className="wb-tag wb-mono">2019-12-16 至今</span>
            </div>
            {messages.length > 0 && !streaming && (
              <button
                className="wb-btn-ghost"
                onClick={() => {
                  setMessages([])
                  setVersions({})
                  versionSeq.current = 0
                  setActiveVersion(null)
                  setReportText('')
                  setReportError('')
                  setChatError('')
                }}
              >
                新建对话
              </button>
            )}
          </div>

          <div ref={chatScrollRef} className="wb-chat-scroll">
            {messages.length === 0 && (
              <>
                <div className="wb-welcome-card">
                  <div>
                    用中文描述你的比特币策略调整想法，Claude 会自动生成参数并在 2019-12-16 至今的真实历史 K 线上完成回测。
                  </div>
                  <div className="wb-welcome-sub">
                    支持均线交叉、通道突破、RSI 超买超卖、布林带四种通用入场方式，配趋势过滤与 ATR 止损止盈；超出范围的需求会如实说明，不编造回测结果。
                  </div>
                </div>

                <div style={{ fontSize: 11.5, color: '#64748b', marginTop: 4 }}>示例指令</div>
                <div className="wb-example-list">
                  {EXAMPLE_PROMPTS.map(p => (
                    <button key={p} className="wb-example-btn" onClick={() => sendMessage(p)}>
                      <span>{p}</span>
                      <span style={{ color: '#64748b' }}>→</span>
                    </button>
                  ))}
                </div>
              </>
            )}

            {messages.map((msg, idx) =>
              msg.role === 'user' ? (
                <div key={idx} className="wb-msg-user">{msg.content}</div>
              ) : (
                <div key={idx} className="wb-msg-ai">
                  {msg.content && (
                    <div className="wb-msg-ai-text">
                      <ReactMarkdown>{msg.content + (msg.streaming ? '▌' : '')}</ReactMarkdown>
                    </div>
                  )}

                  {msg.version == null && !msg.streaming && msg.chargedMicroCny != null && msg.chargedMicroCny > 0 && (
                    <div className="wb-msg-meta wb-mono">
                      {modelName(msg.model)}{msg.model ? ' · ' : ''}本次 {fmtCnyMicro(msg.chargedMicroCny, 3)}
                    </div>
                  )}

                  {msg.version != null && (
                    <button
                      type="button"
                      className={`wb-version-card ${activeVersion === msg.version ? 'active' : ''}`}
                      onClick={() => {
                        const target = versions[msg.version!]
                        if (target) {
                          setActiveVersion(msg.version!)
                          if (target.timeframe !== tf) setTf(target.timeframe)
                        }
                      }}
                    >
                      <div className="wb-version-head">
                        <span className="wb-mono" style={{ fontWeight: 700, color: activeVersion === msg.version ? '#e88b1d' : '#eceff4' }}>
                          v{msg.version} · {msg.timeframe ?? tf} {activeVersion === msg.version ? '· 当前查看' : ''}
                        </span>
                        {msg.chargedMicroCny != null && msg.chargedMicroCny > 0 && (
                          <span className="wb-mono" style={{ color: '#64748b', fontSize: 11 }}>
                            {modelName(msg.model)}{msg.model ? ' · ' : ''}本次 {fmtCnyMicro(msg.chargedMicroCny, 3)}
                          </span>
                        )}
                      </div>

                      {msg.backtestLoading ? (
                        <div style={{ fontSize: 12, color: '#94a3b8' }}>正在加载完整资金曲线与交易明细…</div>
                      ) : msg.backtestError ? (
                        <div style={{ fontSize: 12, color: '#f87171' }}>完整回测失败：{msg.backtestError}</div>
                      ) : msg.summaryMetrics ? (
                        <div className="wb-version-metrics wb-mono">
                          <span>
                            总收益{' '}
                            <strong className={(msg.summaryMetrics.total_return_pct ?? 0) >= 0 ? 'wb-up' : 'wb-dn'}>
                              {fmtPct(msg.summaryMetrics.total_return_pct)}
                            </strong>
                          </span>
                          <span>
                            回撤{' '}
                            <strong className="wb-dn">
                              {fmtDrawdown(msg.summaryMetrics.max_drawdown_pct)}
                            </strong>
                          </span>
                          <span>
                            胜率 <strong>{fmtPct(msg.summaryMetrics.win_rate_pct, 1).replace(/^\+/, '')}</strong>
                          </span>
                        </div>
                      ) : null}
                    </button>
                  )}
                </div>
              ),
            )}

            {statusText && (
              <div className="wb-status-bar">
                <span className="wb-mono">●</span>
                <span>{statusText}</span>
              </div>
            )}
          </div>

          {chatError && (
            <div className="wb-error-bar">
              <span>{chatError}</span>
              {chatError.includes('余额不足') && (
                <Link
                  href="/account/topup"
                  style={{ marginLeft: 10, color: '#e88b1d', fontWeight: 700, textDecoration: 'underline' }}
                >
                  去充值 →
                </Link>
              )}
            </div>
          )}

          <div className="wb-composer">
            <div className="wb-model-row" role="radiogroup" aria-label="选择 Claude 模型">
              {models.map(m => (
                <button
                  key={m.id}
                  type="button"
                  role="radio"
                  aria-checked={model === m.id}
                  className={`wb-model-btn ${model === m.id ? 'active' : ''}`}
                  onClick={() => setModel(m.id)}
                  disabled={streaming}
                  title={m.desc ?? ''}
                >
                  <span className="wb-model-name">{m.name.replace('Claude ', '')}</span>
                  <span className="wb-model-tag">{m.tag}</span>
                </button>
              ))}
            </div>
            <div className="wb-input-wrap">
              <textarea
                className="wb-textarea"
                rows={3}
                value={input}
                onChange={e => setInput(e.target.value)}
                onKeyDown={e => {
                  if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault()
                    sendMessage(input)
                  }
                }}
                placeholder="描述你的策略想法，例如：4 小时周期，只做多，单笔风险 2%"
                maxLength={4000}
                disabled={streaming}
              />
              <div className="wb-composer-foot">
                <div className="wb-tf-group">
                  {TIMEFRAMES.map(t => (
                    <button
                      key={t}
                      type="button"
                      className={`wb-tf-btn wb-mono ${tf === t ? 'active' : ''}`}
                      onClick={() => setTf(t)}
                      disabled={streaming}
                    >
                      {t}
                    </button>
                  ))}
                </div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                  {streaming ? (
                    <>
                      {/* 停止只是不再显示：后端仍会跑完这次调用并按整次真实用量扣费 */}
                      <span style={{ fontSize: 11, color: '#64748b' }}>停止后这次仍会计费</span>
                      <button
                        type="button"
                        className="wb-btn-ghost"
                        onClick={() => abortRef.current?.abort()}
                      >
                        停止
                      </button>
                    </>
                  ) : (
                    <button
                      type="button"
                      className="wb-btn-primary"
                      disabled={!input.trim()}
                      onClick={() => sendMessage(input)}
                    >
                      发送
                    </button>
                  )}
                </div>
              </div>
            </div>
            <div className="wb-model-hint">
              由 Anthropic Claude 驱动 · {currentModel.name}
              {currentModel.input_cny_per_mtok != null && currentModel.output_cny_per_mtok != null && (
                <> · 每百万 token 输入 ¥{currentModel.input_cny_per_mtok} / 输出 ¥{currentModel.output_cny_per_mtok}</>
              )}
              {' '}· 按实际用量扣费
              {currentModel.price_note && <> · {currentModel.price_note}</>}
            </div>
          </div>
        </aside>
      </div>
      {/* 保存策略弹窗 */}
      {showSaveModal && (
        <div
          style={{
            position: 'fixed',
            inset: 0,
            background: 'rgba(0,0,0,0.65)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            zIndex: 100,
          }}
          onClick={() => !savingStrategy && setShowSaveModal(false)}
        >
          <div
            style={{
              width: '100%',
              maxWidth: 420,
              background: '#10151e',
              border: '1px solid #202a3a',
              borderRadius: 10,
              padding: 20,
              display: 'flex',
              flexDirection: 'column',
              gap: 12,
            }}
            onClick={e => e.stopPropagation()}
          >
            <div style={{ fontSize: 14, fontWeight: 700, color: '#eceff4' }}>
              {activeResult?.savedId ? '更新已保存的策略' : '保存策略到「我的策略」'}
            </div>
            <div>
              <label style={{ display: 'block', fontSize: 12, color: '#94a3b8', marginBottom: 6 }}>
                策略名称（1～40 字）
              </label>
              <input
                type="text"
                maxLength={40}
                value={saveNameInput}
                onChange={e => setSaveNameInput(e.target.value)}
                onKeyDown={e => {
                  if (e.key === 'Enter') handleConfirmSaveStrategy()
                }}
                autoFocus
                style={{
                  width: '100%',
                  height: 36,
                  padding: '0 12px',
                  borderRadius: 7,
                  background: '#090c11',
                  border: '1px solid #202a3a',
                  color: '#eceff4',
                  fontSize: 13,
                  outline: 'none',
                }}
              />
            </div>
            {saveError && <div style={{ fontSize: 12, color: '#f87171' }}>{saveError}</div>}
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 4 }}>
              <button
                type="button"
                className="wb-btn-ghost"
                disabled={savingStrategy}
                onClick={() => setShowSaveModal(false)}
              >
                取消
              </button>
              <button
                type="button"
                className="wb-btn-primary"
                disabled={savingStrategy || !saveNameInput.trim()}
                onClick={handleConfirmSaveStrategy}
              >
                {savingStrategy ? '保存中…' : '确认保存'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
