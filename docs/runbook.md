# 运维手册（runbook）

状态：已交付 | 版本：1.1 | 更新：2026-11-25 | 责任人：运维组

相关文档：[server-baseline.md](server-baseline.md)（服务器现在是什么样）· [deployment.md](deployment.md)（首次怎么装）· [adr/0001-llm-model-and-runtime.md](adr/0001-llm-model-and-runtime.md)（显存参数为什么这么定）· [usage.md](usage.md)（日常怎么用）

本文件只回答三件事：**服务怎么起、出问题怎么查、已知坑怎么躲**。安装步骤、主机与安全基线、参数推导过程一律不在此重复，按上面链接跳转。

## 0. 执行前提

1. 命令分两台执行：**判断机 xb** `ssh xb@192.168.1.142`（wscf-api + vLLM）；**中心机 wscf-node** `ssh wscf@192.168.1.156`（PostgreSQL + portal + 边缘）。两机都只允许 192.168.1.0/24 网段（server-baseline.md §3、§4.2）。
2. 标 `[sudo]` 的命令需要对应机器的密码（`xb` / `wscf`）。交付时临时免密已删除，**现在没有免密 sudo**；没有密码时只能做只读排查。
3. 未标 `[sudo]` 的命令用普通用户直接执行。

无 sudo 也能做的只读命令：`systemctl status|is-active|is-enabled|show`、`journalctl -u <unit>`、`ss -lnt`、`nvidia-smi`、`curl http://127.0.0.1:8000/...`、`nmcli connection show`、`cat /etc/ufw/ufw.conf`、`cat /etc/ufw/user.rules`。

必须 sudo 的命令：`systemctl start|stop|restart|enable`、`ufw ...`、`fail2ban-client`、`nmcli connection up|modify`、`pacman`。

> 密码连续输错会进 journal 并可能触发 fail2ban（只盯 SSH，不盯 sudo），但排障时不要靠反复试密码；一次输对。

## 1. 服务清单、端口与启动顺序

### 1.1 单元与端口（迁移后）

| 单元 / 进程 | 机器 | 作用 | 监听 | 状态 |
|---|---|---|---|---|
| NetworkManager / sshd / ufw / fail2ban | 两台 | 网络、登录、防火墙 | 22 | active / enabled |
| vllm.service | .142 | LLM 推理（OpenAI 兼容） | 8000（仅内网） | active / enabled |
| wscf-api.service | .142 | 判级流水线 + REST/SSE | 0.0.0.0:8080 | active / enabled |
| postgresql.service | .156 | 唯一数据库 | 127.0.0.1:5432 | active / enabled |
| wscf-portal-admin / screen | .156 | portal 后台 / 大屏 | 8501 / 8502 | active / enabled |
| wscf-portal-ingest | .156 | SQLite（过渡）→ PG 同步 | - | active / enabled |
| wscf-edge / wscf-edge-ingest | .156 | 边缘识别 / 节点音频接入 | 8765 | active / enabled |
| wscf-console（旧 Streamlit） | - | 已停用 | - | disabled |

监听端口随时在变，判定一律用当次 `ss -lnt` 的结果，不要凭上一次的印象。

### 1.2 启动顺序与依赖

```
.142：NetworkManager → vllm → wscf-api :8080（启动即连 llm.base_url）
.156：NetworkManager → postgresql → portal-admin/screen/ingest :8501/8502
                        └─> wscf-edge / wscf-edge-ingest :8765
```

- 顺序不能颠倒：vllm 未就绪时 `/v1/health` 里 `llm` 为 false，研判接口返回 `E_MODEL_NOT_READY`（503，见 api-contract.md §6）。
- 只重启单个服务用 §2.2，不要整机 reboot。

### 1.3 开机自启原理

`systemctl enable` 不写配置，只在 target 的 wants 目录建符号链接。实测：

```bash
$ systemctl get-default
multi-user.target
$ ls /etc/systemd/system/multi-user.target.wants/
NetworkManager.service  fail2ban.service  remote-fs.target  sshd.service  ufw.service  vllm.service
```

开机后 systemd 拉起这个目录里的单元。`vllm.service` 自带 `Restart=on-failure` / `RestartSec=10`，进程崩溃后 10 秒自拉起，但 `systemctl stop` 之后**不会**自拉起。

`systemd-timesyncd` 不在 wants 目录是正常的：它挂 `WantedBy=sysinit.target`。

**这 6 个单元的 factory preset 全是 `disabled`**（`systemctl status` 里的 `preset: disabled`），能自启完全依赖上面这些人为 enable。做 `systemctl preset`、升级 systemd、重装系统后必须复核：

