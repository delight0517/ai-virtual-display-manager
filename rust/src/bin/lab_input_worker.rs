use std::collections::BTreeMap;
use std::env;
use std::fs;
use std::ptr;
use std::thread;
use std::time::Duration;

use vdm_native::json::{parse_json, to_json_compact, JsonValue};
use vdm_native::win32::{
    from_wide_buf, AttachThreadInput, ChildWindowFromPointEx, ClientToScreen, CloseDesktop,
    EnumChildWindows, EnumWindows, GetClassNameW, GetCurrentThreadId, GetDlgCtrlID,
    GetKeyboardState, GetThreadDesktop, GetUserObjectInformationW, GetWindowRect, GetWindowTextW,
    GetWindowThreadProcessId, IsWindow, IsWindowVisible, MapVirtualKeyW, OpenInputDesktop,
    PostMessageW, ScreenToClient, SetKeyboardState, SetWindowPos, ShowWindow, VkKeyScanW,
    CWP_SKIPINVISIBLE, DESKTOP_READOBJECTS, HANDLE, HWND, MAPVK_VK_TO_VSC, MK_LBUTTON, MK_MBUTTON,
    MK_RBUTTON, POINT, RECT, SWP_NOACTIVATE, SWP_NOZORDER, SW_RESTORE, UOI_NAME, WM_CHAR,
    WM_KEYDOWN, WM_KEYUP, WM_LBUTTONDBLCLK, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MBUTTONDOWN,
    WM_MBUTTONUP, WM_MOUSEMOVE, WM_MOUSEWHEEL, WM_RBUTTONDOWN, WM_RBUTTONUP,
};

const CWP_SKIPTRANSPARENT: u32 = 0x0004;
const SWP_NOMOVE: u32 = 0x0002;
const WM_RBUTTONDBLCLK: u32 = 0x0206;
const WM_MBUTTONDBLCLK: u32 = 0x0209;
const WM_MOUSEHWHEEL: u32 = 0x020E;

fn vk_for_key(name: &str) -> Option<u32> {
    let lower = name.trim().to_ascii_lowercase();
    let code = match lower.as_str() {
        "enter" | "return" => 0x0D,
        "tab" => 0x09,
        "escape" | "esc" => 0x1B,
        "space" | " " => 0x20,
        "backspace" | "back" => 0x08,
        "delete" | "del" => 0x2E,
        "insert" | "ins" => 0x2D,
        "home" => 0x24,
        "end" => 0x23,
        "pageup" | "pgup" => 0x21,
        "pagedown" | "pgdn" => 0x22,
        "left" => 0x25,
        "up" => 0x26,
        "right" => 0x27,
        "down" => 0x28,
        "shift" => 0x10,
        "ctrl" | "control" => 0x11,
        "alt" | "menu" => 0x12,
        "win" | "super" => 0x5B,
        "f1" => 0x70,
        "f2" => 0x71,
        "f3" => 0x72,
        "f4" => 0x73,
        "f5" => 0x74,
        "f6" => 0x75,
        "f7" => 0x76,
        "f8" => 0x77,
        "f9" => 0x78,
        "f10" => 0x79,
        "f11" => 0x7A,
        "f12" => 0x7B,
        "numpad0" | "num0" => 0x60,
        "numpad1" | "num1" => 0x61,
        "numpad2" | "num2" => 0x62,
        "numpad3" | "num3" => 0x63,
        "numpad4" | "num4" => 0x64,
        "numpad5" | "num5" => 0x65,
        "numpad6" | "num6" => 0x66,
        "numpad7" | "num7" => 0x67,
        "numpad8" | "num8" => 0x68,
        "numpad9" | "num9" => 0x69,
        "numpad_period" | "num." => 0x6E,
        "numpad_plus" | "num+" => 0x6B,
        "numpad_minus" | "num-" => 0x6D,
        "numpad_slash" | "num/" => 0x6F,
        "numpad_asterisk" | "num*" => 0x6A,
        "slash" | "/" => 0xBF,
        "backslash" | "\\" => 0xDC,
        "comma" | "," => 0xBC,
        "period" | "." => 0xBE,
        "semicolon" | ";" => 0xBA,
        "minus" | "-" => 0xBD,
        "equal" | "=" => 0xBB,
        "leftbracket" | "[" => 0xDB,
        "rightbracket" | "]" => 0xDD,
        "grave" | "`" => 0xC0,
        _ => return None,
    };
    Some(code)
}

