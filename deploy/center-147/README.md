# 中心 .147（wscf-center）部署说明 · 2026-12-22

## 拓扑（演示操作手册口径；稿子不改）
- 边缘 **.156**：ingest(8765) / KWS(8770) / AED(8771)
- 中心 **.147**：**ASR(8081) / 情绪(8082)** + 向量(8083) + LLM 7B(8000) + 4B(8001) + grading/中心 API(8080) + PostgreSQL + portal 8501+8502 + portal-ingest
- 现状（无卡过渡）：ASR/情绪/向量/grading/DB/portal 已在 .147；LLM 7B 暂借 .142、4B 暂借 .156；卡到后迁 .147，.142 退役。
- 演示操作手册 §0 在 .156 上执行 `wscfctl status` 仍应汇总 8 服务（.156 的 wscfctl 需指向 .147 中心；见切换清单）。

## 目录
```
/opt/wscf/wscf              # git 仓库（feat/iter-2026-12），runtime 目录被 .gitignore 忽略
/opt/wscf/wscf/config/      # config.yaml / portal.env / service_registry.yaml / service_registry.target.yaml
/opt/wscf/wscf/web-dist/    # admin / screen 构建产物
/opt/wscf/wscf/models/      # bge-m3 / SenseVoiceSmall / emotion2vec_plus_base / qwen2.5-7b-instruct-awq / Qwen3-4B-AWQ
/opt/wscf/wscf/data/        # clips（7天音频）、faiss、emotion_baselines、shadow
/opt/wscf/venv              # Python 3.11.9（portal/中心依赖）；待建 /opt/wscf/vllm-venv（vllm+torch CUDA）
/opt/wscf/pgdata            # 系统 PostgreSQL 18（postgresql-18.service）
/opt/wscf/pgdata-wscf       # 过渡期用户态 PG（迁移准备阶段使用；系统 PG 接管后停用）
```

## 首次安装（root）
```bash
sudo bash /opt/wscf/wscf/deploy/center-147/install_center_147.sh
sudo bash /opt/wscf/wscf/deploy/center-147/restore_db_147.sh <wscf_portal-YYYYMMDD.dump>
sudo systemctl enable --now wscf-svc-asr wscf-svc-emotion wscf-svc-vector wscf-svc-grading wscf-portal-admin wscf-portal-screen wscf-portal-ingest
```

## 服务
- systemd（root 安装）：wscf-svc-grading / wscf-svc-vector / wscf-portal-admin / wscf-portal-screen / wscf-portal-ingest；`vllm.service`、`wscf-vllm-4b.service` 待算力卡与 `/opt/wscf/vllm-venv` 就绪后启用。
- 过渡期（无 sudo 前）曾使用 `wscf_whpa` 用户态 unit（`~/.config/systemd/user/wscf-*.service`）；安装 system 单元脚本会自动停用并 disable。
- 大屏 SSE：重启用 `systemctl stop --no-block wscf-portal-screen` → 等 2s → kill → start，勿直接 restart。

## 配置
- `config/config.yaml`：中心/判级配置；`llm.base_url` 过渡期指向 `http://192.168.1.142:8000/v1`，卡到后改 `http://127.0.0.1:8000/v1`；`llm.secondary.base_url` 目前 `http://192.168.1.156:8000/v1`（4B）。
- `config/portal.env`：`WSCF_CENTER_API=http://127.0.0.1:8080`、`WSCF_EDGE_API=http://192.168.1.156:8765`、DSN 本机。
- `config/service_registry.yaml`：过渡期（ASR/情绪/LLM 仍指向 .142）；`config/service_registry.target.yaml`：目标（ASR/情绪在 .156，vector/llm/grading 本地）。切换时覆盖。
- 密钥/token 不写入仓库与文档；`config/admin.token`、`portal.env` 权限 600。

## 待办（切换前）
- 算力卡到位：装驱动 + 建 `/opt/wscf/vllm-venv`（vllm/torch CUDA）→ 起 `vllm.service`（7B）→ 视卡容量决定 4B 本地(:8001)或留 .156 → 改 config.base_url。
- .156 起 ASR/情绪（复制 emotion2vec 模型 + 安装 systemd），停止 .142 的 asr/emotion；.147 registry 切 target。
- 切换窗口：冻结写入 → 从 .156 重新 pg_dump → restore_db_147 → 起中心服务 → 停 .156 portal/portal-ingest/PG → edge.yaml `center_url` 改 `http://192.168.1.147:8080` → 重启 .156 edge → 验证 8501/8502/复核页/板子/音频 → 收尾。
- 详见 `plan/迁移执行与代码上线流程-2026-12-22.md`。
