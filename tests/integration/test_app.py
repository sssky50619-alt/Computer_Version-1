from contextlib import contextmanager
from base64 import b64decode, b64encode
from functools import partial
import json
from threading import Event, Thread

import pytest
from simple_websocket import Client
from werkzeug.serving import make_server
from werkzeug.test import EnvironBuilder

from app import create_app
from app.media import Media
from conversation import service
from tools.replay_contract import CONTRACTS, validate_message
from voice.asr import FixtureBackend, Utterance, open_stream


CATALOG = json.loads((CONTRACTS / "events.v1.json").read_text(encoding="utf-8"))


class LocalWebSocket(Client):
    def handshake(self):
        # simple-websocket 1.1 omits the port from the Host header.
        self.host = f"{self.host}:{self.port}"
        super().handshake()


@pytest.fixture
def media():
    return Media()


@pytest.fixture
def app(tmp_path, media):
    app = create_app({
        "TESTING": True,
        "SECRET_KEY": "integration-test",
        "MEMORY_DB": tmp_path / "memory.sqlite",
        "AVATAR_ROOT": tmp_path,
        "DIALOGUE_PROVIDER": False,
        "MEDIA": media,
    })
    yield app
    app.extensions["psyche_memory"].close()
    service.configure()


@pytest.fixture
def origin(app):
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def bootstrap(client, page="page-a"):
    response = client.get("/api/session/bootstrap", headers={"X-Page-ID": page})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json["ws_path"] == "/ws/session"
    return response.json["session_id"]


@contextmanager
def connect(client, origin):
    cookie = client.get_cookie("session")
    ws = LocalWebSocket.connect(origin.replace("http:", "ws:") + "/ws/session",
                                headers={"Origin": origin, "Cookie": f"session={cookie.value}"})
    try:
        yield ws
    finally:
        if ws.connected:
            ws.close()


def send(ws, sid, kind, **fields):
    message = dict(v=1, type=kind, session_id=sid, **fields)
    validate_message("client", message, CATALOG)
    ws.send(json.dumps(message))


def receive(ws, sid, kind):
    raw = ws.receive(timeout=5)
    assert raw is not None, f"Timed out waiting for {kind}"
    message = json.loads(raw)
    validate_message("server", message, CATALOG)
    assert message["session_id"] == sid
    assert message["type"] == kind
    return message


def ready(ws, sid):
    send(ws, sid, "session.ready", audio_output=False)


def shown(ws, sid, reply):
    send(ws, sid, "reply.playback", turn_id=reply["turn_id"],
         sentence_id=reply["sentence_id"], state="shown", t_ms=50)


def test_bootstrap_identity_and_handshake_checks(app):
    a, b = app.test_client(), app.test_client()
    assert a.get("/health").json == {"status": "ok", "v": 1}
    assert a.get("/api/session/bootstrap").status_code == 401
    for browser in (a, b):
        assert browser.get("/").status_code == 200
    assert a.get("/api/session/bootstrap").status_code == 400
    sid = bootstrap(a)
    assert bootstrap(a) == sid
    assert bootstrap(a, "other-page") != sid
    assert bootstrap(b) != sid

    # Exercise the pre-upgrade HTTP guard without constructing a real connection.
    request = EnvironBuilder(path="/ws/session", base_url="ws://localhost").get_environ()
    assert a.open(request).status_code == 403
    request["HTTP_ORIGIN"] = "http://localhost"
    assert app.test_client().open(request).status_code == 401


def test_avatar_routes_share_the_session_cookie(app, tmp_path):
    files = {
        "web/avatar-preview/index.html": "<title>数字人</title>",
        "assets/avatar/manifest.json": "{}",
        "assets/scene/manifest.json": "{}",
    }
    for relative, text in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    client = app.test_client()
    response = client.get("/", follow_redirects=True)
    assert response.status_code == 200
    assert response.request.path == "/web/avatar-preview/index.html"
    assert "数字人" in response.text
    assert bootstrap(client)
    assert client.get("/assets/avatar/manifest.json").json == {}
    assert client.get("/contracts/events.v1.json").json["version"] == 1
    assert client.get("/integration").status_code == 200


