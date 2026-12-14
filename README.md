# ChatBI Olist · 智能查数与经营决策 Data Agent 平台

一个支持**多用户、全表原生 RLS 权限隔离、可观测、可评测**的企业级 ChatBI 平台：基于 Olist 巴西电商真实数据（9 张核心表 + 4.2 万条非空葡语评论），实现自然语言查数、语义层 Metric DSL 双通道、归因/预测、数字+文本联合诊断、异步并发经营研报、智能监控预警与模拟时钟数据回放。

---

## 系统架构

```mermaid
flowchart LR
    FE["React 19 + AntD 6 + ECharts 前端"] -->|"REST / SSE"| NG["Nginx (:8080, proxy_buffering off)"]
    NG --> API["FastAPI Async API (:8001)"]
    API -->|"投递异步任务"| BR["Redis (:6380) Celery Broker"]
    BR --> WA["Celery Worker: agent (-P threads)"]
    BR --> WR["Celery Worker: report (chord)"]
    BR --> WB["Celery Worker: batch / notify / monitor"]
    BEAT["Celery Beat (单实例)"] --> BR
    WA -->|"XADD run:{id}"| RS["Redis Stream 事件流"]
    WR -->|"XADD report:{id}"| RS
    RS -->|"XREAD + Last-Event-ID 续传"| API
    WA --> TL["工具层: Metric DSL / SQL Guard / 归因 / 预测 / 评论 / 图表"]
    WR --> TL
    TL -->|"agent_ro 只读 + 全表原生 RLS"| DW[("PostgreSQL 17 (:5433) dw.* 预聚合视图")]
    DW --> RAW[("olist.* 原始表 + review_tags (pgvector)")]
    API --> APP[("app.* 应用表 + LangGraph PostgresSaver")]
    WA --> APP
    WA --> ST[("共享持久化存储 ./data/storage")]
    API --> ST
    WA --> LLM["LLM Gateway -> 本地 Qwen (:3425/v1)"]
    WA --> EMB["GPU bge-m3 Embedding (:8090)"]
    WB -->|"SSRF 防护 + 指数退避"| EXT["飞书 / 钉钉 Webhook / Mock (:18080)"]
    FEISHU["飞书机器人 (lark-oapi WebSocket 长连接)"] <-->|"交互卡片问答 / 告警推送"| WA
```

### 异步运行 + SSE 断点续传 + HITL 反问澄清时序

```mermaid
sequenceDiagram
    participant FE as React 前端
    participant API as FastAPI (:8001)
    participant PG as PostgreSQL 17
    participant Q as Celery / Redis
    participant W as Agent Worker
    participant S as Redis Stream

    FE->>API: POST /api/conversations/{id}/runs {query}
    API->>API: JWT 鉴权 + Lua 令牌桶限流 + 单用户并发<=2检查 (自动取消旧 waiting_input)
    API->>PG: INSERT app.agent_runs (status=queued)
    API->>Q: run_agent.delay(run_id)
    API-->>FE: 202 Accepted {run_id}

    FE->>API: GET /api/runs/{run_id}/events (SSE + Last-Event-ID)
    W->>PG: status=running (LangGraph PostgresSaver thread_id=run_id)
    loop 节点推进 / 工具调用 / 最终流式 token
        W->>S: XADD run:{id} {type, data(seq, payload)} -> stream_id
        API->>S: XREAD BLOCK 15000 STREAMS run:{id} <last_stream_id>
        API-->>FE: id: <stream_id> / event: <type> / data: {...}
    end

    alt 触发反问澄清 (ask_clarification -> interrupt)
        W->>PG: 落库 run_events + status=waiting_input (立即释放 worker 线程)
        W->>S: XADD clarification_required
        FE->>API: POST /api/runs/{run_id}/resume {answer}
        API->>PG: 原子 CAS waiting_input -> running
        API->>Q: resume_agent.delay(run_id, answer)
        W->>W: Command(resume=answer) 恢复执行
    end

    W->>PG: 单事务写入合并后 run_events + assistant message + usage + status=succeeded
    W->>S: XADD run_finished (Stream 设置 1 小时 TTL; 过期后自动从 app.run_events 回放)
```

