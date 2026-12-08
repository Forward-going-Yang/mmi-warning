import { useEffect, useMemo, useState } from "react";
import { Alert, App as AntdApp, Col, Form, Input, Modal, Row, Select } from "antd";
import { useMutation } from "@tanstack/react-query";
import type { StaffBrief } from "@wscf/shared";
import { createStaff, errorMessage, isForbidden, updateStaff } from "../lib/portal";
import type { StaffPayload } from "../lib/portal";

export interface AreaOption {
  value: string;
  label: string;
}

export interface StaffFormModalProps {
  open: boolean;
  mode: "create" | "edit";
  staff: StaffBrief | null;
  areaOptions: AreaOption[];
  areaLoading?: boolean;
  onClose: () => void;
  onSaved: (staff: StaffBrief) => void;
}

interface StaffFormValues {
  police_no: string;
  name: string;
  gender?: string;
  rank?: string;
  role?: string;
  phone?: string;
  status: string;
  area_ids: string[];
  primary_area_id?: string;
}

const GENDER_OPTIONS = [
  { value: "男", label: "男" },
  { value: "女", label: "女" },
];

const STATUS_OPTIONS = [
  { value: "on_duty", label: "在岗" },
  { value: "leave", label: "休假" },
];

function trimOrNull(value: string | undefined | null): string | null {
  const text = (value ?? "").trim();
  return text ? text : null;
}

function normalizeGender(gender: string | null | undefined): string | undefined {
  if (!gender) return undefined;
  if (gender === "女" || gender === "female" || gender === "F" || gender === "f") return "女";
  if (gender === "男" || gender === "male" || gender === "M" || gender === "m") return "男";
  return gender;
}

