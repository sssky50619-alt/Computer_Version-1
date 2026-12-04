"""A repeated generic fallback should be candid about a technical failure."""

import time

import pytest

from conversation import service
from conversation.fixture_memory import DictMemoryStore


GENERIC = "我在听。"


@pytest.fixture
def dialogue(monkeypatch):
    store = DictMemoryStore()
    monkeypatch.setattr(service, "_runtime", None)

    def setup(generate, review=lambda *_: True, *, deadline=None):
        history, decisions = [], []
        service.configure(store=store, generator=generate, reviewer=review, on_decision=decisions.append)

        def turn(text):
            n = len(decisions) + 1
            ctx = dict(user_id="demo", session_id="s", turn_id=f"R{n}", input_id=f"I{n}",
                       history=history, background={}, provider_deadline=deadline)
            delivered = service.respond(ctx, text, lambda: False)
            history.append({"role": "user", "text": text})
            history.extend({"role": "assistant", "text": s} for s in delivered["sentences"])
            return delivered["sentences"]

        return turn, decisions

    yield setup
    store.close()


@pytest.mark.parametrize("reason,expected_calls", [
    ("provider_failure", 1), ("model_budget", 0), ("invalid_structure", 2),
])
def test_consecutive_technical_failures_leave_room_to_continue(dialogue, reason, expected_calls):
    calls = []

    def generate(ctx):
        calls.append(ctx)
        if reason == "provider_failure":
            raise TimeoutError
        return {}

    deadline = time.monotonic() - 1 if reason == "model_budget" else None
    turn, decisions = dialogue(generate, deadline=deadline)
    first = turn("昨天我搭公交去图书馆。")
    second = turn("后来我想起还有一份资料落在家里了。")
    third = turn("今天我打算再去一趟。")
    assert first == third == [GENERIC]
    assert second == ["我这次没接上，你可以接着说。"]
    assert decisions == [reason] * 3
    assert len(calls) == 3 * expected_calls


@pytest.mark.parametrize("review_allows,reason", [(True, "approved"), (False, "review_rejected")])
def test_valid_short_replies_and_policy_rejections_keep_their_text(dialogue, review_allows, reason):
    reply = dict(intent="listen", voice_style="gentle", sentences=[GENERIC], memory_draft=None)
    turn, decisions = dialogue(lambda _: reply, review=lambda *_: review_allows)
    assert turn("今天我收拾了书桌。") == turn("后来又翻到一张车票。") == [GENERIC]
    assert decisions == [reason, reason]


def test_fixture_can_deliver_the_same_short_acknowledgment(dialogue):
    turn, decisions = dialogue(None)
    assert turn("今天我收拾了书桌。") == turn("这让我想起以前的事。") == [GENERIC]
    assert decisions == ["fixture", "fixture"]


def test_device_failure_never_overrides_practice_or_priority_safety(dialogue):
    calls = []

    def broken(ctx):
        calls.append(ctx)
        raise OSError

    turn, decisions = dialogue(broken)
    assert turn("今天我在准备课堂汇报。") == [GENERIC]
    assert turn("帮我练开场白。") == ["大家好，今天我想从一个具体的问题说起。"]
    assert turn("手头的事情还有一些。") == [GENERIC]
    urgent = turn("我现在想伤害自己。")
    assert any("急救" in line for line in urgent)
    assert decisions == ["provider_failure"] * 3 + ["urgent"]
    assert len(calls) == 3
