/**
 * 黑话注入接口封装（8501 后台 /slang）。
 *
 * 契约（.deploy/REDESIGN_CONTRACT.md §C）：
 * - GET    /api/rules/slang          {path, updated_at, festivals, terms, warnings}；term 新增 meaning(解释)。
 * - POST   /api/rules/slang          body {term, meaning, category?, severity?, weight?, conditions?} -> 追加；
 *                                    term 重复 409 E_DUPLICATE_TERM；非法/空 term 400；仅 root。
 * - PUT    /api/rules/slang/{id}     同上（部分字段）-> 更新。
 * - DELETE /api/rules/slang/{id}     删除。
 *
 * 组件不直接拼 URL：所有路径只出现在本文件。
 */

import { ApiError, apiDelete, apiGet, apiPost, apiPut } from "@wscf/shared";
import { clearSession, getToken } from "./auth";
import type { SlangConditions, SlangTerm } from "./portal";

/* ---------------- 请求底座（带 JWT；401 清会话回登录） ---------------- */

async function request<T>(
  method: "GET" | "POST" | "PUT" | "DELETE",
  path: string,
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const options = { token: getToken(), signal };
  try {
    if (method === "GET") return await apiGet<T>(path, options);
    if (method === "POST") return await apiPost<T>(path, body, options);
    if (method === "DELETE") return await apiDelete<T>(path, options);
    return await apiPut<T>(path, body, options);
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      clearSession();
      if (typeof window !== "undefined" && !window.location.pathname.startsWith("/login")) {
        window.location.replace("/login");
      }
    }
    throw error;
  }
}

/**
 * 判断错误是否「后端还没有这个路由」（区别于业务 404 E_NOT_FOUND）。
 * FastAPI 未注册路由时是 {"detail":"Not Found"}，@wscf/shared 归一成 code=E_HTTP。
 */
export function isRouteMissing(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false;
  if (error.status !== 404 && error.status !== 405 && error.status !== 501) return false;
  return error.code === "E_HTTP" || error.code === "E_API";
}

/* ---------------- 归一化工具 ---------------- */

function asRecord(value: unknown): Record<string, unknown> | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  return value as Record<string, unknown>;
}

function toText(value: unknown): string {
  if (value === null || value === undefined) return "";
  return String(value).trim();
}

function toNumber(value: unknown): number | null {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value === "string" && value.trim()) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function toTextList(value: unknown): string[] {
  if (typeof value === "string") return value.trim() ? [value.trim()] : [];
  if (!Array.isArray(value)) return [];
  const items: string[] = [];
  for (const item of value) {
    const text = toText(item);
    if (text && !items.includes(text)) items.push(text);
  }
  return items;
}

function toConditions(value: unknown): SlangConditions {
  const obj = asRecord(value);
  return obj ? (obj as SlangConditions) : {};
}

/* ---------------- 类型 ---------------- */

/** 语料条目：沿用 portal.ts 的 SlangTerm，并补上 §C 新增的 meaning(解释) 字段。 */
export interface SlangTermEntry extends SlangTerm {
  meaning: string;
}

/** GET /api/rules/slang 归一化响应。 */
export interface SlangRulesPayload {
  path: string;
  updated_at: string | null;
  festivals: Record<string, string[]>;
  terms: SlangTermEntry[];
  warnings: string[];
}

/**
 * POST / PUT 请求体。
 * - 新增（POST）：可选字段为空时不下发，交给后端默认值；
 * - 编辑（PUT）：显式下发空串 / weight=null，允许把已有解释、类别、来源、权重清空。
 */
export interface SlangTermInput {
  term: string;
  aliases?: string[];
  /** 语境条件：房间/月份/时段/节日/必须出现/排除语境；不传由后端保留或默认空前。 */
  conditions?: SlangConditions;
  meaning?: string;
  category?: string;
  severity?: string;
  weight?: number | null;
  /** 来源；契约新增字段列表未列，后端按额外字段忽略即可。 */
  source?: string;
}

/** POST / PUT 返回（后端返回条目或仅 {ok}，这里只用于提示，不依赖具体形状）。 */
export interface SlangMutationResult {
  ok?: boolean;
  id?: string;
  term?: SlangTermEntry;
  item?: SlangTermEntry;
}

/* ---------------- 归一化实现 ---------------- */

/** 状态字段宽松解析：缺省视为启用。 */
function toEnabled(value: unknown): boolean {
  if (value === undefined || value === null) return true;
  if (typeof value === "boolean") return value;
  if (typeof value === "number") return value !== 0;
  const text = toText(value).toLowerCase();
  if (text === "0" || text === "false" || text === "off" || text === "停用") return false;
  return true;
}

