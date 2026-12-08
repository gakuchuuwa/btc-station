'use client'

import { Suspense, useState } from 'react'
import Link from 'next/link'
import { useSearchParams } from 'next/navigation'
import { resendVerification } from '@/lib/auth-client'

export default function CheckEmailPage() {
  return (
    <Suspense fallback={null}>
      <CheckEmail />
    </Suspense>
  )
}

function CheckEmail() {
  const [email, setEmail] = useState(useSearchParams().get('email') ?? '')
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState(false)

  async function resend() {
    if (!email) return
    setBusy(true); setMsg('')
    try {
      const r = await resendVerification(email)
      setMsg(r.message ?? '如果该邮箱已注册且尚未验证，我们已重新发送验证邮件')
    } catch (err) {
      setMsg((err as Error).message)
    } finally { setBusy(false) }
  }

  return (
    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', minHeight: '70vh' }}>
      <div className="card card-body" style={{ width: '100%', maxWidth: 420, textAlign: 'center' }}>
        <div style={{ fontSize: 48, marginBottom: 16 }}>📧</div>
        <h2 style={{ fontSize: 18, fontWeight: 700, marginBottom: 12 }}>请检查邮箱</h2>
        <p style={{ color: 'var(--text-mute)', fontSize: 13, lineHeight: 1.7 }}>
          如果 {email ? <strong style={{ color: 'var(--text)' }}>{email}</strong> : '该邮箱'} 可以注册，我们已发送一封验证邮件。<br />
          请在 24 小时内点击邮件中的链接完成验证，然后登录。没看到的话请检查垃圾邮件箱。
        </p>
        <input
          type="email" value={email} onChange={e => setEmail(e.target.value)} placeholder="your@email.com"
          style={{ width: '100%', height: 34, marginTop: 18, padding: '0 10px', borderRadius: 4, background: 'var(--surface-2)', border: '1px solid var(--border)', color: 'var(--text)', fontSize: 13 }}
        />
        {email && (
          <button onClick={resend} disabled={busy} className="btn btn-ghost" style={{ marginTop: 10, height: 34, fontSize: 13 }}>
            {busy ? '发送中…' : '重新发送验证邮件'}
          </button>
        )}
        {msg && <p style={{ fontSize: 12, color: 'var(--text-mute)', marginTop: 10 }}>{msg}</p>}
        <Link href="/login" style={{ display: 'block', marginTop: 20, color: 'var(--accent)', fontSize: 13 }}>
          前往登录 →
        </Link>
      </div>
    </div>
  )
}
