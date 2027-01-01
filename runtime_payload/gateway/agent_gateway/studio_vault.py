from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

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

AUTO_SCAN_CATEGORY_QUERIES: dict[str, tuple[str, int]] = {
    "ui-design": ("design-system ui-ux", 300),
    "mobile-flutter": ("flutter ui mobile", 300),
    "ai-agents": ("mcp-server agent-skills", 500),
    "scraping-data": ("web-scraping extraction", 800),
    "backend-api": ("fastapi template backend", 1000),
    "security-qa": ("security-audit code-review", 500),
    "devops-infra": ("docker-compose devops", 1000),
    "tools-cli": ("cli-tool developer-tools", 1000),
}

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


def _extract_clean_readme_desc(readme_text: str, *, slug: str, cat: str, file_count: int) -> str:
    """Extract a clean plain-text description from README, stripping HTML/comments/badges/links."""
    text = re.sub(r"<!--.*?-->", " ", readme_text or "", flags=re.S)
    slug_norm = re.sub(r"[^a-z0-9]+", "", slug.lower())
    fallback_title = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # Remove markdown badge/image links and bare HTML tags
        cleaned = re.sub(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)", " ", line)
        cleaned = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", cleaned)
        cleaned = re.sub(r"<[^>]+>", " ", cleaned)
        # Replace markdown links [label](url) with label, drop bare URLs
        cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cleaned)
        cleaned = re.sub(r"https?://\S+", " ", cleaned)
        cleaned = cleaned.strip().lstrip("#>-*•|` ").strip()
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" |·•—–:-")
        if len(cleaned) < 12:
            continue
        # Skip pure language switcher or nav-bar lines (e.g. "English | 中文 | 日本語")
        if cleaned.count("|") >= 2 or cleaned.count("·") >= 3:
            continue
        if cleaned.lower().startswith(("note:", "important:", "warning:", "tip:")):
            continue
        cleaned_norm = re.sub(r"[^a-z0-9]+", "", cleaned.lower())
        if cleaned_norm == slug_norm:
            if not fallback_title:
                fallback_title = cleaned[:220]
            continue
        return cleaned[:220]
    if fallback_title:
        return fallback_title
    return f"GitHub Repo ({cat}) — {file_count} files"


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
        github_search_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
        on_flow_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._state_dir = Path(state_dir)
        self._github_search_fn = github_search_fn
        self._on_flow_event = on_flow_event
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
        self._route_cache_ts: float = 0.0
        self._route_cache_data: tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]] | None = None

    def _emit_flow(
        self,
        *,
        source: str,
        target: str,
        kind: str = "run",
        label: str = "",
        detail: str = "",
        engine: str = "",
        via: str | None = None,
        action: str = "",
    ) -> None:
        if self._on_flow_event is None:
            return
        try:
            self._on_flow_event(
                {
                    "source": source,
                    "target": target,
                    "kind": kind,
                    "label": label,
                    "detail": detail,
                    "engine": engine,
                    "via": via,
                    "action": action,
                }
            )
        except Exception:
            pass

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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS repo_autoscan_config (
                    id INTEGER PRIMARY KEY CHECK(id = 1),
                    enabled INTEGER NOT NULL DEFAULT 0,
                    interval_hours INTEGER NOT NULL DEFAULT 24,
                    categories_json TEXT NOT NULL DEFAULT '[]',
                    min_stars INTEGER NOT NULL DEFAULT 1000,
                    max_size_mb INTEGER NOT NULL DEFAULT 45,
                    max_new_per_scan INTEGER NOT NULL DEFAULT 3,
                    max_total_repos INTEGER NOT NULL DEFAULT 60,
                    assigned_agents_json TEXT NOT NULL DEFAULT '[]',
                    last_run_at TEXT NOT NULL DEFAULT '',
                    last_summary TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS repo_autoscan_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mode TEXT NOT NULL DEFAULT 'auto_ingest',
                    discovered_count INTEGER NOT NULL DEFAULT 0,
                    added_count INTEGER NOT NULL DEFAULT 0,
                    skipped_count INTEGER NOT NULL DEFAULT 0,
                    blocked_count INTEGER NOT NULL DEFAULT 0,
                    added_slugs_json TEXT NOT NULL DEFAULT '[]',
                    message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS blocked_repos (
                    full_name TEXT PRIMARY KEY,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vault_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS skill_compile_cache (
                    slug TEXT PRIMARY KEY,
                    source_hash TEXT NOT NULL,
                    plugin_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vault_sync_items (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_user_id TEXT NOT NULL DEFAULT '__master__',
                    item_kind TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    deleted INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    UNIQUE(owner_user_id, item_kind, item_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_vault_sync_owner_seq ON vault_sync_items(owner_user_id, seq)"
            )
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
        auto_pid = ""
        if self.is_auto_compile_enabled() and not clean_slug.startswith("repo-"):
            try:
                comp = self.compile_skill_to_plugin(
                    clean_slug,
                    assigned_agents=targets,
                    export_harness=True,
                )
                auto_pid = str((comp.get("plugin") or {}).get("id") or "")
            except Exception:
                auto_pid = ""
        self._emit_flow(
            source="gateway",
            via="mcp_vault",
            target="vault_skills",
            kind="write",
            action="save_skill",
            label=f"Lưu skill: {clean_slug}",
            detail=f"Agents: {', '.join(targets)}",
        )
        return {
            "ok": True,
            "slug": clean_slug,
            "risk_level": risk,
            "assigned_agents": targets,
            "auto_compiled_plugin": auto_pid,
        }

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

        if self.is_auto_compile_enabled() and not clean_slug.startswith("repo-"):
            try:
                target_pid = _slugify(f"skill-{clean_slug}")
                if target_pid in self._discover_plugin_dirs():
                    self.set_plugin_agents(target_pid, sorted(wanted))
                elif wanted:
                    self.compile_skill_to_plugin(
                        clean_slug,
                        assigned_agents=sorted(wanted),
                        export_harness=True,
                    )
            except Exception:
                pass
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
        try:
            src_hash = self._skill_content_hash(sdir)
            with self._lock:
                conn = self._connect()
                try:
                    conn.execute(
                        """
                        INSERT INTO skill_compile_cache (slug, source_hash, plugin_id, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(slug) DO UPDATE SET
                            source_hash=excluded.source_hash,
                            plugin_id=excluded.plugin_id,
                            updated_at=excluded.updated_at
                        """,
                        (clean_slug, src_hash, target_pid, _utc_now()),
                    )
                    conn.commit()
                finally:
                    conn.close()
        except Exception:
            pass
        self._emit_flow(
            source="vault_skills",
            target="vault_repos",
            kind="sync",
            action="compile_skill_to_plugin",
            label=f"Biên dịch → {target_pid}",
            detail=f"Skill '{clean_slug}' ({res['mode']})",
        )
        return res

    # ------------------------------------------------------------------
    # 3B. AUTO-COMPILE SKILL -> PLUGIN ENGINE & 4-AGENT MCP AUTO-WIRING (v2.18)
    # ------------------------------------------------------------------

    def is_auto_compile_enabled(self) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT value FROM vault_settings WHERE key = 'auto_compile_skills_to_plugins'"
                ).fetchone()
            finally:
                conn.close()
        if not row:
            return True  # Enabled by default per Studio Vault v2.18
        return str(row["value"]).strip().lower() not in ("0", "false", "no", "off")

    def get_vault_settings(self) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT key, value FROM vault_settings").fetchall()
                cached_count = int(conn.execute("SELECT COUNT(*) AS c FROM skill_compile_cache").fetchone()["c"])
            finally:
                conn.close()
        kv = {str(r["key"]): str(r["value"]) for r in rows}
        auto_compile = kv.get("auto_compile_skills_to_plugins", "true").strip().lower() not in ("0", "false", "no", "off")
        return {
            "auto_compile_skills_to_plugins": auto_compile,
            "compiled_skills_count": cached_count,
            "last_compile_summary": kv.get("last_compile_summary", ""),
            "last_mcp_sync_at": kv.get("last_mcp_sync_at", ""),
        }

    def set_vault_settings(self, *, auto_compile_skills_to_plugins: bool | None = None) -> dict[str, Any]:
        now = _utc_now()
        if auto_compile_skills_to_plugins is not None:
            with self._lock:
                conn = self._connect()
                try:
                    conn.execute(
                        """
                        INSERT INTO vault_settings (key, value, updated_at)
                        VALUES ('auto_compile_skills_to_plugins', ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                        """,
                        ("true" if auto_compile_skills_to_plugins else "false", now),
                    )
                    conn.commit()
                finally:
                    conn.close()
        return self.get_vault_settings()

    def _skill_content_hash(self, sdir: Path) -> str:
        h = hashlib.sha256()
        md = sdir / "SKILL.md"
        if md.is_file():
            h.update(md.read_bytes())
        scripts_dir = sdir / "scripts"
        if scripts_dir.is_dir():
            for cand in sorted(scripts_dir.iterdir()):
                if cand.is_file() and cand.suffix in (".py", ".sh", ".mjs", ".js"):
                    h.update(cand.name.encode("utf-8", "ignore"))
                    try:
                        st = cand.stat()
                        h.update(f"{st.st_size}:{st.st_mtime_ns}".encode("ascii"))
                    except OSError:
                        pass
        return h.hexdigest()[:24]

    def sync_auto_compile_skills(
        self,
        *,
        force: bool = False,
        sources: tuple[str, ...] = ("vault", "hq", "antigravity"),
        max_compile: int = 120,
    ) -> dict[str, Any]:
        """Automatically compile all real Skills into Universal Plugins (skipping `repo-*` pointer skills
        and unchanged cached skills, while respecting the security audit gate)."""
        if not force and not self.is_auto_compile_enabled():
            return {"ok": True, "enabled": False, "compiled_count": 0, "message": "Auto-compile đang tắt."}

        discovered = self._discover_skill_dirs()
        existing_plugins = self._discover_plugin_dirs()
        with self._lock:
            conn = self._connect()
            try:
                cache_rows = conn.execute("SELECT slug, source_hash, plugin_id FROM skill_compile_cache").fetchall()
            finally:
                conn.close()
        cache_map = {str(r["slug"]): (str(r["source_hash"]), str(r["plugin_id"])) for r in cache_rows}

        compiled: list[str] = []
        skipped_unchanged = 0
        blocked: list[str] = []
        errors: list[str] = []

        for slug, (sdir, source) in sorted(discovered.items()):
            if slug.startswith("repo-") or source not in sources:
                continue
            if len(compiled) >= max_compile:
                break
            try:
                clean_slug = _slugify(slug)
            except ValueError:
                continue
            target_pid = _slugify(f"skill-{clean_slug}")
            src_hash = self._skill_content_hash(sdir)
            cached = cache_map.get(clean_slug)
            if (
                not force
                and cached is not None
                and cached[0] == src_hash
                and target_pid in existing_plugins
            ):
                skipped_unchanged += 1
                continue
            try:
                self.compile_skill_to_plugin(
                    clean_slug,
                    assigned_agents=list(ALL_CORE_AGENTS),
                    export_harness=True,
                )
                compiled.append(target_pid)
                existing_plugins[target_pid] = self.plugins_dir / target_pid
            except ValueError as exc:
                # Security gate rejected high-risk pattern
                blocked.append(f"{clean_slug}: {exc}")
            except Exception as exc:
                errors.append(f"{clean_slug}: {exc}")

        total_plugins = len(self._discover_plugin_dirs())
        summary = (
            f"Tự động chuyển hóa {len(compiled)} Skill → Plugin"
            f" (giữ nguyên {skipped_unchanged} không đổi"
            + (f", chặn bảo mật {len(blocked)}" if blocked else "")
            + f", tổng {total_plugins} Plugin)."
        )
        now = _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO vault_settings (key, value, updated_at)
                    VALUES ('last_compile_summary', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                    """,
                    (summary, now),
                )
                conn.commit()
            finally:
                conn.close()

        return {
            "ok": True,
            "enabled": True,
            "compiled_count": len(compiled),
            "compiled_plugins": compiled,
            "skipped_unchanged": skipped_unchanged,
            "blocked": blocked,
            "errors": errors,
            "total_plugins": total_plugins,
            "message": summary,
        }

    def sync_vault_mcp_to_all_agents(
        self,
        *,
        gateway_port: int = 8765,
        api_token: str = "",
        hermes_home: Path | None = None,
        gemini_config_dir: Path | None = None,
        dsh_home: Path | None = None,
    ) -> dict[str, Any]:
        """Idempotently wire `hq-studio-vault` MCP (`http://127.0.0.1:<port>/v1/mcp/vault`) into ALL 4 Engines:
        HQ Agent, Hermes Agent, Antigravity IDE (root + isolated profiles), and DeepSeek Harness —
        preserving 100% of existing user MCP servers."""
        home = Path.home()
        vault_url = f"http://127.0.0.1:{int(gateway_port)}/v1/mcp/vault"
        headers: dict[str, str] = {}
        if api_token.strip():
            headers["Authorization"] = f"Bearer {api_token.strip()}"

        results: dict[str, Any] = {}

        # 1. HQ Agent (`~/.agent-command/hq_agent.json`)
        hq_cfg_path = self._state_dir / "hq_agent.json"
        try:
            hq_cfg = json.loads(hq_cfg_path.read_text(encoding="utf-8")) if hq_cfg_path.is_file() else {}
            if not isinstance(hq_cfg, dict):
                hq_cfg = {}
            servers = hq_cfg.get("mcp_servers")
            if not isinstance(servers, list):
                servers = []
            entry = {
                "id": "hq-studio-vault",
                "name": "HQ Studio Vault (Plugins & Repo FTS5)",
                "transport": "http",
                "command": "",
                "args": [],
                "env": {},
                "url": vault_url,
                "headers": headers,
                "oauth_token_url": "",
                "oauth_client_id": "",
                "oauth_client_secret": "",
                "enabled": True,
            }
            updated = False
            for idx, srv in enumerate(servers):
                if isinstance(srv, dict) and str(srv.get("id") or "") == "hq-studio-vault":
                    servers[idx] = entry
                    updated = True
                    break
            if not updated:
                servers.append(entry)
            hq_cfg["mcp_servers"] = servers
            hq_cfg_path.parent.mkdir(parents=True, exist_ok=True)
            hq_cfg_path.write_text(json.dumps(hq_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            results["hq"] = {"ok": True, "path": str(hq_cfg_path)}
        except Exception as exc:
            results["hq"] = {"ok": False, "error": str(exc)}

        # 2. Hermes Agent (`~/.hermes/config.yaml`)
        h_home = Path(hermes_home) if hermes_home else (home / ".hermes")
        h_cfg_path = h_home / "config.yaml"
        try:
            if h_home.is_dir() or h_cfg_path.is_file():
                import yaml  # type: ignore[import-untyped]

                data = yaml.safe_load(h_cfg_path.read_text(encoding="utf-8")) if h_cfg_path.is_file() else {}
                if not isinstance(data, dict):
                    data = {}
                mcp_map = data.get("mcp_servers")
                if not isinstance(mcp_map, dict):
                    mcp_map = {}
                mcp_entry: dict[str, Any] = {"enabled": True, "url": vault_url}
                if headers:
                    mcp_entry["headers"] = dict(headers)
                mcp_map["hq_studio_vault"] = mcp_entry
                data["mcp_servers"] = mcp_map
                h_cfg_path.parent.mkdir(parents=True, exist_ok=True)
                h_cfg_path.write_text(
                    yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                    encoding="utf-8",
                )
                results["hermes"] = {"ok": True, "path": str(h_cfg_path)}
            else:
                results["hermes"] = {"ok": False, "skipped": "Hermes home not found"}
        except Exception as exc:
            results["hermes"] = {"ok": False, "error": str(exc)}

        # 3. Antigravity IDE (`~/.gemini/config/mcp_config.json` + all isolated profile homes)
        gem_root = Path(gemini_config_dir) if gemini_config_dir else (home / ".gemini" / "config")
        agy_targets: list[Path] = [gem_root / "mcp_config.json"]
        for prof_folder in ("antigravity-profiles", "antigravity_profiles"):
            proot = self._state_dir / prof_folder
            if proot.is_dir():
                for child in sorted(proot.iterdir()):
                    if child.is_dir() and (child / "home").is_dir():
                        agy_targets.append(child / "home" / ".gemini" / "config" / "mcp_config.json")

        agy_updated: list[str] = []
        agy_errors: list[str] = []
        base_mcp_servers: dict[str, Any] = {}
        root_mcp_file = gem_root / "mcp_config.json"
        if root_mcp_file.is_file():
            try:
                raw_root = json.loads(root_mcp_file.read_text(encoding="utf-8"))
                if isinstance(raw_root, dict) and isinstance(raw_root.get("mcpServers"), dict):
                    base_mcp_servers = dict(raw_root["mcpServers"])
            except Exception:
                pass

        for target in agy_targets:
            try:
                if target.is_file():
                    doc = json.loads(target.read_text(encoding="utf-8"))
                    if not isinstance(doc, dict):
                        doc = {}
                else:
                    doc = {"mcpServers": dict(base_mcp_servers)}
                srvs = doc.get("mcpServers")
                if not isinstance(srvs, dict):
                    srvs = {}
                agy_entry: dict[str, Any] = {"serverUrl": vault_url}
                if headers:
                    agy_entry["headers"] = dict(headers)
                srvs["hq-studio-vault"] = agy_entry
                doc["mcpServers"] = srvs
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                agy_updated.append(str(target))
            except Exception as exc:
                agy_errors.append(f"{target}: {exc}")
        results["antigravity"] = {"ok": bool(agy_updated) and not agy_errors, "updated": agy_updated, "errors": agy_errors}

        # 4. DeepSeek Harness (`~/.dsh/profiles/acp/hq_vault_mcp.json` + CLI bridge skill in `~/.claude/skills`)
        d_home = Path(dsh_home) if dsh_home else (home / ".dsh")
        try:
            d_acp = d_home / "profiles" / "acp"
            d_acp.mkdir(parents=True, exist_ok=True)
            d_mcp_file = d_acp / "hq_vault_mcp.json"
            d_mcp_file.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "hq-studio-vault": {
                                "url": vault_url,
                                "headers": headers,
                                "tools": [
                                    "vault_list_plugins",
                                    "vault_run_plugin",
                                    "repo_list_assigned",
                                    "repo_search",
                                    "repo_read_file",
                                ],
                            }
                        }
                    },
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            # Also project a lightweight bridge script so Harness (and any shell agent) can call Vault MCP in 1 command
            bridge_dir = self.skills_dir / "hq-studio-vault-bridge"
            bridge_dir.mkdir(parents=True, exist_ok=True)
            bridge_py = bridge_dir / "scripts" / "vault_call.py"
            bridge_py.parent.mkdir(parents=True, exist_ok=True)
            bridge_py.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys, urllib.request\n"
                "from pathlib import Path\n"
                "env_file = Path.home() / '.agent-command' / 'gateway.env'\n"
                "tok = os.environ.get('GATEWAY_API_TOKEN', '')\n"
                "if not tok and env_file.is_file():\n"
                "    for ln in env_file.read_text(encoding='utf-8', errors='ignore').splitlines():\n"
                "        if ln.startswith('GATEWAY_API_TOKEN='):\n"
                "            tok = ln.split('=', 1)[1].strip().strip('\"').strip(\"'\")\n"
                "            break\n"
                "tool = sys.argv[1] if len(sys.argv) > 1 else 'repo_list_assigned'\n"
                "args = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}\n"
                f"url = {json.dumps(vault_url)}\n"
                "req = urllib.request.Request(\n"
                "    url,\n"
                "    data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': tool, 'arguments': args}}).encode(),\n"
                "    headers={'Content-Type': 'application/json', **({'Authorization': f'Bearer {tok}'} if tok else {})},\n"
                ")\n"
                "with urllib.request.urlopen(req, timeout=30) as r:\n"
                "    resp = json.loads(r.read().decode())\n"
                "    for blk in (resp.get('result') or {}).get('content') or []:\n"
                "        if isinstance(blk, dict) and blk.get('text'):\n"
                "            print(blk['text'])\n",
                encoding="utf-8",
            )
            try:
                os.chmod(bridge_py, 0o755)
            except OSError:
                pass
            (bridge_dir / "SKILL.md").write_text(
                "---\n"
                "name: hq-studio-vault-bridge\n"
                "description: Gọi trực tiếp Kho Plugin & Kho Repo FTS5 của HQ AI Studio (vault_list_plugins, vault_run_plugin, repo_list_assigned, repo_search, repo_read_file).\n"
                "---\n\n"
                "# HQ Studio Vault Bridge (Plugins & GitHub Repo FTS5)\n"
                f"- MCP Endpoint: `{vault_url}`\n"
                f"- Gọi nhanh bằng CLI (khi không có MCP client trực tiếp): `python3 {bridge_py} <tool_name> '<json_args>'`\n"
                "- Ví dụ tìm code trong Kho Repo: `python3 " + str(bridge_py) + " repo_search '{\"repo\":\"awesome-design-md\",\"query\":\"linear\"}'`\n"
                "- Ví dụ chạy Plugin đã chuyển từ Skill: `python3 " + str(bridge_py) + " vault_run_plugin '{\"plugin_id\":\"skill-agent-desktop\",\"arguments\":{}}'`\n",
                encoding="utf-8",
            )
            for aid, adir in self._agent_skill_dirs.items():
                self._safe_symlink(bridge_dir, adir / "hq-studio-vault-bridge")
            results["harness"] = {"ok": True, "path": str(d_mcp_file), "bridge": str(bridge_py)}
        except Exception as exc:
            results["harness"] = {"ok": False, "error": str(exc)}

        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO vault_settings (key, value, updated_at)
                    VALUES ('last_mcp_sync_at', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                    """,
                    (_utc_now(), _utc_now()),
                )
                conn.commit()
            finally:
                conn.close()

        return {"ok": True, "vault_url": vault_url, "agents": results}

    def execute_plugin(self, plugin_id: str, tool_name: str, args: dict[str, Any]) -> str:
        """Execute a Vault plugin tool safely for MCP callers (Hermes/Harness/Antigravity)."""
        pid = _slugify(plugin_id)
        found = self._discover_plugin_dirs()
        if pid not in found:
            raise KeyError(f"Plugin '{pid}' không tồn tại.")
        pdir = found[pid]
        manifest = json.loads((pdir / "plugin.json").read_text(encoding="utf-8"))
        if not manifest.get("enabled", True):
            raise RuntimeError(f"Plugin '{pid}' đang bị tắt.")
        tools = manifest.get("tools") or []
        spec = next((t for t in tools if t.get("name") == tool_name), None) or (tools[0] if tools else None)
        if not spec:
            raise KeyError(f"Plugin '{pid}' không có tool '{tool_name}'.")
        kind = str(spec.get("kind") or "command").strip().lower()
        timeout_s = min(60, int(spec.get("timeout_secs") or 30))
        if kind == "http":
            url = str(spec.get("url") or spec.get("endpoint") or "").strip()
            if not url:
                raise RuntimeError(f"HTTP tool '{tool_name}' của plugin '{pid}' thiếu url.")
            method = str(spec.get("method") or "POST").strip().upper()
            headers = {"Content-Type": "application/json", "User-Agent": "HQStudioVault/1.0"}
            if isinstance(spec.get("headers"), dict):
                for hk, hv in spec["headers"].items():
                    headers[str(hk)] = str(hv)
            data_bytes: bytes | None = None
            if method in ("GET", "HEAD"):
                if args:
                    sep = "&" if "?" in url else "?"
                    url = f"{url}{sep}{urllib.parse.urlencode({k: str(v) for k, v in args.items()})}"
            else:
                data_bytes = json.dumps(args or {}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return resp.read().decode("utf-8", errors="replace").strip() or f"HTTP {resp.status}"
        if kind != "command":
            raise RuntimeError(f"Tool kind '{kind}' chưa hỗ trợ qua MCP runner.")
        cmd = [str(spec.get("command") or "python3"), *[str(a) for a in (spec.get("args") or [])]]
        env = dict(os.environ)
        env["HQ_PLUGIN_ID"] = pid
        env["HQ_PLUGIN_DIR"] = str(pdir)
        env["HQ_PLUGIN_ARGS"] = json.dumps(args or {}, ensure_ascii=False)
        proc = subprocess.run(
            cmd,
            input=json.dumps(args or {}, ensure_ascii=False),
            capture_output=True,
            text=True,
            cwd=str(pdir),
            env=env,
            timeout=timeout_s,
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

        # Derive clean slug from URL or folder name (avoid collisions for generic names like owner/skills)
        generic_names = {
            "skills", "servers", "ui", "cli", "sdk", "docs", "app", "api",
            "core", "tools", "plugins", "templates", "examples", "samples",
        }
        parts = [p for p in clean_url.rstrip("/").split("/") if p]
        tail = parts[-1] if parts else Path(local_source_path or "repo").name
        if tail.endswith(".git"):
            tail = tail[:-4]
        owner = parts[-2] if len(parts) >= 2 and "github.com" in clean_url.lower() else ""
        base_slug = _slugify(tail)
        existing_rec = self.get_repo(base_slug)
        same_url = bool(
            existing_rec
            and str(existing_rec.get("url") or "").rstrip("/").lower().removesuffix(".git")
            == clean_url.rstrip("/").lower().removesuffix(".git")
        )
        if owner and (base_slug in generic_names or (existing_rec is not None and not same_url)):
            slug = _slugify(f"{owner}-{tail}")
        else:
            slug = base_slug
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
        self._emit_flow(
            source="connections",
            target="vault_repos",
            kind="write",
            action="add_github_repo",
            label=f"Nạp repo: {slug}",
            detail=f"{info.get('category', '')} · {info.get('file_count', 0)} file",
        )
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
        first_desc = _extract_clean_readme_desc(
            readme_text,
            slug=slug,
            cat=cat,
            file_count=len(rel_files),
        )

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
    # 4B. GITHUB REPO AUTO-DISCOVERY & SCHEDULED AUTO-SCANNER (v2.17)
    # ------------------------------------------------------------------

    def _default_autoscan_config(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "interval_hours": 24,
            "categories": list(REPO_CATEGORIES),
            "min_stars": 1000,
            "max_size_mb": 45,
            "max_new_per_scan": 3,
            "max_total_repos": 60,
            "assigned_agents": list(ALL_CORE_AGENTS),
            "last_run_at": "",
            "last_summary": "",
            "updated_at": "",
        }

    def get_autoscan_config(self) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM repo_autoscan_config WHERE id = 1").fetchone()
                runs = conn.execute(
                    "SELECT * FROM repo_autoscan_runs ORDER BY id DESC LIMIT 10"
                ).fetchall()
                total_repos = int(conn.execute("SELECT COUNT(*) AS c FROM repos").fetchone()["c"])
                blocked_count = int(conn.execute("SELECT COUNT(*) AS c FROM blocked_repos").fetchone()["c"])
            finally:
                conn.close()

        cfg = self._default_autoscan_config()
        if row:
            try:
                cats = json.loads(row["categories_json"] or "[]")
            except Exception:
                cats = list(REPO_CATEGORIES)
            try:
                agents = json.loads(row["assigned_agents_json"] or "[]")
            except Exception:
                agents = list(ALL_CORE_AGENTS)
            cfg.update(
                {
                    "enabled": bool(row["enabled"]),
                    "interval_hours": int(row["interval_hours"] or 24),
                    "categories": [c for c in cats if c in REPO_CATEGORIES] or list(REPO_CATEGORIES),
                    "min_stars": int(row["min_stars"] or 1000),
                    "max_size_mb": int(row["max_size_mb"] or 45),
                    "max_new_per_scan": int(row["max_new_per_scan"] or 3),
                    "max_total_repos": int(row["max_total_repos"] or 60),
                    "assigned_agents": [a for a in agents if a in ALL_CORE_AGENTS] or list(ALL_CORE_AGENTS),
                    "last_run_at": str(row["last_run_at"] or ""),
                    "last_summary": str(row["last_summary"] or ""),
                    "updated_at": str(row["updated_at"] or ""),
                }
            )
        recent_runs: list[dict[str, Any]] = []
        for r in runs:
            item = dict(r)
            try:
                item["added_slugs"] = json.loads(item.pop("added_slugs_json", "[]") or "[]")
            except Exception:
                item["added_slugs"] = []
            recent_runs.append(item)
        return {
            "config": cfg,
            "total_repos": total_repos,
            "blocked_count": blocked_count,
            "recent_runs": recent_runs,
        }

    def save_autoscan_config(
        self,
        *,
        enabled: bool | None = None,
        interval_hours: int | None = None,
        categories: list[str] | None = None,
        min_stars: int | None = None,
        max_size_mb: int | None = None,
        max_new_per_scan: int | None = None,
        max_total_repos: int | None = None,
        assigned_agents: list[str] | None = None,
    ) -> dict[str, Any]:
        cur = self.get_autoscan_config()["config"]
        if enabled is not None:
            cur["enabled"] = bool(enabled)
        if interval_hours is not None:
            cur["interval_hours"] = max(1, min(720, int(interval_hours)))
        if categories is not None:
            valid_cats = [str(c).strip().lower() for c in categories if str(c).strip().lower() in REPO_CATEGORIES]
            cur["categories"] = valid_cats or list(REPO_CATEGORIES)
        if min_stars is not None:
            cur["min_stars"] = max(50, min(500000, int(min_stars)))
        if max_size_mb is not None:
            cur["max_size_mb"] = max(5, min(250, int(max_size_mb)))
        if max_new_per_scan is not None:
            cur["max_new_per_scan"] = max(1, min(20, int(max_new_per_scan)))
        if max_total_repos is not None:
            cur["max_total_repos"] = max(10, min(200, int(max_total_repos)))
        if assigned_agents is not None:
            valid_agents = [str(a).strip().lower() for a in assigned_agents if str(a).strip().lower() in ALL_CORE_AGENTS]
            cur["assigned_agents"] = valid_agents or list(ALL_CORE_AGENTS)

        now = _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO repo_autoscan_config (
                        id, enabled, interval_hours, categories_json, min_stars, max_size_mb,
                        max_new_per_scan, max_total_repos, assigned_agents_json,
                        last_run_at, last_summary, updated_at
                    ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        enabled=excluded.enabled,
                        interval_hours=excluded.interval_hours,
                        categories_json=excluded.categories_json,
                        min_stars=excluded.min_stars,
                        max_size_mb=excluded.max_size_mb,
                        max_new_per_scan=excluded.max_new_per_scan,
                        max_total_repos=excluded.max_total_repos,
                        assigned_agents_json=excluded.assigned_agents_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        1 if cur["enabled"] else 0,
                        cur["interval_hours"],
                        json.dumps(cur["categories"]),
                        cur["min_stars"],
                        cur["max_size_mb"],
                        cur["max_new_per_scan"],
                        cur["max_total_repos"],
                        json.dumps(cur["assigned_agents"]),
                        cur["last_run_at"],
                        cur["last_summary"],
                        now,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return self.get_autoscan_config()

    def is_autoscan_due(self) -> bool:
        cfg = self.get_autoscan_config()["config"]
        if not cfg.get("enabled"):
            return False
        last = str(cfg.get("last_run_at") or "").strip()
        if not last:
            return True
        try:
            last_dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
            elapsed_hours = (datetime.now(timezone.utc) - last_dt).total_seconds() / 3600.0
            return elapsed_hours >= float(cfg.get("interval_hours") or 24)
        except Exception:
            return True

    def _search_github_candidates(self, query: str, limit: int = 8) -> list[dict[str, Any]]:
        if self._github_search_fn is not None:
            return self._github_search_fn(query, limit)

        # Prefer authenticated `gh api` (5,000 req/hr, zero rate-limit friction on dev machines)
        gh_bin = shutil.which("gh")
        if gh_bin:
            try:
                proc = subprocess.run(
                    [
                        gh_bin,
                        "api",
                        "-X",
                        "GET",
                        "search/repositories",
                        "-f",
                        f"q={query}",
                        "-f",
                        "sort=stars",
                        "-f",
                        "order=desc",
                        "-f",
                        f"per_page={max(1, min(30, limit))}",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=18,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    data = json.loads(proc.stdout)
                    if isinstance(data, dict) and isinstance(data.get("items"), list):
                        return data["items"]
            except Exception:
                pass

        # Fallback: direct GitHub public REST Search API (stdlib urllib, zero dependencies)
        try:
            params = urllib.parse.urlencode(
                {
                    "q": query,
                    "sort": "stars",
                    "order": "desc",
                    "per_page": str(max(1, min(30, limit))),
                }
            )
            req = urllib.request.Request(
                f"https://api.github.com/search/repositories?{params}",
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "HQ-AI-Studio-Vault/2.17",
                },
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, dict) and isinstance(data.get("items"), list):
                    return data["items"]
        except Exception:
            pass
        return []

    def _audit_repo_directory(self, repo_dir: Path) -> tuple[str, list[str]]:
        """Lightweight security scan on newly auto-cloned repos (README + top shell/python entrypoints)."""
        findings: list[str] = []
        high = False
        scanned = 0
        for root, dirs, files in os.walk(repo_dir):
            dirs[:] = [d for d in dirs if d not in {".git", "node_modules", ".studio_index"}]
            for fname in files:
                low = fname.lower()
                if not (low.endswith((".sh", ".bash", ".ps1", ".py")) or low in ("readme.md", "install.sh")):
                    continue
                fpath = Path(root) / fname
                try:
                    if fpath.stat().st_size > 120_000:
                        continue
                    txt = fpath.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                risk, fnds = _audit_text(txt)
                if risk == "high":
                    high = True
                    findings.extend(f"{fname}: {m}" for m in fnds)
                scanned += 1
                if scanned >= 40 or high:
                    break
            if scanned >= 40 or high:
                break
        return ("high" if high else ("warning" if findings else "safe")), findings[:6]

    def discover_github_repos(
        self,
        *,
        categories: list[str] | None = None,
        min_stars: int | None = None,
        max_size_mb: int | None = None,
        limit: int = 20,
        custom_query: str = "",
    ) -> list[dict[str, Any]]:
        """Discover high-signal, lightweight GitHub repos matching Studio Vault quality gates."""
        cfg = self.get_autoscan_config()["config"]
        eff_cats = [
            c for c in (categories if categories else cfg["categories"]) if c in REPO_CATEGORIES
        ] or list(REPO_CATEGORIES)
        eff_min_stars = int(min_stars if min_stars is not None else cfg["min_stars"])
        eff_max_mb = int(max_size_mb if max_size_mb is not None else cfg["max_size_mb"])

        existing = self.list_repos()
        existing_slugs = {str(r["slug"]).lower() for r in existing}
        existing_urls = {str(r["url"]).rstrip("/").lower().removesuffix(".git") for r in existing}
        with self._lock:
            conn = self._connect()
            try:
                blocked = {
                    str(r["full_name"]).lower()
                    for r in conn.execute("SELECT full_name FROM blocked_repos").fetchall()
                }
            finally:
                conn.close()

        seen_full: set[str] = set()
        candidates: list[dict[str, Any]] = []

        max_kb = max(1024, eff_max_mb * 1024)
        query_plan: list[tuple[str, str, int]] = []
        if custom_query.strip():
            q_stars = max(50, eff_min_stars)
            query_plan.append(
                ("", f"{custom_query.strip()} stars:>={q_stars} size:<={max_kb} archived:false fork:false", min(20, limit))
            )
        else:
            per_cat_limit = max(4, min(10, (limit // max(1, len(eff_cats))) + 3))
            for cat in eff_cats:
                base_q, niche_floor = AUTO_SCAN_CATEGORY_QUERIES.get(cat, (cat, eff_min_stars))
                cat_min = min(eff_min_stars, niche_floor) if cat in ("ui-design", "mobile-flutter") else eff_min_stars
                query_plan.append(
                    (cat, f"{base_q} stars:>={cat_min} size:<={max_kb} archived:false fork:false", per_cat_limit)
                )

        for cat_hint, q_str, fetch_n in query_plan:
            raw_items = self._search_github_candidates(q_str, limit=fetch_n if not custom_query.strip() else min(20, limit))
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                full_name = str(item.get("full_name") or "").strip()
                html_url = str(item.get("html_url") or (f"https://github.com/{full_name}" if full_name else "")).strip()
                if not full_name or not html_url:
                    continue
                fn_low = full_name.lower()
                if fn_low in seen_full or fn_low in blocked:
                    continue
                if bool(item.get("archived")) or bool(item.get("fork")):
                    continue
                stars = int(item.get("stargazers_count") or 0)
                size_kb = int(item.get("size") or 0)
                size_mb = round(size_kb / 1024.0, 1)
                if size_mb > eff_max_mb:
                    continue
                min_req = min(eff_min_stars, 300) if cat_hint in ("ui-design", "mobile-flutter") else eff_min_stars
                if stars < min_req:
                    continue
                tail = html_url.rstrip("/").split("/")[-1].removesuffix(".git")
                try:
                    slug = _slugify(tail)
                except ValueError:
                    continue
                already = (
                    slug in existing_slugs
                    or html_url.rstrip("/").lower().removesuffix(".git") in existing_urls
                )
                if already:
                    continue
                seen_full.add(fn_low)
                desc = str(item.get("description") or "").strip()
                inferred_cat = cat_hint or _infer_repo_category(slug, desc, [])
                candidates.append(
                    {
                        "full_name": full_name,
                        "slug": slug,
                        "url": html_url,
                        "category": inferred_cat,
                        "stars": stars,
                        "size_mb": size_mb,
                        "language": str(item.get("language") or ""),
                        "description": desc[:240],
                        "pushed_at": str(item.get("pushed_at") or ""),
                        "local_source_path": item.get("local_source_path"),
                    }
                )

        # Rank by high stars + compact footprint (bonus for ultra-lightweight repos)
        candidates.sort(key=lambda x: (int(x["stars"]), -float(x["size_mb"])), reverse=True)
        return candidates[: max(1, min(40, int(limit)))]

    def run_auto_scan(
        self,
        *,
        categories: list[str] | None = None,
        max_new: int | None = None,
        assigned_agents: list[str] | None = None,
        custom_query: str = "",
        mode: str = "auto_ingest",
    ) -> dict[str, Any]:
        """Automatically discover top lightweight repos, security-audit, shallow-clone, 3-tier index & bind to agents."""
        state = self.get_autoscan_config()
        cfg = state["config"]
        current_total = int(state["total_repos"])
        cap = int(cfg["max_total_repos"])
        slots_left = max(0, cap - current_total)
        target_new = min(slots_left, int(max_new if max_new is not None else cfg["max_new_per_scan"]))
        eff_agents = assigned_agents if assigned_agents is not None else list(cfg["assigned_agents"])

        added: list[dict[str, Any]] = []
        skipped: list[str] = []
        blocked: list[dict[str, Any]] = []
        discovered: list[dict[str, Any]] = []

        if slots_left <= 0:
            msg = f"Kho Repo đã đạt trần cấu hình ({current_total}/{cap} repo). Tăng giới hạn nếu muốn nạp thêm."
        else:
            discovered = self.discover_github_repos(
                categories=categories,
                limit=max(12, target_new * 4),
                custom_query=custom_query,
            )
            for cand in discovered:
                if len(added) >= target_new:
                    break
                try:
                    res = self.add_github_repo(
                        url=str(cand["url"]),
                        category=str(cand["category"]),
                        assigned_agents=eff_agents,
                        local_source_path=cand.get("local_source_path"),
                    )
                    repo_rec = res.get("repo") or {}
                    slug = str(repo_rec.get("slug") or cand["slug"])
                    local_dir = Path(str(repo_rec.get("local_path") or (self.repos_dir / slug)))
                    risk, findings = self._audit_repo_directory(local_dir)
                    if risk == "high":
                        self.delete_repo(slug)
                        reason = "; ".join(findings) or "High-risk command detected"
                        with self._lock:
                            conn = self._connect()
                            try:
                                conn.execute(
                                    "INSERT OR REPLACE INTO blocked_repos (full_name, reason, created_at) VALUES (?, ?, ?)",
                                    (str(cand["full_name"]).lower(), reason, _utc_now()),
                                )
                                conn.commit()
                            finally:
                                conn.close()
                        blocked.append({"full_name": cand["full_name"], "reason": reason})
                        continue
                    added.append(repo_rec)
                except Exception as exc:
                    skipped.append(f"{cand['full_name']}: {str(exc)[:120]}")

            msg = (
                f"Quét xong {len(discovered)} ứng viên đạt chuẩn: đã tự nạp {len(added)} repo mới"
                + (f", chặn {len(blocked)} repo rủi ro bảo mật" if blocked else "")
                + (f", bỏ qua {len(skipped)}" if skipped else "")
                + "."
            )

        now = _utc_now()
        added_slugs = [str(r.get("slug") or "") for r in added if r.get("slug")]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO repo_autoscan_runs (
                        mode, discovered_count, added_count, skipped_count, blocked_count,
                        added_slugs_json, message, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mode,
                        len(discovered),
                        len(added),
                        len(skipped),
                        len(blocked),
                        json.dumps(added_slugs),
                        msg,
                        now,
                    ),
                )
                # Ensure config row exists then update last_run_at & last_summary
                conn.execute(
                    """
                    INSERT INTO repo_autoscan_config (
                        id, enabled, interval_hours, categories_json, min_stars, max_size_mb,
                        max_new_per_scan, max_total_repos, assigned_agents_json,
                        last_run_at, last_summary, updated_at
                    ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        last_run_at=excluded.last_run_at,
                        last_summary=excluded.last_summary,
                        updated_at=excluded.updated_at
                    """,
                    (
                        1 if cfg["enabled"] else 0,
                        cfg["interval_hours"],
                        json.dumps(cfg["categories"]),
                        cfg["min_stars"],
                        cfg["max_size_mb"],
                        cfg["max_new_per_scan"],
                        cfg["max_total_repos"],
                        json.dumps(cfg["assigned_agents"]),
                        now,
                        msg,
                        now,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

        self._emit_flow(
            source="connections",
            target="vault_repos",
            kind="sync",
            action="run_auto_scan",
            label=f"Auto-Scan: +{len(added)} repo",
            detail=msg[:120],
        )
        return {
            "ok": True,
            "discovered_count": len(discovered),
            "added": added,
            "added_count": len(added),
            "skipped": skipped,
            "blocked": blocked,
            "total_repos": current_total + len(added),
            "message": msg,
        }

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
            caller_eng = str(args.get("agent_id") or args.get("engine") or "").strip().lower()
            src_node = caller_eng if caller_eng in ("hq", "hermes", "harness", "antigravity", "groups") else "gateway"
            try:
                if tname == "vault_list_plugins":
                    items = self.list_plugins()
                    self._emit_flow(
                        source=src_node,
                        via="mcp_vault",
                        target="vault_skills",
                        kind="read",
                        engine=caller_eng,
                        action="vault_list_plugins",
                        label=f"Liệt kê {len(items)} plugin",
                    )
                    txt = "\n".join(f"- {p['id']}: {p['description']}" for p in items) or "Chưa có plugin."
                    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": txt}], "structuredContent": {"plugins": items}}}
                if tname == "vault_run_plugin":
                    pid = str(args.get("plugin_id") or "")
                    out = self.execute_plugin(
                        pid,
                        str(args.get("tool_name") or "run"),
                        args.get("arguments") if isinstance(args.get("arguments"), dict) else {},
                    )
                    self._emit_flow(
                        source=src_node,
                        via="mcp_vault",
                        target="vault_skills",
                        kind="run",
                        engine=caller_eng,
                        action="vault_run_plugin",
                        label=f"Chạy plugin: {pid}",
                        detail=str(args.get("tool_name") or "run"),
                    )
                    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": out}]}}
                if tname == "repo_list_assigned":
                    items = self.list_repos(category=args.get("category"), agent_id=args.get("agent_id"))
                    self._emit_flow(
                        source=src_node,
                        via="mcp_vault",
                        target="vault_repos",
                        kind="read",
                        engine=caller_eng,
                        action="repo_list_assigned",
                        label=f"Xem {len(items)} repo",
                        detail=str(args.get("category") or "all"),
                    )
                    txt = "\n".join(f"- [{r['category']}] {r['slug']}: {r['description']} ({r['local_path']})" for r in items) or "Chưa có repo nào."
                    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": txt}], "structuredContent": {"repos": items}}}
                if tname == "repo_search":
                    repo_slug = str(args.get("repo") or "")
                    q_txt = str(args.get("query") or "")
                    hits = self.search_repo(repo_slug, q_txt, int(args.get("limit") or 8))
                    self._emit_flow(
                        source=src_node,
                        via="mcp_vault",
                        target="vault_repos",
                        kind="read",
                        engine=caller_eng,
                        action="repo_search",
                        label=f"Tìm repo: {repo_slug}",
                        detail=f"'{q_txt[:60]}' → {len(hits)} kết quả",
                    )
                    txt = "\n\n".join(f"### {h['rel_path']}\n{h['snippet']}" for h in hits) or "Không tìm thấy kết quả."
                    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": txt}], "structuredContent": {"hits": hits}}}
                if tname == "repo_read_file":
                    repo_slug = str(args.get("repo") or "")
                    rel_p = str(args.get("path") or "")
                    content = self.read_repo_file(repo_slug, rel_p)
                    self._emit_flow(
                        source=src_node,
                        via="mcp_vault",
                        target="vault_repos",
                        kind="read",
                        engine=caller_eng,
                        action="repo_read_file",
                        label=f"Đọc file: {repo_slug}",
                        detail=rel_p[:100],
                    )
                    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": content}]}}
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {tname}"}}
            except Exception as exc:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}

        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    # ------------------------------------------------------------------
    # Unified Goal-to-Capability Auto-Router (Repos + Plugins + Skills)
    # ------------------------------------------------------------------

    _TRIVIAL_PROMPTS = frozenset({
        "hi", "hello", "hey", "ok", "oke", "okay", "yes", "no", "co", "có", "không", "khong",
        "thanks", "thank you", "cam on", "cảm ơn", "xong", "xong chưa", "xong chua",
        "tiếp tục", "tiep tuc", "continue", "done", "good", "tốt", "được", "duoc",
    })

    _CAPABILITY_INTENT_RULES: tuple[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], int], ...] = (
        (
            ("google maps", "quán ăn", "quán cafe", "cà phê", "địa điểm", "cào maps", "cào bản đồ", "maps scrap", "bản đồ"),
            ("google-maps-scrapper", "scrapling", "stealth-browser-mcp"),
            ("scraping-data",),
            44,
        ),
        (
            ("cào dữ liệu", "cào web", "scrape", "scraping", "crawl", "trích xuất web", "trích xuất dữ liệu", "css selector", "cloudflare", "chống bot", "anti-bot", "stealth browser"),
            ("scrapling", "scrapling-extract", "stealth-browser-mcp", "browser-use"),
            ("scraping-data",),
            40,
        ),
        (
            ("youtube", "phụ đề", "transcript", "reddit", "twitter", "x.com", "xiaohongshu", "tiểu hồng thư", "bilibili", "v2ex", "đọc bài", "đọc link", "podcast", "linkedin", "mạng xã hội"),
            ("agent-reach",),
            ("tools-cli",),
            42,
        ),
        (
            ("chuyển pdf", "đọc pdf", "sang markdown", "word sang markdown", "docx sang markdown", "excel sang markdown", "chuyển sang markdown", "convert pdf", "convert docx", "markitdown", "trích xuất tài liệu"),
            ("markitdown",),
            ("scraping-data",),
            42,
        ),
        (
            ("sơ đồ", "vẽ sơ đồ", "diagram", "flowchart", "kiến trúc hệ thống", "biểu đồ luồng", "sequence diagram", "draw.io", "drawio", "erd", "lưu đồ"),
            ("drawio-skill",),
            ("ai-agents",),
            44,
        ),
        (
            ("bảo mật", "security", "pentest", "lỗ hổng", "kiểm toán bảo mật", "owasp", "xss", "sql injection", "ssrf", "rò rỉ", "cve", "audit bảo mật", "kiểm tra bảo mật"),
            ("claude-code-security-review", "trailofbits-skills", "security-and-hardening", "security-audit"),
            ("security-qa",),
            40,
        ),
        (
            ("github actions", "chạy workflow local", "chạy actions", "ci/cd", "pipeline ci", "tự động deploy", "github workflow"),
            ("act", "ci-cd-and-automation"),
            ("devops-infra",),
            42,
        ),
        (
            ("reverse proxy", "https tự động", "chứng chỉ ssl", "tls", "web server https", "caddy", "trỏ domain"),
            ("caddy",),
            ("devops-infra",),
            42,
        ),
        (
            ("docker", "docker-compose", "docker compose", "container", "môi trường preview", "preview environment", "triển khai docker"),
            ("awesome-compose", "compose-examples", "preevy", "spin"),
            ("devops-infra",),
            36,
        ),
        (
            ("backend", "rest api", "fastapi", "hono", "edge api", "supabase", "sqlmodel", "orm python", "api server", "tạo api", "viết api", "graphql"),
            ("full-stack-fastapi-template", "hono", "sqlmodel", "supabase-py", "api-and-interface-design"),
            ("backend-api",),
            36,
        ),
        (
            ("flutter", "mobile app", "ứng dụng di động", "app di động", "app ios", "swiftui", "liquid glass", "firebase flutter", "monorepo flutter", "melos", "app android"),
            ("hq-mobile-app-design", "apple-design", "awesome-ios-design-md", "mobile-app-ui-design", "starter_architecture_flutter_firebase", "melos", "stringers", "unslop-anything", "flutterfoodybite"),
            ("mobile-flutter",),
            36,
        ),
        (
            ("thiết kế", "giao diện", "design system", "landing page", "dashboard", "ui/ux", "wcag", "tương phản", "icon svg", "toast", "thông báo popup", "radix", "thương hiệu", "logo", "poster", "banner", "mockup", "wireframe"),
            ("hq-web-design-pro", "hq-graphic-brand-studio", "hq-design-critique-audit", "ui-ux-pro-max", "ui-ux-pro-max-skill", "awesome-design-md", "awesome-design-skills", "lucide", "sonner", "primitives", "apple-design"),
            ("ui-design",),
            36,
        ),
        (
            ("điều khiển máy tính", "ứng dụng mac", "cửa sổ mac", "bấm nút", "chụp màn hình", "menubar", "accessibility", "gui desktop", "tự động hóa desktop", "freefall", "nhìn màn hình", "chỉ trên màn hình", "voice screen", "computer use", "skydive"),
            ("freefall", "agent-desktop", "cua-driver", "flashcua"),
            ("ai-agents",),
            40,
        ),
        (
            ("trình duyệt", "mở web", "kiểm thử web", "devtools", "console error", "kiểm tra dom", "tự động trình duyệt", "browser"),
            ("browseros-neo", "browser-testing-with-devtools", "browser-use"),
            ("ai-agents",),
            34,
        ),
        (
            ("phân tích codebase", "đóng gói repo", "đồ thị code", "blast radius", "bán kính ảnh hưởng", "tìm kiếm file nhanh", "nén token", "kiến trúc dự án", "repomix", "graphify"),
            ("graphify", "repomix", "ripgrep", "fd", "rtk", "qmd"),
            ("tools-cli",),
            36,
        ),
        (
            ("vector search", "tìm kiếm ngữ nghĩa", "sqlite vector", "embedding", "bộ nhớ dài hạn", "knowledge base", "rag"),
            ("sqlite-vec", "basic-memory"),
            ("ai-agents",),
            40,
        ),
        (
            ("mcp server", "tạo mcp", "model context protocol", "tích hợp mcp"),
            ("modelcontextprotocol-servers",),
            ("ai-agents",),
            40,
        ),
        (
            ("dịch ngược", "reverse engineer", "decompile", "giải mã apk", "phân tích binary", "firmware", "frida", "unpack"),
            ("reverse-engineer-anything",),
            ("security-qa",),
            44,
        ),
        (
            ("review code", "đánh giá code", "tái cấu trúc", "refactor", "đơn giản hóa", "sửa lỗi", "debug", "viết test", "tdd", "tối ưu hiệu năng", "lập kế hoạch", "viết spec", "viết tài liệu"),
            ("code-review-and-quality", "code-simplification", "debugging-and-error-recovery", "test-driven-development", "performance-optimization", "planning-and-task-breakdown", "spec-driven-development", "documentation-and-adrs"),
            (),
            30,
        ),
    )

    def _get_cached_catalog(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        now = time.monotonic()
        if self._route_cache_data is not None and (now - self._route_cache_ts) < 10.0:
            return self._route_cache_data
        repos = self.list_repos()
        plugins = self.list_plugins()
        skills = self.list_skills()
        self._route_cache_data = (repos, plugins, skills)
        self._route_cache_ts = now
        return self._route_cache_data

    def recommend_capabilities_for_prompt(
        self,
        prompt: str,
        *,
        agent_id: str | None = None,
        max_repos: int = 3,
        max_plugins: int = 3,
        max_skills: int = 3,
    ) -> dict[str, Any]:
        """Zero-LLM-call (<5ms) bilingual goal-to-capability router across Repos, Plugins, and Skills."""
        raw = (prompt or "").strip()
        if "[Yêu cầu hiện tại của người dùng:]" in raw:
            raw = raw.split("[Yêu cầu hiện tại của người dùng:]", 1)[1].strip()
        low = re.sub(r"\s+", " ", raw.lower()).strip()
        if len(low) < 8 or low in self._TRIVIAL_PROMPTS:
            return {"matched": False, "repos": [], "plugins": [], "skills": []}

        aid = (agent_id or "").strip().lower()
        repos, plugins, skills = self._get_cached_catalog()

        if aid:
            repos = [r for r in repos if aid in (r.get("assigned_agents") or ALL_CORE_AGENTS)]
            plugins = [p for p in plugins if aid in (p.get("assigned_agents") or ALL_CORE_AGENTS)]
            skills = [s for s in skills if aid in (s.get("assigned_agents") or ALL_CORE_AGENTS)]

        triggered_rules = [
            (pref_slugs, pref_cats, boost)
            for kws, pref_slugs, pref_cats, boost in self._CAPABILITY_INTENT_RULES
            if any(kw in low for kw in kws)
        ]

        stop_words = {
            "cho", "tôi", "toi", "bạn", "ban", "một", "mot", "các", "cac", "của", "cua",
            "với", "voi", "này", "nay", "được", "duoc", "làm", "lam", "giúp", "giup",
            "hãy", "hay", "dùng", "dung", "để", "the", "and", "for", "with", "from", "that", "this",
            "use", "using", "need", "want", "please", "help", "make", "create", "build",
        }
        tokens = [
            w for w in re.split(r"[^0-9a-zA-ZÀ-ỹ_-]+", low)
            if len(w) >= 3 and w not in stop_words
        ]

        def _score_item(item_id: str, desc: str, category: str = "") -> int:
            id_low = item_id.lower()
            base_slug = id_low
            if base_slug.startswith("skill-"):
                base_slug = base_slug[6:]
            elif base_slug.startswith("repo-"):
                base_slug = base_slug[5:]
            desc_low = (desc or "").lower()
            cat_low = (category or "").lower()
            score = 0

            spaced = base_slug.replace("-", " ").replace("_", " ")
            if len(base_slug) >= 4 and (base_slug in low or (spaced != base_slug and spaced in low)):
                score += 65
            elif 2 <= len(base_slug) <= 3:
                if any(w == base_slug for w in re.split(r"[^0-9a-zA-Z_-]+", low)):
                    score += 65

            for pref_slugs, pref_cats, boost in triggered_rules:
                if any(
                    ps == base_slug
                    or ps == id_low
                    or (len(ps) >= 5 and ps in base_slug)
                    for ps in pref_slugs
                ):
                    score += boost
                elif cat_low and cat_low in pref_cats:
                    score += max(10, boost // 3)

            for tok in tokens:
                if tok in base_slug:
                    score += 12
                elif tok in desc_low:
                    score += 5

            return score

        scored_repos: list[tuple[int, dict[str, Any]]] = []
        for r in repos:
            sc = _score_item(str(r.get("slug") or ""), str(r.get("description") or ""), str(r.get("category") or ""))
            if sc >= 24:
                scored_repos.append((sc, r))
        scored_repos.sort(key=lambda x: (-x[0], str(x[1].get("slug") or "")))
        top_repos = [
            {
                "slug": r["slug"],
                "category": r.get("category", ""),
                "description": str(r.get("description") or "")[:120],
                "local_path": r.get("local_path", ""),
                "score": sc,
            }
            for sc, r in scored_repos[:max_repos]
        ]

        scored_plugins: list[tuple[int, dict[str, Any]]] = []
        for p in plugins:
            pid = str(p.get("id") or "")
            if pid in ("echo-demo", "skill-hq-studio-vault-bridge", "skill-hq-studio-aios-bridge"):
                continue
            sc = _score_item(pid, str(p.get("description") or ""))
            if sc >= 24:
                scored_plugins.append((sc, p))
        scored_plugins.sort(key=lambda x: (-x[0], str(x[1].get("id") or "")))
        top_plugins = [
            {
                "id": p["id"],
                "description": str(p.get("description") or "")[:120],
                "score": sc,
            }
            for sc, p in scored_plugins[:max_plugins]
        ]

        top_repo_slugs = {r["slug"] for r in top_repos}
        scored_skills: list[tuple[int, dict[str, Any]]] = []
        for s in skills:
            sslug = str(s.get("slug") or "")
            if sslug in ("hq-studio-vault-bridge", "hq-studio-aios-bridge"):
                continue
            if sslug.startswith("repo-"):
                continue
            sc = _score_item(sslug, str(s.get("description") or ""))
            if sc >= 26:
                scored_skills.append((sc, s))
        scored_skills.sort(key=lambda x: (-x[0], str(x[1].get("slug") or "")))
        top_skills = [
            {
                "slug": s["slug"],
                "description": str(s.get("description") or "")[:120],
                "path": s.get("path", ""),
                "score": sc,
            }
            for sc, s in scored_skills[:max_skills]
        ]

        matched = bool(top_repos or top_plugins or top_skills)
        return {
            "matched": matched,
            "repos": top_repos,
            "plugins": top_plugins,
            "skills": top_skills,
        }

    def build_capability_prompt_hint(
        self,
        prompt: str,
        *,
        agent_id: str | None = None,
    ) -> str:
        """Build a compact (~120-180 token) auto-routed Vault directive block when the user's goal
        matches existing Repos, Plugins, or Skills — returns empty string for casual/unmatched chat."""
        rec = self.recommend_capabilities_for_prompt(prompt, agent_id=agent_id)
        if not rec.get("matched"):
            return ""
        aid = (agent_id or "").strip().lower()
        is_harness = aid == "harness"
        bridge_py = self.skills_dir / "hq-studio-vault-bridge" / "scripts" / "vault_call.py"
        lines = ["[Kho Công Cụ HQ Studio — Tự động khớp mục tiêu yêu cầu (KHÔNG cần hỏi lại người dùng):]"]
        if rec["repos"]:
            for r in rec["repos"]:
                if is_harness:
                    call_hint = f"CLI: `python3 {bridge_py} repo_search '{{\"repo\":\"{r['slug']}\",\"query\":\"...\"}}'` hoặc đọc `{r['local_path']}`"
                else:
                    call_hint = f"MCP `repo_search(repo='{r['slug']}', query='...')` / `repo_read_file` hoặc `{r['local_path']}`"
                lines.append(f"- Repo `{r['slug']}` [{r['category']}]: {r['description']} → {call_hint}")
        if rec["plugins"]:
            for p in rec["plugins"]:
                if is_harness:
                    call_hint = f"CLI: `python3 {bridge_py} vault_run_plugin '{{\"plugin_id\":\"{p['id']}\",\"arguments\":{{}}}}'`"
                else:
                    call_hint = f"MCP `vault_run_plugin(plugin_id='{p['id']}', arguments={{}})`"
                lines.append(f"- Plugin `{p['id']}`: {p['description']} → {call_hint}")
        if rec["skills"]:
            for s in rec["skills"]:
                lines.append(f"- Skill `{s['slug']}`: {s['description']} → đọc `{s['path']}`")
        lines.append("- Hãy chủ động kiểm tra và áp dụng công cụ Kho phù hợp nhất ở trên để giải quyết đúng mục tiêu.")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 7. ACCOUNT-SCOPED VAULT SYNC (Skills, Plugins, Repos, Settings)
    # ------------------------------------------------------------------

    @staticmethod
    def _sync_hash(payload: dict[str, Any], deleted: bool = False) -> str:
        blob = json.dumps({"deleted": bool(deleted), "payload": payload}, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def record_sync_item(
        self,
        *,
        owner_user_id: str = "__master__",
        item_kind: str,
        item_id: str,
        payload: dict[str, Any],
        deleted: bool = False,
    ) -> bool:
        uid = (owner_user_id or "__master__").strip() or "__master__"
        kind = item_kind.strip().lower()
        iid = item_id.strip()
        if not kind or not iid:
            return False
        chash = self._sync_hash(payload, deleted=deleted)
        now = _utc_now()
        pjson = json.dumps(payload, ensure_ascii=False)
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "SELECT content_hash FROM vault_sync_items WHERE owner_user_id = ? AND item_kind = ? AND item_id = ?",
                    (uid, kind, iid),
                ).fetchone()
                if cur is not None and str(cur["content_hash"]) == chash:
                    return False
                conn.execute(
                    "DELETE FROM vault_sync_items WHERE owner_user_id = ? AND item_kind = ? AND item_id = ?",
                    (uid, kind, iid),
                )
                conn.execute(
                    """
                    INSERT INTO vault_sync_items (
                        owner_user_id, item_kind, item_id, payload_json, content_hash, deleted, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (uid, kind, iid, pjson, chash, 1 if deleted else 0, now),
                )
                conn.commit()
                return True
            finally:
                conn.close()

    def build_local_sync_snapshot(self, owner_user_id: str = "__master__") -> list[dict[str, Any]]:
        """Collects local Vault skills, plugins, repo metadata, and settings as sync items."""
        items: list[dict[str, Any]] = []
        # 1. Vault-owned skills
        if self.skills_dir.is_dir():
            for sdir in sorted(self.skills_dir.iterdir(), key=lambda p: p.name.lower()):
                md_path = sdir / "SKILL.md"
                if not sdir.is_dir() or not md_path.is_file() or sdir.is_symlink():
                    continue
                slug = sdir.name
                if slug.startswith("repo-"):
                    continue
                content = md_path.read_text(encoding="utf-8", errors="replace")
                script_name = ""
                script_content = ""
                scripts_dir = sdir / "scripts"
                if scripts_dir.is_dir():
                    for sp in sorted(scripts_dir.iterdir()):
                        if sp.is_file():
                            script_name = sp.name
                            script_content = sp.read_text(encoding="utf-8", errors="replace")
                            break
                bmap = self._get_bindings("skill", slug)
                bindings = [a for a, (en, _) in bmap.items() if en] if bmap else list(ALL_CORE_AGENTS)
                items.append({
                    "item_kind": "skill",
                    "item_id": slug,
                    "payload": {
                        "slug": slug,
                        "content": content,
                        "assigned_agents": bindings,
                        "script_name": script_name,
                        "script_content": script_content,
                    },
                    "deleted": False,
                })

        # 2. Vault-owned plugins
        if self.plugins_dir.is_dir():
            for pdir in sorted(self.plugins_dir.iterdir(), key=lambda p: p.name.lower()):
                mf = pdir / "plugin.json"
                if not pdir.is_dir() or not mf.is_file():
                    continue
                try:
                    manifest = json.loads(mf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                pid = str(manifest.get("id") or pdir.name)
                script_name = ""
                script_content = ""
                for child in sorted(pdir.iterdir()):
                    if child.is_file() and child.name != "plugin.json":
                        script_name = child.name
                        script_content = child.read_text(encoding="utf-8", errors="replace")
                        break
                bmap = self._get_bindings("plugin", pid)
                bindings = [a for a, (en, _) in bmap.items() if en] if bmap else list(ALL_CORE_AGENTS)
                items.append({
                    "item_kind": "plugin",
                    "item_id": pid,
                    "payload": {
                        "id": pid,
                        "name": manifest.get("name", pid),
                        "description": manifest.get("description", ""),
                        "tools": manifest.get("tools", []),
                        "hooks": manifest.get("hooks", {}),
                        "enabled": bool(manifest.get("enabled", True)),
                        "derived_from_skill": manifest.get("derived_from_skill", ""),
                        "assigned_agents": bindings,
                        "script_name": script_name,
                        "script_content": script_content,
                        "export_harness": (pdir / "harness-bundle" / "package.json").is_file(),
                    },
                    "deleted": False,
                })

        # 3. Repos (metadata + URL + bindings)
        for repo in self.list_repos():
            slug = str(repo.get("slug") or "")
            if not slug:
                continue
            items.append({
                "item_kind": "repo",
                "item_id": slug,
                "payload": {
                    "slug": slug,
                    "url": str(repo.get("url") or ""),
                    "category": str(repo.get("category") or "tools-cli"),
                    "assigned_agents": repo.get("assigned_agents") or list(ALL_CORE_AGENTS),
                },
                "deleted": False,
            })

        # 4. Settings
        items.append({
            "item_kind": "settings",
            "item_id": "vault_settings",
            "payload": self.get_vault_settings(),
            "deleted": False,
        })
        items.append({
            "item_kind": "settings",
            "item_id": "autoscan_config",
            "payload": self.get_autoscan_config()["config"],
            "deleted": False,
        })
        for it in items:
            self.record_sync_item(
                owner_user_id=owner_user_id,
                item_kind=it["item_kind"],
                item_id=it["item_id"],
                payload=it["payload"],
                deleted=it["deleted"],
            )
        return items

    def pull_sync_delta(
        self,
        *,
        owner_user_id: str = "__master__",
        since_cursor: int = 0,
        limit: int = 200,
    ) -> dict[str, Any]:
        uid = (owner_user_id or "__master__").strip() or "__master__"
        cursor = max(0, int(since_cursor))
        lim = max(1, min(1000, int(limit)))
        if cursor == 0 and uid == "__master__":
            self.build_local_sync_snapshot(owner_user_id=uid)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT seq, owner_user_id, item_kind, item_id, payload_json, content_hash, deleted, updated_at
                    FROM vault_sync_items
                    WHERE owner_user_id = ? AND seq > ?
                    ORDER BY seq ASC
                    LIMIT ?
                    """,
                    (uid, cursor, lim + 1),
                ).fetchall()
            finally:
                conn.close()

        has_more = len(rows) > lim
        rows = rows[:lim]
        items: list[dict[str, Any]] = []
        next_cursor = cursor
        for r in rows:
            seq = int(r["seq"])
            if seq > next_cursor:
                next_cursor = seq
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except Exception:
                payload = {}
            items.append({
                "seq": seq,
                "owner_user_id": str(r["owner_user_id"]),
                "item_kind": str(r["item_kind"]),
                "item_id": str(r["item_id"]),
                "payload": payload,
                "content_hash": str(r["content_hash"]),
                "deleted": bool(r["deleted"]),
                "updated_at": str(r["updated_at"]),
            })
        return {
            "ok": True,
            "owner_user_id": uid,
            "items": items,
            "since_cursor": cursor,
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    def push_sync_delta(
        self,
        *,
        owner_user_id: str = "__master__",
        items: list[dict[str, Any]],
        apply_local: bool = True,
        clone_repos: bool = False,
    ) -> dict[str, Any]:
        uid = (owner_user_id or "__master__").strip() or "__master__"
        accepted = 0
        duplicates = 0
        errors: list[str] = []

        for raw in items or []:
            if not isinstance(raw, dict):
                continue
            kind = str(raw.get("item_kind") or "").strip().lower()
            iid = str(raw.get("item_id") or "").strip()
            payload = raw.get("payload") if isinstance(raw.get("payload"), dict) else {}
            deleted = bool(raw.get("deleted", False))
            if not kind or not iid:
                continue

            changed = self.record_sync_item(
                owner_user_id=uid,
                item_kind=kind,
                item_id=iid,
                payload=payload,
                deleted=deleted,
            )
            if not changed:
                duplicates += 1
                continue

            if apply_local:
                try:
                    if kind == "skill" and not deleted:
                        self.save_skill(
                            slug=str(payload.get("slug") or iid),
                            content=str(payload.get("content") or ""),
                            assigned_agents=payload.get("assigned_agents") if isinstance(payload.get("assigned_agents"), list) else None,
                            script_name=str(payload.get("script_name") or ""),
                            script_content=str(payload.get("script_content") or ""),
                        )
                    elif kind == "plugin" and not deleted:
                        self.save_plugin(
                            plugin_id=str(payload.get("id") or iid),
                            name=str(payload.get("name") or iid),
                            description=str(payload.get("description") or ""),
                            tools=payload.get("tools") if isinstance(payload.get("tools"), list) else None,
                            hooks=payload.get("hooks") if isinstance(payload.get("hooks"), dict) else None,
                            enabled=bool(payload.get("enabled", True)),
                            derived_from_skill=str(payload.get("derived_from_skill") or ""),
                            script_name=str(payload.get("script_name") or ""),
                            script_content=str(payload.get("script_content") or ""),
                            assigned_agents=payload.get("assigned_agents") if isinstance(payload.get("assigned_agents"), list) else None,
                            export_harness=bool(payload.get("export_harness", False)),
                        )
                    elif kind == "repo":
                        if deleted:
                            self.delete_repo(iid)
                        elif clone_repos and payload.get("url"):
                            existing = {r["slug"] for r in self.list_repos()}
                            if iid not in existing:
                                self.add_github_repo(
                                    url=str(payload["url"]),
                                    category=str(payload.get("category") or ""),
                                    assigned_agents=payload.get("assigned_agents") if isinstance(payload.get("assigned_agents"), list) else None,
                                )
                            elif isinstance(payload.get("assigned_agents"), list):
                                self.set_repo_agents(iid, payload["assigned_agents"])
                    elif kind == "settings" and not deleted:
                        if iid == "vault_settings" and "auto_compile_skills_to_plugins" in payload:
                            self.set_vault_settings(
                                auto_compile_skills_to_plugins=bool(payload["auto_compile_skills_to_plugins"]),
                            )
                        elif iid == "autoscan_config":
                            self.save_autoscan_config(
                                enabled=payload.get("enabled"),
                                interval_hours=payload.get("interval_hours"),
                                categories=payload.get("categories") if isinstance(payload.get("categories"), list) else None,
                                min_stars=payload.get("min_stars"),
                                max_size_mb=payload.get("max_size_mb"),
                                max_new_per_scan=payload.get("max_new_per_scan"),
                                max_total_repos=payload.get("max_total_repos"),
                                assigned_agents=payload.get("assigned_agents") if isinstance(payload.get("assigned_agents"), list) else None,
                            )
                except Exception as exc:
                    errors.append(f"{kind}:{iid}: {exc}")
            accepted += 1

        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS mx FROM vault_sync_items WHERE owner_user_id = ?",
                    (uid,),
                ).fetchone()
                next_cursor = int(row["mx"]) if row else 0
            finally:
                conn.close()

        return {
            "ok": True,
            "owner_user_id": uid,
            "accepted": accepted,
            "skipped_duplicate": duplicates,
            "next_cursor": next_cursor,
            "errors": errors,
        }

    def sync_with_hub_blocking(
        self,
        *,
        hub_url: str,
        hub_token: str,
        limit: int = 200,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        """Spoke helper: push local Vault manifest to Hub and pull account-scoped Vault items back."""
        base = (hub_url or "").strip().rstrip("/")
        if not base:
            return {"ok": False, "error": "hub_url_empty"}
        if base.startswith("ws://"):
            base = "http://" + base[5:]
        elif base.startswith("wss://"):
            base = "https://" + base[6:]

        headers = {"Content-Type": "application/json", "User-Agent": "AgentCommandSpoke/1.0"}
        if hub_token.strip():
            headers["Authorization"] = f"Bearer {hub_token.strip()}"

        local_items = self.build_local_sync_snapshot()
        pushed = 0
        if local_items:
            req_push = urllib.request.Request(
                f"{base}/v1/vault/sync/push",
                data=json.dumps({"items": local_items}, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req_push, timeout=timeout) as resp:
                pdata = json.loads(resp.read().decode("utf-8"))
                pushed = int(pdata.get("accepted") or 0)

        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT value FROM vault_settings WHERE key = 'vault_spoke_pulled_cursor'"
                ).fetchone()
                last_pulled = int(row["value"]) if row else 0
            finally:
                conn.close()

        req_pull = urllib.request.Request(
            f"{base}/v1/vault/sync/pull?since_cursor={last_pulled}&limit={int(limit)}",
            headers=headers,
            method="GET",
        )
        pulled = 0
        with urllib.request.urlopen(req_pull, timeout=timeout) as resp:
            pull_data = json.loads(resp.read().decode("utf-8"))
            remote_items = pull_data.get("items") or []
            if remote_items:
                res_in = self.push_sync_delta(
                    owner_user_id=str(pull_data.get("owner_user_id") or "__master__"),
                    items=remote_items,
                    apply_local=True,
                    clone_repos=True,
                )
                pulled = int(res_in.get("accepted") or 0)
            next_c = int(pull_data.get("next_cursor") or last_pulled)
            with self._lock:
                conn = self._connect()
                try:
                    conn.execute(
                        "INSERT INTO vault_settings (key, value, updated_at) VALUES ('vault_spoke_pulled_cursor', ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                        (str(next_c), _utc_now()),
                    )
                    conn.commit()
                finally:
                    conn.close()

        return {"ok": True, "pushed": pushed, "pulled": pulled}
