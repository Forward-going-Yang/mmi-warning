import { THEME } from "@wscf/shared";
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
  type RefObject,
} from "react";
import { createPortal } from "react-dom";
import { IconClose, IconCollapse, IconExpand, IconPip } from "../components/icons";

/** 画中画形态：关闭 / Document PiP 独立窗口 / 页内可拖拽浮窗（降级）。 */
export type DockMode = "closed" | "doc" | "float";

interface DocumentPictureInPictureApi {
  requestWindow(options?: {
    width?: number;
    height?: number;
    disallowReturnToOpener?: boolean;
  }): Promise<Window>;
}

declare global {
  interface Window {
    /** Chrome 116+ Document Picture-in-Picture API。 */
    documentPictureInPicture?: DocumentPictureInPictureApi;
  }
}

/** 浏览器同一时刻只允许一个 Document PiP 窗口：后开的窗口关闭先开的。 */
let activeDocumentPip: { key: object; close: () => void } | null = null;

export interface PanelWindowApi {
  anchorRef: RefObject<HTMLElement>;
  dockMode: DockMode;
  /** Document PiP 窗口内的 React 挂载点。 */
  pipMount: HTMLElement | null;
  pipSupported: boolean;
  isFullscreen: boolean;
  /** 全屏该面板元素（再次点击退出）。 */
  toggleFullscreen: () => void;
  /** 画中画：优先 Document PiP，不支持/失败时降级为页内浮窗。 */
  togglePip: () => void;
  closeDock: () => void;
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(Math.max(value, min), max);
}

function readStyleSheet(sheet: CSSStyleSheet): string {
  return Array.from(sheet.cssRules)
    .map((rule) => rule.cssText)
    .join("\n");
}

/**
 * 把主页面样式复制进 PiP 窗口。
 * PiP 文档的 URL 是 about:blank，直接 clone <link> 会因相对路径/文档环境加载失败，
 * 因此优先把同源样式表的 CSS 规则内联成 <style>；跨域样式表才退回绝对 URL 的 <link>。
 */
function copyDocumentStyles(target: Window): void {
  const doc = target.document;
  const meta = doc.createElement("meta");
  meta.setAttribute("charset", "utf-8");
  doc.head.appendChild(meta);

  const chunks: string[] = [];
  const fallbackLinks: HTMLLinkElement[] = [];
  Array.from(document.styleSheets).forEach((sheet) => {
    try {
      chunks.push(readStyleSheet(sheet));
    } catch {
      const owner = sheet.ownerNode;
      if (owner instanceof HTMLLinkElement) fallbackLinks.push(owner);
    }
  });

  if (chunks.length > 0) {
    const style = doc.createElement("style");
    style.textContent = chunks.join("\n");
    doc.head.appendChild(style);
  }
  fallbackLinks.forEach((link) => {
    const clone = link.cloneNode(true) as HTMLLinkElement;
    clone.href = link.href;
    doc.head.appendChild(clone);
  });

  // 复制主题 CSS 变量（main.tsx 注入在 <html> 内联样式上）。
  doc.documentElement.style.cssText = document.documentElement.style.cssText;
  doc.body.className = document.body.className;
  doc.body.style.cssText = document.body.style.cssText;
  doc.documentElement.classList.add("pip-document");
  doc.body.classList.add("pip-body");

  // 兜底底色：即使样式尚未生效，也不出现白屏。
  doc.documentElement.style.background = THEME.bg;
  doc.body.style.background = THEME.bg;
  doc.body.style.color = THEME.text;
}

/**
 * 面板全屏 + 画中画能力。
 * Document PiP 降级路径：requestWindow 不存在或失败 → 页内 fixed 可拖拽浮窗。
 */
