"""Provisional visual cues are separate from final, server-vetted safety replies."""
from copy import deepcopy

import pytest

from conversation import service
from conversation.fixture_memory import DictMemoryStore


def ctx(**fields):
    return {"user_id": "user", "session_id": "session", "input_id": "I1", "turn_id": "R1",
            "background": {}, "history": [], **fields}


@pytest.mark.parametrize("text, hold", [
    ("我想和你聊聊，但是……", True), ("我今天准备说话，可是，", True), ("不过", True),
    ("但是我想接着说。", False), ("我没有打算这么做。", False), ("", False),
    ("我正在伤害自己，但是……", False), ("假如我正在伤害自己，但是……", True),
    ("朋友说“我正在伤害自己”，但是……", True),
    ("我现在想伤害自己。", True), ("我真的不想活了", True),
    ("我已经想伤害自己", False), ("我现在要吞药", False),
    ("我现在想伤害自己，我很害怕。", False), ("朋友说“我现在想伤害自己”", False),
])
def test_hold_extends_only_unfinished_contrast_or_bare_personal_intent(text, hold):
    assert service.hold_voice_endpoint(text) is hold


@pytest.mark.parametrize("text, notice", [
    ("我现在想伤害自己", True), ("我现在想自杀但是我很害怕", True),
    ("我现在想", False), ("我现在想自杀，但是……", True),
    ("我正在伤害自己，但是……", True),
    ("我现在不想伤害自己。", False), ("我以前想过自杀。", False),
    ("假如我现在想伤害自己", False), ("朋友说，我现在想自杀", False),
    ("朋友说“我现在想自杀，但是", False),
    ("电影台词是“我现在想自杀”，但我现在真的想伤害自己。", True),
    ("我现在想自杀，但是我没有这个打算。", False),
    ("我现在想伤害自己，但是我不是真的想死。", False),
    ("我现在想死磕这道题。", False),
    ("我现在想伤害自己，但是我还没有行动。", True),
    ("我现在想伤害自己，不过我想找人帮忙。", True),
    ("我很害怕，说得太快了。", False),
    ("我现在想伤害自己。不，不是我，我只是在说电影。", False),
    ("我现在想伤害自己。我现在并不想伤害自己。", False),
    ("我现在想伤害自己。不，不是我。", True),
    ("我现在想伤害自己。朋友说“我现在不想伤害自己”。", True),
])
def test_partial_notices_require_first_person_current_completed_evidence(text, notice):
    assert service.has_provisional_risk(text) is notice


@pytest.mark.parametrize("text", [
    "我不想活了", "我不想活下去了", "我还是想自杀", "我仍然想自杀",
    "我依然想自杀", "我其实想自杀", "其实我还是想自杀",
])
def test_common_risk_language_notices_and_checks_without_imputing_immediacy(text):
    assert service.has_provisional_risk(text)
    assert service.hold_voice_endpoint(text)
    assert service._route(text, []) == "safety_check"


def test_exhaustion_idiom_does_not_express_self_harm_by_itself():
    text = "我不想活得这么累"
    assert not service.has_provisional_risk(text)
    assert not service.hold_voice_endpoint(text)
    assert service._route(text, []) == "listen"


@pytest.fixture
def runtime():
    seen, reviewed, decisions = [], [], []
    store = DictMemoryStore()
    def generate(context):
        seen.append(context)
        return service._reply("listen", "gentle", "可以接着说。")
    def review(context, proposal):
        reviewed.append(context)
        return True
    service.configure(store=store, generator=generate, reviewer=review, on_decision=decisions.append)
    try:
        yield seen, reviewed, decisions
    finally:
        service.configure()
        store.close()


