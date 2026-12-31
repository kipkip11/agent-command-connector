#!/usr/bin/env python3
"""Cross-OS (macOS, Windows, Ubuntu/Linux) installer & configurator for Freefall
inside HQ AI Studio.

- Clones/updates https://github.com/walidboulanouar/freefall.git into Studio Vault.
- Installs Freefall into an isolated Python 3.11+ venv (~/.agent-command/tools/freefall/.venv).
- Generates zero-secret runtime launchers (macOS/Linux: ~/.local/bin/freefall;
  Windows: ~/.agent-command/bin/freefall_launcher.py + freefall.cmd).
- Writes ~/.config/freefall/config.toml (dry_run=true, decider="local", no secrets on disk).
- Syncs Freefall MCP (stdio) across HQ Agent, Hermes, Antigravity (+ profiles), and Harness.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import stat
import subprocess
import sys
from pathlib import Path

FREEFALL_REPO_URL = "https://github.com/walidboulanouar/freefall.git"
HOME = Path.home()
STATE_DIR = HOME / ".agent-command"
REPO_DIR = STATE_DIR / "studio_vault" / "repos" / "freefall"
TOOL_DIR = STATE_DIR / "tools" / "freefall"
VENV_DIR = TOOL_DIR / ".venv"
BIN_DIR = STATE_DIR / "bin"
IS_WIN = os.name == "nt"


def _venv_python() -> Path:
    return VENV_DIR / ("Scripts/python.exe" if IS_WIN else "bin/python")


def _venv_pip() -> Path:
    return VENV_DIR / ("Scripts/pip.exe" if IS_WIN else "bin/pip")


def _find_python311() -> str | None:
    candidates: list[str] = []
    if sys.version_info >= (3, 11):
        candidates.append(sys.executable)
    for name in ("python3.12", "python3.11", "python3", "python"):
        p = shutil.which(name)
        if p and p not in candidates:
            candidates.append(p)
    for cand in candidates:
        try:
            r = subprocess.run(
                [cand, "-c", "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"],
                capture_output=True,
                timeout=10,
            )
            if r.returncode == 0:
                return cand
        except Exception:
            continue
    return None


def _ensure_repo() -> None:
    REPO_DIR.parent.mkdir(parents=True, exist_ok=True)
    if (REPO_DIR / "pyproject.toml").is_file():
        print(f"[freefall] Repo already present at {REPO_DIR}")
        return
    git_bin = shutil.which("git")
    if not git_bin:
        raise RuntimeError("git not found in PATH; cannot clone Freefall repository.")
    print(f"[freefall] Cloning {FREEFALL_REPO_URL} -> {REPO_DIR} ...")
    subprocess.run(
        [git_bin, "clone", "--depth", "1", FREEFALL_REPO_URL, str(REPO_DIR)],
        check=True,
    )


def _ensure_venv(py311: str) -> None:
    TOOL_DIR.mkdir(parents=True, exist_ok=True)
    vpy = _venv_python()
    if not vpy.is_file():
        print(f"[freefall] Creating isolated venv with {py311} ...")
        subprocess.run([py311, "-m", "venv", str(VENV_DIR)], check=True)
    vpip = _venv_pip()
    print("[freefall] Installing Freefall runtime dependencies ...")
    subprocess.run([str(vpy), "-m", "pip", "install", "--upgrade", "pip", "setuptools", "-q"], check=False)
    subprocess.run([str(vpip), "install", "-e", str(REPO_DIR), "-q"], check=True)


def _launcher_code(shebang: str) -> str:
    return (
        f"{shebang}\n"
        '"""HQ AI Studio cross-OS launcher for Freefall CLI & MCP Server.\n\n'
        "- Isolates FREEFALL_PORT (default 8769) from Agent Command Gateway (8765).\n"
        "- Dynamically injects active HQ Studio provider keys from ~/.agent-command/hq_agent.json\n"
        '  at runtime without writing any secrets to Freefall config files."""\n\n'
        "from __future__ import annotations\n"
        "import json, os, sys\n"
        "from pathlib import Path\n\n"
        'HQ_CFG = Path.home() / ".agent-command" / "hq_agent.json"\n\n'
        "def _inject_hq_provider_env() -> None:\n"
        '    os.environ.setdefault("FREEFALL_PORT", "8769")\n'
        "    if not HQ_CFG.is_file():\n"
        "        return\n"
        "    try:\n"
        '        cfg = json.loads(HQ_CFG.read_text(encoding="utf-8"))\n'
        "    except Exception:\n"
        "        return\n"
        "    if not isinstance(cfg, dict):\n"
        "        return\n"
        '    providers = [p for p in (cfg.get("providers") or []) if isinstance(p, dict)]\n'
        '    active_pid = str(cfg.get("active_provider_id") or "").strip()\n'
        '    active = next((p for p in providers if str(p.get("id") or "") == active_pid), None)\n'
        "    if active is None and providers:\n"
        "        active = providers[0]\n"
        "    for prov in providers:\n"
        '        kind = str(prov.get("kind") or "").strip().lower()\n'
        '        key = str(prov.get("api_key") or "").strip()\n'
        '        burl = str(prov.get("base_url") or "").strip().rstrip("/")\n'
        "        if not key:\n"
        "            continue\n"
        '        if kind == "openai" and not os.environ.get("OPENAI_API_KEY"):\n'
        '            os.environ["OPENAI_API_KEY"] = key\n'
        '        elif kind == "anthropic" and not os.environ.get("ANTHROPIC_API_KEY"):\n'
        '            os.environ["ANTHROPIC_API_KEY"] = key\n'
        '        elif kind == "gemini" and not os.environ.get("GEMINI_API_KEY"):\n'
        '            os.environ["GEMINI_API_KEY"] = key\n'
        '        elif "deepseek.com" in burl and not os.environ.get("DEEPSEEK_API_KEY"):\n'
        '            os.environ["DEEPSEEK_API_KEY"] = key\n'
        '        elif "openrouter.ai" in burl and not os.environ.get("OPENROUTER_API_KEY"):\n'
        '            os.environ["OPENROUTER_API_KEY"] = key\n'
        "    if active is not None:\n"
        '        key = str(active.get("api_key") or "").strip()\n'
        '        if key and not os.environ.get("OPENAI_COMPATIBLE_API_KEY"):\n'
        '            os.environ["OPENAI_COMPATIBLE_API_KEY"] = key\n\n'
        'if __name__ == "__main__":\n'
        "    _inject_hq_provider_env()\n"
        "    from freefall.cli import main\n"
        "    sys.exit(main())\n"
    )