```bash
systemctl is-enabled vllm ufw fail2ban sshd NetworkManager   # 全部 enabled
systemctl is-enabled systemd-timesyncd                       # enabled
```

### 1.4 启动耗时

| 场景 | 耗时 | 判断依据 |
|---|---|---|
| vllm 冷启动（首次加载权重） | 约 30 秒 | `/v1/models` 返回 JSON |
| vllm 热启动（restart 后） | 约 10 秒 | 同上 |
| wscf-api | 秒级 | `/v1/health` 返回 |
| portal（admin/screen） | 秒级 | 8501/8502 可打开 |
| wscf-edge | 约 20 秒开始产出 | edge 日志出现识别记录 |

判断服务"起没起来"的唯一标准是接口能返回，不是 `systemctl status` 显示 active（vllm 在加载期就已是 active）。

## 2. 常用操作

### 2.1 看状态

```bash
# .142 判断机
systemctl status vllm wscf-api --no-pager
systemctl is-active vllm wscf-api
nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader
curl -s http://127.0.0.1:8000/v1/models
curl -s http://127.0.0.1:8080/v1/health

# .156 中心机
systemctl status postgresql wscf-portal-admin wscf-portal-screen wscf-portal-ingest wscf-edge wscf-edge-ingest --no-pager
systemctl --failed --no-legend              # 期望为空
curl -s http://127.0.0.1:8501/api/health
```

### 2.2 重启单个服务

```bash
# [sudo] 重启推理服务：期间 10~30 秒内研判请求全部失败
sudo systemctl restart vllm
sleep 12 && curl -s http://127.0.0.1:8000/v1/models

# [sudo] 改过 unit 文件（ExecStart 等）后必须先 reload，否则 restart 仍跑旧参数
sudo systemctl daemon-reload

# [sudo] 防火墙：日常不要 restart，用 ufw 自身命令（见 §6.3）
sudo systemctl restart ufw

# [sudo] fail2ban：一般只 reload 配置
sudo systemctl restart fail2ban
```

单服务故障不要用 reboot 处理：单服务 30 秒能恢复，整机重启 1 分钟以上还会打断演示。

### 2.3 日志在哪看

| 对象 | 命令 | 关注关键字 |
|---|---|---|
| vllm | `journalctl -u vllm -n 100 --no-pager`（`-f` 跟随） | `KV cache`、`FlashInfer`、`AttentionBackend`、`Uvicorn running` |
| ufw | `journalctl -u ufw -b --no-pager` | 每次开机应有 `Finished CLI Netfilter Manager` |
| fail2ban | `journalctl -u fail2ban -n 50 --no-pager` | `Jail 'sshd' started` |
| sshd | `journalctl -u sshd -n 50 --no-pager` | `Accepted password`、`Connection closed` |
| 内核/驱动 | `journalctl -k -b -p err --no-pager` | `NVRM`、`Xid` |
| wscf-api（.142） | `journalctl -u wscf-api -n 100`；也可 `tail -f ~/wscf/logs/api.log` | `E_MODEL_NOT_READY`、`Traceback` |
| portal / PG / edge（.156） | `journalctl -u wscf-portal-admin -u wscf-portal-screen -u wscf-portal-ingest -u wscf-edge -u wscf-edge-ingest -n 100`；日志在 `~/wscf/logs/` | `Traceback`、`EGRESS`、识别加载失败 |

实测普通用户 `xb` 可以读 system journal（`journalctl -u vllm` 正常输出）；若个别单元提示权限不足，加 sudo。`fail2ban-client` 必须 sudo（socket 权限，见 §5.4）。

### 2.4 日常巡检（1 分钟）

```bash
# .142
systemctl is-active vllm wscf-api ufw fail2ban sshd
curl -s http://127.0.0.1:8000/v1/models | head -c 120
curl -s http://127.0.0.1:8080/v1/health | head -c 120
nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader

# .156
systemctl is-active postgresql wscf-portal-admin wscf-portal-screen wscf-portal-ingest wscf-edge wscf-edge-ingest
systemctl --failed --no-legend
df -h / | tail -1
```

通过标准对齐 verification.md §2.5 的 B-01 ~ B-08。

## 3. 已知坑（逐条：现象 / 原因 / 判断 / 处理 / 预防）

### 3.1 系统 Python 3.14 + PEP 668，pip / ensurepip 用不了

**现象**

