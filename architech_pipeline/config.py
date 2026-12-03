"""Strict, separately versioned orchestration settings (not verification settings)."""

import tomllib
from dataclasses import asdict, dataclass, fields
from pathlib import Path


@dataclass(frozen=True)
class WorkflowConfig:
    profile: str = "review"
    decision_mode: str = "off"
    concurrency: int = 2
    critique_rounds: int = 2
    critique_mode: str = "lean"
    planning_call_limit: int = 20
    diagnosis_call_limit: int = 8
    max_repairs: int = 3
    per_call_timeout: int = 900
    max_task_paths: int = 12
    max_task_response_bytes: int = 48000

    def __post_init__(self):
        if self.profile not in {"compat", "simple", "review"}:
            raise ValueError("workflow.profile must be compat, simple, or review")
        if self.decision_mode not in {"off", "shadow"}:
            raise ValueError(
                "workflow.decision_mode must be off or shadow; active requires evaluated policy"
            )
        if self.critique_mode not in {"full", "lean"}:
            raise ValueError("workflow.critique_mode must be full or lean")
        limits = {
            "max_task_paths": (1, 1000),
            "max_task_response_bytes": (1000, 1000000),
            "concurrency": (1, 2),
            "critique_rounds": (0, 2),
            "planning_call_limit": (1, 1000),
            "diagnosis_call_limit": (1, 1000),
            "max_repairs": (0, 100),
            "per_call_timeout": (1, 86400),
        }
        for name, (minimum, maximum) in limits.items():
            value = getattr(self, name)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(
                    f"workflow.{name} must be an integer in [{minimum}, {maximum}]"
                )

    def to_dict(self) -> dict:
        return asdict(self)


def load_workflow(root: Path, profile_override: str | None = None) -> WorkflowConfig:
    path = Path(root) / ".architech-pipeline.toml"
    document = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    unknown = set(document) - {"schema_version", "workflow"}
    if unknown:
        raise ValueError(f"Unknown workflow configuration sections: {sorted(unknown)}")
    version = document.get("schema_version", 1)
    if type(version) is not int or version != 1:
        raise ValueError("Unsupported workflow schema_version; expected 1")
    settings = document.get("workflow", {})
    if not isinstance(settings, dict):
        raise TypeError("workflow must be a TOML table")
    unknown = set(settings) - {field.name for field in fields(WorkflowConfig)}
    if unknown:
        raise ValueError(f"Unknown workflow settings: {sorted(unknown)}")
    if profile_override is not None:
        settings = {**settings, "profile": profile_override}
    return WorkflowConfig(**settings)
