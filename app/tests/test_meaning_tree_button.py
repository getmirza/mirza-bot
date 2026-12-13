"""«درخت معنا»: the text as a tree of its ideas."""

from __future__ import annotations

from apps.bots.common import actions, keyboard_guard, keyboards as kb
from utils.i18n import text

LONG = "واژه " * 100


def _rows(**kwargs) -> list[list[str]]:
    keyboard = kb.md_result_keyboard("promptic", **kwargs)
    return [[b.callback_data or "url" for b in row] for row in keyboard.rows]


def _flat(rows: list[list[str]]) -> list[str]:
    return [c for row in rows for c in row]


def test_the_button_is_among_the_text_rewrites_and_translate_stays_last() -> None:
    rows = _rows(has_original=False, result=LONG)
    flat = _flat(rows)
    assert "action:tree" in flat
    assert flat.index("action:tree") < flat.index("action:translate")
    assert rows[[r for r in range(len(rows)) if "action:translate" in rows[r]][0]][-1] == (
        "action:translate"
    )


def test_a_short_text_has_no_tree_button() -> None:
    assert "action:tree" not in _flat(_rows(has_original=False, result="کوتاه است"))


def test_the_guard_strips_it_from_a_short_text_and_it_is_no_study_action() -> None:
    assert "tree" in keyboard_guard.NON_STUDY_ACTIONS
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
    assert "action:tree" not in [b.callback_data for r in cleaned.rows for b in r]
    assert "summarize_on_short" in violations


def test_the_action_runs_the_meaning_tree_prompt_and_has_names() -> None:
    assert actions.map_callback_action("tree") == "meaning_tree"
    assert actions.action_label("tree", "fa") == "درخت معنا"
    assert actions.action_label("tree", "en") == "meaning tree"
    assert "درخت معنا" in kb.button("tree")
    assert actions.progress_action_label("tree", "fa")
    assert text("action_progress.tree", locale="en") != "action_progress.tree"
