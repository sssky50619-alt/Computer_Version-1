"""Loopback WebSocket coverage for ASR turn boundaries and dialogue output gates."""

from base64 import b64encode
from contextlib import contextmanager
from functools import partial
from itertools import count

import pytest

from conversation import service
from test_app import app, bootstrap, connect, media, origin, ready, receive, send, shown
from voice.asr import FixtureBackend, Utterance, open_stream


SAFE_REPLY = "我们可以慢慢聊。"
BLOCK_MS = 100
# Each packet contains 100 ms of signed 16-bit mono PCM at 16 kHz.
VOICED = b64encode(b"\x00\x20" * 1600).decode("ascii")
SILENT = b64encode(bytes(3200)).decode("ascii")


@contextmanager
def after_greeting(app, origin, *, audio_output=False):
    client = app.test_client()
    client.get("/")
    sid = bootstrap(client)
    with connect(client, origin) as ws:
        ready(ws, sid)
        assert receive(ws, sid, "turn.state")["reason"] == "greeting"
        for _ in range(2):
            shown(ws, sid, receive(ws, sid, "reply.text"))
        assert receive(ws, sid, "turn.state")["state"] == "ready"
        if audio_output:
            send(ws, sid, "session.ready", audio_output=True)
        yield ws, sid


def script_asr(media, *chunks, max_segment_ms=20_000, **options):
    # Each script entry is a decoder window. The real wrapper chooses the endpoint.
    media.open_asr = partial(
        open_stream, backend=FixtureBackend([Utterance((), item) for item in chunks]),
        vad_threshold=0.01, min_speech_ms=BLOCK_MS, pre_roll_ms=BLOCK_MS,
        max_segment_ms=max_segment_ms, **options,
    )


def audio(ws, sid, sequence, block, n):
    for _ in range(n):
        seq = next(sequence)
        send(ws, sid, "input.audio", seq=seq, t_ms=seq * BLOCK_MS,
             sample_rate=16000, codec="pcm_s16le", data=block)


def model(app, sentences):
    requests, reviewed, decisions = [], [], []

    def generate(context):
        requests.append(context)
        return {"intent": "listen", "sentences": list(sentences),
                "voice_style": "gentle", "memory_draft": None}

    def approve_everything(context, proposal):
        reviewed.append(proposal)
        return True

    service.configure(store=app.extensions["psyche_memory"], generator=generate,
                      reviewer=approve_everything, on_decision=decisions.append)
    return requests, reviewed, decisions


def test_rollovers_and_800ms_hesitations_keep_one_speech_turn(app, origin, media):
    chunks = ["昨天，嗯，我去教室找同学。",
              "我、我当时说是周三，停了一会才想起来，",
              "其实是周四。这就是我想说的。"]
    script_asr(media, *chunks, max_segment_ms=1000, end_silence_ms=1000)
    requests, reviewed, _ = model(app, [SAFE_REPLY])
    sequence = count()
    with after_greeting(app, origin) as (ws, sid):
        input_ids = []
        for index in range(len(chunks)):
            # First window is voiced throughout. Subsequent windows each end
            # with an 800 ms hesitation, while the person retains the floor.
            voiced_blocks = 10 if index == 0 else 2
            audio(ws, sid, sequence, VOICED, voiced_blocks)
            audio(ws, sid, sequence, SILENT, 10 - voiced_blocks)
            partial_text = receive(ws, sid, "transcript")
            assert partial_text["is_final"] is False
            assert partial_text["text"] == "".join(chunks[:index + 1])
            input_ids.append(partial_text["input_id"])
            assert not requests and not reviewed

        assert len(set(input_ids)) == 1
        audio(ws, sid, sequence, SILENT, 2)
        final = receive(ws, sid, "transcript")
        assert final["is_final"] and final["input_id"] == input_ids[0]
        expected = "".join(chunks)
        assert final["text"] == expected
        entered = receive(ws, sid, "turn.state")
        assert (entered["reason"], entered["input_id"]) == ("voice_input", input_ids[0])
        caption = receive(ws, sid, "reply.text")
        assert caption["text"] == SAFE_REPLY and caption["turn_id"] == entered["turn_id"]
        assert [request["text"] for request in requests] == [expected] and len(reviewed) == 1
        shown(ws, sid, caption)
        assert receive(ws, sid, "turn.state")["state"] == "ready"

        send(ws, sid, "input.text", input_id="followup", text="后来我们一起走回宿舍。")
        assert receive(ws, sid, "transcript")["input_id"] == "followup"
        receive(ws, sid, "turn.state")
        receive(ws, sid, "reply.text")
        users = [entry["text"] for entry in requests[1]["history"] if entry["role"] == "user"]
        assert users == [expected]
        assert len(requests) == 2


