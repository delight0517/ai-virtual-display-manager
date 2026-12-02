import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid
import zlib

from core import lab_session_backend as lab
from core.png_capture import encode_bgra_png, validate_encoded_png
from core.runtime_packet import PROTOCOL_VERSION as PACKET_PROTOCOL_VERSION
from core.runtime_packet import encode_runtime_packet
from modules.manager_cli import module as manager_cli
from modules.task_session_runtime import module as runtime
from tools import vdmctl

REPO_ROOT = Path(__file__).resolve().parents[1]
VDM_MCP_PATH = REPO_ROOT / "mcp" / "vdm-mcp.py"


def _load_vdm_mcp():
    spec = importlib.util.spec_from_file_location("test_vdm_mcp_mod", VDM_MCP_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_sample_png(width=16, height=12, *, filter0=True):
    # At least 3 distinct opaque colors so require_contentful_bgra_capture passes.
    buf = bytearray(width * height * 4)
    for y in range(height):
        for x in range(width):
            off = (y * width + x) * 4
            if x < width // 3:
                b, g, r = 20, 40, 200
            elif x < (2 * width) // 3:
                b, g, r = 30, 180, 50
            else:
                b, g, r = 220, 90, 20 + (y * 10) % 100
            buf[off:off + 4] = bytes((b, g, r, 255))
    if filter0:
        return encode_bgra_png(bytes(buf), width, height)
    # Emit a non-canonical filter-1 RGBA PNG + pHYs chunk to test normalization.
    row_stride = width * 4
    raw = bytearray()
    for y in range(height):
        raw.append(1)  # Sub filter
        row_rgba = bytearray()
        for x in range(width):
            off = (y * width + x) * 4
            b, g, r, a = buf[off:off + 4]
            row_rgba.extend((r, g, b, a))
        filtered = bytearray(row_stride)
        for i in range(row_stride):
            left = row_rgba[i - 4] if i >= 4 else 0
            filtered[i] = (row_rgba[i] - left) & 0xFF
        raw.extend(filtered)

    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + chunk(b"pHYs", struct.pack(">IIB", 2835, 2835, 1))
        + chunk(b"IDAT", zlib.compress(bytes(raw), level=6))
        + chunk(b"IEND", b"")
    )


def _private_spec(app_id, *, arguments=("--profile={VDM_TASK_PROFILE}",), actions=("ping_window", "inspect_controls")):
    acts = tuple(
        runtime.TargetActionDescriptor(a, "Window", app_id, "Responsive", "True")
        for a in actions
    )
    launch = runtime.TargetLaunchDescriptor(
        executable_path=sys.executable,
        executable_sha256="0" * 64,
        arguments=arguments,
        working_directory=str(Path(sys.executable).parent),
        window_class_names=("GHOST_WindowClass",),
        actions=acts,
    )
    return runtime.TargetSpec(
        app_id=app_id,
        action_ids=launch.action_ids,
        launch=launch,
        minimum_output_count=0,
        maximum_output_count=0,
        output_profiles=frozenset({"private"}),
        isolation_mode="private_desktop",
    )


class LegacyBackend:
    def start(self, target, session_id, *, output_request=None, timeout_seconds=15):
        return runtime.TargetHandle("legacy-opaque", "legacy_desktop", 101, 202, True, True, True)

    def observe(self, handle, *, timeout_seconds=15):
        return runtime.Observation(_make_sample_png(), {"mode": "legacy"})

    def act(self, handle, action_id, *, timeout_seconds=15):
        return {"performed": True, "action_id": action_id}

    def stop(self, handle, *, timeout_seconds=15):
        return runtime.StopReceipt(True, True, True, True, True)


