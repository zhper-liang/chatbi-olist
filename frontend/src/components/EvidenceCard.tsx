import { Card, Rate, Space, Tag, Typography } from 'antd';
import {
  CommentOutlined,
  DatabaseOutlined,
  GlobalOutlined,
} from '@ant-design/icons';
import type { EvidenceItem } from '@/types';

const { Text } = Typography;

const SENTIMENT_META: Record<string, { label: string; color: string }> = {
  negative: { label: '负面', color: 'error' },
  positive: { label: '正面', color: 'success' },
  neutral: { label: '中性', color: 'default' },
  mixed: { label: '混合', color: 'warning' },
};

interface EvidenceCardProps {
  evidences: EvidenceItem[];
}

export function EvidenceCard({ evidences }: EvidenceCardProps) {
  if (!evidences || evidences.length === 0) return null;

  const reviewItems = evidences.filter((e) => e.comment_pt || e.comment_zh);
  const sqlItems = evidences.filter(
    (e) => !e.comment_pt && !e.comment_zh && (e.sql || e.description),
  );

  return (
    <Card
      size="small"
      style={{
        marginTop: 10,
        borderRadius: 12,
        borderColor: '#e5e9f2',
        background: '#fafcff',
      }}
      title={
        <Space size={8}>
          <CommentOutlined style={{ color: '#2563eb' }} />
          <span style={{ fontWeight: 600, fontSize: 13.5 }}>
            证据溯源（{evidences.length} 条）
          </span>
        </Space>
      }
    >
      <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        {reviewItems.map((item, idx) => {
          const sent = item.sentiment
            ? SENTIMENT_META[item.sentiment.toLowerCase()] ?? {
                label: item.sentiment,
                color: 'default',
              }
            : null;
          return (
            <div
              key={item.id ?? item.review_id ?? `rev-${idx}`}
              style={{
                background: '#ffffff',
                border: '1px solid #e5e9f2',
                borderRadius: 10,
                padding: '10px 12px',
              }}
            >
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  flexWrap: 'wrap',
                  gap: 6,
                  marginBottom: 8,
                }}
              >
                <Space size={8} wrap>
                  {typeof item.score === 'number' && (
                    <Space size={4}>
                      <Rate
                        disabled
                        value={item.score}
                        style={{ fontSize: 13, color: '#f59e0b' }}
                      />
                      <Text strong style={{ fontSize: 12 }}>
                        {item.score} 星
                      </Text>
                    </Space>
                  )}
                  {item.category_cn && (
                    <Tag color="blue" style={{ marginInlineEnd: 0, fontSize: 11 }}>
                      {item.category_cn}
                    </Tag>
                  )}
                  {item.customer_state && (
                    <Tag style={{ marginInlineEnd: 0, fontSize: 11 }}>
                      {item.customer_state}
                    </Tag>
                  )}
                  {sent && (
                    <Tag color={sent.color} style={{ marginInlineEnd: 0, fontSize: 11 }}>
                      {sent.label}
                    </Tag>
                  )}
                </Space>
                {item.topics && item.topics.length > 0 && (
                  <Space size={4} wrap>
                    {item.topics.map((t) => (
                      <Tag
                        key={t}
                        color="purple"
                        style={{ marginInlineEnd: 0, fontSize: 11 }}
                      >
                        #{t}
                      </Tag>
                    ))}
                  </Space>
                )}
              </div>

              {item.comment_zh && (
                <div
                  style={{
                    fontSize: 13.5,
                    color: '#0f172a',
                    lineHeight: 1.6,
                    marginBottom: item.comment_pt ? 6 : 0,
                  }}
                >
                  <Text strong style={{ color: '#1d4ed8', marginRight: 6 }}>
                    中译：
                  </Text>
                  {item.comment_zh}
                </div>
              )}

              {item.comment_pt && (
                <div
                  style={{
                    fontSize: 12.5,
                    color: '#475569',
                    background: '#f8fafc',
                    padding: '6px 10px',
                    borderRadius: 6,
                    borderLeft: '2px solid #cbd5e1',
                    lineHeight: 1.55,
                  }}
                >
                  <GlobalOutlined style={{ marginRight: 6, color: '#94a3b8' }} />
                  <span style={{ fontStyle: 'italic' }}>{item.comment_pt}</span>
                </div>
              )}
            </div>
          );
        })}

        {sqlItems.map((item, idx) => (
          <div
            key={item.id ?? `sql-ev-${idx}`}
            style={{
              background: '#ffffff',
              border: '1px solid #e5e9f2',
              borderRadius: 8,
              padding: '8px 10px',
            }}
          >
            <Space size={6} style={{ marginBottom: 4 }}>
              <DatabaseOutlined style={{ color: '#2563eb' }} />
              <Text strong style={{ fontSize: 12.5 }}>
                {item.description ?? 'SQL 数据证据'}
              </Text>
            </Space>
            {item.sql && (
              <pre
                className="bi-mono"
                style={{
                  margin: 0,
                  padding: '8px 10px',
                  borderRadius: 6,
                  background: '#0f172a',
                  color: '#e2e8f0',
                  fontSize: 11.5,
                  overflowX: 'auto',
                }}
              >
                {item.sql}
              </pre>
            )}
          </div>
        ))}
      </div>
    </Card>
  );
}
