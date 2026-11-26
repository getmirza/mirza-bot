"""The notes button tells AI Toolkit which transcript the notes come from."""

from types import SimpleNamespace

from apps.bots.common.callbacks.chat import _timed_source


def test_source_task_is_named() -> None:
    artifact = SimpleNamespace(meta_data={"source_task_uid": "s1", "task_uid": "t1"})
    assert _timed_source(artifact) == {"timed_source_uid": "s1"}


def test_task_uid_is_the_fallback() -> None:
    assert _timed_source(SimpleNamespace(meta_data={"task_uid": "t1"})) == {
        "timed_source_uid": "t1"
    }


def test_nothing_to_name() -> None:
    assert _timed_source(None) == {}
    assert _timed_source(SimpleNamespace(meta_data={})) == {}