---

## 核心特性与技术栈

| 模块 | 核心实现 |
| :-- | :-- |
| **后端框架** | Python 3.12 (`uv`) · FastAPI (asyncpg) · SQLAlchemy 2.x · Alembic · structlog · Prometheus (`/metrics`) |
| **Agent 与语义层** | LangGraph (`PostgresSaver`, `thread_id=run_id`) · 13 个同粒度指标 (`metrics.yaml`) · `sqlglot` Metric DSL 编译器（支持 `mom`/`yoy`）· `pg_trgm` + `pgvector` RRF 混合值链接 · Few-shot 审核飞轮 |
| **大模型网关** | OpenAI 兼容本地网关（主模型 `amd/Qwen4-35B-A3B`、快模型 `amd/Qwen3.8-Flash-Next`），按任务绑定合法 `reasoning_effort` 降级链 + `LLM_MODE=fake` 确定性测试模式 + Redis 评测缓存 |
| **分析工具** | `query_metric`（优先）· `execute_sql`（AST Guard + 自愈升档）· 确定性 GMV 因子拆解归因 · `statsmodels` 时序预测 · 葡+中评论洞察 (`<review_data>` 隔离) · ECharts 配置生成 · Parquet 数据集句柄 |
| **异步研报** | Celery `chord(run_section × N, finalize_report)` 异步派发（无 `.get()`）；`run_section` 异常完全隔离，单章故障自动降级标注「该维度暂无足够数据」并照常交付 Markdown |
| **智能监控与回放** | `RuleExtractor` 强制锚定 `dw.sim_now()`（严禁 `CURRENT_DATE`/`NOW()`）；`sim`/`real` 双时间基准严格隔离；`FOR UPDATE SKIP LOCKED` 扫描；`UNIQUE(rule_id, window_start)` 幂等；自动诊断 + SSRF 防护 Webhook |
| **飞书外网触达与机器人** | 官方 `lark-oapi` Python SDK：`lark.ws.Client` WebSocket 长连接（无需公网域名）、`ThreadPoolExecutor` 异步消费保 3s 内 ACK、TTL 事件去重、交互式告警卡片（`build_feishu_alert_card`）与 `/ping` `/status` `/help` + 自然语言 Olist 查数卡片回复 |
| **前端界面** | React 19 + TypeScript + Vite + Ant Design 6 + `@ant-design/x` v2 + 原生 `echarts` (`ResizeObserver`) + Axios Single-Flight 401 刷新锁 + `@microsoft/fetch-event-source` SSE 续传 + `@ant-design/cssinjs` 依赖去重 |

### 端口规划

| 服务 | 端口 | 说明 |
| :-- | :-- | :-- |
| PostgreSQL 17 + pgvector | `5433` | 容器化业务库与 `dw.*` 视图（避让宿主机 5432） |
| Redis 7 | `6380` | Celery Broker / Result Backend / Stream / 限流缓存 |
| FastAPI Backend | `8001` | REST API + SSE + `/metrics` |
| Embedding (`bge-m3`) | `8090` | 宿主机 GPU CUDA fp16 向量服务 |
| Flower | `5555` | Celery 任务监控面板 |
| Vite Dev Server | `5173` | 前端开发服务器（反代 `/api` 到 `8001`） |
| Nginx (全量容器化) | `8080` | 托管 `frontend/dist` SPA + SSE 反代 `/api` |
| Mock Webhook (可选) | `18080` | 本地监控告警端到端验收接收器 |

---

## 快速开始（开发模式）

### 1. 环境准备

```bash
cp .env.example .env
# 在 .env 中填入 LLM_API_KEY 与强随机 JWT_SECRET（>=32字节）
# 将 Kaggle Olist 9 个 CSV 放入 ./data/raw/
```

### 2. 启动基础设施并初始化数据

