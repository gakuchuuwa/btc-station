import type { Metadata } from 'next'

export const metadata: Metadata = {
  title: 'BTC Station — 比特币量化策略工作台',
  description: '使用 Claude 用中文描述比特币交易策略，基于 2019-12-16 至今真实历史 K 线自动回测并生成诊断报告。',
}

export default function MainLayout({ children }: { children: React.ReactNode }) {
  return <>{children}</>
}
