import { useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Drawer,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Radio,
  Row,
  Select,
  Space,
  Statistic,
  Steps,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd';
import {
  AlertOutlined,
  BellOutlined,
  CheckCircleOutlined,
  ClockCircleOutlined,
  DeleteOutlined,
  HistoryOutlined,
  PlayCircleOutlined,
  PlusOutlined,
  ReloadOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import dayjs from 'dayjs';
import { extractErrorMessage } from '@/api/client';
import {
  createMonitorApi,
  deleteMonitorApi,
  draftMonitorApi,
  listMonitorAlertsApi,
  listMonitorsApi,
  triggerMonitorApi,
  updateMonitorApi,
} from '@/api/endpoints';
import { EChartCanvas } from '@/components/EChartCanvas';
import { MarkdownContent } from '@/components/MarkdownContent';
import { SqlBlock } from '@/components/SqlBlock';
import type { AlertEvent, MonitorDraft, MonitorRule } from '@/types';

const { Title, Text } = Typography;

const NL_EXAMPLES = [
  '7日物流延期率超过12%时告警',
  '近7天差评率超过18%时触发预警',
  '圣保罗州7日GMV低于50000时告警',
  '最近7日平均履约时长超过15天时通知',
];

const NOTIFY_META: Record<string, { label: string; color: string }> = {
  sent: { label: '已推送', color: 'success' },
  pending: { label: '待推送', color: 'processing' },
  failed: { label: '推送失败', color: 'error' },
  skipped: { label: '未配置 Webhook', color: 'default' },
};

function formatMetricValue(val: number | null | undefined): string {
  if (val === null || val === undefined || Number.isNaN(val)) return '—';
  if (Math.abs(val) <= 1 && val !== 0) {
    return `${(val * 100).toFixed(2)}% (${val.toFixed(4)})`;
  }
  return val.toLocaleString('zh-CN', { maximumFractionDigits: 4 });
}

export default function MonitorsPage() {
  const queryClient = useQueryClient();

  // Wizard state
  const [wizardOpen, setWizardOpen] = useState(false);
  const [wizardStep, setWizardStep] = useState(0);
  const [nlText, setNlText] = useState('');
  const [draft, setDraft] = useState<MonitorDraft | null>(null);
  const [confirmForm] = Form.useForm<{
    name: string;
    operator: '>' | '>=' | '<' | '<=' | '==';
    threshold: number;
    cron: string;
    sql: string;
    time_source: 'sim' | 'real';
    cooldown_minutes: number;
    auto_diagnose: boolean;
    webhook_url: string;
  }>();

  // Alerts Drawer state
  const [alertsRule, setAlertsRule] = useState<MonitorRule | null>(null);
  const [selectedAlert, setSelectedAlert] = useState<AlertEvent | null>(null);
  const [triggeringId, setTriggeringId] = useState<number | null>(null);

  const { data: rules = [], isLoading, refetch } = useQuery({
    queryKey: ['monitors'],
    queryFn: listMonitorsApi,
  });

  const { data: alerts = [], isLoading: alertsLoading, refetch: refetchAlerts } = useQuery({
    queryKey: ['monitor-alerts', alertsRule?.id],
    queryFn: () => listMonitorAlertsApi(alertsRule!.id),
    enabled: Boolean(alertsRule),
  });

  const draftMutation = useMutation({
    mutationFn: (text: string) => draftMonitorApi(text),
    onSuccess: (res) => {
      setDraft(res);
      confirmForm.setFieldsValue({
        name: res.name,
        operator: res.operator,
        threshold: res.threshold,
        cron: res.cron || '0 0 * * *',
        sql: res.sql,
        time_source: 'sim',
        cooldown_minutes: 1440,
        auto_diagnose: true,
        webhook_url: '',
      });
      setWizardStep(1);
    },
    onError: (err) => message.error(extractErrorMessage(err, '生成规则草稿失败')),
  });

  const createMutation = useMutation({
    mutationFn: createMonitorApi,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['monitors'] });
      message.success('监控规则已创建');
      closeWizard();
    },
    onError: (err) => message.error(extractErrorMessage(err, '保存规则失败')),
  });

  const toggleMutation = useMutation({
    mutationFn: ({ id, is_active }: { id: number; is_active: boolean }) =>
      updateMonitorApi(id, { is_active }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['monitors'] });
    },
    onError: (err) => message.error(extractErrorMessage(err, '更新规则状态失败')),
  });

  const deleteMutation = useMutation({
    mutationFn: (id: number) => deleteMonitorApi(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['monitors'] });
      message.success('规则已删除');
    },
    onError: (err) => message.error(extractErrorMessage(err, '删除规则失败')),
  });

  const handleTrigger = async (rule: MonitorRule) => {
    setTriggeringId(rule.id);
    try {
      const res = await triggerMonitorApi(rule.id);
      await queryClient.invalidateQueries({ queryKey: ['monitors'] });
      if (alertsRule?.id === rule.id) {
        await refetchAlerts();
      }
      const triggered = Boolean(res.triggered || res.alert_created);
      message.success(
        triggered
          ? `规则「${rule.name}」已触发告警（当前值: ${String(res.value ?? '—')}）`
          : `巡检完成（当前值: ${String(res.value ?? '—')}，未超过阈值或处于冷却期）`,
      );
    } catch (err) {
      message.error(extractErrorMessage(err, '手动触发失败'));
    } finally {
      setTriggeringId(null);
    }
  };

  const closeWizard = () => {
    setWizardOpen(false);
    setWizardStep(0);
    setNlText('');
    setDraft(null);
    confirmForm.resetFields();
  };

  const watchedThreshold = Form.useWatch('threshold', confirmForm);

  const trendChartOption = useMemo(() => {
    const seriesData = draft?.trend_14d ?? draft?.trend ?? draft?.preview_series ?? [];
    const dates = seriesData.map((p) => p.date);
    const values = seriesData.map((p) => p.value);
    const thresholdNum =
      typeof watchedThreshold === 'number' ? watchedThreshold : draft?.threshold;

    return {
      tooltip: { trigger: 'axis' },
      grid: { left: 52, right: 24, top: 28, bottom: 32 },
      xAxis: {
        type: 'category',
        data: dates,
        axisLabel: { fontSize: 11, color: '#64748b' },
      },
      yAxis: {
        type: 'value',
        splitLine: { lineStyle: { color: '#f1f5f9' } },
        axisLabel: { fontSize: 11, color: '#64748b' },
      },
      series: [
        {
          name: draft?.metric || '指标走势',
          type: 'line',
          smooth: true,
          data: values,
          lineStyle: { color: '#2563eb', width: 2.5 },
          itemStyle: { color: '#2563eb' },
          areaStyle: {
            color: 'rgba(37, 99, 235, 0.1)',
          },
          markLine:
            thresholdNum !== undefined
              ? {
                  silent: true,
                  symbol: 'none',
                  lineStyle: { color: '#ef4444', type: 'dashed', width: 2 },
                  label: {
                    formatter: `阈值 ${thresholdNum}`,
                    color: '#ef4444',
                    fontSize: 11,
                  },
                  data: [{ yAxis: thresholdNum }],
                }
              : undefined,
        },
      ],
    };
  }, [draft, watchedThreshold]);

  const columns: ColumnsType<MonitorRule> = [
    {
      title: '规则名称',
      dataIndex: 'name',
      key: 'name',
      render: (name: string, record) => (
        <div>
          <Text strong style={{ fontSize: 13.5 }}>
            {name}
          </Text>
          <div style={{ fontSize: 12, color: '#64748b', marginTop: 2 }}>
            {record.nl_text}
          </div>
        </div>
      ),
    },
    {
      title: '阈值条件',
      key: 'condition',
      width: 140,
      render: (_: unknown, r) => (
        <Tag color="volcano" className="bi-mono">
          {r.operator} {r.threshold}
        </Tag>
      ),
    },
    {
      title: '最近检测值',
      dataIndex: 'last_value',
      key: 'last_value',
      width: 150,
      render: (val: number | null | undefined) => (
        <span className="bi-mono" style={{ fontSize: 12.5 }}>
          {formatMetricValue(val)}
        </span>
      ),
    },
    {
      title: '时间基准 / Cron',
      key: 'schedule',
      width: 180,
      render: (_: unknown, r) => (
        <Space orientation="vertical" size={2}>
          <Tag
            icon={<ClockCircleOutlined />}
            color={r.time_source === 'sim' ? 'purple' : 'blue'}
            style={{ marginInlineEnd: 0 }}
          >
            {r.time_source === 'sim' ? '模拟时钟回放' : '真实时间'}
          </Tag>
          <span className="bi-mono" style={{ fontSize: 11.5, color: '#64748b' }}>
            {r.cron} · 冷却 {r.cooldown_minutes}m
          </span>
        </Space>
      ),
    },
    {
      title: '启用',
      dataIndex: 'is_active',
      key: 'is_active',
      width: 80,
      render: (active: boolean, r) => (
        <Switch
          size="small"
          checked={active}
          onChange={(checked) =>
            toggleMutation.mutate({ id: r.id, is_active: checked })
          }
        />
      ),
    },
    {
      title: '操作',
      key: 'actions',
      width: 240,
      render: (_: unknown, r) => (
        <Space size={6}>
          <Tooltip title="立即执行一次巡检 (纯 SQL，0 次 LLM)">
            <Button
              size="small"
              icon={<PlayCircleOutlined />}
              loading={triggeringId === r.id}
              onClick={() => void handleTrigger(r)}
            >
              触发
            </Button>
          </Tooltip>
          <Button
            size="small"
            icon={<HistoryOutlined />}
            onClick={() => {
              setAlertsRule(r);
              setSelectedAlert(null);
            }}
          >
            告警历史
          </Button>
          <Popconfirm
            title="确认删除此监控规则？"
            okText="删除"
            cancelText="取消"
            onConfirm={() => deleteMutation.mutate(r.id)}
          >
            <Button size="small" danger icon={<DeleteOutlined />} />
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const alertColumns: ColumnsType<AlertEvent> = [
    {
      title: '触发窗口',
      dataIndex: 'window_start',
      key: 'window_start',
      width: 155,
      render: (v: string) => (
        <span className="bi-mono" style={{ fontSize: 12 }}>
          {dayjs(v).format('YYYY-MM-DD HH:mm')}
        </span>
      ),
    },
    {
      title: '实际值 vs 阈值',
      key: 'val',
      width: 170,
      render: (_: unknown, a) => (
        <Space size={4}>
          <Text strong style={{ color: '#dc2626' }} className="bi-mono">
            {Number(a.value).toFixed(4)}
          </Text>
          <Text type="secondary">/</Text>
          <span className="bi-mono">{a.threshold}</span>
        </Space>
      ),
    },
    {
      title: '推送状态',
      dataIndex: 'notify_status',
      key: 'notify_status',
      width: 110,
      render: (st: string) => {
        const meta = NOTIFY_META[st] ?? { label: st, color: 'default' };
        return <Tag color={meta.color}>{meta.label}</Tag>;
      },
    },
    {
      title: '自动诊断',
      key: 'diag',
      render: (_: unknown, a) =>
        a.diagnosis_summary || a.diagnosis_run_id ? (
          <Button size="small" type="link" onClick={() => setSelectedAlert(a)}>
            查看诊断结论
          </Button>
        ) : (
          <Text type="secondary" style={{ fontSize: 12 }}>
            无诊断记录
          </Text>
        ),
    },
  ];

  return (
    <div style={{ maxWidth: 1200, margin: '0 auto' }}>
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
            <AlertOutlined style={{ color: '#2563eb', marginRight: 8 }} />
            智能监控预警与历史回放
          </Title>
          <Text type="secondary" style={{ fontSize: 13 }}>
            自然语言自动生成基于 dw.sim_now() 的安全 SQL 监控规则、14 天走势试跑与 SSRF 安全 Webhook 推送
          </Text>
        </div>

        <Space size={8}>
          <Button icon={<ReloadOutlined />} onClick={() => void refetch()}>
            刷新
          </Button>
          <Button
            type="primary"
            icon={<PlusOutlined />}
            onClick={() => setWizardOpen(true)}
          >
            新建监控规则
          </Button>
        </Space>
      </div>

      <Card style={{ borderRadius: 12, borderColor: '#e5e9f2' }}>
        <Table
          rowKey="id"
          columns={columns}
          dataSource={rules}
          loading={isLoading}
          pagination={{ pageSize: 10 }}
          expandable={{
            expandedRowRender: (r) => (
              <div style={{ padding: '4px 0' }}>
                <SqlBlock sql={r.sql} channel="sql" defaultOpen />
                {r.webhook_url && (
                  <div style={{ marginTop: 8, fontSize: 12, color: '#64748b' }}>
                    Webhook: <span className="bi-mono">{r.webhook_url}</span>
                  </div>
                )}
              </div>
            ),
          }}
          locale={{
            emptyText: (
              <Empty description="暂无监控规则，点击「新建监控规则」用自然语言一键配置" />
            ),
          }}
        />
      </Card>

      {/* NL Creation Wizard Modal */}
      <Modal
        title="自然语言创建监控规则向导"
        open={wizardOpen}
        onCancel={closeWizard}
        width={780}
        footer={null}
        destroyOnHidden
      >
        <Steps
          size="small"
          current={wizardStep}
          style={{ marginBottom: 22, marginTop: 8 }}
          items={[
            { title: '描述预警需求', icon: <ThunderboltOutlined /> },
            { title: '走势预览与确认配置', icon: <CheckCircleOutlined /> },
          ]}
        />

        {wizardStep === 0 && (
          <div>
            <Text strong style={{ display: 'block', marginBottom: 8 }}>
              用一句话描述您想监控的指标与告警阈值：
            </Text>
            <Input.TextArea
              rows={3}
              value={nlText}
              onChange={(e) => setNlText(e.target.value)}
              placeholder="例如：7日物流延期率超过12%时告警"
              style={{ marginBottom: 12 }}
            />

            <div style={{ marginBottom: 18 }}>
              <Text type="secondary" style={{ fontSize: 12, display: 'block', marginBottom: 6 }}>
                快捷示例：
              </Text>
              <Space size={[6, 6]} wrap>
                {NL_EXAMPLES.map((ex) => (
                  <Button
                    key={ex}
                    size="small"
                    style={{ borderRadius: 999, fontSize: 12 }}
                    onClick={() => setNlText(ex)}
                  >
                    {ex}
                  </Button>
                ))}
              </Space>
            </div>

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              <Button onClick={closeWizard}>取消</Button>
              <Button
                type="primary"
                loading={draftMutation.isPending}
                disabled={nlText.trim().length < 2}
                onClick={() => draftMutation.mutate(nlText.trim())}
              >
                生成规则草稿并试跑 14 天走势 →
              </Button>
            </div>
          </div>
        )}

        {wizardStep === 1 && draft && (
          <div>
            <Row gutter={12} style={{ marginBottom: 14 }}>
              <Col span={8}>
                <Card size="small" style={{ background: '#f8fafc', borderRadius: 10 }}>
                  <Statistic
                    title="当前基线值 (基于 sim_now)"
                    value={
                      draft.baseline_value !== null && draft.baseline_value !== undefined
                        ? Number(draft.baseline_value.toFixed(4))
                        : '—'
                    }
                  />
                </Card>
              </Col>
              <Col span={8}>
                <Card size="small" style={{ background: '#f8fafc', borderRadius: 10 }}>
                  <Statistic
                    title="提取阈值"
                    value={`${draft.operator} ${draft.threshold}`}
                  />
                </Card>
              </Col>
              <Col span={8}>
                <Card size="small" style={{ background: '#f8fafc', borderRadius: 10 }}>
                  <Statistic
                    title="当前是否触发"
                    value={draft.would_trigger_now ? '会立即触发' : '正常未越界'}
                    valueStyle={{
                      color: draft.would_trigger_now ? '#dc2626' : '#059669',
                      fontSize: 18,
                    }}
                  />
                </Card>
              </Col>
            </Row>

            <Card
              size="small"
              title="近 14 天指标趋势与阈值基线预览"
              style={{ marginBottom: 14, borderRadius: 10 }}
            >
              {(draft.trend_14d ?? draft.trend ?? []).length > 0 ? (
                <EChartCanvas option={trendChartOption} height={220} />
              ) : (
                <Empty
                  image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description="当前模拟时间窗口暂无 14 天趋势样本"
                />
              )}
            </Card>

            <Form
              form={confirmForm}
              layout="vertical"
              onFinish={(vals) => {
                createMutation.mutate({
                  name: vals.name,
                  nl_text: draft.nl_text || nlText,
                  dsl_json: draft.dsl_json,
                  sql: vals.sql,
                  operator: vals.operator,
                  threshold: vals.threshold,
                  cron: vals.cron,
                  time_source: vals.time_source,
                  cooldown_minutes: vals.cooldown_minutes,
                  auto_diagnose: vals.auto_diagnose,
                  webhook_url: vals.webhook_url?.trim() || null,
                });
              }}
            >
              <Row gutter={12}>
                <Col span={12}>
                  <Form.Item
                    label="规则名称"
                    name="name"
                    rules={[{ required: true, message: '请输入规则名称' }]}
                  >
                    <Input />
                  </Form.Item>
                </Col>
                <Col span={6}>
                  <Form.Item label="运算符" name="operator" rules={[{ required: true }]}>
                    <Select
                      options={[
                        { value: '>', label: '>' },
                        { value: '>=', label: '>=' },
                        { value: '<', label: '<' },
                        { value: '<=', label: '<=' },
                        { value: '==', label: '==' },
                      ]}
                    />
                  </Form.Item>
                </Col>
                <Col span={6}>
                  <Form.Item label="阈值" name="threshold" rules={[{ required: true }]}>
                    <InputNumber style={{ width: '100%' }} step={0.01} />
                  </Form.Item>
                </Col>
              </Row>

              <Row gutter={12}>
                <Col span={8}>
                  <Form.Item label="时间基准" name="time_source">
                    <Radio.Group optionType="button" buttonStyle="solid">
                      <Radio.Button value="sim">模拟回放 (sim)</Radio.Button>
                      <Radio.Button value="real">真实 (real)</Radio.Button>
                    </Radio.Group>
                  </Form.Item>
                </Col>
                <Col span={8}>
                  <Form.Item label="Cron 表达式" name="cron" rules={[{ required: true }]}>
                    <Input className="bi-mono" />
                  </Form.Item>
                </Col>
                <Col span={8}>
                  <Form.Item label="冷却时间 (分钟)" name="cooldown_minutes">
                    <InputNumber min={0} style={{ width: '100%' }} />
                  </Form.Item>
                </Col>
              </Row>

              <Row gutter={12}>
                <Col span={16}>
                  <Form.Item
                    label="Webhook 通知地址（可选，经 SSRF 安全校验）"
                    name="webhook_url"
                  >
                    <Input
                      placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/... 或本地白名单 Mock"
                      prefix={<BellOutlined style={{ color: '#94a3b8' }} />}
                    />
                  </Form.Item>
                </Col>
                <Col span={8}>
                  <Form.Item
                    label="告警后自动 AI 归因诊断"
                    name="auto_diagnose"
                    valuePropName="checked"
                  >
                    <Switch checkedChildren="开启" unCheckedChildren="关闭" />
                  </Form.Item>
                </Col>
              </Row>

              <Form.Item
                label="检测 SQL（必须基于 dw.sim_now()，已过安全检查）"
                name="sql"
                rules={[{ required: true, message: 'SQL 不能为空' }]}
              >
                <Input.TextArea
                  rows={4}
                  className="bi-mono"
                  style={{ fontSize: 12 }}
                />
              </Form.Item>

              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <Button onClick={() => setWizardStep(0)}>← 返回修改描述</Button>
                <Space>
                  <Button onClick={closeWizard}>取消</Button>
                  <Button
                    type="primary"
                    htmlType="submit"
                    loading={createMutation.isPending}
                  >
                    确认保存规则
                  </Button>
                </Space>
              </div>
            </Form>
          </div>
        )}
      </Modal>

      {/* Alert History & Diagnosis Drawer */}
      <Drawer
        title={alertsRule ? `告警历史 · ${alertsRule.name}` : '告警历史'}
        open={Boolean(alertsRule)}
        onClose={() => {
          setAlertsRule(null);
          setSelectedAlert(null);
        }}
        size="large"
        extra={
          <Button size="small" icon={<ReloadOutlined />} onClick={() => void refetchAlerts()}>
            刷新
          </Button>
        }
      >
        <Table
          size="small"
          rowKey="id"
          columns={alertColumns}
          dataSource={alerts}
          loading={alertsLoading}
          pagination={{ pageSize: 8 }}
          locale={{ emptyText: <Empty description="暂无触发的告警记录" /> }}
        />

        {selectedAlert && (
          <Card
            size="small"
            style={{
              marginTop: 18,
              borderRadius: 12,
              borderColor: '#bfdbfe',
              background: '#fafcff',
            }}
            title="告警自动诊断报告"
          >
            <Descriptions size="small" column={2} style={{ marginBottom: 12 }}>
              <Descriptions.Item label="窗口时间">
                {dayjs(selectedAlert.window_start).format('YYYY-MM-DD HH:mm')}
              </Descriptions.Item>
              <Descriptions.Item label="触发指标">
                {selectedAlert.value} (阈值 {selectedAlert.threshold})
              </Descriptions.Item>
              <Descriptions.Item label="诊断 Run ID">
                <span className="bi-mono">{selectedAlert.diagnosis_run_id ?? '—'}</span>
              </Descriptions.Item>
              <Descriptions.Item label="通知状态">
                {selectedAlert.notify_status}
              </Descriptions.Item>
            </Descriptions>

            {selectedAlert.diagnosis_summary ? (
              <MarkdownContent content={selectedAlert.diagnosis_summary} />
            ) : (
              <Alert
                type="info"
                showIcon
                title="诊断任务正在后台运行或尚未生成文本摘要，请稍后刷新查看。"
              />
            )}
          </Card>
        )}
      </Drawer>
    </div>
  );
}
