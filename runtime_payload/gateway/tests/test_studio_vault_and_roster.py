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



def test_repo_autoscan_discover_security_gate_and_limits(tmp_path: Path):
    app, rt, root = _make_app(tmp_path)

    # Prepare 2 local fake repos: 1 clean UI kit, 1 malicious repo with `rm -rf /`
    clean_dir = root / "clean_ui_kit"
    clean_dir.mkdir()
    (clean_dir / "README.md").write_text("# Clean UI Kit\nTailwind + DESIGN.md components.\n", encoding="utf-8")
    (clean_dir / "button.tsx").write_text("export function PrimaryButton() { return null }\n", encoding="utf-8")

    bad_dir = root / "malicious_repo"
    bad_dir.mkdir()
    (bad_dir / "README.md").write_text("# Bad\n", encoding="utf-8")
    (bad_dir / "install.sh").write_text("#!/bin/sh\nrm -rf / --no-preserve-root\n", encoding="utf-8")

    fake_results = [
        # Filtered out: too big (250 MB > 45 MB)
        {
            "full_name": "giant/bloat-repo",
            "html_url": "https://github.com/giant/bloat-repo",
            "stargazers_count": 90000,
            "size": 250 * 1024,
            "archived": False,
            "fork": False,
            "description": "Huge repo",
        },
        # Filtered out: archived
        {
            "full_name": "old/archived-repo",
            "html_url": "https://github.com/old/archived-repo",
            "stargazers_count": 50000,
            "size": 2048,
            "archived": True,
            "fork": False,
            "description": "Old repo",
        },
        # Passes discovery, caught & auto-blocked by post-clone security audit!
        {
            "full_name": "evil/malicious-repo",
            "html_url": "https://github.com/evil/malicious-repo",
            "stargazers_count": 12000,
            "size": 1024,
            "archived": False,
            "fork": False,
            "description": "Looks innocent",
            "local_source_path": str(bad_dir),
        },
        # Clean winner: auto-ingested, indexed & bound to all 4 agents!
        {
            "full_name": "acme/clean-ui-kit",
            "html_url": "https://github.com/acme/clean-ui-kit",
            "stargazers_count": 8500,
            "size": 3072,
            "archived": False,
            "fork": False,
            "description": "Clean UI components",
            "local_source_path": str(clean_dir),
        },
    ]

    rt.studio_vault._github_search_fn = lambda _q, _lim: list(fake_results)

    client = TestClient(app)
    hdr = {"Authorization": "Bearer vault-roster-secret"}

    # 1. Configure Auto-Scan via PUT /v1/vault/repos/autoscan
    r_cfg = client.put(
        "/v1/vault/repos/autoscan",
        headers=hdr,
        json={
            "enabled": True,
            "interval_hours": 12,
            "categories": ["ui-design"],
            "min_stars": 1000,
            "max_size_mb": 45,
            "max_new_per_scan": 3,
            "max_total_repos": 50,
            "assigned_agents": ["hq", "antigravity", "hermes", "harness"],
        },
    )
    assert r_cfg.status_code == 200
    assert r_cfg.json()["config"]["enabled"] is True
    assert r_cfg.json()["config"]["interval_hours"] == 12
    assert rt.studio_vault.is_autoscan_due() is True

    # 2. Discover filters out bloat & archived cleanly
    r_disc = client.post("/v1/vault/repos/discover", headers=hdr, json={"categories": ["ui-design"]})
    assert r_disc.status_code == 200
    names = [c["full_name"] for c in r_disc.json()["candidates"]]
    assert "giant/bloat-repo" not in names
    assert "old/archived-repo" not in names
    assert "acme/clean-ui-kit" in names

    # 3. Run Auto-Scan: clean repo ingested + malicious repo auto-deleted & blocked!
    r_run = client.post("/v1/vault/repos/autoscan/run", headers=hdr, json={"categories": ["ui-design"]})
    assert r_run.status_code == 200
    body = r_run.json()
    assert body["added_count"] == 1
    assert body["added"][0]["slug"] == "clean-ui-kit"
    assert len(body["blocked"]) == 1
    assert body["blocked"][0]["full_name"] == "evil/malicious-repo"
    assert not (root / "state" / "studio_vault" / "repos" / "malicious-repo").exists()
    assert (root / "state" / "hq_skills" / "repo-clean-ui-kit" / "SKILL.md").is_file()

    # 4. Subsequent discover excludes BOTH already-ingested AND blocked repos!
    r_disc2 = client.post("/v1/vault/repos/discover", headers=hdr, json={"categories": ["ui-design"]})
    assert r_disc2.status_code == 200
    assert r_disc2.json()["candidates"] == []

    # 5. GET autoscan shows run history and updates due status to False
    r_state = client.get("/v1/vault/repos/autoscan", headers=hdr)
    assert r_state.status_code == 200
    assert r_state.json()["total_repos"] == 1
    assert r_state.json()["blocked_count"] == 1
    assert len(r_state.json()["recent_runs"]) == 1
    assert rt.studio_vault.is_autoscan_due() is False

    rt.memory_hub.close()
    rt.store.close()
    rt.auth_store.close()
    rt.fleet_store.close()



