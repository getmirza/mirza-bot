# Automatic notes for long audio and video

The bot's root Compose deployment enables `AUTO_STRUCTURE_ENABLED=1`.
Voice, audio, video attachments, and YouTube use the same strict boundary:
more than 600 seconds produces notes first; exactly 600 seconds or less
returns the transcript. Unknown/non-finite durations do not trigger notes.
An explicit caption instruction takes precedence over automatic notes.

The original transcript remains separate from the notes. When a second
Promptic task is needed, its original transcript Artifact is saved before
submission, scoped to the user/workspace, and referenced from trusted task
metadata. The transcription delivery becomes `chained`, linked to the notes
task; it is not falsely escalated for lacking a messenger receipt while that
child is still processing. The delivered notes message points to the original
transcript so its raw-transcript button retrieves the actual source text.

Telegram raw-transcript retrieval follows the rich/Markdown-file contract;
large transcripts are not emitted as a flood of plain chat messages.

If notes generation fails, deliver the already completed transcript and explain
that notes could not be prepared. Account quota failures retain the quota
explanation and purchase control. Delivery recovery reads the preserved raw
Artifact rather than rerunning transcription or re-fetching a failed notes job.

Only the bot performs automatic notes in this deployment. Keep AI Toolkit's
`transcribe_auto_structure_enabled` false to avoid a second automatic pipeline.
The independently developed hash-reuse feature is not included in this release.

Regression coverage: `app/tests/apps/test_auto_notes_contract.py`,
`app/tests/apps/test_auto_structure.py`, and
`app/tests/apps/test_delivery_length_limits.py`.

Operational rollback: set root Compose `AUTO_STRUCTURE_ENABLED` to `0` and
recreate only the bot. When restoring the previous 0.2.54 image, also restore
the disabled flag; do not run the old transcript-replacing path with it enabled.

Source: direct user correction and activation request, 2026-10-27: restore
the voice threshold to ten minutes and apply ten minutes to video as well.
