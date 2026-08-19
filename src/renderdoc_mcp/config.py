from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if parsed <= 0:
        raise ValueError(f"{name} must be greater than zero")
    return parsed


@dataclass(frozen=True, slots=True)
class Settings:
    allowed_roots: tuple[Path, ...]
    artifact_root: Path
    allowed_executable_roots: tuple[Path, ...] = ()
    backend: str = "mock"
    max_sessions: int = 2
    max_capture_bytes: int = 8 * 1024 * 1024 * 1024
    max_page_size: int = 100
    max_buffer_read_bytes: int = 64 * 1024
    renderdoc_root: Path | None = None
    bridge_spool_dir: Path = Path(".renderdoc-mcp-spool")
    bridge_token: str = ""
    bridge_timeout_seconds: int = 120
    bridge_config_file: Path | None = None

    @classmethod
    def from_env(cls) -> Settings:
        roots_value = os.getenv("RENDERDOC_MCP_ALLOWED_ROOTS")
        if roots_value:
            roots = tuple(
                Path(item).expanduser().resolve()
                for item in roots_value.split(os.pathsep)
                if item.strip()
            )
        else:
            roots = (Path.cwd().resolve(),)

        executable_roots_value = os.getenv("RENDERDOC_MCP_ALLOWED_EXECUTABLE_ROOTS", "")
        executable_roots = tuple(
            Path(item).expanduser().resolve()
            for item in executable_roots_value.split(os.pathsep)
            if item.strip()
        )

        artifact_root = Path(
            os.getenv("RENDERDOC_MCP_ARTIFACT_ROOT", str(Path.cwd() / "artifacts"))
        ).expanduser().resolve()

        bridge_config_file = Path(
            os.getenv(
                "RENDERDOC_MCP_BRIDGE_CONFIG",
                str(Path.cwd() / ".renderdoc-mcp-bridge.json"),
            )
        ).expanduser().resolve()
        bridge_config: dict[str, object] = {}
        if bridge_config_file.is_file():
            with bridge_config_file.open(encoding="utf-8") as handle:
                loaded_config = json.load(handle)
            if not isinstance(loaded_config, dict):
                raise ValueError("RENDERDOC_MCP_BRIDGE_CONFIG must contain a JSON object")
            bridge_config = loaded_config

        renderdoc_root_value = os.getenv(
            "RENDERDOC_MCP_RENDERDOC_ROOT",
            str(bridge_config.get("renderdoc_root", "")),
        )
        renderdoc_root = (
            Path(renderdoc_root_value).expanduser().resolve()
            if renderdoc_root_value
            else None
        )
        backend = os.getenv("RENDERDOC_MCP_BACKEND", "mock").strip().lower()
        configured_max_sessions = _env_int("RENDERDOC_MCP_MAX_SESSIONS", 2)
        max_sessions = (
            min(configured_max_sessions, 1)
            if backend in {"qrenderdoc", "bridge"}
            else configured_max_sessions
        )

        return cls(
            allowed_roots=roots,
            artifact_root=artifact_root,
            allowed_executable_roots=executable_roots,
            backend=backend,
            max_sessions=max_sessions,
            max_capture_bytes=_env_int(
                "RENDERDOC_MCP_MAX_CAPTURE_BYTES", 8 * 1024 * 1024 * 1024
            ),
            max_page_size=_env_int("RENDERDOC_MCP_MAX_PAGE_SIZE", 100),
            max_buffer_read_bytes=_env_int(
                "RENDERDOC_MCP_MAX_BUFFER_READ_BYTES", 64 * 1024
            ),
            renderdoc_root=renderdoc_root,
            bridge_spool_dir=Path(
                os.getenv(
                    "RENDERDOC_MCP_BRIDGE_SPOOL_DIR",
                    str(bridge_config.get("spool_dir", Path.cwd() / ".renderdoc-mcp-spool")),
                )
            ).expanduser().resolve(),
            bridge_token=os.getenv(
                "RENDERDOC_MCP_BRIDGE_TOKEN",
                str(bridge_config.get("token", "")),
            ),
            bridge_timeout_seconds=_env_int(
                "RENDERDOC_MCP_BRIDGE_TIMEOUT_SECONDS",
                int(bridge_config.get("request_timeout_seconds", 120)),
            ),
            bridge_config_file=bridge_config_file,
        )
