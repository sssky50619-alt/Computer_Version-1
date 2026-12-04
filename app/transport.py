"""会话状态和 WebSocket 收发。"""

from base64 import b64decode
from collections import OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
import json
from queue import Empty, Queue, SimpleQueue
import re
from threading import BoundedSemaphore, Event, Lock
from time import monotonic

from conversation.deadline import DELIVERY_MARGIN_SECONDS, MODEL_QUEUE_SECONDS, TURN_SECONDS
from uuid import uuid4

from simple_websocket import ConnectionClosed

from conversation import service
from conversation.memory import DomainError
from tools.replay_contract import validate_message
from voice.asr import MAX_VOICE_TEXT_CHARS

from .chat_memory import memory_event
from .media import enqueue_audio, synthesize_reply


_MODEL_RESULT_MAX_AGE_S = 1.5
_SAFETY_ANSWER_SECONDS = 120.0
_URGENT_ROUTES = {"urgent", "urgent_medical", "urgent_others"}


@dataclass(frozen=True)
class SupportNotice:
    input_id: str
    route: str
    text: str | None


@dataclass
class Turn:
    id: str = field(default_factory=lambda: uuid4().hex)
    cancelled: Event = field(default_factory=Event)
    pending: dict[str, str] = field(default_factory=dict)
    future: Future | None = None
    deadline: float = 0.0
    queue_deadline: float = 0.0
    ctx: dict = field(default_factory=dict)
    text: str = ""
    audio: Queue = field(default_factory=lambda: Queue(maxsize=32))
    audio_future: Future | None = None
    audio_wait: deque = field(default_factory=deque)
    audio_deadline: float = 0.0
    audio_delivered: set = field(default_factory=set)
    playing: set = field(default_factory=set)
    safety_question_id: str | None = None


class LogicalSession:
    def __init__(self, user_id):
        self.id = uuid4().hex
        self.user_id = user_id
        self.lock = Lock()
        self.owner = None
        self.last_seen = monotonic()
        self.opened = False
        self.last_turn_id = None
        self.active = None
        self.inputs = {}
        self.voice = None
        self.history = deque(maxlen=service.SERVICE_HISTORY_LIMIT)
        self.last_history_reply_turn = None
        self.archive_started = False
        self.evidence = deque(maxlen=80)
        self.support_notice: SupportNotice | None = None
        self.safety_answer_until = 0.0
        self.audio_seq = -1
        self.vision_seq = -1
        self.vision_revoked_ms = -1
        self.vision_model_ms = -1
        self.vision_motion_ms = -1
        self.vision_at = 0.0
        # 最近一批视觉判据，只作为下一轮对话的弱线索；不落库、不回传页面。
        # 4 Hz 的表情结果会和行为事件抢位置：8 条只够 1–2 秒，留 24 条才能
        # 覆盖 12 秒窗口里的嘴部/转头证据。
        self.observations = deque(maxlen=24)

    def stop_turn(self):
        if self.active is not None:
            self.active.cancelled.set()
            if self.active.future is not None:
                self.active.future.cancel()
            if self.active.audio_future is not None:
                self.active.audio_future.cancel()
            self.active = None

    def context(self, turn_id, input_id=None):
        now = monotonic()
        return {
            "user_id": self.user_id, "session_id": self.id, "turn_id": turn_id,
            "input_id": input_id, "background": {}, "history": list(self.history),
            "archive_enabled": self.archive_started,
            "decision_trace_sink": [],
            "active_safety_route": self.support_notice.route if self.support_notice else None,
            "safety_answer_open": self.safety_answer_until > now,
            # 分类线索比行为事件更易过时，使用更短的有效期。
            "observations": [dict(item) for item in self.observations
                             if now - item["at"] <= (
                                 _MODEL_RESULT_MAX_AGE_S if item["event"] == "model_result" else 12
                             )],
        }


