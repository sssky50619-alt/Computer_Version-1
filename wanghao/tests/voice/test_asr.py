"""Contract and behaviour tests for voice/asr (stdlib + pytest only)."""

from __future__ import annotations

import importlib.util
import json
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]  # wanghao/tests/voice → 仓库根
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from replay_contract import validate_message  # noqa: E402
from wanghao.voice.asr import (  # noqa: E402
    MAX_VOICE_TEXT_CHARS, AsrUnavailable, FixtureBackend, Utterance, create_backend, open_stream,
)
from wanghao.voice.asr.errors import AsrError  # noqa: E402

CATALOG = json.loads((ROOT / "contracts" / "events.v1.json").read_text("utf-8"))


def pcm(ms: int, amplitude: int = 0) -> bytes:
    samples = 16000 * ms // 1000
    return struct.pack("<h", amplitude) * samples


class Events:
    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.transcripts: list[tuple[str, str, bool]] = []
        self.speech: list[tuple[bool, int, float]] = []
        self.errors: list[tuple[str, str, bool]] = []

    def on_transcript(self, input_id: str, text: str, is_final: bool) -> None:
        with self.condition:
            self.transcripts.append((input_id, text, is_final))
            self.condition.notify_all()

    def on_speech(self, active: bool, t_ms: int, level: float) -> None:
        with self.condition:
            self.speech.append((active, t_ms, level))
            self.condition.notify_all()

    def on_error(self, code: str, message: str, retryable: bool) -> None:
        with self.condition:
            self.errors.append((code, message, retryable))
            self.condition.notify_all()

    def wait_for(self, predicate, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        with self.condition:
            while not predicate(self):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self.condition.wait(remaining)
            return True

    def snapshot(self):
        with self.condition:
            return (
                list(self.transcripts),
                list(self.speech),
                list(self.errors),
            )


def feed_blocks(stream, start_seq: int, count: int, ms: int = 20, amplitude: int = 0):
    seq = start_seq
    t_ms = start_seq * ms
    for _ in range(count):
        stream.feed(pcm(ms, amplitude), seq, t_ms)
        seq += 1
        t_ms += ms
    return seq, t_ms


def test_fixture_emits_interim_then_one_final_with_valid_frames():
    events = Events()
    with open_stream(
        "S1",
        events.on_transcript,
        backend="fixture",
        min_speech_ms=60,
        pre_roll_ms=60,
        max_segment_ms=600,
        partial_every_blocks=5,
    ) as stream:
        feed_blocks(stream, 0, 35)  # 700 ms of "speech" (fixture VAD is open)
        assert stream.flush(3.0)
        assert events.wait_for(lambda e: any(final for _, _, final in e.transcripts))

        transcripts, _, errors = events.snapshot()
        finals = [item for item in transcripts if item[2]]
        assert len(finals) == 1
        final_id, final_text, _ = finals[0]
        assert final_text == "我想先说一件事。"
        assert final_id.startswith("A")
        assert any(
            input_id == final_id and not is_final and text
            for input_id, text, is_final in transcripts
        )
        assert not errors

        for input_id, text, is_final in transcripts:
            frame = {
                "v": 1,
                "type": "transcript",
                "session_id": "S1",
                "input_id": input_id,
                "text": text,
                "is_final": is_final,
            }
            validate_message("server", frame, CATALOG)

        assert stream.backend_name == "fixture"
        assert stream.model_version == "fixture-only"
        assert stream.stats["finals"] == 1


def test_energy_vad_splits_segments_and_allocates_new_input_ids():
    events = Events()
    with open_stream(
        "S1",
        events.on_transcript,
        backend="fixture",
        vad_threshold=0.01,
        min_speech_ms=60,
        pre_roll_ms=60,
        end_silence_ms=200,
        max_segment_ms=5000,
        partial_every_blocks=5,
    ) as stream:
        seq, t_ms = feed_blocks(stream, 0, 25, amplitude=3000)  # 500 ms voiced
        feed_blocks(stream, seq, 30)  # 600 ms silence -> endpoint
        assert stream.flush(3.0)
        assert events.wait_for(lambda e: len([t for t in e.transcripts if t[2]]) == 1)

        start = events.snapshot()[0][-1][0]
        # Keep the same seq numbering the browser would produce (seq continues).
        seq = 55
        t_ms = 55 * 20
        for _ in range(25):
            stream.feed(pcm(20, 3000), seq, t_ms)
            seq += 1
            t_ms += 20
        for _ in range(30):
            stream.feed(pcm(20, 0), seq, t_ms)
            seq += 1
            t_ms += 20
        assert stream.flush(3.0)
        assert events.wait_for(lambda e: len([t for t in e.transcripts if t[2]]) == 2)

        transcripts, _, _ = events.snapshot()
        finals = [item for item in transcripts if item[2]]
        assert [item[1] for item in finals] == [
            "我想先说一件事。",
            "我有点乱，想慢一点。",
        ]
        assert finals[0][0] != finals[1][0]
        assert start != finals[1][0]


@pytest.mark.parametrize(("options", "short_pause_ms", "endpoint_ms"), [
    ({}, 600, 700),
    ({"end_silence_ms": 1000}, 800, 1000),
])
def test_pause_keeps_short_hesitations_open_and_commits_at_endpoint(options, short_pause_ms, endpoint_ms):
    events = Events()
    backend = FixtureBackend([Utterance(("正在说",), "同一次发言")], partial_every_blocks=1)
    with open_stream("S", events.on_transcript, backend=backend, on_speech=events.on_speech,
                     **options) as stream:
        seq, _ = feed_blocks(stream, 0, 10, amplitude=3000)
        seq, _ = feed_blocks(stream, seq, short_pause_ms // 20)
        seq, _ = feed_blocks(stream, seq, 2, amplitude=3000)
        assert stream.flush(2)
        assert not any(row[2] for row in events.transcripts)
        seq, _ = feed_blocks(stream, seq, endpoint_ms // 20 - 1)
        assert stream.flush(2)
        assert not any(row[2] for row in events.transcripts)
        feed_blocks(stream, seq, 1)
        assert stream.flush(2)
        assert [row[1] for row in events.transcripts if row[2]] == ["同一次发言"]
        assert [state for state, _, _ in events.speech] == [True, False]


def test_progress_uses_pcm_time_and_only_publishes_the_current_stable_revision():
    events = []
    backend = FixtureBackend([Utterance(("旧稿", "新稿", "新稿"), "新终稿")], partial_every_blocks=1)
    with open_stream("S", lambda *args: events.append(("transcript", *args)), backend=backend,
                     vad_threshold=0.01, min_speech_ms=20, pre_roll_ms=20, end_silence_ms=400) as stream:
        stream.set_turn_observers(lambda *args: events.append(("progress", *args)), None)
        feed_blocks(stream, 0, 13, amplitude=3000)
        assert stream.flush(2)
        assert not any(event[0] == "progress" for event in events)  # 220 ms after revision
        feed_blocks(stream, 13, 1, amplitude=3000)  # 240 ms, still speaking
        assert stream.flush(2)
        speech_id = events[0][1]
        assert events[-1] == ("progress", speech_id, "新稿", 280, 0, False)
        feed_blocks(stream, 14, 23)
        assert stream.flush(2)
        assert [entry for entry in events if entry[0] == "progress"] == [
            ("progress", speech_id, "新稿", 280, 0, False),
            ("progress", speech_id, "新终稿", 280, 400, True),
        ]
        assert events[-1] == ("transcript", speech_id, "新终稿", True)
        assert events[-2][0] == "progress"  # authoritative metadata precedes the formal input


def test_connector_pause_can_resume_in_same_input_then_end_on_normal_silence():
    events, progress = Events(), []

    class VoicedFixture(FixtureBackend):
        def accept(self, audio):
            return super().accept(audio) if any(audio) else ""

    backend = VoicedFixture([Utterance(("我想说但是", "我想说但是还有下文"), "完整原话"),
                             Utterance(("下一轮",), "下一轮")], partial_every_blocks=1)
    with open_stream("S", events.on_transcript, backend=backend, min_speech_ms=20, pre_roll_ms=40) as stream:
        stream.set_turn_observers(lambda *args: progress.append(args), lambda text: text.endswith("但是"))
        feed_blocks(stream, 0, 1)  # pre-roll: the silent block adds no voiced time
        feed_blocks(stream, 1, 1, amplitude=3000)
        feed_blocks(stream, 2, 60)  # 1200 ms; the unfinished connector holds the turn
        assert stream.flush(2)
        assert not any(row[2] for row in events.transcripts)
        first_id = events.transcripts[0][0]
        assert progress == [(first_id, "我想说但是", 20, 240, False)]
        feed_blocks(stream, 62, 1, amplitude=3000)
        feed_blocks(stream, 63, 34)
        assert stream.flush(2)
        assert not any(row[2] for row in events.transcripts)
        feed_blocks(stream, 97, 1)
        assert stream.flush(2)
        assert progress[-1] == (first_id, "完整原话", 40, 700, True)
        assert [row for row in events.transcripts if row[2]] == [(first_id, "完整原话", True)]
        feed_blocks(stream, 98, 1, amplitude=3000)
        feed_blocks(stream, 99, 35)
        assert stream.flush(2)
        assert progress[-1][0] != first_id
        assert progress[-1][1:] == ("下一轮", 20, 700, True)


@pytest.mark.parametrize(("base_ms", "expected_ms"), [(700, 1800), (2000, 2000)])
def test_unfinished_connector_has_bounded_endpoint_hold(base_ms, expected_ms):
    events, progress = Events(), []
    backend = FixtureBackend([Utterance(("但是",), "但是")], partial_every_blocks=1)
    with open_stream("S", events.on_transcript, backend=backend, min_speech_ms=20, pre_roll_ms=20,
                     end_silence_ms=base_ms, max_backlog_ms=3000) as stream:
        stream.set_turn_observers(lambda *args: progress.append(args), lambda text: text.endswith("但是"))
        feed_blocks(stream, 0, 1, amplitude=3000)
        last_seq = expected_ms // 20
        feed_blocks(stream, 1, last_seq - 1)
        assert stream.flush(2)
        assert not any(row[2] for row in events.transcripts)
        feed_blocks(stream, last_seq, 1)
        assert stream.flush(2)
        assert progress[-1][1:] == ("但是", 20, expected_ms, True)
        assert [row[1] for row in events.transcripts if row[2]] == ["但是"]


def test_zero_threshold_synthetic_cap_has_no_false_acoustic_evidence():
    events, progress = Events(), []
    with open_stream("S", events.on_transcript, backend="fixture", min_speech_ms=20,
                     pre_roll_ms=20, max_segment_ms=400, partial_every_blocks=1) as stream:
        stream.set_turn_observers(lambda *args: progress.append(args), lambda _: True)
        feed_blocks(stream, 0, 20)  # Synthetic default counts zero PCM as speech only for fixture timing.
        assert stream.flush(2)
        assert [row[1] for row in events.transcripts if row[2]] == ["我想先说一件事。"]
        assert len(progress) == 1 and progress[0][2:] == (0, 400, True)
        with pytest.raises(RuntimeError):
            stream.set_turn_observers(None, None)


def test_empty_decoder_final_revokes_unconfirmed_revision_before_its_stability_window():
    events, progress = Events(), []
    backend = FixtureBackend([Utterance(("还想说但是",), "")], partial_every_blocks=1)
    with open_stream("S", events.on_transcript, backend=backend, on_error=events.on_error,
                     min_speech_ms=20, pre_roll_ms=20, end_silence_ms=400, max_segment_ms=100) as stream:
        stream.set_turn_observers(lambda *args: progress.append(args), lambda text: text.endswith("但是"))
        feed_blocks(stream, 0, 5, amplitude=3000)  # Decoder final corrects the provisional text to empty.
        feed_blocks(stream, 5, 20)
        assert stream.flush(2)
        input_id = events.transcripts[0][0]
        assert progress == [(input_id, "", 100, 0, False)]
        assert not any(row[2] for row in events.transcripts)
        assert [event[0] for event in events.errors] == ["ASR_UNAVAILABLE"]


def test_rollover_retracts_stable_text_once_and_accepts_a_corrected_same_id_final():
    events, progress = Events(), []
    backend = FixtureBackend([
        Utterance(("我想说但是",), ""), Utterance((), ""), Utterance(("请听我讲",), "请听我讲完。"),
    ], partial_every_blocks=1)
    with open_stream("S", events.on_transcript, backend=backend, on_error=events.on_error,
                     min_speech_ms=20, pre_roll_ms=20, end_silence_ms=120, max_segment_ms=400) as stream:
        stream.set_turn_observers(lambda *args: progress.append(args), lambda text: text.endswith("但是"))
        feed_blocks(stream, 0, 13, amplitude=3000)
        assert stream.flush(2)
        input_id = events.transcripts[0][0]
        assert progress == [(input_id, "我想说但是", 260, 0, False)]
        feed_blocks(stream, 13, 27, amplitude=3000)  # Two consecutive empty authoritative chunks.
        assert stream.flush(2)
        assert progress[1:] == [(input_id, "", 400, 0, False)]
        assert not any(row[2] for row in events.transcripts)
        feed_blocks(stream, 40, 1, amplitude=3000)
        feed_blocks(stream, 41, 6)
        assert stream.flush(2)
        assert progress[-1] == (input_id, "请听我讲完。", 820, 120, True)
        assert [row for row in events.transcripts if row[2]] == [(input_id, "请听我讲完。", True)]
        assert not events.errors


def test_rollovers_preserve_audio_repetitions_and_one_turn_until_real_pause():
    class RecordingFixture(FixtureBackend):
        def __init__(self):
            super().__init__([
                Utterance(("猜",), "重复"), Utterance(("重",), "重复"), Utterance(("结",), "结尾"),
            ], partial_every_blocks=1)
            self.blocks = []

        def accept(self, audio):
            self.blocks.append(audio)
            return super().accept(audio)

    backend, events = RecordingFixture(), Events()
    with open_stream("S", events.on_transcript, backend=backend, on_speech=events.on_speech,
                     vad_threshold=0.01, min_speech_ms=20, pre_roll_ms=20,
                     end_silence_ms=60, max_segment_ms=100) as stream:
        # Two decoder rollovers, including one 20-ms hesitation inside speech.
        amplitudes = [3000] * 5 + [0] + [3100] * 4 + [3200, 0, 0]
        for seq, amplitude in enumerate(amplitudes):
            stream.feed(pcm(20, amplitude), seq, seq * 20)
        assert stream.flush(2)
        assert not [row for row in events.transcripts if row[2]]
        assert [state for state, _, _ in events.speech] == [True]
        assert [text for _, text, _ in events.transcripts] == [
            "猜", "重复", "重复重复", "重复重复结",
        ]
        seq = len(amplitudes)
        stream.feed(pcm(20), seq, seq * 20)  # exactly 60 ms of silence
        assert stream.flush(2)
        assert [row[1] for row in events.transcripts if row[2]] == ["重复重复结尾"]
        assert len({row[0] for row in events.transcripts}) == 1
        assert [state for state, _, _ in events.speech] == [True, False]
        assert backend.blocks == [pcm(20, amplitude) for amplitude in [*amplitudes, 0]]


def test_unrecognized_voiced_turn_reports_once_at_real_pause_and_can_retry():
    events = Events()
    backend = FixtureBackend([
        Utterance(("未确认的暂稿",), ""), Utterance((), ""), Utterance((), "重说成功"),
    ], partial_every_blocks=1)
    with open_stream("S", events.on_transcript, backend=backend, on_error=events.on_error,
                     vad_threshold=0.01, min_speech_ms=20, pre_roll_ms=20,
                     end_silence_ms=40, max_segment_ms=60) as stream:
        feed_blocks(stream, 0, 5)  # Idle silence never starts a voiced turn.
        feed_blocks(stream, 5, 6, amplitude=3000)  # Two empty decoder finals.
        assert stream.flush(2)
        assert not events.errors
        assert [row[1] for row in events.transcripts] == ["未确认的暂稿"]
        feed_blocks(stream, 11, 6)
        assert stream.flush(2)
        assert not any(row[2] for row in events.transcripts)
        assert events.errors == [("ASR_UNAVAILABLE", "这段语音没有识别出文字，请再说一次，或改用文字。", True)]
        assert stream.available
        feed_blocks(stream, 17, 1, amplitude=3000)
        feed_blocks(stream, 18, 2)
        assert stream.flush(2)
        assert [row[1] for row in events.transcripts if row[2]] == ["重说成功"]
        assert len(events.errors) == 1


def test_exact_voice_limit_and_simultaneous_silence_and_chunk_boundary():
    half = "🙂" * (MAX_VOICE_TEXT_CHARS // 2)
    events = Events()
    backend = FixtureBackend([Utterance((), half), Utterance((), half), Utterance((), "新话轮")])
    with open_stream("S", events.on_transcript, backend=backend, on_error=events.on_error,
                     vad_threshold=0.01, min_speech_ms=20, pre_roll_ms=20,
                     end_silence_ms=40, max_segment_ms=60) as stream:
        feed_blocks(stream, 0, 4, amplitude=3000)
        feed_blocks(stream, 4, 2)
        assert stream.flush(2)
        first, = [row for row in events.transcripts if row[2]]
        assert first[1] == half + half
        feed_blocks(stream, 6, 1, amplitude=3000)
        feed_blocks(stream, 7, 2)
        assert stream.flush(2)
        second = [row for row in events.transcripts if row[2]][1]
        assert second[0] != first[0] and second[1] == "新话轮"
        assert not events.errors


def test_silence_only_tail_finishes_committed_words_and_gap_discards_unfinished_prefix():
    events = Events()
    backend = FixtureBackend([Utterance((), word) for word in ("第一轮", "缺包前", "新内容")])
    with open_stream("S", events.on_transcript, backend=backend, on_error=events.on_error,
                     vad_threshold=0.01, min_speech_ms=20, pre_roll_ms=20,
                     end_silence_ms=40, max_segment_ms=60) as stream:
        feed_blocks(stream, 0, 3, amplitude=3000)
        feed_blocks(stream, 3, 2)  # No voiced samples after the first rollover.
        feed_blocks(stream, 5, 3, amplitude=3000)
        assert stream.flush(2)
        assert [row[1] for row in events.transcripts if row[2]] == ["第一轮"]
        discarded_id = next(row[0] for row in events.transcripts if row[1] == "缺包前")
        feed_blocks(stream, 9, 1, amplitude=3000)  # Missing seq 8 invalidates that turn.
        feed_blocks(stream, 10, 2)
        assert stream.flush(2)
        finals = [row for row in events.transcripts if row[2]]
        assert [row[1] for row in finals] == ["第一轮", "新内容"]
        assert all(row[0] != discarded_id for row in finals)
        assert [row[0] for row in events.errors] == ["AUDIO_GAP"]


@pytest.mark.parametrize("excess_in_partial", [False, True])
def test_oversized_voice_discards_entire_turn_until_pause(excess_in_partial):
    limit = "字" * MAX_VOICE_TEXT_CHARS
    backend = FixtureBackend([
        Utterance((), limit), Utterance(("多",) if excess_in_partial else (), "多"),
        Utterance((), "重新开始"),
    ], partial_every_blocks=1)
    events = Events()
    with open_stream("S", events.on_transcript, backend=backend, on_speech=events.on_speech,
                     on_error=events.on_error, vad_threshold=0.01, min_speech_ms=20,
                     pre_roll_ms=20, end_silence_ms=40, max_segment_ms=60) as stream:
        feed_blocks(stream, 0, 10, amplitude=3000)
        assert stream.flush(2)
        assert [code for code, _, _ in events.errors] == ["INVALID_EVENT"]
        assert not [row for row in events.transcripts if row[2]]
        assert all(len(row[1]) <= MAX_VOICE_TEXT_CHARS for row in events.transcripts)
        assert [state for state, _, _ in events.speech] == [True]
        old_id = events.transcripts[0][0]
        # A dropped packet, followed by continued speech, is not a real pause.
        feed_blocks(stream, 12, 4, amplitude=3000)
        feed_blocks(stream, 16, 2)
        assert stream.flush(2)
        assert not [row for row in events.transcripts if row[2]]
        assert [state for state, _, _ in events.speech] == [True, False]
        feed_blocks(stream, 18, 1, amplitude=3000)
        feed_blocks(stream, 19, 2)
        assert stream.flush(2)
        new_id, new_text, _ = next(row for row in events.transcripts if row[2])
        assert new_id != old_id and new_text == ("多" if excess_in_partial else "重新开始")
        assert [code for code, _, _ in events.errors] == ["INVALID_EVENT", "AUDIO_GAP"]


def test_sequence_gap_resets_segment_and_reports_audio_gap():
    events = Events()
    with open_stream(
        "S1",
        events.on_transcript,
        on_error=events.on_error,
        backend="fixture",
        max_segment_ms=5000,
        partial_every_blocks=5,
        min_speech_ms=60,
    ) as stream:
        feed_blocks(stream, 0, 10)
        assert stream.flush(3.0)
        assert events.wait_for(lambda e: bool(e.transcripts))
        first_id = events.snapshot()[0][0][0]

        feed_blocks(stream, 20, 10)  # seq jumps from 9 to 20
        assert stream.flush(3.0)
        assert events.wait_for(lambda e: bool(e.errors))
        assert events.wait_for(
            lambda e: any(t[0] != first_id for t in e.transcripts)
        )

        _, _, errors = events.snapshot()
        assert errors[0][0] == "AUDIO_GAP"
        assert errors[0][2] is True
        assert any(t[0] != first_id for t in events.snapshot()[0])
        code, message, retryable = errors[0]
        validate_message(
            "server",
            {
                "v": 1,
                "type": "session.error",
                "session_id": "S1",
                "code": code,
                "message": message,
                "retryable": retryable,
            },
            CATALOG,
        )


def test_duplicate_and_stale_sequence_numbers_are_ignored():
    events = Events()
    with open_stream(
        "S1",
        events.on_transcript,
        backend="fixture",
        max_segment_ms=5000,
        partial_every_blocks=5,
        min_speech_ms=60,
    ) as stream:
        feed_blocks(stream, 0, 15)
        assert stream.flush(3.0)
        before = events.snapshot()

        stream.feed(pcm(20), 14, 14 * 20)
        stream.feed(pcm(20), 3, 3 * 20)
        assert stream.flush(3.0)
        assert events.snapshot()[0] == before[0]
        assert events.snapshot()[2] == before[2]


class GatedBackend:
    name = "gated"
    model_version = "test-gated"

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def warmup(self) -> str:
        return self.model_version

    def reset(self) -> None:
        return None

    def accept(self, pcm: bytes) -> str:
        self.entered.set()
        self.release.wait(5.0)
        return ""

    def finish(self) -> str:
        return "结束。"

    def close(self) -> None:
        return None


def test_request_close_drops_queue_while_inference_finishes_and_closes_backend_once():
    class ClosingBackend(GatedBackend):
        def __init__(self):
            super().__init__()
            self.accepted = []
            self.closed_on = []
            self.finished_close = threading.Event()

        def accept(self, audio):
            self.accepted.append(threading.current_thread())
            super().accept(audio)
            return "迟到的原话"

        def close(self):
            self.closed_on.append(threading.current_thread())
            self.finished_close.set()

    backend, events = ClosingBackend(), Events()
    stream = open_stream("S", events.on_transcript, backend=backend, on_error=events.on_error,
                         min_speech_ms=20, pre_roll_ms=20)
    try:
        feed_blocks(stream, 0, 1, amplitude=3000)
        assert backend.entered.wait(2)
        feed_blocks(stream, 1, 4, amplitude=3000)
        closer = threading.Thread(target=stream.request_close)
        closer.start()
        closer.join(1)
        assert not closer.is_alive()
        assert stream.stats["pending_blocks"] == 0
        assert not backend.finished_close.is_set()
        with pytest.raises(RuntimeError, match="closed"):
            stream.feed(pcm(20), 5, 100)
        backend.release.set()
        assert backend.finished_close.wait(2)  # request_close alone schedules cleanup.
        stream.close()
        stream.close()
        assert len(backend.accepted) == 1 and backend.closed_on == backend.accepted
        assert not events.transcripts and not events.errors
    finally:
        backend.release.set()
        stream.close()


def test_worker_callback_can_close_its_own_stream():
    closed_from_callback = threading.Event()

    def on_transcript(*_):
        stream.close()
        closed_from_callback.set()

    with open_stream("S", on_transcript, backend="fixture", min_speech_ms=20,
                     pre_roll_ms=20, partial_every_blocks=1) as stream:
        feed_blocks(stream, 0, 1)
        assert closed_from_callback.wait(2)


def test_backlog_drops_pending_audio_without_blocking_feed():
    events = Events()
    backend = GatedBackend()
    stream = open_stream(
        "S1",
        events.on_transcript,
        on_error=events.on_error,
        backend=backend,
        vad_threshold=0.0,
        min_speech_ms=20,
        pre_roll_ms=20,
        max_segment_ms=10000,
        max_backlog_ms=200,
    )
    try:
        stream.feed(pcm(20), 0, 0)
        assert backend.entered.wait(2.0)
        assert stream.flush(0.05) is False  # worker is busy

        started = time.monotonic()
        seq, t_ms = feed_blocks(stream, 1, 40)  # 800 ms: far beyond the 200 ms cap
        assert time.monotonic() - started < 1.0  # feed never blocks on inference

        backend.release.set()
        assert stream.flush(3.0)
        assert events.wait_for(lambda e: bool(e.errors))
        _, _, errors = events.snapshot()
        assert errors[0][0] == "AUDIO_GAP"
        assert "积压" in errors[0][1]
        assert stream.stats["dropped_blocks"] > 0
    finally:
        backend.release.set()
        stream.close()


class FailingBackend:
    name = "failing"
    model_version = "test-failing"

    def warmup(self) -> str:
        return self.model_version

    def reset(self) -> None:
        return None

    def accept(self, pcm: bytes) -> str:
        raise AsrUnavailable("模型崩溃", retryable=False, fatal=True)

    def finish(self) -> str:
        return ""

    def close(self) -> None:
        return None


def test_fatal_backend_failure_disables_stream_but_stays_quiet():
    events = Events()
    with open_stream(
        "S1",
        events.on_transcript,
        on_error=events.on_error,
        backend=FailingBackend(),
        vad_threshold=0.0,
        min_speech_ms=20,
        pre_roll_ms=20,
        max_segment_ms=1000,
    ) as stream:
        feed_blocks(stream, 0, 10)
        assert stream.flush(3.0)
        assert events.wait_for(lambda e: bool(e.errors))
        assert events.wait_for(lambda e: stream.available is False)
        assert events.snapshot()[2][0][0] == "ASR_UNAVAILABLE"
        assert stream.stats["available"] is False

        feed_blocks(stream, 10, 20)  # ignored, but must not raise or emit more
        assert stream.flush(3.0)
        assert len(events.snapshot()[2]) == 1
        assert not events.snapshot()[0]


class FlakyBackend:
    name = "flaky"
    model_version = "test-flaky"

    def __init__(self) -> None:
        self.calls = 0

    def warmup(self) -> str:
        return self.model_version

    def reset(self) -> None:
        return None

    def accept(self, pcm: bytes) -> str:
        self.calls += 1
        if self.calls == 1:
            raise AsrError("暂时超时", retryable=True)
        return "我在"

    def finish(self) -> str:
        return "我在听。"

    def close(self) -> None:
        return None


def test_retryable_failure_reports_once_and_recovers_on_next_segment():
    events = Events()
    with open_stream(
        "S1",
        events.on_transcript,
        on_error=events.on_error,
        backend=FlakyBackend(),
        vad_threshold=0.0,
        min_speech_ms=40,
        pre_roll_ms=40,
        max_segment_ms=400,
    ) as stream:
        feed_blocks(stream, 0, 10)
        assert stream.flush(3.0)
        assert events.wait_for(lambda e: bool(e.errors))
        assert stream.available is True

        feed_blocks(stream, 10, 30)
        assert stream.flush(3.0)
        assert events.wait_for(lambda e: any(t[2] for t in e.transcripts))
        transcripts, _, errors = events.snapshot()
        assert len(errors) == 1 and errors[0][0] == "ASR_UNAVAILABLE"
        assert any(text == "我在听。" and is_final for _, text, is_final in transcripts)


def test_on_speech_reports_onset_and_end_of_segment():
    events = Events()
    with open_stream(
        "S1",
        events.on_transcript,
        on_speech=events.on_speech,
        backend="fixture",
        vad_threshold=0.01,
        min_speech_ms=60,
        pre_roll_ms=60,
        end_silence_ms=200,
        max_segment_ms=5000,
    ) as stream:
        seq, t_ms = feed_blocks(stream, 0, 15, amplitude=3000)
        feed_blocks(stream, seq, 20)
        assert stream.flush(3.0)
        assert events.wait_for(lambda e: any(not active for active, _, _ in e.speech))
        states = [active for active, _, _ in events.snapshot()[1]]
        assert states[0] is True
        assert states[-1] is False
        assert all(0.0 <= level <= 1.0 for _, _, level in events.snapshot()[1])


def test_input_validation_and_close_semantics():
    events = Events()
    with pytest.raises(ValueError):
        open_stream("S1", events.on_transcript, sample_rate=8000)
    with pytest.raises(ValueError):
        open_stream("", events.on_transcript)
    with pytest.raises(TypeError):
        open_stream("S1", None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        open_stream("S1", events.on_transcript, backend="not-a-backend")

    stream = open_stream("S1", events.on_transcript, backend="fixture")
    try:
        with pytest.raises(ValueError):
            stream.feed(b"\x00", 0, 0)
        with pytest.raises(ValueError):
            stream.feed(b"", 0, 0)
        with pytest.raises(TypeError):
            stream.feed("not-bytes", 0, 0)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            stream.feed(pcm(20), -1, 0)
        with pytest.raises(ValueError):
            stream.feed(pcm(20), 0, -1)
        with pytest.raises(ValueError):
            stream.feed(pcm(2500), 0, 0)  # a single block above the 2 s cap
        stream.feed(pcm(20), 0, 0)
        assert stream.flush(2.0)
    finally:
        stream.close()
        stream.close()  # idempotent

    with pytest.raises(RuntimeError):
        stream.feed(pcm(20), 1, 20)

    before = events.snapshot()
    time.sleep(0.1)
    assert events.snapshot() == before


def test_funasr_adapter_chunks_at_600ms_and_flushes_the_tail(monkeypatch):
    """Exercise the FunASR adapter's buffer/accumulate rules without torch."""

    import types

    import wanghao.voice.asr.backends as backends

    class FakeArray:
        def __init__(self, samples: int) -> None:
            self.samples = samples

        def astype(self, dtype):
            return self

        def __truediv__(self, value):
            return self

    fake_numpy = types.ModuleType("numpy")
    fake_numpy.float32 = "float32"
    fake_numpy.frombuffer = lambda chunk, dtype=None: FakeArray(len(chunk) // 2)

    class FakeModel:
        def __init__(self) -> None:
            self.calls: list[tuple[int, bool]] = []
            self.script: list[str] = []

        def generate(self, **kwargs):
            self.calls.append((kwargs["input"].samples, kwargs["is_final"]))
            text = self.script.pop(0) if self.script else ""
            return [{"text": text}]

    model = FakeModel()
    load_kwargs: list[dict] = []

    def auto_model(**kwargs):
        load_kwargs.append(kwargs)
        return model

    fake_funasr = types.ModuleType("funasr")
    fake_funasr.AutoModel = auto_model

    monkeypatch.setattr(backends, "_missing_modules", lambda: [])
    monkeypatch.setattr(backends, "_MODEL_CACHE", {})
    monkeypatch.setitem(sys.modules, "numpy", fake_numpy)
    monkeypatch.setitem(sys.modules, "funasr", fake_funasr)

    backend = backends.FunAsrBackend(
        model="fake-paraformer", model_revision="test", device="cpu"
    )
    assert backend.warmup() == "fake-paraformer@test"
    # One silent chunk primes lazy kernels without leaking into the transcript.
    assert model.calls == [(9600, False)]
    model.script = ["第一段", "第二段"]
    assert backend.accept(pcm(600)) == "第一段"  # exactly one 9600-sample chunk
    assert backend.accept(pcm(300)) == "第一段"  # buffered, not decoded yet
    assert backend.finish() == "第一段第二段"
    assert model.calls == [(9600, False), (9600, False), (4800, True)]
    assert load_kwargs[0]["model"] == "fake-paraformer"
    assert load_kwargs[0]["model_revision"] == "test"
    assert backend.model_version == "fake-paraformer@test"

    # The pinned streaming model returns incremental text, including deliberate repetitions.
    backend.reset()
    model.calls.clear()
    model.script = ["我想", "我想", "先说"]
    assert backend.accept(pcm(600)) == "我想"
    assert backend.accept(pcm(600)) == "我想我想"
    assert backend.accept(pcm(100)) == "我想我想"
    assert backend.finish() == "我想我想先说"
    assert model.calls == [(9600, False), (9600, False), (1600, True)]
    backend.close()
    assert backend.finish() == ""

    # Some builds return a revision of the entire decoder window. Preserve
    # edits even when the new text does not begin with the preceding hypothesis.
    cumulative = create_backend(
        "funasr", model="fake-paraformer", model_revision="test",
        device="cpu", result_mode="cumulative",
    )
    model.calls.clear()
    model.script = ["我想", "我想先说", "", "我们先说。"]
    assert cumulative.accept(pcm(600)) == "我想"
    assert cumulative.accept(pcm(600)) == "我想先说"
    assert cumulative.accept(pcm(600)) == "我想先说"
    assert cumulative.accept(pcm(100)) == "我想先说"
    assert cumulative.finish() == "我们先说。"
    assert model.calls == [(9600, False), (9600, False), (9600, False), (1600, True)]
    cumulative.close()


def test_funasr_backend_reports_missing_dependencies():
    missing = [
        name
        for name in ("funasr", "numpy")
        if importlib.util.find_spec(name) is None
    ]
    if not missing:
        pytest.skip("FunASR dependencies are installed; adapter is not unit-tested here")
    with pytest.raises(AsrUnavailable) as info:
        create_backend("funasr")
    assert info.value.fatal is True
    assert "requirements-asr.txt" in str(info.value)
