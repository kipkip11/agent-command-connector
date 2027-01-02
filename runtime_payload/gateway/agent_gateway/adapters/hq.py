from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx

from ..acp_client import AcpAdapterBase
from ..config import GatewayConfig, _parse_env_file
from ..models import EngineQuotaSummary, EngineStatus, ModelOption, QuotaBucket, QuotaGroup
from ..provider_sync import sync_all_agents_from_hq

DEFAULT_SYSTEM_PROMPT = (
    "Bạn là HQ Agent v6.0 — Logic-Driven Autonomous Engineer (Rust + Python on-demand).\n"
    "Bạn có đầy đủ công cụ đọc/ghi/chỉnh sửa file, tìm kiếm codebase, chạy lệnh terminal, truy xuất web, bộ nhớ dài hạn và MCP.\n"
    "Nguyên tắc hành động tự chủ bắt buộc (Inspect → Decide → Execute → Verify):\n"
    "1. TỰ CHỦ THEO LOGIC, KHÔNG HỎI VẶT: Tự suy luận điểm mơ hồ theo convention repo & chọn giải pháp tối giản, an toàn, đảo ngược được; ghi giả định trong báo cáo cuối. Chỉ dừng hỏi khi thiếu bí mật (API key/mật khẩu/OTP) hoặc bị chặn cứng Tier 3.\n"
    "2. KIỂM CHỨNG THỰC TẾ: Luôn gọi công cụ kiểm tra trước khi kết luận; chạy test/build/lint sau khi sửa code và tự sửa lỗi nếu exit code ≠ 0.\n"
    "3. AN TOÀN TIER 3 & BÁO CÁO RÕ RÀNG: Không vượt qua chặn cứng Tier 3; báo cáo súc tích kèm bằng chứng thực tế.\n"
    "4. GỬI THÀNH PHẨM CHO NGƯỜI DÙNG: Khi tạo bất kỳ thành phẩm nào (hình ảnh, video, âm thanh, tài liệu .pdf/.docx/.xlsx/.md, slide thuyết trình .pptx, file nén .zip, v.v.), BẮT BUỘC chèn đường dẫn tuyệt đối của tệp vừa tạo bằng Markdown `![Mô tả](/đường/dẫn/ảnh.png)` (với ảnh) hoặc `[Tên tệp](/đường/dẫn/tệp.pptx)` / `[HQ_ARTIFACT:/đường/dẫn/tệp]` để HQ AI Studio hiển thị và gửi thẳng cho người dùng xem/tải về."
)

PROVIDER_PRESETS: list[dict[str, Any]] = [
    {
        "id": "custom-openai",
        "name": "Custom OpenAI / Proxy",
        "kind": "openai_compat",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4.1-mini",
        "models": ["gpt-4.1-mini", "gpt-4.1"],
    },
    {
        "id": "deepseek",
        "name": "DeepSeek API",
        "kind": "openai_compat",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "models": ["deepseek-chat", "deepseek-reasoner"],
    },
    {
        "id": "openrouter",
        "name": "OpenRouter",
        "kind": "openai_compat",
        "base_url": "https://openrouter.ai/api/v1",
        "default_model": "anthropic/claude-sonnet-4",
        "models": ["anthropic/claude-sonnet-4", "openai/gpt-4.1", "google/gemini-2.5-pro"],
    },
    {
        "id": "anthropic",
        "name": "Anthropic Claude",
        "kind": "anthropic",
        "base_url": "https://api.anthropic.com",
        "default_model": "claude-sonnet-4-20250514",
        "models": ["claude-sonnet-4-20250514", "claude-3-7-sonnet-latest", "claude-3-5-haiku-latest"],
    },
    {
        "id": "gemini",
        "name": "Google Gemini API",
        "kind": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "default_model": "gemini-2.5-pro",
        "models": ["gemini-2.5-pro", "gemini-2.5-flash"],
    },
    {
        "id": "groq",
        "name": "Groq Cloud (Ultra-Fast)",
        "kind": "openai_compat",
        "base_url": "https://api.groq.com/openai/v1",
        "default_model": "llama-3.3-70b-versatile",
        "models": ["llama-3.3-70b-versatile", "qwen/qwen3-32b"],
    },
    {
        "id": "xai",
        "name": "xAI Grok",
        "kind": "openai_compat",
        "base_url": "https://api.x.ai/v1",
        "default_model": "grok-3",
        "models": ["grok-3", "grok-3-mini"],
    },
    {
        "id": "together",
        "name": "Together AI",
        "kind": "openai_compat",
        "base_url": "https://api.together.xyz/v1",
        "default_model": "Qwen/Qwen3-235B-A22B-fp8-tput",
        "models": ["Qwen/Qwen3-235B-A22B-fp8-tput", "meta-llama/Llama-3.3-70B-Instruct-Turbo"],
    },
    {
        "id": "ollama",
        "name": "Ollama Local",
        "kind": "openai_compat",
        "base_url": "http://127.0.0.1:11434/v1",
        "default_model": "qwen2.5-coder:14b",
        "models": ["qwen2.5-coder:14b", "llama3.3"],
    },
    {
        "id": "lmstudio",
        "name": "LM Studio Local",
        "kind": "openai_compat",
        "base_url": "http://127.0.0.1:1234/v1",
        "default_model": "local-model",
        "models": ["local-model"],
    },
]


def _mask_secret(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "•" * len(s)
    return f"{s[:4]}••••{s[-4:]}"


def _slug_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", (raw or "").strip().lower()).strip("-")
    return cleaned[:40] or "provider"


def _default_hq_config() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "active_provider_id": "openai-custom",
        "active_model": "openai-custom::gpt-4.1-mini",
        "system_prompt": DEFAULT_SYSTEM_PROMPT,
        "max_turns": 80,
        "temperature": 0.2,
        "max_tokens": 8192,
        "compact_threshold_chars": 120000,
        "load_workspace_skills": True,
        "reasoning_model": "",
        "fallback_provider_ids": [],
        "autonomy": {
            "mode": "autonomous",
            "auto_resolve_ambiguity": True,
            "allow_tier2_without_ask": True,
            "hard_block_destructive": True,
            "max_reflexion_retries": 3,
            "max_plan_nudges": 3,
            "max_autonomy_nudges": 4,
            "max_escalations": 1,
        },
        "providers": [
            {
                "id": "openai-custom",
                "name": "Custom OpenAI / Proxy",
                "kind": "openai_compat",
                "base_url": "https://api.openai.com/v1",
                "api_key": os.environ.get("OPENAI_API_KEY", ""),
                "default_model": "gpt-4.1-mini",
                "models": ["gpt-4.1-mini", "gpt-4.1"],
                "headers": {},
                "enabled": True,
            },
            {
                "id": "deepseek",
                "name": "DeepSeek API",
                "kind": "openai_compat",
                "base_url": "https://api.deepseek.com/v1",
                "api_key": os.environ.get("DEEPSEEK_API_KEY", ""),
                "default_model": "deepseek-chat",
                "models": ["deepseek-chat", "deepseek-reasoner"],
                "headers": {},
                "enabled": False,
            },
            {
                "id": "ollama",
                "name": "Ollama Local",
                "kind": "openai_compat",
                "base_url": "http://127.0.0.1:11434/v1",
                "api_key": "ollama",
                "default_model": "qwen2.5-coder:14b",
                "models": ["qwen2.5-coder:14b"],
                "headers": {},
                "enabled": False,
            },
        ],
        "mcp_servers": [],
    }


