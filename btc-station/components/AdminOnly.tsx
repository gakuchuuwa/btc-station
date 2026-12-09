'use client'

import { useEffect, useState } from 'react'
import { usePathname, useRouter } from 'next/navigation'
import { getMe } from '@/lib/auth-client'

/** 站长页面闸门：未登录去登录页；已登录但非管理员回首页。 */
export default function AdminOnly({ children }: { children: React.ReactNode }) {
  const router = useRouter()
  const pathname = usePathname()
  const [ok, setOk] = useState(false)

  useEffect(() => {
    let alive = true
    getMe().then(u => {
      if (!alive) return
      if (!u) {
        router.replace(`/login?next=${encodeURIComponent(pathname || '/')}`)
        return
      }
      if (!u.is_admin) {
        router.replace('/')
        return
      }
      setOk(true)
    })
    return () => { alive = false }
  }, [router, pathname])

  if (!ok) {
    return (
      <div style={{ padding: 40, textAlign: 'center', color: 'var(--text-mute)', fontSize: 13 }}>
        正在校验权限…
      </div>
    )
  }
  return <>{children}</>
}
