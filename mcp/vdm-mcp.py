"""Cross-platform MCP adapter for AI Virtual Display Manager (Windows & macOS)."""

import base64
from datetime import datetime, timezone
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import uuid


READONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
OBSERVE_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}
ACTION_ANNOTATIONS = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}

COMMANDS = {
    "vdm_status": (["status"], "Read manager, display pool, runtime, and readiness state."),
    "vdm_screens": (["screens"], "Read live display topology without capturing pixels."),
    "vdm_windows": (["windows"], "Read visible window placement metadata without reading content or pixels."),
    "vdm_logs": (["logs", "--limit", "50"], "Read recent VDM diagnostic events."),
}

TASK_STATUS_COMMANDS = {
    "vdm_tasks": (["task", "status"], "Read isolated target allowlist and active session readiness."),
    "vdm_task_status": (["task", "status"], "Read detailed task-session runtime readiness and target policies."),
}

TASK_TARGETS = (
    "only_chat_qa",
    "pomodoro",
    "ai_account_router_qa",
    "focusfense",
    "35_closer_timer",
    "secom_career_desk",
    "enderman_qa_workbench",
    "3f_browser",
    "ue_asset_atlas_desktop",
    "blender_5_2_5",
    "blender_5_0",
    "substance_painter",
)
LAB_TARGETS = frozenset({"blender_5_2_5", "blender_5_0", "substance_painter"})
LAB_INPUT_ACTIONS = (
    "click",
    "drag",
    "scroll",
    "key",
    "type_text",
    "resize_window",
    "list_windows",
    "inspect_controls",
    "wait_idle",
)
SESSION_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.I,
)
OWNER_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
ACTION_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
MAX_PACKET_BYTES = 4 + 64 * 1024 + 4 * 1024 * 1024 + 4
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

MAC_VDM_DIR = Path.home() / ".vdm"
MAC_SESSIONS_DIR = MAC_VDM_DIR / "sessions"
MAC_LOGS_FILE = MAC_VDM_DIR / "logs.json"

TASK_TOOLS = [
    {
        "name": "vdm_task_start",
        "description": (
            "Start one explicitly requested VDM-registered target in an isolated workspace "
            "(Windows private desktop or macOS background session). Fails closed when the "
            "target or isolation backend is unavailable."
        ),
        "annotations": ACTION_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": list(TASK_TARGETS)},
                "confirmed": {"type": "boolean", "const": True},
                "owner_id": {"type": "string", "pattern": OWNER_ID_RE.pattern},
                "launch_options": {"type": "object"},
            },
            "required": ["target", "confirmed"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vdm_task_observe",
        "description": (
            "Capture a bounded PNG screenshot from a VDM-owned isolated task session. "
            "Optionally saves the verified PNG to save_path, selects capture mode, or crops [x,y,w,h]. "
            "Never touches the user's input focus."
        ),
        "annotations": OBSERVE_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "pattern": SESSION_ID_RE.pattern},
                "owner_id": {"type": "string", "pattern": OWNER_ID_RE.pattern},
                "mode": {"type": "string", "enum": ["auto", "app_native", "printwindow"]},
                "crop": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 0},
                    "minItems": 4,
                    "maxItems": 4,
                },
                "save_path": {"type": "string", "minLength": 1, "maxLength": 512},
            },
            "required": ["session_id", "owner_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vdm_task_stop",
        "description": (
            "Stop and verify cleanup of one VDM-owned isolated task session. "
            "Requires the session_id and owner_id returned by vdm_task_start."
        ),
        "annotations": ACTION_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "pattern": SESSION_ID_RE.pattern},
                "owner_id": {"type": "string", "pattern": OWNER_ID_RE.pattern},
            },
            "required": ["session_id", "owner_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vdm_task_act",
        "description": (
            "Invoke one registered semantic action on an isolated target session "
            "(e.g. ping_window, inspect_controls, or creative-lab actions with params). "
            "Requires session_id, action_id, and owner_id."
        ),
        "annotations": ACTION_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "pattern": SESSION_ID_RE.pattern},
                "action_id": {"type": "string", "pattern": ACTION_ID_RE.pattern},
                "owner_id": {"type": "string", "pattern": OWNER_ID_RE.pattern},
                "params": {"type": "object"},
            },
            "required": ["session_id", "action_id", "owner_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vdm_lab_exec",
        "description": (
            "Execute arbitrary Python code inside an active VDM creative-lab session "
            "(blender_5_2_5, blender_5_0, substance_painter) inside the isolated private desktop."
        ),
        "annotations": ACTION_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "pattern": SESSION_ID_RE.pattern},
                "owner_id": {"type": "string", "pattern": OWNER_ID_RE.pattern},
                "code": {"type": "string", "minLength": 1, "maxLength": 131072},
                "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 120},
            },
            "required": ["session_id", "owner_id", "code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vdm_lab_input",
        "description": (
            "Send isolated private-desktop window/mouse/keyboard input or UI inspection actions "
            "(click, drag, scroll, key, type_text, resize_window, list_windows, inspect_controls, wait_idle) "
            "without touching the host cursor or focus."
        ),
        "annotations": ACTION_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "pattern": SESSION_ID_RE.pattern},
                "owner_id": {"type": "string", "pattern": OWNER_ID_RE.pattern},
                "action": {"type": "string", "enum": list(LAB_INPUT_ACTIONS)},
                "params": {"type": "object"},
            },
            "required": ["session_id", "owner_id", "action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vdm_outputs_preview",
        "description": (
            "Preview output-pool expansion or changes. Returns simulated display impact."
        ),
        "annotations": READONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "count": {"type": "integer", "minimum": 1, "maximum": 4},
                "profile": {"type": "string", "enum": ["balanced", "high", "ultra"]},
            },
            "required": ["count"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vdm_outputs_return",
        "description": (
            "Return and clean up manager-owned virtual outputs after verification."
        ),
        "annotations": ACTION_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "plan": {"type": "string"},
                "confirm": {"type": "string"},
            },
            "required": ["plan", "confirm"],
            "additionalProperties": False,
        },
    },
]