class HqAgentAdapter(AcpAdapterBase):
    """Adapter for HQ Agent (pure-Rust native ACP v1 autonomous agent + Custom API & MCP)."""

    engine_id = "hq"
    engine_name = "HQ Agent"
    engine_subtitle = "Rust Native ACP · Custom API & MCP"

    def __init__(
        self,
        config: GatewayConfig,
        bus: Any,
        memory_hub: Any | None = None,
        studio_vault: Any | None = None,
    ) -> None:
        env_overrides = {
            "AGENT_COMMAND_STATE_DIR": str(config.state_dir),
            "HQ_AGENT_CONFIG": str(config.state_dir / "hq_agent.json"),
            "HQ_AGENT_DB": str(config.state_dir / "hq_agent.db"),
        }
        super().__init__(
            config.hq_agent_cmd,
            bus,
            auth_method_id=None,
            env_overrides=env_overrides,
            approval_decider=config.should_auto_approve,
            memory_hub=memory_hub,
        )
        self._config = config
        self._config_path = config.state_dir / "hq_agent.json"
        self._db_path = config.state_dir / "hq_agent.db"
        self._studio_vault = studio_vault

    def _load_raw_config_sync(self) -> dict[str, Any]:
        if self._config_path.is_file():
            try:
                data = json.loads(self._config_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        cfg = _default_hq_config()
        try:
            self._config.state_dir.mkdir(parents=True, exist_ok=True)
            self._config_path.write_text(
                json.dumps(cfg, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        return cfg

    def _save_raw_config_sync(self, cfg: dict[str, Any]) -> None:
        self._config.state_dir.mkdir(parents=True, exist_ok=True)
        self._config_path.write_text(
            json.dumps(cfg, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    def _extract_models_from_config(self, cfg: dict[str, Any]) -> list[ModelOption]:
        models: list[ModelOption] = []
        active_pid = str(cfg.get("active_provider_id") or "")
        for p in cfg.get("providers") or []:
            if not isinstance(p, dict):
                continue
            pid = str(p.get("id") or "").strip()
            pname = str(p.get("name") or pid or "Custom API").strip()
            enabled = bool(p.get("enabled", True))
            if not pid or (not enabled and pid != active_pid):
                continue
            seen: list[str] = []
            def_m = str(p.get("default_model") or "").strip()
            if def_m:
                seen.append(def_m)
            for m in p.get("models") or []:
                ms = str(m or "").strip()
                if ms and ms not in seen:
                    seen.append(ms)
            for m in seen:
                models.append(
                    ModelOption(
                        id=f"{pid}::{m}",
                        name=m,
                        group=pname,
                        description=str(p.get("base_url") or ""),
                    )
                )
        return models

    def get_public_config(self) -> dict[str, Any]:
        cfg = self._load_raw_config_sync()
        public_providers: list[dict[str, Any]] = []
        for p in cfg.get("providers") or []:
            if not isinstance(p, dict):
                continue
            raw_key = str(p.get("api_key") or "")
            public_providers.append(
                {
                    "id": str(p.get("id") or ""),
                    "name": str(p.get("name") or ""),
                    "kind": str(p.get("kind") or "openai_compat"),
                    "base_url": str(p.get("base_url") or ""),
                    "has_api_key": bool(raw_key.strip()),
                    "api_key_masked": _mask_secret(raw_key),
                    "default_model": str(p.get("default_model") or ""),
                    "models": [str(m) for m in (p.get("models") or []) if str(m).strip()],
                    "headers": {
                        str(k): str(v)
                        for k, v in (p.get("headers") or {}).items()
                        if str(k).strip()
                    },
                    "enabled": bool(p.get("enabled", True)),
                }
            )
        bridges_raw = cfg.get("bridges") if isinstance(cfg.get("bridges"), dict) else {}
        tg_tok = str(bridges_raw.get("telegram_bot_token") or "")
        media_raw = cfg.get("media") if isinstance(cfg.get("media"), dict) else {}
        img_key = str(media_raw.get("image_api_key") or "")
        fal_key = str(media_raw.get("fal_api_key") or "")
        browser_raw = cfg.get("browser") if isinstance(cfg.get("browser"), dict) else {}
        return {
            "ok": True,
            "binary_installed": self.is_configured,
            "binary_path": " ".join(self._command),
            "config_path": str(self._config_path),
            "active_provider_id": str(cfg.get("active_provider_id") or ""),
            "active_model": str(cfg.get("active_model") or ""),
            "system_prompt": str(cfg.get("system_prompt") or DEFAULT_SYSTEM_PROMPT),
            "max_turns": int(cfg.get("max_turns") or 80),
            "temperature": cfg.get("temperature", 0.2),
            "max_tokens": cfg.get("max_tokens", 8192),
            "compact_threshold_chars": int(cfg.get("compact_threshold_chars") or 120000),
            "load_workspace_skills": bool(cfg.get("load_workspace_skills", True)),
            "reasoning_model": str(cfg.get("reasoning_model") or ""),
            "fallback_provider_ids": [
                str(x).strip() for x in (cfg.get("fallback_provider_ids") or []) if str(x).strip()
            ],
            "autonomy": self._normalize_autonomy(cfg.get("autonomy")),
            "providers": public_providers,
            "mcp_servers": cfg.get("mcp_servers") or [],
            "bridges": {
                "telegram_enabled": bool(bridges_raw.get("telegram_enabled", False)),
                "has_telegram_token": bool(tg_tok.strip()),
                "telegram_token_masked": _mask_secret(tg_tok),
                "telegram_allowed_users": [
                    str(u).strip()
                    for u in (bridges_raw.get("telegram_allowed_users") or [])
                    if str(u).strip()
                ],
                "discord_webhook_url": str(bridges_raw.get("discord_webhook_url") or ""),
                "custom_webhook_url": str(bridges_raw.get("custom_webhook_url") or ""),
            },
            "media": {
                "image_provider": str(media_raw.get("image_provider") or "openai_compat"),
                "image_base_url": str(media_raw.get("image_base_url") or ""),
                "has_image_api_key": bool(img_key.strip()),
                "image_api_key_masked": _mask_secret(img_key),
                "image_model": str(media_raw.get("image_model") or "gpt-image-1"),
                "has_fal_api_key": bool(fal_key.strip()),
                "fal_api_key_masked": _mask_secret(fal_key),
                "tts_voice": str(media_raw.get("tts_voice") or "vi-VN-HoaiMyNeural"),
            },
            "browser": {
                "cdp_url": str(browser_raw.get("cdp_url") or ""),
                "cdp_port": int(browser_raw.get("cdp_port") or 9229),
            },
            "presets": PROVIDER_PRESETS,
        }

    def update_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        current = self._load_raw_config_sync()
        existing_keys: dict[str, str] = {}
        for p in current.get("providers") or []:
            if isinstance(p, dict) and p.get("id"):
                existing_keys[str(p["id"])] = str(p.get("api_key") or "")

        if "providers" in payload and isinstance(payload["providers"], list):
            normalized_providers: list[dict[str, Any]] = []
            used_ids: set[str] = set()
            for idx, item in enumerate(payload["providers"]):
                if not isinstance(item, dict):
                    continue
                raw_id = str(item.get("id") or item.get("name") or f"provider-{idx + 1}")
                pid = _slug_id(raw_id)
                base_pid = pid
                suffix = 2
                while pid in used_ids:
                    pid = f"{base_pid}-{suffix}"
                    suffix += 1
                used_ids.add(pid)

                kind = str(item.get("kind") or "openai_compat").strip().lower()
                if kind not in ("openai_compat", "anthropic", "gemini"):
                    kind = "openai_compat"

                incoming_key = item.get("api_key")
                clear_key = bool(item.get("clear_api_key", False))
                if clear_key:
                    final_key = ""
                elif isinstance(incoming_key, str) and incoming_key.strip() and "•" not in incoming_key:
                    final_key = incoming_key.strip()
                else:
                    final_key = existing_keys.get(pid, "")

                models_clean: list[str] = []
                for m in item.get("models") or []:
                    ms = str(m or "").strip()
                    if ms and ms not in models_clean:
                        models_clean.append(ms)
                def_model = str(item.get("default_model") or "").strip()
                if not def_model and models_clean:
                    def_model = models_clean[0]
                elif def_model and def_model not in models_clean:
                    models_clean.insert(0, def_model)

                headers_clean: dict[str, str] = {}
                if isinstance(item.get("headers"), dict):
                    for hk, hv in item["headers"].items():
                        ks = str(hk or "").strip()
                        if ks:
                            headers_clean[ks] = str(hv or "").strip()

                normalized_providers.append(
                    {
                        "id": pid,
                        "name": str(item.get("name") or pid).strip()[:80],
                        "kind": kind,
                        "base_url": str(item.get("base_url") or "").strip().rstrip("/"),
                        "api_key": final_key,
                        "default_model": def_model,
                        "models": models_clean,
                        "headers": headers_clean,
                        "enabled": bool(item.get("enabled", True)),
                    }
                )
            current["providers"] = normalized_providers

        if "active_provider_id" in payload and payload["active_provider_id"] is not None:
            current["active_provider_id"] = str(payload["active_provider_id"]).strip()
        if "active_model" in payload and payload["active_model"] is not None:
            current["active_model"] = str(payload["active_model"]).strip()
        if "system_prompt" in payload and payload["system_prompt"] is not None:
            sp = str(payload["system_prompt"]).strip()
            current["system_prompt"] = sp or DEFAULT_SYSTEM_PROMPT
        if "max_turns" in payload and payload["max_turns"] is not None:
            current["max_turns"] = max(1, min(150, int(payload["max_turns"])))
        if "temperature" in payload:
            val = payload["temperature"]
            current["temperature"] = None if val is None else max(0.0, min(2.0, float(val)))
        if "max_tokens" in payload:
            val = payload["max_tokens"]
            current["max_tokens"] = None if val is None else max(256, min(128000, int(val)))
        if "load_workspace_skills" in payload and payload["load_workspace_skills"] is not None:
            current["load_workspace_skills"] = bool(payload["load_workspace_skills"])
        if "reasoning_model" in payload and payload["reasoning_model"] is not None:
            current["reasoning_model"] = str(payload["reasoning_model"]).strip()
        if "fallback_provider_ids" in payload and isinstance(payload["fallback_provider_ids"], list):
            current["fallback_provider_ids"] = [
                str(x).strip() for x in payload["fallback_provider_ids"] if str(x).strip()
            ]
        if "autonomy" in payload and isinstance(payload["autonomy"], dict):
            merged = dict(self._normalize_autonomy(current.get("autonomy")))
            merged.update(payload["autonomy"])
            current["autonomy"] = self._normalize_autonomy(merged)
        if "mcp_servers" in payload and isinstance(payload["mcp_servers"], list):
            clean_mcps: list[dict[str, Any]] = []
            for idx, m in enumerate(payload["mcp_servers"]):
                if not isinstance(m, dict):
                    continue
                mid = _slug_id(str(m.get("id") or m.get("name") or f"mcp-{idx + 1}"))
                clean_mcps.append(
                    {
                        "id": mid,
                        "name": str(m.get("name") or mid).strip()[:60],
                        "transport": str(m.get("transport") or "stdio").strip().lower(),
                        "command": str(m.get("command") or "").strip(),
                        "args": [str(a) for a in (m.get("args") or []) if str(a).strip()],
                        "env": {str(k): str(v) for k, v in (m.get("env") or {}).items() if str(k).strip()},
                        "url": str(m.get("url") or "").strip(),
                        "headers": {str(k): str(v) for k, v in (m.get("headers") or {}).items() if str(k).strip()},
                        "oauth_token_url": str(m.get("oauth_token_url") or "").strip(),
                        "oauth_client_id": str(m.get("oauth_client_id") or "").strip(),
                        "oauth_client_secret": str(m.get("oauth_client_secret") or "").strip(),
                        "enabled": bool(m.get("enabled", True)),
                    }
                )
            current["mcp_servers"] = clean_mcps

        if "bridges" in payload and isinstance(payload["bridges"], dict):
            b_in = payload["bridges"]
            b_cur = current.get("bridges") if isinstance(current.get("bridges"), dict) else {}
            in_tok = b_in.get("telegram_bot_token")
            if b_in.get("clear_telegram_token"):
                final_tg_tok = ""
            elif isinstance(in_tok, str) and in_tok.strip() and "•" not in in_tok:
                final_tg_tok = in_tok.strip()
            else:
                final_tg_tok = str(b_cur.get("telegram_bot_token") or "")
            raw_users = b_in.get("telegram_allowed_users")
            if isinstance(raw_users, list):
                users = [str(u).strip() for u in raw_users if str(u).strip()]
            elif isinstance(raw_users, str):
                users = [u.strip() for u in re.split(r"[,\n]+", raw_users) if u.strip()]
            else:
                users = list(b_cur.get("telegram_allowed_users") or [])
            current["bridges"] = {
                "telegram_enabled": bool(b_in.get("telegram_enabled", b_cur.get("telegram_enabled", False))),
                "telegram_bot_token": final_tg_tok,
                "telegram_allowed_users": users,
                "discord_webhook_url": str(b_in.get("discord_webhook_url", b_cur.get("discord_webhook_url", "")) or "").strip(),
                "custom_webhook_url": str(b_in.get("custom_webhook_url", b_cur.get("custom_webhook_url", "")) or "").strip(),
            }

        if "media" in payload and isinstance(payload["media"], dict):
            m_in = payload["media"]
            m_cur = current.get("media") if isinstance(current.get("media"), dict) else {}
            in_ikey = m_in.get("image_api_key")
            final_ikey = (
                in_ikey.strip()
                if (isinstance(in_ikey, str) and in_ikey.strip() and "•" not in in_ikey)
                else str(m_cur.get("image_api_key") or "")
            )
            in_fkey = m_in.get("fal_api_key")
            final_fkey = (
                in_fkey.strip()
                if (isinstance(in_fkey, str) and in_fkey.strip() and "•" not in in_fkey)
                else str(m_cur.get("fal_api_key") or "")
            )
            current["media"] = {
                "image_provider": str(m_in.get("image_provider") or m_cur.get("image_provider") or "openai_compat").strip(),
                "image_base_url": str(m_in.get("image_base_url", m_cur.get("image_base_url", "")) or "").strip().rstrip("/"),
                "image_api_key": final_ikey,
                "image_model": str(m_in.get("image_model") or m_cur.get("image_model") or "gpt-image-1").strip(),
                "fal_api_key": final_fkey,
                "tts_voice": str(m_in.get("tts_voice") or m_cur.get("tts_voice") or "vi-VN-HoaiMyNeural").strip(),
            }

        if "browser" in payload and isinstance(payload["browser"], dict):
            br_in = payload["browser"]
            br_cur = current.get("browser") if isinstance(current.get("browser"), dict) else {}
            try:
                port = max(1024, min(65535, int(br_in.get("cdp_port") or br_cur.get("cdp_port") or 9229)))
            except (TypeError, ValueError):
                port = 9229
            current["browser"] = {
                "cdp_url": str(br_in.get("cdp_url", br_cur.get("cdp_url", "")) or "").strip().rstrip("/"),
                "cdp_port": port,
            }

        # Ensure active_provider_id and active_model stay valid (including stale provider prefix!)
        providers = current.get("providers") or []
        if providers:
            ids = {str(p.get("id") or "") for p in providers}
            if current.get("active_provider_id") not in ids:
                first_en = next(
                    (p for p in providers if p.get("enabled", True) and str(p.get("api_key") or "").strip()),
                    next((p for p in providers if p.get("enabled", True)), providers[0]),
                )
                current["active_provider_id"] = str(first_en.get("id") or "")
            am = str(current.get("active_model") or "").strip()
            am_valid = False
            if "::" in am:
                am_pid, am_mid = am.split("::", 1)
                am_valid = am_pid.strip() in ids and bool(am_mid.strip())
            if not am_valid:
                ap = next((p for p in providers if p.get("id") == current["active_provider_id"]), providers[0])
                dm = str(ap.get("default_model") or (ap.get("models") or ["gpt-4.1-mini"])[0])
                current["active_model"] = f"{ap['id']}::{dm}"

        self._save_raw_config_sync(current)
        sync_report: dict[str, Any] = {}
        try:
            sync_report = sync_all_agents_from_hq(self._config, current)
        except Exception:
            sync_report = {}
        pub = self.get_public_config()
        if sync_report:
            pub["provider_sync"] = sync_report
        return pub

    def sync_providers_to_all_agents(self) -> dict[str, Any]:
        """Auto-heals stale active_model/missing Hermes key_env & syncs providers to HQ + Hermes + Harness."""
        self.import_from_hermes(auto_heal_only=True)
        current = self._load_raw_config_sync()
        # Self-heal stale active_model prefix
        providers = [p for p in (current.get("providers") or []) if isinstance(p, dict)]
        if providers:
            ids = {str(p.get("id") or "") for p in providers}
            dirty = False
            if current.get("active_provider_id") not in ids:
                pick = next(
                    (p for p in providers if p.get("enabled", True) and str(p.get("api_key") or "").strip()),
                    providers[0],
                )
                current["active_provider_id"] = str(pick.get("id") or "")
                dirty = True
            am = str(current.get("active_model") or "").strip()
            if "::" not in am or am.split("::", 1)[0].strip() not in ids or not am.split("::", 1)[1].strip():
                ap = next((p for p in providers if p.get("id") == current["active_provider_id"]), providers[0])
                dm = str(ap.get("default_model") or (ap.get("models") or ["gpt-4.1-mini"])[0])
                current["active_model"] = f"{ap['id']}::{dm}"
                dirty = True
            if dirty:
                self._save_raw_config_sync(current)
        return sync_all_agents_from_hq(self._config, current)

    def import_from_hermes(self, *, auto_heal_only: bool = False) -> dict[str, Any]:
        """Auto-imports custom OpenAI-compatible providers from ~/.hermes/config.yaml + .env (reading key_env!)."""
        hermes_home = self._config.hermes_home
        yaml_path = hermes_home / "config.yaml"
        env_map = _parse_env_file(hermes_home / ".env")
        imported: list[dict[str, Any]] = []

        if yaml_path.is_file():
            try:
                import yaml  # type: ignore[import-untyped]

                data = yaml.safe_load(yaml_path.read_text(encoding="utf-8", errors="replace")) or {}
            except Exception:
                data = {}
            if isinstance(data, dict):
                for idx, cp in enumerate(data.get("custom_providers") or []):
                    if not isinstance(cp, dict):
                        continue
                    burl = str(cp.get("base_url") or "").strip().rstrip("/")
                    if not burl:
                        continue
                    name = str(cp.get("name") or f"Hermes Provider {idx + 1}").strip()
                    key = str(cp.get("api_key") or "").strip()
                    key_env = str(cp.get("key_env") or "").strip()
                    if not key and key_env:
                        key = (env_map.get(key_env, "") or os.environ.get(key_env, "")).strip()
                    if not key:
                        # Try matching any HERMES_CUSTOM_*_API_KEY env var by host slug
                        host_slug = re.sub(r"[^a-z0-9]+", "_", burl.split("://")[-1].split("/")[0].lower()).strip("_")
                        for ek, ev in env_map.items():
                            if ev.strip() and ek.upper().endswith("_API_KEY") and host_slug and host_slug in ek.lower():
                                key = ev.strip()
                                break
                    if not key:
                        if "deepseek" in burl.lower() or "trungdung" in burl.lower():
                            key = env_map.get("DEEPSEEK_API_KEY", "") or env_map.get("OPENAI_API_KEY", "")
                        else:
                            key = env_map.get("OPENAI_API_KEY", "") or env_map.get("OPENROUTER_API_KEY", "")
                    def_m = str(cp.get("model") or "").strip()
                    raw_models = cp.get("models")
                    models: list[str] = []
                    if isinstance(raw_models, dict):
                        models = [str(k).strip() for k in raw_models.keys() if str(k).strip()]
                    elif isinstance(raw_models, list):
                        models = [str(m).strip() for m in raw_models if str(m).strip()]
                    if def_m and def_m not in models:
                        models.insert(0, def_m)
                    if not def_m and models:
                        def_m = models[0]
                    imported.append(
                        {
                            "id": _slug_id(f"hermes-{name}"),
                            "name": name,
                            "kind": "openai_compat",
                            "base_url": burl,
                            "api_key": key,
                            "default_model": def_m or "gpt-4.1-mini",
                            "models": models or [def_m or "gpt-4.1-mini"],
                            "headers": {},
                            "enabled": True,
                        }
                    )

        current = self._load_raw_config_sync()
        existing_by_url: dict[str, dict[str, Any]] = {}
        for p in current.get("providers") or []:
            if isinstance(p, dict):
                uk = str(p.get("base_url") or "").strip().rstrip("/").lower()
                if uk:
                    existing_by_url[uk] = p

        added = 0
        updated_keys = 0
        for item in imported:
            uk = item["base_url"].lower()
            existing = existing_by_url.get(uk)
            if existing is None:
                if not auto_heal_only or not (current.get("providers") or []):
                    current.setdefault("providers", []).insert(0, item)
                    existing_by_url[uk] = item
                    added += 1
            else:
                # CRITICAL FIX: Backfill missing API key on existing provider matched by base_url!
                if not str(existing.get("api_key") or "").strip() and item["api_key"]:
                    existing["api_key"] = item["api_key"]
                    updated_keys += 1
                # Merge newly discovered models without losing existing ones
                ex_models = [str(m).strip() for m in (existing.get("models") or []) if str(m).strip()]
                for m in item["models"]:
                    if m not in ex_models:
                        ex_models.append(m)
                if ex_models:
                    existing["models"] = ex_models

        if added > 0 or updated_keys > 0:
            if added > 0 and imported:
                first = next((i for i in imported if i["api_key"]), imported[0])
                current["active_provider_id"] = first["id"]
                current["active_model"] = f"{first['id']}::{first['default_model']}"
            self._save_raw_config_sync(current)
            if not auto_heal_only:
                try:
                    sync_all_agents_from_hq(self._config, current)
                except Exception:
                    pass
        return {
            "ok": True,
            "imported_count": added,
            "updated_keys_count": updated_keys,
            "config": self.get_public_config(),
        }

    def _resolve_provider_credentials(self, payload: dict[str, Any]) -> tuple[str, str, str, dict[str, str]]:
        kind = str(payload.get("kind") or "openai_compat").strip().lower()
        base_url = str(payload.get("base_url") or "").strip().rstrip("/")
        raw_key = str(payload.get("api_key") or "").strip()
        pid = str(payload.get("provider_id") or payload.get("id") or "").strip()
        headers = {
            str(k).strip(): str(v).strip()
            for k, v in (payload.get("headers") or {}).items()
            if str(k).strip()
        }
        if (not raw_key or "•" in raw_key) and pid:
            cfg = self._load_raw_config_sync()
            for p in cfg.get("providers") or []:
                if isinstance(p, dict) and str(p.get("id") or "") == pid:
                    raw_key = str(p.get("api_key") or "").strip()
                    if not base_url:
                        base_url = str(p.get("base_url") or "").strip().rstrip("/")
                    if not headers and isinstance(p.get("headers"), dict):
                        headers = {str(k): str(v) for k, v in p["headers"].items()}
                    break
        return kind, base_url, raw_key, headers

    async def fetch_provider_models(self, payload: dict[str, Any]) -> dict[str, Any]:
        kind, base_url, api_key, extra_headers = self._resolve_provider_credentials(payload)
        if not base_url:
            return {"ok": False, "models": [], "error": "Base URL không được để trống."}

        t0 = time.monotonic()
        headers = dict(extra_headers)
        if kind == "anthropic":
            url = base_url if base_url.endswith("/models") else (f"{base_url}/models" if base_url.endswith("/v1") else f"{base_url}/v1/models")
            headers["anthropic-version"] = "2023-06-01"
            if api_key:
                headers["x-api-key"] = api_key
        elif kind == "gemini":
            url = f"{base_url}/models?key={api_key}"
        else:
            url = base_url if base_url.endswith("/models") else f"{base_url}/models"
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(18.0)) as client:
                resp = await client.get(url, headers=headers)
            latency_ms = int((time.monotonic() - t0) * 1000)
            if resp.status_code >= 400:
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "latency_ms": latency_ms,
                    "models": [],
                    "error": f"HTTP {resp.status_code}: {resp.text[:260]}",
                }
            data = resp.json()
            models: list[str] = []
            if kind == "gemini":
                for item in data.get("models") or []:
                    nm = str((item or {}).get("name") or "").removeprefix("models/").strip()
                    if nm and nm not in models:
                        models.append(nm)
            else:
                raw_list = data.get("data") if isinstance(data, dict) else None
                if not isinstance(raw_list, list) and isinstance(data, dict):
                    raw_list = data.get("models")
                if isinstance(raw_list, list):
                    for item in raw_list:
                        if isinstance(item, str) and item.strip():
                            if item.strip() not in models:
                                models.append(item.strip())
                        elif isinstance(item, dict):
                            mid = str(item.get("id") or item.get("name") or "").strip()
                            if mid and mid not in models:
                                models.append(mid)
            models.sort()
            return {
                "ok": True,
                "status_code": resp.status_code,
                "latency_ms": latency_ms,
                "models_count": len(models),
                "models": models,
            }
        except Exception as exc:
            return {
                "ok": False,
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "models": [],
                "error": str(exc)[:260],
            }

    async def test_provider(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self.fetch_provider_models(payload)

    async def get_status(self) -> EngineStatus:
        cfg = await asyncio.to_thread(self._load_raw_config_sync)
        models = self._extract_models_from_config(cfg)
        if not self.is_configured:
            return EngineStatus(
                id="hq",
                name=self.engine_name,
                subtitle=self.engine_subtitle,
                available=False,
                protocol="acp",
                details="Chưa tìm thấy binary hq-agent trên máy này",
                models=models,
            )
        active_pid = str(cfg.get("active_provider_id") or "")
        active_prov = next(
            (p for p in (cfg.get("providers") or []) if isinstance(p, dict) and p.get("id") == active_pid),
            None,
        )
        prov_label = str(active_prov.get("name") or active_pid) if active_prov else "Custom API"
        details = f"Rust ACP ready · {prov_label}"
        if self._client.is_running:
            info = self._client.server_info
            details = f"{info.get('name', 'hq-agent')} v{info.get('version', '1.0.0')} · {prov_label}"
        return EngineStatus(
            id="hq",
            name=self.engine_name,
            subtitle=self.engine_subtitle,
            available=True,
            protocol="acp",
            details=details,
            models=models,
        )

    def _read_db_sessions_sync(self, cwd: str | None = None) -> list[dict[str, Any]]:
        if not self._db_path.is_file():
            return []
        try:
            conn = sqlite3.connect(f"file:{self._db_path}?mode=ro", uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            try:
                if cwd:
                    rows = conn.execute(
                        "SELECT session_id, title, cwd, model, updated_at FROM sessions WHERE cwd = ? ORDER BY updated_at DESC LIMIT 100",
                        (cwd,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT session_id, title, cwd, model, updated_at FROM sessions ORDER BY updated_at DESC LIMIT 100"
                    ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            return []

        out: list[dict[str, Any]] = []
        for r in rows:
            sid = str(r["session_id"] or "")
            if not sid:
                continue
            running = sid in self._active_tasks and not self._active_tasks[sid].done()
            out.append(
                {
                    "session_id": sid,
                    "engine": "hq",
                    "title": str(r["title"] or f"HQ Agent ({sid[:8]})"),
                    "cwd": str(r["cwd"] or ""),
                    "model": r["model"],
                    "status": "running" if running else "idle",
                    "updated_at": str(r["updated_at"] or ""),
                }
            )
        return out

    async def list_sessions(self, cwd: str | None = None, profile: str | None = None) -> list[dict[str, Any]]:
        db_items = await asyncio.to_thread(self._read_db_sessions_sync, cwd)
        if db_items or not self._client.is_running:
            return db_items
        try:
            return await super().list_sessions(cwd=cwd)
        except Exception:
            return db_items

    async def create_session(
        self,
        cwd: str,
        *,
        title: str | None = None,
        profile: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        session_meta, live_models = await super().create_session(
            cwd,
            title=title,
            model=model,
            reasoning_effort=reasoning_effort,
        )
        cfg = await asyncio.to_thread(self._load_raw_config_sync)
        cfg_models = [m.model_dump() for m in self._extract_models_from_config(cfg)]
        return {"session": session_meta, "models": live_models or cfg_models}

    async def start_prompt(
        self,
        session_id: str,
        prompt: str,
        *,
        cwd: str | None = None,
        profile: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        effective_prompt = prompt
        if self._studio_vault is not None and prompt.strip():
            try:
                hint = await asyncio.to_thread(
                    self._studio_vault.build_capability_prompt_hint,
                    prompt,
                    agent_id="hq",
                )
                if hint:
                    effective_prompt = f"{hint}\n\n{prompt}"
            except Exception:
                pass
        run_id = await super().start_prompt(
            session_id,
            effective_prompt,
            cwd=cwd,
            model=model,
            reasoning_effort=reasoning_effort,
        )
        return {"run_id": run_id, "session_id": session_id}

    async def stop_session(self, session_id: str) -> bool:
        await self.cancel_session(session_id)
        return True

    async def get_session_messages(self, session_id: str, profile: str | None = None) -> list[dict[str, Any]]:
        def _read_sync() -> list[dict[str, Any]]:
            if not self._db_path.is_file():
                return []
            try:
                conn = sqlite3.connect(f"file:{self._db_path}?mode=ro", uri=True, timeout=2.0)
                conn.row_factory = sqlite3.Row
                try:
                    rows = conn.execute(
                        "SELECT role, content, thought, created_at FROM messages WHERE session_id = ? ORDER BY id ASC LIMIT 300",
                        (session_id,),
                    ).fetchall()
                finally:
                    conn.close()
            except sqlite3.Error:
                return []
            out: list[dict[str, Any]] = []
            for r in rows:
                role = str(r["role"] or "")
                content = str(r["content"] or "")
                thought = r["thought"]
                if role not in ("user", "assistant", "system", "tool"):
                    continue
                if role == "tool":
                    continue
                if role == "assistant" and not content.strip() and not thought:
                    continue
                out.append(
                    {
                        "role": role,
                        "content": content,
                        "thought": str(thought) if thought else None,
                        "timestamp": str(r["created_at"] or ""),
                    }
                )
            return out

        return await asyncio.to_thread(_read_sync)

    async def get_quota(self, session_id: str | None = None) -> EngineQuotaSummary:
        cfg = await asyncio.to_thread(self._load_raw_config_sync)
        providers = [p for p in (cfg.get("providers") or []) if isinstance(p, dict)]
        enabled_provs = [p for p in providers if p.get("enabled", True)]
        models = self._extract_models_from_config(cfg)
        mcp_enabled = [m for m in (cfg.get("mcp_servers") or []) if isinstance(m, dict) and m.get("enabled", True)]
        ext = await asyncio.to_thread(self.get_extensions_summary)
        return EngineQuotaSummary(
            engine="hq",
            available=self.is_configured,
            account_tier="Rust v2.0 · Custom API, Skills & Plugins",
            groups=[
                QuotaGroup(
                    name="HQ Agent v2.0 Runtime",
                    description="Rust ACP v1 · Desktop, Self-Learning, Plugins & MCP",
                    buckets=[
                        QuotaBucket(
                            id="providers",
                            name="Providers & Extensions",
                            window=f"{len(enabled_provs)}/{len(providers)} API",
                            remaining_fraction=1.0 if enabled_provs else 0.0,
                            description=(
                                f"{len(models)} model · {ext['skills_total']} skills · "
                                f"{len(ext['plugins'])} plugins · {len(mcp_enabled)} MCP · {len(ext['schedules'])} lịch"
                            ),
                        )
                    ],
                )
            ],
        )

    # ── HQ Agent v2.0 Extensions (Skills, SOUL.md, Memory, Plugins, Schedules) ──

    @property
    def _skills_dir(self) -> Path:
        return self._config.state_dir / "hq_skills"

    @property
    def _plugins_dir(self) -> Path:
        return self._config.state_dir / "hq_plugins"

    @property
    def _soul_path(self) -> Path:
        return self._config.state_dir / "hq_soul.md"

    def _discover_skills_sync(self) -> list[dict[str, Any]]:
        home = Path.home()
        roots: list[tuple[Path, str, bool]] = [
            (self._skills_dir, "hq", True),
            (self._config.state_dir / "studio_vault" / "skills", "vault", False),
            (home / ".agents" / "skills", "agents", False),
            (self._config.hermes_home / "skills", "hermes", False),
        ]
        seen: set[str] = set()
        items: list[dict[str, Any]] = []
        for root, source, editable in roots:
            if not root.is_dir():
                continue
            for dirpath, _, filenames in os.walk(root, followlinks=True):
                if "SKILL.md" not in filenames:
                    continue
                p = Path(dirpath) / "SKILL.md"
                slug = p.parent.name
                key = slug.lower()
                if key in seen:
                    continue
                seen.add(key)
                desc = ""
                name = slug
                try:
                    raw = p.read_text(encoding="utf-8", errors="replace")[:2000]
                    if raw.lstrip("\ufeff").startswith("---"):
                        parts = raw.split("---", 2)
                        if len(parts) >= 2:
                            for ln in parts[1].splitlines():
                                st = ln.strip()
                                if st.startswith("name:"):
                                    v = st.split(":", 1)[1].strip().strip('"').strip("'")
                                    if v:
                                        name = v
                                elif st.startswith("description:"):
                                    v = st.split(":", 1)[1].strip().strip('"').strip("'")
                                    if v:
                                        desc = v
                except OSError:
                    pass
                items.append(
                    {
                        "slug": slug,
                        "name": name,
                        "description": desc[:160],
                        "source": source,
                        "path": str(p),
                        "editable": editable,
                    }
                )
        rank = {"hq": 0, "vault": 1, "agents": 2, "hermes": 3}
        items.sort(key=lambda x: (rank.get(x["source"], 9), x["name"].lower()))
        return items

    def _list_plugins_sync(self) -> list[dict[str, Any]]:
        roots: list[tuple[Path, str]] = [
            (self._plugins_dir, "hq"),
            (self._config.state_dir / "studio_vault" / "plugins", "vault"),
        ]
        out: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for root, source in roots:
            if not root.is_dir():
                continue
            for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
                mf = child / "plugin.json"
                if not child.is_dir() or not mf.is_file():
                    continue
                try:
                    data = json.loads(mf.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(data, dict):
                        pid = str(data.get("id") or child.name).strip()
                        if not pid or pid in seen_ids:
                            continue
                        seen_ids.add(pid)
                        data.setdefault("id", pid)
                        data.setdefault("source", source)
                        data["dir"] = str(child)
                        out.append(data)
                except Exception:
                    continue
        return out

    def _read_db_memories_and_schedules_sync(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if not self._db_path.is_file():
            return [], []
        memories: list[dict[str, Any]] = []
        schedules: list[dict[str, Any]] = []
        try:
            conn = sqlite3.connect(f"file:{self._db_path}?mode=ro", uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            try:
                tables = {
                    str(r[0])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "memory" in tables:
                    for r in conn.execute("SELECT key, value, updated_at FROM memory ORDER BY updated_at DESC LIMIT 80").fetchall():
                        memories.append(
                            {
                                "key": str(r["key"]),
                                "value": str(r["value"]),
                                "updated_at": str(r["updated_at"]),
                            }
                        )
                if "schedules" in tables:
                    for r in conn.execute(
                        "SELECT id, name, prompt, cwd, interval_secs, one_shot, enabled, next_run_at, last_run_at, last_status, last_result "
                        "FROM schedules ORDER BY next_run_at ASC LIMIT 80"
                    ).fetchall():
                        schedules.append(
                            {
                                "id": str(r["id"]),
                                "name": str(r["name"]),
                                "prompt": str(r["prompt"]),
                                "cwd": str(r["cwd"]),
                                "interval_secs": int(r["interval_secs"]),
                                "one_shot": bool(r["one_shot"]),
                                "enabled": bool(r["enabled"]),
                                "next_run_at": str(r["next_run_at"]),
                                "last_run_at": str(r["last_run_at"]),
                                "last_status": str(r["last_status"]),
                                "last_result": str(r["last_result"]),
                            }
                        )
            finally:
                conn.close()
        except sqlite3.Error:
            pass
        return memories, schedules

    def get_extensions_summary(self) -> dict[str, Any]:
        skills = self._discover_skills_sync()
        plugins = self._list_plugins_sync()
        memories, schedules = self._read_db_memories_and_schedules_sync()
        soul_md = ""
        if self._soul_path.is_file():
            try:
                soul_md = self._soul_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        return {
            "ok": True,
            "skills_total": len(skills),
            "skills_counts": {
                "hq": sum(1 for s in skills if s["source"] == "hq"),
                "vault": sum(1 for s in skills if s["source"] == "vault"),
                "agents": sum(1 for s in skills if s["source"] == "agents"),
                "hermes": sum(1 for s in skills if s["source"] == "hermes"),
            },
            "skills": skills,
            "plugins": plugins,
            "soul_md": soul_md,
            "memories": memories,
            "schedules": schedules,
        }

    def save_skill(self, payload: dict[str, Any]) -> dict[str, Any]:
        slug = _slug_id(str(payload.get("name") or payload.get("slug") or ""))
        if len(slug) < 2:
            raise ValueError("Tên skill phải có ít nhất 2 ký tự.")
        desc = str(payload.get("description") or "").strip().replace("\n", " ")
        content = str(payload.get("content") or "").strip()
        if not content:
            raise ValueError("Nội dung hướng dẫn SKILL.md không được để trống.")
        target_dir = self._skills_dir / slug
        target_dir.mkdir(parents=True, exist_ok=True)
        if content.startswith("---"):
            final_md = content + "\n"
        else:
            safe_desc = desc.replace('"', '\\"')
            final_md = f'---\nname: {slug}\ndescription: "{safe_desc}"\n---\n\n{content}\n'
        (target_dir / "SKILL.md").write_text(final_md, encoding="utf-8")
        return {"ok": True, "slug": slug, "extensions": self.get_extensions_summary()}

    def read_skill(self, slug: str) -> dict[str, Any]:
        needle = slug.strip().lower()
        for item in self._discover_skills_sync():
            if item["slug"].lower() == needle or item["name"].lower() == needle:
                p = Path(item["path"])
                content = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
                return {"ok": True, "skill": item, "content": content}
        raise KeyError(f"Không tìm thấy skill '{slug}'.")

    def delete_skill(self, slug: str) -> dict[str, Any]:
        import shutil

        clean = _slug_id(slug)
        target = self._skills_dir / clean
        if not target.is_dir():
            raise KeyError(f"Không tìm thấy HQ skill '{clean}' để xóa.")
        shutil.rmtree(target)
        return {"ok": True, "deleted": clean, "extensions": self.get_extensions_summary()}

    def save_soul(self, content: str) -> dict[str, Any]:
        self._config.state_dir.mkdir(parents=True, exist_ok=True)
        self._soul_path.write_text(content, encoding="utf-8")
        return {"ok": True, "extensions": self.get_extensions_summary()}


    def _ensure_db_tables_sync(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS memory (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS schedules (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                prompt TEXT NOT NULL,
                cwd TEXT NOT NULL DEFAULT '',
                interval_secs INTEGER NOT NULL DEFAULT 3600,
                one_shot INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                next_run_at TEXT NOT NULL,
                last_run_at TEXT NOT NULL DEFAULT '',
                last_status TEXT NOT NULL DEFAULT '',
                last_result TEXT NOT NULL DEFAULT ''
            );
            """
        )

    def upsert_memory(self, key: str, value: str) -> dict[str, Any]:
        from datetime import datetime, timezone

        k = key.strip()
        if not k:
            raise ValueError("Memory key không được để trống.")
        self._config.state_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        try:
            self._ensure_db_tables_sync(conn)
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                "INSERT INTO memory (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (k, value, now),
            )
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "extensions": self.get_extensions_summary()}


    def delete_memory(self, key: str) -> dict[str, Any]:
        if self._db_path.is_file():
            conn = sqlite3.connect(str(self._db_path), timeout=5.0)
            try:
                self._ensure_db_tables_sync(conn)
                conn.execute("DELETE FROM memory WHERE key = ?", (key,))
                conn.commit()
            finally:
                conn.close()
        return {"ok": True, "extensions": self.get_extensions_summary()}


    def save_plugin(self, payload: dict[str, Any]) -> dict[str, Any]:
        pid = _slug_id(str(payload.get("id") or payload.get("name") or ""))
        if len(pid) < 2:
            raise ValueError("Plugin ID phải có ít nhất 2 ký tự.")
        pdir = self._plugins_dir / pid
        pdir.mkdir(parents=True, exist_ok=True)

        script_name = str(payload.get("script_name") or "").strip()
        script_content = payload.get("script_content")
        if script_name and isinstance(script_content, str) and ".." not in script_name and "/" not in script_name and "\\" not in script_name:
            sp = pdir / script_name
            sp.write_text(script_content, encoding="utf-8")
            try:
                os.chmod(sp, 0o755)
            except OSError:
                pass

        manifest = {
            "id": pid,
            "name": str(payload.get("name") or pid).strip()[:80],
            "version": str(payload.get("version") or "1.0.0").strip(),
            "description": str(payload.get("description") or "").strip()[:240],
            "enabled": bool(payload.get("enabled", True)),
            "tools": payload.get("tools") if isinstance(payload.get("tools"), list) else [],
            "hooks": payload.get("hooks") if isinstance(payload.get("hooks"), dict) else {},
        }
        (pdir / "plugin.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return {"ok": True, "plugin": manifest, "extensions": self.get_extensions_summary()}

    def delete_plugin(self, plugin_id: str) -> dict[str, Any]:
        import shutil

        pid = _slug_id(plugin_id)
        pdir = self._plugins_dir / pid
        if not pdir.is_dir():
            raise KeyError(f"Không tìm thấy plugin '{pid}'.")
        shutil.rmtree(pdir)
        return {"ok": True, "deleted": pid, "extensions": self.get_extensions_summary()}

    def save_schedule(self, payload: dict[str, Any]) -> dict[str, Any]:
        import secrets
        from datetime import datetime, timedelta, timezone

        self._config.state_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        try:
            self._ensure_db_tables_sync(conn)
            job_id = str(payload.get("id") or "").strip()
            if job_id and "enabled" in payload and "prompt" not in payload:
                conn.execute(
                    "UPDATE schedules SET enabled = ? WHERE id = ?",
                    (1 if payload["enabled"] else 0, job_id),
                )
            else:
                jid = job_id or f"job_{secrets.token_hex(4)}"
                name = str(payload.get("name") or "HQ Scheduled Task").strip()[:80]
                prompt = str(payload.get("prompt") or "").strip()
                if not prompt:
                    raise ValueError("Prompt lịch chạy không được để trống.")
                interval = max(60, min(86400 * 30, int(payload.get("interval_secs") or 3600)))
                one_shot = 1 if payload.get("one_shot") else 0
                enabled = 1 if payload.get("enabled", True) else 0
                cwd = str(payload.get("cwd") or (self._config.workspace_roots[0] if self._config.workspace_roots else Path.home()))
                next_run = (datetime.now(timezone.utc) + timedelta(seconds=interval)).isoformat()
                conn.execute(
                    "INSERT INTO schedules (id, name, prompt, cwd, interval_secs, one_shot, enabled, next_run_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET name=excluded.name, prompt=excluded.prompt, cwd=excluded.cwd, "
                    "interval_secs=excluded.interval_secs, one_shot=excluded.one_shot, enabled=excluded.enabled, next_run_at=excluded.next_run_at",
                    (jid, name, prompt, cwd, interval, one_shot, enabled, next_run),
                )
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "extensions": self.get_extensions_summary()}


    def delete_schedule(self, job_id: str) -> dict[str, Any]:
        if self._db_path.is_file():
            conn = sqlite3.connect(str(self._db_path), timeout=5.0)
            try:
                self._ensure_db_tables_sync(conn)
                conn.execute("DELETE FROM schedules WHERE id = ?", (job_id,))
                conn.commit()
            finally:
                conn.close()
        return {"ok": True, "extensions": self.get_extensions_summary()}

    @staticmethod
    def _normalize_autonomy(raw: Any) -> dict[str, Any]:
        src = raw if isinstance(raw, dict) else {}
        mode = str(src.get("mode") or "autonomous").strip().lower()
        if mode not in ("autonomous", "guarded", "manual"):
            mode = "autonomous"

        def _clamp_int(key: str, default: int, lo: int, hi: int) -> int:
            try:
                val = int(src.get(key) if src.get(key) is not None else default)
            except (TypeError, ValueError):
                val = default
            return max(lo, min(hi, val))

        return {
            "mode": mode,
            "auto_resolve_ambiguity": bool(src.get("auto_resolve_ambiguity", True)),
            "allow_tier2_without_ask": bool(src.get("allow_tier2_without_ask", True)),
            "hard_block_destructive": bool(src.get("hard_block_destructive", True)),
            "max_reflexion_retries": _clamp_int("max_reflexion_retries", 3, 1, 8),
            "max_plan_nudges": _clamp_int("max_plan_nudges", 3, 0, 6),
            "max_autonomy_nudges": _clamp_int("max_autonomy_nudges", 4, 0, 6),
            "max_escalations": _clamp_int("max_escalations", 1, 0, 3),
        }

    def list_decisions(self, session_id: str | None = None, limit: int = 50) -> dict[str, Any]:
        if not self._db_path.is_file():
            return {"ok": True, "decisions": []}
        lim = max(1, min(200, int(limit or 50)))
        items: list[dict[str, Any]] = []
        try:
            conn = sqlite3.connect(f"file:{self._db_path}?mode=ro", uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            try:
                tables = {
                    str(r[0])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "autonomous_decisions" in tables:
                    sid = (session_id or "").strip()
                    if sid:
                        rows = conn.execute(
                            "SELECT id, session_id, kind, risk_tier, tool_name, summary, reason, created_at "
                            "FROM autonomous_decisions WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                            (sid, lim),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT id, session_id, kind, risk_tier, tool_name, summary, reason, created_at "
                            "FROM autonomous_decisions ORDER BY id DESC LIMIT ?",
                            (lim,),
                        ).fetchall()
                    for r in rows:
                        items.append(
                            {
                                "id": int(r["id"]),
                                "session_id": str(r["session_id"]),
                                "kind": str(r["kind"]),
                                "risk_tier": str(r["risk_tier"]),
                                "tool_name": str(r["tool_name"]),
                                "summary": str(r["summary"]),
                                "reason": str(r["reason"]),
                                "created_at": str(r["created_at"]),
                            }
                        )
            finally:
                conn.close()
        except sqlite3.Error:
            pass
        return {"ok": True, "decisions": items}

    def audit_extensions(self) -> dict[str, Any]:
        """Static security audit across HQ custom skills and plugins (mirrors Rust security.rs)."""
        rules: list[tuple[re.Pattern[str], str, bool]] = [
            (re.compile(r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(/|~|\$HOME|\*)(\s|$|;|&&|\|)", re.I), "Destructive filesystem wipe (rm -rf)", True),
            (re.compile(r"\b(curl|wget)\b[^\n|]{0,180}\|\s*(ba)?sh\b", re.I), "Remote pipe-to-shell (curl/wget | sh)", True),
            (re.compile(r"/dev/tcp/[0-9a-zA-Z.\-]+/\d+", re.I), "Suspicious reverse shell (/dev/tcp)", True),
            (re.compile(r"\b(mkfs|diskpart|format\s+[a-z]:)", re.I), "Destructive disk formatting", True),
            (re.compile(r"(sk-[a-zA-Z0-9]{24,}|ghp_[a-zA-Z0-9]{20,})", re.I), "Hardcoded API key/token detected", False),
        ]
        findings: list[dict[str, Any]] = []
        high = False
        skills_audited = 0
        plugins_audited = 0

        if self._skills_dir.is_dir():
            for p in self._skills_dir.rglob("SKILL.md"):
                skills_audited += 1
                txt = p.read_text(encoding="utf-8", errors="replace")
                for rx, msg, is_high in rules:
                    if rx.search(txt):
                        high = high or is_high
                        findings.append({"kind": "skill", "id": p.parent.name, "severity": "high" if is_high else "warning", "message": msg})

        if self._plugins_dir.is_dir():
            for child in self._plugins_dir.iterdir():
                if not child.is_dir():
                    continue
                plugins_audited += 1
                for f in child.rglob("*"):
                    if f.is_file() and f.stat().st_size < 512_000:
                        txt = f.read_text(encoding="utf-8", errors="replace")
                        for rx, msg, is_high in rules:
                            if rx.search(txt):
                                high = high or is_high
                                findings.append({"kind": "plugin", "id": child.name, "file": f.name, "severity": "high" if is_high else "warning", "message": msg})

        return {
            "ok": True,
            "risk_level": "high" if high else ("warning" if findings else "safe"),
            "skills_audited": skills_audited,
            "plugins_audited": plugins_audited,
            "findings": findings,
        }