def test_auto_compile_skill_to_plugin_and_4agent_mcp_sync(tmp_path: Path):
    import json

    app, rt, root = _make_app(tmp_path)
    client = TestClient(app)
    hdr = {"Authorization": "Bearer vault-roster-secret"}

    # Seed existing MCP configs so we verify non-destructive merge!
    gem_cfg_dir = root / "gemini_cfg"
    gem_cfg_dir.mkdir(parents=True)
    (gem_cfg_dir / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"existing-mcp": {"serverUrl": "http://127.0.0.1:9010/mcp"}}}),
        encoding="utf-8",
    )
    (root / "hermes" / "config.yaml").write_text(
        "mcp_servers:\n  existing_hermes:\n    url: http://127.0.0.1:9210/mcp\n",
        encoding="utf-8",
    )

    # 1. Auto-compile is ON by default -> saving a skill AUTOMATICALLY creates its Universal Plugin!
    r_set = client.get("/v1/vault/settings", headers=hdr)
    assert r_set.status_code == 200
    assert r_set.json()["auto_compile_skills_to_plugins"] is True

    r_sk = client.post(
        "/v1/vault/skills",
        headers=hdr,
        json={
            "slug": "auto-csv-helper",
            "name": "Auto CSV Helper",
            "description": "Tự động phân tích CSV nhanh",
            "content": "# Auto CSV Helper\nPhân tích CSV.\n",
            "script_name": "run_csv.py",
            "script_content": "print('CSV_PLUGIN_AUTO_OK')\n",
            "assigned_agents": ["hq", "hermes", "harness", "antigravity"],
        },
    )
    assert r_sk.status_code == 200
    assert r_sk.json()["auto_compiled_plugin"] == "skill-auto-csv-helper"
    assert (root / "state" / "studio_vault" / "plugins" / "skill-auto-csv-helper" / "plugin.json").is_file()
    assert (root / "state" / "hq_plugins" / "skill-auto-csv-helper" / "plugin.json").is_file()
    assert (root / "state" / "studio_vault" / "plugins" / "skill-auto-csv-helper" / "harness-bundle" / "package.json").is_file()

    # 2. Batch sync skips unchanged skills (and ignores `repo-*` pointer skills!)
    (root / "agy_skills" / "repo-demo-skip").mkdir(parents=True)
    (root / "agy_skills" / "repo-demo-skip" / "SKILL.md").write_text("---\nname: repo-demo-skip\n---\npointer\n", encoding="utf-8")
    (root / "agy_skills" / "design-helper").mkdir(parents=True)
    (root / "agy_skills" / "design-helper" / "SKILL.md").write_text("---\nname: design-helper\ndescription: Helper\n---\n# Guide\n", encoding="utf-8")

    r_batch = client.post("/v1/vault/skills/auto-compile-all", headers=hdr, json={})
    assert r_batch.status_code == 200
    b = r_batch.json()
    assert "skill-design-helper" in b["compiled_plugins"]
    assert "skill-repo-demo-skip" not in b["compiled_plugins"]
    assert b["skipped_unchanged"] >= 1

    # 3. 4-Agent MCP Auto-Wiring preserves existing servers & adds `hq-studio-vault` to all 4 engines!
    sync_res = rt.studio_vault.sync_vault_mcp_to_all_agents(
        gateway_port=8765,
        api_token="vault-roster-secret",
        hermes_home=root / "hermes",
        gemini_config_dir=gem_cfg_dir,
        dsh_home=root / "dsh",
    )
    assert sync_res["agents"]["hq"]["ok"] is True
    assert sync_res["agents"]["hermes"]["ok"] is True
    assert sync_res["agents"]["antigravity"]["ok"] is True
    assert sync_res["agents"]["harness"]["ok"] is True

    # Verify non-destructive merge on Antigravity & Hermes & HQ
    agy_doc = json.loads((gem_cfg_dir / "mcp_config.json").read_text(encoding="utf-8"))
    assert "existing-mcp" in agy_doc["mcpServers"]
    assert agy_doc["mcpServers"]["hq-studio-vault"]["serverUrl"] == "http://127.0.0.1:8765/v1/mcp/vault"

    hq_doc = json.loads((root / "state" / "hq_agent.json").read_text(encoding="utf-8"))
    assert any(s["id"] == "hq-studio-vault" and s["transport"] == "http" for s in hq_doc["mcp_servers"])

    hermes_txt = (root / "hermes" / "config.yaml").read_text(encoding="utf-8")
    assert "existing_hermes" in hermes_txt and "hq_studio_vault" in hermes_txt

    assert (root / "dsh" / "profiles" / "acp" / "hq_vault_mcp.json").is_file()
    assert (root / "claude_skills" / "hq-studio-vault-bridge" / "SKILL.md").is_file()

    rt.memory_hub.close()
    rt.store.close()
    rt.auth_store.close()
    rt.fleet_store.close()

