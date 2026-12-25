from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig
from agent_gateway.studio_vault import StudioVault


def _make_app(tmp_path: Path):
    hermes_home = tmp_path / "hermes"
    (hermes_home / "profiles" / "dev").mkdir(parents=True)
    (hermes_home / "profiles" / "dev" / "SOUL.md").write_text("# Dev Agent\nChuyên lập trình fullstack.\n", encoding="utf-8")
    (hermes_home / "profiles" / "qc").mkdir(parents=True)
    (hermes_home / "profiles" / "qc" / "SOUL.md").write_text("# QC Agent\nKiểm thử và rà soát lỗi.\n", encoding="utf-8")
    (hermes_home / "cron").mkdir(parents=True)
    (hermes_home / "cron" / "jobs.json").write_text(
        '{"jobs": [{"id": "hm-job-1", "name": "Daily Security Scan", "prompt": "Check OWASP", "schedule": {"expr": "0 8 * * *", "display": "8am daily"}, "enabled": true}]}',
        encoding="utf-8",
    )

    cfg = GatewayConfig(
        api_token="vault-roster-secret",
        workspace_roots=[tmp_path],
        state_dir=tmp_path / "state",
        hermes_home=hermes_home,
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)
    # Isolate skill symlink projection inside tmp_path so tests never touch user's real ~/.agents or ~/.claude
    rt.studio_vault = StudioVault(
        cfg.state_dir,
        agents_skills_dir=tmp_path / "agy_skills",
        hermes_skills_dir=hermes_home / "skills",
        claude_skills_dir=tmp_path / "claude_skills",
    )
    app = create_app(rt)
    return app, rt, tmp_path


def test_studio_vault_skills_compile_plugin_and_github_repo(tmp_path: Path):
    app, rt, root = _make_app(tmp_path)
    client = TestClient(app)
    hdr = {"Authorization": "Bearer vault-roster-secret"}

    # 1. Create a Skill in Studio Vault & project to HQ + Hermes + Harness
    r_sk = client.post(
        "/v1/vault/skills",
        headers=hdr,
        json={
            "slug": "invoice-parser",
            "name": "Invoice Parser",
            "description": "Trích xuất hóa đơn VAT sang JSON",
            "content": "# Invoice Parser\nĐọc PDF hóa đơn và xuất JSON chuẩn.\n",
            "script_name": "parse.py",
            "script_content": "import sys\nprint('PARSED_OK:' + ' '.join(sys.argv[1:]))\n",
            "assigned_agents": ["hq", "hermes", "harness"],
        },
    )
    assert r_sk.status_code == 200
    assert (root / "state" / "hq_skills" / "invoice-parser" / "SKILL.md").is_file()
    assert (root / "hermes" / "skills" / "invoice-parser" / "SKILL.md").is_file()
    assert (root / "claude_skills" / "invoice-parser" / "SKILL.md").is_file()

    # 2. Compile Skill -> Plugin (#4) with Harness bundle export & execute via Studio Vault MCP!
    r_cmp = client.post(
        "/v1/vault/skills/invoice-parser/compile-plugin",
        headers=hdr,
        json={"export_harness": True, "assigned_agents": ["hq", "hermes", "harness"]},
    )
    assert r_cmp.status_code == 200
    cmp_body = r_cmp.json()
    assert cmp_body["mode"] == "executable_script"
    pid = cmp_body["plugin"]["id"]
    assert (root / "state" / "studio_vault" / "plugins" / pid / "harness-bundle" / "package.json").is_file()
    assert (root / "state" / "hq_plugins" / pid / "plugin.json").is_file()

    # Execute compiled plugin through unified MCP `/v1/mcp/vault`
    r_mcp = client.post(
        "/v1/mcp/vault",
        headers=hdr,
        json={
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "vault_run_plugin",
                "arguments": {"plugin_id": pid, "tool_name": "run", "arguments": {"query": "HD-2026"}},
            },
        },
    )
    assert r_mcp.status_code == 200
    assert "PARSED_OK:HD-2026" in r_mcp.json()["result"]["content"][0]["text"]

    # 3. Add a Repo into GitHub Repo Vault (#5), auto-categorize, search via FTS5, and assign to Hermes + HQ
    sample_repo = root / "sample_scraper_repo"
    sample_repo.mkdir()
    (sample_repo / "README.md").write_text("# Fast Scraper\nAdaptive playwright web scraper for structured data.\n", encoding="utf-8")
    (sample_repo / "scraper.py").write_text("def fetch_adaptive_dom(url: str) -> dict:\n    return {'url': url, 'ok': True}\n", encoding="utf-8")

    r_repo = client.post(
        "/v1/vault/repos",
        headers=hdr,
        json={
            "url": "https://github.com/demo/fast-scraper",
            "local_source_path": str(sample_repo),
            "assigned_agents": ["hq", "hermes", "harness"],
        },
    )
    assert r_repo.status_code == 200
    repo = r_repo.json()["repo"]
    assert repo["slug"] == "fast-scraper"
    assert repo["category"] == "scraping-data"
    assert "hermes" in repo["assigned_agents"]
    # Pointer skill automatically projected so Hermes/Harness/HQ discover it with ~0 bloat!
    assert (root / "hermes" / "skills" / "repo-fast-scraper" / "SKILL.md").is_file()

    # Search repo via MCP
    r_search = client.post(
        "/v1/mcp/vault",
        headers=hdr,
        json={
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "repo_search",
                "arguments": {"repo": "fast-scraper", "query": "fetch_adaptive_dom"},
            },
        },
    )
    assert r_search.status_code == 200
    assert "scraper.py" in r_search.json()["result"]["content"][0]["text"]

    rt.memory_hub.close()
    rt.store.close()
    rt.auth_store.close()
    rt.fleet_store.close()


