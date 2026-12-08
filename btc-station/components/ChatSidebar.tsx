"use client";

/**
 * ChatSidebar — AI 策略助手（服务器端 Claude，按量计费，不再需要用户自己的 API Key）。
 * - POST /py-api/api/ai/strategy-chat（SSE），需要登录。
 * - AI 只调整 Pattern 4H 模板参数；后端校验 → 渲染代码 → 沙箱自动回测，失败自动修正最多 2 次。
 * - 传入 onFillCode / onFillAndRun 时显示"填入编辑器""填入并回测"按钮。
 */

import { useState, useEffect, useRef, useCallback } from "react";
import dynamic from "next/dynamic";
import { authHeaders, describeHttpError } from "@/lib/auth-headers";

// react-markdown is a large ESM package — load client-side only
const ReactMarkdown = dynamic(() => import("react-markdown"), { ssr: false });

const BASE = "/py-api/api";

export type AiTimeframe = "15m" | "1h" | "4h" | "1d";

// ── Types ─────────────────────────────────────────────────────────────────────

interface StrategyResult {
  code: string;
  timeframe: AiTimeframe;
  metrics?: Record<string, number | null>;
}

interface Message {
  role: "user" | "assistant";
  content: string;
  streaming?: boolean;
  strategy?: StrategyResult;
}

interface Props {
  /** 兼容旧调用：编辑器当前代码（AI 只调模板参数，不读取自由代码） */
  codeContext?: string;
  /** 当前图表周期，作为 AI 的默认周期 */
  timeframe?: AiTimeframe;
  onFillCode?: (code: string, timeframe: AiTimeframe) => void;
  onFillAndRun?: (code: string, timeframe: AiTimeframe) => void;
}

const METRIC_LABELS: [string, string, string][] = [
  ["total_return_pct", "总收益", "%"],
  ["max_drawdown_pct", "最大回撤", "%"],
  ["win_rate_pct", "胜率", "%"],
  ["total_trades", "交易数", ""],
  ["profit_factor", "盈亏比", ""],
];

function fmt(v: number | null | undefined, unit: string) {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return unit === "%" ? `${v.toFixed(2)}%` : (Number.isInteger(v) ? String(v) : v.toFixed(2));
}

// ── Message bubble ────────────────────────────────────────────────────────────

function Bubble({ msg }: { msg: Message }) {
  const isUser = msg.role === "user";
  return (
    <div style={{
      display: "flex",
      flexDirection: "column",
      alignItems: isUser ? "flex-end" : "flex-start",
      gap: 2,
    }}>
      <div style={{
        maxWidth: "90%",
        padding: "8px 11px",
        borderRadius: isUser ? "12px 12px 2px 12px" : "2px 12px 12px 12px",
        fontSize: 12,
        lineHeight: 1.65,
        background: isUser ? "var(--primary)" : "var(--bg)",
        color: isUser ? "#fff" : "var(--text)",
        border: isUser ? "none" : "1px solid var(--border)",
        wordBreak: "break-word",
      }}>
        {isUser ? (
          <span style={{ whiteSpace: "pre-wrap" }}>{msg.content}</span>
        ) : (
          <div className="ai-markdown">
            <ReactMarkdown>{msg.content + (msg.streaming ? "▌" : "")}</ReactMarkdown>
          </div>
        )}
      </div>
    </div>
  );
}

// ── Main Component ────────────────────────────────────────────────────────────