- `python3 -m pip install <pkg>` 直接报 `error: externally-managed-environment ... hint: See PEP 668`。
- 退一步建 venv 再装：`ERROR: Can not perform a '--user' install. User site-packages are not visible in this virtualenv.` —— 看起来像"pip 彻底坏了"。
- `python3 -m ensurepip --version` 能报出版本（pip 26.2.2），但由它引导的 pip 装东西时，系统层撞 PEP 668、venv 内撞 `user=true`，三条路（系统 pip / ensurepip / venv pip）全部装不上，故障现象就是"pip 全废"。
- 想补 `python312` 系统包：`pacman -Ss '^python312$'` 无结果，AUR 又拉不动（§3.8）。

**原因**

1. Arch 系统 Python 是 3.14.10，带 `/usr/lib/python3.14/EXTERNALLY-MANAGED`，PEP 668 禁止写入系统 site-packages。
2. `~/.config/pip/pip.conf` 里有 `[install] user = true`，venv 内 pip 与它互斥，会拒绝执行。这是"pip 全废"的第二层原因，常被误判成 PEP 668 没解开。
3. 官方仓库没有 python312 包，AUR 与 GitHub 都不可达，无法用系统源补一个 3.12。

**判断**

```bash
python3 -V                                    # Python 3.14.10
ls -l /usr/lib/python3.14/EXTERNALLY-MANAGED  # 存在即被锁
python3 -m pip install --dry-run six          # 复现 externally-managed 报错
pacman -Ss '^python312$'                      # 空
cat ~/.config/pip/pip.conf                    # 看 [install] user = true
```

**处理**

- 不要修系统 pip：不用 `--break-system-packages`，不用 `pacman -U` 硬灌包，不改 `EXTERNALLY-MANAGED`。
- 用已在位的独立发行版：解释器 `/home/xb/.local/share/python312/bin/python3.12`，venv `/home/xb/wscf/.venv`。
- venv 内装包只有两种正确姿势：

```bash
# A. uv（推荐，不受 pip.conf 的 user=true 影响）
~/.local/bin/uv pip install --python ~/wscf/.venv/bin/python <pkg>

# B. venv 内 pip，显式关掉 --user
PIP_USER=0 ~/wscf/.venv/bin/pip install <pkg>
```

- 跑任何脚本都写绝对解释器 `~/wscf/.venv/bin/python`，不要写 `python3`（那是系统 3.14）。

**预防**

- 脚本、文档、定时任务里不出现裸 `pip install` / `python3 xxx`。
- 新机器按 deployment.md §2.1 的"镜像取 python-build-standalone → 建 venv → uv 装依赖"流程，别碰系统 Python。
- 唯一安装入口是 `~/wscf/install.sh`（内部只用 uv）。

### 3.2 GitHub 不可达 → Release 走 USTC 镜像

**现象**：`git clone https://github.com/...` 长时间无输出后失败；`curl https://github.com/` 15 秒超时（HTTP code 000）；`raw.githubusercontent.com` 立即失败。但 pip/pacman/ModelScope 都正常，容易误判成"整网坏了"。

**原因**：到 `github.com` 与 `raw.githubusercontent.com` 的链路不可用，不是 DNS 问题。

**判断**

```bash
curl -sS -m 8 -o /dev/null -w 'github:%{http_code} %{time_total}s\n' https://github.com/
curl -sS -m 8 -o /dev/null -w 'raw:%{http_code} %{time_total}s\n' https://raw.githubusercontent.com/astral-sh/python-build-standalone/main/README.md
curl -sS -m 8 -o /dev/null -w 'mirror:%{http_code} %{time_total}s\n' https://mirrors.ustc.edu.cn/github-release/
```

实测：github `000/超时`，raw `000`（快速失败），mirror `200 / 0.3~0.4s`。

**处理**：Release 下载一律改镜像域名，路径去掉 `/releases/download/`：

```
https://github.com/<org>/<repo>/releases/download/<tag>/<asset>
  -> https://mirrors.ustc.edu.cn/github-release/<org>/<repo>/<tag>/<asset>
```

python-build-standalone 的实际下载命令见 deployment.md §2.1，照抄即可用（已验证 200）。下载后核对文件大小/校验值再用。

**预防**：脚本里直接写镜像 URL；不要把 `git clone` 当成安装手段，需要源码就用 pip 包或镜像中的 tar。

### 3.3 hf-mirror 被限速 → 大模型一律走 ModelScope

**现象**：`HF_ENDPOINT=https://hf-mirror.com` 下载 5.2GB 权重，速率只有几十到几百 KB/s（实测小文件 104 B/s），几小时跑不完或中途断。

**原因**：hf-mirror.com 对本机限速，与模型大小、`HF_HUB_ENABLE_HF_TRANSFER` 设置无关，调参无效。

**判断**

