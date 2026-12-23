# 全栈健康检查（health_check.sh）

状态：已上线 | 更新：2026-12-02 | 适用：开发机 / 中心机 / 边缘机

## 1. 一句话

`scripts/health_check.sh` 一条命令检查 **网络 → 中心 → Portal(8501/8502) → 边缘 → 采集节点 → 端到端链路**，
输出 PASS/WARN/FAIL，有 FAIL 时退出码 1，可直接接监控/定时任务。

## 2. 用法

```bash
# 开发机：全量检查（依赖 ssh 到 xb(.142) / wscf(.156) 免密）
WSCF_CENTER=192.168.1.142 WSCF_EDGE=192.168.1.156 \
WSCF_SSH_CENTER=xb@192.168.1.142 WSCF_SSH_EDGE=wscf@192.168.1.156 \
WSCF_PORTAL_ADMIN=http://192.168.1.156:8501 WSCF_PORTAL_SCREEN=http://192.168.1.156:8502 \
  bash scripts/health_check.sh

# 只查 HTTP（不需要 ssh，任何能访问局域网的机器都能跑）
bash scripts/health_check.sh --no-ssh

# 在目标机本机跑（本机检查直接执行，不 ssh 自己；.156 上跑则中心 API 段需显式指向 .142）
bash scripts/health_check.sh --local

# 末尾额外输出 JSON（接监控用）
bash scripts/health_check.sh --json

# 额外注入一条无风险事件，验证 节点→边缘→中心 写入链路
bash scripts/health_check.sh --e2e
```

可用环境变量覆盖默认值（脚本内默认值可能仍是迁移前地址，建议按上例显式传）：

| 变量 | 迁移后取值 | 说明 |
|---|---|---|
| `WSCF_CENTER` | 192.168.1.142 | 判断机 IP（wscf-api + vLLM） |
| `WSCF_EDGE` | 192.168.1.156 | 边缘机 IP（与 PG/portal 同机） |
| `WSCF_NODE` | 192.168.1.100 | 采集节点 IP |
| `WSCF_PORTAL_ADMIN` | http://192.168.1.156:8501 | 后台地址（不再跟随 WSCF_CENTER） |
| `WSCF_PORTAL_SCREEN` | http://192.168.1.156:8502 | 大屏地址 |
| `WSCF_SSH_CENTER` | xb@192.168.1.142 | ssh 目标 |
| `WSCF_SSH_EDGE` | wscf@192.168.1.156 | ssh 目标 |
| `WSCF_POLICE_ID` / `WSCF_PASSWORD` | 900001 / 123456 | 登录检查用账号 |

## 3. 检查项（和你手写的演示命令对照）

| 你原来的步骤 | 脚本对应 | 额外补的 |
|---|---|---|
| `ping` 三台 | ✅ 网络连接 | 自动判定 FAIL，而不是靠眼睛 |
| `systemctl status vllm/wscf-api` | ✅ systemd 服务 | 只数 active 个数，输出一行结论 |
| `nvidia-smi` | ✅ GPU 显存 | 自动算占用率，≥97% 给 WARN |
| — | ✅ 中心磁盘 | /home 使用率 ≥90% WARN |
| — | ✅ 数据库版本 | schema 必须是 v6 |
| — | ✅ 模块就绪 | llm/asr/vector/db/edge 逐个 PASS/FAIL |
| — | ✅ 账号登录 | 实际调 `/v1/auth/login` 验证鉴权链 |
| 看板地址 | ✅ 看板 HTTP | 自动请求 200 |
| `systemctl status wscf-edge` | ✅ 边缘 systemd | 两个服务都检查 |
| — | ✅ KWS/AED 加载 | 从边缘日志确认模型加载过 |
| — | ✅ 边缘缓存/磁盘 | 缓存体积 + 磁盘占用 |
| 节点状态 | ✅ 节点 /status | 温度/内存/PSRAM/触发数/队列丢弃 |
| — | ✅ 节点最近上报 | 边缘日志里查该节点最近一条 INGEST |
| 看日志 | 脚本不替代 | 日志仍用 `journalctl` / `tail -f` |
| — | ✅ Portal 后台/大屏 | health、登录、6 模型状态、大屏 state/ETag |
| — | ✅ Portal systemd | admin/screen/ingest + postgresql 四个单元 |
| — | ✅ PostgreSQL | pg_isready 127.0.0.1:5432 |

## 4. 正常范围与判定

| 项 | 正常 | WARN | FAIL |
|---|---|---|---|
| ping | 通 | — | 不通 |
| API `/v1/health` | 200 且 ready=true | — | 无响应/未就绪 |
| 模块 | llm/asr/vector/db/edge 全 true | emotion false（不影响判级） | 其他模块 false |
| GPU 显存 | <97% | ≥97% | — |
| 中心磁盘 | <90% | ≥90% | — |
| 数据库 | user_version=6 | 其他版本 | — |
| 边缘服务 | 2 个 active | 中心机跑全量但无 edge ssh 时为 WARN | 非 active |
| 节点 Wi-Fi | 已连接 | — | 未连接 |
| 节点温度 | <75 °C | ≥75 °C | — |
| 节点内存 | heap > 50 KB | ≤50 KB | — |
| 节点队列 | up_dropped=0 | >0 | — |
| 节点最近上报 | 有记录 | 无记录（安静环境可能正常） | — |
| Portal 后台 health | ok=true 且 db=true | — | 无响应 / db=false |
| 模型状态 | 6/6 online | <6 online | — |
| 大屏 state | 200，inmates 数组存在 | 消息为空属正常（无录音） | 无响应 |
| Portal systemd | 4 单元 active | — | 任一非 active |
| PostgreSQL | pg_isready 成功 | — | 失败 |

