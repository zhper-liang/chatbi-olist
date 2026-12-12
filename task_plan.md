# 任务计划：ChatBI Olist 智能查数平台全栈落地与浏览器验收

将此文件作为任务的持久化路线图。唯一架构事实来源：[完整项目计划.md](完整项目计划.md)。

## 目标

按照《完整项目计划 v1.1》完成 Phase 0 → Phase 7 全部核心功能（后端、Agent、语义层、联合诊断、异步研报、监控预警与数据回放、React 19 前端、评测与压测工具链），并通过自动化测试与真实浏览器端到端操作验收。

## 下一步

已完成全部 7 个阶段验收与提交，向用户交付最终成果清单与服务入口。

## 当前阶段

阶段 7

## 各阶段

### 阶段 1：Phase 0 探针与 Phase 1 数据底座
- [x] 初始化 Git 仓、Docker 基础设施（PG17+pgvector `5433` / Redis `6380` / Flower `5555`）与 CUDA `bge-m3` 服务（`8090`）
- [x] 通过 `scripts/probe_env.py` 全量环境与 Qwen 网关探针
- [x] 完成 Alembic 18 张 `app.*` 表迁移、Olist 9 表清洗导入、4 个 `dw.*` 预聚合视图与 `agent_ro` 全表原生 RLS
- [x] 完成 FastAPI 鉴权（注册锁 `analyst` + Refresh 轮换吊销）、会话 CRUD、LLM Gateway 与 13 项单元/集成测试
- **状态：** complete

### 阶段 2：Phase 2 安全 SQL Guard、查数闭环与 SSE 断点续传
- [x] 实现 AST SQL Guard（CTE 豁免、函数白名单、`LIMIT N+1` 截断）与 120 项单测（100 条对抗 100% 拦截、18 条正向 0% 误杀）
- [x] 实现 `sql_exec`、Parquet 数据集句柄与导出 API、Redis 结果缓存与 Lua 令牌桶限流（34 项 SSRF/限流单测）
- [x] 实现 Redis Stream + SSE 断点续传（Stream ID 游标、终态同步写 `run_events`、过期回退、超时心跳防崩溃）
- [x] 实现 `chat_graph` + Celery `-P threads` 异步查数与取消，通过 Fake LLM 端到端集成测试
- **状态：** complete

### 阶段 3：Phase 3 语义层 DSL、值链接、反问澄清与图表
- [x] 实现 `metrics.yaml`（13 个同粒度指标）与 `sqlglot` DSL 编译器（覆盖率 99.01%，45 项单测）
- [x] 实现 `value_index` / `seed_semantic.py`（`pg_trgm` + `bge-m3` RRF 值链接：115 值、21 文档、18 种子 Few-shot）及语义层管理 API
- [x] 接入 `PostgresSaver`（`thread_id=run_id`）+ `ask_clarification` 反问 + 原子 CAS `/resume` + 放弃反问自动清理集成验证
- [x] 实现 `make_chart` 后端图表生成与集成门禁测试
- **状态：** complete

### 阶段 4：Phase 4 归因、预测与评论联合诊断
- [x] 实现确定性 `attribution_analysis`（Shapley 因子拆解 + 维度贡献度）与 `forecast`（statsmodels）及单元测试
- [x] 实现 `tag_reviews_batch`（Flash-Next 批处理打标 + `bge-m3` 向量化，支持断点续跑）与 `/api/admin/batch-status` 进度接口
- [x] 完成 200+ 条 2018 Q1–Q2 核心样本打标入库（真实 Flash-Next + GPU `bge-m3`）并验证真实联合诊断链路
- **状态：** complete

### 阶段 5：Phase 5 异步研报与监控预警回放
- [x] 实现 Celery `chord` 研报流水线（`plan_report` → `run_section` 异常隔离 → `finalize_report` + SSE + Markdown 导出）与单章故障降级集成测试
- [x] 实现 `RuleExtractor`（强制 `dw.sim_now()`）、`monitor_rules` 试跑与 14 天走势预览
- [x] 实现 `sim`/`real` 双时间基准巡检（`SKIP LOCKED`）、冷却与 `UNIQUE(rule_id, window_start)` 幂等去重
- [x] 实现 SSRF 校验 + `send_webhook` 退避重试 + `scripts/mock_webhook.py` 本地闭环集成验收（实测 2018-03-20 延期率 ~20.4% 触发告警与诊断卡片推送）
- **状态：** complete