```bash
curl -sS -m 20 -o /dev/null -w 'hf:%{speed_download} B/s code=%{http_code}\n' -L \
  https://hf-mirror.com/Qwen/Qwen2.5-7B-Instruct-AWQ/resolve/main/config.json
```

**处理**：模型下载统一走 ModelScope（`modelscope` 已装在 venv）。实测（`~/wscf/model-dl-ms.log`）：平均约 9 MB/s，4.00GB 分片用 8 分 17 秒，整个目录 13 个文件 8 分 19 秒完成；同一时刻 hf-mirror 只有 104 B/s。

```bash
export MODELSCOPE_CACHE=$HOME/wscf/.cache/modelscope
~/wscf/.venv/bin/modelscope download --model Qwen/Qwen2.5-7B-Instruct-AWQ \
  --local_dir $HOME/wscf/models/qwen2.5-7b-instruct-awq
```

历史下载命令与进度在 `~/wscf/model-dl-ms.log`（823KB，可查当时的实际命令）。下载完成后核对：

```bash
ls $HOME/wscf/models/qwen2.5-7b-instruct-awq/*.safetensors   # 2 片
du -sh $HOME/wscf/models/qwen2.5-7b-instruct-awq             # 约 5.2G
```

**预防**：`HF_ENDPOINT` 只留给"几百 MB 以内、能等"的小权重；任何超过 1GB 的资产只用 ModelScope。`models/` 不入库（见 .gitignore）。

### 3.4 vLLM 启动报 KV cache 不足（最容易复发的坑）

**现象**：`systemctl status vllm` 反复 activating → failed，日志里是

```
ValueError: To serve at least one request with the model's max seq len (4096), (0.22 GiB KV cache
is needed, which is larger than the available KV cache memory (0.11 GiB). Based on the available
memory, the estimated maximum model length is 1984.
...
EngineCore failed to start.
```

**原因**：8GB 卡上默认注意力后端会预留工作区，留给 KV cache 的只剩 0.11 GiB，而 4096 上下文需要 0.22 GiB。启动参数是被显存逼出来的一组固定值（推导见 ADR-0001 §实测结论）：

`--max-model-len 2048 --gpu-memory-utilization 0.95 --attention-backend TRITON_ATTN --max-num-seqs 1 --no-enable-prefix-caching`

其中 `--attention-backend TRITON_ATTN` 是关键字：默认后端下可用 KV 只有 0.11 GiB，切 Triton 后是 1.49 GiB。

**判断**

```bash
journalctl -u vllm -n 80 --no-pager | grep -iE 'KV cache|max seq len|AttentionBackend'
systemctl show vllm -p ExecStart          # 与 deployment.md §4.3 的参数表逐项对照
```

正常启动应出现：

```
Available KV cache memory: 1.49 GiB
GPU KV cache size: 6,144 tokens, Maximum concurrency for 2,048 tokens per request: 3.00x
Using AttentionBackendEnum.TRITON_ATTN backend.
```

**处理**

1. 先比对 `ExecStart` 是否被改过：少了 `--attention-backend TRITON_ATTN`、把 `--max-model-len` 调大，都会复发。
2. 改回 deployment.md §4.3 的完整参数后 `[sudo] systemctl daemon-reload && sudo systemctl restart vllm`。
3. 仍不足就往下调上下文，顺序 `--max-model-len 1536` → `1024`；不要靠加 `--gpu-memory-utilization` 解决（0.95 已接近上限）。

**预防**

- `/etc/systemd/system/vllm.service` 是受控文件：改参数必须同步改 deployment.md §4.3 并记录变更。
- 重启前先确认没有别的 GPU 程序在跑（§5）。

### 3.5 加 `--kv-cache-dtype fp8` 触发 FlashInfer JIT，缺 nvcc

**现象**：加了 fp8 KV cache 后启动失败，日志顺序为

```
FlashInfer kernels are disabled: flashinfer-cubin is not installed and nvcc (CUDA_HOME, CUDA_PATH,
PATH or /usr/local/cuda) or ninja (PATH) is missing.
DeepGEMM kernels are disabled: DeepGEMM JIT-compiles its kernels with nvcc, which is missing
Warming up FlashInfer attention.
EngineCore failed to start.
```

API 层随后报 `RuntimeError: Engine core initialization failed`，进程退出码 1（实测 `~/wscf/vllm2.log`）。

**原因**：fp8 KV cache 在这版 vLLM 上走 FlashInfer 路径，需要 nvcc 即时编译内核；本机没装 CUDA toolkit（server-baseline.md §11）。

**判断**