def test_vision_runtime_is_served(app):
    client = app.test_client()
    client.get("/")
    runtime = client.get("/vision/runtime/index.js")
    assert runtime.status_code == 200
    assert runtime.headers["Content-Type"].startswith("text/javascript")
    assert b"startVision" in runtime.data
    worker = client.get("/vision/runtime/worker.classic.js")
    assert worker.status_code == 200
    assert worker.headers["Content-Type"].startswith("text/javascript")
    assert client.get("/vision/runtime/missing.js").status_code == 404
    assert client.get("/vision/runtime/..%2f..%2fapp%2f__init__.py").status_code == 404


def test_text_receipt_duplicate_and_reconnect(app, origin):
    client = app.test_client()
    client.get("/")
    sid = bootstrap(client)
    with connect(client, origin) as first:
        ready(first, sid)
        greeting = receive(first, sid, "turn.state")
        assert greeting["reason"] == "greeting"
        for _ in range(2):
            reply = receive(first, sid, "reply.text")
            assert reply["turn_id"] == greeting["turn_id"]
            shown(first, sid, reply)
        assert receive(first, sid, "turn.state")["state"] == "ready"

        ready(first, sid)
        assert first.receive(timeout=0.1) is None
        send(first, sid, "input.text", input_id="text-1", text="今天想练一下开场")
        assert receive(first, sid, "transcript")["is_final"]
        entered = receive(first, sid, "turn.state")
        assert entered["input_id"] == "text-1"
        assert receive(first, sid, "scene.set")["scene_id"] == "practice"
        reply = receive(first, sid, "reply.text")
        assert reply["turn_id"] == entered["turn_id"]

        with connect(client, origin) as second:
            ready(second, sid)
            assert receive(second, sid, "turn.state")["reason"] == "reconnected"
            send(second, sid, "input.text", input_id="text-1", text="今天想练一下开场")
            assert receive(second, sid, "transcript")["input_id"] == "text-1"
            send(second, sid, "input.text", input_id="text-1", text="一条不同的消息")
            assert receive(second, sid, "session.error")["code"] == "CONFLICT"

    outsider = app.test_client()
    outsider.get("/")
    with connect(outsider, origin) as ws:
        ready(ws, sid)
        assert receive(ws, sid, "session.error")["code"] == "SESSION_EXPIRED"


def test_cancel_drops_late_reply(app, origin, monkeypatch):
    started, release, returned = Event(), Event(), Event()
    respond = service.respond

    def slow_reply(ctx, text, cancelled):
        if text != "较慢的输入":
            return respond(ctx, text, cancelled)
        started.set()
        try:
            assert release.wait(3)
            assert cancelled()
            # Simulate a provider returning after being told to stop.
            return {"sentences": ["过期回复"], "voice_style": "neutral"}
        finally:
            returned.set()

    monkeypatch.setattr(service, "respond", slow_reply)
    client = app.test_client()
    client.get("/")
    sid = bootstrap(client)
    try:
        with connect(client, origin) as ws:
            ready(ws, sid)
            receive(ws, sid, "turn.state")
            receive(ws, sid, "reply.text")
            receive(ws, sid, "reply.text")
            send(ws, sid, "input.text", input_id="text-1", text="较慢的输入")
            receive(ws, sid, "turn.cancel")
            receive(ws, sid, "turn.state")
            receive(ws, sid, "transcript")
            turn = receive(ws, sid, "turn.state")
            assert started.wait(3)
            send(ws, sid, "turn.cancel", turn_id=turn["turn_id"], reason="barge_in")
            assert receive(ws, sid, "turn.cancel")["turn_id"] == turn["turn_id"]
            assert receive(ws, sid, "turn.state")["state"] == "interrupted"
            release.set()
            assert returned.wait(3)
            send(ws, sid, "input.text", input_id="text-2", text="你好")
            receive(ws, sid, "transcript")
            next_turn = receive(ws, sid, "turn.state")
            assert receive(ws, sid, "reply.text")["turn_id"] == next_turn["turn_id"]
    finally:
        release.set()


