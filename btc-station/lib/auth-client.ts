/**
 * 自有账号体系的前端调用（后端 /api/auth/*）。
 * 会话放在 HttpOnly Cookie（ql_session）里，前端 JS 读不到也不需要读；同源 /py-api 请求会自动带上。
 */
const BASE = '/py-api/api/auth'

export interface AuthUser {
  id: string
  email: string
  email_verified?: boolean
  created_at?: number | null
  is_admin?: boolean
}

async function post(path: string, body?: unknown) {
  const r = await fetch(`${BASE}${path}`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  let data: { detail?: unknown; message?: string } = {}
  try { data = await r.json() } catch { /* 空响应 */ }
  if (!r.ok) {
    const d = data?.detail
    const msg = typeof d === 'string' ? d
      : Array.isArray(d) ? '输入格式不正确'
      : r.status === 429 ? '操作过于频繁，请稍后再试' : `请求失败 (${r.status})`
    throw Object.assign(new Error(msg), { status: r.status })
  }
  return data
}

export const signup = (email: string, password: string) => post('/signup', { email, password })
export const login = (email: string, password: string) => post('/login', { email, password })
export const logout = () => post('/logout')
export const logoutAll = () => post('/logout-all')
export const verifyEmail = (token: string) => post('/verify', { token })
export const resendVerification = (email: string) => post('/resend-verification', { email })
export const changePassword = (current_password: string, new_password: string) =>
  post('/change-password', { current_password, new_password })

/** 当前登录用户；未登录返回 null。 */
export async function getMe(): Promise<AuthUser | null> {
  try {
    const r = await fetch(`${BASE}/me`, { credentials: 'same-origin', cache: 'no-store' })
    return r.ok ? await r.json() : null
  } catch {
    return null
  }
}

/** 与后端 auth_security.py 保持一致的密码规则 */
export const PASSWORD_MIN = 10
export const PASSWORD_MAX = 128

/** 通知页面头部等组件刷新登录状态 */
export function notifyAuthChanged() {
  if (typeof window !== 'undefined') window.dispatchEvent(new Event('auth-changed'))
}
