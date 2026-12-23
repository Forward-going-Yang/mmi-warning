# F-001 现场 SOP：8501 模型真实上线控制

> 适用：`.156:8501` 后台「模型上线状态」页（React admin）。三个组：`m7b`=.142 大模型；`mcpu`=.142 ASR/情绪/向量；`medge`=.156 边缘 KWS/AED。  
> 原则：**按钮默认隐藏**（解锁只控制显隐，不改变权限）；**真实启停靠 sudoers 放行 6 个脚本**；顺序与等待必须遵守。  
> 相关脚本：`scripts/portal/modelctl_install_sudoers.sh`、`modelctl_unlock.sh`、`deploy_model_control.sh`、`verify_model_control.sh`。

## 0. 现场话术（一句）

「模型页现在是真实启停：先解锁，按 01→02/03/04→05/06 顺序上线，等状态变绿再做下一步；失败看卡片尾行和终端；需要时一键回滚，sudoers、前端产物、后端代码都有备份。」

## 1. 前置检查（只读，无需授权）

```bash
curl -s http://192.168.1.156:8501/api/health          # 期望 {"ok":true,...}，在 .156 本机可用 127.0.0.1
curl -s http://192.168.1.142:8000/v1/models          # 01 大模型 vLLM
curl -s http://192.168.1.142:8080/v1/health          # 02/03/04 中心 CPU 三件套
curl -s http://192.168.1.156:8765/health             # 05/06 边缘 KWS/AED
bash scripts/portal/verify_model_control.sh          # 只读验收：登录 + groups 断言 + 6 卡状态
```

- 浏览器打开 `http://192.168.1.156:8501` → 模型上线状态页；默认（未解锁）不应看到任何控制按钮。
- 只读验收在开发机跑时加地址：`WSCF_ADMIN_URL=http://192.168.1.156:8501 bash scripts/portal/verify_model_control.sh`。

## 2. 权限安装（**需授权 + root**，两台各一次）

把 `modelctl_install_sudoers.sh` 拷到目标机后执行（目标机仓库 `~/wscf` 已同步时可直接用仓库内路径）：

```bash
# .142 判断机（root）
sudo bash scripts/portal/modelctl_install_sudoers.sh xb
# .156 中心机（root）
sudo bash scripts/portal/modelctl_install_sudoers.sh node
# 首次建议先看内容（普通用户即可）：
bash scripts/portal/modelctl_install_sudoers.sh xb --dry-run
```

脚本行为：只放行 `/usr/local/bin/{m7b,m7b-down,mcpu,mcpu-down}`（xb）与 `{medge,medge-down}`（node）；`visudo -c -f` 先校验，旧文件 `cp -a` 备份为 `.bak-时间戳`，`install -m 0440`；内容相同自动跳过（幂等）；**不含任何口令**。

验证（root）：`sudo -l -U xb | grep /usr/local/bin/`、`sudo -l -U wscf | grep /usr/local/bin/`；业务侧应能 `sudo -n -l /usr/local/bin/m7b` 不带口令列出。未装/失效时按钮点击会报 `sudo: a password is required`。

## 3. 解锁 / 上锁（现场主路径：Vite dev + 改源码常量；flag 文件只作兜底）

### 3.1 现场主路径（HMR，约 1 秒、不刷新页面，2026-12-14 21:00 用户已定 A 方案）

演示机（可访问 .156 的机器）起 Vite dev：

```bash
cd /path/to/WSCF
pnpm -C web/apps/admin dev          # Vite 5173，/api 代理到 http://192.168.1.156:8501
# 浏览器打开 http://<演示机IP>:5173/ → 登录 → 「模型上线状态」页
```

解锁/上锁：直接编辑 `web/apps/admin/src/lib/featureFlags.ts` 的开关并保存：

```ts
export const LIVE_CONTROL_ENABLED = false;  // 现场改成 true → HMR 约 1 秒内按钮出现；改回 false → 按钮消失
```

