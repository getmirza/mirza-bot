# Spec: Group Reply-to-Media Transcription in Mirza Bot

## Context & User Pain
When users are in a Telegram/Bale group (e.g. reported by Vida in Telegram group), one participant sends a voice message or video/audio.
Another participant replies to that voice message and mentions the bot (e.g. `@mirzabenevisbot` or `@mirzabenevisbot بنویس`).

## Current Bug & Failure Mode
Currently, Mirza bot's `should_respond_in_group` notices the @mention or reply, but when normalizing the inbound message:
- The current message only contains text (e.g. `@mirzabenevisbot`).
- `event.file` is `None`.
- The bot treats it as a text query or triggers inline search with empty text (`اول پرسشتان را بنویسید`), completely ignoring the media in the replied-to message.

## Required Expected Behavior
1. In `apps/bots/telegram/normalizer.py` (and `apps/bots/bale/normalizer.py`):
   When `file_ref` is `None` for the current message, but `message.reply_to_message` exists and has media (`voice`, `audio`, `video`, `video_note`, `document`, or `photo`):
   - The bot must borrow / inherit the `file_ref` from `reply_to_message`.
   - `content_type` must be set to the replied message's media type (e.g. `voice`).
2. In `apps/bots/telegram/renderer.py` (`download_attached_file`):
   When downloading the file, if `event.file` came from `reply_to_message`, ensure the actual media bytes are downloaded from `message.reply_to_message` if the current message has no media.
3. In `apps/bots/common/handlers/messages.py`:
   The message will then naturally route to `_handle_inbound_file(...)` instead of `_handle_chat_text(...)`, transcribe the voice message, and reply to the group with the transcript!

## Acceptance Criteria & TDD
- Write unit tests in `tests/test_group_reply_to_media.py` verifying:
  1. Telegram message in group with text `@mirzabenevisbot` replying to a voice message produces `event.file` with `content_type == "voice"`.
  2. Bale message in group replying to a voice message produces `event.file` with `content_type == "voice"`.
  3. `renderer.download_attached_file` correctly downloads from `reply_to_message` when current message has no media.
- Run `pytest tests/test_group_reply_to_media.py` and ensure 100% green.
