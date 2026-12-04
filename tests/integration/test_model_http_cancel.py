"""Barge-in must close live provider sockets before their normal network timeout."""

from contextlib import ExitStack, closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from select import select
import sqlite3
from threading import Event, Thread

import pytest

from conversation import service
from conversation.provider import ChatProvider
from test_app import app, media, origin, receive, send, shown
from test_continuous_speech import after_greeting


NEW = "接着，我们去了图书馆。"
NEW_REPLY = "我们可以接着聊图书馆。"


@contextmanager
def controlled_http_model(app, stalls):
    reached = {word: Event() for word in stalls}
    peer_closed = {word: Event() for word in stalls}
    new_review, approve, stopping = Event(), Event(), Event()
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            stage = payload["model"]
            data = json.loads(payload["messages"][1]["content"])
            word = (data["context"] if stage == "review" else data)["text"]
            calls.append((word, stage))
            stalled = stalls.get(word, "")
            if stalled == stage + "_headers" or stalled == stage + "_body":
                if stalled.endswith("_body"):
                    self.send_response(200)
                    self.send_header("Content-Length", "4096")
                    self.end_headers()
                    self.wfile.write(b'{"choices":')
                    self.wfile.flush()
                # We have consumed the whole request. With no subsequent request on
                # this connection, readability with EOF/reset proves the peer closed it.
                reached[word].set()
                while not stopping.is_set():
                    if select([self.connection], [], [], 0.05)[0]:
                        try:
                            if self.connection.recv(1) == b"":
                                peer_closed[word].set()
                        except ConnectionResetError:
                            peer_closed[word].set()
                        return
                return
            if stage == "review":
                if word == NEW:
                    new_review.set()
                    if not approve.wait(5):
                        return
                result = {"allow": True}
            else:
                draft = {"kind": "follow_up", "text": "下次一起聊展览。"} if word in stalls else None
                result = {"intent": "listen", "sentences": [NEW_REPLY if word == NEW else "我在听。"],
                          "voice_style": "gentle", "memory_draft": draft}
            body = json.dumps({"choices": [{"message": {"content": json.dumps(result)}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        provider = ChatProvider(f"http://127.0.0.1:{server.server_port}/chat/completions",
                                "generate", reviewer_model="review", timeout=8)
        service.configure(store=app.extensions["psyche_memory"], generator=provider.generate,
                          reviewer=provider.review)
        try:
            yield reached, peer_closed, new_review, approve, calls
        finally:
            stopping.set()
            approve.set()
            server.shutdown()
            thread.join()


def accepted(ws, sid, input_id):
    assert receive(ws, sid, "transcript")["input_id"] == input_id
    return receive(ws, sid, "turn.state")["turn_id"]


def interrupted(ws, sid, turn_id):
    assert receive(ws, sid, "turn.cancel")["turn_id"] == turn_id
    assert receive(ws, sid, "turn.state")["state"] == "interrupted"


@pytest.mark.parametrize("stage", ["generate_headers", "generate_body", "review_headers"])
def test_new_turn_closes_old_http_and_only_reviewed_text_reaches_audio(app, origin, media, stage):
    old = "下午我去了一个展览。"
    spoken = []

    def synthesize(text, _style, _cancelled, **_settings):
        spoken.append(text)
        yield b"\x01\x00", 24000

    media.synthesize = synthesize
    with controlled_http_model(app, {old: stage}) as (reached, closed, reviewing, approve, calls):
        with after_greeting(app, origin, audio_output=True) as (ws, sid):
            send(ws, sid, "input.text", input_id="old", text=old)
            previous = accepted(ws, sid, "old")
            assert reached[old].wait(2)
            send(ws, sid, "input.text", input_id="new", text=NEW)
            interrupted(ws, sid, previous)
            current = accepted(ws, sid, "new")
            assert closed[old].wait(2), "Interrupted provider connection remained open"
            assert reviewing.wait(2)
            send(ws, sid, "input.text", input_id="new", text=NEW)
            assert receive(ws, sid, "transcript")["input_id"] == "new"
            send(ws, sid, "input.text", input_id="new", text="另外一段话。")
            assert receive(ws, sid, "session.error")["code"] == "CONFLICT"
            assert ws.receive(timeout=0.1) is None and not spoken
            approve.set()
            caption = receive(ws, sid, "reply.text")
            assert (caption["turn_id"], caption["text"]) == (current, NEW_REPLY)
            audio = receive(ws, sid, "reply.audio")
            assert (audio["turn_id"], audio["sentence_id"]) == (current, caption["sentence_id"])
            assert audio["is_last"] and spoken == [NEW_REPLY]
            assert ws.receive(timeout=0.15) is None
            expected_old = [(old, "generate")] + ([(old, "review")] if stage == "review_headers" else [])
            assert calls == expected_old + [(NEW, "generate"), (NEW, "review")]
            with closing(sqlite3.connect(app.config["MEMORY_DB"])) as db:
                assert db.execute("SELECT COUNT(*) FROM conv_drafts").fetchone() == (0,)
            shown(ws, sid, caption)
            assert receive(ws, sid, "turn.state")["state"] == "ready"
            # Verify a later call still reaches the server after the old cancellation unwound.
            later = "后来我们找到了座位。"
            send(ws, sid, "input.text", input_id="later", text=later)
            later_turn = accepted(ws, sid, "later")
            assert receive(ws, sid, "reply.text")["turn_id"] == later_turn
            assert calls[-2:] == [(later, "generate"), (later, "review")]


def test_queued_turn_cancels_without_http_and_a_released_worker_serves_next_turn(app, origin):
    words = ["今天去了书店。", "我和朋友散步。", "午后下起了小雨。", "明天还要出门。"]
    with controlled_http_model(app, {word: "generate_headers" for word in words}) as model:
        reached, closed, reviewing, approve, calls = model
        with ExitStack() as connections:
            held = []
            for word in words:
                ws, sid = connections.enter_context(after_greeting(app, origin))
                send(ws, sid, "input.text", input_id="held", text=word)
                held.append((ws, sid, accepted(ws, sid, "held")))
                assert reached[word].wait(2)
            ws, sid = connections.enter_context(after_greeting(app, origin))
            send(ws, sid, "input.text", input_id="queued", text="我们在展厅外碰面。")
            queued = accepted(ws, sid, "queued")
            send(ws, sid, "turn.cancel", turn_id=queued, reason="user_stop")
            interrupted(ws, sid, queued)
            old_ws, old_sid, old_turn = held[0]
            send(old_ws, old_sid, "turn.cancel", turn_id=old_turn, reason="user_stop")
            interrupted(old_ws, old_sid, old_turn)
            send(ws, sid, "input.text", input_id="next", text=NEW)
            current = accepted(ws, sid, "next")
            assert closed[words[0]].wait(2)
            assert reviewing.wait(2), "The newly freed model slot did not reach review"
            assert not any(closed[word].is_set() for word in words[1:])
            assert calls == [(word, "generate") for word in words] + [(NEW, "generate"), (NEW, "review")]
            approve.set()
            assert receive(ws, sid, "reply.text")["turn_id"] == current
