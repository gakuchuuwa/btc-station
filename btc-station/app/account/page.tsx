'use client'

import { useEffect, useState } from 'react'
import Link from 'next/link'
import { useRouter } from 'next/navigation'
import { getMe, changePassword, logoutAll, notifyAuthChanged, PASSWORD_MIN, type AuthUser } from '@/lib/auth-client'

type Tab = 'profile' | 'security'

export default function AccountPage() {
  const [tab, setTab] = useState<Tab>('profile')
  const [user, setUser] = useState<AuthUser | null>(null)
  const [balanceMicro, setBalanceMicro] = useState<number | null>(null)

  useEffect(() => {
    getMe().then(u => {
      setUser(u)
      if (u) {
        fetch('/py-api/api/billing/balance', { credentials: 'same-origin', cache: 'no-store' })
          .then(r => (r.ok ? r.json() : null))
          .then(d => { if (d && typeof d.available_micro_cny === 'number') setBalanceMicro(d.available_micro_cny) })
          .catch(() => {})
      }
    })
  }, [])

  return (
    <div style={{ maxWidth: 640, margin: '0 auto', paddingTop: 8 }}>
      <h1 style={{ fontSize: 20, fontWeight: 700, marginBottom: 16 }}>账户设置</h1>

      {/* 账户余额与充值入口 */}
      <div className="card card-body" style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 20, gap: 12 }}>
        <div>
          <div style={{ fontSize: 12, color: 'var(--text-mute)', marginBottom: 4 }}>可用余额</div>
          <div style={{ fontSize: 22, fontWeight: 700, fontFamily: 'var(--font-mono), monospace', color: 'var(--up)' }}>
            {balanceMicro != null ? `¥${(balanceMicro / 1_000_000).toFixed(2)}` : '—'}
          </div>
        </div>
        <Link href="/account/topup" className="btn btn-primary" style={{ height: 36, display: 'inline-flex', alignItems: 'center', textDecoration: 'none', padding: '0 16px' }}>
          充值
        </Link>
      </div>

      {/* Tab 切换 */}
      <div style={{ display: 'flex', gap: 2, marginBottom: 24, borderBottom: '1px solid var(--border)', paddingBottom: 0 }}>
        {([
          { key: 'profile', label: '个人资料' },
          { key: 'security', label: '安全' },
        ] as { key: Tab; label: string }[]).map(({ key, label }) => (
          <button key={key} onClick={() => setTab(key)} style={{
            padding: '8px 16px', fontSize: 13, fontWeight: 500, cursor: 'pointer',
            background: 'none', border: 'none',
            color: tab === key ? 'var(--text)' : 'var(--text-mute)',
            borderBottom: tab === key ? '2px solid var(--accent)' : '2px solid transparent',
            marginBottom: -1,
          }}>{label}</button>
        ))}
      </div>

      {tab === 'profile' && <ProfileTab user={user} />}
      {tab === 'security' && <SecurityTab user={user} />}
    </div>
  )
}

function ProfileTab({ user }: { user: AuthUser | null }) {
  return (
    <div className="card card-body" style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div>
        <label style={labelStyle}>邮箱</label>
        <input value={user?.email ?? ''} readOnly style={{ ...inputStyle, opacity: 0.6, cursor: 'not-allowed' }} />
        <p style={{ fontSize: 11, color: 'var(--text-dim)', marginTop: 4 }}>邮箱不可修改</p>
      </div>
      <div>
        <label style={labelStyle}>注册时间</label>
        <input value={user?.created_at ? new Date(user.created_at * 1000).toLocaleDateString('zh-CN') : ''} readOnly
          style={{ ...inputStyle, opacity: 0.6, cursor: 'not-allowed' }} />
      </div>
    </div>
  )
}

