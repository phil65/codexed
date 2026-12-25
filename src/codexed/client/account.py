"""Codex app-server client."""

import logging
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, TypeAdapter

from codexed.models import (
    AccountVoiceSettingsReadParams,
    AccountVoiceSettingsReadResponse,
    AccountVoiceSettingsWriteParams,
    CancelLoginAccountParams,
    CancelLoginAccountResponse,
    GetAccountParams,
    GetAccountRateLimitsParams,
    GetAccountRateLimitsResponse,
    GetAccountResponse,
    LoginAccountParams,
    LoginAccountResponse,
    RateLimitSnapshot,
    SendAddCreditsNudgeEmailParams,
)


if TYPE_CHECKING:
    from codexed.client import CodexClient
    from codexed.models import (
        AddCreditsNudgeCreditType,
        CancelLoginAccountStatus,
    )

type LoginType = Literal["apiKey", "chatgpt", "chatgptDeviceCode", "chatgptAuthTokens"]

logger = logging.getLogger(__name__)

DEFAULT_LIMIT_ID = "codex"
"""The bucket of a snapshot without ``limit_id`` (older servers send none)."""


def _merged[M: BaseModel](old: M | None, update: M) -> M:
    """``old`` with the values ``update`` carries (absent and null values are kept)."""
    if old is None:
        return update
    changed: dict[str, Any] = {}
    for name in update.model_fields_set:
        value = getattr(update, name)
        if value is None:
            continue
        previous = getattr(old, name)
        is_model = isinstance(value, BaseModel) and isinstance(previous, type(value))
        changed[name] = _merged(previous, value) if is_model else value
    return old.model_copy(update=changed)


def merge_rate_limits(
    old: RateLimitSnapshot | None, update: RateLimitSnapshot
) -> RateLimitSnapshot:
    """A bucket with the values a sparse ``account/rateLimits/updated`` carries.

    Upstream: "Clients should merge available values into the most recent
    ``account/rateLimits/read`` response", and a null value in a rolling update "does not
    clear a previously observed value". Values the update leaves out or sends as null are
    kept, also within a window.
    """
    return _merged(old, update)


