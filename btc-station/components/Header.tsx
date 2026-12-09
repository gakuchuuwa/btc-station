'use client'

import { useEffect, useRef, useState } from 'react'
import Link from 'next/link'
import { usePathname, useRouter } from 'next/navigation'
import { getMe, logout, type AuthUser } from '@/lib/auth-client'
import { formatUsd, formatPercent } from '@/lib/format'

// 只放客户用得到的入口；站长自用工具（策略研发 / 参数优化 / 形态归因）不放进客户导航，直接输网址进入
const NAV = [
  { label: '工作台', href: '/' },
  { label: '我的策略', href: '/strategies/my' },
  { label: '市场前瞻', href: '/market' },
]

const ADMIN_LINKS = [
  { label: '策略研发', href: '/strategy' },
  { label: 'K 线调参', href: '/chart' },
  { label: '参数优化', href: '/report' },
  { label: '形态归因', href: '/pattern-report' },
]

interface TickerInfo {
  price: number
  change24h: number
  high24h: number
  low24h: number
  vol24h: number
}

export default function Header() {
  const pathname = usePathname()
  const router = useRouter()
  const [user, setUser] = useState<AuthUser | null>(null)
  const [showMenu, setShowMenu] = useState(false)
  const menuRef = useRef<HTMLDivElement>(null)

  // Ticker 实时数据
  const [tick, setTick] = useState<TickerInfo | null>(null)

  // 拉取 ticker
  useEffect(() => {
    async function fetchTicker() {
      try {
        const res = await fetch('/api/chart/ticker')
        if (!res.ok) return
        const d = await res.json()
        setTick({
          price: d.lastPrice,
          change24h: d.open24h > 0 ? (d.lastPrice - d.open24h) / d.open24h * 100 : 0,
          high24h: d.high24h,
          low24h: d.low24h,
          vol24h: d.volCcy24h,
        })
      } catch {/* silent */}
    }
    fetchTicker()
    const id = setInterval(fetchTicker, 15_000) // 每 15 秒刷新
    return () => clearInterval(id)
  }, [])

  // Auth
  useEffect(() => {
    // 自有账号体系：会话在 HttpOnly Cookie 里，用 /api/auth/me 判断登录状态
    const refresh = () => { getMe().then(setUser) }
    refresh()
    window.addEventListener('auth-changed', refresh)
    return () => window.removeEventListener('auth-changed', refresh)
  }, [pathname])

  // 点外面关闭菜单
  useEffect(() => {
    function handleClick(e: MouseEvent) {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setShowMenu(false)
    }
    document.addEventListener('mousedown', handleClick)
    return () => document.removeEventListener('mousedown', handleClick)
  }, [])

  async function handleSignOut() {
    try { await logout() } catch { /* 会话已失效也照样清理前端状态 */ }
    setUser(null)
    setShowMenu(false)
    router.push('/')
    router.refresh()
  }

  const avatarLetter = user?.email?.[0]?.toUpperCase() ?? '?'

  // 格式化大数字
  function fmtVol(n: number) {
    if (n >= 1e9) return (n / 1e9).toFixed(1) + 'B'
    if (n >= 1e6) return (n / 1e6).toFixed(1) + 'M'
    if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K'
    return n.toFixed(0)
  }

  const tickIsUp = tick ? tick.change24h >= 0 : true

  return (
    <header className="site-header">
      <div className="wrap header-inner">
        <div className="header-left">
          <Link href="/" className="brand">
            <span className="brand-name">BTC Station</span>
          </Link>
          <nav className="nav">
            {NAV.map(({ label, href }) => {
              const active = href === '/' ? pathname === '/' : pathname.startsWith(href)
              return (
                <Link key={href} href={href} className={active ? 'active' : ''}>
                  {label}
                </Link>
              )
            })}
          </nav>
        </div>

        <div className="header-right">
          {/* 专属福利按钮 */}
          <a 
            href="https://www.okx.com/join/1887308" 
            target="_blank" 
            rel="noopener noreferrer"
            className="btn btn-ghost" 
            style={{ color: 'var(--up)', fontSize: '13px', marginRight: '4px', padding: '0 8px', fontWeight: 600, border: '1px solid rgba(38, 166, 154, 0.2)' }}
            title="注册 OKX 享 20% 手续费返现"
          >
            🎁 免20%手续费
          </a>

          {/* 实时价格 */}
          <div className="nav-price">
            <span className="np-sym">BTC/USDT</span>
            <span className="np-val">{tick ? formatUsd(tick.price) : '—'}</span>
            {tick && (
              <span className={`np-chg ${tickIsUp ? 'up' : 'dn'}`}>
                {formatPercent(tick.change24h)}
              </span>
            )}
            <span className="live-dot" />
          </div>

          {user ? (
            <div ref={menuRef} style={{ position: 'relative' }}>
              <button
                onClick={() => setShowMenu(p => !p)}
                style={{
                  width: 28, height: 28, borderRadius: '50%',
                  background: 'var(--accent)', color: '#131722',
                  fontWeight: 700, fontSize: 12, cursor: 'pointer',
                  border: 'none', display: 'flex', alignItems: 'center', justifyContent: 'center',
                }}
              >
                {avatarLetter}
              </button>
              {showMenu && (
                <div style={{
                  position: 'absolute', right: 0, top: 36, zIndex: 50, minWidth: 180,
                  background: 'var(--card)', border: '1px solid var(--border)', borderRadius: 8,
                  overflow: 'hidden', boxShadow: '0 8px 32px rgba(0,0,0,0.5)',
                }}>
                  <div style={{ padding: '10px 14px', borderBottom: '1px solid var(--border)' }}>
                    <div style={{ fontSize: 13, fontWeight: 600, color: 'var(--text)' }}>
                      {user.email.split('@')[0]}
                    </div>
                    <div style={{ fontSize: 11, color: 'var(--text-mute)', marginTop: 2 }}>{user.email}</div>
                  </div>
                  <Link href="/account" onClick={() => setShowMenu(false)} style={menuItemStyle}>账户设置</Link>
                  <Link href="/strategies/my" onClick={() => setShowMenu(false)} style={menuItemStyle}>我的策略</Link>
                  {user.is_admin && (
                    <>
                      <div style={{ height: 1, background: 'var(--border)', margin: '4px 0' }} />
                      <div style={{ padding: '6px 14px 2px', fontSize: 11, color: 'var(--text-mute)' }}>站长工具</div>
                      {ADMIN_LINKS.map(l => (
                        <Link key={l.href} href={l.href} onClick={() => setShowMenu(false)} style={menuItemStyle}>
                          {l.label}
                        </Link>
                      ))}
                    </>
                  )}
                  <div style={{ height: 1, background: 'var(--border)', margin: '4px 0' }} />
                  <button onClick={handleSignOut} style={{ ...menuItemStyle, width: '100%', textAlign: 'left', color: 'var(--down)' }}>
                    退出登录
                  </button>
                </div>
              )}
            </div>
          ) : (
            <>
              <Link href="/login" className="btn btn-ghost">登录</Link>
              <Link href="/signup" className="btn btn-primary">注册</Link>
            </>
          )}
        </div>
      </div>
    </header>
  )
}

const menuItemStyle: React.CSSProperties = {
  display: 'block', padding: '9px 14px', fontSize: 13,
  color: 'var(--text)', cursor: 'pointer',
  background: 'none', border: 'none', textDecoration: 'none',
}
