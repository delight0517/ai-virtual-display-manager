"""Isolated WinSta0 private-desktop input & window worker.

Runs inside the target session's private desktop (or via a dedicated desktop-bound
worker process/thread). Never calls global SendInput or SetCursorPos on Default.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import sys
import time

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_LBUTTONDBLCLK = 0x0203
WM_MOUSEWHEEL = 0x020A
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_ACTIVATE = 0x0006
WA_ACTIVE = 1

MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
MK_SHIFT = 0x0004
MK_CONTROL = 0x0008
MK_MBUTTON = 0x0010

SW_RESTORE = 9
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SMTO_ABORTIFHUNG = 0x0002
MAPVK_VK_TO_VSC = 0
CWP_SKIPINVISIBLE = 0x0001
CWP_SKIPDISABLED = 0x0002

VK_MAP = {
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "escape": 0x1B,
    "esc": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "[": 0xDB,
    "]": 0xDD,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    "\\": 0xDC,
    "-": 0xBD,
    "=": 0xBB,
    "`": 0xC0,
}
for _idx in range(1, 13):
    VK_MAP[f"f{_idx}"] = 0x6F + _idx


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


def _win32():
    if os.name != "nt":
        raise OSError("Windows required for Win32 private-desktop worker")
    u = ctypes.WinDLL("user32", use_last_error=True)
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    u.IsWindow.argtypes = [wintypes.HWND]
    u.IsWindow.restype = wintypes.BOOL
    u.IsWindowVisible.argtypes = [wintypes.HWND]
    u.IsWindowVisible.restype = wintypes.BOOL
    u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    u.GetWindowRect.restype = wintypes.BOOL
    u.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    u.GetClientRect.restype = wintypes.BOOL
    u.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(_POINT)]
    u.ClientToScreen.restype = wintypes.BOOL
    u.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(_POINT)]
    u.ScreenToClient.restype = wintypes.BOOL
    u.ChildWindowFromPointEx.argtypes = [wintypes.HWND, _POINT, wintypes.UINT]
    u.ChildWindowFromPointEx.restype = wintypes.HWND
    u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u.GetWindowThreadProcessId.restype = wintypes.DWORD
    u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u.GetWindowTextW.restype = ctypes.c_int
    u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u.GetClassNameW.restype = ctypes.c_int
    u.GetDlgCtrlID.argtypes = [wintypes.HWND]
    u.GetDlgCtrlID.restype = ctypes.c_int
    u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    u.ShowWindow.restype = wintypes.BOOL
    u.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    u.SetWindowPos.restype = wintypes.BOOL
    u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u.PostMessageW.restype = wintypes.BOOL
    u.SendMessageTimeoutW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    u.SendMessageTimeoutW.restype = ctypes.c_ssize_t
    u.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    u.AttachThreadInput.restype = wintypes.BOOL
    u.GetKeyboardState.argtypes = [ctypes.POINTER(ctypes.c_ubyte)]
    u.GetKeyboardState.restype = wintypes.BOOL
    u.SetKeyboardState.argtypes = [ctypes.POINTER(ctypes.c_ubyte)]
    u.SetKeyboardState.restype = wintypes.BOOL
    u.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
    u.MapVirtualKeyW.restype = wintypes.UINT
    u.VkKeyScanW.argtypes = [wintypes.WCHAR]
    u.VkKeyScanW.restype = ctypes.c_short
    u.GetThreadDesktop.argtypes = [wintypes.DWORD]
    u.GetThreadDesktop.restype = wintypes.HANDLE
    u.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    u.OpenInputDesktop.restype = wintypes.HANDLE
    u.CloseDesktop.argtypes = [wintypes.HANDLE]
    u.CloseDesktop.restype = wintypes.BOOL
    u.GetUserObjectInformationW.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    u.GetUserObjectInformationW.restype = wintypes.BOOL
    k.GetCurrentThreadId.restype = wintypes.DWORD
    return u, k


def _desktop_name(u, handle) -> str | None:
    if not handle:
        return None
    buf = ctypes.create_unicode_buffer(128)
    needed = wintypes.DWORD(0)
    if not u.GetUserObjectInformationW(handle, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
        return None
    name = buf.value.strip("\x00")
    return name or None


def _ensure_isolated_desktop(u, k, action: str, spec: dict) -> dict | None:
    if spec.get("allow_input_desktop") is True:
        return None
    thread_desk = u.GetThreadDesktop(k.GetCurrentThreadId())
    input_desk = u.OpenInputDesktop(0, False, 0x0001)
    if input_desk:
        try:
            t_name = _desktop_name(u, thread_desk)
            i_name = _desktop_name(u, input_desk)
        finally:
            u.CloseDesktop(input_desk)
        if t_name and i_name and t_name.lower() == i_name.lower():
            return {
                "performed": False,
                "action": action,
                "error_code": "INPUT_DESKTOP_CONFLICT",
                "message": "Refusing to send input on the active physical input desktop",
            }
    return None


def _make_lparam(x: int, y: int) -> int:
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def _make_key_lparam(vk: int, scan: int, *, key_up: bool = False, extended: bool = False) -> int:
    val = 1 | ((scan & 0xFF) << 16)
    if extended:
        val |= 1 << 24
    if key_up:
        val |= (1 << 30) | (1 << 31)
    return val


def _window_rect(u, hwnd: int) -> dict:
    rect = _RECT()
    if not u.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise OSError(f"GetWindowRect failed for {hwnd}")
    return {
        "left": int(rect.left),
        "top": int(rect.top),
        "right": int(rect.right),
        "bottom": int(rect.bottom),
        "width": int(rect.right - rect.left),
        "height": int(rect.bottom - rect.top),
    }


def _to_screen_point(u, hwnd: int, x: int, y: int, coord_space: str) -> tuple[int, int]:
    if coord_space == "screen":
        return int(x), int(y)
    if coord_space == "client":
        pt = _POINT(int(x), int(y))
        if not u.ClientToScreen(hwnd, ctypes.byref(pt)):
            raise OSError("ClientToScreen failed")
        return int(pt.x), int(pt.y)
    # Default "window": relative to top-left of GetWindowRect (matches screenshot pixels).
    rect = _window_rect(u, hwnd)
    return rect["left"] + int(x), rect["top"] + int(y)


def _deepest_child_at(u, root_hwnd: int, sx: int, sy: int) -> tuple[int, int, int]:
    current = int(root_hwnd)
    for _ in range(16):
        pt = _POINT(sx, sy)
        if not u.ScreenToClient(current, ctypes.byref(pt)):
            break
        nxt = int(u.ChildWindowFromPointEx(current, pt, CWP_SKIPINVISIBLE | CWP_SKIPDISABLED) or 0)
        if not nxt or nxt == current:
            return current, int(pt.x), int(pt.y)
        current = nxt
    pt = _POINT(sx, sy)
    u.ScreenToClient(current, ctypes.byref(pt))
    return current, int(pt.x), int(pt.y)


def _mod_flags(modifiers: list[str] | None) -> int:
    flags = 0
    for item in modifiers or []:
        m = str(item).strip().lower()
        if m in {"ctrl", "control"}:
            flags |= MK_CONTROL
        elif m == "shift":
            flags |= MK_SHIFT
    return flags


def _apply_modifiers_and_send(u, k, hwnd: int, modifiers: list[str] | None, callback):
    mods = {str(m).strip().lower() for m in (modifiers or []) if str(m).strip()}
    if not mods:
        return callback()
    curr_tid = int(k.GetCurrentThreadId())
    pid = wintypes.DWORD()
    target_tid = int(u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)))
    attached = False
    if target_tid and target_tid != curr_tid:
        attached = bool(u.AttachThreadInput(curr_tid, target_tid, True))
    orig_state = (ctypes.c_ubyte * 256)()
    have_state = bool(u.GetKeyboardState(orig_state))
    try:
        if have_state:
            new_state = (ctypes.c_ubyte * 256)(*orig_state)
            if "ctrl" in mods or "control" in mods:
                new_state[0x11] = 0x80
                new_state[0xA2] = 0x80
            if "shift" in mods:
                new_state[0x10] = 0x80
                new_state[0xA0] = 0x80
            if "alt" in mods:
                new_state[0x12] = 0x80
                new_state[0xA4] = 0x80
            u.SetKeyboardState(new_state)
        return callback()
    finally:
        if have_state:
            u.SetKeyboardState(orig_state)
        if attached:
            u.AttachThreadInput(curr_tid, target_tid, False)


def _resolve_vk(u, key_name: str) -> tuple[int, str | None]:
    lowered = key_name.strip().lower()
    if lowered in VK_MAP:
        ch = lowered if len(lowered) == 1 else None
        return VK_MAP[lowered], ch
    if len(key_name) == 1:
        vk_scan = u.VkKeyScanW(key_name)
        if vk_scan != -1:
            return int(vk_scan & 0xFF), key_name
        if key_name.isalnum():
            return ord(key_name.upper()), key_name
    raise ValueError(f"Unsupported key: {key_name}")


def execute_spec(spec: dict) -> dict:
    action = spec.get("action")
    u, k = _win32()

    if action == "list_windows":
        owned_pids = set(int(p) for p in (spec.get("owned_pids") or []) if isinstance(p, int))
        rows = []
        cb_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        @cb_type
        def enum_cb(candidate, _lp):
            pid = wintypes.DWORD()
            u.GetWindowThreadProcessId(candidate, ctypes.byref(pid))
            if owned_pids and int(pid.value) not in owned_pids:
                return True
            tbuf = ctypes.create_unicode_buffer(260)
            cbuf = ctypes.create_unicode_buffer(260)
            u.GetWindowTextW(candidate, tbuf, len(tbuf))
            u.GetClassNameW(candidate, cbuf, len(cbuf))
            rect = _RECT()
            u.GetWindowRect(candidate, ctypes.byref(rect))
            rows.append({
                "hwnd": int(candidate),
                "pid": int(pid.value),
                "title": tbuf.value[:120],
                "window_class": cbuf.value[:120],
                "visible": bool(u.IsWindowVisible(candidate)),
                "rect": [
                    int(rect.left),
                    int(rect.top),
                    int(rect.right - rect.left),
                    int(rect.bottom - rect.top),
                ],
            })
            return True

        u.EnumWindows(enum_cb, 0)
        return {"performed": True, "windows": rows[:64]}

    hwnd = int(spec.get("hwnd") or 0)
    if not hwnd or not u.IsWindow(hwnd):
        return {"performed": False, "error_code": "TARGET_HWND_INVALID"}

    if action == "inspect_controls":
        controls = []
        cb_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        @cb_type
        def child_cb(child, _lp):
            if len(controls) >= 200:
                return False
            tbuf = ctypes.create_unicode_buffer(200)
            cbuf = ctypes.create_unicode_buffer(120)
            u.GetWindowTextW(child, tbuf, len(tbuf))
            u.GetClassNameW(child, cbuf, len(cbuf))
            rect = _RECT()
            u.GetWindowRect(child, ctypes.byref(rect))
            controls.append({
                "hwnd": int(child),
                "control_type": cbuf.value[:80],
                "name": tbuf.value[:120],
                "control_id": int(u.GetDlgCtrlID(child)),
                "visible": bool(u.IsWindowVisible(child)),
                "rect": [
                    int(rect.left),
                    int(rect.top),
                    int(rect.right - rect.left),
                    int(rect.bottom - rect.top),
                ],
            })
            return True

        u.EnumChildWindows = getattr(u, "EnumChildWindows")
        u.EnumChildWindows.argtypes = [wintypes.HWND, cb_type, wintypes.LPARAM]
        u.EnumChildWindows.restype = wintypes.BOOL
        u.EnumChildWindows(hwnd, child_cb, 0)
        return {
            "performed": True,
            "controls": controls,
            "rect": _window_rect(u, hwnd),
        }

    if action in {"resize_window", "click", "drag", "scroll", "key", "type_text"}:
        conflict = _ensure_isolated_desktop(u, k, action, spec)
        if conflict is not None:
            return conflict

    if action == "resize_window":
        w = max(320, min(3840, int(spec["width"])))
        h = max(240, min(2160, int(spec["height"])))
        rect = _window_rect(u, hwnd)
        x = int(spec.get("x", rect["left"]))
        y = int(spec.get("y", rect["top"]))
        u.ShowWindow(hwnd, SW_RESTORE)
        ok = bool(u.SetWindowPos(hwnd, 0, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE))
        time.sleep(0.05)
        return {"performed": ok, "rect": _window_rect(u, hwnd)}

    if action == "click":
        x, y = int(spec["x"]), int(spec["y"])
        coord_space = str(spec.get("coord_space", "window"))
        button = str(spec.get("button", "left")).lower()
        clicks = max(1, min(3, int(spec.get("clicks", 1))))
        modifiers = list(spec.get("modifiers") or [])
        sx, sy = _to_screen_point(u, hwnd, x, y, coord_space)
        target, cx, cy = _deepest_child_at(u, hwnd, sx, sy)
        lp = _make_lparam(cx, cy)
        mod_w = _mod_flags(modifiers)
        down_msg, up_msg, btn_flag = {
            "left": (WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON),
            "right": (WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON),
            "middle": (WM_MBUTTONDOWN, WM_MBUTTONUP, MK_MBUTTON),
        }.get(button, (WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON))

        def do_click():
            u.PostMessageW(target, WM_MOUSEMOVE, mod_w, lp)
            for idx in range(clicks):
                msg_d = WM_LBUTTONDBLCLK if (idx == 1 and button == "left") else down_msg
                u.PostMessageW(target, msg_d, mod_w | btn_flag, lp)
                time.sleep(0.02)
                u.PostMessageW(target, up_msg, mod_w, lp)
                time.sleep(0.02)
            return True

        ok = _apply_modifiers_and_send(u, k, target, modifiers, do_click)
        return {"performed": bool(ok), "target_hwnd": int(target), "client_xy": [cx, cy]}

    if action == "drag":
        x1, y1 = int(spec["x1"]), int(spec["y1"])
        x2, y2 = int(spec["x2"]), int(spec["y2"])
        coord_space = str(spec.get("coord_space", "window"))
        button = str(spec.get("button", "left")).lower()
        steps = max(2, min(120, int(spec.get("steps", 12))))
        duration_ms = max(0, min(5000, int(spec.get("duration_ms", 120))))
        modifiers = list(spec.get("modifiers") or [])
        sx1, sy1 = _to_screen_point(u, hwnd, x1, y1, coord_space)
        sx2, sy2 = _to_screen_point(u, hwnd, x2, y2, coord_space)
        target, cx1, cy1 = _deepest_child_at(u, hwnd, sx1, sy1)
        p2 = _POINT(sx2, sy2)
        u.ScreenToClient(target, ctypes.byref(p2))
        cx2, cy2 = int(p2.x), int(p2.y)
        mod_w = _mod_flags(modifiers)
        down_msg, up_msg, btn_flag = {
            "left": (WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON),
            "right": (WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON),
            "middle": (WM_MBUTTONDOWN, WM_MBUTTONUP, MK_MBUTTON),
        }.get(button, (WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON))

        def do_drag():
            lp1 = _make_lparam(cx1, cy1)
            u.PostMessageW(target, WM_MOUSEMOVE, mod_w, lp1)
            u.PostMessageW(target, down_msg, mod_w | btn_flag, lp1)
            step_sleep = (duration_ms / 1000.0) / steps if duration_ms > 0 else 0.0
            for step in range(1, steps + 1):
                t = step / steps
                ix = int(round(cx1 + (cx2 - cx1) * t))
                iy = int(round(cy1 + (cy2 - cy1) * t))
                u.PostMessageW(target, WM_MOUSEMOVE, mod_w | btn_flag, _make_lparam(ix, iy))
                if step_sleep > 0:
                    time.sleep(step_sleep)
            u.PostMessageW(target, up_msg, mod_w, _make_lparam(cx2, cy2))
            return True

        ok = _apply_modifiers_and_send(u, k, target, modifiers, do_drag)
        return {"performed": bool(ok), "target_hwnd": int(target), "steps": steps}

    if action == "scroll":
        x, y = int(spec["x"]), int(spec["y"])
        delta = int(spec.get("delta", 1))
        coord_space = str(spec.get("coord_space", "window"))
        modifiers = list(spec.get("modifiers") or [])
        sx, sy = _to_screen_point(u, hwnd, x, y, coord_space)
        target, _cx, _cy = _deepest_child_at(u, hwnd, sx, sy)
        mod_w = _mod_flags(modifiers)
        wheel_val = ((delta * 120) & 0xFFFF) << 16
        wparam = wheel_val | (mod_w & 0xFFFF)
        lparam = _make_lparam(sx, sy)

        def do_scroll():
            return bool(u.PostMessageW(target, WM_MOUSEWHEEL, wparam, lparam))

        ok = _apply_modifiers_and_send(u, k, target, modifiers, do_scroll)
        return {"performed": bool(ok), "target_hwnd": int(target), "delta": delta}

    if action == "key":
        keys_raw = str(spec.get("keys") or "").strip()
        if not keys_raw:
            return {"performed": False, "error_code": "KEY_SPEC_INVALID"}
        parts = [p.strip() for p in keys_raw.split("+") if p.strip()]
        modifiers = list(spec.get("modifiers") or [])
        for mod in parts[:-1]:
            modifiers.append(mod)
        vk, printable = _resolve_vk(u, parts[-1])
        scan = int(u.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC))
        extended = vk in {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E}
        mod_set = {m.lower() for m in modifiers}
        has_ctrl_alt = bool(mod_set & {"ctrl", "control", "alt"})

        def do_key():
            res = ctypes.c_size_t()
            u.SendMessageTimeoutW(
                hwnd,
                WM_ACTIVATE,
                WA_ACTIVE,
                0,
                SMTO_ABORTIFHUNG,
                500,
                ctypes.byref(res),
            )
            u.SendMessageTimeoutW(
                hwnd,
                WM_KEYDOWN,
                vk,
                _make_key_lparam(vk, scan, key_up=False, extended=extended),
                SMTO_ABORTIFHUNG,
                1500,
                ctypes.byref(res),
            )
            if printable and not has_ctrl_alt:
                u.SendMessageTimeoutW(
                    hwnd,
                    WM_CHAR,
                    ord(printable),
                    _make_key_lparam(vk, scan, key_up=False, extended=False),
                    SMTO_ABORTIFHUNG,
                    1500,
                    ctypes.byref(res),
                )
            u.SendMessageTimeoutW(
                hwnd,
                WM_KEYUP,
                vk,
                _make_key_lparam(vk, scan, key_up=True, extended=extended),
                SMTO_ABORTIFHUNG,
                1500,
                ctypes.byref(res),
            )
            return True

        ok = _apply_modifiers_and_send(u, k, hwnd, modifiers, do_key)
        return {"performed": bool(ok), "keys": keys_raw, "vk": vk}

    if action == "type_text":
        text = spec.get("text")
        if not isinstance(text, str):
            return {"performed": False, "error_code": "TEXT_INVALID"}
        for ch in text:
            u.PostMessageW(hwnd, WM_CHAR, ord(ch), 1)
            time.sleep(0.005)
        return {"performed": True, "length": len(text)}

    return {"performed": False, "error_code": "WORKER_ACTION_UNSUPPORTED"}


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        return 2
    spec_path = Path(args[0])
    report_path = Path(args[1])
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        result = execute_spec(spec)
    except Exception as exc:
        result = {
            "performed": False,
            "error_code": "LAB_WORKER_FAILED",
            "message": f"{type(exc).__name__}: {exc}"[:300],
        }
    report_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return 0 if result.get("performed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