class ModernLabFakeBackend:
    def __init__(self):
        self.calls = []

    @staticmethod
    def timeouts_for(target_app_id):
        if target_app_id == "blender_5_2_5":
            return {"startup_timeout_seconds": 45, "action_timeout_seconds": 60, "idle_timeout_seconds": 1800}
        return None

    def start(self, target, session_id, *, output_request=None, timeout_seconds=15, launch_options=None):
        self.calls.append(("start", timeout_seconds, launch_options))
        return runtime.TargetHandle("lab-opaque", "lab_backend", 303, 404, True, True, True)

    def observe(self, handle, *, timeout_seconds=15, options=None):
        self.calls.append(("observe", timeout_seconds, options))
        return runtime.Observation(_make_sample_png(), {"mode": "lab", "options": options})

    def act(self, handle, action_id, *, timeout_seconds=15, params=None):
        self.calls.append(("act", action_id, timeout_seconds, params))
        return {"performed": True, "action_id": action_id, "params": params}

    def stop(self, handle, *, timeout_seconds=15):
        self.calls.append(("stop", timeout_seconds))
        return runtime.StopReceipt(True, True, True, True, True)


class ConfiguredLabBackendIntegrityTests(unittest.TestCase):
    def test_configured_lab_backend_verifies_real_file(self):
        mod = runtime._configured_lab_backend()
        self.assertIsNotNone(mod)
        self.assertEqual(mod.BACKEND_ID, lab.BACKEND_ID)

    def test_configured_lab_backend_fails_closed_on_tampered_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            mod_dir = fake_root / "modules" / "task_session_runtime"
            mod_dir.mkdir(parents=True)
            (fake_root / "core").mkdir()
            (fake_root / "core" / "lab_session_backend.py").write_bytes(b"print('ok')\n")
            (fake_root / "module-registry.json").write_text(
                json.dumps({
                    "labBackend": {
                        "schemaVersion": 1,
                        "path": "core/lab_session_backend.py",
                        "sha256": "f" * 64,
                    }
                }),
                encoding="utf-8",
            )
            fake_mod = mod_dir / "module.py"
            fake_mod.write_text("# marker\n", encoding="utf-8")
            with patch.object(runtime, "__file__", str(fake_mod)):
                with self.assertRaisesRegex(RuntimeError, "LAB_BACKEND_INTEGRITY"):
                    runtime._configured_lab_backend()


class RuntimeOwnerAndFieldsTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.clock = lambda: self.now

    def _start_req(self, owner, target_id="blender_5_2_5", **extra):
        req = {
            "protocol_version": runtime.PROTOCOL_VERSION,
            "request_id": str(uuid.uuid4()),
            "action": "start",
            "owner_id": owner,
            "target_app_id": target_id,
            "confirmed": True,
            "output_request": {"output_count": 0, "profile": "private"},
        }
        req.update(extra)
        return req

    def test_owner_capacity_32_evicts_idle_lru_and_retains_active(self):
        spec = _private_spec("blender_5_2_5", actions=("ping_window", "exec_python"))
        backend = ModernLabFakeBackend()
        rt = runtime.TaskSessionRuntime(
            backend=backend,
            target_registry={"blender_5_2_5": spec},
            clock=self.clock,
            watchdog_interval=0,
        )
        rt.init()
        try:
            sessions = []
            # Fill 32 owner slots cleanly.
            for idx in range(runtime.MAX_OWNER_SESSIONS):
                self.now += 1.0
                owner = f"owner_{idx:02d}"
                res = rt.handle_request(self._start_req(owner))
                self.assertEqual(res["state"], "ready", res)
                sessions.append((owner, res["session_id"]))

            # All 32 active -> 33rd must fail closed with OWNER_CAPACITY_REACHED.
            self.now += 1.0
            blocked = rt.handle_request(self._start_req("owner_overflow"))
            self.assertEqual(blocked["state"], "failed")
            self.assertEqual(blocked["error_code"], "OWNER_CAPACITY_REACHED")

            # Stop owner_05 (idle, least-recently-used among idle owners since owner_00..04 stay active).
            stop_res = rt.handle_request({
                "protocol_version": runtime.PROTOCOL_VERSION,
                "request_id": str(uuid.uuid4()),
                "action": "stop",
                "owner_id": "owner_05",
                "session_id": sessions[5][1],
            })
            self.assertEqual(stop_res["state"], "stopped")

            # Also stop owner_02 later so owner_05 has older last_used than owner_02.
            self.now += 10.0
            rt.handle_request({
                "protocol_version": runtime.PROTOCOL_VERSION,
                "request_id": str(uuid.uuid4()),
                "action": "stop",
                "owner_id": "owner_02",
                "session_id": sessions[2][1],
            })

            # Adding owner_33 should evict oldest idle owner (owner_05), keeping owner_02 and all active owners.
            self.now += 1.0
            new_res = rt.handle_request(self._start_req("owner_33"))
            self.assertEqual(new_res["state"], "ready", new_res)
            status = rt.refresh()
            self.assertEqual(status["owner_capacity"], 32)
            self.assertNotIn("owner_05", status["owner_sessions"])
            self.assertIn("owner_02", status["owner_sessions"])
            self.assertIn("owner_33", status["owner_sessions"])
        finally:
            rt.dispose()

    def test_optional_fields_validated_and_forwarded_with_legacy_compat(self):
        legacy_spec = _private_spec("only_chat_qa")
        lab_spec = _private_spec("blender_5_2_5", actions=("ping_window", "exec_python"))

        # Legacy backend: accepts normal calls cleanly, ignores optional kwargs via inspect.signature
        rt_legacy = runtime.TaskSessionRuntime(
            backend=LegacyBackend(),
            target_registry={"only_chat_qa": legacy_spec},
            watchdog_interval=0,
        )
        rt_legacy.init()
        try:
            start_res = rt_legacy.handle_request(
                self._start_req("o1", target_id="only_chat_qa", launch_options={"width": 1280})
            )
            self.assertEqual(start_res["state"], "ready")
            obs_res = rt_legacy.handle_request({
                "protocol_version": runtime.PROTOCOL_VERSION,
                "request_id": str(uuid.uuid4()),
                "action": "observe",
                "owner_id": "o1",
                "session_id": start_res["session_id"],
                "options": {"mode": "auto"},
            })
            self.assertEqual(obs_res["state"], "running")

            # Reject non-dict optional field.
            bad = rt_legacy.handle_request(
                self._start_req("o2", target_id="only_chat_qa", launch_options="bad")
            )
            self.assertEqual(bad["error_code"], "REQUEST_INVALID")
        finally:
            rt_legacy.dispose()

        # Modern backend: receives optional dicts and per-target timeouts.
        modern = ModernLabFakeBackend()
        rt_modern = runtime.TaskSessionRuntime(
            backend=modern,
            target_registry={"blender_5_2_5": lab_spec},
            watchdog_interval=0,
        )
        rt_modern.init()
        try:
            sres = rt_modern.handle_request(
                self._start_req("m1", launch_options={"width": 1440, "height": 900})
            )
            sid = sres["session_id"]
            rt_modern.handle_request({
                "protocol_version": runtime.PROTOCOL_VERSION,
                "request_id": str(uuid.uuid4()),
                "action": "observe",
                "owner_id": "m1",
                "session_id": sid,
                "options": {"mode": "app_native"},
            })
            ares = rt_modern.handle_request({
                "protocol_version": runtime.PROTOCOL_VERSION,
                "request_id": str(uuid.uuid4()),
                "action": "act",
                "owner_id": "m1",
                "session_id": sid,
                "action_id": "exec_python",
                "params": {"code": "result = 42", "timeout_seconds": 90},
            })
            self.assertEqual(ares["state"], "running")
            self.assertEqual(modern.calls[0], ("start", 45, {"width": 1440, "height": 900}))
            self.assertEqual(modern.calls[1], ("observe", 60, {"mode": "app_native"}))
            self.assertEqual(modern.calls[2], ("act", "exec_python", 90, {"code": "result = 42", "timeout_seconds": 90}))
        finally:
            rt_modern.dispose()

    def test_failed_handleless_session_cleanup_preserves_start_cleanup_unverified(self):
        class BrokenStartBackend:
            def start(self, target, session_id, *, output_request=None, timeout_seconds=15):
                raise ValueError("unexpected")

            def stop(self, handle, *, timeout_seconds=15):
                return runtime.StopReceipt(True, True, True, True, True)

        class NotAHandleBackend:
            def start(self, target, session_id, *, output_request=None, timeout_seconds=15):
                return "not-a-handle"

            def stop(self, handle, *, timeout_seconds=15):
                return runtime.StopReceipt(True, True, True, True, True)

        spec = _private_spec("only_chat_qa")
        rt1 = runtime.TaskSessionRuntime(backend=BrokenStartBackend(), target_registry={"only_chat_qa": spec}, watchdog_interval=0)
        rt1.init()
        res1 = rt1.handle_request({
            "protocol_version": runtime.PROTOCOL_VERSION,
            "request_id": str(uuid.uuid4()),
            "action": "start",
            "target_app_id": "only_chat_qa",
            "confirmed": True,
            "output_request": {"output_count": 0, "profile": "private"},
        })
        self.assertEqual(res1["error_code"], "START_CLEANUP_UNVERIFIED")
        stop1 = rt1.handle_request({
            "protocol_version": runtime.PROTOCOL_VERSION,
            "request_id": str(uuid.uuid4()),
            "action": "stop",
            "session_id": res1["session_id"],
        })
        self.assertEqual(stop1["state"], "failed")
        self.assertEqual(stop1["error_code"], "CLEANUP_UNVERIFIED")

        rt2 = runtime.TaskSessionRuntime(backend=NotAHandleBackend(), target_registry={"only_chat_qa": spec}, watchdog_interval=0)
        rt2.init()
        res2 = rt2.handle_request({
            "protocol_version": runtime.PROTOCOL_VERSION,
            "request_id": str(uuid.uuid4()),
            "action": "start",
            "target_app_id": "only_chat_qa",
            "confirmed": True,
            "output_request": {"output_count": 0, "profile": "private"},
        })
        self.assertEqual(res2["error_code"], "TARGET_ISOLATION_UNVERIFIED")
        stop2 = rt2.handle_request({
            "protocol_version": runtime.PROTOCOL_VERSION,
            "request_id": str(uuid.uuid4()),
            "action": "stop",
            "session_id": res2["session_id"],
        })
        self.assertEqual(stop2["state"], "stopped")
        self.assertTrue(stop2["stop_receipt"]["stopped"])


