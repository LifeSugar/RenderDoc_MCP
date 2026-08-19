from __future__ import annotations

import json
from collections.abc import Awaitable
from typing import Any

from mcp.server.fastmcp import FastMCP

from renderdoc_mcp.backends import create_backend
from renderdoc_mcp.config import Settings
from renderdoc_mcp.errors import RenderDocMCPError
from renderdoc_mcp.service import RenderDocService

DEFAULT_INSPECTION_SECTIONS = (
    "action",
    "pipeline",
    "shaders",
    "bindings",
    "render_targets",
    "validation_messages",
)


def _default_service() -> RenderDocService:
    settings = Settings.from_env()
    return RenderDocService(settings, create_backend(settings))


async def _result(operation: Awaitable[dict[str, object]]) -> dict[str, Any]:
    try:
        return {"ok": True, "data": await operation}
    except RenderDocMCPError as exc:
        return {"ok": False, "error": exc.to_dict()}
    except Exception as exc:
        return {
            "ok": False,
            "error": {
                "code": "INTERNAL_ERROR",
                "message": "Unexpected gateway error",
                "recoverable": False,
                "suggested_action": None,
                "details": {"exception_type": type(exc).__name__},
            },
        }


def create_server(service: RenderDocService | None = None) -> FastMCP:
    replay = service or _default_service()
    app = FastMCP(
        "renderdoc-mcp",
        instructions=(
            "Launch allow-listed programs under RenderDoc, open allow-listed .rdc captures, "
            "navigate actions by stable event ID, "
            "inspect pipeline and shader state, and page through complete vertex and constant "
            "buffer data for graphics-debugging tasks."
        ),
        json_response=True,
    )

    @app.tool()
    async def health() -> dict[str, Any]:
        """Check gateway limits and whether the configured replay backend is available."""
        return await _result(replay.health())

    @app.tool()
    async def launch_program(
        executable: str,
        arguments: list[str] | None = None,
        working_directory: str | None = None,
        hook_into_children: bool = False,
        api_validation: bool = False,
    ) -> dict[str, Any]:
        """Launch and inject an allow-listed .exe through qrenderdoc/RenderDoc."""
        return await _result(
            replay.launch_program(
                executable,
                arguments=arguments,
                raw_working_directory=working_directory,
                hook_into_children=hook_into_children,
                api_validation=api_validation,
            )
        )

    @app.tool()
    async def open_capture(path: str) -> dict[str, Any]:
        """Open one allow-listed .rdc file and return a stable capture_id."""
        return await _result(replay.open_capture(path))

    @app.tool()
    async def close_capture(capture_id: str) -> dict[str, Any]:
        """Close a capture session and release its replay resources."""
        return await _result(replay.close_capture(capture_id))

    @app.tool()
    async def get_capture_summary(capture_id: str) -> dict[str, Any]:
        """Return metadata and warnings for an open capture session."""
        return await _result(replay.get_capture_summary(capture_id))

    @app.tool()
    async def list_actions(
        capture_id: str,
        parent_event_id: int | None = None,
        flatten: bool = True,
        query: str | None = None,
        kind: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List capture actions with filtering and bounded cursor pagination."""
        return await _result(
            replay.list_actions(
                capture_id,
                parent_event_id=parent_event_id,
                flatten=flatten,
                query=query,
                kind=kind,
                cursor=cursor,
                limit=limit,
            )
        )

    @app.tool()
    async def get_event(capture_id: str, event_id: int) -> dict[str, Any]:
        """Get draw, dispatch, copy, marker, or present details for one event ID."""
        return await _result(replay.get_event(capture_id, event_id))

    @app.tool()
    async def inspect_event(
        capture_id: str,
        event_id: int,
        include: list[str] | None = None,
    ) -> dict[str, Any]:
        """Inspect selected pipeline sections for an event in one serialized replay call."""
        sections = tuple(include) if include is not None else DEFAULT_INSPECTION_SECTIONS
        return await _result(replay.inspect_event(capture_id, event_id, sections))

    @app.tool()
    async def get_pipeline_state(
        capture_id: str,
        event_id: int,
        section: str | None = None,
    ) -> dict[str, Any]:
        """Read common pipeline state or one API-specific top-level state section."""
        return await _result(
            replay.get_pipeline_state(capture_id, event_id, section=section)
        )

    @app.tool()
    async def get_shader(
        capture_id: str,
        event_id: int,
        stage: str,
        content: str = "reflection",
        source_file_index: int = 0,
        disassembly_target: str | None = None,
        cursor: str | None = None,
        length: int | None = None,
    ) -> dict[str, Any]:
        """Read a bound shader's reflection, disassembly, source, or raw bytes in pages."""
        return await _result(
            replay.get_shader(
                capture_id,
                event_id,
                stage,
                content=content,
                source_file_index=source_file_index,
                disassembly_target=disassembly_target,
                cursor=cursor,
                length=length,
            )
        )

    @app.tool()
    async def get_vertex_data(
        capture_id: str,
        event_id: int,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Page through every vertex/instance input and decoded attribute, including UVs."""
        return await _result(
            replay.get_vertex_data(
                capture_id,
                event_id,
                cursor=cursor,
                limit=limit,
            )
        )

    @app.tool()
    async def list_constant_buffers(
        capture_id: str,
        event_id: int,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List every shader-stage/block/array constant-buffer group with pagination."""
        return await _result(
            replay.list_constant_buffers(
                capture_id,
                event_id,
                cursor=cursor,
                limit=limit,
            )
        )

    @app.tool()
    async def get_constant_buffer(
        capture_id: str,
        event_id: int,
        stage: str,
        block_index: int,
        array_index: int = 0,
        raw_offset: int = 0,
        raw_length: int | None = None,
    ) -> dict[str, Any]:
        """Read decoded variables and a bounded raw-byte page for one constant-buffer group."""
        return await _result(
            replay.get_constant_buffer(
                capture_id,
                event_id,
                stage,
                block_index,
                array_index,
                raw_offset=raw_offset,
                raw_length=raw_length,
            )
        )

    @app.resource("renderdoc://capture/{capture_id}/summary")
    async def capture_summary(capture_id: str) -> str:
        """Read metadata for an open capture as a passive MCP resource."""
        result = await _result(replay.get_capture_summary(capture_id))
        return json.dumps(result, ensure_ascii=False, indent=2)

    return app


mcp = create_server()
