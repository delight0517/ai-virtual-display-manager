"""In-app loopback lab bridge for Blender 5.0 / 5.2.5 inside VDM private desktops."""
from __future__ import annotations

import base64
import contextlib
import ctypes
from ctypes import wintypes
import hmac
import io
import json
import os
from pathlib import Path
import queue
import socket
import struct
import tempfile
import threading
import time
import traceback
import uuid
import zlib

MAX_LINE_BYTES = 2 * 1024 * 1024
MAX_CAPTURE_PIXELS = 4_000_000
MAX_PNG_BYTES = 3_565_158  # Keep safely under VDM's 4 MiB packet limit.
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_TOKEN = os.environ.get("VDM_LAB_BRIDGE_TOKEN", "")
_READY_FILE = os.environ.get("VDM_LAB_READY_FILE", "")
_SESSION_DIR = Path(os.environ.get("VDM_LAB_SESSION_DIR") or tempfile.gettempdir())

_REQUEST_QUEUE: queue.Queue = queue.Queue()
_SERVER_LOCK = threading.Lock()
_SERVER: socket.socket | None = None
_PORT: int | None = None
_STOP_EVENT = threading.Event()
_READY_WRITTEN = False


def _find_blender_hwnd() -> int | None:
    if os.name != "nt":
        return None
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=False)
        target_pid = os.getpid()
        best: list[tuple[int, int]] = []
        rect_struct = wintypes.RECT
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        @callback_type
        def enum_cb(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) != target_pid:
                return True
            rect = rect_struct()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                w = int(rect.right - rect.left)
                h = int(rect.bottom - rect.top)
                if w >= 200 and h >= 150:
                    best.append((w * h, int(hwnd)))
            return True

        user32.EnumWindows(enum_cb, 0)
        if not best:
            return None
        best.sort(reverse=True)
        return best[0][1]
    except Exception:
        return None


