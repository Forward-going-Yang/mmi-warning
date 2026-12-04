import { useState } from "react";
import { App as AntdApp, Avatar, Button, Dropdown, Layout, Menu, Space, Tooltip } from "antd";
import type { MenuProps } from "antd";
import {
  ApartmentOutlined,
  AppstoreOutlined,
  AudioOutlined,
  CloudServerOutlined,
  HddOutlined,
  LogoutOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  TeamOutlined,
  UserOutlined,
} from "@ant-design/icons";
import { Outlet, useLocation, useNavigate } from "react-router-dom";
import { clearSession, getUser } from "../lib/auth";
import { staffRoleLabel } from "../lib/labels";

const { Sider, Header, Content } = Layout;

const MENU_ITEMS: MenuProps["items"] = [
  {
    key: "/models",
    icon: <CloudServerOutlined />,
    label: "模型上线",
  },
  {
    key: "/live",
    icon: <AudioOutlined />,
    label: "实时监测（试验）",
  },
  {
    key: "manage",
    icon: <AppstoreOutlined />,
    label: "管理",
    children: [
      { key: "/manage/staff", icon: <TeamOutlined />, label: "狱警管理" },
      { key: "/manage/areas", icon: <ApartmentOutlined />, label: "监区管理" },
      { key: "/manage/inmates", icon: <UserOutlined />, label: "犯人管理" },
      { key: "/manage/devices", icon: <HddOutlined />, label: "设备管理" },
    ],
  },
];

function resolveSelectedKey(pathname: string): string {
  if (pathname.startsWith("/live")) return "/live";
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
          <div className="logo-mark">W</div>
          {!collapsed ? (
            <div className="logo-text">
              <strong>WSCF</strong>
              <span>监所管理后台</span>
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
          {!collapsed ? <span>WSCF Portal · v0.1.0</span> : <span className="sider-footer-dot" />}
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
            <span className="header-crumb">监所管理 PORTAL</span>
          </div>
          <Space size={18} className="header-right">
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
