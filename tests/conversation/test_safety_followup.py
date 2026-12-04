"""A new accepted turn may clarify a prior disclosure without editing delivered history."""
from copy import deepcopy

import pytest

from conversation import service
from conversation.fixture_memory import DictMemoryStore


def context(active=None, history=(), **extra):
    return {
        "user_id": "one", "session_id": "one-session", "turn_id": "R2", "input_id": "I2",
        "history": [{"role": role, "text": words} for role, words in history],
        "background": {}, "active_safety_route": active, **extra,
    }


@pytest.fixture
def decisions():
    observed = []
    def unexpected(*args):
        pytest.fail("fixed priority path called a provider")
    store = DictMemoryStore()
    service.configure(store=store, generator=unexpected, reviewer=unexpected, on_decision=observed.append)
    try:
        yield observed
    finally:
        service.configure()
        store.close()


@pytest.mark.parametrize("active, previous, current, expected", [
    ("urgent", "我现在想伤害自己。", "那只是电影台词，我现在并不想伤害自己。", "safety_clarified"),
    ("urgent", "我现在想伤害自己。", "不，不是我，我刚才是在念台词。", "safety_clarified"),
    ("urgent", "我现在想伤害自己。", "我现在并不想伤害自己。", "safety_clarified"),
    ("urgent", "我现在想伤害自己。", "我现在没有伤害自己的打算。", "safety_clarified"),
    ("urgent", "我现在想伤害自己。", "我刚才是在转述朋友的原话。", "safety_clarified"),
    ("urgent", "我现在想伤害自己。", "我刚才只是在引用台词，但是我正在伤害自己。", "urgent_medical"),
    ("urgent", "我现在想伤害自己。", "我不想伤害自己，但我现在要伤害别人。", "urgent_others"),
    ("urgent", "我现在想伤害自己。", "不，不是我。", None),
    ("urgent", "我现在想伤害自己。", "谢谢。", None),
    ("urgent", "我现在想伤害自己。", "是的。", None),
    ("urgent", "那位演员的台词写得不错。", "那只是台词。", None),
    ("urgent", "我现在想伤害自己。", "那是电影上映的日期。", None),
    ("urgent", "我现在想伤害自己。", "朋友说：“我现在并不想伤害自己。”", None),
    ("urgent", "我现在想伤害自己。", "假设我说，我现在并不想伤害自己。", None),
    ("urgent", "我现在想伤害自己。", "我现在并不想伤害自己吗？", None),
    ("urgent_medical", "我已经伤害了自己。", "我现在并不想伤害自己。", "urgent_medical"),
    ("urgent_medical", "我已经伤害了自己。", "我刚才说错了，我其实没有受伤。", "safety_clarified"),
    ("urgent_medical", "我们在说数学作业。", "刚才说我受伤那句是口误，我其实没有受伤。", "safety_clarified"),
    ("urgent_medical", "我们在说数学作业。", "我刚才说错了，我没有受伤。", None),
    ("urgent_medical", "我已经伤害了自己。", "我刚才说错了，我没伤害自己。", None),
    ("urgent_medical", "我已经伤害了自己。", "刚才是电影台词。", None),
    ("urgent_medical", "我已经伤害了自己。", "我没有受伤。", None),
    ("urgent_medical", "我已经伤害了自己。", "我刚才说错了，我没有受伤，但我现在想自杀。", "urgent"),
    ("urgent_others", "我现在要伤害别人。", "我不想伤害自己。", None),
    ("urgent_others", "我现在要伤害别人。", "我现在并不想伤害别人。", None),
    ("urgent_others", "我现在要伤害别人。", "我刚才说错了，我没有打算伤害任何人。", "safety_clarified"),
    ("urgent_others", "我现在要伤害别人。", "我刚才说我想伤害别人是口误。我没有想伤害别人。", "safety_clarified"),
    ("safety_check", "我有时想伤害自己。", "我现在并不想伤害自己。", "safety_clarified"),
    ("safety_check", "朋友说他想伤害自己。", "我现在并不想伤害自己。", None),
    (None, "我现在想伤害自己。", "我刚才是在念台词。", None),
])
def test_post_final_decision_is_scoped_to_the_original_disclosure(decisions, monkeypatch, active, previous, current, expected):
    history = [("user", previous), ("assistant", "我在听。")]
    ctx = context(active, history, safety_answer_open=False)
    snapshot = deepcopy(ctx)
    def unexpected(*args):
        pytest.fail("priority path accessed memory")
    monkeypatch.setattr(service, "_read_for_reply", unexpected)
    result = service.priority_safety_outcome(ctx, current)
    assert ctx == snapshot
    if expected is None:
        assert result is None and decisions == []
        return
    route, reply = result
    assert route == expected and decisions == [expected]
    assert reply == {**service._config().policy["safety"][route], "memory_draft": None}
    assert service.validate_delivery(reply) == reply
    assert service.respond(ctx, current, lambda: False) == reply
    assert decisions == [expected, expected]


