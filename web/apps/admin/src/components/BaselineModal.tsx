import { useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  App as AntdApp,
  Button,
  Descriptions,
  Modal,
  Popconfirm,
  Select,
  Space,
  Spin,
  Table,
  Tabs,
  Upload,
} from "antd";
import type { TableColumnsType, UploadFile, UploadProps } from "antd";
import { DeleteOutlined, InboxOutlined, ReloadOutlined } from "@ant-design/icons";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { qualityLabel } from "../lib/labels";
import {
  deleteDeviceBaseline,
  errorMessage,
  fetchBaselineProfiles,
  fetchDeviceBaseline,
  isForbidden,
  saveDeviceBaselineFromProfile,
  saveDeviceBaselineFromWav,
} from "../lib/portal";
import type {
  BaselineDim,
  BaselineProfile,
  BaselineWavFile,
  DeviceWithBaseline,
} from "../lib/portal";

/**
 * 设备「基准线」弹窗（v2，2026-12-04）。
 *
 * - 查看：GET /api/devices/{id}/baseline，展示 record 概要 + dims 表格（四维排前）；
 * - 校准：Tabs 两种来源 —— 从 sy_data/emotion_demo/profiles 导入 Demo 档案，
 *   或上传 1~10 段 WAV（FileReader 转 base64，绝不自动上传，点「开始校准」才 PUT）；
 * - 删除：Popconfirm 二次确认；
 * - 权限：仅 root / leader 可写，403 统一提示「无权限」。
 */

/** 一次校准最多 WAV 段数与单段体积上限（与后端 BASELINE_MAX_FILES / BASELINE_MAX_BYTES 一致）。 */
const MAX_WAV_FILES = 10;
const MAX_WAV_BYTES = 8 * 1024 * 1024;

/** 四维（音高 / 语速 / 音量 / 语调）对应的底层特征名，排在 dims 表格最前面。 */
const FOUR_DIM_ORDER = ["f0_median", "syllable_rate", "rms_db_mean", "f0_iqr"];

export type BaselineModalMode = "view" | "calibrate";

export interface BaselineModalProps {
  open: boolean;
  /** 打开时的初始状态：查看 / 校准。 */
  initialMode: BaselineModalMode;
  device: DeviceWithBaseline | null;
  /** 仅 root / leader 可校准、删除。 */
  canWrite: boolean;
  onClose: () => void;
  /** 校准 / 删除成功后的回调（刷新设备列表）。 */
  onChanged: () => void;
}

/** 质量展示：ok 绿色；其它（insufficient 等）warning 色；「-」灰色。 */
export function baselineQualityMeta(quality: string | null | undefined): { text: string; color: string } {
  const text = (quality || "").trim() || "-";
  if (text === "ok") return { text, color: "#2fbf8f" };
  if (text === "-") return { text, color: "#8ea0b8" };
  return { text, color: "#e8a33d" };
}

/** Unix 毫秒 -> MM-DD HH:mm。 */
export function formatBaselineTime(timestamp: number | null | undefined): string {
  if (typeof timestamp !== "number" || !Number.isFinite(timestamp) || timestamp <= 0) return "-";
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return "-";
  const pad = (value: number) => String(value).padStart(2, "0");
  return (
    pad(date.getMonth() + 1) + "-" + pad(date.getDate()) + " " + pad(date.getHours()) + ":" + pad(date.getMinutes())
  );
}

/** 基线来源（如 device-page:profile:demo / device-page:upload / live）-> 可读文案。 */
function baselineSourceText(source: string | null | undefined): string {
  const text = (source || "").trim();
  if (!text) return "-";
  if (text.indexOf("device-page:profile") >= 0) {
    const parts = text.split(":");
    return "档案导入" + (parts.length > 2 ? "（" + parts[parts.length - 1] + "）" : "");
  }
  if (text.indexOf("device-page:upload") >= 0) return "WAV 上传校准";
  if (text === "live") return "在线采录";
  return text;
}

/** 稳健统计量展示：大数值保留 1 位，小数保留 2~4 位。 */
function formatStat(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "-";
  const abs = Math.abs(value);
  if (abs >= 100) return value.toFixed(1);
  if (abs >= 1) return value.toFixed(2);
  return value.toFixed(4);
}

/** 读文件为 base64（去掉 data:...;base64, 前缀）。 */
function readFileAsBase64(file: File): Promise<string> {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = typeof reader.result === "string" ? reader.result : "";
      const comma = result.indexOf(",");
      resolve(comma >= 0 ? result.slice(comma + 1) : result);
    };
    reader.onerror = () => reject(new Error("读取文件失败：" + file.name));
    reader.readAsDataURL(file);
  });
}

