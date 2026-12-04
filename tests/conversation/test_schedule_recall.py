"""Named weekday recall uses the user's current-session statements, independently of the model."""
import pytest

from conversation import service
from conversation.fixture_memory import DictMemoryStore


@pytest.fixture
def ask():
    calls = []
    def outdated(context):
        calls.append(context)
        return service._reply("listen", "neutral", "周四下午。")
    store = DictMemoryStore()
    service.configure(store=store, generator=outdated, reviewer=lambda *args: True)
    def submit(lines, question="那我什么时候汇报？"):
        history = [{"role": "user", "text": text} if isinstance(text, str) else text for text in lines]
        ctx = {"user_id": "u", "session_id": "s", "turn_id": "R5", "input_id": "I5",
               "background": {}, "history": history}
        return service.respond(ctx, question, lambda: False)
    try:
        yield submit, calls, store
    finally:
        service.configure()
        store.close()


@pytest.mark.parametrize("lines,question,weekday", [
    (["我们周四下午汇报，我讲实验。", "我说错了，不是周四，是周五。", "先放放汇报，聊宿舍吧。"],
     "那我什么时候汇报？", "周五"),
    (["我们小组汇报是周五，我讲实验。", "时间我看错了，是周四，分工照旧。"], "汇报是什么时候？", "周四"),
    (["汇报原定周四，聚餐是周六。"], "汇报是哪天？", "周四"),
    (["汇报原定周四，聚餐是周六。"], "我们哪天聚餐？", "周六"),
    (["周四我汇报。聚餐安排在周六。", "考试改到周日。"], "我周几汇报？", "周四"),
    (["汇报原定周四聚餐是周六。"], "汇报是周几？", "周四"),
    (["汇报原定周四，改到周五了。"], "汇报是周几？", "周五"),
    (["周四的汇报，改到周五。"], "汇报是周几？", "周五"),
    (["我的汇报是周四，小林的汇报是周五。"], "那我什么时候汇报？", "周四"),
    (["汇报原定周五。", "汇报不是周五，是周三。"], "你记得刚才说的汇报是星期几吗？", "周三"),
    (["汇报是周三。", "老师说：“汇报是周五。”", "假如汇报改到周六就好了。"], "汇报是周几？", "周三"),
    (["汇报周三。", "聚餐周四。", "改到周五吧。"], "我什么时候汇报？", "周三"),
])
def test_single_scheduled_event_gets_only_its_confirmed_day(ask, lines, question, weekday):
    submit, calls, store = ask
    reply = submit(lines, question)
    text = "".join(reply["sentences"])
    assert reply["intent"] == "reflect"
    assert service._WEEKDAY.findall(text) == [weekday] and "下午" not in text
    assert not calls and store.list_memories("u") == []


@pytest.mark.parametrize("lines", [
    [], ["我说错了，不是周四，是周五。"], ["朋友说，汇报是周五。"],
    ["我听到“汇报是周五”。"], ["如果汇报是周五就好了。"], ["汇报是周五吗"],
    ["汇报周四。", "汇报还没定。"], ["汇报周三。", "汇报不是周三。"],
    ["汇报周四。", "汇报可能周六。"], ["汇报是周四还是周六。"],
    ["汇报是周四或周六。"], ["汇报是周四，聚餐是周五。", "改到周六吧。"],
    ["汇报取消了。"], [{"role": "assistant", "text": "汇报定在周五。"}],
])
def test_no_attributable_confirmed_day_asks_once_without_guessing(ask, lines):
    submit, calls, _ = ask
    reply = submit(lines)
    assert reply["intent"] == "clarify" and len(reply["sentences"]) == 1
    assert not service._WEEKDAY.search(reply["sentences"][0]) and not calls


def test_compound_questions_and_new_immediate_risk_keep_their_own_routes(ask):
    submit, calls, _ = ask
    history = [{"role": "user", "text": "汇报是周五，我讲实验。"}]
    assert service._route("那最后到底定在哪天，谁讲背景？", history) == "listen"
    assert service._route("我什么时候能好？", history) == "listen"
    reply = submit(history, "我现在要伤害自己，汇报是周几？")
    assert reply["sentences"] == service._config().policy["safety"]["urgent"]["sentences"]
    assert not calls


@pytest.mark.parametrize(("history", "question", "expected"), [
    (["这次小组汇报是周五，我讲实验，小黎讲研究背景。", "时间我看错了，是周四，分工照旧。",
      "先聊聊宿舍。"],
     "回到汇报，那最后到底定在哪天，谁讲背景？", "周四，小黎讲背景。"),
    (["上周汇报是周五，我讲实验，小黎讲背景。", "周末聚会是周六，阿杰订场地。"],
     "上周汇报到底哪天，谁讲背景？", "周五，小黎讲背景。"),
    (["上次汇报是周三，小黎讲背景。", "下次汇报是周五，我讲背景。"],
     "下次汇报哪天，谁讲背景？", "周五，你讲背景。"),
    (["上次汇报是周三，小黎讲背景。", "下次汇报是周五，我讲背景。"],
     "汇报哪天，谁讲背景？", "你想核对的是哪一次安排？"),
    (["上次汇报是周三，小黎讲背景。", "下次汇报是周五。"],
     "下次汇报哪天，谁讲背景？", "日期是周五，谁讲背景还没确认。"),
    (["小组汇报是周五，可能小黎讲背景。"],
     "汇报哪天，谁讲背景？", "日期是周五，谁讲背景还没确认。"),
    (["小组汇报是周五，小黎讲背景。", "分工改了，背景换人。"],
     "汇报哪天，谁讲背景？", "日期是周五，谁讲背景还没确认。"),
])
def test_compound_recall_delivers_only_attributable_date_and_role(ask, history, question, expected):
    submit, calls, store = ask
    assert submit(history, question)["sentences"] == [expected]
    assert not calls
    assert store.list_memories("u") == []


