# AI Virtual Display Manager for Windows

AI Virtual Display Manager (VDM) is a Windows utility for inspecting display state and managing an already installed MikeTheTech Virtual Display Driver (MTT VDD). It does not install, sign, or redistribute that third-party driver.

## Current project status

This repository is publicly available under the MIT License at https://github.com/delight0517/ai-virtual-display-manager. It is **pre-release software, not a stable release**. Candidate 0.1.104 has passed 562 local tests, Windows app and CLI builds, the bundled hidden self-check, and live Router QA on the development host. It adds bounded private-desktop cleanup verification and truthful profile-removal receipts. Hardware and driver combinations beyond the development machine have not been verified. No stable binary release or broad compatibility guarantee is provided.

The build candidate is VDM 0.1.104 with `manager_cli` 0.1.21. This project currently targets Windows only. Review [COMPATIBILITY.md](COMPATIBILITY.md) for the exact tested environment and known gaps. Third-party component terms for redistributed build outputs are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). VDM is released under the MIT License. See [LICENSE](LICENSE). Bundled third-party components retain their own terms, listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

VDM's task runner currently uses an attested target allowlist, including isolated private-desktop support for **Creative Lab** tools (**Blender 5.2.5 LTS**, **Blender 5.0.1**, and **Adobe Substance 3D Painter**) so Windows AI agents can launch, script (`exec_python`), control UI/viewports, and capture screenshots without affecting your physical display or live user preferences. A virtual monitor or private desktop is a presentation/isolation surface, not a security boundary. The optional MTT VDD driver must be installed separately by the user from its upstream source and Windows/UAC prompts remain user controlled.

## AI Agent Quickstart (Windows — Codex, Antigravity, Claude Code)

VDM ships a cross-platform MCP server at [`mcp/vdm-mcp.py`](mcp/vdm-mcp.py) (`vdm-local`, 14 tools) and an agent skill at [`skills/vdm-creative-lab/SKILL.md`](skills/vdm-creative-lab/SKILL.md).

1. **Start VDM background service** (from release/install directory or source):
   ```powershell
   .\AI Virtual Display Manager.exe
   ```
   Verify pipe readiness with `.\vdmctl.exe task status`.
2. **Register the MCP server** in your agent client (e.g. `%USERPROFILE%\.codex\config.toml`):
   ```toml
   [mcp_servers.vdm_local]
   command = "python"
   args = ["C:\\path\\to\\ai-virtual-display-manager\\mcp\\vdm-mcp.py"]
   tool_timeout_sec = 150.0
   ```
3. **Use Creative Lab targets** (`blender_5_2_5`, `blender_5_0`, `substance_painter`):
   - `vdm_task_start(target="blender_5_2_5", confirmed=True, launch_options={"width": 1440, "height": 900})`
   - `vdm_lab_exec(session_id=..., owner_id=..., code="import bpy; result = bpy.app.version_string")`
   - `vdm_lab_input(session_id=..., owner_id=..., action="click", params={"x": 120, "y": 140})`
   - `vdm_task_observe(session_id=..., owner_id=..., mode="app_native", save_path="C:\\temp\\shot.png")`
   - `vdm_task_stop(session_id=..., owner_id=...)`
   - Optional custom executable overrides: `VDM_BLENDER_5_2_5_PATH`, `VDM_BLENDER_5_0_PATH`, `VDM_SUBSTANCE_PAINTER_PATH`. See [`docs/VDM_CREATIVE_LAB.md`](docs/VDM_CREATIVE_LAB.md) for full details.
## Continuous integration

A Windows GitHub Actions workflow runs the unit suite and builds both the app and operator CLI on pushes and pull requests. The latest main-branch run passed; see [GitHub Actions](https://github.com/delight0517/ai-virtual-display-manager/actions).

## Build from source

Use Windows 11, Python 3.13.13, and PowerShell. From the repository root:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe --version
.\.venv\Scripts\python.exe -m pip install -r requirements-build-lock.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean "packaging\AI Virtual Display Manager.spec"
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean "packaging\vdmctl.spec"
```

GitHub Actions uses this same fully pinned build environment; `requirements-build.txt` remains the concise direct-dependency list.

The application and `vdmctl` are built separately. See [BUILDING.md](BUILDING.md) for output locations and read-only smoke checks. Do not copy a candidate over an active installation.

## Safe use

- Read the live display and physical-monitor status before any output operation.
- Use the app's impact preview and explicit confirmation for display changes.
- Never use a physical display as a fallback for isolated AI QA.
- Keep the external MTT VDD driver separate and follow its upstream installation and licensing terms.
- Do not assume that a private desktop, virtual monitor, or application profile protects credentials or network access from an untrusted application.

## License

VDM source is licensed under the MIT License; see [LICENSE](LICENSE). Third-party components retain their own licenses and notices.
