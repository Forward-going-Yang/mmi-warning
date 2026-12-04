/** 面板操作按钮用的小图标（内联 SVG，不引入图标库）。 */

const base = {
  viewBox: "0 0 24 24",
  fill: "none",
  stroke: "currentColor",
  strokeWidth: 2,
  strokeLinecap: "round" as const,
  strokeLinejoin: "round" as const,
  "aria-hidden": true,
};

export function IconExpand() {
  return (
    <svg {...base}>
      <path d="M8 3H5a2 2 0 0 0-2 2v3" />
      <path d="M16 3h3a2 2 0 0 1 2 2v3" />
      <path d="M8 21H5a2 2 0 0 1-2-2v-3" />
      <path d="M16 21h3a2 2 0 0 0 2-2v-3" />
    </svg>
  );
}

export function IconCollapse() {
  return (
    <svg {...base}>
      <path d="M3 8h3a2 2 0 0 0 2-2V3" />
      <path d="M21 8h-3a2 2 0 0 1-2-2V3" />
      <path d="M3 16h3a2 2 0 0 1 2 2v3" />
      <path d="M21 16h-3a2 2 0 0 0-2 2v3" />
    </svg>
  );
}

export function IconPip() {
  return (
    <svg {...base}>
      <rect x="2.5" y="4.5" width="19" height="15" rx="2" />
      <rect x="12.5" y="12.5" width="7" height="5" rx="1" />
    </svg>
  );
}

export function IconClose() {
  return (
    <svg {...base}>
      <path d="M6 6l12 12" />
      <path d="M18 6L6 18" />
    </svg>
  );
}
