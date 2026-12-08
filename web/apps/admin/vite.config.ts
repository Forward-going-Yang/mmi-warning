import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

/** 多页入口的绝对路径（不依赖 cwd，pnpm --filter 从子目录调用也安全）。 */
function entry(name: string): string {
  return new URL(name, import.meta.url).pathname;
}

// 开发期 /api 代理到本地 portal 后端（默认 9000）；生产由 FastAPI 同源托管。
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    host: "0.0.0.0",
    proxy: {
      "/api": { target: "http://192.168.1.156:8501", changeOrigin: true },
    },
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
    chunkSizeWarningLimit: 2000,
    rollupOptions: {
      // 后台入口 index.html + 独立实时监控入口 monitor.html（部署为 8503 的 /）
      input: {
        main: entry("index.html"),
        monitor: entry("monitor.html"),
      },
    },
  },
});
