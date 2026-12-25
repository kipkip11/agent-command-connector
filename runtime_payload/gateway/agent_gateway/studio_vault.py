from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ALL_CORE_AGENTS: tuple[str, ...] = ("hq", "hermes", "harness", "antigravity")

REPO_CATEGORIES: tuple[str, ...] = (
    "ui-design",
    "backend-api",
    "ai-agents",
    "scraping-data",
    "mobile-flutter",
    "devops-infra",
    "security-qa",
    "tools-cli",
)

_SECURITY_RULES: list[tuple[re.Pattern[str], str, bool]] = [
    (re.compile(r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(/|~|\$HOME|\*)(\s|$|;|&&|\|)", re.I), "Destructive rm -rf detected", True),
    (re.compile(r"\b(curl|wget)\b[^\n|]{0,180}\|\s*(ba)?sh\b", re.I), "Remote pipe-to-shell (curl|sh)", True),
    (re.compile(r"/dev/tcp/[0-9a-zA-Z.\-]+/\d+", re.I), "Suspicious reverse shell", True),
    (re.compile(r"(sk-[a-zA-Z0-9]{24,}|ghp_[a-zA-Z0-9]{20,})", re.I), "Hardcoded API key/token", False),
]

_CODE_EXTS = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".rs", ".dart", ".go", ".swift", ".kt", ".java",
    ".sh", ".yaml", ".yml", ".json", ".toml", ".md", ".sql", ".css", ".html",
}

_SYMBOL_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?(?:pub\s+)?(?:def|class|fn|struct|enum|trait|interface|function|const\s+\w+\s*=\s*\(|Future<|Widget\s+\w+)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.M,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slugify(raw: str) -> str:
    clean = re.sub(r"[^a-z0-9\-_]+", "-", (raw or "").strip().lower()).strip("-_")
    if not clean or ".." in clean:
        raise ValueError(f"Slug không hợp lệ: '{raw}'")
    return clean[:56]


def _parse_frontmatter(md_text: str) -> tuple[dict[str, str], str]:
    txt = md_text or ""
    if not txt.startswith("---"):
        return {}, txt
    parts = txt.split("---", 2)
    if len(parts) < 3:
        return {}, txt
    meta: dict[str, str] = {}
    for line in parts[1].splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            key = k.strip().lower()
            val = v.strip().strip('"').strip("'")
            if key and val and val != ">":
                meta[key] = val
    return meta, parts[2].strip()


def _audit_text(text: str) -> tuple[str, list[str]]:
    findings: list[str] = []
    high = False
    for rx, msg, is_high in _SECURITY_RULES:
        if rx.search(text or ""):
            high = high or is_high
            findings.append(msg)
    return ("high" if high else ("warning" if findings else "safe")), findings


def _infer_repo_category(name: str, readme: str, files: list[str]) -> str:
    blob = f"{name}\n{readme[:3000]}\n{' '.join(files[:80])}".lower()
    if any(k in blob for k in ("flutter", "pubspec.yaml", "swiftui", "ios", "android", "react-native")):
        return "mobile-flutter"
    if any(k in blob for k in ("scrap", "crawl", "playwright", "puppeteer", "spider", "dataset", "pandas")):
        return "scraping-data"
    if any(k in blob for k in ("agent", "llm", "mcp", "langchain", "langgraph", "rag", "prompt", "skill")):
        return "ai-agents"
    if any(k in blob for k in ("tailwind", "figma", "design system", "ui/ux", "component", "shadcn", "css")):
        return "ui-design"
    if any(k in blob for k in ("security", "audit", "pentest", "owasp", "cve", "fuzz", "pytest")):
        return "security-qa"
    if any(k in blob for k in ("docker", "kubernetes", "terraform", "nginx", "ci/cd", "github actions")):
        return "devops-infra"
    if any(k in blob for k in ("fastapi", "express", "graphql", "postgres", "sqlite", "rest api", "server")):
        return "backend-api"
    return "tools-cli"


class StudioVault:
    """HQ AI Studio Unified Resource Vault (SSOT for Skills, Plugins, Skill->Plugin Compiler & GitHub Repos).

    Zero-duplication projection:
      - Skills: symlinked cleanly into HQ, Hermes, Harness/Claude, and Antigravity skill directories.
      - Plugins: native hot-reload for HQ Agent + unified `/v1/mcp/vault` bridge for Hermes/Harness/Antigravity
        + optional Harness (`cordis`) bundle export.
      - GitHub Repos: shallow-cloned, auto-categorized, 3-tier indexed (`repo_card.md`, AST `repomap.txt`,
        SQLite FTS5), and bound per-agent via lightweight MCP + auto-generated pointer skills so all agents
        can use assigned repos accurately without blowing context limits.
    """

    def __init__(
        self,
        state_dir: Path,
        *,
        agents_skills_dir: Path | None = None,
        hermes_skills_dir: Path | None = None,
        claude_skills_dir: Path | None = None,
    ) -> None:
        self._state_dir = Path(state_dir)
        self.vault_dir = self._state_dir / "studio_vault"
        self.skills_dir = self.vault_dir / "skills"
        self.plugins_dir = self.vault_dir / "plugins"
        self.repos_dir = self.vault_dir / "repos"
        self.agents_dir = self.vault_dir / "agents"
        self._db_path = self.vault_dir / "vault.db"

        home = Path.home()
        self._hq_skills_dir = self._state_dir / "hq_skills"
        self._hq_plugins_dir = self._state_dir / "hq_plugins"
        self._agent_skill_dirs: dict[str, Path] = {
            "hq": self._hq_skills_dir,
            "antigravity": agents_skills_dir or (home / ".agents" / "skills"),
            "hermes": hermes_skills_dir or (home / ".hermes" / "skills"),
            "harness": claude_skills_dir or (home / ".claude" / "skills"),
        }

        for d in (self.skills_dir, self.plugins_dir, self.repos_dir, self.agents_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._schema_ready = False

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        if not self._schema_ready:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_bindings (
                    item_kind TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    mode TEXT NOT NULL DEFAULT 'reference',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (item_kind, item_id, agent_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS repos (
                    slug TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'tools-cli',
                    description TEXT NOT NULL DEFAULT '',
                    local_path TEXT NOT NULL,
                    file_count INTEGER NOT NULL DEFAULT 0,
                    symbol_count INTEGER NOT NULL DEFAULT 0,
                    card_tokens_est INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS repo_files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    repo_slug TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    content TEXT NOT NULL,
                    UNIQUE(repo_slug, rel_path)
                )
                """
            )
            try:
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS repo_files_fts
                    USING fts5(repo_slug, rel_path, content, content='repo_files', content_rowid='id')
                    """
                )
            except sqlite3.OperationalError:
                pass
            conn.commit()
            self._schema_ready = True
        return conn

    # ------------------------------------------------------------------
    # 1. SKILLS (Unified Discovery, Create, Sync Symlinks across 4 Engines)
    # ------------------------------------------------------------------

    def _safe_symlink(self, src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink():
            try:
                if dst.resolve() == src.resolve():
                    return
            except Exception:
                pass
            dst.unlink(missing_ok=True)
        elif dst.exists():
            # Never overwrite an existing non-symlink user directory
            return
        os.symlink(str(src), str(dst))

    def _remove_symlink_only(self, dst: Path) -> None:
        if dst.is_symlink():
            dst.unlink(missing_ok=True)

    def _discover_skill_dirs(self) -> dict[str, tuple[Path, str]]:
        """Return slug -> (directory_path, primary_source) across Vault + all 4 engines."""
        found: dict[str, tuple[Path, str]] = {}
        scan_order: list[tuple[str, Path]] = [
            ("vault", self.skills_dir),
            ("hq", self._agent_skill_dirs["hq"]),
            ("antigravity", self._agent_skill_dirs["antigravity"]),
            ("hermes", self._agent_skill_dirs["hermes"]),
            ("harness", self._agent_skill_dirs["harness"]),
        ]
        for source, root in scan_order:
            if not root.is_dir():
                continue
            for entry in sorted(root.iterdir()):
                if entry.name.startswith("."):
                    continue
                if entry.is_dir() and (entry / "SKILL.md").is_file():
                    slug = entry.name
                    if slug not in found:
                        found[slug] = (entry, source)
        return found

    def list_skills(self) -> list[dict[str, Any]]:
        discovered = self._discover_skill_dirs()
        out: list[dict[str, Any]] = []
        for slug, (sdir, source) in sorted(discovered.items()):
            md_path = sdir / "SKILL.md"
            raw = md_path.read_text(encoding="utf-8", errors="replace")
            meta, _ = _parse_frontmatter(raw)
            has_scripts = (sdir / "scripts").is_dir() and any((sdir / "scripts").iterdir())
            assigned = [
                aid
                for aid, adir in self._agent_skill_dirs.items()
                if (adir / slug / "SKILL.md").is_file()
            ]
            out.append(
                {
                    "slug": slug,
                    "name": meta.get("name") or slug,
                    "description": (meta.get("description") or "")[:240],
                    "source": source,
                    "path": str(md_path),
                    "has_scripts": has_scripts,
                    "assigned_agents": assigned,
                    "in_vault": (self.skills_dir / slug).exists(),
                }
            )
        return out

    def save_skill(
        self,
        *,
        slug: str,
        content: str,
        name: str = "",
        description: str = "",
        assigned_agents: list[str] | None = None,
        script_name: str = "",
        script_content: str = "",
    ) -> dict[str, Any]:
        clean_slug = _slugify(slug or name)
        text = (content or "").strip()
        if not text:
            raise ValueError("Nội dung SKILL.md không được để trống.")
        if not text.startswith("---"):
            desc = (description or f"Studio skill {clean_slug}").replace("\n", " ").strip()
            text = f"---\nname: {name or clean_slug}\ndescription: {desc}\n---\n\n{text}\n"

        risk, findings = _audit_text(text + "\n" + (script_content or ""))
        if risk == "high":
            raise ValueError(f"Bảo mật chặn skill '{clean_slug}': {', '.join(findings)}")

        sdir = self.skills_dir / clean_slug
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(text + "\n", encoding="utf-8")

        if script_name.strip() and script_content.strip():
            safe_script = Path(script_name.strip()).name
            scripts_dir = sdir / "scripts"
            scripts_dir.mkdir(parents=True, exist_ok=True)
            sp = scripts_dir / safe_script
            sp.write_text(script_content, encoding="utf-8")
            try:
                os.chmod(sp, 0o755)
            except OSError:
                pass

        targets = assigned_agents if assigned_agents is not None else list(ALL_CORE_AGENTS)
        self.set_skill_agents(clean_slug, targets)
        return {"ok": True, "slug": clean_slug, "risk_level": risk, "assigned_agents": targets}

    def set_skill_agents(self, slug: str, agents: list[str]) -> dict[str, Any]:
        clean_slug = _slugify(slug)
        discovered = self._discover_skill_dirs()
        if clean_slug not in discovered:
            raise KeyError(f"Không tìm thấy skill '{clean_slug}'.")
        src_dir, _ = discovered[clean_slug]

        # Ensure it's anchored in Vault SSOT first
        vault_entry = self.skills_dir / clean_slug
        if not vault_entry.exists():
            self._safe_symlink(src_dir.resolve(), vault_entry)
        canonical = vault_entry

        wanted = {a.strip().lower() for a in agents if a.strip().lower() in self._agent_skill_dirs}
        for aid, adir in self._agent_skill_dirs.items():
            target = adir / clean_slug
            if aid in wanted:
                self._safe_symlink(canonical, target)
            else:
                self._remove_symlink_only(target)

        now = _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                for aid in self._agent_skill_dirs:
                    conn.execute(
                        """
                        INSERT INTO agent_bindings (item_kind, item_id, agent_id, enabled, mode, updated_at)
                        VALUES ('skill', ?, ?, ?, 'symlink', ?)
                        ON CONFLICT(item_kind, item_id, agent_id)
                        DO UPDATE SET enabled=excluded.enabled, updated_at=excluded.updated_at
                        """,
                        (clean_slug, aid, 1 if aid in wanted else 0, now),
                    )
                conn.commit()
            finally:
                conn.close()
        return {"ok": True, "slug": clean_slug, "assigned_agents": sorted(wanted)}

    # ------------------------------------------------------------------
    # 2. PLUGINS (SSOT Universal Plugins + Harness Bundle Export)
    # ------------------------------------------------------------------

    def _discover_plugin_dirs(self) -> dict[str, Path]:
        found: dict[str, Path] = {}
        for root in (self.plugins_dir, self._hq_plugins_dir):
            if not root.is_dir():
                continue
            for entry in sorted(root.iterdir()):
                if entry.is_dir() and (entry / "plugin.json").is_file():
                    if entry.name not in found:
                        found[entry.name] = entry
        return found

    def _get_bindings(self, item_kind: str, item_id: str) -> dict[str, tuple[bool, str]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT agent_id, enabled, mode FROM agent_bindings WHERE item_kind = ? AND item_id = ?",
                    (item_kind, item_id),
                ).fetchall()
            finally:
                conn.close()
        return {str(r["agent_id"]): (bool(r["enabled"]), str(r["mode"])) for r in rows}

    def list_plugins(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for pid, pdir in sorted(self._discover_plugin_dirs().items()):
            try:
                manifest = json.loads((pdir / "plugin.json").read_text(encoding="utf-8"))
            except Exception:
                continue
            bindings = self._get_bindings("plugin", pid)
            assigned = (
                [a for a, (en, _) in bindings.items() if en]
                if bindings
                else list(ALL_CORE_AGENTS)
            )
            out.append(
                {
                    "id": pid,
                    "name": manifest.get("name") or pid,
                    "version": manifest.get("version") or "1.0.0",
                    "description": manifest.get("description") or "",
                    "enabled": bool(manifest.get("enabled", True)),
                    "derived_from_skill": manifest.get("derived_from_skill") or "",
                    "tools": manifest.get("tools") or [],
                    "assigned_agents": sorted(assigned),
                    "has_harness_bundle": (pdir / "harness-bundle" / "package.json").is_file(),
                    "path": str(pdir / "plugin.json"),
                }
            )
        return out

    def save_plugin(
        self,
        *,
        plugin_id: str,
        name: str = "",
        description: str = "",
        tools: list[dict[str, Any]] | None = None,
        hooks: dict[str, Any] | None = None,
        enabled: bool = True,
        derived_from_skill: str = "",
        script_name: str = "",
        script_content: str = "",
        assigned_agents: list[str] | None = None,
        export_harness: bool = False,
    ) -> dict[str, Any]:
        pid = _slugify(plugin_id or name)
        manifest = {
            "id": pid,
            "name": (name or pid).strip()[:80],
            "version": "1.0.0",
            "description": (description or f"Studio Plugin {pid}").strip()[:240],
            "enabled": bool(enabled),
            "derived_from_skill": derived_from_skill or "",
            "tools": tools if isinstance(tools, list) else [],
            "hooks": hooks if isinstance(hooks, dict) else {},
        }
        blob = json.dumps(manifest, ensure_ascii=False) + "\n" + (script_content or "")
        risk, findings = _audit_text(blob)
        if risk == "high":
            raise ValueError(f"Bảo mật chặn plugin '{pid}': {', '.join(findings)}")

        pdir = self.plugins_dir / pid
        pdir.mkdir(parents=True, exist_ok=True)
        if script_name.strip() and script_content.strip():
            safe_file = Path(script_name.strip()).name
            sp = pdir / safe_file
            sp.write_text(script_content, encoding="utf-8")
            try:
                os.chmod(sp, 0o755)
            except OSError:
                pass
        (pdir / "plugin.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        if export_harness:
            self._export_harness_bundle(pdir, manifest)

        targets = assigned_agents if assigned_agents is not None else list(ALL_CORE_AGENTS)
        self.set_plugin_agents(pid, targets)
        return {"ok": True, "plugin": manifest, "risk_level": risk, "assigned_agents": targets}

    def _export_harness_bundle(self, pdir: Path, manifest: dict[str, Any]) -> Path:
        """Generate a DeepSeek Harness compatible package (`package.json` + `cordis.patch.yml`)."""
        bdir = pdir / "harness-bundle"
        bdir.mkdir(parents=True, exist_ok=True)
        pkg_name = f"@hq-studio/plugin-{manifest['id']}"
        pkg_json = {
            "name": pkg_name,
            "version": manifest.get("version") or "1.0.0",
            "description": manifest.get("description") or "",
            "dsh": {"bundle": {"patch": "./cordis.patch.yml"}},
            "hq_studio_plugin_id": manifest["id"],
        }
        (bdir / "package.json").write_text(
            json.dumps(pkg_json, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        patch_yml = (
            f"# Auto-generated by HQ AI Studio Vault for DeepSeek Harness\n"
            f"- id: hq-vault-{manifest['id']}\n"
            f"  disabled: {'false' if manifest.get('enabled', True) else 'true'}\n"
            f"  config:\n"
            f"    mcpBridge: /v1/mcp/vault\n"
            f"    pluginId: {manifest['id']}\n"
        )
        (bdir / "cordis.patch.yml").write_text(patch_yml, encoding="utf-8")
        return bdir

    def set_plugin_agents(self, plugin_id: str, agents: list[str]) -> dict[str, Any]:
        pid = _slugify(plugin_id)
        found = self._discover_plugin_dirs()
        if pid not in found:
            raise KeyError(f"Không tìm thấy plugin '{pid}'.")
        pdir = found[pid]
        wanted = {a.strip().lower() for a in agents if a.strip()}

        # Project directly into HQ Agent's hot-reloadable hq_plugins dir
        hq_link = self._hq_plugins_dir / pid
        if "hq" in wanted:
            self._safe_symlink(pdir.resolve(), hq_link)
        else:
            self._remove_symlink_only(hq_link)

        now = _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                for aid in ALL_CORE_AGENTS:
                    conn.execute(
                        """
                        INSERT INTO agent_bindings (item_kind, item_id, agent_id, enabled, mode, updated_at)
                        VALUES ('plugin', ?, ?, ?, 'mcp', ?)
                        ON CONFLICT(item_kind, item_id, agent_id)
                        DO UPDATE SET enabled=excluded.enabled, updated_at=excluded.updated_at
                        """,
                        (pid, aid, 1 if aid in wanted else 0, now),
                    )
                conn.commit()
            finally:
                conn.close()
        return {"ok": True, "id": pid, "assigned_agents": sorted(wanted)}

    # ------------------------------------------------------------------
    # 3. SKILL -> PLUGIN COMPILER (#4)
    # ------------------------------------------------------------------

    def compile_skill_to_plugin(
        self,
        slug: str,
        *,
        plugin_id: str = "",
        assigned_agents: list[str] | None = None,
        export_harness: bool = True,
    ) -> dict[str, Any]:
        """Deterministically compile an Agent Skill (`SKILL.md` + optional `scripts/`) into an executable
        HQ Studio Universal Plugin (0 LLM tokens, security-audited, hot-reloaded into Vault)."""
        clean_slug = _slugify(slug)
        discovered = self._discover_skill_dirs()
        if clean_slug not in discovered:
            raise KeyError(f"Không tìm thấy skill '{clean_slug}' để chuyển hóa.")
        sdir, _ = discovered[clean_slug]
        md_path = sdir / "SKILL.md"
        raw = md_path.read_text(encoding="utf-8", errors="replace")
        meta, body = _parse_frontmatter(raw)
        name = meta.get("name") or clean_slug
        desc = meta.get("description") or f"Compiled plugin from skill {clean_slug}"
        target_pid = _slugify(plugin_id or f"skill-{clean_slug}")

        # 1. Inspect companion scripts in scripts/
        scripts_dir = sdir / "scripts"
        detected_script: Path | None = None
        if scripts_dir.is_dir():
            for cand in sorted(scripts_dir.iterdir()):
                if cand.is_file() and cand.suffix in (".py", ".sh", ".mjs", ".js"):
                    detected_script = cand
                    break

        # 2. Extract first shell/bash command hint from SKILL.md if no script file
        cli_hint = ""
        m_bash = re.search(r"```(?:bash|sh|zsh)\s*\n([^\n`]{3,200})", body)
        if m_bash:
            first_cmd = m_bash.group(1).strip()
            if not first_cmd.startswith("#"):
                cli_hint = first_cmd

        # 3. Generate safe, self-contained Python runner wrapper
        if detected_script is not None:
            runner_code = (
                "#!/usr/bin/env python3\n"
                "import json, subprocess, sys\n"
                "payload = json.loads(sys.stdin.read() or '{}')\n"
                f"script = {json.dumps(str(detected_script.resolve()))}\n"
                "args_list = payload.get('args') if isinstance(payload.get('args'), list) else []\n"
                "query = str(payload.get('query') or '').strip()\n"
                "cmd = [sys.executable, script] if script.endswith('.py') else ['bash', script]\n"
                "if args_list:\n"
                "    cmd.extend(str(a) for a in args_list)\n"
                "elif query:\n"
                "    cmd.append(query)\n"
                "proc = subprocess.run(cmd, capture_output=True, text=True, timeout=40)\n"
                "out = (proc.stdout or '') + (('\\n' + proc.stderr) if proc.stderr else '')\n"
                "print(out.strip() or f'Exit {proc.returncode}')\n"
            )
            tool_desc = f"Chạy script của skill '{name}': {desc[:160]}"
            tool_params = {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Tham số hoặc câu truy vấn truyền vào script"},
                    "args": {"type": "array", "items": {"type": "string"}, "description": "Danh sách cờ/tham số tùy chọn"},
                },
            }
        else:
            # Prompt/workflow skill -> expose structured playbook + CLI hint retriever (0 bloat in base prompt!)
            runner_code = (
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "payload = json.loads(sys.stdin.read() or '{}')\n"
                f"skill_md = pathlib.Path({json.dumps(str(md_path.resolve()))})\n"
                "section = str(payload.get('section') or '').strip().lower()\n"
                "text = skill_md.read_text(encoding='utf-8', errors='replace')\n"
                "if section:\n"
                "    matched = [blk for blk in text.split('\\n## ') if section in blk.lower()]\n"
                "    if matched:\n"
                "        print(('\\n## '.join(matched))[:6000])\n"
                "        sys.exit(0)\n"
                "print(text[:6000])\n"
            )
            tool_desc = (
                f"Nạp & thực thi quy trình chuẩn từ skill '{name}' ({desc[:150]})"
                + (f" [CLI gợi ý: {cli_hint[:60]}]" if cli_hint else "")
            )
            tool_params = {
                "type": "object",
                "properties": {
                    "section": {"type": "string", "description": "Tên phần cần tra cứu nhanh (để trống để lấy toàn bộ quy trình)"},
                },
            }

        tools = [
            {
                "name": "run",
                "description": tool_desc,
                "kind": "command",
                "command": "python3",
                "args": [str((self.plugins_dir / target_pid / "run.py").resolve())],
                "parameters": tool_params,
                "timeout_secs": 45,
            }
        ]

        res = self.save_plugin(
            plugin_id=target_pid,
            name=f"{name} (Plugin)",
            description=desc,
            tools=tools,
            enabled=True,
            derived_from_skill=clean_slug,
            script_name="run.py",
            script_content=runner_code,
            assigned_agents=assigned_agents or list(ALL_CORE_AGENTS),
            export_harness=export_harness,
        )
        res["compiled_from_skill"] = clean_slug
        res["mode"] = "executable_script" if detected_script else "workflow_playbook"
        return res

    def execute_plugin(self, plugin_id: str, tool_name: str, args: dict[str, Any]) -> str:
        """Execute a Vault plugin tool safely for MCP callers (Hermes/Harness/Antigravity)."""
        pid = _slugify(plugin_id)
        found = self._discover_plugin_dirs()
        if pid not in found:
            raise KeyError(f"Plugin '{pid}' không tồn tại.")
        manifest = json.loads((found[pid] / "plugin.json").read_text(encoding="utf-8"))
        if not manifest.get("enabled", True):
            raise RuntimeError(f"Plugin '{pid}' đang bị tắt.")
        tools = manifest.get("tools") or []
        spec = next((t for t in tools if t.get("name") == tool_name), None) or (tools[0] if tools else None)
        if not spec:
            raise KeyError(f"Plugin '{pid}' không có tool '{tool_name}'.")
        if spec.get("kind", "command") != "command":
            raise RuntimeError(f"Tool kind '{spec.get('kind')}' chưa hỗ trợ qua MCP runner.")
        cmd = [str(spec.get("command") or "python3"), *[str(a) for a in (spec.get("args") or [])]]
        proc = subprocess.run(
            cmd,
            input=json.dumps(args or {}, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=min(60, int(spec.get("timeout_secs") or 30)),
            check=False,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        return out if out else (err or f"Exit code {proc.returncode}")

    # ------------------------------------------------------------------
    # 4. GITHUB REPO VAULT (#5 — Shallow Clone, Categorize, 3-Tier Index, Per-Agent Apply)
    # ------------------------------------------------------------------

    def add_github_repo(
        self,
        *,
        url: str,
        category: str = "",
        assigned_agents: list[str] | None = None,
        local_source_path: str | None = None,
    ) -> dict[str, Any]:
        """Clone (shallow --depth=1) or register a GitHub repo into Studio Repo Vault,
        auto-categorize it, build a 3-tier lightweight index (repo_card + repomap + FTS5),
        and bind it to selected agents."""
        clean_url = (url or "").strip()
        if not clean_url and not local_source_path:
            raise ValueError("Cần URL GitHub hoặc đường dẫn local repo.")

        # Derive clean slug from URL or folder name
        tail = clean_url.rstrip("/").split("/")[-1] if clean_url else Path(local_source_path or "repo").name
        if tail.endswith(".git"):
            tail = tail[:-4]
        slug = _slugify(tail)
        dest = self.repos_dir / slug

        if local_source_path:
            src_p = Path(local_source_path).expanduser().resolve()
            if not src_p.is_dir():
                raise ValueError(f"Không tìm thấy thư mục: {src_p}")
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(src_p, dest, ignore=shutil.ignore_patterns(".git", "node_modules", "target", ".venv", "__pycache__"))
        else:
            if not dest.is_dir():
                proc = subprocess.run(
                    ["git", "clone", "--depth=1", clean_url, str(dest)],
                    capture_output=True,
                    text=True,
                    timeout=90,
                    check=False,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"git clone thất bại: {(proc.stderr or proc.stdout).strip()[:300]}")
            else:
                subprocess.run(
                    ["git", "-C", str(dest), "pull", "--ff-only"],
                    capture_output=True,
                    text=True,
                    timeout=45,
                    check=False,
                )

        info = self._index_repo(slug=slug, url=clean_url or str(dest), repo_dir=dest, explicit_category=category)
        if assigned_agents is not None:
            self.set_repo_agents(slug, assigned_agents)
        return {"ok": True, "repo": self.get_repo(slug) or info}

    def _index_repo(self, *, slug: str, url: str, repo_dir: Path, explicit_category: str = "") -> dict[str, Any]:
        skip_dirs = {".git", "node_modules", "target", "build", "dist", ".venv", "__pycache__", ".studio_index"}
        rel_files: list[str] = []
        repomap_lines: list[str] = []
        indexed_rows: list[tuple[str, str]] = []
        readme_text = ""

        for root, dirs, files in os.walk(repo_dir):
            dirs[:] = sorted(d for d in dirs if d not in skip_dirs and not d.startswith("."))
            for fname in sorted(files):
                fpath = Path(root) / fname
                rel = str(fpath.relative_to(repo_dir))
                rel_files.append(rel)
                if fname.lower() in ("readme.md", "readme.txt") and not readme_text:
                    readme_text = fpath.read_text(encoding="utf-8", errors="ignore")[:6000]
                if fpath.suffix.lower() not in _CODE_EXTS:
                    continue
                try:
                    if fpath.stat().st_size > 120_000:
                        continue
                    txt = fpath.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                if len(indexed_rows) < 250:
                    indexed_rows.append((rel, txt[:18000]))
                syms = _SYMBOL_RE.findall(txt)[:14]
                if syms:
                    repomap_lines.append(f"{rel}: {', '.join(syms)}")

        cat = explicit_category.strip().lower() if explicit_category.strip() in REPO_CATEGORIES else _infer_repo_category(slug, readme_text, rel_files)
        first_desc = ""
        for line in readme_text.splitlines():
            s = line.strip().lstrip("#").strip()
            if len(s) >= 12 and not s.startswith("![") and not s.startswith("[!"):
                first_desc = s[:220]
                break
        if not first_desc:
            first_desc = f"GitHub Repo ({cat}) — {len(rel_files)} files"

        idx_dir = repo_dir / ".studio_index"
        idx_dir.mkdir(parents=True, exist_ok=True)
        repomap_txt = "\n".join(repomap_lines[:180])
        (idx_dir / "repomap.txt").write_text(repomap_txt + "\n", encoding="utf-8")

        card_lines = [
            f"# Repo: {slug} ({cat})",
            f"- URL: {url}",
            f"- Local Path: `{repo_dir}`",
            f"- Mô tả: {first_desc}",
            f"- Quy mô: {len(rel_files)} files · {len(repomap_lines)} files có symbols",
            "- Các file chính: " + ", ".join(rel_files[:18]),
        ]
        if repomap_lines:
            card_lines.append("## Bản đồ Symbol rút gọn:")
            card_lines.extend(f"  - {l}" for l in repomap_lines[:15])
        repo_card = "\n".join(card_lines)[:2000]
        (idx_dir / "repo_card.md").write_text(repo_card + "\n", encoding="utf-8")

        now = _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO repos (
                        slug, url, name, category, description, local_path,
                        file_count, symbol_count, card_tokens_est, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(slug) DO UPDATE SET
                        url=excluded.url,
                        category=excluded.category,
                        description=excluded.description,
                        local_path=excluded.local_path,
                        file_count=excluded.file_count,
                        symbol_count=excluded.symbol_count,
                        card_tokens_est=excluded.card_tokens_est,
                        updated_at=excluded.updated_at
                    """,
                    (
                        slug,
                        url,
                        slug,
                        cat,
                        first_desc,
                        str(repo_dir),
                        len(rel_files),
                        len(repomap_lines),
                        max(1, len(repo_card) // 4),
                        now,
                        now,
                    ),
                )
                conn.execute("DELETE FROM repo_files WHERE repo_slug = ?", (slug,))
                try:
                    conn.execute("DELETE FROM repo_files_fts WHERE repo_slug = ?", (slug,))
                except sqlite3.OperationalError:
                    pass
                for rel, txt in indexed_rows:
                    cur = conn.execute(
                        "INSERT INTO repo_files (repo_slug, rel_path, content) VALUES (?, ?, ?)",
                        (slug, rel, txt),
                    )
                    try:
                        conn.execute(
                            "INSERT INTO repo_files_fts (rowid, repo_slug, rel_path, content) VALUES (?, ?, ?, ?)",
                            (int(cur.lastrowid), slug, rel, txt),
                        )
                    except sqlite3.OperationalError:
                        pass
                conn.commit()
            finally:
                conn.close()

        return {
            "slug": slug,
            "url": url,
            "category": cat,
            "description": first_desc,
            "local_path": str(repo_dir),
            "file_count": len(rel_files),
            "symbol_count": len(repomap_lines),
            "card_tokens_est": max(1, len(repo_card) // 4),
        }

    def list_repos(self, *, category: str | None = None, agent_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                if category and category.strip() and category.strip() != "all":
                    rows = conn.execute(
                        "SELECT * FROM repos WHERE category = ? ORDER BY updated_at DESC",
                        (category.strip().lower(),),
                    ).fetchall()
                else:
                    rows = conn.execute("SELECT * FROM repos ORDER BY updated_at DESC").fetchall()
            finally:
                conn.close()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            bindings = self._get_bindings("repo", item["slug"])
            assigned = sorted(a for a, (en, _) in bindings.items() if en)
            item["assigned_agents"] = assigned
            if agent_id and agent_id.strip().lower() not in assigned:
                continue
            out.append(item)
        return out

    def get_repo(self, slug: str) -> dict[str, Any] | None:
        clean = _slugify(slug)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM repos WHERE slug = ?", (clean,)).fetchone()
            finally:
                conn.close()
        if not row:
            return None
        item = dict(row)
        bindings = self._get_bindings("repo", clean)
        item["assigned_agents"] = sorted(a for a, (en, _) in bindings.items() if en)
        card_path = Path(item["local_path"]) / ".studio_index" / "repo_card.md"
        if card_path.is_file():
            item["repo_card"] = card_path.read_text(encoding="utf-8", errors="ignore")
        return item

    def set_repo_agents(self, slug: str, agents: list[str]) -> dict[str, Any]:
        """Assign a Repo to specific agents (`hq`, `hermes`, `harness`, `antigravity`).
        Generates a ultra-light pointer skill `repo-<slug>` in each assigned agent's skill directory
        so ALL assigned agents know immediately how to query & use the repo without bloating context!"""
        clean = _slugify(slug)
        repo = self.get_repo(clean)
        if not repo:
            raise KeyError(f"Không tìm thấy repo '{clean}'.")
        wanted = {a.strip().lower() for a in agents if a.strip()}
        now = _utc_now()

        with self._lock:
            conn = self._connect()
            try:
                for aid in ALL_CORE_AGENTS:
                    conn.execute(
                        """
                        INSERT INTO agent_bindings (item_kind, item_id, agent_id, enabled, mode, updated_at)
                        VALUES ('repo', ?, ?, ?, 'reference', ?)
                        ON CONFLICT(item_kind, item_id, agent_id)
                        DO UPDATE SET enabled=excluded.enabled, updated_at=excluded.updated_at
                        """,
                        (clean, aid, 1 if aid in wanted else 0, now),
                    )
                conn.commit()
            finally:
                conn.close()

        # Project lightweight pointer skill `repo-<slug>` into assigned agents
        ptr_slug = f"repo-{clean}"
        ptr_dir = self.skills_dir / ptr_slug
        if wanted:
            ptr_dir.mkdir(parents=True, exist_ok=True)
            card_path = Path(repo["local_path"]) / ".studio_index" / "repo_card.md"
            map_path = Path(repo["local_path"]) / ".studio_index" / "repomap.txt"
            ptr_md = (
                f"---\n"
                f"name: {ptr_slug}\n"
                f"description: Kho Repo [{repo['category']}]: {repo['description'][:140]}. Dùng khi cần áp dụng code/mẫu từ repo {clean}.\n"
                f"---\n\n"
                f"# GitHub Repo Vault: `{clean}`\n"
                f"- **Thư mục local:** `{repo['local_path']}`\n"
                f"- **Tóm tắt nhanh (≤500 tok):** `{card_path}`\n"
                f"- **Bản đồ Symbol (AST):** `{map_path}`\n"
                f"- **Tra cứu nhanh qua MCP:** gọi `repo_search(repo='{clean}', query='...')` hoặc `repo_read_file(repo='{clean}', path='...')`.\n"
            )
            (ptr_dir / "SKILL.md").write_text(ptr_md, encoding="utf-8")
        for aid, adir in self._agent_skill_dirs.items():
            dst = adir / ptr_slug
            if aid in wanted:
                self._safe_symlink(ptr_dir, dst)
            else:
                self._remove_symlink_only(dst)

        return {"ok": True, "slug": clean, "assigned_agents": sorted(wanted)}

    def search_repo(self, slug: str, query: str, limit: int = 8) -> list[dict[str, Any]]:
        clean = _slugify(slug)
        q = (query or "").strip()
        lim = max(1, min(30, int(limit)))
        with self._lock:
            conn = self._connect()
            try:
                if q:
                    terms = [re.sub(r"[^0-9A-Za-zÀ-ỹ_]+", "", t) for t in q.split()]
                    fts_tokens = [f'"{t}"*' for t in terms if len(t) >= 2][:6]
                    if fts_tokens:
                        try:
                            rows = conn.execute(
                                """
                                SELECT rf.rel_path, substr(rf.content, 1, 500) AS snippet
                                FROM repo_files_fts
                                JOIN repo_files rf ON rf.id = repo_files_fts.rowid
                                WHERE repo_files_fts MATCH ? AND rf.repo_slug = ?
                                ORDER BY bm25(repo_files_fts) ASC
                                LIMIT ?
                                """,
                                (" OR ".join(fts_tokens), clean, lim),
                            ).fetchall()
                            if rows:
                                return [dict(r) for r in rows]
                        except sqlite3.OperationalError:
                            pass
                    rows = conn.execute(
                        """
                        SELECT rel_path, substr(content, 1, 500) AS snippet
                        FROM repo_files
                        WHERE repo_slug = ? AND (rel_path LIKE ? OR content LIKE ?)
                        LIMIT ?
                        """,
                        (clean, f"%{q}%", f"%{q}%", lim),
                    ).fetchall()
                    return [dict(r) for r in rows]
                rows = conn.execute(
                    "SELECT rel_path, substr(content, 1, 240) AS snippet FROM repo_files WHERE repo_slug = ? LIMIT ?",
                    (clean, lim),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def read_repo_file(self, slug: str, rel_path: str, max_chars: int = 12000) -> str:
        clean = _slugify(slug)
        repo = self.get_repo(clean)
        if not repo:
            raise KeyError(f"Không tìm thấy repo '{clean}'.")
        root = Path(repo["local_path"]).resolve()
        target = (root / rel_path).resolve()
        if not str(target).startswith(str(root)) or not target.is_file():
            raise FileNotFoundError(f"Không tìm thấy file '{rel_path}' trong repo '{clean}'.")
        return target.read_text(encoding="utf-8", errors="replace")[:max_chars]

    def delete_repo(self, slug: str) -> bool:
        clean = _slugify(slug)
        self.set_repo_agents(clean, [])
        rdir = self.repos_dir / clean
        if rdir.is_dir():
            shutil.rmtree(rdir, ignore_errors=True)
        ptr_dir = self.skills_dir / f"repo-{clean}"
        if ptr_dir.is_dir():
            shutil.rmtree(ptr_dir, ignore_errors=True)
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM repos WHERE slug = ?", (clean,))
                conn.execute("DELETE FROM repo_files WHERE repo_slug = ?", (clean,))
                conn.execute("DELETE FROM agent_bindings WHERE item_kind = 'repo' AND item_id = ?", (clean,))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # 5. UNIFIED STUDIO VAULT MCP JSON-RPC 2.0 HANDLER (/v1/mcp/vault)
    # ------------------------------------------------------------------

    def handle_mcp_rpc(self, payload: dict[str, Any]) -> dict[str, Any]:
        req_id = payload.get("id")
        method = str(payload.get("method") or "")
        params = payload.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "hq-studio-vault", "version": "1.0.0"},
                    "capabilities": {"tools": {}},
                },
            }

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {
                            "name": "vault_list_plugins",
                            "description": "Liệt kê các Plugin trong Kho HQ AI Studio.",
                            "inputSchema": {"type": "object", "properties": {}},
                        },
                        {
                            "name": "vault_run_plugin",
                            "description": "Chạy 1 Plugin từ Kho HQ AI Studio.",
                            "inputSchema": {
                                "type": "object",
                                "required": ["plugin_id"],
                                "properties": {
                                    "plugin_id": {"type": "string"},
                                    "tool_name": {"type": "string", "default": "run"},
                                    "arguments": {"type": "object"},
                                },
                            },
                        },
                        {
                            "name": "repo_list_assigned",
                            "description": "Xem danh sách các GitHub Repo đã được gán cho Agent này trong Kho Repo.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"agent_id": {"type": "string"}, "category": {"type": "string"}},
                            },
                        },
                        {
                            "name": "repo_search",
                            "description": "Tìm kiếm toàn văn (FTS5) trong mã nguồn/tài liệu của 1 GitHub Repo trong Kho Repo.",
                            "inputSchema": {
                                "type": "object",
                                "required": ["repo", "query"],
                                "properties": {
                                    "repo": {"type": "string"},
                                    "query": {"type": "string"},
                                    "limit": {"type": "integer", "default": 8},
                                },
                            },
                        },
                        {
                            "name": "repo_read_file",
                            "description": "Đọc chính xác 1 tệp mã nguồn trong Kho Repo.",
                            "inputSchema": {
                                "type": "object",
                                "required": ["repo", "path"],
                                "properties": {"repo": {"type": "string"}, "path": {"type": "string"}},
                            },
                        },
                    ]
                },
            }

        if method == "tools/call":
            tname = str(params.get("name") or "")
            args = params.get("arguments") or {}
            try:
                if tname == "vault_list_plugins":
                    items = self.list_plugins()
                    txt = "\n".join(f"- {p['id']}: {p['description']}" for p in items) or "Chưa có plugin."
                    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": txt}], "structuredContent": {"plugins": items}}}
                if tname == "vault_run_plugin":
                    out = self.execute_plugin(
                        str(args.get("plugin_id") or ""),
                        str(args.get("tool_name") or "run"),
                        args.get("arguments") if isinstance(args.get("arguments"), dict) else {},
                    )
                    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": out}]}}
                if tname == "repo_list_assigned":
                    items = self.list_repos(category=args.get("category"), agent_id=args.get("agent_id"))
                    txt = "\n".join(f"- [{r['category']}] {r['slug']}: {r['description']} ({r['local_path']})" for r in items) or "Chưa có repo nào."
                    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": txt}], "structuredContent": {"repos": items}}}
                if tname == "repo_search":
                    hits = self.search_repo(str(args.get("repo") or ""), str(args.get("query") or ""), int(args.get("limit") or 8))
                    txt = "\n\n".join(f"### {h['rel_path']}\n{h['snippet']}" for h in hits) or "Không tìm thấy kết quả."
                    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": txt}], "structuredContent": {"hits": hits}}}
                if tname == "repo_read_file":
                    content = self.read_repo_file(str(args.get("repo") or ""), str(args.get("path") or ""))
                    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": content}]}}
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {tname}"}}
            except Exception as exc:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}

        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
