from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from renderdoc_mcp.config import Settings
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

MAX_RESPONSE_BYTES = 16 * 1024 * 1024
POLL_INTERVAL_SECONDS = 0.02


class BridgeRemoteError(Exception):
    def __init__(self, error: dict[str, Any]) -> None:
        self.error = error
        super().__init__(str(error.get("message", "qrenderdoc bridge error")))


class BridgeProtocolError(Exception):
    pass


class BridgeClient:
    def __init__(self, spool_dir: Path, token: str, timeout_seconds: int) -> None:
        self.spool_dir = spool_dir
        self.token = token
        self.timeout_seconds = timeout_seconds

    async def call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        timeout = self.timeout_seconds if timeout_seconds is None else timeout_seconds
        return await asyncio.to_thread(self._call_blocking, method, params, timeout)

    def _call_blocking(
        self,
        method: str,
        params: dict[str, Any],
        timeout_seconds: float,
    ) -> dict[str, Any]:
        request_id = f"req_{uuid4().hex}"
        request = {
            "id": request_id,
            "token": self.token,
            "method": method,
            "params": params,
        }
        wire = json.dumps(request, separators=(",", ":")).encode("utf-8")
        self.spool_dir.mkdir(parents=True, exist_ok=True)
        request_path = self.spool_dir / f"{request_id}.request"
        response_path = self.spool_dir / f"{request_id}.response"
        temporary_path = self.spool_dir / f"{request_id}.request.tmp-{os.getpid()}"

        try:
            temporary_path.write_bytes(wire)
            temporary_path.replace(request_path)
            deadline = time.monotonic() + timeout_seconds
            while not response_path.is_file():
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"qrenderdoc bridge did not respond within {timeout_seconds:g} seconds"
                    )
                time.sleep(POLL_INTERVAL_SECONDS)
            if response_path.stat().st_size > MAX_RESPONSE_BYTES:
                raise BridgeProtocolError("qrenderdoc bridge response exceeds 16 MiB")
            response_bytes = response_path.read_bytes()
        finally:
            request_path.unlink(missing_ok=True)
            response_path.unlink(missing_ok=True)
            temporary_path.unlink(missing_ok=True)

        try:
            response = json.loads(response_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BridgeProtocolError("qrenderdoc bridge returned invalid JSON") from exc
        if not isinstance(response, dict) or response.get("id") != request_id:
            raise BridgeProtocolError("qrenderdoc bridge returned a mismatched response")
        if not response.get("ok"):
            error = response.get("error")
            if not isinstance(error, dict):
                raise BridgeProtocolError("qrenderdoc bridge returned an invalid error")
            raise BridgeRemoteError(error)
        result = response.get("result")
        if not isinstance(result, dict):
            raise BridgeProtocolError("qrenderdoc bridge result must be an object")
        return result


class QRenderDocBridgeBackend:
    """Replay backend connected to a qrenderdoc Python UI extension."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.client = BridgeClient(
            settings.bridge_spool_dir,
            settings.bridge_token,
            settings.bridge_timeout_seconds,
        )

    async def health(self) -> BackendHealth:
        if not self.settings.bridge_token:
            return BackendHealth(
                name="qrenderdoc",
                available=False,
                detail="Bridge token is missing; run the bridge installer",
            )
        try:
            status = await self.client.call("health", {}, timeout_seconds=2.0)
        except (OSError, TimeoutError, BridgeProtocolError, BridgeRemoteError) as exc:
            qrenderdoc_path = self._qrenderdoc_path()
            detail = f"No response from qrenderdoc bridge spool at {self.client.spool_dir}"
            if qrenderdoc_path:
                detail += f"; start {qrenderdoc_path} and load the RenderDoc MCP Bridge extension"
            detail += f" ({type(exc).__name__})"
            return BackendHealth(name="qrenderdoc", available=False, detail=detail)

        capture_note = (
            f"capture loaded: {status.get('capture_path')}"
            if status.get("capture_loaded")
            else "no capture loaded"
        )
        return BackendHealth(
            name="qrenderdoc",
            available=True,
            version=str(status.get("renderdoc_version") or status.get("bridge_version")),
            detail=f"qrenderdoc UI bridge connected; {capture_note}",
            capabilities=tuple(str(item) for item in status.get("capabilities", [])),
        )

    async def open_capture(self, path: Path) -> BackendCapture:
        result = await self._call("open_capture", {"path": str(path)})
        return BackendCapture(
            handle=str(result["handle"]),
            api=str(result.get("api", "Unknown")),
            frame_number=int(result.get("frame_number", 0)),
            machine=str(result["machine"]) if result.get("machine") else None,
            warnings=tuple(str(item) for item in result.get("warnings", [])),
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
        result = await self._call(
            "launch_program",
            {
                "executable": str(executable),
                "working_directory": str(working_directory),
                "command_line": command_line,
                "hook_into_children": hook_into_children,
                "api_validation": api_validation,
            },
        )
        return LaunchResult(
            ident=int(result["ident"]),
            status=str(result.get("status", "Succeeded")),
            message=str(result["message"]) if result.get("message") else None,
            capture_path_template=(
                str(result["capture_path_template"])
                if result.get("capture_path_template")
                else None
            ),
        )

    async def close_capture(self, handle: str) -> None:
        await self._call("close_capture", {"handle": handle})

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
        result = await self._call(
            "list_actions",
            {
                "handle": handle,
                "parent_event_id": parent_event_id,
                "flatten": flatten,
                "query": query,
                "kind": kind,
                "cursor": cursor,
                "limit": limit,
            },
        )
        return ActionPage(
            items=tuple(self._action(item) for item in result.get("items", [])),
            next_cursor=(
                str(result["next_cursor"]) if result.get("next_cursor") is not None else None
            ),
            total=int(result.get("total", 0)),
        )

    async def get_event(self, handle: str, event_id: int) -> EventDetails:
        result = await self._call(
            "get_event",
            {"handle": handle, "event_id": event_id},
        )
        action_data = result.get("action", {})
        if not isinstance(action_data, dict):
            raise RenderDocMCPError(
                ErrorCode.BRIDGE_PROTOCOL_ERROR,
                "qrenderdoc bridge returned an invalid action",
            )
        details = result.get("details", {})
        return EventDetails(
            event_id=int(result.get("event_id", event_id)),
            action=self._action(action_data),
            details=details if isinstance(details, dict) else {},
        )

    async def inspect_event(
        self,
        handle: str,
        event_id: int,
        include: tuple[str, ...],
    ) -> InspectionResult:
        result = await self._call(
            "inspect_event",
            {"handle": handle, "event_id": event_id, "include": list(include)},
        )
        sections = result.get("sections", {})
        if not isinstance(sections, dict):
            raise RenderDocMCPError(
                ErrorCode.BRIDGE_PROTOCOL_ERROR,
                "qrenderdoc bridge returned invalid inspection sections",
            )
        return InspectionResult(
            event_id=int(result.get("event_id", event_id)),
            sections=sections,
            observations=tuple(str(item) for item in result.get("observations", [])),
            warnings=tuple(str(item) for item in result.get("warnings", [])),
            artifacts=tuple(
                item for item in result.get("artifacts", []) if isinstance(item, dict)
            ),
            truncated=bool(result.get("truncated", False)),
        )

    async def get_pipeline_state(
        self,
        handle: str,
        event_id: int,
        *,
        section: str | None,
    ) -> dict[str, Any]:
        return await self._call(
            "get_pipeline_state",
            {"handle": handle, "event_id": event_id, "section": section},
        )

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
        return await self._call(
            "get_shader",
            {
                "handle": handle,
                "event_id": event_id,
                "stage": stage,
                "content": content,
                "source_file_index": source_file_index,
                "disassembly_target": disassembly_target,
                "cursor": cursor,
                "length": length,
            },
        )

    async def get_vertex_data(
        self,
        handle: str,
        event_id: int,
        *,
        cursor: str | None,
        limit: int,
        max_bytes: int,
    ) -> dict[str, Any]:
        return await self._call(
            "get_vertex_data",
            {
                "handle": handle,
                "event_id": event_id,
                "cursor": cursor,
                "limit": limit,
                "max_bytes": max_bytes,
            },
        )

    async def list_constant_buffers(
        self,
        handle: str,
        event_id: int,
        *,
        cursor: str | None,
        limit: int,
    ) -> dict[str, Any]:
        return await self._call(
            "list_constant_buffers",
            {
                "handle": handle,
                "event_id": event_id,
                "cursor": cursor,
                "limit": limit,
            },
        )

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
        return await self._call(
            "get_constant_buffer",
            {
                "handle": handle,
                "event_id": event_id,
                "stage": stage,
                "block_index": block_index,
                "array_index": array_index,
                "raw_offset": raw_offset,
                "raw_length": raw_length,
            },
        )

    async def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self.client.call(method, params)
        except BridgeRemoteError as exc:
            raise self._remote_error(exc.error) from exc
        except BridgeProtocolError as exc:
            raise RenderDocMCPError(
                ErrorCode.BRIDGE_PROTOCOL_ERROR,
                str(exc),
                recoverable=True,
                suggested_action="Reload the RenderDoc MCP Bridge extension",
            ) from exc
        except (OSError, TimeoutError) as exc:
            raise RenderDocMCPError(
                ErrorCode.BACKEND_UNAVAILABLE,
                f"No response from qrenderdoc bridge spool at {self.client.spool_dir}",
                recoverable=True,
                suggested_action="Start qrenderdoc and load the RenderDoc MCP Bridge extension",
                details={"exception_type": type(exc).__name__},
            ) from exc

    def _remote_error(self, error: dict[str, Any]) -> RenderDocMCPError:
        bridge_code = str(error.get("code", "REPLAY_FAILED"))
        mapping = {
            "AUTH_FAILED": ErrorCode.AUTH_FAILED,
            "CAPTURE_NOT_FOUND": ErrorCode.CAPTURE_NOT_FOUND,
            "CAPTURE_LOAD_TIMEOUT": ErrorCode.CAPTURE_LOAD_TIMEOUT,
            "EXECUTABLE_NOT_FOUND": ErrorCode.EXECUTABLE_NOT_FOUND,
            "EXECUTABLE_INVALID": ErrorCode.EXECUTABLE_INVALID,
            "LAUNCH_FAILED": ErrorCode.LAUNCH_FAILED,
            "EVENT_NOT_FOUND": ErrorCode.EVENT_NOT_FOUND,
            "SESSION_NOT_FOUND": ErrorCode.SESSION_NOT_FOUND,
            "INVALID_ARGUMENT": ErrorCode.INVALID_ARGUMENT,
            "REPLAY_FAILED": ErrorCode.REPLAY_FAILED,
        }
        details = error.get("details", {})
        if not isinstance(details, dict):
            details = {}
        details = {"bridge_code": bridge_code, **details}
        return RenderDocMCPError(
            mapping.get(bridge_code, ErrorCode.REPLAY_FAILED),
            str(error.get("message", "qrenderdoc bridge request failed")),
            recoverable=bool(error.get("recoverable", False)),
            suggested_action=(
                "Verify both sides use the same bridge config and reload the extension"
                if bridge_code == "AUTH_FAILED"
                else None
            ),
            details=details,
        )

    @staticmethod
    def _action(item: dict[str, Any]) -> Action:
        return Action(
            event_id=int(item.get("event_id", 0)),
            name=str(item.get("name", "")),
            kind=str(item.get("kind", "action")),
            parent_event_id=(
                int(item["parent_event_id"])
                if item.get("parent_event_id") is not None
                else None
            ),
            children_count=int(item.get("children_count", 0)),
            flags=tuple(str(flag) for flag in item.get("flags", [])),
        )

    def _qrenderdoc_path(self) -> str | None:
        if self.settings.renderdoc_root is None:
            return None
        candidate = self.settings.renderdoc_root / "qrenderdoc.exe"
        return str(candidate) if candidate.is_file() else None
