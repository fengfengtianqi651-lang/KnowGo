<p align="center">
  <img src="docs/cover.svg" width="100%" alt="KnowGo · 知行旅行助手">
</p>

<p align="center">
  <strong>用对话规划多城旅行，逐段挑选交通和住宿，把选择整理成一份逐日行程。</strong>
</p>

<p align="center">
  <img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-32668C?style=flat-square">
  <img alt="FastAPI" src="https://img.shields.io/badge/API-FastAPI-087F75?style=flat-square">
  <img alt="LangGraph" src="https://img.shields.io/badge/Agent-LangGraph-17494D?style=flat-square">
  <img alt="Next.js 16" src="https://img.shields.io/badge/Next.js-16-222222?style=flat-square">
  <img alt="PostgreSQL" src="https://img.shields.io/badge/DB-PostgreSQL-32668C?style=flat-square">
</p>

<p align="center">
  <a href="#旅行示例">旅行示例</a> · <a href="#本地预览">本地预览</a> · <a href="#完整启动">完整启动</a> · <a href="#系统架构">系统架构</a> · <a href="#质量评测">质量评测</a>
</p>

## 旅行示例

> 下个月从北京出发，两个人去西安和洛阳玩五天，预算 6000 元。想看兵马俑和龙门石窟，优先坐高铁，最后一天晚上回北京。

| 规划环节 | 在 KnowGo 里可以做什么 |
| :--- | :--- |
| 确认需求 | 补充具体日期、出行人数和预算，继续沿用会话里的偏好 |
| 安排交通 | 按北京 → 西安 → 洛阳 → 北京逐段选择车次，也可以查询航班或自驾路线 |
| 挑选住宿 | 在多段酒店卡片中按城市选择入住方案，提交给助手继续规划 |
| 整理行程 | 将对话和选择整理为行程清单，回到历史会话查看计划 |

这是示例需求。交通和酒店选项取决于外部服务返回的数据，选中方案不会出票或下单。

## 本地预览

只想看看交互？前端提供了两页内置样例，启动后就能体验，无需配置模型密钥或数据库。

使用 Node.js 20.9+ 和 npm，在终端运行

```bash
git clone https://github.com/fengfengtianqi651-lang/KnowGo.git
cd KnowGo/app/knowgo_travel_agent_web
npm ci
npm run dev
```

- [高铁选段预览](http://localhost:3000/skill-preview/train-multi-segment) · 切换两段和三段路线，逐段选择车次并查看提交内容。
- [酒店选段预览](http://localhost:3000/skill-preview/hotel-multi-segment) · 体验不同城市的住宿选择。

## 完整启动

保留前端终端，再从仓库根目录打开一个终端。准备 Python 3.12、[uv](https://docs.astral.sh/uv/)、PostgreSQL 和 Redis，确保后端也能调用 `npx`。

### 1. 准备环境

```bash
uv sync --locked
cp .env.example .env
openssl rand -hex 32
```

将最后一条命令的输出填入 `.env` 的 `JWT_SECRET_KEY`。先在 PostgreSQL 创建数据库（模板使用 `knowgo`），再按 [配置模板](.env.example) 填写连接信息和服务密钥。

| 配置 | 用途 |
| --- | --- |
| `POSTGRES_*` · `REDIS_*` | 业务表、会话状态与长期记忆，城市列表和检索缓存 |
| `DASHSCOPE_API_KEY` · `DEEP_SEEK_API_KEY` | 千问对话、向量化与评测，DeepSeek 对话压缩与行程提取 |
| `AMAP_API_KEY` · `TAVILY_API_KEY` · `QQ_MAP_KEY` | 天气、地图与搜索 |
| `VARIFLIGHT_API_KEY` · `AIGOHOTEL_MCP_API` | 航班与酒店服务 |

前端地图另读 `app/knowgo_travel_agent_web/.env.local` 中的 `NEXT_PUBLIC_QQ_MAP_KEY`，请使用腾讯地图浏览器端 Key，配置后重启前端。

### 2. 初始化并运行

以下命令适用于 macOS / Linux，在仓库根目录执行。

```bash
export PYTHONPATH="$PWD"
uv run python app/scripts/Chapter_Twelve/5.3_init_db.py
uv run python app/scripts/Chapter_Seven/7_build_vectorstore.py
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

建库脚本会将[西安攻略](data/documents/destinations/xiao.md)向量化并写入本地 Chroma。要扩充攻略，可在同一目录添加 Markdown 后重新建库。后端启动时会初始化 [MCP 工具](app/mcp_core/client.py)，首次运行需要联网获取 `12306-mcp`。如果初始化失败，请检查服务密钥、网络和 `npx`。

**本地入口**　[旅行助手](http://localhost:3000) · [API 文档](http://127.0.0.1:8000/docs) · [健康检查](http://127.0.0.1:8000/)

## 系统架构

```mermaid
flowchart LR
    W["Next.js · 对话与选择卡片"] -->|HTTP| A["FastAPI"]
    A -->|SSE 流式响应| W
    A --> G["LangGraph · 意图路由与规划"]
    G --> T["MCP · 交通 / 酒店 / 天气"]
    G --> R["攻略检索 · BM25 + Chroma"]
    G --> P["PostgreSQL · 状态与记忆"]
    A --> I["行程提取与质检"]
    I --> P
```

从 [消息接口](app/api/v1/messages.py) 跟进一次请求，可以看到[流式执行](app/services/chat_stream_executor.py)如何衔接[规划 Agent](app/agents/handoffs/travel_agent.py)。多段选择的后端逻辑在 [capabilities](app/capabilities)，对应的[前端卡片](app/knowgo_travel_agent_web/components/skills)负责收集并回传选择。

## 质量评测

[评测目录](evaluation)覆盖意图路由、攻略检索和行程生成。行程评测从完整性、需求匹配度和真实性三个维度打分。

```bash
uv run pytest evaluation/test_router.py evaluation/test_itinerary.py -v
uv run python -m evaluation.rag_eval
```

> [!NOTE]
> 建库、对话和评测可能产生外部 API 费用。另有 `test_itinerary_db.py` 会读取最近的真实行程并交给模型评分，请仅在允许外发数据的测试库中运行。