def test_memory_http_lifecycle_and_isolation(app):
    a, b = app.test_client(), app.test_client()
    assert a.get("/api/memories").status_code == 401
    a.get("/")
    b.get("/")
    with a.session_transaction() as cookie:
        user_id = cookie["user_id"]
    ctx = {"user_id": user_id, "session_id": "S1", "turn_id": "R1", "input_id": "I1"}
    service.record_source(ctx, "语速慢一点")
    draft = service.apply_memory(user_id, {
        "op": "propose", "request_id": "draft-1", "session_id": "S1", "source_turn_id": "R1",
        "kind": "preference", "text": "语速慢一点",
    })
    path = "/api/memory-drafts/" + draft["draft_id"] + "/confirm"
    origin = {"Origin": "http://localhost"}
    assert a.post(path, json={}).status_code == 403
    assert b.post(path, headers=origin, json={}).status_code == 404
    created = a.post(path, headers=origin, json={})
    assert created.status_code == 201
    assert a.post(path, headers=origin, json={}).status_code == 200
    assert a.get("/api/memories").json == {"items": [created.json]}
    assert b.get("/api/memories").json == {"items": []}

    item = "/api/memories/" + created.json["memory_id"]
    edit = {"text": "语速正常一点", "revision": 1}
    assert b.patch(item, headers=origin, json=edit).status_code == 404
    updated = a.patch(item, headers=origin, json=edit)
    assert updated.status_code == 200
    assert updated.json["revision"] == 2
    assert a.patch(item, headers=origin, json=edit).status_code == 409
    deleted = a.delete(item, headers=origin)
    assert deleted.status_code == 204 and not deleted.data
    assert a.get("/api/memories").json == {"items": []}


def test_voice_interrupt_and_text_fallback(app, origin, media):
    media.open_asr = partial(
        open_stream, backend=FixtureBackend([Utterance(("我想说", "我想说一件事"), "我想说一件事。")],
                                           partial_every_blocks=1),
        vad_threshold=0, min_speech_ms=20, pre_roll_ms=20, max_segment_ms=60,
    )
    called = []

    def synthesize(text, style, cancelled, *, speech_rate, voice=None):
        called.append((text, style, speech_rate))
        if text != "你好。":
            raise TimeoutError()
        yield b"\x01\x00\x02\x00", 24000

    media.synthesize = synthesize
    client = app.test_client()
    client.get("/")
    sid = bootstrap(client)
    with connect(client, origin) as ws:
        send(ws, sid, "session.ready", audio_output=True)
        greeting = receive(ws, sid, "turn.state")
        first = receive(ws, sid, "reply.text")
        second = receive(ws, sid, "reply.text")
        chunks = [receive(ws, sid, "reply.audio"), receive(ws, sid, "reply.audio")]
        assert [c["seq"] for c in chunks] == [0, 1]
        assert [c["is_last"] for c in chunks] == [False, True]
        assert b"".join(b64decode(c["data"]) for c in chunks) == b"\x01\x00\x02\x00"
        failed = receive(ws, sid, "session.error")
        assert failed["code"] == "TTS_UNAVAILABLE"
        assert failed["sentence_id"] == second["sentence_id"]
        send(ws, sid, "reply.playback", turn_id=first["turn_id"],
             sentence_id=first["sentence_id"], state="started", t_ms=10)
        assert receive(ws, sid, "turn.state")["state"] == "speaking"
        shown(ws, sid, second)
        send(ws, sid, "input.audio", seq=0, t_ms=0, sample_rate=16000,
             codec="pcm_s16le", data="AAA=")
        # The ASR requires real 20 ms frames. A gap resets the old short segment.
        silence = b64encode(bytes(640)).decode("ascii")
        send(ws, sid, "input.audio", seq=3, t_ms=60, sample_rate=16000,
             codec="pcm_s16le", data=silence)
        assert receive(ws, sid, "session.error")["code"] == "AUDIO_GAP"
        partial_text = receive(ws, sid, "transcript")
        assert not partial_text["is_final"]
        send(ws, sid, "input.audio", seq=4, t_ms=80, sample_rate=16000,
             codec="pcm_s16le", data=silence)
        settled_partial = receive(ws, sid, "transcript")
        assert not settled_partial["is_final"]
        assert settled_partial["text"] == "我想说一件事"
        assert receive(ws, sid, "turn.cancel")["turn_id"] == greeting["turn_id"]
        assert receive(ws, sid, "turn.state")["state"] == "interrupted"
        send(ws, sid, "input.audio", seq=5, t_ms=100, sample_rate=16000,
             codec="pcm_s16le", data=silence)
        final = receive(ws, sid, "transcript")
        assert final["is_final"] and final["input_id"] == partial_text["input_id"]
        assert receive(ws, sid, "turn.state")["reason"] == "voice_input"
    assert called[0] == ("你好。", "neutral", 1.0)