## 5. 常见 FAIL 怎么处理

| 失败项 | 处理 |
|---|---|
| ping 采集节点 | 板子没上电 / 换网段 / USB 拔了；先 `curl http://192.168.1.100/status` |
| 节点 /status 无响应 | 同上；串口看 `[boot]`/`[wifi]`；必要时重新烧录 |
| API 可达性 | `ssh xb 'systemctl restart wscf-api'`，再看 `journalctl -u wscf-api -n 50` |
| 模块 llm 未就绪 | vLLM 还在启动或显存不足；`ssh xb 'journalctl -u vllm -n 50'` |
| 模块 vector 未就绪 | bge-m3 加载失败；看中心日志 |
| 账号登录失败 | 密码被改 / 服务未起；`psql "$WSCF_PORTAL_DSN" -c 'select police_id,role from core.users'` |
| 边缘 systemd 非 active | `ssh wscf@192.168.1.156 'journalctl -u wscf-edge -n 50'` |
| KWS/AED 未见加载 | 边缘刚启动还没写日志，或模型路径失效；看 `logs/edge-ingest.log` |
| Portal 8501 打不开 | `ssh wscf@192.168.1.156 "systemctl restart wscf-portal-admin"`；看 `~/wscf/logs/portal-admin.err.log` |
| 大屏 8502 打不开 | `ssh wscf@192.168.1.156 "systemctl restart wscf-portal-screen"`；看 `~/wscf/logs/portal-screen.err.log` |
| 模型状态 <6/6 | `curl -s http://192.168.1.156:8501/api/models/status?force=1`；对应服务未起或边缘不可达 |
| PostgreSQL 连不上 | `ssh wscf@192.168.1.156 "systemctl status postgresql"`；DSN 在 `~/wscf/config/portal.env`；详见 [portal.md](portal.md) |
| 大屏一直无消息 | 大屏只读 PG：需真实音频进流水线后由 ingest 写入；先查 `systemctl is-active wscf-portal-ingest` 与 `logs/portal-ingest.log` |

## 6. 采集节点状态怎么单独看

| 方式 | 命令 | 看什么 |
|---|---|---|
| HTTP 状态页 | `curl -s http://192.168.1.100/status` | 温度/信号/内存/触发数/队列 |
| 浏览器 | 打开 `http://192.168.1.100/` | 可读状态页（5 秒刷新） |
| 串口 | `PYTHONPATH=.tools/flash python3 -m serial.tools.miniterm /dev/ttyACM0 115200` | `[trig]`/`[http]`/`[stat]` |
| 边缘日志 | `ssh wscf@192.168.1.156 'cd ~/wscf && bash scripts/watch_node.sh 192.168.1.100'` | 是否收到上传 |
| 最近录音详情 | `ssh wscf@192.168.1.156 'cd ~/wscf && set -a && . ~/.config/wscf/edge.env && set +a && python3 scripts/board_clip_report.py -n 5'` | 时长/电平/KWS/AED |

## 7. 定时巡检（可选）

```bash
# crontab -e（开发机）：每 10 分钟体检一次，失败写日志
*/10 * * * * cd ~/Games/WSCF && bash scripts/health_check.sh --json >> /tmp/wscf_health.log 2>&1
```


## 9. SSH 登录（2026-11-29 修正）

默认 ssh 目标是 **`xb@192.168.1.142`（判断机）/ `wscf@192.168.1.156`（边缘+PG+portal）**。

| 场景 | 行为 |
|---|---|
| 已配免密 | 不提示，直接检查 |
| 密码登录（交互终端） | **ssh 自己提示**：分别提示中心机与边缘机，密码不经过脚本、不落盘 |
| 非交互 / 无人值守 | 设 `WSCF_SSH_PASS=xxx`，脚本用临时 askpass 传密码，退出即清理 |
| 没有 tty 且没设密码 | 打印 WARN 并跳过 ssh 相关检查，不会卡住 |

自定义目标：

```bash
# 用别名（如果你配了 ~/.ssh/config）
WSCF_SSH_CENTER=mycenter WSCF_SSH_EDGE=myedge bash scripts/health_check.sh
# 用别的账号
WSCF_SSH_CENTER=admin@192.168.1.142 WSCF_SSH_EDGE=admin@192.168.1.156 bash scripts/health_check.sh
```

连接复用：交互登录成功后建立 ControlMaster（600 秒），后续所有检查复用同一连接，不会再反复要密码。

> 安全：脚本不读取、不保存密码；ControlMaster socket 在 /tmp 临时目录，退出时删除。

## 8. 与 test_all.sh 的区别

| 脚本 | 用途 | 查什么 |
|---|---|---|
| `health_check.sh` | **运行时体检** | 机器/服务/节点是否活着、链路是否通 |
| `test_all.sh` | **代码回归** | 判级规则、API 契约、看板、鉴权是否正常 |

两个都要跑：体检看“活着没”，回归看“改坏了没”。
