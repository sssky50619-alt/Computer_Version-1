from threading import Event
from time import monotonic

from app import transport
from conversation import service
from test_app import app, media, origin, receive, send, shown
from test_continuous_speech import after_greeting


def test_cancelled_model_turns_cannot_accumulate_past_queue_capacity():
    registry = transport.SessionRegistry()
    started = [Event() for _ in range(4)]
    release = Event()
    ran_after_cancel = Event()

    def block(entered):
        entered.set()
        assert release.wait(8)

    try:
        running = [registry.submit(block, entered) for entered in started]
        assert all(running) and all(entered.wait(2) for entered in started)

        for _ in range(4):
            waiting = registry.submit(ran_after_cancel.set)
            assert waiting is not None and waiting.cancel()
        for _ in range(20):
            assert registry.submit(ran_after_cancel.set) is None

        release.set()
        for future in running:
            future.result(timeout=2)
        registry.executor.shutdown(wait=True)
        assert not ran_after_cancel.is_set()
        for _ in range(8):
            assert registry.slots.acquire(blocking=False)
        assert not registry.slots.acquire(blocking=False)
    finally:
        release.set()
        registry.executor.shutdown(wait=True, cancel_futures=True)
        registry.audio_executor.shutdown(wait=True, cancel_futures=True)


def test_queued_turn_falls_back_while_four_uncancellable_calls_are_still_running(app, origin, monkeypatch):
    monkeypatch.setattr(transport, "MODEL_QUEUE_SECONDS", 0.15)
    texts = ["我想聊早上的事。", "先从教室说起。", "进门时窗户开着。", "后来我们坐下来了。"]
    entered = {text: Event() for text in texts}
    release = Event()
    generated = []
    reviewed = []
    reply = service._reply("listen", "gentle", "坐下来以后，你有时间缓一缓。")

    def generate(context):
        text = context["text"]
        generated.append(text)
        if text in entered:
            entered[text].set()
            assert release.wait(10)
        return reply

    service.configure(store=app.extensions["psyche_memory"], generator=generate,
                      reviewer=lambda _ctx, value: reviewed.append(value) or True)
    try:
        with after_greeting(app, origin) as (ws, sid):
            previous = None
            for index, text in enumerate(texts):
                send(ws, sid, "input.text", input_id=f"old-{index}", text=text)
                if previous:
                    assert receive(ws, sid, "turn.cancel")["turn_id"] == previous
                    assert receive(ws, sid, "turn.state")["state"] == "interrupted"
                assert receive(ws, sid, "transcript")["text"] == text
                previous = receive(ws, sid, "turn.state")["turn_id"]
                assert entered[text].wait(2)

            start = monotonic()
            send(ws, sid, "input.text", input_id="queued", text="刚才说到大家都坐下了。")
            assert receive(ws, sid, "turn.cancel")["turn_id"] == previous
            assert receive(ws, sid, "turn.state")["state"] == "interrupted"
            assert receive(ws, sid, "transcript")["input_id"] == "queued"
            waiting = receive(ws, sid, "turn.state")["turn_id"]
            delivered = receive(ws, sid, "reply.text")
            assert delivered["turn_id"] == waiting
            assert delivered["text"] == service.model_queue_reply()["sentences"][0]
            assert monotonic() - start < 2
            assert generated == texts and reviewed == []
            shown(ws, sid, delivered)
            assert receive(ws, sid, "turn.state")["state"] == "ready"

            release.set()
            send(ws, sid, "input.text", input_id="next", text="我们后来歇了一会儿。")
            assert receive(ws, sid, "transcript")["input_id"] == "next"
            next_turn = receive(ws, sid, "turn.state")["turn_id"]
            final = receive(ws, sid, "reply.text")
            assert final["turn_id"] == next_turn and final["text"] == reply["sentences"][0]
            assert generated == [*texts, "我们后来歇了一会儿。"]
            assert reviewed == [reply]
    finally:
        release.set()


def test_full_model_pool_keeps_final_input_and_returns_a_fallback(app, origin, monkeypatch):
    monkeypatch.setattr(transport.SessionRegistry, "submit", lambda *_: None)
    with after_greeting(app, origin) as (ws, sid):
        send(ws, sid, "input.text", input_id="full-pool", text="我想接着说一件事情。")
        transcript = receive(ws, sid, "transcript")
        assert transcript["is_final"] and transcript["input_id"] == "full-pool"
        entered = receive(ws, sid, "turn.state")
        reply = receive(ws, sid, "reply.text")
        assert reply["turn_id"] == entered["turn_id"]
        assert reply["text"] == service.model_queue_reply()["sentences"][0]