```bash
command -v nvcc || echo 'nvcc 缺失'
ls /usr/local/cuda 2>/dev/null || echo '无 /usr/local/cuda'
journalctl -u vllm -n 200 --no-pager | grep -iE 'FlashInfer|nvcc|DeepGEMM'
```

**处理**：从 `ExecStart` 删掉 `--kv-cache-dtype fp8`，保持默认 `kv_cache_dtype=auto`，然后 `daemon-reload` + `restart vllm`。不要为了它装 CUDA toolkit：无 sudo 密码、体积数 GB、还会引入与 nvidia-open 驱动的版本匹配问题。

**预防**：unit 里不出现任何需要 JIT 的参数（fp8 KV、特殊 quantization、`VLLM_USE_FLASHINFER_*`）。注意正常启动的日志开头**也会**有 "FlashInfer kernels are disabled"，那是提示不是故障，别据此误判。

### 3.6 `ufw --force enable` 了，但开机不加载规则

**现象**：手动 `[sudo] ufw --force enable` 后规则立即生效；重启后规则消失（`ufw status` 为 inactive），或者反过来 —— 规则没恢复导致端口全不通。

**原因**：Arch 的 `ufw.service` factory preset 是 `disabled`。`ufw --force enable` 只写 `/etc/ufw/ufw.conf` 的 `ENABLED=yes` 并即时应用，**不会**建开机链接；必须额外 `systemctl enable ufw`。

**判断**

```bash
systemctl is-enabled ufw                                   # 期望 enabled
systemctl status ufw --no-pager | head -3                   # 期望 enabled; preset: disabled
ls -l /etc/systemd/system/multi-user.target.wants/ufw.service   # 链接存在才行
grep -c dport /etc/ufw/user.rules                          # 规则条数，实测 4
grep '^ENABLED' /etc/ufw/ufw.conf                           # ENABLED=yes
```

**处理**

```bash
sudo systemctl enable ufw     # 建开机链接
sudo systemctl start ufw      # 本次立即生效
systemctl is-enabled ufw      # enabled
```

当前已修复：`enabled` + `active`，wants 链接存在（对应 verification.md B-03）。

**预防**：动过防火墙就复查"三件套"——`ufw status verbose`（规则）、`systemctl is-enabled ufw`（自启）、`grep ENABLED /etc/ufw/ufw.conf`（运行时开关）。三者任一不对，重启后必然出问题。

### 3.7 `pkill -f` / `pgrep -f` 匹配到自身命令行，把自己会话杀掉

**现象**：SSH 会话里执行 `pkill -f 'vllm serve'` 或 `pkill -f 'python -m app.main'` 后，SSH 立刻断开、命令返回 255、后续命令全丢；严重时连自动化会话一起死。用 `pgrep -af 'vllm serve'` 一看，"命中列表"里混着一条自己这条 `bash -c ...`（实测 PID 2321 就是执行该命令的 shell）。

**原因**：`-f` 匹配整条命令行。你的 `bash -c '<命令>'` 进程 argv 里就带着那个模式串，于是自己命中自己，`pkill` 把自己干掉 → 会话终止。`ssh host "pkill -f ..."`、`watch`、嵌套 shell 都会中招。

**判断**（先看再杀）

```bash
ps -eo pid,ppid,user,cmd | grep -v grep | grep -F 'vllm serve'   # 看会命中谁
pgrep -af 'vllm serve'                                           # 注意输出里有没有自己
```

**处理**

- 首选不杀进程，用 systemd：`[sudo] systemctl restart vllm`。vllm 有 `Restart=on-failure`，服务化管理最干净。
- 必须杀时按 PID 精确杀，动手前确认 PID 身份：

```bash
pgrep -a -x vllm                                   # 按进程名精确匹配，实测只列出 743
tr '\0' ' ' < /proc/743/cmdline; echo             # 看清 argv 再动手
kill 743                                           # 先 TERM
sleep 3; kill -9 743 2>/dev/null || echo '已退出'
```

- 业务服务（wscf-api / portal / edge）都已 systemd 化，重启一律 `systemctl restart`；不要用 `pkill -f 'uvicorn app.main:app'`，理由同上。
- 确实需要按模式批量处理时，把逻辑写进**脚本文件**再执行（脚本内容不在任何进程的 argv 里，不会自匹配）：

