'use client'

import { Suspense, useState } from 'react'
import Link from 'next/link'
import { useRouter, useSearchParams } from 'next/navigation'
import { login, notifyAuthChanged } from '@/lib/auth-client'

export default function LoginPage() {
  return (
    <Suspense fallback={<div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', minHeight: '70vh' }}>加载中…</div>}>
      <LoginForm />
    </Suspense>
  )
}

/** 只允许站内相对路径跳转，防止开放重定向 */
function safeNext(v: string | null) {
  return v && v.startsWith('/') && !v.startsWith('//') ? v : '/'
}

function LoginForm() {
  const router = useRouter()
  const searchParams = useSearchParams()
  const next = safeNext(searchParams.get('next'))
  const verified = searchParams.get('verified') === '1'

  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [unverified, setUnverified] = useState(false)

  async function handleEmailLogin(e: React.FormEvent) {
    e.preventDefault()
    setLoading(true); setError(''); setUnverified(false)
    try {
      await login(email, password)
      notifyAuthChanged()
      router.push(next)
      router.refresh()
    } catch (err) {
      setError((err as Error).message)
      setUnverified((err as { status?: number }).status === 403)
      setLoading(false)
    }
  }

  return (
    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', minHeight: '70vh' }}>
      <div className="card card-body" style={{ width: '100%', maxWidth: 400 }}>
        <h1 style={{ fontSize: 20, fontWeight: 700, marginBottom: 24 }}>登录</h1>
        {verified && (
          <p style={{ fontSize: 12, color: 'var(--up)', marginBottom: 14 }}>邮箱验证成功，请登录。</p>
        )}

        <form onSubmit={handleEmailLogin} style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          <div>
            <label style={{ fontSize: 12, color: 'var(--text-mute)', display: 'block', marginBottom: 6 }}>邮箱</label>
            <input
              type="email" value={email} onChange={e => setEmail(e.target.value)} required autoComplete="email"
              style={inputStyle} placeholder="your@email.com"
            />
          </div>
          <div>
            <label style={{ fontSize: 12, color: 'var(--text-mute)', display: 'block', marginBottom: 6 }}>密码</label>
            <input
              type="password" value={password} onChange={e => setPassword(e.target.value)} required autoComplete="current-password"
              style={inputStyle} placeholder="••••••••"
            />
          </div>
          {error && <p style={{ fontSize: 12, color: 'var(--down)' }}>{error}</p>}
          {unverified && (
            <Link href={`/check-email?email=${encodeURIComponent(email)}`} style={{ fontSize: 12, color: 'var(--accent)' }}>
              没收到验证邮件？重新发送 →
            </Link>
          )}
          <button type="submit" disabled={loading} className="btn btn-primary" style={{ height: 38, fontSize: 14, marginTop: 4 }}>
            {loading ? '登录中...' : '登录'}
          </button>
        </form>

        <div style={{ marginTop: 20, display: 'flex', justifyContent: 'flex-end', fontSize: 12, color: 'var(--text-mute)' }}>
          <span>没有账号？<Link href="/signup" style={{ color: 'var(--accent)' }}>注册</Link></span>
        </div>
      </div>
    </div>
  )
}

const inputStyle: React.CSSProperties = {
  width: '100%', height: 38, padding: '0 12px', borderRadius: 4,
  background: 'var(--surface-2)', border: '1px solid var(--border)',
  color: 'var(--text)', fontSize: 13, outline: 'none',
}