export function BaselineModal({ open, initialMode, device, canWrite, onClose, onChanged }: BaselineModalProps) {
  const { message } = AntdApp.useApp();
  const queryClient = useQueryClient();
  const [mode, setMode] = useState<BaselineModalMode>(initialMode);
  const [tab, setTab] = useState<"profile" | "wav">("profile");
  const [profile, setProfile] = useState<string | undefined>(undefined);
  const [fileList, setFileList] = useState<UploadFile[]>([]);
  const rawFiles = useRef<Map<string, File>>(new Map());
  const [submitting, setSubmitting] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const deviceId = device?.device_id ?? "";

  // 每次打开（或切换设备）重置弹窗状态
  useEffect(() => {
    if (!open) return;
    setMode(initialMode);
    setTab("profile");
    setProfile(undefined);
    setFileList([]);
    rawFiles.current.clear();
    setSubmitting(false);
    setDeleting(false);
    setSubmitError(null);
  }, [open, initialMode, deviceId]);

  /** 失败文案：403 统一给「无权限」，其余沿用后端中文说明。 */
  const failText = (error: unknown): string =>
    isForbidden(error)
      ? "无权限：仅系统管理员（root）或带班领导（leader）可校准 / 删除基准线"
      : errorMessage(error);

  const detailQuery = useQuery({
    queryKey: ["devices", "baseline", deviceId, "detail"],
    queryFn: ({ signal }) => fetchDeviceBaseline(deviceId, signal),
    enabled: open && Boolean(deviceId) && mode === "view",
    staleTime: 0,
    retry: false,
  });

  const profilesQuery = useQuery({
    queryKey: ["devices", "baseline-profiles"],
    queryFn: ({ signal }) => fetchBaselineProfiles(signal),
    enabled: open && mode === "calibrate",
    staleTime: 30_000,
    retry: false,
  });

  const record = detailQuery.data?.record ?? null;
  const quality = baselineQualityMeta(record?.quality);
  const dims = detailQuery.data?.dims ?? [];
  /** 以接口返回为准判断是否已有基线（列表传入的 device.baseline 可能已过期）。 */
  const hasBaseline = detailQuery.data ? detailQuery.data.exists : Boolean(device?.baseline);

  /** 四维优先、其余保持后端顺序。 */
  const sortedDims = useMemo(() => {
    return dims
      .map((dim, index) => ({ dim, index }))
      .sort((left, right) => {
        const leftRank = FOUR_DIM_ORDER.indexOf(left.dim.name);
        const rightRank = FOUR_DIM_ORDER.indexOf(right.dim.name);
        const leftOrder = leftRank >= 0 ? leftRank : 100 + left.index;
        const rightOrder = rightRank >= 0 ? rightRank : 100 + right.index;
        return leftOrder - rightOrder;
      })
      .map((item) => item.dim);
  }, [dims]);

  const profileOptions = useMemo(
    () =>
      (profilesQuery.data?.items ?? []).map((item: BaselineProfile) => ({
        value: item.name,
        label: item.name + " · " + item.samples + " 段 · " + qualityLabel(item.quality),
      })),
    [profilesQuery.data],
  );

  const handleBeforeUpload: NonNullable<UploadProps["beforeUpload"]> = (file) => {
    if (!/\.wav$/i.test(file.name)) {
      message.warning("只支持 .wav 文件：" + file.name);
      return Upload.LIST_IGNORE;
    }
    if (file.size > MAX_WAV_BYTES) {
      message.warning("单段不能超过 8MB：" + file.name);
      return Upload.LIST_IGNORE;
    }
    if (fileList.length >= MAX_WAV_FILES) {
      message.warning("一次最多 " + MAX_WAV_FILES + " 段 WAV");
      return Upload.LIST_IGNORE;
    }
    rawFiles.current.set(file.uid, file);
    return false; // 阻止自动上传，点「开始校准」时再读 base64
  };

  const handleUploadChange: UploadProps["onChange"] = ({ fileList: next }) => {
    setFileList(next.slice(0, MAX_WAV_FILES));
  };

  const handleUploadRemove: UploadProps["onRemove"] = (file) => {
    rawFiles.current.delete(file.uid);
    setFileList((previous) => previous.filter((item) => item.uid !== file.uid));
    return true;
  };

  const collectWavFiles = async (): Promise<BaselineWavFile[]> => {
    const result: BaselineWavFile[] = [];
    for (const item of fileList) {
      const raw = rawFiles.current.get(item.uid) ?? (item.originFileObj as File | undefined);
      if (!raw) continue;
      result.push({ name: item.name, b64: await readFileAsBase64(raw) });
    }
    return result;
  };

  const handleSubmit = async () => {
    if (!device || submitting) return;
    setSubmitError(null);

    if (tab === "profile" && !(profile || "").trim()) {
      message.warning("请先选择要导入的 Demo 档案");
      return;
    }
    if (tab === "wav" && fileList.length === 0) {
      message.warning("请先选择 1~" + MAX_WAV_FILES + " 段 WAV");
      return;
    }

    setSubmitting(true);
    try {
      const result =
        tab === "profile"
          ? await saveDeviceBaselineFromProfile(device.device_id, (profile || "").trim())
          : await saveDeviceBaselineFromWav(device.device_id, await collectWavFiles());

      if (result.warning) message.warning(result.warning);
      message.success("设备「" + device.device_sn + "」的基准线已" + (result.record ? "更新" : "建立"));
      onChanged();
      void queryClient.invalidateQueries({ queryKey: ["devices", "baseline", device.device_id] });
      setMode("view");
    } catch (error) {
      const text = failText(error);
      setSubmitError(text);
      message.error(text);
    } finally {
      setSubmitting(false);
    }
  };

  const handleDelete = async () => {
    if (!device || deleting) return;
    setDeleting(true);
    try {
      await deleteDeviceBaseline(device.device_id);
      message.success("已删除设备「" + device.device_sn + "」的基准线");
      onChanged();
      onClose();
    } catch (error) {
      message.error(failText(error));
    } finally {
      setDeleting(false);
    }
  };

  const dimColumns: TableColumnsType<BaselineDim> = [
    {
      title: "特征",
      dataIndex: "label",
      width: 140,
      render: (value: string, dim) => (
        <span>
          {value || dim.name}
          <span className="muted mono" style={{ marginLeft: 6, fontSize: 11.5 }}>
            {dim.name}
          </span>
        </span>
      ),
    },
    { title: "中位数 median", dataIndex: "median", width: 140, align: "right", render: (value: number | null) => formatStat(value) },
    { title: "MAD", dataIndex: "mad", width: 120, align: "right", render: (value: number | null) => formatStat(value) },
    { title: "单位", dataIndex: "unit", width: 90, render: (value: string) => value || "-" },
  ];

  const viewFooter = (
    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12 }}>
      <span>
        {canWrite ? (
          <Popconfirm
            title="删除基准线"
            description={"确认删除设备「" + (device?.device_sn ?? "") + "」的基准线？删除后该设备不再产生偏离证据。"}
            okText="删除"
            cancelText="取消"
            okButtonProps={{ danger: true }}
            disabled={!hasBaseline}
            onConfirm={() => {
              void handleDelete();
            }}
          >
            <Button danger icon={<DeleteOutlined />} loading={deleting} disabled={!hasBaseline}>
              删除基准线
            </Button>
          </Popconfirm>
        ) : (
          <span className="muted">仅可查看（root / leader 可校准）</span>
        )}
      </span>
      <Space>
        <Button onClick={onClose}>关闭</Button>
        {canWrite ? (
          <Button type="primary" onClick={() => setMode("calibrate")}>
            校准
          </Button>
        ) : null}
      </Space>
    </div>
  );

  const calibrateFooter = (
    <Space>
      <Button
        onClick={() => setMode("view")}
        disabled={submitting}
      >
        返回查看
      </Button>
      <Button onClick={onClose} disabled={submitting}>
        取消
      </Button>
      <Button type="primary" loading={submitting} onClick={() => void handleSubmit()}>
        开始校准
      </Button>
    </Space>
  );

  return (
    <Modal
      open={open}
      width={720}
      title={"基准线 · " + (device?.device_sn ?? "")}
      maskClosable={!submitting && !deleting}
      onCancel={() => {
        if (!submitting && !deleting) onClose();
      }}
      afterClose={() => {
        setFileList([]);
        rawFiles.current.clear();
      }}
      footer={mode === "view" ? viewFooter : calibrateFooter}
    >
      {mode === "view" ? (
        <div>
          {detailQuery.isError ? (
            <Alert
              type="error"
              showIcon
              message="基准线加载失败"
              description={errorMessage(detailQuery.error)}
              action={
                <Button size="small" icon={<ReloadOutlined />} onClick={() => void detailQuery.refetch()}>
                  重试
                </Button>
              }
            />
          ) : detailQuery.isLoading ? (
            <div style={{ padding: "36px 0", textAlign: "center" }}>
              <Spin />
            </div>
          ) : !detailQuery.data?.exists ? (
            <Alert
              type="info"
              showIcon
              message="该设备还没有基准线"
              description="点击下方「校准」可从 Demo 档案导入，或上传 1~10 段现场 WAV 建立个人基准线；未建立基线时该设备不产生偏离证据。"
            />
          ) : (
            <>
              <Descriptions
                size="small"
                column={2}
                bordered
                items={[
                  { key: "samples", label: "样本数", children: record ? record.sample_count + " 段" : "-" },
                  {
                    key: "quality",
                    label: "质量",
                    children: <span style={{ color: quality.color }}>{quality.text}</span>,
                  },
                  { key: "source", label: "来源", children: baselineSourceText(record?.source) },
                  {
                    key: "updated",
                    label: "更新时间",
                    children: formatBaselineTime(record?.updated_at ?? record?.created_at),
                  },
                  { key: "created", label: "建立时间", children: formatBaselineTime(record?.created_at) },
                  {
                    key: "key",
                    label: "基线 key",
                    children: <span className="mono">{record?.key || detailQuery.data?.key || "-"}</span>,
                  },
                ]}
              />
              <div style={{ margin: "16px 0 8px", fontWeight: 600 }}>特征维度（音高 / 语速 / 音量 / 语调排前）</div>
              <Table<BaselineDim>
                rowKey="name"
                size="small"
                columns={dimColumns}
                dataSource={sortedDims}
                pagination={false}
                scroll={{ y: 260 }}
                locale={{ emptyText: "该基线没有可展示的特征维度" }}
              />
            </>
          )}
        </div>
      ) : (
        <div>
          <Alert
            type="info"
            showIcon
            style={{ marginBottom: 14 }}
            message={"正在为设备「" + (device?.device_sn ?? "") + "」校准基准线"}
            description="校准会覆盖该设备已有的基准线；建议在安静环境下采集本人 5 段以上正常说话音频，样本数不足时质量只会是 insufficient。"
          />
          {submitError ? (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 14 }}
              message="校准失败"
              description={submitError}
            />
          ) : null}
          <Tabs
            activeKey={tab}
            onChange={(key) => setTab(key === "wav" ? "wav" : "profile")}
            items={[
              {
                key: "profile",
                label: "从档案导入",
                children: (
                  <div>
                    <div className="muted" style={{ marginBottom: 8 }}>
                      选择 sy_data/emotion_demo/profiles 下的 Demo 档案（显示 name · 段数 · quality）。
                    </div>
                    <Select
                      style={{ width: "100%" }}
                      showSearch
                      allowClear
                      optionFilterProp="label"
                      placeholder="选择要导入的 Demo 档案"
                      loading={profilesQuery.isLoading}
                      value={profile}
                      options={profileOptions}
                      onChange={(value?: string) => setProfile(value)}
                      notFoundContent={
                        profilesQuery.isError ? "档案列表加载失败" : profilesQuery.isLoading ? "加载中…" : "暂无可用档案"
                      }
                    />
                    {profilesQuery.isError ? (
                      <Alert
                        type="error"
                        showIcon
                        style={{ marginTop: 12 }}
                        message="档案列表加载失败"
                        description={errorMessage(profilesQuery.error)}
                        action={
                          <Button size="small" onClick={() => void profilesQuery.refetch()}>
                            重试
                          </Button>
                        }
                      />
                    ) : null}
                    <div className="muted" style={{ marginTop: 12 }}>
                      档案来源是 Demo 采集的样例基线，导入后立即生效；现场建议再用「上传 WAV」覆盖为本人基线。
                    </div>
                  </div>
                ),
              },
              {
                key: "wav",
                label: "上传 WAV",
                children: (
                  <div>
                    <Upload.Dragger
                      accept=".wav"
                      multiple
                      maxCount={MAX_WAV_FILES}
                      fileList={fileList}
                      beforeUpload={handleBeforeUpload}
                      onChange={handleUploadChange}
                      onRemove={handleUploadRemove}
                    >
                      <p className="ant-upload-drag-icon">
                        <InboxOutlined />
                      </p>
                      <p className="ant-upload-text">点击或拖拽 WAV 文件到此处</p>
                      <p className="ant-upload-hint">
                        支持 1~{MAX_WAV_FILES} 段，单段 ≤ 8MB；文件仅在本机读成 base64，点「开始校准」后才提交。
                      </p>
                    </Upload.Dragger>
                    <div className="muted" style={{ marginTop: 10 }}>
                      已选 {fileList.length} / {MAX_WAV_FILES} 段
                      {fileList.length > 0
                        ? "：" +
                          fileList
                            .map((item) => item.name + "（" + Math.max(1, Math.round((item.size ?? 0) / 1024)) + " KB）")
                            .join("、")
                        : "（点击「开始校准」后统一上传）"}
                    </div>
                  </div>
                ),
              },
            ]}
          />
        </div>
      )}
    </Modal>
  );
}
