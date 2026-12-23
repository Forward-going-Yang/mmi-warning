# 版本控制：Git + SVN 并存方案

状态：**已部署运行** | 版本：1.2 | 日期：2026-12-02

## 0. 实际运行配置（2026-11-26 19:24 起）

| 项 | 值 |
|---|---|
| SVN 仓库路径 | `/home/Nain_an/Games/WSCF/.svn-repo`（工作区内，已 gitignore） |
| 服务地址 | `svn://192.168.1.177:3690/trunk` |
| 版本库 UUID | `e07a6698-20d9-4def-b6a8-76b39d7ef559` |
| 当前版本 | r89 起恢复自动同步（每个 git 提交自动 +1；2026-12-02 修复见 §0.1） |
| git 钩子 | `.git/hooks/post-commit` → 调用 `scripts/sync-to-svn.sh` |
| 同步健康 | 正常（2026-12-02 修复后；工作副本会自动 revert+update，见 §0.1） |
| 钩子日志 | `.svn-repo/sync-hook.log` |
| 同步脚本 | `scripts/sync-to-svn.sh` |

**为什么仓库在 工作区 而不是 `~/svn`**：当前执行环境的 `$HOME` 是只读沙箱，只有工作区可写。
如果以后想挪到 `~/svn`，直接：

```bash
cd ~/Games/WSCF
WSCF_SVN_REPO=$HOME/svn/wscf WSCF_SVN_WC=$HOME/svn/wscf-wc bash scripts/sync-to-svn.sh --init
```

**重启后恢复服务**（在你自己终端执行，沙箱里启动的进程不会跨会话存活）：

```bash
cd ~/Games/WSCF && bash scripts/start-svnserve.sh
```

**验证**：

```bash
svn info svn://192.168.1.177:3690/trunk
svn log svn://192.168.1.177:3690 -l 5
```

### 0.1 同步故障修复（2026-12-02）

| 项 | 内容 |
|---|---|
| 现象 | SVN 停在 **r88**（2026-11-30 00:11），之后 9 个 git 提交都没有镜像；sync.log 反复报 E155011 目录 /trunk/.review 已经过时 |
| 根因 | `.svn-wc` 工作副本一直停在 r1（脚本检出后从不 update），而版本库已到 r88；历史遗留的 versioned `.review/` 被 git 删除后，提交删除操作因 WC 条目过时失败 |
| 修复 | sync-to-svn.sh 每次同步前先 `svn revert -R` + `svn update` + `svn cleanup`；rsync 只保护 `.svn` 元数据，工作副本严格镜像 git（不再把 .review/.screenshot/node_modules 之类垃圾 svn add 进来） |
| 恢复 | 删除损坏的 `.svn-wc` 后重跑脚本（自动 checkout），已补同步 **r89**（git 379f726，187 项变更），trunk 中 `.review/` 已删除 |
| 服务 | svnserve 已监听 `0.0.0.0:3690`（后台进程；环境会话重启后执行 `bash scripts/start-svnserve.sh`） |

验证命令（在仓库根目录执行）：

    svnlook youngest .svn-repo
    svn log -l 3 svn://192.168.1.177:3690
    svn cat svn://192.168.1.177:3690/trunk/docs/portal.md | head

---

## 1. 结论：可以一起用，但要分清主从

同一份工作目录**不能同时被两个 VCS 直接管理**（会出现两套元数据互相打架）。
可行的是「一个主、一个镜像」或「VCS 分层各管一部分」。

| 方案 | 做法 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| **A. Git 为主 + SVN 镜像**（推荐） | 开发机提交到 git，post-commit 钩子把快照同步到 SVN | 边缘/中心现有 git 流程零改动；SVN 有完整历史可浏览/归档 | SVN 是只读镜像，不能在 SVN 侧改代码 | **本项目** |
| B. SVN 为主 + git-svn 桥接 | 开发机用 `git svn` 克隆 SVN，`dcommit` 推回 | SVN 是唯一真相 | 所有历史要重写进 SVN；`git svn` 对二进制/大文件不友好；边缘/中心仍需 git | 团队以 SVN 为中心且能接受重导 |
| C. 分工管理 | SVN 只管文档/资产，git 管代码 | 互不干扰 | 两套历史，追溯困难 | 不推荐 |

**本项目选 A**，原因：

