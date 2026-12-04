"""Verify approved audio still reaches the browser when cancelled dialogue calls linger."""

from threading import Event

import pytest

from app.media import synthesize_reply
from app.transport import SessionRegistry
from conversation import service
from test_app import app, bootstrap, connect, media, origin, receive, send


pytestmark = pytest.mark.usefixtures("approved_safety")
from test_continuous_speech import after_greeting


def test_each_pool_bounds_running_and_queued_jobs_and_releases_cancelled_slots():
    registry = SessionRegistry()
    release = Event()
    model_started = [Event() for _ in range(8)]
    audio_started = [Event() for _ in range(4)]

    def wait_for_release(entered):
        entered.set()
        assert release.wait(5)

    def audio_job(entered):
        def provider(*_args, **_kwargs):
            wait_for_release(entered)
            yield b"\x01\x00", 24000
        return registry.submit_audio(synthesize_reply, provider, [("sentence", "你好。")], "neutral",
                                     1.0, lambda: False, lambda *args, **kwargs: None)

    try:
        model_jobs = [registry.submit(wait_for_release, started) for started in model_started]
        assert all(model_jobs) and all(e.wait(2) for e in model_started[:4])
        assert not any(e.is_set() for e in model_started[4:])
        assert registry.submit(wait_for_release, Event()) is None
        audio_jobs = [audio_job(started) for started in audio_started]
        assert all(audio_jobs) and all(e.wait(2) for e in audio_started[:2])
        assert not any(e.is_set() for e in audio_started[2:])
        assert audio_job(Event()) is None
        assert audio_jobs[-1].cancel()
        assert audio_job(Event()) is not None
        assert registry.submit(wait_for_release, Event()) is None
    finally:
        release.set()
        registry.executor.shutdown(wait=True, cancel_futures=True)
        registry.audio_executor.shutdown(wait=True, cancel_futures=True)


@pytest.mark.parametrize("reply_kind", ["greeting", "priority"])
def test_approved_audio_while_four_interrupted_model_calls_are_running(app, media, origin, reply_kind):
    words = ["今天有一件事想聊。", "我打算从早晨开始讲。", "先从教室说起。", "进门时我看到窗户开着。"]
    started = {word: Event() for word in words}
    finished = {word: Event() for word in words}
    release = Event()
    reviewed = []
    spoken = []

    def generate(context):
        word = context["text"]
        started[word].set()
        try:
            assert release.wait(15)
            return {"intent": "listen", "sentences": ["可以继续聊。"],
                    "voice_style": "gentle", "memory_draft": None}
        finally:
            finished[word].set()

    def synthesize(text, _style, _cancelled, **_settings):
        spoken.append(text)
        yield b"\x01\x00", 24000

    def check_delivery(ws, sid):
        captions = [receive(ws, sid, "reply.text") for _ in range(2)]
        chunks = [receive(ws, sid, "reply.audio") for _ in captions]
        assert [c["sentence_id"] for c in chunks] == [c["sentence_id"] for c in captions]
        assert all(c["is_last"] and c["turn_id"] == captions[0]["turn_id"] for c in chunks)
        assert spoken == [c["text"] for c in captions]
        assert not any(done.is_set() for done in finished.values())

    service.configure(store=app.extensions["psyche_memory"], generator=generate,
                      reviewer=lambda _, proposal: reviewed.append(proposal) or True)
    media.synthesize = synthesize
    try:
        with after_greeting(app, origin, audio_output=True) as (ws, sid):
            previous = None
            for index, word in enumerate(words):
                send(ws, sid, "input.text", input_id=f"old-{index}", text=word)
                if previous:
                    assert receive(ws, sid, "turn.cancel")["turn_id"] == previous
                    assert receive(ws, sid, "turn.state")["state"] == "interrupted"
                assert receive(ws, sid, "transcript")["text"] == word
                previous = receive(ws, sid, "turn.state")["turn_id"]
                assert started[word].wait(2)

            if reply_kind == "priority":
                send(ws, sid, "input.text", input_id="new", text="我现在想自杀。")
                assert receive(ws, sid, "turn.cancel")["turn_id"] == previous
                assert receive(ws, sid, "turn.state")["state"] == "interrupted"
                assert receive(ws, sid, "transcript")["input_id"] == "new"
                assert receive(ws, sid, "turn.state")["turn_id"] != previous
                assert receive(ws, sid, "safety.notice")["phase"] == "final"
                check_delivery(ws, sid)
            else:
                send(ws, sid, "turn.cancel", turn_id=previous, reason="user_stop")
                assert receive(ws, sid, "turn.cancel")["turn_id"] == previous
                assert receive(ws, sid, "turn.state")["state"] == "interrupted"
                client = app.test_client()
                client.get("/")
                other = bootstrap(client)
                with connect(client, origin) as fresh:
                    send(fresh, other, "session.ready", audio_output=True)
                    assert receive(fresh, other, "turn.state")["reason"] == "greeting"
                    check_delivery(fresh, other)
            release.set()
            assert all(done.wait(2) for done in finished.values())
            assert ws.receive(timeout=0.2) is None
            assert not reviewed
    finally:
        release.set()
