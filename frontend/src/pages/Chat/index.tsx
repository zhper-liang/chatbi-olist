import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Sender } from '@ant-design/x';
import {
  Alert,
  Avatar,
  Button,
  Empty,
  Input,
  Modal,
  Popconfirm,
  Space,
  Spin,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd';
import {
  AlertOutlined,
  BulbOutlined,
  DeleteOutlined,
  DislikeFilled,
  DislikeOutlined,
  EditOutlined,
  LikeFilled,
  LikeOutlined,
  MessageOutlined,
  PlusOutlined,
  ReloadOutlined,
  RobotOutlined,
  StopOutlined,
  ThunderboltOutlined,
  UserOutlined,
  WifiOutlined,
} from '@ant-design/icons';
import { extractErrorMessage } from '@/api/client';
import {
  cancelRunApi,
  createConversationApi,
  createRunApi,
  deleteConversationApi,
  listConversationsApi,
  listMessagesApi,
  renameConversationApi,
  resumeRunApi,
  submitFeedbackApi,
} from '@/api/endpoints';
import { ChartCard } from '@/components/ChartCard';
import { ClarifyCard } from '@/components/ClarifyCard';
import { DataTable } from '@/components/DataTable';
import { EvidenceCard } from '@/components/EvidenceCard';
import { MarkdownContent } from '@/components/MarkdownContent';
import { SqlBlock } from '@/components/SqlBlock';
import { ThoughtSteps } from '@/components/ThoughtSteps';
import { useRunStream } from '@/hooks/useRunStream';
import { useChatStore } from '@/stores/chatStore';
import type {
  Conversation,
  DatasetHandle,
  EvidenceItem,
  Message,
  MessagePayload,
} from '@/types';

const { Text, Title } = Typography;

const QUICK_QUESTIONS: Array<{ label: string; query: string; tag: string }> = [
  {
    label: 'Q2 各月 GMV 环比趋势',
    query: '统计 2018 年 Q2（4-6 月）各月 GMV 及环比变化，并画折线图',
    tag: '趋势对比',
  },
  {
    label: 'Q1 差评率最高品类 Top 5',
    query: '2018 年 Q1 差评率最高的 5 个商品类目是什么？',
    tag: '语义层 DSL',
  },
  {
    label: '电脑配件在圣保罗州表现',
    query: '“电脑配件”类目在圣保罗州（SP）2018 年的销量、GMV 和客单价是多少？',
    tag: '值链接',
  },
  {
    label: 'GMV 波动归因拆解',
    query: '对比 2018 年 5 月和 4 月的 GMV，按商品类目和客户州做归因拆解',
    tag: '因子归因',
  },
  {
    label: '差评用户都在骂什么',
    query: '分析 2018 年 Q1 差评率最高品类的用户差评原话，看看是否与物流延期相关',
    tag: '文本诊断',
  },
  {
    label: '模糊提问（体验反问澄清）',
    query: '最近卖得怎么样？',
    tag: '反问 HITL',
  },
];

function extractDatasetsFromPayload(
  payload: MessagePayload | null | undefined,
): DatasetHandle[] {
  if (!payload?.datasets) return [];
  if (Array.isArray(payload.datasets)) return payload.datasets;
  if (typeof payload.datasets === 'object') {
    return Object.entries(payload.datasets).map(([key, val]) => ({
      ...val,
      dataset_id: val.dataset_id || key,
    }));
  }
  return [];
}

function extractEvidencesFromPayload(
  payload: MessagePayload | null | undefined,
): EvidenceItem[] {
  if (!payload) return [];
  const raw = Array.isArray(payload.evidences)
    ? payload.evidences
    : Array.isArray(payload.evidence)
      ? payload.evidence
      : [];
  const flattened: EvidenceItem[] = [];
  for (const item of raw) {
    const contentQuotes =
      item.content && Array.isArray(item.content.quotes)
        ? (item.content.quotes as EvidenceItem[])
        : null;
    if (contentQuotes && contentQuotes.length > 0) {
      flattened.push(...contentQuotes);
    } else if (item.comment_pt || item.comment_zh || item.sql || item.description || item.title) {
      flattened.push({
        ...item,
        description: item.description ?? item.title,
      });
    }
  }
  return flattened;
}

export default function ChatPage() {
  const { id: routeConvId } = useParams<{ id?: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const activeConversationId = useChatStore((s) => s.activeConversationId);
  const setActiveConversationId = useChatStore((s) => s.setActiveConversationId);
  const activeRunsByConversation = useChatStore((s) => s.activeRunsByConversation);
  const setActiveRun = useChatStore((s) => s.setActiveRun);

  const [inputValue, setInputValue] = useState('');
  const [renameTarget, setRenameTarget] = useState<Conversation | null>(null);
  const [renameTitle, setRenameTitle] = useState('');
  const [feedbackMap, setFeedbackMap] = useState<Record<number, 1 | -1>>({});
  const [resuming, setResuming] = useState(false);
  const [canceling, setCanceling] = useState(false);

  const scrollAnchorRef = useRef<HTMLDivElement | null>(null);

  // Sync URL param <-> activeConversationId
  useEffect(() => {
    if (routeConvId && routeConvId !== activeConversationId) {
      setActiveConversationId(routeConvId);
    }
  }, [routeConvId, activeConversationId, setActiveConversationId]);

  const currentConvId = routeConvId ?? activeConversationId;
  const activeRunId = currentConvId
    ? activeRunsByConversation[currentConvId] ?? null
    : null;

  // Conversations list
  const { data: convData, isLoading: convLoading } = useQuery({
    queryKey: ['conversations'],
    queryFn: () => listConversationsApi({ page: 1, page_size: 80 }),
  });

  const conversations = convData?.items ?? [];

  // Auto-select first conversation when landing on /chat without id
  useEffect(() => {
    if (!currentConvId && conversations.length > 0) {
      const firstId = conversations[0].id;
      setActiveConversationId(firstId);
      navigate(`/chat/${firstId}`, { replace: true });
    }
  }, [currentConvId, conversations, navigate, setActiveConversationId]);

  // Messages for active conversation
  const {
    data: msgData,
    isLoading: msgsLoading,
    refetch: refetchMessages,
  } = useQuery({
    queryKey: ['messages', currentConvId],
    queryFn: () => listMessagesApi(currentConvId!),
    enabled: Boolean(currentConvId),
  });

  const messages = msgData?.items ?? [];

  // Handle run finished: refresh persisted messages and clear active run when persisted
  const handleRunFinished = useCallback(
    async (finishedRunId: string) => {
      if (!currentConvId) return;
      await queryClient.invalidateQueries({ queryKey: ['messages', currentConvId] });
      await queryClient.invalidateQueries({ queryKey: ['conversations'] });
      // Once persisted message appears with run_id, clear activeRunId from store
      const refreshed = await refetchMessages();
      const hasPersisted = refreshed.data?.items.some(
        (m) => m.role === 'assistant' && m.run_id === finishedRunId,
      );
      if (hasPersisted) {
        setActiveRun(currentConvId, null);
      }
    },
    [currentConvId, queryClient, refetchMessages, setActiveRun],
  );

  const {
    state: streamState,
    reconnect,
    clearClarificationAndResumeStream,
  } = useRunStream(activeRunId, {
    onFinished: handleRunFinished,
  });

  // Hide live run block if the same run is already saved as an assistant message
  const activeRunAlreadyPersisted = useMemo(() => {
    if (!activeRunId) return false;
    return messages.some((m) => m.role === 'assistant' && m.run_id === activeRunId);
  }, [activeRunId, messages]);

  useEffect(() => {
    if (activeRunAlreadyPersisted && currentConvId && !streamState.isStreaming) {
      setActiveRun(currentConvId, null);
    }
  }, [activeRunAlreadyPersisted, currentConvId, streamState.isStreaming, setActiveRun]);

  // Auto-scroll to bottom on new messages / streaming chunks
  useEffect(() => {
    scrollAnchorRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' });
  }, [
    messages.length,
    streamState.content,
    streamState.steps.length,
    streamState.charts.length,
    streamState.datasets.length,
    streamState.clarification,
  ]);

  // Mutations
  const createConvMutation = useMutation({
    mutationFn: (title?: string) => createConversationApi(title ?? '新对话'),
    onSuccess: (conv) => {
      queryClient.invalidateQueries({ queryKey: ['conversations'] });
      setActiveConversationId(conv.id);
      navigate(`/chat/${conv.id}`);
    },
    onError: (err) => message.error(extractErrorMessage(err, '创建会话失败')),
  });

  const renameConvMutation = useMutation({
    mutationFn: ({ id, title }: { id: string; title: string }) =>
      renameConversationApi(id, title),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['conversations'] });
      setRenameTarget(null);
      message.success('会话名称已更新');
    },
    onError: (err) => message.error(extractErrorMessage(err, '重命名失败')),
  });

  const deleteConvMutation = useMutation({
    mutationFn: (id: string) => deleteConversationApi(id),
    onSuccess: (_data, deletedId) => {
      queryClient.invalidateQueries({ queryKey: ['conversations'] });
      if (currentConvId === deletedId) {
        setActiveRun(deletedId, null);
        setActiveConversationId(null);
        navigate('/chat', { replace: true });
      }
      message.success('会话已删除');
    },
    onError: (err) => message.error(extractErrorMessage(err, '删除会话失败')),
  });

  const sendQuery = async (rawQuery: string) => {
    const query = rawQuery.trim();
    if (!query) return;

    try {
      let targetConvId = currentConvId;
      if (!targetConvId) {
        const title = query.length > 24 ? `${query.slice(0, 24)}…` : query;
        const created = await createConversationApi(title);
        targetConvId = created.id;
        setActiveConversationId(created.id);
        queryClient.invalidateQueries({ queryKey: ['conversations'] });
        navigate(`/chat/${created.id}`);
      } else {
        // Auto-rename default "新对话" on first user message
        const currentConv = conversations.find((c) => c.id === targetConvId);
        if (currentConv && currentConv.title === '新对话' && messages.length === 0) {
          const autoTitle = query.length > 24 ? `${query.slice(0, 24)}…` : query;
          void renameConversationApi(targetConvId, autoTitle).then(() =>
            queryClient.invalidateQueries({ queryKey: ['conversations'] }),
          );
        }
      }

      setInputValue('');
      const res = await createRunApi(targetConvId, query);
      setActiveRun(targetConvId, res.run_id);
      await queryClient.invalidateQueries({ queryKey: ['messages', targetConvId] });
    } catch (err) {
      message.error(extractErrorMessage(err, '发起分析任务失败'));
    }
  };

  const handleResumeClarification = async (answer: string) => {
    if (!activeRunId) return;
    setResuming(true);
    try {
      await resumeRunApi(activeRunId, answer);
      clearClarificationAndResumeStream();
      message.success('已补充说明，继续分析中…');
    } catch (err) {
      message.error(extractErrorMessage(err, '恢复运行失败'));
    } finally {
      setResuming(false);
    }
  };

  const handleCancelRun = async () => {
    if (!activeRunId) return;
    setCanceling(true);
    try {
      await cancelRunApi(activeRunId);
      message.info('已发送取消指令');
      if (currentConvId) {
        await queryClient.invalidateQueries({ queryKey: ['messages', currentConvId] });
      }
    } catch (err) {
      message.error(extractErrorMessage(err, '取消失败'));
    } finally {
      setCanceling(false);
    }
  };

  const handleFeedback = async (msgId: number, rating: 1 | -1) => {
    try {
      await submitFeedbackApi(msgId, rating);
      setFeedbackMap((prev) => ({ ...prev, [msgId]: rating }));
      message.success(
        rating === 1
          ? '感谢点赞！该分析范例已自动进入 Few-shot 审核队列'
          : '已记录您的反馈，将用于持续改进',
      );
    } catch (err) {
      message.error(extractErrorMessage(err, '提交反馈失败'));
    }
  };

  const currentConversation = conversations.find((c) => c.id === currentConvId) ?? null;
  const isRunActive =
    Boolean(activeRunId) &&
    !activeRunAlreadyPersisted &&
    (streamState.isStreaming ||
      streamState.status === 'queued' ||
      streamState.status === 'running' ||
      streamState.status === 'waiting_input');

  const showLiveStreamCard =
    Boolean(activeRunId) && !activeRunAlreadyPersisted && streamState.status !== 'idle';

  return (
    <div
      style={{
        display: 'flex',
        height: 'calc(100vh - 58px)',
        background: 'var(--bi-bg)',
        overflow: 'hidden',
      }}
    >
      {/* Left Conversation Sidebar */}
      <div
        style={{
          width: 268,
          flexShrink: 0,
          background: '#ffffff',
          borderRight: '1px solid var(--bi-border)',
          display: 'flex',
          flexDirection: 'column',
        }}
      >
        <div
          style={{
            padding: '14px 14px 12px',
            borderBottom: '1px solid var(--bi-border)',
          }}
        >
          <Button
            type="primary"
            icon={<PlusOutlined />}
            block
            loading={createConvMutation.isPending}
            style={{ borderRadius: 8, height: 38, fontWeight: 500 }}
            onClick={() => createConvMutation.mutate('新对话')}
          >
            新建分析会话
          </Button>
        </div>

        <div style={{ flex: 1, overflowY: 'auto', padding: '10px 8px' }}>
          {convLoading ? (
            <div style={{ textAlign: 'center', padding: 32 }}>
              <Spin size="small" />
            </div>
          ) : conversations.length === 0 ? (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="暂无历史会话"
              style={{ marginTop: 40 }}
            />
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
              {conversations.map((conv) => {
                const isSelected = conv.id === currentConvId;
                const hasRunning = Boolean(activeRunsByConversation[conv.id]);
                return (
                  <div
                    key={conv.id}
                    onClick={() => {
                      setActiveConversationId(conv.id);
                      navigate(`/chat/${conv.id}`);
                    }}
                    style={{
                      padding: '9px 10px',
                      borderRadius: 9,
                      cursor: 'pointer',
                      background: isSelected ? '#eff6ff' : 'transparent',
                      border: isSelected
                        ? '1px solid #bfdbfe'
                        : '1px solid transparent',
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 6,
                      transition: 'all 0.15s ease',
                    }}
                  >
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 8,
                        minWidth: 0,
                        flex: 1,
                      }}
                    >
                      {conv.kind === 'alert' ? (
                        <AlertOutlined style={{ color: '#f59e0b', flexShrink: 0 }} />
                      ) : (
                        <MessageOutlined
                          style={{
                            color: isSelected ? '#2563eb' : '#94a3b8',
                            flexShrink: 0,
                          }}
                        />
                      )}
                      <div style={{ minWidth: 0, flex: 1 }}>
                        <div
                          style={{
                            fontSize: 13,
                            fontWeight: isSelected ? 600 : 400,
                            color: isSelected ? '#1d4ed8' : '#0f172a',
                            overflow: 'hidden',
                            textOverflow: 'ellipsis',
                            whiteSpace: 'nowrap',
                          }}
                        >
                          {conv.title}
                        </div>
                        {hasRunning && (
                          <span style={{ fontSize: 11, color: '#2563eb' }}>
                            分析进行中…
                          </span>
                        )}
                      </div>
                    </div>

                    <Space
                      size={2}
                      onClick={(e) => e.stopPropagation()}
                      style={{ flexShrink: 0 }}
                    >
                      <Tooltip title="重命名">
                        <Button
                          type="text"
                          size="small"
                          icon={<EditOutlined style={{ fontSize: 12 }} />}
                          onClick={() => {
                            setRenameTarget(conv);
                            setRenameTitle(conv.title);
                          }}
                        />
                      </Tooltip>
                      <Popconfirm
                        title="确认删除此会话？"
                        description="删除后聊天记录不可恢复"
                        okText="删除"
                        cancelText="取消"
                        onConfirm={() => deleteConvMutation.mutate(conv.id)}
                      >
                        <Button
                          type="text"
                          size="small"
                          danger
                          icon={<DeleteOutlined style={{ fontSize: 12 }} />}
                        />
                      </Popconfirm>
                    </Space>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>

      {/* Main Chat Canvas */}
      <div
        style={{
          flex: 1,
          display: 'flex',
          flexDirection: 'column',
          minWidth: 0,
          height: '100%',
        }}
      >
        {/* Top Context Header */}
        <div
          style={{
            height: 50,
            padding: '0 22px',
            background: '#ffffff',
            borderBottom: '1px solid var(--bi-border)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            flexShrink: 0,
          }}
        >
          <Space size={10}>
            <Text strong style={{ fontSize: 14.5 }}>
              {currentConversation?.title ?? '智能查数工作台'}
            </Text>
            {currentConversation?.kind === 'alert' && (
              <Tag color="warning">告警自动诊断会话</Tag>
            )}
            {isRunActive &&
              (streamState.connectionState === 'reconnecting' ? (
                <Tag color="warning">SSE 重连中…</Tag>
              ) : streamState.status === 'waiting_input' ? (
                <Tag color="gold">等待确认</Tag>
              ) : (
                <Tag color="processing">正在推理中</Tag>
              ))}
          </Space>

          <Space size={8}>
            {isRunActive && (
              <Button
                danger
                size="small"
                icon={<StopOutlined />}
                loading={canceling}
                onClick={handleCancelRun}
              >
                停止生成
              </Button>
            )}
          </Space>
        </div>

        {/* SSE Reconnect Banner */}
        {streamState.reconnecting && (
          <Alert
            banner
            type="warning"
            showIcon
            icon={<WifiOutlined />}
            title="实时流连接中断，正在携带 Last-Event-ID 自动断点续传…"
            action={
              <Button size="small" icon={<ReloadOutlined />} onClick={reconnect}>
                立即重连
              </Button>
            }
          />
        )}

        {/* Scrollable Message Stream */}
        <div
          style={{
            flex: 1,
            overflowY: 'auto',
            padding: '20px 24px 12px',
          }}
        >
          <div style={{ maxWidth: 960, margin: '0 auto' }}>
            {msgsLoading ? (
              <div style={{ textAlign: 'center', padding: 60 }}>
                <Spin tip="加载会话记录…" />
              </div>
            ) : messages.length === 0 && !showLiveStreamCard ? (
              /* Welcome Hero & Quick Questions */
              <div style={{ padding: '28px 0 12px' }}>
                <div style={{ textAlign: 'center', marginBottom: 28 }}>
                  <div
                    style={{
                      width: 52,
                      height: 52,
                      borderRadius: 14,
                      margin: '0 auto 14px',
                      background: 'linear-gradient(135deg, #2563eb 0%, #4f46e5 100%)',
                      color: '#fff',
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      fontSize: 24,
                      boxShadow: '0 8px 20px rgba(37, 99, 235, 0.25)',
                    }}
                  >
                    <ThunderboltOutlined />
                  </div>
                  <Title level={3} style={{ margin: '0 0 8px', color: '#0f172a' }}>
                    你好，我是 Olist 智能数据分析助手
                  </Title>
                  <Text type="secondary" style={{ fontSize: 14 }}>
                    支持自然语言查数、环比/同比趋势、GMV 归因拆解、葡语评论联合诊断与图表生成
                  </Text>
                </div>

                <div
                  style={{
                    display: 'grid',
                    gridTemplateColumns: 'repeat(auto-fill, minmax(270px, 1fr))',
                    gap: 12,
                  }}
                >
                  {QUICK_QUESTIONS.map((item) => (
                    <div
                      key={item.label}
                      onClick={() => void sendQuery(item.query)}
                      style={{
                        background: '#ffffff',
                        border: '1px solid #e2e8f0',
                        borderRadius: 12,
                        padding: '14px 16px',
                        cursor: 'pointer',
                        transition: 'all 0.16s ease',
                        boxShadow: '0 1px 2px rgba(15, 23, 42, 0.03)',
                      }}
                    >
                      <div
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          marginBottom: 6,
                        }}
                      >
                        <Text strong style={{ fontSize: 13.5, color: '#0f172a' }}>
                          {item.label}
                        </Text>
                        <Tag color="blue" style={{ marginInlineEnd: 0, fontSize: 11 }}>
                          {item.tag}
                        </Tag>
                      </div>
                      <Text type="secondary" style={{ fontSize: 12.5, lineHeight: 1.5 }}>
                        {item.query}
                      </Text>
                    </div>
                  ))}
                </div>
              </div>
            ) : (
              /* Persisted Historical Messages */
              <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
                {messages.map((msg: Message) => {
                  const isUser = msg.role === 'user';
                  const payload = msg.payload_json;
                  const evidences = extractEvidencesFromPayload(payload);
                  const datasets = extractDatasetsFromPayload(payload);
                  const charts = Array.isArray(payload?.charts) ? payload.charts : [];
                  const sqls = Array.isArray(payload?.sqls) ? payload.sqls : [];
                  const toolCalls = Array.isArray(payload?.tool_calls)
                    ? payload.tool_calls
                    : [];
                  const reportIdLink =
                    payload?.report_card?.report_id ?? payload?.card?.report_id;
                  const currentFeedback = feedbackMap[msg.id];

                  if (isUser) {
                    return (
                      <div
                        key={msg.id}
                        style={{
                          display: 'flex',
                          justifyContent: 'flex-end',
                          alignItems: 'flex-start',
                          gap: 10,
                        }}
                      >
                        <div
                          style={{
                            maxWidth: '78%',
                            background: 'linear-gradient(135deg, #2563eb 0%, #1d4ed8 100%)',
                            color: '#ffffff',
                            padding: '10px 15px',
                            borderRadius: '14px 4px 14px 14px',
                            fontSize: 14.5,
                            lineHeight: 1.65,
                            boxShadow: '0 2px 8px rgba(37, 99, 235, 0.2)',
                            whiteSpace: 'pre-wrap',
                          }}
                        >
                          {msg.content}
                        </div>
                        <Avatar
                          size={34}
                          icon={<UserOutlined />}
                          style={{ background: '#1e293b', flexShrink: 0 }}
                        />
                      </div>
                    );
                  }

                  return (
                    <div
                      key={msg.id}
                      style={{
                        display: 'flex',
                        alignItems: 'flex-start',
                        gap: 10,
                      }}
                    >
                      <Avatar
                        size={34}
                        icon={<RobotOutlined />}
                        style={{
                          background: 'linear-gradient(135deg, #2563eb 0%, #4f46e5 100%)',
                          flexShrink: 0,
                        }}
                      />
                      <div
                        style={{
                          flex: 1,
                          minWidth: 0,
                          background: '#ffffff',
                          border: '1px solid var(--bi-border)',
                          borderRadius: '4px 14px 14px 14px',
                          padding: '14px 18px',
                          boxShadow: '0 1px 3px rgba(15, 23, 42, 0.04)',
                        }}
                      >
                        {toolCalls.map((tc, idx) => (
                          <SqlBlock
                            key={`${msg.id}-tc-${idx}`}
                            sql={tc.sql}
                            dsl={tc.dsl}
                            channel={tc.channel}
                            toolName={tc.tool}
                            retries={tc.retries}
                          />
                        ))}
                        {toolCalls.length === 0 &&
                          sqls.map((s, idx) => (
                            <SqlBlock key={`${msg.id}-sql-${idx}`} sql={s} channel="sql" />
                          ))}

                        {datasets.map((ds) => (
                          <DataTable key={ds.dataset_id} dataset={ds} />
                        ))}

                        {charts.map((ch) => (
                          <ChartCard key={ch.chart_id} chart={ch} />
                        ))}

                        {evidences.length > 0 && <EvidenceCard evidences={evidences} />}

                        {msg.content && (
                          <div style={{ marginTop: datasets.length || charts.length ? 12 : 0 }}>
                            <MarkdownContent content={msg.content} />
                          </div>
                        )}

                        {reportIdLink && (
                          <div style={{ marginTop: 10 }}>
                            <Button
                              type="primary"
                              ghost
                              size="small"
                              onClick={() => navigate(`/reports/${reportIdLink}`)}
                            >
                              查看异步经营研报详情 →
                            </Button>
                          </div>
                        )}

                        {/* Feedback bar */}
                        <div
                          style={{
                            marginTop: 12,
                            paddingTop: 8,
                            borderTop: '1px solid #f1f5f9',
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'space-between',
                          }}
                        >
                          <Space size={4}>
                            <Tooltip title="点赞（自动沉淀至 Few-shot 审核队列）">
                              <Button
                                type="text"
                                size="small"
                                icon={
                                  currentFeedback === 1 ? (
                                    <LikeFilled style={{ color: '#2563eb' }} />
                                  ) : (
                                    <LikeOutlined />
                                  )
                                }
                                onClick={() => void handleFeedback(msg.id, 1)}
                              >
                                有帮助
                              </Button>
                            </Tooltip>
                            <Tooltip title="点踩反馈">
                              <Button
                                type="text"
                                size="small"
                                icon={
                                  currentFeedback === -1 ? (
                                    <DislikeFilled style={{ color: '#ef4444' }} />
                                  ) : (
                                    <DislikeOutlined />
                                  )
                                }
                                onClick={() => void handleFeedback(msg.id, -1)}
                              >
                                待改进
                              </Button>
                            </Tooltip>
                          </Space>
                          {msg.run_id && (
                            <span
                              className="bi-mono"
                              style={{ fontSize: 11, color: '#94a3b8' }}
                            >
                              run: {msg.run_id.slice(0, 14)}
                            </span>
                          )}
                        </div>
                      </div>
                    </div>
                  );
                })}

                {/* Live SSE Streaming Assistant Block */}
                {showLiveStreamCard && (
                  <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10 }}>
                    <Avatar
                      size={34}
                      icon={<RobotOutlined />}
                      style={{
                        background: 'linear-gradient(135deg, #2563eb 0%, #4f46e5 100%)',
                        flexShrink: 0,
                      }}
                    />
                    <div
                      style={{
                        flex: 1,
                        minWidth: 0,
                        background: '#ffffff',
                        border: '1px solid #bfdbfe',
                        borderRadius: '4px 14px 14px 14px',
                        padding: '14px 18px',
                        boxShadow: '0 4px 14px rgba(37, 99, 235, 0.08)',
                      }}
                    >
                      <ThoughtSteps
                        steps={streamState.steps}
                        route={streamState.route}
                        isStreaming={streamState.isStreaming}
                      />

                      {streamState.toolCalls.map((tc, idx) => (
                        <SqlBlock
                          key={`live-tc-${tc.seq}-${idx}`}
                          sql={tc.sql}
                          dsl={tc.dsl}
                          channel={tc.channel}
                          toolName={tc.tool}
                          retries={
                            idx === streamState.toolCalls.length - 1
                              ? streamState.sqlRetries
                              : []
                          }
                        />
                      ))}
                      {streamState.toolCalls.length === 0 &&
                        streamState.sqlRetries.length > 0 && (
                          <SqlBlock retries={streamState.sqlRetries} defaultOpen />
                        )}

                      {streamState.datasets.map((ds) => (
                        <DataTable key={`live-ds-${ds.dataset_id}`} dataset={ds} />
                      ))}

                      {streamState.charts.map((ch) => (
                        <ChartCard key={`live-ch-${ch.chart_id}`} chart={ch} />
                      ))}

                      {streamState.evidences.length > 0 && (
                        <EvidenceCard evidences={streamState.evidences} />
                      )}

                      {streamState.clarification && (
                        <ClarifyCard
                          clarification={streamState.clarification}
                          loading={resuming}
                          onSubmitAnswer={(ans) => void handleResumeClarification(ans)}
                        />
                      )}

                      {streamState.content && (
                        <div style={{ marginTop: 12 }}>
                          <MarkdownContent content={streamState.content} />
                        </div>
                      )}

                      {streamState.error && (
                        <Alert
                          type="error"
                          showIcon
                          style={{ marginTop: 10, borderRadius: 8 }}
                          title={streamState.error}
                          action={
                            <Button
                              size="small"
                              icon={<ReloadOutlined />}
                              onClick={reconnect}
                            >
                              重试连接
                            </Button>
                          }
                        />
                      )}

                      <div
                        style={{
                          marginTop: 12,
                          paddingTop: 8,
                          borderTop: '1px solid #f1f5f9',
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          flexWrap: 'wrap',
                          gap: 8,
                        }}
                      >
                        <Space size={8}>
                          {streamState.finalMessageId && (
                            <>
                              <Button
                                type="text"
                                size="small"
                                icon={
                                  feedbackMap[streamState.finalMessageId] === 1 ? (
                                    <LikeFilled style={{ color: '#2563eb' }} />
                                  ) : (
                                    <LikeOutlined />
                                  )
                                }
                                onClick={() =>
                                  void handleFeedback(streamState.finalMessageId!, 1)
                                }
                              >
                                有帮助
                              </Button>
                              <Button
                                type="text"
                                size="small"
                                icon={
                                  feedbackMap[streamState.finalMessageId] === -1 ? (
                                    <DislikeFilled style={{ color: '#ef4444' }} />
                                  ) : (
                                    <DislikeOutlined />
                                  )
                                }
                                onClick={() =>
                                  void handleFeedback(streamState.finalMessageId!, -1)
                                }
                              >
                                待改进
                              </Button>
                            </>
                          )}
                        </Space>
                        <Space size={10} style={{ fontSize: 11.5, color: '#94a3b8' }}>
                          {streamState.usage?.latency_ms != null && (
                            <span>耗时 {streamState.usage.latency_ms} ms</span>
                          )}
                          {(streamState.usage?.tokens_in ||
                            streamState.usage?.tokens_out) && (
                            <span>
                              Tokens:{' '}
                              {(streamState.usage.tokens_in ?? 0) +
                                (streamState.usage.tokens_out ?? 0)}
                            </span>
                          )}
                          {streamState.runId && (
                            <span className="bi-mono">
                              run: {streamState.runId.slice(0, 14)}
                            </span>
                          )}
                        </Space>
                      </div>
                    </div>
                  </div>
                )}
              </div>
            )}
            <div ref={scrollAnchorRef} style={{ height: 16 }} />
          </div>
        </div>

        {/* Bottom Composer */}
        <div
          style={{
            padding: '10px 24px 16px',
            background: '#ffffff',
            borderTop: '1px solid var(--bi-border)',
            flexShrink: 0,
          }}
        >
          <div style={{ maxWidth: 960, margin: '0 auto' }}>
            {messages.length > 0 && (
              <div
                style={{
                  display: 'flex',
                  gap: 6,
                  overflowX: 'auto',
                  paddingBottom: 8,
                }}
              >
                {QUICK_QUESTIONS.slice(0, 4).map((q) => (
                  <Button
                    key={q.label}
                    size="small"
                    icon={<BulbOutlined style={{ color: '#2563eb' }} />}
                    style={{
                      borderRadius: 999,
                      fontSize: 12,
                      color: '#334155',
                      borderColor: '#e2e8f0',
                      background: '#f8fafc',
                      flexShrink: 0,
                    }}
                    onClick={() => void sendQuery(q.query)}
                  >
                    {q.label}
                  </Button>
                ))}
              </div>
            )}

            <Sender
              value={inputValue}
              onChange={(val) => setInputValue(val)}
              onSubmit={(val) => void sendQuery(val)}
              onCancel={() => void handleCancelRun()}
              loading={isRunActive && streamState.status !== 'waiting_input'}
              placeholder="输入您的数据分析问题，例如：统计 2018 年 Q2 各月 GMV 环比并画图（Enter 发送，Shift+Enter 换行）"
              autoSize={{ minRows: 1, maxRows: 4 }}
            />
          </div>
        </div>
      </div>

      {/* Rename Conversation Modal */}
      <Modal
        title="重命名会话"
        open={Boolean(renameTarget)}
        onCancel={() => setRenameTarget(null)}
        confirmLoading={renameConvMutation.isPending}
        onOk={() => {
          if (renameTarget && renameTitle.trim()) {
            renameConvMutation.mutate({
              id: renameTarget.id,
              title: renameTitle.trim(),
            });
          }
        }}
      >
        <Input
          value={renameTitle}
          onChange={(e) => setRenameTitle(e.target.value)}
          placeholder="请输入新的会话名称"
          maxLength={100}
          onPressEnter={() => {
            if (renameTarget && renameTitle.trim()) {
              renameConvMutation.mutate({
                id: renameTarget.id,
                title: renameTitle.trim(),
              });
            }
          }}
        />
      </Modal>
    </div>
  );
}
