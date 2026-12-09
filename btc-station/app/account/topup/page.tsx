'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import Link from 'next/link'
import { useRouter } from 'next/navigation'
import { getMe, logout, type AuthUser } from '@/lib/auth-client'
import { authHeaders, describeHttpError } from '@/lib/auth-headers'
import '@/components/workbench.css'

interface PayMethod {
  id: string
  label: string
  currency: string
  kind: 'crypto' | 'qr'
}

interface TopupOrder {
  order_id: string
  method: string
  method_label: string
  amount_cny: number
  pay_amount: string
  pay_currency: string
  pay_address: string
  qr_url: string
  status: string
  status_label: string
  txid: string
  payer_note: string
  reject_reason: string
  created_at: string
  expires_at: string
  expires_ts: number
  paid_at: string
  confirmed_at: string
}

interface BalanceState {
  balance_micro_cny: number
  held_micro_cny: number
  available_micro_cny: number
}

const PRESET_AMOUNTS = [70, 200, 700]

function fmtCnyMicro(micro: number | null | undefined): string {
  if (micro == null || !Number.isFinite(micro)) return '—'
  return `¥${(micro / 1_000_000).toFixed(2)}`
}

function fmtTime(iso?: string): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

function fmtCountdown(expiresTs: number, nowSec: number): string {
  const left = Math.max(0, Math.floor(expiresTs - nowSec))
  const m = Math.floor(left / 60)
  const s = left % 60
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
}

function statusColor(status: string): string {
  if (status === 'confirmed') return '#1db989'
  if (status === 'pending_confirm') return '#e88b1d'
  if (status === 'pending_payment') return '#38bdf8'
  if (status === 'rejected') return '#e05252'
  if (status === 'cancelled') return '#64748b'
  return '#64748b'
}

const TXID_HEX_RE = /^[0-9a-fA-F]{64}$/

