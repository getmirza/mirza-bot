# Bot voice and failure messages

User-facing Persian copy is friendly, conversational, and supportive. Address
the user with singular informal verbs: `بفرست`, `می‌تونی`, `حسابت`. Prefer short
sentences explaining what happened and the next available action. Avoid formal
apologies (`پوزش می‌خواهیم`), bureaucratic phrases, blame, and forced familiarity.

Never claim an issue reached support or promise later delivery unless the
corresponding action is actually confirmed. User quota failures explain the
relevant account/workspace balance and offer the existing purchase button;
they must not enter generic processing recovery or submit another paid task.
Provider funding failures must not ask the user to recharge their own account.

Jina Reader HTTP 403 responses have a separate link-access message offering
paste/upload as alternatives. Do not automatically replay the same denied
request, promise later delivery, or infer from HTTP 403 that the entire site is
unsupported. GitHub remains a webpage URL; this rule applies to any site when
the reader reports access denied. HTTP 404/429/500 and unrelated providers'
403 errors keep their own processing paths. Regression checks:
`app/tests/apps/test_reader_access_errors.py`.

When changing progress/error text, preserve its classification in recovery and
user-needs monitoring. A friendly status update is still not a final result.

Examples:

- `اعتبارت برای این درخواست کافی نیست؛ الان ۳ سکه داری. برای ادامه، «خرید سکه» رو بزن و حسابت رو شارژ کن.`
- `هنوز دارم روی درخواستت کار می‌کنم؛ بیشتر از معمول طول کشیده. اگه خواستی پیگیریش کنی، «💬 پشتیبانی» رو بزن.`

Source: direct user instruction in Codex chat, 2026-10-27. Applies to new copy
and revisions of existing bot messages. Canonical localized text is in
`app/texts/fa.yaml`; behavior checks are in
`app/tests/apps/test_credit_error_contract.py` and `app/tests/apps/test_recovery.py`.