### 阶段 6：Phase 6 前端六大页面与全量联调
- [x] 搭建 React 19 + TypeScript + Vite + AntD 6 + `@ant-design/x` v2 + 原生 `EChartCanvas` 脚手架与 401 单飞刷新锁
- [x] 实现 6 大页面：`/login`、`/chat/:id`、`/reports`、`/monitors`、`/semantic`、`/admin`
- [x] 通过 `tsc --noEmit` 与 `npm run build` 零报错
- **状态：** complete

### 阶段 7：Phase 7 评测压测工具链、浏览器实操验收与交付
- [x] 实现评测工具链（`eval/golden_qa.jsonl` 30/30 实库通过、`validate_golden.py`、`run_eval.py`、`compare.py`、10 项单测）
- [x] 实现 `loadtest/locustfile.py`、`docker/compose.full.yml`、`docker/nginx.conf`、CI 与 `README.md`
- [x] 启动真实服务并使用浏览器（`agent-browser` 1440×900）实际操作验收全部 7 条核心链路（0 JS 报错、0 HTTP 5xx、7 张全屏截图留证并复测修复 #29/#30）
- [x] 全仓最终回归 7/7 通过（`ruff` 0 错、`mypy` 74 文件 0 错、`pytest` 300/300、前端构建 0 错、Compose 校验通过）并提交交付
- **状态：** complete

## 关键问题

1. Phase 5 监控外网推送方式 → 已确认：采用本地 `mock_webhook.py` + `WEBHOOK_ALLOW_LOCAL_MOCK=true` 自动验收（实测推送成功）。
2. Phase 7 全量 4 万条打标 / 90 题消融挂机 → 已确认：实现完整功能并跑通核心验收闭环即可。
3. 端到端验收方式 → 已确认：使用真实浏览器操作验收全部 7 条核心链路并留存 7 张 1440×900 截图。

## 已做决策

| 决策 | 理由 |
|------|------|
| `compose.infra.yml` 显式设置 `name: chatbi-olist` | 避免与宿主机 `sillytavern` 项目冲突 |
| Swarm 拆分为 5 个不冲突文件域并行开发 + `browser-qa` 独立验收 | 零文件冲突，作者/验证者职责分离 |
| `maintenance_tasks.py` 将 `BEAT_SCHEDULE` 置于 `celery_app` 导入之前 | 彻底消除循环导入 |
| 仅协调者更新 `task_plan.md`/`findings.md`/`progress.md` | 遵守 `planning-with-files-zh` 单一计划负责人规范 |

## 遇到的错误

| 错误 | 尝试次数 | 解决方案 |
|------|---------|---------|
| Docker Compose 默认项目名 `docker` 与 `sillytavern` 冲突 | 1 | 在 `docker/compose.infra.yml` 添加 `name: chatbi-olist` |
| `workspace:"share"` 报错 VCS type Unknown（会话启动前未 `git init`） | 1 | 改用 `inherit` + 严格不重叠文件归属，零冲突完成全部开发 |
| `celery_app.py` 与 `maintenance_tasks.py` 存在潜在循环导入 | 1 | 将 `BEAT_SCHEDULE` 提前声明消除循环依赖 |
| 尝试切 Claude 模型遇 429 第三方限额 | 1 | 切回 Gemini 4 Neon 继续运行 |
| 真实浏览器实测 `/reports/:id` SSE 出现 `redis.exceptions.TimeoutError` 循环重连 | 1 | `events.py` 设 `socket_timeout=None` 并优雅捕获 `TimeoutError` 发送心跳（#29） |
| 真实浏览器 1440×900 实测 `/login` 按钮溢出且 `/reports/:id` 双 SSE 状态标签冲突 | 1 | 登录卡片改为自适应 `flex-wrap` 卡片，SSE 状态改为互斥枚举（#30） |

## 备注
- 后台常驻服务：`chatbi-postgres (:5433)`、`chatbi-redis (:6380)`、`chatbi-flower (:5555)`、`embedding_svc (:8090)`、`mock_webhook (:18080)`、FastAPI (`:8001`)、Celery (`-P threads`)、Vite Frontend (`:5173`)。
- 最终回归门禁：300/300 通过（289 单测 + 11 集成测试），`ruff` 0 错误，`mypy` 74 文件 0 告警，前端构建 0 错误，7/7 浏览器实测全绿。
