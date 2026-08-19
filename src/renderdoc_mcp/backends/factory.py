from __future__ import annotations

from renderdoc_mcp.backends.base import ReplayBackend
from renderdoc_mcp.backends.mock import MockReplayBackend
from renderdoc_mcp.backends.qrenderdoc import QRenderDocBridgeBackend
from renderdoc_mcp.backends.renderdoc import RenderDocReplayBackend
from renderdoc_mcp.config import Settings


def create_backend(settings: Settings) -> ReplayBackend:
    if settings.backend == "mock":
        return MockReplayBackend()
    if settings.backend in {"qrenderdoc", "bridge"}:
        return QRenderDocBridgeBackend(settings)
    if settings.backend in {"renderdoc", "native"}:
        return RenderDocReplayBackend()
    raise ValueError(f"Unknown RenderDoc MCP backend: {settings.backend}")
