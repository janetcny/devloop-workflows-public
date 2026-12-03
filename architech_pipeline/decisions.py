"""Bounded advisory decisions; model output never grants execution authority."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Protocol

ROUTES = frozenset(
    {
        "implement",
        "repair_implementation",
        "improve_tests",
        "investigate",
        "request_environment_action",
        "request_developer_input",
        "revise_plan",
        "proceed_manual",
        "proceed_publication",
        "complete",
        "stop",
    }
)


def input_hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode()
    ).hexdigest()


class DecisionService(Protocol):
    def evaluate(self, request: dict) -> dict: ...


def validate_decision(value: dict) -> dict:
    if not isinstance(value, dict) or value.get("route") not in ROUTES:
        raise ValueError("Decision must select a permitted route")
    for key in ("confidence", "probability"):
        if key in value:
            probability = value[key]
            if (
                isinstance(probability, bool)
                or not isinstance(probability, (float, int))
                or not math.isfinite(probability)
                or not 0 <= probability <= 1
            ):
                raise ValueError(f"{key} must be a finite probability")
    if "probabilities" in value:
        probabilities = value["probabilities"]
        if not isinstance(probabilities, dict) or not probabilities:
            raise ValueError("probabilities must be a nonempty route distribution")
        for route, probability in probabilities.items():
            validate_decision({"route": route, "probability": probability})
        if not math.isclose(sum(probabilities.values()), 1.0, abs_tol=1e-6):
            raise ValueError("Route probabilities must sum to one")
    return dict(value)


class OffDecisionService:
    def evaluate(self, request: dict) -> dict:
        return {"route": request["deterministic_route"], "source": "off"}


class DeterministicDecisionService(OffDecisionService):
    pass


class FakeDecisionService:
    def __init__(self, response: dict):
        self.response = response
        self.requests: list[dict] = []

    def evaluate(self, request: dict) -> dict:
        self.requests.append(request)
        return dict(self.response)


class AdvisoryDecisionService:
    """Record reproducible advisory observations without executing a provider SDK."""

    def __init__(
        self,
        delegate: DecisionService,
        *,
        model_version="unspecified",
        question_version="routing-v1",
    ):
        self.delegate = delegate
        self.model_version = model_version
        self.question_version = question_version
        self.observations: list[dict] = []

    def evaluate(self, request: dict) -> dict:
        record = {
            "input_hash": input_hash(request),
            "model_version": self.model_version,
            "question_version": self.question_version,
        }
        try:
            result = validate_decision(self.delegate.evaluate(request))
            record["result"] = result
        except Exception as exc:
            record["error"] = f"{type(exc).__name__}: {exc}"
            self.observations.append(record)
            raise
        self.observations.append(record)
        return {**result, "observation": record}


class TypeSafeRoutingObserver:
    """Translate routing facts to finite TypeSafe judgments, solely for shadow use."""

    def __init__(
        self,
        service=None,
        *,
        model_version="provider-default",
        question_version="devloop-routing-v1",
    ):
        self.service = service
        self.model_version = model_version
        self.question_version = question_version

    def evaluate(self, request: dict) -> dict:
        if self.service is None:
            from .typesafe_adapter import TypeSafeDecisionService

            self.service = TypeSafeDecisionService()
        questions = {
            "route": {
                "kind": "choice",
                "instructions": (
                    "Recommend the next development action from the supplied evidence. "
                    "Approval, budgets, freshness, and publication permissions are hard gates. "
                    "This is an advisory judgment; uncertainty requires investigation."
                ),
                "criteria": {
                    "implement": "An approved unblocked work item remains to implement.",
                    "repair_implementation": "Evidence identifies an implementation defect.",
                    "improve_tests": "Tests or acceptance coverage are inadequate.",
                    "investigate": "Evidence is missing, stale, ambiguous, or contradictory.",
                    "request_environment_action": "An environment dependency blocks progress.",
                    "request_developer_input": "Developer clarification or approval is required.",
                    "revise_plan": "The proposed change exceeds approved scope or alters design.",
                    "proceed_manual": "Automated gates passed; human observations remain.",
                    "proceed_publication": "All gates passed and publication is authorized.",
                    "complete": "All required work, checks, reviews, and actions are complete.",
                    "stop": "Cancellation or an exhausted hard budget requires stopping.",
                },
            },
            "scope_changed": {
                "kind": "noul",
                "instructions": "Does this evidence indicate a change outside the approved scope?",
            },
            "insufficient_evidence": {
                "kind": "noul",
                "instructions": "Is the available evidence insufficient to justify the next action?",
            },
        }
        provider_request = {
            "questions": questions,
            "state": request,
            "question_version": self.question_version,
        }
        raw = self.service.evaluate(provider_request)
        if not isinstance(raw, dict) or not isinstance(raw.get("questions"), dict):
            raise TypeError("TypeSafe response requires normalized question records")
        records = raw["questions"]
        route_record = records.get("route", {})
        result = {
            "route": route_record.get("value"),
            "provider": raw.get("provider", "typesafe"),
            "model_version": self.model_version,
            "question_version": self.question_version,
            "input_hash": input_hash(provider_request),
            "raw": raw,
        }
        if "confidence" in route_record:
            result["confidence"] = route_record["confidence"]
        if "probabilities" in route_record:
            probabilities = route_record["probabilities"]
            if not isinstance(probabilities, dict):
                raise ValueError(
                    "Routing Choice probabilities must map routes to probabilities"
                )
            result["probabilities"] = probabilities
        for identifier in ("scope_changed", "insufficient_evidence"):
            value = records.get(identifier, {}).get("value")
            validate_decision({"route": result["route"], "probability": value})
            result[identifier] = value
        return validate_decision(result)
