# Reuse identical input without repeating paid processing

Entry points are `submit_file_bytes` (uploaded audio/video and OCR attachments)
and `run_promptic_action` (independent text actions such as summary/translation).
Normal conversational chat is excluded: identical words with different chat
history are not the same request. Plain-text document parsing remains local
and deterministic; arbitrary caption completions on those locally parsed
documents are not cached by this feature.

## Identity and scope

`apps/ai/input_reuse.py` hashes the real bytes with SHA-256 and then hashes a
canonical identity containing the account, active workspace, operation, relevant
options, and `PROCESSING_REVISION`. File names and messenger file identifiers
do not affect identity. Text actions include the prompt template and target
language; file requests include instructions, caption metadata, locale and bot.
Different users never share results, even in the same workspace. Bump the
processing revision when extraction defaults or prompt templates change.

`InputReuseRecord.active_key` has a MongoDB unique index. Exactly one caller
uploads/submits; other callers receive separate trusted delivery records and
poll the original source task. Completed outputs reuse the existing prepared
Artifact, preventing a second caption transformation as well as a second
transcription/OCR request. New messages get replies to their own source message.
Repeating the same inbound update keeps the same subscriber delivery identity.

The cache starts with requests processed after activation; it does not guess
hashes for historical tasks that did not record their input identity. URL-only
inputs are not deduplicated: the content at a URL can change.

## Failures and operations

- An upload failure before provider submission retires the active key safely.
- A confirmed processing error retires the key, so a later explicit request
  may retry. Old subscribers remain attached to the failed generation.
- A submission timeout stays blocked: a timeout does not prove the provider
  rejected the job. Do not blindly clear it or create another billable task.
- Inspect the input record uid in `TaskDelivery.meta_data.input_reuse_id` and
  the source `InputReuseRecord.task_uid`. Reconcile provider acceptance before
  retiring an unbound/submitting claim. Never change subscriber routing to
  another account or to a new processing generation.
- Missing source results or prepared artifacts do not trigger paid processing.
  Subscribers remain pending and use the existing four-hour timeout/escalation
  path; support must reconcile or invalidate the source before reprocessing.
- Delivery retries use the original source result; they do not send the
  synthetic `reuse-...` uid to provider endpoints.
- Observe `input.reused` structured logs and the existing durable delivery
  backlog/timeout metrics. Input records hold scoped hashes and task references,
  not another copy of source bytes.

## Verification

`app/tests/apps/test_input_reuse.py` covers concurrent admission, renamed files,
account/workspace separation, changed operations/languages, failed generations,
upload failures, uncertain submissions, independent reply routing, and delivery
recovery. Run on `uln` in Docker. The real-Mongo variant uses an isolated Mongo
container/network with `TEST_MONGO_URI`; do not supply production credentials or
volumes. Tests share a session event loop and close the async Mongo client.

Source: user request in Codex chat, 2026-10-27. Implementation is separate from
the currently deployed 0.2.54 release and requires explicit release authorization.
