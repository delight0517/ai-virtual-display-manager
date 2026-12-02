use std::collections::BTreeMap;
use std::env;
use std::io::{self, Read};
use std::ptr;
use std::thread;
use std::time::{Duration, Instant};

use vdm_native::json::{parse_json, to_json_compact, to_json_pretty, JsonValue};
use vdm_native::win32::{
    random_uuid_v4, to_wide_null, CloseHandle, CreateFileW, GetLastError, PeekNamedPipe,
    ReadFile, WaitNamedPipeW, WriteFile, ERROR_FILE_NOT_FOUND, ERROR_PIPE_BUSY, ERROR_SEM_TIMEOUT,
    GENERIC_READ, GENERIC_WRITE, HANDLE, INVALID_HANDLE_VALUE, OPEN_EXISTING,
};

const PIPE_PATH: &str = r"\\.\pipe\AIVDM_ManagerControl.v1";
const CONTROL_PIPE_PATH: &str = r"\\.\pipe\AIVDM_TaskControl.v1";
const UI_CONTROL_PIPE_PATH: &str = r"\\.\pipe\AIVDM_UiControl.v1";

const MAX_REQUEST_BYTES: usize = 262_144;
const MAX_REPLY_BYTES: usize = 6 * 1024 * 1024;
const OPERATOR_PIPE_WAIT_TIMEOUT_MS: u64 = 3500;
const CONTROL_PIPE_WAIT_TIMEOUT_MS: u64 = 2000;
const UI_PIPE_WAIT_TIMEOUT_MS: u64 = 2000;

const TARGET_CHOICES: &[&str] = &[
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
];

fn pipe_for_command(command: &str) -> &'static str {
    match command {
        "task.status" | "task.stop" | "task.act" => CONTROL_PIPE_PATH,
        "ui.status" | "ui.show" | "ui.hide" | "ui.stop" => UI_CONTROL_PIPE_PATH,
        _ => PIPE_PATH,
    }
}

fn pipe_wait_timeout_ms(command: &str) -> u64 {
    match command {
        "task.status" | "task.stop" | "task.act" => CONTROL_PIPE_WAIT_TIMEOUT_MS,
        "ui.status" | "ui.show" | "ui.hide" | "ui.stop" => UI_PIPE_WAIT_TIMEOUT_MS,
        _ => OPERATOR_PIPE_WAIT_TIMEOUT_MS,
    }
}

fn response_timeout_ms(command: &str, arguments: &BTreeMap<String, JsonValue>) -> u64 {
    match command {
        "status"
        | "logs"
        | "screens"
        | "windows"
        | "stardesk.status"
        | "task.status"
        | "ui.status"
        | "outputs.preview"
        | "outputs.return_preview" => 8_000,
        "task.start" => {
            let target = arguments
                .get("target_app_id")
                .and_then(|v| v.as_str())
                .unwrap_or("");
            if matches!(target, "blender_5_2_5" | "blender_5_0" | "substance_painter") {
                100_000
            } else {
                25_000
            }
        }
        "task.observe" => 40_000,
        "task.stop" => 30_000,
        "task.act" => {
            let action_id = arguments
                .get("action_id")
                .and_then(|v| v.as_str())
                .unwrap_or("");
            if action_id == "exec_python" {
                let seconds = arguments
                    .get("params")
                    .and_then(|v| v.as_object())
                    .and_then(|m| m.get("seconds"))
                    .and_then(|v| v.as_i64())
                    .unwrap_or(45)
                    .clamp(1, 120) as u64;
                ((seconds + 15) * 1000).clamp(80_000, 130_000)
            } else {
                40_000
            }
        }
        c if c.starts_with("outputs.") => 16_000,
        c if c.starts_with("ui.") => 10_000,
        _ => 10_000,
    }
}

struct PipeGuard(HANDLE);
impl Drop for PipeGuard {
    fn drop(&mut self) {
        if self.0 != INVALID_HANDLE_VALUE && !self.0.is_null() {
            unsafe { CloseHandle(self.0) };
        }
    }
}

fn format_win_err(code: u32) -> String {
    format!("Win32 error {code}")
}

