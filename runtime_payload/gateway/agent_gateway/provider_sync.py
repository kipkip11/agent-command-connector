"""Unified Multi-LLM Provider & Model Sync Hub across HQ Agent, Hermes Agent, and DeepSeek Harness.

Allows configuring ANY LLM provider/model once (OpenAI-compatible, Anthropic Claude, Google Gemini,
DeepSeek, OpenRouter, Groq, xAI, Ollama, LM Studio, vLLM, or custom proxies) and keeping all 3
agent runtimes (`hq`, `hermes`, `harness`) synchronized with valid API keys, models, and Action-First
engineering playbooks.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from .config import GatewayConfig, _parse_env_file

_ACTION_FIRST_MARKER = "<!-- HQ-STUDIO-ACTION-FIRST-PLAYBOOK-v4 -->"
_ACTION_FIRST_PLAYBOOK = f"""{_ACTION_FIRST_MARKER}
## Quy tắc Fast-Path & Chuẩn Vận hành HQ Studio (Model-Agnostic)
- **LUẬT CỨNG FAST-PATH (ƯU TIÊN SỐ 1 — 0 TOOL CALL):**
  - Nếu tin nhắn mới nhất của **người dùng** chỉ là lời chào, xã giao hoặc xác nhận ngắn (`hi`, `hello`, `chào`, `alo`, `ok`, `cảm ơn`, `thanks`, `bye`, `test`...) → **trả lời ngay 1 câu ngắn tự nhiên và DỪNG LẠI**, **TUYỆT ĐỐI KHÔNG gọi bất kỳ tool/shell/MCP nào**.
  - Bỏ qua mọi thẻ hệ thống tự chèn đi kèm (`<system-reminder>`, `runtime-context`, `time-context`, thông báo đổi approval policy) hoặc lịch sử cũ nếu người dùng chỉ đang chào hỏi.
  - Với câu hỏi kiến thức/khái niệm/dịch thuật đơn lẻ không hỏi về mã nguồn hay trạng thái máy → trả lời trực tiếp, không gọi tool.
- **KHI LÀM TÁC VỤ KỸ THUẬT THẬT (sửa/viết code, debug, build/test, kiểm tra máy/dự án):**
  - Chủ động kiểm tra thực tế bằng công cụ trước khi kết luận; không bảo người dùng tự chạy lệnh khi bản thân thực thi được.
  - Sửa mã nguồn tối giản, bảo toàn logic hiện hữu, và chạy build/test thật để xác minh.
- **CHUẨN AI-OS PRO (chỉ kích hoạt khi có yêu cầu):**
  - CHỈ chạy quy trình/MCP AI-OS PRO khi prompt có thẻ `[AI-OS PRO | task=...]` hoặc người dùng yêu cầu tường minh chế độ AI-OS PRO. Tuyệt đối không tự chuyển task sang `COMPLETED`.
