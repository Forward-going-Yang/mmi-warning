/**
 * 录音开关接口封装（8501 设备页 / 8502 不涉及）。
 *
 * 契约（app/portal/api/recording.py）：
 * - GET  /api/recording                 查边缘收集 + 各板子录音状态；
 * - POST /api/recording                 body {enabled, scope: "edge"|"board"|"all", device_id?}
 *   scope=edge  -> 边缘节点收集开关（暂停=丢弃上传，不识别不上报）
 *   scope=board -> 板子录音开关（需固件支持 /recording；默认全部设备）
 *   scope=all   -> 两者一起
 * 返回逐目标 {ok, recording, error}，某层失败不影响其它层。
 */

import { apiGet, apiPost } from "@wscf/shared";
import { getToken } from "./auth";

export interface RecordingTargetState {
  ok: boolean;
  recording: boolean | null;
  error: string | null;
}

export interface RecordingBoardState extends RecordingTargetState {
  device_id: string | null;
  device_sn: string | null;
  node_id: string | null;
  ip: string | null;
}

export interface RecordingState {
  ok: boolean;
  enabled: boolean | null;
  scope: string;
  edge: RecordingTargetState | null;
  boards: RecordingBoardState[];
}

export type RecordingScope = "edge" | "board" | "all";

function asRecord(value: unknown): Record<string, unknown> | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  return value as Record<string, unknown>;
}

function toText(value: unknown): string | null {
  if (value === null || value === undefined || value === "") return null;
  return String(value);
}

function toBool(value: unknown): boolean | null {
  return typeof value === "boolean" ? value : null;
}

function normalizeTarget(value: unknown): RecordingTargetState {
  const raw = asRecord(value) ?? {};
  return {
    ok: Boolean(raw.ok),
    recording: toBool(raw.recording),
    error: toText(raw.error),
  };
}

function normalizeState(value: unknown): RecordingState {
  const raw = asRecord(value) ?? {};
  const boardsRaw = Array.isArray(raw.boards) ? raw.boards : [];
  const boards = boardsRaw
    .map((item) => {
      const board = asRecord(item);
      if (!board) return null;
      return {
        ...normalizeTarget(board),
        device_id: toText(board.device_id),
        device_sn: toText(board.device_sn),
        node_id: toText(board.node_id),
        ip: toText(board.ip),
      } as RecordingBoardState;
    })
    .filter((item): item is RecordingBoardState => item !== null);
  return {
    ok: Boolean(raw.ok),
    enabled: toBool(raw.enabled),
    scope: String(raw.scope ?? "state"),
    edge: raw.edge ? normalizeTarget(raw.edge) : null,
    boards,
  };
}

export async function fetchRecordingState(signal?: AbortSignal): Promise<RecordingState> {
  const raw = await apiGet<unknown>("/api/recording", { token: getToken(), signal });
  return normalizeState(raw);
}

export async function setRecording(
  enabled: boolean,
  scope: RecordingScope,
  deviceId?: string,
): Promise<RecordingState> {
  const body: Record<string, unknown> = { enabled, scope };
  if (deviceId) body.device_id = deviceId;
  const raw = await apiPost<unknown>("/api/recording", body, { token: getToken() });
  return normalizeState(raw);
}
