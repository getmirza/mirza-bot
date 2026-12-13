"""«گزیده‌ی سخن»: pick the passages that matter, copied from the text itself."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.ai import routes
from apps.bots.common import actions, excerpt, keyboard_guard, keyboards as kb

SOURCE = (
    "امروز درباره‌ی قیمت‌گذاری حرف زدیم. تصمیم گرفتیم قیمت پایه را ۵۰ درصد "
    "کم کنیم. بعد از آن چند جمله‌ی بی‌اهمیت گفته شد.\n\n"
    "نتیجه‌ی نهایی: از اول ژانویه قیمت جدید اجرا می‌شود.\n\n"
    "تشکر از همه‌ی شما."
)
LONG = "واژه " * 100


def _rows(**kwargs) -> list[list[str]]:
    keyboard = kb.md_result_keyboard("promptic", **kwargs)
    return [[b.callback_data or "url" for b in row] for row in keyboard.rows]


class TestButton:
    def test_the_button_sits_beside_summarize(self) -> None:
        rows = _rows(has_original=False, result=LONG)
        assert ["action:summarize", "action:excerpt"] in rows

    def test_raw_text_stands_in_its_own_row(self) -> None:
        rows = _rows(has_original=True, result=LONG)
        assert ["action:raw_transcript"] in rows
        assert ["action:summarize", "action:excerpt"] in rows

    def test_a_short_text_has_neither(self) -> None:
        flat = [c for row in _rows(has_original=False, result="کوتاه است") for c in row]
        assert "action:summarize" not in flat and "action:excerpt" not in flat

    def test_no_quiz_button_comes_with_it(self) -> None:
        assert "excerpt" in keyboard_guard.NON_STUDY_ACTIONS

    def test_the_guard_strips_it_from_a_short_text(self) -> None:
        keyboard = kb.md_result_keyboard("promptic", result=LONG)
        cleaned, violations = keyboard_guard.audit_and_sanitize_keyboard(
            keyboard,
            content_type="promptic",
            source_kind=None,
            result="کوتاه است",
            has_original=False,
            audio_allowed=False,
            subtitle_allowed=False,
            quiz_allowed=False,
        )
        flat = [b.callback_data for row in cleaned.rows for b in row]
        assert "action:excerpt" not in flat and "summarize_on_short" in violations

    def test_the_action_runs_the_excerpt_prompt_and_has_names(self) -> None:
        assert actions.map_callback_action("excerpt") == "excerpt"
        assert actions.action_label("excerpt", "fa") == "گزیده‌ی سخن"
        assert actions.action_label("excerpt", "en") == "excerpt"
        assert "گزیده" in kb.button("excerpt")


class TestPassages:
    def test_keeps_a_passage_that_is_in_the_text(self) -> None:
        reply = "تصمیم گرفتیم قیمت پایه را ۵۰ درصد کم کنیم.\n\nنتیجه‌ی نهایی: از اول ژانویه قیمت جدید اجرا می‌شود."
        assert excerpt.verified_passages(reply, SOURCE) == [
            "تصمیم گرفتیم قیمت پایه را ۵۰ درصد کم کنیم.",
            "نتیجه‌ی نهایی: از اول ژانویه قیمت جدید اجرا می‌شود.",
        ]

    def test_drops_a_passage_the_model_made_up_or_reworded(self) -> None:
        reply = "قیمت پایه ۵۰ درصد کم شد.\n\nنتیجه‌ی نهایی: از اول ژانویه قیمت جدید اجرا می‌شود.\n\nجمله‌ای که در متن نیست."
        assert excerpt.verified_passages(reply, SOURCE) == [
            "نتیجه‌ی نهایی: از اول ژانویه قیمت جدید اجرا می‌شود."
        ]

    def test_ignores_bullets_numbers_quotes_and_markdown_the_model_added(self) -> None:
        reply = "- «تصمیم گرفتیم قیمت پایه را ۵۰ درصد کم کنیم.»\n2. **نتیجه‌ی نهایی:** از اول ژانویه قیمت جدید اجرا می‌شود."
        assert len(excerpt.verified_passages(reply, SOURCE)) == 2

    def test_is_blind_to_zwnj_arabic_letters_and_line_breaks(self) -> None:
        reply = "تصمیم گرفتیم قیمت پايه را ۵۰ درصد\nكم كنيم."
        assert excerpt.verified_passages(reply, SOURCE) == [
            "تصمیم گرفتیم قیمت پايه را ۵۰ درصد كم كنيم."
        ]

    def test_a_passage_is_listed_once(self) -> None:
        reply = "از اول ژانویه قیمت جدید اجرا می‌شود.\n\nاز اول ژانویه قیمت جدید اجرا می‌شود."
        assert excerpt.verified_passages(reply, SOURCE) == [
            "از اول ژانویه قیمت جدید اجرا می‌شود."
        ]

    def test_digit_scripts_and_punctuation_do_not_matter(self) -> None:
        assert excerpt.verified_passages("قیمت پایه را 50 درصد کم کنیم.", SOURCE)
        assert excerpt.verified_passages("قیمت پایه را ٥٠ درصد کم کنیم.", SOURCE)

    def test_nothing_matching_gives_an_empty_list(self) -> None:
        assert excerpt.verified_passages("چیزی که نیست.", SOURCE) == []


def _source(monkeypatch, source=SOURCE, error=None):
    artifact = SimpleNamespace(content=source)
    mock = AsyncMock(side_effect=error) if error else AsyncMock(return_value=artifact)
    monkeypatch.setattr("apps.bots.common.models.Artifact.get", mock)


@pytest.mark.asyncio
class TestResult:
    async def test_only_passages_of_the_text_are_kept_and_stored(self, monkeypatch) -> None:
        _source(monkeypatch)
        meta = {"excerpt_source_artifact_id": "a1"}
        result = await routes._checked_excerpt(
            "تصمیم گرفتیم قیمت پایه را ۵۰ درصد کم کنیم.\n\nجمله‌ی ساختگی.", meta, "fa"
        )
        assert result == "- تصمیم گرفتیم قیمت پایه را ۵۰ درصد کم کنیم."
        assert "excerpt_none" not in meta

    async def test_a_title_goes_on_a_kept_list(self, monkeypatch) -> None:
        async def topic(*_a, **_k):
            return "قیمت‌گذاری"

        monkeypatch.setattr("apps.bots.common.titles.suggest_result_title", topic)
        result = await routes._with_action_title(
            "- یک گزیده‌ی درست.", action_name="excerpt", locale="fa",
            user_id="u", workspace_id=None, meta={},
        )
        assert result.startswith("# گزیده‌ی سخن: قیمت‌گذاری\n\n- یک")

    async def test_when_nothing_is_in_the_text_the_user_is_told_without_a_title(
        self, monkeypatch
    ) -> None:
        _source(monkeypatch)
        meta = {"excerpt_source_artifact_id": "a1"}
        note = await routes._checked_excerpt("جمله‌ی ساختگی.", meta, "fa")
        assert "ساختگی" not in note and "گزیده" in note and meta["excerpt_none"]
        titled = await routes._with_action_title(
            note, action_name="excerpt", locale="fa", user_id="u",
            workspace_id=None, meta=meta,
        )
        assert titled == note

    @pytest.mark.parametrize("failure", ["error", "empty", "missing_id"])
    async def test_an_unchecked_reply_is_never_shown(self, monkeypatch, failure) -> None:
        if failure == "error":
            _source(monkeypatch, error=RuntimeError("db"))
        elif failure == "empty":
            _source(monkeypatch, source="")
        else:
            _source(monkeypatch)
        meta = {} if failure == "missing_id" else {"excerpt_source_artifact_id": "a1"}
        if failure == "missing_id":
            monkeypatch.setattr(
                "apps.bots.common.models.Artifact.get",
                AsyncMock(side_effect=ValueError("no id")),
            )
        note = await routes._checked_excerpt("یک گزیده‌ی ادعایی.", meta, "fa")
        assert "ادعایی" not in note and meta["excerpt_none"]
