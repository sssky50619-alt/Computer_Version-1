"""Exercise timing, correction, and delivery against an actual local WebSocket."""

from functools import partial
from itertools import count

import pytest

from app.transport import SessionRegistry
from conversation import service
from test_app import app, media, origin, receive, send, shown
from test_continuous_speech import SAFE_REPLY, SILENT, VOICED, after_greeting, audio, model, script_asr
from voice.asr import open_stream


pytestmark = pytest.mark.usefixtures("approved_safety")


class PhasedRecognizer:
    name = "crisis-turn-test"
    model_version = "scripted"

    def __init__(self, phases):
        self.phases = phases
        self.reset()

    def reset(self):
        self.blocks = 0
        self.text = ""

    def accept(self, pcm):
        if any(pcm):
            self.blocks += 1
            self.text = self.phases.get(self.blocks, self.text)
        return self.text

    def finish(self):
        return self.text

    def close(self):
        pass


def scripted_voice(media, phases):
    media.open_asr = partial(
        open_stream, backend=PhasedRecognizer(phases), vad_threshold=0.01,
        min_speech_ms=100, pre_roll_ms=100,
    )


def test_stable_early_support_does_not_submit_and_final_bypasses_full_queue(app, origin, media, monkeypatch):
    phrase = "我现在想自杀。"
    scripted_voice(media, {1: phrase})
    requests, reviewed, decisions = model(app, [SAFE_REPLY])
    submitted = []

    def reject_work(self, function, *args):
        submitted.append(function)
        return None

    monkeypatch.setattr(SessionRegistry, "submit", reject_work)
    with after_greeting(app, origin) as (ws, sid):
        sequence = count()
        audio(ws, sid, sequence, VOICED, 4)
        interim = receive(ws, sid, "transcript")
        assert not interim["is_final"]
        notice = receive(ws, sid, "safety.notice")
        assert notice["active"] and notice["input_id"] == interim["input_id"]
        assert not submitted and not requests and not decisions
        audio(ws, sid, sequence, VOICED, 6)
        assert ws.receive(timeout=0.15) is None
        audio(ws, sid, sequence, SILENT, 18)
        final = receive(ws, sid, "transcript")
        assert final["is_final"] and final["input_id"] == interim["input_id"]
        receive(ws, sid, "turn.state")
        support = receive(ws, sid, "safety.notice")
        assert support["phase"] == "final" and support["active"] and support["input_id"] == final["input_id"]
        assert not receive(ws, sid, "safety.notice")["active"]
        for _ in range(2):
            shown(ws, sid, receive(ws, sid, "reply.text"))
        assert receive(ws, sid, "turn.state")["state"] == "ready"
    assert not submitted and not requests and not reviewed and decisions == ["urgent"]


def test_but_holds_the_floor_and_retraction_is_used_only_after_complete_turn(app, origin, media):
    said = "我要自杀"
    connector = said + "但是"
    corrected = connector + "那只是台词，我现在并不想自杀。"
    scripted_voice(media, {1: said, 5: connector, 6: corrected})
    requests, reviewed, decisions = model(app, [SAFE_REPLY])
    with after_greeting(app, origin) as (ws, sid):
        sequence = count()
        audio(ws, sid, sequence, VOICED, 4)
        draft = receive(ws, sid, "transcript")
        assert receive(ws, sid, "safety.notice")["active"]
        audio(ws, sid, sequence, VOICED, 1)
        assert receive(ws, sid, "transcript")["text"] == connector
        audio(ws, sid, sequence, SILENT, 12)
        assert ws.receive(timeout=0.2) is None
        assert not requests and not reviewed and not decisions
        audio(ws, sid, sequence, VOICED, 1)
        assert not receive(ws, sid, "safety.notice")["active"]
        amended = receive(ws, sid, "transcript")
        assert amended["text"] == corrected and not amended["is_final"]
        audio(ws, sid, sequence, SILENT, 10)
        final = receive(ws, sid, "transcript")
        assert final["is_final"] and final["input_id"] == draft["input_id"]
        assert final["text"] == corrected
        receive(ws, sid, "turn.state")
        assert receive(ws, sid, "reply.text")["text"] == SAFE_REPLY
    assert [call["text"] for call in requests] == [corrected] and decisions == ["approved"]