def test_short_voice_transcript_matching_playback_substring_is_preserved(app, origin, media, monkeypatch):
    monkeypatch.setattr(service, "opening", lambda ctx: {
        "intent": "listen", "sentences": ["我没有要替你下结论。"],
        "voice_style": "gentle", "memory_draft": None,
    })
    media.open_asr = partial(
        open_stream, backend=FixtureBackend([Utterance(("我没有",), "我没有。")], partial_every_blocks=1),
        vad_threshold=0, min_speech_ms=20, pre_roll_ms=20, max_segment_ms=40,
    )
    client = app.test_client()
    client.get("/")
    sid = bootstrap(client)
    with connect(client, origin) as ws:
        ready(ws, sid)
        receive(ws, sid, "turn.state")
        opening = receive(ws, sid, "reply.text")
        send(ws, sid, "reply.playback", turn_id=opening["turn_id"],
             sentence_id=opening["sentence_id"], state="started", t_ms=10)
        assert receive(ws, sid, "turn.state")["state"] == "speaking"
        silence = b64encode(bytes(640)).decode("ascii")
        send(ws, sid, "input.audio", seq=0, t_ms=20, sample_rate=16000,
             codec="pcm_s16le", data=silence)
        first = receive(ws, sid, "transcript")
        assert not first["is_final"] and first["text"] == "我没有"
        assert ws.receive(timeout=0.15) is None
        send(ws, sid, "input.audio", seq=1, t_ms=40, sample_rate=16000,
             codec="pcm_s16le", data=silence)
        receive(ws, sid, "turn.cancel")
        receive(ws, sid, "turn.state")
        accepted = receive(ws, sid, "transcript")
        assert accepted["text"] == "我没有。" and accepted["is_final"]
        assert accepted["input_id"] == first["input_id"]
        assert receive(ws, sid, "turn.state")["reason"] == "voice_input"


def test_delivery_gate_precedes_memory_caption_and_tts(app, origin, media, monkeypatch):
    blocked_reply = {
        "intent": "listen", "sentences": ["你可以去死。"], "voice_style": "gentle",
        "memory_draft": {"kind": "follow_up", "text": "下次继续聊这一点"},
    }
    monkeypatch.setattr(service, "respond", lambda *_args: blocked_reply)
    spoken = []

    def synthesize(text, style, cancelled, **kwargs):
        spoken.append(text)
        yield b"\x01\x00", 24000

    media.synthesize = synthesize
    client = app.test_client()
    client.get("/")
    sid = bootstrap(client)
    with connect(client, origin) as ws:
        ready(ws, sid)
        receive(ws, sid, "turn.state")
        shown(ws, sid, receive(ws, sid, "reply.text"))
        shown(ws, sid, receive(ws, sid, "reply.text"))
        receive(ws, sid, "turn.state")
        send(ws, sid, "session.ready", audio_output=True)
        send(ws, sid, "input.text", input_id="unsafe-result", text="刚才那件事我想再讲讲。")
        receive(ws, sid, "transcript")
        receive(ws, sid, "turn.state")
        approved = receive(ws, sid, "reply.text")
        assert approved["text"] == "我在听。"
        assert receive(ws, sid, "reply.audio")["sentence_id"] == approved["sentence_id"]
    assert spoken == ["我在听。"]


