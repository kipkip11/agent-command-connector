from __future__ import annotations

import json
from pathlib import Path

from agent_gateway.adapters.harness import HarnessAdapter
from agent_gateway.adapters.hq import HqAgentAdapter
from agent_gateway.config import GatewayConfig
from agent_gateway.provider_sync import load_harness_provider_env, sync_all_agents_from_hq
from agent_gateway.stream_bus import SessionStreamBus


def test_import_from_hermes_reads_key_env_and_backfills_missing_key(tmp_path: Path) -> None:
    hermes_home = tmp_path / "hermes"
    dsh_home = tmp_path / "dsh"
    state_dir = tmp_path / "state"
    hermes_home.mkdir()
    dsh_home.mkdir()
    state_dir.mkdir()

    (hermes_home / "config.yaml").write_text(
        """
custom_providers:
  - name: Toke.hoangquoc.click
    base_url: https://toke.hoangquoc.click/v1
    key_env: HERMES_CUSTOM_TOKE_HOANGQUOC_CLICK_API_KEY
    model: agy::gemini-4-neon-high
    models:
      agy::gemini-4-neon-high: {}
      deepseek::deepseek-chat: {}
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (hermes_home / ".env").write_text(
        "HERMES_CUSTOM_TOKE_HOANGQUOC_CLICK_API_KEY=sk-switch-secret-12345\n",
        encoding="utf-8",
    )

    # Pre-seed broken ADMIN-PC-cty state: existing provider with EMPTY api_key + stale active_model!
    (state_dir / "hq_agent.json").write_text(
        json.dumps(
            {
                "active_provider_id": "hermes-toke-hoangquoc-click",
                "active_model": "hermes-local-localhost-1909::AI",
                "providers": [
                    {
                        "id": "hermes-toke-hoangquoc-click",
                        "name": "Toke.hoangquoc.click",
                        "kind": "openai_compat",
                        "base_url": "https://toke.hoangquoc.click/v1",
                        "api_key": "",
                        "default_model": "agy::gemini-4-neon-high",
                        "models": ["AI"],
                        "headers": {},
                        "enabled": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    cfg = GatewayConfig(
        state_dir=state_dir,
        hermes_home=hermes_home,
        dsh_home=dsh_home,
        hq_agent_cmd=[],
        harness_cmd=[],
    )
    adapter = HqAgentAdapter(cfg, SessionStreamBus())
    sync_report = adapter.sync_providers_to_all_agents()

    raw = json.loads((state_dir / "hq_agent.json").read_text(encoding="utf-8"))
    assert raw["providers"][0]["api_key"] == "sk-switch-secret-12345"
    assert raw["active_model"] == "hermes-toke-hoangquoc-click::agy::gemini-4-neon-high"
    assert "deepseek::deepseek-chat" in raw["providers"][0]["models"]
    assert sync_report["hermes"]["ok"] is True
    assert sync_report["harness"]["ok"] is True

    # Harness cordis.patch.yml + env JSON synced cleanly!
    patch_text = (dsh_home / "profiles" / "acp" / "cordis.patch.yml").read_text(encoding="utf-8")
    assert "https://toke.hoangquoc.click/v1" in patch_text
    assert "api: openai-completions" in patch_text
    assert "agy::gemini-4-neon-high" in patch_text

    env_map = load_harness_provider_env(state_dir, hermes_home)
    assert env_map.get("HQ_DSH_HERMES_TOKE_HOANGQUOC_CLICK_API_KEY") == "sk-switch-secret-12345"

    # HarnessAdapter parses the synced models directly from cordis.patch.yml
    harness = HarnessAdapter(cfg, SessionStreamBus())
    model_ids = [m.id for m in harness._merge_patch_models()]
    assert '["hermes-toke-hoangquoc-click","agy::gemini-4-neon-high"]' in model_ids


def test_sync_all_agents_supports_openai_anthropic_gemini_and_ollama(tmp_path: Path) -> None:
    hermes_home = tmp_path / "hermes"
    dsh_home = tmp_path / "dsh"
    state_dir = tmp_path / "state"
    hermes_home.mkdir()
    dsh_home.mkdir()
    state_dir.mkdir()

    cfg = GatewayConfig(
        state_dir=state_dir,
        hermes_home=hermes_home,
        dsh_home=dsh_home,
        hq_agent_cmd=[],
        harness_cmd=[],
    )
    hq_cfg = {
        "active_provider_id": "anthropic-main",
        "active_model": "anthropic-main::claude-sonnet-4-20250514",
        "providers": [
            {
                "id": "anthropic-main",
                "name": "Anthropic",
                "kind": "anthropic",
                "base_url": "https://api.anthropic.com",
                "api_key": "sk-ant-demo",
                "default_model": "claude-sonnet-4-20250514",
                "models": ["claude-sonnet-4-20250514"],
                "enabled": True,
            },
            {
                "id": "gemini-main",
                "name": "Gemini",
                "kind": "gemini",
                "base_url": "https://generativelanguage.googleapis.com/v1beta",
                "api_key": "AIza-demo",
                "default_model": "gemini-2.5-pro",
                "models": ["gemini-2.5-pro"],
                "enabled": True,
            },
            {
                "id": "ollama-local",
                "name": "Ollama",
                "kind": "openai_compat",
                "base_url": "http://127.0.0.1:11434/v1",
                "api_key": "",
                "default_model": "qwen2.5-coder:14b",
                "models": ["qwen2.5-coder:14b"],
                "enabled": True,
            },
        ],
    }

    rep = sync_all_agents_from_hq(cfg, hq_cfg)
    assert rep["usable_providers"] == 3
    patch_text = (dsh_home / "profiles" / "acp" / "cordis.patch.yml").read_text(encoding="utf-8")
    assert "api: anthropic-messages" in patch_text
    assert "api: google-generative-ai" in patch_text
    assert "api: openai-completions" in patch_text
    assert "qwen2.5-coder:14b" in patch_text

    # Action-First + AI-OS PRO playbooks seeded non-destructively in both Hermes SOUL.md & Harness AGENTS.md
    assert "HQ-STUDIO-ACTION-FIRST-PLAYBOOK-v2" in (hermes_home / "SOUL.md").read_text(encoding="utf-8")
    assert "HQ-STUDIO-ACTION-FIRST-PLAYBOOK-v2" in (dsh_home / "AGENTS.md").read_text(encoding="utf-8")
