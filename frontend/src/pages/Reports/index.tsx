import { useCallback, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Alert,
  Button,
  Card,
  Empty,
  Form,
  Input,
  Modal,
  Progress,
  Space,
  Spin,
  Table,
  Tag,
  Typography,
  message,
} from 'antd';
import {
  ArrowLeftOutlined,
  CheckCircleOutlined,
  CloseCircleOutlined,
  DownloadOutlined,
  FileTextOutlined,
  LoadingOutlined,
  PlusOutlined,
  PrinterOutlined,
  ReloadOutlined,
  SyncOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import dayjs from 'dayjs';
import { extractErrorMessage } from '@/api/client';
import {
  createReportApi,
  downloadReportMarkdownApi,
  getReportApi,
  listReportsApi,
} from '@/api/endpoints';
import { ChartCard } from '@/components/ChartCard';
import { DataTable } from '@/components/DataTable';
import { MarkdownContent } from '@/components/MarkdownContent';
import { useReportStream } from '@/hooks/useReportStream';
import type { Report, ReportSection } from '@/types';

const { Title, Text } = Typography;

const STATUS_META: Record<string, { label: string; color: string }> = {
  queued: { label: '排队中', color: 'default' },
  planning: { label: '规划大纲中', color: 'processing' },
  running: { label: '章节并发分析中', color: 'processing' },
  finalizing: { label: '口径校验与汇总结案', color: 'geekblue' },
  done: { label: '已完成', color: 'success' },
  failed: { label: '生成失败', color: 'error' },
  pending: { label: '待执行', color: 'default' },
};

const REPORT_TEMPLATES = [
  {
    topic: '2018 Q2 经营与履约质量复盘',
    period: '2018-04-01 ~ 2018-06-30',
  },
  {
    topic: '2018 上半年核心类目增长与差评根因诊断',
    period: '2018-01-01 ~ 2018-06-30',
  },
  {
    topic: '巴西主要州订单履约时效与复购专题分析',
    period: '2018-01-01 ~ 2018-08-31',
  },
];

function ReportDetailView({ reportId }: { reportId: string }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [exporting, setExporting] = useState(false);

  const { data: report, isLoading, refetch } = useQuery({
    queryKey: ['report', reportId],
    queryFn: () => getReportApi(reportId),
    refetchInterval: (query) => {
      const st = query.state.data?.status;
      return st && !['done', 'failed'].includes(st) ? 5000 : false;
    },
  });

  const isInProgress = Boolean(
    report && !['done', 'failed'].includes(report.status),
  );

  const handleStreamEvent = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ['report', reportId] });
    void queryClient.invalidateQueries({ queryKey: ['reports'] });
  }, [queryClient, reportId]);

  const { connectionState } = useReportStream(
    reportId,
    isInProgress,
    handleStreamEvent,
  );

  const handleExportMd = async () => {
    if (!report) return;
    setExporting(true);
    try {
      await downloadReportMarkdownApi(report.id, report.topic);
      message.success('Markdown 研报导出已开始');
    } catch (err) {
      message.error(extractErrorMessage(err, '导出 Markdown 失败'));
    } finally {
      setExporting(false);
    }
  };

  if (isLoading) {
    return (
      <div style={{ textAlign: 'center', padding: 80 }}>
        <Spin size="large" tip="加载研报详情…" />
      </div>
    );
  }

  if (!report) {
    return (
      <Empty description="未找到该研报">
        <Button onClick={() => navigate('/reports')}>返回列表</Button>
      </Empty>
    );
  }

  const sections: ReportSection[] = report.sections ?? [];
  const doneCount = sections.filter((s) => s.status === 'done').length;
  const failedCount = sections.filter((s) => s.status === 'failed').length;
  const pct =
    report.status === 'done'
      ? 100
      : sections.length > 0
        ? Math.round(((doneCount + failedCount) / sections.length) * 90)
        : report.status === 'planning'
          ? 15
          : 5;

  const statusMeta = STATUS_META[report.status] ?? {
    label: report.status,
    color: 'default',
  };

  const fullMarkdown =
    report.markdown ||
    (typeof report.content_json?.markdown === 'string'
      ? report.content_json.markdown
      : null);

  return (
    <div style={{ maxWidth: 1080, margin: '0 auto' }}>
      {/* Action Header */}
      <div
        className="no-print"
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'wrap',
          gap: 12,
          marginBottom: 16,
        }}
      >
        <Space size={10}>
          <Button icon={<ArrowLeftOutlined />} onClick={() => navigate('/reports')}>
            研报列表
          </Button>
          <Tag color={statusMeta.color} style={{ fontSize: 12.5, padding: '2px 10px' }}>
            {isInProgress && <SyncOutlined spin style={{ marginRight: 5 }} />}
            {statusMeta.label}
          </Tag>
          {isInProgress && connectionState === 'reconnecting' ? (
            <Tag color="warning">SSE 重连中…</Tag>
          ) : isInProgress && connectionState === 'connected' ? (
            <Tag color="green">实时 SSE 已连接</Tag>
          ) : null}
        </Space>

        <Space size={8}>
          <Button icon={<ReloadOutlined />} onClick={() => void refetch()}>
            刷新
          </Button>
          <Button
            icon={<DownloadOutlined />}
            disabled={report.status !== 'done'}
            loading={exporting}
            onClick={() => void handleExportMd()}
          >
            导出 Markdown
          </Button>
          <Button
            type="primary"
            icon={<PrinterOutlined />}
            disabled={report.status !== 'done'}
            onClick={() => window.print()}
          >
            打印 / 导出 PDF
          </Button>
        </Space>
      </div>

      {/* Report Document Body */}
      <Card
        className="print-report-container"
        style={{
          borderRadius: 14,
          borderColor: '#e5e9f2',
          boxShadow: '0 2px 8px rgba(15, 23, 42, 0.04)',
        }}
      >
        <div
          style={{
            borderBottom: '1px solid var(--bi-border)',
            paddingBottom: 16,
            marginBottom: 20,
          }}
        >
          <Space size={8} style={{ marginBottom: 6 }}>
            <Tag color="blue">异步并发经营研报 (Celery Chord)</Tag>
            <Text type="secondary" style={{ fontSize: 12.5 }}>
              分析周期：{report.period}
            </Text>
          </Space>
          <Title level={2} style={{ margin: '4px 0 6px' }}>
            {report.topic}
          </Title>
          <Text type="secondary" style={{ fontSize: 12 }}>
            报告编号：<span className="bi-mono">{report.id}</span> · 创建时间：
            {dayjs(report.created_at).format('YYYY-MM-DD HH:mm:ss')}
          </Text>
        </div>

        {/* Live Section Progress Tracker */}
        <div className="no-print" style={{ marginBottom: 24 }}>
          <div
            style={{
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'center',
              marginBottom: 8,
            }}
          >
            <Text strong style={{ fontSize: 13.5 }}>
              章节执行进度（{doneCount}/{sections.length || '?'} 完成
              {failedCount > 0 ? `，${failedCount} 局部降级` : ''}）
            </Text>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {pct}%
            </Text>
          </div>
          <Progress
            percent={pct}
            status={report.status === 'failed' ? 'exception' : isInProgress ? 'active' : 'success'}
            showInfo={false}
          />

          {sections.length > 0 && (
            <div
              style={{
                display: 'grid',
                gridTemplateColumns: 'repeat(auto-fill, minmax(240px, 1fr))',
                gap: 10,
                marginTop: 14,
              }}
            >
              {sections.map((sec) => {
                const sm = STATUS_META[sec.status] ?? {
                  label: sec.status,
                  color: 'default',
                };
                return (
                  <div
                    key={sec.id}
                    style={{
                      padding: '10px 12px',
                      borderRadius: 10,
                      border: '1px solid #e2e8f0',
                      background:
                        sec.status === 'failed'
                          ? '#fffbeb'
                          : sec.status === 'done'
                            ? '#f0fdf4'
                            : '#f8fafc',
                    }}
                  >
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 6,
                        marginBottom: 4,
                      }}
                    >
                      <Text strong style={{ fontSize: 13 }} ellipsis>
                        {sec.idx + 1}. {sec.title}
                      </Text>
                      <Tag
                        color={sm.color}
                        style={{ marginInlineEnd: 0, fontSize: 11, flexShrink: 0 }}
                        icon={
                          sec.status === 'running' ? (
                            <LoadingOutlined />
                          ) : sec.status === 'done' ? (
                            <CheckCircleOutlined />
                          ) : sec.status === 'failed' ? (
                            <CloseCircleOutlined />
                          ) : undefined
                        }
                      >
                        {sm.label}
                      </Tag>
                    </div>
                    <Text
                      type="secondary"
                      style={{
                        fontSize: 11.5,
                        display: '-webkit-box',
                        WebkitLineClamp: 2,
                        WebkitBoxOrient: 'vertical',
                        overflow: 'hidden',
                      }}
                    >
                      {sec.error ? `降级提示：${sec.error}` : sec.sub_query}
                    </Text>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {/* Executive Summary */}
        {report.content_json?.executive_summary && (
          <Alert
            type="info"
            showIcon
            style={{ marginBottom: 20, borderRadius: 10 }}
            title="执行摘要 (Executive Summary)"
            description={
              <MarkdownContent content={report.content_json.executive_summary} />
            }
          />
        )}

        {/* Render Per-section Charts & Rich Analysis if present */}
        {sections.length > 0 && sections.some((s) => s.result_json) ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 22 }}>
            {sections.map((sec) => {
              const res = sec.result_json;
              const secText =
                res?.answer || res?.content || res?.summary || '';
              const secCharts = Array.isArray(res?.charts) ? res.charts : [];
              const rawSecDatasets = res?.datasets;
              const secDatasets = Array.isArray(rawSecDatasets)
                ? rawSecDatasets
                : rawSecDatasets && typeof rawSecDatasets === 'object'
                  ? Object.entries(rawSecDatasets).map(([k, v]) => ({
                      ...v,
                      dataset_id: v.dataset_id || k,
                      row_count: Number(v.row_count ?? 0),
                      columns: Array.isArray(v.columns) ? v.columns : [],
                    }))
                  : [];
              return (
                <div
                  key={sec.id}
                  style={{
                    borderTop: '1px solid #f1f5f9',
                    paddingTop: 18,
                  }}
                >
                  <Title level={4} style={{ marginTop: 0, marginBottom: 10 }}>
                    {sec.idx + 1}. {sec.title}
                  </Title>

                  {sec.status === 'failed' ? (
                    <Alert
                      type="warning"
                      showIcon
                      title="该维度暂无足够数据（章节局部故障已隔离，不影响其余章节交付）"
                      description={sec.error ?? undefined}
                    />
                  ) : secText ? (
                    <MarkdownContent content={secText} />
                  ) : (
                    <Text type="secondary">章节分析进行中…</Text>
                  )}

                  {secCharts.map((ch) => (
                    <ChartCard key={ch.chart_id} chart={ch} height={300} />
                  ))}

                  {secDatasets.map((ds) => (
                    <DataTable key={ds.dataset_id} dataset={ds} />
                  ))}
                </div>
              );
            })}
          </div>
        ) : fullMarkdown ? (
          <MarkdownContent content={fullMarkdown} />
        ) : isInProgress ? (
          <div style={{ textAlign: 'center', padding: '40px 0' }}>
            <Spin tip="Celery Worker 正在并发分析各章节并校验数据口径…" />
          </div>
        ) : (
          <Empty description="暂无研报正文内容" />
        )}
      </Card>
    </div>
  );
}