fn modifier_vk(name: &str) -> Option<u8> {
    match name.trim().to_ascii_lowercase().as_str() {
        "ctrl" | "control" => Some(0x11),
        "shift" => Some(0x10),
        "alt" | "menu" => Some(0x12),
        "win" | "super" => Some(0x5B),
        _ => None,
    }
}

fn get_window_text(hwnd: HWND) -> String {
    let mut buf = [0u16; 512];
    let len = unsafe { GetWindowTextW(hwnd, buf.as_mut_ptr(), buf.len() as i32) };
    if len <= 0 {
        return String::new();
    }
    from_wide_buf(&buf, len as usize)
}

fn get_class_name(hwnd: HWND) -> String {
    let mut buf = [0u16; 256];
    let len = unsafe { GetClassNameW(hwnd, buf.as_mut_ptr(), buf.len() as i32) };
    if len <= 0 {
        return String::new();
    }
    from_wide_buf(&buf, len as usize)
}

fn rect_to_json(r: &RECT) -> JsonValue {
    let mut m = BTreeMap::new();
    m.insert("left".to_string(), JsonValue::Int(r.left as i64));
    m.insert("top".to_string(), JsonValue::Int(r.top as i64));
    m.insert("right".to_string(), JsonValue::Int(r.right as i64));
    m.insert("bottom".to_string(), JsonValue::Int(r.bottom as i64));
    m.insert("width".to_string(), JsonValue::Int((r.right - r.left) as i64));
    m.insert(
        "height".to_string(),
        JsonValue::Int((r.bottom - r.top) as i64),
    );
    JsonValue::Object(m)
}

fn make_lparam(x: i32, y: i32) -> isize {
    (((y as i16 as u16 as usize) << 16) | (x as i16 as u16 as usize)) as isize
}

fn resolve_screen_and_client(
    hwnd: HWND,
    x: i32,
    y: i32,
    client_coords: bool,
) -> (i32, i32, i32, i32) {
    if client_coords {
        let mut pt = POINT { x, y };
        unsafe { ClientToScreen(hwnd, &mut pt) };
        (pt.x, pt.y, x, y)
    } else {
        let mut pt = POINT { x, y };
        unsafe { ScreenToClient(hwnd, &mut pt) };
        (x, y, pt.x, pt.y)
    }
}

fn deepest_child_at(root_hwnd: HWND, screen_x: i32, screen_y: i32) -> HWND {
    let mut current = root_hwnd;
    for _ in 0..8 {
        let mut pt = POINT {
            x: screen_x,
            y: screen_y,
        };
        unsafe { ScreenToClient(current, &mut pt) };
        let child = unsafe {
            ChildWindowFromPointEx(current, pt, CWP_SKIPINVISIBLE | CWP_SKIPTRANSPARENT)
        };
        if child.is_null() || child == current {
            break;
        }
        current = child;
    }
    current
}

fn apply_modifiers_and_send<F: FnOnce()>(hwnd: HWND, modifiers: &[String], send_fn: F) {
    let mod_vks: Vec<u8> = modifiers.iter().filter_map(|m| modifier_vk(m)).collect();
    if mod_vks.is_empty() {
        send_fn();
        return;
    }
    let mut pid: u32 = 0;
    let target_tid = unsafe { GetWindowThreadProcessId(hwnd, &mut pid) };
    let current_tid = unsafe { GetCurrentThreadId() };
    let attached = if target_tid != 0 && target_tid != current_tid {
        unsafe { AttachThreadInput(current_tid, target_tid, 1) != 0 }
    } else {
        false
    };
    let mut saved_state = [0u8; 256];
    let got_state = unsafe { GetKeyboardState(saved_state.as_mut_ptr()) != 0 };
    if got_state {
        let mut mod_state = saved_state;
        for &vk in &mod_vks {
            mod_state[vk as usize] |= 0x80;
        }
        unsafe { SetKeyboardState(mod_state.as_mut_ptr()) };
    }
    for &vk in &mod_vks {
        let scan = unsafe { MapVirtualKeyW(vk as u32, MAPVK_VK_TO_VSC) };
        let lparam = ((scan as isize) << 16) | 1;
        unsafe { PostMessageW(hwnd, WM_KEYDOWN, vk as usize, lparam) };
    }
    thread::sleep(Duration::from_millis(8));
    send_fn();
    thread::sleep(Duration::from_millis(8));
    for &vk in mod_vks.iter().rev() {
        let scan = unsafe { MapVirtualKeyW(vk as u32, MAPVK_VK_TO_VSC) };
        let lparam = (3isize << 30) | ((scan as isize) << 16) | 1;
        unsafe { PostMessageW(hwnd, WM_KEYUP, vk as usize, lparam) };
    }
    if got_state {
        unsafe { SetKeyboardState(saved_state.as_mut_ptr()) };
    }
    if attached {
        unsafe { AttachThreadInput(current_tid, target_tid, 0) };
    }
}