class SessionRegistry:
    def __init__(self):
        self.lock = Lock()
        self.pages = {}
        self.sessions = {}
        self.ended = OrderedDict()
        self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="psyche-model")
        self.slots = BoundedSemaphore(8)
        self.audio_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="psyche-tts")
        self.audio_slots = BoundedSemaphore(4)

    def bootstrap(self, user_id, page_id):
        with self.lock:
            key_for_page = (user_id, page_id)
            new_page = key_for_page not in self.pages
            cutoff = monotonic() - 1800
            for key, session in list(self.pages.items()):
                with session.lock:
                    new_visit = new_page and key[0] == user_id and session.archive_started
                    if session.owner is None and (session.last_seen < cutoff or new_visit):
                        del self.pages[key]
                        del self.sessions[session.id]
                        if session.archive_started:
                            _archive_io(session, "close_archive_session")
            if key_for_page not in self.pages:
                session = LogicalSession(user_id)
                self.pages[key_for_page] = session
                self.sessions[session.id] = session
            session = self.pages[key_for_page]
            with session.lock:
                session.last_seen = monotonic()
            return session

    def end(self, user_id, session_id):
        with self.lock:
            session = self.sessions.get(session_id)
            if session is None:
                return self.ended.get(session_id) == user_id
            if session.user_id != user_id:
                return False
            with session.lock:
                if session.archive_started:
                    service.archive_operation("close_archive_session", user_id, session_id)
                session.stop_turn()
                session.owner = None
                del self.sessions[session_id]
                self.ended[session_id] = user_id
                if len(self.ended) > 1024:
                    self.ended.popitem(last=False)
                for key, bound in self.pages.items():
                    if bound is session:
                        del self.pages[key]
                        break
            return True

    def decisions(self, user_id, session_id):
        with self.lock:
            session = self.sessions.get(session_id)
            if session is None or session.user_id != user_id:
                return None
            with session.lock:
                return list(session.evidence)

    def claim(self, user_id, session_id, owner):
        with self.lock:
            session = self.sessions.get(session_id)
            if session is None or session.user_id != user_id:
                return None
            with session.lock:
                if session.owner is None and monotonic() - session.last_seen >= 1800:
                    return None
                session.stop_turn()
                session.safety_answer_until = 0.0
                session.vision_at = 0.0
                session.observations.clear()
                session.owner = owner
            return session

    def submit(self, fn, *args):
        if not self.slots.acquire(blocking=False):
            return None
        turn = Future()

        def run():
            try:
                if turn.set_running_or_notify_cancel():
                    try:
                        turn.set_result(fn(*args))
                    except BaseException as exc:
                        turn.set_exception(exc)
            finally:
                # A cancelled task still occupies the executor queue until consumed.
                self.slots.release()

        try:
            queued = self.executor.submit(run)
        except RuntimeError:
            self.slots.release()
            raise

        def on_shutdown(job):
            if job.cancelled():
                turn.cancel()
                self.slots.release()

        queued.add_done_callback(on_shutdown)
        return turn

    def submit_audio(self, fn, *args):
        return self._submit(self.audio_executor, self.audio_slots, fn, *args)

    @staticmethod
    def _submit(executor, slots, fn, *args):
        if not slots.acquire(blocking=False):
            return None
        try:
            future = executor.submit(fn, *args)
        except RuntimeError:
            slots.release()
            raise
        future.add_done_callback(lambda _: slots.release())
        return future


def _archive_io(session, operation, *args):
    try:
        return service.archive_operation(operation, session.user_id, session.id, *args)
    except DomainError:
        return False


def _start_archive(session):
    try:
        if service.archive_operation("archive_consent", session.user_id):
            session.archive_started = _archive_io(session, "start_archive_session")
    except DomainError:
        pass


def parse_frame(raw, catalog):
    if not isinstance(raw, str):
        raise ValueError("请发送 JSON 文本帧。")
    frame = json.loads(raw)
    if not isinstance(frame, dict):
        raise ValueError("事件必须是 JSON 对象。")
    if type(frame.get("v")) is int and frame["v"] != catalog["version"]:
        return frame, "UNSUPPORTED_VERSION"
    validate_message("client", frame, catalog)
    return frame, None


