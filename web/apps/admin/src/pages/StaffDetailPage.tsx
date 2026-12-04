import { Breadcrumb, Button, Collapse, Descriptions, Skeleton, Tag } from "antd";
import type { DescriptionsProps } from "antd";
import { ArrowLeftOutlined, ApartmentOutlined, IdcardOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useParams } from "react-router-dom";
import { formatTs } from "@wscf/shared";
import { PageHeader } from "../components/PageHeader";
import { ErrorAlert } from "../components/ErrorAlert";
import { EmptyState } from "../components/EmptyState";
import { AreaChips, PersonCell } from "../components/badges";
import { InmateTable } from "../components/InmateTable";
import { DeviceTable } from "../components/DeviceTable";
import { fetchStaffDetail } from "../lib/portal";
import { genderLabel, staffRoleLabel } from "../lib/labels";

export function StaffDetailPage() {
  const { id = "" } = useParams<{ id: string }>();
  const navigate = useNavigate();

  const staffQuery = useQuery({
    queryKey: ["staff", "detail", id],
    queryFn: ({ signal }) => fetchStaffDetail(id, signal),
    enabled: Boolean(id),
  });

  const detail = staffQuery.data;

  const breadcrumb = (
    <Breadcrumb
      className="page-breadcrumb"
      items={[
        { title: <Link to="/manage/staff">狱警管理</Link> },
        { title: detail ? detail.name : id || "详情" },
      ]}
    />
  );

  if (staffQuery.isError) {
    return (
      <div className="page-stack">
        {breadcrumb}
        <ErrorAlert error={staffQuery.error} onRetry={() => staffQuery.refetch()} title="狱警详情加载失败" />
      </div>
    );
  }

  if (staffQuery.isLoading || !detail) {
    return (
      <div className="page-stack">
        {breadcrumb}
        <div className="panel">
          <Skeleton active paragraph={{ rows: 6 }} />
        </div>
      </div>
    );
  }

  const baseItems: DescriptionsProps["items"] = [
    { key: "police_no", label: "警号", children: <span className="mono">{detail.police_no}</span> },
    { key: "name", label: "姓名", children: detail.name },
    { key: "gender", label: "性别", children: genderLabel(detail.gender) },
    { key: "rank", label: "警衔", children: detail.rank || "-" },
    { key: "role", label: "职务", children: staffRoleLabel(detail.role) },
    {
      key: "phone",
      label: "电话",
      children: detail.phone ? <span className="mono">{detail.phone}</span> : "-",
    },
    {
      key: "status",
      label: "在岗状态",
      children: detail.status === "active" || detail.status === "on_duty" ? (
        <Tag color="green">在岗</Tag>
      ) : (
        <Tag>{detail.status || "-"}</Tag>
      ),
    },
    { key: "joined_at", label: "入警时间", children: <span className="mono">{formatTs(detail.joined_at)}</span> },
    {
      key: "areas",
      label: "管理监区",
      children: <AreaChips areas={detail.areas} />,
    },
    { key: "inmate_count", label: "管理犯人", children: detail.inmate_count + " 人" },
    {
      key: "device_count",
      label: "管理设备",
      children: detail.device_count + " 台 · 在线 " + detail.online_device_count + " 台",
    },
    { key: "area_count", label: "监区数量", children: detail.areas.length + " 个" },
  ];

  const totalDevices = detail.areas.reduce((sum, area) => sum + area.inmates.reduce((inner, inmate) => inner + inmate.devices.length, 0), 0);
  const unboundDevices = detail.areas.reduce((sum, area) => sum + area.devices.length, 0);

  const collapseItems = detail.areas.map((area) => ({
    key: area.area_id,
    label: (
      <div className="collapse-label">
        <span className="collapse-title">
          <ApartmentOutlined className="collapse-icon" />
          {area.name}
          <span className="muted mono"> · {area.code}</span>
        </span>
        <span className="collapse-meta">
          <span className="mini-chip">犯人 {area.inmates.length}</span>
          <span className="mini-chip">设备 {area.inmates.reduce((sum, inmate) => sum + inmate.devices.length, 0) + area.devices.length}</span>
          <Link
            to={"/manage/areas/" + encodeURIComponent(area.area_id)}
            className="collapse-link"
            onClick={(event) => event.stopPropagation()}
          >
            监区详情 →
          </Link>
        </span>
      </div>
    ),
    children: (
      <div className="collapse-body">
        <InmateTable
          inmates={area.inmates}
          size="small"
          expandDevices
          emptyText="该监区暂无在押犯人"
        />
        {area.devices.length > 0 ? (
          <div className="expand-devices">
            <div className="expand-title">监区未绑定设备 · {area.devices.length}</div>
            <DeviceTable devices={area.devices} size="small" emptyText="暂无未绑定设备" />
          </div>
        ) : null}
      </div>
    ),
  }));

  return (
    <div className="page-stack">
      {breadcrumb}
      <PageHeader
        title={
          <span className="detail-title">
            <PersonCell name={detail.name} />
            <span className="muted mono detail-title-sub">{detail.police_no}</span>
          </span>
        }
        subtitle={
          <>
            <span>{staffRoleLabel(detail.role)}</span>
            <span>{detail.rank || "警衔未录入"}</span>
            <span>管理 {detail.areas.length} 个监区</span>
            <span>犯人 {detail.inmate_count} 人</span>
            <span>设备 {detail.device_count} 台（在线 {detail.online_device_count}）</span>
          </>
        }
        extra={
          <Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/manage/staff")}>
            返回列表
          </Button>
        }
      />

      <div className="panel">
        <div className="panel-head">
          <span className="panel-title">
            <IdcardOutlined /> 身份信息
          </span>
        </div>
        <Descriptions bordered size="middle" column={{ xs: 1, sm: 2, lg: 3 }} items={baseItems} />
      </div>

      <div className="panel">
        <div className="panel-head">
          <span className="panel-title">
            <ApartmentOutlined /> 管辖监区
            <span className="count">
              共 {detail.areas.length} 个监区 · 绑定设备 {totalDevices} 台{unboundDevices > 0 ? " · 未绑定 " + unboundDevices + " 台" : ""}
            </span>
          </span>
        </div>
        {detail.areas.length === 0 ? (
          <EmptyState text="该狱警暂未管理监区" />
        ) : (
          <Collapse
            className="area-collapse"
            defaultActiveKey={[detail.areas[0].area_id]}
            items={collapseItems}
          />
        )}
        <div className="hint-line">展开监区可查看犯人表，点击犯人行左侧箭头可展开其绑定设备，实现「狱警 → 监区 → 犯人 → 设备」逐级下钻。</div>
      </div>
    </div>
  );
}