1. 边缘/中心**已经**用 `git bundle` 离线部署（`git fetch wscf.bundle && git reset --hard`），改成 SVN 要重做部署链
2. 我们的提交都在开发机产生，SVN 作为镜像足够满足「用 SVN 管理仓库、可浏览历史」的诉求
3. 双向同步的代价（冲突、历史重写、二进制膨胀）远大于收益

## 2. 部署拓扑

```
┌─────────────────────────────┐
│ 开发机 192.168.1.177          │
│  ┌───────────────────────┐   │
│  │ ~/Games/WSCF  (git)   │   │  ← 唯一可写真相源
│  │   post-commit hook    │   │
│  └──────────┬────────────┘   │
│             │ 自动同步        │
│  ┌──────────▼────────────┐   │
│  │ ~/svn/wscf  (SVN 仓库) │   │  ← svnserve 监听 3690
│  │  trunk/ tags/ branches/│   │
│  └───────────────────────┘   │
└──────────────┬───────────────┘
               │ svn://192.168.1.177:3690/trunk（只读浏览/归档）
      ┌────────┴────────┐
      ▼                 ▼
  边缘机(uw)        中心机(xb)
  仍用 git bundle    仍用 git bundle
```

## 3. SVN 仓库布局

```
svn://192.168.1.177:3690/
├── trunk/            # 当前主线（对应 git master）
├── tags/             # 里程碑快照（v0.1-demo、v0.2-push 等）
└── branches/         # 预留（本项目暂不用）
```

## 4. 同步规则

| 规则 | 说明 |
|---|---|
| 触发 | git `post-commit` 钩子自动调用 `scripts/sync-to-svn.sh` |
| 内容 | `git archive HEAD` 的完整树（含文档、代码、配置模板） |
| **排除** | `.git/`、`.deploy/`（bundle，几百 MB）、`dist/`（APK）、`data/`、`models/`、`__pycache__/`、`*.pyc` |
| 提交信息 | 沿用 git 的提交说明 |
| 幂等 | 可重复执行；无变更时不产生空提交 |
| 失败 | 不回滚 git；记录日志 `~/svn/sync.log` |

**为什么排除大文件**：SVN 每提交一次就是一份完整快照，模型/APK 会让仓库迅速膨胀到几十 GB。

## 5. 安装（需要一次 sudo）

```bash
# 开发机（Arch）
sudo pacman -S --needed subversion
```

装完后：

```bash
# 1) 建仓库
svnadmin create ~/svn/wscf
# 2) 建标准布局
svn mkdir -m 'init layout' file://$HOME/svn/wscf/trunk file://$HOME/svn/wscf/tags file://$HOME/svn/wscf/branches
# 3) 首次同步
bash scripts/sync-to-svn.sh --init
# 4) 启动服务（可做成 systemd user unit）
svnserve -d -r ~/svn --listen-port 3690
```

访问：`svn checkout svn://192.168.1.177:3690/trunk wscf-svn`

## 6. 日常用法

```bash
# 正常开发：仍然 git commit
git commit -m 'feat: xxx'
# → 钩子自动同步到 SVN，无需手动操作

# 手动同步（钩子失败时）
bash scripts/sync-to-svn.sh

# 打里程碑标签（两边都打）
git tag -a v0.3-panns -m '声学事件换 PANNs'
bash scripts/sync-to-svn.sh --tag v0.3-panns

# 浏览历史
svn log svn://192.168.1.177:3690/trunk -l 20
```

### 6.1 组员如何确认/更新（TortoiseSVN / 命令行）

当前仓库地址（**注意端口与路径**）：

    svn://192.168.1.177:3690/trunk

| 场景 | 操作 |
|---|---|
| 只想看最新提交 | TortoiseSVN → Repo-Browser，地址填上面 URL，按 **F5 刷新**；右上角 Revision 应等于仓库最新版本 |
| 已有工作副本 | 右键 → **SVN Update**（SVN 不会自动更新工作副本）；更新后再看文件/日志 |
| 命令行确认 | `svn info svn://192.168.1.177:3690/trunk`、`svn log -l 5 svn://192.168.1.177:3690` |
| 看不到新提交 | 先刷新 Repo-Browser；检查 URL 是否误写成 `/wscf/trunk` 或 `127.0.0.1`（服务只监听 192.168.1.177，localhost 不可用） |
| 报 E210002 / 连接被关闭 | 让运维确认 `ss -tln \| grep 3690` 与 `bash scripts/start-svnserve.sh`；并在自己机器 `telnet 192.168.1.177 3690` 验证网络 |

