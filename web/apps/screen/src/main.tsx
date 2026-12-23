import { THEME } from "@wscf/shared";
import { createRoot } from "react-dom/client";
import App from "./App";
import "./styles/tokens.css";
import "./styles.css";

// 把共享包的 THEME 注入 CSS 变量：全局样式与画中画窗口（复制 <html> 内联样式）共用同一套配色。
for (const [name, value] of Object.entries(THEME)) {
  document.documentElement.style.setProperty("--" + name, value);
}

const container = document.getElementById("root");
if (!container) throw new Error("找不到 #root 挂载点");

createRoot(container).render(<App />);