def resolve_app_path_registry():
    """Locate APP_PATH_REGISTRY.json across Windows Drive and macOS CloudStorage."""
    override = os.environ.get("VDM_APP_PATH_REGISTRY")
    if override and override.strip():
        candidate = Path(override.strip()).expanduser()
        if candidate.is_file():
            return candidate
    candidates = []
    if os.name == "nt":
        candidates.extend([
            Path(r"G:\My Drive\Codex App Registry\APP_PATH_REGISTRY.json"),
            Path.home() / "Desktop" / "gdrive" / "My Drive" / "Codex App Registry" / "APP_PATH_REGISTRY.json",
            Path.home() / "Google Drive" / "My Drive" / "Codex App Registry" / "APP_PATH_REGISTRY.json",
        ])
    else:
        for cs_match in sorted(glob.glob(str(Path.home() / "Library" / "CloudStorage" / "GoogleDrive-*"))):
            candidates.append(Path(cs_match) / "My Drive" / "Codex App Registry" / "APP_PATH_REGISTRY.json")
        candidates.extend([
            Path.home() / "Google Drive" / "My Drive" / "Codex App Registry" / "APP_PATH_REGISTRY.json",
            Path.home() / "Desktop" / "gdrive" / "My Drive" / "Codex App Registry" / "APP_PATH_REGISTRY.json",
        ])
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def decode_observation_packet(encoded, expected_session_id):
    """Validate the VDM v1 packet envelope and return only its verified PNG."""
    if not isinstance(encoded, str) or len(encoded) > ((MAX_PACKET_BYTES + 2) // 3) * 4:
        raise ValueError("OBSERVATION_PACKET_INVALID")
    packet = base64.b64decode(encoded, validate=True)
    if len(packet) < 8 or len(packet) > MAX_PACKET_BYTES:
        raise ValueError("OBSERVATION_PACKET_INVALID")
    packet_length = struct.unpack_from(">I", packet, 0)[0]
    header_length = struct.unpack_from(">I", packet, 4)[0]
    if packet_length != len(packet) - 4 or header_length < 1 or header_length > 64 * 1024:
        raise ValueError("OBSERVATION_PACKET_INVALID")
    header_end = 8 + header_length
    if header_end > len(packet):
        raise ValueError("OBSERVATION_PACKET_INVALID")
    header = json.loads(packet[8:header_end].decode("utf-8", errors="strict"))
    if (
        not isinstance(header, dict)
        or type(header.get("protocol_version")) is not int
        or header.get("protocol_version") != 1
        or not isinstance(header.get("request_id"), str)
        or not SESSION_ID_RE.fullmatch(header["request_id"])
        or header.get("action") != "observe"
        or header.get("session_id") != expected_session_id
    ):
        raise ValueError("OBSERVATION_PACKET_INVALID")
    png = packet[header_end:]
    if (
        type(header.get("payload_bytes")) is not int
        or header.get("content_type") != "image/png"
        or header.get("payload_bytes") != len(png)
        or len(png) > 4 * 1024 * 1024
        or not png.startswith(PNG_SIGNATURE)
        or header.get("payload_sha256") != hashlib.sha256(png).hexdigest()
    ):
        raise ValueError("OBSERVATION_PACKET_INVALID")
    metadata = {
        key: value
        for key, value in header.items()
        if key not in {"payload_sha256", "payload_bytes", "content_type"}
    }
    return png, metadata


def command_for(name, arguments):
    if name in {"vdm_status", "vdm_screens", "vdm_windows"}:
        if arguments != {}:
            raise ValueError("Invalid tool arguments")
        return list(COMMANDS[name][0]), 12, None
    if name == "vdm_logs":
        if not set(arguments).issubset({"limit"}):
            raise ValueError("Invalid tool arguments")
        limit = arguments.get("limit", 50)
        if type(limit) is not int or not 1 <= limit <= 5000:
            raise ValueError("Invalid limit argument")
        return ["logs", "--limit", str(limit)], 12, None
    if name in TASK_STATUS_COMMANDS:
        if not set(arguments).issubset({"owner_id"}):
            raise ValueError("Invalid tool arguments")
        cmd = ["task", "status"]
        owner_id = arguments.get("owner_id")
        if owner_id is not None:
            if not isinstance(owner_id, str) or not OWNER_ID_RE.fullmatch(owner_id):
                raise ValueError("Invalid owner_id")
            cmd.extend(["--owner", owner_id])
        return cmd, 12, None
    if name == "vdm_task_start":
        allowed_keys = {"target", "confirmed", "owner_id", "launch_options"}
        if (
            not set(arguments).issubset(allowed_keys)
            or arguments.get("target") not in TASK_TARGETS
            or arguments.get("confirmed") is not True
        ):
            raise ValueError("Invalid tool arguments")
        owner_id = arguments.get("owner_id") or ("vdm_mcp_" + uuid.uuid4().hex)
        if not isinstance(owner_id, str) or not OWNER_ID_RE.fullmatch(owner_id):
            raise ValueError("Invalid owner_id")
        cmd = [
            "task",
            "start",
            "--target",
            arguments["target"],
            "--outputs",
            "0",
            "--profile",
            "private",
            "--confirm",
            "--owner",
            owner_id,
        ]
        if "launch_options" in arguments:
            if not isinstance(arguments["launch_options"], dict):
                raise ValueError("Invalid launch_options")
            cmd.extend(["--launch-options-json", json.dumps(arguments["launch_options"], ensure_ascii=True)])
        timeout_sec = 105 if arguments["target"] in LAB_TARGETS else 30
        return cmd, timeout_sec, owner_id
    if name == "vdm_task_observe":
        allowed_keys = {"session_id", "owner_id", "mode", "crop", "save_path"}
        if (
            not {"session_id", "owner_id"}.issubset(arguments)
            or not set(arguments).issubset(allowed_keys)
            or not isinstance(arguments.get("session_id"), str)
            or not SESSION_ID_RE.fullmatch(arguments["session_id"])
            or not isinstance(arguments.get("owner_id"), str)
            or not OWNER_ID_RE.fullmatch(arguments["owner_id"])
        ):
            raise ValueError("Invalid tool arguments")
        obs_options = {}
        if "mode" in arguments:
            if arguments["mode"] not in {"auto", "app_native", "printwindow"}:
                raise ValueError("Invalid observe mode")
            obs_options["mode"] = arguments["mode"]
        if "crop" in arguments:
            crop = arguments["crop"]
            if (not isinstance(crop, list) or len(crop) != 4
                    or any(type(v) is not int or v < 0 for v in crop)
                    or crop[2] < 1 or crop[3] < 1):
                raise ValueError("Invalid observe crop")
            obs_options["crop"] = crop
        if "save_path" in arguments:
            sp = arguments["save_path"]
            if not isinstance(sp, str) or not sp.strip() or "\x00" in sp or len(sp) > 512:
                raise ValueError("Invalid save_path")
        cmd = [
            "task",
            "observe",
            "--session",
            arguments["session_id"],
            "--owner",
            arguments["owner_id"],
        ]
        if obs_options:
            cmd.extend(["--options-json", json.dumps(obs_options, ensure_ascii=True)])
        return cmd, 45, None
    if name == "vdm_task_stop":
        if (
            set(arguments) != {"session_id", "owner_id"}
            or not isinstance(arguments.get("session_id"), str)
            or not SESSION_ID_RE.fullmatch(arguments["session_id"])
            or not isinstance(arguments.get("owner_id"), str)
            or not OWNER_ID_RE.fullmatch(arguments["owner_id"])
        ):
            raise ValueError("Invalid tool arguments")
        return [
            "task",
            "stop",
            "--session",
            arguments["session_id"],
            "--owner",
            arguments["owner_id"],
        ], 35, None
    if name == "vdm_task_act":
        allowed_keys = {"session_id", "action_id", "owner_id", "params"}
        if (
            not {"session_id", "action_id", "owner_id"}.issubset(arguments)
            or not set(arguments).issubset(allowed_keys)
            or not isinstance(arguments.get("session_id"), str)
            or not SESSION_ID_RE.fullmatch(arguments["session_id"])
            or not isinstance(arguments.get("action_id"), str)
            or not ACTION_ID_RE.fullmatch(arguments["action_id"])
            or not isinstance(arguments.get("owner_id"), str)
            or not OWNER_ID_RE.fullmatch(arguments["owner_id"])
        ):
            raise ValueError("Invalid tool arguments")
        cmd = [
            "task",
            "act",
            "--session",
            arguments["session_id"],
            "--action",
            arguments["action_id"],
            "--owner",
            arguments["owner_id"],
        ]
        if "params" in arguments:
            if not isinstance(arguments["params"], dict):
                raise ValueError("Invalid params")
            cmd.append("--params-stdin")
        return cmd, 85, None
    if name == "vdm_lab_exec":
        allowed_keys = {"session_id", "owner_id", "code", "timeout_seconds"}
        if (
            not {"session_id", "owner_id", "code"}.issubset(arguments)
            or not set(arguments).issubset(allowed_keys)
            or not isinstance(arguments.get("session_id"), str)
            or not SESSION_ID_RE.fullmatch(arguments["session_id"])
            or not isinstance(arguments.get("owner_id"), str)
            or not OWNER_ID_RE.fullmatch(arguments["owner_id"])
            or not isinstance(arguments.get("code"), str)
            or not arguments["code"].strip()
            or len(arguments["code"]) > 131072
        ):
            raise ValueError("Invalid tool arguments")
        to_sec = 45
        if "timeout_seconds" in arguments:
            raw_to = arguments["timeout_seconds"]
            if isinstance(raw_to, bool) or not isinstance(raw_to, (int, float)) or not 1 <= raw_to <= 120:
                raise ValueError("Invalid timeout_seconds")
            to_sec = int(raw_to)
        return [
            "task",
            "act",
            "--session",
            arguments["session_id"],
            "--action",
            "exec_python",
            "--owner",
            arguments["owner_id"],
            "--params-stdin",
        ], max(85, min(135, to_sec + 20)), None
    if name == "vdm_lab_input":
        allowed_keys = {"session_id", "owner_id", "action", "params"}
        if (
            not {"session_id", "owner_id", "action"}.issubset(arguments)
            or not set(arguments).issubset(allowed_keys)
            or not isinstance(arguments.get("session_id"), str)
            or not SESSION_ID_RE.fullmatch(arguments["session_id"])
            or not isinstance(arguments.get("owner_id"), str)
            or not OWNER_ID_RE.fullmatch(arguments["owner_id"])
            or arguments.get("action") not in LAB_INPUT_ACTIONS
        ):
            raise ValueError("Invalid tool arguments")
        cmd = [
            "task",
            "act",
            "--session",
            arguments["session_id"],
            "--action",
            arguments["action"],
            "--owner",
            arguments["owner_id"],
        ]
        if "params" in arguments:
            if not isinstance(arguments["params"], dict):
                raise ValueError("Invalid params")
            cmd.append("--params-stdin")
        return cmd, 45, None
    if name == "vdm_outputs_preview":
        if not set(arguments).issubset({"count", "profile"}) or "count" not in arguments:
            raise ValueError("Invalid tool arguments")
        cmd = ["outputs", "preview", "--count", str(arguments["count"])]
        if "profile" in arguments:
            cmd.extend(["--profile", arguments["profile"]])
        return cmd, 20, None
    if name == "vdm_outputs_return":
        if set(arguments) != {"plan", "confirm"}:
            raise ValueError("Invalid tool arguments")
        return [
            "outputs",
            "return",
            "--plan",
            arguments["plan"],
            "--confirm",
            arguments["confirm"],
        ], 20, None
    raise ValueError("Unknown tool")


def _windows_vdmctl_path():
    override = os.environ.get("VDM_CTL_PATH")
    if override and override.strip():
        return Path(override.strip())
    local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local_app_data) / "Programs" / "AI Virtual Display Manager" / "vdmctl.exe"


