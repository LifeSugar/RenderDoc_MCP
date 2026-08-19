from __future__ import annotations

import json
import threading
import unittest
from pathlib import Path
from typing import Any

from renderdoc_mcp.backends.qrenderdoc import QRenderDocBridgeBackend
from renderdoc_mcp.config import Settings

TOKEN = "test-token-that-is-longer-than-thirty-two-characters"


class FakeBridgeServer:
    def __init__(self, spool_dir: Path) -> None:
        self.spool_dir = spool_dir
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join(2)

    def _serve(self) -> None:
        while not self.stop_event.is_set():
            for request_path in self.spool_dir.glob("*.request"):
                request = json.loads(request_path.read_text(encoding="utf-8"))
                request_id = request["id"]
                if request.get("token") != TOKEN:
                    response = {
                        "id": request_id,
                        "ok": False,
                        "error": {
                            "code": "AUTH_FAILED",
                            "message": "Invalid bridge token",
                            "recoverable": False,
                            "details": {},
                        },
                    }
                else:
                    result = self.dispatch(request["method"], request.get("params", {}))
                    response = {"id": request_id, "ok": True, "result": result}
                request_path.unlink(missing_ok=True)
                response_path = self.spool_dir / f"{request_id}.response"
                temporary_path = self.spool_dir / f"{request_id}.response.tmp"
                temporary_path.write_text(json.dumps(response), encoding="utf-8")
                temporary_path.replace(response_path)
            self.stop_event.wait(0.01)

    def dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "health":
            return {
                "bridge_version": "0.1.0",
                "renderdoc_version": "1.44",
                "capture_loaded": False,
                "capture_path": None,
                "capabilities": [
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
                ],
            }
        if method == "launch_program":
            return {
                "ident": 9988,
                "status": "Succeeded",
                "message": None,
                "capture_path_template": "C:\\temp\\test_app.rdc",
            }
        if method == "open_capture":
            return {
                "handle": "ui_test",
                "api": "D3D12",
                "frame_number": 7,
                "machine": "test-machine",
                "warnings": [],
            }
        if method == "close_capture":
            return {"closed": True, "handle": params["handle"]}
        if method == "list_actions":
            return {
                "items": [
                    {
                        "event_id": 42,
                        "name": "DrawIndexed(36)",
                        "kind": "draw",
                        "parent_event_id": None,
                        "children_count": 0,
                        "flags": ["Drawcall", "Indexed"],
                    }
                ],
                "next_cursor": None,
                "total": 1,
            }
        if method == "get_event":
            return {
                "event_id": 42,
                "action": {
                    "event_id": 42,
                    "name": "DrawIndexed(36)",
                    "kind": "draw",
                    "parent_event_id": None,
                    "children_count": 0,
                    "flags": ["Drawcall", "Indexed"],
                },
                "details": {"num_indices": 36},
            }
        if method == "inspect_event":
            return {
                "event_id": 42,
                "sections": {"pipeline": {"topology": "TriangleList"}},
                "observations": [],
                "warnings": [],
                "artifacts": [],
                "truncated": False,
            }
        if method == "get_pipeline_state":
            return {
                "event_id": 42,
                "api": "D3D12",
                "section": params.get("section"),
                "common": {"topology": "TriangleList"},
                "api_specific_sections": ["input_assembly"],
            }
        if method == "get_shader":
            return {
                "event_id": 42,
                "stage": params["stage"],
                "resource_id": "ResourceId::1",
                "entry_point": "main",
                "encoding": "DXIL",
                "content": params["content"],
                "data": {"raw_byte_size": 4},
                "next_cursor": None,
            }
        if method == "get_vertex_data":
            return {
                "event_id": 42,
                "attributes": [{"index": 0, "name": "TEXCOORD0"}],
                "uv_attributes": [{"index": 0, "name": "TEXCOORD0"}],
                "items": [
                    {
                        "record": 0,
                        "vertex_index": 0,
                        "attributes": [{"index": 0, "value": [0.0, 1.0]}],
                    }
                ],
                "next_cursor": None,
                "total": 1,
            }
        if method == "list_constant_buffers":
            return {
                "event_id": 42,
                "items": [
                    {
                        "stage": "vertex",
                        "block_index": 0,
                        "array_index": 0,
                        "name": "Globals",
                    }
                ],
                "next_cursor": None,
                "total": 1,
            }
        if method == "get_constant_buffer":
            return {
                "event_id": 42,
                "stage": params["stage"],
                "block_index": params["block_index"],
                "array_index": params["array_index"],
                "name": "Globals",
                "variables": [{"name": "MVP", "value": [1.0]}],
                "raw": {"available": True, "value": "00000000", "next_offset": None},
            }
        raise AssertionError(f"Unexpected method: {method}")


class QRenderDocBridgeBackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.spool_dir = (Path(__file__).parent / "fixtures" / "spool").resolve()
        for path in self.spool_dir.glob("req_*"):
            path.unlink(missing_ok=True)
        self.server = FakeBridgeServer(self.spool_dir)
        self.server.start()
        fixture_root = (Path(__file__).parent / "fixtures" / "allowed").resolve()
        self.settings = Settings(
            allowed_roots=(fixture_root,),
            artifact_root=fixture_root / "artifacts",
            allowed_executable_roots=(fixture_root,),
            backend="qrenderdoc",
            max_sessions=1,
            bridge_spool_dir=self.spool_dir,
            bridge_token=TOKEN,
            bridge_timeout_seconds=5,
        )
        self.backend = QRenderDocBridgeBackend(self.settings)

    async def asyncTearDown(self) -> None:
        self.server.stop()
        for path in self.spool_dir.glob("req_*"):
            path.unlink(missing_ok=True)

    async def test_health_and_replay_contract(self) -> None:
        health = await self.backend.health()
        self.assertTrue(health.available)
        self.assertEqual(health.version, "1.44")
        self.assertIn("inspect_event", health.capabilities)

        launched = await self.backend.launch_program(
            self.settings.allowed_executable_roots[0] / "test_app.exe",
            working_directory=self.settings.allowed_executable_roots[0],
            command_line='--scene "hello world.rdc"',
            hook_into_children=False,
            api_validation=True,
        )
        self.assertEqual(launched.ident, 9988)
        self.assertEqual(launched.status, "Succeeded")

        capture = await self.backend.open_capture(Path("frame.rdc"))
        self.assertEqual(capture.handle, "ui_test")
        self.assertEqual(capture.api, "D3D12")

        actions = await self.backend.list_actions(
            capture.handle,
            parent_event_id=None,
            flatten=True,
            query=None,
            kind=None,
            cursor=None,
            limit=50,
        )
        self.assertEqual(actions.total, 1)
        self.assertEqual(actions.items[0].event_id, 42)

        event = await self.backend.get_event(capture.handle, 42)
        self.assertEqual(event.details["num_indices"], 36)

        inspection = await self.backend.inspect_event(capture.handle, 42, ("pipeline",))
        self.assertEqual(inspection.sections["pipeline"]["topology"], "TriangleList")

        pipeline = await self.backend.get_pipeline_state(
            capture.handle,
            42,
            section=None,
        )
        self.assertEqual(pipeline["api"], "D3D12")

        shader = await self.backend.get_shader(
            capture.handle,
            42,
            "vertex",
            content="reflection",
            source_file_index=0,
            disassembly_target=None,
            cursor=None,
            length=64,
        )
        self.assertEqual(shader["data"]["raw_byte_size"], 4)

        vertices = await self.backend.get_vertex_data(
            capture.handle,
            42,
            cursor=None,
            limit=50,
            max_bytes=65536,
        )
        self.assertEqual(vertices["items"][0]["attributes"][0]["value"], [0.0, 1.0])

        groups = await self.backend.list_constant_buffers(
            capture.handle,
            42,
            cursor=None,
            limit=50,
        )
        self.assertEqual(groups["items"][0]["name"], "Globals")

        constants = await self.backend.get_constant_buffer(
            capture.handle,
            42,
            "vertex",
            0,
            0,
            raw_offset=0,
            raw_length=64,
        )
        self.assertEqual(constants["variables"][0]["name"], "MVP")

        await self.backend.close_capture(capture.handle)

    async def test_health_reports_auth_failure_as_unavailable(self) -> None:
        settings = Settings(
            allowed_roots=self.settings.allowed_roots,
            artifact_root=self.settings.artifact_root,
            backend="qrenderdoc",
            max_sessions=1,
            bridge_spool_dir=self.settings.bridge_spool_dir,
            bridge_token="wrong-token-that-is-still-long-enough-for-testing",
            bridge_timeout_seconds=5,
        )
        health = await QRenderDocBridgeBackend(settings).health()
        self.assertFalse(health.available)
        self.assertIn("BridgeRemoteError", str(health.detail))


if __name__ == "__main__":
    unittest.main()
