import json
import os
import time
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Final

import httpx
from filelock import FileLock
from pydantic import JsonValue, TypeAdapter, ValidationError

from litellm._logging import verbose_logger
from litellm.constants import HTTP_HANDLER_CONNECT_TIMEOUT_SECONDS
from litellm.litellm_core_utils.asyncify import can_block_current_thread
from litellm.litellm_core_utils.private_json import write_private_json
from litellm.litellm_core_utils.request_timeout_resolver import get_configured_request_timeout
from litellm.llms.custom_httpx.http_handler import get_httpx_client

from .common_utils import (
    CHATGPT_API_BASE,
    CHATGPT_AUTH_BASE,
    CHATGPT_CLIENT_ID,
    CHATGPT_DEVICE_CODE_URL,
    CHATGPT_DEVICE_TOKEN_URL,
    CHATGPT_DEVICE_VERIFY_URL,
    CHATGPT_OAUTH_TOKEN_URL,
    GetAccessTokenError,
    GetDeviceCodeError,
    JsonObject,
    RefreshAccessTokenError,
    decode_jwt_claims,
    extract_chatgpt_account_id,
)

if TYPE_CHECKING:
    from litellm.types.router import GenericLiteLLMParams

TOKEN_EXPIRY_SKEW_SECONDS: Final = 60
TOKEN_REFRESH_TIMEOUT_SECONDS: Final = 30
DEVICE_CODE_TIMEOUT_SECONDS: Final = 15 * 60
DEVICE_CODE_COOLDOWN_SECONDS: Final = 5 * 60
DEVICE_CODE_POLL_SLEEP_SECONDS: Final = 5

_JSON_OBJECT_ADAPTER: Final = TypeAdapter(JsonObject)


def _optional_str(value: JsonValue | None) -> str | None:
    return value if isinstance(value, str) else None


def get_chatgpt_auth_file(
    litellm_params: "Mapping[str, object] | GenericLiteLLMParams | None",
) -> str | None:
    if litellm_params is None:
        return None
    value: Final = (
        litellm_params.get("chatgpt_auth_file")
        if isinstance(litellm_params, Mapping)
        else litellm_params.chatgpt_auth_file
    )
    if not isinstance(value, str) or not value:
        return None
    return os.path.abspath(os.path.expanduser(value))


@lru_cache(maxsize=128)
def get_cached_authenticator(auth_file: str) -> "Authenticator":
    return Authenticator(auth_file=auth_file)


def resolve_chatgpt_authenticator(
    litellm_params: "Mapping[str, object] | GenericLiteLLMParams | None", default: "Authenticator"
) -> "Authenticator":
    auth_file: Final = get_chatgpt_auth_file(litellm_params)
    return get_cached_authenticator(auth_file) if auth_file else default


def _token_refresh_timeout() -> httpx.Timeout:
    configured: Final = get_configured_request_timeout()
    seconds: Final = (
        TOKEN_REFRESH_TIMEOUT_SECONDS if configured is None else min(configured, TOKEN_REFRESH_TIMEOUT_SECONDS)
    )
    return httpx.Timeout(seconds, connect=HTTP_HANDLER_CONNECT_TIMEOUT_SECONDS)