fn button_msgs(button: &str) -> (u32, u32, u32, usize) {
    match button.to_ascii_lowercase().as_str() {
        "right" => (WM_RBUTTONDOWN, WM_RBUTTONUP, WM_RBUTTONDBLCLK, MK_RBUTTON),
        "middle" => (WM_MBUTTONDOWN, WM_MBUTTONUP, WM_MBUTTONDBLCLK, MK_MBUTTON),
        _ => (WM_LBUTTONDOWN, WM_LBUTTONUP, WM_LBUTTONDBLCLK, MK_LBUTTON),
    }
}

fn err_report(action: &str, code: &str, msg: &str) -> BTreeMap<String, JsonValue> {
    let mut m = BTreeMap::new();
    m.insert("performed".to_string(), JsonValue::Bool(false));
    m.insert("action".to_string(), JsonValue::String(action.to_string()));
    m.insert("error_code".to_string(), JsonValue::String(code.to_string()));
    m.insert("message".to_string(), JsonValue::String(msg.to_string()));
    m
}

fn get_hwnd(spec: &BTreeMap<String, JsonValue>) -> Result<HWND, BTreeMap<String, JsonValue>> {
    let action = spec
        .get("action")
        .and_then(|v| v.as_str())
        .unwrap_or("unknown");
    let raw = spec.get("hwnd").and_then(|v| v.as_i64()).unwrap_or(0);
    let hwnd = raw as isize as HWND;
    if raw == 0 || unsafe { IsWindow(hwnd) == 0 } {
        return Err(err_report(
            action,
            "INVALID_HWND",
            &format!("Window handle {raw} is not valid"),
        ));
    }
    Ok(hwnd)
}

fn get_modifiers(spec: &BTreeMap<String, JsonValue>) -> Vec<String> {
    spec.get("modifiers")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_str().map(|s| s.to_string()))
                .collect()
        })
        .unwrap_or_default()
}

unsafe extern "system" fn enum_windows_cb(hwnd: HWND, lparam: isize) -> i32 {
    if IsWindowVisible(hwnd) == 0 {
        return 1;
    }
    let mut rect = RECT {
        left: 0,
        top: 0,
        right: 0,
        bottom: 0,
    };
    GetWindowRect(hwnd, &mut rect);
    let mut pid: u32 = 0;
    GetWindowThreadProcessId(hwnd, &mut pid);
    let mut item = BTreeMap::new();
    item.insert("pid".to_string(), JsonValue::Int(pid as i64));
    item.insert("hwnd".to_string(), JsonValue::Int(hwnd as isize as i64));
    item.insert("title".to_string(), JsonValue::String(get_window_text(hwnd)));
    item.insert(
        "class_name".to_string(),
        JsonValue::String(get_class_name(hwnd)),
    );
    item.insert("rect".to_string(), rect_to_json(&rect));

    let list = &mut *(lparam as *mut Vec<JsonValue>);
    list.push(JsonValue::Object(item));
    1
}

unsafe extern "system" fn enum_children_cb(child: HWND, lparam: isize) -> i32 {
    let mut rect = RECT {
        left: 0,
        top: 0,
        right: 0,
        bottom: 0,
    };
    GetWindowRect(child, &mut rect);
    let ctrl_id = GetDlgCtrlID(child);
    let mut item = BTreeMap::new();
    item.insert("hwnd".to_string(), JsonValue::Int(child as isize as i64));
    item.insert("ctrl_id".to_string(), JsonValue::Int(ctrl_id as i64));
    item.insert(
        "class_name".to_string(),
        JsonValue::String(get_class_name(child)),
    );
    item.insert("text".to_string(), JsonValue::String(get_window_text(child)));
    item.insert(
        "visible".to_string(),
        JsonValue::Bool(IsWindowVisible(child) != 0),
    );
    item.insert("rect".to_string(), rect_to_json(&rect));

    let list = &mut *(lparam as *mut Vec<JsonValue>);
    list.push(JsonValue::Object(item));
    1
}