def _json_safe(value):
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except Exception:
        return repr(value)


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    body = kind + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def _encode_canonical_rgba_png(rgba_top_down) -> bytes:
    """Encode an (H, W, 4) uint8 numpy RGBA array to filter-0 canonical VDM PNG bytes."""
    import numpy as np

    h, w, _ = rgba_top_down.shape
    rows = np.zeros((h, w * 4 + 1), dtype=np.uint8)
    rows[:, 1:] = rgba_top_down.reshape(h, w * 4)
    compressed = zlib.compress(rows.tobytes(), level=6)
    return (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def _pick_context_override():
    import bpy

    wm = bpy.context.window_manager
    windows = list(getattr(wm, "windows", []))
    if not windows:
        return {}
    win = windows[0]
    screen = getattr(win, "screen", None)
    areas = list(getattr(screen, "areas", [])) if screen else []
    view3d = next((a for a in areas if a.type == "VIEW_3D"), None)
    target_area = view3d or (areas[0] if areas else None)
    region = None
    if target_area is not None:
        region = next((r for r in target_area.regions if r.type == "WINDOW"), None)
        if region is None and target_area.regions:
            region = target_area.regions[0]
    override = {"window": win}
    if screen is not None:
        override["screen"] = screen
    if target_area is not None:
        override["area"] = target_area
    if region is not None:
        override["region"] = region
    return override


def _inspect_state() -> dict:
    import bpy

    ctx = bpy.context
    wm = getattr(ctx, "window_manager", None)
    scene = getattr(ctx, "scene", None)
    win = wm.windows[0] if wm and wm.windows else None
    screen = getattr(win, "screen", None) if win else None
    areas_info = []
    if screen is not None:
        for idx, area in enumerate(screen.areas):
            regions_info = [
                {
                    "type": r.type,
                    "x": int(r.x),
                    "y": int(r.y),
                    "width": int(r.width),
                    "height": int(r.height),
                }
                for r in area.regions
            ]
            areas_info.append({
                "index": idx,
                "type": area.type,
                "ui_type": getattr(area, "ui_type", area.type),
                "x": int(area.x),
                "y": int(area.y),
                "width": int(area.width),
                "height": int(area.height),
                "regions": regions_info,
            })
    active_obj = getattr(ctx, "active_object", None)
    active_mat = getattr(active_obj, "active_material", None) if active_obj else None
    addons = sorted(ctx.preferences.addons.keys()) if hasattr(ctx.preferences, "addons") else []
    interesting_addons = [
        name for name in addons
        if any(k in name.lower() for k in (
            "open_painter", "substance", "ucupaint", "baker", "uv", "atlas"
        ))
    ]
    brush_info = None
    try:
        paint_settings = getattr(ctx.tool_settings, "image_paint", None)
        brush = getattr(paint_settings, "brush", None) if paint_settings else None
        if brush is not None:
            brush_info = {
                "name": brush.name,
                "size": int(getattr(brush, "size", 0)),
                "strength": float(getattr(brush, "strength", 0.0)),
                "color": [float(c) for c in getattr(brush, "color", (0.0, 0.0, 0.0))],
            }
    except Exception:
        brush_info = None
    windows_info = []
    if wm is not None:
        for w in wm.windows:
            windows_info.append({
                "x": int(getattr(w, "x", 0)),
                "y": int(getattr(w, "y", 0)),
                "width": int(getattr(w, "width", 0)),
                "height": int(getattr(w, "height", 0)),
                "workspace": getattr(getattr(w, "workspace", None), "name", None),
                "screen": getattr(getattr(w, "screen", None), "name", None),
            })
    return {
        "app": "blender",
        "version": bpy.app.version_string,
        "pid": os.getpid(),
        "hwnd": _find_blender_hwnd(),
        "mode": getattr(ctx, "mode", None),
        "workspace": getattr(getattr(ctx, "workspace", None), "name", None),
        "scene_name": getattr(scene, "name", None),
        "substance_painter_mode": bool(getattr(scene, "substance_painter_mode", False)) if scene else False,
        "active_object": {
            "name": active_obj.name,
            "type": active_obj.type,
            "mode": active_obj.mode,
            "active_material": active_mat.name if active_mat else None,
        } if active_obj else None,
        "brush": brush_info,
        "addons_count": len(addons),
        "creative_addons": interesting_addons,
        "windows": windows_info,
        "areas": areas_info,
    }


def _force_redraw() -> None:
    import bpy

    try:
        bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=2)
    except Exception:
        pass
    wm = getattr(bpy.context, "window_manager", None)
    if wm is not None:
        for win in wm.windows:
            screen = getattr(win, "screen", None)
            if screen is not None:
                for area in screen.areas:
                    try:
                        area.tag_redraw()
                    except Exception:
                        pass


