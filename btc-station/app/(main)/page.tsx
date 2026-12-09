import { Suspense } from 'react'
import Workbench from '@/components/Workbench'

export default function HomePage() {
  return (
    <Suspense
      fallback={
        <div
          style={{
            minHeight: '100dvh',
            background: '#090c11',
            color: '#94a3b8',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            fontSize: 13,
          }}
        >
          正在加载工作台…
        </div>
      }
    >
      <Workbench />
    </Suspense>
  )
}