"""


_ACTION_FIRST_RE = re.compile(
    r"<!-- HQ-STUDIO-ACTION-FIRST-PLAYBOOK-v\d+ -->.*?(?=\n<!-- |\Z)",
    re.DOTALL,
)


def _upsert_action_first_playbook(path: Path) -> None:
    existing = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    if _ACTION_FIRST_MARKER in existing:
        return
    if _ACTION_FIRST_RE.search(existing):
        updated = _ACTION_FIRST_RE.sub(_ACTION_FIRST_PLAYBOOK.rstrip(), existing, count=1)
        path.write_text(updated.rstrip() + "\n", encoding="utf-8")
        return
    sep = "\n\n" if existing.strip() else ""
    path.write_text(existing.rstrip() + sep + _ACTION_FIRST_PLAYBOOK, encoding="utf-8")


def _env_var_slug(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", (raw or "").strip()).strip("_").upper()
    return cleaned[:40] or "CUSTOM"


def _dsh_provider_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", (raw or "").strip().lower()).strip("-")
    return cleaned[:36] or "custom"


def _is_local_url(url: str) -> bool:
    low = (url or "").strip().lower()
    return "127.0.0.1" in low or "localhost" in low or "0.0.0.0" in low


def _upsert_env_vars(env_path: Path, updates: dict[str, str]) -> None:
    if not updates:
        return
    env_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    seen: set[str] = set()
    if env_path.is_file():
        for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = raw.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k = stripped.split("=", 1)[0].strip()
                if k in updates:
                    if k not in seen:
                        lines.append(f"{k}={updates[k]}")
                        seen.add(k)
                    continue
            lines.append(raw)
    for k, v in updates.items():
        if k not in seen and v:
            lines.append(f"{k}={v}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass


def _select_syncable_providers(hq_cfg: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any] | None, str]:
    """Returns `(usable_providers, active_provider, active_model_id)`."""
    raw_providers = [p for p in (hq_cfg.get("providers") or []) if isinstance(p, dict)]
    active_pid = str(hq_cfg.get("active_provider_id") or "").strip()
    active_model_raw = str(hq_cfg.get("active_model") or "").strip()

    usable: list[dict[str, Any]] = []
    for p in raw_providers:
        burl = str(p.get("base_url") or "").strip().rstrip("/")
        if not burl:
            continue
        enabled = bool(p.get("enabled", True))
        pid = str(p.get("id") or "").strip()
        key = str(p.get("api_key") or "").strip()
        if not enabled and pid != active_pid:
            continue
        # Only sync providers that either have a real API key or are local (Ollama/LM Studio/vLLM)
        if not key and not _is_local_url(burl):
            continue
        usable.append(p)

    active_prov = next((p for p in usable if str(p.get("id") or "") == active_pid), None)
    if active_prov is None and usable:
        active_prov = usable[0]

    active_model_id = ""
    if active_prov is not None:
        ap_id = str(active_prov.get("id") or "")
        if "::" in active_model_raw:
            pref, rest = active_model_raw.split("::", 1)
            if pref.strip() == ap_id and rest.strip():
                active_model_id = rest.strip()
        elif active_model_raw:
            active_model_id = active_model_raw
        if not active_model_id:
            active_model_id = str(active_prov.get("default_model") or "").strip()
        if not active_model_id:
            ms = [str(m).strip() for m in (active_prov.get("models") or []) if str(m).strip()]
            active_model_id = ms[0] if ms else "gpt-4.1-mini"

    return usable, active_prov, active_model_id


def _provider_models(p: dict[str, Any], preferred_first: str = "", limit: int = 80) -> list[str]:
    out: list[str] = []
    if preferred_first.strip():
        out.append(preferred_first.strip())
    dm = str(p.get("default_model") or "").strip()
    if dm and dm not in out:
        out.append(dm)
    for m in p.get("models") or []:
        ms = str(m or "").strip()
        if ms and ms not in out:
            out.append(ms)
        if len(out) >= limit:
            break
    return out or ["gpt-4.1-mini"]


def _sync_hermes(
    config: GatewayConfig,
    usable: list[dict[str, Any]],
    active_prov: dict[str, Any] | None,
    active_model_id: str,
) -> dict[str, Any]:
    hermes_home = config.hermes_home
    if not hermes_home.is_dir():
        return {"ok": False, "skipped": True, "reason": f"{hermes_home} not found"}

    env_path = hermes_home / ".env"
    env_updates: dict[str, str] = {}
    synced_entries: list[dict[str, Any]] = []

    for p in usable:
        kind = str(p.get("kind") or "openai_compat").strip().lower()
        # Hermes custom_providers uses OpenAI-compatible endpoints (plus Anthropic/Gemini proxies when OpenAI-compat)
        burl = str(p.get("base_url") or "").strip().rstrip("/")
        key = str(p.get("api_key") or "").strip()
        pid = str(p.get("id") or "custom").strip()
        name = str(p.get("name") or pid).strip()
        env_var = f"HERMES_CUSTOM_{_env_var_slug(pid)}_API_KEY"
        if key:
            env_updates[env_var] = key
            if kind == "anthropic":
                env_updates.setdefault("ANTHROPIC_API_KEY", key)
            elif kind == "gemini":
                env_updates.setdefault("GEMINI_API_KEY", key)
        if kind == "openai_compat":
            pref = active_model_id if (active_prov and p.get("id") == active_prov.get("id")) else ""
            models_list = _provider_models(p, preferred_first=pref, limit=80)
            entry: dict[str, Any] = {
                "name": name,
                "base_url": burl,
                "model": models_list[0],
                "models": {m: {} for m in models_list},
            }
            if key:
                entry["key_env"] = env_var
            synced_entries.append(entry)

    if active_prov is not None:
        ap_key = str(active_prov.get("api_key") or "").strip()
        ap_url = str(active_prov.get("base_url") or "").strip().rstrip("/")
        ap_kind = str(active_prov.get("kind") or "openai_compat").strip().lower()
        if ap_kind == "openai_compat" and ap_url:
            env_updates["OPENAI_BASE_URL"] = ap_url
            if ap_key:
                env_updates["OPENAI_API_KEY"] = ap_key
            if active_model_id:
                env_updates["LLM_MODEL"] = active_model_id

    _upsert_env_vars(env_path, env_updates)

    yaml_path = hermes_home / "config.yaml"
    yaml_updated = False
    if synced_entries:
        try:
            import yaml  # type: ignore[import-untyped]

            data: dict[str, Any] = {}
            if yaml_path.is_file():
                bak = hermes_home / "config.yaml.hq.bak"
                if not bak.is_file():
                    try:
                        shutil.copy2(yaml_path, bak)
                    except OSError:
                        pass
                loaded = yaml.safe_load(yaml_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded, dict):
                    data = loaded

            existing_cps = [
                cp for cp in (data.get("custom_providers") or []) if isinstance(cp, dict)
            ]
            by_url: dict[str, dict[str, Any]] = {}
            merged_cps: list[dict[str, Any]] = []
            # Put newly synced working providers first so Hermes prefers live credentials
            for item in synced_entries:
                uk = str(item.get("base_url") or "").strip().rstrip("/").lower()
                if uk and uk not in by_url:
                    by_url[uk] = item
                    merged_cps.append(item)
            for old in existing_cps:
                uk = str(old.get("base_url") or "").strip().rstrip("/").lower()
                if not uk or uk in by_url:
                    continue
                by_url[uk] = old
                merged_cps.append(old)
            data["custom_providers"] = merged_cps

            if active_prov is not None and str(active_prov.get("kind") or "openai_compat") == "openai_compat":
                model_blk = data.get("model")
                if not isinstance(model_blk, dict):
                    model_blk = {}
                model_blk["default"] = active_model_id
                model_blk["base_url"] = str(active_prov.get("base_url") or "").strip().rstrip("/")
                data["model"] = model_blk

            yaml_path.write_text(
                yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            yaml_updated = True
        except Exception as exc:
            return {"ok": False, "error": f"yaml update failed: {exc}", "env_keys": len(env_updates)}

    # Inject / upgrade Action-First + AI-OS PRO playbook in Hermes SOUL.md (non-destructive)
    soul_path = hermes_home / "SOUL.md"
    try:
        _upsert_action_first_playbook(soul_path)
    except OSError:
        pass

    return {
        "ok": True,
        "providers_synced": len(synced_entries),
        "env_keys_written": len(env_updates),
        "yaml_updated": yaml_updated,
        "active_model": active_model_id,
    }


def _yaml_quote(s: str) -> str:
    escaped = s.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _sync_harness(
    config: GatewayConfig,
    usable: list[dict[str, Any]],
    active_prov: dict[str, Any] | None,
    active_model_id: str,
) -> dict[str, Any]:
    dsh_home = config.dsh_home
    patch_dir = dsh_home / "profiles" / "acp"
    patch_dir.mkdir(parents=True, exist_ok=True)
    patch_path = patch_dir / "cordis.patch.yml"

    env_map: dict[str, str] = {}
    yaml_lines: list[str] = [
        "# Auto-synced by HQ AI Studio Unified Multi-LLM Provider Hub (v2.20.0)",
        "- id: llm-pi-ai",
        '  name: "@deepseek-ai/dsh-llm-pi-ai"',
        "  config:",
        "    providers:",
    ]

    default_dsh_prov = ""
    default_dsh_model = ""
    synced_count = 0

    for p in usable:
        pid = _dsh_provider_id(str(p.get("id") or "custom"))
        name = str(p.get("name") or pid).strip()
        kind = str(p.get("kind") or "openai_compat").strip().lower()
        burl = str(p.get("base_url") or "").strip().rstrip("/")
        key = str(p.get("api_key") or "").strip()
        if not burl:
            continue

        api_proto = {
            "openai_compat": "openai-completions",
            "anthropic": "anthropic-messages",
            "gemini": "google-generative-ai",
        }.get(kind, "openai-completions")

        env_var = f"HQ_DSH_{_env_var_slug(pid)}_API_KEY"
        if key:
            env_map[env_var] = key
        elif _is_local_url(burl):
            env_map[env_var] = "ollama"

        pref = active_model_id if (active_prov and p.get("id") == active_prov.get("id")) else ""
        models_list = _provider_models(p, preferred_first=pref, limit=60)

        yaml_lines.append(f"      {pid}:")
        yaml_lines.append(f"        displayName: {_yaml_quote(name)}")
        yaml_lines.append(f"        apiKeyEnv: {env_var}")
        yaml_lines.append(f"        api: {api_proto}")
        yaml_lines.append(f"        baseURL: {_yaml_quote(burl)}")
        yaml_lines.append("        models:")
        for mid in models_list:
            yaml_lines.append(f"          - id: {_yaml_quote(mid)}")
        synced_count += 1

        if active_prov and p.get("id") == active_prov.get("id"):
            default_dsh_prov = pid
            default_dsh_model = active_model_id or models_list[0]
        elif not default_dsh_prov:
            default_dsh_prov = pid
            default_dsh_model = models_list[0]

    if synced_count == 0:
        return {"ok": False, "skipped": True, "reason": "No configured providers with API key or local URL"}

    if default_dsh_prov and default_dsh_model:
        yaml_lines.extend(
            [
                "- id: agent-default-model",
                '  name: "@deepseek-ai/dsh-agent-default-model"',
                "  config:",
                f"    provider: {_yaml_quote(default_dsh_prov)}",
                f"    model: {_yaml_quote(default_dsh_model)}",
                "- id: acp",
                "  config:",
                f"    provider: {_yaml_quote(default_dsh_prov)}",
                f"    model: {_yaml_quote(default_dsh_model)}",
            ]
        )

    if patch_path.is_file():
        bak = patch_dir / "cordis.patch.yml.hq.bak"
        if not bak.is_file():
            try:
                shutil.copy2(patch_path, bak)
            except OSError:
                pass

    patch_path.write_text("\n".join(yaml_lines) + "\n", encoding="utf-8")

    # Persist Harness provider env vars securely in state_dir (mode 0600) so HarnessAdapter injects them
    env_json_path = config.state_dir / "harness_provider_env.json"
    config.state_dir.mkdir(parents=True, exist_ok=True)
    env_json_path.write_text(json.dumps(env_map, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chmod(env_json_path, 0o600)
    except OSError:
        pass

    # Seed / upgrade Action-First + AI-OS PRO playbook in ~/.dsh/AGENTS.md (non-destructive)
    dsh_agents_md = dsh_home / "AGENTS.md"
    try:
        _upsert_action_first_playbook(dsh_agents_md)
    except OSError:
        pass

    return {
        "ok": True,
        "providers_synced": synced_count,
        "default_provider": default_dsh_prov,
        "default_model": default_dsh_model,
        "patch_path": str(patch_path),
    }


def load_harness_provider_env(state_dir: Path, hermes_home: Path | None = None) -> dict[str, str]:
    """Loads API key environment variables synced for DeepSeek Harness (`dsh --profile acp`)."""
    out: dict[str, str] = {}
    env_json = state_dir / "harness_provider_env.json"
    if env_json.is_file():
        try:
            data = json.loads(env_json.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in data.items():
                    ks = str(k or "").strip()
                    vs = str(v or "").strip()
                    if ks and vs:
                        out[ks] = vs
        except Exception:
            pass
    # Also bridge HQ Agent keys as fallback env vars so Harness never starts unauthenticated
    hq_json = state_dir / "hq_agent.json"
    if hq_json.is_file():
        try:
            hq = json.loads(hq_json.read_text(encoding="utf-8"))
            for p in hq.get("providers") or []:
                if not isinstance(p, dict):
                    continue
                pid = _dsh_provider_id(str(p.get("id") or "custom"))
                key = str(p.get("api_key") or "").strip()
                if key:
                    out.setdefault(f"HQ_DSH_{_env_var_slug(pid)}_API_KEY", key)
                    out.setdefault("AI_API_KEY", key)
        except Exception:
            pass
    if hermes_home and (hermes_home / ".env").is_file():
        henv = _parse_env_file(hermes_home / ".env")
        for k, v in henv.items():
            if v and (k.endswith("_API_KEY") or k == "AI_API_KEY"):
                out.setdefault(k, v)
    return out


def sync_all_agents_from_hq(config: GatewayConfig, hq_cfg: dict[str, Any]) -> dict[str, Any]:
    """Synchronizes all enabled/configured providers & models from HQ Agent config to Hermes + Harness,
    and ensures Action-First + AI-OS PRO Playbook v2 is present across all 4 engines."""
    usable, active_prov, active_model_id = _select_syncable_providers(hq_cfg)
    hermes_res = _sync_hermes(config, usable, active_prov, active_model_id)
    harness_res = _sync_harness(config, usable, active_prov, active_model_id)
    home = Path.home()
    for pbt in (
        config.state_dir / "hq_soul.md",
        home / ".gemini" / "GEMINI.md",
        home / ".gemini" / "config" / "GEMINI.md",
    ):
        try:
            if pbt.is_file() or pbt.parent.is_dir():
                _upsert_action_first_playbook(pbt)
        except OSError:
            pass
    return {
        "ok": True,
        "usable_providers": len(usable),
        "active_provider": active_prov.get("id") if active_prov else "",
        "active_model": active_model_id,
        "hermes": hermes_res,
        "harness": harness_res,
    }