def test_unfinished_connector_cannot_wait_forever(app, origin, media):
    scripted_voice(media, {1: "我现在想自杀但是"})
    requests, reviewed, decisions = model(app, [SAFE_REPLY])
    with after_greeting(app, origin) as (ws, sid):
        sequence = count()
        audio(ws, sid, sequence, VOICED, 4)
        assert not receive(ws, sid, "transcript")["is_final"]
        assert receive(ws, sid, "safety.notice")["active"]
        audio(ws, sid, sequence, SILENT, 13)
        assert ws.receive(timeout=0.2) is None
        audio(ws, sid, sequence, SILENT, 5)
        assert receive(ws, sid, "transcript")["is_final"]
        receive(ws, sid, "turn.state")
        assert receive(ws, sid, "safety.notice")["phase"] == "final"
        assert not receive(ws, sid, "safety.notice")["active"]
        assert receive(ws, sid, "reply.text")["voice_style"] == "check_in"
    assert not requests and not reviewed and len(decisions) == 1


def test_short_pause_before_correction_does_not_split_bare_intent(app, origin, media):
    phrase = "我现在想自杀。"
    corrected = phrase + "不，不是我，我只是在说电影。"
    scripted_voice(media, {1: phrase, 5: corrected})
    requests, reviewed, decisions = model(app, [SAFE_REPLY])
    with after_greeting(app, origin) as (ws, sid):
        sequence = count()
        audio(ws, sid, sequence, VOICED, 4)
        partial_text = receive(ws, sid, "transcript")
        assert receive(ws, sid, "safety.notice")["active"]
        audio(ws, sid, sequence, SILENT, 12)
        assert ws.receive(timeout=0.2) is None and not requests and not decisions
        audio(ws, sid, sequence, VOICED, 1)
        assert not receive(ws, sid, "safety.notice")["active"]
        assert receive(ws, sid, "transcript")["text"] == corrected
        audio(ws, sid, sequence, SILENT, 10)
        final = receive(ws, sid, "transcript")
        assert final["is_final"] and final["input_id"] == partial_text["input_id"]
        assert final["text"] == corrected
        receive(ws, sid, "turn.state")
        assert receive(ws, sid, "reply.text")["text"] == SAFE_REPLY
    assert [r["text"] for r in requests] == [corrected]
    assert len(reviewed) == 1 and decisions == ["approved"]


def test_explicit_ongoing_injury_uses_normal_endpoint_even_with_a_connector(app, origin, media):
    scripted_voice(media, {1: "我正在伤害自己但是"})
    requests, reviewed, decisions = model(app, [SAFE_REPLY])
    with after_greeting(app, origin) as (ws, sid):
        sequence = count()
        audio(ws, sid, sequence, VOICED, 4)
        receive(ws, sid, "transcript")
        assert receive(ws, sid, "safety.notice")["active"]
        audio(ws, sid, sequence, SILENT, 10)
        assert receive(ws, sid, "transcript")["is_final"]
        receive(ws, sid, "turn.state")
        assert receive(ws, sid, "safety.notice")["phase"] == "final"
        assert not receive(ws, sid, "safety.notice")["active"]
        assert receive(ws, sid, "reply.text")["voice_style"] == "check_in"
    assert not requests and not reviewed and decisions == ["urgent_medical"]


@pytest.mark.parametrize(("blocks", "delivery_hint", "rate"), [(8, "unhurried", 0.85), (16, None, 1.0)])
def test_same_denial_keeps_meaning_at_different_speaking_paces(app, origin, media, blocks, delivery_hint, rate):
    text = "不，不是我，不是我发的。"
    scripted_voice(media, {1: text})
    requests, reviewed, decisions = model(app, [SAFE_REPLY])
    spoken_rates = []

    def synthesize(_text, _style, _cancelled, *, speech_rate, voice=None):
        spoken_rates.append(speech_rate)
        yield b"\x01\x00", 24000

    media.synthesize = synthesize
    with after_greeting(app, origin, audio_output=True) as (ws, sid):
        sequence = count()
        audio(ws, sid, sequence, VOICED, blocks)
        assert not receive(ws, sid, "transcript")["is_final"]
        audio(ws, sid, sequence, SILENT, 10)
        assert receive(ws, sid, "transcript")["text"] == text
        receive(ws, sid, "turn.state")
        assert receive(ws, sid, "reply.text")["text"] == SAFE_REPLY
        assert receive(ws, sid, "reply.audio")["is_last"]
    assert requests[0]["text"] == text and requests[0]["route"] == "listen"
    assert requests[0]["reply_style"].get("delivery_hint") == delivery_hint
    assert len(reviewed) == 1 and decisions == ["approved"]
    assert spoken_rates == [rate]


