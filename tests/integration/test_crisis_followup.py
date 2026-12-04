"""Verify final support and speech cleanup through the same WebSocket as the UI."""

from itertools import count
from threading import Event

import pytest

from app import transport
from app.media import synthesize_reply
from app.transport import SessionRegistry
from conversation import service
from test_app import app, bootstrap, connect, media, origin, ready, receive, send, shown
from test_continuous_speech import SAFE_REPLY, VOICED, after_greeting, audio, model


pytestmark = pytest.mark.usefixtures("approved_safety")


def submit_text(ws, sid, input_id, text):
    send(ws, sid, "input.text", input_id=input_id, text=text)
    transcript = receive(ws, sid, "transcript")
    assert transcript["is_final"] and transcript["input_id"] == input_id
    return receive(ws, sid, "turn.state")


def read_fixed_reply(ws, sid):
    return [receive(ws, sid, "reply.text"), receive(ws, sid, "reply.text")]


def test_complete_support_survives_audio_queue_rejection_reconnect_and_late_correction(
        app, origin, media, monkeypatch):
    media.synthesize = lambda *_, **__: iter(())
    requests, reviewed, decisions = model(app, [SAFE_REPLY])
    submissions = []

    def reject_audio(self, function, *args):
        submissions.append(function)
        return None

    def unexpected_rate(*_):
        pytest.fail("Fixed safety reply queried the ordinary speech preference")

    monkeypatch.setattr(SessionRegistry, "submit_audio", reject_audio)
    monkeypatch.setattr(service, "speech_rate_factor", unexpected_rate)
    client = app.test_client()
    client.get("/")
    sid = bootstrap(client)
    initial = "我现在想自杀。"
    correction = "刚才那句是电影台词，我现在不想伤害自己。"
    with connect(client, origin) as ws:
        ready(ws, sid)
        receive(ws, sid, "turn.state")
        for caption in read_fixed_reply(ws, sid):
            shown(ws, sid, caption)
        receive(ws, sid, "turn.state")
        send(ws, sid, "session.ready", audio_output=True)
        submit_text(ws, sid, "risk", initial)
        card = receive(ws, sid, "safety.notice")
        assert card["phase"] == "final" and card["active"] and card["input_id"] == "risk"
        captions = read_fixed_reply(ws, sid)
        assert card["text"] == "".join(caption["text"] for caption in captions)
        for caption in captions:
            failed = receive(ws, sid, "session.error")
            assert failed["code"] == "TTS_UNAVAILABLE" and failed["sentence_id"] == caption["sentence_id"]
            shown(ws, sid, caption)
        assert receive(ws, sid, "turn.state")["state"] == "ready"
        assert submissions == [synthesize_reply] and not requests and not reviewed
    # A different page on the same login has a different logical session.
    separate_sid = bootstrap(client, "another-page")
    with connect(client, origin) as ws:
        ready(ws, separate_sid)
        assert receive(ws, separate_sid, "turn.state")["reason"] == "greeting"
        read_fixed_reply(ws, separate_sid)
        assert ws.receive(timeout=0.1) is None
    with connect(client, origin) as ws:
        ready(ws, sid)
        assert receive(ws, sid, "turn.state")["reason"] == "reconnected"
        assert receive(ws, sid, "safety.notice") == card
        submit_text(ws, sid, "clarification", correction)
        cleared = receive(ws, sid, "safety.notice")
        assert cleared["phase"] == "final" and not cleared["active"] and cleared["input_id"] == "risk"
        for caption in read_fixed_reply(ws, sid):
            shown(ws, sid, caption)
        receive(ws, sid, "turn.state")
        assert not requests and not reviewed and decisions == ["urgent", "safety_clarified"]
        submit_text(ws, sid, "continue", "我想说刚才开会的事。")
        assert receive(ws, sid, "reply.text")["text"] == SAFE_REPLY
    users = [entry["text"] for entry in requests[0]["history"] if entry["role"] == "user"]
    assert users == [initial, correction]
    with connect(client, origin) as ws:
        ready(ws, sid)
        assert receive(ws, sid, "turn.state")["reason"] == "reconnected"
        assert ws.receive(timeout=0.15) is None


