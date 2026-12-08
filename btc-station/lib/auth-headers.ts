/**
 * 后端需要登录的接口：会话在 HttpOnly Cookie 里，同源 fetch('/py-api/...') 会自动携带，
 * 这里只负责 Content-Type。保留函数名，调用方不用改。
 */
export async function authHeaders(json = true): Promise<Record<string, string>> {
  return json ? { 'Content-Type': 'application/json' } : {}
}

/** 把后端错误（FastAPI detail 可能是字符串或校验数组）转成一句中文提示。 */
export function describeHttpError(status: number, body: unknown): string {
  if (status === 401) return "请先登录后再使用";
  if (status === 429) return typeof (body as { detail?: unknown })?.detail === "string"
    ? String((body as { detail: string }).detail) : "今日次数已达上限，请明天再试";
  const d = (body as { detail?: unknown })?.detail;
  if (typeof d === "string") return d;
  if (Array.isArray(d)) return d.map((x: { msg?: string }) => x?.msg ?? "").filter(Boolean).join("；") || `请求失败 (${status})`;
  return `请求失败 (${status})`;
}