```bash
cat > /tmp/ps_match.sh <<'EOF'
#!/usr/bin/env bash
# 用法: bash /tmp/ps_match.sh 'vllm serve' [kill]
pat="$1"; act="${2:-list}"; me="$$"; pgid=$(ps -o pgid= -p $$ | tr -d ' ')
ps -eo pid=,pgid=,cmd= | while read -r pid pg cmd; do
  [ "$pid" = "$me" ] && continue
  [ "$pg" = "$pgid" ] && continue          # 排除自己所在进程组
  case "$cmd" in *"$pat"*) echo "$act $pid: $cmd"; [ "$act" = kill ] && kill "$pid" ;; esac
done
EOF
bash /tmp/ps_match.sh 'vllm serve'          # 先只打印确认
bash /tmp/ps_match.sh 'vllm serve' kill     # 确认后再杀
```

**预防**

- 交互操作禁止 `pkill -f` / `pgrep -f`；要按名杀就用 `pgrep -x <进程名>`。
- 停服务用 `systemctl stop|restart`，不要杀进程。
- 自动化里必须先打印候选 PID 并排除 `$$` 与自身进程组，再执行 kill。

### 3.8 AUR 与 github.com 均不可达，缺系统包只能绕

**现象**：需要 AUR 包（如 `python312`、`cuda`、`yay`）时，`git clone https://aur.archlinux.org/xxx.git` 或 `makepkg` 卡在拉源码阶段；官方仓库里又没这个包。

**原因**：这类包只在 AUR，AUR 的 PKGBUILD 通常还要从 github.com 拉源码，而 GitHub 已不可达（§3.2）。实测 `aur.archlinux.org` 首页能通但只有约 2.5 KB/s，不具可用性。

**判断**

```bash
pacman -Ss '^python312$'                                  # 空 = 官方仓库没有
command -v yay paru                                       # 空 = 无 AUR helper
timeout 10 git ls-remote https://github.com/astral-sh/uv   # 无输出/超时 = 源码拉不动
```

**处理**：不要在现场等网络，按需求换实现：

| 需求 | 绕法 |
|---|---|
| Python 3.12 | 用 python-build-standalone（USTC github-release 镜像），见 deployment.md §2.1 |
| CUDA toolkit（nvcc） | 当前不需要；确需时用 NVIDIA 官方 runfile 直链（不走 GitHub），或线下拷贝 `.pkg.tar.zst` 后 `[sudo] pacman -U` |
| 其他 CLI 工具 | 用 venv 内 `uv pip install` 的 pip 包，或上游静态二进制（镜像/国内直链） |
| 实在缺的系统包 | 记录清单，等维护窗口或有网环境再补，不要在现场折腾 |

**预防**：部署前一次性列出"需要哪些系统包"，能在官方仓库的一次性装齐；设计上尽量不依赖 AUR。

### 3.9 wscf-api 重启失败：`table events already exists`

**现象**：重启 8080 失败，`logs/api.err.log`（或 journalctl）里是

```
sqlite3.OperationalError: table events already exists
ERROR:    Application startup failed. Exiting.
```

**原因**：`app/db.py` 的建表 DDL 没写 `IF NOT EXISTS`（docstring 声称"幂等"，实现不是）。第一次启动建库成功，之后只要 `data/wscf.db` 还在，再次启动必然在 `conn.executescript(SCHEMA_SQL)` 处失败。

**判断**

```bash
grep -n 'CREATE TABLE' ~/wscf/app/db.py | head -3        # 没有 IF NOT EXISTS 即确诊
ls -l ~/wscf/config/data/wscf.db*                        # 旧库存在
tail -30 ~/wscf/logs/api.err.log                         # 报错原文
```

**处理**

- 演示期（可丢历史数据）：把旧库挪走再启动，服务会自动重建空库。
```bash
cd ~/wscf
mv config/data/wscf.db  config/data/wscf.db.bak-$(date +%s)
rm -f config/data/wscf.db-wal config/data/wscf.db-shm
```
- 正式修法是改 DDL 为 `CREATE TABLE IF NOT EXISTS`（含索引），属代码变更，需走仓库提交，不在本手册范围。

**预防**：重启/升级前先 `cp config/data/wscf.db` 备份；该问题已记入 usage.md §8 的待修清单，修好后删掉本节。

### 3.10 vLLM 引擎崩溃：`EngineDeadError`，原因是 API 进程抢显存

**现象**：推理请求返回 500，journalctl 里 `vllm.v1.engine.exceptions.EngineDeadError: EngineCore encountered an issue`，随后 `vllm.service: Deactivated successfully`。同时 `curl /v1/health` 返回 `llm:false, ready:false`。

**原因**：`wscf-api` 进程虽然配置 `asr.device/emotion.device/vector.device = cpu`，但 torch 仍会初始化 CUDA 上下文并把部分张量放到 GPU，实测占用约 **2390 MiB**。与 vLLM（约 6.1 GiB）叠加后超出 8GB，vLLM 的 EngineCore 被 OOM 杀掉。

**判断**

