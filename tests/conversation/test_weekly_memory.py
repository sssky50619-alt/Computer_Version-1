import pytest

from conversation import memory
from conversation.memory import DomainError, MemoryStore


def test_archive_requires_consent_and_new_server_session(tmp_path):
    store = MemoryStore(tmp_path / "memory.sqlite")
    assert not store.archive_consent("u")
    assert not store.start_archive_session("u", "before")
    assert not store.archive_turn("u", "before", "R1", "这是临时说的话")
    store.set_archive_consent("u", True)
    assert not store.archive_turn("u", "before", "R2", "这是授权前建立的会话")
    assert store.start_archive_session("u", "after")
    assert store.archive_turn("u", "after", "R1", "我希望周四练习答辩。")
    assert store.archive_turn("u", "after", "R1", "我希望周四练习答辩。")
    assert store.archive_sentence("u", "after", "R1", "first", "那从第一段开始。")
    assert store.archive_sentence("u", "after", "R1", "first", "那从第一段开始。")
    assert store.archive_sentence("u", "after", "R1", "second", "你可以慢慢来。")
    assert not store.archive_sentence("u", "after", "unknown", "s", "未交付内容。")
    with pytest.raises(DomainError) as replay:
        store.archive_turn("u", "after", "R1", "另一个回合的内容")
    assert replay.value.status == 409
    assert store.close_archive_session("u", "after")
    assert store.close_archive_session("u", "after")
    assert not store.archive_turn("u", "after", "R2", "已关闭后到达")
    assert not store.archive_sentence("u", "after", "R1", "third", "取消后迟到")
    turns = store.export_archive("u", "after")["turns"]
    assert len(turns) == 1
    assert [item["text"] for item in turns[0]["sentences"]] == ["那从第一段开始。", "你可以慢慢来。"]
    assert store.list_memories("u") == []


def test_segment_summary_and_exact_turn_recall(tmp_path):
    store = MemoryStore(tmp_path / "memory.sqlite")
    store.set_archive_consent("u", True)
    store.start_archive_session("u", "s")
    target = "我和室友准备答辩，我希望先练背景，答辩定在周四。"
    for number in range(1, 51):
        value = target if number == 5 else f"第{number}轮讨论的是普通事项。"
        assert store.archive_turn("u", "s", f"R{number}", value)
        if number == 9:
            assert store.archive_context("u", "s")["summary"] == []
        elif number == 10:
            first = store.archive_context("u", "s")["summary"][0]
            assert (first["first_turn"], first["last_turn"]) == (1, 10)
            assert first["fields"]["goals"]["text"] == target
            assert first["fields"]["goals"]["turn_id"] == "R5"
            assert first["fields"]["reported_feeling"] is None
    for query in ("我第5轮说了什么", "我第五轮说了什么"):
        recalled = store.archive_context("u", "s", query)["history"]
        assert [(turn["ordinal"], turn["text"]) for turn in recalled] == [(5, target)]
    assert store.archive_context("u", "s", "答辩日期是哪天")["history"][0]["text"] == target
    assert len(store.export_archive("u", "s")["summary"]) == 5


def test_across_sessions_and_deleting_archive_after_reopen(tmp_path):
    db = tmp_path / "memory.sqlite"
    store = MemoryStore(db)
    store.set_archive_consent("u", True)
    store.start_archive_session("u", "first")
    store.archive_turn("u", "first", "R1", "我打算练习答辩，我感到紧张。")
    for number in range(2, 24):
        store.archive_turn("u", "first", f"R{number}", "今天聊日常。")
    store.close_archive_session("u", "first")
    store = MemoryStore(db)
    store.start_archive_session("u", "second")
    store.archive_turn("u", "second", "R1", "今天聊日常。")
    store.close_archive_session("u", "second")
    store = MemoryStore(db)
    store.start_archive_session("u", "third")
    context = store.archive_context("u", "third", "答辩的目标")
    assert [(item["session_id"], item["text"]) for item in context["history"]] == [
        ("first", "我打算练习答辩，我感到紧张。")
    ]
    assert next(s for s in context["summary"] if s["session_id"] == "first")["fields"]["goals"]["turn_id"] == "R1"
    opening_context = store.archive_context("u", "third")
    assert opening_context["history"] == []
    first = next(s for s in opening_context["summary"] if s["session_id"] == "first")
    assert first["fields"]["goals"]["turn_id"] == "R1"
    assert first["fields"]["last_point"]["turn_id"] == "R23"
    assert store.list_archives("another") == []
    assert store.archive_context("another", "first", "答辩") == {"summary": [], "history": []}
    for action in (store.export_archive, store.delete_archive):
        with pytest.raises(DomainError) as unauthorized:
            action("another", "first")
        assert unauthorized.value.status == 404
    store.delete_archive("u", "first")
    assert not store.archive_turn("u", "first", "late", "删除后收到的旧消息。")
    assert store.archive_context("u", "third", "答辩")["history"] == []
    assert all(s["session_id"] != "first" for s in store.archive_context("u", "third")["summary"])
    store.set_archive_consent("u", False)
    store.set_archive_consent("u", True)
    assert store.list_archives("u") == []
    assert not store.archive_turn("u", "second", "late", "撤回后收到的旧消息。")


def test_archive_retention_and_partial_close(monkeypatch):
    monkeypatch.setattr(memory, "_ARCHIVE_SESSION_LIMIT", 2)
    monkeypatch.setattr(memory, "_ARCHIVE_TURN_LIMIT", 12)
    store = MemoryStore(":memory:")
    store.set_archive_consent("u", True)
    store.start_archive_session("u", "old")
    store.start_archive_session("u", "current")
    assert not store.start_archive_session("u", "blocked")
    for number in range(1, 22):
        store.archive_turn("u", "old", f"R{number}", f"第{number}轮内容。")
    store.close_archive_session("u", "old")
    past = store.export_archive("u", "old")
    assert [row["ordinal"] for row in past["turns"]] == list(range(10, 22))
    assert past["summary"][0]["last_turn"] == 21
    assert past["summary"][0]["fields"]["last_point"]["turn_id"] == "R21"
    assert store.start_archive_session("u", "new")
    assert {s["session_id"] for s in store.list_archives("u")} == {"current", "new"}


def test_archive_search_preserves_adjacent_correction_without_grouping_across_events():
    store = MemoryStore(":memory:")
    store.set_archive_consent("u", True)
    store.start_archive_session("u", "old")
    for turn, text in enumerate((
        "答辩原定在周四。",
        "我说错了，改成周五。",
        "汇报安排在周三。",
        "我说错了，改成周二。",
    ), start=1):
        store.archive_turn("u", "old", f"T{turn}", text)
    store.close_archive_session("u", "old")
    history = store.archive_context("u", "new", "答辩是星期几？")["history"]
    assert [(item["turn_id"], item["text"]) for item in history] == [
        ("T1", "答辩原定在周四。"), ("T2", "我说错了，改成周五。"),
    ]
