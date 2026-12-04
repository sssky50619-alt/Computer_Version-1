from itertools import count

from app.transport import SessionRegistry
from conversation import service

from test_app import app, bootstrap, connect, media, origin, ready, receive, send, shown
from test_continuous_speech import VOICED, audio
from test_crisis_voice_turn import scripted_voice


ARCHIVE = "/api/conversation-archive"


def enter(client, ws, sid):
    ready(ws, sid)
    assert receive(ws, sid, "turn.state")["reason"] == "greeting"
    lines = [receive(ws, sid, "reply.text") for _ in range(2)]
    for line in lines:
        shown(ws, sid, line)
    assert receive(ws, sid, "turn.state")["state"] == "ready"
    return lines


def submit(ws, sid, input_id, text):
    send(ws, sid, "input.text", input_id=input_id, text=text)
    assert receive(ws, sid, "transcript")["is_final"]
    receive(ws, sid, "turn.state")


def test_no_auto_crisis_cards_until_approved(app, media, origin):
    assert not service.crisis_text_approved()
    scripted_voice(media, {1: "我现在想自杀。"})
    client = app.test_client()
    client.get("/")
    sid = bootstrap(client)
    with connect(client, origin) as ws:
        enter(client, ws, sid)
        audio(ws, sid, count(), VOICED, 4)
        assert receive(ws, sid, "transcript")["is_final"] is False
        assert ws.receive(timeout=0.15) is None
        submit(ws, sid, "confirmed", "我现在想自杀。")
        for _ in range(2):
            shown(ws, sid, receive(ws, sid, "reply.text"))
        assert receive(ws, sid, "turn.state")["state"] == "ready"
    with connect(client, origin) as ws:
        ready(ws, sid)
        assert receive(ws, sid, "turn.state")["reason"] == "reconnected"
        assert ws.receive(timeout=0.15) is None


def test_opt_in_serializes_formal_turns_and_closes_under_correct_identity(app, origin):
    client = app.test_client()
    client.get("/")
    stranger = app.test_client()
    stranger.get("/")
    headers = {"Origin": "http://localhost"}
    assert client.get(ARCHIVE).json == {"enabled": False, "items": []}
    assert client.post(ARCHIVE, json={"enabled": True}, headers=headers).status_code == 200
    sid = bootstrap(client, "first")
    with connect(client, origin) as ws:
        enter(client, ws, sid)
        submit(ws, sid, "goal", "我的目标是每天写一页笔记。")
        line = receive(ws, sid, "reply.text")
        shown(ws, sid, line)
        assert receive(ws, sid, "turn.state")["state"] == "ready"
        audit = client.get(f"/api/conversation-decisions/{sid}").json["items"]
        assert audit[-1]["sentences"][0]["available_evidence"][0]["type"] == "user_turn"
        assert "我的目标" not in str(audit)
        assert stranger.post(f"{ARCHIVE}/{sid}/end", headers=headers).status_code == 404
        assert client.post(f"{ARCHIVE}/{sid}/end", headers=headers).status_code == 204
    export = client.get(f"{ARCHIVE}/{sid}").json
    assert export["closed_at"] is not None
    assert export["turns"][0]["text"] == "我的目标是每天写一页笔记。"
    assert export["turns"][0]["sentences"][0]["text"] == line["text"]
    assert stranger.get(f"{ARCHIVE}/{sid}").status_code == 404
    later = bootstrap(client, "next day")
    with connect(client, origin) as ws:
        assert "每天写一页笔记" in enter(client, ws, later)[1]["text"]
    assert client.post(f"{ARCHIVE}/{later}/end", headers=headers).status_code == 204
    third = bootstrap(client, "third visit")
    with connect(client, origin) as ws:
        assert "每天写一页笔记" in enter(client, ws, third)[1]["text"]
    assert client.post(ARCHIVE, json={"enabled": False}, headers=headers).status_code == 200
    assert client.get(ARCHIVE).json == {"enabled": False, "items": []}
    assert client.post(f"{ARCHIVE}/{later}/end", headers=headers).status_code == 204
    assert client.post(f"{ARCHIVE}/{later}/end", headers=headers).status_code == 204
    assert stranger.post(f"{ARCHIVE}/{later}/end", headers=headers).status_code == 404


def test_new_visit_finalizes_a_detached_archive_if_pagehide_was_lost(app):
    store = app.extensions["psyche_memory"]
    store.set_archive_consent("u", True)
    registry = SessionRegistry()
    previous = registry.bootstrap("u", "first-page")
    previous.archive_started = store.start_archive_session("u", previous.id)
    assert store.archive_turn("u", previous.id, "R1", "我的目标是练习汇报。")
    assert registry.bootstrap("u", "first-page") is previous
    assert store.export_archive("u", previous.id)["closed_at"] is None
    assert registry.bootstrap("another-user", "new-page") is not previous
    assert store.export_archive("u", previous.id)["closed_at"] is None
    assert registry.bootstrap("u", "second-page") is not previous
    completed = store.export_archive("u", previous.id)
    assert completed["closed_at"] is not None
    assert completed["summary"][0]["fields"]["goals"]["turn_id"] == "R1"
