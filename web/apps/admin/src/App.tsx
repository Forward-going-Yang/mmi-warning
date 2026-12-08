import { App as AntdApp, ConfigProvider, theme } from "antd";
import type { ThemeConfig } from "antd";
import zhCN from "antd/locale/zh_CN";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { ApiError, THEME } from "@wscf/shared";
import { AppLayout } from "./components/AppLayout";
import { RequireAuth } from "./components/RequireAuth";
import { LoginPage } from "./pages/LoginPage";
import { OverviewPage } from "./pages/OverviewPage";
import { ModelsPage } from "./pages/ModelsPage";
import { StaffListPage } from "./pages/StaffListPage";
import { StaffDetailPage } from "./pages/StaffDetailPage";
import { AreaListPage } from "./pages/AreaListPage";
import { AreaDetailPage } from "./pages/AreaDetailPage";
import { InmateListPage } from "./pages/InmateListPage";
import { DeviceListPage } from "./pages/DeviceListPage";
import { EmotionLivePage } from "./pages/EmotionLivePage";
import { DemoCasesPage } from "./pages/DemoCasesPage";
import { SlangRulesPage } from "./pages/SlangRulesPage";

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
      "'HarmonyOS Sans SC', 'Noto Sans SC', -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif",
    controlOutline: "rgba(63, 140, 255, 0.18)",
  },
  components: {
    Layout: {
      bodyBg: THEME.bg,
      headerBg: "rgba(11, 17, 28, 0.72)",
      siderBg: "#0b111c",
      headerHeight: 64,
      headerPadding: "0 22px",
      headerColor: THEME.text,
    },
    Menu: {
      darkItemBg: "transparent",
      darkSubMenuItemBg: "rgba(8, 13, 22, 0.6)",
      darkItemSelectedBg: "rgba(63, 140, 255, 0.16)",
      darkItemHoverBg: "rgba(63, 140, 255, 0.08)",
      darkItemColor: "#9fb1c9",
      darkItemSelectedColor: "#e9eff8",
      darkItemHoverColor: "#e9eff8",
      itemHeight: 42,
      itemBorderRadius: 8,
      itemMarginInline: 0,
    },
    Table: {
      headerBg: "#101827",
      headerColor: THEME.muted,
      headerSplitColor: "transparent",
      rowHoverBg: "rgba(63, 140, 255, 0.06)",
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
    Collapse: {
      headerBg: "transparent",
      contentBg: "transparent",
    },
    Descriptions: {
      labelBg: "rgba(36, 50, 71, 0.4)",
      titleMarginBottom: 12,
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
                <Route index element={<Navigate to="/overview" replace />} />
                <Route path="/overview" element={<OverviewPage />} />
                <Route path="/models" element={<ModelsPage />} />
                <Route path="/live" element={<EmotionLivePage />} />
                <Route path="/manage/staff" element={<StaffListPage />} />
                <Route path="/manage/staff/:id" element={<StaffDetailPage />} />
                <Route path="/manage/areas" element={<AreaListPage />} />
                <Route path="/manage/areas/:id" element={<AreaDetailPage />} />
                <Route path="/manage/inmates" element={<InmateListPage />} />
                <Route path="/manage/devices" element={<DeviceListPage />} />
                <Route path="/demo/cases" element={<DemoCasesPage />} />
                <Route path="/rules/slang" element={<SlangRulesPage />} />
              </Route>
              <Route path="*" element={<Navigate to="/overview" replace />} />
            </Routes>
          </BrowserRouter>
        </QueryClientProvider>
      </AntdApp>
    </ConfigProvider>
  );
}
