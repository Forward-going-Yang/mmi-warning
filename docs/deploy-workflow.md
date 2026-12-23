# 代码分发与版本管理

> **2026-12-22 迁移后新拓扑（当前）**：中心 `.147`（向量/LLM 7B+4B/grading/DB/portal）+ 边缘 `.156`（ingest/ASR/情绪/KWS/AED），旧 `.142` 退役。
> 新上线流程见 [迁移执行与代码上线流程](../plan/迁移执行与代码上线流程-2026-12-22.md) §4 与 `scripts/release/deploy_center_147.sh`；`.147` 安装/恢复脚本见 `deploy/center-147/`。
> 下文 §1–§7 为 2026-11-25 旧拓扑（.142 判断机 + .156 中心/portal/边缘）流程，**仅作历史参考**；新环境以新流程为准。

状态：已定稿 | 版本：1.0 | 更新：2026-11-25 | 责任人：研发组

相关文档：[server-baseline.md](server-baseline.md) · [deployment.md](deployment.md) · [CONTRIBUTING.md](../CONTRIBUTING.md)

## 1. 拓扑与职责

| 位置 | 角色 | 内容 |
|---|---|---|
| 开发机（本仓库所在机器） | 开发源 | 全部源码与文档的唯一编辑入口，每阶段提交 |
| 判断机 `xb` 192.168.1.142 | 运行环境 | 镜像开发机仓库，跑 `vllm` / `wscf-api` |
| 中心机 `wscf-node` 192.168.1.156 | 运行环境 | 镜像同一仓库，跑 PostgreSQL / portal(8501/8502) / 边缘(8765) |

代码与文档只在开发机修改。服务器上的改动**不允许手工编辑后不回写**，否则下次分发会被覆盖。

## 2. 仓库现状

| 项 | 说明 |
|---|---|
| 远程仓库 | **暂无**，不执行 `push` |
| 分支 | `master` |
| 提交粒度 | 每个可验证阶段一次提交 |
| 服务器仓库 | `~/wscf`，`git init` 后从 bundle 拉取，与开发机同一提交历史 |

> 没有远程仓库，所以不能用 `git push` / `git clone`。分发靠 git bundle 文件。

## 3. 分发流程

完整流程四步，全部在开发机侧用工具链完成。

### 3.1 提交

```bash
cd <开发机仓库>
git add -A
git commit -m "<type>(<scope>): <subject>"
git log --oneline -1
```

### 3.2 打包

```bash
mkdir -p .deploy
git bundle create .deploy/wscf.bundle --all
```

`.deploy/` 已加入 `.gitignore`，不会进版本库。

### 3.3 上传

把 `.deploy/wscf.bundle` 上传到服务器 `~/wscf/deploy/wscf.bundle`。

> 注意：`/tmp` 是执行环境的沙箱私有目录，上传工具看不到其中文件。中间产物必须放在仓库目录内。

### 3.4 应用

```bash
cd ~/wscf
git fetch ~/wscf/deploy/wscf.bundle master
git reset --hard FETCH_HEAD
git log --oneline -1        # 应与开发机 HEAD 一致
```

`git reset --hard` 不会删除被 `.gitignore` 忽略的文件，因此以下运行期数据是安全的：

| 路径 | 内容 |
|---|---|
| `.venv/` | Python 虚拟环境 |
| `models/` | 模型权重 |
| `data/` | 音频切片与运行期数据（数据库为 PostgreSQL，不再随仓库分发） |
| `logs/` | 服务日志 |
| `config/config.yaml` | 运行期配置（已加入 `.gitignore`） |
| `deploy/` | bundle 中转目录 |

### 3.5 重启服务

```bash
# .142 判断机
sudo systemctl restart wscf-api
# 仅当 vLLM 相关依赖变化时才重启 vllm（冷启动约 30 秒）

# .156 中心机
sudo systemctl restart wscf-portal-admin wscf-portal-screen wscf-portal-ingest wscf-edge wscf-edge-ingest
```

重启后验证：

```bash
curl -s http://192.168.1.142:8080/v1/health
curl -s http://192.168.1.156:8501/api/health
systemctl --failed --no-legend | wc -l     # 应为 0
```

## 4. 服务器首次初始化

仅供重建环境时使用：

```bash
cd ~/wscf
git init
git config user.name 'WSCF Center'
git config user.email 'center@wscf.local'
git fetch ~/wscf/deploy/wscf.bundle master
git checkout -f -B master FETCH_HEAD
```

> 若 `git init` 后直接 `git fetch ... refs/heads/master:refs/heads/master` 会报 `refusing to fetch into branch`。正确做法是先 `git fetch <bundle> master`，再 `git checkout -f -B master FETCH_HEAD`。

## 5. 校验一致性

分发后确认两边提交相同：

```bash
# 开发机
git rev-parse HEAD
# 服务器
cd ~/wscf && git rev-parse HEAD
```

两者不一致说明分发未完成，不要继续重启服务。

## 6. 回滚

```bash
# 查看历史
cd ~/wscf && git log --oneline -10
# 指定提交重打包（在开发机上执行）
git bundle create .deploy/wscf.bundle <commit> -b master
# 上传后在服务器
git fetch ~/wscf/deploy/wscf.bundle master && git reset --hard FETCH_HEAD
sudo systemctl restart wscf-api
```

数据库回滚需单独处理：升级前先 `pg_dump` 备份 PostgreSQL；SQLite 已归档，不再作为回滚路径。

## 7. 提交信息规范

格式 `<type>(<scope>): <subject>`，`type` 取 `feat` / `fix` / `docs` / `refactor` / `test` / `chore`。

| 提交 | 示例 |
|---|---|
| 阶段里程碑 | `feat(pipeline): 三节点研判链路打通` |
| 缺陷修复 | `fix(db): 建表幂等化，重启不再崩溃` |
| 文档 | `docs(runbook): 补 GPU 争用排查` |

不推送、不合并、不 rebase 已分发到服务器的提交。
