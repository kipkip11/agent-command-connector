from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
import socket
import sys
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

ApprovalMode = Literal["auto", "auto_safe", "manual"]

_DESTRUCTIVE_CMD_RE = re.compile(
    r"(?:rm\s+-[a-z]*r[a-z]*f[a-z]*\s+(?:/|~|\$HOME|\*)(?:\s|$|;|&&|\|)|"
    r"rm\s+-[a-z]*f[a-z]*r[a-z]*\s+(?:/|~|\$HOME|\*)(?:\s|$|;|&&|\|)|"
    r"\bmkfs(?:\.[a-z0-9]+)?\b|"
    r"\bdd\s+if=.*\bof=/dev/|"
    r"\bformat\s+[a-z]:|"
    r"\bdiskpart\b|"
    r"\b(?:rd|rmdir)\s+/s\s+/q\s+[a-z]:\\|"
    r"\bdel\s+/f\s+/s\s+/q\s+[a-z]:\\|"
    r"\b(?:shutdown|reboot|halt|poweroff)\b)",
    re.IGNORECASE,
)


def is_destructive_command(command: str, title: str = "") -> bool:
    text = f"{title} {command}".strip()
    if not text:
        return False
    return bool(_DESTRUCTIVE_CMD_RE.search(text))


def normalize_approval_mode(raw: str | None, default: ApprovalMode = "auto") -> ApprovalMode:
    val = (raw or "").strip().lower()
    if val in ("auto", "auto_safe", "manual"):
        return val  # type: ignore[return-value]
    return default


def load_gateway_settings(state_dir: Path) -> dict[str, str]:
    path = state_dir / "settings.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if v is not None}
    except Exception:
        pass
    return {}


def save_gateway_settings(state_dir: Path, updates: dict[str, str]) -> dict[str, str]:
    state_dir.mkdir(parents=True, exist_ok=True)
    current = load_gateway_settings(state_dir)
    current.update({k: str(v) for k, v in updates.items()})
    path = state_dir / "settings.json"
    path.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return current


def load_machine_name_aliases(state_dir: Path) -> dict[str, str]:
    path = state_dir / "machine_names.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                str(k).strip(): str(v).strip()
                for k, v in data.items()
                if str(k).strip() and v is not None and str(v).strip()
            }
    except Exception:
        pass
    return {}


