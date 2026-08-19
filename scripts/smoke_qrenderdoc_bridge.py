"""Exercise the real qrenderdoc backend against one capture."""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import replace
from pathlib import Path

from renderdoc_mcp.backends.factory import create_backend
from renderdoc_mcp.config import Settings
from renderdoc_mcp.service import RenderDocService


async def smoke(capture_path: Path) -> dict[str, object]:
    capture_path = await asyncio.to_thread(capture_path.resolve, strict=True)
    settings = replace(
        Settings.from_env(),
        backend="qrenderdoc",
        allowed_roots=(capture_path.parent,),
        max_sessions=1,
    )
    service = RenderDocService(settings, create_backend(settings))
    capture: dict[str, object] | None = None
    try:
        health = await service.health()
        capture = await service.open_capture(str(capture_path))
        capture_id = str(capture["capture_id"])
        actions = await service.list_actions(capture_id, limit=20)
        items = actions["items"]
        if not isinstance(items, list) or not items:
            raise RuntimeError("Capture contains no actions")
        selected = next(
            (item for item in items if item.get("kind") in {"draw", "dispatch", "copy"}),
            items[0],
        )
        event_id = int(selected["event_id"])
        event = await service.get_event(capture_id, event_id)
        inspection = await service.inspect_event(
            capture_id,
            event_id,
            ("action", "pipeline", "shaders", "bindings", "render_targets", "validation_messages"),
        )
        pipeline_state = await service.get_pipeline_state(capture_id, event_id)
        vertex_data = await service.get_vertex_data(capture_id, event_id, limit=3)
        constant_buffers = await service.list_constant_buffers(
            capture_id,
            event_id,
            limit=20,
        )
        shader = None
        shaders = pipeline_state.get("common", {}).get("shaders", [])
        if shaders:
            shader = await service.get_shader(
                capture_id,
                event_id,
                str(shaders[0]["stage"]),
                content="reflection",
            )
        constant_buffer = None
        available_buffer = next(
            (item for item in constant_buffers.get("items", []) if item.get("available")),
            None,
        )
        if available_buffer is not None:
            constant_buffer = await service.get_constant_buffer(
                capture_id,
                event_id,
                str(available_buffer["stage"]),
                int(available_buffer["block_index"]),
                int(available_buffer["array_index"]),
            )
        sections = inspection.get("sections", {})
        return {
            "health": health,
            "capture": capture,
            "listed_actions": len(items),
            "total_actions": actions.get("total"),
            "actions": items,
            "sample_event": event,
            "inspection": inspection,
            "inspection_sections": sorted(sections) if isinstance(sections, dict) else [],
            "pipeline_state": pipeline_state,
            "vertex_data": vertex_data,
            "constant_buffers": constant_buffers,
            "sample_shader": shader,
            "sample_constant_buffer": constant_buffer,
        }
    finally:
        if capture is not None:
            await service.close_capture(str(capture["capture_id"]))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("capture", type=Path)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(smoke(args.capture)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