export default function ChatSidebar({ timeframe = "4h", onFillCode, onFillAndRun }: Props) {
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput]       = useState("");
  const [streaming, setStreaming] = useState(false);
  const [status, setStatus]     = useState("");
  const [error, setError]       = useState("");
  const scrollRef = useRef<HTMLDivElement>(null);
  const abortRef  = useRef<AbortController | null>(null);

  useEffect(() => {
    if (scrollRef.current) scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
  }, [messages, status]);

  const patchLast = (fn: (m: Message) => Message) =>
    setMessages(prev => {
      const updated = [...prev];
      const last = updated[updated.length - 1];
      if (last?.role === "assistant") updated[updated.length - 1] = fn(last);
      return updated;
    });

  const sendMessage = useCallback(async (text: string) => {
    if (!text.trim() || streaming) return;
    setError("");
    setStatus("");
    const history = messages.filter(m => m.content).map(m => ({ role: m.role, content: m.content }));
    const apiMessages = [...history, { role: "user" as const, content: text }];
    setMessages(prev => [...prev, { role: "user", content: text }, { role: "assistant", content: "", streaming: true }]);
    setInput("");
    setStreaming(true);

    try {
      abortRef.current = new AbortController();
      const res = await fetch(`${BASE}/ai/strategy-chat`, {
        method: "POST",
        headers: await authHeaders(),
        body: JSON.stringify({ messages: apiMessages.slice(-20), timeframe, auto_backtest: true }),
        signal: abortRef.current.signal,
      });
      if (!res.ok || !res.body) {
        let body: unknown = null;
        try { body = await res.json(); } catch { /* ignore */ }
        throw new Error(describeHttpError(res.status, body));
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let finished = false;
      while (!finished) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop() ?? "";
        for (const line of lines) {
          if (!line.startsWith("data: ")) continue;
          const data = line.slice(6).trim();
          if (data === "[DONE]") { finished = true; break; }
          let ev: Record<string, unknown>;
          try { ev = JSON.parse(data); } catch { continue; }
          switch (ev.type) {
            case "status":
            case "repair":
              setStatus(String(ev.type === "repair" ? `自动修正中：${ev.reason ?? ""}` : ev.text ?? ""));
              break;
            case "strategy":
              patchLast(m => ({
                ...m,
                content: String(ev.reply ?? ""),
                strategy: ev.action === "fill_template"
                  ? { code: String(ev.code ?? ""), timeframe: (ev.timeframe as AiTimeframe) ?? timeframe }
                  : undefined,
              }));
              break;
            case "backtest":
              patchLast(m => m.strategy ? { ...m, strategy: { ...m.strategy, metrics: ev.metrics as Record<string, number | null> } } : m);
              setStatus("");
              break;
            case "fallback":
              patchLast(m => ({ ...m, content: (m.content ? m.content + "\n\n" : "") + String(ev.message ?? "") }));
              break;
            case "error":
              setError(String(ev.message ?? "AI 服务出错"));
              break;
            default:
              break;
          }
        }
      }
    } catch (e: unknown) {
      if ((e as Error).name !== "AbortError") setError((e as Error).message ?? "连接失败");
    } finally {
      setMessages(prev => {
        const updated = [...prev];
        const last = updated[updated.length - 1];
        if (last?.role === "assistant" && !last.content && !last.strategy) return updated.slice(0, -1);
        if (last?.streaming) updated[updated.length - 1] = { ...last, streaming: false };
        return updated;
      });
      setStatus("");
      setStreaming(false);
      abortRef.current = null;
    }
  }, [messages, streaming, timeframe]);

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage(input);
    }
  }

  const btn = (primary: boolean): React.CSSProperties => ({
    flex: 1, padding: "4px 0", borderRadius: 5, fontSize: 11, fontWeight: 600, cursor: "pointer",
    background: primary ? "var(--primary)" : "transparent", color: primary ? "#fff" : "var(--text)",
    border: primary ? "none" : "1px solid var(--border)",
  });

  return (
    <div style={{ height: "100%", display: "flex", flexDirection: "column", background: "var(--bg-elev)" }}>
      <SidebarHeader title="AI 策略助手" onClear={streaming ? undefined : () => setMessages([])} />

      <div ref={scrollRef} style={{ flex: 1, overflowY: "auto", padding: "12px 10px", display: "flex", flexDirection: "column", gap: 8 }}>
        {messages.length === 0 && (
          <div style={{ color: "var(--text-mute)", fontSize: 11, textAlign: "center", marginTop: 24, lineHeight: 1.8 }}>
            用一句话描述你想要的调整，AI 会改 Pattern 4H 模板参数并自动回测。<br />
            例如：<br />
            · 只做多，风险降到 2%<br />
            · 关闭加仓，追踪止损放宽一些<br />
            · 换成 1h 周期试试<br />
            <br />
            需要登录；按实际用量从余额扣费。
          </div>
        )}
        {messages.map((msg, i) => (
          <div key={i} style={{ display: "flex", flexDirection: "column", gap: 4 }}>
            <Bubble msg={msg} />
            {msg.strategy && (
              <div style={{ border: "1px solid var(--border)", borderRadius: 8, padding: "8px 10px", background: "var(--bg)", fontSize: 11, display: "flex", flexDirection: "column", gap: 6 }}>
                <div style={{ color: "var(--text-mute)" }}>模板策略 · {msg.strategy.timeframe}</div>
                {msg.strategy.metrics && (
                  <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "2px 8px" }}>
                    {METRIC_LABELS.map(([k, label, unit]) => (
                      <div key={k} style={{ display: "flex", justifyContent: "space-between" }}>
                        <span style={{ color: "var(--text-mute)" }}>{label}</span>
                        <span style={{ color: "var(--text)", fontFamily: "monospace" }}>{fmt(msg.strategy!.metrics![k], unit)}</span>
                      </div>
                    ))}
                  </div>
                )}
                {(onFillCode || onFillAndRun) && (
                  <div style={{ display: "flex", gap: 6 }}>
                    {onFillCode && <button style={btn(false)} onClick={() => onFillCode(msg.strategy!.code, msg.strategy!.timeframe)}>填入编辑器</button>}
                    {onFillAndRun && <button style={btn(true)} onClick={() => onFillAndRun(msg.strategy!.code, msg.strategy!.timeframe)}>填入并回测</button>}
                  </div>
                )}
              </div>
            )}
          </div>
        ))}
        {status && <div style={{ color: "var(--text-mute)", fontSize: 11 }}>{status}</div>}
      </div>

      {error && (
        <div style={{ margin: "0 10px 6px", padding: "6px 10px", borderRadius: 6, background: "rgba(255,77,79,0.1)", border: "1px solid rgba(255,77,79,0.3)", color: "#ff4d4f", fontSize: 11 }}>
          {error}
        </div>
      )}

      <div style={{ padding: "8px 10px 10px", borderTop: "1px solid var(--border)", display: "flex", flexDirection: "column", gap: 6 }}>
        <textarea
          value={input}
          onChange={e => setInput(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder="描述你想要的策略调整… (Enter 发送, Shift+Enter 换行)"
          disabled={streaming}
          maxLength={4000}
          rows={3}
          style={{
            resize: "none", padding: "7px 10px", borderRadius: 6, border: "1px solid var(--border)",
            background: "var(--bg)", color: "var(--text)", fontSize: 12, lineHeight: 1.5, outline: "none",
            fontFamily: "inherit", width: "100%", boxSizing: "border-box",
          }}
        />
        <div style={{ display: "flex", gap: 6 }}>
          <button
            onClick={() => sendMessage(input)}
            disabled={!input.trim() || streaming}
            style={{
              flex: 1, padding: "6px 0", borderRadius: 6, fontSize: 12, fontWeight: 600,
              background: "var(--primary)", color: "#fff", border: "none",
              cursor: (!input.trim() || streaming) ? "not-allowed" : "pointer",
              opacity: (!input.trim() || streaming) ? 0.5 : 1,
            }}
          >
            {streaming ? "生成中…" : "发送"}
          </button>
          {streaming && (
            <button
              onClick={() => abortRef.current?.abort()}
              style={{ padding: "6px 10px", borderRadius: 6, fontSize: 12, background: "rgba(255,77,79,0.15)", border: "1px solid rgba(255,77,79,0.4)", color: "#ff4d4f", cursor: "pointer" }}
            >
              停止
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

// ── Header ────────────────────────────────────────────────────────────────────

function SidebarHeader({ title, onClear }: { title: string; onClear?: () => void }) {
  return (
    <div style={{ padding: "10px 12px", borderBottom: "1px solid var(--border)", display: "flex", alignItems: "center", gap: 8, flexShrink: 0 }}>
      <span style={{ fontSize: 13, fontWeight: 600, color: "var(--text)", flex: 1 }}>🤖 {title}</span>
      {onClear && (
        <button
          onClick={onClear}
          title="清空对话"
          style={{ background: "none", border: "none", color: "var(--text-mute)", cursor: "pointer", fontSize: 11, padding: "2px 4px" }}
        >
          清空
        </button>
      )}
    </div>
  );
}
