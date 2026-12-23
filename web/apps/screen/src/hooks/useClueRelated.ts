import { apiGet } from "@wscf/shared";
import { useCallback, useEffect, useState } from "react";
import { describeApiError } from "../lib/apiError";
import { normalizeRelated, relatedPath, type RelatedPayload } from "../lib/related";

export interface ClueRelatedState {
  /** 解释数据；未选中 / 接口未就绪 / 解析失败时为 null。 */
  data: RelatedPayload | null;
  loading: boolean;
  /** 接口错误的可展示文案；与 data 互斥（出错时 data 为 null）。 */
  error: string | null;
  /** 重新请求当前线索（选中线索不变时重新拉取）。 */
  refresh: () => void;
}

/**
 * 线索解释数据源（契约 §D）：GET /api/clues/{clue_id}/related。
 *
 * - clueId 为 null（未选中）时不发请求，直接清空；
 * - clueId 切换时丢弃上一条请求（AbortController + disposed 守卫，避免旧响应覆盖新线索）；
 * - 请求失败只记录 error，由说明面板渲染错误态，不影响右栏 / 中间列；
 * - 不做轮询：解释数据随选中线索变化，refresh() 供复核后或手动刷新使用。
 */
export function useClueRelated(clueId: string | null): ClueRelatedState {
  const [data, setData] = useState<RelatedPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);

  useEffect(() => {
    if (!clueId) {
      setData(null);
      setError(null);
      setLoading(false);
      return;
    }

    let disposed = false;
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    setData(null); // 切线索/刷新时先清空，避免展示上一条线索的因素

    void (async () => {
      try {
        const raw = await apiGet<unknown>(relatedPath(clueId), {
          signal: controller.signal,
        });
        if (disposed) return;
        setData(normalizeRelated(raw, clueId));
        setError(null);
      } catch (err) {
        if (disposed) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        setError(describeApiError(err));
        setData(null);
      } finally {
        if (!disposed) setLoading(false);
      }
    })();

    return () => {
      disposed = true;
      controller.abort();
    };
  }, [clueId, nonce]);

  const refresh = useCallback(() => setNonce((previous) => previous + 1), []);

  return { data, loading, error, refresh };
}