export function usePanelWindow(title: string, width: number, height: number): PanelWindowApi {
  const anchorRef = useRef<HTMLElement>(null);
  const keyRef = useRef<object>({});
  const pipWinRef = useRef<Window | null>(null);
  const [dockMode, setDockMode] = useState<DockMode>("closed");
  const [pipMount, setPipMount] = useState<HTMLElement | null>(null);
  const [isFullscreen, setIsFullscreen] = useState(false);

  const pipSupported = typeof window !== "undefined" && !!window.documentPictureInPicture;

  const closeDock = useCallback(() => {
    const win = pipWinRef.current;
    pipWinRef.current = null;
    setPipMount(null);
    setDockMode("closed");
    if (activeDocumentPip && activeDocumentPip.key === keyRef.current) {
      activeDocumentPip = null;
    }
    if (win) {
      try {
        win.close();
      } catch {
        /* 窗口可能已被用户关闭 */
      }
    }
  }, []);

  const openDock = useCallback(async () => {
    if (pipWinRef.current) return;
    const dpp = window.documentPictureInPicture;
    if (dpp?.requestWindow) {
      try {
        if (activeDocumentPip && activeDocumentPip.key !== keyRef.current) {
          activeDocumentPip.close();
        }
        const pipWindow = await dpp.requestWindow({
          width,
          height: Math.min(height, Math.max(560, Math.round(window.screen.availHeight * 0.94))),
        });
        pipWindow.document.title = title + " · 画中画";
        copyDocumentStyles(pipWindow);

        const mount = pipWindow.document.createElement("div");
        mount.className = "pip-mount";
        pipWindow.document.body.appendChild(mount);

        pipWinRef.current = pipWindow;
        const onPageHide = () => {
          if (pipWinRef.current === pipWindow) {
            pipWinRef.current = null;
            setPipMount(null);
            setDockMode("closed");
          }
          if (activeDocumentPip && activeDocumentPip.key === keyRef.current) {
            activeDocumentPip = null;
          }
        };
        pipWindow.addEventListener("pagehide", onPageHide);

        activeDocumentPip = { key: keyRef.current, close: closeDock };
        setPipMount(mount);
        setDockMode("doc");
        return;
      } catch (err) {
        console.warn("[panel] Document PiP 不可用，降级为页内浮窗：", err);
        if (activeDocumentPip && activeDocumentPip.key === keyRef.current) {
          activeDocumentPip = null;
        }
      }
    }
    setDockMode("float");
  }, [closeDock, height, title, width]);

  const togglePip = useCallback(() => {
    if (dockMode !== "closed") {
      closeDock();
      return;
    }
    void openDock();
  }, [closeDock, dockMode, openDock]);

  const toggleFullscreen = useCallback(() => {
    const element = anchorRef.current;
    if (!element) return;
    const run = async () => {
      try {
        if (document.fullscreenElement === element) {
          await document.exitFullscreen();
          return;
        }
        if (document.fullscreenElement) await document.exitFullscreen();
        await element.requestFullscreen();
      } catch (err) {
        console.warn("[panel] 全屏失败：", err);
      }
    };
    void run();
  }, []);

  useEffect(() => {
    const onChange = () => setIsFullscreen(!!anchorRef.current && document.fullscreenElement === anchorRef.current);
    document.addEventListener("fullscreenchange", onChange);
    return () => document.removeEventListener("fullscreenchange", onChange);
  }, []);

  // 组件卸载时关闭本面板打开的 PiP 窗口。
  useEffect(() => {
    return () => {
      const win = pipWinRef.current;
      pipWinRef.current = null;
      if (activeDocumentPip && activeDocumentPip.key === keyRef.current) {
        activeDocumentPip = null;
      }
      if (win) {
        try {
          win.close();
        } catch {
          /* noop */
        }
      }
    };
  }, []);

  return {
    anchorRef,
    dockMode,
    pipMount,
    pipSupported,
    isFullscreen,
    toggleFullscreen,
    togglePip,
    closeDock,
  };
}

interface PanelWindowButtonsProps {
  api: PanelWindowApi;
}

