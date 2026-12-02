---
name: vdm-creative-lab
description: Launch, inspect, script, and visually experiment with Blender 5.2.5 LTS, Blender 5.0.1, and Adobe Substance 3D Painter 12.2.0 inside isolated VDM private desktops via vdm_local MCP tools without touching physical displays or user configs.
---

# VDM Creative Lab Skill

Use this skill whenever the user asks Codex or Antigravity to open, test, automate, script, or visually inspect **Blender (`blender_5_2_5`, `blender_5_0`)** or **Adobe Substance 3D Painter (`substance_painter`)** in an isolated virtual/private desktop lab (`VDM`).

## Targets
- `blender_5_2_5`: Blender 5.2.5 LTS (isolated temp `BLENDER_USER_CONFIG`, OpenPainter + `substance_painter_mode`).
- `blender_5_0`: Blender 5.0.1 (isolated temp `BLENDER_USER_CONFIG`, Ucupaint + `Principled-Baker`).
- `substance_painter`: Adobe Substance 3D Painter 12.2.0 (isolated temp `SUBSTANCE_PAINTER_PLUGINS_PATH`, Qt + Vulkan).

## Standard Workflow
1. **Verify VDM readiness**:
   - Call `vdm_tasks` (or `vdmctl.exe task status`) and confirm `readiness_error: null` and the target app is listed.
2. **Start an isolated lab session**:
   - Call `vdm_task_start(target="<target_app_id>", confirmed=True, owner_id="<unique_owner>", launch_options={"width": 1440, "height": 900})` (use `startup_timeout_seconds: 90` for `substance_painter`; optionally pass `file_path`, `mesh_path`, `clean_profile`).
3. **Script & automate inside the app**:
   - Python API: `vdm_lab_exec(session_id=..., owner_id=..., code="...")` (assign JSON-serializable summary to `result`).
   - UI / viewport input: `vdm_lab_input(session_id=..., owner_id=..., action="<action>", params={...})` (`resize_window`, `click`, `drag`, `scroll`, `key`, `type_text`, `inspect_controls`, `list_windows`, `wait_idle`).
   - (If an older Antigravity session has not refreshed the `vdm_local` MCP schema yet, call `vdm_task_act` with the same `action` and `params`.)
4. **Observe visually**:
   - Call `vdm_task_observe(session_id=..., owner_id=..., mode="app_native", save_path="C:\\...\\shot.png")` and inspect the saved PNG with `read_file`.
5. **Always stop cleanly**:
   - Call `vdm_task_stop(session_id=..., owner_id=...)` and confirm `stop_receipt.stopped == True`, `desktop_removed == True`, and `input_desktop_unchanged == True`.

## Safety Rules
- Never touch physical monitor settings, call `SwitchDesktop`, or send global `SendInput`/`SetCursorPos`.
- Never write directly into live `%APPDATA%\Blender Foundation` or portable `userpref.blend`; VDM copies configs into a per-session temp directory automatically.
- Reference doc: `docs/VDM_CREATIVE_LAB.md`.
