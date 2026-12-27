"""MongoDB ODM models for bot users, messages, and artifacts."""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar, Literal

from fastapi_mongo_base.models import ASCENDING, BaseEntity, IndexModel, UserOwnedEntity
from pydantic import Field


class BotUser(UserOwnedEntity):
    """Local bot user profile linked to USSO."""

    telegram_user_id: str = ""
    platform_user_id: str = ""
    usso_user_id: str = ""
    usso_synced: bool = True
    telegram_workspace_id: str | None = None
    # Shared (team/B2B) workspaces this user created or joined via the bot,
    # workspace_id -> display name. Lets the switch-workspace menu show
    # names without an extra USSO round trip; the personal workspace isn't
    # listed here since it's always shown as the "شخصی" default option.
    known_workspaces: dict[str, str] = Field(default_factory=dict)
    # Workspaces this user created via the bot (and so is CEO of) -- gates
    # invite/member-management actions to whoever set up the team, rather
    # than every member who was later added to it.
    owned_workspace_ids: list[str] = Field(default_factory=list)
    preferred_language: str = "fa"
    # No longer read: the bot always uses settings.DEFAULT_MODEL.
    preferred_model: str = "openai/gpt-5.6-luna"
    # Speech-to-text engine: "standard" (Soniox) or "economy" (Shenava, 1/10 price).
    preferred_stt_engine: str = "standard"
    # What the user wants done to a long input by default: None (send the text
    # as usual) or "summarize" (a summary first, in the input language, with a button for the
    # full original text). Set per user by the owner; see auto_structure.py.
    default_action: str | None = None
    confirm_media: bool = False
    phone_verified: bool = False
    # Joined this messenger to an existing account with a one-time code
    # (bots/common/account_link.py), which stands in for a shared phone.
    linked_by_code: bool = False
    phone_number: str | None = None
    platform: str = "telegram"
    # When a send failed because the user blocked the bot (removed when they
    # write again), and when they last came back. See bots/common/blocked.py.
    blocked_at: float | None = None
    returned_at: float | None = None

    class Settings(UserOwnedEntity.Settings):
        """Collection and indexes of bot users."""

        # Both must stay explicit. Subclassing the parent's Settings also
        # inherits its ``__abstract__ = True``: the model is then left out at
        # startup, reads the parent's collection, and every user looks new
        # and is asked to log in again (0.2.65 outage).
        __abstract__ = False
        name = "BotUser"

        indexes: ClassVar[list[IndexModel]] = [
            *UserOwnedEntity.Settings.indexes,
            # Only blocked users have the field: a returning-user check per
            # inbound message reads this small index, not the collection.
            IndexModel([("blocked_at", ASCENDING)], sparse=True),
        ]


class WorkspaceInvite(UserOwnedEntity):
    """
    A bearer invite link into a team workspace.

    Created when a CEO/owner taps "invite member"; redeemed by whoever
    starts the bot with this token as the /start deep-link payload. The
    token itself is the capability -- no invited_id is known up front,
    unlike USSO's own WorkspaceInvitation model (which requires the
    invitee to already be a known USSO user).
    """

    token: str = ""
    workspace_id: str = ""
    workspace_name: str = ""
    role: str = "member"
    invited_by_usso_uid: str = ""
    expires_at: datetime | None = None
    used_at: datetime | None = None


class Message(UserOwnedEntity):
    """Stored message for reply-chain reconstruction."""

    platform: str = "telegram"
    platform_chat_id: str = ""
    platform_message_id: str = ""
    reply_to_platform_message_id: str | None = None
    role: Literal["user", "assistant", "system"] = "user"
    content: str = ""
    content_type: str = "text"
    artifact_id: str | None = None
    source_chat_id: str | None = None
    workspace_id: str | None = None
    meta_data: dict | None = None

    @property
    def text(self) -> str:
        """Alias for content used by reply-chain logic."""
        return self.content

    @text.setter
    def text(self, value: str) -> None:
        self.content = value


