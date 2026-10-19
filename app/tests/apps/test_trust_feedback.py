"""Feedback can close only with reproducible, deployed, delivered evidence."""

from unittest.mock import AsyncMock

import pytest

from apps.bots.common import feedback_cases as cases
from apps.bots.common.models import FeedbackCase


@pytest.fixture(autouse=True)
async def clean_cases(db):
    await FeedbackCase.delete_all()
    yield
    await FeedbackCase.delete_all()


async def report():
    return await cases.register(
        platform="telegram",
        bot_name="test",
        chat_id="12",
        message_id="7",
        user_id="owner",
        platform_user_id="42",
        task_uid="task",
        kind="technical",
    )


async def test_duplicate_feedback_keeps_one_case():
    a, b = await report(), await report()
    assert a["case_id"] == b["case_id"]
    assert await FeedbackCase.count() == 1


async def test_status_cannot_be_read_by_another_user():
    case = await report()
    assert await cases.owned(case["case_id"], "telegram", "attacker", "12") is None
    assert await cases.owned(case["case_id"], "telegram", "42", "12")


@pytest.mark.parametrize(
    "evidence",
    [
        {},
        {"before_failed": True, "after_passed": True},
        {
            "before_failed": True,
            "after_passed": True,
            "release": "0.2.49",
            "deployed": False,
        },
    ],
)
async def test_incomplete_evidence_never_closes(evidence):
    case = await report()
    notify = AsyncMock(return_value=77)
    assert not await cases.resolve(case["case_id"], evidence, notify)
    notify.assert_not_awaited()


async def test_resolution_requires_matching_scenario_and_delivered_notice():
    case = await report()
    evidence = {
        "before_failed": True,
        "after_passed": True,
        "release": "0.2.49",
        "deployed": True,
        "before_scenario": "case-7",
        "after_scenario": "case-7",
        "before_ref": "artifact:before",
        "after_ref": "artifact:after",
    }
    assert not await cases.resolve(
        case["case_id"], evidence, AsyncMock(return_value=None)
    )
    assert (await cases.get(case["case_id"]))["status"] != "resolved"
    assert await cases.resolve(case["case_id"], evidence, AsyncMock(return_value=77))
    assert (await cases.get(case["case_id"]))["status"] == "resolved"


async def test_quality_and_uncertain_delivery_are_never_auto_closed():
    case = await cases.register(
        platform="telegram",
        bot_name="test",
        chat_id="12",
        message_id="8",
        user_id="owner",
        platform_user_id="42",
        kind="quality",
    )
    assert not await cases.resolve(case["case_id"], {}, AsyncMock())