```bash
nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv,noheader
# 正常应只有一行 VLLM::EngineCore；若出现 uvicorn/streamlit 的 python 进程占显存即确诊
systemctl show wscf-api -p Environment | tr ' ' '\n' | grep CUDA_VISIBLE
# 没有 CUDA_VISIBLE_DEVICES= 即确诊
```

**处理**

给两个 CPU 侧服务单元都加上空值，强制屏蔽 GPU：

```bash
sudo sed -i 's|^Environment=PATH=.*|&\nEnvironment=CUDA_VISIBLE_DEVICES=|' \
  /etc/systemd/system/wscf-api.service
sudo systemctl daemon-reload
sudo systemctl restart wscf-api
nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv,noheader   # 应只剩 VLLM
```

**预防**：新增任何 CPU 侧服务时都带上 `Environment=CUDA_VISIBLE_DEVICES=`；把「GPU 进程只能有一个」写进巡检项。

## 4. 显存被占满 / GPU 异常

**现象**：`/v1/models` 不响应但单元显示 active；日志出现 OOM 或 KV cache 报错；`nvidia-smi` 显示占用远超基线，或 compute-apps 里出现第二个进程。

**基线**：vllm 常驻约 6152 MiB（实测；ADR-0001 记录 6.13 - 6.15 GiB 为正常）。

**判断**

```bash
nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader
nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv
journalctl -u vllm -n 100 --no-pager | grep -iE 'out of memory|OOM|KV cache'
```

**处理**

1. `nvidia-smi --query-compute-apps` 找多余 PID（常见来源：手工前台起过第二个 `vllm serve`、跑过 torch/onnx 脚本）。
2. 按 §3.7 的方式**按 PID** 杀掉多余进程，不要 `pkill -f`。
3. `[sudo] systemctl restart vllm`，12 秒后验证 `/v1/models`。
4. 仍失败：`[sudo] systemctl stop vllm` → `nvidia-smi` 确认显存归零 → `[sudo] systemctl start vllm` 看日志。
5. 仍失败：`journalctl -k -b -p err` 查 `NVRM` / `Xid`。Xid 属驱动或硬件层，必要时重启主机，起来后确认 `systemctl --failed` 为空。

**预防**：GPU 只给 vllm 用（ASR/情绪/向量已下沉 CPU，见 ADR-0002）；演示前不要手工再起第二个 serve；巡检看显存占用。

## 5. SSH 进不来怎么救

从外到内判断，能借用另一台内网机器就用它测；不能就物理接入。

### 5.1 先定位卡在哪一层

```bash
# 在客户端执行
ping -c 3 192.168.1.142
nc -vz 192.168.1.142 22          # 没有 nc 就用: timeout 5 bash -c 'cat < /dev/tcp/192.168.1.142/22'
ssh -vvv xb@192.168.1.142        # 看卡在 connect 阶段还是 auth 阶段
```

| 现象 | 层 | 去哪节 |
|---|---|---|
| ping 不通 | 网络或主机未启动 | §6.1 |
| 22 端口 refused | sshd 未监听 | §5.2 |
| 连接挂住后被 reset | 防火墙拦截或 fail2ban 封禁 | §5.3 / §5.4 |
| 能连但密码被拒 | 认证配置（AllowUsers）或密码错 | §5.2 |

### 5.2 已有会话里查 sshd

```bash
systemctl status sshd --no-pager | head -5
ss -lntp | grep ':22'                        # 期望 sshd LISTEN
journalctl -u sshd -n 50 --no-pager
```

修复：`[sudo] systemctl restart sshd`。

改过配置（`/etc/ssh/sshd_config.d/99-hardening.conf`，见 server-baseline.md §4.1）的先校验再重启：

```bash
sudo sshd -t && sudo systemctl restart sshd
```

硬性限制：`AllowUsers xb`，用 root 或其他账号连必然被拒；`MaxAuthTries 3`，密码错三次即断。

### 5.3 防火墙（需 sudo，且要有另一个能进的会话或物理控制台）

```bash
sudo ufw status numbered
sudo ufw allow from 192.168.1.0/24 to any port 22 proto tcp
sudo ufw reload
sudo ufw disable            # 最后手段；恢复见 §6.3
```

### 5.4 fail2ban 把自己封了

现象：密码错几次后突然连不上，`journalctl -u sshd` 里没有新的连接记录。

```bash
sudo fail2ban-client status sshd        # 看 Banned IP list
sudo fail2ban-client set sshd unbanip 192.168.1.x
```

