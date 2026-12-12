import { useEffect, type ReactNode } from 'react';
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom';
import { Result, Button } from 'antd';
import { getMeApi } from '@/api/endpoints';
import { AppLayout } from '@/components/AppLayout';
import AdminPage from '@/pages/Admin';
import ChatPage from '@/pages/Chat';
import LoginPage from '@/pages/Login';
import MonitorsPage from '@/pages/Monitors';
import ReportsPage from '@/pages/Reports';
import SemanticPage from '@/pages/Semantic';
import { useAuthStore } from '@/stores/authStore';

function RequireAuth({ children }: { children: ReactNode }) {
  const accessToken = useAuthStore((s) => s.accessToken);
  const setUser = useAuthStore((s) => s.setUser);

  useEffect(() => {
    if (!accessToken) return;
    let active = true;
    void getMeApi()
      .then((me) => {
        if (active) setUser(me);
      })
      .catch(() => {
        // 401 refresh/redirect handled centrally by apiClient interceptor
      });
    return () => {
      active = false;
    };
  }, [accessToken, setUser]);

  if (!accessToken) {
    return <Navigate to="/login" replace />;
  }

  return <AppLayout>{children}</AppLayout>;
}

function RequireAdmin({ children }: { children: ReactNode }) {
  const user = useAuthStore((s) => s.user);
  if (user && user.role !== 'admin') {
    return (
      <Result
        status="403"
        title="无访问权限"
        subTitle="此页面仅限管理员 (admin) 访问。"
        extra={
          <Button type="primary" href="/chat">
            返回智能查数
          </Button>
        }
      />
    );
  }
  return <>{children}</>;
}

function PublicOnly({ children }: { children: ReactNode }) {
  const accessToken = useAuthStore((s) => s.accessToken);
  if (accessToken) {
    return <Navigate to="/chat" replace />;
  }
  return <>{children}</>;
}

export default function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route
          path="/login"
          element={
            <PublicOnly>
              <LoginPage />
            </PublicOnly>
          }
        />

        <Route
          path="/chat"
          element={
            <RequireAuth>
              <ChatPage />
            </RequireAuth>
          }
        />
        <Route
          path="/chat/:id"
          element={
            <RequireAuth>
              <ChatPage />
            </RequireAuth>
          }
        />

        <Route
          path="/reports"
          element={
            <RequireAuth>
              <ReportsPage />
            </RequireAuth>
          }
        />
        <Route
          path="/reports/:id"
          element={
            <RequireAuth>
              <ReportsPage />
            </RequireAuth>
          }
        />

        <Route
          path="/monitors"
          element={
            <RequireAuth>
              <MonitorsPage />
            </RequireAuth>
          }
        />

        <Route
          path="/semantic"
          element={
            <RequireAuth>
              <RequireAdmin>
                <SemanticPage />
              </RequireAdmin>
            </RequireAuth>
          }
        />

        <Route
          path="/admin"
          element={
            <RequireAuth>
              <RequireAdmin>
                <AdminPage />
              </RequireAdmin>
            </RequireAuth>
          }
        />

        <Route path="*" element={<Navigate to="/chat" replace />} />
      </Routes>
    </BrowserRouter>
  );
}