class CodexAccount:
    def __init__(self, client: CodexClient):
        self._client = client
        self.rate_limits: RateLimitSnapshot | None = None
        """Latest rate limits of the single-bucket view: from :meth:`rate_limits_read`,
        with the sparse ``account/rateLimits/updated`` notifications of its bucket merged
        in (:func:`merge_rate_limits`)."""
        self.rate_limits_by_limit_id: dict[str, RateLimitSnapshot] = {}
        """Latest rate limits per bucket (``limit_id``, e.g. ``codex``): from
        :meth:`rate_limits_read`, with each update merged into its bucket."""

    def apply_rate_limits_update(self, update: RateLimitSnapshot) -> None:
        """Merge a sparse ``account/rateLimits/updated`` into the held snapshots."""
        key = update.limit_id or DEFAULT_LIMIT_ID
        bucket = merge_rate_limits(self.rate_limits_by_limit_id.get(key), update)
        self.rate_limits_by_limit_id[key] = bucket
        single = self.rate_limits
        if single is None or (single.limit_id or DEFAULT_LIMIT_ID) == key:
            self.rate_limits = merge_rate_limits(single, update)

    async def read(self, *, refresh_token: bool = False) -> GetAccountResponse:
        """Read account information.

        Args:
            refresh_token: When true, trigger a proactive token refresh

        Returns:
            GetAccountResponse with account info
        """
        params = GetAccountParams(refresh_token=refresh_token)
        result = await self._client.dispatch.send_request("account/read", params)
        return GetAccountResponse.model_validate(result)

    async def login_start(
        self,
        login_type: LoginType,
        *,
        api_key: str | None = None,
        access_token: str | None = None,
        chatgpt_account_id: str | None = None,
    ) -> LoginAccountResponse:
        """Start account login.

        Args:
            login_type: Login type (apiKey, chatgpt, chatgptDeviceCode, chatgptAuthTokens)
            api_key: API key (for apiKey type)
            access_token: Access token (for chatgptAuthTokens type)
            chatgpt_account_id: ChatGPT account ID (for chatgptAuthTokens type)

        Returns:
            LoginAccountResponse with login details
        """
        dct = {
            key: value
            for key, value in {
                "type": login_type,
                "api_key": api_key,
                "access_token": access_token,
                "chatgpt_account_id": chatgpt_account_id,
            }.items()
            if value is not None
        }
        params = TypeAdapter[LoginAccountParams](LoginAccountParams).validate_python(dct)
        result = await self._client.dispatch.send_request("account/login/start", params)
        return TypeAdapter[LoginAccountResponse](LoginAccountResponse).validate_python(result)

    async def login_cancel(self, login_id: str) -> CancelLoginAccountStatus:
        """Cancel an in-progress account login."""
        params = CancelLoginAccountParams(login_id=login_id)
        result = await self._client.dispatch.send_request("account/login/cancel", params)
        response = CancelLoginAccountResponse.model_validate(result)
        return response.status

    async def logout(self) -> None:
        """Logout from the current account."""
        await self._client.dispatch.send_request("account/logout")

    async def rate_limits_read(
        self, *, thread_id: str | None = None
    ) -> GetAccountRateLimitsResponse:
        """Read account rate limits (also updates :attr:`rate_limits`).

        Args:
            thread_id: Read the limits of this loaded thread's model provider (e.g. a
                gateway with ``usage_url``) instead of the default one. Such a read does not
                update :attr:`rate_limits` / :attr:`rate_limits_by_limit_id`: those hold the
                default account, which ``account/rateLimits/updated`` refers to.
        """
        params = GetAccountRateLimitsParams(thread_id=thread_id)
        result = await self._client.dispatch.send_request("account/rateLimits/read", params)
        response = GetAccountRateLimitsResponse.model_validate(result)
        if thread_id is not None:
            return response
        self.rate_limits = response.rate_limits
        buckets = dict(response.rate_limits_by_limit_id or {})
        single = response.rate_limits
        buckets.setdefault(single.limit_id or DEFAULT_LIMIT_ID, single)
        self.rate_limits_by_limit_id = buckets
        return response

    async def send_add_credits_nudge_email(self, credit_type: AddCreditsNudgeCreditType) -> None:
        """Send an add credits nudge email."""
        params = SendAddCreditsNudgeEmailParams(credit_type=credit_type)
        await self._client.dispatch.send_request("account/sendAddCreditsNudgeEmail", params)

    async def voice_settings_read(
        self, *, spoken_language: str | None = None
    ) -> AccountVoiceSettingsReadResponse:
        """Read the ChatGPT account's voice preference (experimental).

        Realtime voice chat uses this voice; ``thread/realtime/start`` has no voice option.

        Args:
            spoken_language: Language for localized voice previews

        Returns:
            The selected voice ID and the available voices (ID, display name, description,
            accent, preview URL)
        """
        params = AccountVoiceSettingsReadParams(spoken_language=spoken_language)
        result = await self._client.dispatch.send_request("account/voiceSettings/read", params)
        return AccountVoiceSettingsReadResponse.model_validate(result)

    async def voice_settings_write(self, voice: str) -> None:
        """Save the ChatGPT account's voice preference (experimental).

        Args:
            voice: A voice ID from :meth:`voice_settings_read`
        """
        params = AccountVoiceSettingsWriteParams(voice=voice)
        await self._client.dispatch.send_request("account/voiceSettings/write", params)


if __name__ == "__main__":
    import asyncio

    from codexed.client import CodexClient

    async def main():
        client = CodexClient()
        async with client:
            response = await client.account.read()
            print(response)

    asyncio.run(main())
