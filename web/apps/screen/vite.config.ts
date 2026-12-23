import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

/** 本地演示代理目标：默认 .156 生产后端，可用 WSCF_API_TARGET 覆盖（如 .147 测试环境）。 */
function apiTarget(fallback: string): string {
  const env = (globalThis as { process?: { env?: Record<string, string | undefined> } }).process?.env;
  return env?.WSCF_API_TARGET || fallback;
}

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5174,
    host: "0.0.0.0",
    proxy: {
      // 本地演示：/api 代理到 .156 生产大屏后端（WSCF_API_TARGET 可覆盖）
      "/api": { target: apiTarget("http://192.168.1.156:8502"), changeOrigin: true },
    },
  },
  // 本地演示：静态产物 + /api 代理到 .156 生产后端（WSCF_API_TARGET 可覆盖）
  preview: {
    port: 8082,
    host: "0.0.0.0",
    strictPort: true,
    proxy: {
      "/api": {
        target: apiTarget("http://192.168.1.156:8502"),
        changeOrigin: true,
      },
    },
  },
  build: { outDir: "dist", emptyOutDir: true, chunkSizeWarningLimit: 2000 },
});