```bash
# 1) 启动 PostgreSQL 17 (pgvector)、Redis 7 与 Flower
docker compose -f docker/compose.infra.yml up -d

# 2) 安装后端与 Embedding 依赖
uv --project backend sync
uv --project embedding_svc sync

# 3) 执行 Alembic 数据库迁移（创建 app.* 18 张表）
cd backend && uv run alembic upgrade head && cd ..

# 4) 启动 GPU bge-m3 Embedding 服务（或在独立终端运行）
uv --project embedding_svc run uvicorn embedding_svc.main:app --host 127.0.0.1 --port 8090 &

# 5) 环境探针检查（PG / Redis / Embedding / Qwen 网关）
uv --project backend run python scripts/probe_env.py

# 6) 清洗导入 Olist 9 表、构建 dw.* 4 视图与全表原生 RLS
uv --project backend run python scripts/load_olist.py

# 7) 初始化演示账号与语义层值索引 / Few-shot 向量
uv --project backend run python scripts/seed_users.py
uv --project backend run python scripts/seed_semantic.py
```

### 3. 启动后端与前端

```bash
# 快捷单 Worker 模式（api + worker-all + beat + embedding）
make dev-lite

# 或完整拆分队列模式（api + worker-agent + worker-report + worker-misc + beat + embedding）
make dev

# 另一终端启动前端开发服务（http://127.0.0.1:5173）
cd frontend && npm install && npm run dev

# 可选：测试并启动飞书 SDK 长连接机器人与外网推送（需在 .env 填入 FEISHU_APP_ID / FEISHU_APP_SECRET）
make feishu-test
make feishu-bot
```

### 4. 容器化全量部署（`compose.full.yml`）

```bash
# 先构建前端静态产物
cd frontend && npm install && npm run build && cd ..

# 启动全量容器栈（Nginx 监听 http://127.0.0.1:8080）
docker compose -f docker/compose.full.yml up -d --build
```

> 说明：`api` 与各 Celery Worker 使用 Linux `network_mode: host` 直连宿主机本地 LLM 网关（`:3425`）和 GPU Embedding（`:8090`），并共同挂载 `./data/storage` 卷共享 Parquet 数据集与研报 Markdown。

---

## 演示账号

`scripts/seed_users.py` 预置以下 3 个角色账号（公开注册 `POST /api/auth/register` 严格锁死 `analyst` 角色）：

| 用户名 | 密码 | 角色 | 权限与数据范围 |
| :-- | :-- | :-- | :-- |
| `admin` | `admin123456` | `admin` | 全平台数据 + 语义层管理（`/semantic`）+ 系统管理与 SimClock 控制台（`/admin`） |
| `analyst_demo` | `analyst123456` | `analyst` | 全平台只读分析、研报与个人监控规则 |
| `seller_demo` | `seller123456` | `seller` | 自动绑定高单量真实 Olist `seller_id`，受 PostgreSQL 全表原生 RLS 严格隔离 |

---

## 安全与多租户隔离架构

1. **AST SQL Guard（`app/tools/sql_guard.py`）**：
   - 仅放行单条 `SELECT` / `SetOperation`，拦截多语句、DML/DDL、`SELECT INTO`、CTE 嵌套修改、`WITH RECURSIVE`；
   - 表白名单仅限 `dw.order_detail`、`dw.order_item_detail`、`dw.review_detail`、`dw.seller_detail`（显式豁免语句内 `WITH` CTE 别名），禁止访问 `olist.*`、`app.*`、`pg_*`、`information_schema`；
   - 严格函数白名单，拦截 `pg_sleep`、`set_config`、`current_setting`、`dblink`、`lo_*` 等危险函数；
   - 钳制 `LIMIT`（默认 1000、上限 10000）并以 `LIMIT (N + 1)` 精确探测截断。
