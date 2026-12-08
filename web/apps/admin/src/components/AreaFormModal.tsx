import { useEffect, useState } from "react";
import { Alert, App as AntdApp, Col, Form, Input, InputNumber, Modal, Row } from "antd";
import { useMutation } from "@tanstack/react-query";
import type { AreaBrief } from "@wscf/shared";
import { createArea, errorMessage, isForbidden, updateArea } from "../lib/portal";
import type { AreaPayload } from "../lib/portal";

export interface AreaFormModalProps {
  open: boolean;
  mode: "create" | "edit";
  area: AreaBrief | null;
  onClose: () => void;
  onSaved: (area: AreaBrief) => void;
}

interface AreaFormValues {
  code: string;
  name: string;
  building?: string;
  floor?: string;
  capacity?: number | null;
  description?: string;
}

function trimOrNull(value: string | undefined | null): string | null {
  const text = (value ?? "").trim();
  return text ? text : null;
}

export function AreaFormModal({ open, mode, area, onClose, onSaved }: AreaFormModalProps) {
  const { message } = AntdApp.useApp();
  const [form] = Form.useForm<AreaFormValues>();
  const [submitError, setSubmitError] = useState<string | null>(null);

  const mutation = useMutation({
    mutationFn: (payload: AreaPayload) =>
      mode === "edit" && area ? updateArea(area.area_id, payload) : createArea(payload),
    onSuccess: (result) => {
      message.success(mode === "edit" ? "监区信息已保存" : "监区已新增");
      onSaved(result);
    },
    onError: (error) => {
      setSubmitError(
        isForbidden(error)
          ? "当前账号为只读权限（officer 仅可查看），无法保存监区信息。"
          : errorMessage(error),
      );
    },
  });

  useEffect(() => {
    if (!open) return;
    setSubmitError(null);
    form.resetFields();
    if (mode === "edit" && area) {
      form.setFieldsValue({
        code: area.code,
        name: area.name,
        building: area.building ?? undefined,
        floor: area.floor ?? undefined,
        capacity: area.capacity ?? undefined,
        description: area.description ?? undefined,
      });
    }
  }, [open, mode, area, form]);

  const handleFinish = (values: AreaFormValues) => {
    setSubmitError(null);
    const payload: AreaPayload = {
      code: values.code.trim(),
      name: values.name.trim(),
      building: trimOrNull(values.building),
      floor: trimOrNull(values.floor),
      capacity: values.capacity ?? null,
      description: trimOrNull(values.description),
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
      title={mode === "edit" ? "编辑监区" : "新增监区"}
      open={open}
      onOk={() => form.submit()}
      onCancel={handleClose}
      okText="保存"
      cancelText="取消"
      confirmLoading={mutation.isPending}
      maskClosable={!mutation.isPending}
      width={620}
    >
      <Form form={form} layout="vertical" onFinish={handleFinish} disabled={mutation.isPending}>
        {submitError ? (
          <Alert className="crud-alert" type="error" showIcon message="保存失败" description={submitError} />
        ) : null}
        <Row gutter={16}>
          <Col xs={24} md={12}>
            <Form.Item
              name="code"
              label="监区编号"
              rules={[
                { required: true, whitespace: true, message: "请输入监区编号" },
                { pattern: /^[A-Za-z0-9_-]{2,20}$/, message: "编号为 2-20 位字母、数字、- 或 _" },
              ]}
            >
              <Input placeholder="如 JQ-04" allowClear maxLength={20} />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item
              name="name"
              label="监区名称"
              rules={[
                { required: true, whitespace: true, message: "请输入监区名称" },
                { max: 30, message: "名称最长 30 个字符" },
              ]}
            >
              <Input placeholder="如 四监区" allowClear maxLength={30} />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item name="building" label="楼栋">
              <Input placeholder="如 2 号楼" allowClear maxLength={30} />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item name="floor" label="楼层">
              <Input placeholder="如 1F" allowClear maxLength={20} />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item
              name="capacity"
              label="容量（人）"
              rules={[{ type: "number", min: 0, message: "容量不能为负数" }]}
            >
              <InputNumber min={0} max={100000} precision={0} placeholder="如 120" />
            </Form.Item>
          </Col>
          <Col xs={24}>
            <Form.Item name="description" label="描述">
              <Input.TextArea rows={3} maxLength={200} showCount placeholder="监区说明（可选）" />
            </Form.Item>
          </Col>
        </Row>
        <div className="crud-form-hint">监区编号全局唯一；仍有罪犯 / 设备 / 民警的监区不能删除。</div>
      </Form>
    </Modal>
  );
}
