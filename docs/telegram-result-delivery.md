# Telegram result delivery

AI results reply to the original user message. Use one rich message when the
UTF-8 payload fits `TELEGRAM_RICH_MAX_BYTES` (30,000 bytes by default). Above
that boundary, send one UTF-8 `.md` attachment containing the complete result;
do not split the result into plain chat messages.

If rich messages are disabled, rejected, or the rich send times out, use a
single HTML message only when it fits Telegram's normal message limit, otherwise
the same Markdown attachment path. A timed-out rich message may still have
arrived, so the ledger records it in `ambiguous_sends`; a rare duplicate is
accepted, a missing result is not (owner instruction, 2026-10-28: two results
of 10.8 KB and 25 KB timed out on every rich attempt and never arrived).
Explicit Word requests and Bale's Word delivery keep their existing behavior.

Regression scenarios are in `app/tests/apps/test_telegram_rich.py` and
`app/tests/apps/test_trust_chat_output.py`: Persian UTF-8 at the rich boundary,
one byte above it, rich disabled, and ambiguous timeout. Execute checks in an
isolated Docker container on `uln`, using `app/Dockerfile.checks`; never mount
production credentials or sessions into the test container.

Source: user instruction in Codex chat, 2026-10-27. The removed Telegram chat
shortcut intercepted oversized results before the Markdown attachment path.