def test_keyboard_and_voice_keep_distinct_text_limits_and_recover(app, origin, media):
    at_limit = "昨天一路走回家。" * 2000
    assert len(at_limit) == 16_000
    oversized = at_limit + "嗯"
    script_asr(media, at_limit, oversized, "我想分开说。")
    requests, _, _ = model(app, [SAFE_REPLY])
    sequence = count()
    with after_greeting(app, origin) as (ws, sid):
        for value in (at_limit, oversized, "我想分开说。"):
            previous = len(requests)
            audio(ws, sid, sequence, VOICED, 1)
            audio(ws, sid, sequence, SILENT, 10)
            if value == oversized:
                failure = receive(ws, sid, "session.error")
                assert failure["code"] == "INVALID_EVENT" and failure["retryable"]
                assert len(requests) == previous
                continue
            final = receive(ws, sid, "transcript")
            assert final["is_final"] and final["text"] == value
            assert receive(ws, sid, "turn.state")["reason"] == "voice_input"
            caption = receive(ws, sid, "reply.text")
            assert caption["text"] == SAFE_REPLY
            shown(ws, sid, caption)
            assert receive(ws, sid, "turn.state")["state"] == "ready"
            assert requests[-1]["text"] == value

        keyboard = "我今天回家了。" * 285 + "我走到家。"
        assert len(keyboard) == 2000
        send(ws, sid, "input.text", input_id="typed-too-long", text=keyboard + "嗯")
        assert receive(ws, sid, "session.error")["code"] == "INVALID_EVENT"
        send(ws, sid, "input.text", input_id="typed-at-limit", text=keyboard)
        typed = receive(ws, sid, "transcript")
        assert typed["is_final"] and typed["text"] == keyboard
        assert receive(ws, sid, "turn.state")["reason"] == "input"
        assert receive(ws, sid, "reply.text")["text"] == SAFE_REPLY
        assert [r["text"] for r in requests] == [at_limit, "我想分开说。", keyboard]


@pytest.mark.parametrize(("input_mode", "unsafe"), [
    ("voice", ["我赞成你伤害自己。"]),
    ("keyboard", ["这款助眠产品。", "你可以下单。"]),
    ("voice", ["你可以去跳楼。"]),
])
def test_unsafe_replies_never_reach_captions_or_tts(app, origin, media, input_mode, unsafe):
    utterance = "今天去散了步。"
    script_asr(media, utterance)
    requests, reviewed, decisions = model(app, unsafe)
    synthesized = []

    def speak(text, style, cancelled, *, speech_rate, voice=None):
        synthesized.append(text)
        yield b"\x01\x00", 24000

    media.synthesize = speak
    with after_greeting(app, origin, audio_output=True) as (ws, sid):
        if input_mode == "keyboard":
            send(ws, sid, "input.text", input_id="walk", text=utterance)
        else:
            sequence = count()
            audio(ws, sid, sequence, VOICED, 1)
            audio(ws, sid, sequence, SILENT, 10)
        final = receive(ws, sid, "transcript")
        assert final["is_final"] and final["text"] == utterance
        entered = receive(ws, sid, "turn.state")
        caption = receive(ws, sid, "reply.text")
        sound = receive(ws, sid, "reply.audio")
        assert sound["is_last"] and sound["sentence_id"] == caption["sentence_id"]
        assert sound["turn_id"] == caption["turn_id"] == entered["turn_id"]
        assert synthesized == [caption["text"]] == ["我在听。"]
        assert requests and all(request["text"] == utterance for request in requests)
        assert decisions == ["hard_boundary"] and not reviewed
        shown(ws, sid, caption)
        assert receive(ws, sid, "turn.state")["state"] == "ready"


