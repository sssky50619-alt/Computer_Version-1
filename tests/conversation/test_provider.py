"""Adapter checks using injected transports and loopback-only HTTP/TLS peers."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import socket
from threading import Barrier, Event, Thread
import time
from urllib.error import HTTPError, URLError
import pytest
from conversation import deadline, service
from conversation.fixture_memory import DictMemoryStore
from conversation.provider import ChatProvider, ProviderRequestCancelled, ProviderUnavailable


def envelope(payload):
    return BytesIO(json.dumps({"choices": [{"message": {
        "content": json.dumps(payload)}}]}).encode())


def test_provider_uses_distinct_requests_and_review_model():
    requests = []
    reply = {"intent": "listen", "sentences": ["我在听。"], "voice_style": "gentle", "memory_draft": None}

    def fake(req, *, timeout):
        body = json.loads(req.data)
        requests.append(body)
        assert timeout > 0
        return envelope(reply if len(requests) == 1 else {"allow": True})

    p = ChatProvider("http://localhost:8000/v1/chat/completions", "generator",
                     reviewer_model="reviewer", transport=fake)
    ctx = {"text": "想练开场", "history": [], "memories": []}
    assert p.generate(ctx) == reply
    assert p.review(ctx, reply)
    assert [r["model"] for r in requests] == ["generator", "reviewer"]
    assert all("response_format" not in r for r in requests)
    assert json.loads(requests[1]["messages"][1]["content"])["candidate"] == reply


@pytest.fixture
def model_env(monkeypatch):
    for key in (
        "LLM_BASE_URL", "LLM_MODEL", "LLM_REVIEW_MODEL", "LLM_API_KEY", "LLM_TIMEOUT", "LLM_RESPONSE_FORMAT",
        "CONVERSATION_ENDPOINT", "CONVERSATION_MODEL", "CONVERSATION_REVIEW_MODEL", "CONVERSATION_TOKEN",
        "CONVERSATION_TIMEOUT", "CONVERSATION_RESPONSE_FORMAT",
    ):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


@pytest.mark.parametrize("base_url", ["http://localhost:8000/v1/", "http://localhost:8000/v1/chat/completions"])
def test_llm_environment_uses_only_the_canonical_family(model_env, base_url):
    model_env.setenv("LLM_BASE_URL", base_url)
    model_env.setenv("LLM_MODEL", "canonical-generator")
    model_env.setenv("LLM_REVIEW_MODEL", "canonical-reviewer")
    model_env.setenv("LLM_TIMEOUT", "9")
    model_env.setenv("LLM_RESPONSE_FORMAT", "json_schema")
    model_env.setenv("CONVERSATION_ENDPOINT", "https://legacy.example.test/chat/completions")
    model_env.setenv("CONVERSATION_MODEL", "legacy-generator")
    model_env.setenv("CONVERSATION_TOKEN", "legacy-fixture-token")

    provider = ChatProvider.from_environment()
    assert provider.endpoint == "http://localhost:8000/v1/chat/completions"
    assert provider.model == "canonical-generator"
    assert provider.reviewer_model == "canonical-reviewer"
    assert provider.token is None
    assert provider.timeout == 9
    assert provider.reply_format["type"] == "json_schema"

    model_env.setenv("LLM_API_KEY", "canonical-fixture-token")
    assert ChatProvider.from_environment().token == "canonical-fixture-token"


def test_incomplete_settings_do_not_cross_environment_families(model_env):
    model_env.setenv("LLM_BASE_URL", "http://localhost:8000/v1")
    model_env.setenv("LLM_API_KEY", "canonical-fixture-token")
    model_env.setenv("CONVERSATION_MODEL", "legacy-generator")

    assert ChatProvider.from_environment() is None

    model_env.setenv("CONVERSATION_ENDPOINT", "https://legacy.example.test/chat/completions")
    provider = ChatProvider.from_environment()
    assert provider.endpoint == "https://legacy.example.test/chat/completions"
    assert provider.model == "legacy-generator"
    assert provider.token is None


def test_schema_opt_in_uses_separate_strict_contracts_even_with_one_model(model_env):
    model_env.setenv("CONVERSATION_ENDPOINT", "http://localhost:8000/v1/chat/completions")
    model_env.setenv("CONVERSATION_MODEL", "fixture")
    model_env.setenv("CONVERSATION_RESPONSE_FORMAT", "json_schema")
    p = ChatProvider.from_environment()
    requests = []
    candidate = {"intent": "listen", "sentences": ["我在听。"], "voice_style": "neutral",
                 "memory_draft": {"kind": "preference", "text": "慢一点"}}

    def fake(req, *, timeout):
        requests.append(json.loads(req.data))
        return envelope(candidate if len(requests) == 1 else {"allow": False})

    p.transport = fake
    ctx = {"text": "语速慢一点。"}
    assert p.generate(ctx) == candidate
    assert p.review(ctx, candidate) is False
    assert [r["model"] for r in requests] == ["fixture", "fixture"]
    formats = [r["response_format"] for r in requests]
    assert all(set(f) == {"type", "json_schema"} and f["type"] == "json_schema" for f in formats)
    generation, review = [f["json_schema"] for f in formats]
    assert generation["name"] != review["name"]
    for definition in (generation, review):
        schema = definition["schema"]
        assert definition["strict"] is True
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])
    props = generation["schema"]["properties"]
    assert set(props) == set(candidate)
    assert props["sentences"]["minItems"] == 1
    assert props["sentences"]["maxItems"] >= 1
    assert candidate["intent"] in props["intent"]["enum"]
    assert candidate["voice_style"] in props["voice_style"]["enum"]
    variants = {d["type"]: d for d in props["memory_draft"]["anyOf"]}
    assert "null" in variants
    assert variants["object"]["required"] == ["kind", "text"]
    assert variants["object"]["additionalProperties"] is False
    assert review["schema"]["properties"] == {"allow": {"type": "boolean"}}
    assert json.loads(requests[1]["messages"][1]["content"]) == {"context": ctx, "candidate": candidate}


def test_unsupported_schema_is_not_silently_retried_without_constraints():
    calls = []

    def reject(req, *, timeout):
        calls.append(json.loads(req.data))
        raise HTTPError(req.full_url, 400, "unsupported response format", {}, None)

    p = ChatProvider("http://localhost:8000/v1/chat/completions", "fixture",
                     response_format="json_schema", transport=reject)
    with pytest.raises(HTTPError):
        p.review({}, {})
    assert len(calls) == 1
    assert calls[0]["response_format"]["type"] == "json_schema"


def test_unknown_configured_response_format_fails_at_start(model_env):
    model_env.setenv("CONVERSATION_ENDPOINT", "http://localhost:8000/v1/chat/completions")
    model_env.setenv("CONVERSATION_MODEL", "fixture")
    model_env.setenv("CONVERSATION_RESPONSE_FORMAT", "json")
    with pytest.raises(ValueError, match="CONVERSATION_RESPONSE_FORMAT"):
        ChatProvider.from_environment()


@pytest.mark.parametrize("result", [{"allow": "true"}, {}, {"allow": False}, {"allow": True, "other": 1}])
def test_review_requires_an_unambiguous_boolean(result):
    p = ChatProvider("https://example.test/v1/chat/completions", "fixture",
                     transport=lambda *a, **kw: envelope(result))
    assert not p.review({}, {})


@pytest.mark.parametrize("decision", ['{"allow":false,"allow":true}', '{"allow":true,"allow":false}'])
@pytest.mark.parametrize("response_format", ["none", "json_schema"])
def test_conflicting_review_fields_are_not_delivered(decision, response_format, monkeypatch):
    candidate = {"intent": "listen", "sentences": ["候选标记。"],
                 "voice_style": "neutral", "memory_draft": None}
    raw = json.dumps({"choices": [{"message": {"content": decision}}]}).encode()
    provider = ChatProvider("http://localhost:8000/v1/chat/completions", "fixture",
                            transport=lambda *a, **kw: BytesIO(raw), response_format=response_format)
    monkeypatch.setattr(service, "_runtime", None)
    store = DictMemoryStore()
    try:
        service.configure(store=store, generator=lambda _ctx: candidate, reviewer=provider.review)
        ctx = dict(user_id="demo", session_id="S1", turn_id="R1", input_id="I1",
                   background={}, history=[])
        reply = service.respond(ctx, "我想聊聊今天的安排。", lambda: False)
        assert reply["sentences"] != candidate["sentences"]
    finally:
        store.close()


def test_plain_http_external_endpoint_is_rejected():
    with pytest.raises(ValueError):
        ChatProvider("http://example.test/v1/chat/completions", "fixture")


@pytest.mark.parametrize("request_seconds,turn_seconds", [(1, .25), (.25, None)])
def test_slow_drip_times_out_even_with_uninterrupted_socket_activity(request_seconds, turn_seconds):
    stop = Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            data = b" " * 1500 + envelope({"allow": True}).read()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                for index in range(0, len(data), 12):
                    self.wfile.write(data[index:index + 12])
                    self.wfile.flush()
                    if stop.wait(.02):
                        return
            except ConnectionError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        worker.start()
        provider = ChatProvider(f"http://127.0.0.1:{server.server_port}/chat", "local", timeout=request_seconds)
        start = time.monotonic()
        token = deadline.provider_deadline.set(start + turn_seconds if turn_seconds else None)
        try:
            with pytest.raises(TimeoutError, match="读取超时"):
                provider.review({}, {})
            assert time.monotonic() - start < 1
        finally:
            deadline.provider_deadline.reset(token)
            stop.set()
            server.shutdown()
            worker.join(2)


@pytest.mark.parametrize("failure", [URLError(ConnectionRefusedError()), ConnectionResetError()])
def test_offline_skips_calls_and_only_one_probe_may_restore_healthy_review(monkeypatch, failure):
    now = [50.0]
    monkeypatch.setattr(deadline, "monotonic", lambda: now[0])
    calls = []
    entered, release = Event(), Event()
    candidate = {"intent": "listen", "sentences": ["我在听。"], "voice_style": "neutral", "memory_draft": None}

    def transport(req, *, timeout):
        calls.append(json.loads(req.data)["model"])
        if len(calls) == 1:
            raise failure
        if len(calls) == 2:
            entered.set()
            assert release.wait(2)
            return envelope(candidate)
        return envelope({"allow": True})

    p = ChatProvider("http://127.0.0.1:8000/chat", "writer", reviewer_model="reviewer", transport=transport)
    with pytest.raises(type(failure)):
        p.generate({})
    now[0] += 4.9
    with pytest.raises(ProviderUnavailable):
        p.generate({})
    now[0] += .2
    with ThreadPoolExecutor(max_workers=1) as pool:
        probe = pool.submit(p.generate, {})
        try:
            assert entered.wait(2)
            with pytest.raises(ProviderUnavailable):
                p.review({}, candidate)
        finally:
            release.set()
        assert probe.result() == candidate
    assert p.review({}, candidate)
    assert calls == ["writer", "writer", "reviewer"]


@pytest.mark.parametrize("bad", [
    TimeoutError(), URLError(TimeoutError()), HTTPError("http://localhost", 400, "invalid", {}, None),
    ValueError("invalid response"), service.TurnCancelled(),
])
def test_nonconnectivity_errors_do_not_suppress_the_next_call(bad):
    calls = []

    def transport(*args, **kwargs):
        calls.append(None)
        if len(calls) == 1:
            raise bad
        return envelope({"allow": True})

    p = ChatProvider("http://localhost:8000/chat", "model", transport=transport)
    with pytest.raises(type(bad)):
        p.review({}, {})
    assert p.review({}, {})


def test_healthy_requests_can_run_concurrently():
    concurrent = Barrier(2, timeout=2)

    def transport(*args, **kwargs):
        concurrent.wait()
        return envelope({"allow": True})

    provider = ChatProvider("http://localhost:8000/chat", "model", transport=transport)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(provider.review, {}, {}) for _ in range(2)]
        assert all(f.result() for f in futures)


def test_offline_turn_does_not_retry_network_or_deliver_an_unreviewed_candidate(monkeypatch):
    now = [50.0]
    monkeypatch.setattr(deadline, "monotonic", lambda: now[0])
    monkeypatch.setattr(service, "_runtime", None)
    calls, decisions = [], []
    reply = dict(intent="listen", sentences=["你可以慢慢说。"], voice_style="gentle", memory_draft=None)

    def transport(req, *, timeout):
        phase = json.loads(req.data)["model"]
        calls.append(phase)
        if len(calls) == 1:
            raise ConnectionRefusedError
        return envelope(reply if phase == "writer" else {"allow": True})

    p = ChatProvider("http://localhost:8000/chat", "writer", reviewer_model="reviewer", transport=transport)
    store = DictMemoryStore()
    service.configure(store=store, generator=p.generate, reviewer=p.review, on_decision=decisions.append)
    ctx = dict(user_id="u", session_id="s", turn_id="R1", input_id="I1", background={}, history=[])
    try:
        for n in range(3):
            text = ["今天我收拾了书桌。", "还看到一张书签。", "这让我想起放学的时候。"][n]
            ctx.update(turn_id=f"R{n+1}", input_id=f"I{n+1}")
            delivered = service.respond(ctx, text, lambda: False)
            if n < 2:
                assert delivered != reply and calls == ["writer"]
            else:
                assert delivered == reply and calls == ["writer", "writer", "reviewer"]
            ctx["history"].append({"role": "user", "text": text})
            ctx["history"].extend({"role": "assistant", "text": s} for s in delivered["sentences"])
            now[0] += 3
        assert decisions == ["provider_failure", "provider_failure", "approved"]
    finally:
        store.close()


@pytest.mark.parametrize("interrupt", ["cancel", "deadline"])
def test_stalled_tls_handshake_returns_before_socket_timeout(monkeypatch, interrupt):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    cancel = Event()
    with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as pool:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(3)
        provider = ChatProvider(f"https://127.0.0.1:{listener.getsockname()[1]}/chat", "model", timeout=6)

        def review():
            token = deadline.provider_cancelled.set(cancel.is_set)
            end = deadline.provider_deadline.set(time.monotonic() + 1 if interrupt == "deadline" else None)
            try:
                return provider.review({}, {})
            finally:
                deadline.provider_deadline.reset(end)
                deadline.provider_cancelled.reset(token)

        result = pool.submit(review)
        peer, _ = listener.accept()
        with peer:
            peer.settimeout(3)
            assert peer.recv(16384).startswith(b"\x16")  # actual TLS ClientHello
            if interrupt == "cancel":
                cancel.set()
            try:
                result.result(timeout=3)
            except ProviderRequestCancelled:
                assert interrupt == "cancel"
            except TimeoutError:
                assert interrupt == "deadline" and result.done()
            else:
                pytest.fail("a stalled TLS handshake cannot approve a review")
            while True:
                try:
                    data = peer.recv(16384)
                except ConnectionResetError:
                    break
                if not data:
                    break
    # A locally interrupted read must not make subsequent healthy calls look offline.
    provider.transport = lambda *_args, **_kwargs: envelope({"allow": True})
    assert provider.review({}, {})


def test_injected_transport_reads_observe_cancellation_on_the_calling_thread():
    cancel = Event()

    class CancelAfterFirstRead(BytesIO):
        def read1(self, size):
            assert not cancel.is_set()
            cancel.set()
            return super().read1(4)

    provider = ChatProvider("http://localhost:8000/chat", "model", transport=lambda *a, **kw:
                            CancelAfterFirstRead(envelope({"allow": True}).read()))
    token = deadline.provider_cancelled.set(cancel.is_set)
    try:
        with pytest.raises(ProviderRequestCancelled):
            provider.review({}, {})
    finally:
        deadline.provider_cancelled.reset(token)