class LabBackendAndCompositeTests(unittest.TestCase):
    def test_normalize_png_handles_filter1_chunks_and_crop(self):
        non_canonical = _make_sample_png(24, 18, filter0=False)
        out_png, w, h, colors = lab._normalize_png_to_vdm(non_canonical, crop=[2, 2, 18, 12])
        self.assertEqual((w, h), (18, 12))
        self.assertGreaterEqual(colors, 3)
        vw, vh = validate_encoded_png(out_png)
        self.assertEqual((vw, vh), (18, 12))

    def test_build_lab_targets_and_composite_routing(self):
        targets = lab.build_lab_targets(runtime)
        # On this dev machine with Blender/Painter installed, lab targets attest by SHA-256 and carry {VDM_TASK_PROFILE}.
        for tid, spec in targets.items():
            self.assertEqual(spec.isolation_mode, "private_desktop")
            self.assertTrue(any(lab.TASK_PROFILE_TOKEN in a for a in spec.launch.arguments))
            self.assertIn("exec_python", spec.action_ids)
        default_backend = LegacyBackend()
        composite = lab.wrap_backend(default_backend, targets, runtime)
        self.assertIsNone(composite.timeouts_for("only_chat_qa"))
        if "blender_5_2_5" in targets:
            self.assertGreater(composite.timeouts_for("blender_5_2_5")["startup_timeout_seconds"], 15)


