from conversation import service
from conversation.memory import MemoryStore
from conversation.strategy import visual_delivery


def test_turn_50_reads_turn_5_and_links_the_original_source(tmp_path):
    store = MemoryStore(tmp_path / "weekly.sqlite")
    service.configure(store=store)
    try:
        assert store.set_archive_consent("u", True)
        assert store.start_archive_session("u", "s")
        for ordinal in range(1, 50):
            text = "我五点去图书馆。" if ordinal == 5 else f"这是第{ordinal}轮的文字。"
            assert store.archive_turn("u", "s", f"R{ordinal}", text)
        ctx = {
            "user_id": "u", "session_id": "s", "turn_id": "R50", "input_id": "I50",
            "history": [], "background": {}, "archive_enabled": True, "decision_trace_sink": [],
        }
        reply = service.respond(ctx, "第五轮我说了什么？", lambda: False)
        assert reply["sentences"] == ["你当时说：“我五点去图书馆。”"]
        trace = ctx["decision_trace_sink"][0]
        assert trace["rule"] == "recall"
        assert trace["sentences"][0]["available_evidence"][-1] == {"type": "archived_turn", "id": "R5"}
        assert "图书馆" not in str(trace)
    finally:
        service.configure()
        store.close()


def test_visual_state_is_optional_and_self_report_wins():
    state = {"quality": "good", "age_ms": 120, "affect": {
        "source": "blendshape-au-v2", "arousal": .7, "confidence": .6,
    }}
    assert visual_delivery(state, "我想继续说。", "listen") == "unhurried"
    assert visual_delivery(state, "我其实很平静。", "listen") is None
    assert visual_delivery(state, "我想继续说。", "urgent") is None
    assert visual_delivery({**state, "age_ms": 1501}, "我想继续说。", "listen") is None


def test_later_session_answers_with_the_corrected_date_and_references_it():
    store = MemoryStore(":memory:")
    service.configure(store=store)
    try:
        store.set_archive_consent("u", True)
        store.start_archive_session("u", "first")
        store.archive_turn("u", "first", "old", "答辩原定在周四。")
        store.archive_turn("u", "first", "corrected", "我说错了，改成周五。")
        store.close_archive_session("u", "first")
        store.start_archive_session("u", "next")
        ctx = {
            "user_id": "u", "session_id": "next", "turn_id": "R1", "input_id": "I1",
            "history": [], "background": {}, "archive_enabled": True, "decision_trace_sink": [],
        }
        reply = service.respond(ctx, "答辩是星期几？", lambda: False)
        assert reply["sentences"] == ["你刚才说的是周五。"]
        assert {"type": "archived_turn", "id": "corrected"} in (
            ctx["decision_trace_sink"][0]["sentences"][0]["available_evidence"]
        )
    finally:
        service.configure()
        store.close()
