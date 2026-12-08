'use client'

import { useState } from 'react'
import Link from 'next/link'
import { useRouter } from 'next/navigation'
import { signup, PASSWORD_MIN, PASSWORD_MAX } from '@/lib/auth-client'

export default function SignupPage() {
  const router = useRouter()
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [agreed, setAgreed] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  async function handleSignup(e: React.FormEvent) {
    e.preventDefault()
    if (password !== confirm) { setError('两次输入的密码不一致'); return }
    if (password.length < PASSWORD_MIN) { setError(`密码至少 ${PASSWORD_MIN} 个字符`); return }
    if (password.length > PASSWORD_MAX) { setError(`密码最多 ${PASSWORD_MAX} 个字符`); return }
    if (!agreed) { setError('请先同意服务条款'); return }
    setLoading(true); setError('')
    try {
      await signup(email, password)
      router.push(`/check-email?email=${encodeURIComponent(email)}`)
    } catch (err) {
      setError((err as Error).message)
      setLoading(false)
    }
  }

  return (
    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', minHeight: '70vh' }}>
      <div className="card card-body" style={{ width: '100%', maxWidth: 400 }}>
        <h1 style={{ fontSize: 20, fontWeight: 700, marginBottom: 24 }}>注册</h1>

        <form onSubmit={handleSignup} style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          <div>
            <label style={labelStyle}>邮箱</label>
            <input type="email" value={email} onChange={e => setEmail(e.target.value)} required autoComplete="email" style={inputStyle} placeholder="your@email.com" />
          </div>
          <div>
            <label style={labelStyle}>密码（{PASSWORD_MIN}～{PASSWORD_MAX} 个字符）</label>
            <input type="password" value={password} onChange={e => setPassword(e.target.value)} required minLength={PASSWORD_MIN} maxLength={PASSWORD_MAX} autoComplete="new-password" style={inputStyle} placeholder="••••••••" />
          </div>
          <div>
            <label style={labelStyle}>确认密码</label>
            <input type="password" value={confirm} onChange={e => setConfirm(e.target.value)} required autoComplete="new-password" style={inputStyle} placeholder="••••••••" />
          </div>
          <label style={{ display: 'flex', alignItems: 'flex-start', gap: 10, cursor: 'pointer', fontSize: 12, color: 'var(--text-mute)', lineHeight: 1.5 }}>
            <input type="checkbox" checked={agreed} onChange={e => setAgreed(e.target.checked)} style={{ marginTop: 2, accentColor: 'var(--accent)' }} />
            <span>我已阅读并同意 <Link href="/terms" style={{ color: 'var(--accent)' }}>服务条款</Link> 和 <Link href="/privacy" style={{ color: 'var(--accent)' }}>隐私政策</Link></span>
          </label>
          {error && <p style={{ fontSize: 12, color: 'var(--down)' }}>{error}</p>}
          <button type="submit" disabled={loading} className="btn btn-primary" style={{ height: 38, fontSize: 14, marginTop: 4 }}>
            {loading ? '注册中...' : '注册'}
          </button>
        </form>

        <div style={{ marginTop: 20, textAlign: 'center', fontSize: 12, color: 'var(--text-mute)' }}>
          已有账号？<Link href="/login" style={{ color: 'var(--accent)' }}>登录</Link>
        </div>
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
