import { useEffect, useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Button,
  Card,
  Col,
  DatePicker,
  Empty,
  Progress,
  Row,
  Segmented,
  Slider,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
  message,
} from 'antd';
import {
  ClockCircleOutlined,
  ControlOutlined,
  DatabaseOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  ReloadOutlined,
  SafetyOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import dayjs, { type Dayjs } from 'dayjs';
import { extractErrorMessage } from '@/api/client';
import {
  getAdminUsageApi,
  getBatchStatusApi,
  getSimClockApi,
  listAuditLogsApi,
  triggerBatchTagApi,
  updateSimClockApi,
} from '@/api/endpoints';
import { EChartCanvas } from '@/components/EChartCanvas';
import type { AdminUsageDay, AdminUsageModel, SqlAuditLog } from '@/types';

const { Title, Text } = Typography;

const AUDIT_STATUS_META: Record<string, { label: string; color: string }> = {
  ok: { label: '通过', color: 'success' },
  rejected: { label: '安全拦截', color: 'warning' },
  error: { label: '执行报错', color: 'error' },
};

export default function AdminPage() {
  const queryClient = useQueryClient();
  const [auditFilter, setAuditFilter] = useState<string>('all');
  const [pickedDate, setPickedDate] = useState<Dayjs | null>(null);
  const [speedSec, setSpeedSec] = useState<number>(5);

  // SimClock query (auto-poll every 3s while running!)
  const { data: simClock, refetch: refetchClock } = useQuery({
    queryKey: ['admin-sim-clock'],
    queryFn: getSimClockApi,
    refetchInterval: (query) => (query.state.data?.running ? 3000 : false),
  });

  useEffect(() => {
    if (simClock) {
      setPickedDate(dayjs(simClock.sim_now));
      setSpeedSec(simClock.speed_seconds_per_day);
    }
  }, [simClock]);

  const { data: usage, isLoading: usageLoading, refetch: refetchUsage } = useQuery({
    queryKey: ['admin-usage'],
    queryFn: () => getAdminUsageApi(14),
    retry: 1,
  });

  const { data: batchStatus, refetch: refetchBatch } = useQuery({
    queryKey: ['admin-batch-status'],
    queryFn: getBatchStatusApi,
    retry: 1,
  });

  const {
    data: auditLogs = [],
    isLoading: auditLoading,
    refetch: refetchAudit,
  } = useQuery({
    queryKey: ['admin-audit-logs', auditFilter],
    queryFn: () => listAuditLogsApi({ limit: 100, status: auditFilter }),
  });

  const updateClockMutation = useMutation({
    mutationFn: updateSimClockApi,
    onSuccess: (updated) => {
      queryClient.setQueryData(['admin-sim-clock'], updated);
      message.success(
        `模拟时钟已更新：${dayjs(updated.sim_now).format('YYYY-MM-DD HH:mm:ss')} (${
          updated.running ? '回放运行中' : '已暂停'
        })`,
      );
    },
    onError: (err) => message.error(extractErrorMessage(err, '更新模拟时钟失败')),
  });

  const batchTagMutation = useMutation({
    mutationFn: () => triggerBatchTagApi({ batch_size: 20, max_batches: 2 }),
    onSuccess: () => {
      message.success('已触发一批评论离线打标任务');
      void refetchBatch();
    },
    onError: (err) => message.error(extractErrorMessage(err, '触发打标任务失败')),
  });

  const dailySeries: AdminUsageDay[] = useMemo(
    () => usage?.daily ?? usage?.by_day ?? [],
    [usage],
  );
  const modelBreakdown: AdminUsageModel[] = useMemo(
    () => usage?.by_model ?? usage?.models ?? [],
    [usage],
  );

  const usageChartOption = useMemo(() => {
    const dates = dailySeries.map((d) => d.date);
    const runs = dailySeries.map((d) => d.runs);
    const tokens = dailySeries.map(
      (d) => d.total_tokens ?? (d.tokens_in ?? 0) + (d.tokens_out ?? 0),
    );
    return {
      tooltip: { trigger: 'axis' },
      legend: { top: 0, textStyle: { fontSize: 12 } },
      grid: { left: 54, right: 56, top: 34, bottom: 28 },
      xAxis: {
        type: 'category',
        data: dates,
        axisLabel: { fontSize: 11, color: '#64748b' },
      },
      yAxis: [
        {
          type: 'value',
          name: 'Runs',
          splitLine: { lineStyle: { color: '#f1f5f9' } },
          axisLabel: { fontSize: 11, color: '#64748b' },
        },
        {
          type: 'value',
          name: 'Tokens',
          splitLine: { show: false },
          axisLabel: { fontSize: 11, color: '#64748b' },
        },
      ],
      series: [
        {
          name: '分析运行数',
          type: 'bar',
          barMaxWidth: 28,
          data: runs,
          itemStyle: { color: '#2563eb', borderRadius: [4, 4, 0, 0] },
        },
        {
          name: 'Token 消耗',
          type: 'line',
          yAxisIndex: 1,
          smooth: true,
          data: tokens,
          lineStyle: { color: '#7c3aed', width: 2.5 },
          itemStyle: { color: '#7c3aed' },
        },
      ],
    };
  }, [dailySeries]);

  const auditColumns: ColumnsType<SqlAuditLog> = [
    {
      title: '时间',
      dataIndex: 'created_at',
      key: 'created_at',
      width: 155,
      render: (t: string) => (
        <span className="bi-mono" style={{ fontSize: 11.5, color: '#64748b' }}>
          {dayjs(t).format('MM-DD HH:mm:ss')}
        </span>
      ),
    },
    {
      title: '通道',
      dataIndex: 'channel',
      key: 'channel',
      width: 80,
      render: (ch: string) => (
        <Tag color={ch === 'dsl' ? 'geekblue' : 'cyan'}>{ch.toUpperCase()}</Tag>
      ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 100,
      render: (st: string) => {
        const m = AUDIT_STATUS_META[st] ?? { label: st, color: 'default' };
        return <Tag color={m.color}>{m.label}</Tag>;
      },
    },
    {
      title: 'SQL / 拦截原因',
      dataIndex: 'raw_sql',
      key: 'raw_sql',
      ellipsis: true,
      render: (sql: string, r) => (
        <div>
          <span className="bi-mono" style={{ fontSize: 12 }}>
            {sql}
          </span>
          {r.reject_reason && (
            <div style={{ fontSize: 11.5, color: '#d97706', marginTop: 2 }}>
              拦截原因：{r.reject_reason}
            </div>
          )}
        </div>
      ),
    },
    {
      title: '行数',
      dataIndex: 'rows',
      key: 'rows',
      width: 80,
      render: (v: number | null | undefined) => (v != null ? v : '—'),
    },
    {
      title: '耗时',
      dataIndex: 'duration_ms',
      key: 'duration_ms',
      width: 90,
      render: (v: number | null | undefined) => (v != null ? `${v} ms` : '—'),
    },
  ];

  const totalTokens =
    usage?.total_tokens ??
    (usage?.total_tokens_in ?? 0) + (usage?.total_tokens_out ?? 0);

  return (
    <div style={{ maxWidth: 1240, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: 18 }}>
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'wrap',
          gap: 12,
        }}
      >
        <div>
          <Title level={4} style={{ margin: 0 }}>
            <ControlOutlined style={{ color: '#2563eb', marginRight: 8 }} />
            系统管理与可观测看板（管理员）
          </Title>
          <Text type="secondary" style={{ fontSize: 13 }}>
            控制 Olist 数据回放模拟时钟、监控 LLM 用量与延迟、追踪评论批量打标进度与 SQL 安全审计日志
          </Text>
        </div>

        <Button
          icon={<ReloadOutlined />}
          onClick={() => {
            void refetchClock();
            void refetchUsage();
            void refetchBatch();
            void refetchAudit();
          }}
        >
          全部刷新
        </Button>
      </div>

      {/* SimClock Console */}
      <Card
        style={{
          borderRadius: 14,
          borderColor: simClock?.running ? '#93c5fd' : '#e5e9f2',
          background: simClock?.running
            ? 'linear-gradient(135deg, #eff6ff 0%, #ffffff 70%)'
            : '#ffffff',
        }}
        title={
          <Space size={10}>
            <ClockCircleOutlined style={{ color: '#2563eb' }} />
            <span>模拟时钟控制台 (SimClock 数据回放)</span>
            <Tag color={simClock?.running ? 'processing' : 'default'}>
              {simClock?.running ? '自动回放运行中' : '已暂停'}
            </Tag>
          </Space>
        }
        extra={
          <Space size={8}>
            <Button
              size="small"
              onClick={() =>
                updateClockMutation.mutate({
                  sim_now: '2018-01-01T00:00:00',
                  running: false,
                })
              }
            >
              回到 2018-01-01
            </Button>
            <Button
              size="small"
              onClick={() =>
                updateClockMutation.mutate({
                  sim_now: '2018-08-31T23:59:59',
                  running: false,
                })
              }
            >
              重置默认 (2018-08-31)
            </Button>
          </Space>
        }
      >
        <Row gutter={[20, 16]} align="middle">
          <Col xs={24} md={7}>
            <div style={{ fontSize: 12, color: '#64748b', marginBottom: 4 }}>
              当前业务模拟时间 (`dw.sim_now()`)
            </div>
            <div
              className="bi-mono"
              style={{
                fontSize: 22,
                fontWeight: 700,
                color: '#0f172a',
                letterSpacing: '-0.02em',
              }}
            >
              {simClock ? dayjs(simClock.sim_now).format('YYYY-MM-DD HH:mm') : '加载中…'}
            </div>
          </Col>

          <Col xs={24} md={7}>
            <div style={{ fontSize: 12, color: '#64748b', marginBottom: 6 }}>
              跳转模拟业务日期
            </div>
            <Space>
              <DatePicker
                value={pickedDate}
                onChange={(d) => setPickedDate(d)}
                allowClear={false}
              />
              <Button
                disabled={!pickedDate}
                loading={updateClockMutation.isPending}
                onClick={() => {
                  if (!pickedDate) return;
                  updateClockMutation.mutate({
                    sim_now: pickedDate.format('YYYY-MM-DDT23:59:59'),
                  });
                }}
              >
                应用日期
              </Button>
            </Space>
          </Col>

          <Col xs={24} md={6}>
            <div
              style={{
                display: 'flex',
                justifyContent: 'space-between',
                fontSize: 12,
                color: '#64748b',
                marginBottom: 2,
              }}
            >
              <span>推进速度</span>
              <span className="bi-mono">每 {speedSec} 秒推进 1 天</span>
            </div>
            <Slider
              min={1}
              max={60}
              value={speedSec}
              onChange={(val) => setSpeedSec(val)}
              onChangeComplete={(val) =>
                updateClockMutation.mutate({ speed_seconds_per_day: val })
              }
            />
          </Col>

          <Col xs={24} md={4} style={{ textAlign: 'right' }}>
            <Button
              type={simClock?.running ? 'default' : 'primary'}
              danger={Boolean(simClock?.running)}
              size="large"
              icon={
                simClock?.running ? <PauseCircleOutlined /> : <PlayCircleOutlined />
              }
              loading={updateClockMutation.isPending}
              onClick={() =>
                updateClockMutation.mutate({
                  running: !simClock?.running,
                  speed_seconds_per_day: speedSec,
                })
              }
            >
              {simClock?.running ? '暂停回放' : '开始回放'}
            </Button>
          </Col>
        </Row>
      </Card>

      {/* Usage KPI Cards */}
      <Row gutter={[14, 14]}>
        <Col xs={12} sm={8} lg={4}>
          <Card size="small" loading={usageLoading} style={{ borderRadius: 12 }}>
            <Statistic title="总分析次数" value={usage?.total_runs ?? 0} />
          </Card>
        </Col>
        <Col xs={12} sm={8} lg={4}>
          <Card size="small" loading={usageLoading} style={{ borderRadius: 12 }}>
            <Statistic title="累计 Token" value={totalTokens} />
          </Card>
        </Col>
        <Col xs={12} sm={8} lg={4}>
          <Card size="small" loading={usageLoading} style={{ borderRadius: 12 }}>
            <Statistic
              title="累计费用 ($)"
              value={Number(usage?.total_cost ?? 0)}
              precision={4}
            />
          </Card>
        </Col>
        <Col xs={12} sm={8} lg={4}>
          <Card size="small" loading={usageLoading} style={{ borderRadius: 12 }}>
            <Statistic
              title="P95 延迟"
              value={usage?.p95_latency_ms ?? 0}
              suffix="ms"
            />
          </Card>
        </Col>
        <Col xs={12} sm={8} lg={4}>
          <Card size="small" loading={usageLoading} style={{ borderRadius: 12 }}>
            <Statistic
              title="SQL 拦截数"
              value={usage?.sql_rejected ?? 0}
              suffix={usage?.sql_total ? `/ ${usage.sql_total}` : undefined}
            />
          </Card>
        </Col>
        <Col xs={12} sm={8} lg={4}>
          <Card size="small" loading={usageLoading} style={{ borderRadius: 12 }}>
            <Statistic
              title="SQL 失败率"
              value={Number(
                ((usage?.sql_fail_rate ?? usage?.sql_failure_rate ?? 0) * 100).toFixed(1),
              )}
              suffix="%"
            />
          </Card>
        </Col>
      </Row>

      {/* Usage Trend Chart & Batch Review Tagging Progress */}
      <Row gutter={[16, 16]}>
        <Col xs={24} lg={16}>
          <Card
            size="small"
            style={{ borderRadius: 12, height: '100%' }}
            title={
              <Space>
                <ThunderboltOutlined style={{ color: '#2563eb' }} />
                <span>近 14 日运行量与 Token 消耗趋势</span>
              </Space>
            }
          >
            {dailySeries.length > 0 ? (
              <EChartCanvas option={usageChartOption} height={260} />
            ) : (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description="暂无用量趋势数据，发起几次查数对话后将自动汇总"
                style={{ padding: '48px 0' }}
              />
            )}
          </Card>
        </Col>

        <Col xs={24} lg={8}>
          <Card
            size="small"
            style={{ borderRadius: 12, height: '100%' }}
            title={
              <Space>
                <DatabaseOutlined style={{ color: '#2563eb' }} />
                <span>葡语评论离线打标进度</span>
              </Space>
            }
            extra={
              <Button
                size="small"
                type="link"
                loading={batchTagMutation.isPending}
                onClick={() => batchTagMutation.mutate()}
              >
                触发一批打标
              </Button>
            }
          >
            {batchStatus ? (
              <div style={{ padding: '8px 4px' }}>
                <div style={{ textAlign: 'center', marginBottom: 16 }}>
                  <Progress
                    type="dashboard"
                    percent={Number(batchStatus.progress_pct.toFixed(1))}
                    strokeColor={{ '0%': '#2563eb', '100%': '#10b981' }}
                  />
                </div>
                <Row gutter={8}>
                  <Col span={8}>
                    <Statistic
                      title="非空评论"
                      value={batchStatus.total_nonempty_reviews}
                      valueStyle={{ fontSize: 16 }}
                    />
                  </Col>
                  <Col span={8}>
                    <Statistic
                      title="已打标"
                      value={batchStatus.tagged_reviews}
                      valueStyle={{ fontSize: 16, color: '#059669' }}
                    />
                  </Col>
                  <Col span={8}>
                    <Statistic
                      title="待处理"
                      value={batchStatus.untagged_reviews}
                      valueStyle={{ fontSize: 16, color: '#64748b' }}
                    />
                  </Col>
                </Row>
              </div>
            ) : (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description="暂无打标进度信息"
                style={{ padding: '48px 0' }}
              />
            )}

            {modelBreakdown.length > 0 && (
              <div style={{ marginTop: 14, borderTop: '1px solid #f1f5f9', paddingTop: 10 }}>
                <Text strong style={{ fontSize: 12, display: 'block', marginBottom: 6 }}>
                  模型调用分布
                </Text>
                <Space orientation="vertical" size={4} style={{ width: '100%' }}>
                  {modelBreakdown.map((m) => (
                    <div
                      key={m.model}
                      style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        fontSize: 12,
                      }}
                    >
                      <span className="bi-mono">{m.model}</span>
                      <Text type="secondary">
                        {m.calls} 次 · ${(m.cost ?? 0).toFixed(4)}
                      </Text>
                    </div>
                  ))}
                </Space>
              </div>
            )}
          </Card>
        </Col>
      </Row>

      {/* SQL Audit Logs */}
      <Card
        size="small"
        style={{ borderRadius: 12 }}
        title={
          <Space>
            <SafetyOutlined style={{ color: '#2563eb' }} />
            <span>SQL 安全审计日志</span>
          </Space>
        }
        extra={
          <Segmented
            size="small"
            value={auditFilter}
            onChange={(v) => setAuditFilter(String(v))}
            options={[
              { label: '全部', value: 'all' },
              { label: '通过', value: 'ok' },
              { label: '已拦截', value: 'rejected' },
              { label: '报错', value: 'error' },
            ]}
          />
        }
      >
        <Table
          size="small"
          rowKey="id"
          columns={auditColumns}
          dataSource={auditLogs}
          loading={auditLoading}
          pagination={{ pageSize: 10 }}
          expandable={{
            expandedRowRender: (r) => (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                <div>
                  <Text strong style={{ fontSize: 12 }}>
                    原始 SQL:
                  </Text>
                  <pre
                    className="bi-mono"
                    style={{
                      margin: '4px 0 0',
                      padding: 10,
                      borderRadius: 6,
                      background: '#0f172a',
                      color: '#e2e8f0',
                      fontSize: 11.5,
                      overflowX: 'auto',
                    }}
                  >
                    {r.raw_sql}
                  </pre>
                </div>
                {r.safe_sql && (
                  <div>
                    <Text strong style={{ fontSize: 12 }}>
                      改写后安全 SQL:
                    </Text>
                    <pre
                      className="bi-mono"
                      style={{
                        margin: '4px 0 0',
                        padding: 10,
                        borderRadius: 6,
                        background: '#1e293b',
                        color: '#cbd5e1',
                        fontSize: 11.5,
                        overflowX: 'auto',
                      }}
                    >
                      {r.safe_sql}
                    </pre>
                  </div>
                )}
              </div>
            ),
          }}
          locale={{ emptyText: <Empty description="暂无 SQL 审计记录" /> }}
        />
      </Card>
    </div>
  );
}
