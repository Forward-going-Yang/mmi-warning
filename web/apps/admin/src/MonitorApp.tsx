/**
 * 独立实时监控入口（monitor.html → 部署为 8503 的 /）。
 *
 * - 不套 AppLayout / 侧边栏 / 路由，直接渲染 EmotionLivePage；
 * - 有 token 直接进监测页，无 token 显示极简登录表单（复用 /api/auth/login）；
 * - 401 时清 token 回到登录态（通过 portal.ts 的 setUnauthorizedHandler，不整页跳转）；
 * - 监测逻辑全部复用 pages/EmotionLivePage.tsx，本文件只做入口与鉴权壳。
 */
import { useEffect, useState } from "react";
import { App as AntdApp, Alert, Button, ConfigProvider, Form, Input, theme } from "antd";
import type { ThemeConfig } from "antd";
import zhCN from "antd/locale/zh_CN";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { IdcardOutlined, LockOutlined } from "@ant-design/icons";
import { ApiError, THEME } from "@wscf/shared";
import type { LoginResult, UserInfo } from "@wscf/shared";
import { EmotionLivePage } from "./pages/EmotionLivePage";
import { clearSession, getToken, getUser, saveSession } from "./lib/auth";
import { errorMessage, login, setUnauthorizedHandler } from "./lib/portal";
import "./styles.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 10_000,
      refetchOnWindowFocus: false,
      retry: (failureCount, error) => {
        if (error instanceof ApiError && (error.status === 401 || error.status === 403 || error.status === 404)) {
          return false;
        }
        return failureCount < 2;
      },
    },
  },
});

/** 与后台同一套暗色 token（AppLayout 之外的最小复刻）。 */
const monitorTheme: ThemeConfig = {
  algorithm: theme.darkAlgorithm,
  token: {
    colorPrimary: THEME.blue,
    colorInfo: THEME.blue,
    colorSuccess: THEME.green,
    colorWarning: THEME.amber,
    colorError: THEME.red,
    colorBgBase: THEME.bg,
    colorBgLayout: THEME.bg,
    colorBgContainer: THEME.panel,
    colorBgElevated: THEME.panel2,
    colorBorder: THEME.line,
    colorBorderSecondary: "rgba(36, 50, 71, 0.7)",
    colorText: THEME.text,
    colorTextSecondary: THEME.muted,
    colorTextTertiary: "#6b7d96",
    colorTextQuaternary: "#4d5f78",
    borderRadius: 8,
    fontFamily:
      "'Inter', 'HarmonyOS Sans SC', 'Noto Sans SC', -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif",
    controlOutline: "rgba(77, 163, 255, 0.18)",
  },
  components: {
    Table: {
      headerBg: "#101827",
      headerColor: THEME.muted,
      headerSplitColor: "transparent",
      rowHoverBg: "rgba(77, 163, 255, 0.06)",
      borderColor: THEME.line,
      cellPaddingBlock: 13,
      cellPaddingInline: 14,
      footerBg: "transparent",
      headerBorderRadius: 10,
    },
    Card: {
      headerBg: "transparent",
      headerFontSize: 15,
      extraColor: THEME.muted,
    },
    Tabs: {
      itemColor: THEME.muted,
      itemHoverColor: THEME.blue,
      itemSelectedColor: THEME.blue,
      inkBarColor: THEME.blue,
      titleFontSize: 14,
    },
    Progress: {
      defaultColor: THEME.blue,
      remainingColor: "rgba(36, 50, 71, 0.65)",
    },
    Alert: {
      defaultPadding: "10px 14px",
      withDescriptionPadding: "14px 18px",
    },
    Tag: {
      defaultBg: "rgba(36, 50, 71, 0.55)",
      defaultColor: "#9fb1c9",
    },
  },
};

const shellStyle = {
  minHeight: "100vh",
  background:
    "radial-gradient(1100px 560px at 12% -12%, rgba(77, 163, 255, 0.1), transparent 60%), " +
    "radial-gradient(900px 480px at 92% -6%, rgba(201, 166, 255, 0.07), transparent 55%), " +
    THEME.bg,
} as const;

const topbarStyle = {
  position: "sticky",
  top: 0,
  zIndex: 20,
  display: "flex",
  alignItems: "center",
  justifyContent: "space-between",
  gap: 12,
  padding: "10px 22px",
  background: "rgba(11, 17, 28, 0.85)",
  borderBottom: "1px solid " + THEME.line,
  backdropFilter: "blur(10px)",
} as const;

const badgeStyle = {
  padding: "1px 8px",
  borderRadius: 999,
  border: "1px solid rgba(77, 163, 255, 0.45)",
  background: "rgba(77, 163, 255, 0.12)",
  color: THEME.blue,
  fontSize: 11,
  lineHeight: "18px",
  letterSpacing: "0.04em",
} as const;

/* ---------------- 极简登录 ---------------- */

interface LoginFormValues {
  police_id: string;
  password: string;
}