def _capture_screenshot(crop=None) -> dict:
    import bpy
    import numpy as np

    wm = bpy.context.window_manager
    if not wm.windows:
        return {"ok": False, "error_code": "BLENDER_NO_WINDOW"}
    win = wm.windows[0]
    screen = win.screen
    area = screen.areas[0] if screen and screen.areas else None
    _force_redraw()
    _SESSION_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = _SESSION_DIR / f"vdm-blender-shot-{uuid.uuid4().hex[:8]}.png"
    img = None
    try:
        override = {"window": win}
        if screen is not None:
            override["screen"] = screen
        if area is not None:
            override["area"] = area
        with bpy.context.temp_override(**override):
            result = bpy.ops.screen.screenshot(filepath=str(tmp_path))
        if "FINISHED" not in result or not tmp_path.is_file():
            return {"ok": False, "error_code": "BLENDER_SCREENSHOT_FAILED", "op_result": list(result)}
        raw_png = tmp_path.read_bytes()
        if not raw_png.startswith(PNG_SIGNATURE):
            return {"ok": False, "error_code": "BLENDER_SCREENSHOT_INVALID_PNG"}
        img = bpy.data.images.load(str(tmp_path), check_existing=False)
        img.colorspace_settings.name = "Non-Color"
        w, h = int(img.size[0]), int(img.size[1])
        if w < 1 or h < 1:
            return {"ok": False, "error_code": "BLENDER_SCREENSHOT_EMPTY"}
        buf = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(buf)
        arr = np.clip(buf.reshape((h, w, 4)) * 255.0 + 0.5, 0, 255).astype(np.uint8)[::-1]
        arr[:, :, 3] = 255

        if (isinstance(crop, (list, tuple)) and len(crop) == 4
                and all(type(v) is int for v in crop)):
            cx, cy, cw, ch = crop
            x0 = max(0, min(w - 1, cx))
            y0 = max(0, min(h - 1, cy))
            x1 = max(x0 + 1, min(w, cx + cw))
            y1 = max(y0 + 1, min(h, cy + ch))
            arr = np.ascontiguousarray(arr[y0:y1, x0:x1])
            h, w = arr.shape[:2]

        while w * h > MAX_CAPTURE_PIXELS and w > 320 and h > 200:
            arr = np.ascontiguousarray(arr[::2, ::2])
            h, w = arr.shape[:2]

        png_bytes = _encode_canonical_rgba_png(arr)
        while len(png_bytes) > MAX_PNG_BYTES and w > 320 and h > 200:
            arr = np.ascontiguousarray(arr[::2, ::2])
            h, w = arr.shape[:2]
            png_bytes = _encode_canonical_rgba_png(arr)

        if len(png_bytes) > MAX_PNG_BYTES:
            return {"ok": False, "error_code": "BLENDER_SCREENSHOT_TOO_LARGE", "bytes": len(png_bytes)}
        return {
            "ok": True,
            "png_base64": base64.b64encode(png_bytes).decode("ascii"),
            "width": w,
            "height": h,
            "bytes": len(png_bytes),
            "capture_source": "blender_screen_screenshot",
        }
    except Exception as exc:
        return {
            "ok": False,
            "error_code": "BLENDER_SCREENSHOT_EXCEPTION",
            "message": f"{type(exc).__name__}: {exc}"[:300],
        }
    finally:
        if img is not None:
            try:
                bpy.data.images.remove(img)
            except Exception:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _handle_command(req: dict) -> dict:
    import bpy
    import bmesh
    import mathutils

    cmd = req.get("command")
    if cmd == "ping":
        state = _inspect_state()
        return {
            "ok": True,
            "data": {
                "app": "blender",
                "version": state["version"],
                "pid": state["pid"],
                "hwnd": state["hwnd"],
                "mode": state["mode"],
                "workspace": state["workspace"],
                "active_object": state["active_object"]["name"] if state["active_object"] else None,
                "addons_count": state["addons_count"],
                "creative_addons": state["creative_addons"],
                "substance_painter_mode": state["substance_painter_mode"],
            },
        }
    if cmd == "inspect_state":
        return {"ok": True, "data": _inspect_state()}
    if cmd == "screenshot":
        return _capture_screenshot(crop=req.get("crop"))
    if cmd == "exec_python":
        code = req.get("code")
        if not isinstance(code, str) or not code.strip():
            return {"ok": False, "error_code": "EXEC_CODE_INVALID"}
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        ns = {
            "bpy": bpy,
            "bmesh": bmesh,
            "mathutils": mathutils,
            "os": os,
            "sys": __import__("sys"),
            "json": json,
            "Path": Path,
            "state": _inspect_state,
            "redraw": _force_redraw,
            "override": _pick_context_override,
            "result": None,
        }
        try:
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                exec(compile(code, "<vdm_lab_exec>", "exec"), ns, ns)
            _force_redraw()
            return {
                "ok": True,
                "stdout": stdout_buf.getvalue()[:32768],
                "stderr": stderr_buf.getvalue()[:16384],
                "result": _json_safe(ns.get("result")),
                "traceback": None,
            }
        except Exception:
            return {
                "ok": False,
                "error_code": "EXEC_PYTHON_ERROR",
                "stdout": stdout_buf.getvalue()[:32768],
                "stderr": stderr_buf.getvalue()[:16384],
                "result": None,
                "traceback": traceback.format_exc()[:16384],
            }
    if cmd == "shutdown":
        _STOP_EVENT.set()
        try:
            bpy.ops.wm.quit_blender()
        except Exception:
            pass
        return {"ok": True, "data": {"stopping": True}}
    return {"ok": False, "error_code": "BRIDGE_COMMAND_UNSUPPORTED"}