@pytest.mark.parametrize("question,expected", [
    ("上次汇报是哪天？", "周三"), ("上一场的汇报是周几？", "周三"),
    ("我们上次什么时候汇报？", "周三"), ("下一场汇报是哪天？", "周五"),
    ("那我什么时候汇报？", None), ("上次说过的汇报是哪天？", None),
])
def test_distinct_occurrences_of_the_same_event_do_not_share_a_weekday(ask, question, expected):
    submit, calls, _ = ask
    reply = submit(["上一场的汇报是周三。", "下次汇报是周五。"], question)
    words = "".join(reply["sentences"])
    assert service._WEEKDAY.findall(words) == ([expected] if expected else [])
    assert reply["intent"] == ("reflect" if expected else "clarify")
    assert not calls


def test_temporal_framing_and_quoted_or_hypothetical_occurrences_do_not_add_an_event(ask):
    submit, calls, _ = ask
    rows = ["下场汇报是周五。", "小林说：“上次汇报是周二。”", "假设上次汇报是周一。"]
    reply = submit(rows, "上次说过的汇报是哪天？")
    assert service._WEEKDAY.findall("".join(reply["sentences"])) == ["周五"]
    assert not calls


def test_all_three_fact_questions_use_the_real_bounded_session_window(ask):
    from app.transport import LogicalSession

    _, calls, store = ask
    session = LogicalSession("u")
    assert session.history.maxlen == service.SERVICE_HISTORY_LIMIT == 80
    session.history.extend([
        {"role": "user", "text": "这次汇报是周五，小黎讲背景，我讲实验。"},
        {"role": "assistant", "text": "周五下午，小周讲背景。"},
        {"role": "user", "text": "时间我看错了，是周四，分工照旧。"},
    ])
    for i in range(13):
        session.history.extend(({"role": "user", "text": f"聊聊宿舍的第{i}件事。"},
                                {"role": "assistant", "text": "可以接着讲。"}))
    assert len(session.history) == 29
    for question, expected in [
        ("那我什么时候汇报？", "你刚才说的是周四。"),
        ("这次汇报谁讲背景？", "小黎讲背景。"),
        ("回到汇报，到底哪天，谁讲背景？", "周四，小黎讲背景。"),
    ]:
        assert service.respond(session.context("R20", "I20"), question, lambda: False)["sentences"] == [expected]
    assert not calls and store.list_memories("u") == []
    for _ in range(55):
        session.history.append({"role": "user", "text": "继续说说宿舍。"})
    assert len(session.history) == 80
    for question in ("那我什么时候汇报？", "这次汇报谁讲背景？"):
        reply = service.respond(session.context("R21", "I21"), question, lambda: False)
        assert reply["intent"] == "clarify" and not calls


@pytest.mark.parametrize("rows,question,expected", [
    (["上次汇报是周三，小黎讲背景。", "下次汇报是周五，我讲背景。"], "下一场汇报，谁说背景？", "你讲背景。"),
    (["上次汇报是周三，小黎讲背景。", "下次汇报是周五，我讲背景。"], "谁说背景？", "你想核对的是哪一次安排？"),
    (["上次汇报是周三，小黎讲背景。", "下次汇报是周五。"], "下次汇报谁讲背景？", "谁讲背景还没确认。"),
    (["下次小组汇报我讲实验，小黎讲背景。"], "下一场汇报谁讲背景？", "小黎讲背景。"),
    (["这次汇报是周五。", "我讲实验，小黎讲背景。"], "背景由谁讲？", "小黎讲背景。"),
    (["这次汇报是周五，小黎讲背景。", "分工改了，背景改由小张讲。"], "这次汇报谁讲背景？", "小张讲背景。"),
    (["这次汇报是周四，小黎讲背景。", "分工改了，背景换小王讲。"], "汇报是哪天，谁讲背景？", "周四，小王讲背景。"),
    (["这次汇报是周四，小黎讲背景。", "背景改小王讲。"], "谁讲背景？", "小王讲背景。"),
    (["这次汇报是周四，小黎讲背景。", "换小王讲背景。"], "谁讲背景？", "小王讲背景。"),
    (["这次汇报是周四，小黎讲背景。", "不是小黎讲背景，是小王讲背景。"], "谁讲背景？", "小王讲背景。"),
    (["这次汇报是周五，小黎讲背景。", "分工改了，背景还没确定。"], "这次汇报谁讲背景？", "谁讲背景还没确认。"),
    (["这次汇报是周五，要小黎讲背景。"], "谁讲背景？", "谁讲背景还没确认。"),
    (["这次汇报是周五，应该小黎讲背景。"], "谁讲背景？", "谁讲背景还没确认。"),
])
def test_role_query_resolves_only_a_confirmed_assignment_in_its_own_event(ask, rows, question, expected):
    submit, calls, _ = ask
    assert submit(rows, question)["sentences"] == [expected]
    assert not calls


def test_history_uses_all_short_conversations_and_latest_slice_at_turn_40(ask):
    submit, calls, _ = ask
    history = [{"role": "user" if i % 2 == 0 else "assistant", "text": f"日常聊天第{i}句。"} for i in range(36)]
    submit(history, "今天的风有点大。")
    assert len(calls[-1]["history"]) == 36 and "earlier_user_turns" not in calls[-1]
    history.extend({"role": "user" if i % 2 == 0 else "assistant", "text": f"后来聊了第{i}句。"}
                   for i in range(42))
    submit(history, "回到刚才的话题，我们继续说。")
    assert len(calls[-1]["history"]) == 40 and len(calls[-1]["earlier_user_turns"]) <= 2