def test_agent_roster_groups_connections_and_routines(tmp_path: Path):
    app, rt, root = _make_app(tmp_path)
    client = TestClient(app)
    hdr = {"Authorization": "Bearer vault-roster-secret"}

    # 1. Auto-discovered 4 Core Engines + 2 Hermes Profiles (dev, qc)
    r_agents = client.get("/v1/studio/agents", headers=hdr)
    assert r_agents.status_code == 200
    ids = {a["agent_id"] for a in r_agents.json()["agents"]}
    assert {"core:hq", "core:hermes", "core:harness", "core:antigravity", "hermes:dev", "hermes:qc"}.issubset(ids)

    # 2. Create Custom Job Agent (backed by Hermes -> creates real Hermes profile too!)
    r_new = client.post(
        "/v1/studio/agents",
        headers=hdr,
        json={
            "name": "SEO Writer",
            "engine": "hermes",
            "role": "Viết bài chuẩn SEO & phân tích từ khóa",
            "system_prompt": "# SEO Writer\nLuôn tối ưu heading H1/H2.",
        },
    )
    assert r_new.status_code == 200
    assert (root / "hermes" / "profiles" / "seo-writer" / "SOUL.md").is_file()

    # 3. Create a Multi-Agent Group combining Hermes + Harness + Antigravity IDE (#7)
    r_grp = client.post(
        "/v1/studio/agent-groups",
        headers=hdr,
        json={
            "name": "Core Trio Squad",
            "mode": "parallel_council",
            "members": ["core:hermes", "core:harness", "core:antigravity", "hermes:qc"],
            "workspace_cwd": str(root),
        },
    )
    assert r_grp.status_code == 200
    grp = r_grp.json()["group"]
    assert len(grp["members"]) == 4

    # 4. Unified Connections & Routines (#9)
    r_conn = client.get("/v1/studio/connections", headers=hdr)
    assert r_conn.status_code == 200
    conn_ids = {c["id"] for c in r_conn.json()["connections"]}
    assert "studio-mcp-memory" in conn_ids
    assert "studio-mcp-vault" in conn_ids

    r_rout = client.get("/v1/studio/routines", headers=hdr)
    assert r_rout.status_code == 200
    assert any(j["id"] == "hm-job-1" and j["source"] == "hermes" for j in r_rout.json()["routines"])

    # Create an HQ routine from the same unified API
    r_add_r = client.post(
        "/v1/studio/routines",
        headers=hdr,
        json={"source": "hq", "name": "Hourly Health Check", "prompt": "Check server health", "interval_secs": 3600},
    )
    assert r_add_r.status_code == 200
    assert any(j["name"] == "Hourly Health Check" and j["source"] == "hq" for j in r_add_r.json()["routines"])

    rt.memory_hub.close()
    rt.store.close()
    rt.auth_store.close()
    rt.fleet_store.close()
