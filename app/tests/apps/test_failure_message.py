"""The failure notice tells the user what to do and carries a code for support."""

from apps.ai import recovery

TRACE = "01a17eb5-604f-78a0-82e8-5d1a55ae3419"
TASK = "01a17eb6-d976-7207-852c-a1bcba9f5970"


def test_failure_notice_has_forwardable_trace_code():
    message = recovery.failed_apology_text({"trace_id": TRACE, "locale": "fa"})
    assert message.startswith(recovery.APOLOGY_PREFIXES)
    assert "فوروارد" in message
    assert "@mahdikiani" in message
    assert message.splitlines()[-1] == "کد پیگیری: " + TRACE.replace("-", "")[-8:]


def test_failure_notice_without_trace_uses_task_uid():
    message = recovery.failed_apology_text({"task_uid": TASK})
    assert message.splitlines()[-1] == "کد پیگیری: " + TASK.replace("-", "")[-8:]


def test_failure_notice_english():
    message = recovery.failed_apology_text({"trace_id": TRACE, "locale": "en"})
    assert message.startswith("Sorry")
    assert message.splitlines()[-1] == "Reference: " + TRACE.replace("-", "")[-8:]
