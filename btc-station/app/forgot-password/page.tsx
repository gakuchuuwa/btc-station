import Link from 'next/link'

/** 自有账号体系第一步尚未包含"找回密码"，先给出说明，避免继续走旧的 Supabase 流程。 */
export default function PasswordResetNotice() {
  return (
    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', minHeight: '70vh' }}>
      <div className="card card-body" style={{ width: '100%', maxWidth: 400, textAlign: 'center' }}>
        <h2 style={{ fontSize: 18, fontWeight: 700, marginBottom: 12 }}>找回密码</h2>
        <p style={{ color: 'var(--text-mute)', fontSize: 13, lineHeight: 1.7 }}>
          自助重置密码功能即将开放。目前如忘记密码，请联系管理员协助重置。
        </p>
        <Link href="/login" style={{ display: 'block', marginTop: 20, color: 'var(--accent)', fontSize: 13 }}>
          返回登录 →
        </Link>
      </div>
    </div>
  )
}
