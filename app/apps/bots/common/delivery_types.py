"""Types returned by result delivery helpers."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class DeliveryOutcome:
    """Platform message id plus metadata persisted on the workspace Artifact."""

    message_id: int | str | None = None
    media_url: str | None = None
    media_file_id: str | None = None
    current_format: str | None = None
    docx_url: str | None = None
    toolkit_artifact_id: str | None = None
    # Topical name generated at delivery time when the source had none.
    base_name: str | None = None
    message_ids: list[int | str] = field(default_factory=list)

    def __bool__(self) -> bool:
        """Return whether delivery produced a platform message id."""
        return self.message_id is not None