fn send_request(
    command: &str,
    arguments: BTreeMap<String, JsonValue>,
) -> Result<JsonValue, (String, String)> {
    let pipe_path = pipe_for_command(command);
    let pipe_wide = to_wide_null(pipe_path);
    let wait_ms = pipe_wait_timeout_ms(command);
    let resp_ms = response_timeout_ms(command, &arguments);

    let request_id = random_uuid_v4();
    let issued_at_ms = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0);
    let mut req_obj = BTreeMap::new();
    req_obj.insert("protocol_version".to_string(), JsonValue::Int(1));
    req_obj.insert(
        "request_id".to_string(),
        JsonValue::String(request_id.clone()),
    );
    req_obj.insert("issued_at_ms".to_string(), JsonValue::Int(issued_at_ms));
    req_obj.insert(
        "command".to_string(),
        JsonValue::String(command.to_string()),
    );
    req_obj.insert("arguments".to_string(), JsonValue::Object(arguments));

    let mut payload = to_json_compact(&JsonValue::Object(req_obj), true);
    payload.push('\n');
    let payload_bytes = payload.as_bytes();
    if payload_bytes.len() > MAX_REQUEST_BYTES {
        return Err((
            "REQUEST_TOO_LARGE".to_string(),
            format!(
                "Request exceeds {MAX_REQUEST_BYTES} bytes ({} bytes)",
                payload_bytes.len()
            ),
        ));
    }

    let connect_deadline = Instant::now() + Duration::from_millis(wait_ms);
    let handle = loop {
        let h = unsafe {
            CreateFileW(
                pipe_wide.as_ptr(),
                GENERIC_READ | GENERIC_WRITE,
                0,
                ptr::null_mut(),
                OPEN_EXISTING,
                0,
                ptr::null_mut(),
            )
        };
        if h != INVALID_HANDLE_VALUE {
            break PipeGuard(h);
        }
        let err = unsafe { GetLastError() };
        if err != ERROR_PIPE_BUSY && err != ERROR_FILE_NOT_FOUND && err != ERROR_SEM_TIMEOUT {
            return Err((
                "PIPE_CONNECT_FAILED".to_string(),
                format!("Failed to connect to {pipe_path}: {}", format_win_err(err)),
            ));
        }
        let now = Instant::now();
        if now >= connect_deadline {
            return Err((
                "PIPE_UNAVAILABLE".to_string(),
                format!(
                    "VDM control pipe unavailable after {wait_ms}ms ({pipe_path}): {}",
                    format_win_err(err)
                ),
            ));
        }
        let rem_ms = connect_deadline
            .saturating_duration_since(now)
            .as_millis()
            .min(250) as u32;
        if err == ERROR_PIPE_BUSY {
            unsafe { WaitNamedPipeW(pipe_wide.as_ptr(), rem_ms.max(1)) };
        }
        thread::sleep(Duration::from_millis(15));
    };

    // Write full request
    let mut written_total = 0usize;
    while written_total < payload_bytes.len() {
        let mut written: u32 = 0;
        let chunk = &payload_bytes[written_total..];
        let ok = unsafe {
            WriteFile(
                handle.0,
                chunk.as_ptr(),
                chunk.len() as u32,
                &mut written,
                ptr::null_mut(),
            )
        };
        if ok == 0 {
            let err = unsafe { GetLastError() };
            return Err((
                "PIPE_WRITE_FAILED".to_string(),
                format!("Failed writing request to {pipe_path}: {}", format_win_err(err)),
            ));
        }
        if written == 0 {
            return Err((
                "PIPE_WRITE_FAILED".to_string(),
                "WriteFile wrote 0 bytes".to_string(),
            ));
        }
        written_total += written as usize;
    }

    // Read response until newline
    let read_deadline = Instant::now() + Duration::from_millis(resp_ms);
    let mut raw: Vec<u8> = Vec::with_capacity(4096);
    let mut chunk = [0u8; 65536];

    loop {
        let mut avail: u32 = 0;
        let peek_ok = unsafe {
            PeekNamedPipe(
                handle.0,
                ptr::null_mut(),
                0,
                ptr::null_mut(),
                &mut avail,
                ptr::null_mut(),
            )
        };
        if peek_ok == 0 {
            let err = unsafe { GetLastError() };
            if raw.contains(&b'\n') {
                break;
            }
            return Err((
                "PIPE_READ_FAILED".to_string(),
                format!("PeekNamedPipe failed: {}", format_win_err(err)),
            ));
        }
        if avail > 0 {
            let to_read = (avail as usize).min(chunk.len()) as u32;
            let mut n_read: u32 = 0;
            let read_ok = unsafe {
                ReadFile(
                    handle.0,
                    chunk.as_mut_ptr(),
                    to_read,
                    &mut n_read,
                    ptr::null_mut(),
                )
            };
            if read_ok == 0 {
                let err = unsafe { GetLastError() };
                return Err((
                    "PIPE_READ_FAILED".to_string(),
                    format!("ReadFile failed: {}", format_win_err(err)),
                ));
            }
            if n_read > 0 {
                raw.extend_from_slice(&chunk[..n_read as usize]);
                if raw.len() > MAX_REPLY_BYTES {
                    return Err((
                        "RESPONSE_TOO_LARGE".to_string(),
                        format!("VDM response exceeded {MAX_REPLY_BYTES} bytes"),
                    ));
                }
                if raw.contains(&b'\n') {
                    break;
                }
            }
        } else {
            if Instant::now() >= read_deadline {
                return Err((
                    "PIPE_TIMEOUT".to_string(),
                    format!("Timed out after {resp_ms}ms waiting for VDM response ({command})"),
                ));
            }
            thread::sleep(Duration::from_millis(4));
        }
    }

    let line_end = raw.iter().position(|&b| b == b'\n').unwrap_or(raw.len());
    let text = String::from_utf8(raw[..line_end].to_vec()).map_err(|e| {
        (
            "INVALID_RESPONSE".to_string(),
            format!("Response is not valid UTF-8: {e}"),
        )
    })?;
    let trimmed = text.trim();
    let parsed = parse_json(trimmed).map_err(|e| {
        (
            "INVALID_RESPONSE".to_string(),
            format!("Response JSON parse error: {e}"),
        )
    })?;

    let obj = parsed.as_object().ok_or_else(|| {
        (
            "INVALID_RESPONSE".to_string(),
            "Response must be a JSON object".to_string(),
        )
    })?;
    let pv = obj.get("protocol_version").and_then(|v| v.as_i64());
    let rid = obj.get("request_id").and_then(|v| v.as_str());
    if pv != Some(1) || rid != Some(request_id.as_str()) {
        return Err((
            "INVALID_RESPONSE".to_string(),
            "VDM operator response does not match the request".to_string(),
        ));
    }
    Ok(parsed)
}