def _poll_timer():
    global _READY_WRITTEN
    import bpy

    if _STOP_EVENT.is_set():
        return None
    if not _READY_WRITTEN:
        wm = getattr(bpy.context, "window_manager", None)
        if wm is not None and len(wm.windows) > 0 and _PORT is not None:
            _READY_WRITTEN = True
            if _READY_FILE:
                try:
                    _atomic_write_json(
                        Path(_READY_FILE),
                        {
                            "port": _PORT,
                            "pid": os.getpid(),
                            "app": "blender",
                            "version": bpy.app.version_string,
                            "hwnd": _find_blender_hwnd(),
                        },
                    )
                except Exception:
                    pass
    processed = 0
    while processed < 8:
        try:
            req, reply_q = _REQUEST_QUEUE.get_nowait()
        except queue.Empty:
            break
        processed += 1
        try:
            reply = _handle_command(req)
        except Exception as exc:
            reply = {
                "ok": False,
                "error_code": "BRIDGE_HANDLER_FAILED",
                "message": f"{type(exc).__name__}: {exc}"[:300],
            }
        try:
            reply_q.put_nowait(reply)
        except Exception:
            pass
    return 0.02


def _ensure_timer_registered():
    import bpy

    if not bpy.app.timers.is_registered(_poll_timer):
        bpy.app.timers.register(_poll_timer, first_interval=0.05, persistent=True)


def _socket_worker(server_sock: socket.socket):
    while not _STOP_EVENT.is_set():
        try:
            server_sock.settimeout(0.5)
            try:
                conn, _addr = server_sock.accept()
            except socket.timeout:
                continue
            with conn:
                conn.settimeout(30.0)
                buf = bytearray()
                while len(buf) <= MAX_LINE_BYTES:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if b"\n" in buf:
                        break
                line = bytes(buf).split(b"\n", 1)[0]
                try:
                    req = json.loads(line.decode("utf-8", errors="strict"))
                except Exception:
                    conn.sendall(b'{"ok":false,"error_code":"BRIDGE_REQUEST_INVALID"}\n')
                    continue
                if (not isinstance(req, dict) or not _TOKEN
                        or not isinstance(req.get("token"), str)
                        or not hmac.compare_digest(req["token"], _TOKEN)):
                    conn.sendall(b'{"ok":false,"error_code":"BRIDGE_UNAUTHORIZED"}\n')
                    continue
                req_timeout = req.get("timeout_seconds", 45)
                if type(req_timeout) not in (int, float) or not 1 <= req_timeout <= 120:
                    req_timeout = 45
                reply_q: queue.Queue = queue.Queue(maxsize=1)
                _REQUEST_QUEUE.put((req, reply_q))
                try:
                    reply = reply_q.get(timeout=float(req_timeout))
                except queue.Empty:
                    reply = {"ok": False, "error_code": "BRIDGE_TIMEOUT"}
                encoded = (json.dumps(reply, ensure_ascii=True) + "\n").encode("utf-8")
                conn.sendall(encoded)
        except OSError:
            if _STOP_EVENT.is_set():
                break
            time.sleep(0.05)


def start_bridge():
    global _SERVER, _PORT
    import bpy

    with _SERVER_LOCK:
        if _SERVER is None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
            sock.listen(8)
            _SERVER = sock
            _PORT = int(sock.getsockname()[1])
            thread = threading.Thread(
                target=_socket_worker, args=(sock,), name="vdm-blender-lab-bridge", daemon=True
            )
            thread.start()

    @bpy.app.handlers.persistent
    def _on_load_post(_dummy):
        _ensure_timer_registered()

    if _on_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load_post)
    _ensure_timer_registered()


if __name__ == "__main__":
    start_bridge()