class Artifact(UserOwnedEntity):
    """Reference to a stored artifact (media file, AI toolkit result, etc.)."""

    source_type: str = ""
    workspace_id: str | None = None
    media_url: str | None = None
    content: str = ""
    original_name: str | None = None
    base_name: str | None = None
    mime_type: str | None = None
    meta_data: dict | None = None


class SavedNote(UserOwnedEntity):
    """
    A result the user chose to keep. Holds a COPY of the text on purpose.

    Artifacts may be cleaned up later; a saved note must keep working.
    Scope is (user_id, workspace_id), checked on every read and delete.
    """

    workspace_id: str = ""
    title: str = ""
    content: str = ""
    content_hash: str = ""
    source_type: str = ""
    artifact_id: str | None = None
    platform: str = "telegram"
    source_chat_id: str | None = None
    source_message_id: str | None = None
    media_url: str | None = None


class MessageLog(BaseEntity):
    """Audit log of inbound user messages and outbound bot replies (30-day TTL)."""

    direction: Literal["inbound", "outbound"] = "inbound"
    platform: str = "telegram"
    bot_name: str | None = None
    chat_id: str = ""
    chat_type: str | None = None
    message_id: str | None = None
    reply_to_message_id: str | None = None
    platform_user_id: str | None = None
    sender_is_bot: bool | None = None
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    content: str = ""
    content_type: str = "text"
    file_name: str | None = None
    file_id: str | None = None
    task_uid: str | None = None
    # Original sender/channel for forwarded content; absent for direct messages.
    forward_from: dict[str, object] | None = None

    class Settings:
        keep_nulls = False
        validate_on_save = True
        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel(
                [("created_at", ASCENDING)],
                expireAfterSeconds=30 * 24 * 60 * 60,
            ),
            IndexModel([("platform_user_id", ASCENDING), ("created_at", ASCENDING)]),
            IndexModel([("chat_id", ASCENDING), ("created_at", ASCENDING)]),
            IndexModel([("platform", ASCENDING), ("message_id", ASCENDING)]),
            IndexModel([
                ("platform", ASCENDING),
                ("chat_id", ASCENDING),
                ("file_id", ASCENDING),
                ("created_at", -1),
            ]),
        ]


class TaskDelivery(BaseEntity):
    """Durable trusted routing and delivery state, independent of Redis TTLs."""

    task_uid: str
    task_type: str
    user_id: str
    meta_data: dict = Field(default_factory=dict)
    submitted_at: float = 0
    processing_state: str = "accepted"
    delivery_state: str = "pending"
    attempts: int = 0
    lease: str | None = None
    lease_until: float = 0
    retry_at: float = 0
    message_ids: list[str] = Field(default_factory=list)
    failure_type: str | None = None
    # "failed" when the task itself failed (the user got an error notice, so
    # delivery_state can still be "delivered"); unset for a delivered result.
    outcome: str | None = None
    failure_reason: str | None = None
    recovery_started_at: float = 0
    # Per-part receipts for a result sent as several messages: part index
    # (as a string) -> message id, and how many parts the result has.
    parts: dict[str, str] = Field(default_factory=dict)
    parts_total: int = 0
    # Bounded resend of an uncertain delivery (see delivery_ledger).
    uncertain_resends: int = 0
    uncertain_failure_type: str | None = None
    retry_deadline: float | None = None
    # Sends that may have arrived without an answer (kind, error, at), and
    # the one extra resend given to rows escalated before the rich fallback.
    ambiguous_sends: list[dict] = Field(default_factory=list)
    fallback_resends: int = 0
    # Task file (see apps.ai.task_case): what kind of work this was, how big,
    # and why it failed, in fixed vocabularies the admin view translates.
    category: str | None = None
    size: dict = Field(default_factory=dict)
    failure_reason: str | None = None
    provider_error: str | None = None
    result_empty: bool = False
    # The user blocked the bot (delivery_state "unreachable"); see blocked.py.
    recipient_unreachable: bool = False
    refund_state: str | None = None  # pending | refunded | not_charged
    refunded_at: float | None = None
    user_returned_at: float | None = None

    class Settings:
        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel([("task_uid", ASCENDING)], unique=True),
            IndexModel([("meta_data.trace_id", ASCENDING)]),
            IndexModel([("delivery_state", ASCENDING), ("retry_at", ASCENDING)]),
            IndexModel([("meta_data.chat_id", ASCENDING), ("submitted_at", ASCENDING)]),
            IndexModel([("meta_data.retry_of", ASCENDING)], sparse=True),
        ]


