/** 后端需要登录的接口统一带上 Supabase access token。 */
export async function authHeaders(json = true): Promise<Record<string, string>> {
  const { createClient } = await import("@/lib/supabase/client");
  const sb = createClient();
  const { data } = await sb.auth.getSession();
  const token = data.session?.access_token ?? "";
  const h: Record<string, string> = { Authorization: `Bearer ${token}` };
  if (json) h["Content-Type"] = "application/json";
  return h;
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