规则来源 `/etc/fail2ban/jail.d/sshd.local`：`maxretry=5 / findtime=10m / bantime=1h`（server-baseline.md §4.3）。注意 `fail2ban-client` 普通用户跑会报 `Permission denied to socket ... (you must be root)`，这是权限问题不是服务挂了。

### 5.5 物理接入

主机无桌面（`multi-user.target`，server-baseline.md §1/§5）。接显示器 + 键盘，在 tty1 用 `xb` 登录，然后按 §5.2 / §5.3 处置。现场必须确认掌握 `xb` 密码，密码不入库。

### 5.6 预防

- 改 sshd 配置前 `sudo sshd -t`；restart 前保留一个已登录会话，最好在 `tmux` 里操作（`tmux new -s ops`，断开后 `tmux attach -t ops`）。
- 防火墙变更按"先放行、再启用"的顺序做。
- 演示期间不做 SSH/防火墙/网络变更。

## 6. 网络没起 / 回滚 DHCP / 临时开关防火墙

### 6.1 网络没起怎么恢复

```bash
ip -4 a show enp2s0                        # 是否有 192.168.1.142/24
nmcli device status                        # enp2s0 应为 connected
nmcli -f NAME,STATE,AUTOCONNECT connection show
ip route | head -3                         # 应有 default via 192.168.1.1
ping -c 3 192.168.1.1
```

恢复：

```bash
sudo nmcli connection up 'Wired connection 1'
# 上一步无效再用
sudo systemctl restart NetworkManager
```

连接已设 `autoconnect yes`（实测），正常情况下开机自动连上。

### 6.2 回滚到 DHCP

备份文件 `~/wired-conn-backup.txt` 是切换前的连接配置，实测其中 `ipv4.method: auto`（即 DHCP）。

```bash
# 回滚到 DHCP
sudo nmcli connection modify 'Wired connection 1' \
  ipv4.method auto ipv4.addresses '' ipv4.gateway '' ipv4.dns ''
sudo nmcli connection up 'Wired connection 1'
nmcli -f ipv4.method connection show 'Wired connection 1'    # auto
ip -4 a show enp2s0
```

注意：回滚后 IP 由 DHCP 分配，`192.168.1.142` 的 SSH 会失效 —— 必须在本机控制台操作，或按新 IP 重连。

恢复静态：

```bash
sudo nmcli connection modify 'Wired connection 1' \
  ipv4.method manual ipv4.addresses 192.168.1.142/24 \
  ipv4.gateway 192.168.1.1 ipv4.dns '223.5.5.5,192.168.1.1'
sudo nmcli connection up 'Wired connection 1'
nmcli -f ipv4.method,ipv4.addresses,ipv4.gateway connection show 'Wired connection 1'
```

### 6.3 临时关 / 开防火墙

```bash
sudo ufw disable                 # 关：入站全放行，同时把 ENABLED 写成 no
sudo ufw status verbose          # inactive
sudo ufw --force enable          # 开：恢复规则
sudo systemctl enable ufw        # 复核自启（见 §3.6）
sudo ufw status verbose          # .142：22/8000/8080；.156：22/8501/8502/8765
```

`ufw disable` 只关运行时并置 `ENABLED=no`，不清除开机链接；但重启后不会加载规则。恢复后必须跑 §3.6 的三件套复核。

### 6.4 放行规则速查

当前实测 4 条，均限 `192.168.1.0/24`：

```bash
sudo ufw status numbered
# 22    sshd
# 8000  vllm（仅内网）
# 8080  wscf-api
```

新增端口模板：

```bash
sudo ufw allow from 192.168.1.0/24 to any port <端口> proto tcp
```

## 7. 变更与回滚边界

| 变更 | 影响 | 回滚方式 |
|---|---|---|
| 改 `vllm.service` 参数 | 推理整体不可用 30–60 秒 | 改回 deployment.md §4.3 参数 → `daemon-reload` → `restart` |
| 改防火墙 | 可能全员失联 | §6.3 + §5.3，操作时保留一个活动会话 |
| 改网络配置 | 失联 | §6.2 按备份回滚 |
| 改 sshd 配置 | 可能锁死登录 | 删除 `/etc/ssh/sshd_config.d/*.conf` 后 restart（server-baseline.md §10.3） |
| 换模型权重 | 需同时重启 vllm 与 wscf-api | 见 usage.md §6 |

系统级回滚点、"已移除组件"清单、桌面恢复步骤不在此重复，见 server-baseline.md §10.3、§5。

## 8. 排障记录要求

每次故障在本文件对应小节补一行记录：时间 / 现象 / 判断命令与输出 / 处置 / 是否复发。校准类（级别不准、词库、提示词）按 verification.md §4 的流程记录，不写入本文件。
