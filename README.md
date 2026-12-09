# BTC Station

> **线上：** [https://quant-lab.org](https://quant-lab.org)

**只做比特币的中文 AI 量化策略工作台（收费网站）。** 客户注册登录后，用中文对 AI 说出交易想法，AI 把它变成可回测的策略，后端用 VectorBT 从第一根 K 线（2019-12-16）完整回测，给出指标、资金曲线、K 线买卖点和中文解读报告。客户可以保存、继续修改、下载自己的策略。

**收费方式：** 功能全部开放，只按 AI 用量收费（人民币预付余额，上游成本 × 汇率 × 2，单次充值最低 70 元；客户可选 Claude Opus 5.5 / Sonnet 5.5 / Haiku 5.5）。回测、保存、下载不收费，但有每日次数上限。

**不做：** 市场预测、买卖建议、信号推送、收益承诺、山寨币。

> 项目规则以根目录 `AGENTS.md` 为唯一真源；本文件只做概况说明，两者冲突时以 `AGENTS.md` 为准。

---

## 客户能用的页面

| 页面 | 路径 | 作用 |
| ---- | ---- | ---- |
| AI 工作台（首页） | `/` | 左侧 K 线 + 底部回测结果（概览 / 交易明细），右侧 AI 对话；保存策略、AI 中文解读、下载 Excel 报告、送去蒙特卡洛 |
| 我的策略 | `/strategies/my` | 已保存策略列表：打开、重命名、下载参数 / 代码、删除 |
| 蒙特卡洛 | `/monte-carlo` | 对回测交易清单做打乱重抽样，看回撤和破产概率分布 |
| 账户 | `/account` | 余额、用量、修改密码 |
| 登录注册 | `/login` `/signup` `/verify-email` `/forgot-password` | 自有账号体系，必须先验证邮箱 |

**AI 能写什么策略：** 只能填通用模板 `backend/strategies/GenericTemplate.py` 的参数（均线交叉 / 通道突破 / RSI / 布林带入场，可选趋势过滤，ATR 止损 / 追踪止损 / R 倍数止盈，按当前权益的单笔风险% 算仓位）。AI 不写代码，客户回测接口也只收参数。

## 只给站长用的页面（需管理员账号）

`/strategy`（Python 策略编辑器 + 调参）、`/chart`、`/report`（调参稳健性）、`/pattern-report`（形态归因）、`/market`（行情看板）。它们调用的接收代码的接口和站长策略源码接口都只对 `ADMIN_EMAILS` 里的账号开放。站长自己的实盘策略绝不能出现在客户能接触到的地方。

其余目录（`analysis`、`backtest`、`hyperopt`、`live`、`strategies/*` 旧页面）是遗留代码，不要围绕它们加功能。

---

## 技术栈

| 层 | 技术 |
| ---- | ---- |
| 前端 | Next.js + React + TypeScript |
| 样式 | Tailwind CSS + 项目全局 CSS |
| 图表 | Lightweight Charts + Plotly/Canvas |
| 后端 | FastAPI + Uvicorn |
| 回测 | VectorBT + Pandas |
| 数据源 | OKX 公共 API / 本地缓存 |
| 存储 | sqlite：账号库 `backend/auth_data/auth.sqlite3`、计费账本与充值订单 `backend/auth_data/ledger_cny.sqlite3`；客户策略存 `backend/user_projects/<用户ID>/strategies/`（均不进 git） |
| 稳健性 | `btc-station/lib/robustness.ts` |

---

## 生产环境怎么跑（2026-11-17 起）

本机既当开发机也当生产后端。线上 `quant-lab.org` 的后端请求由 Cloudflare 隧道转回这台电脑：

```
浏览器 → quant-lab.org (Vercel) /py-api/*
      → Cloudflare 边缘 → 隧道 btc-backend
      → 本机 127.0.0.1:8000 (uvicorn)
```

- 后端公网地址：`https://api.quant-lab.org`
- 常驻方式：登录启动项 → `scripts/daemon.ps1` → 起 uvicorn + cloudflared，挂掉自动重启
- 日志：`logs/daemon.log`、`logs/backend.err.log`、`logs/tunnel.err.log`

**原来跑在 Railway，2026-11-17 停用**（免费额度耗尽）。完整架构与排查顺序见 `AGENTS.md` 的「后端部署（生产环境）」章节。

⚠️ 电脑关机、睡眠或未登录，线上后端就不可用；改完后端代码要重启后端进程，守护不会自动热加载。

---

## 唯一正确运行方式

必须同时启动后端和前端。不要只启动其中一个。

### 1. 启动后端

```powershell
cd "C:\Users\GAKU\Desktop\BTC Tradingview assistant\backend"
.\venv\Scripts\Activate.ps1
uvicorn main:app --host 0.0.0.0 --port 8000
```

### 2. 启动前端

新开一个终端：

```powershell
cd "C:\Users\GAKU\Desktop\BTC Tradingview assistant\btc-station"
npm run dev
```

### 3. 验证端口

```powershell
netstat -ano | Select-String ":8000"
netstat -ano | Select-String ":3000"
```

### 4. 后端健康检查

```powershell
curl http://localhost:8000/api/ftmo/defaults
```

### 5. 访问

```text
http://localhost:3000
```

---

## 唯一请求路径

前端访问 Python 后端只能走 `/py-api/`。

```text
浏览器
  └─ fetch('/py-api/api/xxx')
       └─ Next.js rewrite
            └─ http://localhost:8000/api/xxx
                 └─ FastAPI
```

规则：

- 所有前端到 FastAPI 的请求必须使用 `/py-api/` 前缀
- 禁止在前端写死 `http://localhost:8000`
- 禁止使用 `window.location.hostname` 判断本地/生产环境
- 禁止维护两套路由
- 如果 `/py-api/` 超时或失败，应该修代理、后端或任务设计，不要绕过代理

正确示例：

```ts
await fetch('/py-api/api/backtest/dynamic', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(payload),
})
```

错误示例：

```ts
// 禁止
const url = window.location.hostname === 'localhost'
  ? 'http://localhost:8000/api/optimize'
  : '/py-api/api/optimize'
```

---

## 核心 API

后端入口：`backend/main.py`

| API | 用途 |
| ---- | ---- |
客户接口（需登录）：

| API | 用途 |
| ---- | ---- |
| `POST /api/auth/*` | 注册、验证邮箱、登录、注销、改密码 |
| `POST /api/ai/strategy-chat` | AI 对话生成策略参数（SSE，按用量扣费） |
| `POST /api/ai/backtest` | 按参数回测（只收参数，不收代码） |
| `POST /api/ai/report` | AI 中文解读回测报告（SSE，按用量扣费） |
| `GET/POST/PUT/DELETE /api/ai/strategies` | 我的策略：保存、列表、读取、改名、删除、下载 |
| `GET /api/billing/balance` | 余额 |
| `GET /api/candles/{timeframe}` | 本地缓存 K 线 |
| `GET /api/backtest/dynamic/xlsx/{token}` | 下载回测 Excel |

管理员接口（`ADMIN_EMAILS`）：

| API | 用途 |
| ---- | ---- |
| `GET /api/templates`、`GET /api/templates/{id}/code` | 站长内置策略列表与源码 |
| `POST /api/backtest/dynamic` | 执行任意策略代码回测 |
| `GET /api/backtest/dynamic/csv/{token}` | 下载回测 CSV |
| `GET /api/backtest/dynamic/xlsx/{token}` | 下载回测 XLSX |
| `POST /api/optimize` | 参数优化 |
| `GET /api/optimize/export-csv` | 下载优化 CSV |

---

## 关键文件

### 前端

| 文件 | 说明 |
| ---- | ---- |
| `btc-station/app/(main)/page.tsx` | 首页（挂载 AI 工作台） |
| `btc-station/components/Workbench.tsx` | AI 工作台：对话、回测、保存、下载 |
| `btc-station/app/strategies/my/page.tsx` | 我的策略 |
| `btc-station/app/strategy/page.tsx` | 策略工作台 |
| `btc-station/app/report/page.tsx` | 稳健性报告 |
| `btc-station/components/Header.tsx` | 顶部导航 |
| `btc-station/components/MiniChart.tsx` | 策略页 K 线图 |
| `btc-station/components/StrategyTesterPanel.tsx` | 回测/资金曲线/交易/优化/导出面板 |
| `btc-station/lib/robustness.ts` | 稳健性分析核心算法 |
| `btc-station/next.config.js` | `/py-api/*` rewrite |

### 后端

| 文件 | 说明 |
| ---- | ---- |
| `backend/main.py` | FastAPI 入口和核心 API |
| `backend/dynamic_runner.py` | 动态执行用户策略代码 |
| `backend/data_feeder.py` | OKX 数据获取和缓存 |
| `backend/xlsx_exporter.py` | 回测结果导出 XLSX |
| `backend/csv_converter.py` | 结果转 TradingView 兼容 CSV |
| `backend/strategies/` | 策略模板源码（`GenericTemplate.py` 给客户 AI 用；其余是站长私有） |
| `backend/ai_strategy.py` | AI 对话、AI 回测、AI 报告 |
| `backend/strategy_template.py` | AI 可填参数的严格校验与代码渲染 |
| `backend/my_strategies.py` | 客户策略保存与下载 |
| `backend/ledger.py` / `ledger_admin.py` | 计费账本 / 手动充值命令 |
| `backend/auth_api.py` | 账号体系 |

---

## 开发规矩

### 产品边界

- 只做 BTC
- 不做市场预测——不添加"当前牛市/熊市/震荡市识别"、"买入建议"、"做多概率"等任何形式的伪确定性功能
- 不做信号推送
- 不承诺收益
- 不引入多币种资产管理
- 不把首页做成营销落地页，首页必须是可用的 BTC 工具入口
- 产品定位与页面范围以 `AGENTS.md`「项目是做什么的」为准；新增主功能或修改导航前先核对该处

### 架构边界

- **前后端通信只走 `/py-api/`**：禁止前端写死 `http://localhost:8000`，禁止 `window.location.hostname === 'localhost'` 分支判断
- **策略源码唯一来源是 `backend/strategies/*.py`**：不要在前端或后端再维护内嵌字符串副本
- **不引入复杂任务系统**：Celery、Redis、Docker 调度、WebSocket 任务流等，除非先完成正式架构升级
- **历史目录视为遗留代码**：`analysis`、`chart`、`backtest`、`hyperopt`、`live` 等不在 README 主架构里的目录，不要继续围绕它们加功能

### 回测边界

- 回测主线使用 VectorBT + Pandas
- 用户策略通过 `execute(df, parameters)` 执行
- 前端只负责展示，不在前端计算策略指标（MA / RSI / MACD 等指标由后端策略执行后返回）
- 买卖点、指标线、资金曲线、交易明细应由后端结果驱动

### 参数优化边界

- 回测和稳健性分析是两个不同性质的功能，分页面承载，不要为了"方便"塞到同一页
  - **回测**回答：这个策略和这组参数在历史上跑出来什么结果？
  - **稳健性分析**回答：这组参数是真的好，还是只是过拟合孤峰？
- 优化结果通过 `localStorage` 在页面间传递
- CSV 兼容 TradingView / TV Assistant / Quant Lab 工作流

### UI 边界

- 各页面要清晰分工
- 不要把稳健性分析功能塞回回测页
- 不要把站长自用工具（代码编辑器、调参、形态归因）放进客户页面
- 不要为了展示效果添加虚假的收益、信号或预测


## 免责声明

本项目仅供量化技术研究与学习使用，不构成投资建议。任何基于本系统的真实资金交易，风险由使用者自行承担。
