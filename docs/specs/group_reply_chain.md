# Spec: Group Reply-Chain & Voice/Media Context Intelligence

## Context & Requirement
In Telegram/Bale groups, conversations happen in reply trees (chains). When a user mentions or interacts with Mirza in a group:
1. Mirza must not look only at the immediate parent message, but walk up the **reply chain** to understand the full context.
2. **Handling Voice / Audio in the Chain:**
   - **Case A (Voice already transcribed):** If an earlier message in the chain is an audio/voice that Mirza (or another tool) already transcribed, use its cached transcript directly in the context window.
   - **Case B (Voice NOT yet transcribed):**
     - If the user explicitly asks to transcribe that voice (e.g. replies "@mirzabenevisbot اینو بنویس" or just replies with bot mention to transcribe): transcribe it, return the text, and store/cache the transcript for the message.
     - If the user asks a question about the conversation (e.g. "@mirzabenevisbot چی گفت؟" or asking about the topic discussed in the voice): transcribe the untranscribed voice in the background/pipeline, cache the transcript, and answer the question using the newly transcribed text in the conversation chain!
   - **Case C (Pure transcription request):** If the intention is just getting the transcript of the voice, deliver the transcript directly with actions (summary, etc.).

## Tasks for Claude Code
1. Audit `apps/bots/common/context.py` (`build_reply_chain_messages`) and `messages.py`.
2. Inspect how `MessageLog` and artifacts store transcription results for past platform messages.
3. If an audio/voice message is encountered during reply chain traversal:
   - Check if a completed transcription task or `MessageLog` exists for that `message_id`. If so, inject its text into the LLM context.
   - If not transcribed yet and the user's query depends on it, ensure transcription can be invoked or the audio resolved.
4. Support full multi-step reply chains in groups (`chat_type in ["group", "supergroup"]`).
5. Write comprehensive unit tests in `tests/test_group_reply_chain.py` covering all cases above.
6. Ensure all existing tests pass (`uv run pytest tests/test_group_reply_to_media.py tests/test_group_reply_chain.py`).
