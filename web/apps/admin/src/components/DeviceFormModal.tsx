import { useEffect, useMemo, useState } from "react";
import { App as AntdApp, Alert, Form, Input, Modal, Select, Tag } from "antd";
import { InfoCircleOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import type { DeviceWithInmate } from "@wscf/shared";
import { useAreas } from "../hooks/useAreas";
import { createDevice, errorMessage, fetchDeviceSuggest, fetchDevices, fetchInmates, updateDevice } from "../lib/portal";
import type { DevicePayload } from "../lib/portal";

/**
 * 设备新增 / 编辑弹窗（v2）。
 *
 * - 设备类型统一为「拾音终端」（后端固定 type=microphone）。
 * - IP 地址必填 + 前端 IPv4 正则校验，保存后由后端写入 node_id（音频节点标识）。
 * - 绑定犯人严格 1:1：已绑定其他设备的犯人不出现在下拉里；编辑时保留当前绑定犯人。
 * - 提交失败（如 409 重复 IP / E_BINDING_CONFLICT）用 errorMessage 展示后端中文说明。
 */

const IPV4_PATTERN = /^(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$/;

interface DeviceFormValues {
  device_sn: string;
  name?: string | null;
  ip_address: string;
  node_id?: string | null;
  location?: string | null;
  area_id?: string | null;
  inmate_id?: string | null;
}

export interface DeviceFormModalProps {
  open: boolean;
  /** null 表示新增。 */
  device: DeviceWithInmate | null;
  onCancel: () => void;
  onSaved: (device: DeviceWithInmate, mode: "create" | "edit") => void;
}

function clean(value: string | null | undefined): string | null {
  const text = (value ?? "").trim();
  return text ? text : null;
}

export function DeviceFormModal({ open, device, onCancel, onSaved }: DeviceFormModalProps) {
  const { message } = AntdApp.useApp();
  const [form] = Form.useForm<DeviceFormValues>();
  const [submitting, setSubmitting] = useState(false);
  const [suggesting, setSuggesting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const editing = Boolean(device);
  const currentInmateId = device?.inmate_id ?? null;
  const currentDeviceId = device?.device_id ?? null;

  const areasQuery = useAreas();
  const inmatesQuery = useQuery({
    queryKey: ["inmates", "device-form-options"],
    queryFn: ({ signal }) => fetchInmates({}, signal),
    enabled: open,
    staleTime: 15_000,
  });
  // 1:1 校验以设备列表的 inmate_id 为准（不依赖后端是否内联犯人 devices 数组）。
  const devicesQuery = useQuery({
    queryKey: ["devices", "device-form-options"],
    queryFn: ({ signal }) => fetchDevices({}, signal),
    enabled: open,
    staleTime: 15_000,
  });

  const areaOptions = (areasQuery.data?.items ?? []).map((area) => ({
    value: area.area_id,
    label: area.name + " · " + area.code,
  }));

  /** 1:1 绑定：排除已绑定其他设备的犯人，编辑时保留当前绑定犯人。 */
  const inmateOptions = useMemo(() => {
    const items = inmatesQuery.data?.items ?? [];
    const boundElsewhere = new Set<string>();
    (devicesQuery.data?.items ?? []).forEach((boundDevice) => {
      if (boundDevice.inmate_id && boundDevice.device_id !== currentDeviceId) {
        boundElsewhere.add(boundDevice.inmate_id);
      }
    });

    const options = items
      .filter((inmate) => {
        if (inmate.inmate_id === currentInmateId) return true; // 编辑时保留当前绑定犯人
        if (boundElsewhere.has(inmate.inmate_id)) return false;
        return (inmate.devices ?? []).every((bound) => bound.device_id === currentDeviceId);
      })
      .map((inmate) => ({
        value: inmate.inmate_id,
        label: inmate.name + " · " + inmate.inmate_no + (inmate.area_name ? " · " + inmate.area_name : ""),
      }));

    if (currentInmateId && !options.some((option) => option.value === currentInmateId)) {
      options.unshift({
        value: currentInmateId,
        label: (device?.inmate_name ?? "当前绑定犯人") + (device?.inmate_no ? " · " + device.inmate_no : ""),
      });
    }
    return options;
  }, [inmatesQuery.data, devicesQuery.data, currentInmateId, currentDeviceId, device?.inmate_name, device?.inmate_no]);

  useEffect(() => {
    if (!open) return;
    setSubmitError(null);
    if (device) {
      form.setFieldsValue({
        device_sn: device.device_sn,
        name: device.name ?? "",
        ip_address: device.ip_address ?? "",
        node_id: device.node_id ?? "",
        location: device.location ?? "",
        area_id: device.area_id ?? undefined,
        inmate_id: device.inmate_id ?? undefined,
      });
    } else {
      form.resetFields();
      // 新增：自动填入「下一个可用 IP / 递增设备编号 / 默认节点标识」，避免手填出错
      setSuggesting(true);
      fetchDeviceSuggest({}, undefined)
        .then((suggest) => {
          form.setFieldsValue({
            ip_address: suggest.ip_address,
            device_sn: suggest.device_sn,
            node_id: suggest.node_id || "",
          });
        })
        .catch(() => {
          /* 建议失败不阻塞：留空由用户填写 */
        })
        .finally(() => setSuggesting(false));
    }
  }, [open, device, form]);

  const handleSubmit = async () => {
    if (submitting) return;
    setSubmitError(null);

    let values: DeviceFormValues;
    try {
      values = await form.validateFields();
    } catch {
      return; // 表单校验失败：AntD 已在字段下展示提示
    }

    const payload: DevicePayload = {
      device_sn: clean(values.device_sn) ?? "",
      name: clean(values.name),
      ip_address: clean(values.ip_address) ?? "",
      node_id: clean(values.node_id),
      area_id: clean(values.area_id),
      inmate_id: values.inmate_id ?? null,
      location: clean(values.location),
    };

    setSubmitting(true);
    try {
      const saved = device
        ? await updateDevice(device.device_id, payload)
        : await createDevice(payload);
      message.success(device ? "设备「" + saved.device_sn + "」已保存" : "设备「" + saved.device_sn + "」已新增");
      onSaved(saved, device ? "edit" : "create");
    } catch (error) {
      const text = errorMessage(error);
      setSubmitError(text);
      message.error(text);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      title={editing ? "编辑设备 · " + (device?.device_sn ?? "") : "新增拾音终端"}
      width={680}
      okText={editing ? "保存" : "新增"}
      cancelText="取消"
      confirmLoading={submitting}
      maskClosable={!submitting}
      onOk={() => {
        void handleSubmit();
      }}
      onCancel={() => {
        if (!submitting) onCancel();
      }}
      afterClose={() => {
        form.resetFields();
        setSubmitError(null);
      }}
    >
      <div className="dev-form-note">
        <Tag color="blue">拾音终端</Tag>
        <InfoCircleOutlined style={{ color: "#4da3ff" }} />
        <span className="muted">
          设备类型统一为拾音终端；<b>节点标识 node_id</b> 是固件上报的音频节点编号（如 cell-07-bed-01），留空则自动等于 IP。
          现场节点编号与 IP 不一致时务必填对，否则音频无法绑定到该设备。
        </span>
      </div>

      {submitError ? (
        <Alert
          className="dev-form-alert"
          type="error"
          showIcon
          message="保存失败"
          description={submitError}
        />
      ) : null}

      <Form form={form} layout="vertical" className="dev-form" autoComplete="off">
        <div className="dev-form-grid">
          <Form.Item
            name="device_sn"
            label="设备编号 device_sn"
            rules={[{ required: true, whitespace: true, message: "请输入设备编号" }]}
          >
            <Input placeholder={suggesting ? "正在自动生成…" : "如 XIAO-S3-007"} maxLength={64} allowClear />
          </Form.Item>
          <Form.Item name="name" label="设备名称">
            <Input placeholder="如 02监室-01床 拾音终端" maxLength={64} allowClear />
          </Form.Item>
        </div>

        <div className="dev-form-grid">
          <Form.Item
            name="ip_address"
            label="IP 地址"
            rules={[
              { required: true, whitespace: true, message: "请输入设备固定 IP 地址" },
              { pattern: IPV4_PATTERN, message: "请输入合法的 IPv4 地址，如 192.168.1.107" },
            ]}
            extra={<span className="dev-form-hint">必填；保存后自动作为音频节点标识</span>}
          >
            <Input placeholder="如 192.168.1.107" maxLength={15} allowClear />
          </Form.Item>
          <Form.Item
            name="node_id"
            label="节点标识 node_id（音频节点编号）"
            rules={[
              {
                pattern: /^[A-Za-z0-9._:-]{1,64}$/,
                message: "只能包含字母、数字、点、下划线、冒号、横线（≤64 字符）",
              },
            ]}
          >
            <Input placeholder="如 cell-07-bed-01（留空 = 使用 IP）" maxLength={64} allowClear />
          </Form.Item>
          <div className="muted dev-form-hint">
            新增时自动填入下一个可用 IP 与递增设备编号；选择犯人后按监室/床位自动生成节点标识（如 07监室 01床 → cell-07-bed-01）。
          </div>
          <Form.Item name="location" label="安装位置">
            <Input placeholder="如 02监室-01床" maxLength={64} allowClear />
          </Form.Item>
        </div>

        <div className="dev-form-grid">
          <Form.Item name="area_id" label="所属监区">
            <Select
              allowClear
              showSearch
              optionFilterProp="label"
              placeholder="选择监区（留空按犯人监区填充）"
              loading={areasQuery.isLoading}
              options={areaOptions}
              notFoundContent={areasQuery.isError ? "监区加载失败" : undefined}
            />
          </Form.Item>
          <Form.Item
            name="inmate_id"
            label="绑定犯人"
            extra={<span className="dev-form-hint">设备 ↔ 犯人 1:1；已绑定其他设备的犯人不在列表中</span>}
          >
            <Select
              allowClear
              showSearch
              optionFilterProp="label"
              placeholder="暂不绑定（可后续再绑定）"
              loading={inmatesQuery.isLoading || devicesQuery.isLoading}
              options={inmateOptions}
              onChange={(value) => {
                // 新增时：选了犯人自动按监室/床位生成 node_id（现场固件命名规则 cell-XX-bed-YY）
                if (device) return;
                const picked = (inmatesQuery.data?.items ?? []).find(
                  (item) => item.inmate_id === value,
                );
                const room = (picked?.room ?? "").match(/(\d+)/);
                const bed = (picked?.bed ?? "").match(/(\d+)/);
                if (!room || !bed) return;
                const nodeId =
                  "cell-" + String(Number(room[1])).padStart(2, "0") +
                  "-bed-" + String(Number(bed[1])).padStart(2, "0");
                form.setFieldsValue({ node_id: nodeId });
              }}
              notFoundContent={
                inmatesQuery.isError || devicesQuery.isError
                  ? "犯人加载失败"
                  : inmateOptions.length === 0
                    ? "暂无可绑定犯人（均已绑定其他设备）"
                    : undefined
              }
            />
          </Form.Item>
        </div>
      </Form>
    </Modal>
  );
}