fn print_help() {
    println!(
        "\
usage: vdmctl [-h] {{status,ui,logs,screens,windows,stardesk,outputs,task}} ...

AI Virtual Display Manager operator CLI (native Rust)

positional arguments:
  status        Return live daemon/tray/display/task summary
  ui            Inspect or control the floating desktop status widget
  logs          Return recent structured operator log entries
  screens       Return active physical/virtual monitors and bounding rect
  windows       Return visible top-level windows with screen placement
  stardesk      Inspect StarDesk connectivity state
  outputs       Preview, apply, or return screen output placement plans
  task          Inspect, launch, observe, act on, or stop isolated task sessions

options:
  -h, --help    show this help message and exit"
    );
}

fn fail_cli(code: &str, msg: &str) -> ! {
    let mut m = BTreeMap::new();
    m.insert("ok".to_string(), JsonValue::Bool(false));
    m.insert("error_code".to_string(), JsonValue::String(code.to_string()));
    m.insert("message".to_string(), JsonValue::String(msg.to_string()));
    eprintln!("{}", to_json_compact(&JsonValue::Object(m), true));
    std::process::exit(1);
}

fn parse_json_obj_arg(raw: &str, label: &str) -> JsonValue {
    let val = parse_json(raw).unwrap_or_else(|e| fail_cli("INVALID_JSON", &format!("{label}: {e}")));
    if val.as_object().is_none() {
        fail_cli("INVALID_JSON", &format!("{label} must be a JSON object"));
    }
    val
}

