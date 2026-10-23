"""Client for the internal media service (file upload & Media URLs)."""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit

import httpx

from server.config import Settings


class MediaClient:
    """Upload owned files and obtain Media-facing URLs (not raw S3/RFS)."""

    @staticmethod
    def media_file_url(file_id: str, filename: str | None = None) -> str:
        """Build a Media-service HTTPS URL for a file uid."""
        base = Settings.media_base_url.rstrip("/")
        if filename:
            return f"{base}/f/{file_id}/{filename}"
        return f"{base}/f/{file_id}"

    @staticmethod
    async def upload(
        file_bytes: bytes,
        filename: str,
        user_id: str | None = None,
        workspace_id: str | None = None,
    ) -> str:
        """
        Upload *file_bytes* with owner attribution.

        Without user_id, the media service attributes every upload to
        mirza-bot's own shared API key instead of the actual Telegram
        user uploading -- no user/workspace ever owns the file.

        Returns the Media-service URL of the uploaded file (never raw S3).
        Raises ValueError if no URL is returned by the service.
        """
        if not user_id:
            raise ValueError("MediaClient.upload requires an owner user_id")

        url, _file_id = await MediaClient.upload_with_id(
            file_bytes, filename, user_id=user_id, workspace_id=workspace_id
        )
        return url

    @staticmethod
    async def upload_with_id(
        file_bytes: bytes,
        filename: str,
        user_id: str | None = None,
        workspace_id: str | None = None,
    ) -> tuple[str, str]:
        """Upload a file and return its Media URL plus stable media UID."""
        if not user_id:
            raise ValueError("MediaClient.upload requires an owner user_id")
        async with httpx.AsyncClient(
            base_url=Settings.media_base_url,
            headers={"x-api-key": Settings.media_api_key or ""},
            timeout=120.0,
        ) as c:
            # Media's default upload mode returns metadata before its
            # background storage write finishes. A HEAD probe only verifies
            # that metadata, so downstream OCR can race the object becoming
            # readable and receive a 404. Wait for the write before exposing
            # the URL to consumers. Media reads ``blocking`` only from the
            # query string; a form field of that name is silently dropped.
            data = {"filename": filename, "user_id": user_id}
            if workspace_id:
                data["workspace_id"] = workspace_id
            upload_resp = await c.post(
                "/f/upload",
                params={"blocking": "true"},
                files={"file": (filename, file_bytes)},
                data=data,
            )
            upload_resp.raise_for_status()
            payload = upload_resp.json()
            file_id = payload.get("uid")
            if not file_id:
                raise ValueError(
                    f"MediaClient.upload: no file uid returned for {filename}"
                )

            # Prefer Media's own URL field. Never hand raw S3/RFS Location
            # headers to bots/viewers — that leaks storage credentials into
            # user-facing links.
            returned_url = str(payload.get("url") or "").strip()
            returned_path = urlsplit(returned_url).path.rstrip("/")
            bare_file_url = returned_path.endswith(f"/f/{file_id}")
            url = (
                MediaClient.media_file_url(str(file_id), filename)
                if not returned_url or bare_file_url
                else returned_url
            )

            # Wait until Media metadata is readable. Prefer HEAD over a Range
            # GET: Media's 1-byte Range path can abort with Content-Length
            # mismatch and kill the upload even after a successful POST.
            ready = False
            for attempt in range(4):
                try:
                    probe = await c.head(f"/f/{file_id}")
                except httpx.TransportError:
                    if attempt == 3:
                        raise
                    await asyncio.sleep(2**attempt)
                    continue
                if 200 <= probe.status_code < 300:
                    ready = True
                    break
                if probe.status_code != 404 or attempt == 3:
                    probe.raise_for_status()
                await asyncio.sleep(2**attempt)
            if not ready:
                raise ValueError(
                    f"MediaClient.upload: uploaded file is not readable: {filename}"
                )
            logging.info(
                "task.1_3.manual_verify uploaded media_url_host=media file=%s uid=%s",
                filename,
                file_id,
            )
            logging.info("Uploaded owned media file %s", filename)
            return str(url), str(file_id)

    @staticmethod
    async def signed_url(file_id: str) -> str:
        """
        Resolve an ephemeral storage redirect URL (S3/RFS).

        For server-side downloads only. User-facing links must use
        ``media_file_url`` / upload response ``url`` instead.
        """
        async with httpx.AsyncClient(
            base_url=Settings.media_base_url,
            headers={"x-api-key": Settings.media_api_key or ""},
            timeout=30.0,
        ) as c:
            response = await c.get(f"/f/{file_id}", params={"signed_url": True})
            if not response.is_redirect:
                response.raise_for_status()
            url = response.headers.get("location", "")
            if not url:
                raise ValueError("MediaClient.signed_url: no signed URL returned")
            return url

    @staticmethod
    async def set_public_read(file_id: str) -> None:
        """Grant public READ permission for a Media file."""
        async with httpx.AsyncClient(
            base_url=Settings.media_base_url,
            headers={"x-api-key": Settings.media_api_key or ""},
            timeout=30.0,
        ) as c:
            response = await c.patch(
                f"/f/{file_id}",
                json={"public_permission": {"permission": 10}},
            )
            response.raise_for_status()