def _write_launchers() -> Path:
    vpy = _venv_python()
    if IS_WIN:
        BIN_DIR.mkdir(parents=True, exist_ok=True)
        launcher_py = BIN_DIR / "freefall_launcher.py"
        launcher_py.write_text(_launcher_code("#!/usr/bin/env python3"), encoding="utf-8")
        cmd_file = BIN_DIR / "freefall.cmd"
        cmd_file.write_text(
            f'@echo off\r\n"{vpy}" "{launcher_py}" %*\r\n',
            encoding="utf-8",
        )
        print(f"[freefall] Wrote Windows launchers: {launcher_py} & {cmd_file}")
        return launcher_py
    local_bin = HOME / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    target = local_bin / "freefall"
    if target.is_symlink():
        target.unlink()
    target.write_text(_launcher_code(f"#!{vpy}"), encoding="utf-8")
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"[freefall] Wrote POSIX launcher: {target}")
    return target


def _write_default_config() -> None:
    cfg_path = HOME / ".config" / "freefall" / "config.toml"
    if cfg_path.is_file():
        return
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    base_url = "http://127.0.0.1:1234/v1"
    model = "AI"
    hq_cfg_path = STATE_DIR / "hq_agent.json"
    if hq_cfg_path.is_file():
        try:
            doc = json.loads(hq_cfg_path.read_text(encoding="utf-8"))
            provs = [p for p in (doc.get("providers") or []) if isinstance(p, dict)]
            active_id = str(doc.get("active_provider_id") or "")
            active = next((p for p in provs if str(p.get("id") or "") == active_id), provs[0] if provs else None)
            if active:
                b = str(active.get("base_url") or "").strip().rstrip("/")
                m = str(active.get("default_model") or "").strip()
                if b:
                    base_url = b
                if m:
                    model = m
        except Exception:
            pass
    cfg_path.write_text(
        "# Managed by HQ AI Studio (no API keys stored on disk; injected at runtime)\n"
        f'provider = "openai-compatible:{model}"\n'
        'decider = "local"\n'
        "dry_run = true\n\n"
        "[base_urls]\n"
        f'openai-compatible = "{base_url}"\n'
        'lmstudio = "http://127.0.0.1:1234/v1"\n',
        encoding="utf-8",
    )
    print(f"[freefall] Wrote default config: {cfg_path}")


def _sync_mcp() -> None:
    gw_candidates = [
        STATE_DIR / "runtime" / "gateway",
        Path(__file__).resolve().parent.parent / "gateway",
    ]
    for gwd in gw_candidates:
        if (gwd / "agent_gateway" / "studio_ops.py").is_file():
            sys.path.insert(0, str(gwd))
            break
    try:
        from agent_gateway.studio_ops import StudioOpsHub

        ops = StudioOpsHub(STATE_DIR)
        res = ops.sync_freefall_mcp_to_all_agents()
        print("[freefall] MCP sync result:", json.dumps(res, ensure_ascii=False))
    except Exception as exc:
        print(f"[freefall] WARN: MCP sync skipped ({exc})")


def main() -> int:
    print(f"=== HQ AI Studio Freefall Setup ({platform.system()} {platform.machine()}) ===")
    py311 = _find_python311()
    if not py311:
        print("[freefall] SKIP: Python 3.11+ is required for Freefall.", file=sys.stderr)
        return 0
    _ensure_repo()
    _ensure_venv(py311)
    _write_launchers()
    _write_default_config()
    _sync_mcp()
    print("[freefall] Setup complete!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