def save_machine_name_alias(state_dir: Path, machine_id: str, name: str) -> dict[str, str]:
    mid = machine_id.strip()
    if not mid:
        return load_machine_name_aliases(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    current = load_machine_name_aliases(state_dir)
    cleaned = name.strip()[:80]
    if cleaned:
        current[mid] = cleaned
    else:
        current.pop(mid, None)
    path = state_dir / "machine_names.json"
    path.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return current


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        line = raw_line.lstrip("\ufeff").strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.lstrip("\ufeff").strip()
        val = val.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def ensure_gateway_token(state_dir: Path) -> str:
    env_token = os.environ.get("GATEWAY_API_TOKEN", "").strip()
    if env_token:
        return env_token

    state_dir.mkdir(parents=True, exist_ok=True)
    env_file = state_dir / "gateway.env"
    parsed = _parse_env_file(env_file)
    if parsed.get("GATEWAY_API_TOKEN"):
        return parsed["GATEWAY_API_TOKEN"]

    token = secrets.token_urlsafe(32)
    existing = env_file.read_text(encoding="utf-8-sig", errors="ignore") if env_file.exists() else ""
    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    env_file.write_text(f"{existing}{prefix}GATEWAY_API_TOKEN={token}\n", encoding="utf-8")
    with suppress(OSError):
        os.chmod(env_file, 0o600)
    return token


def _slugify_machine_id(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    return slug[:28] or "host"


def ensure_relay_machine_id(state_dir: Path, explicit: str = "") -> str:
    """Returns a stable machine_id for relay registration, persisting once in gateway.env."""
    cleaned = _slugify_machine_id(explicit) if explicit.strip() else ""
    if cleaned:
        return cleaned

    env_file = state_dir / "gateway.env"
    parsed = _parse_env_file(env_file)
    if parsed.get("RELAY_MACHINE_ID"):
        return _slugify_machine_id(parsed["RELAY_MACHINE_ID"])

    generated = f"{_slugify_machine_id(socket.gethostname())[:23].rstrip('-') or 'host'}-{secrets.token_hex(2)}"
    state_dir.mkdir(parents=True, exist_ok=True)
    existing = env_file.read_text(encoding="utf-8-sig", errors="ignore") if env_file.exists() else ""
    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    env_file.write_text(f"{existing}{prefix}RELAY_MACHINE_ID={generated}\n", encoding="utf-8")
    with suppress(OSError):
        os.chmod(env_file, 0o600)
    return generated


def detect_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def _find_agy_binary(explicit: str) -> str:
    if explicit:
        p = Path(explicit).expanduser()
        if p.exists():
            return str(p)
        resolved = shutil.which(explicit)
        if resolved:
            return resolved

    # Prefer the official Antigravity CLI location (`~/.gemini/bin/agy`) over older copies.
    candidates = [
        Path.home() / ".gemini" / "bin" / ("agy.exe" if sys.platform == "win32" else "agy"),
        Path.home() / ".gemini" / "bin" / ("agy.cmd" if sys.platform == "win32" else "agy"),
        Path.home() / ".local" / "bin" / ("agy.exe" if sys.platform == "win32" else "agy"),
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/local/bin/agy"),
        Path("/Applications/Antigravity.app/Contents/Resources/app/bin/agy"),
    ]
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        app_data = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
        program_files = Path(os.environ.get("ProgramFiles", "C:/Program Files"))
        candidates.extend([
            local_app / "Programs" / "Antigravity IDE" / "agy.exe",
            local_app / "Programs" / "Antigravity" / "agy.exe",
            local_app / "Programs" / "Antigravity IDE" / "resources" / "app" / "bin" / "agy.cmd",
            local_app / "Programs" / "Antigravity" / "resources" / "app" / "bin" / "agy.cmd",
            program_files / "Antigravity IDE" / "resources" / "app" / "bin" / "agy.cmd",
            program_files / "Antigravity" / "resources" / "app" / "bin" / "agy.cmd",
            app_data / "npm" / "agy.cmd",
            Path.home() / ".local" / "bin" / "agy.exe",
        ])

    for cand in candidates:
        if cand.exists():
            return str(cand)

    found = shutil.which("agy")
    if found:
        return found
    return ""


def _resolve_default_hermes_home() -> Path:
    explicit = os.environ.get("HERMES_HOME", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    home = Path.home()
    dot_hermes = home / ".hermes"
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        win_hermes = local_app / "hermes"
        if (win_hermes / "config.yaml").is_file() or (win_hermes / "hermes-agent").is_dir():
            if not (dot_hermes / "config.yaml").is_file():
                return win_hermes
    return dot_hermes


def _find_hermes_runtime_python(hermes_home: Path) -> tuple[list[str], dict[str, str]]:
    """Resolve Hermes's real embedded CPython runtime directly so broken uv trampolines/junctions never crash."""
    candidates_homes = [hermes_home]
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        win_h = local_app / "hermes"
        if win_h not in candidates_homes:
            candidates_homes.append(win_h)

    for base in candidates_homes:
        agent_dir = base / "hermes-agent"
        venv_dir = agent_dir / "venv"
        if not agent_dir.is_dir():
            continue
        site_pkgs = (
            venv_dir / "Lib" / "site-packages"
            if sys.platform == "win32"
            else next((venv_dir / "lib").glob("python*/site-packages"), None)
            if (venv_dir / "lib").is_dir()
            else None
        )
        rt_root = agent_dir / ".hermes-runtime" / "python"
        py_exe: Path | None = None
        if rt_root.is_dir():
            # Prefer real versioned cpython-* folders over potentially broken NTFS junctions
            py_name = "python.exe" if sys.platform == "win32" else "bin/python3"
            dirs = sorted(
                (d for d in rt_root.iterdir() if d.is_dir() and not d.is_symlink()),
                key=lambda p: p.name,
                reverse=True,
            )
            for d in dirs:
                cand = d / py_name
                if cand.is_file():
                    py_exe = cand
                    break
        if py_exe is not None and (agent_dir / "acp_adapter").is_dir():
            py_paths = [str(agent_dir)]
            if site_pkgs and site_pkgs.is_dir():
                py_paths.insert(0, str(site_pkgs))
            env = {
                "HERMES_HOME": str(base),
                "VIRTUAL_ENV": str(venv_dir),
                "PYTHONPATH": os.pathsep.join(py_paths),
                "PYTHONUNBUFFERED": "1",
            }
            return [str(py_exe), "-m", "acp_adapter.entry"], env
    return [], {}


def _find_hermes_acp_cmd_and_env(
    explicit_bin: str = "",
    hermes_home: Path | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Finds the official `hermes-acp` headless ACP stdio entrypoint (immune to broken uv trampolines on Windows)."""
    home = Path.home()
    h_home = (hermes_home or _resolve_default_hermes_home()).expanduser()
    base_env = {"HERMES_HOME": str(h_home), "PYTHONUNBUFFERED": "1"}

    if explicit_bin:
        p = Path(explicit_bin).expanduser()
        if p.is_file():
            if "acp" in p.stem.lower():
                return [str(p)], base_env
            return [str(p), "acp"], base_env
        resolved = shutil.which(explicit_bin)
        if resolved:
            return ([resolved] if "acp" in Path(resolved).stem.lower() else [resolved, "acp"]), base_env

    # On Windows (and whenever embedded .hermes-runtime CPython is present), invoke `python -m acp_adapter.entry`
    # directly so broken uv trampoline shims / stale NTFS junctions never cause os error 2 crashes.
    rt_cmd, rt_env = _find_hermes_runtime_python(h_home)
    if rt_cmd:
        return rt_cmd, rt_env

    acp_names = ("hermes-acp.exe", "hermes-acp.cmd", "hermes-acp") if sys.platform == "win32" else ("hermes-acp",)
    candidates: list[Path] = []
    for name in acp_names:
        candidates.extend([
            h_home / "hermes-agent" / ".hermes" / "bin" / name,
            h_home / ".hermes" / "bin" / name,
            h_home / "venv" / ("Scripts" if sys.platform == "win32" else "bin") / name,
            home / ".local" / "bin" / name,
        ])
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        app_data = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        candidates.extend([
            local_app / "hermes" / "bin" / "hermes-acp.exe",
            local_app / "Programs" / "Hermes" / "hermes-acp.exe",
            app_data / "npm" / "hermes-acp.cmd",
        ])
    else:
        candidates.extend([
            Path("/opt/homebrew/bin/hermes-acp"),
            Path("/usr/local/bin/hermes-acp"),
        ])

    for cand in candidates:
        if cand.is_file():
            return [str(cand)], base_env

    found_acp = shutil.which("hermes-acp")
    if found_acp:
        return [found_acp], base_env

    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        win_hermes = local_app / "hermes" / "bin" / "hermes.exe"
        if win_hermes.is_file():
            return [str(win_hermes), "acp"], base_env
    found_h = shutil.which("hermes")
    if found_h:
        return [found_h, "acp"], base_env
    return [], {}


def _find_hermes_acp_cmd(explicit_bin: str = "", hermes_home: Path | None = None) -> list[str]:
    cmd, _ = _find_hermes_acp_cmd_and_env(explicit_bin=explicit_bin, hermes_home=hermes_home)
    return cmd


def _find_harness_cmd(explicit_bin: str, explicit_entry: str) -> list[str]:
    home = Path.home()
    entry_candidates: list[Path | None] = [
        Path(explicit_entry).expanduser() if explicit_entry else None,
        home / "Development" / "deepseek-harness" / "apps" / "cli" / "lib" / "bin.js",
        home / "Projects" / "deepseek-harness" / "apps" / "cli" / "lib" / "bin.js",
        home / "Documents" / "deepseek-harness" / "apps" / "cli" / "lib" / "bin.js",
        home / "deepseek-harness" / "apps" / "cli" / "lib" / "bin.js",
    ]
    if sys.platform == "win32":
        app_data = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        entry_candidates.extend([
            app_data / "npm" / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js",
            local_app / "Programs" / "DeepSeek Harness" / "resources" / "runtime" / "cli" / "lib" / "bin.js",
            local_app / "Programs" / "DeepSeek Harness" / "resources" / "runtime" / "cli" / "dist" / "bin.js",
            local_app / "Programs" / "DeepSeek Harness" / "resources" / "app.asar.unpacked" / "dsh" / "lib" / "bin.js",
        ])
    elif sys.platform == "darwin":
        entry_candidates.extend([
            Path("/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/lib/bin.js"),
            Path("/Applications/DeepSeek Harness.app/Contents/Resources/app.asar.unpacked/dsh/lib/bin.js"),
        ])

    node_bin = explicit_bin or shutil.which("node") or "node"
    resolved_node = shutil.which(node_bin) or (node_bin if Path(node_bin).is_file() else "")
    if not resolved_node and sys.platform == "win32":
        for win_node in (
            Path("C:/Program Files/nodejs/node.exe"),
            Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local"))) / "Programs" / "DeepSeek Harness" / "resources" / "runtime" / "node.exe",
        ):
            if win_node.is_file():
                resolved_node = str(win_node)
                break

    if resolved_node:
        for cand in entry_candidates:
            if cand and cand.is_file():
                return [resolved_node, str(cand), "--profile", "acp"]

    dsh_bin = shutil.which("dsh")
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        app_data = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        # Check official Windows DeepSeek Harness desktop app bundled CLI first, then npm/local installs
        win_candidates = [
            local_app / "Programs" / "DeepSeek Harness" / "resources" / "runtime" / "cli" / "bin" / "dsh.exe",
            local_app / "Programs" / "DeepSeek Harness" / "resources" / "runtime" / "cli" / "bin" / "dsh.cmd",
            home / ".dsh" / "bin" / "dsh.exe",
            home / ".local" / "bin" / "dsh.exe",
            app_data / "npm" / "dsh.cmd",
            home / "Downloads" / "dsh-latest-windows-x64.exe",
        ]
        if not dsh_bin or dsh_bin.lower().endswith(".ps1"):
            dsh_bin = ""
            for win_dsh in win_candidates:
                if win_dsh.is_file():
                    dsh_bin = str(win_dsh)
                    break
    elif sys.platform == "darwin" and not dsh_bin:
        mac_dsh = Path("/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh")
        if mac_dsh.is_file():
            dsh_bin = str(mac_dsh)

    if dsh_bin:
        return [dsh_bin, "--profile", "acp"]
    return []


def _find_hq_agent_cmd(explicit_bin: str = "", state_dir: Path | None = None) -> list[str]:
    """Auto-discovers the pure-Rust `hq-agent` binary across macOS, Windows, and Ubuntu/Linux."""
    if sys.platform == "win32":
        exe_names: tuple[str, ...] = ("hq-agent.exe", "hq-agent-windows-x64.exe", "hq-agent")
    elif sys.platform == "darwin":
        exe_names = ("hq-agent", "hq-agent-macos-arm64")
    else:
        exe_names = ("hq-agent", "hq-agent-linux-x64")
    if explicit_bin:
        p = Path(explicit_bin).expanduser()
        if p.is_file():
            return [str(p), "--acp"]
        resolved = shutil.which(explicit_bin)
        if resolved:
            return [resolved, "--acp"]

    home = Path.home()
    st_dir = (state_dir or (home / ".agent-command")).expanduser()
    pkg_dir = Path(__file__).resolve().parent.parent.parent  # .../gateway
    candidates: list[Path] = []
    for name in exe_names:
        candidates.extend([
            st_dir / "bin" / name,
            home / ".agent-command" / "bin" / name,
            pkg_dir / "bin" / name,
            pkg_dir.parent / "bin" / name,
            home / ".local" / "bin" / name,
            home / ".cargo" / "bin" / name,
            home / "Development" / "hq_agent" / "target" / "release" / name,
        ])
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        program_files = Path(os.environ.get("ProgramFiles", "C:/Program Files"))
        candidates.extend([
            local_app / "Programs" / "HQ Node Link" / "runtime_payload" / "bin" / "hq-agent.exe",
            program_files / "HQ Node Link" / "runtime_payload" / "bin" / "hq-agent.exe",
        ])
    elif sys.platform == "darwin":
        candidates.extend([
            Path("/Applications/HQ Node Link.app/Contents/Resources/runtime_payload/bin/hq-agent"),
            Path("/opt/homebrew/bin/hq-agent"),
            Path("/usr/local/bin/hq-agent"),
        ])
    else:
        candidates.extend([
            Path("/usr/local/bin/hq-agent"),
            Path("/opt/hq-node-link/runtime_payload/bin/hq-agent"),
        ])

    for cand in candidates:
        if cand.is_file():
            return [str(cand), "--acp"]

    found = shutil.which("hq-agent")
    if found:
        return [found, "--acp"]
    return []


def _default_workspace_roots() -> list[Path]:
    home = Path.home()
    candidates = [
        home / "Development",
        home / "Projects",
        home / "projects",
        home / ".gemini" / "antigravity" / "scratch",
    ]
    if sys.platform == "win32":
        # On Windows, users frequently open IDE projects in Desktop, Documents, Downloads, AgentBuilds, or C:\Projects.
        # Include them alongside Path.home() so remote prompts/git checks never fail with 403 outside scratch.
        candidates.extend([
            home / "AgentBuilds",
            home / "Desktop",
            home / "Documents",
            home / "Downloads",
            Path("C:/Projects"),
            home,
        ])
    existing: list[Path] = []
    seen: set[Path] = set()
    for p in candidates:
        if p.exists() and p.is_dir():
            resolved = p.resolve()
            if resolved not in seen:
                seen.add(resolved)
                existing.append(resolved)
    if existing:
        return existing
    return [home.resolve()]


def _find_muse_cmd(explicit_bin: str = "", explicit_cmd: str = "") -> list[str]:
    """Auto-discovers Muse AI CLI / ACP command."""
    cmd_str = explicit_cmd.strip() or os.environ.get("MUSE_ACP_CMD", "").strip()
    if cmd_str:
        try:
            parts = shlex.split(cmd_str)
            if parts:
                return parts
        except ValueError:
            pass

    bin_str = explicit_bin.strip() or os.environ.get("MUSE_BIN", "").strip()
    if bin_str:
        p = Path(bin_str).expanduser()
        if p.is_file():
            return [str(p)] if p.name.endswith("-acp") else [str(p), "acp"]
        resolved = shutil.which(bin_str)
        if resolved:
            return [resolved] if Path(resolved).name.endswith("-acp") else [resolved, "acp"]

    for candidate in ("muse-acp", "muse-ai", "museai", "muse"):
        resolved = shutil.which(candidate)
        if resolved:
            return [resolved] if candidate == "muse-acp" else [resolved, "acp"]

    home = Path.home()
    for p in (
        home / ".local" / "bin" / "muse-acp",
        home / ".local" / "bin" / "muse",
        home / ".muse" / "bin" / "muse",
        Path("/opt/homebrew/bin/muse"),
        Path("/usr/local/bin/muse"),
    ):
        if p.is_file():
            return [str(p)] if p.name == "muse-acp" else [str(p), "acp"]
    return []


@dataclass
class GatewayConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    api_token: str = ""
    state_dir: Path = field(default_factory=lambda: Path.home() / ".agent-command")
    workspace_roots: list[Path] = field(default_factory=list)
    hermes_base_url: str = "http://127.0.0.1:8642"
    hermes_api_key: str = ""
    hermes_home: Path = field(default_factory=lambda: Path.home() / ".hermes")
    antigravity_home: Path = field(default_factory=lambda: Path.home() / ".gemini" / "antigravity")
    dsh_home: Path = field(default_factory=lambda: Path.home() / ".dsh")
    agy_bin: str = ""
    harness_cmd: list[str] = field(default_factory=list)
    hermes_acp_cmd: list[str] = field(default_factory=list)
    hermes_acp_env: dict[str, str] = field(default_factory=dict)
    hq_agent_cmd: list[str] = field(default_factory=list)
    muse_cmd: list[str] = field(default_factory=list)
    public_tunnel_url: str = ""
    relay_hub_url: str = ""
    relay_hub_token: str = ""
    relay_machine_id: str = ""
    relay_machine_name: str = ""
    host_display_name: str = ""
    approval_mode: ApprovalMode = "auto"

    def should_auto_approve(self, command: str = "", title: str = "") -> bool:
        if self.approval_mode == "auto":
            return True
        if self.approval_mode == "auto_safe":
            return not is_destructive_command(command, title)
        return False

    def set_approval_mode(self, mode: str) -> ApprovalMode:
        normalized = normalize_approval_mode(mode, default=self.approval_mode)
        self.approval_mode = normalized
        save_gateway_settings(self.state_dir, {"approval_mode": normalized})
        return normalized

    def set_host_display_name(self, name: str) -> str:
        cleaned = name.strip()[:80]
        self.host_display_name = cleaned
        save_gateway_settings(self.state_dir, {"host_display_name": cleaned})
        return cleaned

    @classmethod
    def from_env(cls) -> "GatewayConfig":
        state_dir = Path(os.environ.get("AGENT_COMMAND_STATE_DIR", str(Path.home() / ".agent-command"))).expanduser()
        state_env = _parse_env_file(state_dir / "gateway.env")
        hermes_home = _resolve_default_hermes_home()
        antigravity_home = Path(
            os.environ.get("ANTIGRAVITY_HOME", str(Path.home() / ".gemini" / "antigravity"))
        ).expanduser()
        dsh_home = Path(os.environ.get("DSH_HOME", str(Path.home() / ".dsh"))).expanduser()
        hermes_env = _parse_env_file(hermes_home / ".env")

        def pick(key: str, default: str = "") -> str:
            return os.environ.get(key) or state_env.get(key) or default

        roots_raw = pick("WORKSPACE_ROOTS", "")
        if roots_raw:
            workspace_roots = [
                Path(item.strip()).expanduser().resolve()
                for item in roots_raw.split(",")
                if item.strip()
            ]
        else:
            workspace_roots = _default_workspace_roots()

        hermes_port = hermes_env.get("API_SERVER_PORT", "8642")
        hermes_base_url = pick("HERMES_BASE_URL", f"http://127.0.0.1:{hermes_port}").rstrip("/")
        hermes_api_key = pick("HERMES_API_KEY", hermes_env.get("API_SERVER_KEY", ""))

        agy_bin = _find_agy_binary(pick("AGY_BIN", ""))
        harness_cmd = _find_harness_cmd(pick("HARNESS_BIN", ""), pick("HARNESS_ENTRY", ""))
        hermes_acp_cmd, hermes_acp_env = _find_hermes_acp_cmd_and_env(pick("HERMES_ACP_BIN", ""), hermes_home=hermes_home)
        hq_agent_cmd = _find_hq_agent_cmd(pick("HQ_AGENT_BIN", ""), state_dir=state_dir)
        muse_cmd = _find_muse_cmd(pick("MUSE_BIN", ""), pick("MUSE_ACP_CMD", ""))
        api_token = ensure_gateway_token(state_dir)
        relay_hub_url = pick("RELAY_HUB_URL", "").rstrip("/")
        relay_hub_token = pick("RELAY_HUB_TOKEN", api_token)
        relay_machine_id = (
            ensure_relay_machine_id(state_dir, pick("RELAY_MACHINE_ID", ""))
            if relay_hub_url
            else pick("RELAY_MACHINE_ID", "")
        )
        relay_machine_name = pick("RELAY_MACHINE_NAME", socket.gethostname())
        saved_settings = load_gateway_settings(state_dir)
        host_display_name = (
            saved_settings.get("host_display_name") or pick("GATEWAY_HOST_NAME", "")
        ).strip()[:80]
        approval_mode = normalize_approval_mode(
            saved_settings.get("approval_mode") or pick("GATEWAY_APPROVAL_MODE", "auto"),
            default="auto",
        )

        return cls(
            host=pick("GATEWAY_HOST", "127.0.0.1"),
            port=int(pick("GATEWAY_PORT", "8765")),
            api_token=api_token,
            state_dir=state_dir,
            workspace_roots=workspace_roots,
            hermes_base_url=hermes_base_url,
            hermes_api_key=hermes_api_key,
            hermes_home=hermes_home,
            antigravity_home=antigravity_home,
            dsh_home=dsh_home,
            agy_bin=agy_bin,
            harness_cmd=harness_cmd,
            hermes_acp_cmd=hermes_acp_cmd,
            hermes_acp_env=hermes_acp_env,
            hq_agent_cmd=hq_agent_cmd,
            muse_cmd=muse_cmd,
            public_tunnel_url=pick("PUBLIC_TUNNEL_URL", "").rstrip("/"),
            relay_hub_url=relay_hub_url,
            relay_hub_token=relay_hub_token,
            relay_machine_id=relay_machine_id,
            relay_machine_name=relay_machine_name,
            host_display_name=host_display_name,
            approval_mode=approval_mode,
        )

    def resolve_workspace(self, requested_path: str | None) -> Path:
        if not requested_path:
            for root in self.workspace_roots:
                if root.exists():
                    return root
            return Path.home()

        candidate = Path(requested_path).expanduser().resolve()
        if not self.workspace_roots:
            if not candidate.exists():
                raise ValueError(f"Workspace path does not exist: {candidate}")
            return candidate

        for root in self.workspace_roots:
            try:
                candidate.relative_to(root)
                if not candidate.exists():
                    raise ValueError(f"Workspace path does not exist: {candidate}")
                return candidate
            except ValueError:
                continue
        raise PermissionError(f"Workspace path is outside allowed roots: {candidate}")
