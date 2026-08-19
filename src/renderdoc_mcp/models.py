from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class BackendHealth:
    name: str
    available: bool
    version: str | None = None
    detail: str | None = None
    capabilities: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class BackendCapture:
    handle: str
    api: str
    frame_number: int
    machine: str | None = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LaunchResult:
    ident: int
    status: str
    message: str | None = None
    capture_path_template: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class Action:
    event_id: int
    name: str
    kind: str
    parent_event_id: int | None = None
    children_count: int = 0
    flags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ActionPage:
    items: tuple[Action, ...]
    next_cursor: str | None
    total: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": [item.to_dict() for item in self.items],
            "next_cursor": self.next_cursor,
            "total": self.total,
        }


@dataclass(frozen=True, slots=True)
class EventDetails:
    event_id: int
    action: Action
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "action": self.action.to_dict(),
            "details": self.details,
        }


@dataclass(frozen=True, slots=True)
class InspectionResult:
    event_id: int
    sections: dict[str, Any]
    observations: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    artifacts: tuple[dict[str, Any], ...] = ()
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "sections": self.sections,
            "observations": list(self.observations),
            "warnings": list(self.warnings),
            "artifacts": list(self.artifacts),
            "truncated": self.truncated,
        }


@dataclass(slots=True)
class CaptureSession:
    capture_id: str
    backend_handle: str
    path: str
    api: str
    frame_number: int
    machine: str | None
    warnings: tuple[str, ...] = ()

    def public_dict(self) -> dict[str, Any]:
        return {
            "capture_id": self.capture_id,
            "path": self.path,
            "api": self.api,
            "frame_number": self.frame_number,
            "machine": self.machine,
            "warnings": list(self.warnings),
        }