function SecurityTab({ user }: { user: AuthUser | null }) {
  const router = useRouter()
  const [current, setCurrent] = useState('')
  const [newPw, setNewPw] = useState('')
  const [confirm, setConfirm] = useState('')
  const [loading, setLoading] = useState(false)
  const [msg, setMsg] = useState('')

  async function handleChangePassword(e: React.FormEvent) {
    e.preventDefault()
    if (newPw !== confirm) { setMsg('两次密码不一致'); return }
    if (newPw.length < PASSWORD_MIN) { setMsg(`新密码至少 ${PASSWORD_MIN} 个字符`); return }
    setLoading(true); setMsg('')
    try {
      await changePassword(current, newPw)
      setMsg('密码已更新，其它设备已退出登录'); setCurrent(''); setNewPw(''); setConfirm('')
    } catch (err) {
      setMsg((err as Error).message)
    } finally { setLoading(false) }
  }

  async function handleLogoutAll() {
    if (!window.confirm('退出所有设备上的登录（包括当前浏览器）？')) return
    try { await logoutAll() } catch { /* 忽略 */ }
    notifyAuthChanged()
    router.push('/login')
  }

  return (
    <div className="card card-body" style={{ display: 'flex', flexDirection: 'column', gap: 24 }}>
      <form onSubmit={handleChangePassword} style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
        <h3 style={{ fontSize: 14, fontWeight: 600 }}>修改密码{user ? `（${user.email}）` : ''}</h3>
        <div>
          <label style={labelStyle}>当前密码</label>
          <input type="password" value={current} onChange={e => setCurrent(e.target.value)} required autoComplete="current-password" style={inputStyle} placeholder="••••••••" />
        </div>
        <div>
          <label style={labelStyle}>新密码（至少 {PASSWORD_MIN} 个字符）</label>
          <input type="password" value={newPw} onChange={e => setNewPw(e.target.value)} required autoComplete="new-password" style={inputStyle} placeholder="••••••••" />
        </div>
        <div>
          <label style={labelStyle}>确认新密码</label>
          <input type="password" value={confirm} onChange={e => setConfirm(e.target.value)} required autoComplete="new-password" style={inputStyle} placeholder="••••••••" />
        </div>
        {msg && <p style={{ fontSize: 12, color: msg.includes('已更新') ? 'var(--up)' : 'var(--down)' }}>{msg}</p>}
        <button type="submit" disabled={loading} className="btn btn-primary" style={{ alignSelf: 'flex-start', height: 34, fontSize: 13 }}>
          {loading ? '更新中...' : '更新密码'}
        </button>
      </form>

      <div style={{ borderTop: '1px solid var(--border)', paddingTop: 20 }}>
        <h3 style={{ fontSize: 14, fontWeight: 600, marginBottom: 8 }}>登录设备</h3>
        <button onClick={handleLogoutAll} className="btn btn-ghost" style={{ height: 34, fontSize: 13 }}>
          退出所有设备
        </button>
      </div>

      <div style={{ borderTop: '1px solid var(--border)', paddingTop: 20 }}>
        <h3 style={{ fontSize: 14, fontWeight: 600, marginBottom: 8 }}>危险操作</h3>
        <p style={{ fontSize: 12, color: 'var(--text-mute)', marginBottom: 12 }}>
          删除账号功能将在正式上线前开放。如需删除请联系支持。
        </p>
        <button disabled className="btn btn-ghost" style={{ height: 34, fontSize: 13, opacity: 0.4, cursor: 'not-allowed', color: 'var(--down)', borderColor: 'var(--down)' }}>
          删除账号
        </button>
      </div>
    </div>
  )
}

const labelStyle: React.CSSProperties = { fontSize: 12, color: 'var(--text-mute)', display: 'block', marginBottom: 6 }
const inputStyle: React.CSSProperties = {
  width: '100%', height: 38, padding: '0 12px', borderRadius: 4,
  background: 'var(--surface-2)', border: '1px solid var(--border)',
  color: 'var(--text)', fontSize: 13, outline: 'none',
}
