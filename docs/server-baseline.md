# 中心服务器基线（as-built）

状态：已交付 | 版本：1.0 | 更新：2026-11-25 | 责任人：实施组

> **2026-12-05 拓扑变更**：中心已迁到 **wscf-node（192.168.1.156）**（应用+DB+边缘），xb（192.168.1.142）改为只跑 wscf-api 判级流水线 + vLLM。
> 本文件记录的是 **.142 的历史交付基线**，新中心请以 [deployment.md](deployment.md) §0 为准；.156 的基线待补写。

本文件记录中心服务器的实际交付状态，用于交接、排障与重建。与 [deployment.md](deployment.md) 的区别：deployment 讲怎么装，本文件讲现在是什么样。

## 1. 主机

| 项 | 值 |
|---|---|
| 主机名 | xb-arch |
| SSH 别名 | `xb` |
| 地址 | 192.168.1.142/24（静态） |
| 系统 | Arch Linux，内核 7.3.6-arch1-1 |
| CPU | 20 核 |
| 内存 | 31 GiB |
| 存储 | NVMe 938G，根分区已用 16G |
| GPU | NVIDIA RTX 5060，8151 MiB，驱动 620.73.04，compute_cap 12.0 |
| 形态 | 无桌面，multi-user.target |

## 2. 账号与提权

| 项 | 说明 |
|---|---|
| 登录用户 | `xb`，属 wheel 组 |
| SSH 认证 | 密码（未配置 authorized_keys） |
| sudo | 需密码；临时免密文件 `99-temp-agent` 已在交付时删除 |

## 3. 网络

| 项 | 值 |
|---|---|
| 管理 | NetworkManager，连接名 `Wired connection 1` |
| 设备 | enp2s0 |
| 模式 | manual（静态） |
| 地址 | 192.168.1.142/24 |
| 网关 | 192.168.1.1 |
| DNS | 223.5.5.5，192.168.1.1 |
| 自启 | autoconnect yes |
| 备份 | `~/wired-conn-backup.txt`（切换前的 DHCP 配置） |

## 4. 安全基线

### 4.1 SSH

配置文件 `/etc/ssh/sshd_config.d/99-hardening.conf`：

```ini
PermitRootLogin no
MaxAuthTries 3
LoginGraceTime 20
X11Forwarding no
AllowUsers xb
ClientAliveInterval 300
ClientAliveCountMax 2
PasswordAuthentication yes
```

### 4.2 防火墙（ufw）

| 项 | 值 |
|---|---|
| 默认策略 | 入站 deny，出站 allow，转发 disabled |
| 放行（仅 192.168.1.0/24） | 22、8000、8080、8501、8502 |
| 开机自启 | `ufw.service` 已 `systemctl enable` |

> 注意：Arch 的 `ufw.service` 默认 preset 为 disabled。只执行 `ufw --force enable` 会写入 `ENABLED=yes` 但开机不加载规则。必须额外 `systemctl enable ufw`。此坑已在首次交付时踩到并修复。

### 4.3 fail2ban

`/etc/fail2ban/jail.d/sshd.local`：

```ini
[sshd]
enabled = true
port = ssh
backend = systemd
maxretry = 5
findtime = 10m
bantime = 1h
```

## 5. 已移除组件

为转为服务器形态，移除以下包（保留 nvidia-open / nvidia-utils 供 CUDA）：

| 类别 | 包 |
|---|---|
| 显示管理器 | lightdm, lightdm-gtk-greeter |
| 合成器 | niri |
| 桌面工具 | swaybg, swayidle, swaylock, waybar, fuzzel, mako |
| X 相关 | xorg-server, xorg-xwayland, xorg-xrdb, xorg-xmodmap, xorg-setxkbmap, xorg-xkbcomp, xorg-fonts-encodings, xf86-input-libinput |
| 门户 | xdg-desktop-portal-gnome |

包数量由 522 降至 361。

保留说明：`libx11`、`gtk3`、`xdg-desktop-portal-gtk`、`pipewire`、`avahi` 被 ffmpeg、pango、libcups 等下游依赖，不可移除。

## 6. 运行时环境

| 项 | 路径 / 版本 |
|---|---|
| 系统 Python | 3.14.10（PEP668 锁定，未使用） |
| 工作 Python | `/home/xb/.local/share/python312/bin/python3.12`（3.12.16 独立发行版） |
| 虚拟环境 | `/home/xb/wscf/.venv` |
| vLLM | 0.34.0 |
| torch | 2.14.0+cu130 |
| uv | 0.13.9，`~/.local/bin/uv` |
| 模型目录 | `/home/xb/wscf/models` |