export default function TopupPage() {
  const router = useRouter()
  const [authChecked, setAuthChecked] = useState(false)
  const [user, setUser] = useState<AuthUser | null>(null)
  const [balance, setBalance] = useState<BalanceState | null>(null)
  const [showUserMenu, setShowUserMenu] = useState(false)
  const menuRef = useRef<HTMLDivElement>(null)

  // 付款方式与下单表单
  const [minTopupCny, setMinTopupCny] = useState(70)
  const [maxTopupCny, setMaxTopupCny] = useState(50000)
  const [fxRate, setFxRate] = useState<{ rate: number; auto: boolean } | null>(null)
  const [methods, setMethods] = useState<PayMethod[]>([])
  const [selectedMethod, setSelectedMethod] = useState('')
  const [amountInput, setAmountInput] = useState('70')
  const [creating, setCreating] = useState(false)
  const [formError, setFormError] = useState('')

  // 当前正在付款的订单 + 历史订单
  const [orders, setOrders] = useState<TopupOrder[]>([])
  const [activeOrder, setActiveOrder] = useState<TopupOrder | null>(null)
  const [txidInput, setTxidInput] = useState('')
  const [noteInput, setNoteInput] = useState('')
  const [submittingPaid, setSubmittingPaid] = useState(false)
  const [cancelling, setCancelling] = useState(false)
  const [paidError, setPaidError] = useState('')
  const [paidSuccess, setPaidSuccess] = useState('')
  const [copiedKey, setCopiedKey] = useState('')
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000)

  const refreshBalance = useCallback(async () => {
    try {
      const r = await fetch('/py-api/api/billing/balance', { credentials: 'same-origin', cache: 'no-store' })
      if (r.ok) setBalance((await r.json()) as BalanceState)
    } catch { /* 静默 */ }
  }, [])

  const loadOrders = useCallback(async () => {
    try {
      const r = await fetch('/py-api/api/billing/orders', { credentials: 'same-origin', cache: 'no-store' })
      if (r.ok) {
        const d = (await r.json()) as { items?: TopupOrder[] }
        const list = Array.isArray(d.items) ? d.items : []
        setOrders(list)
        setActiveOrder(prev => {
          if (!prev) return null
          return list.find(x => x.order_id === prev.order_id) ?? prev
        })
      }
    } catch { /* 静默 */ }
  }, [])

  useEffect(() => {
    let alive = true
    getMe().then(async u => {
      if (!alive) return
      if (!u) {
        router.replace('/login?next=/account/topup')
        return
      }
      setUser(u)
      setAuthChecked(true)
      refreshBalance()
      loadOrders()
      try {
        const r = await fetch('/py-api/api/billing/methods', { credentials: 'same-origin', cache: 'no-store' })
        if (r.ok && alive) {
          const d = (await r.json()) as { min_topup_cny?: number; max_topup_cny?: number; methods?: PayMethod[]; cny_per_usd?: number; auto?: boolean }
          if (d.min_topup_cny) {
            setMinTopupCny(d.min_topup_cny)
            setAmountInput(String(d.min_topup_cny))
          }
          if (d.cny_per_usd) setFxRate({ rate: d.cny_per_usd, auto: !!d.auto })
          if (d.max_topup_cny) {
            setMaxTopupCny(d.max_topup_cny)
          }
          const ms = Array.isArray(d.methods) ? d.methods : []
          setMethods(ms)
          if (ms.length > 0) setSelectedMethod(ms[0].id)
        }
      } catch { /* 静默 */ }
    })
    return () => { alive = false }
  }, [router, refreshBalance, loadOrders])

  // 每秒更新倒计时
  useEffect(() => {
    const id = setInterval(() => setNowSec(Date.now() / 1000), 1000)
    return () => clearInterval(id)
  }, [])

  useEffect(() => {
    const onDocClick = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setShowUserMenu(false)
    }
    document.addEventListener('mousedown', onDocClick)
    return () => document.removeEventListener('mousedown', onDocClick)
  }, [])

  const handleCopy = async (text: string, key: string) => {
    try {
      await navigator.clipboard.writeText(text)
      setCopiedKey(key)
      setTimeout(() => setCopiedKey(''), 1800)
    } catch { /* 忽略 */ }
  }

  const handleCreateOrder = async () => {
    if (creating) return
    setFormError('')
    setPaidError('')
    setPaidSuccess('')
    const amt = Number(amountInput)
    if (!Number.isFinite(amt) || amt < minTopupCny || amt > maxTopupCny) {
      setFormError(`请输入 ${minTopupCny}～${maxTopupCny} 元之间的充值金额`)
      return
    }
    if (!selectedMethod) {
      setFormError('请先选择付款方式')
      return
    }
    setCreating(true)
    try {
      const res = await fetch('/py-api/api/billing/orders', {
        method: 'POST',
        credentials: 'same-origin',
        headers: await authHeaders(),
        body: JSON.stringify({ amount_cny: amt, method: selectedMethod }),
      })
      if (!res.ok) {
        const err = await res.json().catch(() => null)
        throw new Error(describeHttpError(res.status, err))
      }
      const order = (await res.json()) as TopupOrder
      setActiveOrder(order)
      setTxidInput('')
      setNoteInput('')
      await loadOrders()
    } catch (e) {
      setFormError(e instanceof Error ? e.message : '下单失败')
    } finally {
      setCreating(false)
    }
  }

  const handleMarkPaid = async () => {
    if (!activeOrder || submittingPaid) return
    setPaidError('')
    setPaidSuccess('')
    const isCrypto = activeOrder.method === 'usdt_trc20'
    if (isCrypto && !TXID_HEX_RE.test(txidInput.trim())) {
      setPaidError('交易哈希须为 64 位十六进制（USDT-TRC20）')
      return
    }
    setSubmittingPaid(true)
    try {
      const res = await fetch(`/py-api/api/billing/orders/${encodeURIComponent(activeOrder.order_id)}/paid`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: await authHeaders(),
        body: JSON.stringify({
          txid: isCrypto ? txidInput.trim() : '',
          note: isCrypto ? '' : noteInput.trim(),
        }),
      })
      if (!res.ok) {
        const err = await res.json().catch(() => null)
        throw new Error(describeHttpError(res.status, err))
      }
      const updated = (await res.json()) as TopupOrder
      setActiveOrder(updated)
      setPaidSuccess('已提交付款凭证，站长核对后将自动入账，请留意余额更新。')
      await loadOrders()
      await refreshBalance()
    } catch (e) {
      setPaidError(e instanceof Error ? e.message : '提交失败')
    } finally {
      setSubmittingPaid(false)
    }
  }

  const handleCancelOrder = async (orderId: string) => {
    if (cancelling) return
    if (!window.confirm('确定取消这笔待付款订单？')) return
    setCancelling(true)
    setPaidError('')
    try {
      const res = await fetch(`/py-api/api/billing/orders/${encodeURIComponent(orderId)}/cancel`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: await authHeaders(),
      })
      if (!res.ok) {
        const err = await res.json().catch(() => null)
        throw new Error(describeHttpError(res.status, err))
      }
      const updated = (await res.json()) as TopupOrder
      if (activeOrder?.order_id === orderId) setActiveOrder(updated)
      await loadOrders()
    } catch (e) {
      setPaidError(e instanceof Error ? e.message : '取消失败')
    } finally {
      setCancelling(false)
    }
  }

  const handleLogout = async () => {
    try { await logout() } catch { /* 忽略 */ }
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
  const isCryptoOrder = activeOrder ? activeOrder.method === 'usdt_trc20' : false

  return (
    <div className="wb-root" style={{ height: 'auto', minHeight: '100dvh', overflow: 'visible' }}>
      {/* 顶栏 */}
      <header className="wb-header">
        <div className="wb-header-left">
          <Link href="/" className="wb-brand">
            <span className="wb-brand-mark">₿</span>
            <span className="wb-brand-name">BTC Station</span>
          </Link>
          <nav className="wb-nav">
            <Link href="/" className="wb-nav-link">工作台</Link>
            <Link href="/strategies/my" className="wb-nav-link">我的策略</Link>
          </nav>
        </div>

        <div className="wb-header-right">
          <Link href="/account/topup" className="wb-balance-pill wb-mono" style={{ borderColor: '#e88b1d' }}>
            <span className="wb-balance-dot" />
            <span>余额 {balance ? fmtCnyMicro(balance.available_micro_cny) : '—'}</span>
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
                <Link href="/account" className="wb-avatar-menu-item" onClick={() => setShowUserMenu(false)}>账户设置</Link>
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

      <main style={{ maxWidth: 1040, width: '100%', margin: '0 auto', padding: '24px 20px 48px', display: 'flex', flexDirection: 'column', gap: 20 }}>
        {/* 标题与余额 */}
        <div style={{ display: 'flex', alignItems: 'flex-end', justifyContent: 'space-between', flexWrap: 'wrap', gap: 12 }}>
          <div>
            <h1 style={{ fontSize: 20, fontWeight: 700, color: '#eceff4', margin: 0 }}>账户充值</h1>
            <p style={{ fontSize: 12.5, color: '#94a3b8', marginTop: 6 }}>
              按实际 AI 用量扣费，余额永久有效；单次充值最低 ¥{minTopupCny}。
            </p>
          </div>
          <div className="wb-panel" style={{ padding: '10px 16px', display: 'flex', alignItems: 'baseline', gap: 10 }}>
            <span style={{ fontSize: 12, color: '#94a3b8' }}>当前可用余额</span>
            <span className="wb-mono" style={{ fontSize: 22, fontWeight: 700, color: '#1db989' }}>
              {balance ? fmtCnyMicro(balance.available_micro_cny) : '—'}
            </span>
          </div>
        </div>

        {/* 下单区 + 付款卡片（两栏） */}
        <div style={{ display: 'grid', gridTemplateColumns: activeOrder ? '1fr 1.15fr' : '1fr', gap: 16 }}>
          {/* 左侧：选金额与付款方式 */}
          <section className="wb-panel" style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 16 }}>
            <div>
              <div style={{ fontSize: 12.5, color: '#94a3b8', marginBottom: 8 }}>1. 选择充值金额（人民币）</div>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 8, marginBottom: 10 }}>
                {PRESET_AMOUNTS.map(v => {
                  const selected = Number(amountInput) === v
                  return (
                    <button
                      key={v}
                      type="button"
                      onClick={() => setAmountInput(String(v))}
                      className="wb-mono"
                      style={{
                        height: 42,
                        borderRadius: 8,
                        border: selected ? '1px solid #e88b1d' : '1px solid #202a3a',
                        background: selected ? 'rgba(232,139,29,0.12)' : '#090c11',
                        color: selected ? '#e88b1d' : '#eceff4',
                        fontSize: 15,
                        fontWeight: 700,
                        cursor: 'pointer',
                      }}
                    >
                      ¥{v}
                    </button>
                  )
                })}
              </div>
              <input
                type="number"
                min={minTopupCny}
                max={maxTopupCny}
                step="1"
                value={amountInput}
                onChange={e => setAmountInput(e.target.value)}
                placeholder={`自定义金额（最低 ¥${minTopupCny}）`}
                className="wb-mono"
                style={{
                  width: '100%',
                  height: 38,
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

            <div>
              <div style={{ fontSize: 12.5, color: '#94a3b8', marginBottom: 8 }}>
                2. 选择付款方式
                {fxRate && (
                  <span className="wb-mono" style={{ marginLeft: 10, fontSize: 11.5, color: '#64748b' }}>
                    今日汇率 1 美元 = ¥{fxRate.rate.toFixed(4)}{fxRate.auto ? '（每日自动更新）' : ''}
                  </span>
                )}
              </div>
              {methods.length === 0 ? (
                <div style={{ padding: 14, borderRadius: 8, background: '#090c11', border: '1px solid #202a3a', color: '#94a3b8', fontSize: 12.5 }}>
                  暂未配置可用付款方式，请联系站长开通。
                </div>
              ) : (
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, 1fr)', gap: 8 }}>
                  {methods.map(m => {
                    const active = selectedMethod === m.id
                    return (
                      <button
                        key={m.id}
                        type="button"
                        onClick={() => setSelectedMethod(m.id)}
                        style={{
                          padding: '10px 12px',
                          borderRadius: 8,
                          textAlign: 'left',
                          border: active ? '1px solid #e88b1d' : '1px solid #202a3a',
                          background: active ? 'rgba(232,139,29,0.1)' : '#090c11',
                          color: active ? '#eceff4' : '#cbd5e1',
                          cursor: 'pointer',
                        }}
                      >
                        <div style={{ fontSize: 13, fontWeight: 600 }}>{m.label}</div>
                        <div className="wb-mono" style={{ fontSize: 11, color: '#64748b', marginTop: 2 }}>
                          币种：{m.currency}
                        </div>
                      </button>
                    )
                  })}
                </div>
              )}
            </div>

            {formError && (
              <div style={{ fontSize: 12, color: '#f87171', padding: '8px 10px', borderRadius: 6, background: 'rgba(224,82,82,0.1)', border: '1px solid rgba(224,82,82,0.3)' }}>
                {formError}
              </div>
            )}

            <button
              type="button"
              className="wb-btn-primary"
              style={{ height: 40, fontSize: 13.5 }}
              disabled={creating || methods.length === 0}
              onClick={handleCreateOrder}
            >
              {creating ? '正在生成订单…' : '创建充值订单'}
            </button>
          </section>

          {/* 右侧：当前订单付款信息 */}
          {activeOrder && (
            <section className="wb-panel" style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 14 }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                <div>
                  <span className="wb-mono" style={{ fontSize: 13, fontWeight: 700, color: '#eceff4' }}>
                    {activeOrder.order_id}
                  </span>
                  <span
                    style={{
                      marginLeft: 8,
                      fontSize: 11.5,
                      fontWeight: 600,
                      color: statusColor(activeOrder.status),
                    }}
                  >
                    · {activeOrder.status_label}
                  </span>
                </div>
                {activeOrder.status === 'pending_payment' && (
                  <span className="wb-mono" style={{ fontSize: 12, color: '#e88b1d' }}>
                    剩余 {fmtCountdown(activeOrder.expires_ts, nowSec)}
                  </span>
                )}
              </div>

              {/* 应付金额 */}
              <div style={{ padding: 14, borderRadius: 8, background: '#090c11', border: '1px solid #202a3a' }}>
                <div style={{ fontSize: 11.5, color: '#94a3b8', marginBottom: 4 }}>
                  应付金额（请严格按此尾数转账，便于快速核账）
                </div>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10 }}>
                  <div className="wb-mono" style={{ fontSize: 24, fontWeight: 700, color: '#e88b1d' }}>
                    {activeOrder.pay_amount} <span style={{ fontSize: 14 }}>{activeOrder.pay_currency}</span>
                  </div>
                  <button
                    type="button"
                    className="wb-btn-ghost"
                    onClick={() => handleCopy(activeOrder.pay_amount, 'amount')}
                  >
                    {copiedKey === 'amount' ? '已复制' : '复制金额'}
                  </button>
                </div>
              </div>

              {/* 收款地址或二维码 */}
              {activeOrder.pay_address ? (
                <div style={{ padding: 14, borderRadius: 8, background: '#090c11', border: '1px solid #202a3a' }}>
                  <div style={{ fontSize: 11.5, color: '#94a3b8', marginBottom: 6 }}>
                    收款地址（{activeOrder.method_label}）
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                    <code className="wb-mono" style={{ fontSize: 12.5, color: '#eceff4', wordBreak: 'break-all' }}>
                      {activeOrder.pay_address}
                    </code>
                    <button
                      type="button"
                      className="wb-btn-ghost"
                      style={{ flexShrink: 0 }}
                      onClick={() => handleCopy(activeOrder.pay_address, 'addr')}
                    >
                      {copiedKey === 'addr' ? '已复制' : '复制地址'}
                    </button>
                  </div>
                </div>
              ) : activeOrder.qr_url ? (
                <div style={{ padding: 14, borderRadius: 8, background: '#090c11', border: '1px solid #202a3a', textAlign: 'center' }}>
                  <div style={{ fontSize: 12, color: '#94a3b8', marginBottom: 10 }}>
                    请使用{activeOrder.method_label}扫码支付 {activeOrder.pay_amount} {activeOrder.pay_currency}
                  </div>
                  {/* eslint-disable-next-line @next/next/no-img-element */}
                  <img
                    src={activeOrder.qr_url}
                    alt={activeOrder.method_label}
                    style={{ maxWidth: 210, maxHeight: 210, borderRadius: 8, border: '1px solid #202a3a' }}
                  />
                </div>
              ) : null}

              {/* 标记已付款表单 */}
              {activeOrder.status === 'pending_payment' && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                  {isCryptoOrder ? (
                    <div>
                      <label style={{ display: 'block', fontSize: 12, color: '#94a3b8', marginBottom: 6 }}>
                        链上交易哈希（TxID，必填）
                      </label>
                      <input
                        type="text"
                        value={txidInput}
                        onChange={e => setTxidInput(e.target.value)}
                        placeholder="粘贴转账完成后的交易哈希"
                        className="wb-mono"
                        style={{
                          width: '100%',
                          height: 36,
                          padding: '0 12px',
                          borderRadius: 7,
                          background: '#090c11',
                          border: '1px solid #202a3a',
                          color: '#eceff4',
                          fontSize: 12.5,
                          outline: 'none',
                        }}
                      />
                    </div>
                  ) : (
                    <div>
                      <label style={{ display: 'block', fontSize: 12, color: '#94a3b8', marginBottom: 6 }}>
                        付款备注（选填，例如转账单号后 4 位）
                      </label>
                      <input
                        type="text"
                        value={noteInput}
                        onChange={e => setNoteInput(e.target.value)}
                        placeholder="例如：尾号 8421"
                        style={{
                          width: '100%',
                          height: 36,
                          padding: '0 12px',
                          borderRadius: 7,
                          background: '#090c11',
                          border: '1px solid #202a3a',
                          color: '#eceff4',
                          fontSize: 12.5,
                          outline: 'none',
                        }}
                      />
                    </div>
                  )}

                  {paidError && <div style={{ fontSize: 12, color: '#f87171' }}>{paidError}</div>}

                  <div style={{ display: 'flex', gap: 8 }}>
                    <button
                      type="button"
                      className="wb-btn-primary"
                      style={{ height: 38, flex: 1 }}
                      disabled={submittingPaid || cancelling}
                      onClick={handleMarkPaid}
                    >
                      {submittingPaid ? '提交中…' : '我已付款'}
                    </button>
                    <button
                      type="button"
                      className="wb-btn-ghost"
                      style={{ height: 38 }}
                      disabled={submittingPaid || cancelling}
                      onClick={() => handleCancelOrder(activeOrder.order_id)}
                    >
                      {cancelling ? '取消中…' : '取消订单'}
                    </button>
                  </div>
                </div>
              )}

              {paidSuccess && (
                <div style={{ fontSize: 12.5, color: '#1db989', padding: '10px 12px', borderRadius: 7, background: 'rgba(29,185,137,0.1)', border: '1px solid rgba(29,185,137,0.3)' }}>
                  {paidSuccess}
                </div>
              )}

              {activeOrder.status === 'pending_confirm' && !paidSuccess && (
                <div style={{ fontSize: 12.5, color: '#e88b1d' }}>
                  已收到你的付款通知（凭证：{activeOrder.txid || activeOrder.payer_note || '无'}），请等待站长核对入账。
                </div>
              )}

              {activeOrder.status === 'confirmed' && (
                <div style={{ fontSize: 12.5, color: '#1db989' }}>
                  该订单已核对并入账 ¥{activeOrder.amount_cny.toFixed(2)}。
                </div>
              )}
            </section>
          )}
        </div>

        {/* 我的充值订单列表 */}
        <section className="wb-panel">
          <div className="wb-panel-head">
            <span>我的充值订单（{orders.length}）</span>
            <button
              type="button"
              className="wb-btn-ghost"
              onClick={() => { loadOrders(); refreshBalance() }}
            >
              刷新状态
            </button>
          </div>
          {orders.length === 0 ? (
            <div style={{ padding: 28, textAlign: 'center', color: '#64748b', fontSize: 12.5 }}>
              暂无充值订单
            </div>
          ) : (
            <div style={{ overflowX: 'auto' }}>
              <table className="wb-table wb-mono">
                <thead>
                  <tr>
                    <th>订单号</th>
                    <th>充值金额</th>
                    <th>付款方式</th>
                    <th>应付金额</th>
                    <th>状态</th>
                    <th>凭证 / 备注</th>
                    <th>创建时间</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {orders.map(o => (
                    <tr key={o.order_id} style={{ cursor: 'default' }}>
                      <td>{o.order_id}</td>
                      <td>¥{o.amount_cny.toFixed(2)}</td>
                      <td style={{ fontFamily: 'inherit' }}>{o.method_label}</td>
                      <td>{o.pay_amount} {o.pay_currency}</td>
                      <td style={{ color: statusColor(o.status), fontWeight: 600, fontFamily: 'inherit' }}>
                        {o.status_label}
                      </td>
                      <td style={{ maxWidth: 180, overflow: 'hidden', textOverflow: 'ellipsis' }} title={o.txid || o.payer_note || o.reject_reason}>
                        {o.txid || o.payer_note || (o.reject_reason ? `拒绝：${o.reject_reason}` : '—')}
                      </td>
                      <td style={{ color: '#94a3b8' }}>{fmtTime(o.created_at)}</td>
                      <td>
                        {o.status === 'pending_payment' ? (
                          <div style={{ display: 'flex', gap: 6 }}>
                            <button
                              type="button"
                              className="wb-btn-ghost"
                              style={{ height: 24, padding: '0 8px', fontSize: 11 }}
                              onClick={() => {
                                setActiveOrder(o)
                                setTxidInput(o.txid || '')
                                setNoteInput(o.payer_note || '')
                                setPaidError('')
                                setPaidSuccess('')
                              }}
                            >
                              继续付款
                            </button>
                            <button
                              type="button"
                              className="wb-btn-ghost"
                              style={{ height: 24, padding: '0 8px', fontSize: 11 }}
                              disabled={cancelling}
                              onClick={() => handleCancelOrder(o.order_id)}
                            >
                              取消
                            </button>
                          </div>
                        ) : (
                          <span style={{ color: '#64748b' }}>—</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      </main>
    </div>
  )
}
