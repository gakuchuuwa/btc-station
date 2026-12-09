import { NextRequest, NextResponse } from 'next/server'

// 站长工具页也要求先登录；是否管理员由页面里的 AdminOnly 再校验
const PROTECTED_ROUTES = ['/account', '/strategies', '/strategy', '/chart', '/report', '/pattern-report']
// 与后端 AUTH_COOKIE_NAME 保持一致（默认 ql_session）
const SESSION_COOKIE = process.env.NEXT_PUBLIC_AUTH_COOKIE_NAME || 'ql_session'

/**
 * 只做"有没有会话 Cookie"的快速判断，用来把未登录用户引到登录页。
 * 会话是否真的有效由后端每个接口自己校验（Cookie 是 HttpOnly 不透明令牌，这里无法也无需验证）。
 */
export function middleware(req: NextRequest) {
  const pathname = req.nextUrl.pathname
  const isProtected = PROTECTED_ROUTES.some(route => pathname.startsWith(route))
  if (isProtected && !req.cookies.get(SESSION_COOKIE)?.value) {
    const loginUrl = new URL('/login', req.url)
    loginUrl.searchParams.set('next', pathname)
    return NextResponse.redirect(loginUrl)
  }
  return NextResponse.next()
}

export const config = {
  matcher: ['/((?!_next/static|_next/image|favicon.ico|api/).*)'],
}
