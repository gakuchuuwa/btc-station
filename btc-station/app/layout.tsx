import type { Metadata } from 'next'
import { Space_Grotesk, JetBrains_Mono } from 'next/font/google'
import './globals.css'
import Header from '@/components/Header'
import Footer from '@/components/Footer'

const spaceGrotesk = Space_Grotesk({ subsets: ['latin'], variable: '--font-space' })
const jetbrainsMono = JetBrains_Mono({ subsets: ['latin'], variable: '--font-mono' })

export const metadata: Metadata = {
  title: 'BTC Station — 用 Claude 写比特币量化策略',
  description: '用中文对 Claude 说出你的交易想法，自动生成策略，并在 2019 年至今的 BTC 历史 K 线上回测。不收月费，按 AI 实际用量以人民币计费。仅供量化研究，不提供投资建议。',
}

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-CN" className={`${spaceGrotesk.variable} ${jetbrainsMono.variable}`}>
      <head>
        <meta name="google-site-verification" content="7VNb-yIXvf8AtJpt_oaVVocyxd_fusq61tSzuNzT2cw" />
      </head>
      <body>
        {children}
      </body>
    </html>
  )
}
