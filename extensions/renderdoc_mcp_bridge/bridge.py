"""Authenticated local file-spool JSON bridge hosted inside qrenderdoc.

The code intentionally uses only Python 3.6 syntax and the standard library.
RenderDoc UI state is accessed on the UI thread, and ReplayController state is
accessed through ReplayManager.BlockInvoke on the replay thread.
"""

import hashlib
import hmac
import json
import os
import struct
import threading
import time
import traceback

import qrenderdoc as qrd
import renderdoc as rd

BRIDGE_VERSION = "0.3.0"
MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
REQUEST_SUFFIX = ".request"
RESPONSE_SUFFIX = ".response"
DEFAULT_INSPECTION_SECTIONS = (
    "action",
    "pipeline",
    "shaders",
    "bindings",
    "render_targets",
    "validation_messages",
)


class BridgeError(Exception):
    def __init__(self, code, message, recoverable=False, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.recoverable = recoverable
        self.details = details or {}

    def as_dict(self):
        return {
            "code": self.code,
            "message": self.message,
            "recoverable": self.recoverable,
            "details": self.details,
        }


class BridgeExtension(qrd.CaptureViewer):
    def __init__(self, renderdoc_version, ctx):
        super().__init__()
        self.renderdoc_version = renderdoc_version
        self.ctx = ctx
        self.mqt = ctx.Extensions().GetMiniQtHelper()
        self.ui_thread_id = threading.current_thread().ident
        self.server_thread = None
        self.stop_event = threading.Event()
        self.request_lock = threading.RLock()
        self.capture_changed = threading.Event()
        self.active_handle = None

        config = self._load_config()
        transport = str(config.get("transport", "file-spool"))
        spool_dir = str(config.get("spool_dir", "")).strip()
        if transport != "file-spool":
            raise RuntimeError("RenderDoc MCP bridge only supports file-spool transport")
        if not spool_dir:
            raise RuntimeError("RenderDoc MCP bridge spool_dir is required")
        self.spool_dir = os.path.abspath(spool_dir)
        self.token = str(config.get("token", ""))
        self.load_timeout_seconds = float(config.get("load_timeout_seconds", 120))

        if len(self.token) < 32:
            raise RuntimeError("RenderDoc MCP bridge token must contain at least 32 characters")

    def _load_config(self):
        config_path = os.path.join(os.path.dirname(__file__), "bridge_config.json")
        if not os.path.isfile(config_path):
            raise RuntimeError("Missing RenderDoc MCP bridge config: {}".format(config_path))
        with open(config_path, "r") as handle:
            config = json.load(handle)
        if not isinstance(config, dict):
            raise RuntimeError("RenderDoc MCP bridge config must be a JSON object")
        return config

    def start(self):
        self.ctx.AddCaptureViewer(self)
        if self.ctx.IsCaptureLoaded():
            self.active_handle = self._handle_for_path(self.ctx.GetCaptureFilename())

        if not os.path.isdir(self.spool_dir):
            os.makedirs(self.spool_dir)
        self._cleanup_spool()
        self.stop_event.clear()
        self.server_thread = threading.Thread(
            target=self._serve_spool,
            name="RenderDocMCPBridge",
        )
        self.server_thread.daemon = True
        self.server_thread.start()
        self.ctx.Extensions().RegisterWindowMenu(
            qrd.WindowMenu.Tools,
            ["RenderDoc MCP Bridge", "Status"],
            self._status_menu,
        )
        print("RenderDoc MCP bridge {} using {}".format(BRIDGE_VERSION, self.spool_dir))

    def stop(self):
        self.stop_event.set()
        if self.server_thread is not None:
            self.server_thread.join(2.0)
            self.server_thread = None
        try:
            self.ctx.RemoveCaptureViewer(self)
        except Exception:
            pass
        print("RenderDoc MCP bridge stopped")

    def _status_menu(self, ctx, data):
        try:
            status = self._health_ui()
            message = (
                "Bridge: {bridge_version}\n"
                "Transport: {transport}\n"
                "Spool: {spool_dir}\n"
                "Capture loaded: {capture_loaded}\n"
                "Capture: {capture_path}"
            ).format(**status)
        except Exception as exc:
            message = "Bridge status failed: {}".format(exc)
        ctx.Extensions().MessageDialog(message, "RenderDoc MCP Bridge")

    def OnCaptureLoaded(self):
        try:
            self.active_handle = self._handle_for_path(self.ctx.GetCaptureFilename())
        finally:
            self.capture_changed.set()

    def OnCaptureClosed(self):
        self.active_handle = None
        self.capture_changed.set()

    def OnSelectedEventChanged(self, event):
        pass

    def OnEventChanged(self, event):
        pass

    def handle_request(self, request):
        token = str(request.get("token", ""))
        if not hmac.compare_digest(token, self.token):
            raise BridgeError("AUTH_FAILED", "Invalid bridge token")

        method = request.get("method")
        params = request.get("params", {})
        if not isinstance(method, str) or not isinstance(params, dict):
            raise BridgeError("INVALID_REQUEST", "method and params are required")

        handlers = {
            "health": self.health,
            "launch_program": self.launch_program,
            "open_capture": self.open_capture,
            "close_capture": self.close_capture,
            "list_actions": self.list_actions,
            "get_event": self.get_event,
            "inspect_event": self.inspect_event,
            "get_pipeline_state": self.get_pipeline_state,
            "get_shader": self.get_shader,
            "get_vertex_data": self.get_vertex_data,
            "list_constant_buffers": self.list_constant_buffers,
            "get_constant_buffer": self.get_constant_buffer,
        }
        if method not in handlers:
            raise BridgeError("METHOD_NOT_FOUND", "Unknown bridge method: {}".format(method))
        with self.request_lock:
            return handlers[method](params)

    def health(self, params):
        return self._on_ui(self._health_ui)

    def _health_ui(self):
        loaded = bool(self.ctx.IsCaptureLoaded())
        capture_path = self.ctx.GetCaptureFilename() if loaded else None
        api = self._api_name_ui() if loaded else None
        return {
            "bridge_version": BRIDGE_VERSION,
            "renderdoc_version": self.renderdoc_version,
            "transport": "file-spool",
            "spool_dir": self.spool_dir,
            "capture_loaded": loaded,
            "capture_loading": bool(self.ctx.IsCaptureLoading()),
            "capture_path": capture_path,
            "capture_handle": self.active_handle if loaded else None,
            "api": api,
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

    def launch_program(self, params):
        executable = params.get("executable")
        working_directory = params.get("working_directory")
        command_line = params.get("command_line", "")
        if not isinstance(executable, str) or not executable:
            raise BridgeError("INVALID_ARGUMENT", "executable is required")
        if not isinstance(working_directory, str) or not working_directory:
            raise BridgeError("INVALID_ARGUMENT", "working_directory is required")
        if not isinstance(command_line, str):
            raise BridgeError("INVALID_ARGUMENT", "command_line must be a string")
        if "\x00" in executable or "\x00" in working_directory or "\x00" in command_line:
            raise BridgeError("INVALID_ARGUMENT", "Launch fields must not contain NUL")
        if len(command_line) > 30000:
            raise BridgeError("INVALID_ARGUMENT", "command_line exceeds 30,000 characters")

        executable = os.path.abspath(executable)
        working_directory = os.path.abspath(working_directory)
        if not os.path.isfile(executable):
            raise BridgeError(
                "EXECUTABLE_NOT_FOUND",
                "Executable does not exist",
                True,
                {"path": executable},
            )
        if os.path.splitext(executable)[1].lower() != ".exe":
            raise BridgeError("EXECUTABLE_INVALID", "Executable must be a .exe file")
        if not os.path.isdir(working_directory):
            raise BridgeError(
                "INVALID_ARGUMENT",
                "Working directory does not exist",
                False,
                {"path": working_directory},
            )

        opts = rd.CaptureOptions()
        opts.hookIntoChildren = bool(params.get("hook_into_children", False))
        opts.apiValidation = bool(params.get("api_validation", False))
        capture_name = os.path.splitext(os.path.basename(executable))[0]
        capture_path = self._on_ui(lambda: self.ctx.TempCaptureFilename(capture_name))

        result = self.ctx.Replay().ExecuteAndInject(
            executable,
            working_directory,
            command_line,
            [],
            capture_path,
            opts,
        )
        status = self._enum_name(result.result.code)
        message = str(result.result.Message())
        if result.result.code != rd.ResultCode.Succeeded:
            raise BridgeError(
                "LAUNCH_FAILED",
                message or "RenderDoc failed to launch the program",
                True,
                {"status": status, "executable": executable},
            )
        return {
            "ident": int(result.ident),
            "status": status,
            "message": message or None,
            "capture_path_template": str(capture_path),
        }

    def _serve_spool(self):
        while not self.stop_event.is_set():
            try:
                names = sorted(
                    name for name in os.listdir(self.spool_dir) if name.endswith(REQUEST_SUFFIX)
                )
                for name in names:
                    if self.stop_event.is_set():
                        break
                    self._process_request_file(name)
            except Exception as exc:
                print("RenderDoc MCP bridge spool error: {}".format(exc))
                traceback.print_exc()
            self.stop_event.wait(0.02)

    def _process_request_file(self, filename):
        request_id = filename[: -len(REQUEST_SUFFIX)]
        request_path = os.path.join(self.spool_dir, filename)
        response_path = os.path.join(self.spool_dir, request_id + RESPONSE_SUFFIX)
        if not request_id or not all(char.isalnum() or char in "_-" for char in request_id):
            self._remove_file(request_path)
            return

        payload = None
        try:
            with open(request_path, "rb") as handle:
                raw = handle.read(MAX_REQUEST_BYTES + 1)
            if len(raw) > MAX_REQUEST_BYTES:
                raise BridgeError("REQUEST_TOO_LARGE", "Bridge request exceeds 1 MiB")
            request = json.loads(raw.decode("utf-8"))
            if not isinstance(request, dict):
                raise BridgeError("INVALID_REQUEST", "Request must be a JSON object")
            if request.get("id") != request_id:
                raise BridgeError("INVALID_REQUEST", "Request ID does not match its filename")
            result = self.handle_request(request)
            payload = {"id": request_id, "ok": True, "result": result}
        except BridgeError as exc:
            payload = {"id": request_id, "ok": False, "error": exc.as_dict()}
        except Exception as exc:
            print("RenderDoc MCP bridge request failed: {}".format(exc))
            traceback.print_exc()
            payload = {
                "id": request_id,
                "ok": False,
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "Unexpected qrenderdoc bridge error",
                    "recoverable": False,
                    "details": {"exception_type": type(exc).__name__},
                },
            }
        finally:
            self._remove_file(request_path)

        try:
            self._write_response(response_path, payload)
        except Exception as exc:
            print("RenderDoc MCP bridge response failed: {}".format(exc))
            traceback.print_exc()

    def _write_response(self, response_path, payload):
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if len(encoded) > MAX_RESPONSE_BYTES:
            encoded = json.dumps(
                {
                    "id": payload.get("id"),
                    "ok": False,
                    "error": BridgeError(
                        "RESPONSE_TOO_LARGE",
                        "Bridge response exceeds 16 MiB",
                    ).as_dict(),
                },
                separators=(",", ":"),
            ).encode("utf-8")
        temporary = response_path + ".tmp-{}".format(os.getpid())
        with open(temporary, "wb") as handle:
            handle.write(encoded)
        os.replace(temporary, response_path)

    def _cleanup_spool(self):
        for name in os.listdir(self.spool_dir):
            if name.endswith((REQUEST_SUFFIX, RESPONSE_SUFFIX)) or ".tmp-" in name:
                self._remove_file(os.path.join(self.spool_dir, name))

    @staticmethod
    def _remove_file(path):
        try:
            os.remove(path)
        except OSError:
            pass

    def open_capture(self, params):
        path = params.get("path")
        if not isinstance(path, str) or not path:
            raise BridgeError("INVALID_ARGUMENT", "path is required")
        path = os.path.abspath(path)
        if not os.path.isfile(path):
            raise BridgeError("CAPTURE_NOT_FOUND", "Capture does not exist", True, {"path": path})

        current = self._on_ui(self._health_ui)
        if current["capture_loaded"] and self._same_path(current["capture_path"], path):
            return self._on_ui(self._open_result_ui)

        self.capture_changed.clear()

        def begin_load():
            self.ctx.LoadCapture(path, rd.ReplayOptions(), path, False, True)

        self._on_ui(begin_load)
        deadline = time.monotonic() + self.load_timeout_seconds
        while time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            self.capture_changed.wait(min(remaining, 0.5))
            self.capture_changed.clear()
            status = self._on_ui(self._health_ui)
            if status["capture_loaded"] and self._same_path(status["capture_path"], path):
                return self._on_ui(self._open_result_ui)
            if not status["capture_loading"] and not status["capture_loaded"]:
                raise BridgeError(
                    "REPLAY_FAILED",
                    "qrenderdoc did not load the capture",
                    True,
                    {"path": path},
                )

        raise BridgeError(
            "CAPTURE_LOAD_TIMEOUT",
            "Timed out waiting for qrenderdoc to load the capture",
            True,
            {"path": path, "timeout_seconds": self.load_timeout_seconds},
        )

    def _open_result_ui(self):
        if not self.ctx.IsCaptureLoaded():
            raise BridgeError("SESSION_NOT_FOUND", "No capture is loaded", True)
        path = self.ctx.GetCaptureFilename()
        handle = self._handle_for_path(path)
        self.active_handle = handle
        frame = self.ctx.FrameInfo()
        return {
            "handle": handle,
            "api": self._api_name_ui(),
            "frame_number": int(getattr(frame, "frameNumber", 0)),
            "machine": os.environ.get("COMPUTERNAME"),
            "warnings": [],
            "path": path,
        }

    def close_capture(self, params):
        handle = params.get("handle")
        self._on_ui(lambda: self._require_handle_ui(handle))
        self.capture_changed.clear()
        self._on_ui(self.ctx.CloseCapture)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            status = self._on_ui(self._health_ui)
            if not status["capture_loaded"] and not status["capture_loading"]:
                return {"closed": True, "handle": handle}
            self.capture_changed.wait(0.1)
            self.capture_changed.clear()
        raise BridgeError("REPLAY_FAILED", "Timed out closing the capture", True)

    def list_actions(self, params):
        handle = params.get("handle")
        parent_event_id = params.get("parent_event_id")
        flatten = bool(params.get("flatten", True))
        query = params.get("query")
        kind = params.get("kind")
        cursor = params.get("cursor")
        limit = int(params.get("limit", 50))

        def collect():
            self._require_handle_ui(handle)
            actions = self._flatten_actions_ui(self.ctx.CurRootActions())
            if not flatten:
                actions = [
                    item for item in actions if item["parent_event_id"] == parent_event_id
                ]
            if query:
                folded = str(query).lower()
                actions = [item for item in actions if folded in item["name"].lower()]
            if kind:
                folded_kind = str(kind).lower()
                actions = [item for item in actions if item["kind"].lower() == folded_kind]
            try:
                offset = int(cursor) if cursor is not None else 0
            except (TypeError, ValueError) as exc:
                raise BridgeError("INVALID_ARGUMENT", "cursor must be an integer") from exc
            if offset < 0 or limit <= 0:
                raise BridgeError("INVALID_ARGUMENT", "cursor and limit must be positive")
            page = actions[offset : offset + limit]
            next_offset = offset + len(page)
            return {
                "items": page,
                "next_cursor": str(next_offset) if next_offset < len(actions) else None,
                "total": len(actions),
            }

        return self._on_ui(collect)

    def get_event(self, params):
        handle = params.get("handle")
        event_id = int(params.get("event_id", -1))

        def lookup():
            self._require_handle_ui(handle)
            for item in self._flatten_actions_ui(self.ctx.CurRootActions()):
                if item["event_id"] == event_id:
                    return {
                        "event_id": event_id,
                        "action": item,
                        "details": item.get("details", {}),
                    }
            raise BridgeError(
                "EVENT_NOT_FOUND",
                "Event {} was not found".format(event_id),
                True,
            )

        return self._on_ui(lookup)

    def inspect_event(self, params):
        handle = params.get("handle")
        event_id = int(params.get("event_id", -1))
        include = tuple(params.get("include") or DEFAULT_INSPECTION_SECTIONS)
        unknown = sorted(set(include) - set(DEFAULT_INSPECTION_SECTIONS))
        if unknown:
            raise BridgeError(
                "INVALID_ARGUMENT",
                "Unknown inspection section",
                False,
                {"unknown": unknown, "available": list(DEFAULT_INSPECTION_SECTIONS)},
            )

        def select_event():
            self._require_handle_ui(handle)
            if self.ctx.GetAction(event_id) is None:
                raise BridgeError(
                    "EVENT_NOT_FOUND",
                    "Event {} was not found".format(event_id),
                    True,
                )
            self.ctx.SetEventID([], event_id, event_id, True)

        self._on_ui(select_event)

        def inspect(controller):
            controller.SetFrameEvent(event_id, True)
            pipe = controller.GetPipelineState()
            structured = controller.GetStructuredFile()
            action = self._find_action(controller.GetRootActions(), event_id)
            sections = {}
            if "action" in include:
                sections["action"] = self._serialize_action(action, None, structured)
            if "pipeline" in include:
                sections["pipeline"] = self._serialize_pipeline(pipe)
            if "shaders" in include:
                sections["shaders"] = self._serialize_shaders(pipe)
            if "bindings" in include:
                sections["bindings"] = self._serialize_bindings(pipe)
            if "render_targets" in include:
                sections["render_targets"] = self._serialize_render_targets(pipe)
            return sections

        sections = self._on_replay(inspect)
        if "validation_messages" in include:
            sections["validation_messages"] = self._on_ui(
                lambda: self._serialize_messages_ui(event_id)
            )

        return {
            "event_id": event_id,
            "sections": sections,
            "observations": [],
            "warnings": [],
            "artifacts": [],
            "truncated": False,
        }

    def get_pipeline_state(self, params):
        handle = params.get("handle")
        event_id = int(params.get("event_id", -1))
        section = params.get("section")
        if section is not None:
            section = str(section).strip()
            if not section:
                raise BridgeError("INVALID_ARGUMENT", "section must not be empty")

        self._select_event(handle, event_id)

        def inspect(controller):
            controller.SetFrameEvent(event_id, True)
            pipe = controller.GetPipelineState()
            api, specific = self._api_pipeline_state(controller, pipe)
            sections = self._public_field_names(specific)
            if section is not None:
                if section not in sections:
                    raise BridgeError(
                        "INVALID_ARGUMENT",
                        "Unknown API-specific pipeline state section",
                        False,
                        {"unknown": section, "available": sections, "api": api},
                    )
                return {
                    "event_id": event_id,
                    "api": api,
                    "section": section,
                    "data": self._serialize_api_value(getattr(specific, section)),
                }
            return {
                "event_id": event_id,
                "api": api,
                "section": None,
                "common": self._serialize_pipeline(pipe),
                "api_specific_sections": sections,
            }

        return self._on_replay(inspect)

    def get_shader(self, params):
        handle = params.get("handle")
        event_id = int(params.get("event_id", -1))
        stage_name = str(params.get("stage", "")).strip()
        content = str(params.get("content", "reflection")).strip().lower()
        source_file_index = int(params.get("source_file_index", 0))
        target = params.get("disassembly_target")
        cursor = self._cursor_offset(params.get("cursor"))
        length = self._read_length(params.get("length", 65536))
        if content not in ("reflection", "disassembly", "source", "raw"):
            raise BridgeError(
                "INVALID_ARGUMENT",
                "content must be reflection, disassembly, source, or raw",
            )
        if source_file_index < 0:
            raise BridgeError("INVALID_ARGUMENT", "source_file_index must be non-negative")

        stage_label, stage = self._parse_shader_stage(stage_name)
        self._select_event(handle, event_id)

        def inspect(controller):
            controller.SetFrameEvent(event_id, True)
            pipe = controller.GetPipelineState()
            shader = pipe.GetShader(stage)
            reflection = pipe.GetShaderReflection(stage)
            if shader == rd.ResourceId.Null() or reflection is None:
                raise BridgeError(
                    "INVALID_ARGUMENT",
                    "No shader is bound at stage {}".format(stage_label),
                    True,
                )
            entry_point = str(pipe.GetShaderEntryPoint(stage))
            debug_info = getattr(reflection, "debugInfo", None)
            source_files = list(getattr(debug_info, "files", []))
            envelope = {
                "event_id": event_id,
                "stage": stage_label,
                "resource_id": str(shader),
                "entry_point": entry_point,
                "encoding": self._enum_name(getattr(reflection, "encoding", None)),
                "content": content,
                "available_content": ["reflection", "disassembly", "source", "raw"],
            }

            if content == "reflection":
                envelope["data"] = self._serialize_shader_reflection(reflection)
                envelope["next_cursor"] = None
                return envelope

            if content == "raw":
                raw = bytes(getattr(reflection, "rawBytes", b""))
                page = raw[cursor : cursor + length]
                next_offset = cursor + len(page)
                envelope.update(
                    {
                        "data": {"encoding": "hex", "value": page.hex()},
                        "cursor": str(cursor),
                        "next_cursor": (
                            str(next_offset) if next_offset < len(raw) else None
                        ),
                        "total": len(raw),
                    }
                )
                return envelope

            if content == "source":
                if source_file_index >= len(source_files):
                    raise BridgeError(
                        "INVALID_ARGUMENT",
                        "source_file_index is out of range",
                        False,
                        {
                            "source_file_index": source_file_index,
                            "source_file_count": len(source_files),
                        },
                    )
                source_file = source_files[source_file_index]
                text = str(getattr(source_file, "contents", ""))
                envelope["source_file_index"] = source_file_index
                envelope["filename"] = str(getattr(source_file, "filename", ""))
            else:
                targets = [str(item) for item in controller.GetDisassemblyTargets(True)]
                selected_target = str(target) if target is not None else None
                if selected_target is None:
                    if not targets:
                        raise BridgeError(
                            "REPLAY_FAILED",
                            "RenderDoc reported no shader disassembly targets",
                            True,
                        )
                    selected_target = targets[0]
                if selected_target not in targets:
                    raise BridgeError(
                        "INVALID_ARGUMENT",
                        "Unknown shader disassembly target",
                        False,
                        {"unknown": selected_target, "available": targets},
                    )
                pipeline = self._pipeline_object_for_stage(pipe, stage_label)
                text = str(
                    controller.DisassembleShader(pipeline, reflection, selected_target)
                )
                envelope["disassembly_target"] = selected_target
                envelope["disassembly_targets"] = targets

            page = text[cursor : cursor + length]
            next_offset = cursor + len(page)
            envelope.update(
                {
                    "data": page,
                    "cursor": str(cursor),
                    "next_cursor": str(next_offset) if next_offset < len(text) else None,
                    "total": len(text),
                }
            )
            return envelope

        return self._on_replay(inspect)

    def get_vertex_data(self, params):
        handle = params.get("handle")
        event_id = int(params.get("event_id", -1))
        cursor = self._cursor_offset(params.get("cursor"))
        limit = int(params.get("limit", 50))
        max_bytes = self._read_length(params.get("max_bytes", 65536))
        if limit <= 0:
            raise BridgeError("INVALID_ARGUMENT", "limit must be positive")

        self._select_event(handle, event_id)

        def inspect(controller):
            controller.SetFrameEvent(event_id, True)
            pipe = controller.GetPipelineState()
            action = self._find_action(controller.GetRootActions(), event_id)
            if action is None:
                raise BridgeError("EVENT_NOT_FOUND", "Action was not found", True)

            vertex_count = max(0, int(getattr(action, "numIndices", 0)))
            instance_count = max(1, int(getattr(action, "numInstances", 1)))
            total = vertex_count * instance_count
            if cursor > total:
                raise BridgeError(
                    "INVALID_ARGUMENT",
                    "cursor is beyond the available vertex records",
                    False,
                    {"cursor": cursor, "total": total},
                )

            attrs = list(pipe.GetVertexInputs())
            vbuffers = list(pipe.GetVBuffers())
            ibuffer = pipe.GetIBuffer()
            indexed = self._action_is_indexed(action)
            attr_metadata = [
                self._serialize_vertex_attribute(index, attr, vbuffers)
                for index, attr in enumerate(attrs)
            ]
            uv_attributes = [
                {"index": item["index"], "name": item["name"]}
                for item in attr_metadata
                if self._is_uv_name(item["name"])
            ]
            row_cost = sum(
                max(0, int(item.get("element_byte_size", 0)))
                for item in attr_metadata
                if not item.get("generic_enabled", False)
            )

            items = []
            page_bytes = 0
            page_end = min(total, cursor + limit)
            record = cursor
            while record < page_end:
                if items and page_bytes + row_cost > max_bytes:
                    break
                instance = record // vertex_count if vertex_count else 0
                draw_index = record % vertex_count if vertex_count else 0
                fetch_index = self._fetch_vertex_index(
                    controller,
                    action,
                    ibuffer,
                    indexed,
                    draw_index,
                )
                source_element = int(getattr(action, "vertexOffset", 0)) + fetch_index
                attribute_values = []
                for attr_index, attr in enumerate(attrs):
                    value = self._read_vertex_attribute(
                        controller,
                        attr_index,
                        attr,
                        vbuffers,
                        source_element,
                        instance,
                        int(getattr(action, "instanceOffset", 0)),
                    )
                    page_bytes += int(value.get("byte_length", 0))
                    attribute_values.append(value)
                items.append(
                    {
                        "record": record,
                        "draw_index": draw_index,
                        "vertex_index": source_element,
                        "instance": instance,
                        "attributes": attribute_values,
                    }
                )
                record += 1

            return {
                "event_id": event_id,
                "indexed": indexed,
                "vertex_count": vertex_count,
                "instance_count": instance_count,
                "attributes": attr_metadata,
                "uv_attributes": uv_attributes,
                "items": items,
                "cursor": str(cursor),
                "next_cursor": str(record) if record < total else None,
                "total": total,
                "page_byte_count": page_bytes,
            }

        return self._on_replay(inspect)

    def list_constant_buffers(self, params):
        handle = params.get("handle")
        event_id = int(params.get("event_id", -1))
        cursor = self._cursor_offset(params.get("cursor"))
        limit = int(params.get("limit", 50))
        if limit <= 0:
            raise BridgeError("INVALID_ARGUMENT", "limit must be positive")

        self._select_event(handle, event_id)

        def inspect(controller):
            controller.SetFrameEvent(event_id, True)
            pipe = controller.GetPipelineState()
            groups = self._constant_buffer_groups(pipe)
            if cursor > len(groups):
                raise BridgeError(
                    "INVALID_ARGUMENT",
                    "cursor is beyond the available constant-buffer groups",
                    False,
                    {"cursor": cursor, "total": len(groups)},
                )
            page = groups[cursor : cursor + limit]
            next_offset = cursor + len(page)
            return {
                "event_id": event_id,
                "items": page,
                "cursor": str(cursor),
                "next_cursor": str(next_offset) if next_offset < len(groups) else None,
                "total": len(groups),
            }

        return self._on_replay(inspect)

    def get_constant_buffer(self, params):
        handle = params.get("handle")
        event_id = int(params.get("event_id", -1))
        stage_label, stage = self._parse_shader_stage(params.get("stage", ""))
        block_index = int(params.get("block_index", -1))
        array_index = int(params.get("array_index", 0))
        raw_offset = int(params.get("raw_offset", 0))
        raw_length = self._read_length(params.get("raw_length", 65536))
        if block_index < 0 or array_index < 0 or raw_offset < 0:
            raise BridgeError(
                "INVALID_ARGUMENT",
                "block_index, array_index, and raw_offset must be non-negative",
            )

        self._select_event(handle, event_id)

        def inspect(controller):
            controller.SetFrameEvent(event_id, True)
            pipe = controller.GetPipelineState()
            reflection = pipe.GetShaderReflection(stage)
            if reflection is None:
                raise BridgeError(
                    "INVALID_ARGUMENT",
                    "No shader is bound at stage {}".format(stage_label),
                    True,
                )
            blocks = list(getattr(reflection, "constantBlocks", []))
            if block_index >= len(blocks):
                raise BridgeError(
                    "INVALID_ARGUMENT",
                    "block_index is out of range",
                    False,
                    {"block_index": block_index, "block_count": len(blocks)},
                )
            block = blocks[block_index]
            declared_array_size = int(getattr(block, "bindArraySize", 1))
            if declared_array_size > 0 and declared_array_size < 0xFFFFFFFF:
                if array_index >= declared_array_size:
                    raise BridgeError(
                        "INVALID_ARGUMENT",
                        "array_index is out of range",
                        False,
                        {
                            "array_index": array_index,
                            "declared_array_size": declared_array_size,
                        },
                    )

            bound = pipe.GetConstantBlock(stage, block_index, array_index)
            descriptor = getattr(bound, "descriptor", None)
            resource = getattr(descriptor, "resource", rd.ResourceId.Null())
            descriptor_offset = int(getattr(descriptor, "byteOffset", 0))
            descriptor_size = int(getattr(descriptor, "byteSize", 0))
            declared_size = int(getattr(block, "byteSize", 0))
            total_bytes = self._constant_buffer_size(declared_size, descriptor_size)
            buffer_backed = bool(getattr(block, "bufferBacked", False))
            resource_available = resource != rd.ResourceId.Null()
            can_decode = (not buffer_backed) or resource_available
            variables = []
            warnings = []
            if can_decode:
                pipeline = self._pipeline_object_for_stage(pipe, stage_label)
                variables = controller.GetCBufferVariableContents(
                    pipeline,
                    getattr(reflection, "resourceId", pipe.GetShader(stage)),
                    stage,
                    str(pipe.GetShaderEntryPoint(stage)),
                    block_index,
                    resource,
                    descriptor_offset,
                    total_bytes,
                )
            else:
                warnings.append("No resource is bound to this buffer-backed constant block")

            raw = {
                "available": bool(buffer_backed and resource_available),
                "encoding": "hex",
                "offset": raw_offset,
                "byte_length": 0,
                "total_bytes": total_bytes,
                "value": "",
                "next_offset": None,
            }
            if raw["available"] and raw_offset < total_bytes:
                count = min(raw_length, total_bytes - raw_offset)
                data = bytes(
                    controller.GetBufferData(
                        resource,
                        descriptor_offset + raw_offset,
                        count,
                    )
                )
                next_offset = raw_offset + len(data)
                raw.update(
                    {
                        "byte_length": len(data),
                        "value": data.hex(),
                        "next_offset": next_offset if next_offset < total_bytes else None,
                    }
                )

            metadata = self._serialize_constant_block(
                stage_label,
                block_index,
                array_index,
                block,
                bound,
            )
            metadata.update(
                {
                    "event_id": event_id,
                    "variables": [
                        self._serialize_shader_variable(variable) for variable in variables
                    ],
                    "raw": raw,
                    "warnings": warnings,
                }
            )
            return metadata

        return self._on_replay(inspect)

    def _select_event(self, handle, event_id):
        def select():
            self._require_handle_ui(handle)
            if self.ctx.GetAction(event_id) is None:
                raise BridgeError(
                    "EVENT_NOT_FOUND",
                    "Event {} was not found".format(event_id),
                    True,
                )
            self.ctx.SetEventID([], event_id, event_id, True)

        self._on_ui(select)

    def _on_ui(self, callback, timeout=30.0):
        if threading.current_thread().ident == self.ui_thread_id:
            return callback()
        done = threading.Event()
        holder = {}

        def invoke():
            try:
                holder["value"] = callback()
            except Exception as exc:
                holder["error"] = exc
            finally:
                done.set()

        self.mqt.InvokeOntoUIThread(invoke)
        if not done.wait(timeout):
            raise BridgeError("UI_TIMEOUT", "Timed out waiting for qrenderdoc UI thread", True)
        if "error" in holder:
            raise holder["error"]
        return holder.get("value")

    def _on_replay(self, callback):
        holder = {}

        def invoke(controller):
            try:
                holder["value"] = callback(controller)
            except Exception as exc:
                holder["error"] = exc

        self.ctx.Replay().BlockInvoke(invoke)
        if "error" in holder:
            raise holder["error"]
        if "value" not in holder:
            raise BridgeError("REPLAY_FAILED", "Replay callback was not executed", True)
        return holder["value"]

    def _require_handle_ui(self, handle):
        if not self.ctx.IsCaptureLoaded():
            raise BridgeError("SESSION_NOT_FOUND", "No capture is loaded in qrenderdoc", True)
        current = self._handle_for_path(self.ctx.GetCaptureFilename())
        self.active_handle = current
        if handle != current:
            raise BridgeError(
                "SESSION_NOT_FOUND",
                "qrenderdoc is displaying a different capture",
                True,
                {"requested_handle": handle, "current_handle": current},
            )

    def _api_name_ui(self):
        props = self.ctx.APIProps()
        return self._enum_name(getattr(props, "pipelineType", "Unknown"))

    def _flatten_actions_ui(self, roots):
        result = []

        def visit(actions, parent_event_id):
            for action in actions:
                item = self._serialize_action(action, parent_event_id, self.ctx.GetStructuredFile())
                result.append(item)
                visit(getattr(action, "children", []), item["event_id"])

        visit(roots, None)
        return result

    def _serialize_action(self, action, parent_event_id, structured):
        if action is None:
            raise BridgeError("EVENT_NOT_FOUND", "Action was not found", True)
        try:
            name = action.GetName(structured)
        except Exception:
            name = getattr(action, "name", getattr(action, "customName", ""))
        flags = self._flag_names(getattr(action, "flags", ""))
        details = {}
        numeric_fields = (
            "numIndices",
            "numInstances",
            "indexOffset",
            "vertexOffset",
            "instanceOffset",
            "baseVertex",
            "dispatchDimension",
            "dispatchThreadsDimension",
        )
        for field in numeric_fields:
            if hasattr(action, field):
                details[self._snake_case(field)] = self._json_value(getattr(action, field))
        children = getattr(action, "children", [])
        return {
            "event_id": int(getattr(action, "eventId", 0)),
            "name": str(name),
            "kind": self._action_kind(flags),
            "parent_event_id": parent_event_id,
            "children_count": len(children),
            "flags": flags,
            "details": details,
        }

    def _find_action(self, roots, event_id):
        for action in roots:
            if int(getattr(action, "eventId", -1)) == event_id:
                return action
            found = self._find_action(getattr(action, "children", []), event_id)
            if found is not None:
                return found
        return None

    def _serialize_pipeline(self, pipe):
        viewport = pipe.GetViewport(0)
        scissor = pipe.GetScissor(0)
        vertex_buffers = [
            self._serialize_vertex_buffer(index, value)
            for index, value in enumerate(pipe.GetVBuffers())
        ]
        vertex_inputs = [
            self._serialize_vertex_attribute(index, value, pipe.GetVBuffers())
            for index, value in enumerate(pipe.GetVertexInputs())
        ]
        color_blends = []
        for slot, blend in enumerate(pipe.GetColorBlends()):
            item = self._serialize_api_value(blend)
            if isinstance(item, dict):
                item["slot"] = slot
            color_blends.append(item)
        stencil_faces = [self._serialize_api_value(item) for item in pipe.GetStencilFaces()]
        return {
            "graphics_pipeline_object": str(pipe.GetGraphicsPipelineObject()),
            "compute_pipeline_object": str(pipe.GetComputePipelineObject()),
            "topology": self._enum_name(pipe.GetPrimitiveTopology()),
            "viewports": [
                self._fields(
                    viewport,
                    ("x", "y", "width", "height", "minDepth", "maxDepth", "enabled"),
                )
            ],
            "scissors": [
                self._fields(scissor, ("x", "y", "width", "height", "enabled"))
            ],
            "index_buffer": self._serialize_vertex_buffer(0, pipe.GetIBuffer()),
            "vertex_buffers": vertex_buffers,
            "vertex_inputs": vertex_inputs,
            "shaders": self._serialize_shaders(pipe),
            "bindings": self._serialize_bindings(pipe),
            "render_targets": self._serialize_render_targets(pipe),
            "color_blends": color_blends,
            "independent_blending": bool(pipe.IsIndependentBlendingEnabled()),
            "stencil_faces": stencil_faces,
            "restart_enabled": bool(pipe.IsRestartEnabled()),
            "restart_index": int(pipe.GetRestartIndex()),
            "multiview_broadcast_count": int(pipe.MultiviewBroadcastCount()),
        }

    def _shader_stages(self):
        candidates = (
            ("vertex", "Vertex"),
            ("hull", "Hull"),
            ("domain", "Domain"),
            ("geometry", "Geometry"),
            ("pixel", "Pixel"),
            ("compute", "Compute"),
            ("task", "Task"),
            ("mesh", "Mesh"),
            ("ray_generation", "RayGen"),
            ("intersection", "Intersection"),
            ("any_hit", "AnyHit"),
            ("closest_hit", "ClosestHit"),
            ("miss", "Miss"),
            ("callable", "Callable"),
        )
        result = []
        seen = set()
        for label, member in candidates:
            stage = getattr(rd.ShaderStage, member, None)
            if stage is not None and str(stage) not in seen:
                seen.add(str(stage))
                result.append((label, stage))
        return result

    def _serialize_shaders(self, pipe):
        shaders = []
        null_id = rd.ResourceId.Null()
        for label, stage in self._shader_stages():
            resource_id = pipe.GetShader(stage)
            if resource_id == null_id:
                continue
            reflection = pipe.GetShaderReflection(stage)
            shader = {
                "stage": label,
                "resource_id": str(resource_id),
                "entry_point": str(pipe.GetShaderEntryPoint(stage)),
            }
            if reflection is not None:
                shader["encoding"] = self._enum_name(getattr(reflection, "encoding", "Unknown"))
                shader["debug_info"] = self._fields(
                    getattr(reflection, "debugInfo", None),
                    ("entrySourceName", "encoding", "compileFlags", "files"),
                )
            shaders.append(shader)
        return shaders

    def _serialize_bindings(self, pipe):
        bindings = []
        getters = (
            ("constant_buffer", pipe.GetConstantBlocks),
            ("read_only", pipe.GetReadOnlyResources),
            ("read_write", pipe.GetReadWriteResources),
            ("sampler", pipe.GetSamplers),
        )
        for stage_name, stage in self._shader_stages():
            if pipe.GetShader(stage) == rd.ResourceId.Null():
                continue
            for binding_type, getter in getters:
                try:
                    descriptors = getter(stage, False)
                except Exception:
                    continue
                for index, descriptor in enumerate(descriptors):
                    item = self._serialize_descriptor(descriptor)
                    item.update(
                        {"stage": stage_name, "binding_type": binding_type, "index": index}
                    )
                    bindings.append(item)
        return bindings

    def _serialize_render_targets(self, pipe):
        targets = []
        for slot, descriptor in enumerate(pipe.GetOutputTargets()):
            item = self._serialize_descriptor(descriptor)
            item.update({"kind": "color", "slot": slot})
            targets.append(item)
        depth = self._serialize_descriptor(pipe.GetDepthTarget())
        if depth.get("resource_id") not in (None, str(rd.ResourceId.Null())):
            depth.update({"kind": "depth", "slot": 0})
            targets.append(depth)
        return targets

    def _serialize_descriptor(self, value):
        descriptor = getattr(value, "descriptor", value)
        access = getattr(value, "access", None)
        resource = getattr(descriptor, "resource", None)
        result = {
            "resource_id": str(resource) if resource is not None else None,
            "view_id": self._optional_resource_id(getattr(descriptor, "view", None)),
            "byte_offset": self._optional_int(getattr(descriptor, "byteOffset", None)),
            "byte_size": self._optional_int(getattr(descriptor, "byteSize", None)),
            "type": self._enum_name(getattr(descriptor, "type", None)),
            "access": self._serialize_api_value(access) if access is not None else None,
            "statically_unused": getattr(access, "staticallyUnused", None),
        }
        fmt = getattr(descriptor, "format", None)
        if fmt is not None:
            try:
                result["format"] = fmt.Name()
            except Exception:
                result["format"] = str(fmt)
        return {key: item for key, item in result.items() if item is not None}

    def _api_pipeline_state(self, controller, pipe):
        if pipe.IsCaptureD3D11():
            return "D3D11", controller.GetD3D11PipelineState()
        if pipe.IsCaptureD3D12():
            return "D3D12", controller.GetD3D12PipelineState()
        if pipe.IsCaptureGL():
            return "OpenGL", controller.GetGLPipelineState()
        if pipe.IsCaptureVK():
            return "Vulkan", controller.GetVulkanPipelineState()
        raise BridgeError("REPLAY_FAILED", "Unknown or unavailable pipeline state", True)

    @staticmethod
    def _public_field_names(value):
        if value is None:
            return []
        names = []
        for name in dir(value):
            if not name or not name[0].islower() or name in ("this", "thisown"):
                continue
            try:
                item = getattr(value, name)
            except Exception:
                continue
            if not callable(item):
                names.append(name)
        return sorted(names)

    def _serialize_api_value(self, value, depth=0, seen=None):
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        if isinstance(value, bytes):
            return {"encoding": "hex", "byte_length": len(value), "value": value.hex()}
        if isinstance(value, (list, tuple)):
            return [self._serialize_api_value(item, depth + 1, seen) for item in value]
        if isinstance(value, dict):
            return {
                str(key): self._serialize_api_value(item, depth + 1, seen)
                for key, item in value.items()
            }
        if depth >= 32:
            raise BridgeError(
                "REPLAY_FAILED",
                "Pipeline state nesting exceeds the supported depth",
                True,
            )
        if seen is None:
            seen = set()
        identity = id(value)
        if identity in seen:
            return {"reference": "cycle"}
        fields = self._public_field_names(value)
        if not fields:
            return self._enum_name(value)
        seen.add(identity)
        try:
            return {
                self._snake_case(name): self._serialize_api_value(
                    getattr(value, name), depth + 1, seen
                )
                for name in fields
            }
        finally:
            seen.remove(identity)

    def _parse_shader_stage(self, value):
        normalized = str(value).strip().lower().replace("_", "").replace("-", "")
        aliases = {
            "vs": "vertex",
            "vertex": "vertex",
            "hs": "hull",
            "hull": "hull",
            "tesscontrol": "hull",
            "ds": "domain",
            "domain": "domain",
            "tesseval": "domain",
            "gs": "geometry",
            "geometry": "geometry",
            "ps": "pixel",
            "pixel": "pixel",
            "fragment": "pixel",
            "fs": "pixel",
            "cs": "compute",
            "compute": "compute",
            "as": "task",
            "amplification": "task",
            "task": "task",
            "ms": "mesh",
            "mesh": "mesh",
            "raygen": "ray_generation",
            "raygeneration": "ray_generation",
            "intersection": "intersection",
            "anyhit": "any_hit",
            "closesthit": "closest_hit",
            "miss": "miss",
            "callable": "callable",
        }
        label = aliases.get(normalized)
        stages = dict(self._shader_stages())
        if label is None or label not in stages:
            raise BridgeError(
                "INVALID_ARGUMENT",
                "Unknown or unsupported shader stage",
                False,
                {"unknown": str(value), "available": sorted(stages)},
            )
        return label, stages[label]

    @staticmethod
    def _pipeline_object_for_stage(pipe, stage_label):
        if stage_label == "compute":
            return pipe.GetComputePipelineObject()
        return pipe.GetGraphicsPipelineObject()

    def _serialize_shader_reflection(self, reflection):
        debug_info = getattr(reflection, "debugInfo", None)
        raw = bytes(getattr(reflection, "rawBytes", b""))
        return {
            "resource_id": str(getattr(reflection, "resourceId", rd.ResourceId.Null())),
            "stage": self._enum_name(getattr(reflection, "stage", None)),
            "entry_point": str(getattr(reflection, "entryPoint", "")),
            "encoding": self._enum_name(getattr(reflection, "encoding", None)),
            "dispatch_threads_dimension": self._json_value(
                getattr(reflection, "dispatchThreadsDimension", [])
            ),
            "output_topology": self._enum_name(
                getattr(reflection, "outputTopology", None)
            ),
            "input_signature": self._serialize_api_value(
                list(getattr(reflection, "inputSignature", []))
            ),
            "output_signature": self._serialize_api_value(
                list(getattr(reflection, "outputSignature", []))
            ),
            "constant_blocks": self._serialize_api_value(
                list(getattr(reflection, "constantBlocks", []))
            ),
            "read_only_resources": self._serialize_api_value(
                list(getattr(reflection, "readOnlyResources", []))
            ),
            "read_write_resources": self._serialize_api_value(
                list(getattr(reflection, "readWriteResources", []))
            ),
            "samplers": self._serialize_api_value(
                list(getattr(reflection, "samplers", []))
            ),
            "interfaces": self._json_value(list(getattr(reflection, "interfaces", []))),
            "pointer_types": self._serialize_api_value(
                list(getattr(reflection, "pointerTypes", []))
            ),
            "ray_attributes": self._serialize_api_value(
                getattr(reflection, "rayAttributes", None)
            ),
            "ray_payload": self._serialize_api_value(getattr(reflection, "rayPayload", None)),
            "task_payload": self._serialize_api_value(
                getattr(reflection, "taskPayload", None)
            ),
            "debug_info": self._serialize_shader_debug_info(debug_info),
            "raw_byte_size": len(raw),
        }

    def _serialize_shader_debug_info(self, debug_info):
        if debug_info is None:
            return None
        files = list(getattr(debug_info, "files", []))
        return {
            "entry_source_name": str(getattr(debug_info, "entrySourceName", "")),
            "encoding": self._enum_name(getattr(debug_info, "encoding", None)),
            "compiler": self._enum_name(getattr(debug_info, "compiler", None)),
            "compile_flags": self._serialize_api_value(
                getattr(debug_info, "compileFlags", None)
            ),
            "debuggable": bool(getattr(debug_info, "debuggable", False)),
            "debug_status": str(getattr(debug_info, "debugStatus", "")),
            "source_debug_information": bool(
                getattr(debug_info, "sourceDebugInformation", False)
            ),
            "debug_info_loading_log": str(
                getattr(debug_info, "debugInfoLoadingLog", "")
            ),
            "edit_base_file": int(getattr(debug_info, "editBaseFile", -1)),
            "entry_location": self._serialize_api_value(
                getattr(debug_info, "entryLocation", None)
            ),
            "source_files": [
                {
                    "index": index,
                    "filename": str(getattr(item, "filename", "")),
                    "character_count": len(str(getattr(item, "contents", ""))),
                }
                for index, item in enumerate(files)
            ],
        }

    def _serialize_vertex_buffer(self, index, value):
        return {
            "index": index,
            "resource_id": str(getattr(value, "resourceId", rd.ResourceId.Null())),
            "byte_offset": int(getattr(value, "byteOffset", 0)),
            "byte_size": int(getattr(value, "byteSize", 0)),
            "byte_stride": int(getattr(value, "byteStride", 0)),
        }

    def _serialize_vertex_attribute(self, index, attr, vertex_buffers):
        slot = int(getattr(attr, "vertexBuffer", 0))
        buffer_info = None
        if 0 <= slot < len(vertex_buffers):
            buffer_info = self._serialize_vertex_buffer(slot, vertex_buffers[slot])
        fmt = getattr(attr, "format", None)
        return {
            "index": index,
            "name": str(getattr(attr, "name", "")),
            "used": bool(getattr(attr, "used", False)),
            "vertex_buffer": slot,
            "byte_offset": int(getattr(attr, "byteOffset", 0)),
            "per_instance": bool(getattr(attr, "perInstance", False)),
            "instance_rate": int(getattr(attr, "instanceRate", 1)),
            "generic_enabled": bool(getattr(attr, "genericEnabled", False)),
            "float_cast_wrong": bool(getattr(attr, "floatCastWrong", False)),
            "format": self._serialize_format(fmt),
            "element_byte_size": int(fmt.ElementSize()) if fmt is not None else 0,
            "buffer": buffer_info,
        }

    def _serialize_format(self, fmt):
        if fmt is None:
            return None
        try:
            name = fmt.Name()
        except Exception:
            name = str(fmt)
        return {
            "name": str(name),
            "type": self._enum_name(getattr(fmt, "type", None)),
            "component_type": self._enum_name(getattr(fmt, "compType", None)),
            "component_count": int(getattr(fmt, "compCount", 0)),
            "component_byte_width": int(getattr(fmt, "compByteWidth", 0)),
            "element_byte_size": int(fmt.ElementSize()),
            "bgra_order": bool(fmt.BGRAOrder()),
            "special": bool(fmt.Special()),
        }

    def _serialize_pixel_value(self, value, fmt):
        component_type = self._enum_name(getattr(fmt, "compType", None))
        component_count = int(getattr(fmt, "compCount", 4))
        if component_type in ("Float", "UNorm", "SNorm", "UScaled", "SScaled"):
            values = list(getattr(value, "floatValue", []))
        elif component_type == "SInt":
            values = list(getattr(value, "intValue", []))
        else:
            values = list(getattr(value, "uintValue", []))
        return values[:component_count]

    @staticmethod
    def _action_is_indexed(action):
        indexed = getattr(rd.ActionFlags, "Indexed", None)
        if indexed is None:
            return "indexed" in str(getattr(action, "flags", "")).lower()
        try:
            return bool(getattr(action, "flags", 0) & indexed)
        except Exception:
            return "indexed" in str(getattr(action, "flags", "")).lower()

    def _fetch_vertex_index(self, controller, action, ibuffer, indexed, draw_index):
        if not indexed:
            return draw_index
        stride = int(getattr(ibuffer, "byteStride", 0))
        if stride not in (1, 2, 4):
            raise BridgeError(
                "REPLAY_FAILED",
                "Indexed draw has an unsupported index byte stride",
                True,
                {"byte_stride": stride},
            )
        resource = getattr(ibuffer, "resourceId", rd.ResourceId.Null())
        if resource == rd.ResourceId.Null():
            raise BridgeError("REPLAY_FAILED", "Indexed draw has no index buffer", True)
        offset = int(getattr(ibuffer, "byteOffset", 0))
        offset += (int(getattr(action, "indexOffset", 0)) + draw_index) * stride
        data = bytes(controller.GetBufferData(resource, offset, stride))
        if len(data) < stride:
            raise BridgeError(
                "REPLAY_FAILED",
                "Index buffer ended before the requested vertex",
                True,
            )
        character = {1: "B", 2: "H", 4: "I"}[stride]
        value = struct.unpack_from("<" + character, data, 0)[0]
        return int(value) + int(getattr(action, "baseVertex", 0))

    def _read_vertex_attribute(
        self,
        controller,
        attr_index,
        attr,
        vertex_buffers,
        vertex_element,
        instance,
        instance_offset,
    ):
        name = str(getattr(attr, "name", ""))
        fmt = getattr(attr, "format", None)
        result = {"index": attr_index, "name": name}
        if bool(getattr(attr, "genericEnabled", False)):
            result.update(
                {
                    "source": "generic",
                    "value": self._serialize_pixel_value(
                        getattr(attr, "genericValue", None), fmt
                    ),
                    "raw_hex": None,
                    "byte_length": 0,
                }
            )
            return result

        slot = int(getattr(attr, "vertexBuffer", 0))
        if slot < 0 or slot >= len(vertex_buffers):
            result.update(
                {
                    "source": "vertex_buffer",
                    "value": None,
                    "raw_hex": None,
                    "byte_length": 0,
                    "error": "Vertex buffer slot is out of range",
                }
            )
            return result
        vertex_buffer = vertex_buffers[slot]
        resource = getattr(vertex_buffer, "resourceId", rd.ResourceId.Null())
        if resource == rd.ResourceId.Null():
            result.update(
                {
                    "source": "vertex_buffer",
                    "value": None,
                    "raw_hex": None,
                    "byte_length": 0,
                    "error": "No vertex buffer is bound",
                }
            )
            return result

        per_instance = bool(getattr(attr, "perInstance", False))
        if per_instance:
            rate = max(1, int(getattr(attr, "instanceRate", 1)))
            source_element = (instance_offset + instance) // rate
        else:
            source_element = vertex_element
        element_size = int(fmt.ElementSize()) if fmt is not None else 0
        stride = int(getattr(vertex_buffer, "byteStride", 0)) or element_size
        byte_offset = int(getattr(vertex_buffer, "byteOffset", 0))
        byte_offset += int(getattr(attr, "byteOffset", 0)) + source_element * stride
        data = bytes(controller.GetBufferData(resource, byte_offset, element_size))
        result.update(
            {
                "source": "instance_buffer" if per_instance else "vertex_buffer",
                "source_element": source_element,
                "resource_id": str(resource),
                "byte_offset": byte_offset,
                "byte_length": len(data),
                "raw_hex": data.hex(),
                "value": self._decode_vertex_data(fmt, data),
            }
        )
        if len(data) < element_size:
            result["error"] = "Vertex buffer ended before the complete attribute value"
        elif result["value"] is None:
            result["decode_warning"] = (
                "Format is preserved in raw_hex but has no scalar JSON decoder"
            )
        return result

    def _decode_vertex_data(self, fmt, data):
        if fmt is None:
            return None
        element_size = int(fmt.ElementSize())
        if len(data) < element_size:
            return None
        if bool(fmt.Special()):
            return self._decode_packed_vertex_data(fmt, data)

        count = int(getattr(fmt, "compCount", 0))
        width = int(getattr(fmt, "compByteWidth", 0))
        component_type = self._enum_name(getattr(fmt, "compType", None))
        unsigned_chars = {1: "B", 2: "H", 4: "I", 8: "Q"}
        signed_chars = {1: "b", 2: "h", 4: "i", 8: "q"}
        float_chars = {2: "e", 4: "f", 8: "d"}
        if component_type == "Float":
            character = float_chars.get(width)
        elif component_type in ("SInt", "SNorm", "SScaled"):
            character = signed_chars.get(width)
        else:
            character = unsigned_chars.get(width)
        if character is None or count <= 0:
            return None
        values = list(struct.unpack_from("<" + str(count) + character, data, 0))
        if component_type in ("UNorm", "UNormSRGB"):
            divisor = float((1 << (width * 8)) - 1)
            values = [float(item) / divisor for item in values]
        elif component_type == "SNorm":
            minimum = -(1 << (width * 8 - 1))
            divisor = float((1 << (width * 8 - 1)) - 1)
            values = [-1.0 if item == minimum else float(item) / divisor for item in values]
        elif component_type in ("UScaled", "SScaled"):
            values = [float(item) for item in values]
        if bool(fmt.BGRAOrder()) and len(values) == 4:
            values = [values[2], values[1], values[0], values[3]]
        return values

    def _decode_packed_vertex_data(self, fmt, data):
        format_type = self._enum_name(getattr(fmt, "type", None))
        component_type = self._enum_name(getattr(fmt, "compType", None))
        if format_type == "R10G10B10A2":
            packed = struct.unpack_from("<I", data, 0)[0]
            values = [packed & 0x3FF, (packed >> 10) & 0x3FF, (packed >> 20) & 0x3FF]
            values.append((packed >> 30) & 0x3)
            if component_type in ("UNorm", "UNormSRGB"):
                values = [
                    values[0] / 1023.0,
                    values[1] / 1023.0,
                    values[2] / 1023.0,
                    values[3] / 3.0,
                ]
            return values
        layouts = {
            "R5G6B5": (5, 6, 5),
            "R5G5B5A1": (5, 5, 5, 1),
            "R4G4B4A4": (4, 4, 4, 4),
            "R4G4": (4, 4),
        }
        bits = layouts.get(format_type)
        if bits is None:
            return None
        packed = int.from_bytes(data[: int(fmt.ElementSize())], "little")
        values = []
        shift = 0
        for width in bits:
            mask = (1 << width) - 1
            value = (packed >> shift) & mask
            if component_type in ("UNorm", "UNormSRGB"):
                value = float(value) / float(mask)
            values.append(value)
            shift += width
        if bool(fmt.BGRAOrder()) and len(values) == 4:
            values = [values[2], values[1], values[0], values[3]]
        return values

    @staticmethod
    def _is_uv_name(name):
        folded = str(name).lower()
        return "texcoord" in folded or folded == "uv" or folded.startswith("uv_")

    def _constant_buffer_groups(self, pipe):
        groups = []
        for stage_label, stage in self._shader_stages():
            reflection = pipe.GetShaderReflection(stage)
            if reflection is None:
                continue
            blocks = list(getattr(reflection, "constantBlocks", []))
            seen = set()
            try:
                bound_blocks = list(pipe.GetConstantBlocks(stage, False))
            except Exception:
                bound_blocks = []
            for bound in bound_blocks:
                access = getattr(bound, "access", None)
                try:
                    block_index = int(getattr(access, "index", -1))
                    array_index = int(getattr(access, "arrayElement", 0))
                except (TypeError, ValueError):
                    continue
                if block_index < 0 or block_index >= len(blocks):
                    continue
                key = (block_index, array_index)
                if key in seen:
                    continue
                seen.add(key)
                groups.append(
                    self._serialize_constant_block(
                        stage_label,
                        block_index,
                        array_index,
                        blocks[block_index],
                        bound,
                    )
                )
            for block_index, block in enumerate(blocks):
                if any(key[0] == block_index for key in seen):
                    continue
                try:
                    bound = pipe.GetConstantBlock(stage, block_index, 0)
                except Exception:
                    bound = None
                groups.append(
                    self._serialize_constant_block(
                        stage_label, block_index, 0, block, bound
                    )
                )
        return groups

    def _serialize_constant_block(
        self, stage_label, block_index, array_index, block, bound
    ):
        descriptor = getattr(bound, "descriptor", None)
        resource = getattr(descriptor, "resource", rd.ResourceId.Null())
        buffer_backed = bool(getattr(block, "bufferBacked", False))
        return {
            "stage": stage_label,
            "block_index": block_index,
            "array_index": array_index,
            "name": str(getattr(block, "name", "")),
            "byte_size": int(getattr(block, "byteSize", 0)),
            "declared_array_size": int(getattr(block, "bindArraySize", 1)),
            "buffer_backed": buffer_backed,
            "inline_data_bytes": bool(getattr(block, "inlineDataBytes", False)),
            "compile_constants": bool(getattr(block, "compileConstants", False)),
            "fixed_bind_set_or_space": int(getattr(block, "fixedBindSetOrSpace", 0)),
            "fixed_bind_number": int(getattr(block, "fixedBindNumber", 0)),
            "resource_id": str(resource),
            "available": bool((not buffer_backed) or resource != rd.ResourceId.Null()),
            "descriptor": self._serialize_descriptor(bound) if bound is not None else None,
        }

    def _serialize_shader_variable(self, variable):
        members = list(getattr(variable, "members", []))
        return {
            "name": str(getattr(variable, "name", "")),
            "type": self._enum_name(getattr(variable, "type", None)),
            "rows": int(getattr(variable, "rows", 0)),
            "columns": int(getattr(variable, "columns", 0)),
            "flags": self._flag_names(getattr(variable, "flags", "")),
            "value": None if members else self._shader_variable_value(variable),
            "members": [self._serialize_shader_variable(item) for item in members],
        }

    def _shader_variable_value(self, variable):
        value = getattr(variable, "value", None)
        variable_type = self._enum_name(getattr(variable, "type", None))
        count = max(
            1,
            int(getattr(variable, "rows", 0)) * int(getattr(variable, "columns", 0)),
        )
        fields = {
            "Float": "f32v",
            "Double": "f64v",
            "Half": "f16v",
            "SInt": "s32v",
            "UInt": "u32v",
            "SShort": "s16v",
            "UShort": "u16v",
            "SLong": "s64v",
            "ULong": "u64v",
            "SByte": "s8v",
            "UByte": "u8v",
            "Bool": "u32v",
            "Enum": "u32v",
        }
        field = fields.get(variable_type)
        if field is not None and value is not None:
            items = list(getattr(value, field, []))[:count]
            if variable_type == "Bool":
                return [bool(item) for item in items]
            return items
        if variable_type == "GPUPointer":
            try:
                return self._serialize_api_value(variable.GetPointer())
            except Exception:
                return None
        return self._serialize_api_value(value)

    @staticmethod
    def _constant_buffer_size(declared_size, descriptor_size):
        valid_descriptor_size = 0 < descriptor_size < (1 << 63)
        if declared_size > 0 and valid_descriptor_size:
            return min(declared_size, descriptor_size)
        if declared_size > 0:
            return declared_size
        return descriptor_size if valid_descriptor_size else 0

    @staticmethod
    def _cursor_offset(cursor):
        try:
            offset = int(cursor) if cursor is not None else 0
        except (TypeError, ValueError) as exc:
            raise BridgeError("INVALID_ARGUMENT", "cursor must be an integer") from exc
        if offset < 0:
            raise BridgeError("INVALID_ARGUMENT", "cursor must be non-negative")
        return offset

    @staticmethod
    def _read_length(value):
        try:
            length = int(value)
        except (TypeError, ValueError) as exc:
            raise BridgeError("INVALID_ARGUMENT", "length must be an integer") from exc
        if length <= 0 or length > 1024 * 1024:
            raise BridgeError(
                "INVALID_ARGUMENT",
                "length must be between 1 and 1048576 bytes",
            )
        return length

    def _serialize_messages_ui(self, event_id):
        messages = []
        for message in self.ctx.DebugMessages():
            message_event = int(getattr(message, "eventId", 0))
            if message_event not in (0, event_id):
                continue
            messages.append(
                self._fields(
                    message,
                    ("eventId", "messageId", "source", "category", "severity", "description"),
                )
            )
        return messages

    @staticmethod
    def _handle_for_path(path):
        normalized = os.path.normcase(os.path.abspath(path)).encode("utf-8")
        return "ui_{}".format(hashlib.sha256(normalized).hexdigest()[:16])

    @staticmethod
    def _same_path(left, right):
        return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))

    @staticmethod
    def _enum_name(value):
        if value is None:
            return None
        text = str(value)
        return text.split(".")[-1] if "." in text else text

    def _fields(self, value, names):
        if value is None:
            return {}
        result = {}
        for name in names:
            if hasattr(value, name):
                result[self._snake_case(name)] = self._json_value(getattr(value, name))
        return result

    def _json_value(self, value):
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        if isinstance(value, (list, tuple)):
            return [self._json_value(item) for item in value]
        return self._enum_name(value)

    @staticmethod
    def _optional_resource_id(value):
        return str(value) if value is not None else None

    @staticmethod
    def _optional_int(value):
        return int(value) if value is not None else None

    @staticmethod
    def _flag_names(flags):
        text = str(flags)
        if not text:
            return []
        result = []
        for item in text.replace(",", "|").split("|"):
            item = item.strip()
            if not item:
                continue
            result.append(item.split(".")[-1])
        return result

    @staticmethod
    def _action_kind(flags):
        folded = {item.lower() for item in flags}
        if "drawcall" in folded:
            return "draw"
        if "dispatch" in folded or "meshdispatch" in folded:
            return "dispatch"
        if "copy" in folded or "resolve" in folded:
            return "copy"
        if "clear" in folded:
            return "clear"
        if "present" in folded:
            return "present"
        if "pushmarker" in folded or "setmarker" in folded:
            return "marker"
        return "action"

    @staticmethod
    def _snake_case(name):
        output = []
        for index, char in enumerate(name):
            if char.isupper() and index > 0:
                output.append("_")
            output.append(char.lower())
        return "".join(output)
