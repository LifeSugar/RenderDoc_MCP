from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any
from uuid import uuid4

from renderdoc_mcp.backends.base import ReplayBackend
from renderdoc_mcp.config import Settings
from renderdoc_mcp.errors import ErrorCode, RenderDocMCPError
from renderdoc_mcp.models import CaptureSession


class RenderDocService:
    """Application service that owns public capture sessions and safety policy."""

    def __init__(self, settings: Settings, backend: ReplayBackend) -> None:
        self.settings = settings
        self.backend = backend
        self._sessions: dict[str, CaptureSession] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._registry_lock = asyncio.Lock()

    async def health(self) -> dict[str, object]:
        backend = await self.backend.health()
        return {
            "service": "renderdoc-mcp",
            "backend": backend.to_dict(),
            "open_sessions": len(self._sessions),
            "limits": {
                "max_sessions": self.settings.max_sessions,
                "max_capture_bytes": self.settings.max_capture_bytes,
                "max_page_size": self.settings.max_page_size,
                "max_buffer_read_bytes": self.settings.max_buffer_read_bytes,
                "launch_enabled": bool(self.settings.allowed_executable_roots),
                "allowed_executable_root_count": len(
                    self.settings.allowed_executable_roots
                ),
            },
        }

    async def launch_program(
        self,
        raw_executable: str,
        *,
        arguments: list[str] | None = None,
        raw_working_directory: str | None = None,
        hook_into_children: bool = False,
        api_validation: bool = False,
    ) -> dict[str, object]:
        executable = self._validate_executable_path(raw_executable)
        working_directory = self._validate_working_directory(
            raw_working_directory,
            executable,
        )
        normalized_arguments = self._validate_arguments(arguments or [])
        command_line = subprocess.list2cmdline(normalized_arguments)
        result = await self.backend.launch_program(
            executable,
            working_directory=working_directory,
            command_line=command_line,
            hook_into_children=hook_into_children,
            api_validation=api_validation,
        )
        return {
            "executable": str(executable),
            "arguments": normalized_arguments,
            "working_directory": str(working_directory),
            "hook_into_children": hook_into_children,
            "api_validation": api_validation,
            **result.to_dict(),
        }

    async def open_capture(self, raw_path: str) -> dict[str, object]:
        path = self._validate_capture_path(raw_path)

        async with self._registry_lock:
            if len(self._sessions) >= self.settings.max_sessions:
                raise RenderDocMCPError(
                    ErrorCode.SESSION_LIMIT_REACHED,
                    f"At most {self.settings.max_sessions} captures may be open",
                    recoverable=True,
                    suggested_action="Close an existing capture and retry",
                )

            backend_capture = await self.backend.open_capture(path)
            capture_id = f"cap_{uuid4().hex[:12]}"
            session = CaptureSession(
                capture_id=capture_id,
                backend_handle=backend_capture.handle,
                path=str(path),
                api=backend_capture.api,
                frame_number=backend_capture.frame_number,
                machine=backend_capture.machine,
                warnings=backend_capture.warnings,
            )
            self._sessions[capture_id] = session
            self._session_locks[capture_id] = asyncio.Lock()
            return session.public_dict()

    async def close_capture(self, capture_id: str) -> dict[str, object]:
        session, lock = self._require_session(capture_id)
        async with lock:
            await self.backend.close_capture(session.backend_handle)
            async with self._registry_lock:
                self._sessions.pop(capture_id, None)
                self._session_locks.pop(capture_id, None)
        return {"capture_id": capture_id, "closed": True}

    async def get_capture_summary(self, capture_id: str) -> dict[str, object]:
        session, _ = self._require_session(capture_id)
        return session.public_dict()

    async def list_actions(
        self,
        capture_id: str,
        *,
        parent_event_id: int | None = None,
        flatten: bool = True,
        query: str | None = None,
        kind: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, object]:
        if limit <= 0 or limit > self.settings.max_page_size:
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                f"limit must be between 1 and {self.settings.max_page_size}",
            )
        session, lock = self._require_session(capture_id)
        async with lock:
            page = await self.backend.list_actions(
                session.backend_handle,
                parent_event_id=parent_event_id,
                flatten=flatten,
                query=query,
                kind=kind,
                cursor=cursor,
                limit=limit,
            )
        return {"capture_id": capture_id, **page.to_dict()}

    async def get_event(self, capture_id: str, event_id: int) -> dict[str, object]:
        if event_id < 0:
            raise RenderDocMCPError(ErrorCode.INVALID_ARGUMENT, "event_id must be non-negative")
        session, lock = self._require_session(capture_id)
        async with lock:
            event = await self.backend.get_event(session.backend_handle, event_id)
        return {"capture_id": capture_id, **event.to_dict()}

    async def inspect_event(
        self,
        capture_id: str,
        event_id: int,
        include: tuple[str, ...],
    ) -> dict[str, object]:
        if event_id < 0:
            raise RenderDocMCPError(ErrorCode.INVALID_ARGUMENT, "event_id must be non-negative")
        if not include:
            raise RenderDocMCPError(ErrorCode.INVALID_ARGUMENT, "include must not be empty")
        session, lock = self._require_session(capture_id)
        async with lock:
            result = await self.backend.inspect_event(
                session.backend_handle,
                event_id,
                include,
            )
        return {
            "capture_id": capture_id,
            "resolved_event_id": event_id,
            **result.to_dict(),
        }

    async def get_pipeline_state(
        self,
        capture_id: str,
        event_id: int,
        *,
        section: str | None = None,
    ) -> dict[str, Any]:
        self._validate_event_id(event_id)
        if section is not None and not section.strip():
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                "section must be a non-empty string when provided",
            )
        session, lock = self._require_session(capture_id)
        async with lock:
            result = await self.backend.get_pipeline_state(
                session.backend_handle,
                event_id,
                section=section,
            )
        return {"capture_id": capture_id, "resolved_event_id": event_id, **result}

    async def get_shader(
        self,
        capture_id: str,
        event_id: int,
        stage: str,
        *,
        content: str = "reflection",
        source_file_index: int = 0,
        disassembly_target: str | None = None,
        cursor: str | None = None,
        length: int | None = None,
    ) -> dict[str, Any]:
        self._validate_event_id(event_id)
        normalized_stage = self._validate_name(stage, "stage")
        normalized_content = content.strip().lower()
        available_content = {"reflection", "disassembly", "source", "raw"}
        if normalized_content not in available_content:
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                "content must be reflection, disassembly, source, or raw",
                details={"available": sorted(available_content)},
            )
        if source_file_index < 0:
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                "source_file_index must be non-negative",
            )
        read_length = self._validate_read_length(length)
        session, lock = self._require_session(capture_id)
        async with lock:
            result = await self.backend.get_shader(
                session.backend_handle,
                event_id,
                normalized_stage,
                content=normalized_content,
                source_file_index=source_file_index,
                disassembly_target=disassembly_target,
                cursor=cursor,
                length=read_length,
            )
        return {"capture_id": capture_id, "resolved_event_id": event_id, **result}

    async def get_vertex_data(
        self,
        capture_id: str,
        event_id: int,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        self._validate_event_id(event_id)
        self._validate_page_limit(limit)
        session, lock = self._require_session(capture_id)
        async with lock:
            result = await self.backend.get_vertex_data(
                session.backend_handle,
                event_id,
                cursor=cursor,
                limit=limit,
                max_bytes=self.settings.max_buffer_read_bytes,
            )
        return {"capture_id": capture_id, "resolved_event_id": event_id, **result}

    async def list_constant_buffers(
        self,
        capture_id: str,
        event_id: int,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        self._validate_event_id(event_id)
        self._validate_page_limit(limit)
        session, lock = self._require_session(capture_id)
        async with lock:
            result = await self.backend.list_constant_buffers(
                session.backend_handle,
                event_id,
                cursor=cursor,
                limit=limit,
            )
        return {"capture_id": capture_id, "resolved_event_id": event_id, **result}

    async def get_constant_buffer(
        self,
        capture_id: str,
        event_id: int,
        stage: str,
        block_index: int,
        array_index: int = 0,
        *,
        raw_offset: int = 0,
        raw_length: int | None = None,
    ) -> dict[str, Any]:
        self._validate_event_id(event_id)
        normalized_stage = self._validate_name(stage, "stage")
        if block_index < 0 or array_index < 0:
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                "block_index and array_index must be non-negative",
            )
        if raw_offset < 0:
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                "raw_offset must be non-negative",
            )
        read_length = self._validate_read_length(raw_length)
        session, lock = self._require_session(capture_id)
        async with lock:
            result = await self.backend.get_constant_buffer(
                session.backend_handle,
                event_id,
                normalized_stage,
                block_index,
                array_index,
                raw_offset=raw_offset,
                raw_length=read_length,
            )
        return {"capture_id": capture_id, "resolved_event_id": event_id, **result}

    async def shutdown(self) -> None:
        for capture_id in list(self._sessions):
            try:
                await self.close_capture(capture_id)
            except Exception:
                # Shutdown is best effort; a real worker should be terminated after this.
                pass

    def _validate_capture_path(self, raw_path: str) -> Path:
        candidate = Path(raw_path).expanduser()
        if not candidate.exists():
            raise RenderDocMCPError(
                ErrorCode.CAPTURE_NOT_FOUND,
                f"Capture does not exist: {candidate}",
                recoverable=True,
            )

        path = candidate.resolve(strict=True)
        if not path.is_file():
            raise RenderDocMCPError(ErrorCode.CAPTURE_INVALID, "Capture path is not a file")
        if path.suffix.lower() != ".rdc":
            raise RenderDocMCPError(ErrorCode.CAPTURE_INVALID, "Capture must use the .rdc suffix")
        if not any(path.is_relative_to(root) for root in self.settings.allowed_roots):
            raise RenderDocMCPError(
                ErrorCode.CAPTURE_NOT_ALLOWED,
                "Capture is outside the configured allow-listed roots",
                details={"path": str(path)},
            )
        size = path.stat().st_size
        if size > self.settings.max_capture_bytes:
            raise RenderDocMCPError(
                ErrorCode.CAPTURE_TOO_LARGE,
                f"Capture is {size} bytes; limit is {self.settings.max_capture_bytes}",
            )
        return path

    def _validate_executable_path(self, raw_path: str) -> Path:
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            raise RenderDocMCPError(
                ErrorCode.EXECUTABLE_INVALID,
                "Executable path must be absolute",
            )
        if not candidate.exists():
            raise RenderDocMCPError(
                ErrorCode.EXECUTABLE_NOT_FOUND,
                f"Executable does not exist: {candidate}",
                recoverable=True,
            )
        path = candidate.resolve(strict=True)
        if not path.is_file() or path.suffix.lower() != ".exe":
            raise RenderDocMCPError(
                ErrorCode.EXECUTABLE_INVALID,
                "Executable must be a regular .exe file",
            )
        if not any(
            path.is_relative_to(root) for root in self.settings.allowed_executable_roots
        ):
            raise RenderDocMCPError(
                ErrorCode.EXECUTABLE_NOT_ALLOWED,
                "Executable is outside the configured allow-listed roots",
                recoverable=True,
                suggested_action=(
                    "Add its parent directory to "
                    "RENDERDOC_MCP_ALLOWED_EXECUTABLE_ROOTS and restart the MCP server"
                ),
                details={"path": str(path)},
            )
        return path

    def _validate_working_directory(
        self,
        raw_path: str | None,
        executable: Path,
    ) -> Path:
        if raw_path is None or not raw_path.strip():
            return executable.parent
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                "working_directory must be absolute",
            )
        if not candidate.exists():
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                f"Working directory does not exist: {candidate}",
            )
        path = candidate.resolve(strict=True)
        if not path.is_dir():
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                "working_directory must be a directory",
            )
        if not any(
            path.is_relative_to(root) for root in self.settings.allowed_executable_roots
        ):
            raise RenderDocMCPError(
                ErrorCode.EXECUTABLE_NOT_ALLOWED,
                "Working directory is outside the executable allow-listed roots",
                details={"path": str(path)},
            )
        return path

    @staticmethod
    def _validate_arguments(arguments: list[str]) -> list[str]:
        if len(arguments) > 128:
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                "At most 128 program arguments are allowed",
            )
        normalized: list[str] = []
        for index, argument in enumerate(arguments):
            if not isinstance(argument, str):
                raise RenderDocMCPError(
                    ErrorCode.INVALID_ARGUMENT,
                    f"Argument {index} must be a string",
                )
            if "\x00" in argument:
                raise RenderDocMCPError(
                    ErrorCode.INVALID_ARGUMENT,
                    f"Argument {index} contains a NUL character",
                )
            normalized.append(argument)
        command_line = subprocess.list2cmdline(normalized)
        if len(command_line) > 30_000:
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                "Encoded program arguments exceed 30,000 characters",
            )
        return normalized

    def _require_session(self, capture_id: str) -> tuple[CaptureSession, asyncio.Lock]:
        try:
            return self._sessions[capture_id], self._session_locks[capture_id]
        except KeyError as exc:
            raise RenderDocMCPError(
                ErrorCode.SESSION_NOT_FOUND,
                f"Unknown capture session: {capture_id}",
                recoverable=True,
                suggested_action="Open the capture again",
            ) from exc

    @staticmethod
    def _validate_event_id(event_id: int) -> None:
        if event_id < 0:
            raise RenderDocMCPError(ErrorCode.INVALID_ARGUMENT, "event_id must be non-negative")

    def _validate_page_limit(self, limit: int) -> None:
        if limit <= 0 or limit > self.settings.max_page_size:
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                f"limit must be between 1 and {self.settings.max_page_size}",
            )

    def _validate_read_length(self, length: int | None) -> int:
        resolved = self.settings.max_buffer_read_bytes if length is None else length
        if resolved <= 0 or resolved > self.settings.max_buffer_read_bytes:
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                (
                    "length must be between 1 and "
                    f"{self.settings.max_buffer_read_bytes} bytes"
                ),
            )
        return resolved

    @staticmethod
    def _validate_name(value: str, field: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise RenderDocMCPError(
                ErrorCode.INVALID_ARGUMENT,
                f"{field} must be a non-empty string",
            )
        return value.strip()
