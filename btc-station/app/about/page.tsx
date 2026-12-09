import Link from 'next/link'
import type { Metadata } from 'next'

export const metadata: Metadata = {
  title: '关于 — BTC Station',
  description: 'BTC Station 是一款由独立开发者构建的量化回测与分析工作台，致力于让量化研究平民化。',
}

const sectionStyle: React.CSSProperties = { marginBottom: 28 }
const h2Style: React.CSSProperties = { fontSize: 16, fontWeight: 600, marginBottom: 10, color: 'var(--text)' }
const pStyle: React.CSSProperties = { color: 'var(--text-mute)', lineHeight: 1.8, fontSize: 13, marginBottom: 8 }

export default function AboutPage() {
  return (
    <div style={{ maxWidth: 680, margin: '0 auto', padding: '24px 0 60px' }}>
      <h1 style={{ fontSize: 24, fontWeight: 700, marginBottom: 8 }}>关于 BTC Station</h1>
      <p style={{ fontSize: 12, color: 'var(--text-dim)', marginBottom: 32 }}>最后更新：2026 年 12 月</p>

      <div style={sectionStyle}>
        <h2 style={h2Style}>项目初衷</h2>
        <p style={pStyle}>
          BTC Station (quant-lab.org) 是一个只研究比特币的 AI 量化策略工作台，由独立开发者构建。不需要会写代码：用中文把你的交易想法告诉 AI，它会生成可回测的策略，你可以继续对话调整，直到满意。
        </p>
      </div>

      <div style={sectionStyle}>
        <h2 style={h2Style}>核心功能</h2>
        <p style={pStyle}>
          每个策略都从 2019 年 12 月的第一根 K 线完整回测到今天，给出收益、回撤、胜率、资金曲线和 K 线买卖点，并可让 AI 用中文解读报告。策略可以保存、继续修改、下载。功能全部开放，只按 AI 实际用量收费。
        </p>
      </div>

      <div style={sectionStyle}>
        <h2 style={h2Style}>独立声明</h2>
        <p style={pStyle}>
          本平台是一个纯粹的技术基础设施。我们保持绝对中立，不提供任何投资建议，不售卖交易信号，不代客交易，也不要求用户连接交易所账户或钱包。回测结果只反映历史表现，不代表未来收益。
        </p>
        <p style={pStyle}>
          注：本站域名为 quant-lab.org，作为独立的技术工具运行，与网络上任何其他同名或类似名称的商业机构、理财专案均无任何关联。
        </p>
      </div>

      <div style={{ marginTop: 32 }}>
        <Link href="/" style={{
          padding: '8px 20px', borderRadius: 4, fontSize: 13, fontWeight: 500,
          border: '1px solid var(--border-hi)', color: 'var(--text)',
        }}>← 返回首页</Link>
      </div>
    </div>
  )
}
