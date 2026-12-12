import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Alert,
  Button,
  Card,
  Divider,
  Form,
  Input,
  Space,
  Tabs,
  Tag,
  Typography,
  message,
} from 'antd';
import {
  BarChartOutlined,
  LockOutlined,
  RadarChartOutlined,
  SafetyCertificateOutlined,
  ThunderboltOutlined,
  UserOutlined,
} from '@ant-design/icons';
import { extractErrorMessage } from '@/api/client';
import { loginApi, registerApi } from '@/api/endpoints';
import { useAuthStore } from '@/stores/authStore';

const { Title, Text, Paragraph } = Typography;

interface DemoAccount {
  username: string;
  password: string;
  roleLabel: string;
  color: string;
  desc: string;
}

const DEMO_ACCOUNTS: DemoAccount[] = [
  {
    username: 'admin',
    password: 'admin123456',
    roleLabel: '管理员',
    color: 'purple',
    desc: '全量权限 · 语义层 · 系统监控与回放时钟',
  },
  {
    username: 'analyst_demo',
    password: 'analyst123456',
    roleLabel: '分析师',
    color: 'blue',
    desc: '全平台查数 · 归因诊断 · 研报与预警',
  },
  {
    username: 'seller_demo',
    password: 'seller123456',
    roleLabel: '卖家 RLS',
    color: 'gold',
    desc: 'PostgreSQL 原生行级隔离 · 仅见本人订单与评论',
  },
];