class Authenticator:
    def __init__(self, auth_file: str | None = None) -> None:
        default_auth_file: Final = os.path.join(
            os.getenv("CHATGPT_TOKEN_DIR", os.path.expanduser("~/.config/litellm/chatgpt")),
            os.getenv("CHATGPT_AUTH_FILE", "auth.json"),
        )
        self.auth_file = os.path.abspath(os.path.expanduser(auth_file or default_auth_file))
        self.token_dir = os.path.dirname(self.auth_file)

    def get_api_base(self) -> str:
        return os.getenv("CHATGPT_API_BASE") or os.getenv("OPENAI_CHATGPT_API_BASE") or CHATGPT_API_BASE

    def get_access_token(self) -> str:
        access_token: Final = self.get_existing_access_token()
        if access_token:
            return access_token

        if not can_block_current_thread():
            raise GetAccessTokenError(
                message=(
                    "ChatGPT device-code login needs a human and cannot run inside a running event loop "
                    "or a worker thread. Use AI Subscriptions in the proxy dashboard, or log in outside the proxy with "
                    '`python -c "from litellm.llms.chatgpt.authenticator import Authenticator; '
                    'Authenticator().get_access_token()"` and mount the resulting auth.json into the proxy, '
                    "or set CHATGPT_TOKEN_DIR to a directory that already holds it."
                ),
                status_code=401,
            )

        cooldown_remaining: Final = self._get_device_code_cooldown_remaining(self.read_auth_record())
        if cooldown_remaining > 0:
            token: Final = self._wait_for_access_token(cooldown_remaining)
            if token:
                return token

        tokens: Final = self._login_device_code()
        return tokens["access_token"]

    def lock_auth_file(self) -> FileLock:
        self._ensure_token_dir()
        return FileLock(f"{self.auth_file}.lock", timeout=10, mode=0o600)

    def get_existing_access_token(self) -> str | None:
        record: Final = self.read_auth_record() or {}
        access_token: Final = _optional_str(record.get("access_token"))
        if access_token and not self._is_token_expired(record, access_token):
            return access_token
        if not _optional_str(record.get("refresh_token")):
            return None
        with self.lock_auth_file():
            current: Final = self.read_auth_record() or {}
            saved_token: Final = _optional_str(current.get("access_token"))
            if saved_token and not self._is_token_expired(current, saved_token):
                return saved_token
            refresh_token: Final = _optional_str(current.get("refresh_token"))
            if not refresh_token:
                return None
            try:
                return self._refresh_tokens(refresh_token)["access_token"]
            except RefreshAccessTokenError:
                verbose_logger.warning("ChatGPT refresh token failed, re-login required")
                return None

    def get_account_id(self, access_token: str | None = None) -> str | None:
        return self._account_id(access_token, persist_derived=True)

    def read_account_id(self, access_token: str | None = None) -> str | None:
        return self._account_id(access_token, persist_derived=False)

    def _account_id(self, access_token: str | None, persist_derived: bool) -> str | None:
        auth_data: Final = self.read_auth_record()
        if access_token and (not auth_data or auth_data.get("access_token") != access_token):
            return extract_chatgpt_account_id(access_token)
        if not auth_data:
            return None
        account_id: Final = _optional_str(auth_data.get("account_id"))
        if account_id:
            return account_id
        id_token: Final = auth_data.get("id_token")
        saved_access_token: Final = auth_data.get("access_token")
        derived: Final = extract_chatgpt_account_id(_optional_str(id_token or saved_access_token))
        if derived and persist_derived:
            with self.lock_auth_file():
                if self.read_auth_record() == auth_data:
                    self._write_auth_file({**auth_data, "account_id": derived})
        return derived

    def _ensure_token_dir(self) -> None:
        os.makedirs(self.token_dir, mode=0o700, exist_ok=True)

    def read_auth_record(self) -> JsonObject | None:
        try:
            with open(self.auth_file, "r") as f:
                return _JSON_OBJECT_ADAPTER.validate_python(json.load(f))
        except OSError:
            return None
        except (json.JSONDecodeError, ValidationError):
            verbose_logger.warning("Invalid ChatGPT auth file")
            return None

    def _write_auth_file(self, data: JsonObject) -> None:
        self._ensure_token_dir()
        write_private_json(self.auth_file, data)

    def _is_token_expired(self, auth_data: JsonObject, access_token: str) -> bool:
        stored_expires_at: Final = auth_data.get("expires_at")
        if isinstance(stored_expires_at, (int, float)):
            return time.time() >= float(stored_expires_at) - TOKEN_EXPIRY_SKEW_SECONDS
        derived_expires_at: Final = self._get_expires_at(access_token)
        if derived_expires_at is None:
            return True
        return time.time() >= float(derived_expires_at) - TOKEN_EXPIRY_SKEW_SECONDS

    def _get_expires_at(self, token: str) -> int | None:
        exp: Final = decode_jwt_claims(token).get("exp")
        if isinstance(exp, (int, float)):
            return int(exp)
        return None

    def _login_device_code(self) -> dict[str, str]:
        cooldown_remaining: Final = self._get_device_code_cooldown_remaining(self.read_auth_record())
        if cooldown_remaining > 0:
            token: Final = self._wait_for_access_token(cooldown_remaining)
            if token:
                return {"access_token": token}

        device_code: Final = self.request_device_code()
        self._record_device_code_request()
        print(  # noqa: T201
            "Sign in with ChatGPT using device code:\n"
            f"1) Visit {CHATGPT_DEVICE_VERIFY_URL}\n"
            f"2) Enter code: {device_code['user_code']}\n"
            "Device codes are a common phishing target. Never share this code.",
            flush=True,
        )
        auth_code: Final = self._poll_for_authorization_code(device_code)
        tokens: Final = self._exchange_code_for_tokens(auth_code)
        auth_data: Final = self._build_auth_record(tokens)
        self._write_auth_file(auth_data)
        return tokens

    def request_device_code(self) -> dict[str, str]:
        try:
            client: Final = get_httpx_client()
            resp: Final = client.post(
                CHATGPT_DEVICE_CODE_URL,
                json={"client_id": CHATGPT_CLIENT_ID},
                timeout=_token_refresh_timeout(),
            )
            resp.raise_for_status()
            data: Final = _JSON_OBJECT_ADAPTER.validate_python(resp.json())
        except httpx.HTTPStatusError as exc:
            raise GetDeviceCodeError(
                message=f"Failed to request device code: {exc}",
                status_code=exc.response.status_code,
            )
        except Exception as exc:
            raise GetDeviceCodeError(
                message=f"Failed to request device code: {exc}",
                status_code=400,
            )

        device_auth_id: Final = _optional_str(data.get("device_auth_id"))
        user_code: Final = _optional_str(data.get("user_code") or data.get("usercode"))
        interval: Final = data.get("interval")
        if not device_auth_id or not user_code:
            raise GetDeviceCodeError(
                message="Device code response missing fields",
                status_code=400,
            )
        return {
            "device_auth_id": device_auth_id,
            "user_code": user_code,
            "interval": str(interval or "5"),
        }

    def _poll_device_code_once(self, device_auth_id: str, user_code: str) -> dict[str, str] | None:
        try:
            response: Final = get_httpx_client().post(
                CHATGPT_DEVICE_TOKEN_URL,
                json={"device_auth_id": device_auth_id, "user_code": user_code},
                timeout=_token_refresh_timeout(),
            )
            data: Final = _JSON_OBJECT_ADAPTER.validate_python(response.json())
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (403, 404):
                return None
            raise GetAccessTokenError(message="ChatGPT device authorization failed", status_code=502) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise GetAccessTokenError(message="ChatGPT device authorization failed", status_code=502) from exc

        authorization_code: Final = _optional_str(data.get("authorization_code"))
        code_challenge: Final = _optional_str(data.get("code_challenge"))
        code_verifier: Final = _optional_str(data.get("code_verifier"))
        if not authorization_code or not code_challenge or not code_verifier:
            raise GetAccessTokenError(message="Incomplete ChatGPT device authorization", status_code=502)
        return {
            "authorization_code": authorization_code,
            "code_challenge": code_challenge,
            "code_verifier": code_verifier,
        }

    def _poll_for_authorization_code(self, device_code: dict[str, str]) -> dict[str, str]:
        interval: Final = max(int(device_code.get("interval", "5")), DEVICE_CODE_POLL_SLEEP_SECONDS)
        deadline: Final = time.time() + DEVICE_CODE_TIMEOUT_SECONDS
        while time.time() < deadline:
            if code := self._poll_device_code_once(device_code["device_auth_id"], device_code["user_code"]):
                return code
            time.sleep(interval)
        raise GetAccessTokenError(message="Timed out waiting for device authorization", status_code=408)

    def finish_device_login(self, device_auth_id: str, user_code: str) -> bool:
        code: Final = self._poll_device_code_once(device_auth_id, user_code)
        if code is None:
            return False
        self._write_auth_file(self._build_auth_record(self._exchange_code_for_tokens(code)))
        return True

    def clear_auth_record(self) -> None:
        Path(self.auth_file).unlink(missing_ok=True)

    def _exchange_code_for_tokens(self, code_data: dict[str, str]) -> dict[str, str]:
        try:
            client: Final = get_httpx_client()
            redirect_uri: Final = f"{CHATGPT_AUTH_BASE}/deviceauth/callback"
            body: Final = {
                "grant_type": "authorization_code",
                "code": code_data["authorization_code"],
                "redirect_uri": redirect_uri,
                "client_id": CHATGPT_CLIENT_ID,
                "code_verifier": code_data["code_verifier"],
            }
            resp: Final = client.post(
                CHATGPT_OAUTH_TOKEN_URL,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=body,
                timeout=_token_refresh_timeout(),
            )
            resp.raise_for_status()
            data: Final = _JSON_OBJECT_ADAPTER.validate_python(resp.json())
        except httpx.HTTPStatusError as exc:
            raise GetAccessTokenError(
                message=f"Token exchange failed: {exc}",
                status_code=exc.response.status_code,
            )
        except Exception as exc:
            raise GetAccessTokenError(
                message=f"Token exchange failed: {exc}",
                status_code=400,
            )

        access_token: Final = _optional_str(data.get("access_token"))
        refresh_token: Final = _optional_str(data.get("refresh_token"))
        id_token: Final = _optional_str(data.get("id_token"))
        if not access_token or not refresh_token or not id_token:
            raise GetAccessTokenError(
                message="Token exchange response missing fields",
                status_code=400,
            )
        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "id_token": id_token,
        }

    def _refresh_tokens(self, refresh_token: str) -> dict[str, str]:
        try:
            client: Final = get_httpx_client()
            resp: Final = client.post(
                CHATGPT_OAUTH_TOKEN_URL,
                json={
                    "client_id": CHATGPT_CLIENT_ID,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "scope": "openid profile email",
                },
                timeout=_token_refresh_timeout(),
            )
            resp.raise_for_status()
            data: Final = _JSON_OBJECT_ADAPTER.validate_python(resp.json())
        except httpx.HTTPStatusError as exc:
            raise RefreshAccessTokenError(
                message=f"Refresh token failed: {exc}",
                status_code=exc.response.status_code,
            )
        except Exception as exc:
            raise RefreshAccessTokenError(
                message=f"Refresh token failed: {exc}",
                status_code=400,
            )

        access_token: Final = _optional_str(data.get("access_token"))
        id_token: Final = _optional_str(data.get("id_token"))
        if not access_token or not id_token:
            raise RefreshAccessTokenError(
                message="Refresh response missing fields",
                status_code=400,
            )

        refreshed: Final = {
            "access_token": access_token,
            "refresh_token": _optional_str(data.get("refresh_token")) or refresh_token,
            "id_token": id_token,
        }
        account_id: Final = self.read_account_id()
        auth_data: Final = self._build_auth_record(refreshed)
        self._write_auth_file({**auth_data, "account_id": account_id} if account_id else auth_data)
        return refreshed

    def _build_auth_record(self, tokens: dict[str, str]) -> JsonObject:
        access_token: Final = tokens.get("access_token")
        id_token: Final = tokens.get("id_token")
        expires_at: Final = self._get_expires_at(access_token) if access_token else None
        account_id: Final = extract_chatgpt_account_id(id_token or access_token)
        return {
            "access_token": access_token,
            "refresh_token": tokens.get("refresh_token"),
            "id_token": id_token,
            "expires_at": expires_at,
            "account_id": account_id,
        }

    def _get_device_code_cooldown_remaining(self, auth_data: JsonObject | None) -> float:
        if not auth_data:
            return 0.0
        requested_at: Final = auth_data.get("device_code_requested_at")
        if not isinstance(requested_at, (int, float, str)):
            return 0.0
        try:
            requested_seconds: Final = float(requested_at)
        except (TypeError, ValueError):
            return 0.0
        elapsed: Final = time.time() - requested_seconds
        remaining: Final = DEVICE_CODE_COOLDOWN_SECONDS - elapsed
        return max(0.0, remaining)

    def _record_device_code_request(self) -> None:
        auth_data: Final = self.read_auth_record() or {}
        self._write_auth_file({**auth_data, "device_code_requested_at": time.time()})

    def _wait_for_access_token(self, timeout_seconds: float) -> str | None:
        deadline: Final = time.time() + timeout_seconds
        while time.time() < deadline:
            auth_data = self.read_auth_record()
            if auth_data:
                access_token = _optional_str(auth_data.get("access_token"))
                if access_token and not self._is_token_expired(auth_data, access_token):
                    return access_token
            sleep_for = min(DEVICE_CODE_POLL_SLEEP_SECONDS, max(0.0, deadline - time.time()))
            if sleep_for <= 0:
                break
            time.sleep(sleep_for)
        return None