> 2026-12-02 19:36 组员 192.168.1.168 那次 E210002 是连接异常断开（服务短暂重启/客户端网络），
> 之后仓库已到 r91+；重新刷新或 SVN Update 即可，不需要重新 checkout。

## 7. 如果确实要在 SVN 侧改代码

不要直接改镜像（会被下次同步覆盖）。正确做法：

```bash
# 1) 从 SVN 拉出改动（假设改了 docs/）
svn diff > /tmp/svn.patch
# 2) 应用到 git 工作区
git apply /tmp/svn.patch
# 3) 在 git 里提交（同步自动发生）
```

## 8. 注意事项

1. **不要在 SVN 工作副本里跑构建**（会产生未版本化文件，干扰下次同步）
2. 同步脚本用 `rsync --delete` 语义，**SVN 侧的本地改动会被覆盖**
3. 仓库根 `.svn/` 不要提交进 git（已在 .gitignore）
4. 大文件（模型、音频样本、APK）走独立路径：模型在部署机的 `~/wscf/models/`，APK 在 `dist/`（已忽略）
5. 若提交仍报 E155011「目录已经过时」：直接 `rm -rf .svn-wc` 后重跑 `bash scripts/sync-to-svn.sh`（脚本会自动重新 checkout；镜像工作副本无本地改动，可安全删除）


---

## 9. 查看谁连过服务器

### 9.1 一条命令看全部

```bash
bash scripts/svn-status.sh
```

输出包括：监听地址/PID/版本/体积、当前活跃连接、**曾经连过的客户端 IP 及次数**、最近 10 次会话、最近提交。

### 9.2 手动查

```bash
# 当前活跃连接（svn 是短连接，通常为 0，属正常）
ss -tn state established '( sport = :3690 )'

# 所有 TCP 状态
ss -tan | grep 3690

# 访问日志（最有用）
tail -50 ~/Games/WSCF/.svn-repo/svnserve.log
```

日志格式：

```
序号  时间(UTC)                     客户端IP      用户  仓库      操作                路径          客户端版本
7    2026-11-26T11:34:54.669727Z  192.168.1.177  -    .svn-repo checkout-or-export  /trunk r7    SVN/1.14.5
6    2026-11-26T11:34:49.930573Z  192.168.1.177  -    .svn-repo ERR - 0 170001（认证失败=写操作被拒）
```

**为什么要看日志而不是 `ss`**：SVN 的每次操作都是短连接，checkout 完成立即断开，所以「当前连接数」几乎总是 0。日志才是完整的访问记录。

### 9.3 定时审计（可选）

```bash
# 每小时把访问摘要追加到审计文件
* * * * * /usr/bin/bash -lc 'cd ~/Games/WSCF && bash scripts/svn-status.sh >> .svn-repo/audit.log 2>&1'
```

---

## 10. 权限管理（只读设计）

### 10.1 当前策略：所有人只读

仓库配置 `.svn-repo/conf/svnserve.conf`：

```ini
[general]
anon-access = read      # 匿名可读
auth-access = read      # 即使认证也只读
realm = WSCF 监所预警系统
```

启动参数再加一道保险：

```bash
svnserve -d -r "$PWD/.svn-repo" \
  --listen-host 192.168.1.177 --listen-port 3690 \
  --log-file "$PWD/.svn-repo/svnserve.log" \
  --pid-file "$PWD/.svn-repo/svnserve.pid" \
  -R                      # 强制只读，覆盖版本库配置
```

| 措施 | 作用 |
|---|---|
| `anon-access = read` … | 网络访问一律只读 |
| `-R` | 即使配置被改坏也强制只读 |
| `--listen-host 192.168.1.177` | 只绑局域网 IP，不暴露到其它网段 |
| 仓库目录权限 755 | 仅同机用户可读 |
| 唯一写通道 = 开发机 `file://` | 不受网络权限影响，只有本机 git 同步能写 |

**实测**：`svn mkdir svn://192.168.1.177:3690/trunk/_write_test` → `E170001 认证失败` ✅

### 10.2 如果将来要给某人写权限

不建议——**下次 git 同步会把 SVN 侧的改动覆盖掉**。正确做法：让对方用 git（clone/PR），或把补丁发给你。

如果确实需要（例如临时修文档）：

```bash
# 1) 配置密码库
svnserve.conf: auth-access = write
               password-db = passwd
# 2) 建用户
echo 'alice = 密码' >> .svn-repo/conf/passwd
# 3) 去掉 -R 启动参数
# 4) 改完立刻把改动拉回 git，否则会被覆盖
svn diff > /tmp/x.patch && git apply /tmp/x.patch && git commit -m '来自 SVN 的修改'
```