export default function ReportsPage() {
  const { id: reportId } = useParams<{ id?: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [modalOpen, setModalOpen] = useState(false);
  const [form] = Form.useForm<{ topic: string; period: string }>();

  const { data: reports = [], isLoading, refetch } = useQuery({
    queryKey: ['reports'],
    queryFn: listReportsApi,
    enabled: !reportId,
    refetchInterval: (query) => {
      const list = query.state.data ?? [];
      return list.some((r) => !['done', 'failed'].includes(r.status)) ? 6000 : false;
    },
  });

  const createMutation = useMutation({
    mutationFn: createReportApi,
    onSuccess: (created) => {
      queryClient.invalidateQueries({ queryKey: ['reports'] });
      setModalOpen(false);
      form.resetFields();
      message.success('研报任务已提交，正在规划章节大纲…');
      navigate(`/reports/${created.id}`);
    },
    onError: (err) => message.error(extractErrorMessage(err, '创建研报失败')),
  });

  if (reportId) {
    return <ReportDetailView reportId={reportId} />;
  }

  const columns: ColumnsType<Report> = [
    {
      title: '研报主题',
      dataIndex: 'topic',
      key: 'topic',
      render: (topic: string, record) => (
        <Space orientation="vertical" size={2}>
          <Button
            type="link"
            style={{ padding: 0, fontWeight: 600, height: 'auto' }}
            onClick={() => navigate(`/reports/${record.id}`)}
          >
            {topic}
          </Button>
          <span className="bi-mono" style={{ fontSize: 11, color: '#94a3b8' }}>
            {record.id}
          </span>
        </Space>
      ),
    },
    {
      title: '分析周期',
      dataIndex: 'period',
      key: 'period',
      width: 210,
      render: (p: string) => <Tag>{p}</Tag>,
    },
    {
      title: '章节进度',
      key: 'progress',
      width: 170,
      render: (_: unknown, record) => {
        const secs = record.sections ?? [];
        const done = secs.filter((s) => s.status === 'done').length;
        const pct =
          record.status === 'done'
            ? 100
            : secs.length > 0
              ? Math.round((done / secs.length) * 100)
              : 0;
        return (
          <Space size={8} style={{ width: '100%' }}>
            <Progress percent={pct} size="small" style={{ width: 90, marginBottom: 0 }} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              {done}/{secs.length}
            </Text>
          </Space>
        );
      },
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 140,
      render: (status: string) => {
        const meta = STATUS_META[status] ?? { label: status, color: 'default' };
        return (
          <Tag color={meta.color}>
            {!['done', 'failed'].includes(status) && (
              <SyncOutlined spin style={{ marginRight: 4 }} />
            )}
            {meta.label}
          </Tag>
        );
      },
    },
    {
      title: '创建时间',
      dataIndex: 'created_at',
      key: 'created_at',
      width: 170,
      render: (t: string) => (
        <span style={{ fontSize: 12.5, color: '#64748b' }}>
          {dayjs(t).format('YYYY-MM-DD HH:mm')}
        </span>
      ),
    },
    {
      title: '操作',
      key: 'actions',
      width: 170,
      render: (_: unknown, record) => (
        <Space size={6}>
          <Button size="small" onClick={() => navigate(`/reports/${record.id}`)}>
            查看详情
          </Button>
          {record.status === 'done' && (
            <Button
              size="small"
              icon={<DownloadOutlined />}
              onClick={() => void downloadReportMarkdownApi(record.id, record.topic)}
            >
              MD
            </Button>
          )}
        </Space>
      ),
    },
  ];

  return (
    <div style={{ maxWidth: 1180, margin: '0 auto' }}>
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          marginBottom: 18,
          flexWrap: 'wrap',
          gap: 12,
        }}
      >
        <div>
          <Title level={4} style={{ margin: 0 }}>
            <FileTextOutlined style={{ color: '#2563eb', marginRight: 8 }} />
            异步经营研报
          </Title>
          <Text type="secondary" style={{ fontSize: 13 }}>
            基于 Celery Chord 自动拆分章节并发分析、执行口径校验并生成可打印/导出的经营报告
          </Text>
        </div>

        <Space size={8}>
          <Button icon={<ReloadOutlined />} onClick={() => void refetch()}>
            刷新
          </Button>
          <Button
            type="primary"
            icon={<PlusOutlined />}
            onClick={() => setModalOpen(true)}
          >
            新建经营研报
          </Button>
        </Space>
      </div>

      <Card style={{ borderRadius: 12, borderColor: '#e5e9f2' }}>
        <Table
          rowKey="id"
          columns={columns}
          dataSource={reports}
          loading={isLoading}
          pagination={{ pageSize: 10 }}
          locale={{
            emptyText: (
              <Empty description="暂无研报，点击右上角「新建经营研报」体验多章节并发生成" />
            ),
          }}
        />
      </Card>

      <Modal
        title="新建异步经营研报"
        open={modalOpen}
        onCancel={() => setModalOpen(false)}
        confirmLoading={createMutation.isPending}
        okText="立即生成"
        onOk={() => form.submit()}
      >
        <div style={{ marginBottom: 14 }}>
          <Text type="secondary" style={{ fontSize: 12, display: 'block', marginBottom: 8 }}>
            快捷主题模板：
          </Text>
          <Space size={[6, 6]} wrap>
            {REPORT_TEMPLATES.map((tpl) => (
              <Button
                key={tpl.topic}
                size="small"
                style={{ borderRadius: 999, fontSize: 12 }}
                onClick={() => form.setFieldsValue(tpl)}
              >
                {tpl.topic}
              </Button>
            ))}
          </Space>
        </div>

        <Form
          form={form}
          layout="vertical"
          onFinish={(vals) => createMutation.mutate(vals)}
        >
          <Form.Item
            label="研报主题"
            name="topic"
            rules={[{ required: true, message: '请输入研报主题' }]}
          >
            <Input placeholder="例如：2018 Q2 经营与履约质量复盘" />
          </Form.Item>
          <Form.Item
            label="分析周期"
            name="period"
            rules={[{ required: true, message: '请输入分析周期' }]}
          >
            <Input placeholder="例如：2018-04-01 ~ 2018-06-30" />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
