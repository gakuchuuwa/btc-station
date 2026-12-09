'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import Link from 'next/link'
import { useRouter } from 'next/navigation'
import { getMe, logout, type AuthUser } from '@/lib/auth-client'
import { authHeaders, describeHttpError } from '@/lib/auth-headers'
import '@/components/workbench.css'

interface SavedStrategyItem {
  id: string
  name: string
  timeframe: string
  params: {
    entry_type?: string
    direction?: string
    [k: string]: unknown
  }
  summary?: {
    total_return_pct?: number | null
    max_drawdown_pct?: number | null
    win_rate_pct?: number | null
    total_trades?: number | null
  }
  created_at?: string
  updated_at?: string
}

interface BalanceState {
  available_micro_cny: number
}

const ENTRY_TYPE_LABELS: Record<string, string> = {
  ma_cross: '均线交叉',
  channel_breakout: '通道突破',
  rsi: 'RSI 超买超卖',
  bollinger: '布林带',
}

function fmtCnyMicro(micro: number | null | undefined): string {
  if (micro == null || !Number.isFinite(micro)) return '—'
  return `¥${(micro / 1_000_000).toFixed(2)}`
}

function fmtPct(v: number | null | undefined, dec = 2): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${v >= 0 ? '+' : ''}${v.toFixed(dec)}%`
}

function fmtDrawdown(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `-${Math.abs(v).toFixed(2)}%`
}

function fmtTime(iso?: string): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

export default function MyStrategiesPage() {
  const router = useRouter()
  const [authChecked, setAuthChecked] = useState(false)
  const [user, setUser] = useState<AuthUser | null>(null)
  const [balance, setBalance] = useState<BalanceState | null>(null)
  const [showUserMenu, setShowUserMenu] = useState(false)
  const menuRef = useRef<HTMLDivElement>(null)

  const [items, setItems] = useState<SavedStrategyItem[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  // 重命名状态
  const [renamingId, setRenamingId] = useState<string | null>(null)
  const [renameValue, setRenameValue] = useState('')
  const [busyId, setBusyId] = useState<string | null>(null)

  const loadList = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      const res = await fetch('/py-api/api/ai/strategies', {
        credentials: 'same-origin',
        cache: 'no-store',
      })
      if (!res.ok) {
        const err = await res.json().catch(() => null)
        throw new Error(describeHttpError(res.status, err))
      }
      const data = (await res.json()) as { items?: SavedStrategyItem[] }
      setItems(Array.isArray(data.items) ? data.items : [])
    } catch (e) {
      setError(e instanceof Error ? e.message : '加载策略列表失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    let alive = true
    getMe().then(u => {
      if (!alive) return
      if (!u) {
        router.replace('/login?next=/strategies/my')
        return
      }
      setUser(u)
      setAuthChecked(true)
      loadList()
      fetch('/py-api/api/billing/balance', { credentials: 'same-origin', cache: 'no-store' })
        .then(r => (r.ok ? r.json() : null))
        .then(d => { if (alive && d) setBalance(d as BalanceState) })
        .catch(() => {})
    })
    return () => { alive = false }
  }, [router, loadList])

  useEffect(() => {
    const onDocClick = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setShowUserMenu(false)
    }
    document.addEventListener('mousedown', onDocClick)
    return () => document.removeEventListener('mousedown', onDocClick)
  }, [])

  const handleRenameSubmit = async (id: string) => {
    const name = renameValue.trim()
    if (!name || name.length > 40) {
      alert('策略名称长度须为 1～40 个字')
      return
    }
    setBusyId(id)
    try {
      const res = await fetch(`/py-api/api/ai/strategies/${encodeURIComponent(id)}`, {
        method: 'PUT',
        credentials: 'same-origin',
        headers: await authHeaders(),
        body: JSON.stringify({ name }),
      })
      if (!res.ok) {
        const err = await res.json().catch(() => null)
        throw new Error(describeHttpError(res.status, err))
      }
      const updated = (await res.json()) as SavedStrategyItem
      setItems(prev => prev.map(x => (x.id === id ? { ...x, name: updated.name, updated_at: updated.updated_at } : x)))
      setRenamingId(null)
    } catch (e) {
      alert(e instanceof Error ? e.message : '重命名失败')
    } finally {
      setBusyId(null)
    }
  }

  const handleDelete = async (item: SavedStrategyItem) => {
    if (!confirm(`确认删除策略「${item.name}」？此操作不可恢复。`)) return
    setBusyId(item.id)
    try {
      const res = await fetch(`/py-api/api/ai/strategies/${encodeURIComponent(item.id)}`, {
        method: 'DELETE',
        credentials: 'same-origin',
        headers: await authHeaders(),
      })
      if (!res.ok) {
        const err = await res.json().catch(() => null)
        throw new Error(describeHttpError(res.status, err))
      }
      setItems(prev => prev.filter(x => x.id !== item.id))
    } catch (e) {
      alert(e instanceof Error ? e.message : '删除失败')
    } finally {
      setBusyId(null)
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

  return (
    <div className="wb-root" style={{ height: 'auto', minHeight: '100dvh', overflow: 'visible' }}>
      {/* 顶部导航栏（与工作台完全一致） */}
      <header className="wb-header">
        <div className="wb-header-left">
          <Link href="/" className="wb-brand">
            <span className="wb-brand-mark">₿</span>
            <span className="wb-brand-name">BTC Station</span>
          </Link>
          <nav className="wb-nav">
            <Link href="/" className="wb-nav-link">工作台</Link>
            <Link href="/strategies/my" className="wb-nav-link active">我的策略</Link>
          </nav>
        </div>

        <div className="wb-header-right">
          <Link href="/account" className="wb-balance-pill wb-mono" title="查看账户余额与用量">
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

      {/* 主内容区 */}
      <main style={{ maxWidth: 1260, width: '100%', margin: '0 auto', padding: '24px 20px 40px', flex: 1 }}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 18, gap: 12 }}>
          <div>
            <h1 style={{ fontSize: 20, fontWeight: 700, color: '#eceff4', margin: 0 }}>我的策略</h1>
            <p className="wb-mono" style={{ fontSize: 12, color: '#94a3b8', marginTop: 6 }}>
              共 {items.length} 个已保存策略（仅当前账号可见）
            </p>
          </div>
          <Link href="/" className="wb-btn-primary" style={{ display: 'inline-flex', alignItems: 'center', textDecoration: 'none' }}>
            + 去工作台新建策略
          </Link>
        </div>

        {error && (
          <div className="wb-error-bar" style={{ margin: '0 0 14px' }}>
            {error}
          </div>
        )}

        <div className="wb-panel">
          {loading ? (
            <div style={{ padding: 36, textAlign: 'center', color: '#94a3b8', fontSize: 13 }}>
              正在加载策略列表…
            </div>
          ) : items.length === 0 ? (
            <div style={{ padding: 48, textAlign: 'center', color: '#94a3b8', fontSize: 13, lineHeight: 1.8 }}>
              还没有保存过策略。<br />
              去工作台用中文描述策略并完成回测后，点击「保存策略」即可出现在这里。
            </div>
          ) : (
            <div style={{ overflowX: 'auto' }}>
              <table className="wb-table">
                <thead>
                  <tr>
                    <th>策略名称</th>
                    <th>周期</th>
                    <th>入场方式</th>
                    <th>总收益</th>
                    <th>最大回撤</th>
                    <th>胜率</th>
                    <th>交易笔数</th>
                    <th>更新时间</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map(item => {
                    const s = item.summary ?? {}
                    const entryLabel = ENTRY_TYPE_LABELS[String(item.params?.entry_type ?? '')] || String(item.params?.entry_type ?? '—')
                    const isRenaming = renamingId === item.id
                    const isBusy = busyId === item.id

                    return (
                      <tr key={item.id} style={{ cursor: 'default' }}>
                        <td style={{ color: '#eceff4', fontWeight: 600, maxWidth: 260 }}>
                          {isRenaming ? (
                            <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                              <input
                                type="text"
                                maxLength={40}
                                value={renameValue}
                                onChange={e => setRenameValue(e.target.value)}
                                onKeyDown={e => {
                                  if (e.key === 'Enter') handleRenameSubmit(item.id)
                                  if (e.key === 'Escape') setRenamingId(null)
                                }}
                                autoFocus
                                style={{
                                  height: 26,
                                  padding: '0 8px',
                                  borderRadius: 5,
                                  background: '#090c11',
                                  border: '1px solid #e88b1d',
                                  color: '#eceff4',
                                  fontSize: 12,
                                  width: 170,
                                  outline: 'none',
                                }}
                              />
                              <button
                                type="button"
                                className="wb-btn-primary"
                                style={{ height: 26, padding: '0 8px', fontSize: 11 }}
                                disabled={isBusy}
                                onClick={() => handleRenameSubmit(item.id)}
                              >
                                保存
                              </button>
                              <button
                                type="button"
                                className="wb-btn-ghost"
                                style={{ height: 26, padding: '0 8px', fontSize: 11 }}
                                onClick={() => setRenamingId(null)}
                              >
                                取消
                              </button>
                            </div>
                          ) : (
                            <span title={item.name}>{item.name}</span>
                          )}
                        </td>
                        <td className="wb-mono">
                          <span className="wb-tag">{item.timeframe}</span>
                        </td>
                        <td>{entryLabel}</td>
                        <td className={`wb-mono ${(s.total_return_pct ?? 0) >= 0 ? 'wb-up' : 'wb-dn'}`}>
                          {fmtPct(s.total_return_pct)}
                        </td>
                        <td className="wb-mono wb-dn">{fmtDrawdown(s.max_drawdown_pct)}</td>
                        <td className="wb-mono">
                          {s.win_rate_pct != null ? `${s.win_rate_pct.toFixed(1)}%` : '—'}
                        </td>
                        <td className="wb-mono">{s.total_trades ?? '—'}</td>
                        <td className="wb-mono" style={{ color: '#94a3b8' }}>
                          {fmtTime(item.updated_at || item.created_at)}
                        </td>
                        <td>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                            <Link
                              href={`/?strategy=${encodeURIComponent(item.id)}`}
                              className="wb-btn-primary"
                              style={{ height: 26, padding: '0 10px', fontSize: 11.5, display: 'inline-flex', alignItems: 'center', textDecoration: 'none' }}
                            >
                              打开
                            </Link>
                            <a
                              href={`/py-api/api/ai/strategies/${encodeURIComponent(item.id)}/download?format=json`}
                              className="wb-btn-ghost"
                              style={{ height: 26, padding: '0 8px', fontSize: 11.5, display: 'inline-flex', alignItems: 'center', textDecoration: 'none' }}
                            >
                              下载参数
                            </a>
                            <a
                              href={`/py-api/api/ai/strategies/${encodeURIComponent(item.id)}/download?format=py`}
                              className="wb-btn-ghost"
                              style={{ height: 26, padding: '0 8px', fontSize: 11.5, display: 'inline-flex', alignItems: 'center', textDecoration: 'none' }}
                            >
                              下载代码
                            </a>
                            <button
                              type="button"
                              className="wb-btn-ghost"
                              style={{ height: 26, padding: '0 8px', fontSize: 11.5 }}
                              disabled={isBusy}
                              onClick={() => {
                                setRenamingId(item.id)
                                setRenameValue(item.name)
                              }}
                            >
                              重命名
                            </button>
                            <button
                              type="button"
                              className="wb-btn-ghost"
                              style={{ height: 26, padding: '0 8px', fontSize: 11.5, color: '#e05252', borderColor: 'rgba(224,82,82,0.3)' }}
                              disabled={isBusy}
                              onClick={() => handleDelete(item)}
                            >
                              删除
                            </button>
                          </div>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </main>
    </div>
  )
}