class FeedbackCase(BaseEntity):
    """A privacy-minimal support case; source content stays in its own store."""

    case_id: str
    source_key: str
    platform: str
    bot_name: str
    chat_id: str
    message_id: str
    user_id: str
    platform_user_id: str
    task_uid: str | None = None
    trace_id: str | None = None
    kind: str = "unclassified"
    status: str = "registered"
    admin_notified: bool = False
    notice_message_id: str | None = None
    evidence: dict = Field(default_factory=dict)
    resolution_claimed: bool = False
    # Two-way support channel (kind "user_support"); see support.py.
    number: int | None = None
    user_label: str | None = None
    opened_at: float = 0
    waiting_since: float | None = None  # set while a user message is unanswered
    answered_at: float | None = None
    closed_at: float | None = None
    # Automatic closing of bot-opened cases (feedback_cases.resolve_recovered_once).
    resolved_reason: str | None = None
    resolved_by_task_uid: str | None = None

    class Settings:
        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel([("source_key", ASCENDING)], unique=True),
            IndexModel([("case_id", ASCENDING)], unique=True),
            IndexModel([("status", ASCENDING)]),
            IndexModel([("kind", ASCENDING), ("number", ASCENDING)]),
            IndexModel([
                ("kind", ASCENDING),
                ("platform", ASCENDING),
                ("bot_name", ASCENDING),
                ("chat_id", ASCENDING),
            ]),
        ]


class FrictionFinding(BaseEntity):
    """
    The judged outcome of one private conversation (see apps.ai.friction).

    Holds references and fixed labels, never the user's words. 90-day TTL.
    """

    episode_key: str
    platform: str
    bot_name: str | None = None
    chat_id: str
    message_id: str | None = None
    started_at: datetime
    ended_at: datetime
    outcome: str
    confident: bool = False
    signals: list[str] = Field(default_factory=list)
    reason: str = ""
    version: str | None = None
    alerted_at: datetime | None = None

    class Settings:
        """Unique identity and retention."""

        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel([("episode_key", ASCENDING)], unique=True),
            IndexModel(
                [("ended_at", ASCENDING)], expireAfterSeconds=90 * 24 * 60 * 60
            ),
        ]


class BotOutreach(BaseEntity):
    """One new user the founder says hello to; see outreach.py."""

    platform: str
    bot_name: str
    chat_id: str
    user_id: str
    username: str = ""
    locale: str = "fa"
    started_at: float
    hello_at: float | None = None
    checkin_at: float | None = None
    answered_at: float | None = None
    stopped: str | None = None
    message_ids: list[str] = Field(default_factory=list)
    # A request for work ends the wait for a typed answer.
    typed_closed: bool | None = None
    # "winback": a user from before the founder messages, who gets no hello.
    source: str | None = None
    # Where the user had stopped when the reminder went out.
    stage: str | None = None
    # The one-tap answers under the reminder, and when the last one came.
    reasons: dict[str, float] = Field(default_factory=dict)
    reason_at: float | None = None
    # When the user asked for work again after the reminder.
    returned_at: float | None = None

    class Settings:
        """One row per chat."""

        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel(
                [
                    ("platform", ASCENDING),
                    ("bot_name", ASCENDING),
                    ("chat_id", ASCENDING),
                ],
                unique=True,
            ),
        ]


