from pathlib import Path
from typing import Final

import httpx
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from litellm.litellm_core_utils.private_json import write_private_json
from litellm.llms.chatgpt.authenticator import DEVICE_CODE_TIMEOUT_SECONDS, Authenticator
from litellm.llms.chatgpt.common_utils import (
    CHATGPT_DEVICE_CODE_URL,
    CHATGPT_DEVICE_TOKEN_URL,
    CHATGPT_OAUTH_TOKEN_URL,
)
from litellm.llms.chatgpt.subscription import ChatGPTSubscription
from litellm.proxy._types import LitellmUserRoles, UserAPIKeyAuth
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
from litellm.proxy.management_endpoints.chatgpt_subscription import get_subscription, router

_ENDPOINT: Final = "/chatgpt/subscription"
_USAGE_URL: Final = "https://chatgpt.com/backend-api/wham/usage"


def make_app(auth_file: Path, now: float, role: LitellmUserRoles = LitellmUserRoles.PROXY_ADMIN) -> TestClient:
    app: Final = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_subscription] = lambda: ChatGPTSubscription(
        Authenticator(auth_file=str(auth_file)), clock=lambda: now
    )
    app.dependency_overrides[user_api_key_auth] = lambda: UserAPIKeyAuth(user_role=role)
    return TestClient(app)


@respx.mock
def test_device_login_can_finish_on_another_worker_without_exposing_credentials(tmp_path: Path) -> None:
    auth_file: Final = tmp_path / "auth.json"
    respx.post(CHATGPT_DEVICE_CODE_URL).respond(
        json={
            "device_auth_id": "private-device-id",
            "user_code": "sample-code",
            "interval": 12,
        }
    )
    poll_route: Final = respx.post(CHATGPT_DEVICE_TOKEN_URL).mock(
        side_effect=[
            httpx.Response(404),
            httpx.Response(
                200,
                json={
                    "authorization_code": "provider-code",
                    "code_challenge": "challenge",
                    "code_verifier": "verifier",
                },
            ),
        ]
    )
    respx.post(CHATGPT_OAUTH_TOKEN_URL).respond(
        json={
            "access_token": "provider-access",
            "refresh_token": "provider-refresh",
            "id_token": "provider-id",
        }
    )
    starter: Final = make_app(auth_file, 1_000)
    start: Final = starter.post(_ENDPOINT, json={"action": "connect"})
    assert start.status_code == 200
    assert start.headers["Cache-Control"] == "no-store"
    assert start.json()["login"]["code"] == "sample-code"
    assert "private-device-id" not in start.text
    action: Final = {"action": "poll", "attempt_id": start.json()["login"]["attempt_id"]}

    assert make_app(auth_file, 1_011).post(_ENDPOINT, json=action).json()["login"] is not None
    assert poll_route.call_count == 0
    assert make_app(auth_file, 1_012).post(_ENDPOINT, json=action).json()["login"] is not None
    assert make_app(auth_file, 1_023).post(_ENDPOINT, json=action).json()["login"] is not None
    assert poll_route.call_count == 1
    worker: Final = make_app(auth_file, 1_024)
    finished: Final = worker.post(_ENDPOINT, json=action)
    assert finished.json() == {"connected": True, "email": None, "expires_at": None, "login": None}
    assert "provider-access" not in finished.text
    assert "provider-refresh" not in finished.text
    saved: Final = Authenticator(auth_file=str(auth_file)).read_auth_record()
    assert saved is not None and saved["access_token"] == "provider-access"
    assert worker.post(_ENDPOINT, json={"action": "disconnect"}).json()["connected"] is False
    assert not auth_file.exists()


@respx.mock
def test_cancelled_sign_in_does_not_poll_or_remove_the_connected_account(tmp_path: Path) -> None:
    auth_file: Final = tmp_path / "auth.json"
    write_private_json(str(auth_file), {"access_token": "existing-account"})
    respx.post(CHATGPT_DEVICE_CODE_URL).respond(json={"device_auth_id": "private", "user_code": "sample"})
    poll_route: Final = respx.post(CHATGPT_DEVICE_TOKEN_URL).respond(404)

    client: Final = make_app(auth_file, 1_000)
    attempt: Final = client.post(_ENDPOINT, json={"action": "connect"}).json()["login"]["attempt_id"]
    other_worker: Final = make_app(auth_file, 1_005)
    assert other_worker.post(_ENDPOINT, json={"action": "cancel", "attempt_id": "old-attempt"}).json()["login"]
    cancelled: Final = other_worker.post(_ENDPOINT, json={"action": "cancel", "attempt_id": attempt})
    assert cancelled.json()["login"] is None
    assert cancelled.json()["connected"] is True
    assert other_worker.post(_ENDPOINT, json={"action": "poll", "attempt_id": attempt}).json()["login"] is None
    assert not poll_route.called


@respx.mock
def test_expired_sign_in_does_not_exchange_an_old_code(tmp_path: Path) -> None:
    auth_file: Final = tmp_path / "auth.json"
    respx.post(CHATGPT_DEVICE_CODE_URL).respond(json={"device_auth_id": "private", "user_code": "sample"})
    poll_route: Final = respx.post(CHATGPT_DEVICE_TOKEN_URL).respond(404)
    start: Final = make_app(auth_file, 1_000).post(_ENDPOINT, json={"action": "connect"})
    attempt: Final = start.json()["login"]["attempt_id"]
    later: Final = make_app(auth_file, 1_000 + DEVICE_CODE_TIMEOUT_SECONDS)

    response: Final = later.post(_ENDPOINT, json={"action": "poll", "attempt_id": attempt})
    assert response.status_code == 200
    assert response.json()["login"] is None
    assert not poll_route.called


@respx.mock
def test_usage_queries_only_the_connected_account_and_returns_quota_windows(tmp_path: Path) -> None:
    auth_file: Final = tmp_path / "auth.json"
    write_private_json(
        str(auth_file),
        {
            "access_token": "provider-access",
            "account_id": "workspace",
            "expires_at": 4_102_444_800,
        },
    )
    upstream: Final = respx.get(_USAGE_URL, headers={"ChatGPT-Account-Id": "workspace"}).respond(
        json={
            "plan_type": "sample-plan",
            "rate_limit": {"primary_window": {"used_percent": 25, "limit_window_seconds": 18_000, "reset_at": 2_000}},
        }
    )
    client: Final = make_app(auth_file, 1_000)
    denied: Final = make_app(auth_file, 1_000, role=LitellmUserRoles.PROXY_ADMIN_VIEW_ONLY)

    assert denied.get(f"{_ENDPOINT}/usage").status_code == 403
    assert denied.post(_ENDPOINT, json={"action": "disconnect"}).status_code == 403
    assert not upstream.called
    response: Final = client.get(f"{_ENDPOINT}/usage")
    assert response.status_code == 200
    assert response.json() == {
        "plan": "sample-plan",
        "windows": [{"used_percent": 25, "limit_window_seconds": 18_000, "reset_at": 2_000}],
    }
