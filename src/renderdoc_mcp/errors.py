from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    CAPTURE_NOT_FOUND = "CAPTURE_NOT_FOUND"
    CAPTURE_NOT_ALLOWED = "CAPTURE_NOT_ALLOWED"
    CAPTURE_INVALID = "CAPTURE_INVALID"
    CAPTURE_TOO_LARGE = "CAPTURE_TOO_LARGE"
    SESSION_LIMIT_REACHED = "SESSION_LIMIT_REACHED"
    SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
    EVENT_NOT_FOUND = "EVENT_NOT_FOUND"
    BACKEND_UNAVAILABLE = "BACKEND_UNAVAILABLE"
    BRIDGE_PROTOCOL_ERROR = "BRIDGE_PROTOCOL_ERROR"
    AUTH_FAILED = "AUTH_FAILED"
    CAPTURE_LOAD_TIMEOUT = "CAPTURE_LOAD_TIMEOUT"
    EXECUTABLE_NOT_FOUND = "EXECUTABLE_NOT_FOUND"
    EXECUTABLE_NOT_ALLOWED = "EXECUTABLE_NOT_ALLOWED"
    EXECUTABLE_INVALID = "EXECUTABLE_INVALID"
    LAUNCH_FAILED = "LAUNCH_FAILED"
    REPLAY_FAILED = "REPLAY_FAILED"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    INTERNAL_ERROR = "INTERNAL_ERROR"


@dataclass(slots=True)
class RenderDocMCPError(Exception):
    code: ErrorCode
    message: str
    recoverable: bool = False
    suggested_action: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "recoverable": self.recoverable,
            "suggested_action": self.suggested_action,
            "details": self.details,
        }
