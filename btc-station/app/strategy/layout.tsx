import type { Metadata } from 'next'
import Header from '@/components/Header'
import AdminOnly from '@/components/AdminOnly'

export const metadata: Metadata = {
  title: '量化策略编辑器 | BTC Station',
  description: 'Python 策略在线编写，内置 VectorBT 执行引擎，供站长调试自有策略。',
}

export default function StrategyLayout({ children }: { children: React.ReactNode }) {
  return (
    <>
      <Header />
      <main><AdminOnly>{children}</AdminOnly></main>
    </>
  )
}