export default function LoginPage() {
  const [activeTab, setActiveTab] = useState<'login' | 'register'>('login');
  const [submitting, setSubmitting] = useState(false);
  const [loginForm] = Form.useForm<{ username: string; password: string }>();
  const [registerForm] = Form.useForm<{
    username: string;
    password: string;
    confirmPassword: string;
  }>();
  const navigate = useNavigate();
  const setAuth = useAuthStore((s) => s.setAuth);

  const handleLogin = async (values: { username: string; password: string }) => {
    setSubmitting(true);
    try {
      const res = await loginApi({
        username: values.username.trim(),
        password: values.password,
      });
      setAuth({
        accessToken: res.access_token,
        refreshToken: res.refresh_token,
        user: res.user,
      });
      message.success(`欢迎回来，${res.user.username}`);
      navigate('/chat', { replace: true });
    } catch (err) {
      message.error(extractErrorMessage(err, '登录失败，请检查账号和密码'));
    } finally {
      setSubmitting(false);
    }
  };

  const handleRegister = async (values: { username: string; password: string }) => {
    setSubmitting(true);
    try {
      const res = await registerApi({
        username: values.username.trim(),
        password: values.password,
      });
      setAuth({
        accessToken: res.access_token,
        refreshToken: res.refresh_token,
        user: res.user,
      });
      message.success('注册成功，已以分析师角色自动登录');
      navigate('/chat', { replace: true });
    } catch (err) {
      message.error(extractErrorMessage(err, '注册失败'));
    } finally {
      setSubmitting(false);
    }
  };

  const handleFillDemo = (acc: DemoAccount) => {
    setActiveTab('login');
    loginForm.setFieldsValue({
      username: acc.username,
      password: acc.password,
    });
    message.info(`已填充演示账号：${acc.username} (${acc.roleLabel})`);
  };

  return (
    <div
      style={{
        minHeight: '100vh',
        display: 'grid',
        gridTemplateColumns: 'repeat(auto-fit, minmax(360px, 1fr))',
        background: 'linear-gradient(135deg, #f8fafc 0%, #eff6ff 55%, #eef2ff 100%)',
      }}
    >
      {/* Left Brand Showcase */}
      <div
        style={{
          padding: '56px 48px',
          display: 'flex',
          flexDirection: 'column',
          justifyContent: 'center',
          maxWidth: 640,
          margin: '0 auto',
        }}
      >
        <Space size={12} style={{ marginBottom: 24 }}>
          <div
            style={{
              width: 44,
              height: 44,
              borderRadius: 12,
              background: 'linear-gradient(135deg, #2563eb 0%, #4f46e5 100%)',
              color: '#fff',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              fontWeight: 800,
              fontSize: 18,
              boxShadow: '0 8px 20px rgba(37, 99, 235, 0.28)',
            }}
          >
            BI
          </div>
          <div>
            <Title level={3} style={{ margin: 0, color: '#0f172a' }}>
              ChatBI Olist
            </Title>
            <Text type="secondary" style={{ fontSize: 13 }}>
              巴西电商多角色智能查数与经营洞察平台
            </Text>
          </div>
        </Space>

        <Title level={2} style={{ marginTop: 0, marginBottom: 14, color: '#0f172a', lineHeight: 1.3 }}>
          用自然语言完成查数、归因、差评诊断与异步经营研报
        </Title>
        <Paragraph style={{ fontSize: 15, color: '#475569', marginBottom: 32, lineHeight: 1.75 }}>
          基于语义层 Metric DSL + 安全 SQL 双通道、Redis Stream 断点续传、Celery 并发研报与
          PostgreSQL 原生全表 RLS 构建的企业级 Data Agent 工程平台。
        </Paragraph>

        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 14 }}>
          {[
            {
              icon: <BarChartOutlined style={{ color: '#2563eb', fontSize: 18 }} />,
              title: '语义层 DSL + 自愈 SQL',
              desc: '13 个同粒度口径指标与 AST 白名单校验',
            },
            {
              icon: <ThunderboltOutlined style={{ color: '#7c3aed', fontSize: 18 }} />,
              title: '数字 + 葡语评论联合诊断',
              desc: '确定性归因拆解 + 葡/中双语证据溯源',
            },
            {
              icon: <RadarChartOutlined style={{ color: '#d97706', fontSize: 18 }} />,
              title: '智能监控与数据回放',
              desc: '自然语言配规则 + 模拟时钟历史演练',
            },
            {
              icon: <SafetyCertificateOutlined style={{ color: '#059669', fontSize: 18 }} />,
              title: '全表原生 RLS 权限隔离',
              desc: '卖家视图自动强制行级数据隔离',
            },
          ].map((item) => (
            <div
              key={item.title}
              style={{
                background: 'rgba(255,255,255,0.82)',
                border: '1px solid #e2e8f0',
                borderRadius: 12,
                padding: '14px 16px',
                backdropFilter: 'blur(8px)',
              }}
            >
              <div style={{ marginBottom: 6 }}>{item.icon}</div>
              <div style={{ fontWeight: 600, fontSize: 13.5, color: '#0f172a', marginBottom: 4 }}>
                {item.title}
              </div>
              <div style={{ fontSize: 12, color: '#64748b', lineHeight: 1.5 }}>{item.desc}</div>
            </div>
          ))}
        </div>
      </div>

      {/* Right Auth Card */}
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          padding: '32px 24px',
        }}
      >
        <Card
          style={{
            width: '100%',
            maxWidth: 440,
            borderRadius: 16,
            borderColor: '#e2e8f0',
            boxShadow: '0 16px 40px rgba(15, 23, 42, 0.08)',
          }}
        >
          <Tabs
            activeKey={activeTab}
            onChange={(key) => setActiveTab(key as 'login' | 'register')}
            centered
            items={[
              {
                key: 'login',
                label: '账号登录',
                children: (
                  <Form
                    form={loginForm}
                    layout="vertical"
                    onFinish={handleLogin}
                    autoComplete="off"
                    style={{ marginTop: 8 }}
                  >
                    <Form.Item
                      label="用户名"
                      name="username"
                      rules={[{ required: true, message: '请输入用户名' }]}
                    >
                      <Input
                        size="large"
                        prefix={<UserOutlined style={{ color: '#94a3b8' }} />}
                        placeholder="如 admin / analyst_demo / seller_demo"
                      />
                    </Form.Item>
                    <Form.Item
                      label="密码"
                      name="password"
                      rules={[{ required: true, message: '请输入密码' }]}
                    >
                      <Input.Password
                        size="large"
                        prefix={<LockOutlined style={{ color: '#94a3b8' }} />}
                        placeholder="请输入登录密码"
                      />
                    </Form.Item>
                    <Form.Item style={{ marginBottom: 12 }}>
                      <Button
                        type="primary"
                        htmlType="submit"
                        size="large"
                        block
                        loading={submitting}
                        style={{ borderRadius: 8, fontWeight: 600 }}
                      >
                        登录平台
                      </Button>
                    </Form.Item>
                  </Form>
                ),
              },
              {
                key: 'register',
                label: '注册新账号',
                children: (
                  <div style={{ marginTop: 8 }}>
                    <Alert
                      type="info"
                      showIcon
                      style={{ marginBottom: 16, borderRadius: 8 }}
                      title="公开注册默认锁定为分析师角色 (analyst)"
                    />
                    <Form
                      form={registerForm}
                      layout="vertical"
                      onFinish={handleRegister}
                      autoComplete="off"
                    >
                      <Form.Item
                        label="用户名"
                        name="username"
                        rules={[
                          { required: true, message: '请输入用户名' },
                          { min: 3, max: 64, message: '长度需为 3~64 个字符' },
                          {
                            pattern: /^[a-zA-Z0-9_.-]+$/,
                            message: '仅支持字母、数字、下划线、点或连字符',
                          },
                        ]}
                      >
                        <Input
                          size="large"
                          prefix={<UserOutlined style={{ color: '#94a3b8' }} />}
                          placeholder="3-64 位英文/数字用户名"
                        />
                      </Form.Item>
                      <Form.Item
                        label="密码"
                        name="password"
                        rules={[
                          { required: true, message: '请设置密码' },
                          { min: 6, message: '密码至少 6 位' },
                        ]}
                      >
                        <Input.Password
                          size="large"
                          prefix={<LockOutlined style={{ color: '#94a3b8' }} />}
                          placeholder="至少 6 位字符"
                        />
                      </Form.Item>
                      <Form.Item
                        label="确认密码"
                        name="confirmPassword"
                        dependencies={['password']}
                        rules={[
                          { required: true, message: '请再次输入密码' },
                          ({ getFieldValue }) => ({
                            validator(_, value) {
                              if (!value || getFieldValue('password') === value) {
                                return Promise.resolve();
                              }
                              return Promise.reject(new Error('两次输入的密码不一致'));
                            },
                          }),
                        ]}
                      >
                        <Input.Password
                          size="large"
                          prefix={<LockOutlined style={{ color: '#94a3b8' }} />}
                          placeholder="再次输入密码"
                        />
                      </Form.Item>
                      <Form.Item style={{ marginBottom: 8 }}>
                        <Button
                          type="primary"
                          htmlType="submit"
                          size="large"
                          block
                          loading={submitting}
                          style={{ borderRadius: 8, fontWeight: 600 }}
                        >
                          注册并进入平台
                        </Button>
                      </Form.Item>
                    </Form>
                  </div>
                ),
              },
            ]}
          />

          <Divider style={{ margin: '14px 0 12px', fontSize: 12, color: '#64748b' }}>
            一键填充演示账号
          </Divider>

          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            {DEMO_ACCOUNTS.map((acc) => (
              <button
                key={acc.username}
                type="button"
                onClick={() => handleFillDemo(acc)}
                style={{
                  display: 'flex',
                  flexDirection: 'column',
                  alignItems: 'stretch',
                  width: '100%',
                  boxSizing: 'border-box',
                  padding: '9px 12px',
                  textAlign: 'left',
                  borderRadius: 10,
                  border: '1px solid #e2e8f0',
                  background: '#f8fafc',
                  cursor: 'pointer',
                  fontFamily: 'inherit',
                  transition: 'border-color 0.15s ease, background 0.15s ease',
                }}
              >
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 8,
                    width: '100%',
                    flexWrap: 'wrap',
                  }}
                >
                  <Space size={6}>
                    <span
                      className="bi-mono"
                      style={{ fontWeight: 600, fontSize: 12.5, color: '#0f172a' }}
                    >
                      {acc.username}
                    </span>
                    <Tag color={acc.color} style={{ marginInlineEnd: 0, fontSize: 11 }}>
                      {acc.roleLabel}
                    </Tag>
                  </Space>
                  <span className="bi-mono" style={{ fontSize: 11, color: '#94a3b8' }}>
                    {acc.password}
                  </span>
                </div>
                <div
                  style={{
                    fontSize: 11.5,
                    color: '#64748b',
                    marginTop: 4,
                    lineHeight: 1.45,
                    whiteSpace: 'normal',
                    wordBreak: 'break-word',
                  }}
                >
                  {acc.desc}
                </div>
              </button>
            ))}
          </div>
        </Card>
      </div>
    </div>
  );
}