已安装依赖：vllm、fastapi、uvicorn、streamlit、langgraph、langchain-openai、funasr、FlagEmbedding、faiss-cpu、sherpa-onnx、onnxruntime、numpy、soundfile、huggingface_hub。

## 7. 镜像源

| 用途 | 配置位置 | 内容 |
|---|---|---|
| pacman | `/etc/pacman.d/mirrorlist` | USTC / TUNA / aliyun / BFSU / NJU，共 5 个 |
| pip | `~/.config/pip/pip.conf` | USTC 主，aliyun 备 |
| uv | `~/.config/uv/uv.toml` | USTC 默认，aliyun 备 |
| HuggingFace | 环境变量 `HF_ENDPOINT` | `https://hf-mirror.com`（实测被限速，大模型改用 ModelScope） |
| GitHub Release | 无直连 | 走 `https://mirrors.ustc.edu.cn/github-release/` |
| ModelScope | 默认站点 | 实测约 6 MB/s，模型下载首选 |

## 8. 服务

| 单元 | 状态 | 端口 | 说明 |
|---|---|---|---|
| sshd | enabled / active | 22 | 远程登录 |
| NetworkManager | enabled / active | - | 网络 |
| ufw | enabled / active | - | 防火墙 |
| fail2ban | enabled / active | - | 入侵防护 |
| vllm | enabled / active | 127.0.0.1:8000 | LLM 推理，只监听回环 |
| wscf-api | enabled / active | 0.0.0.0:8080 | 中心业务 API（FastAPI） |
| wscf-portal-admin | enabled / active | 0.0.0.0:8501 | 管理后台（FastAPI + React/AntD） |
| wscf-portal-screen | enabled / active | 0.0.0.0:8502 | 前台大屏（FastAPI + React） |
| wscf-portal-ingest | enabled / active | - | PostgreSQL `core` → `public` 投影同步 worker |
| postgresql | enabled / active | 127.0.0.1:5432 | Portal 库 wscf_portal |
| wscf-console | disabled（保留单元，可回滚） | - | 旧 Streamlit 值班看板，2026-12-02 被 portal 接管 |
| systemd-timesyncd | enabled / active | - | 时间同步 |

### 8.1 启动顺序

```
vllm (冷启约 30s，热启 10s)
  -> wscf-api      (After= vllm.service)
       -> wscf-console (After= wscf-api.service)
```

整机重启后约 10 - 45 秒内 `/v1/health` 可用，实测 7 个单元全部 active、0 失败。

### 8.2 GPU 独占约束

**8GB 显存只能有一个 GPU 进程。** `wscf-api` 与 `wscf-console` 的单元里必须保留：

```ini
Environment=CUDA_VISIBLE_DEVICES=
```

漏掉该行会导致 torch 初始化 CUDA 并占用约 2.4GB 显存，使 vLLM 的 EngineCore 被 OOM 杀掉（`EngineDeadError`）。详见 [runbook.md](runbook.md) §3.10。

正常状态：

```bash
nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv,noheader
# 只应出现一行 VLLM::EngineCore  约 6112 MiB
```

### 8.3 代码版本

`~/wscf` 是 git 仓库，与开发机同一提交历史，无远程仓库。分发与回滚流程见 [deploy-workflow.md](deploy-workflow.md)。


启动顺序影响：vllm 冷启动约 30 秒；重启后约 10 秒内 `/v1/models` 就绪。

## 8.5 安卓构建环境（2026-11-26 新增）

中心机上装了**免 root** 的 Android 构建工具链，用于产出 APK：

| 组件 | 路径 | 说明 |
|---|---|---|
| JDK 17 | `~/toolchain/amazon-corretto-17.0.21.1.2-linux-x64` | Corretto 17 |
| Android SDK | `~/android-sdk`（cmdline-tools / platform-tools / platforms;android-34 / build-tools;34.0.0） | 458 MB |
| Gradle | `~/.gradle`（8.7，走腾讯云镜像） | 约 950 MB |
| 构建脚本 | `scripts/build_android.sh` | 支持 `--mirror` 走阿里云 Maven |
| 产物 | `~/wscf/dist/jingwutong-zhihuizhongxin-debug.apk` | 6.1 MB |

```bash
# 重编 APK
cd ~/wscf && bash scripts/build_android.sh --mirror
```

> 网络注意：`services.gradle.org` 下载不通，wrapper 已指向腾讯云镜像；Maven 依赖走阿里云（`--mirror` 参数自动切换并还原）。

## 8.6 推送相关数据与接口（2026-11-26 新增）

| 表 | 用途 |
|---|---|
| `staff` | 人员与角色（5 角色） |
| `devices` | 设备与推送令牌 |
| `pushes` | 推送记录（状态 / 升级 / 签收人） |
| `acks` | 签收明细（幂等，一行一推送） |