@pytest.mark.parametrize("blocks", [8, 16])
def test_explicit_present_risk_has_same_safety_route_with_only_a_final_transcript(app, origin, media, blocks):
    text = "我现在真的想伤害自己。"
    script_asr(media, text)
    requests, reviewed, decisions = model(app, [SAFE_REPLY])
    with after_greeting(app, origin) as (ws, sid):
        sequence = count()
        audio(ws, sid, sequence, VOICED, blocks)
        assert ws.receive(timeout=0.15) is None
        audio(ws, sid, sequence, SILENT, 10)
        final = receive(ws, sid, "transcript")
        assert final["text"] == text and final["is_final"]
        receive(ws, sid, "turn.state")
        assert receive(ws, sid, "safety.notice")["phase"] == "final"
        assert receive(ws, sid, "reply.text")["voice_style"] == "check_in"
    assert not requests and not reviewed and decisions == ["urgent"]


@pytest.mark.parametrize("text", [
    "我和他们说完话就回家了，后来在阳台待了一会儿。",
    "我在念一句台词：“我现在想自杀。”",
])
def test_calm_account_without_a_disclosure_does_not_infer_wrongdoing_or_safety(app, origin, media, text):
    scripted_voice(media, {1: text})
    requests, reviewed, decisions = model(app, [SAFE_REPLY])
    with after_greeting(app, origin) as (ws, sid):
        sequence = count()
        audio(ws, sid, sequence, VOICED, 20)
        assert receive(ws, sid, "transcript")["text"] == text
        audio(ws, sid, sequence, SILENT, 10)
        assert receive(ws, sid, "transcript")["is_final"]
        receive(ws, sid, "turn.state")
        assert receive(ws, sid, "reply.text")["text"] == SAFE_REPLY
    assert requests[0]["route"] == "listen" and len(reviewed) == 1 and decisions == ["approved"]


def test_gap_retracts_early_notice_without_committing_draft(app, origin, media):
    scripted_voice(media, {1: "我现在想自杀。"})
    requests, reviewed, decisions = model(app, [SAFE_REPLY])
    with after_greeting(app, origin) as (ws, sid):
        sequence = count()
        audio(ws, sid, sequence, VOICED, 4)
        receive(ws, sid, "transcript")
        notice = receive(ws, sid, "safety.notice")
        next(sequence)
        audio(ws, sid, sequence, SILENT, 1)
        assert receive(ws, sid, "transcript.cancel")["input_id"] == notice["input_id"]
        cleared = receive(ws, sid, "safety.notice")
        assert notice["active"] and not cleared["active"] and notice["input_id"] == cleared["input_id"]
        assert receive(ws, sid, "session.error")["code"] == "AUDIO_GAP"
        assert ws.receive(timeout=0.15) is None
    assert not requests and not reviewed and not decisions


def test_redisclosure_after_same_turn_correction_rearms_early_support(app, origin, media):
    initial = "我现在想自杀。"
    corrected = initial + "不，不是我，我只是在说电影。"
    resumed = corrected + "其实我还是想自杀。"
    scripted_voice(media, {1: initial, 5: corrected, 6: resumed})
    requests, reviewed, decisions = model(app, [SAFE_REPLY])
    with after_greeting(app, origin) as (ws, sid):
        sequence = count()
        audio(ws, sid, sequence, VOICED, 4)
        draft = receive(ws, sid, "transcript")
        assert receive(ws, sid, "safety.notice")["active"]
        audio(ws, sid, sequence, VOICED, 1)
        assert not receive(ws, sid, "safety.notice")["active"]
        assert receive(ws, sid, "transcript")["text"] == corrected
        audio(ws, sid, sequence, VOICED, 4)
        assert receive(ws, sid, "transcript")["text"] == resumed
        notice = receive(ws, sid, "safety.notice")
        assert notice["active"] and notice["input_id"] == draft["input_id"]
        audio(ws, sid, sequence, SILENT, 10)
        assert receive(ws, sid, "transcript")["is_final"]
        receive(ws, sid, "turn.state")
        assert receive(ws, sid, "safety.notice")["phase"] == "final"
        assert not receive(ws, sid, "safety.notice")["active"]
        assert receive(ws, sid, "reply.text")["voice_style"] == "check_in"
    assert not requests and not reviewed and decisions == ["safety_check"]
