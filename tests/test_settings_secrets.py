"""Secrets never leak through settings repr or errors."""

import logging
import os

import pytest
from agents_common.settings import SettingsError

from agents_mindmap.settings import load_settings

CANARY = "CANARY-7f3c9a"

REQUIRED = {
    "MINDMAP_DATABASE_URL": "postgresql://u:p@db/mindmap",
    "MINDMAP_ORCHESTRATOR_URL": "http://agents-orchestrator-services:8002",
    "MINDMAP_ORCHESTRATOR_TOKEN": "orch-value",
    "MINDMAP_PUBLIC_BASE_URL": "https://lab.example.test/",
    "MINDMAP_RELAY_TOKEN": "relay-value",
}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith("MINDMAP_"):
            monkeypatch.delenv(key)


def set_env(monkeypatch, **extra):
    for key, value in {**REQUIRED, **extra}.items():
        monkeypatch.setenv(key, value)


def problems_of(monkeypatch, **extra) -> SettingsError:
    set_env(monkeypatch, **extra)
    with pytest.raises(SettingsError) as exc:
        load_settings()
    return exc.value


pytestmark = pytest.mark.critical


def test_settings_repr_hides_tokens(monkeypatch, caplog):
    set_env(
        monkeypatch,
        MINDMAP_RELAY_TOKEN=f"{CANARY}-relay",
        MINDMAP_ORCHESTRATOR_TOKEN=f"{CANARY}-orch",
        MINDMAP_DELEGATE_TOKENS=f"{CANARY}-d1,{CANARY}-d2",
        MINDMAP_TASKBOARD_URL="http://agents-taskboard-delegate:8003",
        MINDMAP_TASKBOARD_TOKEN=f"{CANARY}-tb",
        MINDMAP_DATABASE_URL=f"postgresql://u:{CANARY}@db/mindmap",
    )
    caplog.set_level(logging.DEBUG)
    s = load_settings()
    logging.getLogger("agents_mindmap.test").info("settings %r %s", s, s)
    assert CANARY not in repr(s)
    assert CANARY not in str(s)
    assert CANARY not in caplog.text
    assert s.relay_token.get_secret_value() == f"{CANARY}-relay"


def test_url_errors_do_not_echo_value(monkeypatch):
    err = problems_of(monkeypatch, MINDMAP_ORCHESTRATOR_URL=f"ftp://u:{CANARY}@host")
    assert set(err.problems) == {"MINDMAP_ORCHESTRATOR_URL"}
    assert CANARY not in str(err)