fn desktop_name(h: HANDLE) -> Option<String> {
    if h.is_null() {
        return None;
    }
    let mut buf = [0u16; 128];
    let mut needed: u32 = 0;
    let ok = unsafe {
        GetUserObjectInformationW(
            h,
            UOI_NAME,
            buf.as_mut_ptr() as *mut std::ffi::c_void,
            (buf.len() * 2) as u32,
            &mut needed,
        )
    };
    if ok == 0 {
        return None;
    }
    let u16_len = ((needed as usize) / 2).min(buf.len());
    let name = from_wide_buf(&buf, u16_len).trim_end_matches('\0').to_string();
    if name.is_empty() {
        None
    } else {
        Some(name)
    }
}

fn ensure_isolated_desktop(
    action: &str,
    spec: &BTreeMap<String, JsonValue>,
) -> Result<(), BTreeMap<String, JsonValue>> {
    if spec
        .get("allow_input_desktop")
        .and_then(|v| v.as_bool())
        .unwrap_or(false)
    {
        return Ok(());
    }
    let thread_desk = unsafe { GetThreadDesktop(GetCurrentThreadId()) };
    let input_desk = unsafe { OpenInputDesktop(0, 0, DESKTOP_READOBJECTS) };
    if !input_desk.is_null() {
        let t_name = desktop_name(thread_desk);
        let i_name = desktop_name(input_desk);
        unsafe { CloseDesktop(input_desk) };
        if let (Some(tn), Some(iname)) = (t_name, i_name) {
            if tn.eq_ignore_ascii_case(&iname) {
                return Err(err_report(
                    action,
                    "INPUT_DESKTOP_CONFLICT",
                    "Refusing to send input on the active physical input desktop",
                ));
            }
        }
    }
    Ok(())
}

