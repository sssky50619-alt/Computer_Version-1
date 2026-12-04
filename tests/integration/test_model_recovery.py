from io import BytesIO
import json
from time import monotonic

from test_app import app, bootstrap, connect, media, origin, ready, receive, send, shown

from conversation import deadline, service
from conversation.provider import ChatProvider


def test_websocket_recovers_after_refusal_without_publishing_unreviewed_content(app, origin, monkeypatch):
    offset = [0.0]
    monkeypatch.setattr(deadline, "monotonic", lambda: monotonic() + offset[0])
    calls = []
    answer = "你刚才说，走到门口才想到忘带资料。"

    def transport(request, *, timeout):
        stage = json.loads(request.data)["model"]
        calls.append(stage)
        if len(calls) == 1:
            raise ConnectionRefusedError()
        payload = ({"allow": True} if stage == "review" else {
            "intent": "listen", "sentences": [answer], "voice_style": "gentle", "memory_draft": None,
        })
        return BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]}).encode())

    provider = ChatProvider("http://127.0.0.1:8000/v1/chat/completions", "generate",
                            reviewer_model="review", transport=transport)
    service.configure(store=app.extensions["psyche_memory"], generator=provider.generate,
                      reviewer=provider.review)
    client = app.test_client()
    client.get("/")
    sid = bootstrap(client)
    with connect(client, origin) as ws:
        ready(ws, sid)
        receive(ws, sid, "turn.state")
        for _ in range(2):
            shown(ws, sid, receive(ws, sid, "reply.text"))
        assert receive(ws, sid, "turn.state")["state"] == "ready"

        def reply(index, text):
            input_id = f"input-{index}"
            send(ws, sid, "input.text", input_id=input_id, text=text)
            assert receive(ws, sid, "transcript")["input_id"] == input_id
            entered = receive(ws, sid, "turn.state")
            caption = receive(ws, sid, "reply.text")
            assert caption["turn_id"] == entered["turn_id"]
            shown(ws, sid, caption)
            assert receive(ws, sid, "turn.state")["state"] == "ready"
            return caption["text"]

        assert reply(1, "今天走得有点急。") == "我在听。"
        assert reply(2, "到了门口才发现没带资料。") == "我这次没接上，你可以接着说。"
        assert calls == ["generate"]

        offset[0] += 5.1
        assert reply(3, "刚才就是在门口才发现的。") == answer
        assert calls == ["generate", "generate", "review"]
