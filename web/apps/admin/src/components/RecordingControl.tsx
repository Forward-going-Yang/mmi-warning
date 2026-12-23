import { useState } from "react";
import { App as AntdApp, Button, Space, Spin, Switch, Tag, Tooltip } from "antd";
import { AudioOutlined, ReloadOutlined } from "@ant-design/icons";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { errorMessage } from "../lib/portal";
import { fetchRecordingState, setRecording } from "../lib/recordingApi";
import type { RecordingScope } from "../lib/recordingApi";

interface Props {
  /** root/leader 才允许切换；只读账号只展示状态。 */
  canWrite: boolean;
}

/**
 * 录音控制条（设备管理页顶部）：
 * - 「边缘收集」：边缘 ingest 全局开关（关闭=丢弃新上传，不识别不上报）；
 * - 「板子录音」：节点固件 /recording 开关（需新固件；关闭后板子只读麦克风不上传）；
 * - 右侧显示每台板子的可达性/错误，便于现场判断是哪一层没通。
 *
 * 数据 GET /api/recording（1 秒轮询：与大屏板子录音按钮秒级同步），切换 POST /api/recording。
 */
export function RecordingControl({ canWrite }: Props) {
  const { message } = AntdApp.useApp();
  const queryClient = useQueryClient();
  const [pending, setPending] = useState<RecordingScope | null>(null);

  const query = useQuery({
    queryKey: ["recording", "state"],
    queryFn: ({ signal }) => fetchRecordingState(signal),
    // 秒级同步：大屏按钮（/api/screen/recording）与这里都直接读板子真实状态，
    // 任一侧切换后另一侧 1s 内刷新到；后端板子探测已并发，避免多台超时拖慢轮询。
    refetchInterval: 1_000,
    staleTime: 500,
  });

  const edge = query.data?.edge ?? null;
  const boards = query.data?.boards ?? [];
  const boardOn = boards.length > 0 && boards.every((item) => item.recording === true);
  const boardMixed = boards.some((item) => item.recording === true) && !boardOn;
  const boardUnsupported = boards.length > 0 && boards.every((item) => !item.ok);

  const toggle = async (scope: RecordingScope, enabled: boolean) => {
    setPending(scope);
    try {
      const result = await setRecording(enabled, scope);
      await queryClient.invalidateQueries({ queryKey: ["recording"] });
      const label = scope === "edge" ? "边缘收集" : "板子录音";
      if (result.ok) {
        message.success(label + (enabled ? " 已开启" : " 已关闭"));
      } else {
        const failed = [
          result.edge && !result.edge.ok ? "边缘：" + (result.edge.error || "失败") : "",
          ...result.boards
            .filter((item) => !item.ok)
            .map((item) => (item.ip || item.device_id || "板子") + "：" + (item.error || "失败")),
        ].filter(Boolean);
        message.warning(label + " 部分未生效：" + (failed.join("；") || "未知原因"));
      }
    } catch (error) {
      message.error(errorMessage(error));
    } finally {
      setPending(null);
    }
  };

  return (
    <div className="recording-bar">
      <div className="recording-bar-head">
        <span className="recording-bar-title">
          <AudioOutlined /> 录音控制
        </span>
        <span className="recording-bar-hint">
          关闭后大屏不再产生新消息/线索；恢复后立即继续采集。
        </span>
        <Button
          size="small"
          icon={<ReloadOutlined />}
          onClick={() => void query.refetch()}
          loading={query.isFetching}
        >
          刷新状态
        </Button>
      </div>

      <div className="recording-bar-body">
        {query.isLoading ? (
          <Spin size="small" />
        ) : query.isError ? (
          <Tag color="red">状态读取失败：{errorMessage(query.error)}</Tag>
        ) : (
          <Space size={24} wrap>
            <span className="recording-item">
              <Switch
                checked={edge?.recording === true}
                loading={pending === "edge"}
                disabled={!canWrite || query.isFetching}
                onChange={(checked) => void toggle("edge", checked)}
              />
              <span className="recording-item-label">边缘收集</span>
              {edge?.ok ? (
                <Tag color={edge.recording ? "green" : "default"}>
                  {edge.recording ? "收集中" : "已暂停"}
                </Tag>
              ) : (
                <Tag color="red">{edge?.error || "边缘不可达"}</Tag>
              )}
            </span>

            <span className="recording-item">
              <Switch
                checked={boardOn}
                loading={pending === "board"}
                disabled={!canWrite || query.isFetching || boards.length === 0}
                onChange={(checked) => void toggle("board", checked)}
              />
              <span className="recording-item-label">板子录音</span>
              {boards.length === 0 ? (
                <Tag color="default">无设备</Tag>
              ) : boardUnsupported ? (
                <Tooltip title="板子固件需支持 /recording（重新刷机后生效）">
                  <Tag color="orange">固件未升级</Tag>
                </Tooltip>
              ) : boardMixed ? (
                <Tag color="orange">部分开启</Tag>
              ) : (
                <Tag color={boardOn ? "green" : "default"}>{boardOn ? "录音中" : "已关闭"}</Tag>
              )}
            </span>

            {boards.length > 0 ? (
              <span className="recording-boards">
                {boards.map((item) => (
                  <Tooltip
                    key={item.device_id || item.ip || "board"}
                    title={(item.device_sn || item.device_id || "") + " · " + (item.ip || "") +
                      (item.ok ? "" : " · " + (item.error || "不可用"))}
                  >
                    <Tag color={item.ok ? (item.recording ? "green" : "default") : "red"}>
                      {item.ip || item.device_id}
                      {item.ok ? (item.recording ? " 录音" : " 关") : " 不可达"}
                    </Tag>
                  </Tooltip>
                ))}
              </span>
            ) : null}
          </Space>
        )}
      </div>
    </div>
  );
}
