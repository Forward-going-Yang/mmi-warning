import { useState } from "react";
import { App as AntdApp, Avatar, Button, Dropdown, Layout, Menu, Space, Tooltip } from "antd";
import type { MenuProps } from "antd";
import {
  ApartmentOutlined,
  AppstoreOutlined,
  AudioOutlined,
  CloudServerOutlined,
  DashboardOutlined,
  HddOutlined,
  LogoutOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  PlayCircleOutlined,
  ReadOutlined,
  TeamOutlined,
  UserOutlined,
} from "@ant-design/icons";
import { Outlet, useLocation, useNavigate } from "react-router-dom";
import { clearSession, getUser } from "../lib/auth";
import { staffRoleLabel } from "../lib/labels";

const { Sider, Header, Content } = Layout;

const MENU_ITEMS: MenuProps["items"] = [
  {
    key: "/overview",
    icon: <DashboardOutlined />,
    label: "态势总览",
  },
  {
    key: "/models",
    icon: <CloudServerOutlined />,
    label: "模型上线",
  },
  {
    key: "/live",
    icon: <AudioOutlined />,
    label: "实时监测",
  },
  {
    key: "/demo/cases",
    icon: <PlayCircleOutlined />,
    label: "演示案例",
  },
  {
    key: "/rules/slang",
    icon: <ReadOutlined />,
    label: "黑话规则",
  },
  {
    key: "manage",
    icon: <AppstoreOutlined />,
    label: "管理",
    children: [
      { key: "/manage/staff", icon: <TeamOutlined />, label: "民警管理" },
      { key: "/manage/areas", icon: <ApartmentOutlined />, label: "监区管理" },
      { key: "/manage/inmates", icon: <UserOutlined />, label: "罪犯管理" },
      { key: "/manage/devices", icon: <HddOutlined />, label: "设备管理" },
    ],
  },
];

function resolveSelectedKey(pathname: string): string {
  if (pathname.startsWith("/overview")) return "/overview";
  if (pathname.startsWith("/live")) return "/live";
  if (pathname.startsWith("/demo")) return "/demo/cases";
  if (pathname.startsWith("/rules")) return "/rules/slang";
  if (pathname.startsWith("/manage/staff")) return "/manage/staff";
  if (pathname.startsWith("/manage/areas")) return "/manage/areas";
  if (pathname.startsWith("/manage/inmates")) return "/manage/inmates";
  if (pathname.startsWith("/manage/devices")) return "/manage/devices";
  return "/models";
}

export function AppLayout() {
  const [collapsed, setCollapsed] = useState(false);
  const location = useLocation();
  const navigate = useNavigate();
  const { modal } = AntdApp.useApp();
  const user = getUser();
  const roleText = user?.role_label || staffRoleLabel(user?.role);

  const selectedKey = resolveSelectedKey(location.pathname);

  const handleLogout = () => {
    modal.confirm({
      title: "退出登录",
      content: "确认退出当前账号？",
      okText: "退出",
      cancelText: "取消",
      okButtonProps: { danger: true },
      onOk: () => {
        clearSession();
        navigate("/login", { replace: true });
      },
    });
  };

  const userMenu: MenuProps = {
    items: [
      {
        key: "logout",
        icon: <LogoutOutlined />,
        label: "退出登录",
        danger: true,
        onClick: handleLogout,
      },
    ],
  };

  return (
    <Layout className="app-shell">
      <Sider
        width={232}
        collapsedWidth={72}
        collapsed={collapsed}
        collapsible
        trigger={null}
        theme="dark"
        className="app-sider"
      >
        <div className="app-logo">
          <div className="logo-mark logo-shield">
            <svg viewBox="0 0 24 24" width="19" height="19" fill="none" aria-hidden="true">
              <path d="M12 2l8 3v6c0 4.5-3.2 8.6-8 10-4.8-1.4-8-5.5-8-10V5l8-3z" fill="#0b1626" />
              <path d="M12 2.8l6.8 2.6v5.6c0 3.9-2.7 7.5-6.8 8.9-4.1-1.4-6.8-5-6.8-8.9V5.4L12 2.8z" stroke="#3f8cff" strokeWidth="1.2" />
              <path d="M12 7v6" stroke="#3f8cff" strokeWidth="1.4" strokeLinecap="round" />
              <circle cx="12" cy="15.1" r="1.15" fill="#2fbf8f" />
            </svg>
          </div>
          {!collapsed ? (
            <div className="logo-text">
              <strong>监所管理后台</strong>
              <span>多模态感知研判</span>
            </div>
          ) : null}
        </div>
        <Menu
          className="app-menu"
          theme="dark"
          mode="inline"
          items={MENU_ITEMS}
          selectedKeys={[selectedKey]}
          defaultOpenKeys={["manage"]}
          onClick={({ key }) => {
            if (key.startsWith("/")) navigate(key);
          }}
        />
        <div className="sider-footer">
          {!collapsed ? <span>多模态智能感知 · 统一研判平台</span> : <span className="sider-footer-dot" />}
        </div>
      </Sider>
      <Layout className="app-main">
        <Header className="app-header">
          <div className="header-left">
            <Tooltip title={collapsed ? "展开菜单" : "收起菜单"}>
              <Button
                type="text"
                className="collapse-btn"
                icon={collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />}
                onClick={() => setCollapsed((value) => !value)}
              />
            </Tooltip>
            <span className="header-crumb">监所智能感知研判管理平台</span>
          </div>
          <Space size={18} className="header-right">
            <span className="demo-badge" title="当前为演示环境，页面展示预置演示数据">
              演示数据
            </span>
            <span className="header-site">
              <span className="dot dot-online" />
              内网环境 · 中心机
            </span>
            <Dropdown menu={userMenu} placement="bottomRight" trigger={["click"]}>
              <button type="button" className="user-chip">
                <Avatar size={30} icon={<UserOutlined />} className="user-avatar" />
                <span className="user-name">{user?.name ?? "未登录"}</span>
                {roleText && roleText !== user?.name ? <span className="user-role">{roleText}</span> : null}
              </button>
            </Dropdown>
          </Space>
        </Header>
        <Content className="app-content">
          <Outlet />
        </Content>
      </Layout>
    </Layout>
  );
}