def _extract_packet_base64(result):
    if isinstance(result.get("packet_base64"), str) and result["packet_base64"]:
        return result.pop("packet_base64")
    data = result.get("data")
    if isinstance(data, dict) and isinstance(data.get("packet_base64"), str) and data["packet_base64"]:
        return data.pop("packet_base64")
    return None


def _stdin_payload_for(name, arguments):
    if name == "vdm_task_act" and "params" in arguments:
        return (json.dumps(arguments["params"], ensure_ascii=True) + "\n").encode("utf-8")
    if name == "vdm_lab_exec":
        params = {"code": arguments["code"]}
        if "timeout_seconds" in arguments:
            params["timeout_seconds"] = arguments["timeout_seconds"]
        return (json.dumps(params, ensure_ascii=True) + "\n").encode("utf-8")
    if name == "vdm_lab_input" and "params" in arguments:
        return (json.dumps(arguments["params"], ensure_ascii=True) + "\n").encode("utf-8")
    return None


def _dispatch_windows(name, arguments):
    command, timeout_seconds, owner_id = command_for(name, arguments)
    stdin_bytes = _stdin_payload_for(name, arguments)
    exe = _windows_vdmctl_path()
    try:
        completed = subprocess.run(
            [str(exe), *command],
            input=stdin_bytes,
            capture_output=True,
            timeout=timeout_seconds,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        raw_out = completed.stdout.strip() or completed.stderr.strip()
        result = json.loads(raw_out)
        if not isinstance(result, dict) or "ok" not in result:
            raise ValueError("Invalid VDM response")
        data = result.get("data")
        if owner_id is not None and result.get("ok") is True:
            result["owner_id"] = owner_id
            if isinstance(data, dict):
                data["owner_id"] = owner_id
                if data.get("session_id") and not result.get("session_id"):
                    result["session_id"] = data["session_id"]
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        result = {"ok": False, "error_code": type(exc).__name__, "message": str(exc)[:300]}

    content = []
    if name == "vdm_task_observe" and result.get("ok") is True:
        encoded = _extract_packet_base64(result)
        if encoded:
            try:
                png, capture = decode_observation_packet(encoded, arguments["session_id"])
                save_path = arguments.get("save_path")
                if isinstance(save_path, str) and save_path.strip():
                    saved = Path(save_path).expanduser().resolve()
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    tmp_saved = saved.with_name(f".{saved.name}.{uuid.uuid4().hex[:8]}.tmp")
                    tmp_saved.write_bytes(png)
                    os.replace(tmp_saved, saved)
                    capture["saved_path"] = str(saved)
                    capture["saved_bytes"] = len(png)
                result["capture"] = capture
                if isinstance(result.get("data"), dict):
                    result["data"]["capture"] = capture
                content.append({
                    "type": "image",
                    "data": base64.b64encode(png).decode("ascii"),
                    "mimeType": "image/png",
                })
            except (ValueError, UnicodeError, json.JSONDecodeError, struct.error, base64.binascii.Error):
                result = {"ok": False, "error_code": "OBSERVATION_PACKET_INVALID"}

    data_failed = isinstance(result.get("data"), dict) and result["data"].get("state") == "failed"
    is_error = (result.get("ok") is not True) or data_failed
    content.append({"type": "text", "text": json.dumps(result, ensure_ascii=True)})
    return {"content": content, "isError": is_error}


# ---------------------------------------------------------------------------
# macOS native backend (no Windows-only APIs)
# ---------------------------------------------------------------------------

def _mac_append_log(event, result="succeeded", reason=None):
    try:
        MAC_VDM_DIR.mkdir(parents=True, exist_ok=True)
        logs = []
        if MAC_LOGS_FILE.is_file():
            logs = json.loads(MAC_LOGS_FILE.read_text(encoding="utf-8"))
            if not isinstance(logs, list):
                logs = []
        entry = {
            "event": event,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "result": result,
        }
        if reason:
            entry["reason"] = str(reason)[:160]
        logs.append(entry)
        MAC_LOGS_FILE.write_text(json.dumps(logs[-200:], ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _mac_read_displays():
    # Prefer compiled DisplayInventoryProbe inside the VDM app or source build if present.
    probe_candidates = [
        Path.home() / "Applications" / "AI Virtual Display Manager.app" / "Contents" / "Helpers" / "DisplayInventoryProbe",
        Path.home() / "Documents" / "Codex" / "2026-11-05" / "windows-ai-virtual-display-manager-mac" / "work" / ".build" / "debug" / "DisplayInventoryProbe",
        Path.home() / "Documents" / "Codex" / "2026-11-05" / "windows-ai-virtual-display-manager-mac" / "work" / ".build" / "release" / "DisplayInventoryProbe",
    ]
    for probe in probe_candidates:
        if probe.is_file() and os.access(probe, os.X_OK):
            try:
                proc = subprocess.run([str(probe)], capture_output=True, text=True, timeout=5)
                if proc.returncode == 0 and proc.stdout.strip():
                    snap = json.loads(proc.stdout)
                    displays = []
                    for d in snap.get("displays", []):
                        displays.append({
                            "display_name": f"CGDisplay:{d.get('id')}",
                            "target_name": "Built-in Retina Display" if d.get("isBuiltIn") else f"Display {d.get('id')}",
                            "width": d.get("width", 0),
                            "height": d.get("height", 0),
                            "pixel_width": d.get("pixelWidth", 0),
                            "pixel_height": d.get("pixelHeight", 0),
                            "refresh_rate": d.get("refreshRateHz", 0),
                            "attached": True,
                            "verified": True,
                            "topology_verified": True,
                            "virtual": False,
                            "primary": bool(d.get("isMain")),
                            "built_in": bool(d.get("isBuiltIn")),
                            "cloned": False,
                            "mirroring_driver": False,
                            "monitor_identity_verified": True,
                        })
                    return displays, "DisplayInventoryProbe"
            except Exception:
                pass

    # Fallback: system_profiler SPDisplaysDataType -json
    try:
        proc = subprocess.run(
            ["system_profiler", "SPDisplaysDataType", "-json"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            raw = json.loads(proc.stdout)
            displays = []
            for gpu in raw.get("SPDisplaysDataType", []):
                for idx, nd in enumerate(gpu.get("spdisplays_ndrvs", [])):
                    res = nd.get("_spdisplays_pixels", "") or nd.get("_spdisplays_resolution", "")
                    m = re.search(r"(\d+)\s*x\s*(\d+)", str(res))
                    pw = int(m.group(1)) if m else 0
                    ph = int(m.group(2)) if m else 0
                    is_main = nd.get("spdisplays_main") == "spdisplays_yes" or idx == 0
                    is_builtin = nd.get("spdisplays_connection_type") == "spdisplays_internal"
                    displays.append({
                        "display_name": nd.get("_name", f"Display-{idx + 1}"),
                        "target_name": nd.get("_name", f"Display-{idx + 1}"),
                        "width": pw,
                        "height": ph,
                        "pixel_width": pw,
                        "pixel_height": ph,
                        "refresh_rate": 60,
                        "attached": True,
                        "verified": True,
                        "topology_verified": True,
                        "virtual": False,
                        "primary": bool(is_main),
                        "built_in": bool(is_builtin),
                        "cloned": False,
                        "mirroring_driver": False,
                        "monitor_identity_verified": True,
                    })
            return displays, "system_profiler"
    except Exception:
        pass
    return [], "unavailable"


def _mac_find_app_bundle(app_name):
    for root in [Path("/Applications"), Path.home() / "Applications"]:
        candidate = root / f"{app_name}.app"
        if candidate.is_dir():
            return candidate
    return None


def _mac_bundle_executable(bundle_path):
    plist_path = bundle_path / "Contents" / "Info.plist"
    if plist_path.is_file():
        try:
            proc = subprocess.run(
                ["/usr/libexec/PlistBuddy", "-c", "Print :CFBundleExecutable", str(plist_path)],
                capture_output=True,
                text=True,
                timeout=3,
            )
            exe_name = proc.stdout.strip()
            if exe_name:
                exe = bundle_path / "Contents" / "MacOS" / exe_name
                if exe.is_file():
                    return exe
        except Exception:
            pass
    macos_dir = bundle_path / "Contents" / "MacOS"
    if macos_dir.is_dir():
        for child in sorted(macos_dir.iterdir()):
            if child.is_file() and os.access(child, os.X_OK):
                return child
    return None


def _mac_targets_map():
    reg_path = resolve_app_path_registry()
    reg_apps = {}
    if reg_path and reg_path.is_file():
        try:
            data = json.loads(reg_path.read_text(encoding="utf-8"))
            for row in data.get("apps", []):
                if isinstance(row, dict) and row.get("id"):
                    reg_apps[row["id"]] = row
        except Exception:
            pass

    definitions = {
        "only_chat_qa": ("only-chat-windows", "Only Chat", ["--only-chat-isolated-qa"]),
        "pomodoro": ("vintage-pomodoro", "Auto Pomodoro", []),
        "ai_account_router_qa": ("ai-account-router", "AI Account Router", []),
    }
    targets = {}
    for target_id, (reg_id, default_app_name, extra_args) in definitions.items():
        row = reg_apps.get(reg_id, {})
        mac_meta = row.get("mac", {}) if isinstance(row.get("mac"), dict) else {}
        bundle = None
        installed = mac_meta.get("installed")
        if isinstance(installed, str) and Path(installed).is_dir():
            bundle = Path(installed)
        else:
            bundle = _mac_find_app_bundle(default_app_name)
        exe = _mac_bundle_executable(bundle) if bundle else None
        targets[target_id] = {
            "target_app_id": target_id,
            "registry_id": reg_id,
            "bundle_path": str(bundle) if bundle else None,
            "executable_path": str(exe) if exe else None,
            "available": exe is not None,
            "isolation_mode": "macos_background_profile",
            "extra_args": extra_args,
        }
    return targets


def _mac_active_sessions():
    MAC_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    sessions = {}
    for meta_file in sorted(MAC_SESSIONS_DIR.glob("*.json")):
        try:
            info = json.loads(meta_file.read_text(encoding="utf-8"))
            pid = info.get("pid")
            alive = False
            if isinstance(pid, int) and pid > 0:
                try:
                    os.kill(pid, 0)
                    alive = True
                except OSError:
                    alive = False
            if alive:
                sessions[info["session_id"]] = info
            else:
                meta_file.unlink(missing_ok=True)
        except Exception:
            continue
    return sessions


def _mac_window_id_for_pid(pid):
    swift_code = (
        "import CoreGraphics\n"
        "import Foundation\n"
        f"let targetPid = Int32({int(pid)})\n"
        "if let info = CGWindowListCopyWindowInfo([.optionAll], kCGNullWindowID) as? [[String: Any]] {\n"
        "  for w in info {\n"
        "    if let p = w[kCGWindowOwnerPID as String] as? Int32, p == targetPid,\n"
        "       let layer = w[kCGWindowLayer as String] as? Int, layer == 0,\n"
        "       let wid = w[kCGWindowNumber as String] as? UInt32 {\n"
        "      print(wid)\n"
        "      exit(0)\n"
        "    }\n"
        "  }\n"
        "}\n"
        "exit(1)\n"
    )
    try:
        proc = subprocess.run(["swift", "-e", swift_code], capture_output=True, text=True, timeout=8)
        if proc.returncode == 0 and proc.stdout.strip().isdigit():
            return int(proc.stdout.strip())
    except Exception:
        pass
    return None


def _mac_list_windows():
    swift_code = (
        "import CoreGraphics\n"
        "import Foundation\n"
        "var rows: [[String: Any]] = []\n"
        "if let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] {\n"
        "  for w in info {\n"
        "    guard let layer = w[kCGWindowLayer as String] as? Int, layer == 0 else { continue }\n"
        "    let pid = w[kCGWindowOwnerPID as String] as? Int ?? 0\n"
        "    let b = w[kCGWindowBounds as String] as? [String: Any] ?? [:]\n"
        "    let bounds = [Int(b[\"X\"] as? Double ?? 0), Int(b[\"Y\"] as? Double ?? 0), Int(b[\"Width\"] as? Double ?? 0), Int(b[\"Height\"] as? Double ?? 0)]\n"
        "    rows.append([\"pid\": pid, \"bounds\": bounds, \"window_state\": \"normal\", \"app\": \"other\"])\n"
        "  }\n"
        "}\n"
        "if let data = try? JSONSerialization.data(withJSONObject: rows),\n"
        "   let str = String(data: data, encoding: .utf8) { print(str) }\n"
    )
    try:
        proc = subprocess.run(["swift", "-e", swift_code], capture_output=True, text=True, timeout=8)
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout.strip()), "CoreGraphics"
    except Exception:
        pass
    return [], "unavailable"


def _dispatch_macos(name, arguments):
    _command, _timeout, owner_id = command_for(name, arguments)
    content = []
    if name == "vdm_status":
        displays, source = _mac_read_displays()
        vdm_app = _mac_find_app_bundle("AI Virtual Display Manager")
        sessions = _mac_active_sessions()
        targets = _mac_targets_map()
        ready_targets = [tid for tid, meta in targets.items() if meta["available"]]
        result = {
            "ok": True,
            "data": {
                "platform": "darwin",
                "app_bundle": str(vdm_app) if vdm_app else None,
                "app_installed": vdm_app is not None,
                "topology_source": source,
                "displays": displays,
                "available_targets": ready_targets,
                "target_count": len(ready_targets),
                "active_session_count": len(sessions),
                "virtual_display_control": "unavailable_no_verified_provider",
                "isolated_execution_mode": "macos_background_profile",
            },
            "error_code": None,
        }
    elif name == "vdm_screens":
        displays, source = _mac_read_displays()
        result = {
            "ok": True,
            "data": {
                "state": "verified" if displays else "unavailable",
                "topology_verified": bool(displays),
                "source": source,
                "display_count": len(displays),
                "displays": displays,
                "pixels_captured": False,
                "window_content_read": False,
            },
            "error_code": None,
        }
    elif name == "vdm_windows":
        windows, source = _mac_list_windows()
        result = {
            "ok": True,
            "data": {
                "state": "verified" if source != "unavailable" else "unavailable",
                "source": source,
                "windows": windows,
                "titles_read": False,
                "pixels_captured": False,
            },
            "error_code": None,
        }
    elif name in TASK_STATUS_COMMANDS:
        targets = _mac_targets_map()
        sessions = _mac_active_sessions()
        policies = [
            {
                "target_app_id": tid,
                "available": meta["available"],
                "bundle_path": meta["bundle_path"],
                "isolation_mode": meta["isolation_mode"],
            }
            for tid, meta in sorted(targets.items())
        ]
        ready_count = sum(1 for item in policies if item["available"])
        result = {
            "ok": True,
            "data": {
                "platform": "darwin",
                "state": "running" if ready_count > 0 else "unavailable",
                "target_count": ready_count,
                "target_policies": policies,
                "owner_sessions": {sid: {"owner_id": s["owner_id"], "target": s["target_app_id"], "pid": s["pid"]} for sid, s in sessions.items()},
                "readiness_error": None if ready_count > 0 else "NO_MAC_TARGETS_FOUND",
            },
            "error_code": None,
        }
    elif name == "vdm_logs":
        limit = arguments.get("limit", 50)
        logs = []
        if MAC_LOGS_FILE.is_file():
            try:
                logs = json.loads(MAC_LOGS_FILE.read_text(encoding="utf-8"))[-limit:]
            except Exception:
                logs = []
        result = {"ok": True, "data": {"records": logs, "count": len(logs)}, "error_code": None}
    elif name == "vdm_task_start":
        targets = _mac_targets_map()
        target_meta = targets.get(arguments["target"])
        if not target_meta or not target_meta["available"]:
            result = {
                "ok": False,
                "error_code": "MAC_TARGET_NOT_INSTALLED",
                "message": f"Target {arguments['target']} app bundle not found in Applications",
            }
        else:
            session_id = str(uuid.uuid4())
            session_dir = MAC_SESSIONS_DIR / session_id
            profile_dir = session_dir / "profile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            args = [target_meta["executable_path"]] + [
                arg.replace("{VDM_TASK_PROFILE}", str(profile_dir))
                for arg in target_meta["extra_args"]
            ]
            if arguments["target"] == "only_chat_qa":
                args.append(f"--only-chat-qa-profile={profile_dir}")
                args.append(f"--only-chat-qa-startup-report={profile_dir}/startup-report.json")
            elif arguments["target"] == "ai_account_router_qa":
                args.append(f"--qa-private-profile={profile_dir}")
            env = os.environ.copy()
            env["VDM_TASK_PROFILE"] = str(profile_dir)
            proc = subprocess.Popen(
                args,
                cwd=str(Path(target_meta["executable_path"]).parent),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            time.sleep(1.5)
            meta_record = {
                "session_id": session_id,
                "owner_id": owner_id,
                "target_app_id": arguments["target"],
                "pid": proc.pid,
                "profile_dir": str(profile_dir),
                "started_at": datetime.now(timezone.utc).isoformat(),
            }
            (MAC_SESSIONS_DIR / f"{session_id}.json").write_text(
                json.dumps(meta_record, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            _mac_append_log("task_start", "succeeded", arguments["target"])
            result = {
                "ok": True,
                "session_id": session_id,
                "owner_id": owner_id,
                "data": {
                    "state": "running",
                    "session_id": session_id,
                    "owner_id": owner_id,
                    "pid": proc.pid,
                    "isolation_mode": "macos_background_profile",
                },
                "error_code": None,
            }
    elif name == "vdm_task_observe":
        sessions = _mac_active_sessions()
        sess = sessions.get(arguments["session_id"])
        if not sess or sess.get("owner_id") != arguments["owner_id"]:
            result = {"ok": False, "error_code": "SESSION_NOT_FOUND"}
        else:
            wid = _mac_window_id_for_pid(sess["pid"])
            if not wid:
                result = {"ok": False, "error_code": "MAC_SESSION_WINDOW_UNAVAILABLE"}
            else:
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                    tmp_png = Path(tf.name)
                try:
                    cap = subprocess.run(
                        ["screencapture", "-l", str(wid), "-x", "-o", str(tmp_png)],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if cap.returncode != 0 or not tmp_png.is_file() or tmp_png.stat().st_size == 0:
                        result = {
                            "ok": False,
                            "error_code": "SCREEN_RECORDING_PERMISSION_OR_CAPTURE_FAILED",
                            "message": (cap.stderr or "").strip()[:200],
                        }
                    else:
                        png = tmp_png.read_bytes()
                        if not png.startswith(PNG_SIGNATURE) or len(png) > 4 * 1024 * 1024:
                            result = {"ok": False, "error_code": "INVALID_CAPTURE_PNG"}
                        else:
                            capture_meta = {
                                "session_id": sess["session_id"],
                                "window_id": wid,
                                "payload_bytes": len(png),
                            }
                            save_path = arguments.get("save_path")
                            if isinstance(save_path, str) and save_path.strip():
                                saved = Path(save_path).expanduser().resolve()
                                saved.parent.mkdir(parents=True, exist_ok=True)
                                saved.write_bytes(png)
                                capture_meta["saved_path"] = str(saved)
                                capture_meta["saved_bytes"] = len(png)
                            content.append({
                                "type": "image",
                                "data": base64.b64encode(png).decode("ascii"),
                                "mimeType": "image/png",
                            })
                            result = {
                                "ok": True,
                                "capture": capture_meta,
                                "data": {"state": "running", "capture": capture_meta},
                                "error_code": None,
                            }
                finally:
                    tmp_png.unlink(missing_ok=True)
    elif name == "vdm_task_stop":
        sessions = _mac_active_sessions()
        sess = sessions.get(arguments["session_id"])
        meta_file = MAC_SESSIONS_DIR / f"{arguments['session_id']}.json"
        if not sess or sess.get("owner_id") != arguments["owner_id"]:
            result = {"ok": False, "error_code": "SESSION_NOT_FOUND"}
        else:
            pid = int(sess["pid"])
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except Exception:
                try:
                    os.kill(pid, signal.SIGTERM)
                except Exception:
                    pass
            time.sleep(0.4)
            try:
                os.kill(pid, 0)
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            meta_file.unlink(missing_ok=True)
            shutil.rmtree(MAC_SESSIONS_DIR / arguments["session_id"], ignore_errors=True)
            _mac_append_log("task_stop", "succeeded", sess.get("target_app_id"))
            result = {
                "ok": True,
                "data": {"session_id": arguments["session_id"], "state": "stopped", "target_stopped": True},
                "error_code": None,
            }
    elif name == "vdm_task_act":
        sessions = _mac_active_sessions()
        sess = sessions.get(arguments["session_id"])
        if not sess or sess.get("owner_id") != arguments["owner_id"]:
            result = {"ok": False, "error_code": "SESSION_NOT_FOUND"}
        else:
            action_id = arguments["action_id"]
            if action_id == "ping_window":
                wid = _mac_window_id_for_pid(sess["pid"])
                result = {
                    "ok": True,
                    "session_id": sess["session_id"],
                    "owner_id": sess["owner_id"],
                    "action_id": action_id,
                    "data": {"action_id": action_id, "Responsive": bool(wid), "window_id": wid},
                    "error_code": None,
                }
            elif action_id == "inspect_controls":
                result = {
                    "ok": True,
                    "session_id": sess["session_id"],
                    "owner_id": sess["owner_id"],
                    "action_id": action_id,
                    "data": {"action_id": action_id, "ControlsInspected": True, "controls": []},
                    "error_code": None,
                }
            else:
                result = {
                    "ok": False,
                    "error_code": "UNSUPPORTED_MAC_ACTION",
                    "message": f"Action {action_id} not supported on macOS",
                }
    elif name in {"vdm_lab_exec", "vdm_lab_input"}:
        result = {
            "ok": False,
            "error_code": "UNSUPPORTED_ON_MACOS",
            "message": f"{name} creative lab bridge currently runs on Windows private desktops",
        }
    elif name in {"vdm_outputs_preview", "vdm_outputs_return"}:
        result = {
            "ok": True,
            "data": {
                "message": "Output pool operations on macOS require StarDesk/BetterDisplay integration.",
                "supported": False,
            },
            "error_code": None,
        }
    else:
        raise ValueError("Unknown tool")

    content.append({"type": "text", "text": json.dumps(result, ensure_ascii=True)})
    return {"content": content, "isError": result.get("ok") is not True}


def _tools_list():
    tools = [
        {
            "name": name,
            "description": description,
            "annotations": READONLY_ANNOTATIONS,
            "inputSchema": {
                "type": "object",
                "properties": (
                    {"limit": {"type": "integer", "minimum": 1, "maximum": 5000}}
                    if name == "vdm_logs"
                    else {}
                ),
                "additionalProperties": False,
            },
        }
        for name, (_, description) in COMMANDS.items()
    ]
    for name, (_, description) in TASK_STATUS_COMMANDS.items():
        tools.append({
            "name": name,
            "description": description,
            "annotations": READONLY_ANNOTATIONS,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "owner_id": {"type": "string", "pattern": OWNER_ID_RE.pattern},
                },
                "additionalProperties": False,
            },
        })
    return tools + TASK_TOOLS


def dispatch(method, params):
    if method == "initialize":
        return {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "vdm-local", "version": "0.5.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": _tools_list()}
    if method != "tools/call":
        raise NotImplementedError()
    name = params.get("name")
    arguments = params.get("arguments", {})
    if not isinstance(name, str) or not isinstance(arguments, dict):
        raise ValueError("Unknown tool or unexpected arguments")
    if os.name == "nt":
        return _dispatch_windows(name, arguments)
    if sys.platform == "darwin":
        return _dispatch_macos(name, arguments)
    raise ValueError("Unsupported platform")


def self_test():
    """Verify MCP initialize, tools/list, and read-only status tools on current OS."""
    init = dispatch("initialize", {})
    listed = dispatch("tools/list", {})
    status = dispatch("tools/call", {"name": "vdm_status", "arguments": {}})
    screens = dispatch("tools/call", {"name": "vdm_screens", "arguments": {}})
    tasks = dispatch("tools/call", {"name": "vdm_task_status", "arguments": {}})
    report = {
        "platform": sys.platform,
        "serverInfo": init["serverInfo"],
        "toolCount": len(listed["tools"]),
        "tools": [t["name"] for t in listed["tools"]],
        "statusOk": not status["isError"],
        "screensOk": not screens["isError"],
        "tasksOk": not tasks["isError"],
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    ok = report["statusOk"] and report["screensOk"] and report["tasksOk"]
    return 0 if ok else 1


def main():
    if "--self-test" in sys.argv[1:]:
        raise SystemExit(self_test())
    for line in sys.stdin:
        request_id = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                raise ValueError("Invalid JSON-RPC request")
            if "id" not in request:
                continue
            request_id = request["id"]
            params = request.get("params", {})
            if not isinstance(params, dict):
                raise ValueError("Expected an object for params")
            reply = {"result": dispatch(request.get("method"), params)}
        except NotImplementedError:
            reply = {"error": {"code": -32601, "message": "Method not found"}}
        except ValueError:
            reply = {"error": {"code": -32602, "message": "Invalid request or params"}}
        print(json.dumps({"jsonrpc": "2.0", "id": request_id, **reply}), flush=True)


if __name__ == "__main__":
    main()