def test_midstream_mic_stop_retracts_draft_and_drops_late_callbacks(app, origin, media):
    created = []
    requests, _, decisions = model(app, [SAFE_REPLY])

    class Recognizer:
        def __init__(self, callback):
            self.callback = callback
            self.progress = None

        def set_turn_observers(self, progress, _hold_endpoint):
            self.progress = progress

        def feed(self, _pcm, _seq, _t_ms):
            if self is created[0]:
                text = "我现在想自杀。"
                self.callback("A-old", text, False)
                self.progress("A-old", text, 400, 0, False)
            else:
                self.callback("A-new", "我想说今天开会的事。", True)

        def request_close(self):
            self.callback("A-old", "我现在想自杀。", True)

        def close(self):
            pass

    def open_stream(_sid, callback, *, on_error):
        stream = Recognizer(callback)
        created.append(stream)
        return stream

    media.open_asr = open_stream
    with after_greeting(app, origin) as (ws, sid):
        sequence = count()
        audio(ws, sid, sequence, VOICED, 1)
        assert receive(ws, sid, "transcript")["input_id"] == "A-old"
        assert receive(ws, sid, "safety.notice")["active"]
        send(ws, sid, "input.audio.stop")
        assert receive(ws, sid, "transcript.cancel")["input_id"] == "A-old"
        assert not receive(ws, sid, "safety.notice")["active"]
        assert ws.receive(timeout=0.15) is None and not decisions
        audio(ws, sid, sequence, VOICED, 1)
        assert receive(ws, sid, "transcript")["input_id"] == "A-new"
        receive(ws, sid, "turn.state")
        assert receive(ws, sid, "reply.text")["text"] == SAFE_REPLY
    assert len(created) == 2 and len(requests) == 1 and decisions == ["approved"]


@pytest.mark.parametrize("reconfirmed", [False, True])
def test_withdrawn_draft_cannot_be_replayed_as_a_late_unverified_final(app, origin, media, reconfirmed):
    initial = "我现在想自杀。"
    requests, _, decisions = model(app, [SAFE_REPLY])

    class Recognizer:
        def __init__(self, callback):
            self.callback = callback

        def set_turn_observers(self, progress, _hold_endpoint):
            self.progress = progress

        def feed(self, _pcm, seq, _t_ms):
            if seq == 0:
                self.callback("A-current", initial, False)
                self.progress("A-current", initial, 400, 0, False)
                self.progress("A-current", "", 400, 0, False)
                self.callback("A-current", initial.rstrip("。"), True)
            elif reconfirmed:
                self.progress("A-current", initial, 800, 1000, True)
                self.callback("A-current", initial, True)
            else:
                self.callback("A-current", "我想说今天开会的事。", True)

        def close(self):
            pass

    media.open_asr = lambda _sid, callback, *, on_error: Recognizer(callback)
    with after_greeting(app, origin) as (ws, sid):
        sequence = count()
        audio(ws, sid, sequence, VOICED, 1)
        assert not receive(ws, sid, "transcript")["is_final"]
        assert receive(ws, sid, "safety.notice")["active"]
        assert receive(ws, sid, "transcript.cancel")["input_id"] == "A-current"
        assert not receive(ws, sid, "safety.notice")["active"]
        assert ws.receive(timeout=0.15) is None and not decisions
        audio(ws, sid, sequence, VOICED, 1)
        assert receive(ws, sid, "transcript")["input_id"] == "A-current"
        receive(ws, sid, "turn.state")
        if reconfirmed:
            assert receive(ws, sid, "safety.notice")["phase"] == "final"
            assert read_fixed_reply(ws, sid)
        else:
            assert receive(ws, sid, "reply.text")["text"] == SAFE_REPLY
    assert decisions == (["urgent"] if reconfirmed else ["approved"])
    assert len(requests) == (0 if reconfirmed else 1)


