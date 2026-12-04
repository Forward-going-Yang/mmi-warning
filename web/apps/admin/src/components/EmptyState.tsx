import { Empty } from "antd";

export function EmptyState({ text = "暂无数据" }: { text?: string }) {
  return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={<span className="muted">{text}</span>} />;
}

export function emptyLocale(text?: string) {
  return { emptyText: <EmptyState text={text} /> };
}
