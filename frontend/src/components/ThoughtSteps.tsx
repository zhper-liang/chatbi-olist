import { ThoughtChain, type ThoughtChainItemType } from '@ant-design/x';
import {
  CheckCircleFilled,
  CloseCircleFilled,
  LoadingOutlined,
} from '@ant-design/icons';
import { Space, Tag } from 'antd';
import type { ThoughtStepItem } from '@/types';

interface ThoughtStepsProps {
  steps: ThoughtStepItem[];
  route?: string | null;
  isStreaming?: boolean;
}

const ROUTE_META: Record<string, { label: string; color: string }> = {
  analysis: { label: '数据分析', color: 'blue' },
  report: { label: '经营研报', color: 'purple' },
  monitor: { label: '智能监控', color: 'orange' },
  chitchat: { label: '通用对话', color: 'default' },
  reject: { label: '范围拦截', color: 'red' },
};

export function ThoughtSteps({ steps, route, isStreaming }: ThoughtStepsProps) {
  if (steps.length === 0 && !isStreaming) return null;

  const items: ThoughtChainItemType[] =
    steps.length > 0
      ? steps.map((step) => ({
          key: step.key,
          title: (
            <Space size={8} wrap>
              <span style={{ fontWeight: 500, fontSize: 13 }}>{step.title}</span>
              <Tag
                bordered={false}
                style={{
                  fontSize: 11,
                  lineHeight: '18px',
                  marginInlineEnd: 0,
                  background: '#f1f5f9',
                  color: '#475569',
                }}
              >
                {step.node}
              </Tag>
              {typeof step.durationMs === 'number' && (
                <span style={{ fontSize: 11.5, color: '#94a3b8' }}>
                  {step.durationMs} ms
                </span>
              )}
            </Space>
          ),
          description: step.description,
          status:
            step.status === 'running'
              ? 'loading'
              : step.status === 'error'
                ? 'error'
                : 'success',
          icon:
            step.status === 'running' ? (
              <LoadingOutlined style={{ color: '#2563eb' }} />
            ) : step.status === 'error' ? (
              <CloseCircleFilled style={{ color: '#ef4444' }} />
            ) : (
              <CheckCircleFilled style={{ color: '#10b981' }} />
            ),
        }))
      : [
          {
            key: 'bootstrapping',
            title: '正在连接分析引擎…',
            status: 'loading',
            icon: <LoadingOutlined style={{ color: '#2563eb' }} />,
          },
        ];

  const routeBadge = route ? ROUTE_META[route] : null;

  return (
    <div
      style={{
        background: '#f8fafc',
        border: '1px solid #e5e9f2',
        borderRadius: 10,
        padding: '10px 14px',
        marginBottom: 10,
      }}
    >
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          marginBottom: 8,
        }}
      >
        <span style={{ fontSize: 12, fontWeight: 600, color: '#475569' }}>
          Agent 推理轨迹
        </span>
        {routeBadge && (
          <Tag color={routeBadge.color} style={{ marginInlineEnd: 0, fontSize: 11 }}>
            路由：{routeBadge.label}
          </Tag>
        )}
      </div>
      <ThoughtChain items={items} line="dashed" />
    </div>
  );
}
