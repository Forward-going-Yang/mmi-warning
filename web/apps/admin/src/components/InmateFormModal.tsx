import { useEffect, useState } from "react";
import { Alert, App as AntdApp, Col, DatePicker, Form, Input, Modal, Row, Select } from "antd";
import dayjs from "dayjs";
import type { Dayjs } from "dayjs";
import { useMutation, useQuery } from "@tanstack/react-query";
import { createInmate, fetchCells, updateInmate } from "../lib/manageApi";
import type { InmateRecord, InmateSavePayload } from "../lib/manageApi";
import { errorMessage, isForbidden } from "../lib/portal";

export interface InmateAreaOption {
  value: string;
  label: string;
}

export interface InmateFormModalProps {
  open: boolean;
  mode: "create" | "edit";
  inmate: InmateRecord | null;
  areaOptions: InmateAreaOption[];
  areaLoading?: boolean;
  onClose: () => void;
  onSaved: (inmate: InmateRecord) => void;
}

interface InmateFormValues {
  inmate_no: string;
  name: string;
  gender?: string;
  crime?: string;
  sentence_start?: Dayjs | null;
  sentence_end?: Dayjs | null;
  area_id?: string;
  cell_id?: string;
  room?: string;
  bed?: string;
  risk_level?: string;
  status: string;
}

const GENDER_OPTIONS = [
  { value: "男", label: "男" },
  { value: "女", label: "女" },
];

const RISK_OPTIONS = [
  { value: "low", label: "低风险" },
  { value: "medium", label: "中风险" },
  { value: "high", label: "高风险" },
];

const STATUS_OPTIONS = [
  { value: "in_custody", label: "在押" },
  { value: "released", label: "已释放" },
  { value: "transferred", label: "已转监" },
];

function trimOrNull(value: string | undefined | null): string | null {
  const text = (value ?? "").trim();
  return text ? text : null;
}

function parseDate(value: string | null | undefined): Dayjs | undefined {
  if (!value) return undefined;
  const parsed = dayjs(value);
  return parsed.isValid() ? parsed : undefined;
}

function formatDate(value: Dayjs | null | undefined): string | null {
  return value ? value.format("YYYY-MM-DD") : null;
}