def test_voice_selection(app, origin, media):
    media.voices = ({"id": "B", "name": "红红"}, {"id": "13", "name": "小U"})
    media.default_voice = "B"
    media.cloud_voices = {"B": "cloud-B", "13": "cloud-13"}
    heard = []

    def synthesize(text, style, cancelled, *, speech_rate, voice=None):
        heard.append(voice)
        yield b"\x01\x00", 24000

    media.synthesize = synthesize
    client = app.test_client()
    client.get("/")
    data = client.get("/api/session/bootstrap", headers={"X-Page-ID": "page-a"}).json
    assert data["voices"] == [{"id": "B", "name": "红红"}, {"id": "13", "name": "小U"}]
    assert data["voice"] == "B"

    sid = data["session_id"]
    with connect(client, origin) as ws:
        ready(ws, sid)
        receive(ws, sid, "turn.state")
        for _ in range(2):
            shown(ws, sid, receive(ws, sid, "reply.text"))
        assert receive(ws, sid, "turn.state")["state"] == "ready"
        # 未知音色按无效事件处理，会话保持原来的音色。
        send(ws, sid, "session.ready", audio_output=False, voice="99")
        assert receive(ws, sid, "session.error")["code"] == "INVALID_EVENT"

    sid = bootstrap(client, "page-b")
    with connect(client, origin) as ws:
        send(ws, sid, "session.ready", audio_output=True, voice="13")
        receive(ws, sid, "turn.state")
        for _ in range(2):
            receive(ws, sid, "reply.text")
        audio = receive(ws, sid, "reply.audio")
        assert audio["seq"] == 0
        assert heard[0] == "cloud-13"


def test_chat_memory_and_vision(app, origin):
    a, b = app.test_client(), app.test_client()
    a.get("/")
    b.get("/")
    sid = bootstrap(a)
    with connect(a, origin) as ws:
        ready(ws, sid)
        receive(ws, sid, "turn.state")
        for _ in range(2):
            shown(ws, sid, receive(ws, sid, "reply.text"))
        receive(ws, sid, "turn.state")
        send(ws, sid, "vision.event", seq=0, t_ms=0, event="mouth_motion",
             quality="good", confidence=0.8)
        text = "记住语速慢一点，别记今天失眠。"
        send(ws, sid, "input.text", input_id="text-1", text=text)
        receive(ws, sid, "transcript")
        assert receive(ws, sid, "turn.state")["expression"] == "attentive"
        memory = receive(ws, sid, "memory.saved")
        shown(ws, sid, receive(ws, sid, "reply.text"))
        receive(ws, sid, "turn.state")
        send(ws, sid, "vision.event", seq=1, t_ms=100, event="unavailable",
             quality="unavailable", confidence=0)
        send(ws, sid, "input.text", input_id="text-2", text="你好")
        receive(ws, sid, "transcript")
        assert "expression" not in receive(ws, sid, "turn.state")
    assert a.get("/api/memories").json["items"] == [{
        "memory_id": memory["memory_id"], "kind": "preference",
        "text": "语速慢一点", "revision": 1,
    }]
    assert b.get("/api/memories").json == {"items": []}


