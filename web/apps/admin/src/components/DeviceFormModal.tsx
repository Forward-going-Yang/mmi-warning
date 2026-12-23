import { useEffect, useMemo, useRef, useState } from "react";
import { App as AntdApp, Alert, Form, Input, Modal, Select, Tag } from "antd";
import { InfoCircleOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import type { DeviceWithInmate, InmateWithDevices } from "@wscf/shared";
import { useAreas } from "../hooks/useAreas";
import { fetchCells } from "../lib/manageApi";
import type { CellItem } from "../lib/manageApi";
import { createDevice, errorMessage, fetchDeviceSuggest, fetchDevices, fetchInmates, updateDevice } from "../lib/portal";
import type { DevicePayload } from "../lib/portal";

/**
 * 设备新增 / 编辑弹窗（v6 · 床位级设备）。
 *
 * 需求：plan/设备绑定规则-需求-2026-12-15.md §3。
 * - 级联：监区 → 监室 → 床位；node_id / location 按监室床位自动生成；
 * - 绑定罪犯只显示：同监室、未绑定其他设备、姓名/编号合法的犯人；
 * - 「不绑定」保留（空床 / 新装 / 测试设备）；已绑定设备换监室/床位需先解绑；
 * - IP 必填；提交失败（重复 node_id / 跨监室绑定等）用后端中文说明展示。
 */

const IPV4_PATTERN = /^(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$/;
const DIGITS_PATTERN = /(\d+)/;
const CJK_PATTERN = /[\u4e00-\u9fff]/;
const INMATE_NO_PATTERN = /^\d{6,12}$/;
const NODE_BED_PATTERN = /bed[-_]?(\d+)/i;
const LOCATION_BED_PATTERN = /(\d+)\s*床/;
const NODE_CELL_PATTERN = /cell[-_]?(\d+)/i;
const LOCATION_CELL_PATTERN = /(\d+)\s*监室/;

/** 无容量/无数据时的兜底床位数（演示：每监室先建 8 张床的虚拟设备）。 */
const FALLBACK_BED_COUNT = 8;
const MAX_BED_COUNT = 40;

interface DeviceFormValues {
  device_sn: string;
  name?: string | null;
  ip_address: string;
  area_id?: string | null;
  cell_id?: string | null;
  bed?: string | null;
  node_id?: string | null;
  location?: string | null;
  inmate_id?: string | null;
}

interface DeviceInmateOption {
  inmate_id: string;
  inmate_no: string;
  name: string;
  bed?: string | null;
  cell_id?: string | null;
  cell_name?: string | null;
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

/** 取第一段数字；用于监室号 / 床号归一化。 */
function digits(value: string | null | undefined): string | null {
  const match = DIGITS_PATTERN.exec(value ?? "");
  return match ? match[1] : null;
}

/** 床号归一化为两位数字："01床" / "1" -> "01"。 */
function normalizeBed(value: string | null | undefined): string | null {
  const number = digits(value);
  return number ? number.padStart(2, "0") : null;
}

function normalizeNumber(value: string | null | undefined): string | null {
  const number = digits(value);
  if (!number) return null;
  const parsed = Number(number);
  return Number.isFinite(parsed) ? String(parsed) : null;
}

/** 监室号：优先监室名里的数字（"07监室" -> 07），否则退回 cell_id。 */
function cellNumber(cell: CellItem | undefined): string | null {
  if (!cell) return null;
  return digits(cell.name) ?? digits(cell.cell_id);
}

/** node_id 自动生成规则：cell-<监室号>-bed-<床号>（需求 §3.1）。 */
function buildNodeId(cell: CellItem | undefined, bed: string | null | undefined): string {
  const number = cellNumber(cell);
  const bedNumber = normalizeBed(bed);
  if (!number || !bedNumber) return "";
  return "cell-" + number.padStart(2, "0") + "-bed-" + bedNumber;
}

/** location 自动生成规则：<监室名>-<床号>床（需求 §3.1）。 */
function buildLocation(cell: CellItem | undefined, bed: string | null | undefined): string {
  const bedNumber = normalizeBed(bed);
  const name = (cell?.name ?? "").trim();
  if (!name || !bedNumber) return "";
  return name + "-" + bedNumber + "床";
}

function bedFromNodeId(nodeId: string | null | undefined): string | null {
  const match = NODE_BED_PATTERN.exec(nodeId ?? "");
  return match ? normalizeBed(match[1]) : null;
}

function bedFromLocation(location: string | null | undefined): string | null {
  const match = LOCATION_BED_PATTERN.exec(location ?? "");
  return match ? normalizeBed(match[1]) : null;
}

/**
 * 设备床位：location 优先，node_id 兜底。
 * 犯人换监后 node_id 保留旧床位（物理标识不变），location 才是当前监室/床位。
 */
function deviceBed(device: DeviceWithInmate | null | undefined): string | null {
  if (!device) return null;
  return bedFromLocation(device.location) ?? bedFromNodeId(device.node_id);
}

function isValidInmate(inmate: InmateWithDevices): boolean {
  // 防御历史测试垃圾数据（后端新建已校验）：姓名含中文、编号 6-12 位数字
  return CJK_PATTERN.test(inmate.name ?? "") && INMATE_NO_PATTERN.test(inmate.inmate_no ?? "");
}

/** 编辑旧设备时按 cell_id / node_id / location 反推监室。 */
function resolveDeviceCell(
  device: DeviceWithInmate,
  cells: CellItem[],
): CellItem | undefined {
  if (device.cell_id) {
    const byId = cells.find((cell) => cell.cell_id === device.cell_id);
    if (byId) return byId;
  }
  const location = (device.location ?? "").trim();
  if (location) {
    const prefix = cells.find((cell) => (cell.name ?? "").trim() && location.startsWith((cell.name ?? "").trim()));
    if (prefix) return prefix;
    const locationMatch = LOCATION_CELL_PATTERN.exec(location);
    if (locationMatch) {
      const target = normalizeNumber(locationMatch[1]);
      const hit = cells.find((cell) => normalizeNumber(cellNumber(cell)) === target);
      if (hit) return hit;
    }
  }
  const nodeMatch = NODE_CELL_PATTERN.exec(device.node_id ?? "");
  if (nodeMatch) {
    const target = normalizeNumber(nodeMatch[1]);
    const hit = cells.find((cell) => normalizeNumber(cellNumber(cell)) === target);
    if (hit) return hit;
  }
  return undefined;
}

export function DeviceFormModal({ open, device, onCancel, onSaved }: DeviceFormModalProps) {
  const { message, modal } = AntdApp.useApp();
  const [form] = Form.useForm<DeviceFormValues>();
  const [submitting, setSubmitting] = useState(false);
  const [suggesting, setSuggesting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const resolvedDeviceCellRef = useRef<string | null>(null);

  const editing = Boolean(device);
  const currentInmateId = device?.inmate_id ?? null;
  const currentDeviceId = device?.device_id ?? null;

  const watchedAreaId = Form.useWatch("area_id", form);
  const watchedCellId = Form.useWatch("cell_id", form);
  const watchedBed = Form.useWatch("bed", form);
  const watchedInmateId = Form.useWatch("inmate_id", form);

  const areasQuery = useAreas();
  const cellsQuery = useQuery({
    queryKey: ["cells", "device-form", watchedAreaId ?? "all"],
    queryFn: ({ signal }) => fetchCells({ area_id: watchedAreaId }, signal),
    enabled: open,
    staleTime: 30_000,
  });
  const inmatesQuery = useQuery({
    queryKey: ["inmates", "device-form-options", watchedAreaId ?? "", watchedCellId ?? ""],
    queryFn: ({ signal }) => fetchInmates({ area_id: watchedAreaId, cell_id: watchedCellId }, signal),
    enabled: open && Boolean(watchedCellId),
    staleTime: 15_000,
  });
  // 1:1 校验/床位占用以设备列表为准（列表列已带 inmate_id / cell_id）。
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

  const cellItems = cellsQuery.data?.items ?? [];
  const selectedCell = useMemo(
    () => cellItems.find((cell) => cell.cell_id === watchedCellId),
    [cellItems, watchedCellId],
  );
  const cellOptions = useMemo(
    () =>
      (watchedAreaId ? cellItems.filter((cell) => cell.area_id === watchedAreaId) : []).map((cell) => ({
        value: cell.cell_id,
        label: cell.name + (cell.inmate_count ? " · " + cell.inmate_count + "人" : ""),
      })),
    [cellItems, watchedAreaId],
  );

  /** 当前已绑定/已选罪犯（下拉列表里没有时用设备内联信息兜底）。 */
  const selectedInmate = useMemo<DeviceInmateOption | null>(() => {
    if (!watchedInmateId) return null;
    const hit = (inmatesQuery.data?.items ?? []).find((inmate) => inmate.inmate_id === watchedInmateId);
    if (hit) {
      return {
        inmate_id: hit.inmate_id,
        inmate_no: hit.inmate_no,
        name: hit.name,
        bed: hit.bed,
        cell_id: hit.cell_id ?? null,
        cell_name: hit.cell_name ?? null,
      };
    }
    if (device && watchedInmateId === device.inmate_id) {
      return {
        inmate_id: device.inmate_id,
        inmate_no: device.inmate_no ?? "",
        name: device.inmate_name ?? "当前绑定罪犯",
        bed: deviceBed(device),
        cell_id: device.cell_id ?? null,
        cell_name: null,
      };
    }
    return null;
  }, [inmatesQuery.data, watchedInmateId, device]);

  /** 床位选项：监室容量 + 该监室犯人床位 + 已有设备床位，标记已占床位。 */
  const bedOptions = useMemo(() => {
    const values = new Set<string>();
    // 当前已选床位必须出现在选项里（旧设备按 node_id/location 解析出的床位可能不在容量内）
    if (watchedBed) values.add(watchedBed);
    const capacity = Number(selectedCell?.capacity ?? 0);
    const capacityCount = Number.isFinite(capacity) ? Math.min(Math.max(Math.trunc(capacity), 0), MAX_BED_COUNT) : 0;
    for (let index = 1; index <= capacityCount; index += 1) {
      values.add(String(index).padStart(2, "0"));
    }
    (inmatesQuery.data?.items ?? []).forEach((inmate) => {
      const bed = normalizeBed(inmate.bed);
      if (bed) values.add(bed);
    });
    (devicesQuery.data?.items ?? []).forEach((boundDevice) => {
      if (boundDevice.cell_id !== watchedCellId) return;
      const bed = deviceBed(boundDevice as DeviceWithInmate);
      if (bed) values.add(bed);
    });
    if (values.size === 0) {
      for (let index = 1; index <= FALLBACK_BED_COUNT; index += 1) {
        values.add(String(index).padStart(2, "0"));
      }
    }
    return [...values].sort().map((bed) => {
      const occupied = (devicesQuery.data?.items ?? []).find(
        (boundDevice) =>
          boundDevice.cell_id === watchedCellId &&
          boundDevice.device_id !== currentDeviceId &&
          deviceBed(boundDevice as DeviceWithInmate) === bed,
      );
      return {
        value: bed,
        label: occupied ? bed + "床 · " + occupied.device_sn + " 已占用" : bed + "床",
        disabled: Boolean(occupied),
      };
    });
  }, [selectedCell, inmatesQuery.data, devicesQuery.data, watchedCellId, watchedBed, currentDeviceId]);

  /** 罪犯下拉：同监室、未绑定其他设备、姓名/编号合法；床位可解析时同床位。 */
  const inmateOptions = useMemo(() => {
    const boundElsewhere = new Set<string>();
    (devicesQuery.data?.items ?? []).forEach((boundDevice) => {
      if (boundDevice.inmate_id && boundDevice.device_id !== currentDeviceId) {
        boundElsewhere.add(boundDevice.inmate_id);
      }
    });
    const options = (inmatesQuery.data?.items ?? [])
      .filter((inmate) => {
        if (inmate.inmate_id === currentInmateId) return true; // 编辑时保留当前绑定罪犯
        if (!isValidInmate(inmate)) return false;
        const sameCell = inmate.cell_id
          ? inmate.cell_id === watchedCellId
          : Boolean(selectedCell?.name) && (inmate.room ?? "").trim() === (selectedCell?.name ?? "").trim();
        if (!sameCell) return false;
        if (boundElsewhere.has(inmate.inmate_id)) return false;
        if ((inmate.devices ?? []).some((bound) => bound.device_id !== currentDeviceId)) return false;
        const inmateBed = normalizeBed(inmate.bed);
        if (watchedBed && inmateBed && inmateBed !== watchedBed) return false;
        return true;
      })
      .map((inmate) => ({
        value: inmate.inmate_id,
        label:
          inmate.name +
          " · " +
          inmate.inmate_no +
          (inmate.bed ? " · " + inmate.bed : "") +
          (inmate.cell_name ? " · " + inmate.cell_name : ""),
      }));
    // 当前已选/已绑定罪犯即使不符合过滤条件也保留，避免下拉显示空白无法保存
    if (watchedInmateId && !options.some((option) => option.value === watchedInmateId)) {
      options.unshift({
        value: watchedInmateId,
        label: (selectedInmate?.name ?? "当前绑定罪犯") + (selectedInmate?.inmate_no ? " · " + selectedInmate.inmate_no : ""),
      });
    }
    return options;
  }, [inmatesQuery.data, devicesQuery.data, currentInmateId, currentDeviceId, watchedCellId, watchedBed, watchedInmateId, selectedCell, selectedInmate]);

  /** 打开弹窗：回填编辑值 / 新增时自动建议 IP、设备编号。 */
  useEffect(() => {
    if (!open) return;
    setSubmitError(null);
    resolvedDeviceCellRef.current = null;
    if (device) {
      form.setFieldsValue({
        device_sn: device.device_sn,
        name: device.name ?? "",
        ip_address: device.ip_address ?? "",
        area_id: device.area_id ?? undefined,
        cell_id: device.cell_id ?? undefined,
        bed: deviceBed(device) ?? undefined,
        node_id: device.node_id ?? "",
        location: device.location ?? "",
        inmate_id: device.inmate_id ?? undefined,
      });
    } else {
      form.resetFields();
      setSuggesting(true);
      fetchDeviceSuggest({}, undefined)
        .then((suggest) => {
          form.setFieldsValue({ ip_address: suggest.ip_address, device_sn: suggest.device_sn });
        })
        .catch(() => {
          /* 建议失败不阻塞：留空由用户填写 */
        })
        .finally(() => setSuggesting(false));
    }
  }, [open, device, form]);

  /** 编辑旧设备：监室列表加载后按 node_id / location 补全监室与监区。 */
  useEffect(() => {
    if (!open || !device) return;
    if (!cellItems.length) return;
    if (resolvedDeviceCellRef.current === device.device_id) return;
    resolvedDeviceCellRef.current = device.device_id;
    const resolved = resolveDeviceCell(device, cellItems);
    if (!resolved) return;
    if (device.cell_id) return; // 已有监室：以记录为准，不覆盖
    form.setFieldsValue({ cell_id: resolved.cell_id, area_id: resolved.area_id });
  }, [open, device, cellItems, form]);

  /** 位置变化前确认：已绑定罪犯换监室/床位时先解绑（需求 §3.2）。 */
  const confirmPositionChange = (
    nextCellId: string | null,
    nextBed: string | null,
    force = false,
  ): Promise<boolean> => {
    const bound = selectedInmate;
    if (!bound) return Promise.resolve(true);
    const boundCellId = bound.cell_id ?? device?.cell_id ?? null;
    const boundBed = normalizeBed(bound.bed) ?? deviceBed(device);
    const cellSame = !boundCellId || boundCellId === nextCellId;
    const bedSame = !boundBed || !nextBed || boundBed === nextBed;
    if (!force && cellSame && bedSame) return Promise.resolve(true);
    return new Promise((resolve) => {
      modal.confirm({
        title: "更换监室/床位将解除当前绑定",
        content:
          "已绑定罪犯「" + bound.name + "」。设备仍在原监室，更换监室/床位需先解绑；确认解绑并继续？",
        okText: "解绑并继续",
        cancelText: "取消",
        onOk: () => {
          form.setFieldsValue({ inmate_id: undefined });
          resolve(true);
        },
        onCancel: () => resolve(false),
      });
    });
  };

  /** 应用监室/床位并自动生成 node_id / location。 */
  const applyPosition = (cell: CellItem | undefined, bed: string | null | undefined) => {
    form.setFieldsValue({
      area_id: cell?.area_id ?? form.getFieldValue("area_id"),
      cell_id: cell?.cell_id,
      bed: bed ?? undefined,
      node_id: buildNodeId(cell, bed) || undefined,
      location: buildLocation(cell, bed) || undefined,
    });
  };

  const handleAreaChange = (value?: string) => {
    const previousArea = watchedAreaId;
    void (async () => {
      // 换监区必然换监室/床位：只要已绑定罪犯就确认解绑
      if (!(await confirmPositionChange(null, null, true))) {
        form.setFieldsValue({ area_id: previousArea });
        return;
      }
      form.setFieldsValue({
        area_id: value,
        cell_id: undefined,
        bed: undefined,
        node_id: undefined,
        location: undefined,
        inmate_id: undefined,
      });
    })();
  };

  const handleCellChange = (value?: string) => {
    const previousCellId = watchedCellId;
    const previousBed = watchedBed;
    const nextCell = cellItems.find((cell) => cell.cell_id === value);
    const boundBed = normalizeBed(selectedInmate?.bed);
    const keepBoundBed = Boolean(selectedInmate && selectedInmate.cell_id === value && boundBed);
    const nextBed = keepBoundBed ? boundBed : null;
    void (async () => {
      if (!(await confirmPositionChange(value ?? null, nextBed))) {
        form.setFieldsValue({ cell_id: previousCellId, bed: previousBed });
        return;
      }
      form.setFieldsValue({ inmate_id: keepBoundBed ? form.getFieldValue("inmate_id") : undefined });
      applyPosition(nextCell, nextBed);
    })();
  };

  const handleBedChange = (value?: string) => {
    const previousBed = watchedBed;
    void (async () => {
      if (!(await confirmPositionChange(watchedCellId ?? null, value ?? null))) {
        form.setFieldsValue({ bed: previousBed });
        return;
      }
      applyPosition(selectedCell, value);
    })();
  };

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
      cell_id: values.cell_id ?? null,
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

  const positionRequired = !editing;
  const bedRequired = positionRequired || Boolean(watchedCellId);
  const cellSelectDisabled = !watchedAreaId && !editing;
  const inmateSelectDisabled = !watchedCellId && !editing;

  return (
    <Modal
      open={open}
      title={editing ? "编辑设备 · " + (device?.device_sn ?? "") : "新增拾音终端"}
      width={760}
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
        resolvedDeviceCellRef.current = null;
      }}
    >
      <div className="dev-form-note">
        <Tag color="blue">拾音终端 · 床位级设备</Tag>
        <InfoCircleOutlined style={{ color: "#3f8cff" }} />
        <span className="muted">
          选择 监区 → 监室 → 床位 后自动生成 <b>节点标识 node_id</b>（cell-监室号-bed-床号）与
          <b> 安装位置</b>；设备只能绑定同监室且床位一致的罪犯，空床可暂不绑定。
        </span>
      </div>

      {editing && currentInmateId ? (
        <Alert
          className="dev-form-alert"
          type="info"
          showIcon
          message="该设备已绑定罪犯：更换监室/床位会提示先解绑（设备仍在原监室）"
        />
      ) : null}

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
            <Input placeholder="如 07监室-01床 拾音终端" maxLength={64} allowClear />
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
            extra={<span className="dev-form-hint">必填；固件上报的音频按 node_id 匹配，IP 用于设备管理</span>}
          >
            <Input placeholder="如 192.168.1.107" maxLength={15} allowClear />
          </Form.Item>
          <Form.Item label="节点标识 node_id（自动生成）" extra={<span className="dev-form-hint">规则固定：cell-&lt;监室号&gt;-bed-&lt;床号&gt;，不可手改</span>}>
            <Form.Item name="node_id" noStyle>
              <Input readOnly placeholder="选择监室/床位后自动生成" maxLength={64} />
            </Form.Item>
          </Form.Item>
        </div>

        <div className="dev-form-grid dev-form-grid-3">
          <Form.Item
            name="area_id"
            label="监区"
            rules={positionRequired ? [{ required: true, message: "请选择监区" }] : []}
          >
            <Select
              allowClear={!editing}
              showSearch
              optionFilterProp="label"
              placeholder="选择监区"
              loading={areasQuery.isLoading}
              options={areaOptions}
              onChange={handleAreaChange}
              notFoundContent={areasQuery.isError ? "监区加载失败" : undefined}
            />
          </Form.Item>
          <Form.Item
            name="cell_id"
            label="监室"
            rules={positionRequired ? [{ required: true, message: "请选择监室" }] : []}
            extra={editing && !watchedCellId ? <span className="dev-form-hint">旧设备可留空，保留原监室</span> : undefined}
          >
            <Select
              allowClear
              showSearch
              optionFilterProp="label"
              placeholder={cellSelectDisabled ? "请先选择监区" : "选择监室"}
              disabled={cellSelectDisabled}
              loading={cellsQuery.isLoading}
              options={cellOptions}
              onChange={handleCellChange}
              notFoundContent={cellsQuery.isError ? "监室加载失败" : "该监区暂无监室"}
            />
          </Form.Item>
          <Form.Item
            name="bed"
            label="床位"
            rules={bedRequired ? [{ required: true, message: "请选择床位" }] : []}
          >
            <Select
              allowClear={!positionRequired}
              showSearch
              optionFilterProp="label"
              placeholder={watchedCellId ? "选择床位" : "请先选择监室"}
              disabled={!watchedCellId}
              options={bedOptions}
              onChange={handleBedChange}
              notFoundContent="该监室暂无可用床位"
            />
          </Form.Item>
        </div>

        <div className="dev-form-grid">
          <Form.Item label="安装位置 location（自动生成）" extra={<span className="dev-form-hint">规则：&lt;监室名&gt;-&lt;床号&gt;床，如 07监室-01床</span>}>
            <Form.Item name="location" noStyle>
              <Input readOnly placeholder="选择监室/床位后自动生成" maxLength={64} />
            </Form.Item>
          </Form.Item>
          <Form.Item
            name="inmate_id"
            label="绑定罪犯"
            extra={
              <span className="dev-form-hint">
                {selectedInmate
                  ? "已选：" +
                    selectedInmate.name +
                    (selectedInmate.inmate_no ? " · " + selectedInmate.inmate_no : "") +
                    (selectedInmate.bed ? " · " + selectedInmate.bed : "")
                  : "只显示同监室、同床位、未绑定其他设备且姓名/编号合法的罪犯；空床可不绑定"}
              </span>
            }
          >
            <Select
              allowClear
              showSearch
              optionFilterProp="label"
              placeholder={inmateSelectDisabled ? "请先选择监室" : "暂不绑定（空床/测试设备）"}
              disabled={inmateSelectDisabled}
              loading={inmatesQuery.isLoading || devicesQuery.isLoading}
              options={inmateOptions}
              onChange={(value) => {
                if (!value) return;
                const picked = (inmatesQuery.data?.items ?? []).find((inmate) => inmate.inmate_id === value);
                const pickedBed = normalizeBed(picked?.bed);
                if (pickedBed && !watchedBed) {
                  applyPosition(selectedCell, pickedBed);
                }
              }}
              notFoundContent={
                inmatesQuery.isError || devicesQuery.isError
                  ? "罪犯加载失败"
                  : inmateOptions.length === 0
                    ? "暂无可绑定罪犯（同监室同床位且未绑定其他设备）"
                    : undefined
              }
            />
          </Form.Item>
        </div>
      </Form>
    </Modal>
  );
}