---

## 11. 回档（改坏了怎么办）

### 11.1 三层回档策略

| 场景 | 做法 | 是否保留历史 |
|---|---|---|
| 某个提交有问题，但已部署/已同步 | **`--revert`（推荐）** | ✅ 保留 |
| 本地一系列提交都错了，要彻底退回 | `--to-git`（会先自动打备份 tag） | ❌ 丢弃其后提交 |
| 只是想在 SVN 侧看/取回旧版本 | `--to-svn`（不改 git，下次同步会覆盖） | ✅ |

### 11.2 用法

```bash
# 1) 先看对照表：SVN 版本 ←→ git 提交
bash scripts/svn-rollback.sh --list

# 2a) 推荐：生成反向提交（保留历史，适合已部署的错误）
bash scripts/svn-rollback.sh --revert 8c9e05c --yes

# 2b) 彻底回退到某提交（会先自动创建 backup-<时间> tag）
bash scripts/svn-rollback.sh --to-git 8c9e05c --yes

# 2c) 只把 SVN trunk 内容恢复成 r5（git 不变）
bash scripts/svn-rollback.sh --to-svn 5 --yes
```

### 11.3 版本对照是怎么建立的

每次同步后，脚本会把来源 git 提交写入 SVN 版本属性：

```bash
svn propget --revprop -r 8 wscf:git-sha file://$PWD/.svn-repo   # → cecd50f
```

所以任一 SVN 版本都能查到它对应哪个 git 提交。
（r4 是早期手动 SVN 提交、无对应 git 提交，属正常。）

### 11.4 自动备份 tag

`--to-git` 执行前会自动打 `backup-YYYYmmdd-HHMMSS` tag，误操作可恢复：

```bash
git tag -l 'backup-*'          # 查看备份点
git reset --hard backup-20261126-193000
```

---

## 12. 服务常驻（重要）

### 12.1 为什么需要这一步

在本会话里用后台任务启动的 svnserve **会随会话/进程树结束而被杀**（开发机的执行沙箱是 `--die-with-parent`）。
要让它长期运行，必须由**你自己的登录会话**或 **systemd** 托管。

### 12.2 方式一：systemd 用户服务（推荐，开机自启）

```bash
cd ~/Games/WSCF
bash scripts/install-svnserve.sh
```

它会：
1. 把 `deploy/wscf-svnserve.service` 复制到 `~/.config/systemd/user/`
2. `systemctl --user enable --now wscf-svnserve`
3. 尝试 `loginctl enable-linger`（让未登录时也运行；可能提示需要 sudo）

**不需要 sudo**（除 linger 那一步可选）。

常用命令：

```bash
systemctl --user status wscf-svnserve     # 状态
systemctl --user restart wscf-svnserve    # 重启
journalctl --user -u wscf-svnserve -f     # 日志

# 卸载
bash scripts/install-svnserve.sh --remove
```

### 12.3 方式二：手动后台启动（简单，但重启后要重来）

```bash
cd ~/Games/WSCF
bash scripts/start-svnserve.sh            # 启动
bash scripts/start-svnserve.sh --status   # 状态
bash scripts/start-svnserve.sh --stop     # 停止
```

### 12.4 方式三：临时前台运行（调试用）

```bash
cd ~/Games/WSCF
svnserve -d -r "$PWD/.svn-repo" --listen-host 192.168.1.177 --listen-port 3690 \
  --log-file "$PWD/.svn-repo/svnserve.log" --pid-file "$PWD/.svn-repo/svnserve.pid" -R
```

### 12.5 服务挂掉后的检查清单

| 现象 | 检查 | 处理 |
|---|---|---|
| 客户端连不上 | `ss -tln \| grep 3690` | 服务没起 → 用 12.2 或 12.3 启动 |
| 端口被占 | `ss -tlnp \| grep 3690` | 换端口或停掉旧进程 |
| 能连但认证失败 | 看日志 `svnserve.log` 里的 `ERR ... 170001` | 说明是写操作，正确行为（只读） |
| 仓库报错 | `svnadmin verify .svn-repo` | 校验完整性，正常会列出每个版本 ``* 已校验版本 N`` |

> **数据安全**：svnserve 停止不影响仓库数据。仓库就是一个普通目录，`svn admin verify` 可随时校验。