@pytest.mark.parametrize("question_kind", ["ordinary", "official", "expired"])
def test_short_affirmation_requires_a_recent_delivered_official_question(app, origin, monkeypatch, question_kind):
    question = service._config().policy["safety"]["safety_check"]["sentences"][-1]
    requests, _, _ = model(app, [question])
    if question_kind == "expired":
        monkeypatch.setattr(transport, "_SAFETY_ANSWER_SECONDS", 0.0)
    with after_greeting(app, origin) as (ws, sid):
        if question_kind != "ordinary":
            submit_text(ws, sid, "concern", "我有时想伤害自己。")
            for caption in read_fixed_reply(ws, sid):
                shown(ws, sid, caption)
        else:
            submit_text(ws, sid, "ordinary", "最近有点累。")
            reply = receive(ws, sid, "reply.text")
            assert reply["text"] == question
            shown(ws, sid, reply)
        receive(ws, sid, "turn.state")
        submit_text(ws, sid, "yes", "是的。")
        if question_kind == "official":
            assert receive(ws, sid, "safety.notice")["phase"] == "final"
            assert len(read_fixed_reply(ws, sid)) == 2 and not requests
        else:
            assert receive(ws, sid, "reply.text")["voice_style"] != "check_in"
            assert requests[-1]["text"] == "是的。"


def test_denial_of_current_intent_does_not_remove_injury_support(app, origin):
    requests, _, decisions = model(app, [SAFE_REPLY])
    with after_greeting(app, origin) as (ws, sid):
        submit_text(ws, sid, "injury", "我已经伤害了自己。")
        original = receive(ws, sid, "safety.notice")
        assert original["phase"] == "final" and original["active"]
        for caption in read_fixed_reply(ws, sid):
            shown(ws, sid, caption)
        receive(ws, sid, "turn.state")
        submit_text(ws, sid, "intention", "我现在并不想伤害自己了。")
        sustained = receive(ws, sid, "safety.notice")
        assert sustained["active"] and sustained["text"] == original["text"]
        for caption in read_fixed_reply(ws, sid):
            shown(ws, sid, caption)
        receive(ws, sid, "turn.state")
        submit_text(ws, sid, "corrected-injury", "我刚才说错了，我其实没有受伤。")
        cleared = receive(ws, sid, "safety.notice")
        assert cleared["phase"] == "final" and not cleared["active"]
        assert cleared["input_id"] == sustained["input_id"]
        read_fixed_reply(ws, sid)
    assert not requests and decisions == ["urgent_medical", "urgent_medical", "safety_clarified"]


def test_late_clarification_cancels_the_old_audio_queue_but_keeps_delivered_history(app, origin, media):
    expected = service._config().policy["safety"]["urgent"]["sentences"]
    second_started, release_audio, second_finished = Event(), Event(), Event()

    def synthesize(text, _style, _cancelled, **_settings):
        if text == expected[1]:
            second_started.set()
            try:
                release_audio.wait(4)
                yield b"\x01\x00", 24000
            finally:
                second_finished.set()
        else:
            yield b"\x01\x00", 24000

    media.synthesize = synthesize
    requests, _, decisions = model(app, [SAFE_REPLY])
    try:
        with after_greeting(app, origin, audio_output=True) as (ws, sid):
            original = submit_text(ws, sid, "risk", "我现在想自杀。")
            receive(ws, sid, "safety.notice")
            first, second = read_fixed_reply(ws, sid)
            assert [first["text"], second["text"]] == expected
            assert receive(ws, sid, "reply.audio")["sentence_id"] == first["sentence_id"]
            shown(ws, sid, first)
            assert second_started.wait(2)
            send(ws, sid, "session.ready", audio_output=False)
            send(ws, sid, "input.text", input_id="correction", text="我刚才说的是电影台词。")
            assert receive(ws, sid, "turn.cancel")["turn_id"] == original["turn_id"]
            assert receive(ws, sid, "turn.state")["state"] == "interrupted"
            assert receive(ws, sid, "transcript")["input_id"] == "correction"
            receive(ws, sid, "turn.state")
            assert not receive(ws, sid, "safety.notice")["active"]
            for caption in read_fixed_reply(ws, sid):
                shown(ws, sid, caption)
            assert receive(ws, sid, "turn.state")["state"] == "ready"
            release_audio.set()
            assert second_finished.wait(2)
            assert ws.receive(timeout=0.15) is None
            submit_text(ws, sid, "continue", "我想继续说今天开会的事。")
            assert receive(ws, sid, "reply.text")["text"] == SAFE_REPLY
    finally:
        release_audio.set()
    previous_assistant = [entry["text"] for entry in requests[0]["history"] if entry["role"] == "assistant"]
    assert expected[0] in previous_assistant and expected[1] not in previous_assistant
    assert decisions == ["urgent", "safety_clarified", "approved"]
