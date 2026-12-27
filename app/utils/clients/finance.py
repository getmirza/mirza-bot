"""
Clients for financial/commerce internal services.

Covers:
- ShopClient  — services/shop  (product listing, exclusive purchase)
- SaasClient  — services/saas  (quota / balance enquiry)
"""

from __future__ import annotations

import asyncio
import logging

import httpx

from server.config import Settings
from utils.clients._base import service_client

logger = logging.getLogger(__name__)
# Seconds between purchase attempts (10 s in all). USSO was serving again
# about 3 s after each forced restart on 2026-10-27 and 2026-10-28.
PURCHASE_RETRY_DELAYS: tuple[float, ...] = (1.0, 3.0, 6.0)
_PURCHASE_RETRY_STATUSES = frozenset({401, 502, 503, 504})


class ShopClient:
    """Client for services/shop — product listing and exclusive purchase."""

    @staticmethod
    async def list_products(offset: int = 0, limit: int = 5) -> dict:
        """
        Return paginated public product list: {items, total, offset, limit}.

        Uses the public catalog route; the authenticated route is USSO
        session-scoped and returns an empty list under the bot's admin key.
        """
        async with service_client(Settings.shop_base_url, Settings.shop_api_key) as c:
            resp = await c.get(
                "/products/public",
                params={
                    "offset": offset,
                    "limit": limit,
                    "tenant_id": Settings.shop_catalog_tenant,
                    "item_type": "saas_package",
                },
            )
            resp.raise_for_status()
            return resp.json()

    @staticmethod
    async def purchase(
        product_uid: str,
        user_id: str,
        callback_url: str,
    ) -> str:
        """
        Create an exclusive purchase and return the redirect URL.

        Retried while the shop's sign-in check is down: the shop answers 401
        when USSO restarts (its key check gets a 502), and 502/503/504 or a
        dropped connection while it restarts itself. A real key problem stays
        401 and still fails after the last try. A retry after an unanswered
        request can leave one extra unpaid order, which expires unpaid.
        """
        last: Exception | None = None
        for delay in (*PURCHASE_RETRY_DELAYS, None):
            try:
                async with service_client(
                    Settings.shop_base_url, Settings.shop_api_key
                ) as c:
                    resp = await c.post(
                        "/baskets/items/purchase",
                        params={"user_id": user_id, "callback_url": callback_url},
                        json={"uid": product_uid, "quantity": "1"},
                    )
                    resp.raise_for_status()
                    return resp.json().get("redirect_url", "")
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in _PURCHASE_RETRY_STATUSES:
                    raise
                last = exc
            except httpx.TransportError as exc:
                last = exc
            if delay is None:
                break
            logger.warning(
                "shop purchase retry in %ss after %s", delay, type(last).__name__
            )
            await asyncio.sleep(delay)
        assert last is not None
        raise last

    @staticmethod
    async def redeem_gift_code(
        code: str, redeeming_user_id: str, workspace_id: str | None = None
    ) -> dict:
        """Redeem an admin-minted gift code for a user."""
        async with service_client(Settings.shop_base_url, Settings.shop_api_key) as c:
            payload = {"code": code, "redeeming_user_id": redeeming_user_id}
            if workspace_id:
                payload["workspace_id"] = workspace_id
            resp = await c.post(
                "/rewards/gift-codes/redeem",
                json=payload,
            )
            resp.raise_for_status()
            return resp.json()

    @staticmethod
    async def grant_signup_gift(user_id: str) -> dict:
        """
        Give a new account its signup gift, once: {granted, coins, days}.

        The shop gives nothing (``granted`` false) when the account already
        has the gift. The wait is short because the welcome waits for it; a
        call cut short is asked again later.
        """
        async with service_client(
            Settings.shop_base_url, Settings.shop_api_key, request_timeout=5.0
        ) as c:
            resp = await c.post("/rewards/signup-gifts", json={"user_id": user_id})
            resp.raise_for_status()
            return resp.json()

    @staticmethod
    async def create_gift_code(max_uses: int) -> dict:
        """Mint a new admin gift code."""
        async with service_client(Settings.shop_base_url, Settings.shop_api_key) as c:
            resp = await c.post(
                "/rewards/gift-codes",
                json={"max_uses": max_uses},
            )
            resp.raise_for_status()
            return resp.json()


class SaasClient:
    """Client for services/saas — quota enquiry."""

    @staticmethod
    async def get_quota(
        asset: str, user_id: str, workspace_id: str | None = None
    ) -> dict:
        """Return QuotasResponseSchema: {asset, quota, unit, user_id, variant}."""
        params: dict[str, str] = {"asset": asset, "user_id": user_id}
        if workspace_id:
            params["workspace_id"] = workspace_id
        async with service_client(Settings.saas_base_url, Settings.saas_api_key) as c:
            resp = await c.get("/enrollments/quotas", params=params)
            resp.raise_for_status()
            return resp.json()