2. **数据库只读角色与全表原生 RLS（`scripts/roles.sql`）**：
   - `agent_ro` 强制 `default_transaction_read_only = on`、`statement_timeout = '15s'`、`work_mem = '64MB'`、`CONNECTION LIMIT 30`，对 `app` schema 零权限；
   - `olist.{orders, order_items, order_reviews, review_tags, sellers}` 全表启用 RLS，4 张 `dw.*` 视图统一设置 `security_invoker = true`，每次查询事务首句执行 `SELECT set_config('app.seller_id', :sid, true)` 实现跨视图零泄露。
3. **Webhook SSRF 防护（`app/security/ssrf.py`）**：
   - 默认仅放行 `https://`，全量 DNS 解析拒绝内网/回环/链路本地/保留 IPv4 & IPv6，禁止 3xx 重定向绕过，5 秒超时；
   - 本地端到端验收时可通过 `WEBHOOK_ALLOW_LOCAL_MOCK=true` 仅对白名单 `127.0.0.1:18080` 放行：
     ```bash
     uv --project backend run python scripts/mock_webhook.py
     ```
4. **限流与配额（`app/core/ratelimit.py`）**：
   - Redis Lua 令牌桶：每用户 10 次 run/分钟；单用户并发运行 ≤ 2；每日 token 配额与全局 LLM 并发信号量。

---

## 文档与验收成果

- 唯一架构事实来源：[完整项目计划.md](完整项目计划.md)
- 自动化质量门禁：`ruff` 0 错 · `mypy` 76 文件 0 告警 · **306 项自动化测试全绿**（295 单测 + 11 集成测试，含 SQL Guard 100/100 对抗拦截、DSL 编译器 99.01% 行覆盖、飞书 SDK 6 项单测）· `eval/validate_golden.py` 30/30 通过 · 前端 `tsc && vite build` 0 错 · 7/7 真实浏览器端到端验收通过。

---

## 测试、评测与压测命令

### 代码规范、类型检查与自动化测试

```bash
# 代码规范检查 (Ruff)
make lint

# 静态类型检查 (Mypy)
make typecheck

# 全部单元测试（Fake 模式，不调用真实 LLM）
cd backend && LLM_MODE=fake uv run pytest -c pyproject.toml ../tests/unit -v

# 语义层 DSL 编译器覆盖率（门禁 >= 90%）
cd backend && uv run pytest -c pyproject.toml \
  --cov=app.semantic.compiler --cov-fail-under=90 ../tests/unit/test_dsl_compiler.py -v

# 集成测试（鉴权、RLS 四视图隔离、SSE 续传、反问恢复、研报局部失败、告警回放）
cd backend && LLM_MODE=fake uv run pytest -c pyproject.toml ../tests/integration -v

# 前端类型检查与构建
cd frontend && npx tsc --noEmit && npm run build
```

### 离线评测与消融实验（`eval/`）

```bash
# 1) 校验 Golden Set 标准 SQL 在真实 dw.* 视图上的可执行性
uv --project backend run python eval/validate_golden.py

# 2) 运行消融变体评测（B0 -> B5，开启 Redis LLM 缓存支持断点续跑）
LLM_CACHE_ENABLED=true uv --project backend run python eval/run_eval.py \
  --variant B3 --model main --subset 30 --mode real

# 3) 汇总对比多组消融报告
uv --project backend run python eval/compare.py
```

### 并发 SSE 压测（Locust）

```bash
# Fake 模式：测试 50~200 并发 SSE 会话容量（默认每个 VU 自动注册独立账号避开单用户限流）
LOADTEST_MODE=fake LOADTEST_BASE_URL=http://127.0.0.1:8001 \
  uv --project backend run locust -f loadtest/locustfile.py \
  --headless -u 50 -r 10 -t 60s

# Real 模式：小规模端到端真实模型延迟 P50/P95 与 TTFT 采样
LOADTEST_MODE=real LOADTEST_UNIQUE_USERS=0 LOADTEST_USER=analyst_demo LOADTEST_PASS=analyst123456 \
  uv --project backend run locust -f loadtest/locustfile.py \
  --headless -u 3 -r 1 -t 120s
```