def serve(ws, user_id, registry, catalog, logger, media, vision_enabled):
    logical = None
    owner = object()
    session_id = None
    audio_output = False
    asr = None
    asr_failed = False
    asr_events = SimpleQueue()
    voice_partial = None
    voice_profile = None
    retracted_draft = None
    active_safety_notice = None
    voice_ids = {v["id"] for v in media.voices}

    def send(event_type, **fields):
        ws.send(json.dumps(dict(v=1, type=event_type, session_id=session_id, **fields),
                           ensure_ascii=False))

    def error(code, message, *, retryable=False, **fields):
        send("session.error", code=code, message=message, retryable=retryable, **fields)

    def state(turn_id, name, reason, **fields):
        send("turn.state", turn_id=turn_id, state=name, reason=reason, **fields)

    def cancel(turn_id, reason):
        if logical.active is not None and logical.active.id == turn_id:
            logical.stop_turn()
            send("turn.cancel", turn_id=turn_id, reason=reason)
            state(turn_id, "interrupted", reason)

    def publish(turn, reply, priority_route=None):
        for trace in turn.ctx.get("decision_trace_sink", ()):
            logical.evidence.append(trace)
            logger.info("对话规则 %s，结果 %s，模型 %s，耗时 %.2f ms",
                        trace["rule"], trace["outcome"], trace["model"], trace["elapsed_ms"])
        for index, sentence in enumerate(reply["sentences"]):
            sentence_id = uuid4().hex
            if priority_route == "safety_check" and index == len(reply["sentences"]) - 1:
                turn.safety_question_id = sentence_id
            turn.pending[sentence_id] = sentence
            send("reply.text", turn_id=turn.id, sentence_id=sentence_id,
                 text=sentence, voice_style=reply["voice_style"])
        if audio_output and turn.pending:
            turn.audio_wait.extend(turn.pending)
            turn.audio_deadline = monotonic() + 3
            rate = 1.0 if priority_route else service.speech_rate_factor(turn.ctx, turn.text)
            turn.audio_future = registry.submit_audio(
                synthesize_reply, media.synthesize, tuple(turn.pending.items()),
                reply["voice_style"], rate, turn.cancelled.is_set,
                partial(enqueue_audio, turn.audio, turn.cancelled.is_set),
                media.cloud_voice(logical.voice),
            )
            if turn.audio_future is None:
                while turn.audio_wait:
                    audio_error(turn.id, turn.audio_wait.popleft())

    def audio_error(turn_id, sentence_id):
        error("TTS_UNAVAILABLE", "语音暂不可用，已切换到字幕。", retryable=True,
              turn_id=turn_id, sentence_id=sentence_id)

    def deliver_audio():
        turn = logical.active
        if turn is None or not turn.audio_wait:
            return
        for _ in range(4):
            try:
                kind, fields = turn.audio.get_nowait()
            except Empty:
                break
            sentence = fields["sentence_id"]
            if sentence not in turn.audio_wait:
                continue
            if sentence in turn.pending:
                send(kind, turn_id=turn.id, **fields)
            if kind == "session.error" or fields.get("is_last"):
                if fields.get("is_last"):
                    turn.audio_delivered.add(sentence)
                turn.audio_wait.remove(sentence)
            turn.audio_deadline = monotonic() + 3
        if turn.audio_wait and monotonic() >= turn.audio_deadline:
            audio_error(turn.id, turn.audio_wait.popleft())
            turn.audio_deadline = monotonic() + 3

    def begin():
        if logical.opened:
            state(logical.last_turn_id, "ready", "reconnected")
            if logical.support_notice and service.crisis_text_approved():
                send_support_notice(logical.support_notice)
            return
        turn = Turn()
        logical.opened = True
        _start_archive(logical)
        logical.last_turn_id = turn.id
        logical.active = turn
        turn.ctx = logical.context(turn.id)
        state(turn.id, "preparing", "greeting")
        publish(turn, service.validate_delivery(service.opening(turn.ctx)))

    def accept_text(input_id, text, reason, *, voice_delivery=None):
        text = text.strip()
        if not text or not input_id.strip() or len(input_id) > 128:
            error("INVALID_EVENT", "文字或输入标识格式无效。")
            return
        if reason == "voice_input" and len(text) > MAX_VOICE_TEXT_CHARS:
            error("INVALID_EVENT", "这段转写超过可提交长度，请分段或改用文字。", retryable=True)
            return
        if reason != "voice_input" and len(text) > 2000:
            error("INVALID_EVENT", "文字输入超过可提交长度，请分段发送。")
            return
        previous = logical.inputs.get(input_id)
        if previous is not None:
            if previous == text:
                send("transcript", input_id=input_id, text=text, is_final=True)
            else:
                error("CONFLICT", "同一个 input_id 已用于其他文字。")
            return
        turn = Turn()
        if logical.active is not None:
            cancel(logical.active.id, "barge_in" if reason == "voice_input" else "new_input")
        turn.ctx = logical.context(turn.id, input_id)
        turn.text = text
        priority = service.priority_safety_outcome(turn.ctx, text)
        if priority is None:
            dismiss_safety_notice()
            if voice_delivery:
                turn.ctx["voice_delivery"] = voice_delivery
            accepted_at = monotonic()
            turn.deadline = accepted_at + TURN_SECONDS
            turn.queue_deadline = accepted_at + MODEL_QUEUE_SECONDS
            turn.ctx["provider_deadline"] = turn.deadline - DELIVERY_MARGIN_SECONDS
            turn.future = registry.submit(service.respond, turn.ctx, text, turn.cancelled.is_set)
        logical.active = turn
        logical.last_turn_id = turn.id
        logical.safety_answer_until = 0.0
        logical.inputs[input_id] = text
        logical.history.append({"role": "user", "text": text})
        send("transcript", input_id=input_id, text=text, is_final=True)
        expression = {"expression": "attentive"} if logical.vision_at > monotonic() - 1.5 else {}
        state(turn.id, "preparing", reason, input_id=input_id, **expression)
        if priority is not None:
            route, reply = priority
            reply = service.validate_delivery(reply)
            current = logical.support_notice
            if route == "safety_clarified" and current:
                logical.support_notice = None
                send_support_notice(current, active=False)
            elif (route in _URGENT_ROUTES or
                  (route == "safety_check" and current is None and service.has_provisional_risk(text))):
                if current is None or current.route != "urgent_medical" or route == "urgent_medical":
                    support_text = None
                    if service.crisis_text_approved():
                        support_text = (service.early_safety_notice() if route == "safety_check"
                                        else "".join(reply["sentences"]))
                    logical.support_notice = SupportNotice(input_id, route, support_text)
                    send_support_notice(logical.support_notice)
            dismiss_safety_notice()
            publish(turn, reply, route)
        elif turn.future is None:
            publish(turn, service.validate_delivery(service.model_queue_reply()))
        if not logical.archive_started:
            _start_archive(logical)
        if logical.archive_started:
            _archive_io(logical, "archive_turn", turn.id, text)

    def deliver_result():
        turn = logical.active
        if turn is None or turn.future is None:
            return
        now = monotonic()
        if now >= turn.deadline:
            logical.stop_turn()
            state(turn.id, "ready", "reply_failed")
            error("MODEL_TIMEOUT", "回复等待超时，请重新发送。", retryable=True, turn_id=turn.id)
            return
        if not turn.future.done():
            if now >= turn.queue_deadline and turn.future.cancel():
                turn.future = None
                publish(turn, service.validate_delivery(service.model_queue_reply()))
            return
        try:
            reply = service.validate_delivery(turn.future.result())
        except Exception:
            logger.exception("文字回复失败")
            logical.stop_turn()
            state(turn.id, "ready", "reply_failed")
            error("MODEL_TIMEOUT", "暂时无法回复，请重新提交。", retryable=True, turn_id=turn.id)
        else:
            turn.future = None
            try:
                result = memory_event(turn.ctx, turn.text, reply.get("memory_draft"))
            except DomainError as exc:
                error(exc.code, exc.message, retryable=exc.retryable, turn_id=turn.id)
            else:
                if result:
                    send(result[0], **result[1])
            if reply.get("intent") == "practice":
                send("scene.set", turn_id=turn.id, scene_id="practice",
                     transition_ms=350, reason="practice")
            publish(turn, reply)

    def playback(frame):
        turn = logical.active
        sentence_id = frame["sentence_id"]
        if turn is None or turn.id != frame["turn_id"] or sentence_id not in turn.pending:
            return
        receipt = frame["state"]
        if receipt == "started" and sentence_id not in turn.playing:
            turn.playing.add(sentence_id)
            state(turn.id, "speaking", "playback_started")
        if receipt == "shown" or (receipt == "ended" and sentence_id in turn.audio_delivered):
            text = turn.pending.pop(sentence_id)
            turn.playing.discard(sentence_id)
            if logical.last_history_reply_turn == turn.id and logical.history[-1]["role"] == "assistant":
                logical.history[-1]["text"] += text
            else:
                logical.last_history_reply_turn = turn.id
                logical.history.append({"role": "assistant", "text": text})
            if logical.archive_started and turn.text:
                _archive_io(logical, "archive_sentence", turn.id, sentence_id, text)
            if sentence_id == turn.safety_question_id:
                logical.safety_answer_until = monotonic() + _SAFETY_ANSWER_SECONDS
            if not turn.pending:
                logical.stop_turn()
                state(turn.id, "ready", receipt)

    def send_support_notice(notice, *, active=True):
        if notice.text and (not active or service.crisis_text_approved()):
            send("safety.notice", phase="final", input_id=notice.input_id, active=active,
                 text=notice.text if active else "提示已撤回。")

    def dismiss_safety_notice():
        nonlocal active_safety_notice
        if active_safety_notice is not None:
            send("safety.notice", input_id=active_safety_notice, active=False, text="提示已撤回。")
            active_safety_notice = None

    def discard_voice_draft(input_id=None):
        nonlocal voice_partial, retracted_draft
        discard_all = input_id is None
        if voice_partial is not None and (input_id is None or voice_partial[0] == input_id):
            retracted_draft = (voice_partial[0], voice_partial[1])
            send("transcript.cancel", input_id=voice_partial[0])
            input_id = voice_partial[0]
            voice_partial = None
        if discard_all or active_safety_notice == input_id:
            dismiss_safety_notice()

    def stop_audio_input():
        nonlocal asr, asr_failed, asr_events, voice_profile, retracted_draft
        previous_stream = asr
        asr = None
        asr_failed = False
        # The old callbacks keep their original queue even if decoding ends late.
        asr_events = SimpleQueue()
        voice_profile = None
        discard_voice_draft()
        retracted_draft = None
        if previous_stream is not None:
            request_close = getattr(previous_stream, "request_close", previous_stream.close)
            request_close()

    def audio_input(frame):
        nonlocal asr, asr_failed
        if frame["seq"] <= logical.audio_seq:
            return
        logical.audio_seq = frame["seq"]
        if media.open_asr is None or asr_failed:
            if not asr_failed:
                error("ASR_UNAVAILABLE", "语音识别暂不可用，请继续使用文字。")
                asr_failed = True
            return
        if asr is None:
            try:
                stream_events = asr_events
                asr = media.open_asr(
                    logical.id,
                    lambda input_id, text, final: stream_events.put(("transcript", (input_id, text, final))),
                    on_error=lambda code, note, retryable: stream_events.put(("error", (code, note, retryable))),
                )
                observe = getattr(asr, "set_turn_observers", None)
                if observe is not None:
                    observe(
                        lambda input_id, text, voiced_ms, _silence_ms, final:
                            stream_events.put(("progress", (input_id, text, voiced_ms, final))),
                        service.hold_voice_endpoint,
                    )
            except Exception:
                error("ASR_UNAVAILABLE", "语音识别暂不可用，请继续使用文字。")
                asr_failed = True
                return
        asr.feed(b64decode(frame["data"], validate=True), frame["seq"], frame["t_ms"])

    def deliver_asr():
        nonlocal voice_partial, voice_profile, active_safety_notice, retracted_draft
        for _ in range(16):
            try:
                kind, fields = asr_events.get_nowait()
            except Empty:
                break
            if kind == "error":
                voice_profile = None
                discard_voice_draft()
                code, message, retryable = fields
                error(code, message, retryable=retryable)
                continue
            if kind == "progress":
                input_id, text, voiced_ms, final = fields
                if final:
                    voice_profile = (input_id, text, voiced_ms)
                elif not text:
                    if voice_profile is not None and voice_profile[0] == input_id:
                        voice_profile = None
                    discard_voice_draft(input_id)
                elif (voice_partial and voice_partial[0] == input_id and voice_partial[3] == text
                        and not voice_partial[2] and voiced_ms > 0 and active_safety_notice != input_id
                        and service.crisis_text_approved()
                        and service.should_show_safety_notice(text)):
                    notice = service.early_safety_notice()
                    if not notice:
                        continue
                    if logical.active is not None:
                        cancel(logical.active.id, "barge_in")
                    dismiss_safety_notice()
                    active_safety_notice = input_id
                    send("safety.notice", input_id=input_id, active=True, text=notice)
                continue
            input_id, text, final = fields
            if not text.strip():
                continue
            heard = re.sub(r"[\W_]+", "", text).casefold()
            turn = logical.active
            previous = voice_partial if voice_partial and voice_partial[0] == input_id else None
            echo_lines = set(previous[2]) if previous else set()
            if turn and turn.playing:
                echo_lines.update(re.sub(r"[\W_]+", "", turn.pending[key]).casefold()
                                  for key in turn.playing)
            if final:
                verified = voice_profile is not None and voice_profile[:2] == (input_id, text)
                voiced_ms = voice_profile[2] if verified else 0
                voice_profile = None
                # A discarded hypothesis cannot return as an unverified final.
                # A new authoritative final may legitimately transcribe identical words.
                if retracted_draft == (input_id, heard) and not verified:
                    continue
                retracted_draft = None
                voice_partial = None
                # A short overlap with the assistant can be the user's own words.
                if len(heard) >= 6 and heard in echo_lines:
                    dismiss_safety_notice()
                    continue
                # A turn-level pace estimate can suggest a gentler reply. It is
                # never used for transcript meaning or risk classification.
                unhurried = len(heard) >= 6 and 640 <= voiced_ms and len(heard) * 1000 >= 7 * voiced_ms
                accept_text(input_id, text, "voice_input", voice_delivery="unhurried" if unhurried else None)
            else:
                # Keep matching playback lines until this input closes. Their
                # audio may end before the ASR silence timer produces a final.
                echo_prefixes = {line for line in echo_lines if heard and line.startswith(heard)}
                voice_partial = (input_id, heard, echo_prefixes, text)
                if active_safety_notice is not None and (
                        active_safety_notice != input_id or not service.should_show_safety_notice(text)):
                    dismiss_safety_notice()
                send("transcript", input_id=input_id, text=text, is_final=False)
                if (turn and not echo_prefixes and previous
                        and 3 <= len(previous[1]) < len(heard) and len(heard) >= 6
                        and heard.startswith(previous[1])):
                    cancel(turn.id, "barge_in")

    def select_voice(voice_id):
        if voice_id is None:
            return
        if not isinstance(voice_id, str) or voice_id not in voice_ids:
            error("INVALID_EVENT", "未知音色。")
            return
        logical.voice = voice_id

    def handle(frame):
        nonlocal audio_output
        if frame["session_id"] != logical.id:
            error("SESSION_EXPIRED", "请重新初始化当前页面。", retryable=True)
            return
        kind = frame["type"]
        if kind == "input.text":
            accept_text(frame["input_id"], frame["text"], "input")
        elif kind == "turn.cancel":
            cancel(frame["turn_id"], frame["reason"])
        elif kind == "reply.playback":
            playback(frame)
        elif kind == "session.ready":
            audio_output = frame["audio_output"] and media.synthesize is not None
            select_voice(frame.get("voice"))
        elif kind == "input.audio":
            audio_input(frame)
        elif kind == "input.audio.stop":
            stop_audio_input()
        elif kind == "vision.event" and vision_enabled and frame["seq"] > logical.vision_seq:
            logical.vision_seq = frame["seq"]
            event, quality = frame["event"], frame["quality"]
            captured_at = frame["t_ms"]
            if captured_at <= logical.vision_revoked_ms:
                return
            if event == "model_result" and captured_at <= logical.vision_model_ms and quality == "good":
                return
            received_at = monotonic()
            summary = {"event": event, "quality": quality, "at": received_at, "captured_ms": captured_at}
            if quality != "good" or event == "unavailable":
                logical.vision_revoked_ms = captured_at
                if logical.vision_motion_ms <= captured_at:
                    logical.vision_at = 0.0
                # A camera loss can itself arrive after frames captured on a new
                # camera run. Revoke only the observations on or before it.
                newer = [item for item in logical.observations if item["captured_ms"] > captured_at]
                logical.observations.clear()
                logical.observations.append(summary)
                logical.observations.extend(newer)
                return
            if event in {"mouth_motion", "head_turn"} and captured_at >= logical.vision_motion_ms:
                logical.vision_motion_ms = captured_at
                logical.vision_at = received_at if frame["confidence"] >= 0.5 else 0.0
            if event == "model_result":
                logical.vision_model_ms = captured_at
                summary["labels"] = [dict(item) for item in frame["labels"][:8]]
                summary["model_version"] = frame["model_version"]
            logical.observations.append(summary)

    try:
        raw = ws.receive(timeout=5)
        try:
            frame, code = parse_frame(raw, catalog)
        except (ValueError, OverflowError, RecursionError):
            # Without a valid ready frame no session ID has been established.
            ws.close(reason=1008, message="session.ready required")
            return
        session_id = frame.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            ws.close(reason=1008, message="session_id required")
            return
        if code:
            error(code, "仅支持 v1 事件。")
            return
        if frame["type"] != "session.ready":
            error("INVALID_EVENT", "请先发送 session.ready。")
            return
        logical = registry.claim(user_id, session_id, owner)
        if logical is None:
            error("SESSION_EXPIRED", "会话已失效，请重新初始化。", retryable=True)
            return
        with logical.lock:
            if logical.owner is owner:
                audio_output = frame["audio_output"] and media.synthesize is not None
                select_voice(frame.get("voice"))
                begin()
        while True:
            raw = ws.receive(timeout=0.05)
            with logical.lock:
                if logical.owner is not owner:
                    return
                if raw is not None:
                    try:
                        frame, code = parse_frame(raw, catalog)
                    except (ValueError, OverflowError, RecursionError):
                        error("INVALID_EVENT", "事件格式无效。")
                    else:
                        if code:
                            error(code, "仅支持 v1 事件。")
                        else:
                            handle(frame)
                deliver_asr()
                deliver_result()
                deliver_audio()
    except (ConnectionClosed, ConnectionError):
        pass
    finally:
        if logical is not None:
            with logical.lock:
                if logical.owner is owner:
                    logical.stop_turn()
                    logical.owner = None
                    logical.vision_at = 0.0
                    logical.observations.clear()
                    logical.last_seen = monotonic()
        if asr is not None:
            asr.close()
