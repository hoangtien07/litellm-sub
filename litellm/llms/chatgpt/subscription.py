import time
from collections.abc import Callable
from pathlib import Path
from typing import Final
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field

from litellm.litellm_core_utils.private_json import write_private_bytes
from litellm.llms.custom_httpx.http_handler import get_httpx_client

from .authenticator import DEVICE_CODE_POLL_SLEEP_SECONDS, DEVICE_CODE_TIMEOUT_SECONDS, Authenticator
from .common_utils import CHATGPT_ACCOUNT_ID_HEADER, CHATGPT_DEVICE_VERIFY_URL, GetAccessTokenError, decode_jwt_claims

_USAGE_URL: Final = "https://chatgpt.com/backend-api/wham/usage"


class SubscriptionLogin(BaseModel):
    model_config = ConfigDict(frozen=True)

    attempt_id: str
    code: str
    verification_url: str
    expires_at: float
    interval: int


class SubscriptionStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    connected: bool
    email: str | None = None
    expires_at: float | None = None
    login: SubscriptionLogin | None = None


class _PendingLogin(BaseModel):
    model_config = ConfigDict(frozen=True)

    login: SubscriptionLogin
    device_auth_id: str = Field(repr=False)
    next_poll: float


class SubscriptionWindow(BaseModel):
    model_config = ConfigDict(frozen=True)

    used_percent: float = Field(ge=0)
    limit_window_seconds: int = Field(gt=0)
    reset_at: int | None = None


class _ProviderLimits(BaseModel):
    model_config = ConfigDict(frozen=True)

    primary_window: SubscriptionWindow | None = None
    secondary_window: SubscriptionWindow | None = None


class _ProviderUsage(BaseModel):
    model_config = ConfigDict(frozen=True)

    plan_type: str | None = None
    rate_limit: _ProviderLimits | None = None


class SubscriptionUsage(BaseModel):
    model_config = ConfigDict(frozen=True)

    plan: str | None
    windows: tuple[SubscriptionWindow, ...]


class ChatGPTSubscription:
    def __init__(self, authenticator: Authenticator, clock: Callable[[], float] = time.time) -> None:
        self.authenticator = authenticator
        self.clock = clock
        self.pending_file = Path(f"{authenticator.auth_file}.device.json")

    def _pending(self) -> _PendingLogin | None:
        try:
            pending: Final = _PendingLogin.model_validate_json(self.pending_file.read_bytes())
        except FileNotFoundError:
            return None
        return pending if pending.login.expires_at > self.clock() else None

    def _save_pending(self, pending: _PendingLogin) -> None:
        write_private_bytes(str(self.pending_file), pending.model_dump_json().encode())

    def status(self) -> SubscriptionStatus:
        pending: Final = self._pending()
        record: Final = self.authenticator.read_auth_record() or {}
        token: Final = record.get("id_token") or record.get("access_token")
        email: Final = decode_jwt_claims(token).get("email") if isinstance(token, str) else None
        expiry: Final = record.get("expires_at")
        return SubscriptionStatus(
            connected=bool(record.get("access_token")),
            email=email if isinstance(email, str) else None,
            expires_at=float(expiry) if isinstance(expiry, (int, float)) else None,
            login=pending.login if pending else None,
        )

    def connect(self) -> SubscriptionStatus:
        with self.authenticator.lock_auth_file():
            if self._pending() is not None:
                return self.status()
            device: Final = self.authenticator.request_device_code()
            interval: Final = min(
                DEVICE_CODE_TIMEOUT_SECONDS, max(DEVICE_CODE_POLL_SLEEP_SECONDS, int(device["interval"]))
            )
            now: Final = self.clock()
            login: Final = SubscriptionLogin(
                attempt_id=uuid4().hex,
                code=device["user_code"],
                verification_url=CHATGPT_DEVICE_VERIFY_URL,
                expires_at=now + DEVICE_CODE_TIMEOUT_SECONDS,
                interval=interval,
            )
            self._save_pending(
                _PendingLogin(login=login, device_auth_id=device["device_auth_id"], next_poll=now + interval)
            )
            return self.status()

    def poll(self, attempt_id: str) -> SubscriptionStatus:
        with self.authenticator.lock_auth_file():
            pending: Final = self._pending()
            now: Final = self.clock()
            if pending is None or pending.login.attempt_id != attempt_id or pending.next_poll > now:
                return self.status()
            self._save_pending(pending.model_copy(update={"next_poll": now + pending.login.interval}))
            if self.authenticator.finish_device_login(pending.device_auth_id, pending.login.code):
                self.pending_file.unlink(missing_ok=True)
            return self.status()

    def cancel(self, attempt_id: str) -> SubscriptionStatus:
        with self.authenticator.lock_auth_file():
            pending: Final = self._pending()
            if pending and pending.login.attempt_id == attempt_id:
                self.pending_file.unlink(missing_ok=True)
            return self.status()

    def disconnect(self) -> SubscriptionStatus:
        with self.authenticator.lock_auth_file():
            self.pending_file.unlink(missing_ok=True)
            self.authenticator.clear_auth_record()
            return self.status()

    def usage(self) -> SubscriptionUsage:
        token: Final = self.authenticator.get_existing_access_token()
        if not token:
            raise GetAccessTokenError(message="Reconnect the ChatGPT account to view its limits", status_code=409)
        account_id: Final = self.authenticator.read_account_id(token)
        account_header: Final = {CHATGPT_ACCOUNT_ID_HEADER: account_id} if account_id else {}
        response: Final[httpx.Response] = get_httpx_client().get(
            _USAGE_URL,
            headers={"Authorization": f"Bearer {token}", **account_header},
            timeout=10,
            follow_redirects=False,
        )
        response.raise_for_status()
        usage: Final = _ProviderUsage.model_validate_json(response.content)
        limits: Final = usage.rate_limit or _ProviderLimits()
        return SubscriptionUsage(
            plan=usage.plan_type,
            windows=tuple(window for window in (limits.primary_window, limits.secondary_window) if window is not None),
        )