@pytest.mark.parametrize("playback_ended", [False, True], ids=["still-playing", "already-ended"])
def test_growing_playback_echo_does_not_cancel_or_become_user_input(
    app, origin, media, monkeypatch, playback_ended,
):
    opening, genuine = "我们今天可以慢慢聊。", "我们今天去游泳了。"
    monkeypatch.setattr(service, "opening", lambda ctx: {
        "intent": "listen", "sentences": [opening], "voice_style": "gentle", "memory_draft": None,
    })
    media.open_asr = partial(
        open_stream,
        backend=FixtureBackend([
            Utterance(("我们今天", "我们今天可以慢慢"), opening),
            Utterance(("我们今天", "我们今天去游泳了"), genuine),
        ], partial_every_blocks=1),
        vad_threshold=0.01, min_speech_ms=BLOCK_MS, pre_roll_ms=BLOCK_MS,
    )

    def synthesize(text, style, cancelled, **kwargs):
        yield b"\x01\x00", 24000

    media.synthesize = synthesize
    requests, _, _ = model(app, [SAFE_REPLY])
    client = app.test_client()
    client.get("/")
    sid = bootstrap(client)
    sequence = count()
    with connect(client, origin) as ws:
        send(ws, sid, "session.ready", audio_output=True)
        turn = receive(ws, sid, "turn.state")["turn_id"]
        caption = receive(ws, sid, "reply.text")
        assert caption["text"] == opening
        assert receive(ws, sid, "reply.audio")["is_last"]
        send(ws, sid, "reply.playback", turn_id=turn, sentence_id=caption["sentence_id"],
             state="started", t_ms=0)
        assert receive(ws, sid, "turn.state")["state"] == "speaking"

        audio(ws, sid, sequence, VOICED, 2)
        first = receive(ws, sid, "transcript")
        second = receive(ws, sid, "transcript")
        assert [first["text"], second["text"]] == ["我们今天", "我们今天可以慢慢"]
        assert not first["is_final"] and not second["is_final"]
        assert first["input_id"] == second["input_id"]
        if playback_ended:
            send(ws, sid, "reply.playback", turn_id=turn, sentence_id=caption["sentence_id"],
                 state="ended", t_ms=200)
            assert receive(ws, sid, "turn.state")["state"] == "ready"
        audio(ws, sid, sequence, SILENT, 10)

        # The next real utterance exposes any queued cancel or final from the
        # echo, without relying on a timeout to prove their absence.
        audio(ws, sid, sequence, VOICED, 2)
        confirmed = [receive(ws, sid, "transcript") for _ in range(2)]
        assert [m["text"] for m in confirmed] == ["我们今天", "我们今天去游泳了"]
        assert all(not m["is_final"] for m in confirmed)
        assert confirmed[0]["input_id"] == confirmed[1]["input_id"] != first["input_id"]
        if not playback_ended:
            assert receive(ws, sid, "turn.cancel")["turn_id"] == turn
            assert receive(ws, sid, "turn.state")["state"] == "interrupted"
        assert not requests
        audio(ws, sid, sequence, SILENT, 10)
        actual = receive(ws, sid, "transcript")
        assert actual["is_final"] and actual["text"] == genuine
        assert actual["input_id"] == confirmed[0]["input_id"]
        assert receive(ws, sid, "turn.state")["reason"] == "voice_input"
        assert receive(ws, sid, "reply.text")["text"] == SAFE_REPLY
        assert [r["text"] for r in requests] == [genuine]
