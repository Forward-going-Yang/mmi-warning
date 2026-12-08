import { Breadcrumb, Button, Descriptions, Skeleton, Tabs, Tag } from "antd";
import type { DescriptionsProps, TabsProps } from "antd";
import { ApartmentOutlined, ArrowLeftOutlined, HddOutlined, TeamOutlined, UserOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useParams } from "react-router-dom";
import { PageHeader } from "../components/PageHeader";
import { ErrorAlert } from "../components/ErrorAlert";
import { EmptyState } from "../components/EmptyState";
import { InmateTable } from "../components/InmateTable";
import { DeviceTable } from "../components/DeviceTable";
import { StaffTable } from "../components/StaffTable";
import { fetchAreaDetail } from "../lib/portal";

export function AreaDetailPage() {
  const { id = "" } = useParams<{ id: string }>();
  const navigate = useNavigate();

  const areaQuery = useQuery({
    queryKey: ["areas", "detail", id],
    queryFn: ({ signal }) => fetchAreaDetail(id, signal),
    enabled: Boolean(id),
  });

  const detail = areaQuery.data;

  const breadcrumb = (
    <Breadcrumb
      className="page-breadcrumb"
      items={[
        { title: <Link to="/manage/areas">监区管理</Link> },
        { title: detail ? detail.area.name : id || "详情" },
      ]}
    />
  );

  if (areaQuery.isError) {
    return (
      <div className="page-stack">
        {breadcrumb}
        <ErrorAlert error={areaQuery.error} onRetry={() => areaQuery.refetch()} title="监区详情加载失败" />
      </div>
    );
  }

  if (areaQuery.isLoading || !detail) {
    return (
      <div className="page-stack">
        {breadcrumb}
        <div className="panel">
          <Skeleton active paragraph={{ rows: 6 }} />
        </div>
      </div>
    );
  }

  const area = detail.area;
  const items: DescriptionsProps["items"] = [
    { key: "code", label: "监区编号", children: <span className="mono">{area.code}</span> },
    { key: "name", label: "监区名称", children: area.name },
    { key: "building", label: "楼栋", children: area.building || "-" },
    { key: "floor", label: "楼层", children: area.floor || "-" },
    { key: "capacity", label: "容量", children: area.capacity === null ? "-" : area.capacity + " 人" },
    { key: "inmates", label: "在押人员", children: area.inmate_count + " 人" },
    {
      key: "devices",
      label: "设备",
      children: area.device_count + " 台 · 在线 " + area.online_device_count + " 台",
    },
    { key: "staff", label: "民警", children: area.staff_count + " 人" },
    {
      key: "unread",
      label: "未读消息",
      children: area.unread_count > 0 ? <span className="unread-count">{area.unread_count}</span> : <span className="muted">0</span>,
    },
    {
      key: "l1",
      label: "L1 线索",
      children: area.l1_count > 0 ? <Tag color="red">L1 · {area.l1_count}</Tag> : <span className="muted">0</span>,
    },
    { key: "description", label: "描述", children: area.description || "-" },
  ];

  const tabItems: TabsProps["items"] = [
    {
      key: "inmates",
      label: (
        <span>
          <UserOutlined /> 罪犯 <span className="muted">({detail.inmates.length})</span>
        </span>
      ),
      children: (
        <InmateTable
          inmates={detail.inmates}
          size="small"
          showSentence
          expandDevices
          emptyText="该监区暂无在押人员"
        />
      ),
    },
    {
      key: "devices",
      label: (
        <span>
          <HddOutlined /> 设备 <span className="muted">({detail.devices.length})</span>
        </span>
      ),
      children: (
        <DeviceTable
          devices={detail.devices}
          size="small"
          showInmate
          emptyText="该监区暂无设备"
          onRowClick={(device) => navigate("/manage/devices?q=" + encodeURIComponent(device.device_sn))}
        />
      ),
    },
    {
      key: "staff",
      label: (
        <span>
          <TeamOutlined /> 民警 <span className="muted">({detail.staff.length})</span>
        </span>
      ),
      children: (
        <StaffTable
          staff={detail.staff}
          size="small"
          showAction
          emptyText="该监区暂无民警"
          onRowClick={(staff) => navigate("/manage/staff/" + encodeURIComponent(staff.staff_id))}
        />
      ),
    },
  ];

  return (
    <div className="page-stack">
      {breadcrumb}
      <PageHeader
        title={
          <span className="detail-title">
            <ApartmentOutlined className="detail-title-icon" />
            {area.name}
            <span className="muted mono detail-title-sub">{area.code}</span>
          </span>
        }
        subtitle={
          <>
            <span>{[area.building, area.floor].filter(Boolean).join(" · ") || "位置未录入"}</span>
            <span>在押 {area.inmate_count} / 容量 {area.capacity ?? "-"}</span>
            <span>设备 {area.device_count} 台（在线 {area.online_device_count}）</span>
            <span>民警 {area.staff_count} 人</span>
          </>
        }
        extra={
          <Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/manage/areas")}>
            返回列表
          </Button>
        }
      />

      <div className="panel">
        <div className="panel-head">
          <span className="panel-title">
            <ApartmentOutlined /> 监区概况
          </span>
          {detail.devices.length > 0 ? (
            <span className="panel-head-extra muted">设备在线率 {Math.round((area.online_device_count / Math.max(area.device_count, 1)) * 100)}%</span>
          ) : null}
        </div>
        <Descriptions bordered size="middle" column={{ xs: 1, sm: 2, lg: 3 }} items={items} />
      </div>

      <div className="panel tabs-panel">
        {detail.inmates.length === 0 && detail.staff.length === 0 && detail.devices.length === 0 ? (
          <EmptyState text="该监区暂无关联数据" />
        ) : (
          <Tabs items={tabItems} defaultActiveKey="inmates" />
        )}
      </div>
    </div>
  );
}