function normalizeTerm(raw: unknown, index: number): SlangTermEntry | null {
  const obj = asRecord(raw);
  if (!obj) return null;
  const term = toText(obj.term);
  if (!term) return null;
  const id = toText(obj.id) || "slang-" + String(index + 1).padStart(4, "0");
  return {
    id,
    term,
    meaning: toText(obj.meaning),
    aliases: toTextList(obj.aliases),
    category: toText(obj.category),
    severity: toText(obj.severity),
    weight: toNumber(obj.weight),
    conditions: toConditions(obj.conditions),
    season_note: toText(obj.season_note),
    source: toText(obj.source),
    enabled: toEnabled(obj.enabled),
  };
}

function normalizeFestivals(raw: unknown): Record<string, string[]> {
  const obj = asRecord(raw);
  if (!obj) return {};
  const festivals: Record<string, string[]> = {};
  for (const [name, dates] of Object.entries(obj)) {
    const key = toText(name);
    if (!key) continue;
    festivals[key] = toTextList(dates);
  }
  return festivals;
}

function normalizeRules(raw: unknown): SlangRulesPayload {
  const obj = asRecord(raw) ?? {};
  const termsRaw = Array.isArray(obj.terms) ? obj.terms : [];
  const terms: SlangTermEntry[] = [];
  termsRaw.forEach((item, index) => {
    const term = normalizeTerm(item, index);
    if (term) terms.push(term);
  });
  return {
    path: toText(obj.path),
    updated_at: toText(obj.updated_at) || null,
    festivals: normalizeFestivals(obj.festivals),
    terms,
    warnings: toTextList(obj.warnings),
  };
}

/* ---------------- 请求体构造 ---------------- */

/**
 * 请求体构造：
 * - create：可选字段为空时不下发（后端使用默认值）；
 * - update：meaning/category/source 显式下发空串、weight 显式下发 null，允许清空；
 *   后端 PUT 对文本字段把 None/"" 归一成空串，weight 的 null 会写回 null。
 */
function buildInputPayload(
  input: SlangTermInput,
  mode: "create" | "update",
): Record<string, unknown> {
  const payload: Record<string, unknown> = { term: input.term.trim() };
  const meaning = (input.meaning ?? "").trim();
  const category = (input.category ?? "").trim();
  const severity = (input.severity ?? "").trim();
  const weight =
    typeof input.weight === "number" && Number.isFinite(input.weight) ? input.weight : null;
  const source = (input.source ?? "").trim();
  const aliases = Array.from(
    new Set((input.aliases ?? []).map((item) => String(item || "").trim()).filter(Boolean)),
  );
  const conditions =
    input.conditions && typeof input.conditions === "object" ? input.conditions : {};
  const hasConditions = Object.keys(conditions).length > 0;

  if (mode === "create") {
    if (meaning) payload.meaning = meaning;
    if (category) payload.category = category;
    if (severity) payload.severity = severity;
    if (weight !== null) payload.weight = weight;
    if (source) payload.source = source;
    if (aliases.length > 0) payload.aliases = aliases;
    if (hasConditions) payload.conditions = conditions;
    return payload;
  }

  // 编辑：空串 / null 也是有效值（用户主动清空），必须显式下发。
  payload.meaning = meaning;
  payload.category = category;
  // severity 不在可清空字段内：为空时省略，避免误把严重度改成空。
  if (severity) payload.severity = severity;
  payload.weight = weight;
  payload.source = source;
  // 编辑：aliases / conditions 显式下发，允许用户清空已有条件或别名。
  payload.aliases = aliases;
  payload.conditions = conditions;
  return payload;
}

/* ---------------- 对外接口 ---------------- */

/** 读取黑话语料（文件缺失/损坏时后端降级 200 + warnings，不抛 5xx）。 */
export async function fetchSlangTerms(signal?: AbortSignal): Promise<SlangRulesPayload> {
  const raw = await request<unknown>("GET", "/api/rules/slang", undefined, signal);
  return normalizeRules(raw);
}

/** 新增黑话（term 重复时后端 409 E_DUPLICATE_TERM；空字段走默认值）。 */
export function createSlangTerm(input: SlangTermInput): Promise<SlangMutationResult> {
  return request<SlangMutationResult>(
    "POST",
    "/api/rules/slang",
    buildInputPayload(input, "create"),
  );
}

/** 更新黑话（部分字段；空串 / null 显式下发，用于清空解释、类别、来源、权重）。 */
export function updateSlangTerm(id: string, input: SlangTermInput): Promise<SlangMutationResult> {
  return request<SlangMutationResult>(
    "PUT",
    "/api/rules/slang/" + encodeURIComponent(id),
    buildInputPayload(input, "update"),
  );
}

/** 删除黑话。 */
export function deleteSlangTerm(id: string): Promise<{ ok?: boolean }> {
  return request<{ ok?: boolean }>("DELETE", "/api/rules/slang/" + encodeURIComponent(id));
}