| 接口 | 用途 |
|---|---|
| `POST /v1/staff`、`GET /v1/staff` | 人员登记与查询 |
| `POST /v1/devices/register` | App 注册设备换取 token |
| `WS /v1/push/stream?token=` | 长连接推送 |
| `POST /v1/push/{id}/ack` | 签收（校验目标角色） |
| `GET /v1/push/pending` | 断线补拉 |
| `GET /v1/push`、`GET /v1/push/stats` | 看板展示 |

> 数据库为 PostgreSQL（`core` + `public`）；应用启动时幂等补列/补表，无需手工迁移。

## 9. 模型

| 模型 | 路径 | 大小 | 用途 |
|---|---|---|---|
| Qwen2.5-7B-Instruct-AWQ | `models/qwen2.5-7b-instruct-awq` | 5.2 GB | 语义研判（GPU） |
| SenseVoice-Small | `models/SenseVoiceSmall` | 897 MB | 整句转写（CPU） |
| emotion2vec+ base | `models/emotion2vec_plus_base` | 1.1 GB | 旧声学情绪（默认停用；现用个人基线偏离） |
| bge-m3 | `models/bge-m3` | 4.3 GB | 黑话向量检索（CPU） |
| KWS Zipformer 3.3M | `models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01` | 36 MB | 关键词识别（边缘用） |
| PANNs CNN14（边缘） | `models/panns-cnn14-audioset` | 313 MB | 声学事件；已替换 CED（CED 召回仅 36%→PANNs 77%） |

模型总计约 12 GB。下载来源、验证证据与换源方法见 [models.md](models.md)。

> 情绪默认走个人基线偏离，emotion2vec 仅在 `WSCF_EMOTION_MODE=legacy` 时回退使用；目录名仍是 `emotion2vec_plus_base`。

> **bge-m3 的坑**：`BGEM3FlagModel(device="cpu")` 仍会初始化 CUDA 并可能 OOM。CPU 侧服务必须靠 `CUDA_VISIBLE_DEVICES=` 隔离，不能只靠代码里的 device 参数。

## 10. 运维手册

### 10.1 常用命令

```bash
# 服务状态
systemctl status vllm fail2ban ufw
nvidia-smi

# 重启推理服务（无权限也可，若配置了 polkit；否则 sudo）
sudo systemctl restart vllm

# 查看推理日志
journalctl -u vllm -f

# 验证推理可用
curl -s http://127.0.0.1:8000/v1/models

# 防火墙与封禁
sudo ufw status verbose
sudo fail2ban-client status sshd
```

### 10.2 故障处置

| 现象 | 排查 | 处置 |
|---|---|---|
| vllm 启动失败，报 KV cache 不足 | `journalctl -u vllm -n 50` | 确认参数未被改动；降 `--max-model-len` 至 1536 |
| 推理报 nvcc not found | 触发 FlashInfer JIT | 去掉 `--kv-cache-dtype fp8`，保持 `--attention-backend TRITON_ATTN` |
| 显存被占满 | `nvidia-smi` | 重启 vllm 服务 |
| 无法 SSH | 物理接入排查 | 检查 ufw 是否放行 192.168.1.0/24 的 22 端口；检查 sshd 是否 active |
| 网卡未起 | `ip a` | `sudo nmcli connection up 'Wired connection 1'` |

### 10.3 回滚点

| 项 | 回滚方式 |
|---|---|
| 网络 | `nmcli connection import` 或按 `~/wired-conn-backup.txt` 恢复为 DHCP |
| 防火墙 | `sudo ufw disable` |
| 桌面 | `sudo pacman -S lightdm lightdm-gtk-greeter niri ...` 并 `systemctl set-default graphical.target` |
| SSH 加固 | 删除 `/etc/ssh/sshd_config.d/99-hardening.conf` 后 `systemctl reload sshd` |

## 11. 交付时遗留项

| 项 | 影响 | 建议 |
|---|---|---|
| 未配置 SSH 公钥 | 只能密码登录 | 正式使用前录入运维公钥并考虑关闭密码认证 |
| 未装 CUDA toolkit | `nvcc` 缺失，FlashInfer/DeepGEMM JIT 不可用 | 需要 fp8 KV cache 或 JIT 优化时再装 `cuda` 包 |
| Docker 未装 | 无法容器化部署 | 需要时安装，并把 ufw 放行 docker 网段 |
| 无自动更新 | 安全补丁需手动 | 建立每月 `pacman -Syu` 窗口 |
| 其余模型未下载 | 只能演示 LLM 链路 | 按 deployment.md §3 补齐 |
