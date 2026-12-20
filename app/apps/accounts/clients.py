"""USSO client wrappers using the official ``usso`` package."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx
from usso.client import AsyncUssoClient as OfficialAsyncUssoClient
from usso.schemas import UserResponse

from apps.accounts.schemas import Profile
from server.config import Settings

logger = logging.getLogger(__name__)

_USSO_MAX_RETRIES = 2
_USSO_RETRY_STATUSES = frozenset({502, 503, 504})
_USSO_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})


_MESSENGER_ID_TYPES = frozenset({"telegram_id", "bale_id"})


def _stage_identifier(identifier_type: str, identifier: str) -> str:
    """Return the throwaway stage identity for a messenger id (no-op in production).

    USSO accepts only numeric messenger ids, so the id gets a ``99<salt>`` prefix.
    Real ids are far below that range, so the two never collide.
    """
    salt = Settings.stage_identity_salt
    if not salt or identifier_type not in _MESSENGER_ID_TYPES:
        return identifier
    prefix = f"99{salt}0"
    if identifier.startswith(prefix):
        return identifier
    return f"{prefix}{identifier}"


class RetryingUssoClient(OfficialAsyncUssoClient):
    """USSO client that rides out brief gateway 5xx and connection blips.

    Connection failures are retried for every method (nothing was sent). 502/503/504
    are retried only for idempotent methods so a half-applied POST is never repeated.
    """

    async def send(self, request: httpx.Request, **kwargs: object) -> httpx.Response:
        """Send *request*, retrying transient failures with exponential backoff."""
        idempotent = request.method in _USSO_IDEMPOTENT_METHODS
        for attempt in range(_USSO_MAX_RETRIES + 1):
            last = attempt == _USSO_MAX_RETRIES
            try:
                resp = await super().send(request, **kwargs)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if last:
                    raise
            else:
                if last or not (
                    idempotent and resp.status_code in _USSO_RETRY_STATUSES
                ):
                    return resp
                await resp.aclose()
            delay = 0.5 * (2**attempt)
            logger.warning(
                "usso retry %s %s attempt=%d/%d delay=%.1fs",
                request.method,
                request.url.path,
                attempt + 1,
                _USSO_MAX_RETRIES,
                delay,
            )
            await asyncio.sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover


class UssoAccountsClient:
    """Thin composition over the official USSO async client."""

    def __init__(self, client: OfficialAsyncUssoClient) -> None:
        """Wrap the official USSO async client."""
        self._client = client

    async def get_user_by_identifier(
        self,
        identifier_type: str,
        identifier: str,
    ) -> UserResponse | None:
        """Look up a user by identifier without creating one."""
        identifier = _stage_identifier(identifier_type, identifier)
        users = await self._client.get_users({
            "identifier_type": identifier_type,
            "identifier": identifier,
        })
        return users[0] if users else None

    async def get_or_create_user_by_identifier(
        self,
        identifier_type: str,
        identifier: str,
        referrer_code: str | None = None,
    ) -> UserResponse:
        """Look up or create a user by identifier."""
        identifier = _stage_identifier(identifier_type, identifier)
        existing = await self.get_user_by_identifier(identifier_type, identifier)
        if existing:
            return existing
        data = {
            "identifier_type": identifier_type,
            "identifier": identifier,
        }
        if referrer_code:
            data["referral_code"] = referrer_code
        return await self._client.create_users(data)

    async def get_my_referral_code(self, user_id: str) -> str | None:
        """Get or create a user's referral code, or return None if unavailable."""
        try:
            resp = await self._client.get(
                "/api/sso/v1/referrals",
                params={"user_id": user_id},
                timeout=20,
            )
            resp.raise_for_status()
            data = resp.json()
            items = data.get("items", []) if isinstance(data, dict) else data
            if items:
                referral = items[0]
            else:
                resp = await self._client.post(
                    "/api/sso/v1/referrals",
                    json={"user_id": user_id},
                )
                resp.raise_for_status()
                referral = resp.json()
            return referral.get("code")
        except Exception:
            logger.exception("Failed to fetch referral code for user %s", user_id)
            return None

    async def link_identifier(
        self,
        user_uid: str,
        identifier_type: str,
        identifier: str,
        meta_data: dict | None = None,
    ) -> None:
        """Attach an additional identifier (e.g. phone) to a user."""
        identifier = _stage_identifier(identifier_type, identifier)
        payload: dict = {"type": identifier_type, "identifier": identifier}
        if meta_data is not None:
            payload["meta_data"] = meta_data
        resp = await self._client.post(
            f"/api/sso/v1/users/{user_uid}/identifiers",
            json=payload,
        )
        resp.raise_for_status()

    async def list_identifiers(self, user_uid: str) -> list[dict]:
        """Return a user's durable USSO identifiers for reconciliation."""
        resp = await self._client.get(
            f"/api/sso/v1/users/{user_uid}/identifiers",
            params={"offset": 0, "limit": 100},
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json()
        return payload.get("items", []) if isinstance(payload, dict) else []

    async def ensure_identifier(
        self,
        user_uid: str,
        identifier_type: str,
        identifier: str,
        meta_data: dict | None = None,
    ) -> None:
        """
        Attach an identifier, accepting an already-linked exact match only.

        ``meta_data`` carries messenger profile data such as the username.
        USSO also refreshes it on an already-linked identifier before
        answering 409, so re-linking keeps the username current.

        The user-create endpoint accepts one primary identifier. Messenger and
        phone identities must therefore be reconciled through the dedicated
        identifier endpoint. A 409 is safe only when the existing identifier
        belongs to this user with the same type and value.
        """
        identifier = _stage_identifier(identifier_type, identifier)
        try:
            await self.link_identifier(
                user_uid, identifier_type, identifier, meta_data=meta_data
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 409:
                raise
        else:
            return

        identifiers = await self.list_identifiers(user_uid)
        if any(
            item.get("type") == identifier_type
            and item.get("identifier") == identifier
            for item in identifiers
        ):
            return
        raise RuntimeError(
            f"Identifier conflict for {identifier_type}={identifier} on user {user_uid}"
        )

    async def create_team_workspace(self, name: str, *, owner_id: str) -> dict:
        """
        Create an org-style shared workspace owned by ``owner_id`` (no KYC).

        The key needs unscoped ``admin:sso/workspace``, so USSO takes the
        admin provision path: it checks the owner exists, records
        ``owner_id`` and adds that user as CEO in the same call, removing the
        workspace if that fails. The service account itself never joins.
        A USSO without owner support ignores the field; the answer then has
        no matching ``owner_id`` and the caller must attach the owner.
        """
        resp = await self._client.post(
            "/api/sso/v1/workspaces",
            json={"name": name, "owner_id": owner_id},
        )
        resp.raise_for_status()
        return resp.json()

    async def delete_workspace(self, workspace_id: str) -> None:
        """Delete a workspace (used to undo a half-made team workspace)."""
        resp = await self._client.delete(f"/api/sso/v1/workspaces/{workspace_id}")
        resp.raise_for_status()

    async def get_personal_workspace(
        self, *, user_id: str, tenant_id: str | None = None
    ) -> dict | None:
        """
        Find the canonical personal workspace for a user.

        USSO auto-provisions personal workspaces with ``uid == user_id``.
        The bot authenticates as a service account, so ``/workspaces/mine``
        is useless here; we list workspaces and pick the one whose uid
        matches the end user. Never return another user's personal
        workspace (older code took ``candidates[0]`` and poisoned bots).
        """
        resp = await self._client.get(
            "/api/sso/v1/workspaces",
            params={"offset": 0, "limit": 100},
            timeout=20,
        )
        resp.raise_for_status()
        items = resp.json().get("items", [])
        for item in items:
            if item.get("uid") != user_id:
                continue
            if tenant_id and item.get("tenant_id") != tenant_id:
                continue
            meta = item.get("meta_data") or {}
            if meta.get("kind") and meta.get("kind") != "personal":
                continue
            return item
        return None

    async def add_workspace_member(
        self, workspace_id: str, user_id: str, role: str = "member"
    ) -> dict:
        """Add a user to a workspace with the given role."""
        resp = await self._client.post(
            f"/api/sso/v1/workspaces/{workspace_id}/members",
            json={"user_id": user_id, "role": role},
        )
        resp.raise_for_status()
        return resp.json()

    async def remove_workspace_member(self, workspace_id: str, user_id: str) -> None:
        """Remove a user from a workspace."""
        resp = await self._client.delete(
            f"/api/sso/v1/workspaces/{workspace_id}/members/{user_id}"
        )
        resp.raise_for_status()

    async def list_workspace_members(self, workspace_id: str) -> list[dict]:
        """List members of a workspace."""
        resp = await self._client.get(
            f"/api/sso/v1/workspaces/{workspace_id}/users", timeout=20
        )
        resp.raise_for_status()
        return resp.json().get("items", [])

    async def get_profile(self, user_id: str) -> Profile:
        """Return a user profile from USSO."""
        resp = await self._client.get(f"/api/sso/v1/profiles/{user_id}", timeout=20)
        resp.raise_for_status()
        return Profile(**resp.json())

    async def patch_profile(self, user_id: str, data: dict) -> Profile:
        """Update a user profile."""
        resp = await self._client.patch(
            f"/api/sso/v1/profiles/{user_id}",
            json=data,
            timeout=20,
        )
        resp.raise_for_status()
        return Profile(**resp.json())


@asynccontextmanager
async def usso_accounts_client() -> AsyncGenerator[UssoAccountsClient]:
    """Yield a USSO accounts client authenticated with the configured API key."""
    async with RetryingUssoClient(
        api_key=Settings.usso_api_key,
        usso_base_url=Settings.usso_base_url,
        timeout=20,
    ) as client:
        yield UssoAccountsClient(client)
