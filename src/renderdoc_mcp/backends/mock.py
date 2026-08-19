from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

from renderdoc_mcp.errors import ErrorCode, RenderDocMCPError
from renderdoc_mcp.models import (
    Action,
    ActionPage,
    BackendCapture,
    BackendHealth,
    EventDetails,
    InspectionResult,
    LaunchResult,
)


class MockReplayBackend:
    """Deterministic backend for gateway development and contract tests."""

    def __init__(self) -> None:
        self._captures: dict[str, Path] = {}
        self._actions = (
            Action(1, "Frame 0", "marker", None, 4, ("PushMarker",)),
            Action(2, "Clear render targets", "clear", 1, 0, ("Clear",)),
            Action(10, "GBuffer", "marker", 1, 2, ("PushMarker",)),
            Action(11, "DrawIndexed(2048)", "draw", 10, 0, ("Drawcall", "Indexed")),
            Action(12, "Dispatch(32, 32, 1)", "dispatch", 10, 0, ("Dispatch",)),
            Action(20, "Lighting", "marker", 1, 1, ("PushMarker",)),
            Action(21, "Draw fullscreen triangle", "draw", 20, 0, ("Drawcall",)),
            Action(30, "Present", "present", 1, 0, ("Present",)),
        )

    async def health(self) -> BackendHealth:
        return BackendHealth(
            name="mock",
            available=True,
            version="contract-v1",
            detail="Synthetic replay data; no RenderDoc installation is required",
            capabilities=(
                "launch_program",
                "open_capture",
                "close_capture",
                "list_actions",
                "get_event",
                "inspect_event",
                "get_pipeline_state",
                "get_shader",
                "get_vertex_data",
                "list_constant_buffers",
                "get_constant_buffer",
            ),
        )

    async def launch_program(
        self,
        executable: Path,
        *,
        working_directory: Path,
        command_line: str,
        hook_into_children: bool,
        api_validation: bool,
    ) -> LaunchResult:
        return LaunchResult(
            ident=12345,
            status="Succeeded",
            message="Mock backend did not start a real process",
            capture_path_template=str(working_directory / "mock_capture.rdc"),
        )

    async def open_capture(self, path: Path) -> BackendCapture:
        handle = f"mock_{uuid4().hex}"
        self._captures[handle] = path
        return BackendCapture(
            handle=handle,
            api="MockD3D12",
            frame_number=0,
            machine="mock-worker",
            warnings=("Mock backend is active; results are synthetic",),
        )

    async def close_capture(self, handle: str) -> None:
        self._require_capture(handle)
        del self._captures[handle]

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
        self._require_capture(handle)
        actions = list(self._actions)
        if not flatten:
            actions = [item for item in actions if item.parent_event_id == parent_event_id]
        if query:
            normalized_query = query.casefold()
            actions = [item for item in actions if normalized_query in item.name.casefold()]
        if kind:
            normalized_kind = kind.casefold()
            actions = [item for item in actions if item.kind.casefold() == normalized_kind]

        try:
            offset = int(cursor) if cursor is not None else 0
        except ValueError as exc:
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                "cursor must be an integer",
            ) from exc
        if offset < 0:
            raise RenderDocMCPError(ErrorCode.INVALID_ARGUMENT, "cursor must be non-negative")

        page = tuple(actions[offset : offset + limit])
        next_offset = offset + len(page)
        next_cursor = str(next_offset) if next_offset < len(actions) else None
        return ActionPage(page, next_cursor, len(actions))

    async def get_event(self, handle: str, event_id: int) -> EventDetails:
        self._require_capture(handle)
        action = self._find_action(event_id)
        details: dict[str, object] = {
            "flags": list(action.flags),
            "draw": None,
            "dispatch": None,
        }
        if event_id == 11:
            details["draw"] = {
                "indexed": True,
                "index_count": 2048,
                "instance_count": 1,
                "base_vertex": 0,
            }
        elif event_id == 12:
            details["dispatch"] = {"x": 32, "y": 32, "z": 1}
        elif event_id == 21:
            details["draw"] = {
                "indexed": False,
                "vertex_count": 3,
                "instance_count": 1,
            }
        return EventDetails(event_id, action, details)

    async def inspect_event(
        self,
        handle: str,
        event_id: int,
        include: tuple[str, ...],
    ) -> InspectionResult:
        event = await self.get_event(handle, event_id)
        available = {
            "action": event.to_dict(),
            "pipeline": {
                "api": "MockD3D12",
                "topology": "TriangleList",
                "viewport": {"x": 0, "y": 0, "width": 1920, "height": 1080},
                "depth_test": True,
                "blend_enabled": False,
            },
            "shaders": [
                {"stage": "vertex", "resource_id": "res_vs_1", "entry_point": "VSMain"},
                {"stage": "pixel", "resource_id": "res_ps_1", "entry_point": "PSMain"},
            ],
            "bindings": [
                {
                    "stage": "pixel",
                    "binding": 0,
                    "name": "AlbedoTexture",
                    "resource_id": "res_tex_1",
                }
            ],
            "render_targets": [
                {
                    "slot": 0,
                    "resource_id": "res_rt_1",
                    "format": "R8G8B8A8_UNORM",
                    "width": 1920,
                    "height": 1080,
                }
            ],
            "validation_messages": [],
        }
        unknown = sorted(set(include) - available.keys())
        if unknown:
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                "Unknown inspection section",
                details={"unknown": unknown, "available": sorted(available)},
            )

        sections = {name: available[name] for name in include}
        observations = (
            "A color target and depth test are active",
            "Mock data only; replace the backend before drawing conclusions",
        )
        return InspectionResult(event_id, sections, observations=observations)

    async def get_pipeline_state(
        self,
        handle: str,
        event_id: int,
        *,
        section: str | None,
    ) -> dict[str, Any]:
        await self.get_event(handle, event_id)
        common = {
            "topology": "TriangleList",
            "graphics_pipeline_object": "res_pipeline_1",
            "compute_pipeline_object": None,
            "viewports": [
                {
                    "x": 0.0,
                    "y": 0.0,
                    "width": 1920.0,
                    "height": 1080.0,
                    "min_depth": 0.0,
                    "max_depth": 1.0,
                    "enabled": True,
                }
            ],
            "scissors": [
                {"x": 0, "y": 0, "width": 1920, "height": 1080, "enabled": True}
            ],
            "shaders": [
                {
                    "stage": "vertex",
                    "resource_id": "res_vs_1",
                    "entry_point": "VSMain",
                },
                {
                    "stage": "pixel",
                    "resource_id": "res_ps_1",
                    "entry_point": "PSMain",
                },
            ],
        }
        api_sections = ("input_assembly", "rasterizer", "output_merger")
        api_specific = {
            "input_assembly": {"primitive_restart": False},
            "rasterizer": {"fill_mode": "Solid", "cull_mode": "Back"},
            "output_merger": {"depth_test": True, "depth_write": True},
        }
        if section is not None:
            if section not in api_specific:
                raise RenderDocMCPError(
                    ErrorCode.INVALID_ARGUMENT,
                    "Unknown pipeline state section",
                    details={"unknown": section, "available": list(api_sections)},
                )
            return {
                "event_id": event_id,
                "api": "MockD3D12",
                "section": section,
                "data": api_specific[section],
            }
        return {
            "event_id": event_id,
            "api": "MockD3D12",
            "section": None,
            "common": common,
            "api_specific_sections": list(api_sections),
        }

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
        await self.get_event(handle, event_id)
        normalized_stage = stage.casefold()
        shaders = {
            "vertex": ("res_vs_1", "VSMain", "DXIL"),
            "pixel": ("res_ps_1", "PSMain", "DXIL"),
        }
        if normalized_stage not in shaders:
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                "No shader is bound at the requested stage",
            )
        resource_id, entry_point, encoding = shaders[normalized_stage]
        sources = [("mock.hlsl", "float4 VSMain() : SV_Position { return 0; }\n")]
        reflection = {
            "resource_id": resource_id,
            "stage": normalized_stage,
            "entry_point": entry_point,
            "encoding": encoding,
            "input_signature": [
                {"semantic_idx_name": "POSITION", "var_type": "Float", "comp_count": 3},
                {"semantic_idx_name": "TEXCOORD0", "var_type": "Float", "comp_count": 2},
            ],
            "output_signature": [],
            "constant_blocks": [
                {"name": "SceneConstants", "byte_size": 80, "bind_array_size": 1}
            ],
            "source_files": [
                {"index": index, "filename": name, "character_count": len(text)}
                for index, (name, text) in enumerate(sources)
            ],
            "raw_byte_size": 8,
        }
        envelope: dict[str, Any] = {
            "event_id": event_id,
            "stage": normalized_stage,
            "resource_id": resource_id,
            "entry_point": entry_point,
            "encoding": encoding,
            "content": content,
            "available_content": ["reflection", "disassembly", "source", "raw"],
        }
        if content == "reflection":
            return {**envelope, "data": reflection, "next_cursor": None}

        offset = self._cursor_offset(cursor)
        if content == "raw":
            raw = b"DXILmock"
            page = raw[offset : offset + length]
            next_offset = offset + len(page)
            return {
                **envelope,
                "data": {"encoding": "hex", "value": page.hex()},
                "cursor": str(offset),
                "next_cursor": str(next_offset) if next_offset < len(raw) else None,
                "total": len(raw),
            }
        if content == "source":
            if source_file_index >= len(sources):
                raise RenderDocMCPError(
                    ErrorCode.INVALID_ARGUMENT,
                    "source_file_index is out of range",
                )
            filename, text = sources[source_file_index]
            envelope["source_file_index"] = source_file_index
            envelope["filename"] = filename
        else:
            text = "vs_5_0\nret\n" if normalized_stage == "vertex" else "ps_5_0\nret\n"
            envelope["disassembly_target"] = disassembly_target or "DXIL"
            envelope["disassembly_targets"] = ["DXIL"]
        page_text = text[offset : offset + length]
        next_offset = offset + len(page_text)
        return {
            **envelope,
            "data": page_text,
            "cursor": str(offset),
            "next_cursor": str(next_offset) if next_offset < len(text) else None,
            "total": len(text),
        }

    async def get_vertex_data(
        self,
        handle: str,
        event_id: int,
        *,
        cursor: str | None,
        limit: int,
        max_bytes: int,
    ) -> dict[str, Any]:
        await self.get_event(handle, event_id)
        vertices = (
            {"position": [-1.0, -1.0, 0.0], "texcoord0": [0.0, 1.0]},
            {"position": [1.0, -1.0, 0.0], "texcoord0": [1.0, 1.0]},
            {"position": [0.0, 1.0, 0.0], "texcoord0": [0.5, 0.0]},
        )
        offset = self._cursor_offset(cursor)
        page = vertices[offset : offset + limit]
        items = [
            {
                "record": offset + index,
                "draw_index": offset + index,
                "vertex_index": offset + index,
                "instance": 0,
                "attributes": value,
                "raw_attributes": {
                    "position": {"raw_hex": "000000000000000000000000"},
                    "texcoord0": {"raw_hex": "0000000000000000"},
                },
            }
            for index, value in enumerate(page)
        ]
        next_offset = offset + len(items)
        return {
            "event_id": event_id,
            "attributes": [
                {"name": "position", "format": "R32G32B32_FLOAT", "used": True},
                {"name": "texcoord0", "format": "R32G32_FLOAT", "used": True},
            ],
            "uv_attributes": ["texcoord0"],
            "items": items,
            "cursor": str(offset),
            "next_cursor": str(next_offset) if next_offset < len(vertices) else None,
            "total": len(vertices),
            "page_byte_count": min(len(items) * 20, max_bytes),
        }

    async def list_constant_buffers(
        self,
        handle: str,
        event_id: int,
        *,
        cursor: str | None,
        limit: int,
    ) -> dict[str, Any]:
        await self.get_event(handle, event_id)
        groups = (
            {
                "stage": "vertex",
                "block_index": 0,
                "array_index": 0,
                "name": "SceneConstants",
                "byte_size": 80,
                "resource_id": "res_cb_1",
            },
            {
                "stage": "pixel",
                "block_index": 0,
                "array_index": 0,
                "name": "MaterialConstants",
                "byte_size": 16,
                "resource_id": "res_cb_2",
            },
        )
        offset = self._cursor_offset(cursor)
        page = groups[offset : offset + limit]
        next_offset = offset + len(page)
        return {
            "event_id": event_id,
            "items": list(page),
            "cursor": str(offset),
            "next_cursor": str(next_offset) if next_offset < len(groups) else None,
            "total": len(groups),
        }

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
        await self.get_event(handle, event_id)
        if stage.casefold() != "vertex" or block_index != 0 or array_index != 0:
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                "Unknown mock constant buffer group",
            )
        raw = bytes(range(80))
        page = raw[raw_offset : raw_offset + raw_length]
        next_offset = raw_offset + len(page)
        return {
            "event_id": event_id,
            "stage": "vertex",
            "block_index": 0,
            "array_index": 0,
            "name": "SceneConstants",
            "byte_size": len(raw),
            "resource_id": "res_cb_1",
            "variables": [
                {
                    "name": "ViewProjection",
                    "type": "Float",
                    "rows": 4,
                    "columns": 4,
                    "value": [1.0, 0.0, 0.0, 0.0] * 4,
                    "members": [],
                },
                {
                    "name": "CameraPosition",
                    "type": "Float",
                    "rows": 1,
                    "columns": 4,
                    "value": [0.0, 1.0, 2.0, 1.0],
                    "members": [],
                },
            ],
            "raw": {
                "available": True,
                "encoding": "hex",
                "offset": raw_offset,
                "byte_length": len(page),
                "total_bytes": len(raw),
                "value": page.hex(),
                "next_offset": next_offset if next_offset < len(raw) else None,
            },
        }

    @staticmethod
    def _cursor_offset(cursor: str | None) -> int:
        try:
            offset = int(cursor) if cursor is not None else 0
        except ValueError as exc:
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                "cursor must be an integer",
            ) from exc
        if offset < 0:
            raise RenderDocMCPError(ErrorCode.INVALID_ARGUMENT, "cursor must be non-negative")
        return offset

    def _require_capture(self, handle: str) -> Path:
        try:
            return self._captures[handle]
        except KeyError as exc:
            raise RenderDocMCPError(
                ErrorCode.SESSION_NOT_FOUND,
                "Replay worker no longer owns this capture",
            ) from exc

    def _find_action(self, event_id: int) -> Action:
        for action in self._actions:
            if action.event_id == event_id:
                return action
        raise RenderDocMCPError(
            ErrorCode.EVENT_NOT_FOUND,
            f"Event {event_id} does not exist in this capture",
            recoverable=True,
        )
