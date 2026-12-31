from __future__ import annotations

import json
import os
import secrets
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mask(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "•" * len(s)
    return f"{s[:4]}••••{s[-4:]}"


class StudioOpsHub:
    """Unified Connections & Routines Hub bridging Hermes Agent (~/.hermes) and HQ Agent (~/.agent-command)."""

    def __init__(self, state_dir: Path, *, hermes_home: Path | None = None) -> None:
        self._state_dir = Path(state_dir)
        self._hermes_home = Path(hermes_home or (Path.home() / ".hermes"))
        self._hq_cfg_path = self._state_dir / "hq_agent.json"
        self._hq_db_path = self._state_dir / "hq_agent.db"
        self._hermes_cron_path = self._hermes_home / "cron" / "jobs.json"
        self._connections_path = self._state_dir / "studio_vault" / "connections.json"
        self._connections_path.parent.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # 1. UNIFIED CONNECTIONS (HQ Agent Bridges + MCP Servers + Hermes Integrations)
    # ------------------------------------------------------------------

    def _load_hq_config(self) -> dict[str, Any]:
        if not self._hq_cfg_path.is_file():
            return {}
        try:
            data = json.loads(self._hq_cfg_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_hq_config(self, cfg: dict[str, Any]) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._hq_cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def list_connections(self) -> list[dict[str, Any]]:
        hq_cfg = self._load_hq_config()
        bridges = hq_cfg.get("bridges") if isinstance(hq_cfg.get("bridges"), dict) else {}
        tg_tok = str(bridges.get("telegram_bot_token") or "")
        dc_url = str(bridges.get("discord_webhook_url") or "")

        items: list[dict[str, Any]] = [
            {
                "id": "hq-telegram",
                "name": "Telegram Bot (HQ Agent)",
                "kind": "telegram",
                "engine": "hq",
                "configured": bool(tg_tok.strip()),
                "enabled": bool(bridges.get("telegram_enabled", False) and tg_tok.strip()),
                "summary": _mask(tg_tok) or "Chưa cấu hình Bot Token",
                "chat_id": str(bridges.get("telegram_chat_id") or ""),
            },
            {
                "id": "hq-discord",
                "name": "Discord Webhook (HQ Agent)",
                "kind": "discord",
                "engine": "hq",
                "configured": bool(dc_url.strip()),
                "enabled": bool(bridges.get("discord_enabled", False) and dc_url.strip()),
                "summary": _mask(dc_url) or "Chưa cấu hình Webhook URL",
            },
            {
                "id": "studio-mcp-memory",
                "name": "HQ Studio Shared Memory MCP",
                "kind": "mcp",
                "engine": "all",
                "configured": True,
                "enabled": True,
                "summary": "/v1/mcp/memory · Chia sẻ Working State & FTS5 Facts cho cả 4 Agent",
            },
            {
                "id": "studio-mcp-vault",
                "name": "HQ Studio Vault MCP (Plugins & Repos)",
                "kind": "mcp",
                "engine": "all",
                "configured": True,
                "enabled": True,
                "summary": "/v1/mcp/vault · Chạy Plugin & tra cứu GitHub Repo cho cả 4 Agent",
            },
            {
                "id": "studio-mcp-aios",
                "name": "HQ Studio AI-OS PRO MCP (Policy · Tasks · QC Gate)",
                "kind": "mcp",
                "engine": "all",
                "configured": True,
                "enabled": True,
                "summary": "/v1/mcp/aios · Điều phối State Machine, Policy nâng cấp, QC Gate & Evidence cho cả 4 Agent",
            },
            {
                "id": "studio-mcp-freefall",
                "name": "Freefall Voice & Screen Agent MCP",
                "kind": "mcp",
                "engine": "all",
                "configured": self.resolve_freefall_mcp_command() is not None,
                "enabled": self.resolve_freefall_mcp_command() is not None,
                "summary": (
                    "freefall mcp (stdio, 0 MB idle · macOS / Windows / Ubuntu) · Quan sát màn hình, chỉ dẫn & điều khiển desktop an toàn"
                    if self.resolve_freefall_mcp_command() is not None
                    else "Chưa cài đặt Freefall (chạy scripts/setup_freefall.py để cài cho macOS / Windows / Ubuntu)"
                ),
            },
        ]

        # Surface Hermes .env integrations (read-only masked summary)
        hermes_env = self._hermes_home / ".env"
        if hermes_env.is_file():
            env_keys: set[str] = set()
            for line in hermes_env.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    if v.strip():
                        env_keys.add(k.strip().upper())
            for env_k, label, kind in (
                ("TELEGRAM_BOT_TOKEN", "Telegram Bot (Hermes)", "telegram"),
                ("DISCORD_BOT_TOKEN", "Discord Bot (Hermes)", "discord"),
                ("GITHUB_TOKEN", "GitHub Token (Hermes)", "github"),
            ):
                items.append(
                    {
                        "id": f"hermes-{kind}",
                        "name": label,
                        "kind": kind,
                        "engine": "hermes",
                        "configured": env_k in env_keys,
                        "enabled": env_k in env_keys,
                        "summary": f"Đã nạp trong ~/.hermes/.env ({env_k})" if env_k in env_keys else "Chưa cấu hình",
                    }
                )

        # Custom user-saved webhooks / MCP servers
        if self._connections_path.is_file():
            try:
                custom = json.loads(self._connections_path.read_text(encoding="utf-8"))
                if isinstance(custom, list):
                    items.extend(x for x in custom if isinstance(x, dict))
            except Exception:
                pass
        return items

    def resolve_freefall_mcp_command(
        self,
        *,
        freefall_bin: Path | None = None,
        is_windows: bool | None = None,
    ) -> tuple[str, list[str]] | None:
        """Resolve cross-OS (macOS / Windows / Ubuntu) stdio command & args for `freefall mcp`.

        On Windows, prefers launching `venv/Scripts/python.exe freefall_launcher.py mcp` directly
        instead of `.cmd` wrappers so stdio MCP clients never spawn a visible console window or
        suffer cmd.exe argument-quoting issues.
        """
        win = (os.name == "nt") if is_windows is None else bool(is_windows)
        if freefall_bin is not None:
            p = Path(freefall_bin)
            if p.is_file():
                if p.suffix.lower() == ".py":
                    vpy = self._state_dir / "tools" / "freefall" / ".venv" / ("Scripts/python.exe" if win else "bin/python")
                    py_cmd = str(vpy) if vpy.is_file() else (shutil.which("python") or shutil.which("python3") or "python")
                    return py_cmd, [str(p), "mcp"]
                return str(p), ["mcp"]
            return None

        home = Path.home()
        if win:
            vpy = self._state_dir / "tools" / "freefall" / ".venv" / "Scripts" / "python.exe"
            launcher_py = self._state_dir / "bin" / "freefall_launcher.py"
            if vpy.is_file() and launcher_py.is_file():
                return str(vpy), [str(launcher_py), "mcp"]
            venv_exe = self._state_dir / "tools" / "freefall" / ".venv" / "Scripts" / "freefall.exe"
            if venv_exe.is_file():
                return str(venv_exe), ["mcp"]
            cmd_wrapper = self._state_dir / "bin" / "freefall.cmd"
            if cmd_wrapper.is_file():
                return str(cmd_wrapper), ["mcp"]
            found = shutil.which("freefall")
            return (found, ["mcp"]) if found else None

        for cand in (
            home / ".local" / "bin" / "freefall",
            self._state_dir / "tools" / "freefall" / ".venv" / "bin" / "freefall",
        ):
            if cand.is_file():
                return str(cand), ["mcp"]
        found = shutil.which("freefall")
        return (found, ["mcp"]) if found else None

    def sync_freefall_mcp_to_all_agents(
        self,
        *,
        freefall_bin: Path | None = None,
        hermes_home: Path | None = None,
        dsh_home: Path | None = None,
        gemini_config_dir: Path | None = None,
        is_windows: bool | None = None,
    ) -> dict[str, Any]:
        """Idempotently wire `freefall` stdio MCP (`freefall mcp`) into HQ Agent,
        Hermes, Antigravity IDE (+ isolated profiles), and DeepSeek Harness while
        preserving all existing MCP servers (cross-OS: macOS, Windows, Ubuntu/Linux)."""
        home = Path.home()
        resolved = self.resolve_freefall_mcp_command(
            freefall_bin=freefall_bin,
            is_windows=is_windows,
        )
        if resolved is None:
            return {"ok": False, "error": "Freefall binary/launcher not found on this machine."}
        ff_cmd, ff_args = resolved

        results: dict[str, Any] = {}

        # 1. HQ Agent (~/.agent-command/hq_agent.json)
        try:
            hq_cfg = self._load_hq_config()
            servers = hq_cfg.get("mcp_servers")
            if not isinstance(servers, list):
                servers = []
            entry = {
                "id": "freefall",
                "name": "Freefall (Voice & Screen Computer-Use Agent)",
                "transport": "stdio",
                "command": ff_cmd,
                "args": list(ff_args),
                "env": {"FREEFALL_PORT": "8769"},
                "url": "",
                "headers": {},
                "oauth_token_url": "",
                "oauth_client_id": "",
                "oauth_client_secret": "",
                "enabled": True,
            }
            updated = False
            for idx, srv in enumerate(servers):
                if isinstance(srv, dict) and str(srv.get("id") or "") == "freefall":
                    servers[idx] = entry
                    updated = True
                    break
            if not updated:
                servers.append(entry)
            hq_cfg["mcp_servers"] = servers
            self._save_hq_config(hq_cfg)
            results["hq"] = {"ok": True, "path": str(self._hq_cfg_path)}
        except Exception as exc:
            results["hq"] = {"ok": False, "error": str(exc)}

        # 2. Hermes Agent (~/.hermes/config.yaml)
        h_home = Path(hermes_home) if hermes_home else self._hermes_home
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
                mcp_map["freefall"] = {
                    "enabled": True,
                    "command": ff_cmd,
                    "args": list(ff_args),
                    "env": {"FREEFALL_PORT": "8769"},
                }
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

        # 3. Antigravity IDE (~/.gemini/config/mcp_config.json + isolated profiles)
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
        for target in agy_targets:
            try:
                if target.is_file():
                    raw_txt = target.read_text(encoding="utf-8-sig").strip()
                    if raw_txt and not raw_txt.startswith("{") and "{" in raw_txt:
                        raw_txt = raw_txt[raw_txt.index("{") :]
                    doc = json.loads(raw_txt) if raw_txt else {}
                    if not isinstance(doc, dict):
                        doc = {}
                else:
                    doc = {"mcpServers": {}}
                srvs = doc.get("mcpServers")
                if not isinstance(srvs, dict):
                    srvs = {}
                srvs["freefall"] = {
                    "command": ff_cmd,
                    "args": list(ff_args),
                    "env": {"FREEFALL_PORT": "8769"},
                }
                doc["mcpServers"] = srvs
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                agy_updated.append(str(target))
            except Exception as exc:
                agy_errors.append(f"{target}: {exc}")
        results["antigravity"] = {
            "ok": bool(agy_updated) and not agy_errors,
            "updated": agy_updated,
            "errors": agy_errors,
        }

        # 4. DeepSeek Harness (~/.dsh/profiles/acp/hq_freefall_mcp.json)
        d_home = Path(dsh_home) if dsh_home else (home / ".dsh")
        try:
            d_acp = d_home / "profiles" / "acp"
            d_acp.mkdir(parents=True, exist_ok=True)
            d_mcp_file = d_acp / "hq_freefall_mcp.json"
            d_mcp_file.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "freefall": {
                                "command": ff_cmd,
                                "args": list(ff_args),
                                "env": {"FREEFALL_PORT": "8769"},
                            }
                        }
                    },
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            results["harness"] = {"ok": True, "path": str(d_mcp_file)}
        except Exception as exc:
            results["harness"] = {"ok": False, "error": str(exc)}

        return {"ok": True, "command": ff_cmd, "args": ff_args, "results": results}

    def save_connection(self, payload: dict[str, Any]) -> dict[str, Any]:
        cid = str(payload.get("id") or "").strip()
        if cid == "hq-telegram":
            cfg = self._load_hq_config()
            bridges = cfg.setdefault("bridges", {})
            if payload.get("token") and "•" not in str(payload.get("token")):
                bridges["telegram_bot_token"] = str(payload["token"]).strip()
            if "chat_id" in payload:
                bridges["telegram_chat_id"] = str(payload.get("chat_id") or "").strip()
            if "enabled" in payload:
                bridges["telegram_enabled"] = bool(payload["enabled"])
            self._save_hq_config(cfg)
            return {"ok": True, "connections": self.list_connections()}
        if cid == "hq-discord":
            cfg = self._load_hq_config()
            bridges = cfg.setdefault("bridges", {})
            if payload.get("url") and "•" not in str(payload.get("url")):
                bridges["discord_webhook_url"] = str(payload["url"]).strip()
            if "enabled" in payload:
                bridges["discord_enabled"] = bool(payload["enabled"])
            self._save_hq_config(cfg)
            return {"ok": True, "connections": self.list_connections()}

        # Save custom webhook / MCP connection
        existing: list[dict[str, Any]] = []
        if self._connections_path.is_file():
            try:
                raw = json.loads(self._connections_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    existing = [x for x in raw if isinstance(x, dict)]
            except Exception:
                pass
        new_id = cid or f"conn_{secrets.token_hex(4)}"
        entry = {
            "id": new_id,
            "name": str(payload.get("name") or new_id).strip()[:80],
            "kind": str(payload.get("kind") or "webhook").strip().lower(),
            "engine": str(payload.get("engine") or "all").strip().lower(),
            "endpoint": str(payload.get("endpoint") or payload.get("url") or "").strip(),
            "configured": True,
            "enabled": bool(payload.get("enabled", True)),
            "summary": str(payload.get("summary") or payload.get("endpoint") or "Custom connection")[:160],
            "updated_at": _utc_now(),
        }
        existing = [x for x in existing if x.get("id") != new_id]
        existing.append(entry)
        self._connections_path.write_text(json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return {"ok": True, "connection": entry, "connections": self.list_connections()}

    # ------------------------------------------------------------------
    # 2. UNIFIED ROUTINES (Hermes Cron jobs.json + HQ Agent SQLite schedules)
    # ------------------------------------------------------------------

    def _ensure_hq_schedules_table(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schedules (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                prompt TEXT NOT NULL,
                cwd TEXT NOT NULL DEFAULT '',
                interval_secs INTEGER NOT NULL DEFAULT 3600,
                one_shot INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                next_run_at TEXT NOT NULL DEFAULT '',
                last_run_at TEXT NOT NULL DEFAULT '',
                last_status TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.commit()

    def list_routines(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []

        # 1. Hermes Cron Routines (~/.hermes/cron/jobs.json)
        if self._hermes_cron_path.is_file():
            try:
                data = json.loads(self._hermes_cron_path.read_text(encoding="utf-8"))
                jobs = data.get("jobs") if isinstance(data, dict) else (data if isinstance(data, list) else [])
                for j in jobs or []:
                    if not isinstance(j, dict):
                        continue
                    sched = j.get("schedule") if isinstance(j.get("schedule"), dict) else {}
                    out.append(
                        {
                            "id": str(j.get("id") or ""),
                            "name": str(j.get("name") or "Hermes Routine"),
                            "source": "hermes",
                            "engine": "hermes",
                            "prompt": str(j.get("prompt") or ""),
                            "schedule_display": str(j.get("schedule_display") or sched.get("display") or sched.get("expr") or "cron"),
                            "cron_expr": str(sched.get("expr") or ""),
                            "enabled": bool(j.get("enabled", True)),
                            "last_run_at": str(j.get("last_run_at") or ""),
                            "next_run_at": str(j.get("next_run_at") or ""),
                            "last_status": str(j.get("last_status") or j.get("state") or "scheduled"),
                        }
                    )
            except Exception:
                pass

        # 2. HQ Agent Routines (~/.agent-command/hq_agent.db schedules)
        if self._hq_db_path.is_file():
            conn = sqlite3.connect(str(self._hq_db_path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                self._ensure_hq_schedules_table(conn)
                rows = conn.execute("SELECT * FROM schedules ORDER BY id DESC").fetchall()
                for r in rows:
                    iv = int(r["interval_secs"] or 3600)
                    disp = f"Mỗi {iv // 3600} giờ" if iv >= 3600 and iv % 3600 == 0 else f"Mỗi {max(1, iv // 60)} phút"
                    out.append(
                        {
                            "id": str(r["id"]),
                            "name": str(r["name"]),
                            "source": "hq",
                            "engine": "hq",
                            "prompt": str(r["prompt"]),
                            "cwd": str(r["cwd"] or ""),
                            "interval_secs": iv,
                            "schedule_display": disp,
                            "enabled": bool(r["enabled"]),
                            "last_run_at": str(r["last_run_at"] or ""),
                            "next_run_at": str(r["next_run_at"] or ""),
                            "last_status": str(r["last_status"] or "scheduled"),
                        }
                    )
            finally:
                conn.close()

        return out

    def save_routine(self, payload: dict[str, Any]) -> dict[str, Any]:
        source = str(payload.get("source") or payload.get("engine") or "hq").strip().lower()
        name = str(payload.get("name") or "Studio Routine").strip()[:80]
        prompt = str(payload.get("prompt") or "").strip()
        rid = str(payload.get("id") or "").strip()
        enabled = bool(payload.get("enabled", True))

        if source == "hermes":
            self._hermes_cron_path.parent.mkdir(parents=True, exist_ok=True)
            data: dict[str, Any] = {"jobs": []}
            if self._hermes_cron_path.is_file():
                try:
                    loaded = json.loads(self._hermes_cron_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("jobs"), list):
                        data = loaded
                except Exception:
                    pass
            jobs: list[dict[str, Any]] = data["jobs"]
            if rid and not prompt:
                for j in jobs:
                    if str(j.get("id")) == rid:
                        j["enabled"] = enabled
                        break
            else:
                if not prompt:
                    raise ValueError("Prompt lịch chạy không được để trống.")
                jid = rid or secrets.token_hex(6)
                expr = str(payload.get("cron_expr") or "0 9 * * *").strip()
                disp = str(payload.get("schedule_display") or expr).strip()
                new_job = {
                    "id": jid,
                    "name": name,
                    "prompt": prompt,
                    "skills": payload.get("skills") if isinstance(payload.get("skills"), list) else [],
                    "schedule": {"kind": "cron", "expr": expr, "display": disp},
                    "schedule_display": disp,
                    "enabled": enabled,
                    "state": "scheduled" if enabled else "paused",
                    "created_at": _utc_now(),
                }
                jobs = [j for j in jobs if str(j.get("id")) != jid]
                jobs.append(new_job)
                data["jobs"] = jobs
            self._hermes_cron_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            return {"ok": True, "routines": self.list_routines()}

        # Default: HQ Agent routine in hq_agent.db
        self._state_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._hq_db_path), timeout=5.0)
        try:
            self._ensure_hq_schedules_table(conn)
            if rid and not prompt:
                conn.execute("UPDATE schedules SET enabled = ? WHERE id = ?", (1 if enabled else 0, rid))
            else:
                if not prompt:
                    raise ValueError("Prompt lịch chạy không được để trống.")
                jid = rid or f"rt_{secrets.token_hex(4)}"
                iv = max(60, min(86400 * 30, int(payload.get("interval_secs") or 3600)))
                cwd = str(payload.get("cwd") or Path.home())
                next_run = (datetime.now(timezone.utc) + timedelta(seconds=iv)).isoformat()
                conn.execute(
                    """
                    INSERT INTO schedules (id, name, prompt, cwd, interval_secs, one_shot, enabled, next_run_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name=excluded.name, prompt=excluded.prompt, cwd=excluded.cwd,
                        interval_secs=excluded.interval_secs, enabled=excluded.enabled,
                        next_run_at=excluded.next_run_at
                    """,
                    (jid, name, prompt, cwd, iv, 1 if payload.get("one_shot") else 0, 1 if enabled else 0, next_run),
                )
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "routines": self.list_routines()}

    def delete_routine(self, routine_id: str, *, source: str = "hq") -> bool:
        if source == "hermes" and self._hermes_cron_path.is_file():
            data = json.loads(self._hermes_cron_path.read_text(encoding="utf-8"))
            jobs = data.get("jobs") or []
            new_jobs = [j for j in jobs if str(j.get("id")) != routine_id]
            if len(new_jobs) != len(jobs):
                data["jobs"] = new_jobs
                self._hermes_cron_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                return True
            return False

        if self._hq_db_path.is_file():
            conn = sqlite3.connect(str(self._hq_db_path), timeout=5.0)
            try:
                self._ensure_hq_schedules_table(conn)
                cur = conn.execute("DELETE FROM schedules WHERE id = ?", (routine_id,))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()
        return False