- **不刷新页面**，Vite HMR 生效；解锁 HUD/上膛动画只在 false→true 时播一次（sessionStorage 防刷新重播）。
- 页面初始为锁定态且**全红**（不自动探测点亮），符合演示流程「手动全开 → 手动全关 → 改代码解锁 → 一键上线」。

**验证 HMR 生效（彩排必做）**：

1. 打开页面，确认 6 卡全红、无控制按钮、右上角只有「刷新状态」；
2. 把 `LIVE_CONTROL_ENABLED` 改 false→true 保存；
3. 看 Vite 终端应打印 `hmr update ...featureFlags.ts`；浏览器 Network 不应重新加载 `index.html`；1 秒内 6 张卡按钮出现，HUD 只播一次；
4. 刷新页面：按钮仍在（源码常量 true），但不再播 HUD（防重播）；
5. 改回 false：1 秒内按钮消失；如需再演示动画，先改 false+刷新，再改 true。

### 3.2 兜底路径（生产构建 8501 / HMR 不可用时，普通用户 `wscf`）

```bash
cd /home/wscf/wscf
bash scripts/portal/modelctl_unlock.sh unlock     # = echo 1 > config/live_control.on
bash scripts/portal/modelctl_unlock.sh status     # 查看文件状态
bash scripts/portal/modelctl_unlock.sh lock       # = rm -f config/live_control.on
```

- 后端 flag 文件保留：页面每 2 秒轮询，无需刷新；运行中 job 不受上锁影响。
- 接口校验（可选，需 token）：`WSCF_TOKEN='<token>' bash scripts/portal/modelctl_unlock.sh --check`；无 token 时脚本会打印登录拿 token 的方法（不内置口令）。

## 4. 正确上线顺序与预期耗时

| 顺序 | 卡片 | 组 | 执行位置 | 启动命令 | 预期耗时 | 后端超时 | 就绪判据 |
|---|---|---|---|---|---|---|---|
| 1 | 01 大模型 | `m7b` | xb .142 | `m7b` | **约 25s** | 200s | `.142:8000/v1/models` |
| 2 | 02/03/04 | `mcpu` | xb .142 | `mcpu`（三卡联动） | **约 1s** | 140s | `.142:8080/v1/health` 的 `flags.asr/emotion/vector` |
| 3 | 05/06 | `medge` | node .156 | `medge`（两卡联动） | **约 2s** | 110s | `.156:8765/health` |

1. 解锁后，等 01 卡片出现「⚡上线」→ 点击 → 等 01 变绿（约 25s，别连点）。
2. 01 绿后再点 02/03/04 任意一张（三张一起进 loading，约 1s）。**01 没起时 `mcpu` 必然失败**（依赖 :8000）。
3. 最后点 05/06 任意一张（两张联动，约 2s）。
4. 关闭顺序反过来：05/06 → 02/03/04 → 01；关闭调现成 `-down` 脚本。
5. 解锁后还有「一键上线」：按 `m7b → mcpu → medge` 串行，任一失败即停；「一键全关」按 `medge → mcpu → m7b` 顺序，两者互斥。
6. `up` 失败会自动重试一次（等 2 秒）；卡片与终端会标「第 2 次尝试」，两次输出都保留，仍失败才置失败。`down` 不重试。

> 组状态以 `/api/models/status` 真实探测为准，不看 job 返回值；同组重复点击只会有一个 job。

## 5. 失败兜底

1. **先看卡片**：失败卡片 detail 区显示脚本真实 `output_tail` 最后 5 行；点终端抽屉看完整输出，不要凭猜测。
2. **查依赖（只读）**：
   - `curl -s http://192.168.1.142:8000/v1/models`（01 大模型）
   - `curl -s http://192.168.1.142:8080/v1/health`（02/03/04）
   - `curl -s http://192.168.1.156:8765/health`（05/06）
