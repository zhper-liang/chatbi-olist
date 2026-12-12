import { useMemo, useState, type ReactNode } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import {
  Avatar,
  Button,
  Layout,
  Menu,
  Space,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd';
import {
  AlertOutlined,
  ApartmentOutlined,
  ControlOutlined,
  FileTextOutlined,
  LogoutOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  MessageOutlined,
  SafetyCertificateOutlined,
  UserOutlined,
} from '@ant-design/icons';
import type { MenuProps } from 'antd';
import { logoutApi } from '@/api/endpoints';
import { useAuthStore } from '@/stores/authStore';
import { useChatStore } from '@/stores/chatStore';

const { Header, Sider, Content } = Layout;
const { Text } = Typography;

const ROLE_META: Record<string, { label: string; color: string }> = {
  admin: { label: '管理员', color: 'purple' },
  analyst: { label: '分析师', color: 'blue' },
  seller: { label: '卖家视角', color: 'gold' },
};

interface AppLayoutProps {
  children: ReactNode;
}

export function AppLayout({ children }: AppLayoutProps) {
  const [collapsed, setCollapsed] = useState(false);
  const navigate = useNavigate();
  const location = useLocation();
  const user = useAuthStore((s) => s.user);
  const refreshToken = useAuthStore((s) => s.refreshToken);
  const clearAuth = useAuthStore((s) => s.clearAuth);
  const resetChatState = useChatStore((s) => s.resetChatState);

  const isAdmin = user?.role === 'admin';
  const isSeller = user?.role === 'seller';

  const selectedKey = useMemo(() => {
    if (location.pathname.startsWith('/reports')) return '/reports';
    if (location.pathname.startsWith('/monitors')) return '/monitors';
    if (location.pathname.startsWith('/semantic')) return '/semantic';
    if (location.pathname.startsWith('/admin')) return '/admin';
    return '/chat';
  }, [location.pathname]);

  const menuItems: MenuProps['items'] = useMemo(() => {
    const base: MenuProps['items'] = [
      {
        key: '/chat',
        icon: <MessageOutlined />,
        label: '智能查数',
      },
      {
        key: '/reports',
        icon: <FileTextOutlined />,
        label: '经营研报',
      },
      {
        key: '/monitors',
        icon: <AlertOutlined />,
        label: '智能监控',
      },
    ];
    if (isAdmin) {
      base.push(
        { type: 'divider' },
        {
          key: '/semantic',
          icon: <ApartmentOutlined />,
          label: '语义层管理',
        },
        {
          key: '/admin',
          icon: <ControlOutlined />,
          label: '系统管理',
        },
      );
    }
    return base;
  }, [isAdmin]);

  const handleLogout = async () => {
    try {
      if (refreshToken) {
        await logoutApi(refreshToken);
      }
    } catch {
      // Proceed to clear local session even if server revoke failed
    } finally {
      clearAuth();
      resetChatState();
      message.success('已安全退出登录');
      navigate('/login', { replace: true });
    }
  };

  const roleInfo = user?.role
    ? ROLE_META[user.role] ?? { label: user.role, color: 'default' }
    : { label: '访客', color: 'default' };

  return (
    <Layout style={{ minHeight: '100vh', background: 'var(--bi-bg)' }}>
      <Sider
        className="no-print"
        width={220}
        collapsedWidth={68}
        collapsible
        collapsed={collapsed}
        trigger={null}
        theme="light"
        style={{
          borderRight: '1px solid var(--bi-border)',
          position: 'sticky',
          top: 0,
          height: '100vh',
          display: 'flex',
          flexDirection: 'column',
        }}
      >
        <div
          style={{
            height: 58,
            display: 'flex',
            alignItems: 'center',
            justifyContent: collapsed ? 'center' : 'space-between',
            padding: collapsed ? '0 12px' : '0 16px',
            borderBottom: '1px solid var(--bi-border)',
          }}
        >
          <Space
            size={10}
            style={{ cursor: 'pointer' }}
            onClick={() => navigate('/chat')}
          >
            <div
              style={{
                width: 32,
                height: 32,
                borderRadius: 9,
                background: 'linear-gradient(135deg, #2563eb 0%, #4f46e5 100%)',
                color: '#fff',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                fontWeight: 700,
                fontSize: 15,
                boxShadow: '0 2px 8px rgba(37, 99, 235, 0.28)',
              }}
            >
              BI
            </div>
            {!collapsed && (
              <div style={{ lineHeight: 1.2 }}>
                <div style={{ fontWeight: 700, fontSize: 14.5, color: '#0f172a' }}>
                  ChatBI Olist
                </div>
                <div style={{ fontSize: 11, color: '#64748b' }}>智能数据分析平台</div>
              </div>
            )}
          </Space>
        </div>

        <Menu
          mode="inline"
          selectedKeys={[selectedKey]}
          items={menuItems}
          onClick={({ key }) => navigate(key)}
          style={{
            borderInlineEnd: 'none',
            padding: '10px 8px',
            flex: 1,
          }}
        />

        <div
          style={{
            padding: '12px',
            borderTop: '1px solid var(--bi-border)',
            display: 'flex',
            justifyContent: collapsed ? 'center' : 'flex-end',
          }}
        >
          <Button
            type="text"
            size="small"
            icon={collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />}
            onClick={() => setCollapsed((c) => !c)}
          >
            {!collapsed && '收起导航'}
          </Button>
        </div>
      </Sider>

      <Layout style={{ background: 'var(--bi-bg)', minWidth: 0 }}>
        <Header
          className="no-print"
          style={{
            height: 58,
            lineHeight: '58px',
            padding: '0 20px',
            background: '#ffffff',
            borderBottom: '1px solid var(--bi-border)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            position: 'sticky',
            top: 0,
            zIndex: 20,
          }}
        >
          <Space size={10}>
            {isSeller && (
              <Tooltip
                title={`PostgreSQL 原生全表 RLS 已启用：所有查询、指标与评论自动隔离至卖家 ${user?.seller_id ?? ''}`}
              >
                <Tag
                  color="gold"
                  icon={<SafetyCertificateOutlined />}
                  style={{
                    marginInlineEnd: 0,
                    padding: '2px 10px',
                    borderRadius: 999,
                    fontWeight: 500,
                  }}
                >
                  卖家数据隔离 (RLS):{' '}
                  <span className="bi-mono">
                    {user?.seller_id ? `${user.seller_id.slice(0, 12)}…` : '已绑定'}
                  </span>
                </Tag>
              </Tooltip>
            )}
          </Space>

          <Space size={12}>
            <Space size={8}>
              <Avatar
                size={30}
                icon={<UserOutlined />}
                style={{
                  backgroundColor: isAdmin
                    ? '#7c3aed'
                    : isSeller
                      ? '#d97706'
                      : '#2563eb',
                }}
              />
              <div style={{ lineHeight: 1.25 }}>
                <Text strong style={{ fontSize: 13, display: 'block' }}>
                  {user?.username ?? '未登录'}
                </Text>
              </div>
              <Tag color={roleInfo.color} style={{ marginInlineEnd: 0 }}>
                {roleInfo.label}
              </Tag>
            </Space>

            <Tooltip title="退出登录">
              <Button
                type="text"
                size="small"
                icon={<LogoutOutlined />}
                onClick={handleLogout}
              >
                退出
              </Button>
            </Tooltip>
          </Space>
        </Header>

        <Content
          style={{
            padding: selectedKey === '/chat' ? 0 : 20,
            minHeight: 'calc(100vh - 58px)',
            overflowX: 'hidden',
          }}
        >
          {children}
        </Content>
      </Layout>
    </Layout>
  );
}
