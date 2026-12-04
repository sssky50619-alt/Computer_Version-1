import os
import sys
from types import SimpleNamespace

from flask import Flask
import pytest

from app.media import Media
from conversation import service
from conversation.provider import ChatProvider
from tools import run_local_demo


@pytest.fixture
def launch(monkeypatch, tmp_path):
    apps = []
    monkeypatch.setenv("PSYCHE_SECRET_KEY", "test-only")
    monkeypatch.setenv("PSYCHE_MEMORY_DB", str(tmp_path / "memory.sqlite"))
    monkeypatch.delenv("PSYCHE_PORT", raising=False)
    monkeypatch.setattr(run_local_demo, "choose_port", lambda *_: 8421)
    monkeypatch.setattr(Flask, "run", lambda app, **_: apps.append(app))

    def start(*flags):
        monkeypatch.setattr(sys, "argv", ["start-psyche.py", "--no-open", *flags])
        run_local_demo.main()
        assert len(apps) == 1
        return apps[0]

    yield start
    for app in apps:
        app.extensions["psyche_memory"].close()
    service.configure()


def test_no_creds_uses_only_builtin_dialogue_and_disables_media(launch, monkeypatch, capsys):
    for name, value in {
        "PSYCHE_CREDS": "not-a-real-credential-file.csv",
        "LLM_BASE_URL": "https://never-contact.example",
        "LLM_MODEL": "inherited-model",
        "LLM_API_KEY": "fake-test-credential",
        "CONVERSATION_ENDPOINT": "https://never-contact.example/chat/completions",
        "CONVERSATION_MODEL": "legacy-inherited-model",
        "DASHSCOPE_API_KEY": "fake-test-credential",
        "DASHSCOPE_API_HOST": "https://never-contact.example",
        "VOICE_ASR_BACKEND": "funasr",
    }.items():
        monkeypatch.setenv(name, value)

    def unexpected(*_):
        pytest.fail("Offline start consulted inherited provider or media configuration")

    monkeypatch.setattr(run_local_demo, "discover_creds", unexpected)
    monkeypatch.setattr(run_local_demo, "configure", unexpected)
    monkeypatch.setattr(ChatProvider, "from_environment", unexpected)
    monkeypatch.setattr(Media, "from_environment", unexpected)
    app = launch("--no-creds")
    assert app.config["DIALOGUE_PROVIDER"] is False
    client = app.test_client()
    assert client.get("/integration").status_code == 200
    flags = client.get("/api/session/bootstrap", headers={"X-Page-ID": "offline-launch"}).json["features"]
    assert flags["asr"] is False and flags["tts"] is False
    assert flags["vision"] is True
    output = capsys.readouterr().out
    assert "内置回复" in output
    assert "fake-test-credential" not in output


def test_normal_start_keeps_environment_adapters_without_a_csv(launch, monkeypatch):
    checks = []
    monkeypatch.setattr(run_local_demo, "discover_creds", lambda _: None)
    # Register the original state even when the variable was absent. The
    # launcher chooses a default with os.environ.setdefault during the test.
    monkeypatch.setenv("VOICE_ASR_BACKEND", "test-placeholder")
    monkeypatch.delenv("VOICE_ASR_BACKEND")

    def model():
        checks.append("model")
        return SimpleNamespace(generate=lambda _: None, review=lambda *_: False)

    def media(_):
        checks.append(os.environ.get("VOICE_ASR_BACKEND"))
        return Media()

    monkeypatch.setattr(ChatProvider, "from_environment", model)
    monkeypatch.setattr(Media, "from_environment", media)
    launch()
    assert checks == ["model", "funasr"]