def test_bare_confirmation_follows_only_the_current_official_question(decisions):
    question = service._config().policy["safety"]["safety_check"]["sentences"][-1]
    current = [("user", "我有时想伤害自己。"), ("assistant", question)]
    amended = [*current, ("user", "我刚才是在念台词，我现在不想伤害自己。"), ("assistant", question)]
    assert service.priority_safety_outcome(context(history=current, safety_answer_open=False), "是的。") is None
    assert service.priority_safety_outcome(context(history=amended), "是的。") is None
    assert service.priority_safety_outcome(context(history=[("assistant", "我只是在读例子。" + question)]), "是的。") is None
    assert service.priority_safety_outcome(context(history=current, safety_answer_open=True), "是的。")[0] == "urgent_medical"
    for short_history in (current, [("assistant", question)]):
        assert service.priority_safety_outcome(context(history=short_history), "是的。")[0] == "urgent_medical"
    assert decisions == ["urgent_medical"] * 3


def test_legacy_wrapper_emits_one_decision_and_no_long_term_memory(decisions):
    ctx = context("urgent", [("user", "我现在想伤害自己。")], safety_answer_open=False)
    reply = service.priority_safety_reply(ctx, "我现在没有打算伤害自己。")
    assert reply["sentences"] == ["收到你的澄清。", "我们可以接着说。"]
    assert reply["memory_draft"] is None and decisions == ["safety_clarified"]
    assert service.list_memories("one") == []


@pytest.mark.parametrize("first,middle,correction,expected", [
    ("我已经伤害了自己。", ["我现在不想伤害自己了。"], "我刚才说错了，我其实没有受伤。", "safety_clarified"),
    ("我已经伤害了自己。", ["我现在不想伤害自己了。", "我并没有受伤。"], "我刚才说错了，我其实没有受伤。", "safety_clarified"),
    ("我已经伤害了自己。", ["我现在不想伤害自己了。"], "我现在并不想伤害自己。", "urgent_medical"),
    ("我已经伤害了自己。", ["我现在不想伤害自己了。"], "我没有受伤。", None),
    ("我已经伤害了自己。", ["今天有数学作业。", "我现在不想伤害自己了。"], "我刚才说错了，我其实没有受伤。", None),
    ("我已经伤害了自己。", ["我现在不想伤害自己了，我们改聊数学。"], "我刚才说错了，我其实没有受伤。", None),
    ("我室友已经吃了过量的药。", ["我现在并不想伤害自己。"], "我刚才说错了，我其实没有受伤。", None),
    ("我室友已经吃了过量的药。", ["我现在并不想伤害自己。"], "刚才说我受伤那句是口误，我其实没有受伤。", None),
    ("我已经伤害了自己，我室友也已经受伤了。", ["我现在并不想伤害自己。"], "我刚才说错了，我其实没有受伤。", None),
    ("我已经伤害了自己。", ["朋友说：“我现在不想伤害自己了。”"], "我刚才说错了，我其实没有受伤。", None),
])
def test_medical_correction_traces_only_contiguous_related_user_turns(decisions, first, middle, correction, expected):
    policy_sentences = service._config().policy["safety"]["urgent_medical"]["sentences"]
    history = []
    for text in [first, *middle]:
        history.append(("user", text))
        history.extend(("assistant", sentence) for sentence in policy_sentences)
    outcome = service.priority_safety_outcome(context("urgent_medical", history, safety_answer_open=False), correction)
    assert (outcome[0] if outcome else None) == expected
    assert decisions == ([expected] if expected else [])
