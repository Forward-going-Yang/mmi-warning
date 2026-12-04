PY := python3.12
VENV := .venv
ACT := . $(VENV)/bin/activate &&
CONFIG ?= config/config.yaml
API ?= http://127.0.0.1:8080

.PHONY: help venv install install-edge smoke center edge console demo ingest-demo test lint clean

help:
	@echo "targets:"
	@echo "  venv / install / install-edge  环境准备"
	@echo "  smoke                          环境自检（LLM/ASR/情绪/向量）"
	@echo "  center / edge / console        启动服务"
	@echo "  demo / ingest-demo             演示样例注入"
	@echo "  test / lint                    测试与检查"

venv:
	$(PY) -m venv $(VENV)
	$(ACT) pip install -U pip

install: venv
	$(ACT) pip install -r requirements.txt

install-edge: venv
	$(ACT) pip install -r requirements-edge.txt

smoke:
	$(ACT) WSCF_CONFIG=$(CONFIG) python scripts/smoke.py

center:
	$(ACT) WSCF_CONFIG=$(CONFIG) uvicorn app.main:app --host 0.0.0.0 --port 8080

edge:
	$(ACT) python -m edge.main --config edge.yaml

console:
	$(ACT) WSCF_CONFIG=$(CONFIG) streamlit run app/console.py --server.port 8501

demo:
	$(ACT) python demo-inputs/scripts/run_demo.py

ingest-demo:
	$(ACT) python scripts/ingest_demo.py --url $(API)

test:
	$(ACT) pytest -q

lint:
	$(ACT) ruff check . && ruff format --check .

clean:
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
	rm -rf .pytest_cache