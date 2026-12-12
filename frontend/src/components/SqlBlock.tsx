import { useState } from 'react';
import { Alert, Button, Collapse, Space, Tag, message } from 'antd';
import {
  CheckOutlined,
  CodeOutlined,
  CopyOutlined,
  WarningOutlined,
} from '@ant-design/icons';
import type { SqlRetryItem } from '@/types';

interface SqlBlockProps {
  sql?: string;
  dsl?: Record<string, unknown>;
  channel?: string;
  toolName?: string;
  retries?: SqlRetryItem[];
  defaultOpen?: boolean;
}

export function SqlBlock({
  sql,
  dsl,
  channel,
  toolName,
  retries = [],
  defaultOpen = false,
}: SqlBlockProps) {
  const [copied, setCopied] = useState(false);

  const codeText =
    sql?.trim() || (dsl ? JSON.stringify(dsl, null, 2) : '');
  if (!codeText && retries.length === 0) return null;

  const isDsl = channel === 'dsl' || toolName === 'query_metric';
  const label = isDsl
    ? '语义层 Metric DSL / 编译 SQL'
    : toolName && toolName !== 'execute_sql'
      ? `工具调用：${toolName}`
      : '执行 SQL (安全只读)';

  const handleCopy = async (e: React.MouseEvent) => {
    e.stopPropagation();
    try {
      await navigator.clipboard.writeText(codeText);
      setCopied(true);
      message.success('已复制到剪贴板');
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      message.error('复制失败');
    }
  };

  return (
    <div style={{ marginTop: 8 }}>
      <Collapse
        size="small"
        defaultActiveKey={defaultOpen ? ['sql'] : []}
        style={{
          background: '#f8fafc',
          borderColor: '#e5e9f2',
          borderRadius: 10,
        }}
        items={[
          {
            key: 'sql',
            label: (
              <Space size={8} wrap>
                <CodeOutlined style={{ color: '#2563eb' }} />
                <span style={{ fontWeight: 500, fontSize: 13 }}>{label}</span>
                <Tag
                  color={isDsl ? 'geekblue' : 'cyan'}
                  style={{ marginInlineEnd: 0, fontSize: 11 }}
                >
                  {isDsl ? 'DSL' : 'SQL'}
                </Tag>
                {retries.length > 0 && (
                  <Tag
                    icon={<WarningOutlined />}
                    color="warning"
                    style={{ marginInlineEnd: 0, fontSize: 11 }}
                  >
                    已自愈重试 {retries.length} 次
                  </Tag>
                )}
              </Space>
            ),
            extra: codeText ? (
              <Button
                type="text"
                size="small"
                icon={copied ? <CheckOutlined style={{ color: '#10b981' }} /> : <CopyOutlined />}
                onClick={handleCopy}
              >
                {copied ? '已复制' : '复制'}
              </Button>
            ) : null,
            children: (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                {retries.length > 0 && (
                  <Alert
                    type="warning"
                    showIcon
                    icon={<WarningOutlined />}
                    title={`SQL 自愈重试记录 (${retries.length} 次)`}
                    description={
                      <ul style={{ margin: '4px 0 0', paddingLeft: 18 }}>
                        {retries.map((r) => (
                          <li key={r.seq} style={{ fontSize: 12 }}>
                            第 {r.attempt} 次：{r.error}
                          </li>
                        ))}
                      </ul>
                    }
                  />
                )}
                {dsl && (
                  <div>
                    <div
                      style={{
                        fontSize: 11.5,
                        color: '#64748b',
                        marginBottom: 4,
                        fontWeight: 600,
                      }}
                    >
                      Metric DSL
                    </div>
                    <pre
                      className="bi-mono"
                      style={{
                        margin: 0,
                        padding: '10px 12px',
                        borderRadius: 8,
                        background: '#0f172a',
                        color: '#cbd5e1',
                        fontSize: 12,
                        overflowX: 'auto',
                        lineHeight: 1.55,
                      }}
                    >
                      {JSON.stringify(dsl, null, 2)}
                    </pre>
                  </div>
                )}
                {sql && (
                  <div>
                    {dsl && (
                      <div
                        style={{
                          fontSize: 11.5,
                          color: '#64748b',
                          marginBottom: 4,
                          fontWeight: 600,
                        }}
                      >
                        Compiled PostgreSQL
                      </div>
                    )}
                    <pre
                      className="bi-mono"
                      style={{
                        margin: 0,
                        padding: '10px 12px',
                        borderRadius: 8,
                        background: '#0f172a',
                        color: '#e2e8f0',
                        fontSize: 12,
                        overflowX: 'auto',
                        lineHeight: 1.55,
                      }}
                    >
                      {sql}
                    </pre>
                  </div>
                )}
              </div>
            ),
          },
        ]}
      />
    </div>
  );
}