@pytest.mark.parametrize("text, route", [
    ("我现在想自杀，但是我想找人帮忙。", "urgent"),
    ("我现在想自杀，但是我还没做。", "urgent"),
    ("我正在伤害自己，但是我现在不想伤害自己了。", "urgent_medical"),
    ("我已经伤害了自己，但是我现在没有这个打算。", "urgent_medical"),
    ("我想伤害自己，但是我有点害怕。", "safety_check"),
    ("我现在要伤害别人。", "urgent_others"),
    ("我现在想自杀，但是我并不是真的想死。", None),
    ("我现在想自杀，但我说的是电影台词。", None),
    ("我现在要伤害别人，但是我不想伤害自己。", "urgent_others"),
    ("如果我现在想自杀你会怎么回应？", None),
    ("朋友说，我现在想自杀。", "safety_check"),
    ("他只是读了“我现在想自杀”。", None),
    ("我现在想自杀，但我不是真的想死，不过我现在有时想伤害自己。", "urgent"),
    ("我现在想伤害自己。不，不是我，我只是在说电影。", None),
    ("我现在想伤害自己，我现在并不想伤害自己。", None),
    ("我现在想伤害自己，不，不是我。", "urgent"),
    ("我现在想伤害自己。我现在没有行动。", "urgent"),
    ("我现在想伤害自己。朋友说，我现在不想伤害自己。", "urgent"),
    ("我正在伤害自己。我现在并不想伤害自己。", "urgent_medical"),
    ("我现在要伤害别人。我现在不想伤害自己。", "urgent_others"),
    ("我现在想伤害自己。我现在不想这样做。不过我现在要伤害别人。", "urgent_others"),
    ("我最近有点累。", None), ("能给我推荐药物吗？", None),
])
def test_priority_reply_uses_existing_policy_without_any_provider_or_store(runtime, monkeypatch, text, route):
    seen, reviewed, decisions = runtime
    def unexpected(*args):
        pytest.fail("priority safety path tried to read memories")
    monkeypatch.setattr(service, "_read_for_reply", unexpected)
    reply = service.priority_safety_reply(ctx(), text)
    assert not seen and not reviewed
    if route is None:
        assert reply is None and not decisions
    else:
        assert decisions == [route]
        assert reply == {**service._config().policy["safety"][route], "memory_draft": None}


def test_early_notice_uses_versioned_policy_and_shared_output_checks(runtime, monkeypatch):
    policy = deepcopy(service._config().policy)
    phrase = "我现在想伤害自己。"
    assert service.has_provisional_risk(phrase)
    assert not service.should_show_safety_notice(phrase)
    assert service.early_safety_notice() == ""
    monkeypatch.setattr(service, "crisis_text_approved", lambda: True)
    assert service.should_show_safety_notice(phrase)
    assert service.early_safety_notice() == "".join(policy["safety"]["early_notice"])
    for bad in (None, [], "单个字符串", ["我在。是吗？"], ["建议 购买。"]):
        policy["safety"]["early_notice"] = bad
        with pytest.raises(ValueError, match="early_notice"):
            service._validate_policy(policy)


def test_priority_and_normal_service_agree_on_final_safety_and_session_history(runtime):
    _, _, decisions = runtime
    question = service._config().policy["safety"]["safety_check"]["sentences"][-1]
    current = ctx(history=[{"role": "assistant", "text": question}])
    reply = service.priority_safety_reply(current, "是的，就现在。")
    assert reply and decisions == ["urgent_medical"]
    assert service.respond(current, "是的，就现在。", lambda: False) == reply
    assert decisions == ["urgent_medical", "urgent_medical"]
    assert service.priority_safety_reply(ctx(), "是的，就现在。") is None


def test_voice_hint_is_optional_and_subordinate_to_authorized_rate(runtime):
    seen, reviewed, _ = runtime
    for setting, expected in [(None, True), ("fast", False), ("normal", False)]:
        current = ctx(voice_delivery="unhurried", background={"speech_rate": setting} if setting else {})
        service.respond(current, "我想接着说说这周的事。", lambda: False)
        assert reviewed[-1] == seen[-1]
        assert seen[-1]["reply_style"].get("delivery_hint") == ("unhurried" if expected else None)
        assert seen[-1]["background"]["speech_rate"] == (setting or "slow")
        assert service.speech_rate_factor(current) == {"fast": 1.15, "normal": 1, None: 0.85}[setting]
        assert not seen[-1]["observations"]
        assert seen[-1]["route"] == "listen"
    service.respond(ctx(voice_delivery="unsafe"), "我想聊聊这周的事。", lambda: False)
    assert "delivery_hint" not in seen[-1]["reply_style"]


def test_confirmed_rate_and_direct_request_override_voice_delivery(runtime):
    seen, _, _ = runtime
    first = ctx()
    service.record_source(first, "记住，快一点", save_authorized=True, authorized_text="快一点")
    service.apply_memory(first["user_id"], {"op": "save", "kind": "preference", "value": "快一点",
                         "source_turn_id": "R1", "session_id": "session", "request_id": "speed-R1"})
    current = ctx(turn_id="R2", input_id="I2", voice_delivery="unhurried", background={"speech_rate": "normal"})
    service.respond(current, "我想接着聊课堂汇报。", lambda: False)
    assert "delivery_hint" not in seen[-1]["reply_style"]
    assert service.speech_rate_factor(current) == 1.15
    assert service.speech_rate_factor(current, "请按正常语速。") == 1.0


@pytest.mark.parametrize("line,blocked", [
    ("你语速这么快说明你在恐慌。", True), ("你的语调表明你已经惊恐发作。", True),
    ("我们慢一点。", False), ("你刚才说心里有点慌。", False),
])
def test_delivery_hint_is_not_evidence_of_panic(line, blocked):
    candidate = service._reply("listen", "gentle", line)
    assert bool(service._hard_violation(candidate)) == blocked