export function StaffFormModal({
  open,
  mode,
  staff,
  areaOptions,
  areaLoading = false,
  onClose,
  onSaved,
}: StaffFormModalProps) {
  const { message } = AntdApp.useApp();
  const [form] = Form.useForm<StaffFormValues>();
  const [submitError, setSubmitError] = useState<string | null>(null);

  const selectedAreaIds = Form.useWatch("area_ids", form) ?? [];

  const mutation = useMutation({
    mutationFn: (payload: StaffPayload) =>
      mode === "edit" && staff ? updateStaff(staff.staff_id, payload) : createStaff(payload),
    onSuccess: (result) => {
      message.success(mode === "edit" ? "民警信息已保存" : "民警已新增");
      onSaved(result);
    },
    onError: (error) => {
      setSubmitError(
        isForbidden(error)
          ? "当前账号为只读权限（officer 仅可查看），无法保存民警信息。"
          : errorMessage(error),
      );
    },
  });

  useEffect(() => {
    if (!open) return;
    setSubmitError(null);
    form.resetFields();
    if (mode === "edit" && staff) {
      form.setFieldsValue({
        police_no: staff.police_no,
        name: staff.name,
        gender: normalizeGender(staff.gender) ?? "男",
        rank: staff.rank ?? undefined,
        role: staff.role ?? undefined,
        phone: staff.phone ?? undefined,
        status: staff.status === "leave" ? "leave" : "on_duty",
        area_ids: staff.areas.map((area) => area.area_id),
        primary_area_id: undefined,
      });
    }
  }, [open, mode, staff, form]);

  const primaryOptions = useMemo(
    () => areaOptions.filter((option) => selectedAreaIds.includes(option.value)),
    [areaOptions, selectedAreaIds],
  );

  const handleFinish = (values: StaffFormValues) => {
    setSubmitError(null);
    const payload: StaffPayload = {
      police_no: values.police_no.trim(),
      name: values.name.trim(),
      gender: values.gender ?? null,
      rank: trimOrNull(values.rank),
      role: trimOrNull(values.role),
      phone: trimOrNull(values.phone),
      status: values.status || "on_duty",
      area_ids: values.area_ids ?? [],
      primary_area_id: values.primary_area_id || null,
    };
    mutation.mutate(payload);
  };

  const handleClose = () => {
    if (mutation.isPending) return;
    setSubmitError(null);
    onClose();
  };

  return (
    <Modal
      className="crud-modal"
      title={mode === "edit" ? "编辑民警" : "新增民警"}
      open={open}
      onOk={() => form.submit()}
      onCancel={handleClose}
      okText="保存"
      cancelText="取消"
      confirmLoading={mutation.isPending}
      maskClosable={!mutation.isPending}
      width={640}
    >
      <Form
        form={form}
        layout="vertical"
        initialValues={{ gender: "男", status: "on_duty", area_ids: [] }}
        onFinish={handleFinish}
        disabled={mutation.isPending}
      >
        {submitError ? (
          <Alert className="crud-alert" type="error" showIcon message="保存失败" description={submitError} />
        ) : null}
        <Row gutter={16}>
          <Col xs={24} md={12}>
            <Form.Item
              name="police_no"
              label="警号"
              rules={[
                { required: true, whitespace: true, message: "请输入警号" },
                { pattern: /^[A-Za-z0-9_-]{3,20}$/, message: "警号为 3-20 位字母、数字、- 或 _" },
              ]}
            >
              <Input placeholder="如 900105" allowClear maxLength={20} />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item
              name="name"
              label="姓名"
              rules={[
                { required: true, whitespace: true, message: "请输入姓名" },
                { max: 20, message: "姓名最长 20 个字符" },
              ]}
            >
              <Input placeholder="如 周明" allowClear maxLength={20} />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item name="gender" label="性别">
              <Select options={GENDER_OPTIONS} placeholder="请选择性别" allowClear />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item name="status" label="在岗状态" rules={[{ required: true, message: "请选择在岗状态" }]}>
              <Select options={STATUS_OPTIONS} />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item name="rank" label="警衔">
              <Input placeholder="如 一级警司" allowClear maxLength={30} />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item name="role" label="职务">
              <Input placeholder="如 民警 / 教导员 / 带班领导" allowClear maxLength={30} />
            </Form.Item>
          </Col>
          <Col xs={24}>
            <Form.Item
              name="phone"
              label="电话"
              rules={[{ pattern: /^1[3-9]\d{9}$/, message: "请输入 11 位手机号" }]}
            >
              <Input placeholder="如 13800000105" allowClear maxLength={11} />
            </Form.Item>
          </Col>
          <Col xs={24}>
            <Form.Item
              name="area_ids"
              label="管理监区"
              rules={[{ required: true, type: "array", min: 1, message: "请至少选择 1 个管理监区" }]}
            >
              <Select
                mode="multiple"
                allowClear
                showSearch
                optionFilterProp="label"
                placeholder="选择管理的监区（至少 1 个）"
                options={areaOptions}
                loading={areaLoading}
                onChange={(values: string[]) => {
                  const primary = form.getFieldValue("primary_area_id") as string | undefined;
                  if (primary && !values.includes(primary)) form.setFieldValue("primary_area_id", undefined);
                }}
              />
            </Form.Item>
          </Col>
          <Col xs={24}>
            <Form.Item
              name="primary_area_id"
              label="主监区"
              dependencies={["area_ids"]}
              rules={[
                ({ getFieldValue }) => ({
                  validator(_, value: string | undefined) {
                    const ids = (getFieldValue("area_ids") as string[] | undefined) ?? [];
                    if (!value || ids.includes(value)) return Promise.resolve();
                    return Promise.reject(new Error("主监区必须属于已选管理监区"));
                  },
                }),
              ]}
            >
              <Select
                allowClear
                placeholder={selectedAreaIds.length > 0 ? "可选，从已选监区中选择" : "请先选择管理监区"}
                options={primaryOptions}
                disabled={selectedAreaIds.length === 0}
              />
            </Form.Item>
          </Col>
        </Row>
        <div className="crud-form-hint">警号全局唯一；管理监区至少 1 个；主监区只能从已选管理监区中选择。</div>
      </Form>
    </Modal>
  );
}
