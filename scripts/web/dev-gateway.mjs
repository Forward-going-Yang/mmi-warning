#!/usr/bin/env node
// 开发机前端网关（零依赖）：静态托管三个 SPA + 同源反代 /api 到中心机 portal。
//
//   :8511  admin   -> static .deploy/web-dist/admin   /api -> 192.168.1.156:8501
//   :8512  screen  -> static .deploy/web-dist/screen  /api -> 192.168.1.156:8502
//   :8513  live    -> static .deploy/web-dist/live    /api -> 192.168.1.156:8501
//
// 用法：
//   node scripts/web/dev-gateway.mjs        # 前台
//   bash scripts/web/start-gateway.sh       # 后台（pidfile + 日志）
//   CENTER_HOST=192.168.1.156 node ...      # 换后端
//
// 为什么不用 nginx：开发机没有 root/nginx；这个脚本 0 依赖、可随时停。
// 换 nginx 时配置见 docs/frontend-handover.md 的等价片段。

import { createServer, request as httpRequest } from "node:http";
import { createReadStream, existsSync, statSync } from "node:fs";
import { extname, join, normalize, resolve } from "node:path";

const CENTER_HOST = process.env.CENTER_HOST || "192.168.1.156";
const ROOT = resolve(process.env.WEB_DIST || ".deploy/web-dist");

const APPS = [
  { name: "admin", port: Number(process.env.ADMIN_PORT || 8511), root: join(ROOT, "admin"), upstreamPort: 8501 },
  { name: "screen", port: Number(process.env.SCREEN_PORT || 8512), root: join(ROOT, "screen"), upstreamPort: 8502 },
  { name: "live", port: Number(process.env.LIVE_PORT || 8513), root: join(ROOT, "live"), upstreamPort: 8501 },
];

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".ico": "image/x-icon",
  ".woff": "font/woff",
  ".woff2": "font/woff2",
  ".map": "application/json",
  ".txt": "text/plain; charset=utf-8",
};

function log(...parts) {
  console.log(new Date().toISOString(), ...parts);
}

function safePath(root, urlPath) {
  const decoded = decodeURIComponent(urlPath.split("?")[0]);
  const resolved = resolve(join(root, normalize(decoded)));
  if (resolved !== root && !resolved.startsWith(root + "/")) return null;
  return resolved;
}

function serveStatic(app, req, res) {
  const candidate = safePath(app.root, req.url || "/");
  if (!candidate) {
    res.writeHead(400, { "Content-Type": "text/plain" });
    res.end("bad path");
    return;
  }
  let file = candidate;
  let isAsset = false;
  if (!existsSync(file) || !statSync(file).isFile()) {
    file = join(app.root, "index.html"); // SPA fallback
  } else {
    isAsset = file.includes("/assets/") || file.includes("\\assets\\");
  }
  if (!existsSync(file)) {
    res.writeHead(404, { "Content-Type": "text/plain" });
    res.end("not found");
    return;
  }
  const headers = {
    "Content-Type": MIME[extname(file).toLowerCase()] || "application/octet-stream",
    "Cache-Control": isAsset ? "public, max-age=31536000, immutable" : "no-cache",
  };
  res.writeHead(200, headers);
  createReadStream(file).pipe(res);
}

function proxy(app, req, res) {
  const upstream = httpRequest(
    { host: CENTER_HOST, port: app.upstreamPort, method: req.method, path: req.url || "/api", headers: { ...req.headers, host: CENTER_HOST } },
    (up) => {
      res.writeHead(up.statusCode || 502, up.headers);
      up.pipe(res);
    }
  );
  upstream.setTimeout(120000, () => {
    upstream.destroy();
    if (!res.headersSent) {
      res.writeHead(504, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: { code: "E_GATEWAY_TIMEOUT", message: "上游超时" } }));
    }
  });
  upstream.on("error", (err) => {
    log(app.name, "proxy error", err.code || err.message);
    if (!res.headersSent) {
      res.writeHead(502, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: { code: "E_UPSTREAM", message: "中心机不可达：" + (err.code || err.message) } }));
    }
  });
  req.pipe(upstream);
}

for (const app of APPS) {
  const server = createServer((req, res) => {
    const started = Date.now();
    const url = req.url || "/";
    const isApi = url.startsWith("/api");
    res.on("finish", () => log(app.name, req.method, url.slice(0, 80), res.statusCode, Date.now() - started + "ms"));
    if (isApi) proxy(app, req, res);
    else serveStatic(app, req, res);
  });
  server.listen(app.port, "0.0.0.0", () => {
    log(app.name, "listening :" + app.port, "root=" + app.root, "api->", CENTER_HOST + ":" + app.upstreamPort);
  });
}