fn execute_spec(spec_val: &JsonValue) -> BTreeMap<String, JsonValue> {
    let Some(spec) = spec_val.as_object() else {
        return err_report("unknown", "INVALID_SPEC", "Spec must be a JSON object");
    };
    let action = spec.get("action").and_then(|v| v.as_str()).unwrap_or("");
    if matches!(
        action,
        "resize_window" | "click" | "drag" | "scroll" | "key" | "type_text"
    ) {
        if let Err(e) = ensure_isolated_desktop(action, spec) {
            return e;
        }
    }

    match action {
        "list_windows" => {
            let mut results: Vec<JsonValue> = Vec::new();
            unsafe {
                EnumWindows(
                    enum_windows_cb,
                    (&mut results as *mut Vec<JsonValue>) as isize,
                );
            }
            let mut m = BTreeMap::new();
            m.insert("performed".to_string(), JsonValue::Bool(true));
            m.insert("action".to_string(), JsonValue::String(action.to_string()));
            m.insert("windows".to_string(), JsonValue::Array(results));
            m
        }
        "inspect_controls" => {
            let hwnd = match get_hwnd(spec) {
                Ok(h) => h,
                Err(e) => return e,
            };
            let mut controls: Vec<JsonValue> = Vec::new();
            unsafe {
                EnumChildWindows(
                    hwnd,
                    enum_children_cb,
                    (&mut controls as *mut Vec<JsonValue>) as isize,
                );
            }
            let mut rect = RECT {
                left: 0,
                top: 0,
                right: 0,
                bottom: 0,
            };
            unsafe { GetWindowRect(hwnd, &mut rect) };
            let mut m = BTreeMap::new();
            m.insert("performed".to_string(), JsonValue::Bool(true));
            m.insert("action".to_string(), JsonValue::String(action.to_string()));
            m.insert("hwnd".to_string(), JsonValue::Int(hwnd as isize as i64));
            m.insert("title".to_string(), JsonValue::String(get_window_text(hwnd)));
            m.insert(
                "class_name".to_string(),
                JsonValue::String(get_class_name(hwnd)),
            );
            m.insert("rect".to_string(), rect_to_json(&rect));
            m.insert("controls".to_string(), JsonValue::Array(controls));
            m
        }
        "resize_window" => {
            let hwnd = match get_hwnd(spec) {
                Ok(h) => h,
                Err(e) => return e,
            };
            let width = spec.get("width").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            let height = spec.get("height").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            let x = spec.get("x").and_then(|v| v.as_i64());
            let y = spec.get("y").and_then(|v| v.as_i64());
            if width < 64 || height < 64 {
                return err_report(
                    action,
                    "INVALID_DIMENSIONS",
                    "width and height must be >= 64",
                );
            }
            unsafe { ShowWindow(hwnd, SW_RESTORE) };
            let flags = if x.is_some() && y.is_some() {
                SWP_NOZORDER | SWP_NOACTIVATE
            } else {
                SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE
            };
            let ok = unsafe {
                SetWindowPos(
                    hwnd,
                    ptr::null_mut(),
                    x.unwrap_or(0) as i32,
                    y.unwrap_or(0) as i32,
                    width,
                    height,
                    flags,
                )
            };
            let mut rect = RECT {
                left: 0,
                top: 0,
                right: 0,
                bottom: 0,
            };
            unsafe { GetWindowRect(hwnd, &mut rect) };
            let mut m = BTreeMap::new();
            m.insert("performed".to_string(), JsonValue::Bool(ok != 0));
            m.insert("action".to_string(), JsonValue::String(action.to_string()));
            m.insert("hwnd".to_string(), JsonValue::Int(hwnd as isize as i64));
            m.insert("rect".to_string(), rect_to_json(&rect));
            m
        }
        "click" => {
            let hwnd = match get_hwnd(spec) {
                Ok(h) => h,
                Err(e) => return e,
            };
            let x = spec.get("x").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            let y = spec.get("y").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            let button = spec.get("button").and_then(|v| v.as_str()).unwrap_or("left");
            let double_click = spec
                .get("double_click")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            let modifiers = get_modifiers(spec);
            let client_coords = spec
                .get("client_coords")
                .and_then(|v| v.as_bool())
                .unwrap_or(true);
            let target_child = spec
                .get("target_child")
                .and_then(|v| v.as_bool())
                .unwrap_or(true);

            let (screen_x, screen_y, client_x, client_y) =
                resolve_screen_and_client(hwnd, x, y, client_coords);
            let target_hwnd = if target_child {
                deepest_child_at(hwnd, screen_x, screen_y)
            } else {
                hwnd
            };
            let (t_cx, t_cy) = if target_hwnd != hwnd {
                let mut pt = POINT {
                    x: screen_x,
                    y: screen_y,
                };
                unsafe { ScreenToClient(target_hwnd, &mut pt) };
                (pt.x, pt.y)
            } else {
                (client_x, client_y)
            };

            let (down_msg, up_msg, dbl_msg, mk_flag) = button_msgs(button);
            let lparam = make_lparam(t_cx, t_cy);

            apply_modifiers_and_send(target_hwnd, &modifiers, || unsafe {
                PostMessageW(target_hwnd, WM_MOUSEMOVE, 0, lparam);
                PostMessageW(target_hwnd, down_msg, mk_flag, lparam);
                thread::sleep(Duration::from_millis(18));
                PostMessageW(target_hwnd, up_msg, 0, lparam);
                if double_click {
                    thread::sleep(Duration::from_millis(30));
                    PostMessageW(target_hwnd, dbl_msg, mk_flag, lparam);
                    thread::sleep(Duration::from_millis(18));
                    PostMessageW(target_hwnd, up_msg, 0, lparam);
                }
            });

            let mut m = BTreeMap::new();
            m.insert("performed".to_string(), JsonValue::Bool(true));
            m.insert("action".to_string(), JsonValue::String(action.to_string()));
            m.insert("hwnd".to_string(), JsonValue::Int(hwnd as isize as i64));
            m.insert(
                "target_hwnd".to_string(),
                JsonValue::Int(target_hwnd as isize as i64),
            );
            m.insert("button".to_string(), JsonValue::String(button.to_string()));
            m.insert("double_click".to_string(), JsonValue::Bool(double_click));
            m.insert("screen_x".to_string(), JsonValue::Int(screen_x as i64));
            m.insert("screen_y".to_string(), JsonValue::Int(screen_y as i64));
            m.insert("client_x".to_string(), JsonValue::Int(t_cx as i64));
            m.insert("client_y".to_string(), JsonValue::Int(t_cy as i64));
            m
        }
        "drag" => {
            let hwnd = match get_hwnd(spec) {
                Ok(h) => h,
                Err(e) => return e,
            };
            let sx = spec.get("start_x").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            let sy = spec.get("start_y").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            let ex = spec.get("end_x").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            let ey = spec.get("end_y").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            let button = spec.get("button").and_then(|v| v.as_str()).unwrap_or("left");
            let steps = spec
                .get("steps")
                .and_then(|v| v.as_i64())
                .unwrap_or(10)
                .clamp(1, 60) as i32;
            let modifiers = get_modifiers(spec);
            let client_coords = spec
                .get("client_coords")
                .and_then(|v| v.as_bool())
                .unwrap_or(true);

            let (_, _, scx, scy) = resolve_screen_and_client(hwnd, sx, sy, client_coords);
            let (_, _, ecx, ecy) = resolve_screen_and_client(hwnd, ex, ey, client_coords);
            let (down_msg, up_msg, _, mk_flag) = button_msgs(button);
            let start_lp = make_lparam(scx, scy);
            let end_lp = make_lparam(ecx, ecy);

            apply_modifiers_and_send(hwnd, &modifiers, || unsafe {
                PostMessageW(hwnd, WM_MOUSEMOVE, 0, start_lp);
                thread::sleep(Duration::from_millis(10));
                PostMessageW(hwnd, down_msg, mk_flag, start_lp);
                for step in 1..=steps {
                    let ix = scx + ((ecx - scx) * step) / steps;
                    let iy = scy + ((ecy - scy) * step) / steps;
                    PostMessageW(hwnd, WM_MOUSEMOVE, mk_flag, make_lparam(ix, iy));
                    thread::sleep(Duration::from_millis(12));
                }
                PostMessageW(hwnd, up_msg, 0, end_lp);
            });

            let mut m = BTreeMap::new();
            m.insert("performed".to_string(), JsonValue::Bool(true));
            m.insert("action".to_string(), JsonValue::String(action.to_string()));
            m.insert("hwnd".to_string(), JsonValue::Int(hwnd as isize as i64));
            m.insert("button".to_string(), JsonValue::String(button.to_string()));
            m.insert("steps".to_string(), JsonValue::Int(steps as i64));
            m
        }
        "scroll" => {
            let hwnd = match get_hwnd(spec) {
                Ok(h) => h,
                Err(e) => return e,
            };
            let x = spec.get("x").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            let y = spec.get("y").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            let delta = spec.get("delta").and_then(|v| v.as_i64()).unwrap_or(120) as i32;
            let horizontal = spec
                .get("horizontal")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            let modifiers = get_modifiers(spec);
            let client_coords = spec
                .get("client_coords")
                .and_then(|v| v.as_bool())
                .unwrap_or(true);

            let (screen_x, screen_y, client_x, client_y) =
                resolve_screen_and_client(hwnd, x, y, client_coords);
            let msg = if horizontal {
                WM_MOUSEHWHEEL
            } else {
                WM_MOUSEWHEEL
            };
            let mut mk_flags: usize = 0;
            for mod_name in &modifiers {
                match mod_name.to_ascii_lowercase().as_str() {
                    "ctrl" | "control" => mk_flags |= 0x0008,
                    "shift" => mk_flags |= 0x0004,
                    _ => {}
                }
            }
            let wheel_wp = (((delta as i16 as u16 as usize) << 16) | mk_flags) as usize;
            let lparam_screen = make_lparam(screen_x, screen_y);
            let lparam_client = make_lparam(client_x, client_y);

            apply_modifiers_and_send(hwnd, &modifiers, || unsafe {
                PostMessageW(hwnd, WM_MOUSEMOVE, 0, lparam_client);
                thread::sleep(Duration::from_millis(8));
                PostMessageW(hwnd, msg, wheel_wp, lparam_screen);
            });

            let mut m = BTreeMap::new();
            m.insert("performed".to_string(), JsonValue::Bool(true));
            m.insert("action".to_string(), JsonValue::String(action.to_string()));
            m.insert("hwnd".to_string(), JsonValue::Int(hwnd as isize as i64));
            m.insert("delta".to_string(), JsonValue::Int(delta as i64));
            m.insert("horizontal".to_string(), JsonValue::Bool(horizontal));
            m
        }
        "key" => {
            let hwnd = match get_hwnd(spec) {
                Ok(h) => h,
                Err(e) => return e,
            };
            let key_name = spec.get("key").and_then(|v| v.as_str()).unwrap_or("");
            let modifiers = get_modifiers(spec);
            let repeat = spec
                .get("repeat")
                .and_then(|v| v.as_i64())
                .unwrap_or(1)
                .clamp(1, 20);

            let vk: u32 = if let Some(v) = vk_for_key(key_name) {
                v
            } else if key_name.chars().count() == 1 {
                let ch = key_name.chars().next().unwrap();
                let res = unsafe { VkKeyScanW(ch as u16) };
                if res == -1 {
                    return err_report(
                        action,
                        "UNKNOWN_KEY",
                        &format!("Unsupported key: {key_name}"),
                    );
                }
                (res & 0xFF) as u32
            } else {
                return err_report(
                    action,
                    "UNKNOWN_KEY",
                    &format!("Unsupported key: {key_name}"),
                );
            };

            let scan = unsafe { MapVirtualKeyW(vk, MAPVK_VK_TO_VSC) };
            let down_lp = ((scan as isize) << 16) | 1;
            let up_lp = (3isize << 30) | ((scan as isize) << 16) | 1;

            apply_modifiers_and_send(hwnd, &modifiers, || {
                for _ in 0..repeat {
                    unsafe {
                        PostMessageW(hwnd, WM_KEYDOWN, vk as usize, down_lp);
                        thread::sleep(Duration::from_millis(12));
                        PostMessageW(hwnd, WM_KEYUP, vk as usize, up_lp);
                    }
                    thread::sleep(Duration::from_millis(10));
                }
            });

            let mut m = BTreeMap::new();
            m.insert("performed".to_string(), JsonValue::Bool(true));
            m.insert("action".to_string(), JsonValue::String(action.to_string()));
            m.insert("hwnd".to_string(), JsonValue::Int(hwnd as isize as i64));
            m.insert("key".to_string(), JsonValue::String(key_name.to_string()));
            m.insert("vk".to_string(), JsonValue::Int(vk as i64));
            m.insert("repeat".to_string(), JsonValue::Int(repeat));
            m
        }
        "type_text" => {
            let hwnd = match get_hwnd(spec) {
                Ok(h) => h,
                Err(e) => return e,
            };
            let text = spec.get("text").and_then(|v| v.as_str()).unwrap_or("");
            let delay_ms = spec
                .get("delay_ms")
                .and_then(|v| v.as_i64())
                .unwrap_or(10)
                .clamp(0, 200) as u64;

            let units: Vec<u16> = text.encode_utf16().collect();
            for unit in &units {
                unsafe { PostMessageW(hwnd, WM_CHAR, *unit as usize, 1) };
                if delay_ms > 0 {
                    thread::sleep(Duration::from_millis(delay_ms));
                }
            }

            let mut m = BTreeMap::new();
            m.insert("performed".to_string(), JsonValue::Bool(true));
            m.insert("action".to_string(), JsonValue::String(action.to_string()));
            m.insert("hwnd".to_string(), JsonValue::Int(hwnd as isize as i64));
            m.insert("chars_sent".to_string(), JsonValue::Int(units.len() as i64));
            m
        }
        _ => err_report(
            action,
            "UNSUPPORTED_ACTION",
            &format!("Unsupported input action: {action}"),
        ),
    }
}

fn main() {
    let args: Vec<String> = env::args().collect();
    if args.len() != 3 {
        eprintln!("Usage: lab_input_worker <spec.json> <report.json>");
        std::process::exit(2);
    }
    let spec_path = &args[1];
    let report_path = &args[2];

    let raw = match fs::read_to_string(spec_path) {
        Ok(s) => s,
        Err(e) => {
            let rep = err_report("unknown", "SPEC_READ_ERROR", &format!("{e}"));
            let _ = fs::write(report_path, to_json_compact(&JsonValue::Object(rep), true));
            std::process::exit(1);
        }
    };

    let report = match parse_json(&raw) {
        Ok(val) => execute_spec(&val),
        Err(e) => err_report("unknown", "SPEC_PARSE_ERROR", &format!("{e}")),
    };

    let performed = report
        .get("performed")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let _ = fs::write(
        report_path,
        to_json_compact(&JsonValue::Object(report), true),
    );
    std::process::exit(if performed { 0 } else { 1 });
}