fn take_val(args: &[String], idx: &mut usize, flag: &str) -> String {
    if *idx + 1 >= args.len() {
        fail_cli("INVALID_ARGS", &format!("Missing value for {flag}"));
    }
    *idx += 1;
    args[*idx].clone()
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() || args.iter().any(|a| a == "-h" || a == "--help") {
        print_help();
        std::process::exit(if args.is_empty() { 2 } else { 0 });
    }

    let command;
    let mut cmd_args = BTreeMap::new();

    match args[0].as_str() {
        "status" => {
            command = "status".to_string();
        }
        "screens" => {
            command = "screens".to_string();
        }
        "windows" => {
            command = "windows".to_string();
        }
        "logs" => {
            command = "logs".to_string();
            let mut limit: i64 = 100;
            let mut all = false;
            let mut i = 1;
            while i < args.len() {
                match args[i].as_str() {
                    "--limit" => {
                        let s = take_val(&args, &mut i, "--limit");
                        limit = s
                            .parse::<i64>()
                            .unwrap_or_else(|_| fail_cli("INVALID_ARGS", "Invalid --limit"));
                    }
                    "--all" => all = true,
                    other => fail_cli("INVALID_ARGS", &format!("Unknown argument: {other}")),
                }
                i += 1;
            }
            if all {
                cmd_args.insert("limit".to_string(), JsonValue::Int(5000));
            } else {
                cmd_args.insert("limit".to_string(), JsonValue::Int(limit.max(1)));
            }
        }
        "ui" => {
            if args.len() < 2 {
                fail_cli("INVALID_ARGS", "ui requires subcommand: status|show|hide|stop");
            }
            command = match args[1].as_str() {
                "status" => "ui.status",
                "show" => "ui.show",
                "hide" => "ui.hide",
                "stop" => "ui.stop",
                other => fail_cli("INVALID_ARGS", &format!("Unknown ui subcommand: {other}")),
            }
            .to_string();
        }
        "stardesk" => {
            if args.get(1).map(|s| s.as_str()) != Some("status") {
                fail_cli("INVALID_ARGS", "stardesk requires subcommand: status");
            }
            command = "stardesk.status".to_string();
        }
        "outputs" => {
            if args.len() < 2 {
                fail_cli(
                    "INVALID_ARGS",
                    "outputs requires subcommand: preview|apply|return-preview|return",
                );
            }
            match args[1].as_str() {
                "preview" => {
                    command = "outputs.preview".to_string();
                    let mut count: Option<i64> = None;
                    let mut profile = "high".to_string();
                    let mut i = 2;
                    while i < args.len() {
                        match args[i].as_str() {
                            "--count" => {
                                let s = take_val(&args, &mut i, "--count");
                                count = Some(s.parse::<i64>().unwrap_or_else(|_| {
                                    fail_cli("INVALID_ARGS", "Invalid --count")
                                }));
                            }
                            "--profile" => {
                                profile = take_val(&args, &mut i, "--profile");
                            }
                            other => fail_cli("INVALID_ARGS", &format!("Unknown argument: {other}")),
                        }
                        i += 1;
                    }
                    let c = count.unwrap_or_else(|| fail_cli("INVALID_ARGS", "--count is required"));
                    cmd_args.insert("count".to_string(), JsonValue::Int(c));
                    cmd_args.insert("profile".to_string(), JsonValue::String(profile));
                }
                "apply" => {
                    command = "outputs.apply".to_string();
                    let mut plan = None;
                    let mut confirm = None;
                    let mut i = 2;
                    while i < args.len() {
                        match args[i].as_str() {
                            "--plan" => plan = Some(take_val(&args, &mut i, "--plan")),
                            "--confirm" => confirm = Some(take_val(&args, &mut i, "--confirm")),
                            other => fail_cli("INVALID_ARGS", &format!("Unknown argument: {other}")),
                        }
                        i += 1;
                    }
                    cmd_args.insert(
                        "plan_id".to_string(),
                        JsonValue::String(
                            plan.unwrap_or_else(|| fail_cli("INVALID_ARGS", "--plan is required")),
                        ),
                    );
                    cmd_args.insert(
                        "confirm".to_string(),
                        JsonValue::String(confirm.unwrap_or_else(|| {
                            fail_cli("INVALID_ARGS", "--confirm is required")
                        })),
                    );
                }
                "return-preview" => {
                    command = "outputs.return_preview".to_string();
                }
                "return" => {
                    command = "outputs.return".to_string();
                    let mut plan = None;
                    let mut confirm = None;
                    let mut i = 2;
                    while i < args.len() {
                        match args[i].as_str() {
                            "--plan" => plan = Some(take_val(&args, &mut i, "--plan")),
                            "--confirm" => confirm = Some(take_val(&args, &mut i, "--confirm")),
                            other => fail_cli("INVALID_ARGS", &format!("Unknown argument: {other}")),
                        }
                        i += 1;
                    }
                    cmd_args.insert(
                        "plan_id".to_string(),
                        JsonValue::String(
                            plan.unwrap_or_else(|| fail_cli("INVALID_ARGS", "--plan is required")),
                        ),
                    );
                    cmd_args.insert(
                        "confirm".to_string(),
                        JsonValue::String(confirm.unwrap_or_else(|| {
                            fail_cli("INVALID_ARGS", "--confirm is required")
                        })),
                    );
                }
                other => fail_cli("INVALID_ARGS", &format!("Unknown outputs subcommand: {other}")),
            }
        }
        "task" => {
            if args.len() < 2 {
                fail_cli(
                    "INVALID_ARGS",
                    "task requires subcommand: status|start|observe|act|stop",
                );
            }
            match args[1].as_str() {
                "status" => {
                    command = "task.status".to_string();
                    let mut owner: Option<String> = None;
                    let mut i = 2;
                    while i < args.len() {
                        match args[i].as_str() {
                            "--owner" => owner = Some(take_val(&args, &mut i, "--owner")),
                            other => fail_cli("INVALID_ARGS", &format!("Unknown argument: {other}")),
                        }
                        i += 1;
                    }
                    if let Some(o) = owner {
                        cmd_args.insert("owner_id".to_string(), JsonValue::String(o));
                    }
                }
                "start" => {
                    command = "task.start".to_string();
                    let mut target = "only_chat_qa".to_string();
                    let mut owner: Option<String> = None;
                    let mut outputs: i64 = 0;
                    let mut profile = "private".to_string();
                    let mut launch_opts: Option<JsonValue> = None;
                    let mut confirm = false;
                    let mut i = 2;
                    while i < args.len() {
                        match args[i].as_str() {
                            "--target" => {
                                target = take_val(&args, &mut i, "--target");
                                if !TARGET_CHOICES.contains(&target.as_str()) {
                                    fail_cli(
                                        "INVALID_ARGS",
                                        &format!("Unsupported --target: {target}"),
                                    );
                                }
                            }
                            "--owner" => owner = Some(take_val(&args, &mut i, "--owner")),
                            "--outputs" => {
                                let s = take_val(&args, &mut i, "--outputs");
                                outputs = s.parse::<i64>().unwrap_or_else(|_| {
                                    fail_cli("INVALID_ARGS", "Invalid --outputs")
                                });
                            }
                            "--profile" => profile = take_val(&args, &mut i, "--profile"),
                            "--launch-options-json" => {
                                let raw = take_val(&args, &mut i, "--launch-options-json");
                                launch_opts = Some(parse_json_obj_arg(&raw, "--launch-options-json"));
                            }
                            "--confirm" => confirm = true,
                            other => fail_cli("INVALID_ARGS", &format!("Unknown argument: {other}")),
                        }
                        i += 1;
                    }
                    if !confirm {
                        fail_cli("INVALID_ARGS", "--confirm is required");
                    }
                    cmd_args.insert("confirmed".to_string(), JsonValue::Bool(confirm));
                    cmd_args.insert("output_count".to_string(), JsonValue::Int(outputs));
                    cmd_args.insert("profile".to_string(), JsonValue::String(profile));
                    if target != "only_chat_qa" {
                        cmd_args.insert("target_app_id".to_string(), JsonValue::String(target));
                    }
                    if let Some(lo) = launch_opts {
                        cmd_args.insert("launch_options".to_string(), lo);
                    }
                    if let Some(o) = owner {
                        cmd_args.insert("owner_id".to_string(), JsonValue::String(o));
                    }
                }
                "observe" => {
                    command = "task.observe".to_string();
                    let mut session = None;
                    let mut owner: Option<String> = None;
                    let mut options: Option<JsonValue> = None;
                    let mut i = 2;
                    while i < args.len() {
                        match args[i].as_str() {
                            "--session" => session = Some(take_val(&args, &mut i, "--session")),
                            "--owner" => owner = Some(take_val(&args, &mut i, "--owner")),
                            "--options-json" => {
                                let raw = take_val(&args, &mut i, "--options-json");
                                options = Some(parse_json_obj_arg(&raw, "--options-json"));
                            }
                            other => fail_cli("INVALID_ARGS", &format!("Unknown argument: {other}")),
                        }
                        i += 1;
                    }
                    cmd_args.insert(
                        "session_id".to_string(),
                        JsonValue::String(session.unwrap_or_else(|| {
                            fail_cli("INVALID_ARGS", "--session is required")
                        })),
                    );
                    if let Some(opt) = options {
                        cmd_args.insert("options".to_string(), opt);
                    }
                    if let Some(o) = owner {
                        cmd_args.insert("owner_id".to_string(), JsonValue::String(o));
                    }
                }
                "act" => {
                    command = "task.act".to_string();
                    let mut session = None;
                    let mut action = None;
                    let mut owner: Option<String> = None;
                    let mut params: Option<JsonValue> = None;
                    let mut params_stdin = false;
                    let mut i = 2;
                    while i < args.len() {
                        match args[i].as_str() {
                            "--session" => session = Some(take_val(&args, &mut i, "--session")),
                            "--action" => action = Some(take_val(&args, &mut i, "--action")),
                            "--owner" => owner = Some(take_val(&args, &mut i, "--owner")),
                            "--params-json" => {
                                let raw = take_val(&args, &mut i, "--params-json");
                                params = Some(parse_json_obj_arg(&raw, "--params-json"));
                            }
                            "--params-stdin" => params_stdin = true,
                            other => fail_cli("INVALID_ARGS", &format!("Unknown argument: {other}")),
                        }
                        i += 1;
                    }
                    if params_stdin {
                        let mut buf = String::new();
                        io::stdin().read_to_string(&mut buf).unwrap_or_else(|e| {
                            fail_cli("STDIN_ERROR", &format!("Failed reading stdin: {e}"))
                        });
                        if !buf.trim().is_empty() {
                            params = Some(parse_json_obj_arg(buf.trim(), "stdin params"));
                        }
                    }
                    cmd_args.insert(
                        "session_id".to_string(),
                        JsonValue::String(session.unwrap_or_else(|| {
                            fail_cli("INVALID_ARGS", "--session is required")
                        })),
                    );
                    cmd_args.insert(
                        "action_id".to_string(),
                        JsonValue::String(action.unwrap_or_else(|| {
                            fail_cli("INVALID_ARGS", "--action is required")
                        })),
                    );
                    if let Some(p) = params {
                        cmd_args.insert("params".to_string(), p);
                    }
                    if let Some(o) = owner {
                        cmd_args.insert("owner_id".to_string(), JsonValue::String(o));
                    }
                }
                "stop" => {
                    command = "task.stop".to_string();
                    let mut session = None;
                    let mut owner: Option<String> = None;
                    let mut i = 2;
                    while i < args.len() {
                        match args[i].as_str() {
                            "--session" => session = Some(take_val(&args, &mut i, "--session")),
                            "--owner" => owner = Some(take_val(&args, &mut i, "--owner")),
                            other => fail_cli("INVALID_ARGS", &format!("Unknown argument: {other}")),
                        }
                        i += 1;
                    }
                    cmd_args.insert(
                        "session_id".to_string(),
                        JsonValue::String(session.unwrap_or_else(|| {
                            fail_cli("INVALID_ARGS", "--session is required")
                        })),
                    );
                    if let Some(o) = owner {
                        cmd_args.insert("owner_id".to_string(), JsonValue::String(o));
                    }
                }
                other => fail_cli("INVALID_ARGS", &format!("Unknown task subcommand: {other}")),
            }
        }
        other => fail_cli("INVALID_ARGS", &format!("Unknown command: {other}")),
    }

    match send_request(&command, cmd_args) {
        Ok(resp) => {
            println!("{}", to_json_pretty(&resp, true));
            let ok = resp.get("ok").and_then(|v| v.as_bool()).unwrap_or(false);
            std::process::exit(if ok { 0 } else { 1 });
        }
        Err((code, msg)) => {
            let mut m = BTreeMap::new();
            m.insert("ok".to_string(), JsonValue::Bool(false));
            m.insert("error_code".to_string(), JsonValue::String(code));
            m.insert("message".to_string(), JsonValue::String(msg));
            eprintln!("{}", to_json_compact(&JsonValue::Object(m), true));
            std::process::exit(1);
        }
    }
}
