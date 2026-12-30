from collections.abc import Callable
from typing import Annotated, Final, Literal, TypeAlias, TypeVar

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from filelock import Timeout
from pydantic import BaseModel, ConfigDict, Field
from typing_extensions import assert_never

from litellm.llms.chatgpt.authenticator import Authenticator
from litellm.llms.chatgpt.common_utils import ChatGPTAuthError, GetAccessTokenError
from litellm.llms.chatgpt.subscription import ChatGPTSubscription, SubscriptionStatus, SubscriptionUsage
from litellm.proxy._types import LitellmUserRoles, UserAPIKeyAuth
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth

router: Final = APIRouter(prefix="/chatgpt/subscription", tags=["ChatGPT subscription"])
_Result = TypeVar("_Result")


class Connect(BaseModel):
    model_config = ConfigDict(frozen=True)

    action: Literal["connect"]


class PollOrCancel(BaseModel):
    model_config = ConfigDict(frozen=True)

    action: Literal["poll", "cancel"]
    attempt_id: str


class Disconnect(BaseModel):
    model_config = ConfigDict(frozen=True)

    action: Literal["disconnect"]


SubscriptionAction: TypeAlias = Annotated[Connect | PollOrCancel | Disconnect, Field(discriminator="action")]


def get_subscription() -> ChatGPTSubscription:
    return ChatGPTSubscription(Authenticator())


def require_subscription_admin(response: Response, auth: Annotated[UserAPIKeyAuth, Depends(user_api_key_auth)]) -> None:
    if auth.user_role != LitellmUserRoles.PROXY_ADMIN:
        raise HTTPException(403, detail="Only proxy admins can manage the ChatGPT subscription")
    response.headers["Cache-Control"] = "no-store"


Subscription: TypeAlias = Annotated[ChatGPTSubscription, Depends(get_subscription)]


def _run(operation: Callable[[], _Result]) -> _Result:
    try:
        return operation()
    except Timeout as exc:
        raise HTTPException(409, detail="A ChatGPT subscription operation is already in progress") from exc
    except GetAccessTokenError as exc:
        if exc.status_code == 409:
            raise HTTPException(409, detail="Reconnect the ChatGPT account to view its limits") from exc
        raise HTTPException(502, detail="ChatGPT could not complete the authorization request") from exc
    except OSError as exc:
        raise HTTPException(503, detail="The proxy cannot access its ChatGPT credential storage") from exc
    except (ChatGPTAuthError, httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, detail="ChatGPT subscription information is temporarily unavailable") from exc


@router.get("", dependencies=[Depends(require_subscription_admin)])
def chatgpt_subscription_status(subscription: Subscription) -> SubscriptionStatus:
    """Read the default ChatGPT account and active device sign-in on this proxy."""
    return _run(subscription.status)


@router.post("", dependencies=[Depends(require_subscription_admin)])
def chatgpt_subscription_action(body: SubscriptionAction, subscription: Subscription) -> SubscriptionStatus:
    """Start, poll, or cancel device sign-in, or remove the proxy's saved ChatGPT credentials."""
    match body:
        case Connect():
            return _run(subscription.connect)
        case PollOrCancel(action="poll", attempt_id=attempt_id):
            return _run(lambda: subscription.poll(attempt_id))
        case PollOrCancel(attempt_id=attempt_id):
            return _run(lambda: subscription.cancel(attempt_id))
        case Disconnect():
            return _run(subscription.disconnect)
    assert_never(body)


@router.get("/usage", dependencies=[Depends(require_subscription_admin)])
def chatgpt_subscription_usage(subscription: Subscription) -> SubscriptionUsage:
    """Read the connected ChatGPT account's plan and current subscription limits."""
    return _run(subscription.usage)