class SupportPending(BaseEntity):
    """
    A user tapped «پشتیبانی»: their next message is the support message.

    Durable (survives restarts) and short-lived: ``expires_at`` is checked on
    read, and the TTL index removes stale rows.
    """

    platform: str
    bot_name: str
    chat_id: str
    expires_at: datetime
    # Admin chat only: the case the owner's next message answers (the chat id
    # is then prefixed ``admin-reply:``, so it never clashes with a user row).
    case_id: str | None = None

    class Settings:
        """Unique identity and lookup indexes."""

        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel(
                [
                    ("platform", ASCENDING),
                    ("bot_name", ASCENDING),
                    ("chat_id", ASCENDING),
                ],
                unique=True,
            ),
            IndexModel([("expires_at", ASCENDING)], expireAfterSeconds=0),
        ]


class SupportMessage(BaseEntity):
    """
    One message relayed by the support channel, in either direction.

    ``source_key`` (platform:bot:chat:message of the original message) is
    unique, so a replayed update never forwards or answers twice. The ids of
    what the bot sent on the other side are kept, so a reply to any of them
    finds the case again after a restart.
    """

    source_key: str
    case_id: str
    direction: str  # user (user -> admin) | admin (admin -> user)
    state: str = "sending"  # sending | sent | failed
    started_at: float = 0
    sent_at: float | None = None
    platform: str = ""  # the user's platform
    chat_id: str = ""  # the user's chat
    admin_platform: str = ""
    admin_bot_name: str = ""
    admin_chat_id: str = ""
    admin_message_ids: list[str] = Field(default_factory=list)
    user_message_ids: list[str] = Field(default_factory=list)
    error: str | None = None
    trace_id: str | None = None

    class Settings:
        """Unique identity and lookup indexes."""

        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel([("source_key", ASCENDING)], unique=True),
            IndexModel([
                ("admin_platform", ASCENDING),
                ("admin_chat_id", ASCENDING),
                ("admin_message_ids", ASCENDING),
            ]),
            IndexModel([
                ("platform", ASCENDING),
                ("chat_id", ASCENDING),
                ("user_message_ids", ASCENDING),
            ]),
            IndexModel([("chat_id", ASCENDING), ("started_at", ASCENDING)]),
        ]


class SupportCounter(BaseEntity):
    """Monotonic counter behind the short, readable support case number."""

    name: str
    value: int = 0

    class Settings:
        """Unique identity and lookup indexes."""

        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel([("name", ASCENDING)], unique=True),
        ]


class ActionRequest(BaseEntity):
    """Prevent a repeated callback from creating another billable task."""

    action_key: str
    state: str = "submitting"
    task_uid: str | None = None

    class Settings:
        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel([("action_key", ASCENDING)], unique=True),
        ]


class BaleInboxUpdate(BaseEntity):
    """
    One fetched Bale update, stored before its offset is confirmed to Bale.

    The poller only advances ``getUpdates``' offset (which tells Bale to drop
    the update) after this row exists, so a restart never loses a message.
    ``(bot_name, update_id)`` is unique: a re-fetched update is handled once.
    ``side_effect`` is written before the first reply or task submission, so
    an interrupted update is only re-run when the user has seen nothing yet.
    """

    bot_name: str
    update_id: int
    payload: dict = Field(default_factory=dict)
    state: str = "received"  # received | processing | done | failed
    attempts: int = 0
    lease: str | None = None
    lease_until: float = 0
    next_attempt_at: float = 0
    received_at: float = 0
    finished_at: float = 0
    side_effect: str | None = None
    failure_reason: str | None = None
    # Set only on done/failed rows; unfinished rows never expire.
    expire_at: datetime | None = None

    class Settings:
        """Dedupe key, claim scan, and expiry of finished rows."""

        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel(
                [("bot_name", ASCENDING), ("update_id", ASCENDING)], unique=True
            ),
            IndexModel([("state", ASCENDING), ("next_attempt_at", ASCENDING)]),
            IndexModel([("expire_at", ASCENDING)], expireAfterSeconds=0),
        ]