3. **8000 未起时 `mcpu` 必失败**：先排查/上线 01，再重试 mcpu。
4. `sudo: a password is required` → sudoers 未装或失效，按 §2 重装（改 sudoers 需授权）。
5. `Connection refused` / 依赖不可达 → 对应服务未起；按 §4 顺序重试，不要跳步。
6. `[timeout Ns]` → 等该组 job 结束再重试一次；仍失败按第 2 条查依赖，不要反复连点。
7. 失败时**不要刷新掩盖、不要伪造成功**；手工日志：`.156:~/wscf/logs/portal-admin.log`、`journalctl -u wscf-portal-admin`。

## 6. 回滚

| 变更 | 回滚方式 | 权限 |
|---|---|---|
| sudoers | `sudo bash modelctl_install_sudoers.sh xb --uninstall`（node 同理）；脚本会先备份再删 | root + 授权 |
| 前端 dist / 4 个后端 py | 开发机执行 `bash scripts/portal/deploy_model_control.sh --rollback <备份目录>`；备份在 `/home/wscf/wscf/.deploy_backup/modelctl-<时间戳>/`（含 `manifest.txt`） | 变更授权 |
| portal 进程 | 部署脚本用 kill uvicorn（systemd `Restart=always`，约 3s 拉起）；手工：`sudo systemctl restart wscf-portal-admin`（需 wscf sudo 口令） | 视方式 |
| 解锁 flag | `bash scripts/portal/modelctl_unlock.sh lock` | 普通用户 |

回滚后必做：`curl -s http://127.0.0.1:8501/api/health` + `bash scripts/portal/verify_model_control.sh`；sudoers 卸载后 F-001 按钮会报 sudo 口令错误，属预期。

## 7. 验证命令

```bash
# 只读验收（默认 127.0.0.1:8501；开发机加 WSCF_ADMIN_URL）
bash scripts/portal/verify_model_control.sh
# 真机启停（需授权；按当前状态自动 up/down，也可 --action up|down 指定；会打印醒目警告并轮询 job）
bash scripts/portal/verify_model_control.sh --live m7b
# 解锁接口校验（需 WSCF_TOKEN；未设置时脚本提示如何登录拿 token）
WSCF_TOKEN='<token>' bash scripts/portal/modelctl_unlock.sh --check
# 部署后冒烟（.156 本机）
bash scripts/portal/smoke_test.sh 127.0.0.1
```

## 8. 部署（开发机 → .156，`deploy_model_control.sh`）

- 本开发机 OpenSSH 未配 key，脚本用 `.venv-portal/bin/python` 调 **paramiko** 传输，不依赖 ssh/scp/rsync 免密；SSH 口令只从 `NODE_PASSWORD` 读，sudo 口令只从 `NODE_SUDO_PASSWORD` 读，不写死、不回显。
- 流程：`--build` 构建 admin → 远端备份 4 py + `web-dist/admin` → SFTP 上传 py + tar 流上传 dist → kill uvicorn（systemd 拉起）→ `/api/health` 与登录后 `/api/models/status` 断言 `groups` → 任一步失败自动回滚。
- 命令：

```bash
bash scripts/portal/deploy_model_control.sh --dry-run                  # 只打印动作，不连接
NODE_PASSWORD='***' bash scripts/portal/deploy_model_control.sh --build
NODE_PASSWORD='***' bash scripts/portal/deploy_model_control.sh --rollback modelctl-20261214-213000
```

- 登录自检默认沿用仓库 demo 账号（`POLICE_ID`/`PASSWORD` 可覆盖）；生产部署请显式覆盖。

## 9. 授权 / 权限边界（现场先对齐）

| 操作 | 权限 | 是否需要事先授权 |
|---|---|---|
| 解锁/上锁、只读验收、看日志 | 普通用户 `wscf` | 否 |
| 安装/卸载 sudoers | root（两台） | **是**（改权限） |
| 部署/回滚/重启 portal | wscf + SSH/sudo 口令 | **是**（改生产代码/服务） |
| `--live` 真启停模型 | 登录态 + sudoers | **是**（会真实断服/起服） |

> 任何口令只从环境变量或现场输入读取，不写进仓库、不写进日志、不回显。