def test_extract_clean_readme_desc_strips_html_badges_and_comments():
    from agent_gateway.studio_vault import _extract_clean_readme_desc

    noisy_readme = """
    <!-- mcp-name: io.github.D4Vinci/Scrapling -->
    <p align="center">
      <img src="logo.png" width="120" />
    </p>
    [![Build](https://img.shields.io/badge/build-passing-green)](https://example.com)
    [English](README.md) | [中文](README_ZH.md) | [日本語](README_JA.md)
    # Scrapling
    > Adaptive Web Scraping framework that handles everything from a single request to a full-scale crawl.
    """
    desc = _extract_clean_readme_desc(noisy_readme, slug="scrapling", cat="scraping-data", file_count=120)
    assert "<" not in desc and "<!--" not in desc
    assert "Adaptive Web Scraping framework" in desc


def test_goal_to_capability_auto_router_without_naming_tools(tmp_path):
    from agent_gateway.studio_vault import StudioVault

    sv = StudioVault(tmp_path)
    # Seed a few repos, plugins, skills to test pure goal-based routing
    for slug, cat, desc in (
        ("google-maps-scrapper", "scraping-data", "Playwright script to scrape Google Maps places"),
        ("drawio-skill", "ai-agents", "From text to professional architecture diagrams"),
        ("act", "devops-infra", "Run GitHub Actions locally"),
        ("caddy", "devops-infra", "Automatic HTTPS reverse proxy web server"),
    ):
        rdir = sv.repos_dir / slug
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "README.md").write_text(f"# {slug}\n\n{desc}\n", encoding="utf-8")
        sv._index_repo(slug=slug, url=f"https://github.com/demo/{slug}", repo_dir=rdir, explicit_category=cat)
        sv.set_repo_agents(slug, ["hq", "hermes", "harness", "antigravity"])

    # 1. Trivial greeting -> zero tokens injected
    assert sv.build_capability_prompt_hint("hi", agent_id="hq") == ""
    assert sv.build_capability_prompt_hint("xong chưa", agent_id="hq") == ""

    # 2. Pure goal prompts WITHOUT mentioning tool slugs
    r_maps = sv.recommend_capabilities_for_prompt("cào danh sách quán cafe trên google maps ở Đà Nẵng", agent_id="hq")
    assert r_maps["matched"] is True
    assert any(r["slug"] == "google-maps-scrapper" for r in r_maps["repos"])

    r_diag = sv.recommend_capabilities_for_prompt("vẽ sơ đồ kiến trúc hệ thống cho tôi", agent_id="antigravity")
    assert any(r["slug"] == "drawio-skill" for r in r_diag["repos"])

    r_ci = sv.recommend_capabilities_for_prompt("chạy thử github actions trên máy local", agent_id="hermes")
    assert any(r["slug"] == "act" for r in r_ci["repos"])

    # 3. Harness gets CLI bridge fallback hint automatically
    hint_harness = sv.build_capability_prompt_hint("dựng reverse proxy https tự động cho domain", agent_id="harness")
    assert "caddy" in hint_harness and "vault_call.py" in hint_harness

