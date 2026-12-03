"""Measure serialized Codex inputs and preserve oversized evidence out of band."""

import hashlib
import json
from pathlib import Path

import pytest

from architech_pipeline import legacy
from architech_pipeline.runtime import (
    CODEX_INLINE_INPUT_LIMIT,
    WorkerRuntime,
    input_size,
)

RPC_REJECTION = (
    "Error: turn/start: turn/start failed: Input exceeds the maximum length of 1048576 characters. "
    '(code -32602), data: {"input_error_code":"input_too_large","max_chars":1048576,"actual_chars":1078022}\n'
)


@pytest.mark.parametrize("text", ["x" * 1_078_022, '菜😀\n\\"' * 200_000])
def test_large_context_is_preserved_in_file_and_final_input_stays_bounded(
    tmp_path, text
):
    payload = {
        "errors": text,
        "prior_assessments": {
            "reviewer": {"blocking": True, "evidence": ["src/game/recipes.h:71"]}
        },
    }
    paths = []

    class Backend:
        def generate(self, root, system, prompt, *, writable):
            assert root == tmp_path and writable is False
            assert input_size(system, prompt) <= CODEX_INLINE_INPUT_LIMIT
            pointer = json.loads(prompt)
            path = Path(pointer["request_file"])
            paths.append(path)
            assert path.stat().st_mode & 0o777 == 0o600
            assert hashlib.sha256(path.read_bytes()).hexdigest() == pointer["sha256"]
            assert json.loads(path.read_text()) == {
                "role": "reviewer",
                "payload": payload,
            }
            return '{"passed":false,"findings":[]}'

    result = WorkerRuntime(tmp_path, codex_backend=Backend()).run(
        "reviewer", "Assess all evidence", payload
    )
    assert result["passed"] is False
    assert payload["errors"] == text
    assert paths and not paths[0].exists()


def test_small_unicode_request_is_compact_and_not_ascii_expanded(tmp_path):
    class Backend:
        def generate(self, root, system, prompt, *, writable):
            assert "菜" in prompt
            assert '"request_file"' not in prompt
            assert json.loads(prompt)["payload"] == {"task": "菜"}
            return "{}"

    WorkerRuntime(tmp_path, codex_backend=Backend()).run(
        "reviewer", "Assess", {"task": "菜"}
    )


def test_sidecar_is_removed_on_provider_failure(tmp_path):
    paths = []

    class Backend:
        def generate(self, root, system, prompt, *, writable):
            paths.append(Path(json.loads(prompt)["request_file"]))
            raise RuntimeError("Unknown provider outcome")

    with pytest.raises(RuntimeError, match="Unknown provider"):
        WorkerRuntime(tmp_path, codex_backend=Backend()).run(
            "reviewer", "Assess", {"errors": "x" * 1_078_022}
        )
    assert paths and not paths[0].exists()


def test_oversized_system_instructions_fail_before_dispatch(tmp_path):
    class Backend:
        def generate(self, *args, **kwargs):
            pytest.fail("An oversized request reached the backend")

    with pytest.raises(legacy.CodexInputRejected, match="no CLI call"):
        WorkerRuntime(tmp_path, codex_backend=Backend()).run(
            "reviewer", "x" * 1_078_022, {}
        )


@pytest.mark.parametrize("prompt", ["x" * 1_048_576, "😀" * 300_000])
def test_hard_preflight_counts_system_and_unicode_bytes(monkeypatch, tmp_path, prompt):
    monkeypatch.setattr(
        legacy,
        "run_process",
        lambda *a, **kw: pytest.fail("Preflight started a CLI process"),
    )
    with pytest.raises(legacy.CodexInputRejected, match="preflight"):
        legacy.CodexBackend().generate(tmp_path, "System", prompt, writable=False)


def test_specific_rpc_rejection_is_not_an_uncertain_outcome(monkeypatch, tmp_path):
    monkeypatch.setattr(
        legacy,
        "run_process",
        lambda *a, **kw: (
            1,
            "",
            "echoed input\n" + "x" * 1_078_022 + "\n" + RPC_REJECTION,
        ),
    )
    with pytest.raises(legacy.CodexInputRejected) as error:
        legacy.CodexBackend().generate(tmp_path, "System", "Request", writable=False)
    assert len(str(error.value)) < 200


@pytest.mark.parametrize(
    "message",
    [
        "network timeout",
        RPC_REJECTION.replace('"actual_chars":1078022', '"actual_chars":10'),
        RPC_REJECTION.replace('"input_too_large"', '"unknown"'),
    ],
)
def test_ambiguous_errors_cannot_claim_definite_nonacceptance(message):
    assert legacy.codex_input_rejection(message) is False


def test_generic_cli_error_does_not_echo_megabyte_input_into_state(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        legacy,
        "run_process",
        lambda *a, **kw: (
            1,
            "x" * 1_078_022,
            "input start\n" + "y" * 1_078_022 + "\nnetwork failed",
        ),
    )
    with pytest.raises(RuntimeError) as error:
        legacy.CodexBackend().generate(tmp_path, "System", "Request", writable=False)
    assert not isinstance(error.value, legacy.CodexInputRejected)
    assert len(str(error.value)) < 8500
    assert "network failed" in str(error.value)
