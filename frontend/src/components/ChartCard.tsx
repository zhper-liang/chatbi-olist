import { useState } from 'react';
import { Button, Card, Modal, Space, Tag, Tooltip } from 'antd';
import { BarChartOutlined, ExpandOutlined } from '@ant-design/icons';
import { EChartCanvas } from '@/components/EChartCanvas';
import type { ChartItem } from '@/types';

const CHART_TYPE_LABEL: Record<string, string> = {
  bar: '柱状图',
  line: '折线图',
  pie: '饼图',
  waterfall: '瀑布图',
  scatter: '散点图',
};

interface ChartCardProps {
  chart: ChartItem;
  height?: number;
}

export function ChartCard({ chart, height = 320 }: ChartCardProps) {
  const [expanded, setExpanded] = useState(false);

  const optionTitle =
    chart.title ||
    (chart.option?.title &&
    typeof chart.option.title === 'object' &&
    'text' in chart.option.title
      ? String((chart.option.title as { text?: unknown }).text ?? '')
      : '') ||
    '数据可视化图表';

  const typeLabel = chart.chart_type
    ? CHART_TYPE_LABEL[chart.chart_type] ?? chart.chart_type
    : 'ECharts';

  return (
    <>
      <Card
        size="small"
        style={{
          borderRadius: 12,
          borderColor: '#e5e9f2',
          boxShadow: '0 1px 2px rgba(15, 23, 42, 0.04)',
          marginTop: 10,
        }}
        title={
          <Space size={8}>
            <BarChartOutlined style={{ color: '#2563eb' }} />
            <span style={{ fontWeight: 600, fontSize: 13.5 }}>{optionTitle}</span>
            <Tag color="blue" style={{ marginInlineEnd: 0, fontSize: 11 }}>
              {typeLabel}
            </Tag>
          </Space>
        }
        extra={
          <Tooltip title="放大查看">
            <Button
              type="text"
              size="small"
              className="no-print"
              icon={<ExpandOutlined />}
              onClick={() => setExpanded(true)}
            />
          </Tooltip>
        }
      >
        <EChartCanvas option={chart.option} height={height} />
      </Card>

      <Modal
        open={expanded}
        onCancel={() => setExpanded(false)}
        footer={null}
        width="82vw"
        title={optionTitle}
        destroyOnHidden
      >
        <EChartCanvas option={chart.option} height={520} />
      </Modal>
    </>
  );
}
