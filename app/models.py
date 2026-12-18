"""Typed local records for executable app actions and validated semantic decisions."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


# Limit provider payloads to values that can be safely encoded as JSON.
JSONValue = None | bool | int | float | str | list["JSONValue"] | dict[str, "JSONValue"]


@dataclass(frozen=True, slots=True)
class ActionCandidate:
    """Bind a locally resolved operation and target to one concrete app effect."""

    id: str
    kind: str
    parameters: dict[str, JSONValue]
    description: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation for terminal output."""

        return asdict(self)


@dataclass
class Request:
    """What one spoken request asks for, rebuilt per request so nothing leaks into the next one."""

    commands: list = field(default_factory=list)  # explicit keyboard, menu and scroll commands, in spoken order
    agent_bundle: str | None = None
    field: Any = None  # parsed "type X in the Y field", and so on for title, result and number
    title: Any = None
    result: Any = None
    number: Any = None
    browser_click: Any = None
    named_click: bool = False
    numbering: bool = False
    commands_only: bool = False
    layout_index: int = 0
    local_prompt: str | None = None  # private text substituted at the native boundary, never sent to Jev


@dataclass(frozen=True, slots=True)
class JevDecision:
    """Stores validated semantic factors and any locally executable action."""

    selected_candidate: ActionCandidate | None
    semantic: dict[str, JSONValue]
    probabilities: dict[str, dict[str, float]]
    factor_confidences: dict[str, float]
    confidence: float
    model: str
    request_id: str | None
    input_tokens: int | None
    output_tokens: int | None
    latency_milliseconds: int
    probability_validation: dict[str, dict[str, JSONValue]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return the stable machine-readable decision payload."""

        candidate, semantic = self.selected_candidate.to_dict() if self.selected_candidate else None, self.semantic
        if candidate and candidate["kind"] == "PRESS_CONTROL":
            # Link URLs can carry login tokens; safety used them locally, saved reports don't need them.
            candidate["parameters"].pop("url", None)
            semantic = {**semantic, "target": {key: value for key, value in semantic["target"].items() if key != "url"}}
        return {
            "selected_candidate": candidate,
            "semantic": semantic,
            "probabilities": self.probabilities,
            "factor_confidences": self.factor_confidences,
            "probability_validation": self.probability_validation,
            "confidence": self.confidence,
            "model": self.model,
            "request_id": self.request_id,
            "usage": {
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
            },
            "latency_milliseconds": self.latency_milliseconds,
        }
