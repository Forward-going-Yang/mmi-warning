import { useState } from "react";
import { App as AntdApp, Alert, Button, Form, Input } from "antd";
import {
  ApartmentOutlined,
  DashboardOutlined,
  IdcardOutlined,
  LockOutlined,
  SafetyCertificateOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import { Navigate, useLocation, useNavigate } from "react-router-dom";
import { isLoggedIn, saveSession } from "../lib/auth";
import { errorMessage, fetchHealth, login } from "../lib/portal";

interface LoginFormValues {
  police_id: string;
  password: string;
}

interface LoginLocationState {
  from?: string;
}

const FEATURES = [
  { icon: <ThunderboltOutlined />, title: "模型上线状态", desc: "6 路模型服务实时点亮与健康探测" },
  { icon: <SafetyCertificateOutlined />, title: "三级风险研判", desc: "L1 红 / L2 黄 / L3 绿 线索分级" },
  { icon: <ApartmentOutlined />, title: "四级逐层下钻", desc: "民警 → 监区 → 罪犯 → 设备" },
  { icon: <DashboardOutlined />, title: "暗色值班界面", desc: "与中心机大屏统一的暗色语言" },
];

export function LoginPage() {
  const [form] = Form.useForm<LoginFormValues>();
  const { message } = AntdApp.useApp();
  const navigate = useNavigate();
  const location = useLocation();
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const healthQuery = useQuery({
    queryKey: ["health"],
    queryFn: fetchHealth,
    retry: false,
    refetchInterval: 15_000,
    staleTime: 10_000,
  });

  const state = location.state as LoginLocationState | null;
  const from = state?.from && state.from.startsWith("/") ? state.from : "/overview";

  if (isLoggedIn()) {
    return <Navigate to={from} replace />;
  }

  const handleFinish = async (values: LoginFormValues) => {
    setSubmitting(true);
    setError(null);
    try {
      const result = await login(values.police_id.trim(), values.password);
      saveSession(result);
      message.success("登录成功，" + result.user.name);
      navigate(from, { replace: true });
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setSubmitting(false);
    }
  };

  const fillDemoAccount = () => {
    form.setFieldsValue({ police_id: "900001", password: "123456" });
    setError(null);
  };

  const healthOk = healthQuery.data?.ok === true;
  const healthColor = healthQuery.isError ? "#e5544b" : healthOk ? "#2fbf8f" : "#8ea0b8";
  const healthText = healthQuery.isLoading
    ? "正在检测后端服务…"
    : healthQuery.isError
      ? "后端服务不可用"
      : healthOk
        ? "后端服务正常 · 已连接"
        : "后端服务异常";

  return (
    <div className="login-page">
      <div className="login-brand">
        <div>
          <div className="login-kicker">监所智能感知研判管理平台</div>
          <h1 className="login-title">
            监所智能感知
            <br />
            研判管理平台
          </h1>
          <p className="login-desc">
            汇聚语音转写、声学情绪、声学事件与黑话向量检索，统一呈现模型上线状态、监区运行态势与三级风险线索，
            支撑值班民警的快速研判与处置。
          </p>
          <div className="login-features">
            {FEATURES.map((feature) => (
              <div className="login-feature" key={feature.title}>
                <span className="login-feature-icon">{feature.icon}</span>
                <span className="login-feature-text">
                  <strong>{feature.title}</strong>
                  <span>{feature.desc}</span>
                </span>
              </div>
            ))}
          </div>
        </div>
        <div className="login-brand-foot">
          <span>多模态智能感知 · 统一研判平台</span>
          <span>内部系统 · 仅限授权人员使用</span>
        </div>
      </div>

      <div className="login-panel">
        <div className="login-card">
          <div className="login-card-head">
            <div className="login-card-logo">
              <span className="logo-mark logo-shield">
                <svg viewBox="0 0 24 24" width="20" height="20" fill="none" aria-hidden="true">
                  <path d="M12 2l8 3v6c0 4.5-3.2 8.6-8 10-4.8-1.4-8-5.5-8-10V5l8-3z" fill="#0b1626" />
                  <path d="M12 2.8l6.8 2.6v5.6c0 3.9-2.7 7.5-6.8 8.9-4.1-1.4-6.8-5-6.8-8.9V5.4L12 2.8z" stroke="#3f8cff" strokeWidth="1.2" />
                  <path d="M12 7v6" stroke="#3f8cff" strokeWidth="1.4" strokeLinecap="round" />
                  <circle cx="12" cy="15.1" r="1.15" fill="#2fbf8f" />
                </svg>
              </span>
            </div>
            <h2 className="login-card-title">登录管理后台</h2>
            <p className="login-card-sub">请使用警号与密码登录，系统将按角色开放对应权限</p>
          </div>

          {error ? <Alert className="login-error" type="error" showIcon message={error} /> : null}

          <Form form={form} layout="vertical" requiredMark={false} onFinish={handleFinish} initialValues={{ police_id: "900001", password: "123456" }}>
            <Form.Item name="police_id" label="警号" rules={[{ required: true, whitespace: true, message: "请输入警号" }]}>
              <Input size="large" prefix={<IdcardOutlined />} placeholder="请输入警号" autoComplete="username" allowClear />
            </Form.Item>
            <Form.Item name="password" label="密码" rules={[{ required: true, message: "请输入密码" }]}>
              <Input.Password size="large" prefix={<LockOutlined />} placeholder="请输入密码" autoComplete="current-password" />
            </Form.Item>
            <Button type="primary" htmlType="submit" size="large" block loading={submitting} className="login-submit">
              登 录
            </Button>
          </Form>

          <div className="login-demo">
            <span>
              演示账号 <strong>900001</strong> / <strong>123456</strong>
            </span>
            <Button type="link" size="small" onClick={fillDemoAccount}>
              一键填入
            </Button>
          </div>

          <div className="login-health" style={{ color: healthColor }}>
            <span className="dot" style={{ background: healthColor }} />
            {healthText}
          </div>
        </div>
      </div>
    </div>
  );
}