/** 面板右上角：全屏 / 画中画按钮。 */
export function PanelWindowButtons({ api }: PanelWindowButtonsProps) {
  const pipOpen = api.dockMode !== "closed";
  const pipTitle = pipOpen
    ? "关闭画中画"
    : api.pipSupported
      ? "画中画"
      : "画中画（当前浏览器不支持 Document PiP，将降级为页内浮窗）";

  return (
    <div className="panel-win-btns">
      <button
        type="button"
        className={"icon-btn" + (api.isFullscreen ? " active" : "")}
        title={api.isFullscreen ? "退出全屏" : "全屏展示"}
        aria-label={api.isFullscreen ? "退出全屏" : "全屏展示"}
        onClick={api.toggleFullscreen}
      >
        {api.isFullscreen ? <IconCollapse /> : <IconExpand />}
      </button>
      <button
        type="button"
        className={"icon-btn" + (pipOpen ? " active" : "")}
        title={pipTitle}
        aria-label={pipTitle}
        aria-pressed={pipOpen}
        onClick={api.togglePip}
      >
        {pipOpen ? <IconClose /> : <IconPip />}
      </button>
    </div>
  );
}

interface FloatingWindowProps {
  title: string;
  width: number;
  height: number;
  onClose: () => void;
  children: ReactNode;
}

/** 降级画中画：页内可拖拽浮窗（标题栏拖动，右上角关闭）。 */
function FloatingWindow({ title, width, height, onClose, children }: FloatingWindowProps) {
  const boxRef = useRef<HTMLDivElement>(null);
  const dragRef = useRef<{ pointerX: number; pointerY: number; originX: number; originY: number } | null>(null);
  const [position, setPosition] = useState<{ x: number; y: number } | null>(null);

  const onPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    const rect = boxRef.current?.getBoundingClientRect();
    if (!rect) return;
    dragRef.current = {
      pointerX: event.clientX,
      pointerY: event.clientY,
      originX: rect.left,
      originY: rect.top,
    };
    event.currentTarget.setPointerCapture(event.pointerId);
    event.preventDefault();
  };

  const onPointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    const box = boxRef.current;
    if (!drag || !box) return;
    const nextX = clamp(drag.originX + event.clientX - drag.pointerX, 8, Math.max(8, window.innerWidth - box.offsetWidth - 8));
    const nextY = clamp(drag.originY + event.clientY - drag.pointerY, 8, Math.max(8, window.innerHeight - box.offsetHeight - 8));
    setPosition({ x: nextX, y: nextY });
  };

  const stopDrag = () => {
    dragRef.current = null;
  };

  const style: CSSProperties = { width, height };
  if (position) {
    style.left = position.x;
    style.top = position.y;
    style.right = "auto";
  }

  return (
    <div className="float-window" ref={boxRef} style={style} role="dialog" aria-label={title + " 浮窗"}>
      <div
        className="float-head"
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={stopDrag}
        onPointerCancel={stopDrag}
        title="按住标题栏拖动浮窗"
      >
        <span className="float-drag" aria-hidden="true">
          ⁞⁞
        </span>
        <span className="float-title">{title}</span>
        <span className="float-tag">浮窗</span>
        <button
          type="button"
          className="icon-btn"
          title="关闭浮窗"
          aria-label="关闭浮窗"
          onClick={onClose}
          onPointerDown={(event) => event.stopPropagation()}
        >
          <IconClose />
        </button>
      </div>
      <div className="float-body">{children}</div>
    </div>
  );
}

interface PanelDockProps {
  api: PanelWindowApi;
  title: string;
  children: ReactNode;
  /** 降级浮窗默认尺寸。 */
  floatWidth?: number;
  floatHeight?: number;
}

/** 把面板内容渲染到 Document PiP 窗口 / 页内浮窗；关闭时自动恢复。 */
export function PanelDock({ api, title, children, floatWidth = 440, floatHeight = 700 }: PanelDockProps) {
  if (api.dockMode === "doc" && api.pipMount) {
    return createPortal(
      <div className="dock-root">
        <div className="dock-head">
          <span className="dock-title">{title}</span>
          <span className="dock-tag">画中画</span>
          <button
            type="button"
            className="icon-btn"
            title="关闭画中画"
            aria-label="关闭画中画"
            onClick={api.closeDock}
          >
            <IconClose />
          </button>
        </div>
        <div className="dock-body">{children}</div>
      </div>,
      api.pipMount,
    );
  }

  if (api.dockMode === "float") {
    return createPortal(
      <FloatingWindow title={title} width={floatWidth} height={floatHeight} onClose={api.closeDock}>
        {children}
      </FloatingWindow>,
      document.body,
    );
  }

  return null;
}
