"""Manager-owned creative lab private-desktop backend for Blender & Substance Painter.

Loaded externally by task_session_runtime and pinned in module-registry.json.
Keeps legacy targets (e.g. only_chat_qa) on their existing backend via CompositeTaskBackend.
"""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import hashlib
import json
import ntpath
import os
from pathlib import Path
import queue
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import uuid
import zlib

from core.png_capture import (
    MAX_CAPTURE_PIXELS,
    MAX_PNG_BYTES,
    PNG_SIGNATURE,
    encode_bgra_png,
    require_contentful_bgra_capture,
    validate_encoded_png,
)
from core.private_capture_codes import PRIVATE_DESKTOP_CAPTURE_DIAGNOSTIC_CODES
from modules.private_desktop.module import (
    CREATE_SUSPENDED,
    DESKTOP_ACCESS,
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    WAIT_OBJECT_0,
    _ExtendedLimitInformation,
    _ProcessInformation,
    _Rect,
    _StartupInfo,
    _Win32,
)
from modules.private_desktop.session import (
    DiagnosticSessionStartFailure,
    _input_desktop_interruption,
    _matches_window_class_pattern,
    _read_input_desktop_name,
    _window_absent_from_input_desktop,
    _window_exists,
    startup_resources_absent_verified,
)

BACKEND_ID = "manager_lab_private_desktop"
CREATE_UNICODE_ENVIRONMENT = 0x00000400
TASK_PROFILE_TOKEN = "{VDM_TASK_PROFILE}"
MAX_ACCESSIBILITY_BYTES = 16 * 1024

LAB_ACTION_IDS: tuple[str, ...] = (
    "ping_window",
    "inspect_controls",
    "list_windows",
    "resize_window",
    "click",
    "drag",
    "scroll",
    "key",
    "type_text",
    "exec_python",
    "wait_idle",
)

def _first_existing_path(*candidates: str | None) -> str:
    for item in candidates:
        if item and Path(item).is_file():
            return item
    return candidates[-1] if candidates else ""


_LOCALAPPDATA = os.environ.get("LOCALAPPDATA", "")
_APPDATA = os.environ.get("APPDATA", "")
_PROGRAMFILES = os.environ.get("ProgramFiles", r"C:\Program Files")

LAB_TARGET_DEFINITIONS: tuple[dict, ...] = (
    {
        "target_app_id": "blender_5_2_5",
        "kind": "blender",
        "display_name": "Blender 5.2.5 LTS (Creative Lab)",
        "executable_path": _first_existing_path(
            os.environ.get("VDM_BLENDER_5_2_5_PATH"),
            os.path.join(
                _LOCALAPPDATA,
                "Programs",
                "Blender Foundation",
                "Blender 5.2.5",
                "blender-5.2.5-windows-x64",
                "blender.exe",
            ),
            os.path.join(_PROGRAMFILES, "Blender Foundation", "Blender 5.2", "blender.exe"),
        ),
        "executable_sha256": os.environ.get("VDM_LAB_SHA256_BLENDER_5_2_5") or None,
        "window_class_names": ("GHOST_WindowClass",),
        "user_config_source": _first_existing_path(
            os.path.join(
                _LOCALAPPDATA,
                "Programs",
                "Blender Foundation",
                "Blender 5.2.5",
                "blender-5.2.5-windows-x64",
                "portable",
                "config",
                "userpref.blend",
            ),
            os.path.join(_APPDATA, "Blender Foundation", "Blender", "5.2", "config", "userpref.blend"),
        ),
        "startup_timeout_seconds": 45,
        "action_timeout_seconds": 60,
        "idle_timeout_seconds": 1800,
    },
    {
        "target_app_id": "blender_5_0",
        "kind": "blender",
        "display_name": "Blender 5.0.1 (Creative Lab)",
        "executable_path": _first_existing_path(
            os.environ.get("VDM_BLENDER_5_0_PATH"),
            os.path.join(_PROGRAMFILES, "Blender Foundation", "Blender 5.0", "blender.exe"),
        ),
        "executable_sha256": os.environ.get("VDM_LAB_SHA256_BLENDER_5_0") or None,
        "window_class_names": ("GHOST_WindowClass",),
        "user_config_source": os.path.join(
            _APPDATA,
            "Blender Foundation",
            "Blender",
            "5.0",
            "config",
            "userpref.blend",
        ),
        "startup_timeout_seconds": 45,
        "action_timeout_seconds": 60,
        "idle_timeout_seconds": 1800,
    },
    {
        "target_app_id": "substance_painter",
        "kind": "substance_painter",
        "display_name": "Adobe Substance 3D Painter (Creative Lab)",
        "executable_path": _first_existing_path(
            os.environ.get("VDM_SUBSTANCE_PAINTER_PATH"),
            os.path.join(
                _PROGRAMFILES,
                "Adobe",
                "Adobe Substance 3D Painter",
                "Adobe Substance 3D Painter.exe",
            ),
        ),
        "executable_sha256": os.environ.get("VDM_LAB_SHA256_SUBSTANCE_PAINTER") or None,
        "window_class_names": ("Qt687QWindowIcon", "Qt687QWindow*"),
        "user_config_source": None,
        "startup_timeout_seconds": 75,
        "action_timeout_seconds": 75,
        "idle_timeout_seconds": 1800,
    },
)

LAB_TARGET_TIMEOUTS: dict[str, dict[str, int]] = {
    item["target_app_id"]: {
        "startup_timeout_seconds": item["startup_timeout_seconds"],
        "action_timeout_seconds": item["action_timeout_seconds"],
        "idle_timeout_seconds": item["idle_timeout_seconds"],
    }
    for item in LAB_TARGET_DEFINITIONS
}


