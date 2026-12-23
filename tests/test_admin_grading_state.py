# -*- coding: utf-8 -*-
"""判级热重载管理接口（GET/POST /v1/admin/grading-state）单测。

合同：plan/演示规则热重载-总计划-2026-12-17.md §1.3
任务书：plan/AI-3-规则热重载与合并开关-任务书-2026-12-17.md §1.5/§2

覆盖：token（无/错/对）、非法 JSON、非法字段、非法包 400 且状态不变、
规则包/合并开关热切换、状态文件隔离（不碰生产 var/）。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import grading_runtime  # noqa: E402
from app import main as main_mod  # noqa: E402

ADMIN_HEADER = "X-WSCF-Admin-Token"
ADMIN_STATE_PATH = "/v1/admin/grading-state"
TEST_TOKEN = "pytest-admin-token"


@pytest.fixture()
def admin_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """隔离运行时状态文件 + 管理 token；每条用例互不影响。"""
    state = tmp_path / "grading_runtime.yaml"
    for key in grading_runtime.STATE_ENV_KEYS:
        monkeypatch.setenv(key, str(state))
    monkeypatch.setenv("WSCF_ADMIN_TOKEN", TEST_TOKEN)
    monkeypatch.delenv("WSCF_GRADING_PACKS_DIR", raising=False)
    monkeypatch.delenv("WSCF_RULE_PACKS_DIR", raising=False)
    grading_runtime.set_startup_config(merge_enabled=False)
    grading_runtime.reset_cache()
    yield state
    grading_runtime.reset_cache()


@pytest.fixture()
def client(admin_env: Path) -> TestClient:
    return TestClient(main_mod.app)


def _headers(token: str = TEST_TOKEN) -> Dict[str, str]:
    return {ADMIN_HEADER: token}


def _state_file_payload(path: Path) -> Dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


class TestAdminAuth:
    def test_missing_header_401(self, client: TestClient) -> None:
        response = client.get(ADMIN_STATE_PATH)
        assert response.status_code == 401
        body = response.json()
        assert body["ok"] is False
        assert body["error"]["code"] == "E_ADMIN_AUTH"

    def test_server_without_token_fails_closed(
        self, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 服务端未配置 token：拒绝一切请求（失败关闭，不可绕过）。
        monkeypatch.delenv("WSCF_ADMIN_TOKEN", raising=False)
        monkeypatch.setattr(main_mod, "ADMIN_TOKEN_PATH", tmp_path / "no.token")
        response = client.get(ADMIN_STATE_PATH, headers=_headers("anything"))
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "E_ADMIN_TOKEN_MISSING"

    def test_wrong_token_401(self, client: TestClient) -> None:
        response = client.get(ADMIN_STATE_PATH, headers=_headers("wrong"))
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "E_ADMIN_AUTH"

    def test_post_without_token_does_not_change_state(self, client: TestClient, admin_env: Path) -> None:
        response = client.post(ADMIN_STATE_PATH, json={"rule_pack": "demo_bug"})
        assert response.status_code == 401
        assert grading_runtime.get_state()["rule_pack"] == "prod"
        assert not admin_env.exists()

    def test_token_file_fallback(self, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        token_file = tmp_path / "admin.token"
        token_file.write_text("# 管理 token\nfile-token\n", encoding="utf-8")
        monkeypatch.delenv("WSCF_ADMIN_TOKEN", raising=False)
        monkeypatch.setattr(main_mod, "ADMIN_TOKEN_PATH", token_file)
        assert client.get(ADMIN_STATE_PATH).status_code == 401
        response = client.get(ADMIN_STATE_PATH, headers=_headers("file-token"))
        assert response.status_code == 200

    def test_no_jwt_required(self, client: TestClient) -> None:
        # 只带管理 token、不带 Authorization/JWT 也应放行（auth_guard 白名单）。
        response = client.get(ADMIN_STATE_PATH, headers=_headers())
        assert response.status_code == 200


class TestAdminGetState:
    def test_get_default_state(self, client: TestClient) -> None:
        response = client.get(ADMIN_STATE_PATH, headers=_headers())
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        data = body["data"]
        assert data["rule_pack"] == "prod"
        assert data["merge_enabled"] is False
        assert data["guards"] == {"media": True, "quotation": True}
        assert data["reported_max_level"] == 2


class TestAdminPostState:
    def test_switch_rule_pack_and_persist(self, client: TestClient, admin_env: Path) -> None:
        response = client.post(
            ADMIN_STATE_PATH, headers=_headers(), json={"rule_pack": "demo_bug"}
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["rule_pack"] == "demo_bug"
        assert data["guards"] == {"media": False, "quotation": False}
        assert data["reported_max_level"] == 3
        assert data["updated_by"] == "api"
        assert admin_env.is_file()
        assert _state_file_payload(admin_env)["rule_pack"] == "demo_bug"
        # GET 读同一份状态。
        again = client.get(ADMIN_STATE_PATH, headers=_headers()).json()["data"]
        assert again["rule_pack"] == "demo_bug"

    def test_switch_merge_enabled(self, client: TestClient, admin_env: Path) -> None:
        response = client.post(
            ADMIN_STATE_PATH, headers=_headers(), json={"merge_enabled": True}
        )
        assert response.status_code == 200
        assert response.json()["data"]["merge_enabled"] is True
        assert _state_file_payload(admin_env)["merge_enabled"] is True
        off = client.post(
            ADMIN_STATE_PATH, headers=_headers(), json={"merge_enabled": False}
        )
        assert off.status_code == 200
        assert off.json()["data"]["merge_enabled"] is False

    def test_switch_both_fields(self, client: TestClient) -> None:
        response = client.post(
            ADMIN_STATE_PATH,
            headers=_headers(),
            json={"rule_pack": "demo_fixed", "merge_enabled": True},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["rule_pack"] == "demo_fixed"
        assert data["merge_enabled"] is True

    def test_invalid_pack_400_and_state_kept(self, client: TestClient, admin_env: Path) -> None:
        assert client.post(
            ADMIN_STATE_PATH, headers=_headers(), json={"rule_pack": "demo_fixed"}
        ).status_code == 200
        before = grading_runtime.get_state()
        response = client.post(
            ADMIN_STATE_PATH, headers=_headers(), json={"rule_pack": "demo_not_exist"}
        )
        assert response.status_code == 400
        body = response.json()
        assert body["ok"] is False
        assert body["error"]["code"] == "E_ADMIN_BAD_REQUEST"
        assert grading_runtime.get_state() == before
        assert _state_file_payload(admin_env)["rule_pack"] == "demo_fixed"

    def test_empty_body_400(self, client: TestClient) -> None:
        response = client.post(ADMIN_STATE_PATH, headers=_headers(), json={})
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "E_ADMIN_BAD_REQUEST"

    def test_unknown_field_400(self, client: TestClient) -> None:
        response = client.post(
            ADMIN_STATE_PATH, headers=_headers(), json={"bogus": 1}
        )
        assert response.status_code == 400

    def test_wrong_type_400(self, client: TestClient) -> None:
        for payload in ({"merge_enabled": "yes"}, {"rule_pack": 123}):
            response = client.post(ADMIN_STATE_PATH, headers=_headers(), json=payload)
            assert response.status_code == 400, payload

    def test_invalid_json_400(self, client: TestClient) -> None:
        response = client.post(
            ADMIN_STATE_PATH,
            headers={**{ADMIN_HEADER: TEST_TOKEN}, "Content-Type": "application/json"},
            content=b"{not-json",
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "E_INVALID_PAYLOAD"

    def test_state_change_logged(self, client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("INFO", logger="app.grading_runtime"):
            response = client.post(
                ADMIN_STATE_PATH, headers=_headers(), json={"rule_pack": "demo_bug"}
            )
        assert response.status_code == 200
        text = "\n".join(record.getMessage() for record in caplog.records)
        assert "grading_state_change" in text
        assert "demo_bug" in text
        assert "api" in text
