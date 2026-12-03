"""Optional TypeSafe shadow observer; imports and credentials are lazy.

Judgments are recorded evidence, never approval or routing authority.
"""

import json
import math
import os
import shlex
from collections.abc import Callable
from pathlib import Path

from architech_pipeline.runtime import parse_worker_output


def resolve_typesafe_api_key() -> str | None:
    """Reuse the dinner scout's credential source without sourcing shell code.

    Environment takes precedence. Only the named entry is consumed from the
    personal DeepSeek dotenv file; nothing is exported, logged, or checkpointed.
    """
    key = os.environ.get("TYPESAFE_API_KEY", "").strip()
    if key:
        return key
    try:
        path = Path.home() / ".dsh" / ".env"
        if path.stat().st_size > 65_536:
            return None
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None
    for line in lines:
        name, separator, value = line.strip().removeprefix("export ").partition("=")
        if not separator or name.strip() != "TYPESAFE_API_KEY":
            continue
        try:
            values = shlex.split(value, comments=True)
        except ValueError:
            continue
        if len(values) == 1 and values[0].strip():
            return values[0].strip()
    return None


class TypeSafeDecisionService:
    def __init__(self, evaluator: Callable[[dict], dict] | None = None, *, client=None):
        self.evaluator = evaluator
        self.client = client

    def evaluate(self, request: dict) -> dict:
        if not isinstance(request, dict):
            raise TypeError("Decision request must be a dictionary")
        isolated = json.loads(json.dumps(request, allow_nan=False))
        if self.evaluator is not None:
            result = self.evaluator(isolated)
            if not isinstance(result, dict):
                raise TypeError("TypeSafe evaluator must return a dictionary")
            return parse_worker_output(json.dumps(result, allow_nan=False))
        key = resolve_typesafe_api_key() if self.client is None else None
        if self.client is None and key is None:
            raise RuntimeError(
                "TypeSafe shadow mode requires TYPESAFE_API_KEY in the environment or ~/.dsh/.env"
            )
        try:
            from typesafe_sdk import Choice, Noul, Score, TypeSafeClient
        except ImportError as exc:
            raise RuntimeError(
                "Install optional typesafe-sdk to use the shadow provider"
            ) from exc
        specs = isolated.get("questions")
        if not isinstance(specs, dict) or not specs:
            raise ValueError("TypeSafe request requires nonempty questions")
        questions = {}
        for identifier, spec in specs.items():
            if not isinstance(spec, dict) or not isinstance(
                spec.get("instructions"), str
            ):
                raise TypeError("Each question requires instructions")
            kind = spec.get("kind")
            criteria = spec.get("criteria")
            if kind == "choice":
                if (
                    not isinstance(criteria, dict)
                    or not criteria
                    or not all(
                        isinstance(key, str) and isinstance(value, str)
                        for key, value in criteria.items()
                    )
                ):
                    raise ValueError("Choice requires label-to-definition criteria")
                questions[identifier] = Choice(
                    instructions=spec["instructions"], criteria=criteria
                )
            elif kind == "noul":
                questions[identifier] = Noul(instructions=spec["instructions"])
            elif kind == "score":
                if (
                    not isinstance(criteria, list)
                    or not criteria
                    or not all(isinstance(x, str) for x in criteria)
                ):
                    raise ValueError("Score requires ordered string criteria")
                questions[identifier] = Score(
                    instructions=spec["instructions"], criteria=criteria
                )
            else:
                raise ValueError(f"Unsupported TypeSafe question kind: {kind}")
        client = (
            self.client
            if self.client is not None
            else TypeSafeClient(api_key=key, timeout=30)
        )
        try:
            response = client.system_one(
                state=isolated.get("state", {}), questions=questions
            )
        finally:
            if self.client is None:
                client.close()
        records = {}
        for identifier, spec in specs.items():
            kind = spec["kind"]
            if kind == "noul":
                probability = response.nouls[identifier].noul
                self._probability(probability)
                record = {"kind": kind, "value": probability}
            else:
                answer = getattr(response, "choices" if kind == "choice" else "scores")[
                    identifier
                ]
                value = getattr(answer, "choice" if kind == "choice" else "score")
                probabilities = answer.probabilities
                confidence = answer.confidence
                self._probability(confidence)
                values = (
                    probabilities.values()
                    if isinstance(probabilities, dict)
                    else probabilities
                )
                values = list(values)
                for probability in values:
                    self._probability(probability)
                if not values or not math.isclose(sum(values), 1.0, abs_tol=0.01):
                    raise ValueError("Invalid TypeSafe probability distribution")
                if kind == "choice" and value not in spec["criteria"]:
                    raise ValueError("TypeSafe returned an unknown choice")
                record = {
                    "kind": kind,
                    "value": value,
                    "probabilities": probabilities,
                    "confidence": confidence,
                }
            records[identifier] = {**record, "question": spec}
        return parse_worker_output(
            json.dumps({"provider": "typesafe", "questions": records}, allow_nan=False)
        )

    @staticmethod
    def _probability(value):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not 0 <= value <= 1
        ):
            raise ValueError("TypeSafe returned an invalid probability")