def _vdm_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _resolve_python_executable() -> str | None:
    if not getattr(sys, "frozen", False):
        return sys.executable
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Python" / "Python313" / "python.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Python" / "pythoncore-3.14-64" / "python.exe",
    ]
    which_py = shutil.which("python")
    if which_py:
        candidates.append(Path(which_py))
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand.resolve())
        except OSError:
            continue
    return None


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _decode_png_to_bgra(png_bytes: bytes) -> tuple[bytes, int, int]:
    """Decode standard 8-bit non-interlaced RGB/RGBA PNG bytes to top-down BGRA."""
    if not isinstance(png_bytes, bytes) or not png_bytes.startswith(PNG_SIGNATURE):
        raise ValueError("Invalid PNG signature")
    offset = len(PNG_SIGNATURE)
    width = height = color_type = None
    idat = bytearray()
    while offset < len(png_bytes):
        if len(png_bytes) - offset < 12:
            raise ValueError("Truncated PNG chunk")
        length = struct.unpack_from(">I", png_bytes, offset)[0]
        kind = png_bytes[offset + 4:offset + 8]
        end = offset + 12 + length
        if end > len(png_bytes):
            raise ValueError("Invalid PNG chunk length")
        data = png_bytes[offset + 8:offset + 8 + length]
        if kind == b"IHDR":
            width, height, depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", data)
            if depth != 8 or comp != 0 or filt != 0 or interlace != 0 or color_type not in (2, 6):
                raise ValueError("Unsupported PNG format")
        elif kind == b"IDAT":
            idat.extend(data)
        elif kind == b"IEND":
            break
        offset = end
    if width is None or height is None or not idat:
        raise ValueError("Missing PNG header or pixel data")
    bpp = 4 if color_type == 6 else 3
    stride = width * bpp
    raw = zlib.decompress(bytes(idat))
    if len(raw) != height * (1 + stride):
        raise ValueError("Decompressed PNG payload size mismatch")

    unfiltered = bytearray(height * stride)
    prev_row = bytes(stride)
    for y in range(height):
        src_off = y * (1 + stride)
        ftype = raw[src_off]
        scan = bytearray(raw[src_off + 1:src_off + 1 + stride])
        if ftype == 1:
            for i in range(bpp, stride):
                scan[i] = (scan[i] + scan[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                scan[i] = (scan[i] + prev_row[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = scan[i - bpp] if i >= bpp else 0
                scan[i] = (scan[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                left = scan[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                scan[i] = (scan[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        elif ftype != 0:
            raise ValueError("Unsupported PNG scanline filter")
        dst_off = y * stride
        unfiltered[dst_off:dst_off + stride] = scan
        prev_row = scan

    bgra = bytearray(width * height * 4)
    if bpp == 4:
        bgra[0::4] = unfiltered[2::4]
        bgra[1::4] = unfiltered[1::4]
        bgra[2::4] = unfiltered[0::4]
        bgra[3::4] = b"\xff" * (width * height)
    else:
        bgra[0::4] = unfiltered[2::3]
        bgra[1::4] = unfiltered[1::3]
        bgra[2::4] = unfiltered[0::3]
        bgra[3::4] = b"\xff" * (width * height)
    return bytes(bgra), int(width), int(height)


def _crop_and_bound_bgra(bgra: bytes, w: int, h: int, crop=None) -> tuple[bytes, int, int]:
    if (isinstance(crop, (list, tuple)) and len(crop) == 4
            and all(type(v) is int for v in crop)):
        cx, cy, cw, ch = crop
        x0 = max(0, min(w - 1, cx))
        y0 = max(0, min(h - 1, cy))
        x1 = max(x0 + 1, min(w, cx + cw))
        y1 = max(y0 + 1, min(h, cy + ch))
        nw, nh = x1 - x0, y1 - y0
        cropped = bytearray(nw * nh * 4)
        for row in range(nh):
            src_off = ((y0 + row) * w + x0) * 4
            dst_off = row * nw * 4
            cropped[dst_off:dst_off + nw * 4] = bgra[src_off:src_off + nw * 4]
        bgra, w, h = bytes(cropped), nw, nh

    while w * h > MAX_CAPTURE_PIXELS and w > 320 and h > 200:
        nw, nh = max(1, w // 2), max(1, h // 2)
        down = bytearray(nw * nh * 4)
        for ry in range(nh):
            sy = ry * 2
            for rx in range(nw):
                sx = rx * 2
                so = (sy * w + sx) * 4
                do = (ry * nw + rx) * 4
                down[do:do + 4] = bgra[so:so + 4]
        bgra, w, h = bytes(down), nw, nh
    return bgra, w, h


def _normalize_png_to_vdm(png_bytes: bytes, *, crop=None) -> tuple[bytes, int, int, int]:
    """Ensure PNG complies with VDM's strict canonical profile and size/color bounds."""
    if crop is None:
        try:
            w, h = validate_encoded_png(png_bytes)
            bgra, _, _ = _decode_png_to_bgra(png_bytes)
            colors = require_contentful_bgra_capture(bgra, w, h)
            return png_bytes, w, h, colors
        except ValueError:
            pass
    bgra, w, h = _decode_png_to_bgra(png_bytes)
    bgra, w, h = _crop_and_bound_bgra(bgra, w, h, crop=crop)
    colors = require_contentful_bgra_capture(bgra, w, h)
    encoded = encode_bgra_png(bgra, w, h)
    while len(encoded) > MAX_PNG_BYTES and w > 320 and h > 200:
        bgra, w, h = _crop_and_bound_bgra(bgra, w, h, crop=None)
        if w * h > MAX_CAPTURE_PIXELS // 2:
            nw, nh = max(1, w // 2), max(1, h // 2)
            down = bytearray(nw * nh * 4)
            for ry in range(nh):
                sy = ry * 2
                for rx in range(nw):
                    so = (sy * w + rx * 2) * 4
                    do = (ry * nw + rx) * 4
                    down[do:do + 4] = bgra[so:so + 4]
            bgra, w, h = bytes(down), nw, nh
        colors = require_contentful_bgra_capture(bgra, w, h)
        encoded = encode_bgra_png(bgra, w, h)
    return encoded, w, h, colors


def _validate_launch_options(raw) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("LAUNCH_OPTIONS_INVALID")
    allowed = {
        "file_path",
        "mesh_path",
        "width",
        "height",
        "clean_profile",
        "enable_bridge",
        "gpu_backend",
        "startup_timeout_seconds",
        "extra_args",
    }
    if not set(raw).issubset(allowed):
        raise ValueError("LAUNCH_OPTIONS_INVALID")
    clean: dict = {}
    for key in ("width", "height"):
        if key in raw:
            val = raw[key]
            lo, hi = (400, 3840) if key == "width" else (300, 2160)
            if type(val) is not int or not lo <= val <= hi:
                raise ValueError("LAUNCH_OPTIONS_INVALID")
            clean[key] = val
    for key in ("clean_profile", "enable_bridge"):
        if key in raw:
            if type(raw[key]) is not bool:
                raise ValueError("LAUNCH_OPTIONS_INVALID")
            clean[key] = raw[key]
    if "gpu_backend" in raw:
        val = raw["gpu_backend"]
        if val not in ("opengl", "vulkan"):
            raise ValueError("LAUNCH_OPTIONS_INVALID")
        clean["gpu_backend"] = val
    if "startup_timeout_seconds" in raw:
        val = raw["startup_timeout_seconds"]
        if type(val) is not int or not 10 <= val <= 120:
            raise ValueError("LAUNCH_OPTIONS_INVALID")
        clean["startup_timeout_seconds"] = val
    for key in ("file_path", "mesh_path"):
        if key in raw and raw[key] is not None:
            val = raw[key]
            if not isinstance(val, str) or not val.strip() or "\x00" in val or len(val) > 512:
                raise ValueError("LAUNCH_OPTIONS_INVALID")
            p = Path(val)
            if not p.is_absolute() or not p.is_file():
                raise ValueError("LAUNCH_FILE_NOT_FOUND")
            clean[key] = str(p.resolve(strict=True))
    if "extra_args" in raw:
        ea = raw["extra_args"]
        if (not isinstance(ea, list) or len(ea) > 8
                or any(not isinstance(item, str) or "\x00" in item or len(item) > 256 for item in ea)):
            raise ValueError("LAUNCH_OPTIONS_INVALID")
        clean["extra_args"] = list(ea)
    return clean


def _validate_observe_options(raw) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("OBSERVE_OPTIONS_INVALID")
    if not set(raw).issubset({"mode", "save_path", "crop"}):
        raise ValueError("OBSERVE_OPTIONS_INVALID")
    clean: dict = {}
    if "mode" in raw:
        if raw["mode"] not in ("auto", "app_native", "printwindow"):
            raise ValueError("OBSERVE_OPTIONS_INVALID")
        clean["mode"] = raw["mode"]
    if "crop" in raw and raw["crop"] is not None:
        crop = raw["crop"]
        if (not isinstance(crop, list) or len(crop) != 4
                or any(type(v) is not int for v in crop)
                or crop[0] < 0 or crop[1] < 0 or crop[2] < 1 or crop[3] < 1):
            raise ValueError("OBSERVE_OPTIONS_INVALID")
        clean["crop"] = list(crop)
    if "save_path" in raw and raw["save_path"] is not None:
        sp = raw["save_path"]
        if not isinstance(sp, str) or not sp.strip() or "\x00" in sp or len(sp) > 512:
            raise ValueError("OBSERVE_SAVE_PATH_INVALID")
        p = Path(sp)
        if not p.is_absolute() or p.suffix.lower() != ".png":
            raise ValueError("OBSERVE_SAVE_PATH_INVALID")
        clean["save_path"] = str(p)
    return clean


def _build_env_block(env: dict[str, str]):
    pairs = []
    for key in sorted(env.keys(), key=str.casefold):
        val = env[key]
        if "=" in key or "\x00" in key or "\x00" in str(val):
            continue
        pairs.append(f"{key}={val}")
    return ctypes.create_unicode_buffer("\0".join(pairs) + "\0\0")


class _LabBridgeClient:
    """Authenticated loopback TCP JSON client to the in-app lab bridge."""

    def __init__(self, ready_file: Path, token: str):
        self.ready_file = ready_file
        self.token = token
        self.port: int | None = None
        self.ready_info: dict | None = None

    def try_connect(self) -> bool:
        if self.port is not None:
            return True
        try:
            if not self.ready_file.is_file():
                return False
            data = json.loads(self.ready_file.read_text(encoding="utf-8"))
            port = data.get("port")
            if type(port) is int and 1 <= port <= 65535:
                self.port = port
                self.ready_info = data
                return True
        except Exception:
            return False
        return False

    def request(self, command: str, *, timeout_seconds: float = 30.0, **payload) -> dict:
        if not self.try_connect():
            return {"ok": False, "error_code": "LAB_BRIDGE_NOT_READY"}
        msg = {"token": self.token, "command": command, "timeout_seconds": timeout_seconds, **payload}
        encoded = (json.dumps(msg, ensure_ascii=True) + "\n").encode("utf-8")
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=float(timeout_seconds) + 5.0) as conn:
                conn.settimeout(float(timeout_seconds) + 5.0)
                conn.sendall(encoded)
                buf = bytearray()
                while len(buf) <= 8 * 1024 * 1024:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if b"\n" in buf:
                        break
                line = bytes(buf).split(b"\n", 1)[0]
                return json.loads(line.decode("utf-8", errors="strict"))
        except Exception as exc:
            return {
                "ok": False,
                "error_code": "LAB_BRIDGE_IO_FAILED",
                "message": f"{type(exc).__name__}: {exc}"[:240],
            }


class LabPrivateDesktopSession:
    """Private-desktop session owner tailored for long-lived GPU creative apps."""

    def __init__(
        self,
        api,
        startup_info_type,
        process_info_type,
        extended_limit_info_type,
        *,
        target_spec,
        target_def: dict,
        session_id: str,
        profile_dir: Path,
        launch_options: dict | None = None,
    ):
        self.api = api
        self._startup_info_type = startup_info_type
        self._process_info_type = process_info_type
        self._extended_limit_info_type = extended_limit_info_type
        self.session_id = session_id
        self.target_spec = target_spec
        self.target_def = dict(target_def)
        self.target_descriptor = target_spec.launch
        self.profile_dir = Path(profile_dir)
        self.launch_options = dict(launch_options or {})
        self.desktop_name = f"AIVDMLAB_{uuid.uuid4().hex[:12]}"
        self.bridge_token = secrets.token_hex(24)
        self.ready_file = self.profile_dir / "bridge-ready.json"
        self.bridge = _LabBridgeClient(self.ready_file, self.bridge_token)
        self.enable_bridge = self.launch_options.get("enable_bridge", True) is not False
        self.startup_timeout = int(
            self.launch_options.get(
                "startup_timeout_seconds",
                self.target_def.get("startup_timeout_seconds", 45),
            )
        )
        self.idle_timeout = int(self.target_def.get("idle_timeout_seconds", 1800))
        self.action_timeout = int(self.target_def.get("action_timeout_seconds", 60))

        self._host_thread_id: int | None = None
        try:
            tid = int(api.kernel32.GetCurrentThreadId())
            if tid > 0:
                self._host_thread_id = tid
        except Exception:
            pass
        self._commands: queue.Queue = queue.Queue(maxsize=1)
        self._pending_payload = None
        self._ready = threading.Event()
        self._thread = threading.Thread(
            target=self._owner, name=f"lab-desktop-{target_spec.app_id}", daemon=True
        )
        self._closed = False
        self._stop_requested = False
        self._state: dict = {"state": "starting"}
        self._lock = threading.Lock()

        try:
            self._thread.start()
        except Exception as exc:
            raise DiagnosticSessionStartFailure(
                f"Lab session worker failed to start: {type(exc).__name__}", self
            ) from exc

        wait_limit = max(20, self.startup_timeout + 10)
        if not self._ready.wait(wait_limit):
            try:
                receipt = self.close()
            except Exception as exc:
                receipt = self._state.get("stop_receipt")
                if not self._thread.is_alive() and self._cleanup_ok(receipt):
                    self._closed = True
                    raise DiagnosticSessionStartFailure(
                        "Lab session start timed out",
                        self,
                        receipt,
                        error_code=self._state.get("error_code"),
                    ) from exc
                raise DiagnosticSessionStartFailure("Lab session start timed out", self, receipt) from exc
            raise DiagnosticSessionStartFailure(
                "Lab session start timed out",
                self,
                receipt,
                error_code=self._state.get("error_code"),
            )

        if self._state.get("state") != "active":
            err = self._state.get("error", "LAB_SESSION_START_FAILED")
            self._thread.join(timeout=15)
            receipt = self._state.get("stop_receipt", {})
            raise DiagnosticSessionStartFailure(
                err, self, receipt, error_code=self._state.get("error_code")
            )

    @staticmethod
    def _cleanup_ok(receipt) -> bool:
        if not isinstance(receipt, dict):
            return False
        required = (
            "stopped",
            "target_stopped",
            "desktop_thread_restored",
            "desktop_handle_closed",
            "desktop_removed",
            "job_handle_closed",
            "input_desktop_unchanged",
        )
        return all(receipt.get(field) is True for field in required)

    @property
    def active(self) -> bool:
        return not self._closed and self._state.get("state") == "active"

    def _prepare_launch(self) -> tuple[str, list[str], dict[str, str]]:
        descriptor = self.target_descriptor
        executable = str(Path(descriptor.executable_path).resolve(strict=True))
        env = os.environ.copy()
        tmp_dir = self.profile_dir / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        env["TEMP"] = str(tmp_dir)
        env["TMP"] = str(tmp_dir)
        env["VDM_LAB_BRIDGE_TOKEN"] = self.bridge_token
        env["VDM_LAB_READY_FILE"] = str(self.ready_file)
        env["VDM_LAB_SESSION_DIR"] = str(self.profile_dir)

        kind = self.target_def["kind"]
        width = int(self.launch_options.get("width", 1600))
        height = int(self.launch_options.get("height", 900))
        args: list[str] = []

        if kind == "blender":
            cfg_dir = self.profile_dir / "config"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            clean_profile = bool(self.launch_options.get("clean_profile", False))
            src_pref = self.target_def.get("user_config_source")
            if not clean_profile and src_pref and Path(src_pref).is_file():
                shutil.copy2(src_pref, cfg_dir / "userpref.blend")
            env["BLENDER_USER_CONFIG"] = str(cfg_dir)
            if clean_profile:
                empty_scripts = self.profile_dir / "empty_scripts"
                empty_data = self.profile_dir / "empty_datafiles"
                empty_scripts.mkdir(parents=True, exist_ok=True)
                empty_data.mkdir(parents=True, exist_ok=True)
                env["BLENDER_USER_SCRIPTS"] = str(empty_scripts)
                env["BLENDER_USER_DATAFILES"] = str(empty_data)
            wintab_isolated = self._ensure_blender_no_wintab_userpref(
                executable=executable,
                cfg_dir=cfg_dir,
                clean_profile=clean_profile,
            )
            args.extend(["--window-geometry", "0", "0", str(width), str(height)])
            if clean_profile and not wintab_isolated:
                args.append("--factory-startup")
            if "gpu_backend" in self.launch_options:
                args.extend(["--gpu-backend", self.launch_options["gpu_backend"]])
            if "file_path" in self.launch_options:
                args.append(self.launch_options["file_path"])
            if self.enable_bridge:
                bridge_path = (_vdm_root() / "core" / "lab_bridges" / "blender_lab_bridge.py").resolve(
                    strict=True
                )
                args.extend(["--python", str(bridge_path)])
            if "extra_args" in self.launch_options:
                args.extend(self.launch_options["extra_args"])
            return executable, args, env

        if kind == "substance_painter":
            sp_plugins = self.profile_dir / "sp_plugins"
            startup_dir = sp_plugins / "startup"
            startup_dir.mkdir(parents=True, exist_ok=True)
            if self.enable_bridge:
                src_bridge = (
                    _vdm_root() / "core" / "lab_bridges" / "substance_painter_lab_bridge.py"
                ).resolve(strict=True)
                shutil.copy2(src_bridge, startup_dir / "vdm_lab_bridge.py")
            existing_pp = env.get("SUBSTANCE_PAINTER_PLUGINS_PATH", "").strip()
            env["SUBSTANCE_PAINTER_PLUGINS_PATH"] = (
                f"{sp_plugins}{os.pathsep}{existing_pp}" if existing_pp else str(sp_plugins)
            )
            args.append("--disable-version-checking")
            if "mesh_path" in self.launch_options:
                args.extend(["--mesh", self.launch_options["mesh_path"]])
            if "file_path" in self.launch_options:
                args.append(self.launch_options["file_path"])
            if "extra_args" in self.launch_options:
                args.extend(self.launch_options["extra_args"])
            return executable, args, env

        raise RuntimeError("LAB_TARGET_KIND_UNSUPPORTED")

    def _ensure_blender_no_wintab_userpref(
        self,
        *,
        executable: str,
        cfg_dir: Path,
        clean_profile: bool,
    ) -> bool:
        """Prevent isolated Blender from loading Wintab32.dll / Wacom_Tablet.dll.

        Setting ``preferences.inputs.tablet_api = 'WINDOWS_INK'`` inside the
        isolated ``userpref.blend`` keeps host Wacom WinTab/Photoshop pressure
        untouched when Blender launches on a private WinSta0 desktop.
        """
        userpref = cfg_dir / "userpref.blend"
        target_key = getattr(self.target_spec, "target_app_id", None) or Path(executable).parent.name
        safe_key = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(target_key))
        cache_file = self.profile_dir.parent / f"_clean_no_wintab_{safe_key}.blend"
        if clean_profile and cache_file.is_file():
            try:
                shutil.copy2(cache_file, userpref)
                return True
            except OSError:
                pass
        env = os.environ.copy()
        env["BLENDER_USER_CONFIG"] = str(cfg_dir)
        cmd = [executable, "-b"]
        if clean_profile:
            cmd.append("--factory-startup")
        cmd.extend([
            "--python-expr",
            "import bpy; bpy.context.preferences.inputs.tablet_api='WINDOWS_INK'; bpy.ops.wm.save_userpref()",
        ])
        try:
            proc = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                timeout=12,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
            if proc.returncode == 0 and userpref.is_file():
                if clean_profile:
                    try:
                        shutil.copy2(userpref, cache_file)
                    except OSError:
                        pass
                return True
        except Exception:
            pass
        return False

    def _run_input_worker(self, spec: dict, *, timeout_seconds: int = 15) -> dict:
        root = _vdm_root()
        worker_exe = None
        for cand in (root / "lab_input_worker.exe", root / "tools" / "lab_input_worker.exe"):
            if cand.is_file():
                worker_exe = str(cand)
                break
        if worker_exe:
            launch_exe = worker_exe
            launch_argv = [worker_exe]
        else:
            py_exe = _resolve_python_executable()
            worker_script = root / "core" / "lab_input_worker.py"
            if not py_exe or not worker_script.is_file():
                from core.lab_input_worker import execute_spec
                return execute_spec(spec)
            launch_exe = py_exe
            launch_argv = [py_exe, str(worker_script)]

        spec_fd, spec_name = tempfile.mkstemp(prefix="AIVDM_LAB_SPEC_", suffix=".json", dir=str(self.profile_dir))
        rep_fd, rep_name = tempfile.mkstemp(prefix="AIVDM_LAB_REP_", suffix=".json", dir=str(self.profile_dir))
        os.close(spec_fd)
        os.close(rep_fd)
        spec_file, rep_file = Path(spec_name), Path(rep_name)
        worker = self._process_info_type()
        k = self.api.kernel32
        try:
            spec_file.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
            startup = self._startup_info_type()
            startup.cb = ctypes.sizeof(startup)
            startup.lpDesktop = f"WinSta0\\{self.desktop_name}"
            cmd = ctypes.create_unicode_buffer(
                subprocess.list2cmdline(launch_argv + [str(spec_file), str(rep_file)])
            )
            if not k.CreateProcessW(
                launch_exe,
                cmd,
                None,
                None,
                False,
                CREATE_SUSPENDED,
                None,
                str(_vdm_root()),
                ctypes.byref(startup),
                ctypes.byref(worker),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            job = self._state.get("_job_handle")
            if job:
                k.AssignProcessToJobObject(job, worker.hProcess)
            if k.ResumeThread(worker.hThread) == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
            wait_ms = max(2000, min(45000, int(timeout_seconds) * 1000))
            if k.WaitForSingleObject(worker.hProcess, wait_ms) != WAIT_OBJECT_0:
                k.TerminateProcess(worker.hProcess, 0xDEAD)
                k.WaitForSingleObject(worker.hProcess, 1500)
                raise TimeoutError("Private desktop input worker timed out")
            if not rep_file.is_file():
                raise RuntimeError("Private desktop input worker returned no report")
            return json.loads(rep_file.read_text(encoding="utf-8"))
        finally:
            if worker.hProcess:
                if k.WaitForSingleObject(worker.hProcess, 0) != WAIT_OBJECT_0:
                    k.TerminateProcess(worker.hProcess, 0xDEAD)
                    k.WaitForSingleObject(worker.hProcess, 1500)
                if worker.hThread:
                    k.CloseHandle(worker.hThread)
                k.CloseHandle(worker.hProcess)
            spec_file.unlink(missing_ok=True)
            rep_file.unlink(missing_ok=True)

    def _owner(self):
        api = self.api
        u, k = api.user32, api.kernel32
        original = u.GetThreadDesktop(k.GetCurrentThreadId())
        desktop = job = None
        process = self._process_info_type()
        process_assigned = False
        thread_restored = False
        desktop_closed = False
        job_closed = False
        target_stopped = False
        target_exit_code = None
        job_terminated = False
        hwnd = None
        window_pid = None
        target_class = ""
        descriptor = self.target_descriptor
        input_before = None
        phase = "input_desktop_preflight"

        try:
            input_before = _read_input_desktop_name(api, self._host_thread_id)
            self._state["input_desktop_before"] = input_before
            if input_before != "Default":
                raise RuntimeError(
                    "HOST_INPUT_DESKTOP_INTERRUPTED" if input_before != "unknown"
                    else "HOST_INPUT_DESKTOP_UNKNOWN"
                )
            phase = "create_private_desktop"
            desktop = u.CreateDesktopW(self.desktop_name, None, None, 0, DESKTOP_ACCESS, None)
            if not desktop:
                raise ctypes.WinError(ctypes.get_last_error())

            executable, args, env_dict = self._prepare_launch()
            env_buf = _build_env_block(env_dict)
            startup = self._startup_info_type()
            startup.cb = ctypes.sizeof(startup)
            startup.lpDesktop = f"WinSta0\\{self.desktop_name}"
            command = ctypes.create_unicode_buffer(subprocess.list2cmdline([executable, *args]))

            job = k.CreateJobObjectW(None, None)
            if not job:
                raise ctypes.WinError(ctypes.get_last_error())
            limits = self._extended_limit_info_type()
            limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k.SetInformationJobObject(
                job,
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(limits),
                ctypes.sizeof(limits),
            ):
                raise ctypes.WinError(ctypes.get_last_error())

            if not k.CreateProcessW(
                executable,
                command,
                None,
                None,
                False,
                CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT,
                ctypes.cast(env_buf, ctypes.c_void_p),
                descriptor.working_directory,
                ctypes.byref(startup),
                ctypes.byref(process),
            ):
                raise ctypes.WinError(ctypes.get_last_error())

            target_pid = int(k.GetProcessId(process.hProcess))
            if target_pid <= 0:
                raise ctypes.WinError(ctypes.get_last_error())
            if not k.AssignProcessToJobObject(job, process.hProcess):
                raise ctypes.WinError(ctypes.get_last_error())
            process_assigned = True

            actual_sha = _file_sha256(Path(executable))
            if actual_sha != descriptor.executable_sha256:
                raise RuntimeError("TARGET_IMAGE_HASH_MISMATCH_AFTER_CREATE")
            if k.ResumeThread(process.hThread) == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())

            expected_executable = ntpath.normcase(ntpath.realpath(executable))
            expected_classes = descriptor.window_class_names
            kind = self.target_def["kind"]

            def scan_desktop_windows():
                candidates = []

                @api.CALLBACK
                def collect(cand, _param):
                    if not u.IsWindowVisible(cand):
                        return True
                    pid = wintypes.DWORD()
                    u.GetWindowThreadProcessId(cand, ctypes.byref(pid))
                    ph = k.OpenProcess(0x1000, False, pid.value)
                    if not ph:
                        return True
                    try:
                        in_job = wintypes.BOOL()
                        if not (k.IsProcessInJob(ph, job, ctypes.byref(in_job)) and in_job.value):
                            return True
                        image = ctypes.create_unicode_buffer(1024)
                        image_len = wintypes.DWORD(len(image))
                        if not k.QueryFullProcessImageNameW(ph, 0, image, ctypes.byref(image_len)):
                            return True
                        if ntpath.normcase(ntpath.realpath(image.value)) != expected_executable:
                            return True
                        class_buf = ctypes.create_unicode_buffer(260)
                        u.GetClassNameW(cand, class_buf, len(class_buf))
                        title_buf = ctypes.create_unicode_buffer(260)
                        u.GetWindowTextW(cand, title_buf, len(title_buf))
                        rect = _Rect()
                        if not u.GetWindowRect(cand, ctypes.byref(rect)):
                            return True
                        w = int(rect.right - rect.left)
                        h = int(rect.bottom - rect.top)
                        class_ok = any(
                            _matches_window_class_pattern(class_buf.value, pat)
                            for pat in expected_classes
                        )
                        if w >= 400 and h >= 300 and (class_ok or kind == "substance_painter"):
                            candidates.append((
                                int(cand),
                                int(pid.value),
                                class_buf.value,
                                title_buf.value,
                                w * h,
                            ))
                    finally:
                        k.CloseHandle(ph)
                    return True

                ctypes.set_last_error(0)
                ok = u.EnumDesktopWindows(desktop, collect, 0)
                if not ok and ctypes.get_last_error():
                    raise ctypes.WinError(ctypes.get_last_error())
                return candidates

            deadline = time.monotonic() + self.startup_timeout
            found_windows = []
            bridge_ready_since = None
            while time.monotonic() < deadline:
                if self._stop_requested:
                    raise RuntimeError("LAB_START_CANCELLED")
                if k.WaitForSingleObject(process.hProcess, 0) == WAIT_OBJECT_0:
                    raise RuntimeError(f"Lab process exited prematurely during startup (pid={target_pid})")
                bridge_ready = self.enable_bridge and self.bridge.try_connect()
                found_windows = scan_desktop_windows()
                if self.enable_bridge:
                    if bridge_ready:
                        if bridge_ready_since is None:
                            bridge_ready_since = time.monotonic()
                        b_hwnd = (
                            self.bridge.ready_info.get("hwnd")
                            if isinstance(self.bridge.ready_info, dict) else None
                        )
                        if isinstance(b_hwnd, int) and b_hwnd > 0:
                            if any(row[0] == b_hwnd for row in found_windows):
                                break
                            if found_windows and (time.monotonic() - bridge_ready_since) >= 12.0:
                                break
                        elif found_windows:
                            break
                elif found_windows:
                    break
                time.sleep(0.15)

            if not found_windows:
                raise TimeoutError(
                    f"Lab window did not appear within {self.startup_timeout}s; pid={target_pid}"
                )

            bridge_hwnd = (
                self.bridge.ready_info.get("hwnd")
                if isinstance(self.bridge.ready_info, dict) else None
            )
            chosen = None
            if isinstance(bridge_hwnd, int) and bridge_hwnd > 0:
                chosen = next((row for row in found_windows if row[0] == bridge_hwnd), None)
            if chosen is None:
                found_windows.sort(key=lambda row: row[4], reverse=True)
                chosen = found_windows[0]
            hwnd, window_pid, target_class, _title, _area = chosen

            phase = "input_desktop_postflight"
            input_after = _read_input_desktop_name(api, self._host_thread_id)
            if input_after != input_before:
                raise RuntimeError("HOST_INPUT_DESKTOP_CHANGED_DURING_START")
            if _is_on_input_desktop(api, hwnd, self._host_thread_id):
                raise RuntimeError("Lab window appeared on the input desktop")

            if ("width" in self.launch_options or "height" in self.launch_options) and hwnd:
                rw = int(self.launch_options.get("width", 1600))
                rh = int(self.launch_options.get("height", 900))
                try:
                    self._run_input_worker(
                        {"action": "resize_window", "hwnd": int(hwnd), "x": 0, "y": 0, "width": rw, "height": rh},
                        timeout_seconds=10,
                    )
                except Exception:
                    pass

            self._state = {
                "state": "active",
                "session_id": self.session_id,
                "desktop": self.desktop_name,
                "target_pid": target_pid,
                "window_pid": window_pid,
                "job_owned": True,
                "_job_handle": job,
                "window_id": int(hwnd),
                "window_absent_from_input_desktop": True,
                "input_desktop_before": input_before,
                "input_desktop_after": input_after,
                "input_desktop_unchanged": input_before == input_after,
                "executable_path": executable,
                "executable_sha256": descriptor.executable_sha256,
                "window_class": target_class,
                "display_enabled": False,
            }
            self._ready.set()

            last_activity = time.monotonic()
            while True:
                remaining = max(0.05, self.idle_timeout - (time.monotonic() - last_activity))
                try:
                    action, response = self._commands.get(timeout=min(remaining, 0.5))
                    payload = self._pending_payload
                    self._pending_payload = None
                except queue.Empty:
                    interruption = _input_desktop_interruption(
                        api, self._state.get("input_desktop_before", "unknown"), self._host_thread_id
                    )
                    if interruption:
                        self._state["interruption"] = interruption
                        break
                    if time.monotonic() - last_activity >= self.idle_timeout:
                        self._state["idle_timeout"] = True
                        break
                    if not _window_exists(api, desktop, hwnd, window_pid, None, None):
                        if k.WaitForSingleObject(process.hProcess, 0) == WAIT_OBJECT_0:
                            self._state["target_exited"] = True
                            break
                        rebound = scan_desktop_windows()
                        if rebound:
                            new_chosen = None
                            if self.enable_bridge and self.bridge.try_connect():
                                ping_info = self.bridge.request("ping", timeout_seconds=2.0)
                                ping_data = ping_info.get("data") if ping_info.get("ok") is True else None
                                ping_hwnd = ping_data.get("hwnd") if isinstance(ping_data, dict) else None
                                if isinstance(ping_hwnd, int) and ping_hwnd > 0:
                                    new_chosen = next((row for row in rebound if row[0] == ping_hwnd), None)
                            if new_chosen is None:
                                rebound.sort(key=lambda row: row[4], reverse=True)
                                new_chosen = rebound[0]
                            hwnd, window_pid, target_class, _title, _area = new_chosen
                            self._state["window_id"] = int(hwnd)
                            self._state["window_pid"] = int(window_pid)
                            self._state["window_class"] = target_class
                            continue
                        self._state["target_exited"] = True
                        break
                    continue

                try:
                    with self._lock:
                        stop_before = self._stop_requested and action != "stop"
                    if stop_before:
                        response.put({"error": "LAB_SESSION_STOPPING"})
                        break
                    if action == "observe":
                        response.put(self._observe_op(api, hwnd, payload or {}))
                    elif action == "act":
                        response.put(self._act_op(api, desktop, job, hwnd, payload or {}))
                    elif action == "stop":
                        response.put({"stopping": True})
                        break
                    else:
                        response.put({"error": "ACTION_INVALID"})
                    last_activity = time.monotonic()
                    interruption = _input_desktop_interruption(
                        api, self._state.get("input_desktop_before", "unknown"), self._host_thread_id
                    )
                    if interruption:
                        self._state["interruption"] = interruption
                        break
                except Exception as exc:
                    code = getattr(exc, "diagnostic_code", None)
                    if code in PRIVATE_DESKTOP_CAPTURE_DIAGNOSTIC_CODES:
                        response.put({"error_code": code})
                    else:
                        response.put({"error": f"{type(exc).__name__}: {exc}"[:240]})
        except Exception as exc:
            if not self._ready.is_set():
                self._state.update({
                    "state": "failed",
                    "error": f"{type(exc).__name__}: {exc}"[:900],
                    "error_code": "PRIVATE_DESKTOP_START_FAILED",
                    "error_phase": phase,
                })
                self._ready.set()
        finally:
            if self.bridge.try_connect():
                try:
                    self.bridge.request("shutdown", timeout_seconds=1.5)
                except Exception:
                    pass
            if process.hProcess:
                if hwnd:
                    u.PostMessageW(hwnd, 0x0010, 0, 0)
                wait = k.WaitForSingleObject(process.hProcess, 3500)
                target_stopped = wait == WAIT_OBJECT_0
                if not target_stopped and job and process_assigned:
                    job_terminated = bool(k.TerminateJobObject(job, 0xDEAD))
                    target_stopped = k.WaitForSingleObject(process.hProcess, 2000) == WAIT_OBJECT_0
                elif not target_stopped and not process_assigned:
                    if k.TerminateProcess(process.hProcess, 0xDEAD):
                        target_stopped = k.WaitForSingleObject(process.hProcess, 1500) == WAIT_OBJECT_0
                exit_code = wintypes.DWORD()
                if k.GetExitCodeProcess(process.hProcess, ctypes.byref(exit_code)):
                    target_exit_code = int(exit_code.value)
                if process.hThread:
                    k.CloseHandle(process.hThread)
                k.CloseHandle(process.hProcess)
            else:
                target_stopped = True
            if job and process_assigned and not job_terminated:
                job_terminated = bool(k.TerminateJobObject(job, 0xDEAD))
            if original:
                current = u.GetThreadDesktop(k.GetCurrentThreadId())
                try:
                    thread_restored = api.object_name(current) == api.object_name(original)
                except Exception:
                    thread_restored = False
                if not thread_restored and u.SetThreadDesktop(original):
                    try:
                        thread_restored = (
                            api.object_name(u.GetThreadDesktop(k.GetCurrentThreadId()))
                            == api.object_name(original)
                        )
                    except Exception:
                        thread_restored = False
            deadline_w = time.monotonic() + 2.5
            owned_window_removed = not hwnd
            while hwnd and time.monotonic() < deadline_w:
                if not _window_exists(api, desktop, hwnd, window_pid, None, None):
                    owned_window_removed = True
                    break
                time.sleep(0.05)
            if job:
                job_closed = bool(k.CloseHandle(job))
            if desktop and thread_restored:
                desktop_closed = bool(u.CloseDesktop(desktop))
            desktop_removed = False
            if desktop_closed:
                deadline_d = time.monotonic() + 3.5
                while time.monotonic() < deadline_d:
                    try:
                        if not api.desktop_exists(self.desktop_name):
                            desktop_removed = True
                            break
                    except Exception:
                        desktop_removed = False
                        break
                    time.sleep(0.05)
            try:
                input_after = _read_input_desktop_name(api, self._host_thread_id)
            except Exception:
                input_after = "unknown"
            receipt = {
                "stopped": (
                    target_stopped
                    and thread_restored
                    and desktop_closed
                    and job_closed
                    and desktop_removed
                    and owned_window_removed
                    and input_after == self._state.get("input_desktop_before")
                ),
                "desktop_created": desktop is not None,
                "job_created": job is not None,
                "process_created": bool(process.hProcess),
                "window_created": bool(hwnd),
                "target_stopped": target_stopped,
                "target_exit_code": target_exit_code,
                "job_terminated": job_terminated,
                "desktop_thread_restored": thread_restored,
                "desktop_handle_closed": desktop_closed,
                "desktop_removed": desktop_removed,
                "owned_window_removed": owned_window_removed,
                "job_handle_closed": job_closed,
                "input_desktop_after": input_after,
                "input_desktop_unchanged": input_after == self._state.get("input_desktop_before"),
                "interruption": self._state.get("interruption"),
            }
            self._state.update({"state": "closed", "stop_receipt": receipt})
            self._closed = True

    def _observe_op(self, api, hwnd: int, options: dict) -> dict:
        expected_desktop = self._state.get("input_desktop_before")
        interruption = _input_desktop_interruption(api, expected_desktop, self._host_thread_id)
        if interruption:
            return {"session_state": "interrupted", **interruption}
        if not _window_absent_from_input_desktop(api, hwnd, self._host_thread_id):
            return {"session_state": "interrupted", "error_code": "TARGET_ON_INPUT_DESKTOP"}

        mode = options.get("mode", "auto")
        crop = options.get("crop")
        png_bytes = None
        capture_source = None
        errors = []

        if mode in ("auto", "app_native") and self.bridge.try_connect():
            resp = self.bridge.request("screenshot", timeout_seconds=25.0, crop=crop)
            if resp.get("ok") is True and isinstance(resp.get("png_base64"), str):
                try:
                    raw_png = base64.b64decode(resp["png_base64"], validate=True)
                    png_bytes, width, height, color_count = _normalize_png_to_vdm(
                        raw_png, crop=None if resp.get("capture_source") else crop
                    )
                    capture_source = resp.get("capture_source") or "bridge_screenshot"
                except Exception as exc:
                    errors.append(f"bridge_normalize:{exc}")
                    png_bytes = None
            else:
                errors.append(f"bridge_screenshot:{resp.get('error_code', 'failed')}")

        if png_bytes is None and mode in ("auto", "printwindow"):
            try:
                raw_png, _pw_w, _pw_h, _pw_c = api.capture_png(hwnd)
                png_bytes, width, height, color_count = _normalize_png_to_vdm(raw_png, crop=crop)
                capture_source = "win32_printwindow"
            except Exception as exc:
                errors.append(f"printwindow:{exc}")
                png_bytes = None

        if png_bytes is None:
            return {
                "session_state": "active",
                "error_code": "capture_content_invalid",
                "detail": "; ".join(errors)[:240],
            }

        saved_path = None
        if options.get("save_path"):
            out_path = Path(options["save_path"])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_out = out_path.with_name(f".{out_path.name}.{uuid.uuid4().hex[:8]}.tmp")
            tmp_out.write_bytes(png_bytes)
            os.replace(tmp_out, out_path)
            saved_path = str(out_path)

        title = ctypes.create_unicode_buffer(512)
        api.user32.GetWindowTextW(hwnd, title, len(title))

        app_state = None
        if self.bridge.try_connect():
            ping_resp = self.bridge.request("ping", timeout_seconds=5.0)
            if ping_resp.get("ok") is True:
                app_state = ping_resp.get("data")

        accessibility = {
            "window_title": title.value[:120],
            "window_class": self._state.get("window_class"),
            "width": int(width),
            "height": int(height),
            "capture_source": capture_source,
            "bridge_connected": self.bridge.port is not None,
            "app_state": app_state,
            "saved_path": saved_path,
        }
        encoded_acc = json.dumps(accessibility, ensure_ascii=False, separators=(",", ":"))
        if len(encoded_acc.encode("utf-8")) > 14000:
            accessibility["app_state"] = None

        return {
            "session_state": "active",
            "window_id": int(hwnd),
            "title": title.value[:120],
            "width": int(width),
            "height": int(height),
            "input_desktop_unchanged": True,
            "unique_sample_colors": int(color_count),
            "png_bytes": png_bytes,
            "content_verified": color_count >= 3,
            "sampled_color_count": int(color_count),
            "accessibility": accessibility,
        }

    def _act_op(self, api, _desktop, _job, hwnd: int, payload: dict) -> dict:
        action_id = payload.get("action_id")
        params = dict(payload.get("params") or {})
        timeout_seconds = int(payload.get("timeout_seconds") or self.action_timeout)
        expected_desktop = self._state.get("input_desktop_before")

        interruption = _input_desktop_interruption(api, expected_desktop, self._host_thread_id)
        if interruption:
            return {"performed": False, **interruption}
        if not _window_absent_from_input_desktop(api, hwnd, self._host_thread_id):
            return {"performed": False, "error_code": "TARGET_ON_INPUT_DESKTOP"}

        result: dict
        if action_id == "ping_window":
            u = api.user32
            tbuf = ctypes.create_unicode_buffer(512)
            u.GetWindowTextW(hwnd, tbuf, len(tbuf))
            cbuf = ctypes.create_unicode_buffer(260)
            u.GetClassNameW(hwnd, cbuf, len(cbuf))
            res_ptr = ctypes.c_size_t()
            responsive = bool(
                u.SendMessageTimeoutW(hwnd, 0x0000, 0, None, 0x0002, 1500, ctypes.byref(res_ptr))
            )
            bridge_ping = None
            if self.bridge.try_connect():
                pr = self.bridge.request("ping", timeout_seconds=5.0)
                if pr.get("ok") is True:
                    bridge_ping = pr.get("data")
            result = {
                "performed": responsive,
                "postcondition": {"Responsive": "True"} if responsive else None,
                "details": {
                    "window_id": int(hwnd),
                    "title": tbuf.value[:120],
                    "window_class": cbuf.value[:120],
                    "responsive": responsive,
                    "bridge_connected": self.bridge.port is not None,
                    "bridge": bridge_ping,
                },
            }
        elif action_id == "inspect_controls":
            win_info = self._run_input_worker(
                {"action": "inspect_controls", "hwnd": int(hwnd)}, timeout_seconds=15
            )
            bridge_state = None
            if self.bridge.try_connect():
                sr = self.bridge.request("inspect_state", timeout_seconds=12.0)
                if sr.get("ok") is True:
                    bridge_state = sr.get("data")
            controls = []
            if isinstance(win_info.get("controls"), list):
                controls.extend(win_info["controls"][:100])
            if isinstance(bridge_state, dict) and isinstance(bridge_state.get("widgets"), list):
                for w in bridge_state["widgets"][:100]:
                    controls.append({
                        "control_type": w.get("class", "Widget"),
                        "name": w.get("text") or w.get("objectName", ""),
                        "rect": w.get("rect"),
                    })
            result = {
                "performed": True,
                "postcondition": {"ControlsInspected": "True"},
                "controls": controls[:150],
                "details": {
                    "window_id": int(hwnd),
                    "rect": win_info.get("rect"),
                    "bridge_state": bridge_state,
                },
            }
        elif action_id == "list_windows":
            owned_pids = [int(self._state.get("target_pid") or 0)]
            if self._state.get("window_pid"):
                owned_pids.append(int(self._state["window_pid"]))
            worker_res = self._run_input_worker(
                {"action": "list_windows", "owned_pids": [p for p in owned_pids if p > 0]},
                timeout_seconds=10,
            )
            result = {
                "performed": worker_res.get("performed") is True,
                "details": {"windows": worker_res.get("windows", [])},
            }
        elif action_id == "exec_python":
            code = params.get("code")
            if not isinstance(code, str) or not code.strip():
                result = {"performed": False, "error_code": "EXEC_CODE_INVALID"}
            elif not self.bridge.try_connect():
                result = {"performed": False, "error_code": "LAB_BRIDGE_NOT_READY"}
            else:
                exec_timeout = min(115, max(5, int(params.get("timeout_seconds", timeout_seconds))))
                br = self.bridge.request("exec_python", timeout_seconds=float(exec_timeout), code=code)
                result = {
                    "performed": br.get("ok") is True,
                    "details": {
                        "ok": br.get("ok") is True,
                        "stdout": br.get("stdout", ""),
                        "stderr": br.get("stderr", ""),
                        "result": br.get("result"),
                        "traceback": br.get("traceback"),
                        "error_code": br.get("error_code"),
                    },
                }
        elif action_id == "wait_idle":
            secs = params.get("seconds", 1.0)
            if type(secs) not in (int, float) or not 0.05 <= float(secs) <= 15.0:
                secs = 1.0
            time.sleep(float(secs))
            ping_res = self._act_op(api, _desktop, _job, hwnd, {"action_id": "ping_window"})
            result = {
                "performed": bool(ping_res.get("performed")),
                "details": {"slept_seconds": float(secs), "ping": ping_res.get("details")},
            }
        elif action_id in {"resize_window", "click", "drag", "scroll", "key", "type_text"}:
            target_hwnd = int(params.get("target_hwnd") or hwnd)
            dispatch_mode = str(params.get("dispatch", "auto")).lower()
            use_qt_bridge = (
                self.target_def["kind"] == "substance_painter"
                and dispatch_mode in ("auto", "qt")
                and self.bridge.try_connect()
                and target_hwnd == hwnd
            )
            if use_qt_bridge:
                qt_params = dict(params, kind=action_id)
                br = self.bridge.request("qt_input", timeout_seconds=20.0, params=qt_params)
                qt_data = br.get("data") if isinstance(br.get("data"), dict) else {}
                if action_id == "resize_window" and qt_data.get("performed"):
                    try:
                        self._run_input_worker(
                            {"action": "resize_window", "hwnd": target_hwnd, **params},
                            timeout_seconds=10,
                        )
                    except Exception:
                        pass
                result = {
                    "performed": br.get("ok") is True and qt_data.get("performed") is True,
                    "details": {"dispatch": "qt_bridge", **qt_data, "error_code": br.get("error_code")},
                }
            else:
                if action_id == "key" and "keys" not in params and isinstance(params.get("key"), str):
                    params["keys"] = params["key"]
                worker_res = self._run_input_worker(
                    {"action": action_id, "hwnd": target_hwnd, **params},
                    timeout_seconds=min(30, timeout_seconds),
                )
                result = {
                    "performed": worker_res.get("performed") is True,
                    "details": {"dispatch": "win32_private_desktop", **worker_res},
                }
        else:
            result = {"performed": False, "error_code": "LAB_ACTION_UNSUPPORTED"}

        result["target_absent_from_input_desktop"] = _window_absent_from_input_desktop(
            api, hwnd, self._host_thread_id
        )
        result["input_desktop_unchanged"] = (
            _input_desktop_interruption(api, expected_desktop, self._host_thread_id) is None
        )
        return result

    def _request(self, action: str, payload=None, *, timeout_seconds: int = 30) -> dict:
        with self._lock:
            if self._closed and action != "stop":
                raise RuntimeError("Lab session is already closed")
            if action == "stop" and (self._closed or not self._thread.is_alive()):
                receipt = self._state.get("stop_receipt")
                if not isinstance(receipt, dict):
                    raise RuntimeError("Lab stop receipt unavailable")
                self._closed = True
                return dict(receipt)
            if action == "stop" and (self._stop_requested or not self._ready.is_set()):
                self._stop_requested = True
                wait_stop = True
            else:
                if self._stop_requested:
                    raise RuntimeError("Lab session is stopping")
                if self._commands.full():
                    raise RuntimeError("A lab session operation is already pending")
                resp_q: queue.Queue = queue.Queue(maxsize=1)
                self._pending_payload = payload
                self._commands.put_nowait((action, resp_q))
                if action == "stop":
                    self._stop_requested = True
                wait_stop = False
        if wait_stop:
            return self._wait_for_stop()
        try:
            res = resp_q.get(timeout=max(10, int(timeout_seconds)))
        except queue.Empty as exc:
            raise TimeoutError("Lab session operation timed out") from exc
        if action == "stop":
            return self._wait_for_stop()
        return res

    def _wait_for_stop(self) -> dict:
        self._thread.join(timeout=15)
        if self._thread.is_alive():
            raise TimeoutError("Lab session cleanup exceeded bound")
        with self._lock:
            self._closed = True
            receipt = self._state.get("stop_receipt")
        if not isinstance(receipt, dict):
            raise RuntimeError("Lab stop receipt unavailable")
        return dict(receipt)

    def identity(self) -> dict:
        state = dict(self._state)
        if state.get("state") != "active" or self._closed:
            raise RuntimeError("Lab session is not active")
        return {
            "process_id": state.get("window_pid"),
            "window_id": state.get("window_id"),
            "job_owned": True,
            "window_absent_from_input_desktop": state.get("window_absent_from_input_desktop") is True,
            "input_desktop_unchanged": state.get("input_desktop_unchanged") is True,
            "input_desktop_before": state.get("input_desktop_before"),
            "input_desktop_after": state.get("input_desktop_after"),
            "executable_path": state.get("executable_path"),
            "executable_sha256": state.get("executable_sha256"),
        }

    def observe(self, *, timeout_seconds: int, options: dict | None = None) -> dict:
        return self._request("observe", options or {}, timeout_seconds=max(20, timeout_seconds))

    def invoke(self, action_id: str, *, params: dict | None = None, timeout_seconds: int) -> dict:
        return self._request(
            "act",
            {"action_id": action_id, "params": params or {}, "timeout_seconds": timeout_seconds},
            timeout_seconds=max(20, timeout_seconds + 5),
        )

    def stop(self, *, timeout_seconds: int) -> dict:
        return self._request("stop", None, timeout_seconds=max(15, timeout_seconds))

    def close(self) -> dict:
        return self.stop(timeout_seconds=15)


def _is_on_input_desktop(api, hwnd: int, manager_thread_id: int | None = None) -> bool:
    return not _window_absent_from_input_desktop(api, hwnd, manager_thread_id)


class LabPrivateDesktopBackend:
    """Private-desktop backend for Blender 5.2.5, Blender 5.0, and Substance Painter."""

    def __init__(self, *, runtime_types, session_factory=None, clock=None, temp_root: Path | None = None):
        self._types = runtime_types
        self._session_factory = session_factory
        self._clock = clock or time.monotonic
        self._temp_root = Path(temp_root or tempfile.gettempdir()).resolve()
        self._defs = {item["target_app_id"]: item for item in LAB_TARGET_DEFINITIONS}

    @staticmethod
    def timeouts_for(target_app_id: str) -> dict | None:
        return LAB_TARGET_TIMEOUTS.get(target_app_id)

    def _prepare_profile(self, target_app_id: str) -> Path:
        profile_dir = Path(
            tempfile.mkdtemp(prefix=f"aivdm-lab-{target_app_id}-", dir=str(self._temp_root))
        ).resolve(strict=True)
        if profile_dir.parent != self._temp_root or profile_dir.is_symlink():
            raise OSError("Lab profile directory ownership verification failed")
        return profile_dir

    def _remove_profile(self, profile_dir: Path | None) -> bool:
        if profile_dir is None:
            return True
        try:
            candidate = Path(profile_dir)
            resolved = candidate.resolve(strict=True)
            if (resolved.parent != self._temp_root
                    or not resolved.name.startswith("aivdm-lab-")
                    or candidate.is_symlink()):
                return False
            shutil.rmtree(resolved, ignore_errors=False)
            return not resolved.exists()
        except FileNotFoundError:
            return True
        except OSError:
            try:
                shutil.rmtree(profile_dir, ignore_errors=True)
            except Exception:
                pass
            return not Path(profile_dir).exists()

    def start(
        self,
        target,
        session_id: str,
        *,
        output_request=None,
        timeout_seconds: int = 45,
        launch_options: dict | None = None,
    ):
        types = self._types
        target_def = self._defs.get(getattr(target, "app_id", ""))
        if (target_def is None or not isinstance(target, types.TargetSpec)
                or target.launch is None or not isinstance(output_request, types.OutputRequest)):
            raise types.BackendStartError("TARGET_DESCRIPTOR_INVALID", target_created=False)
        try:
            clean_options = _validate_launch_options(launch_options)
        except ValueError as exc:
            raise types.BackendStartError(str(exc), target_created=False) from exc

        verified = types.verify_target_executable_identity(target.launch)
        if verified.get("verified") is not True:
            raise types.BackendStartError(
                verified.get("error_code", "TARGET_IMAGE_UNAVAILABLE"), target_created=False
            )

        profile_dir = self._prepare_profile(target.app_id)
        try:
            if self._session_factory is not None:
                session = self._session_factory(
                    target, session_id, profile_dir=profile_dir, launch_options=clean_options,
                    timeout_seconds=timeout_seconds,
                )
            else:
                session = LabPrivateDesktopSession(
                    _Win32(),
                    _StartupInfo,
                    _ProcessInformation,
                    _ExtendedLimitInformation,
                    target_spec=target,
                    target_def=target_def,
                    session_id=session_id,
                    profile_dir=profile_dir,
                    launch_options=clean_options,
                )
        except DiagnosticSessionStartFailure as exc:
            if exc.cleanup_verified:
                self._remove_profile(profile_dir)
                raise types.BackendStartError(exc.error_code, target_created=False) from exc
            session = exc.session
            if session is not None and not getattr(session, "_thread", SimpleNamespace(is_alive=lambda: False)).is_alive():
                receipt = getattr(session, "_state", {}).get("stop_receipt")
                if startup_resources_absent_verified(receipt) or LabPrivateDesktopSession._cleanup_ok(receipt):
                    self._remove_profile(profile_dir)
                    raise types.BackendStartError(exc.error_code, target_created=False) from exc
            self._remove_profile(profile_dir)
            raise types.BackendStartError(exc.error_code, target_created=False) from exc
        except types.BackendStartError:
            self._remove_profile(profile_dir)
            raise
        except Exception as exc:
            self._remove_profile(profile_dir)
            raise types.BackendStartError("LAB_SESSION_START_FAILED", target_created=False) from exc

        identity = session.identity()
        binding = SimpleNamespace(
            session=session,
            target=target,
            session_id=session_id,
            identity=dict(identity),
            started_at=self._clock(),
            profile_dir=profile_dir,
        )
        ok_proof = (
            type(identity.get("process_id")) is int and identity["process_id"] > 0
            and type(identity.get("window_id")) is int and identity["window_id"] > 0
            and identity.get("job_owned") is True
            and identity.get("window_absent_from_input_desktop") is True
            and identity.get("input_desktop_unchanged") is True
        )
        if not ok_proof:
            return types.TargetHandle(binding, BACKEND_ID, 0, 0, False, False, False)
        return types.TargetHandle(
            binding, BACKEND_ID, identity["process_id"], identity["window_id"], True, True, True
        )

    def _binding(self, handle):
        if (not isinstance(handle, self._types.TargetHandle)
                or handle.backend != BACKEND_ID
                or not hasattr(handle.opaque, "session")):
            raise self._types.BackendOperationError(
                "ISOLATED_TARGET_HANDLE_INVALID", interrupt_reason="target_lost"
            )
        return handle.opaque

    def observe(self, handle, *, timeout_seconds: int = 30, options: dict | None = None):
        binding = self._binding(handle)
        types = self._types
        clean_options = _validate_observe_options(options)
        try:
            result = binding.session.observe(timeout_seconds=timeout_seconds, options=clean_options)
        except Exception as exc:
            raise types.BackendOperationError(
                "TARGET_OBSERVE_FAILED", interrupt_reason="capture_failed"
            ) from exc

        diag_code = result.get("error_code") if isinstance(result, dict) else None
        if diag_code in PRIVATE_DESKTOP_CAPTURE_DIAGNOSTIC_CODES:
            raise types.BackendOperationError(
                "TARGET_OBSERVE_FAILED", interrupt_reason="capture_failed", diagnostic_code=diag_code
            )
        if not isinstance(result, dict) or result.get("session_state") != "active":
            raise types.BackendOperationError(
                "TARGET_OBSERVATION_UNAVAILABLE", interrupt_reason="capture_failed"
            )
        png = result.get("png_bytes")
        accessibility = result.get("accessibility")
        if (not isinstance(png, bytes) or not png.startswith(PNG_SIGNATURE)
                or len(png) > MAX_PNG_BYTES or not isinstance(accessibility, dict)):
            raise types.BackendOperationError(
                "TARGET_CAPTURE_UNVERIFIED", interrupt_reason="capture_failed"
            )
        validate_encoded_png(png)
        return types.Observation(png, dict(accessibility))

    def act(
        self,
        handle,
        action_id: str,
        *,
        timeout_seconds: int = 60,
        params: dict | None = None,
    ) -> dict:
        binding = self._binding(handle)
        types = self._types
        if action_id not in binding.target.action_ids:
            raise types.BackendOperationError("ACTION_NOT_ALLOWLISTED", interrupt_reason="target_lost")
        try:
            result = binding.session.invoke(
                action_id, params=params or {}, timeout_seconds=timeout_seconds
            )
        except Exception as exc:
            raise types.BackendOperationError("TARGET_ACTION_FAILED", interrupt_reason="target_lost") from exc
        if (not isinstance(result, dict)
                or result.get("target_absent_from_input_desktop") is not True
                or result.get("input_desktop_unchanged") is not True):
            raise types.BackendOperationError(
                "TARGET_ACTION_ISOLATION_FAILED", interrupt_reason="target_lost"
            )
        response = {
            "performed": result.get("performed") is True,
            "status_verified": True,
            "target_absent_from_input_desktop": True,
            "input_desktop_unchanged": True,
            "postcondition": result.get("postcondition") or {"ActionExecuted": str(result.get("performed") is True)},
        }
        if isinstance(result.get("details"), dict):
            response["details"] = result["details"]
        if isinstance(result.get("controls"), list):
            response["controls"] = result["controls"]
        if isinstance(result.get("error_code"), str):
            response["error_code"] = result["error_code"]
        return response

    def stop(self, handle, *, timeout_seconds: int = 15):
        binding = self._binding(handle)
        receipt_type = self._types.StopReceipt
        try:
            raw = binding.session.stop(timeout_seconds=timeout_seconds)
        except Exception:
            return receipt_type(False, False, False, False, False, False, profile_data_removed=False)
        removed = self._remove_profile(binding.profile_dir)
        return receipt_type(
            stopped=raw.get("stopped") is True,
            target_stopped=raw.get("target_stopped") is True,
            job_closed=(
                raw.get("job_closed") is True
                if "job_closed" in raw else raw.get("job_handle_closed") is True
            ),
            desktop_removed=raw.get("desktop_removed") is True,
            input_desktop_unchanged=raw.get("input_desktop_unchanged") is True,
            output_lease_released=True,
            profile_data_removed=removed,
        )


class CompositeTaskBackend:
    """Routes lab targets to LabPrivateDesktopBackend and preserves legacy backend untouched."""

    def __init__(self, default_backend, lab_backend: LabPrivateDesktopBackend, lab_app_ids):
        self._default_backend = default_backend
        self._lab_backend = lab_backend
        self._lab_app_ids = frozenset(lab_app_ids)

    def timeouts_for(self, target_app_id: str) -> dict | None:
        if target_app_id in self._lab_app_ids:
            return self._lab_backend.timeouts_for(target_app_id)
        fn = getattr(self._default_backend, "timeouts_for", None)
        return fn(target_app_id) if callable(fn) else None

    def start(self, target, session_id: str, *, output_request=None, timeout_seconds: int,
              launch_options: dict | None = None):
        if getattr(target, "app_id", None) in self._lab_app_ids:
            return self._lab_backend.start(
                target, session_id, output_request=output_request,
                timeout_seconds=timeout_seconds, launch_options=launch_options,
            )
        return self._default_backend.start(
            target, session_id, output_request=output_request, timeout_seconds=timeout_seconds
        )

    def observe(self, handle, *, timeout_seconds: int, options: dict | None = None):
        if getattr(handle, "backend", None) == BACKEND_ID:
            return self._lab_backend.observe(handle, timeout_seconds=timeout_seconds, options=options)
        return self._default_backend.observe(handle, timeout_seconds=timeout_seconds)

    def act(self, handle, action_id: str, *, timeout_seconds: int, params: dict | None = None) -> dict:
        if getattr(handle, "backend", None) == BACKEND_ID:
            return self._lab_backend.act(
                handle, action_id, timeout_seconds=timeout_seconds, params=params
            )
        return self._default_backend.act(handle, action_id, timeout_seconds=timeout_seconds)

    def stop(self, handle, *, timeout_seconds: int):
        if getattr(handle, "backend", None) == BACKEND_ID:
            return self._lab_backend.stop(handle, timeout_seconds=timeout_seconds)
        return self._default_backend.stop(handle, timeout_seconds=timeout_seconds)


def build_lab_targets(runtime_module) -> dict:
    """Build attested private-desktop TargetSpec map for installed creative lab apps."""
    action_cls = getattr(runtime_module, "TargetActionDescriptor")
    launch_cls = getattr(runtime_module, "TargetLaunchDescriptor")
    spec_cls = getattr(runtime_module, "TargetSpec")
    targets = {}
    for entry in LAB_TARGET_DEFINITIONS:
        if not entry.get("executable_path"):
            continue
        exe_path = Path(entry["executable_path"])
        try:
            resolved = exe_path.resolve(strict=True)
            if not resolved.is_file():
                continue
            actual_sha = _file_sha256(resolved)
        except OSError:
            continue
        pinned_sha = entry.get("executable_sha256")
        if pinned_sha and actual_sha.casefold() != pinned_sha.casefold():
            continue
        actions = tuple(
            action_cls(
                action_id,
                "Window",
                entry["display_name"],
                "Responsive" if action_id == "ping_window"
                else "ControlsInspected" if action_id == "inspect_controls"
                else "ActionExecuted",
                "True",
            )
            for action_id in LAB_ACTION_IDS
        )
        descriptor = launch_cls(
            executable_path=str(resolved),
            executable_sha256=actual_sha.lower(),
            arguments=(f"--vdm-lab-profile={TASK_PROFILE_TOKEN}",),
            working_directory=str(resolved.parent),
            window_class_names=tuple(entry["window_class_names"]),
            actions=actions,
            cleanup_timeout_seconds=15,
            maximum_session_seconds=3600,
        )
        spec = spec_cls(
            app_id=entry["target_app_id"],
            action_ids=descriptor.action_ids,
            launch=descriptor,
            minimum_output_count=0,
            maximum_output_count=0,
            output_profiles=frozenset({"private"}),
            isolation_mode="private_desktop",
        )
        targets[spec.app_id] = spec
    return targets


def wrap_backend(default_backend, lab_targets: dict, runtime_types) -> CompositeTaskBackend:
    lab_backend = LabPrivateDesktopBackend(runtime_types=runtime_types)
    return CompositeTaskBackend(default_backend, lab_backend, lab_targets.keys())
