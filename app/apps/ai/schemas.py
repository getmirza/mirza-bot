"""Webhook payload schemas for AI Toolkit task callbacks."""

from __future__ import annotations

from pydantic import BaseModel


class TaskWebhookPayload(BaseModel):
    """Payload schema for AI task webhook callbacks."""

    uid: str
    task_status: str | None = None
    meta_data: dict | None = None
    result: str | None = None
    file_url: str | None = None
    usage_amount: float | None = None
    task_report: str | None = None
    task_progress: int | None = None
    processing_phase: str | None = None
    error: str | None = None
    # Toolkit task end time (ISO 8601); used to time poll recovery.
    task_end_at: str | None = None
    provider_meta: dict | None = None
    # Grace-tier markers set by ai-toolkit when the task ran on the free engine.
    is_free_fallback: bool = False
    fallback_tier: str | None = None
    fallback_state: str | None = None
    fallback_notice: str | None = None

    @property
    def ran_on_hedge(self) -> bool:
        """
        True when Soniox was slow and the Shenava engine delivered instead.

        Set by ai-toolkit's transcription hedge (0.1.103): the task's
        ``meta_data`` gets ``served_by=shenava`` and ``hedged=true``.
        """
        meta = self.meta_data or {}
        return bool(meta.get("hedged")) and meta.get("served_by") == "shenava"

    @property
    def ran_on_free_fallback(self) -> bool:
        """True when the result came from the free/grace tier."""
        return bool(
            self.is_free_fallback
            or self.fallback_notice
            or self.fallback_tier == "grace"
        )
