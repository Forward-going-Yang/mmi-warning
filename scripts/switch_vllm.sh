#!/usr/bin/env bash
# 切换中心 vLLM 主模型（生成操作步骤；真正执行需要 sudo，由仓库主人在中心机运行）
# 用法：bash scripts/switch_vllm.sh <模型目录> <服务名> [最大序列数]
# 例：  bash scripts/switch_vllm.sh ~/wscf/models/Qwen3-8B-AWQ qwen3-8b-awq 2
set -euo pipefail
MODEL_DIR="${1:?用法: switch_vllm.sh <模型目录> <服务名> [max_num_seqs]}"
SERVED="${2:?需要服务名}"
SEQS="${3:-2}"
MODEL_DIR="$(cd "$(dirname "$MODEL_DIR")" && pwd)/$(basename "$MODEL_DIR")"

cat <<EOF
# 1) 生成 systemd 覆盖（复制粘贴，需要 sudo）
sudo mkdir -p /etc/systemd/system/vllm.service.d
sudo tee /etc/systemd/system/vllm.service.d/override.conf >/dev/null <<'UNIT'
[Service]
ExecStart=
ExecStart=/home/xb/wscf/.venv/bin/vllm serve $MODEL_DIR \\
  --served-model-name $SERVED \\
  --host 127.0.0.1 --port 8000 \\
  --max-model-len 2048 --gpu-memory-utilization 0.95 --max-num-seqs $SEQS \\
  --no-enable-prefix-caching --attention-backend TRITON_ATTN --enforce-eager
UNIT

# 2) 改配置里的模型名（本脚本可直接改）
cd ~/wscf
sed -i 's/^  model: .*/  model: $SERVED/' config/config.yaml
grep -n 'model:' config/config.yaml | head -2

# 3) 重启并自检
sudo systemctl daemon-reload
sudo systemctl restart vllm wscf-api
sleep 5
curl -s http://127.0.0.1:8080/v1/health

# 4) 回滚（任一失败时）
#    sudo rm -f /etc/systemd/system/vllm.service.d/override.conf
#    sudo systemctl daemon-reload && sudo systemctl restart vllm wscf-api
EOF