export function InmateFormModal({
  open,
  mode,
  inmate,
  areaOptions,
  areaLoading = false,
  onClose,
  onSaved,
}: InmateFormModalProps) {
  const { message } = AntdApp.useApp();
  const [form] = Form.useForm<InmateFormValues>();
  const [submitError, setSubmitError] = useState<string | null>(null);

  const selectedAreaId = Form.useWatch("area_id", form);

  /** 监室按监区联动加载：仅打开弹窗且已选监区时请求 GET /api/cells?area_id=。 */
  const cellsQuery = useQuery({
    queryKey: ["cells", "form", selectedAreaId ?? ""],
    queryFn: ({ signal }) => fetchCells({ area_id: selectedAreaId ?? null }, signal),
    enabled: open && Boolean(selectedAreaId),
  });

  const cellOptions = (cellsQuery.data?.items ?? []).map((cell) => ({
    value: cell.cell_id,
    label: cell.name + (cell.inmate_count > 0 ? "（" + cell.inmate_count + " 人）" : ""),
  }));

  const mutation = useMutation({
    mutationFn: (payload: InmateSavePayload) =>
      mode === "edit" && inmate ? updateInmate(inmate.inmate_id, payload) : createInmate(payload),
    onSuccess: (result) => {
      message.success(mode === "edit" ? "罪犯信息已保存" : "罪犯已新增");
      onSaved(result);
    },
    onError: (error) => {
      setSubmitError(
        isForbidden(error)
          ? "当前账号为只读权限（officer 仅可查看），无法保存罪犯信息。"
          : errorMessage(error),
      );
    },
  });

  useEffect(() => {
    if (!open) return;
    setSubmitError(null);
    form.resetFields();
    if (mode === "edit" && inmate) {
      form.setFieldsValue({
        inmate_no: inmate.inmate_no,
        name: inmate.name,
        gender: inmate.gender ?? undefined,
        crime: inmate.crime ?? undefined,
        sentence_start: parseDate(inmate.sentence_start),
        sentence_end: parseDate(inmate.sentence_end),
        area_id: inmate.area_id ?? undefined,
        cell_id: inmate.cell_id ?? undefined,
        room: inmate.room ?? undefined,
        bed: inmate.bed ?? undefined,
        risk_level: inmate.risk_level ?? undefined,
        status: inmate.status || "in_custody",
      });
    }
  }, [open, mode, inmate, form]);

  const handleFinish = (values: InmateFormValues) => {
    setSubmitError(null);
    const payload: InmateSavePayload = {
      inmate_no: values.inmate_no.trim(),
      name: values.name.trim(),
      gender: values.gender ?? null,
      crime: trimOrNull(values.crime),
      sentence_start: formatDate(values.sentence_start),
      sentence_end: formatDate(values.sentence_end),
      area_id: values.area_id || null,
      cell_id: values.cell_id || null,
      room: trimOrNull(values.room),
      bed: trimOrNull(values.bed),
      risk_level: values.risk_level || null,
      status: values.status || "in_custody",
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
      title={mode === "edit" ? "编辑罪犯" : "新增罪犯"}
      open={open}
      onOk={() => form.submit()}
      onCancel={handleClose}
      okText="保存"
      cancelText="取消"
      confirmLoading={mutation.isPending}
      maskClosable={!mutation.isPending}
      width={680}
    >
      <Form
        form={form}
        layout="vertical"
        initialValues={{ gender: "男", risk_level: "medium", status: "in_custody" }}
        onFinish={handleFinish}
        disabled={mutation.isPending}
      >
        {submitError ? (
          <Alert className="crud-alert" type="error" showIcon message="保存失败" description={submitError} />
        ) : null}
        <Row gutter={16}>
          <Col xs={24} md={12}>
            <Form.Item
              name="inmate_no"
              label="编号"
              rules={[
                { required: true, whitespace: true, message: "请输入罪犯编号" },
                { pattern: /^[A-Za-z0-9_-]{2,32}$/, message: "编号为 2-32 位字母、数字、- 或 _" },
              ]}
            >
              <Input placeholder="如 2024007" allowClear maxLength={32} />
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
              <Input placeholder="如 张某某" allowClear maxLength={20} />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item name="gender" label="性别">
              <Select options={GENDER_OPTIONS} placeholder="请选择性别" allowClear />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item name="status" label="状态" rules={[{ required: true, message: "请选择状态" }]}>
              <Select options={STATUS_OPTIONS} />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item name="area_id" label="监区">
              <Select
                allowClear
                showSearch
                optionFilterProp="label"
                placeholder="请选择监区"
                options={areaOptions}
                loading={areaLoading}
                onChange={() => form.setFieldValue("cell_id", undefined)}
              />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item name="cell_id" label="监室">
              <Select
                allowClear
                showSearch
                optionFilterProp="label"
                placeholder={selectedAreaId ? "请选择监室" : "请先选择监区"}
                options={cellOptions}
                loading={cellsQuery.isLoading}
                disabled={!selectedAreaId || (mode === "edit" && cellsQuery.isLoading)}
                notFoundContent={cellsQuery.isError ? "监室加载失败" : undefined}
              />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item name="bed" label="床位">
              <Input placeholder="如 01床" allowClear maxLength={20} />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item name="risk_level" label="风险等级">
              <Select options={RISK_OPTIONS} allowClear placeholder="请选择风险等级" />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item name="room" label="监室（旧文本）">
              <Input placeholder="兼容历史数据，如 07监室" allowClear maxLength={20} />
            </Form.Item>
          </Col>
          <Col xs={24}>
            <Form.Item name="crime" label="罪名">
              <Input placeholder="如 盗窃罪" allowClear maxLength={100} />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item name="sentence_start" label="刑期开始">
              <DatePicker placeholder="选择开始日期" />
            </Form.Item>
          </Col>
          <Col xs={24} md={12}>
            <Form.Item
              name="sentence_end"
              label="刑期结束"
              dependencies={["sentence_start"]}
              rules={[
                ({ getFieldValue }) => ({
                  validator(_, value: Dayjs | null | undefined) {
                    const start = getFieldValue("sentence_start") as Dayjs | null | undefined;
                    if (!value || !start || !value.isBefore(start, "day")) return Promise.resolve();
                    return Promise.reject(new Error("刑期结束不能早于开始日期"));
                  },
                }),
              ]}
            >
              <DatePicker placeholder="选择结束日期" />
            </Form.Item>
          </Col>
        </Row>
        <div className="crud-form-hint">
          选择「监室」后监区由后端按监室推导；「监室（旧文本）」仅兼容历史数据；编号全局唯一；刑期以 YYYY-MM-DD 提交；仍绑定设备的罪犯不能删除。
        </div>
      </Form>
    </Modal>
  );
}
