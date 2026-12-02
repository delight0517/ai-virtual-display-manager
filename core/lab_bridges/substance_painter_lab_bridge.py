"""In-app loopback lab bridge plugin for Adobe Substance 3D Painter inside VDM private desktops."""
from __future__ import annotations

import base64
import contextlib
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
MAX_PNG_BYTES = 3_565_158
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_TOKEN = os.environ.get("VDM_LAB_BRIDGE_TOKEN", "")
_READY_FILE = os.environ.get("VDM_LAB_READY_FILE", "")
_SESSION_DIR = Path(os.environ.get("VDM_LAB_SESSION_DIR") or tempfile.gettempdir())

_REQUEST_QUEUE: queue.Queue = queue.Queue()
_STOP_EVENT = threading.Event()
_SERVER: socket.socket | None = None
_PORT: int | None = None
_TIMER = None
_READY_WRITTEN = False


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


def _encode_qimage_canonical_png(image) -> bytes:
    """Encode QImage directly as a canonical filter-0 RGBA8 PNG with no ancillary chunks."""
    from PySide6 import QtGui

    rgba = image.convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
    w = int(rgba.width())
    h = int(rgba.height())
    bpl = int(rgba.bytesPerLine())
    raw = bytes(rgba.constBits())
    row_bytes = w * 4
    rows = bytearray(h * (row_bytes + 1))
    dst_stride = row_bytes + 1
    opaque = b"\xff" * w
    for y in range(h):
        src_off = y * bpl
        dst_off = y * dst_stride
        rows[dst_off] = 0
        rows[dst_off + 1:dst_off + 1 + row_bytes] = raw[src_off:src_off + row_bytes]
        # Force opaque alpha to match VDM's capture profile.
        rows[dst_off + 4:dst_off + 1 + row_bytes:4] = opaque
    compressed = zlib.compress(bytes(rows), level=6)
    return (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def _ui_mode_name(mode_obj) -> str:
    text = str(mode_obj)
    if "." in text:
        return text.rsplit(".", 1)[-1]
    return text


def _inspect_state() -> dict:
    import substance_painter as sp
    from PySide6 import QtCore, QtWidgets

    main_window = sp.ui.get_main_window()
    geom = main_window.geometry()
    docks = []
    for dock in main_window.findChildren(QtWidgets.QDockWidget):
        dg = dock.geometry()
        docks.append({
            "objectName": dock.objectName(),
            "title": dock.windowTitle()[:80],
            "visible": bool(dock.isVisible()),
            "floating": bool(dock.isFloating()),
            "rect": [int(dg.x()), int(dg.y()), int(dg.width()), int(dg.height())],
        })
    menus = []
    menu_bar = main_window.menuBar() if hasattr(main_window, "menuBar") else None
    if menu_bar is not None:
        menus = [act.text().replace("&", "") for act in menu_bar.actions() if act.text()]

    widgets = []
    target_types = (
        QtWidgets.QPushButton,
        QtWidgets.QToolButton,
        QtWidgets.QCheckBox,
        QtWidgets.QRadioButton,
        QtWidgets.QComboBox,
        QtWidgets.QSlider,
        QtWidgets.QDoubleSpinBox,
        QtWidgets.QSpinBox,
        QtWidgets.QLineEdit,
        QtWidgets.QTabBar,
    )
    origin = QtCore.QPoint(0, 0)
    for w in main_window.findChildren(QtWidgets.QWidget):
        if len(widgets) >= 200:
            break
        if not isinstance(w, target_types) or not w.isVisible():
            continue
        if w.width() <= 0 or w.height() <= 0:
            continue
        pos = w.mapTo(main_window, origin)
        text = ""
        for getter in ("text", "currentText", "windowTitle", "toolTip"):
            fn = getattr(w, getter, None)
            if callable(fn):
                try:
                    val = str(fn() or "").strip()
                    if val:
                        text = val[:80]
                        break
                except Exception:
                    pass
        widgets.append({
            "class": type(w).__name__,
            "objectName": w.objectName()[:64],
            "text": text,
            "rect": [int(pos.x()), int(pos.y()), int(w.width()), int(w.height())],
        })

    project_info = {"is_open": bool(sp.project.is_open())}
    if project_info["is_open"]:
        try:
            project_info["file_path"] = sp.project.file_path()
            project_info["name"] = sp.project.name()
            project_info["needs_saving"] = bool(sp.project.needs_saving())
            project_info["texture_sets"] = [ts.name() for ts in sp.textureset.all_texture_sets()]
        except Exception:
            pass

    return {
        "app": "substance_painter",
        "version": sp.application.version(),
        "pid": os.getpid(),
        "hwnd": int(main_window.winId()),
        "title": main_window.windowTitle()[:120],
        "ui_mode": _ui_mode_name(sp.ui.get_current_mode()),
        "window_rect": [int(geom.x()), int(geom.y()), int(geom.width()), int(geom.height())],
        "project": project_info,
        "menus": menus,
        "docks": docks[:40],
        "widgets": widgets,
    }


def _qt_key_from_name(name: str):
    from PySide6 import QtCore

    key_map = {
        "escape": QtCore.Qt.Key_Escape,
        "esc": QtCore.Qt.Key_Escape,
        "enter": QtCore.Qt.Key_Return,
        "return": QtCore.Qt.Key_Return,
        "tab": QtCore.Qt.Key_Tab,
        "space": QtCore.Qt.Key_Space,
        "backspace": QtCore.Qt.Key_Backspace,
        "delete": QtCore.Qt.Key_Delete,
        "del": QtCore.Qt.Key_Delete,
        "up": QtCore.Qt.Key_Up,
        "down": QtCore.Qt.Key_Down,
        "left": QtCore.Qt.Key_Left,
        "right": QtCore.Qt.Key_Right,
        "home": QtCore.Qt.Key_Home,
        "end": QtCore.Qt.Key_End,
        "pageup": QtCore.Qt.Key_PageUp,
        "pagedown": QtCore.Qt.Key_PageDown,
        "[": QtCore.Qt.Key_BracketLeft,
        "]": QtCore.Qt.Key_BracketRight,
    }
    for idx in range(1, 13):
        key_map[f"f{idx}"] = getattr(QtCore.Qt, f"Key_F{idx}")
    lowered = name.strip().lower()
    if lowered in key_map:
        return key_map[lowered], ""
    if len(name) == 1:
        upper = name.upper()
        attr = f"Key_{upper}"
        if hasattr(QtCore.Qt, attr):
            return getattr(QtCore.Qt, attr), name
        return QtCore.Qt.Key(ord(upper)), name
    raise ValueError(f"Unsupported key name: {name}")


def _qt_modifiers(modifiers_list):
    from PySide6 import QtCore

    mods = QtCore.Qt.NoModifier
    for item in modifiers_list or []:
        m = str(item).strip().lower()
        if m in {"ctrl", "control"}:
            mods |= QtCore.Qt.ControlModifier
        elif m == "shift":
            mods |= QtCore.Qt.ShiftModifier
        elif m == "alt":
            mods |= QtCore.Qt.AltModifier
    return mods


def _qt_button(name: str):
    from PySide6 import QtCore

    b = str(name or "left").strip().lower()
    if b == "right":
        return QtCore.Qt.RightButton
    if b == "middle":
        return QtCore.Qt.MiddleButton
    return QtCore.Qt.LeftButton


def _qt_input(params: dict) -> dict:
    import substance_painter as sp
    from PySide6 import QtCore, QtGui, QtWidgets

    app = QtWidgets.QApplication.instance()
    main_window = sp.ui.get_main_window()
    kind = params.get("kind")

    if kind == "resize_window":
        w = int(params["width"])
        h = int(params["height"])
        x = params.get("x")
        y = params.get("y")
        main_window.showNormal()
        if x is not None and y is not None:
            main_window.setGeometry(int(x), int(y), w, h)
        else:
            main_window.resize(w, h)
        app.processEvents()
        geom = main_window.geometry()
        return {
            "performed": True,
            "rect": [int(geom.x()), int(geom.y()), int(geom.width()), int(geom.height())],
        }

    if kind == "set_ui_mode":
        mode_name = str(params.get("mode", "Edition")).strip().lower()
        mode_map = {
            "edition": sp.ui.UIMode.Edition,
            "baking": sp.ui.UIMode.Baking,
            "visualisation": sp.ui.UIMode.Visualisation,
            "visualization": sp.ui.UIMode.Visualisation,
        }
        if mode_name not in mode_map:
            return {"performed": False, "error_code": "UI_MODE_INVALID"}
        sp.ui.switch_to_mode(mode_map[mode_name])
        app.processEvents()
        return {"performed": True, "ui_mode": _ui_mode_name(sp.ui.get_current_mode())}

    if kind == "click":
        x, y = int(params["x"]), int(params["y"])
        btn = _qt_button(params.get("button", "left"))
        mods = _qt_modifiers(params.get("modifiers"))
        clicks = int(params.get("clicks", 1))
        pt = QtCore.QPoint(x, y)
        target = main_window.childAt(pt) or main_window
        local_pt = QtCore.QPointF(target.mapFrom(main_window, pt))
        global_pt = QtCore.QPointF(main_window.mapToGlobal(pt))
        for idx in range(max(1, clicks)):
            ev_type = QtCore.QEvent.MouseButtonDblClick if idx == 1 else QtCore.QEvent.MouseButtonPress
            app.sendEvent(target, QtGui.QMouseEvent(ev_type, local_pt, global_pt, btn, btn, mods))
            app.sendEvent(
                target,
                QtGui.QMouseEvent(
                    QtCore.QEvent.MouseButtonRelease,
                    local_pt,
                    global_pt,
                    btn,
                    QtCore.Qt.NoButton,
                    mods,
                ),
            )
        app.processEvents()
        return {
            "performed": True,
            "target_widget": type(target).__name__,
            "target_object": target.objectName(),
        }

    if kind == "drag":
        x1, y1 = int(params["x1"]), int(params["y1"])
        x2, y2 = int(params["x2"]), int(params["y2"])
        steps = max(2, min(120, int(params.get("steps", 12))))
        duration_ms = max(0, min(5000, int(params.get("duration_ms", 120))))
        btn = _qt_button(params.get("button", "left"))
        mods = _qt_modifiers(params.get("modifiers"))
        p1 = QtCore.QPoint(x1, y1)
        target = main_window.childAt(p1) or main_window
        l1 = QtCore.QPointF(target.mapFrom(main_window, p1))
        g1 = QtCore.QPointF(main_window.mapToGlobal(p1))
        app.sendEvent(target, QtGui.QMouseEvent(QtCore.QEvent.MouseButtonPress, l1, g1, btn, btn, mods))
        step_sleep = (duration_ms / 1000.0) / steps if duration_ms > 0 else 0.0
        for step in range(1, steps + 1):
            t = step / steps
            cx = int(round(x1 + (x2 - x1) * t))
            cy = int(round(y1 + (y2 - y1) * t))
            cp = QtCore.QPoint(cx, cy)
            lp = QtCore.QPointF(target.mapFrom(main_window, cp))
            gp = QtCore.QPointF(main_window.mapToGlobal(cp))
            app.sendEvent(target, QtGui.QMouseEvent(QtCore.QEvent.MouseMove, lp, gp, QtCore.Qt.NoButton, btn, mods))
            app.processEvents()
            if step_sleep > 0:
                time.sleep(step_sleep)
        p2 = QtCore.QPoint(x2, y2)
        l2 = QtCore.QPointF(target.mapFrom(main_window, p2))
        g2 = QtCore.QPointF(main_window.mapToGlobal(p2))
        app.sendEvent(
            target,
            QtGui.QMouseEvent(QtCore.QEvent.MouseButtonRelease, l2, g2, btn, QtCore.Qt.NoButton, mods),
        )
        app.processEvents()
        return {"performed": True, "steps": steps, "target_widget": type(target).__name__}

    if kind == "scroll":
        x, y = int(params["x"]), int(params["y"])
        delta = int(params.get("delta", 1))
        mods = _qt_modifiers(params.get("modifiers"))
        pt = QtCore.QPoint(x, y)
        target = main_window.childAt(pt) or main_window
        lp = QtCore.QPointF(target.mapFrom(main_window, pt))
        gp = QtCore.QPointF(main_window.mapToGlobal(pt))
        app.sendEvent(
            target,
            QtGui.QWheelEvent(
                lp,
                gp,
                QtCore.QPoint(0, 0),
                QtCore.QPoint(0, delta * 120),
                QtCore.Qt.NoButton,
                mods,
                QtCore.Qt.ScrollUpdate,
                False,
            ),
        )
        app.processEvents()
        return {"performed": True, "delta": delta}

    if kind == "key":
        keys_raw = params.get("keys")
        if not isinstance(keys_raw, str) or not keys_raw.strip():
            return {"performed": False, "error_code": "KEY_SPEC_INVALID"}
        parts = [p.strip() for p in keys_raw.split("+") if p.strip()]
        mods_list = list(params.get("modifiers") or [])
        key_part = parts[-1]
        for p in parts[:-1]:
            mods_list.append(p)
        mods = _qt_modifiers(mods_list)
        qt_key, text = _qt_key_from_name(key_part)
        if mods & (QtCore.Qt.ControlModifier | QtCore.Qt.AltModifier):
            text = ""
        target = app.focusWidget() or main_window
        app.sendEvent(target, QtGui.QKeyEvent(QtCore.QEvent.KeyPress, qt_key, mods, text))
        app.sendEvent(target, QtGui.QKeyEvent(QtCore.QEvent.KeyRelease, qt_key, mods, text))
        app.processEvents()
        return {"performed": True, "keys": keys_raw}

    if kind == "type_text":
        text = params.get("text")
        if not isinstance(text, str):
            return {"performed": False, "error_code": "TEXT_INVALID"}
        target = app.focusWidget() or main_window
        for ch in text:
            qt_key, txt = _qt_key_from_name(ch) if len(ch) == 1 and ch.isalnum() else (0, ch)
            app.sendEvent(target, QtGui.QKeyEvent(QtCore.QEvent.KeyPress, qt_key, QtCore.Qt.NoModifier, txt))
            app.sendEvent(target, QtGui.QKeyEvent(QtCore.QEvent.KeyRelease, qt_key, QtCore.Qt.NoModifier, txt))
        app.processEvents()
        return {"performed": True, "length": len(text)}

    return {"performed": False, "error_code": "QT_INPUT_UNSUPPORTED"}


def _capture_screenshot(crop=None) -> dict:
    import substance_painter as sp
    from PySide6 import QtCore, QtGui, QtWidgets

    app = QtWidgets.QApplication.instance()
    main_window = sp.ui.get_main_window()
    app.processEvents()
    main_window.repaint()
    app.processEvents()
    pixmap = main_window.grab()

    gl_types = []
    try:
        from PySide6 import QtOpenGLWidgets
        gl_types.append(QtOpenGLWidgets.QOpenGLWidget)
    except Exception:
        pass
    if hasattr(QtWidgets, "QOpenGLWidget"):
        gl_types.append(QtWidgets.QOpenGLWidget)

    if gl_types:
        painter = QtGui.QPainter(pixmap)
        try:
            for gl_type in gl_types:
                for gl_widget in main_window.findChildren(gl_type):
                    if not gl_widget.isVisible() or gl_widget.width() <= 4 or gl_widget.height() <= 4:
                        continue
                    try:
                        fb = gl_widget.grabFramebuffer()
                        if not fb.isNull():
                            pos = gl_widget.mapTo(main_window, QtCore.QPoint(0, 0))
                            painter.drawImage(pos, fb)
                    except Exception:
                        continue
        finally:
            painter.end()

    image = pixmap.toImage()
    if (isinstance(crop, (list, tuple)) and len(crop) == 4
            and all(type(v) is int for v in crop)):
        cx, cy, cw, ch = crop
        x0 = max(0, min(image.width() - 1, cx))
        y0 = max(0, min(image.height() - 1, cy))
        w_crop = max(1, min(image.width() - x0, cw))
        h_crop = max(1, min(image.height() - y0, ch))
        image = image.copy(x0, y0, w_crop, h_crop)

    while image.width() * image.height() > MAX_CAPTURE_PIXELS and image.width() > 320 and image.height() > 200:
        image = image.scaled(
            max(320, image.width() // 2),
            max(200, image.height() // 2),
            QtCore.Qt.KeepAspectRatio,
            QtCore.Qt.SmoothTransformation,
        )

    png_bytes = _encode_qimage_canonical_png(image)
    scale = 0.75
    while len(png_bytes) > MAX_PNG_BYTES and scale >= 0.35:
        nw = max(320, int(image.width() * scale))
        nh = max(200, int(image.height() * scale))
        scaled = image.scaled(nw, nh, QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation)
        png_bytes = _encode_qimage_canonical_png(scaled)
        if len(png_bytes) <= MAX_PNG_BYTES:
            image = scaled
            break
        scale -= 0.15

    if len(png_bytes) > MAX_PNG_BYTES:
        return {"ok": False, "error_code": "PAINTER_SCREENSHOT_TOO_LARGE", "bytes": len(png_bytes)}
    return {
        "ok": True,
        "png_base64": base64.b64encode(png_bytes).decode("ascii"),
        "width": int(image.width()),
        "height": int(image.height()),
        "bytes": len(png_bytes),
        "capture_source": "painter_qt_grab",
    }


def _handle_command(req: dict) -> dict:
    import substance_painter as sp
    from PySide6 import QtCore, QtGui, QtWidgets

    cmd = req.get("command")
    if cmd == "ping":
        main_window = sp.ui.get_main_window()
        geom = main_window.geometry()
        return {
            "ok": True,
            "data": {
                "app": "substance_painter",
                "version": sp.application.version(),
                "pid": os.getpid(),
                "hwnd": int(main_window.winId()),
                "title": main_window.windowTitle()[:120],
                "ui_mode": _ui_mode_name(sp.ui.get_current_mode()),
                "project_is_open": bool(sp.project.is_open()),
                "rect": [int(geom.x()), int(geom.y()), int(geom.width()), int(geom.height())],
            },
        }
    if cmd == "inspect_state":
        return {"ok": True, "data": _inspect_state()}
    if cmd == "screenshot":
        return _capture_screenshot(crop=req.get("crop"))
    if cmd == "qt_input":
        return {"ok": True, "data": _qt_input(req.get("params") or {})}
    if cmd == "exec_python":
        code = req.get("code")
        if not isinstance(code, str) or not code.strip():
            return {"ok": False, "error_code": "EXEC_CODE_INVALID"}
        main_window = sp.ui.get_main_window()
        app = QtWidgets.QApplication.instance()
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        ns = {
            "substance_painter": sp,
            "sp": sp,
            "QtCore": QtCore,
            "QtGui": QtGui,
            "QtWidgets": QtWidgets,
            "main_window": main_window,
            "app": app,
            "os": os,
            "json": json,
            "Path": Path,
            "state": _inspect_state,
            "result": None,
        }
        try:
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                exec(compile(code, "<vdm_lab_exec>", "exec"), ns, ns)
            app.processEvents()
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
            sp.application.close()
        except Exception:
            pass
        return {"ok": True, "data": {"stopping": True}}
    return {"ok": False, "error_code": "BRIDGE_COMMAND_UNSUPPORTED"}


def _poll_qt():
    global _READY_WRITTEN
    import substance_painter as sp

    if _STOP_EVENT.is_set():
        return
    if not _READY_WRITTEN:
        try:
            main_window = sp.ui.get_main_window()
        except Exception:
            main_window = None
        if (main_window is not None
                and main_window.isVisible()
                and not main_window.isMinimized()
                and main_window.width() >= 400
                and main_window.height() >= 300
                and int(main_window.winId()) > 0
                and _PORT is not None):
            _READY_WRITTEN = True
            if _READY_FILE:
                try:
                    _atomic_write_json(
                        Path(_READY_FILE),
                        {
                            "port": _PORT,
                            "pid": os.getpid(),
                            "app": "substance_painter",
                            "version": sp.application.version(),
                            "hwnd": int(main_window.winId()),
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


def start_plugin():
    global _SERVER, _PORT, _TIMER
    if not _TOKEN or not _READY_FILE:
        return
    from PySide6 import QtCore

    _STOP_EVENT.clear()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    _SERVER = sock
    _PORT = int(sock.getsockname()[1])
    thread = threading.Thread(
        target=_socket_worker, args=(sock,), name="vdm-painter-lab-bridge", daemon=True
    )
    thread.start()

    _TIMER = QtCore.QTimer()
    _TIMER.setInterval(25)
    _TIMER.timeout.connect(_poll_qt)
    _TIMER.start()


def close_plugin():
    global _SERVER, _TIMER
    _STOP_EVENT.set()
    if _TIMER is not None:
        try:
            _TIMER.stop()
        except Exception:
            pass
        _TIMER = None
    if _SERVER is not None:
        try:
            _SERVER.close()
        except Exception:
            pass
        _SERVER = None


def reload_plugin():
    close_plugin()
    start_plugin()
