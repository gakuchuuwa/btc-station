'use client'

import { useEffect, useRef, useState } from 'react'
import Link from 'next/link'
import { useRouter } from 'next/navigation'
import { verifyEmail } from '@/lib/auth-client'

/** 邮件里的链接形如 /verify-email#token=xxx（令牌在 # 片段里，不会进服务器日志） */
export default function VerifyEmailPage() {
  const router = useRouter()
  const [state, setState] = useState<'working' | 'ok' | 'error'>('working')
  const [msg, setMsg] = useState('')
  const started = useRef(false)

  useEffect(() => {
    if (started.current) return
    started.current = true
    const hash = new URLSearchParams(window.location.hash.slice(1))
    const token = hash.get('token') ?? new URLSearchParams(window.location.search).get('token') ?? ''
    // 立刻从地址栏抹掉令牌
    window.history.replaceState(null, '', '/verify-email')
    if (!token) { setState('error'); setMsg('链接不完整，请重新打开邮件中的链接'); return }
    verifyEmail(token)
      .then(() => {
        setState('ok')
        setTimeout(() => router.push('/login?verified=1'), 1500)
      })
      .catch(err => { setState('error'); setMsg((err as Error).message) })
  }, [router])

  return (
    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', minHeight: '70vh' }}>
      <div className="card card-body" style={{ width: '100%', maxWidth: 420, textAlign: 'center' }}>
        {state === 'working' && <p style={{ fontSize: 14 }}>正在验证邮箱…</p>}
        {state === 'ok' && (
          <>
            <div style={{ fontSize: 40, marginBottom: 12 }}>✅</div>
            <p style={{ fontSize: 14 }}>邮箱验证成功，正在跳转到登录页…</p>
          </>
        )}
        {state === 'error' && (
          <>
            <div style={{ fontSize: 40, marginBottom: 12 }}>⚠️</div>
            <p style={{ fontSize: 14, color: 'var(--down)' }}>{msg}</p>
            <Link href="/check-email" style={{ display: 'block', marginTop: 16, color: 'var(--accent)', fontSize: 13 }}>
              重新发送验证邮件 →
            </Link>
          </>
        )}
      </div>
    </div>
  )
}
