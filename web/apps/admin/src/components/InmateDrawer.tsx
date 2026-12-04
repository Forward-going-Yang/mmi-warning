import { Descriptions, Drawer, Skeleton, Tabs, Tag } from "antd";
import type { DescriptionsProps, TabsProps } from "antd";
import { useQuery } from "@tanstack/react-query";
import { formatTs } from "@wscf/shared";
import type { Level, MessageItem } from "@wscf/shared";
import { fetchInmateDetail } from "../lib/portal";
import { genderLabel, joinRoom, levelMeta, sentenceText } from "../lib/labels";
import { ErrorAlert } from "./ErrorAlert";
import { EmptyState } from "./EmptyState";
import { DeviationBadge, LevelBadge, RiskBadge } from "./badges";
import { DeviceTable } from "./DeviceTable";

export interface InmateDrawerProps {
  inmateId: string | null;
  open: boolean;
  onClose: () => void;
}

function inmateStatusLabel(status: string | null | undefined): string {
  switch (status) {
    case "in_custody":
    case "active":
      return "在押";
    case "released":
      return "已释放";
    case "transferred":
      return "已转监";
    default:
      return status || "-";
  }
}

function MessageList({ messages }: { messages: MessageItem[] }) {
  if (messages.length === 0) return <EmptyState text="暂无消息记录" />;
  return (
    <div className="message-list">
      {messages.map((item) => {
        const meta = levelMeta(item.level);
        // 正常转写（level=NULL）没有级别：不渲染 L3/「-」徽标，正文用正常色，
        // 避免旧的「每条转写都是 L3」在后台变成一片绿色。
        const hasLevel = meta !== null;
        return (
          <div className="message-item" key={item.message_id} style={{ borderLeftColor: meta ? meta.color : "#243247" }}>
            <div className="message-head">
              {hasLevel ? <LevelBadge level={item.level} /> : null}
              <span className="message-time mono">{formatTs(item.ts)}</span>
              {hasLevel && item.category_zh ? <span className="mini-chip">{item.category_zh}</span> : null}
              <DeviationBadge emotion={item.emotion} score={item.emotion_score} />
              {!item.is_read ? <span className="unread-dot" title="未读" /> : null}
            </div>
            <div className="message-text">{item.text}</div>
            {item.slang.length > 0 ? (
              <div className="message-slang">
                {item.slang.map((hit, index) => (
                  <span className="slang-hit" key={hit.term + index}>
                    <span className="slang-term">{hit.term}</span>
                    <span className="slang-meaning">{hit.meaning}</span>
                  </span>
                ))}
              </div>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}

export function InmateDrawer({ inmateId, open, onClose }: InmateDrawerProps) {
  const detailQuery = useQuery({
    queryKey: ["inmate", "detail", inmateId],
    queryFn: ({ signal }) => fetchInmateDetail(inmateId ?? "", signal),
    enabled: open && Boolean(inmateId),
  });

  const detail = detailQuery.data;

  const descriptionItems: DescriptionsProps["items"] = detail
    ? [
        { key: "inmate_no", label: "编号", children: <span className="mono">{detail.inmate.inmate_no}</span> },
        { key: "name", label: "姓名", children: detail.inmate.name },
        { key: "gender", label: "性别", children: genderLabel(detail.inmate.gender) },
        { key: "area", label: "监区", children: detail.inmate.area_name || "-" },
        { key: "room", label: "监室", children: joinRoom(detail.inmate.room, detail.inmate.bed) },
        { key: "crime", label: "罪名", children: detail.inmate.crime || "-" },
        { key: "sentence", label: "刑期", children: <span className="mono">{sentenceText(detail.inmate.sentence_start, detail.inmate.sentence_end)}</span> },
        { key: "risk", label: "风险等级", children: <RiskBadge level={detail.inmate.risk_level} /> },
        { key: "status", label: "状态", children: <Tag>{inmateStatusLabel(detail.inmate.status)}</Tag> },
        {
          key: "level",
          label: "最近等级",
          children: detail.inmate.last_level ? <LevelBadge level={detail.inmate.last_level} /> : <span className="muted">-</span>,
        },
        { key: "devices", label: "绑定设备", children: detail.inmate.devices.length + " 台" },
        { key: "messages", label: "消息总数", children: detail.inmate.message_count + " 条" },
        {
          key: "unread",
          label: "未读消息",
          children: detail.inmate.unread_count > 0 ? <span className="unread-count">{detail.inmate.unread_count}</span> : <span className="muted">0</span>,
        },
        { key: "last", label: "最近消息", children: <span className="mono muted">{formatTs(detail.inmate.last_message_at)}</span> },
      ]
    : [];

  const tabItems: TabsProps["items"] = detail
    ? [
        {
          key: "messages",
          label: "最近消息 (" + detail.recent_messages.length + ")",
          children: <MessageList messages={detail.recent_messages} />,
        },
        {
          key: "verdicts",
          label: "最近判断 (" + detail.recent_verdicts.length + ")",
          children:
            detail.recent_verdicts.length === 0 ? (
              <EmptyState text="暂无判断记录" />
            ) : (
              <div className="verdict-list">
                {detail.recent_verdicts.map((item) => (
                  <div className="verdict-item" key={item.clue_id}>
                    <div className="verdict-head">
                      <LevelBadge level={item.level as Level} />
                      <span className="message-time mono">{formatTs(item.ts)}</span>
                      {item.category_zh ? <span className="mini-chip">{item.category_zh}</span> : null}
                      <span className={"verdict-status" + (item.acked ? " verdict-acked" : "")}>{item.acked ? "已确认" : "待确认"}</span>
                    </div>
                    <div className="verdict-summary">{item.summary || item.category_zh || "无摘要"}</div>
                    {item.room ? <div className="verdict-meta">监室 {item.room}</div> : null}
                  </div>
                ))}
              </div>
            ),
        },
      ]
    : [];

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={780}
      title={
        <span>
          犯人详情
          {detail ? <span className="muted"> · {detail.inmate.name}（{detail.inmate.inmate_no}）</span> : null}
        </span>
      }
    >
      {detailQuery.isError ? (
        <ErrorAlert error={detailQuery.error} onRetry={() => detailQuery.refetch()} title="犯人详情加载失败" />
      ) : detailQuery.isLoading || !detail ? (
        <Skeleton active paragraph={{ rows: 8 }} />
      ) : (
        <div className="drawer-stack">
          <div className="drawer-hero">
            <div>
              <div className="drawer-hero-name">
                {detail.inmate.name}
                <span className="mono muted">{detail.inmate.inmate_no}</span>
              </div>
              <div className="drawer-hero-sub">
                {[detail.inmate.area_name, joinRoom(detail.inmate.room, detail.inmate.bed), detail.inmate.crime]
                  .filter(Boolean)
                  .join(" · ")}
              </div>
            </div>
            <span className="drawer-hero-tags">
              <RiskBadge level={detail.inmate.risk_level} />
              {detail.inmate.last_level ? <LevelBadge level={detail.inmate.last_level} compact /> : null}
            </span>
          </div>

          <div className="drawer-section">
            <div className="drawer-section-title">基本信息</div>
            <Descriptions bordered size="small" column={2} items={descriptionItems} />
          </div>

          <div className="drawer-section">
            <div className="drawer-section-title">
              绑定设备<span className="count">{detail.inmate.devices.length} 台</span>
            </div>
            <DeviceTable devices={detail.inmate.devices} size="small" compact emptyText="该犯人未绑定设备" />
          </div>

          <div className="drawer-section drawer-tabs">
            <Tabs items={tabItems} defaultActiveKey="messages" />
          </div>
        </div>
      )}
    </Drawer>
  );
}
