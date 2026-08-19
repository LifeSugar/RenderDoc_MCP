from __future__ import annotations

from pathlib import Path
from typing import Any

from renderdoc_mcp.errors import ErrorCode, RenderDocMCPError
from renderdoc_mcp.models import (
    ActionPage,
    BackendCapture,
    BackendHealth,
    EventDetails,
    InspectionResult,
)


class RenderDocReplayBackend:
    """Placeholder for the isolated native/Python RenderDoc replay worker.

    The gateway contract is deliberately complete while this adapter remains small.
    The next implementation step is to replace each method with NDJSON RPC to a
    version-pinned worker that owns CaptureFile and ReplayController instances.
    """

    async def health(self) -> BackendHealth:
        return BackendHealth(
            name="renderdoc",
            available=False,
            detail="The real RenderDoc replay worker has not been wired yet",
        )

    async def open_capture(self, path: Path) -> BackendCapture:
        raise self._unavailable()

    async def close_capture(self, handle: str) -> None:
        raise self._unavailable()

    async def list_actions(
        self,
        handle: str,
        *,
        parent_event_id: int | None,
        flatten: bool,
        query: str | None,
        kind: str | None,
        cursor: str | None,
        limit: int,
    ) -> ActionPage:
        raise self._unavailable()

    async def get_event(self, handle: str, event_id: int) -> EventDetails:
        raise self._unavailable()

    async def inspect_event(
        self,
        handle: str,
        event_id: int,
        include: tuple[str, ...],
    ) -> InspectionResult:
        raise self._unavailable()

    async def get_pipeline_state(
        self,
        handle: str,
        event_id: int,
        *,
        section: str | None,
    ) -> dict[str, Any]:
        raise self._unavailable()

    async def get_shader(
        self,
        handle: str,
        event_id: int,
        stage: str,
        *,
        content: str,
        source_file_index: int,
        disassembly_target: str | None,
        cursor: str | None,
        length: int,
    ) -> dict[str, Any]:
        raise self._unavailable()

    async def get_vertex_data(
        self,
        handle: str,
        event_id: int,
        *,
        cursor: str | None,
        limit: int,
        max_bytes: int,
    ) -> dict[str, Any]:
        raise self._unavailable()

    async def list_constant_buffers(
        self,
        handle: str,
        event_id: int,
        *,
        cursor: str | None,
        limit: int,
    ) -> dict[str, Any]:
        raise self._unavailable()

    async def get_constant_buffer(
        self,
        handle: str,
        event_id: int,
        stage: str,
        block_index: int,
        array_index: int,
        *,
        raw_offset: int,
        raw_length: int,
    ) -> dict[str, Any]:
        raise self._unavailable()

    @staticmethod
    def _unavailable() -> RenderDocMCPError:
        return RenderDocMCPError(
            ErrorCode.BACKEND_UNAVAILABLE,
            "The real RenderDoc replay worker is not implemented yet",
            recoverable=True,
            suggested_action="Set RENDERDOC_MCP_BACKEND=mock while developing the gateway",
        )
