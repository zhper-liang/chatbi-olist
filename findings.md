# 发现与决策

## 需求
- 按照 [完整项目计划.md](完整项目计划.md) v1.1 实现 ChatBI Olist 全栈平台（Phase 0 → Phase 7）。
- Phase 5 使用本地 `scripts/mock_webhook.py` + `WEBHOOK_ALLOW_LOCAL_MOCK=true` 完成告警推送验收。
- Phase 7 实现完整评测/压测/部署功能并跑通核心验证，不阻塞在数小时全量 4 万条/90 题挂机。
- 必须启动真实前后端服务并通过浏览器实际操作验收核心页面与交互链路。

## 研究发现
- 宿主机硬件：NVIDIA RTX 4060 Laptop GPU（8188 MiB，CUDA 13.5 驱动），Docker 29.10.0，Node v24.22.0，uv + Python 3.12.13。
- `BAAI/bge-m3` fp16 在 `cuda:0` 上仅占 `1083 MiB` 显存，1024 维向量跨语言（中/英/葡）匹配效果极佳（`0.755 vs 0.418`）。
- Olist 原始数据核验：99,441 订单、112,650 订单行、103,886 支付、99,224 评论（42,697 非空文本）、32,951 商品（610 空类目）、71 官方翻译 + 2 缺失类目（`pc_gamer`、`portateis_cozinha_e_preparadores_de_alimentos`），`product_category_name_translation.csv` 含 UTF-8 BOM + CRLF。
- 本地 Qwen 网关（`127.0.0.1:3425/v1`）实测：`amd/Qwen4-35B-A3B` 响应稳定（1.8s～5.5s，支持 `none`/`low`/`high`/`xhigh` 与流式 `tool_calls`，返回 `message.reasoning` 与 `usage.cost`）；`amd/Qwen3.8-Flash-Next` 支持 `low`/`medium`/`xhigh`，偶发高延迟波动。
- `seller_demo` 绑定真实卖家 `6560211a19b47992c3666cc44a7e94c0`（1,854 单），4 张 `dw.*` 视图原生 RLS 隔离经实测与 ground truth 100% 吻合。

## 技术决策
| 决策 | 理由 |
|------|------|
| `agent_ro` 连接池通过 `agent_ro_connection(seller_id)` 事务首句 `set_config` | 保证所有 `dw.*` 查询在 PG 原生 RLS 下隔离且连接归还池后不串号 |
| `PostgresSaver` 按 `thread_id = run_id` 隔离，多轮历史由 `app.messages` 注入 `rewrite` | 彻底规避放弃反问卡片后孤立 `tool_calls` 导致后续全部 400 |
| 后端各模块按非重叠契约拆分给 Swarm 并行工作树 | 避免多 Agent 并发写同一文件产生冲突 |
| 前端使用原生 `echarts` 封装 `EChartCanvas`（`useRef` + `ResizeObserver`） | 避开 `echarts-for-react` 在 React 19 下的兼容问题 |

## 遇到的问题
| 问题 | 解决方案 |
|------|---------|
| Docker Compose 默认项目名与 `sillytavern` 冲突 | `docker/compose.infra.yml` 显式加 `name: chatbi-olist` |
| `sentence-transformers` 6.3 废弃 `get_sentence_embedding_dimension` | 兼容优先调用 `get_embedding_dimension` |
| 真实浏览器验收捕获 `/reports/:id` SSE `redis.exceptions.TimeoutError` 循环重连 | `backend/app/streaming/events.py` 设 `socket_timeout=None` 并捕获 `TimeoutError` 退化为心跳（#29） |
| 真实浏览器 1440×900 验收捕获 `/login` 按钮溢出与 `/reports/:id` SSE 状态双标签 | 改为响应式 `flex-wrap` 卡片与互斥 `connectionState` 枚举（#30） |

## 浏览器实测视觉核验（1440×900）
- 7 张全屏截图均完成人工/视觉审阅：登录页（0 溢出）、ChatBI 折线图+DSL/SQL+点赞飞轮、5/5 章节异步研报详情页、监控向导 14 天 ECharts 走势预览、13 指标语义层后台、Admin 可观测+模拟时钟控制台、卖家 RLS 隔离视角（1,847 有效单 / `R$ 122,776.83` GMV）。

## 资源
- 唯一事实来源：[完整项目计划.md](完整项目计划.md)
- 探针脚本：[scripts/probe_env.py](scripts/probe_env.py)
- 初始提交：`0458f60`（Phase 0 + Phase 1）
