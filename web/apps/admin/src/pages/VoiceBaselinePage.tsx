import { useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  App as AntdApp,
  Button,
  Descriptions,
  Input,
  Modal,
  Popconfirm,
  Select,
  Space,
  Spin,
  Table,
  Tabs,
  Tag,
  Upload,
} from "antd";
import type { TableColumnsType, TabsProps, UploadFile, UploadProps } from "antd";
import {
  AudioOutlined,
  CloudUploadOutlined,
  DatabaseOutlined,
  DeleteOutlined,
  ReloadOutlined,
  SoundOutlined,
} from "@ant-design/icons";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { PageHeader } from "../components/PageHeader";
import { EmotionComparePanel } from "../components/EmotionComparePanel";
import { ErrorAlert } from "../components/ErrorAlert";
import { emptyLocale } from "../components/EmptyState";
import { getUser } from "../lib/auth";
import { deviceStatusLabel, qualityLabel } from "../lib/labels";
import { errorMessage, isForbidden } from "../lib/portal";
import type { DeviceWithBaseline } from "../lib/portal";
import {
  DEFAULT_MIN_SAMPLES,
  DEFAULT_RECORD_SECONDS,
  MAX_WAV_BYTES,
  MAX_WAV_FILES,
  buildVoiceBaseline,
  clearVoiceBaselineSamples,
  createVoiceBaselineProfile,
  deleteVoiceBaselineSample,
  fetchVoiceBaselineInfo,
  fetchVoiceBaselineSamples,
  fetchVoiceDevices,
  isRouteMissing,
  recordVoiceBaseline,
  recordVoiceBaselineSample,
  uploadVoiceBaselineSamples,
  uploadVoiceBaselineWav,
} from "../lib/voiceApi";
import type { VoiceBaselineSample, VoiceDim, VoiceWavFile } from "../lib/voiceApi";
import "../styles/voice.css";

/**
 * 声线基准页（8501 /voice）。
 *
 * - 设备下拉：GET /api/devices（含 baseline 摘要，标注是否已建基线）；
 * - 详情：GET /api/devices/{id}/baseline-info（设备 / 绑定犯人 / 四维 / 质量 / 样本数）；
 *   后端未上线该路由时自动回退 GET /api/devices/{id}/baseline，页面仍可看基线；
 * - 样本库（推荐）：GET/POST/DELETE /api/devices/{id}/baseline-samples* 累积样本，
 *   POST /api/devices/{id}/baseline-build 显式建立 / 重建基线，
 *   POST /api/devices/{id}/baseline-profile 另存 Demo 档案；后端未上线时整块提示「未就绪」；
 * - 覆盖式校准（兼容）：PUT /api/devices/{id}/baseline（WAV，JSON + base64）与
 *   POST /api/devices/{id}/record-baseline（板子录制 6 秒），一次操作即重建基线；成功后自动刷新。
 */

/** 四维展示顺序与兜底文案（后端 dims 未返回时用这套 key/label 占位）。 */
const FOUR_DIM_META: Array<{ key: string; label: string; unit: string }> = [
  { key: "f0_median", label: "音高", unit: "Hz" },
  { key: "syllable_rate", label: "语速", unit: "个/秒" },
  { key: "rms_db_mean", label: "音量", unit: "dB" },
  { key: "f0_iqr", label: "语调起伏", unit: "Hz" },
];
const FOUR_DIM_KEYS = FOUR_DIM_META.map((item) => item.key);

/** 样本库接口缺失时的统一提示。 */
const SAMPLE_ROUTE_HINT = "后端样本库接口未就绪（baseline-samples / baseline-build / baseline-profile 尚未上线）";

/** Unix 毫秒 -> MM-DD HH:mm（与设备页基线弹窗口径一致）。 */
function formatTime(timestamp: number | null | undefined): string {
  if (typeof timestamp !== "number" || !Number.isFinite(timestamp) || timestamp <= 0) return "-";
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return "-";
  const pad = (value: number) => String(value).padStart(2, "0");
  return pad(date.getMonth() + 1) + "-" + pad(date.getDate()) + " " + pad(date.getHours()) + ":" + pad(date.getMinutes());
}

/** 稳健统计量展示：大数值保留 1 位，小数保留 2~4 位。 */
function formatStat(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "-";
  const abs = Math.abs(value);
  if (abs >= 100) return value.toFixed(1);
  if (abs >= 1) return value.toFixed(2);
  return value.toFixed(4);
}

/** 质量三档配色：ok 绿 / 其它（insufficient 等）黄 / 未建立灰。 */
function qualityMeta(quality: string): { text: string; color: string } {
  const text = (quality || "").trim();
  if (!text) return { text: "未建立", color: "#8ea0b8" };
  if (text === "ok" || text === "good") return { text: qualityLabel(text), color: "#2fbf8f" };
  return { text: qualityLabel(text), color: "#e8a33d" };
}

/** 样本来源展示：record = 板子录制，upload = WAV 上传，其它原样兜底。 */
function sampleSourceMeta(source: string): { text: string; color: string } {
  const text = (source || "").trim().toLowerCase();
  if (!text) return { text: "未知", color: "default" };
  if (
    text.includes("record") ||
    text.includes("board") ||
    text.includes("device") ||
    text.includes("edge") ||
    text === "live"
  ) {
    return { text: "板子录制", color: "blue" };
  }
  if (text.includes("upload") || text.includes("wav") || text.includes("file")) {
    return { text: "WAV 上传", color: "geekblue" };
  }
  return { text: source, color: "default" };
}