function MonitorLogin({ onLoggedIn }: { onLoggedIn: (result: LoginResult) => void }) {
  const { message } = AntdApp.useApp();
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleFinish = async (values: LoginFormValues) => {
    setSubmitting(true);
    setError(null);
    try {
      const result = await login(values.police_id.trim(), values.password);
      saveSession(result);
      queryClient.clear();
      message.success("登录成功，" + result.user.name);
      onLoggedIn(result);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      style={{
        minHeight: "100vh",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: 24,
      }}
    >
      <div
        style={{
          width: "100%",
          maxWidth: 380,
          padding: "26px 26px 20px",
          borderRadius: 14,
          border: "1px solid " + THEME.line,
          background: "linear-gradient(165deg, rgba(24, 35, 51, 0.9), rgba(13, 20, 32, 0.96))",
          boxShadow: "0 18px 50px rgba(0, 0, 0, 0.45)",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 6 }}>
          <span
            style={{
              width: 30,
              height: 30,
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              borderRadius: 8,
              background: "rgba(77, 163, 255, 0.16)",
              color: THEME.blue,
              fontWeight: 700,
              fontSize: 15,
            }}
          >
            W
          </span>
          <span style={{ fontSize: 17, fontWeight: 700, color: THEME.text }}>实时偏离监控</span>
          <span style={badgeStyle}>试验</span>
        </div>
        <p style={{ margin: "0 0 18px", color: THEME.muted, fontSize: 12.5, lineHeight: 1.7 }}>
          独立监控入口：请使用警号与密码登录。登录后仅显示实时偏离监测页面，不提供后台管理与导航。
        </p>

        {error ? <Alert style={{ marginBottom: 14 }} type="error" showIcon message={error} /> : null}

        <Form layout="vertical" requiredMark={false} onFinish={handleFinish}>
          <Form.Item name="police_id" label="警号" rules={[{ required: true, whitespace: true, message: "请输入警号" }]}>
            <Input size="large" prefix={<IdcardOutlined />} placeholder="请输入警号" autoComplete="username" allowClear />
          </Form.Item>
          <Form.Item name="password" label="密码" rules={[{ required: true, message: "请输入密码" }]}>
            <Input.Password
              size="large"
              prefix={<LockOutlined />}
              placeholder="请输入密码"
              autoComplete="current-password"
            />
          </Form.Item>
          <Button type="primary" htmlType="submit" size="large" block loading={submitting}>
            登 录
          </Button>
        </Form>

        <div style={{ marginTop: 14, color: "rgba(142, 160, 184, 0.55)", fontSize: 11.5, textAlign: "center" }}>
          内网部署 · 仅限授权人员使用
        </div>
      </div>
    </div>
  );
}

/* ---------------- 监控壳 ---------------- */

function MonitorShell({ user, onLogout }: { user: UserInfo | null; onLogout: () => void }) {
  return (
    <div style={shellStyle}>
      <header style={topbarStyle}>
        <div style={{ display: "flex", alignItems: "center", gap: 10, minWidth: 0 }}>
          <span
            style={{
              width: 8,
              height: 8,
              borderRadius: "50%",
              background: THEME.green,
              boxShadow: "0 0 10px rgba(61, 220, 151, 0.8)",
            }}
          />
          <span style={{ fontSize: 15, fontWeight: 700, color: THEME.text, letterSpacing: "0.02em" }}>
            实时偏离监控
          </span>
          <span style={badgeStyle}>试验</span>
          <span style={{ color: THEME.muted, fontSize: 12 }}>独立端口 · 仅监测</span>
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
          {user ? (
            <span style={{ color: THEME.muted, fontSize: 12 }}>
              {user.name} · {user.police_id}
            </span>
          ) : null}
          <Button size="small" onClick={onLogout}>
            退出
          </Button>
        </div>
      </header>
      <main style={{ padding: "18px 22px 48px" }}>
        <EmotionLivePage />
      </main>
    </div>
  );
}

/* ---------------- 根组件 ---------------- */

export function MonitorApp() {
  const [token, setToken] = useState<string | null>(() => getToken());

  useEffect(() => setUnauthorizedHandler(() => setToken(null)), []);

  const user = token ? getUser() : null;

  const handleLogout = () => {
    clearSession();
    queryClient.clear();
    setToken(null);
  };

  return (
    <ConfigProvider locale={zhCN} theme={monitorTheme}>
      <AntdApp component={false}>
        <QueryClientProvider client={queryClient}>
          {token ? (
            <MonitorShell user={user} onLogout={handleLogout} />
          ) : (
            <MonitorLogin onLoggedIn={(result) => setToken(result.token)} />
          )}
        </QueryClientProvider>
      </AntdApp>
    </ConfigProvider>
  );
}

const container = document.getElementById("root");
if (!container) {
  throw new Error("找不到 #root 挂载点");
}

createRoot(container).render(<MonitorApp />);