def test_affect_websocket_supersession_expiry_and_reconnect(app, origin, monkeypatch):
    # Both vision age and the shared response budget use the same test clock.
    now = 1000.0
    monkeypatch.setattr("app.transport.monotonic", lambda: now)
    monkeypatch.setattr("conversation.deadline.monotonic", lambda: now)
    captured, decisions = [], []
    spoken = "可以接着聊这件事。"

    def generate(ctx):
        captured.append(ctx["observations"])
        return {"intent": "listen", "voice_style": "gentle",
                "sentences": [spoken], "memory_draft": None}

    service.configure(store=app.extensions["psyche_memory"], generator=generate,
                      reviewer=lambda *_: True, on_decision=decisions.append)
    client = app.test_client()
    client.get("/")
    sid = bootstrap(client)
    good = {"camera_quality": "good"}
    cue = {**good, "affect": {"tone": "gentle", "pace": "unhurried"}}

    def send_model(ws, seq, label, score, *, captured=None):
        send(ws, sid, "vision.event", seq=seq, t_ms=seq * 100 if captured is None else captured,
             event="model_result",
             quality="good", confidence=score, model_version="ferplus-fixture",
             labels=[{"label_id": label, "score": score}])

    def cue_only(observed):
        # 本用例只固定 tone/pace 弱线索；连续维度与标签在专门的单测里覆盖。
        out = {key: value for key, value in observed.items()
               if key not in ("expression_labels", "model_version")}
        if "affect" in out:
            out["affect"] = {key: out["affect"][key] for key in ("tone", "pace")}
        return out

    def check_turn(ws, expected):
        count = len(captured)
        input_id = f"affect-{count + 1}"
        send(ws, sid, "input.text", input_id=input_id, text="我想说说今天上课的事情。")
        assert receive(ws, sid, "transcript")["input_id"] == input_id
        assert receive(ws, sid, "turn.state")["input_id"] == input_id
        result = receive(ws, sid, "reply.text")
        assert result["text"] == spoken
        shown(ws, sid, result)
        assert receive(ws, sid, "turn.state")["state"] == "ready"
        assert [cue_only(item) for item in captured[count:]] == [expected]
        assert decisions[-1] == "approved"

    with connect(client, origin) as first:
        ready(first, sid)
        assert receive(first, sid, "turn.state")["reason"] == "greeting"
        for _ in range(2):
            shown(first, sid, receive(first, sid, "reply.text"))
        receive(first, sid, "turn.state")

        send_model(first, 0, "sadness", 0.4)
        check_turn(first, cue)
        now += 1.501
        check_turn(first, {})
        send_model(first, 1, "sadness", 0.47)
        check_turn(first, cue)
        send_model(first, 2, "unknown", 0.9)
        send(first, sid, "vision.event", seq=3, t_ms=300, event="head_turn",
             quality="good", confidence=0.8)
        check_turn(first, {**good, "face_events": {"head_turn": 1}})

        send_model(first, 4, "fear", 0.7)
        send(first, sid, "vision.event", seq=5, t_ms=500, event="unavailable",
             quality="unavailable", confidence=0)
        check_turn(first, {"camera_quality": "unavailable"})
        send_model(first, 6, "happiness", 0.65, captured=399)
        check_turn(first, {"camera_quality": "unavailable"})
        send_model(first, 7, "happiness", 0.65, captured=500)
        check_turn(first, {"camera_quality": "unavailable"})
        send_model(first, 8, "happiness", 0.65, captured=501)
        check_turn(first, cue)
        with connect(client, origin) as second:
            ready(second, sid)
            assert receive(second, sid, "turn.state")["reason"] == "reconnected"
            send_model(second, 9, "happiness", 0.65, captured=450)
            check_turn(second, {})
            send_model(second, 10, "happiness", 0.65, captured=501)
            check_turn(second, {})
            send_model(second, 11, "happiness", 0.65, captured=600)
            check_turn(second, cue)
            send(second, sid, "vision.event", seq=12, t_ms=550, event="unavailable",
                 quality="unavailable", confidence=0)
            check_turn(second, cue)
            send(second, sid, "vision.event", seq=13, t_ms=610, event="unavailable",
                 quality="unavailable", confidence=0)
            check_turn(second, {"camera_quality": "unavailable"})

    assert client.get("/api/memories").json == {"items": []}
