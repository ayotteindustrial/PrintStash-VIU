"""Student RFID registration without hardware or a live backend."""
import importlib.util
import json
from types import SimpleNamespace

import pytest

from tests.paths import REPO_ROOT


@pytest.fixture
def registration():
    path = REPO_ROOT / "scripts" / "viu" / "register_rfid.py"
    spec = importlib.util.spec_from_file_location("register_rfid", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def registry():
    return {"00123": "Smith, John", "00456": "Jones, Sarah"}


def interact(monkeypatch, registration, tmp_path, registry, answers, scanned, initial):
    path = tmp_path / "rfid-users.json"
    path.write_text(json.dumps(initial))
    responses = iter(answers)
    monkeypatch.setattr("builtins.input", lambda _: next(responses))
    monkeypatch.setattr(registration, "scan", lambda: scanned)
    registration.registration_loop(SimpleNamespace(mapping=path), registry)
    return json.loads(path.read_text())


class TestRegistrationLoop:
    def test_preserves_leading_zeroes(self, monkeypatch, registration, tmp_path, registry):
        card = registration.digest_uid(123)
        result = interact(monkeypatch, registration, tmp_path, registry,
                          ["00123", "r", "y", ""], card, {})
        assert result == {card: "00123"}


    def test_duplicate_card_is_rejected(self, monkeypatch, registration, tmp_path, registry):
        card = registration.digest_uid(123)
        result = interact(monkeypatch, registration, tmp_path, registry,
                          ["00456", "r", ""], card, {card: "00123"})
        assert result == {card: "00123"}


    def test_replacement_removes_old_card(self, monkeypatch, registration, tmp_path, registry):
        old = registration.digest_uid(123)
        new = registration.digest_uid(456)
        result = interact(monkeypatch, registration, tmp_path, registry,
                          ["00123", "r", "y", ""], new, {old: "00123"})
        assert result == {new: "00123"}


    def test_revocation(self, monkeypatch, registration, tmp_path, registry):
        card = registration.digest_uid(123)
        result = interact(monkeypatch, registration, tmp_path, registry,
                          ["00123", "v", "y", ""], None, {card: "00123"})
        assert result == {}


    def test_cancel_leaves_mapping_unchanged(self, monkeypatch, registration, tmp_path, registry):
        card = registration.digest_uid(123)
        result = interact(monkeypatch, registration, tmp_path, registry,
                          ["00123", "r", "n", ""], card, {})
        assert result == {}



class TestSuspendedReader:
    def test_reader_restarts_after_exception(self, monkeypatch, registration):
        calls = []
        def run(args, **kwargs):
            calls.append(args[1])
            return SimpleNamespace(returncode=0)
        monkeypatch.setattr(registration.subprocess, "run", run)
        with pytest.raises(RuntimeError), registration.suspended_reader():
            raise RuntimeError("registration interrupted")
        assert calls == ["is-active", "stop", "start"]
