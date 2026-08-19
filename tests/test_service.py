from __future__ import annotations

import unittest
from pathlib import Path

from renderdoc_mcp.backends.mock import MockReplayBackend
from renderdoc_mcp.config import Settings
from renderdoc_mcp.errors import ErrorCode, RenderDocMCPError
from renderdoc_mcp.service import RenderDocService


class RenderDocServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.base = (Path(__file__).parent / "fixtures").resolve()
        self.root = self.base / "allowed"
        self.capture = self.root / "frame.rdc"
        self.executable = self.root / "test_app.exe"
        self.settings = Settings(
            allowed_roots=(self.root,),
            artifact_root=self.root / "artifacts",
            allowed_executable_roots=(self.root,),
            backend="mock",
            max_sessions=2,
            max_capture_bytes=1024,
            max_page_size=4,
            max_buffer_read_bytes=256,
        )
        self.service = RenderDocService(self.settings, MockReplayBackend())

    async def asyncTearDown(self) -> None:
        await self.service.shutdown()

    async def test_capture_lifecycle_and_inspection(self) -> None:
        opened = await self.service.open_capture(str(self.capture))
        capture_id = str(opened["capture_id"])

        self.assertTrue(capture_id.startswith("cap_"))
        self.assertEqual(opened["api"], "MockD3D12")

        event = await self.service.get_event(capture_id, 11)
        self.assertEqual(event["details"]["draw"]["index_count"], 2048)  # type: ignore[index]

        inspection = await self.service.inspect_event(
            capture_id,
            11,
            ("pipeline", "shaders", "render_targets"),
        )
        self.assertEqual(inspection["resolved_event_id"], 11)
        self.assertIn("pipeline", inspection["sections"])  # type: ignore[operator]

        closed = await self.service.close_capture(capture_id)
        self.assertTrue(closed["closed"])

        with self.assertRaises(RenderDocMCPError) as context:
            await self.service.get_event(capture_id, 11)
        self.assertEqual(context.exception.code, ErrorCode.SESSION_NOT_FOUND)

    async def test_launches_allow_listed_program_with_argument_array(self) -> None:
        launched = await self.service.launch_program(
            str(self.executable),
            arguments=["--scene", "hello world.rdc", 'quoted"value'],
            raw_working_directory=str(self.root),
            hook_into_children=True,
            api_validation=True,
        )

        self.assertEqual(launched["status"], "Succeeded")
        self.assertEqual(launched["ident"], 12345)
        self.assertEqual(launched["arguments"][1], "hello world.rdc")  # type: ignore[index]
        self.assertTrue(launched["hook_into_children"])

    async def test_rejects_program_outside_executable_allow_list(self) -> None:
        outside = self.base / "outside" / "outside.exe"
        outside.write_text("mock executable", encoding="utf-8")
        try:
            with self.assertRaises(RenderDocMCPError) as context:
                await self.service.launch_program(str(outside))
            self.assertEqual(context.exception.code, ErrorCode.EXECUTABLE_NOT_ALLOWED)
        finally:
            outside.unlink(missing_ok=True)

    async def test_action_pagination_and_filtering(self) -> None:
        opened = await self.service.open_capture(str(self.capture))
        capture_id = str(opened["capture_id"])

        first = await self.service.list_actions(capture_id, limit=2)
        self.assertEqual(len(first["items"]), 2)  # type: ignore[arg-type]
        self.assertEqual(first["next_cursor"], "2")

        second = await self.service.list_actions(
            capture_id,
            cursor=str(first["next_cursor"]),
            limit=2,
        )
        self.assertEqual(second["items"][0]["event_id"], 10)  # type: ignore[index]

        draws = await self.service.list_actions(capture_id, kind="draw", limit=4)
        self.assertEqual(draws["total"], 2)

        children = await self.service.list_actions(
            capture_id,
            parent_event_id=10,
            flatten=False,
            limit=4,
        )
        self.assertEqual([item["event_id"] for item in children["items"]], [11, 12])  # type: ignore[union-attr]

    async def test_rejects_capture_outside_allow_list(self) -> None:
        other_dir = self.base / "outside"
        other_capture = other_dir / "outside.rdc"
        with self.assertRaises(RenderDocMCPError) as context:
            await self.service.open_capture(str(other_capture))
        self.assertEqual(context.exception.code, ErrorCode.CAPTURE_NOT_ALLOWED)

    async def test_session_limit(self) -> None:
        second_capture = self.root / "second.rdc"
        third_capture = self.root / "third.rdc"

        await self.service.open_capture(str(self.capture))
        await self.service.open_capture(str(second_capture))
        with self.assertRaises(RenderDocMCPError) as context:
            await self.service.open_capture(str(third_capture))
        self.assertEqual(context.exception.code, ErrorCode.SESSION_LIMIT_REACHED)

    async def test_rejects_unknown_inspection_section(self) -> None:
        opened = await self.service.open_capture(str(self.capture))
        capture_id = str(opened["capture_id"])
        with self.assertRaises(RenderDocMCPError) as context:
            await self.service.inspect_event(capture_id, 11, ("raw_everything",))
        self.assertEqual(context.exception.code, ErrorCode.INVALID_ARGUMENT)

    async def test_pipeline_shader_vertex_and_constant_buffer_access(self) -> None:
        opened = await self.service.open_capture(str(self.capture))
        capture_id = str(opened["capture_id"])

        pipeline = await self.service.get_pipeline_state(capture_id, 11)
        self.assertEqual(pipeline["api"], "MockD3D12")
        self.assertIn("rasterizer", pipeline["api_specific_sections"])
        rasterizer = await self.service.get_pipeline_state(
            capture_id,
            11,
            section="rasterizer",
        )
        self.assertEqual(rasterizer["data"]["cull_mode"], "Back")  # type: ignore[index]

        shader = await self.service.get_shader(
            capture_id,
            11,
            "vertex",
            content="reflection",
        )
        self.assertEqual(shader["data"]["entry_point"], "VSMain")  # type: ignore[index]
        raw_shader = await self.service.get_shader(
            capture_id,
            11,
            "vertex",
            content="raw",
            length=4,
        )
        self.assertEqual(raw_shader["next_cursor"], "4")
        self.assertEqual(raw_shader["data"]["encoding"], "hex")  # type: ignore[index]

        first_vertices = await self.service.get_vertex_data(capture_id, 11, limit=2)
        self.assertEqual(first_vertices["uv_attributes"], ["texcoord0"])
        self.assertEqual(first_vertices["next_cursor"], "2")
        final_vertices = await self.service.get_vertex_data(
            capture_id,
            11,
            cursor=str(first_vertices["next_cursor"]),
            limit=2,
        )
        self.assertIsNone(final_vertices["next_cursor"])
        self.assertEqual(final_vertices["items"][0]["vertex_index"], 2)  # type: ignore[index]

        groups = await self.service.list_constant_buffers(capture_id, 11, limit=1)
        self.assertEqual(groups["total"], 2)
        self.assertEqual(groups["next_cursor"], "1")
        constants = await self.service.get_constant_buffer(
            capture_id,
            11,
            "vertex",
            0,
            raw_length=16,
        )
        self.assertEqual(constants["variables"][0]["name"], "ViewProjection")  # type: ignore[index]
        self.assertEqual(constants["raw"]["byte_length"], 16)  # type: ignore[index]
        self.assertEqual(constants["raw"]["next_offset"], 16)  # type: ignore[index]

    async def test_rejects_oversized_shader_and_buffer_reads(self) -> None:
        opened = await self.service.open_capture(str(self.capture))
        capture_id = str(opened["capture_id"])

        with self.assertRaises(RenderDocMCPError) as shader_context:
            await self.service.get_shader(
                capture_id,
                11,
                "vertex",
                content="raw",
                length=self.settings.max_buffer_read_bytes + 1,
            )
        self.assertEqual(shader_context.exception.code, ErrorCode.INVALID_ARGUMENT)

        with self.assertRaises(RenderDocMCPError) as buffer_context:
            await self.service.get_constant_buffer(
                capture_id,
                11,
                "vertex",
                0,
                raw_length=self.settings.max_buffer_read_bytes + 1,
            )
        self.assertEqual(buffer_context.exception.code, ErrorCode.INVALID_ARGUMENT)


if __name__ == "__main__":
    unittest.main()
