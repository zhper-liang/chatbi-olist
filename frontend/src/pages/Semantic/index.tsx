import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Button,
  Card,
  Empty,
  Form,
  Input,
  Modal,
  Popconfirm,
  Segmented,
  Select,
  Space,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from 'antd';
import {
  ApartmentOutlined,
  CheckOutlined,
  CloseOutlined,
  PlusOutlined,
  ReloadOutlined,
  SearchOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import dayjs from 'dayjs';
import { extractErrorMessage } from '@/api/client';
import {
  approveFewshotApi,
  createMetricApi,
  listFewshotsApi,
  listMetricsApi,
  rejectFewshotApi,
  searchValuesApi,
} from '@/api/endpoints';
import { SqlBlock } from '@/components/SqlBlock';
import type { FewshotExample, MetricDef, ValueIndexItem } from '@/types';

const { Title, Text } = Typography;

const DW_VIEWS = [
  'dw.order_item_detail',
  'dw.order_detail',
  'dw.review_detail',
  'dw.seller_detail',
];

const FEWSHOT_STATUS_META: Record<string, { label: string; color: string }> = {
  pending: { label: '待审核', color: 'warning' },
  approved: { label: '已通过', color: 'success' },
  rejected: { label: '已拒绝', color: 'error' },
};

export default function SemanticPage() {
  const queryClient = useQueryClient();

  // Tab 1: Metrics
  const [metricModalOpen, setMetricModalOpen] = useState(false);
  const [metricSearch, setMetricSearch] = useState('');
  const [metricForm] = Form.useForm<{
    name: string;
    label: string;
    aliasesStr: string;
    base: string;
    type: 'standard' | 'ratio' | 'custom_sql';
    expr?: string;
    numerator?: string;
    denominator?: string;
    template?: string;
    defaultFiltersStr?: string;
    time_field: string;
    dimensionsStr: string;
  }>();
  const metricType = Form.useWatch('type', metricForm) ?? 'standard';

  // Tab 2: Value Index search
  const [valueQuery, setValueQuery] = useState('');
  const [submittedValueQuery, setSubmittedValueQuery] = useState('');

  // Tab 3: Few-shot queue
  const [fewshotStatus, setFewshotStatus] = useState<string>('pending');

  const {
    data: metrics = [],
    isLoading: metricsLoading,
    refetch: refetchMetrics,
  } = useQuery({
    queryKey: ['semantic-metrics'],
    queryFn: listMetricsApi,
  });

  const { data: values = [], isLoading: valuesLoading } = useQuery({
    queryKey: ['semantic-values', submittedValueQuery],
    queryFn: () => searchValuesApi(submittedValueQuery),
  });

  const {
    data: fewshots = [],
    isLoading: fewshotsLoading,
    refetch: refetchFewshots,
  } = useQuery({
    queryKey: ['fewshots', fewshotStatus],
    queryFn: () => listFewshotsApi(fewshotStatus),
  });

  const createMetricMutation = useMutation({
    mutationFn: createMetricApi,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['semantic-metrics'] });
      setMetricModalOpen(false);
      metricForm.resetFields();
      message.success('指标已注册并同步至向量语义库');
    },
    onError: (err) => message.error(extractErrorMessage(err, '新增指标失败')),
  });

  const approveMutation = useMutation({
    mutationFn: approveFewshotApi,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['fewshots'] });
      message.success('已审核通过并生成 bge-m3 向量索引');
    },
    onError: (err) => message.error(extractErrorMessage(err, '审核失败')),
  });

  const rejectMutation = useMutation({
    mutationFn: rejectFewshotApi,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['fewshots'] });
      message.info('已拒绝该条 Few-shot');
    },
    onError: (err) => message.error(extractErrorMessage(err, '操作失败')),
  });

  const filteredMetrics = metrics.filter((m) => {
    const q = metricSearch.trim().toLowerCase();
    if (!q) return true;
    return (
      m.name.toLowerCase().includes(q) ||
      m.label.toLowerCase().includes(q) ||
      (m.aliases ?? []).some((a) => a.toLowerCase().includes(q)) ||
      m.base.toLowerCase().includes(q)
    );
  });

  const metricColumns: ColumnsType<MetricDef> = [
    {
      title: '指标标识',
      dataIndex: 'name',
      key: 'name',
      width: 170,
      render: (name: string, m) => (
        <div>
          <span className="bi-mono" style={{ fontWeight: 600, color: '#1d4ed8' }}>
            {name}
          </span>
          <div style={{ fontSize: 12, color: '#475569' }}>{m.label}</div>
        </div>
      ),
    },
    {
      title: '底层视图 (粒度)',
      dataIndex: 'base',
      key: 'base',
      width: 185,
      render: (base: string) => (
        <Tag color="geekblue" className="bi-mono">
          {base}
        </Tag>
      ),
    },
    {
      title: '口径表达式',
      key: 'expr',
      render: (_: unknown, m) => (
        <span className="bi-mono" style={{ fontSize: 12, color: '#0f172a' }}>
          {m.type === 'ratio'
            ? `${m.numerator} / NULLIF(${m.denominator}, 0)`
            : m.type === 'custom_sql'
              ? `template: ${m.template}`
              : m.expr}
        </span>
      ),
    },
    {
      title: '业务别名',
      dataIndex: 'aliases',
      key: 'aliases',
      render: (aliases: string[] = []) => (
        <Space size={[4, 4]} wrap>
          {aliases.map((a) => (
            <Tag key={a} style={{ marginInlineEnd: 0, fontSize: 11 }}>
              {a}
            </Tag>
          ))}
        </Space>
      ),
    },
    {
      title: '支持维度',
      dataIndex: 'dimensions',
      key: 'dimensions',
      render: (dims: string[] = []) => (
        <Space size={[4, 4]} wrap>
          {dims.map((d) => (
            <Tag key={d} color="blue" className="bi-mono" style={{ marginInlineEnd: 0, fontSize: 11 }}>
              {d}
            </Tag>
          ))}
        </Space>
      ),
    },
  ];

  const valueColumns: ColumnsType<ValueIndexItem> = [
    {
      title: '标准值',
      dataIndex: 'value',
      key: 'value',
      width: 220,
      render: (val: string) => <Text strong>{val}</Text>,
    },
    {
      title: '目标视图 / 字段',
      key: 'col',
      width: 240,
      render: (_: unknown, r) => (
        <span className="bi-mono" style={{ fontSize: 12 }}>
          {r.table_name}.{r.column_name}
        </span>
      ),
    },
    {
      title: '语言',
      dataIndex: 'lang',
      key: 'lang',
      width: 80,
      render: (l: string) => <Tag>{l || 'zh'}</Tag>,
    },
    {
      title: '多语别名映射',
      dataIndex: 'aliases',
      key: 'aliases',
      render: (aliases: string[] = []) => (
        <Space size={[4, 4]} wrap>
          {aliases.map((a) => (
            <Tag key={a} style={{ marginInlineEnd: 0, fontSize: 11 }}>
              {a}
            </Tag>
          ))}
        </Space>
      ),
    },
    {
      title: '混合召回分',
      key: 'score',
      width: 130,
      render: (_: unknown, r) =>
        typeof r.score === 'number' ? (
          <Tag color="green" className="bi-mono">
            RRF {r.score.toFixed(4)}
          </Tag>
        ) : (
          <Text type="secondary">—</Text>
        ),
    },
  ];

  const fewshotColumns: ColumnsType<FewshotExample> = [
    {
      title: 'ID',
      dataIndex: 'id',
      key: 'id',
      width: 70,
    },
    {
      title: '用户问题',
      dataIndex: 'question',
      key: 'question',
      render: (q: string, r) => (
        <div>
          <Text strong style={{ fontSize: 13.5 }}>
            {q}
          </Text>
          <div style={{ marginTop: 4 }}>
            <SqlBlock
              sql={r.sql ?? undefined}
              dsl={r.dsl_json ?? undefined}
              channel={r.dsl_json ? 'dsl' : 'sql'}
            />
          </div>
        </div>
      ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 120,
      render: (st: string, r) => {
        const meta = FEWSHOT_STATUS_META[st] ?? { label: st, color: 'default' };
        return (
          <Space orientation="vertical" size={4}>
            <Tag color={meta.color}>{meta.label}</Tag>
            {r.has_embedding && (
              <Tag color="cyan" style={{ fontSize: 11 }}>
                已向量化
              </Tag>
            )}
          </Space>
        );
      },
    },
    {
      title: '更新时间',
      dataIndex: 'updated_at',
      key: 'updated_at',
      width: 155,
      render: (t?: string) =>
        t ? (
          <span style={{ fontSize: 12, color: '#64748b' }}>
            {dayjs(t).format('YYYY-MM-DD HH:mm')}
          </span>
        ) : (
          '—'
        ),
    },
    {
      title: '审核操作',
      key: 'actions',
      width: 170,
      render: (_: unknown, r) => (
        <Space size={6}>
          <Button
            size="small"
            type="primary"
            icon={<CheckOutlined />}
            disabled={r.status === 'approved'}
            loading={approveMutation.isPending}
            onClick={() => approveMutation.mutate(r.id)}
          >
            通过
          </Button>
          <Popconfirm
            title="确认拒绝此条范例？"
            onConfirm={() => rejectMutation.mutate(r.id)}
          >
            <Button
              size="small"
              danger
              icon={<CloseOutlined />}
              disabled={r.status === 'rejected'}
            >
              拒绝
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const handleMetricSubmit = (vals: {
    name: string;
    label: string;
    aliasesStr: string;
    base: string;
    type: 'standard' | 'ratio' | 'custom_sql';
    expr?: string;
    numerator?: string;
    denominator?: string;
    template?: string;
    defaultFiltersStr?: string;
    time_field: string;
    dimensionsStr: string;
  }) => {
    const splitList = (s?: string) =>
      (s ?? '')
        .split(/[,，\n]/)
        .map((x) => x.trim())
        .filter(Boolean);

    createMetricMutation.mutate({
      name: vals.name.trim(),
      label: vals.label.trim(),
      aliases: splitList(vals.aliasesStr),
      base: vals.base,
      type: vals.type,
      expr: vals.type === 'standard' ? vals.expr?.trim() : undefined,
      numerator: vals.type === 'ratio' ? vals.numerator?.trim() : undefined,
      denominator: vals.type === 'ratio' ? vals.denominator?.trim() : undefined,
      template: vals.type === 'custom_sql' ? vals.template?.trim() : undefined,
      default_filters: splitList(vals.defaultFiltersStr),
      time_field: vals.time_field.trim() || 'purchase_ts',
      dimensions: splitList(vals.dimensionsStr),
    });
  };

  return (
    <div style={{ maxWidth: 1220, margin: '0 auto' }}>
      <div style={{ marginBottom: 18 }}>
        <Title level={4} style={{ margin: 0 }}>
          <ApartmentOutlined style={{ color: '#2563eb', marginRight: 8 }} />
          语义层管理与 Few-shot 审核（管理员）
        </Title>
        <Text type="secondary" style={{ fontSize: 13 }}>
          统一管理同粒度业务指标口径、三语值链接检索索引（pg_trgm + bge-m3 RRF）以及点赞回流的 Few-shot 范例审核队列
        </Text>
      </div>

      <Card style={{ borderRadius: 12, borderColor: '#e5e9f2' }}>
        <Tabs
          defaultActiveKey="metrics"
          items={[
            {
              key: 'metrics',
              label: `指标目录 (${metrics.length})`,
              children: (
                <div>
                  <div
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      gap: 12,
                      marginBottom: 14,
                      flexWrap: 'wrap',
                    }}
                  >
                    <Input
                      allowClear
                      prefix={<SearchOutlined style={{ color: '#94a3b8' }} />}
                      placeholder="按指标名称、别名或底层视图筛选…"
                      value={metricSearch}
                      onChange={(e) => setMetricSearch(e.target.value)}
                      style={{ maxWidth: 340 }}
                    />
                    <Space>
                      <Button icon={<ReloadOutlined />} onClick={() => void refetchMetrics()}>
                        刷新
                      </Button>
                      <Button
                        type="primary"
                        icon={<PlusOutlined />}
                        onClick={() => {
                          metricForm.setFieldsValue({
                            type: 'standard',
                            base: 'dw.order_item_detail',
                            time_field: 'purchase_ts',
                          });
                          setMetricModalOpen(true);
                        }}
                      >
                        新增业务指标
                      </Button>
                    </Space>
                  </div>

                  <Table
                    rowKey="name"
                    columns={metricColumns}
                    dataSource={filteredMetrics}
                    loading={metricsLoading}
                    pagination={{ pageSize: 15 }}
                  />
                </div>
              ),
            },
            {
              key: 'values',
              label: '值链接检索 (Value Index)',
              children: (
                <div>
                  <div style={{ display: 'flex', gap: 8, marginBottom: 14, maxWidth: 520 }}>
                    <Input
                      allowClear
                      placeholder="输入业务口语词测试混合检索，如：电脑配件、圣保罗、信用卡…"
                      value={valueQuery}
                      onChange={(e) => setValueQuery(e.target.value)}
                      onPressEnter={() => setSubmittedValueQuery(valueQuery.trim())}
                    />
                    <Button
                      type="primary"
                      icon={<SearchOutlined />}
                      onClick={() => setSubmittedValueQuery(valueQuery.trim())}
                    >
                      检索
                    </Button>
                  </div>

                  <Table
                    size="small"
                    rowKey={(r) => `${r.id ?? ''}-${r.table_name}-${r.column_name}-${r.value}`}
                    columns={valueColumns}
                    dataSource={values}
                    loading={valuesLoading}
                    pagination={{ pageSize: 15 }}
                    locale={{ emptyText: <Empty description="未检索到匹配值条目" /> }}
                  />
                </div>
              ),
            },
            {
              key: 'fewshots',
              label: 'Few-shot 审核队列',
              children: (
                <div>
                  <div
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      alignItems: 'center',
                      marginBottom: 14,
                      flexWrap: 'wrap',
                      gap: 10,
                    }}
                  >
                    <Segmented
                      value={fewshotStatus}
                      onChange={(val) => setFewshotStatus(String(val))}
                      options={[
                        { label: '待审核', value: 'pending' },
                        { label: '已通过', value: 'approved' },
                        { label: '已拒绝', value: 'rejected' },
                        { label: '全部', value: 'all' },
                      ]}
                    />
                    <Button icon={<ReloadOutlined />} onClick={() => void refetchFewshots()}>
                      刷新队列
                    </Button>
                  </div>

                  <Table
                    rowKey="id"
                    columns={fewshotColumns}
                    dataSource={fewshots}
                    loading={fewshotsLoading}
                    pagination={{ pageSize: 10 }}
                    locale={{
                      emptyText: <Empty description="当前状态下暂无 Few-shot 记录" />,
                    }}
                  />
                </div>
              ),
            },
          ]}
        />
      </Card>

      {/* Add Metric Modal */}
      <Modal
        title="注册新业务指标"
        open={metricModalOpen}
        onCancel={() => setMetricModalOpen(false)}
        confirmLoading={createMetricMutation.isPending}
        width={620}
        onOk={() => metricForm.submit()}
      >
        <Form form={metricForm} layout="vertical" onFinish={handleMetricSubmit}>
          <Space style={{ display: 'flex' }} align="start" size={12}>
            <Form.Item
              label="指标英文标识 (snake_case)"
              name="name"
              style={{ flex: 1 }}
              rules={[
                { required: true, message: '必填' },
                { pattern: /^[a-z][a-z0-9_]*$/, message: '仅限小写字母、数字和下划线' },
              ]}
            >
              <Input className="bi-mono" placeholder="net_revenue" />
            </Form.Item>
            <Form.Item
              label="中文展示名称"
              name="label"
              style={{ flex: 1 }}
              rules={[{ required: true, message: '必填' }]}
            >
              <Input placeholder="净成交额" />
            </Form.Item>
          </Space>

          <Space style={{ display: 'flex' }} align="start" size={12}>
            <Form.Item
              label="底层粒度视图"
              name="base"
              style={{ flex: 1 }}
              rules={[{ required: true }]}
            >
              <Select options={DW_VIEWS.map((v) => ({ value: v, label: v }))} />
            </Form.Item>
            <Form.Item label="指标类型" name="type" style={{ width: 160 }}>
              <Select
                options={[
                  { value: 'standard', label: '标准聚合' },
                  { value: 'ratio', label: '比率指标' },
                  { value: 'custom_sql', label: '自定义模板' },
                ]}
              />
            </Form.Item>
            <Form.Item label="时间字段" name="time_field" style={{ width: 150 }}>
              <Input className="bi-mono" />
            </Form.Item>
          </Space>

          {metricType === 'standard' && (
            <Form.Item
              label="SQL 聚合表达式"
              name="expr"
              rules={[{ required: true, message: '请输入 SQL 聚合表达式' }]}
            >
              <Input className="bi-mono" placeholder="SUM(price)" />
            </Form.Item>
          )}

          {metricType === 'ratio' && (
            <Space style={{ display: 'flex' }} size={12}>
              <Form.Item
                label="分子指标名"
                name="numerator"
                style={{ flex: 1 }}
                rules={[{ required: true }]}
              >
                <Input className="bi-mono" placeholder="gmv" />
              </Form.Item>
              <Form.Item
                label="分母指标名"
                name="denominator"
                style={{ flex: 1 }}
                rules={[{ required: true }]}
              >
                <Input className="bi-mono" placeholder="item_order_count" />
              </Form.Item>
            </Space>
          )}

          {metricType === 'custom_sql' && (
            <Form.Item
              label="Jinja2 模板文件名"
              name="template"
              rules={[{ required: true }]}
            >
              <Input className="bi-mono" placeholder="repurchase_rate.sql.j2" />
            </Form.Item>
          )}

          <Form.Item label="业务别名（逗号分隔）" name="aliasesStr">
            <Input placeholder="成交额, 销售额, 营收" />
          </Form.Item>

          <Form.Item label="允许下钻维度（逗号分隔，须存在于所选 base 视图）" name="dimensionsStr">
            <Input
              className="bi-mono"
              placeholder="category_cn, customer_state, seller_state"
            />
          </Form.Item>

          <Form.Item label="默认过滤条件（每行或逗号分隔）" name="defaultFiltersStr">
            <Input
              className="bi-mono"
              placeholder="order_status NOT IN ('canceled','unavailable')"
            />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
