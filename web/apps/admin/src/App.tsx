import { App as AntdApp, ConfigProvider, theme } from "antd";
import type { ThemeConfig } from "antd";
import zhCN from "antd/locale/zh_CN";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { ApiError } from "@wscf/shared";
import { AppLayout } from "./components/AppLayout";
import { RequireAuth } from "./components/RequireAuth";
import { LoginPage } from "./pages/LoginPage";
import { ModelsPage } from "./pages/ModelsPage";
import { VoiceBaselinePage } from "./pages/VoiceBaselinePage";
import { SlangInjectPage } from "./pages/SlangInjectPage";
import { StaffListPage } from "./pages/StaffListPage";
import { StaffDetailPage } from "./pages/StaffDetailPage";
import { AreaListPage } from "./pages/AreaListPage";
import { AreaDetailPage } from "./pages/AreaDetailPage";
import { InmateListPage } from "./pages/InmateListPage";
import { DeviceListPage } from "./pages/DeviceListPage";
import { EmotionLivePage } from "./pages/EmotionLivePage";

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

const themeConfig: ThemeConfig = {
  algorithm: theme.darkAlgorithm,
  token: {
    colorPrimary: "#3F8CFF",
    colorInfo: "#3F8CFF",
    colorSuccess: "#2EE6A8",
    colorWarning: "#FFC24B",
    colorError: "#FF5E6C",
    colorBgBase: "#05080F",
    colorBgContainer: "#0D1626",
    colorBgElevated: "#101A2D",
    colorBorder: "rgba(86,140,220,.16)",
    colorBorderSecondary: "rgba(86,140,220,.10)",
    colorText: "#E9F0FA",
    colorTextSecondary: "#93A7C2",
    colorTextTertiary: "#5C7191",
    colorTextQuaternary: "var(--text-dim)",
    borderRadius: 14,
    borderRadiusLG: 14,
    borderRadiusSM: 8,
    controlHeight: 34,
    fontSize: 13,
    fontFamily: '"Microsoft YaHei UI","Microsoft YaHei","PingFang SC",sans-serif',
    controlOutline: "rgba(63, 140, 255, 0.18)",
  },
  components: {
    Layout: {
      bodyBg: "#05080F",
      headerBg: "rgba(11, 17, 28, 0.72)",
      siderBg: "#0D1626",
      headerHeight: 62,
      headerPadding: "0 22px",
      headerColor: "#E9F0FA",
    },
    Menu: {
      darkItemBg: "transparent",
      darkSubMenuItemBg: "rgba(8, 13, 22, 0.6)",
      darkItemSelectedBg: "rgba(63, 140, 255, 0.16)",
      darkItemHoverBg: "rgba(63, 140, 255, 0.08)",
      darkItemColor: "#93A7C2",
      darkItemSelectedColor: "#E9F0FA",
      darkItemHoverColor: "#E9F0FA",
      itemHeight: 42,
      itemBorderRadius: 8,
      itemMarginInline: 0,
    },
    Table: {
      headerBg: "#101827",
      headerColor: "#5C7191",
      headerSplitColor: "transparent",
      rowHoverBg: "rgba(63, 140, 255, 0.06)",
      borderColor: "rgba(86,140,220,.10)",
      cellPaddingBlock: 11,
      cellPaddingInline: 14,
      footerBg: "transparent",
      headerBorderRadius: 10,
    },
    Card: {
      headerBg: "transparent",
      headerFontSize: 15,
      extraColor: "#93A7C2",
    },
    Collapse: {
      headerBg: "transparent",
      contentBg: "transparent",
    },
    Descriptions: {
      labelBg: "rgba(86, 140, 220, 0.1)",
      titleMarginBottom: 12,
    },
    Tabs: {
      itemColor: "#93A7C2",
      itemHoverColor: "#3F8CFF",
      itemSelectedColor: "#3F8CFF",
      inkBarColor: "#3F8CFF",
      titleFontSize: 14,
    },
    Progress: {
      defaultColor: "#3F8CFF",
      remainingColor: "rgba(86, 140, 220, 0.12)",
    },
    Alert: {
      defaultPadding: "10px 14px",
      withDescriptionPadding: "14px 18px",
    },
    Tag: {
      defaultBg: "rgba(86, 140, 220, 0.14)",
      defaultColor: "#93A7C2",
    },
  },
};

export default function App() {
  return (
    <ConfigProvider locale={zhCN} theme={themeConfig}>
      <AntdApp component={false}>
        <QueryClientProvider client={queryClient}>
          <BrowserRouter>
            <Routes>
              <Route path="/login" element={<LoginPage />} />
              <Route
                element={
                  <RequireAuth>
                    <AppLayout />
                  </RequireAuth>
                }
              >
                {/* 默认路由：模型上线（契约 §E：默认 /models） */}
                <Route index element={<Navigate to="/models" replace />} />
                <Route path="/models" element={<ModelsPage />} />
                {/* 声线基准 / 黑话注入：页面实现由 fe-admin-voice-slang 提供，shell 只挂路由 */}
                <Route path="/voice" element={<VoiceBaselinePage />} />
                <Route path="/slang" element={<SlangInjectPage />} />
                <Route path="/manage/staff" element={<StaffListPage />} />
                <Route path="/manage/staff/:id" element={<StaffDetailPage />} />
                <Route path="/manage/areas" element={<AreaListPage />} />
                <Route path="/manage/areas/:id" element={<AreaDetailPage />} />
                <Route path="/manage/inmates" element={<InmateListPage />} />
                <Route path="/manage/devices" element={<DeviceListPage />} />
                {/* 保留页（不进侧边栏，仅兼容旧直达链接）：实时监测 / 演示案例 */}
                <Route path="/live" element={<EmotionLivePage />} />
                {/* 旧入口兼容：态势总览文件保留但不再引用，统一回落到默认页；旧黑话规则页 → 黑话注入 */}
                <Route path="/overview" element={<Navigate to="/models" replace />} />
                <Route path="/rules/slang" element={<Navigate to="/slang" replace />} />
              </Route>
              <Route path="*" element={<Navigate to="/models" replace />} />
            </Routes>
          </BrowserRouter>
        </QueryClientProvider>
      </AntdApp>
    </ConfigProvider>
  );
}
