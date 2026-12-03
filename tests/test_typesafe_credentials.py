"""Private shared credential resolution without shell execution or disclosure."""

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from architech_pipeline.typesafe_adapter import (
    TypeSafeDecisionService,
    resolve_typesafe_api_key,
)


@pytest.fixture
def credential_file(monkeypatch, tmp_path):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    directory = tmp_path / ".dsh"
    directory.mkdir()
    return directory / ".env"


@pytest.mark.parametrize(
    "line",
    [
        "TYPESAFE_API_KEY=synthetic-test-credential",
        'TYPESAFE_API_KEY="synthetic-test-credential"',
        "export TYPESAFE_API_KEY='synthetic-test-credential' # private",
        "  TYPESAFE_API_KEY = synthetic-test-credential # private",
    ],
)
def test_shared_dotenv_entry_is_resolved_without_export(credential_file, line):
    credential_file.write_text("OTHER_SETTING=unrelated\n" + line + "\n")
    assert resolve_typesafe_api_key() == "synthetic-test-credential"
    assert "TYPESAFE_API_KEY" not in os.environ
    assert "OTHER_SETTING" not in os.environ


def test_environment_takes_precedence(credential_file, monkeypatch):
    credential_file.write_text("TYPESAFE_API_KEY=file-value\n")
    monkeypatch.setenv("TYPESAFE_API_KEY", " environment-value ")
    assert resolve_typesafe_api_key() == "environment-value"


@pytest.mark.parametrize(
    "text",
    [
        "# TYPESAFE_API_KEY=comment",
        "TYPESAFE_API_KEY=",
        'TYPESAFE_API_KEY="unterminated',
        "TYPESAFE_API_KEY=two words",
        "x" * 65_537,
    ],
)
def test_absent_or_malformed_entry_returns_none(credential_file, text):
    credential_file.write_text(text)
    assert resolve_typesafe_api_key() is None


def test_dotenv_is_data_and_never_shell_code(credential_file, tmp_path):
    marker = tmp_path / "must-not-exist"
    credential_file.write_text(
        f"OTHER_SETTING=$(touch {marker})\nTYPESAFE_API_KEY='$(touch {marker})'\n"
    )
    assert resolve_typesafe_api_key() == f"$(touch {marker})"
    assert not marker.exists()


def test_sdk_receives_private_key_and_owned_client_is_closed(
    credential_file, monkeypatch, capsys
):
    credential_file.write_text("TYPESAFE_API_KEY=synthetic-test-credential\n")
    clients = []

    class Client:
        def __init__(self, **kwargs):
            assert kwargs == {"api_key": "synthetic-test-credential", "timeout": 30}
            self.closed = False
            clients.append(self)

        def system_one(self, *, state, questions):
            assert "synthetic-test-credential" not in str(state)
            return SimpleNamespace(nouls={"scope": SimpleNamespace(noul=0.1)})

        def close(self):
            self.closed = True

    monkeypatch.setitem(
        sys.modules,
        "typesafe_sdk",
        SimpleNamespace(
            Choice=lambda **x: x,
            Noul=lambda **x: x,
            Score=lambda **x: x,
            TypeSafeClient=Client,
        ),
    )
    result = TypeSafeDecisionService().evaluate(
        {
            "state": {"task": "example"},
            "questions": {"scope": {"kind": "noul", "instructions": "Scope changed?"}},
        }
    )
    assert clients[0].closed
    assert "synthetic-test-credential" not in str(result)
    captured = capsys.readouterr()
    assert "synthetic-test-credential" not in captured.out + captured.err


def test_owned_client_is_closed_when_provider_fails(credential_file, monkeypatch):
    credential_file.write_text("TYPESAFE_API_KEY=synthetic-test-credential\n")
    closed = []

    class Client:
        def __init__(self, **kwargs):
            pass

        def system_one(self, **kwargs):
            raise RuntimeError("Synthetic provider failure")

        def close(self):
            closed.append(True)

    monkeypatch.setitem(
        sys.modules,
        "typesafe_sdk",
        SimpleNamespace(
            Choice=lambda **x: x,
            Noul=lambda **x: x,
            Score=lambda **x: x,
            TypeSafeClient=Client,
        ),
    )
    with pytest.raises(RuntimeError, match="Synthetic provider failure"):
        TypeSafeDecisionService().evaluate(
            {"questions": {"scope": {"kind": "noul", "instructions": "Scope changed?"}}}
        )
    assert closed == [True]