class CliAndMcpTests(unittest.TestCase):
    def test_manager_cli_forwards_optional_lab_dicts(self):
        captured = []
        cli = manager_cli.ManagerCliModule(
            clock=lambda: 1000.0,
            id_factory=lambda: uuid.uuid4().hex,
        )
        cli._dispatcher = cli._dispatch_command
        cli._status_reader = lambda: {}
        cli._topology_reader = lambda: {"topology_verified": True, "displays": []}
        cli._pool_status = lambda: {"state": "off"}
        cli._pool_begin = lambda p: p
        cli._pool_stop = lambda: {}
        cli._window_reader = lambda: {"windows": []}

        def fake_task_action(action, req):
            captured.append((action, req))
            return {"state": "running", "echo": req}

        cli._task_action = fake_task_action
        cli._accepting = True

        rep = cli._handle_request({
            "protocol_version": 1,
            "request_id": str(uuid.uuid4()),
            "issued_at_ms": 1000 * 1000,
            "command": "task.start",
            "arguments": {
                "target_app_id": "blender_5_2_5",
                "confirmed": True,
                "output_count": 0,
                "profile": "private",
                "launch_options": {"width": 1280, "height": 720},
            },
        })
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(captured[0][1]["launch_options"], {"width": 1280, "height": 720})

        bad_rep = cli._handle_request({
            "protocol_version": 1,
            "request_id": str(uuid.uuid4()),
            "issued_at_ms": 1000 * 1000,
            "command": "task.act",
            "arguments": {
                "session_id": str(uuid.uuid4()),
                "action_id": "exec_python",
                "params": "not-a-dict",
            },
        })
        self.assertFalse(bad_rep["ok"])
        self.assertEqual(bad_rep["error_code"], "ARGUMENT_INVALID")

    def test_vdmctl_flags_stdin_and_ascii_stdout(self):
        parser = vdmctl.build_parser()
        parsed_start = parser.parse_args([
            "task", "start", "--target", "blender_5_2_5", "--confirm",
            "--launch-options-json", '{"width":1440}',
        ])
        self.assertEqual(parsed_start.target, "blender_5_2_5")

        sent = []

        def fake_send(command, payload, **kwargs):
            sent.append((command, payload))
            return {"ok": True, "data": {"msg": "한글 테스트"}}

        buf = io.StringIO()
        with patch.object(vdmctl, "send_request", side_effect=fake_send):
            with patch.object(sys, "stdin", io.StringIO('{"code": "result = 7"}')):
                with patch.object(sys, "stdout", buf):
                    rc = vdmctl.main([
                        "task", "act",
                        "--session", str(uuid.uuid4()),
                        "--action", "exec_python",
                        "--owner", "o1",
                        "--params-stdin",
                    ])
        self.assertEqual(rc, 0)
        self.assertEqual(sent[0][0], "task.act")
        self.assertEqual(sent[0][1]["params"], {"code": "result = 7"})
        raw_out = buf.getvalue()
        self.assertTrue(raw_out.isascii())
        self.assertEqual(json.loads(raw_out)["data"]["msg"], "한글 테스트")

    def test_vdm_mcp_v050_tools_and_save_path(self):
        mcp = _load_vdm_mcp()
        init = mcp.dispatch("initialize", {})
        self.assertEqual(init["serverInfo"]["version"], "0.5.0")
        tools = mcp.dispatch("tools/list", {})["tools"]
        self.assertEqual(len(tools), 14)
        names = {t["name"] for t in tools}
        self.assertIn("vdm_lab_exec", names)
        self.assertIn("vdm_lab_input", names)

        sid = str(uuid.uuid4())
        cmd_exec, timeout_exec, _ = mcp.command_for("vdm_lab_exec", {
            "session_id": sid, "owner_id": "o1", "code": "result = 1", "timeout_seconds": 30,
        })
        self.assertIn("--params-stdin", cmd_exec)
        self.assertGreaterEqual(timeout_exec, 85)

        png = _make_sample_png()
        packet = encode_runtime_packet({
            "protocol_version": PACKET_PROTOCOL_VERSION,
            "request_id": str(uuid.uuid4()),
            "session_id": sid,
            "action": "observe",
            "target_app_id": "blender_5_2_5",
            "backend": "manager_lab_private_desktop",
            "process_id": 123,
            "window_id": 456,
            "accessibility": {"width": 16, "height": 12},
        }, png)
        reply = json.dumps({"ok": True, "data": {"state": "running", "packet_base64": base64.b64encode(packet).decode("ascii")}}).encode("utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            out_png = Path(tmp) / "shot.png"
            fake_proc = type("Proc", (), {"stdout": reply, "stderr": b"", "returncode": 0})()
            with patch.object(mcp.subprocess, "run", return_value=fake_proc):
                out = mcp._dispatch_windows("vdm_task_observe", {
                    "session_id": sid,
                    "owner_id": "o1",
                    "mode": "app_native",
                    "crop": [0, 0, 16, 12],
                    "save_path": str(out_png),
                })
            self.assertFalse(out["isError"])
            self.assertTrue(out_png.is_file())
            self.assertEqual(out_png.read_bytes(), png)


if __name__ == "__main__":
    unittest.main()
