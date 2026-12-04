import { apiPost } from "@wscf/shared";
import { useCallback, useEffect, useRef, useState } from "react";
import { ErrorBar } from "./components/ErrorBar";
import { Header } from "./components/Header";
import { InmateColumn } from "./components/InmateColumn";
import { MessageColumn } from "./components/MessageColumn";
import { RightColumn } from "./components/RightColumn";
import { useScreenFeed } from "./hooks/useScreenFeed";

const READ_ERROR_TTL_MS = 6000;

export default function App() {
  /** 当前选中的犯人；null = 中栏显示全部犯人混排。 */
  const [selectedId, setSelectedId] = useState<string | null>(null);
  /** 清未读等操作失败的错误（短时展示）。 */
  const [actionError, setActionError] = useState<string | null>(null);
  /** 用户手动关闭的轮询错误，避免同一条错误反复弹出。 */
  const [dismissedError, setDismissedError] = useState<string | null>(null);
  const actionErrorTimer = useRef<number | undefined>(undefined);

  const { state, error, online, refresh, clearUnreadLocally, latestDeviations } =
    useScreenFeed(selectedId);

  useEffect(() => {
    return () => window.clearTimeout(actionErrorTimer.current);
  }, []);

  useEffect(() => {
    if (!error) setDismissedError(null);
  }, [error]);

  const handleSelect = useCallback(
    (inmateId: string) => {
      setSelectedId(inmateId);
      // 乐观更新：气泡/未读合计立即消失，不等接口往返。
      clearUnreadLocally(inmateId);
      // 点击犯人 = 选中 + 清未读，然后立即刷新（不等下一轮 2s 轮询）。
      apiPost<{ ok: boolean; updated: number }>("/api/screen/read", { inmate_id: inmateId })
        .catch((err: unknown) => {
          const message = err instanceof Error ? err.message : String(err);
          setActionError("清除未读失败：" + message);
          window.clearTimeout(actionErrorTimer.current);
          actionErrorTimer.current = window.setTimeout(
            () => setActionError(null),
            READ_ERROR_TTL_MS,
          );
        })
        .finally(() => refresh(true));
    },
    [clearUnreadLocally, refresh],
  );

  const selected = state?.inmates.find((inmate) => inmate.inmate_id === selectedId) ?? null;
  const pollError = error && error !== dismissedError ? "数据加载失败：" + error : null;
  const displayError = actionError ?? pollError;

  const dismissError = useCallback(() => {
    if (pollError) setDismissedError(pollError.slice("数据加载失败：".length));
    setActionError(null);
  }, [pollError]);

  return (
    <div className="app">
      <Header stats={state?.stats ?? null} online={online} hasData={!!state} />

      {displayError ? (
        <ErrorBar message={displayError} stale={!!state} onDismiss={dismissError} />
      ) : null}

      <main className="main">
        <div className="col col-left">
          <InmateColumn
            inmates={state?.inmates ?? []}
            latestDeviations={latestDeviations}
            selectedId={selectedId}
            onSelect={handleSelect}
          />
        </div>
        <div className="col col-mid">
          <MessageColumn
            messages={state?.messages ?? []}
            selected={selected}
            onClearSelection={() => setSelectedId(null)}
          />
        </div>
        <div className="col col-right">
          <RightColumn verdicts={state?.verdicts ?? []} />
        </div>
      </main>
    </div>
  );
}
