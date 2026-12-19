# crypto-arb · 币圈中性策略看板

一个本机运行的网页看板：**看清楚"现货买入 + 永续做空"这类对冲策略，现在哪些币值得做、扣完成本能剩多少、费率靠不靠得住。**

数据来自币安（USDT / USDC 本位）、Hyperliquid、OKX 的公开行情接口，**不需要账户、不需要 API Key，不下单**。

> 本项目仅用于学习交流，不构成投资建议。页面上的净年化都是估算。

## 三个主 TAB、五个页面

| 主 TAB | 二级 TAB | 看什么 |
|---|---|---|
| **资金费率** | 资金费率机会 | 全市场每个币的实时费率、扣成本后的净年化、回本天数，以及"可做 / 小心 / 先等 / 不做"的结论和理由 |
| **资金费率** | 期现回放 | 用过去 30 天的真实行情，模拟 BTC / ETH 做一次期现，多久回本 |
| **跨所价差** | — | 币安 USDC 永续 × Hyperliquid 永续的资金费率差，以及 SQLite 历史持续性 |
| **LP 市场** | LP 收益真相 | 流动性池的手续费收益，扣掉无常损失、叠加对冲资金费后还剩多少 |
| **LP 市场** | LP 加对冲 | 同一个池子加了永续对冲后，涨跌行情下结果怎么变 |

## 先看这篇

**[使用手册](docs/使用手册.md)**：页面上每个数字、每个标记（划线"默认"、红色"薄"、"单一来源"、"尖峰"……）是什么意思，"结论"是怎么算出来的，以及一个完整的读数例子。

## 文档

| 篇目 | 内容 |
|---|---|
| [使用手册](docs/使用手册.md) | **先看这篇**：怎么打开、怎么读、各种状态的含义 |
| [00 环境搭建](docs/00_环境搭建.md) | venv、目录约定、代理、启动看板、密钥安全 |
| [06 LP 加对冲：钱从哪来、亏在哪](docs/06_LP加对冲_钱从哪来亏在哪.md) | 同一个池子、同样的波动，只改方向：对冲到底对冲掉了什么、留下了什么 |
| [07 期现回放：要拿多久才回本](docs/07_期现回放_要拿多久才回本.md) | 现货买 + 永续空，用过去 30 天真实日线和逐日资金费率回放 |

## 快速开始

本仓库是程序根目录下的 `src/`。推荐的本地结构：

```
crypto/              ← 程序根，自己建
├── src/             ← 把本仓库克隆到这里
├── .venv/
├── .env             ← 从 src/.env.example 复制过来填写
├── data/
└── logs/
```

```powershell
mkdir crypto; cd crypto
git clone https://github.com/milan161/crypto-arb.git src
python -m venv .venv
.venv\Scripts\activate
pip install -r src\requirements.txt
copy src\.env.example .env        # 打开 .env，填上自己的代理地址
cd src\frontend; npm install; cd ..\..    # 需要 Node.js LTS
```

**币安需要日本节点**：币安对部分地区的 IP 会返回 451（拒绝访问），请把代理切到日本节点。OKX 和 Hyperliquid 不受影响。

启动：

```powershell
python src\backend\app.py          # 窗口一：后端
cd src\frontend; npm run dev        # 窗口二：前端
```

浏览器打开 http://localhost:5185 。端口被占用时，改 `.env` 里的 `DASH_BACKEND_PORT` / `DASH_FRONTEND_PORT`。刚启动的一两分钟数据不全，等第二轮采样完成再看。

## 目录

```
src/
├── core/            config.py、funding.py（榜单与结论）、binance.py、hl.py、lp.py、lp_sim.py、basis_sim.py
├── backend/app.py   后端（FastAPI）：后台线程采数，接口只读缓存
├── frontend/        前端（Vue 3 + Naive UI + ECharts）
├── docs/            使用手册与学习笔记
├── requirements.txt
└── .env.example
```

`core/day01~05` 是早期的价差扫描学习脚本，已不属于看板的一部分，保留仅供参考。

## 几条纪律

1. API Key 永不开提币权限，密钥只放 `.env`，绝不提交。
2. 下单只在测试网做，实盘只用亏了也不心疼的小钱。
3. 只晒收益、不讲成本和风险的内容，一律当广告看。

卡住了贴报错原文，大家一起看。
