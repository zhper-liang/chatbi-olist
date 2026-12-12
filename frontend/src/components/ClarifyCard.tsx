import { useState } from 'react';
import { Button, Card, Input, Space, Tag, Typography } from 'antd';
import { QuestionCircleOutlined, SendOutlined } from '@ant-design/icons';
import type { ClarificationPayload } from '@/types';

const { Text } = Typography;

interface ClarifyCardProps {
  clarification: ClarificationPayload;
  loading?: boolean;
  onSubmitAnswer: (answer: string) => void;
}

export function ClarifyCard({
  clarification,
  loading = false,
  onSubmitAnswer,
}: ClarifyCardProps) {
  const [customAnswer, setCustomAnswer] = useState('');

  const handleCustomSubmit = () => {
    const trimmed = customAnswer.trim();
    if (!trimmed) return;
    onSubmitAnswer(trimmed);
    setCustomAnswer('');
  };

  return (
    <Card
      size="small"
      style={{
        marginTop: 10,
        borderRadius: 12,
        borderColor: '#93c5fd',
        background: 'linear-gradient(180deg, #eff6ff 0%, #ffffff 100%)',
      }}
      title={
        <Space size={8}>
          <QuestionCircleOutlined style={{ color: '#2563eb' }} />
          <span style={{ fontWeight: 600, color: '#1e3a8a' }}>需要您补充确认</span>
          <Tag color="processing" style={{ marginInlineEnd: 0, fontSize: 11 }}>
            等待输入
          </Tag>
        </Space>
      }
    >
      <div style={{ fontSize: 14, color: '#0f172a', marginBottom: 12, lineHeight: 1.6 }}>
        {clarification.question}
      </div>

      {clarification.options.length > 0 && (
        <Space size={[8, 8]} wrap style={{ marginBottom: 12 }}>
          {clarification.options.map((opt) => (
            <Button
              key={opt}
              type="default"
              size="middle"
              disabled={loading}
              style={{
                borderRadius: 999,
                borderColor: '#bfdbfe',
                color: '#1d4ed8',
                background: '#ffffff',
              }}
              onClick={() => onSubmitAnswer(opt)}
            >
              {opt}
            </Button>
          ))}
        </Space>
      )}

      <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
        <Input
          value={customAnswer}
          disabled={loading}
          placeholder="或输入您的自定义口径/时间范围…"
          onChange={(e) => setCustomAnswer(e.target.value)}
          onPressEnter={handleCustomSubmit}
        />
        <Button
          type="primary"
          icon={<SendOutlined />}
          loading={loading}
          disabled={!customAnswer.trim()}
          onClick={handleCustomSubmit}
        >
          继续分析
        </Button>
      </div>
      <Text type="secondary" style={{ display: 'block', marginTop: 6, fontSize: 11.5 }}>
        您也可以直接在底部发起新问题，系统会自动终止当前等待中的反问会话。
      </Text>
    </Card>
  );
}