/** 档案名默认值：设备编号-YYYYMMDD（后端会把非法字符替换成下划线）。 */
function defaultProfileName(deviceSn: string): string {
  const now = new Date();
  const pad = (value: number) => String(value).padStart(2, "0");
  return deviceSn + "-" + now.getFullYear() + pad(now.getMonth() + 1) + pad(now.getDate());
}

/** 读文件为 base64（去掉 data:...;base64, 前缀），与 BaselineModal 同口径。 */
function fileToBase64(file: File): Promise<string> {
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

/** 设备下拉文案：编号 · 名称 · 绑定犯人（无基线时追加标记）。 */
function deviceOptionLabel(device: DeviceWithBaseline): string {
  const head = [device.device_sn, device.name, device.inmate_name].filter(Boolean).join(" · ");
  return head + (device.baseline ? "" : "（未建基线）");
}

export function VoiceBaselinePage() {
  const { message } = AntdApp.useApp();
  const queryClient = useQueryClient();

  const role = getUser()?.role;
  const canWrite = role === "root" || role === "leader";

  const [selectedId, setSelectedId] = useState<string | undefined>(undefined);
  const [fileList, setFileList] = useState<UploadFile[]>([]);
  const rawFiles = useRef<Map<string, File>>(new Map());
  const [uploading, setUploading] = useState(false);
  const [recording, setRecording] = useState(false);

  // 样本库（累积样本 -> 显式建基线）
  const [sampleFiles, setSampleFiles] = useState<UploadFile[]>([]);
  const sampleRawFiles = useRef<Map<string, File>>(new Map());
  const [sampleUploading, setSampleUploading] = useState(false);
  const [sampleRecording, setSampleRecording] = useState(false);
  const [sampleDeletingId, setSampleDeletingId] = useState<string | null>(null);
  const [clearing, setClearing] = useState(false);
  const [building, setBuilding] = useState(false);
  const [profileOpen, setProfileOpen] = useState(false);
  const [profileName, setProfileName] = useState("");
  const [profileSaving, setProfileSaving] = useState(false);

  const devicesQuery = useQuery({
    queryKey: ["voice", "devices"],
    queryFn: ({ signal }) => fetchVoiceDevices(signal),
    staleTime: 30_000,
  });

  const devices = useMemo(() => devicesQuery.data?.items ?? [], [devicesQuery.data]);

  // 默认选中第一台；设备列表变化导致选中项失效时回退到第一台
  useEffect(() => {
    if (devices.length === 0) return;
    if (!selectedId || !devices.some((device) => device.device_id === selectedId)) {
      setSelectedId(devices[0].device_id);
    }
  }, [devices, selectedId]);

  const selectedDevice = useMemo(
    () => devices.find((device) => device.device_id === selectedId) ?? null,
    [devices, selectedId],
  );

  const baselineQuery = useQuery({
    queryKey: ["voice", "baseline-info", selectedId],
    queryFn: ({ signal }) => fetchVoiceBaselineInfo(selectedId as string, signal),
    enabled: Boolean(selectedId),
    staleTime: 0,
    retry: false,
  });

  const samplesQuery = useQuery({
    queryKey: ["voice", "baseline-samples", selectedId],
    queryFn: ({ signal }) => fetchVoiceBaselineSamples(selectedId as string, signal),
    enabled: Boolean(selectedId),
    staleTime: 0,
    retry: false,
  });

  // 切换设备时清空待上传文件，避免把上一台的 WAV 校准 / 追加到当前设备
  useEffect(() => {
    setFileList([]);
    rawFiles.current.clear();
    setSampleFiles([]);
    sampleRawFiles.current.clear();
    setProfileOpen(false);
  }, [selectedId]);

  const info = baselineQuery.data;
  const baseline = info?.baseline ?? null;
  const dimensions = baseline?.dimensions ?? [];
  const quality = qualityMeta(baseline?.quality ?? "");
  const hasBaseline = Boolean(
    baseline && (baseline.sample_count > 0 || baseline.quality.trim() !== "" || dimensions.length > 0),
  );

  // 样本库：路由缺失时整块提示「后端未就绪」，不影响旧覆盖式校准
  const samplesRouteMissing = samplesQuery.isError && isRouteMissing(samplesQuery.error);
  const samples = samplesQuery.data?.samples ?? [];
  const sampleTotal = samplesQuery.data?.total ?? samples.length;
  const sampleUsable = samplesQuery.data?.usable ?? samples.filter((item) => item.usable).length;
  const sampleMinRequired = samplesQuery.data?.min_required ?? DEFAULT_MIN_SAMPLES;
  const sampleLimit = samplesQuery.data?.limit ?? 5;
  const sampleWarning = samplesQuery.data?.warning ?? null;
  const sortedSamples = useMemo(
    () => [...samples].sort((a, b) => (b.created_at ?? 0) - (a.created_at ?? 0)),
    [samples],
  );

  /** 到上限时弹窗确认覆盖最早一条；返回 true 才继续写入。 */
  const confirmOverwriteSamples = (incoming: number): Promise<boolean> =>
    new Promise((resolve) => {
      const overflow = Math.max(1, sampleTotal + incoming - sampleLimit);
      Modal.confirm({
        title: "音轨已满 " + sampleLimit + " 段",
        content:
          "当前已挂 " + sampleTotal + " 段，继续将覆盖最早 " + overflow + " 条音轨；是否继续？",
        okText: "覆盖最早",
        cancelText: "取消",
        onOk: () => resolve(true),
        onCancel: () => resolve(false),
      });
    });
  const sampleBusy =
    sampleUploading || sampleRecording || building || clearing || sampleDeletingId !== null || profileSaving;

  const dimMap = useMemo(() => {
    const map = new Map<string, VoiceDim>();
    dimensions.forEach((dim) => map.set(dim.key, dim));
    return map;
  }, [dimensions]);

  const otherDims = useMemo(
    () => dimensions.filter((dim) => !FOUR_DIM_KEYS.includes(dim.key)),
    [dimensions],
  );

  const deviceOptions = useMemo(
    () => devices.map((device) => ({ value: device.device_id, label: deviceOptionLabel(device) })),
    [devices],
  );

  const baselineCount = devices.filter((device) => Boolean(device.baseline)).length;

  const failText = (error: unknown, routeMissingText?: string): string => {
    if (isForbidden(error)) {
      return "无权限：仅系统管理员（root）或带班领导（leader）可校准声线基线";
    }
    if (isRouteMissing(error)) {
      return (
        routeMissingText ||
        "后端接口未就绪（等待 be-data 提供 /api/devices/{id}/baseline-info 或 record-baseline）"
      );
    }
    return errorMessage(error);
  };

  const refreshAfterChange = async () => {
    if (!selectedDevice) return;
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["voice", "baseline-info", selectedDevice.device_id] }),
      queryClient.invalidateQueries({ queryKey: ["voice", "baseline-samples", selectedDevice.device_id] }),
      queryClient.invalidateQueries({ queryKey: ["voice", "devices"] }),
      // 管理页设备列表内联了 baseline 摘要，一并刷新
      queryClient.invalidateQueries({ queryKey: ["devices"] }),
    ]);
  };

  /**
   * WAV 选择校验（覆盖式校准与样本追加共用）：只接受 .wav、单段 ≤8MB、一次最多 10 段。
   * 返回 false 阻止 antd 自动上传，点按钮时再统一读 base64。
   */
  const makeWavBeforeUpload = (
    rawMap: Map<string, File>,
    currentCount: number,
  ): NonNullable<UploadProps["beforeUpload"]> => (file) => {
    if (!/\.wav$/i.test(file.name)) {
      message.warning("只支持 .wav 文件：" + file.name);
      return Upload.LIST_IGNORE;
    }
    if (file.size > MAX_WAV_BYTES) {
      message.warning("单段不能超过 8MB：" + file.name);
      return Upload.LIST_IGNORE;
    }
    if (currentCount >= MAX_WAV_FILES) {
      message.warning("一次最多 " + MAX_WAV_FILES + " 段 WAV");
      return Upload.LIST_IGNORE;
    }
    rawMap.set(file.uid, file);
    return false;
  };

  const handleBeforeUpload = makeWavBeforeUpload(rawFiles.current, fileList.length);
  const handleSampleBeforeUpload = makeWavBeforeUpload(sampleRawFiles.current, sampleFiles.length);

  const handleUploadChange: UploadProps["onChange"] = ({ fileList: next }) => {
    setFileList(next.slice(0, MAX_WAV_FILES));
  };

  const handleUploadRemove: UploadProps["onRemove"] = (file) => {
    rawFiles.current.delete(file.uid);
    setFileList((previous) => previous.filter((item) => item.uid !== file.uid));
    return true;
  };

  const handleSampleUploadChange: UploadProps["onChange"] = ({ fileList: next }) => {
    setSampleFiles(next.slice(0, MAX_WAV_FILES));
  };

  const clearSampleSelection = () => {
    setSampleFiles([]);
    sampleRawFiles.current.clear();
  };

  const handleUpload = async () => {
    if (!selectedDevice || uploading || !canWrite) return;
    if (fileList.length === 0) {
      message.warning("请先选择 1~" + MAX_WAV_FILES + " 段 WAV");
      return;
    }
    setUploading(true);
    try {
      const files: VoiceWavFile[] = [];
      for (const item of fileList) {
        const raw = rawFiles.current.get(item.uid) ?? (item.originFileObj as File | undefined);
        if (!raw) continue;
        files.push({ name: item.name, b64: await fileToBase64(raw) });
      }
      if (files.length === 0) {
        message.warning("没有读到有效的 WAV 文件，请重新选择");
        return;
      }
      const result = await uploadVoiceBaselineWav(selectedDevice.device_id, files);
      if (result.warning) {
        message.warning(result.warning);
      } else {
        message.success(
          "已上传 " + files.length + " 段 WAV，设备「" + selectedDevice.device_sn + "」基线已更新"
            + (result.sample_count > 0 ? "（样本 " + result.sample_count + "）" : ""),
        );
      }
      setFileList([]);
      rawFiles.current.clear();
      await refreshAfterChange();
    } catch (error) {
      message.error(failText(error));
    } finally {
      setUploading(false);
    }
  };

  const handleRecord = async () => {
    if (!selectedDevice || recording || uploading || !canWrite) return;
    setRecording(true);
    const hint = message.loading(
      "正在让设备「" + selectedDevice.device_sn + "」录制 " + DEFAULT_RECORD_SECONDS + " 秒音频…",
      0,
    );
    try {
      const result = await recordVoiceBaseline(selectedDevice.device_id, DEFAULT_RECORD_SECONDS);
      hint();
      const sampleText = result.sample_count > 0 ? "，样本 " + result.sample_count : "";
      if (result.warning) {
        message.warning(result.warning);
      } else {
        message.success(
          "板子录制完成，基线已更新（质量 " + qualityMeta(result.quality).text + sampleText + "）",
        );
      }
      await refreshAfterChange();
    } catch (error) {
      hint();
      message.error(failText(error));
    } finally {
      setRecording(false);
    }
  };

  /* ---------------- 样本库操作（追加样本 -> 显式建基线） ---------------- */

  const openProfileModal = () => {
    if (!selectedDevice || !canWrite) return;
    setProfileName(defaultProfileName(selectedDevice.device_sn));
    setProfileOpen(true);
  };

  const handleSampleRecord = async () => {
    if (!selectedDevice || sampleRecording || !canWrite) return;
    const overwrite = sampleTotal >= sampleLimit ? await confirmOverwriteSamples(1) : false;
    if (sampleTotal >= sampleLimit && !overwrite) return;
    setSampleRecording(true);
    const hint = message.loading(
      "正在让设备「" + selectedDevice.device_sn + "」录制 " + DEFAULT_RECORD_SECONDS + " 秒音频并追加样本…",
      0,
    );
    try {
      const result = await recordVoiceBaselineSample(selectedDevice.device_id, DEFAULT_RECORD_SECONDS, overwrite);
      hint();
      const seq = result.total > 0 ? result.total : samples.length + 1;
      if (result.warning) {
        message.warning(result.warning);
      } else {
        message.success(
          "已追加第 " + seq + " 段样本（累计 " + result.total + " 段，可用 " + result.usable + " 段）",
        );
      }
      await refreshAfterChange();
    } catch (error) {
      hint();
      message.error(failText(error, SAMPLE_ROUTE_HINT));
    } finally {
      setSampleRecording(false);
    }
  };

  const handleSampleUpload = async () => {
    if (!selectedDevice || sampleUploading || !canWrite) return;
    if (sampleFiles.length === 0) {
      message.warning("请先选择 1~" + MAX_WAV_FILES + " 段 WAV");
      return;
    }
    setSampleUploading(true);
    try {
      const files: VoiceWavFile[] = [];
      for (const item of sampleFiles) {
        const raw = sampleRawFiles.current.get(item.uid) ?? (item.originFileObj as File | undefined);
        if (!raw) continue;
        files.push({ name: item.name, b64: await fileToBase64(raw) });
      }
      if (files.length === 0) {
        message.warning("没有读到有效的 WAV 文件，请重新选择");
        return;
      }
      const overwrite = sampleTotal + files.length > sampleLimit ? await confirmOverwriteSamples(files.length) : false;
      if (sampleTotal + files.length > sampleLimit && !overwrite) return;
      const result = await uploadVoiceBaselineSamples(selectedDevice.device_id, files, overwrite);
      if (result.failed.length > 0) {
        const detail = result.failed
          .slice(0, 3)
          .map((item) => (item.name || "未命名") + "：" + (item.reason || "未知原因"))
          .join("；");
        if (result.added > 0) {
          message.warning(
            "已追加 " + result.added + " 段，失败 " + result.failed.length + " 段（" + detail + "）",
          );
        } else {
          message.error("上传失败：" + detail);
        }
      } else if (result.warning) {
        message.warning(result.warning);
      } else {
        message.success(
          "已追加 " + result.added + " 段 WAV 样本（累计 " + result.total + " 段，可用 " + result.usable + " 段）",
        );
      }
      clearSampleSelection();
      await refreshAfterChange();
    } catch (error) {
      message.error(failText(error, SAMPLE_ROUTE_HINT));
    } finally {
      setSampleUploading(false);
    }
  };

  const handleDeleteSample = async (sampleId: string) => {
    if (!selectedDevice || sampleDeletingId !== null || !canWrite) return;
    setSampleDeletingId(sampleId);
    try {
      const result = await deleteVoiceBaselineSample(selectedDevice.device_id, sampleId);
      message.success("已删除 1 段样本，剩余 " + result.total + " 段（可用 " + result.usable + " 段）");
      await refreshAfterChange();
    } catch (error) {
      message.error(failText(error, SAMPLE_ROUTE_HINT));
    } finally {
      setSampleDeletingId(null);
    }
  };

  const handleClearSamples = async () => {
    if (!selectedDevice || clearing || !canWrite) return;
    setClearing(true);
    try {
      const result = await clearVoiceBaselineSamples(selectedDevice.device_id);
      const removed = result.removed > 0 ? result.removed : sampleTotal;
      message.success("已清空 " + removed + " 段样本（已建立的基线不受影响）");
      await refreshAfterChange();
    } catch (error) {
      message.error(failText(error, SAMPLE_ROUTE_HINT));
    } finally {
      setClearing(false);
    }
  };

  const handleBuildBaseline = async () => {
    if (!selectedDevice || building || !canWrite) return;
    setBuilding(true);
    try {
      const result = await buildVoiceBaseline(selectedDevice.device_id);
      const count = result.sample_count > 0 ? result.sample_count : sampleTotal;
      if (result.warning) {
        message.warning(result.warning);
      } else {
        message.success(
          "基准线已" + (hasBaseline ? "重建" : "建立") + "：质量 " + qualityMeta(result.quality).text + "，样本 " + count + " 段",
        );
      }
      await refreshAfterChange();
    } catch (error) {
      message.error(failText(error, SAMPLE_ROUTE_HINT));
    } finally {
      setBuilding(false);
    }
  };

  const handleCreateProfile = async () => {
    if (!selectedDevice || profileSaving || !canWrite) return;
    const name = profileName.trim();
    if (!name) {
      message.warning("请输入档案名");
      return;
    }
    setProfileSaving(true);
    try {
      const result = await createVoiceBaselineProfile(selectedDevice.device_id, name);
      message.success(
        "已建立档案「" + result.name + "」（" + result.samples + " 段样本" + (result.has_baseline ? "，含基线" : "") + "）",
      );
      setProfileOpen(false);
      await refreshAfterChange();
    } catch (error) {
      message.error(failText(error, SAMPLE_ROUTE_HINT));
    } finally {
      setProfileSaving(false);
    }
  };

  const dimColumns: TableColumnsType<VoiceDim> = [
    {
      title: "特征",
      dataIndex: "label",
      width: 150,
      render: (value: string, dim) => (
        <span>
          {value || dim.label}
          <span className="mono muted voice-dim-key">{dim.key}</span>
        </span>
      ),
    },
    { title: "中位数 median", dataIndex: "median", width: 140, align: "right", render: (value: number | null) => formatStat(value) },
    { title: "MAD", dataIndex: "mad", width: 120, align: "right", render: (value: number | null) => formatStat(value) },
    { title: "单位", dataIndex: "unit", width: 100, render: (value: string) => value || "-" },
  ];

  const sampleColumns: TableColumnsType<VoiceBaselineSample> = [
    {
      title: "序号",
      key: "index",
      width: 64,
      render: (_value, _sample, index) => index + 1,
    },
    {
      title: "录制时间",
      dataIndex: "created_at",
      width: 150,
      render: (value: number | null) => <span className="mono">{formatTime(value)}</span>,
    },
    {
      title: "时长",
      dataIndex: "seconds",
      width: 96,
      render: (value: number | null) =>
        typeof value === "number" && Number.isFinite(value) ? value.toFixed(1) + " 秒" : "-",
    },
    {
      title: "来源",
      dataIndex: "source",
      width: 132,
      render: (value: string) => {
        const meta = sampleSourceMeta(value);
        return <Tag color={meta.color}>{meta.text}</Tag>;
      },
    },
    {
      title: "状态",
      dataIndex: "usable",
      width: 220,
      render: (value: boolean, sample) =>
        value ? (
          <Tag color="green">可用</Tag>
        ) : (
          <span>
            <Tag color="red">不可用</Tag>
            <span className="voice-sample-reason">{sample.reason || "特征不可用"}</span>
          </span>
        ),
    },
    {
      title: "操作",
      key: "action",
      width: 96,
      render: (_value, sample) => (
        <Popconfirm
          title="删除样本"
          description={"确认删除第 " + (samples.indexOf(sample) + 1) + " 段样本？删除后不可恢复。"}
          okText="删除"
          cancelText="取消"
          okButtonProps={{ danger: true }}
          disabled={!canWrite || sampleBusy}
          onConfirm={() => {
            void handleDeleteSample(sample.sample_id);
          }}
        >
          <Button
            type="link"
            danger
            size="small"
            icon={<DeleteOutlined />}
            loading={sampleDeletingId === sample.sample_id}
            disabled={!canWrite || sampleBusy}
          >
            删除
          </Button>
        </Popconfirm>
      ),
    },
  ];

  const deviceItems = selectedDevice
    ? [
        { key: "sn", label: "设备编号", children: <span className="mono">{selectedDevice.device_sn}</span> },
        { key: "name", label: "设备名称", children: selectedDevice.name || <span className="muted">-</span> },
        {
          key: "node",
          label: "节点标识",
          children: <span className="mono">{info?.device?.node_id || selectedDevice.node_id || "-"}</span>,
        },
        { key: "ip", label: "IP 地址", children: <span className="mono">{selectedDevice.ip_address || "-"}</span> },
        { key: "area", label: "监区", children: selectedDevice.area_name || <span className="muted">-</span> },
        {
          key: "inmate",
          label: "绑定犯人",
          children:
            info?.inmate?.name ||
            info?.device?.inmate_name ||
            selectedDevice.inmate_name ||
            (selectedDevice.inmate_id ? selectedDevice.inmate_id : <span className="muted">未绑定</span>),
        },
        {
          key: "status",
          label: "设备状态",
          children: (
            <span className={selectedDevice.online ? "voice-online" : "muted"}>
              <span className="dot" />
              {deviceStatusLabel(selectedDevice.status)}
            </span>
          ),
        },
      ]
    : [];

  const baselineItems = [
    {
      key: "quality",
      label: "基线质量",
      children: hasBaseline ? <span style={{ color: quality.color }}>{quality.text}</span> : <span className="muted">未建立</span>,
    },
    { key: "samples", label: "样本数", children: hasBaseline ? (baseline?.sample_count ?? 0) + " 段" : "-" },
    {
      key: "updated",
      label: "更新时间",
      children: formatTime(baseline?.updated_at ?? baseline?.created_at),
    },
    {
      key: "source",
      label: "基线来源",
      children: baseline?.source ? baseline.source : <span className="muted">-</span>,
    },
    {
      key: "key",
      label: "基线 key",
      children: <span className="mono">{baseline?.key || info?.device?.node_id || selectedDevice?.node_id || "-"}</span>,
    },
  ];

  const pageHeader = (
    <PageHeader
      title="声线基准"
      subtitle={
        <>
          <span>设备 {devices.length} 台 · 已建基线 {baselineCount} 台</span>
          <span>四维：音高 / 语速 / 音量 / 语调起伏</span>
          <span>样本库累积 ≥{DEFAULT_MIN_SAMPLES} 段后显式建基线（覆盖式校准保留兼容）</span>
          <span className={canWrite ? "muted" : "voice-readonly"}>
            {canWrite ? "可校准（root / leader）" : "当前账号只读：仅 root / leader 可校准"}
          </span>
        </>
      }
      extra={
        <Space>
          <Select
            className="voice-device-select"
            showSearch
            optionFilterProp="label"
            placeholder="选择设备"
            loading={devicesQuery.isLoading}
            value={selectedId}
            options={deviceOptions}
            onChange={(value?: string) => setSelectedId(value)}
            notFoundContent={
              devicesQuery.isError ? "设备列表加载失败" : devicesQuery.isLoading ? "加载中…" : "暂无设备"
            }
          />
          <Button
            icon={<ReloadOutlined />}
            loading={devicesQuery.isFetching || baselineQuery.isFetching || samplesQuery.isFetching}
            onClick={() => {
              void devicesQuery.refetch();
              void baselineQuery.refetch();
              void samplesQuery.refetch();
            }}
          >
            刷新
          </Button>
        </Space>
      }
    />
  );

  const singleBaselineContent = (
    <div className="page-stack voice-baseline-single">
      {devicesQuery.isError ? (
        <ErrorAlert
          error={devicesQuery.error}
          title="设备列表加载失败"
          onRetry={() => {
            void devicesQuery.refetch();
          }}
        />
      ) : null}

      {!devicesQuery.isError && !devicesQuery.isLoading && devices.length === 0 ? (
        <Alert
          type="info"
          showIcon
          message="暂无拾音终端"
          description="声线基准按设备维护：请先在「管理 → 设备」新增拾音终端并绑定犯人，再回到本页校准。"
        />
      ) : null}

      {selectedDevice ? (
        <div className="panel">
          <div className="panel-head">
            <span className="panel-title">
              <AudioOutlined /> 设备与绑定
              <span className="count">{selectedDevice.device_sn}</span>
            </span>
            {info?.fallback ? (
              <span className="voice-legacy-hint">基线数据来自旧接口（baseline-info 未上线）</span>
            ) : null}
          </div>
          {baselineQuery.isError ? (
            <ErrorAlert
              error={baselineQuery.error}
              title="基线详情加载失败"
              onRetry={() => {
                void baselineQuery.refetch();
              }}
            />
          ) : (
            <Descriptions size="small" column={4} bordered items={deviceItems} />
          )}
        </div>
      ) : null}

      {selectedDevice && !samplesRouteMissing ? (
        <div className="panel">
          <div className="panel-head">
            <span className="panel-title">
              <DatabaseOutlined /> 基准样本
              <span className="count">
                （已挂 {sampleTotal}/{sampleLimit} 段音轨，可用 {sampleUsable} 段，建议 ≥{sampleMinRequired} 段）
              </span>
            </span>
            <span className="voice-hint">
              {sampleUsable >= sampleMinRequired
                ? "样本已足够，可建立 / 重建基线"
                : "样本偏少，建议继续追加"}
            </span>
          </div>

          {!canWrite ? (
            <Alert
              className="voice-calibrate-alert"
              type="warning"
              showIcon
              message="当前账号为只读权限"
              description="仅系统管理员（root）或带班领导（leader）可追加 / 删除样本、建立基线或另存档案。"
            />
          ) : null}

          {sampleWarning ? (
            <Alert className="voice-calibrate-alert" type="warning" showIcon message={sampleWarning} />
          ) : null}

          {samplesQuery.isError && !samplesRouteMissing ? (
            <ErrorAlert
              error={samplesQuery.error}
              title="样本列表加载失败"
              onRetry={() => {
                void samplesQuery.refetch();
              }}
            />
          ) : (
            <>
              <Table<VoiceBaselineSample>
                className="voice-sample-table"
                rowKey="sample_id"
                size="small"
                columns={sampleColumns}
                dataSource={sortedSamples}
                loading={samplesQuery.isLoading}
                pagination={false}
                scroll={{ y: 320 }}
                locale={emptyLocale("暂无样本：点「板子录制并追加」或「选择 WAV」后上传即可累积")}
              />

              <div className="voice-sample-bar">
                <Upload
                  accept=".wav"
                  multiple
                  maxCount={MAX_WAV_FILES}
                  fileList={sampleFiles}
                  showUploadList={false}
                  disabled={!canWrite || sampleBusy}
                  beforeUpload={handleSampleBeforeUpload}
                  onChange={handleSampleUploadChange}
                >
                  <Button icon={<CloudUploadOutlined />} disabled={!canWrite || sampleBusy}>
                    选择 WAV
                  </Button>
                </Upload>
                <span className="voice-sample-selected">
                  已选 {sampleFiles.length} / {MAX_WAV_FILES} 段
                  {sampleFiles.length > 0 ? "：" + sampleFiles.map((item) => item.name).join("、") : ""}
                </span>
                {sampleFiles.length > 0 ? (
                  <Button type="link" size="small" disabled={sampleBusy} onClick={clearSampleSelection}>
                    清空选择
                  </Button>
                ) : null}
                <Button
                  type="primary"
                  loading={sampleUploading}
                  disabled={!canWrite || sampleBusy || sampleFiles.length === 0}
                  onClick={() => {
                    void handleSampleUpload();
                  }}
                >
                  上传 WAV 并追加
                </Button>
                <Button
                  icon={<SoundOutlined />}
                  loading={sampleRecording}
                  disabled={!canWrite || sampleBusy}
                  onClick={() => {
                    void handleSampleRecord();
                  }}
                >
                  {sampleRecording ? "录制中（约 " + DEFAULT_RECORD_SECONDS + " 秒）…" : "板子录制并追加"}
                </Button>
                <Popconfirm
                  title={hasBaseline ? "重建基准线" : "建立基准线"}
                  description={
                    hasBaseline
                      ? "会用当前 " + sampleUsable + " 段可用样本重建基线，覆盖现有基线，确认继续？"
                      : "会用当前 " + sampleUsable + " 段可用样本建立基线，确认继续？"
                  }
                  okText={hasBaseline ? "重建" : "建立"}
                  cancelText="取消"
                  disabled={!canWrite || sampleBusy || sampleTotal === 0}
                  onConfirm={() => {
                    void handleBuildBaseline();
                  }}
                >
                  <Button
                    type="primary"
                    icon={<DatabaseOutlined />}
                    loading={building}
                    disabled={!canWrite || sampleBusy || sampleTotal === 0}
                  >
                    建立 / 重建基准线
                  </Button>
                </Popconfirm>
                <Button disabled={!canWrite || sampleBusy || sampleTotal === 0} onClick={openProfileModal}>
                  建立档案
                </Button>
                <Popconfirm
                  title="清空样本"
                  description={"确认删除该设备全部 " + sampleTotal + " 段样本？已建立的基线不受影响。"}
                  okText="清空"
                  cancelText="取消"
                  okButtonProps={{ danger: true }}
                  disabled={!canWrite || sampleBusy || sampleTotal === 0}
                  onConfirm={() => {
                    void handleClearSamples();
                  }}
                >
                  <Button
                    danger
                    loading={clearing}
                    disabled={!canWrite || sampleBusy || sampleTotal === 0}
                  >
                    清空样本
                  </Button>
                </Popconfirm>
              </div>
              <div className="voice-hint voice-sample-hint">
                追加样本不会立即改变基线；点「建立 / 重建基准线」才会按当前样本重算四维并落盘。
                「建立档案」会把当前样本另存为 Demo 档案，便于同类设备复用。
              </div>
            </>
          )}
        </div>
      ) : null}

      {selectedDevice ? (
        <div className="panel">
          <div className="panel-head">
            <span className="panel-title">
              <SoundOutlined /> 基线四维
              <span className="count">
                {hasBaseline ? "样本 " + (baseline?.sample_count ?? 0) + " 段" : "未建立"}
              </span>
            </span>
            {hasBaseline ? (
              <Tag color={baseline?.quality === "ok" ? "green" : "gold"}>
                {quality.text} · 更新 {formatTime(baseline?.updated_at ?? baseline?.created_at)}
              </Tag>
            ) : null}
          </div>

          {baselineQuery.isLoading ? (
            <div className="voice-loading">
              <Spin />
            </div>
          ) : baselineQuery.isError ? (
            <div className="muted">基线详情不可用，见上方错误提示。</div>
          ) : (
            <>
              <div className="voice-dims">
                {FOUR_DIM_META.map((meta) => {
                  const dim = dimMap.get(meta.key);
                  const hasValue = typeof dim?.median === "number";
                  return (
                    <div className={hasValue ? "voice-dim" : "voice-dim voice-dim-empty"} key={meta.key}>
                      <span className="voice-dim-label">{dim?.label || meta.label}</span>
                      <span className="voice-dim-value">
                        {hasValue ? formatStat(dim?.median) : "-"}
                        <em>{dim?.unit || meta.unit}</em>
                      </span>
                      <span className="voice-dim-sub mono">
                        {meta.key}
                        {dim && dim.mad !== null ? " · MAD " + formatStat(dim.mad) : ""}
                      </span>
                    </div>
                  );
                })}
              </div>

              {hasBaseline ? (
                <>
                  <Descriptions
                    size="small"
                    column={3}
                    bordered
                    className="voice-baseline-meta"
                    items={baselineItems}
                  />
                  <div className="voice-other-title">其余特征维度</div>
                  <Table<VoiceDim>
                    rowKey="key"
                    size="small"
                    columns={dimColumns}
                    dataSource={otherDims}
                    pagination={false}
                    scroll={{ y: 280 }}
                    locale={emptyLocale("四维已覆盖全部特征，无其他维度")}
                  />
                </>
              ) : (
                <Alert
                  type="info"
                  showIcon
                  message="该设备还没有声线基线"
                  description="没有基线时该设备不产生情绪偏离证据。推荐在上方「基准样本」累积 5 段以上正常说话音频后点「建立 / 重建基准线」；也可用覆盖式校准直接上传 WAV 或用板子录制 6 秒。"
                />
              )}
            </>
          )}
        </div>
      ) : null}

      {selectedDevice && samplesRouteMissing ? (
        <Alert
          type="info"
          showIcon
          message="样本库后端未就绪"
          description="当前后端还没有 baseline-samples / baseline-build / baseline-profile 接口，样本区块已隐藏；下方覆盖式校准仍可正常使用。"
        />
      ) : null}



      {selectedDevice ? (
        <div className="panel">
          <div className="panel-head">
            <span className="panel-title">
              <CloudUploadOutlined /> 覆盖式校准（兼容）
              <span className="count">一次操作直接用本次音频重建基线</span>
            </span>
          </div>

          <Alert
            className="voice-calibrate-alert"
            type="info"
            showIcon
            message={
              samplesRouteMissing
                ? "覆盖式校准：样本库后端未就绪，当前只能一次上传 / 录制直接重建基线"
                : "推荐用上方「基准样本」累积后再建基线，以下入口保留兼容"
            }
            description="覆盖式入口会直接用本次上传的 WAV 或本次录制音频重建基线（原有样本被替换），不会追加到样本库。"
          />

          {!canWrite ? (
            <Alert
              className="voice-calibrate-alert"
              type="warning"
              showIcon
              message="当前账号为只读权限"
              description="仅系统管理员（root）或带班领导（leader）可上传 WAV / 板子录制重建声线基线。"
            />
          ) : null}

          <div className="voice-actions">
            <div className="voice-action-block">
              <div className="voice-action-title">上传 WAV 校准（覆盖）</div>
              <Upload.Dragger
                accept=".wav"
                multiple
                maxCount={MAX_WAV_FILES}
                fileList={fileList}
                disabled={!canWrite || uploading || recording}
                beforeUpload={handleBeforeUpload}
                onChange={handleUploadChange}
                onRemove={handleUploadRemove}
              >
                <p className="ant-upload-drag-icon">
                  <CloudUploadOutlined />
                </p>
                <p className="ant-upload-text">点击或拖拽 WAV 文件到此处</p>
                <p className="ant-upload-hint">
                  1~{MAX_WAV_FILES} 段，单段 ≤ 8MB；建议安静环境采集本人 5 段以上正常说话音频，
                  样本不足时质量只会是 insufficient。
                </p>
              </Upload.Dragger>
              <div className="voice-upload-foot">
                <span className="muted">
                  已选 {fileList.length} / {MAX_WAV_FILES} 段
                </span>
                <Button
                  type="primary"
                  loading={uploading}
                  disabled={!canWrite || recording || fileList.length === 0}
                  onClick={() => {
                    void handleUpload();
                  }}
                >
                  上传并校准
                </Button>
              </div>
            </div>

            <div className="voice-action-block">
              <div className="voice-action-title">板子录制 6 秒（覆盖）</div>
              <p className="voice-record-desc">
                调用现场拾音终端（边缘 /record）录制 {DEFAULT_RECORD_SECONDS} 秒音频，服务端解码为 WAV 后
                <strong>直接用这 6 秒重建基线</strong>（覆盖原有样本，不进入样本库）；
                录制期间请让被采集人正常说话，避免环境噪声。
              </p>
              <Button
                type="primary"
                icon={<SoundOutlined />}
                loading={recording}
                disabled={!canWrite || uploading}
                onClick={() => {
                  void handleRecord();
                }}
              >
                {recording ? "录制中（约 6 秒）…" : "板子录制 " + DEFAULT_RECORD_SECONDS + " 秒"}
              </Button>
              <div className="voice-hint">
                成功后会自动刷新本页的四维与样本数；服务端 6 秒内无音频返回时会报错，可重试。
                需要累积多段样本时请用上方「板子录制并追加」。
              </div>
            </div>
          </div>
        </div>
      ) : null}

      <Modal
        open={profileOpen}
        title="建立样本档案"
        okText="建立档案"
        cancelText="取消"
        confirmLoading={profileSaving}
        maskClosable={!profileSaving}
        onOk={() => {
          void handleCreateProfile();
        }}
        onCancel={() => {
          if (!profileSaving) setProfileOpen(false);
        }}
      >
        <p className="muted voice-profile-desc">
          把设备「{selectedDevice?.device_sn ?? "-"}」当前 {sampleTotal} 段样本（可用 {sampleUsable} 段）
          另存为 Demo 档案；档案名会作为目录名，仅允许中文 / 字母 / 数字 / 下划线 / 短横线。
        </p>
        <Input
          value={profileName}
          maxLength={48}
          showCount
          placeholder="档案名，如 设备编号-日期"
          onChange={(event) => setProfileName(event.target.value)}
          onPressEnter={() => {
            void handleCreateProfile();
          }}
          disabled={profileSaving}
        />
      </Modal>
    </div>
  );

  const tabItems: TabsProps["items"] = [
    { key: "single", label: "单人基线", children: singleBaselineContent },
    {
      key: "compare",
      label: "双人对照",
      children: <EmotionComparePanel canWrite={canWrite} />,
      forceRender: true,
    },
  ];

  return (
    <div className="page-stack voice-baseline-page">
      {pageHeader}
      <Tabs className="voice-mode-tabs" defaultActiveKey="single" items={tabItems} />
    </div>
  );
}

export default VoiceBaselinePage;