class TelegramInboxUpdate(BaseEntity):
    """
    One Telegram update (message or callback query) admitted for handling.

    The start-up catch-up replays updates missed while the bot was down, and
    may replay ones already handled; ``(bot_name, kind, key)`` is
    unique, so each is handled once. ``key`` is ``"<chat_id>:<message_id>"``
    for messages and the callback query id for callbacks. Callbacks are not
    ``replayable``: their query id expires, so a cut one is never re-run.
    """

    bot_name: str
    kind: str  # message | callback
    key: str
    chat_id: int | None = None
    message_id: int | None = None
    event_date: float = 0
    payload: dict = Field(default_factory=dict)
    replayable: bool = True
    state: str = "received"  # received | processing | done | failed
    attempts: int = 0
    lease: str | None = None
    lease_until: float = 0
    next_attempt_at: float = 0
    received_at: float = 0
    finished_at: float = 0
    side_effect: str | None = None
    failure_reason: str | None = None
    expire_at: datetime | None = None

    class Settings:
        """Dedupe key, resume scan, and expiry of finished rows."""

        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel(
                [("bot_name", ASCENDING), ("kind", ASCENDING), ("key", ASCENDING)],
                unique=True,
            ),
            IndexModel([("state", ASCENDING), ("next_attempt_at", ASCENDING)]),
            IndexModel([("expire_at", ASCENDING)], expireAfterSeconds=0),
        ]


class AgentMemory(UserOwnedEntity):
    """One thing the command agent learned from the user's own words."""

    workspace_id: str | None = None
    text: str = ""
    source_message_id: str | None = None


class AgentCommand(BaseEntity):
    """Audit record of one command the agent read: sentence, tool, outcome."""

    user_id: str
    platform: str = "telegram"
    chat_id: str = ""
    message_id: str = ""
    text: str = ""
    status: str = "planned"
    tool: str | None = None
    args: dict | None = None
    target_message_id: str | None = None
    target_rule: str | None = None
    error: str | None = None
    latency_ms: int | None = None
    trace_id: str | None = None


class AppMessage(BaseEntity):
    """
    One line of the agent chat as the Qalam app shows it (agent/app_chat.py).

    The app reads what changed after the ``rev`` it has, so a question, its
    answer and a file made an hour later reach it even if it was closed.
    """

    user_id: str
    ref: str
    role: Literal["user", "assistant"] = "assistant"
    kind: Literal["text", "result", "file", "confirm"] = "text"
    content: str = ""
    title: str | None = None
    # A question: waiting, answering, done, failed. A yes/no: open, closed.
    state: str = "done"
    reason: str | None = None
    reply_to: str | None = None
    question: str | None = None
    file: dict | None = None
    rev: int = 0
    trace_id: str | None = None
    app_version: str | None = None
    # What the agent did for a question, as the user may see it.
    steps: list[dict] | None = None
    # The standing order behind it and this run of it: nobody typed such a row.
    order: str | None = None
    # Who pays for a question: kept, for one that is asked after a restart.
    workspace_id: str | None = None

    class Settings:
        """Indexes: one row per id the phone made, and reading what is new."""

        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel([("user_id", ASCENDING), ("ref", ASCENDING)], unique=True),
            IndexModel([("user_id", ASCENDING), ("rev", ASCENDING)]),
            IndexModel([("state", ASCENDING)]),
        ]


class AgentPending(BaseEntity):
    """A command waiting for the user's tap: a choice of target or a yes."""

    user_id: str
    platform: str = "telegram"
    chat_id: str = ""
    message_id: str = ""
    kind: str = "confirm"
    tool: str = ""
    args: dict | None = None
    options: list[dict] | None = None
    target_message_id: str | None = None
    command_uid: str | None = None
    expires_at: datetime | None = None
    state: str = "open"
